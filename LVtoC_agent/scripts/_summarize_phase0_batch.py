"""Summarize Phase 0 dev batch validation results."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "output" / "run1"
MARKERS = ("vibridge", "vicluster", "viarray.", "vipath.", "vimath.", "viscriptpy")


def main() -> None:
    report = json.loads((ROOT / "reports" / "batch_report.json").read_text(encoding="utf-8"))
    status_counts = Counter(item["status"] for item in report["items"])

    raw_hits: list[tuple[str, str]] = []
    unlowered_comments = 0
    raise_stubs = 0
    for p in (ROOT / "python").glob("*.py"):
        text = p.read_text(encoding="utf-8", errors="replace")
        unlowered_comments += text.count("# UNLOWERED:")
        raise_stubs += text.count("raise NotImplementedError")
        for m in MARKERS:
            if m in text:
                raw_hits.append((p.name, m))

    lowering_dir = ROOT / ".lv_trans" / "lowering"
    lowering_files = list(lowering_dir.glob("*.json")) if lowering_dir.exists() else []

    quality_degraded = 0
    kind_counter: Counter[str] = Counter()
    for p in (ROOT / ".lv_trans" / "quality").glob("*.quality_report.json"):
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("lowering_status") == "DEGRADED":
            quality_degraded += 1
            for u in data.get("unsupported", []):
                kind_counter[u.get("kind", "?")] += 1

    print("=== Batch (--mode dev) ===")
    print(f"total={report['total']} success={report['success']} degraded={report.get('degraded', 0)} "
          f"failed={report['failed']} converted={report['converted']}")
    print("status breakdown:", dict(status_counts))
    print()
    print("=== Phase 0 hygiene ===")
    print(f"raw viscript markers in .py: {len(raw_hits)}")
    for name, marker in raw_hits[:8]:
        print(f"  {name}: {marker}")
    print(f"# UNLOWERED comments: {unlowered_comments}")
    print(f"NotImplementedError stubs: {raise_stubs}")
    print(f"lowering reports: {len(lowering_files)}")
    print(f"quality_report DEGRADED: {quality_degraded}")
    print("top unsupported kinds:")
    for kind, n in kind_counter.most_common(8):
        print(f"  {kind}: {n}")


if __name__ == "__main__":
    main()
