"""NI examples manifest discovery remains dynamic and deterministic."""

from __future__ import annotations

from pathlib import Path

from scripts.build_lvgraph_validation_manifest import build_manifest


def _vi(root: Path, relative: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fixture")


def test_manifest_stratifies_examples_without_hardcoded_file_paths(tmp_path: Path):
    _vi(tmp_path, "Controls/C to F.vi")
    _vi(tmp_path, "Arrays/Build Array.vi")
    _vi(tmp_path, "Clusters/Array to Cluster.vi")
    _vi(tmp_path, "Structures/Running Average with Shift Registers.vi")
    manifest = build_manifest(tmp_path, max_per_category=1)
    assert manifest["discovered_vi_count"] == 4
    selected = {item["category"]: item for item in manifest["selected"]}
    assert selected["numeric"]["name"] == "C to F.vi"
    assert selected["array"]["name"] == "Build Array.vi"
    assert selected["cluster"]["name"] == "Array to Cluster.vi"
    assert selected["state"]["preflight"] == "pending_com"


def test_manifest_is_deterministic(tmp_path: Path):
    _vi(tmp_path, "Arrays/Z Array.vi")
    _vi(tmp_path, "Arrays/A Array.vi")
    first = build_manifest(tmp_path, max_per_category=1)
    second = build_manifest(tmp_path, max_per_category=1)
    assert first == second
    array = next(item for item in first["selected"] if item["category"] == "array")
    assert array["name"] == "A Array.vi"
