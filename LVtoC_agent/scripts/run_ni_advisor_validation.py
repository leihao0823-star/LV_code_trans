#!/usr/bin/env python3
"""Run serial, resumable Advisor validation over a curated NI examples corpus."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.validation.ni_examples import (
    DEFAULT_EXAMPLES_ROOT,
    NiAdvisorValidationRunner,
    load_corpus,
    select_samples,
    summary_exit_code,
)

DEFAULT_CORPUS = ROOT / "tests" / "fixtures" / "ni_examples" / "corpus.json"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Validate curated NI examples through Advisor extraction and offline replay"
    )
    parser.add_argument("--examples-root", type=Path, default=DEFAULT_EXAMPLES_ROOT)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=ROOT / "output" / "ni_advisor_validation",
    )
    parser.add_argument("--tier", type=int, action="append", default=None)
    parser.add_argument("--category", action="append", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--exec", action="store_true", help="Execute generated modules after syntax validation")
    parser.add_argument("--emit-c", action="store_true")
    parser.add_argument("--fail-on-degraded", action="store_true")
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
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return summary_exit_code(summary, fail_on_degraded=args.fail_on_degraded)


if __name__ == "__main__":
    raise SystemExit(main())
