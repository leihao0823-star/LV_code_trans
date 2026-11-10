"""CLI for single-VI extract or folder batch conversion."""

import argparse
from pathlib import Path
from .batch import BatchConverter
from .bridge import ConversionTask, LvTransAgent, TargetLanguage

from .conversion_config import ConversionConfig, ConversionConfigError, parse_conversion_integer


def _project_extract_result(request, value, stage_results, descendants=()):
    from .bridge.agent import ConversionResult
    from .composition.conversion import project_extract_outcome
    from .contracts.errors import InternalContractError

    if not isinstance(value, tuple) or len(value) != 2 or not isinstance(value[1], ConversionResult):
        raise InternalContractError('Expected extract tuple with ConversionResult')
    return project_extract_outcome(request, value, stage_results, descendants)


def _print_deps_plan(plan_file, ranks):
    print(f"[deps-first] Plan: {plan_file}")
    for r in ranks[:8]:
        loc = r.resolved_path or "NOT FOUND"
        print(f"  {r.count:3d}x {r.stem} → {loc}")


def main(argv=None, *, publication_service=None, ai_runtime=None) -> None:
    """
    CLI entry: single-VI extract, or folder batch via BatchConverter.

    Config loads from conversion.json then merges CLI overrides so scripts
    and interactive use share one settings surface.
    """
    parser = argparse.ArgumentParser(
        description="LabVIEW VI → Python/C conversion via lvkit saved graph"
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
        type=lambda value: value.strip().lower(),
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
        help="从 VI 保存图生成 IR 并转换 Python/C；默认提取保存图 IR 和调用树",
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
        type=parse_conversion_integer,
        default=None,
        help="Maximum total batch attempts for COM / AI / Golden failures (at least 1)",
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
        type=lambda value: value.strip().lower(),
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
        type=parse_conversion_integer,
        default=None,
        help="With --deps-first, how many top external callees to prioritize (default 20)",
    )
    parser.add_argument("--frontend", choices=("lvkit", "advisor"), default="lvkit",
                        help="Parser frontend; advisor is an explicit legacy comparison route")
    args = parser.parse_args(argv)

    try:
        cfg = ConversionConfig.load(Path(args.config) if args.config is not None else None)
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
        cfg = cfg.to_options()
    except ConversionConfigError as exc:
        parser.error(str(exc))

    # Config True allows the AI config to decide; it is not an explicit opt-in.
    requested_ai = False if cfg.use_ai is False else None
    target = cfg.target
    output_dir = cfg.output_dir.resolve()
    input_path = Path(args.path)
    if publication_service is not None:
        import json
        from .delivery.publication import PublicationService, PublicationError
        if type(publication_service) is not PublicationService:
            raise TypeError('Expected a concrete publication service')
        kind = 'folder' if args.folder or input_path.is_dir() else 'single'
        if kind == 'single' and not args.convert:
            raise PublicationError('unprojected_legacy_execution_forbidden')
        args.target = target.value
        report = publication_service.execute_cli_safely(kind, args, ai_runtime=ai_runtime, config=cfg)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if report['delivery_status'] != 'published':
            raise SystemExit(1)
        return


    if args.frontend == "lvkit":
        from .composition.saved_graph import run_cli
        try:
            return run_cli(args, cfg)
        except (ValueError, OSError) as error:
            parser.error(str(error))

    if args.folder or input_path.is_dir():
        if not input_path.is_dir():
            parser.error(f"Not a directory: {input_path}")
        batch = BatchConverter(config=cfg, use_ai=requested_ai, frontend="advisor")
        from .application.folder_conversion import FolderBatchUseCase

        outcome = FolderBatchUseCase(batch).run(
            input_path, target, output_dir, cfg,
            fallback_cache_factory=lambda: (
                Path(__file__).resolve().parents[1] / "output" / "run1" / ".lv_trans" / "pseudo"
            ),
            on_plan=_print_deps_plan,
            on_tool=lambda tool_dir: print(f"[deps-first] Tool batch: {tool_dir}"),
        )
        result = outcome.value
        batch_failed = outcome.failed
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
        if batch_failed:
            raise SystemExit(1)
        return

    if args.convert:
        from .pipeline import SingleVIPipeline

        pipe = SingleVIPipeline(output_dir=output_dir, use_ai=requested_ai, frontend="advisor")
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
            raise SystemExit(1)
        return

    task = ConversionTask(
        vi_path=input_path,
        target=target,
        output_dir=output_dir,
        need_pic=args.pic,
    )
    agent = LvTransAgent()
    from .ai.service import AiRuntime
    from .composition.conversion import compose_conversion
    from .contracts.conversion import SourceSelection

    application = compose_conversion(host_factories={'agent': lambda: agent},
                                     ai_runtime=AiRuntime(False, False, False, None))
    record_path, result = application.execute_legacy(SourceSelection('single', (str(input_path),)),
        (target,), cfg, lambda targets: application.attempt('extract',
            lambda: application.host_call('agent', lambda existing: existing.extract_and_save(task)),
            classify=lambda value: 'failed' if not value[1].pseudo_code else 'degraded' if value[1].errors else 'success'),
        operation='extract', projector=_project_extract_result)

    print(f"[OK] Extract record: {record_path}")
    if result.pseudo_code:
        print(f"[OK] Pseudo-code length: {len(result.pseudo_code)} chars")
    if result.errors:
        print("[WARN] Errors:")
        for err in result.errors:
            print(f"  - {err}")
    if not result.pseudo_code:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
