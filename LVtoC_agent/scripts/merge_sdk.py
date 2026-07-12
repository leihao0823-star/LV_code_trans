#!/usr/bin/env python3
"""Merge project SDK caches into a shared SDK store (milestone M3)."""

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


def main() -> int:
    ap = argparse.ArgumentParser(description="Merge SDK caches (base ← others), existing wins")
    ap.add_argument("base", type=Path, help="Shared SDK dir (merge target; created if missing)")
    ap.add_argument("others", type=Path, nargs="+", help="Project SDK dirs to merge in")
    ap.add_argument("--dry-run", action="store_true", help="Report only, do not save")
    args = ap.parse_args()

    def _merge_all(base: SDKLibrary) -> list[dict]:
        reports = []
        for other_dir in args.others:
            if not other_dir.is_dir():
                print(f"skip (not a directory): {other_dir}", file=sys.stderr)
                continue
            report = base.merge(SDKLibrary.load(other_dir))
            reports.append({"source": str(other_dir), **report.to_dict()})
        return reports

    if args.dry_run:
        base = SDKLibrary.load(args.base) if args.base.is_dir() else SDKLibrary()
        reports = _merge_all(base)
    else:
        # 持锁完成读-改-写，避免与批量管线的回灌并发冲突
        with shared_sdk_lock(args.base):
            base = SDKLibrary.load(args.base)
            reports = _merge_all(base)
            base.save(args.base)
            base.write_bundle_files(args.base)

    print(json.dumps(
        {
            "base": str(args.base),
            "saved": not args.dry_run,
            "totals": {
                "signatures": len(base.subvi_signatures),
                "enums": len(base.enums),
                "clusters": len(base.clusters),
                "converted_functions": len(base.converted_functions),
            },
            "merges": reports,
        },
        ensure_ascii=False,
        indent=2,
    ))
    # 有冲突不算失败（existing wins），但改名映射需人工确认引用重写
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
