"""CLI for single-VI extract or folder batch conversion."""

import argparse
from pathlib import Path

from .batch import BatchConverter
from .bridge import ConversionTask, LvTransAgent, TargetLanguage
from .conversion_config import ConversionConfig


def main() -> None:
    parser = argparse.ArgumentParser(
        description="LabVIEW VI → Python/C conversion via vi_advisor"
    )
    parser.add_argument(
        "path",
        help="Path to a .vi file or a folder of VIs",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Conversion config JSON (default: config/conversion.json)",
    )
    parser.add_argument(
        "--target",
        choices=["python", "c"],
        default=None,
        help="Target language (overrides config)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output directory (overrides config)",
    )
    parser.add_argument("--pic", action="store_true", help="Capture block diagram images")
    parser.add_argument(
        "--folder",
        action="store_true",
        help="Treat path as a directory and convert all VIs inside",
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="With --folder, only scan the top-level directory",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-convert even if registry entry is up to date",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from batch_state.json; skip VIs already SUCCESS/REUSED",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help="Max retries for COM / AI / Golden failures",
    )
    parser.add_argument(
        "--golden",
        action="store_true",
        help="Run Golden Test after codegen",
    )
    parser.add_argument(
        "--no-ai",
        action="store_true",
        help="Disable AI semantic even if ai_config.json is present",
    )
    parser.add_argument(
        "--mode",
        choices=["dev", "ci", "release"],
        default=None,
        help="Conversion mode: dev allows DEGRADED stubs; ci/release fail on unlowered",
    )
    args = parser.parse_args()

    cfg = ConversionConfig.load(Path(args.config) if args.config else None)
    cfg.merge_cli(
        target=args.target,
        output=args.output,
        recursive=False if args.no_recursive else None,
        force=args.force if args.force else None,
        resume=args.resume if args.resume else None,
        max_retries=args.max_retries,
        use_ai=False if args.no_ai else None,
        run_golden=args.golden if args.golden else None,
        mode=args.mode,
    )

    target = cfg.target
    output_dir = cfg.output_dir.resolve()
    input_path = Path(args.path)

    if args.folder or input_path.is_dir():
        if not input_path.is_dir():
            parser.error(f"Not a directory: {input_path}")
        batch = BatchConverter(config=cfg)
        result = batch.convert_folder(
            input_path,
            target,
            output_dir,
            recursive=cfg.recursive,
        )
        from .output_layout import report_path

        print(f"[OK] Batch report: {report_path(output_dir, 'batch_report.json')}")
        print(f"[OK] Conversion records: {report_path(output_dir, 'conversion_records.json')}")
        print(f"[OK] Run config: {report_path(output_dir, 'conversion_config.json')}")
        print(f"[OK] Metrics: {report_path(output_dir, 'metrics.json')}")
        if cfg.resume:
            print(f"[OK] State: {report_path(output_dir, 'batch_state.json')}")
        print(
            f"[OK] target={target.value} mode={cfg.mode.value} total={result.total} "
            f"success={result.success} degraded={result.degraded} "
            f"partial={result.partial_success} reused={result.reused} "
            f"failed={result.failed} skipped={result.skipped}"
        )
        for item in result.items:
            tag = item.status.upper()
            fn = f" {item.function_name}()" if item.function_name else ""
            extra = f" → {item.source_file}" if item.source_file else ""
            msg = f" ({item.message})" if item.message else ""
            print(f"  [{tag}] {item.vi_name or Path(item.vi_path).name}{fn}{extra}{msg}")
        return

    task = ConversionTask(
        vi_path=input_path,
        target=target,
        output_dir=output_dir,
        need_pic=args.pic,
    )
    agent = LvTransAgent()
    record_path, result = agent.extract_and_save(task)

    print(f"[OK] Extract record: {record_path}")
    if result.pseudo_code:
        print(f"[OK] Pseudo-code length: {len(result.pseudo_code)} chars")
    if result.errors:
        print("[WARN] Errors:")
        for err in result.errors:
            print(f"  - {err}")


if __name__ == "__main__":
    main()
