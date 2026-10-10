"""Deterministic eligibility is not receipt issuance or publication authority."""
from dataclasses import fields, replace

import pytest

from lv_trans.delivery.contracts import (
    CheckStatus, ContractError, DeliveryStatus, OracleKind, Target,
)
from lv_trans.delivery.gate import GateChecks, evaluate_delivery
from test_delivery_contracts import (
    HASH, OTHER_HASH, make_candidate, make_evidence, make_material, make_policy,
    make_request, make_run, make_suite,
)


def passed_checks():
    return GateChecks(**{item.name: CheckStatus.PASSED for item in fields(GateChecks)
                         if item.name != "schema_version"})


def test_default_checks_and_legacy_success_never_allow():
    candidate, policy = make_candidate(), make_policy()
    decision = evaluate_delivery(make_request(), candidate, policy, GateChecks())
    assert decision.status is DeliveryStatus.BLOCKED
    assert "source_binding_unproven" in decision.reasons
    assert "evidence_untrusted" in decision.reasons
    with pytest.raises(ContractError):
        GateChecks.from_dict({"schema_version": 1, "succeeded": True,
                              "golden_passed": True, "mode": "dev", "force": True})


def test_all_required_facts_allow_candidate_but_never_publish():
    candidate, policy = make_candidate(), make_policy()
    decision = evaluate_delivery(make_request(), candidate, policy, passed_checks(), make_evidence())
    assert decision.status is DeliveryStatus.ALLOWED
    assert decision.reasons == ()
    assert decision.receipt_id == "receipt"
    assert decision.evidence_core_hash == HASH
    assert decision.evidence_reused is False
    assert decision.status is not DeliveryStatus.PUBLISHED


@pytest.mark.parametrize("field", [item.name for item in fields(GateChecks)
                                 if item.name != "schema_version"])
@pytest.mark.parametrize("status", [CheckStatus.FAILED, CheckStatus.NOT_RUN,
                                   CheckStatus.NOT_VERIFIED, CheckStatus.SKIPPED,
                                   CheckStatus.NOT_APPLICABLE])
def test_every_required_check_is_exact_passed(field, status):
    checks = replace(passed_checks(), **{field: status})
    decision = evaluate_delivery(make_request(), make_candidate(), make_policy(),
                                 checks, make_evidence())
    assert decision.status is DeliveryStatus.BLOCKED
    assert decision.reasons


@pytest.mark.parametrize("value", [True, 1, "passed", "success", "complete", "succeeded"])
def test_host_check_construction_does_not_coerce_status(value):
    with pytest.raises(ContractError):
        GateChecks(source_binding=value)


def test_wire_only_accepts_exact_check_enum_values():
    payload = passed_checks().to_dict()
    assert GateChecks.from_dict(payload) == passed_checks()
    for value in (True, "success", "complete", "succeeded", "timeout"):
        payload["source_binding"] = value
        with pytest.raises(ContractError):
            GateChecks.from_dict(payload)


def test_parse_only_has_no_delivery_even_with_failed_or_absent_checks():
    request = make_request(requested=False)
    decision = evaluate_delivery(request, make_candidate(), make_policy(), GateChecks())
    assert decision.status is DeliveryStatus.NOT_REQUESTED
    assert decision.reasons == ()
    assert not decision.receipt_id


def test_cancellation_wins_eligibility_and_does_not_issue_receipt():
    request = make_request(canceled=True)
    decision = evaluate_delivery(request, make_candidate(), make_policy(), passed_checks(), make_evidence())
    assert decision.status is DeliveryStatus.CANCELED
    assert decision.reasons == ("canceled",)
    assert not decision.receipt_id


@pytest.mark.parametrize("field", ["target", "scope", "component_id", "bundle_hash",
                                   "policy_hash", "validation_key", "material"])
def test_request_candidate_policy_and_evidence_bindings_exact(field):
    request = make_request()
    if field == "target":
        changes = {field: Target.C}
    elif field == "scope":
        from lv_trans.delivery.contracts import DeliveryScope
        changes = {field: DeliveryScope.PROJECT}
    elif field == "component_id":
        changes = {field: "other-component"}
    elif field == "material":
        changes = {field: make_material(ir_hash=OTHER_HASH)}
    else:
        changes = {field: OTHER_HASH}
    decision = evaluate_delivery(replace(request, **changes), make_candidate(), make_policy(),
                                 passed_checks(), make_evidence())
    assert decision.status is DeliveryStatus.BLOCKED
    assert decision.reasons


def test_passed_guest_flags_without_evidence_record_never_allow():
    decision = evaluate_delivery(make_request(), make_candidate(), make_policy(), passed_checks())
    assert decision.status is DeliveryStatus.BLOCKED
    assert "evidence_missing" in decision.reasons
    with pytest.raises(ContractError):
        evaluate_delivery(make_request(), make_candidate(), make_policy(), passed_checks(),
                          {"allowed": True, "passed": True, "host_issued": True})


@pytest.mark.parametrize("changes", [
    {"completed_case_ids": ()}, {"completed_case_ids": ("unplanned",)},
    {"invoked_entrypoints": ()}, {"invoked_entrypoints": ("other.function",)},
    {"assertion_count": 0}, {"comparison": CheckStatus.NOT_VERIFIED},
    {"cleanup": CheckStatus.NOT_RUN}, {"build": CheckStatus.SKIPPED},
    {"exit_code": 1}, {"timed_out": True}, {"canceled": True},
    {"runner_qualification_hash": OTHER_HASH}, {"environment_hash": OTHER_HASH},
    {"validation_key": OTHER_HASH}, {"bundle_hash": OTHER_HASH},
])
def test_evidence_record_content_is_checked_not_just_host_passed(changes):
    decision = evaluate_delivery(make_request(), make_candidate(), make_policy(), passed_checks(),
                                 make_evidence(**changes))
    assert decision.status is DeliveryStatus.BLOCKED
    assert decision.reasons


def test_empty_suite_and_nonindependent_oracle_block():
    for suite in (replace(make_suite(), case_ids=()),
                  replace(make_suite(), oracle_kind=OracleKind.MODEL_GENERATED)):
        evidence = make_evidence(suite=suite)
        decision = evaluate_delivery(make_request(), make_candidate(), make_policy(),
                                     passed_checks(), evidence)
        assert decision.status is DeliveryStatus.BLOCKED


def test_suite_must_match_source_interface_and_support_profile():
    for changes in ({"source_snapshot_id": "old"}, {"interface_hash": OTHER_HASH},
                    {"support_profile": "unsupported-profile"}):
        decision = evaluate_delivery(make_request(), make_candidate(), make_policy(), passed_checks(),
            make_evidence(suite=replace(make_suite(), **changes)))
        assert decision.status is DeliveryStatus.BLOCKED
        assert "test_spec_mismatch" in decision.reasons


def test_equivalent_historical_execution_reuses_audit_not_request_authorization():
    request = make_request(run=make_run(run_id="new-run", attempt_id="new-attempt"))
    evidence = make_evidence()
    decision = evaluate_delivery(request, make_candidate(), make_policy(), passed_checks(), evidence)
    assert decision.status is DeliveryStatus.ALLOWED
    assert decision.evidence_reused is True
    assert decision.request.run.run_id == "new-run"
    assert evidence.original_run.run_id == "run"
    assert evidence.started_at == "2026-10-09T22:45:00+08:00"
    blocked = evaluate_delivery(request, make_candidate(), make_policy(),
                                replace(passed_checks(), authorization=CheckStatus.NOT_VERIFIED), evidence)
    assert blocked.status is DeliveryStatus.BLOCKED


def test_fresh_execution_policy_rejects_previous_attempt():
    policy = make_policy(require_fresh_execution=True)
    request = make_request(policy=policy, run=make_run(attempt_id="next"))
    evidence = make_evidence(policy=policy)
    decision = evaluate_delivery(request, make_candidate(), policy, passed_checks(), evidence)
    assert decision.status is DeliveryStatus.BLOCKED
    assert "fresh_execution_required" in decision.reasons


@pytest.mark.parametrize("changes", [
    {"required_categories": ()}, {"entrypoints": ()},
    {"oracle_kind": OracleKind.BASELINE_GENERATED},
    {"oracle_kind": OracleKind.CROSS_TARGET_AGREEMENT},
])
def test_unqualified_suite_cannot_be_saved_by_host_passed_flags(changes):
    evidence = make_evidence(suite=replace(make_suite(), **changes))
    decision = evaluate_delivery(make_request(), make_candidate(), make_policy(),
                                 passed_checks(), evidence)
    assert decision.status is DeliveryStatus.BLOCKED
    assert not decision.receipt_id
    assert decision.evidence_core_hash is None


@pytest.mark.parametrize("changes", [{"scope": "bad"}, {"component_id": "other"},
                                      {"material": make_material(dependency_hash=OTHER_HASH)}])
def test_evidence_other_component_or_dependency_is_not_reusable(changes):
    if changes.get("scope") == "bad":
        from lv_trans.delivery.contracts import DeliveryScope
        changes = {"scope": DeliveryScope.PROJECT}
    decision = evaluate_delivery(make_request(), make_candidate(), make_policy(),
                                 passed_checks(), make_evidence(**changes))
    assert decision.status is DeliveryStatus.BLOCKED
    assert "evidence_binding_mismatch" in decision.reasons


def test_case_order_and_current_generation_are_not_silently_coerced():
    suite = replace(make_suite(), case_ids=("first", "second"))
    evidence = make_evidence(suite=suite, completed_case_ids=("second", "first"))
    decision = evaluate_delivery(make_request(), make_candidate(), make_policy(),
                                 passed_checks(), evidence)
    assert decision.status is DeliveryStatus.BLOCKED
    assert "test_cases_incomplete_or_unplanned" in decision.reasons
    request = make_request(run=make_run(generation=2))
    blocked = evaluate_delivery(request, make_candidate(), make_policy(),
                                replace(passed_checks(), run_current=CheckStatus.FAILED),
                                make_evidence())
    assert blocked.status is DeliveryStatus.BLOCKED
    assert "run_not_current" in blocked.reasons


def test_targets_are_independent_and_c_requires_actual_build():
    c_candidate, c_policy = make_candidate(Target.C), make_policy(Target.C)
    c_request = make_request(c_candidate, c_policy)
    c_evidence = make_evidence(c_candidate, c_policy)
    allowed = evaluate_delivery(c_request, c_candidate, c_policy, passed_checks(), c_evidence)
    assert allowed.status is DeliveryStatus.ALLOWED
    blocked = evaluate_delivery(c_request, c_candidate, c_policy, passed_checks(),
                                replace(c_evidence, build=CheckStatus.NOT_VERIFIED))
    assert blocked.status is DeliveryStatus.BLOCKED
    python = evaluate_delivery(make_request(), make_candidate(), make_policy(),
                               passed_checks(), make_evidence())
    assert python.status is DeliveryStatus.ALLOWED
