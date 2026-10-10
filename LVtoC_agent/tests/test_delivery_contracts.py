"""Strict delivery data contracts; these fixtures never issue production proof."""
from dataclasses import FrozenInstanceError, replace
import json

import pytest

from lv_trans.delivery.contracts import (
    BindingStatus, BundleFile, CandidateBundle, CheckStatus, ContractError,
    DeliveryDecision, DeliveryPolicy, DeliveryRequest, DeliveryScope, DeliveryStatus,
    FileRole, FrozenBundle, MaterialIdentity, OracleKind, PublishedBundle, PublishIntent,
    ResourceLimits, RunIdentity, SourceBindingProof, Target, TestSpec as SuiteSpec,
    ValidationEvidence,
)
from lv_trans.registry.hashing import stable_json_hash


HASH = "a" * 64
OTHER_HASH = "b" * 64
NOW = "2026-10-09T22:45:00+08:00"
LATER = "2026-10-09T22:45:01+08:00"


def make_run(**changes):
    return RunIdentity(**dict({"run_id": "run", "attempt_id": "attempt",
                              "generation": 1, "cancel_epoch": 0}, **changes))


def make_material(**changes):
    fields = dict(source_snapshot_id="snapshot", source_binding_hash=HASH,
                  extraction_hash=HASH, interface_hash=HASH, ir_hash=HASH,
                  semantic_hash=HASH, operation_ledger_hash=HASH,
                  dependency_hash=HASH, graph_hash=HASH)
    return MaterialIdentity(**dict(fields, **changes))


def make_policy(target=Target.PYTHON, **changes):
    return DeliveryPolicy(**dict(dict(target=target, scope=DeliveryScope.VI,
        standards_profile="python38-v1" if target is Target.PYTHON else "c11-v1",
        support_profile="pure-static-v1", runner_qualification_hash=HASH,
        environment_hash=HASH, policy_version="1", require_fresh_execution=False,
        limits=ResourceLimits()), **changes))


def make_candidate(target=Target.PYTHON):
    suffix = ".py" if target is Target.PYTHON else ".c"
    files = [BundleFile(FileRole.SOURCE, "module" + suffix, HASH, 32)]
    if target is Target.C:
        files.append(BundleFile(FileRole.HEADER, "module.h", OTHER_HASH, 16))
    return CandidateBundle(target, DeliveryScope.VI, "component", make_material(), tuple(files))


def make_request(candidate=None, policy=None, **changes):
    candidate = candidate or make_candidate()
    policy = policy or make_policy(candidate.target)
    return DeliveryRequest(**dict(dict(run=make_run(), target=candidate.target,
        scope=candidate.scope, component_id=candidate.component_id,
        material=candidate.material, bundle_hash=candidate.bundle_hash,
        policy_hash=policy.policy_hash, validation_key=HASH, requested=True,
        canceled=False), **changes))


def make_suite():
    return SuiteSpec(suite_id="suite", suite_version="1", cases_hash=HASH,
        source_snapshot_id="snapshot", interface_hash=HASH,
        oracle_kind=OracleKind.REVIEWED_REFERENCE, oracle_hash=HASH,
        oracle_version="review-1", comparator_hash=HASH, harness_hash=HASH,
        support_profile="pure-static-v1", entrypoints=("module.convert",),
        case_ids=("normal",), required_categories=("normal",), seed=0)


def make_evidence(candidate=None, policy=None, **changes):
    candidate = candidate or make_candidate()
    policy = policy or make_policy(candidate.target)
    suite = make_suite()
    return ValidationEvidence(**dict(dict(original_run=make_run(), target=candidate.target,
        scope=candidate.scope, component_id=candidate.component_id,
        material=candidate.material, bundle_hash=candidate.bundle_hash,
        policy_hash=policy.policy_hash, validation_key=HASH, suite=suite,
        runner_qualification_hash=policy.runner_qualification_hash,
        environment_hash=policy.environment_hash, receipt_id="receipt",
        evidence_core_hash=HASH, started_at=NOW, ended_at=LATER,
        duration_seconds=1.0, completed_case_ids=("normal",),
        invoked_entrypoints=("module.convert",), assertion_count=1,
        comparison=CheckStatus.PASSED, cleanup=CheckStatus.PASSED,
        build=CheckStatus.PASSED, exit_code=0, timed_out=False,
        canceled=False), **changes))


def make_binding():
    return SourceBindingProof(source_snapshot_id="snapshot", canonical_path="d:/example/main.vi",
        context_hash=HASH, disk_hash=HASH, disk_size=10, disk_mtime_ns=1,
        protocol="saved-snapshot-v1", implementation_qualification_hash=HASH,
        memory_object_id="memory-object", memory_revision="revision",
        unsaved_changes=False, stable_capture=True, same_version=True,
        interface_hash=HASH, content_hash=HASH, operation_inventory_hash=HASH,
        host_record_id="host-record", status=BindingStatus.VERIFIED)


def test_roundtrip_all_contract_boundaries():
    candidate, policy = make_candidate(), make_policy()
    request, evidence = make_request(candidate, policy), make_evidence(candidate, policy)
    frozen = FrozenBundle(candidate, "frozen-reference")
    decision = DeliveryDecision(request, DeliveryStatus.BLOCKED, ("missing_tests",))
    intent = PublishIntent(request, frozen, "intent")
    published = PublishedBundle(request, frozen, "published", "receipt", HASH, 1, NOW)
    for obj in (make_run(), make_material(), ResourceLimits(), make_binding(), policy,
                make_suite(), candidate, frozen, request, evidence, decision, intent, published):
        loaded = type(obj).from_dict(json.loads(json.dumps(obj.to_dict())))
        assert loaded == obj
        assert loaded.schema_version == 1


@pytest.mark.parametrize("value", [True, 0, -1, 1.0, "1", None])
def test_generation_requires_positive_exact_integer(value):
    with pytest.raises(ContractError):
        make_run(generation=value)


@pytest.mark.parametrize("changes", [
    {"schema_version": 2}, {"schema_version": True}, {"allowed": True},
    {"token": "never-accepted"}, {"target": "javascript"}, {"scope": "unknown"},
])
def test_wire_unknown_fields_versions_and_enums_rejected(changes):
    payload = make_request().to_dict()
    payload.update(changes)
    with pytest.raises(ContractError):
        DeliveryRequest.from_dict(payload)


def test_nested_schema_and_required_fields_cannot_be_omitted():
    payload = make_request().to_dict()
    del payload["run"]["schema_version"]
    with pytest.raises(ContractError):
        DeliveryRequest.from_dict(payload)
    payload = make_request().to_dict()
    del payload["bundle_hash"]
    with pytest.raises(ContractError):
        DeliveryRequest.from_dict(payload)


@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf"), "120"])
def test_resource_limits_reject_disabled_or_unbounded_deadlines(value):
    with pytest.raises(ContractError):
        ResourceLimits(timeout_seconds=value)


@pytest.mark.parametrize("field", ["memory_bytes", "process_count", "output_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.2])
def test_resource_counts_require_positive_exact_integer(field, value):
    with pytest.raises(ContractError):
        ResourceLimits(**{field: value})


@pytest.mark.parametrize("path", ["../module.py", "/module.py", "d:/module.py",
    "folder\\module.py", "a/../module.py", "a//module.py", "./module.py", "a/./module.py"])
def test_bundle_paths_are_normalized_relative_paths(path):
    with pytest.raises(ContractError):
        BundleFile(FileRole.SOURCE, path, HASH, 1)


def test_bundle_identity_is_manifest_hash_not_json_hash_of_source():
    candidate = make_candidate()
    expected = {"target": "python", "files": [item.to_dict() for item in candidate.files]}
    assert candidate.bundle_hash == stable_json_hash(expected)
    changed = replace(candidate, files=(replace(candidate.files[0], sha256=OTHER_HASH),))
    assert changed.bundle_hash != candidate.bundle_hash
    with pytest.raises(ContractError):
        replace(candidate, files=candidate.files + candidate.files)
    with pytest.raises(ContractError):
        replace(candidate, files=())
    with pytest.raises(ContractError):
        replace(candidate, target=Target.C)


@pytest.mark.parametrize("digest", ["", "A" * 64, "a" * 63, "g" * 64, 7])
def test_hashes_are_exact_lowercase_sha256(digest):
    with pytest.raises(ContractError):
        make_material(ir_hash=digest)


def test_verified_binding_requires_explicit_same_saved_stable_version():
    binding = make_binding()
    for changes in ({"unsaved_changes": True}, {"unsaved_changes": None},
                    {"stable_capture": False}, {"same_version": False},
                    {"memory_revision": ""}, {"host_record_id": ""}):
        with pytest.raises(ContractError):
            replace(binding, **changes)
    unproven = replace(binding, status=BindingStatus.UNPROVEN, unsaved_changes=None,
                       stable_capture=None, same_version=None)
    assert SourceBindingProof.from_dict(unproven.to_dict()) == unproven


def test_immutable_objects_have_no_mutable_collection_aliases():
    candidate = make_candidate()
    payload = candidate.to_dict()
    payload["files"][0]["sha256"] = OTHER_HASH
    assert candidate.files[0].sha256 == HASH
    with pytest.raises(FrozenInstanceError):
        candidate.component_id = "new"
    with pytest.raises(ContractError):
        replace(candidate, files=list(candidate.files))


def test_evidence_audit_times_are_aware_ordered_and_finite():
    for changes in ({"started_at": "2026-10-09T22:45:00"},
                    {"ended_at": "2026-10-09T22:44:59+08:00"},
                    {"duration_seconds": float("nan")}, {"assertion_count": True}):
        with pytest.raises(ContractError):
            make_evidence(**changes)


def test_utc_wire_times_are_compatible_with_python38():
    evidence = make_evidence(started_at="2026-10-09T22:45:00Z",
                             ended_at="2026-10-09T22:45:01Z")
    assert ValidationEvidence.from_dict(evidence.to_dict()) == evidence


def test_duplicate_case_and_entrypoint_ids_rejected():
    suite = make_suite()
    for changes in ({"case_ids": ("normal", "normal")},
                    {"entrypoints": ("module.convert", "module.convert")},
                    {"seed": True}):
        with pytest.raises(ContractError):
            replace(suite, **changes)


def test_decision_cannot_claim_published_or_allow_without_evidence():
    with pytest.raises(ContractError):
        DeliveryDecision(make_request(), DeliveryStatus.PUBLISHED)
    with pytest.raises(ContractError):
        DeliveryDecision(make_request(), DeliveryStatus.ALLOWED)
    decision = DeliveryDecision(make_request(), DeliveryStatus.ALLOWED,
                                receipt_id="receipt", evidence_core_hash=HASH)
    assert decision.status is DeliveryStatus.ALLOWED
    assert not hasattr(decision, "publish")


@pytest.mark.parametrize("path", ["CON.py", "folder/AUX.h", "nul.txt", "COM1.py",
    "module.py.", "module.py ", "folder./module.py", "a|b.py", "a?.py", "a*.py"])
def test_bundle_paths_reject_windows_aliases_and_reserved_names(path):
    with pytest.raises(ContractError):
        BundleFile(FileRole.SOURCE, path, HASH, 1)


def test_manifest_and_policy_identity_are_stable_and_sensitive():
    candidate = make_candidate(Target.C)
    assert replace(candidate, files=tuple(reversed(candidate.files))).bundle_hash == candidate.bundle_hash
    for changes in ({"size": 99}, {"relative_path": "renamed.c"}, {"sha256": OTHER_HASH}):
        changed = replace(candidate, files=(replace(candidate.files[0], **changes), candidate.files[1]))
        assert changed.bundle_hash != candidate.bundle_hash
    policy = make_policy()
    assert replace(policy, limits=replace(policy.limits, memory_bytes=1024)).policy_hash != policy.policy_hash
    assert replace(policy, require_fresh_execution=True).policy_hash != policy.policy_hash


def test_oversized_numeric_wire_value_is_a_contract_error():
    with pytest.raises(ContractError):
        ResourceLimits.from_dict({"schema_version": 1, "timeout_seconds": 10 ** 1000})


def test_wire_missing_schema_and_mutable_nested_values_are_rejected():
    for obj in (make_request(), make_evidence(), make_policy(), make_suite()):
        payload = obj.to_dict()
        del payload["schema_version"]
        with pytest.raises(ContractError):
            type(obj).from_dict(payload)
    with pytest.raises(ContractError):
        replace(make_evidence(), material=make_material().to_dict())
    with pytest.raises(ContractError):
        replace(make_suite(), case_ids=["normal"])


def test_prepared_intent_cannot_mismatch_bundle_or_claim_commit():
    candidate = make_candidate()
    with pytest.raises(ContractError):
        PublishIntent(make_request(bundle_hash=OTHER_HASH), FrozenBundle(candidate, "frozen"), "intent")
    payload = PublishIntent(make_request(), FrozenBundle(candidate, "frozen"), "intent").to_dict()
    payload["state"] = "committed"
    with pytest.raises(ContractError):
        PublishIntent.from_dict(payload)
