#!/usr/bin/env python3
"""Run M1 SingleVIPipeline on one VI (指南 §4)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.pipeline import SingleVIPipeline
from lv_trans.sdk import SDKLibrary


def main(argv=None, *, publication_service=None, ai_runtime=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="M1 single-VI pipeline")
    ap.add_argument("vi_path", type=Path)
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "output" / "m1_pipeline")
    ap.add_argument("--no-fixture", action="store_true")
    ap.add_argument("--exec", action="store_true", help="Run generated module (section 1.10)")
    ap.add_argument("--no-ir", action="store_true", help="Skip IR JSON export")
    ap.add_argument("--sdk-dir", type=Path, default=None)
    ap.add_argument("--emit-c", action="store_true", help="Also generate c/<fn>.h/.c from the same IR (M4)")
    args = ap.parse_args(argv)
    if publication_service is not None:
        from lv_trans.delivery.publication import PublicationService
        if type(publication_service) is not PublicationService:
            raise TypeError('Expected a concrete publication service')
        report = publication_service.execute_cli_safely('single', args, ai_runtime=ai_runtime)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['delivery_status'] == 'published' else 1

    sdk = SDKLibrary.load(args.sdk_dir) if args.sdk_dir and args.sdk_dir.is_dir() else SDKLibrary()
    pipe = SingleVIPipeline(output_dir=args.output, sdk=sdk)
    result = pipe.run(
        args.vi_path.resolve(),
        use_fixture=not args.no_fixture,
        run_exec=args.exec,
        export_ir=not args.no_ir,
        emit_c=args.emit_c,
    )

    print(json.dumps(
        {
            "vi": result.vi_name,
            "steps": result.steps,
            "ast_ops": result.ast_ops,
            "subvi_deps": result.subvi_deps,
            "source_file": result.source_file,
            "validation": result.validation,
            "errors": result.errors,
            "warnings": result.warnings,
        },
        ensure_ascii=False,
        indent=2,
    ))
    if args.sdk_dir:
        sdk.save(args.sdk_dir)
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
