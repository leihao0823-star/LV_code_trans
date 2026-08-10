#!/usr/bin/env python3
"""Compare saved Advisor and LVGraph artifacts for the same VI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.extraction import (
    ExtractionArtifact,
    compare_advisor_and_lvgraph,
    parse_lvgraph_json,
)


def _load_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _advisor_artifact(path: Path, vi_path: Path | None) -> ExtractionArtifact:
    value = _load_object(path)
    raw_vi_path = str(value.get("vi_path") or "").strip()
    if vi_path is None and not raw_vi_path:
        raise ValueError("Advisor artifact has no vi_path; pass --vi-path")
    resolved_vi = vi_path or Path(raw_vi_path)
    pseudo = str(value.get("pseudo_code") or value.get("pseudo") or "")
    subvi_info = str(value.get("subvi_info") or "")
    return ExtractionArtifact.advisor(
        resolved_vi,
        pseudo_code=pseudo,
        subvi_info=subvi_info,
    )


def _lvgraph_artifact(path: Path, vi_path: Path | None) -> ExtractionArtifact:
    raw = path.read_text(encoding="utf-8")
    graph = parse_lvgraph_json(raw, strict=True)
    graph_vi_path = str((graph.get("vi") or {}).get("path") or "").strip()
    if vi_path is None and not graph_vi_path:
        raise ValueError("LVGraph artifact has no vi.path; pass --vi-path")
    resolved_vi = vi_path or Path(graph_vi_path)
    return ExtractionArtifact.lvgraph(
        resolved_vi,
        graph=graph,
        raw_graph_json=raw,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Project Advisor pseudo and LVGraph JSON into common facts"
    )
    parser.add_argument("--advisor", type=Path, required=True)
    parser.add_argument("--lvgraph", type=Path, required=True)
    parser.add_argument("--vi-path", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    advisor_path = args.advisor.resolve()
    lvgraph_path = args.lvgraph.resolve()
    advisor = _advisor_artifact(advisor_path, args.vi_path)
    lvgraph = _lvgraph_artifact(lvgraph_path, args.vi_path)
    report = compare_advisor_and_lvgraph(advisor, lvgraph).to_dict()
    report["artifacts"] = {
        "advisor": str(advisor_path),
        "lvgraph": str(lvgraph_path),
    }
    output = (
        args.output.resolve()
        if args.output
        else lvgraph_path.with_name(lvgraph_path.stem + ".comparison.json")
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(output)
    print(json.dumps(report["summary"], ensure_ascii=False, sort_keys=True))
    return 1 if report["manual_review_required"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
