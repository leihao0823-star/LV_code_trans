#!/usr/bin/env python3
"""Run M2 BatchPipeline (guide section 5)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.pipeline import BatchPipeline
from lv_trans.sdk import SDKLibrary
from lv_trans.artifacts import artifact_accepted, reduce_artifact


def main(argv=None, *, publication_service=None, ai_runtime=None) -> int:
    ap = argparse.ArgumentParser(description="M2 batch pipeline")
    ap.add_argument("root", type=Path, help="LabVIEW project root with .vi files")
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "output" / "m2_batch")
    ap.add_argument("--target", choices=("python", "c"), default="python")
    ap.add_argument("--mode", choices=("dev", "ci", "release"), default="dev")
    ap.add_argument("--no-ai", action="store_true", help="Disable all conversion model calls for this run")
    ap.add_argument("--sdk-cache", type=Path, default=None, help="Load existing SDK cache")
    ap.add_argument(
        "--shared-sdk", type=Path, default=None,
        help="Shared cross-project SDK dir: loaded before run, merged back after (M3)",
    )
    ap.add_argument("--exec", action="store_true", help="Run generated modules (section 2.8)")
    args = ap.parse_args(argv)
    if publication_service is not None:
        from lv_trans.delivery.publication import PublicationService
        if type(publication_service) is not PublicationService:
            raise TypeError('Expected a concrete publication service')
        report = publication_service.execute_cli_safely('combined', args, ai_runtime=ai_runtime)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['delivery_status'] == 'published' else 1

    sdk = SDKLibrary()
    if args.sdk_cache and args.sdk_cache.is_dir():
        sdk = SDKLibrary.load(args.sdk_cache)

    pipe = BatchPipeline(output_dir=args.output, sdk=sdk, shared_sdk_dir=args.shared_sdk,
                         use_ai=False if args.no_ai else None)
    result = pipe.run(args.root.resolve(), target=args.target, mode=args.mode, run_exec=args.exec)

    print(json.dumps(
        {
            "requested_target": args.target,
            "mode": args.mode,
            "batch": result.batch.to_dict() if result.batch else None,
            "steps": result.guide_steps,
            "dependency": result.dependency_graph,
            "topology": result.topology,
            "integration": result.integration,
            "merge_stats": result.merge_stats,
            "shared_sdk": result.shared_sdk,
            "batch_total": result.batch.total if result.batch else 0,
            "batch_success": result.batch.success if result.batch else 0,
        },
        ensure_ascii=False,
        indent=2,
    ))
    ok = result.integration.get("passed", False) if result.integration else True
    if result.batch is None or result.batch.failed or result.batch.skipped or result.batch.partial_success:
        ok = False
    elif len(result.batch.items) != result.batch.total:
        ok = False
    else:
        for item in result.batch.items:
            proof = reduce_artifact(args.target, item.artifact)
            if not artifact_accepted(proof["status"], args.mode):
                ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
