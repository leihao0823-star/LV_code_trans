"""CLI for single-VI extract or folder batch conversion."""

import argparse
from pathlib import Path

from .batch import BatchConverter
from .bridge import ConversionTask, LvTransAgent, TargetLanguage
from .conversion_config import ConversionConfig


def main() -> None:
    """
    CLI entry: single-VI extract, or folder batch via BatchConverter.

    Config loads from conversion.json then merges CLI overrides so scripts
    and interactive use share one settings surface.
    """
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
        "--convert",
        action="store_true",
        help="单文件走 M1 完整转换管线（伪代码→IR→Python；target=c 时附带 .h/.c）。默认仅提取伪代码",
    )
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
        help="Disable all conversion AI stages even if ai_config.json is present",
    )
    parser.add_argument(
        "--mode",
        choices=["dev", "ci", "release"],
        default=None,
        help="Conversion mode: dev allows DEGRADED stubs; ci/release fail on unlowered",
    )
    parser.add_argument(
        "--deps-first",
        action="store_true",
        help="Convert top external callee tool VIs before the business folder",
    )
    parser.add_argument(
        "--top-callees",
        type=int,
        default=None,
        help="With --deps-first, how many top external callees to prioritize (default 20)",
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
        deps_first=args.deps_first if args.deps_first else None,
        top_callees=args.top_callees,
    )

    # Config True allows the AI config to decide; it is not an explicit opt-in.
    requested_ai = False if cfg.use_ai is False else None
    target = cfg.target
    output_dir = cfg.output_dir.resolve()
    input_path = Path(args.path)

    if args.folder or input_path.is_dir():
        if not input_path.is_dir():
            parser.error(f"Not a directory: {input_path}")
        batch = BatchConverter(config=cfg, use_ai=requested_ai)

        if cfg.deps_first:
            from .graph.deps_first import default_search_roots, plan_deps_first
            from .output_layout import pseudo_dir, report_path

            cache = pseudo_dir(output_dir)
            if not any(cache.glob("*.extract.json")):
                alt = Path(__file__).resolve().parents[1] / "output" / "run1" / ".lv_trans" / "pseudo"
                if alt.is_dir():
                    cache = alt
            callee_paths, ranks = plan_deps_first(
                input_path,
                pseudo_cache_dir=cache,
                search_roots=default_search_roots(input_path),
                top_n=cfg.top_callees,
            )
            plan_file = report_path(output_dir, "deps_first_plan.json")
            plan_file.parent.mkdir(parents=True, exist_ok=True)
            import json

            plan_file.write_text(
                json.dumps(
                    {
                        "business_root": str(input_path),
                        "ranks": [
                            {"path": r.path, "count": r.count, "stem": r.stem, "resolved": str(r.resolved_path)}
                            for r in ranks
                        ],
                        "convert_first": [str(p) for p in callee_paths],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(f"[deps-first] Plan: {plan_file}")
            for r in ranks[:8]:
                loc = r.resolved_path or "NOT FOUND"
                print(f"  {r.count:3d}x {r.stem} → {loc}")
            tool_dirs = sorted({p.parent for p in callee_paths})
            for tool_dir in tool_dirs:
                print(f"[deps-first] Tool batch: {tool_dir}")
                batch.convert_folder(tool_dir, target, output_dir, recursive=False)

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

    if args.convert:
        from .pipeline import SingleVIPipeline

        pipe = SingleVIPipeline(output_dir=output_dir, use_ai=requested_ai)
        r = pipe.run(
            input_path,
            use_fixture=False,
            run_exec=False,
            emit_c=(target == TargetLanguage.C),
        )
        print(f"[OK] Steps: {' → '.join(r.steps)}")
        if r.source_file:
            print(f"[OK] Python: {r.source_file}")
        for c_file in r.validation.get("c_files", []):
            print(f"[OK] C: {c_file}")
        if r.errors:
            print("[WARN] Errors:")
            for err in r.errors:
                print(f"  - {err}")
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
