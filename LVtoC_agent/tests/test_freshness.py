"""Offline identities, extraction evidence, SCC hashing and publication tests."""
from copy import deepcopy

import pytest

from lv_trans.batch.freshness import (
    SourceIdentity, build_manifest, load_extraction_record, make_extraction_record,
    validate_extraction_record, validate_manifest,
)
from lv_trans.common.atomic import atomic_write_text
from lv_trans.registry.hashing import (
    canonical_path_digest, canonical_path_key, component_fingerprint,
    exported_dependency_fingerprint, member_intrinsic_fingerprint, stable_json_hash,
    target_entry_hash,
)


def _record(tmp_path):
    vi = tmp_path / "source.vi"
    vi.write_bytes(b"current source")
    return vi, make_extraction_record(vi, "pseudo", "interface")


def test_current_extraction_and_source_changes(tmp_path):
    vi, record = _record(tmp_path)
    assert validate_extraction_record(record, vi).eligible
    assert record["source_identity"] == SourceIdentity.capture(vi).to_dict()
    vi.write_bytes(b"changed source")
    assert "source_changed" in validate_extraction_record(record, vi).reasons


@pytest.mark.parametrize("field,value,reason", [
    ("schema_version", 99, "schema_unsupported"),
    ("schema_version", True, "schema_unsupported"),
    ("source_identity", None, "source_identity_missing"),
    ("pseudo_code", "changed", "pseudo_hash_changed"),
    ("subvi_info", "changed", "subvi_hash_changed"),
    ("producer", "", "extract_provenance_missing"),
    ("errors", ["extraction failed"], "extract_failed"),
])
def test_extraction_refuses_invalid_evidence(tmp_path, field, value, reason):
    vi, record = _record(tmp_path)
    record[field] = value
    result = validate_extraction_record(record, vi)
    assert not result.eligible
    assert reason in result.reasons


def test_same_stem_and_embedded_identity(tmp_path):
    vi, record = _record(tmp_path)
    other = tmp_path / "other" / vi.name
    other.parent.mkdir()
    other.write_bytes(vi.read_bytes())
    assert canonical_path_digest(vi) != canonical_path_digest(other)
    assert canonical_path_key(vi) != canonical_path_key(other)
    assert not validate_extraction_record(record, other).eligible
    record["vi_path"] = str(other)
    assert "source_path_mismatch" in validate_extraction_record(record, vi).reasons


def test_manifest_checks_all_files_and_content(tmp_path):
    source, header, ir = (tmp_path / name for name in ("main.c", "main.h", "main.ir.json"))
    for path in (source, header, ir):
        path.write_text("original", encoding="utf-8")
    files = build_manifest("c", source, header, ir=ir)
    assert validate_manifest(files, "c").eligible
    source.write_text("tampered", encoding="utf-8")
    assert "artifact_hash_changed" in validate_manifest(files, "c").reasons
    header.unlink()
    assert "artifact_header_missing" in validate_manifest(files, "c").reasons
    assert not validate_manifest({"source": files["source"]}, "c").eligible


def test_nonrecursive_scc_hashes_stable_and_local():
    members = {"A": member_intrinsic_fingerprint({"source": "A"}),
               "B": member_intrinsic_fingerprint({"source": "B"})}
    edges = [("A", "B"), ("B", "A")]
    first = component_fingerprint(members, edges)
    assert first == component_fingerprint(dict(reversed(list(members.items()))), reversed(edges))
    assert first == component_fingerprint(members, edges + edges)
    exported = exported_dependency_fingerprint(first, {"leaf": "one"})
    assert exported != exported_dependency_fingerprint(first, {"leaf": "two"})
    changed = deepcopy(members)
    changed["B"] = member_intrinsic_fingerprint({"source": "changed"})
    assert first != component_fingerprint(changed, edges)
    assert target_entry_hash(exported, "python") != target_entry_hash(exported, "c")
    assert stable_json_hash({"b": 2, "a": 1}) == stable_json_hash({"a": 1, "b": 2})
    with pytest.raises(ValueError):
        component_fingerprint(members, [("A", "outside")])


def test_atomic_failure_preserves_old_file_and_removes_temporary(tmp_path, monkeypatch):
    import lv_trans.common.atomic as atomic

    path = tmp_path / "state.json"
    atomic_write_text(path, "old")
    def fail_replace(*args):
        raise OSError("injected publication interruption")
    monkeypatch.setattr(atomic.os, "replace", fail_replace)
    with pytest.raises(OSError):
        atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.iterdir()) == [path]


def test_bad_json_is_diagnostic_not_usable(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{bad", encoding="utf-8")
    record, result = load_extraction_record(path, tmp_path / "source.vi")
    assert record is None
    assert not result.eligible
    assert result.reasons == ("extract_load_failed",)
