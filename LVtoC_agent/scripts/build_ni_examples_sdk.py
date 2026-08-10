#!/usr/bin/env python3
"""Build and expand shared SDK library by converting official NI LabVIEW 2020 examples."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.pipeline.convert_merge import shared_sdk_lock
from lv_trans.sdk import SDKLibrary
from lv_trans.validation.ni_examples import (
    DEFAULT_EXAMPLES_ROOT,
    NiAdvisorValidationRunner,
    load_corpus,
    select_samples,
    summary_exit_code,
)

DEFAULT_CORPUS = ROOT / "tests" / "fixtures" / "ni_examples" / "corpus.json"
DEFAULT_SDK_TARGET = ROOT / "sdk"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Expand shared SDK library using official NI LabVIEW 2020 examples"
    )
    parser.add_argument("--examples-root", type=Path, default=DEFAULT_EXAMPLES_ROOT)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=ROOT / "output" / "ni_examples_sdk_build",
    )
    parser.add_argument(
        "--sdk-target",
        type=Path,
        default=DEFAULT_SDK_TARGET,
        help="Target shared SDK directory to merge generated SDK artifacts into",
    )
    parser.add_argument("--tier", type=int, action="append", default=None)
    parser.add_argument("--category", action="append", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--exec", action="store_true", help="Execute generated modules")
    parser.add_argument("--emit-c", action="store_true")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    corpus = load_corpus(args.corpus.resolve())
    samples = select_samples(
        corpus,
        tiers=set(args.tier) if args.tier else None,
        categories=set(args.category) if args.category else None,
        limit=args.limit,
    )
    runner = NiAdvisorValidationRunner(
        examples_root=args.examples_root,
        output_dir=args.output,
    )
    summary = runner.run(
        samples,
        resume=args.resume,
        force=args.force,
        run_exec=args.exec,
        emit_c=args.emit_c,
    )

    sdk_target = args.sdk_target.resolve()
    with shared_sdk_lock(sdk_target):
        shared_sdk = SDKLibrary.load(sdk_target) if sdk_target.is_dir() else SDKLibrary()
        merge_report = shared_sdk.merge(runner.sdk)
        shared_sdk.save(sdk_target)
        shared_sdk.write_bundle_files(sdk_target)

    result_summary = {
        "validation_summary": summary,
        "sdk_merge": merge_report.to_dict(),
        "sdk_target_totals": {
            "signatures": len(shared_sdk.subvi_signatures),
            "enums": len(shared_sdk.enums),
            "clusters": len(shared_sdk.clusters),
            "converted_functions": len(shared_sdk.converted_functions),
        },
    }
    print(json.dumps(result_summary, ensure_ascii=False, indent=2, default=str))
    return summary_exit_code(summary)


if __name__ == "__main__":
    raise SystemExit(main())
