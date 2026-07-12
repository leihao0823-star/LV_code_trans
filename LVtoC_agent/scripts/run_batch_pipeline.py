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


def main() -> int:
    ap = argparse.ArgumentParser(description="M2 batch pipeline")
    ap.add_argument("root", type=Path, help="LabVIEW project root with .vi files")
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "output" / "m2_batch")
    ap.add_argument("--target", choices=("python", "c"), default="python")
    ap.add_argument("--sdk-cache", type=Path, default=None, help="Load existing SDK cache")
    ap.add_argument(
        "--shared-sdk", type=Path, default=None,
        help="Shared cross-project SDK dir: loaded before run, merged back after (M3)",
    )
    ap.add_argument("--exec", action="store_true", help="Run generated modules (section 2.8)")
    args = ap.parse_args()

    sdk = SDKLibrary()
    if args.sdk_cache and args.sdk_cache.is_dir():
        sdk = SDKLibrary.load(args.sdk_cache)

    pipe = BatchPipeline(output_dir=args.output, sdk=sdk, shared_sdk_dir=args.shared_sdk)
    result = pipe.run(args.root.resolve(), target=args.target, run_exec=args.exec)

    print(json.dumps(
        {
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
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
