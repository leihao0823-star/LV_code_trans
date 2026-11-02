#!/usr/bin/env python3
"""Re-run guide TopologyConverter on cached pseudo (no LabVIEW re-extract)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.graph.deps_first import load_pseudo_records
from lv_trans.graph.project_scanner import ProjectScanner
from lv_trans.output_layout import ensure_guide_output_tree, pseudo_dir
from lv_trans.pipeline.convert_merge import dedupe_pseudo_maps
from lv_trans.pipeline.topology_convert import TopologyConverter
from lv_trans.sdk import SDKLibrary


def main(argv=None, *, publication_service=None, ai_runtime=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--exec", action="store_true")
    ap.add_argument("--sdk-cache", type=Path, default=None)
    ap.add_argument("--resume", action="store_true", help="Skip VIs already in sdk.converted_python")
    args = ap.parse_args(argv)
    if publication_service is not None:
        from lv_trans.delivery.publication import PublicationService
        if type(publication_service) is not PublicationService:
            raise TypeError('Expected a concrete publication service')
        report = publication_service.execute_cli_safely('topology', args, ai_runtime=ai_runtime)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['delivery_status'] == 'published' else 1

    out = args.output.resolve()
    ensure_guide_output_tree(out)
    sdk = SDKLibrary.load(args.sdk_cache) if args.sdk_cache and args.sdk_cache.is_dir() else SDKLibrary()

    pseudo_by_path: dict[str, str] = {}
    subvi_by_path: dict[str, str] = {}
    for path, record in load_pseudo_records(pseudo_dir(out)).items():
        if record.get("pseudo"):
            pseudo_by_path[path] = record["pseudo"]
        if record.get("subvi_info"):
            subvi_by_path[path] = record["subvi_info"]
    pseudo_by_path, subvi_by_path = dedupe_pseudo_maps(pseudo_by_path, subvi_by_path)
    dep_graph = ProjectScanner().scan(args.root.resolve(), pseudocode_cache=pseudo_by_path or None)

    topo = TopologyConverter(output_dir=out, sdk=sdk).convert(
        dep_graph,
        pseudo_by_path,
        subvi_cache=subvi_by_path,
        use_fixture=False,
        run_exec=args.exec,
        skip_converted=args.resume,
    )

    summary = {
        "converted": len(topo.converted),
        "failed": topo.failed,
        "degraded": topo.degraded,
        "skipped": len(topo.skipped),
        "reused": len(topo.reused),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    reports = out / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "topology_only.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if topo.failed:
        lines = [f"{path}\t{reason}" for path, reason in sorted(topo.failed.items())]
        (out / "errors.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if not topo.failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
