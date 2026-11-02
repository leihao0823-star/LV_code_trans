"""Strict target registry migration, evidence and atomic publication."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from lv_trans.batch.freshness import SourceIdentity, build_manifest, make_extraction_record
from lv_trans.bridge.agent import TargetLanguage
from lv_trans.registry.hashing import REGISTRY_SCHEMA_VERSION, canonical_path_key, sha256_text
from lv_trans.registry.registry import ConversionRegistry
from lv_trans.registry.sdk_bridge import sdk_from_registry


@pytest.mark.parametrize('failure', ['earlier_source', 'cancel_before_replace', 'revoked', 'quality_blocked'])
def test_component_final_admission_keeps_prior_registry(tmp_path, monkeypatch, failure):
    from lv_trans.application.context import AdmissionRejected, ExecutionContext, TaskLedger
    from lv_trans.common import atomic

    left, right = tmp_path / 'left', tmp_path / 'right'
    left.mkdir()
    right.mkdir()
    a, source_a, facts_a, _ = package(left, name='a')
    b, source_b, facts_b, _ = package(right, name='b')
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.save()
    before = registry._path.read_bytes()
    context = ExecutionContext(TaskLedger('component-final-admission'))
    register = ConversionRegistry.register

    def stage(self, **values):
        record = register(self, **values)
        if values['vi_path'] == b:
            if failure == 'earlier_source':
                source_a.write_text('changed after first member check', encoding='utf-8')
            elif failure == 'revoked':
                self.qualified_keys.discard(canonical_path_key(a))
        return record

    monkeypatch.setattr(ConversionRegistry, 'register', stage)
    if failure == 'quality_blocked':
        facts_a['artifact']['code_review'] = {'blocked': True}
    if failure == 'cancel_before_replace':
        fsync = atomic.os.fsync
        def cancel(fd):
            fsync(fd)
            context.cancel()
        monkeypatch.setattr(atomic.os, 'fsync', cancel)
    with pytest.raises(AdmissionRejected if failure == 'cancel_before_replace' else ValueError):
        registry.register_many([dict(facts_a, vi_path=a, source_file=source_a),
                                dict(facts_b, vi_path=b, source_file=source_b)],
                               component_members=[a, b], context=context)
    assert registry._path.read_bytes() == before
    assert registry.all_entries() == [] and not registry.qualified_keys
    assert list(registry._path.parent.glob('.*.tmp')) == []


@pytest.mark.parametrize('failure', ['none', 'replace', 'independent', 'cancel_after_replace', 'after_save'])
def test_component_sdk_joins_final_registry_commit(tmp_path, monkeypatch, failure):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.application import producer_materials as values
    from lv_trans.common import atomic
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.component import ComponentEffects

    vi, source, facts, _ = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.save()
    disk_before = registry._path.read_bytes()
    sdk = SDKLibrary()
    sdk.enums['original'] = {'value': 1}
    sdk.add_converted_vi(str(vi), {}, 'old candidate')
    other = str(tmp_path / 'other.vi')
    sdk.add_converted_vi(other, {}, 'keep')
    other_key = str(Path(other).resolve()).lower()
    previous_other = sdk.converted_functions[other_key]
    context = ExecutionContext(TaskLedger('component-sdk'))
    effects = ComponentEffects(sdk, context, [vi])
    before = values._capture(sdk)
    effects.working.enums['new'] = {'value': 2}
    effects.working.add_converted_vi(str(vi), {}, 'unreviewed retry text')
    events = []
    effects.observe_commit(events.append)
    replace = atomic.os.replace
    def replace_file(left, right):
        assert values._capture(sdk) == before
        if failure == 'replace':
            raise OSError('injected replace failure')
        replace(left, right)
        if failure == 'cancel_after_replace':
            context.cancel()
    monkeypatch.setattr(atomic.os, 'replace', replace_file)
    if failure == 'independent':
        fsync = atomic.os.fsync
        def change(fd):
            fsync(fd)
            sdk.add_converted_vi(str(vi), {}, 'independent replacement')
        monkeypatch.setattr(atomic.os, 'fsync', change)
    if failure == 'after_save':
        save = registry.save
        def saved_then_error():
            save()
            raise OSError('injected observer error after committed save')
        monkeypatch.setattr(registry, 'save', saved_then_error)
    try:
        if failure in ('replace', 'independent', 'after_save'):
            with pytest.raises((OSError, ValueError)):
                registry.register_many([dict(facts, vi_path=vi, source_file=source)],
                    component_members=[vi], context=context, component_effects=effects)
        else:
            registry.register_many([dict(facts, vi_path=vi, source_file=source)],
                component_members=[vi], context=context, component_effects=effects)
    finally:
        effects.close()
    committed = failure in ('none', 'cancel_after_replace', 'after_save')
    assert effects.committed is committed and events == [committed]
    assert sdk.converted_functions[other_key] is previous_other
    if committed:
        assert sdk.converted_python[str(vi.resolve()).lower()] == source.read_text(encoding='utf-8')
        assert sdk.enums['new'] == {'value': 2}
        assert len(registry.all_entries()) == 1 and registry.qualified_keys
        assert len(ConversionRegistry(tmp_path, TargetLanguage.PYTHON).all_entries()) == 1
    else:
        assert registry._path.read_bytes() == disk_before
        assert not registry.all_entries() and not registry.qualified_keys
        assert 'new' not in sdk.enums
        if failure == 'independent':
            assert sdk.converted_python[str(vi.resolve()).lower()] == 'independent replacement'
        else:
            assert values._capture(sdk) == before


@pytest.mark.parametrize('independent', [False, True])
def test_component_projection_retires_only_its_own_committed_effect(tmp_path, independent):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.component import ComponentEffects
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry

    vi, source, facts, _ = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    sdk = SDKLibrary()
    context = ExecutionContext(TaskLedger('component-projection'))
    effects = ComponentEffects(sdk, context, [vi])
    effects.working.add_converted_vi(str(vi), {}, 'unreviewed candidate')
    registry.register_many([dict(facts, vi_path=vi, source_file=source)],
        component_members=[vi], context=context, component_effects=effects)
    effects.close()
    key = str(vi.resolve()).lower()
    assert sdk.converted_python[key] == source.read_text(encoding='utf-8')
    if independent:
        sdk.add_converted_vi(str(vi), {}, 'independent replacement')
    registry.qualified_keys.clear()
    sync_sdk_from_registry(sdk, registry)
    if independent:
        assert sdk.converted_python[key] == 'independent replacement'
    else:
        assert key not in sdk.converted_python and key not in sdk.subvi_signatures


@pytest.mark.parametrize('converted_write', [False, True])
def test_c_candidate_keeps_existing_python_projection_owner(tmp_path, converted_write):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.application import producer_materials as values
    from lv_trans.sdk.component import ComponentEffects
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry
    vi, source, facts, _ = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **facts)
    sdk = sdk_from_registry(registry)
    before = values._capture(sdk)
    context = ExecutionContext(TaskLedger('c-candidate'))
    effects = ComponentEffects(sdk, context, [vi])
    key = str(vi.resolve()).lower()
    if converted_write:
        effects.working.add_converted_vi(str(vi), {}, 'unreviewed Python in C candidate')
        with pytest.raises(ValueError, match='c_candidate_python_implementation_changed'):
            effects.commit_local(lambda: None, python_implementation=False)
    else:
        effects.working.add_converted_signature(str(vi), {'params': [], 'returns': [],
                                                        'target_abis': {'c': 'candidate'}})
        effects.commit_local(lambda: None, python_implementation=False)
    effects.close()
    assert values._capture(sdk) == before
    registry.qualified_keys.clear()
    sync_sdk_from_registry(sdk, registry)
    assert key not in sdk.converted_python and key not in sdk.subvi_signatures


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


@pytest.mark.parametrize("change", ["source", "revoked", "removed", "reload", "read_error"])
def test_sdk_repeated_sync_retires_owned_implementation(tmp_path, monkeypatch, change):
    from lv_trans.registry import sdk_bridge

    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = sdk_from_registry(registry)
    key = str(vi.resolve()).lower()
    assert sdk.converted_python[key] == "pass\n"
    assert key in sdk.subvi_signatures
    if change == "source":
        vi.write_bytes(b"changed")
    elif change == "revoked":
        registry.qualified_keys.clear()
    elif change == "removed":
        registry._by_path.clear()
    elif change == "reload":
        registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    else:
        def fail(*args):
            raise OSError("injected read failure")
        monkeypatch.setattr(sdk_bridge, "_read_bound_text", fail)
    sdk_bridge.sync_sdk_from_registry(sdk, registry)
    assert key not in sdk.converted_python
    assert key not in sdk.subvi_signatures
    if change == "removed":
        assert sdk.get_converted_function(str(vi)) is None
    else:
        assert "target_abis" not in sdk.get_converted_function(str(vi))
    # A second rejection must not resurrect the old implementation or signature.
    sdk_bridge.sync_sdk_from_registry(sdk, registry)
    assert key not in sdk.converted_python
    assert key not in sdk.subvi_signatures


@pytest.mark.parametrize("qualified", [False, True])
@pytest.mark.parametrize("same_code", [False, True])
def test_sdk_repeated_sync_preserves_independent_replacement(tmp_path, qualified, same_code):
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry

    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = sdk_from_registry(registry)
    key = str(vi.resolve()).lower()
    own = {"params": [{"name": "x", "type": "int"}], "returns": []}
    code = sdk.converted_python[key] if same_code else "def fresh(x): return x\n"
    sdk.add_converted_vi(str(vi), own, code)
    signature = sdk.subvi_signatures[key]
    if not qualified:
        registry.qualified_keys.clear()
    sync_sdk_from_registry(sdk, registry)
    assert sdk.converted_functions[key] is own
    assert sdk.converted_python[key] is code
    assert sdk.subvi_signatures[key] is signature


def test_sdk_repeated_sync_replaces_metadata_and_implementation_together(tmp_path):
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry

    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = sdk_from_registry(registry)
    key = str(vi.resolve()).lower()
    source.write_text("def second(): return 2\n", encoding="utf-8")
    registration["manifest"]["source"] = build_manifest("python", source)["source"]
    registry.register(vi, source, **registration)
    registry.get_by_path(vi).function_name = "second"
    sync_sdk_from_registry(sdk, registry)
    assert sdk.converted_python[key] == "def second(): return 2\n"
    assert sdk.get_converted_function(str(vi))["function_name"] == "second"


@pytest.mark.parametrize("edit", ["delete", "replace", "mutate"])
def test_sdk_partial_metadata_edit_does_not_transfer_implementation(tmp_path, edit):
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry

    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = sdk_from_registry(registry)
    key = str(vi.resolve()).lower()
    if edit == "delete":
        del sdk.converted_functions[key]
    elif edit == "replace":
        sdk.converted_functions[key] = {"vi_name": "independent metadata only"}
    else:
        sdk.converted_functions[key]["vi_name"] = "changed in place"
    registry.qualified_keys.clear()
    sync_sdk_from_registry(sdk, registry)
    sync_sdk_from_registry(sdk, registry)
    assert key not in sdk.converted_python
    assert key not in sdk.subvi_signatures


def test_sdk_projection_tracking_does_not_keep_library_alive(tmp_path):
    import gc
    import weakref
    from lv_trans.registry.sdk_bridge import _PROJECTIONS
    from lv_trans.sdk.library import _CONVERTED_WRITES

    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = sdk_from_registry(registry)
    identity, reference = id(sdk), weakref.ref(sdk)
    assert identity in _PROJECTIONS and identity in _CONVERTED_WRITES
    del sdk
    gc.collect()
    assert reference() is None
    assert identity not in _PROJECTIONS and identity not in _CONVERTED_WRITES


@pytest.mark.parametrize("qualified", [False, True])
def test_sdk_failed_independent_registration_is_atomic_before_resync(tmp_path, monkeypatch, qualified):
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.library import _converted_write

    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = sdk_from_registry(registry)
    key = str(vi.resolve()).lower()
    tables = (sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures)
    previous = tuple(table[key] for table in tables)
    token = _converted_write(sdk, key)
    failure = KeyboardInterrupt("injected signature failure")

    def fail(self, *args):
        self.subvi_signatures[key] = "partial"
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(SDKLibrary, "_store_converted_signature", fail)
        with pytest.raises(KeyboardInterrupt) as caught:
            sdk.add_converted_vi(str(vi), {"params": [], "returns": []}, "partial code")
    assert caught.value is failure
    assert all(table[key] is value for table, value in zip(tables, previous))
    assert _converted_write(sdk, key) is token
    if not qualified:
        registry.qualified_keys.clear()
    sync_sdk_from_registry(sdk, registry)
    if qualified:
        assert sdk.converted_python[key] == "pass\n"
    else:
        assert key not in sdk.converted_python and key not in sdk.subvi_signatures


def test_sdk_sync_failure_preserves_completed_nested_replacement(tmp_path, monkeypatch):
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry
    from lv_trans.sdk import SDKLibrary
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = SDKLibrary()
    key = str(vi.resolve()).lower()
    original = SDKLibrary._store_converted_signature
    nested = []
    independent = {'params': [], 'returns': [], 'vi_name': 'independent'}
    failure = RuntimeError('sync outer failed after independent commit')
    def fail(self, path, ir, canonical):
        if not nested:
            nested.append(True)
            self.add_converted_vi(path, independent, 'independent_code')
            raise failure
        return original(self, path, ir, canonical)
    with monkeypatch.context() as patch:
        patch.setattr(SDKLibrary, '_store_converted_signature', fail)
        with pytest.raises(RuntimeError) as caught:
            sync_sdk_from_registry(sdk, registry)
        assert caught.value is failure
    assert sdk.converted_functions[key] is independent
    assert sdk.converted_python[key] == 'independent_code'
    signature = sdk.subvi_signatures[key]
    registry.qualified_keys.clear()
    sync_sdk_from_registry(sdk, registry)
    assert sdk.converted_functions[key] is independent
    assert sdk.converted_python[key] == 'independent_code'
    assert sdk.subvi_signatures[key] is signature


def test_converted_proposal_detaches_triplet_and_is_idempotent(tmp_path):
    from lv_trans.sdk import SDKLibrary
    sdk = SDKLibrary()
    path = str(tmp_path / 'proposal.vi')
    key = path.lower()
    ir = {'params': [{'name': 'x', 'type': 'int'}], 'returns': []}
    proposal = sdk.prepare_converted_vi(path, ir, 'def proposal(x): return x', validate=lambda: None)
    ir['params'][0]['name'] = 'changed'
    assert not sdk.converted_functions and not sdk.converted_python
    assert not sdk.subvi_signatures
    assert proposal.commit()
    assert sdk.converted_functions[key]['params'][0]['name'] == 'x'
    assert sdk.subvi_signatures[key].params[0].name == 'x'
    before = tuple(table[key] for table in
                   (sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures))
    assert not proposal.commit()
    assert all(table[key] is value for table, value in zip(
        (sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures), before))


@pytest.mark.parametrize('change', ['replacement', 'edit', 'version'])
def test_converted_proposal_rejects_changed_precondition(tmp_path, monkeypatch, change):
    from lv_trans.sdk import SDKLibrary
    from lv_trans.registry import hashing
    sdk = SDKLibrary()
    path = str(tmp_path / 'proposal.vi')
    key = path.lower()
    sdk.add_converted_vi(path, {'params': [], 'returns': []}, 'old')
    proposal = sdk.prepare_converted_vi(path, {'params': [], 'returns': []}, 'new', validate=lambda: None)
    if change == 'replacement':
        sdk.add_converted_vi(path, sdk.converted_functions[key], 'old')
    elif change == 'edit':
        sdk.converted_functions[key]['edited'] = True
    else:
        monkeypatch.setattr(hashing, 'GENERATOR_VERSION', 'changed')
    before = tuple(table[key] for table in
                   (sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures))
    with pytest.raises(ValueError, match='converted_proposal'):
        proposal.commit()
    assert all(table[key] is value for table, value in zip(
        (sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures), before))


@pytest.mark.parametrize('independent', [False, True])
def test_converted_proposal_postcheck_failure_rolls_back_only_own_write(tmp_path, independent):
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.library import _converted_write
    sdk = SDKLibrary()
    path = str(tmp_path / 'proposal.vi')
    key = path.lower()
    original = {'params': [], 'returns': [], 'vi_name': 'old'}
    replacement = {'params': [], 'returns': [], 'vi_name': 'replacement'}
    sdk.add_converted_vi(path, original, 'old')
    token = _converted_write(sdk, key)
    signature = sdk.subvi_signatures[key]
    calls = []
    failure = RuntimeError('qualification withdrawn')
    def validate():
        calls.append(True)
        if len(calls) == 2:
            if independent:
                sdk.add_converted_vi(path, replacement, 'independent')
            raise failure
    proposal = sdk.prepare_converted_vi(path, {'params': [], 'returns': []}, 'new', validate=validate)
    with pytest.raises(RuntimeError) as caught:
        proposal.commit()
    assert caught.value is failure
    assert sdk.converted_functions[key] is (replacement if independent else original)
    assert sdk.converted_python[key] == ('independent' if independent else 'old')
    if not independent:
        assert sdk.subvi_signatures[key] is signature
        assert _converted_write(sdk, key) is token


def test_registry_converted_proposal_rejects_revocation_during_registration(tmp_path, monkeypatch):
    from lv_trans.sdk import SDKLibrary
    from lv_trans.registry.sdk_bridge import sync_sdk_from_registry
    vi, source, registration, current = package(tmp_path)
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    registry.register(vi, source, **registration)
    sdk = SDKLibrary()
    key = str(vi.resolve()).lower()
    original = SDKLibrary._store_converted_signature
    def withdraw(self, *args):
        original(self, *args)
        registry.qualified_keys.clear()
    with monkeypatch.context() as patch:
        patch.setattr(SDKLibrary, '_store_converted_signature', withdraw)
        sync_sdk_from_registry(sdk, registry)
    assert key not in sdk.converted_python
    assert key not in sdk.subvi_signatures
    assert 'target_abis' not in sdk.converted_functions[key]


def test_converted_proposal_preserves_replacement_before_writer_returns(tmp_path, monkeypatch):
    from lv_trans.sdk import SDKLibrary
    sdk = SDKLibrary()
    path = str(tmp_path / 'proposal.vi')
    key = path.lower()
    proposal = sdk.prepare_converted_vi(path, {'params': [], 'returns': []}, 'proposed',
                                       validate=lambda: None)
    original = SDKLibrary._add_converted_vi
    replacement = {'vi_name': 'independent', 'params': [], 'returns': []}
    def replace(self, path, ir, code, **kwargs):
        original(self, path, ir, code, **kwargs)
        if kwargs.get('_write_token') is not None:
            original(self, path, replacement, 'independent')
    with monkeypatch.context() as patch:
        patch.setattr(SDKLibrary, '_add_converted_vi', replace)
        with pytest.raises(ValueError, match='converted_proposal_effect_changed'):
            proposal.commit()
    assert sdk.converted_functions[key] is replacement
    assert sdk.converted_python[key] == 'independent'


@pytest.mark.parametrize('cancel_at', ['before', 'after', 'repeat'])
def test_converted_proposal_cancel_keeps_previous_or_committed_state(tmp_path, cancel_at):
    from lv_trans.sdk import SDKLibrary
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    context = ExecutionContext()
    sdk = SDKLibrary()
    path = str(tmp_path / 'proposal.vi')
    key = path.lower()
    calls = []
    def validate():
        calls.append(True)
        if cancel_at == 'after' and len(calls) == 2:
            context.cancel()
    proposal = sdk.prepare_converted_vi(path, {'params': [], 'returns': []}, 'proposed',
                                       validate=validate, context=context)
    if cancel_at == 'repeat':
        assert proposal.commit()
    if cancel_at in ('before', 'repeat'):
        context.cancel()
    with pytest.raises(AdmissionRejected):
        proposal.commit()
    assert (key in sdk.converted_functions) == (cancel_at == 'repeat')
    assert (key in sdk.converted_python) == (cancel_at == 'repeat')
    assert (key in sdk.subvi_signatures) == (cancel_at == 'repeat')
