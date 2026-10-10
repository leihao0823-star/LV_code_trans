"""Strict target registry migration, evidence and atomic publication."""
from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from lv_trans.batch.freshness import SourceIdentity, build_manifest, make_extraction_record
from lv_trans.bridge.agent import TargetLanguage
from lv_trans.registry.hashing import REGISTRY_SCHEMA_VERSION, canonical_path_key, sha256_text
from lv_trans.registry.registry import ConversionRegistry
from lv_trans.registry.sdk_bridge import sdk_from_registry


def package(tmp_path, target="python", deps=None, name="main"):
    vi = tmp_path / (name + ".vi")
    vi.write_bytes(b"source")
    source = tmp_path / ("main.py" if target == "python" else "main.c")
    source.write_text("pass\n" if target == "python" else "void main(void) {}", encoding="utf-8")
    header = tmp_path / "main.h" if target == "c" else None
    if header:
        header.write_text("void main(void);", encoding="utf-8")
    ir = tmp_path / "main.ir.json"
    ir.write_text("{}", encoding="utf-8")
    extraction = tmp_path / "main.extract.json"
    extraction.write_text(json.dumps(make_extraction_record(vi, "pseudo", "interface")), encoding="utf-8")
    proof = {"target": target, "generated": True, "source_file": str(source),
             "contract": "passed", "syntax": "passed", "lowering": "passed",
             "compile": "not_run", "runtime": "not_run", "behavior": "not_run"}
    if header:
        proof["header_file"] = str(header)
    report = tmp_path / ("main." + target + ".proof.json")
    report.write_text(json.dumps(proof), encoding="utf-8")
    facts = dict(ir_hash=sha256_text("{}"), interface_hash=sha256_text("interface"),
                 semantic_hash=sha256_text("not_run"), semantic_state="not_run",
                 source_identity=SourceIdentity.capture(vi), generation_policy="test-v1",
                 mode="dev", component_fingerprint=sha256_text("component"),
                 exported_dependency_fingerprint=sha256_text("export"),
                 target_entry_hash=sha256_text(target), dep_hashes=deps or {})
    registration = dict(facts, header_file=header, ir_file=ir, pseudo_file=extraction,
                        artifact=proof, manifest=build_manifest(target, source, header, ir=ir, extraction=extraction, report=report))
    return vi, source, registration, dict(facts, dep_keys=list(facts["dep_hashes"]))


@pytest.mark.parametrize("failure", ["second_member", "atomic_save", "none"])
def test_component_publication_has_one_durable_barrier(tmp_path, monkeypatch, failure):
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    a, source_a, facts_a, _ = package(root_a, name="a")
    b, source_b, facts_b, _ = package(root_b, name="b")
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.save()
    before = registry._path.read_bytes()
    if failure == "second_member":
        facts_b["manifest"]["source"]["sha256"] = "0" * 64
    calls = []
    real_save = registry.save

    def save():
        calls.append(1)
        if failure == "atomic_save":
            raise OSError("injected publication failure")
        real_save()

    monkeypatch.setattr(registry, "save", save)
    registrations = [dict(facts_a, vi_path=a, source_file=source_a),
                     dict(facts_b, vi_path=b, source_file=source_b)]
    if failure != "none":
        with pytest.raises((OSError, ValueError)):
            registry.register_many(registrations, component_members=[a, b])
        assert registry._path.read_bytes() == before
        assert registry.all_entries() == []
        assert not registry.qualified_keys
        assert not ConversionRegistry(tmp_path, TargetLanguage.PYTHON).all_entries()
    else:
        records = registry.register_many(registrations, component_members=[a, b])
        assert len(records) == 2
        assert len(calls) == 1
        assert len(ConversionRegistry(tmp_path, TargetLanguage.PYTHON).all_entries()) == 2
    assert len(calls) == (0 if failure == "second_member" else 1)


@pytest.mark.parametrize('target', ['python', 'c'])
def test_prior_generator_contract_evidence_cannot_be_reused(tmp_path, target):
    from lv_trans.registry.hashing import GENERATOR_VERSION

    vi, source, registration, current = package(tmp_path, target)
    language = TargetLanguage.PYTHON if target == 'python' else TargetLanguage.C
    registry = ConversionRegistry(tmp_path, language)
    registry.register(vi, source, **registration)
    assert registry.check_freshness(vi, **current).eligible
    data = json.loads(registry._path.read_text(encoding='utf-8'))
    data['entries'][0]['generator_version'] = GENERATOR_VERSION - 1
    registry._path.write_text(json.dumps(data), encoding='utf-8')
    loaded = ConversionRegistry(tmp_path, language)
    freshness = loaded.check_freshness(vi, **current)
    assert not freshness.eligible
    assert 'generator_version_changed' in freshness.reasons
    assert not loaded.qualified_keys
    assert not sdk_from_registry(loaded).converted_python


def test_target_partition_reload_and_sdk_qualification(tmp_path):
    vi, source, registration, current = package(tmp_path)
    python = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    python.register(vi, source, **registration)
    assert python.check_freshness(vi, **current).eligible
    assert sdk_from_registry(python).converted_python
    before = python._path.read_bytes()
    vi, source, registration, current_c = package(tmp_path, "c")
    c = ConversionRegistry(tmp_path, TargetLanguage.C)
    c.register(vi, source, **registration)
    assert c.check_freshness(vi, **current_c).eligible
    assert not sdk_from_registry(c).converted_python
    assert python._path.read_bytes() == before
    reloaded = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert reloaded.get_by_path(vi) is not None
    assert not sdk_from_registry(reloaded).converted_python


@pytest.mark.parametrize("role", ["source", "ir", "extraction", "header", "report"])
def test_manifest_tampering_and_missing_header(tmp_path, role):
    vi, source, registration, current = package(tmp_path, "c")
    registry = ConversionRegistry(tmp_path, TargetLanguage.C)
    registry.register(vi, source, **registration)
    from pathlib import Path
    path = Path(registration["manifest"][role]["path"])
    path.write_text("tampered", encoding="utf-8")
    result = registry.check_freshness(vi, **current)
    assert not result.eligible
    assert "artifact_hash_changed" in result.reasons
    if role == "header":
        path.unlink()
        assert "artifact_header_missing" in registry.check_freshness(vi, **current).reasons


def test_exact_dependency_set_and_current_source(tmp_path):
    dep = canonical_path_key(tmp_path / "child.vi")
    vi, source, registration, current = package(tmp_path, deps={dep: sha256_text("dep")})
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    assert registry.check_freshness(vi, **current).eligible
    removed = dict(current, dep_keys=[], dep_hashes={})
    assert "dependency_removed" in registry.check_freshness(vi, **removed).reasons
    unknown = dict(current, dep_hashes=None)
    assert "dependency_proof_missing" in registry.check_freshness(vi, **unknown).reasons
    vi.write_bytes(b"changed")
    assert "source_changed" in registry.check_freshness(vi, **current).reasons


def test_legacy_migration_is_candidate_only_and_preserves_input(tmp_path):
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    rec = registry.register(vi, source)
    assert rec.candidate_only
    legacy = tmp_path / "conversion_registry.json"
    legacy.write_text(json.dumps({"version": 4, "entries": [asdict(rec)]}), encoding="utf-8")
    original = legacy.read_bytes()
    registry._path.unlink()
    migrated = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert migrated.get_by_path(vi).candidate_only
    assert not migrated.check_freshness(vi, **current).eligible
    migrated.save()
    assert legacy.read_bytes() == original
    assert migrated._path.exists()


@pytest.mark.parametrize("mutation", ["future", "missing_version", "bad_json", "missing_field", "missing_proof", "wrong_target", "wrong_output"])
def test_schema_rejection_and_diagnostics(tmp_path, mutation):
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    data = json.loads(registry._path.read_text(encoding="utf-8"))
    if mutation == "future":
        data["version"] = REGISTRY_SCHEMA_VERSION + 1
    elif mutation == "missing_version":
        del data["version"]
    elif mutation == "missing_field":
        del data["entries"][0]["manifest"]
    elif mutation == "missing_proof":
        data["entries"][0]["artifact"] = {}
    elif mutation == "wrong_target":
        data["target"] = "c"
    elif mutation == "wrong_output":
        data["output_key"] = "elsewhere"
    registry._path.write_text("{" if mutation == "bad_json" else json.dumps(data), encoding="utf-8")
    loaded = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert loaded.diagnostics
    assert not loaded.check_freshness(vi, **current).eligible
    if mutation in ("future", "missing_version", "bad_json", "wrong_target", "wrong_output"):
        original = registry._path.read_bytes()
        with pytest.raises(ValueError):
            loaded.save()
        assert registry._path.read_bytes() == original


def test_unknown_optional_field_and_atomic_failure(tmp_path, monkeypatch):
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    previous = registry.register(vi, source, **registration)
    data = json.loads(registry._path.read_text(encoding="utf-8"))
    data["entries"][0]["optional_future_note"] = "ignored"
    registry._path.write_text(json.dumps(data), encoding="utf-8")
    loaded = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert loaded.check_freshness(vi, **current).eligible
    before = registry._path.read_bytes()
    def fail(*args, **kwargs):
        raise OSError("publication interrupted")
    monkeypatch.setattr("lv_trans.registry.registry.atomic_write_text", fail)
    with pytest.raises(OSError):
        registry.register(vi, source, **registration)
    assert registry.get_by_path(vi) is previous
    assert registry._path.read_bytes() == before


@pytest.mark.parametrize("field,value", [("semantic_state", "unknown"), ("generation_policy", 1),
    ("ir_file", []), ("generator_version", True), ("dep_hashes", {"bad": []}),
    ("manifest", {"header": "bad"}), ("source_identity", {"size": True}),
    ("artifact", {"target": "python", "generated": True})])
def test_malformed_current_fields_fail_closed(tmp_path, field, value):
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    data = json.loads(registry._path.read_text(encoding="utf-8"))
    data["entries"][0][field] = value
    registry._path.write_text(json.dumps(data), encoding="utf-8")
    loaded = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert loaded.diagnostics
    assert not loaded.check_freshness(vi, **current).eligible


def test_incomplete_current_proof_stays_candidate(tmp_path):
    vi, source, registration, current = package(tmp_path)
    registration["artifact"].pop("runtime")
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    rec = registry.register(vi, source, **registration)
    assert rec.candidate_only
    assert not registry.check_freshness(vi, **current).eligible
    assert not sdk_from_registry(registry).converted_python


def test_registry_rejects_public_path_collision(tmp_path):
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    other = tmp_path / "other" / vi.name
    other.parent.mkdir()
    other.write_bytes(b"different")
    before = registry._path.read_bytes()
    with pytest.raises(ValueError, match="artifact_path_collision"):
        registry.register(other, source)
    assert registry._path.read_bytes() == before


def test_sdk_rechecks_source_after_qualification(tmp_path):
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    assert sdk_from_registry(registry).converted_python
    vi.write_bytes(b"changed")
    assert not sdk_from_registry(registry).converted_python
    assert not registry.qualified_keys


def test_c_cannot_publish_python_source_and_report_is_required(tmp_path):
    vi, source, registration, current = package(tmp_path, "c")
    registry = ConversionRegistry(tmp_path, TargetLanguage.C)
    registration["manifest"].pop("report")
    with pytest.raises(ValueError, match="manifest_report_missing"):
        registry.register(vi, source, **registration)
    assert registry.get_by_path(vi) is None
    assert not registry._path.exists()
    vi, source, registration, current = package(tmp_path, "c")
    python_source = source.with_suffix(".py")
    python_source.write_text("pass", encoding="utf-8")
    registration["artifact"]["source_file"] = str(python_source)
    registration["manifest"]["source"] = build_manifest("python", python_source)["source"]
    with pytest.raises(ValueError, match="artifact_target_mismatch"):
        registry.register(vi, python_source, **registration)
