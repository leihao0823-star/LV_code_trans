"""Pure eligibility over host assessments, never receipt issuance or publishing.

Only a trusted orchestration service may establish these assessments. Parsing
GateChecks or ValidationEvidence cannot establish provenance. No production
entry point should expose this evaluator as a user-controlled unlock operation.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Optional

from .contracts import (
    CandidateBundle, CheckStatus, Contract, ContractError, DeliveryDecision,
    DeliveryPolicy, DeliveryRequest, DeliveryStatus, OracleKind, ValidationEvidence,
)


@dataclass(frozen=True)
class GateChecks(Contract):
    source_current: CheckStatus = CheckStatus.NOT_VERIFIED
    dependencies_current: CheckStatus = CheckStatus.NOT_VERIFIED
    source_binding: CheckStatus = CheckStatus.NOT_VERIFIED
    operation_ledger: CheckStatus = CheckStatus.NOT_VERIFIED
    supported_semantics: CheckStatus = CheckStatus.NOT_VERIFIED
    standards: CheckStatus = CheckStatus.NOT_VERIFIED
    interface_abi: CheckStatus = CheckStatus.NOT_VERIFIED
    target_build: CheckStatus = CheckStatus.NOT_VERIFIED
    test_spec: CheckStatus = CheckStatus.NOT_VERIFIED
    entrypoints: CheckStatus = CheckStatus.NOT_VERIFIED
    assertions: CheckStatus = CheckStatus.NOT_VERIFIED
    bundle_current: CheckStatus = CheckStatus.NOT_VERIFIED
    evidence_trust: CheckStatus = CheckStatus.NOT_VERIFIED
    policy_current: CheckStatus = CheckStatus.NOT_VERIFIED
    authorization: CheckStatus = CheckStatus.NOT_VERIFIED
    run_current: CheckStatus = CheckStatus.NOT_VERIFIED
    schema_version: int = 1


_CHECK_REASONS = {
    "source_current": "source_changed",
    "dependencies_current": "dependencies_changed",
    "source_binding": "source_binding_unproven",
    "operation_ledger": "source_operation_ledger_unproven",
    "supported_semantics": "semantics_incomplete_or_unsupported",
    "standards": "standards_not_passed",
    "interface_abi": "interface_abi_not_passed",
    "target_build": "target_build_not_passed",
    "test_spec": "test_spec_unqualified",
    "entrypoints": "entrypoints_not_invoked",
    "assertions": "assertions_not_passed",
    "bundle_current": "final_bundle_mismatch",
    "evidence_trust": "evidence_untrusted",
    "policy_current": "policy_changed",
    "authorization": "authorization_unproven",
    "run_current": "run_not_current",
}
_INDEPENDENT_ORACLES = frozenset((OracleKind.REVIEWED_REFERENCE,
                                OracleKind.CONFIRMED_PROJECT_SUITE,
                                OracleKind.AUTHORIZED_VI_RECORD))


def evaluate_delivery(
    request: DeliveryRequest,
    candidate: CandidateBundle,
    policy: DeliveryPolicy,
    checks: GateChecks,
    evidence: Optional[ValidationEvidence] = None,
) -> DeliveryDecision:
    """Determine eligibility without effects or any transferable publication right."""
    for value, expected in ((request, DeliveryRequest), (candidate, CandidateBundle),
                            (policy, DeliveryPolicy), (checks, GateChecks)):
        if type(value) is not expected:
            raise ContractError("Evaluator requires exact typed contracts")
    if evidence is not None and type(evidence) is not ValidationEvidence:
        raise ContractError("Guest dictionaries are not host evidence")
    if not request.requested:
        return DeliveryDecision(request, DeliveryStatus.NOT_REQUESTED)
    if request.canceled:
        return DeliveryDecision(request, DeliveryStatus.CANCELED, ("canceled",))

    reasons = []
    for item in fields(checks):
        if item.name != "schema_version" and getattr(checks, item.name) is not CheckStatus.PASSED:
            reasons.append(_CHECK_REASONS[item.name])
    if (request.target is not candidate.target or request.scope is not candidate.scope
            or request.component_id != candidate.component_id
            or request.material != candidate.material
            or request.bundle_hash != candidate.bundle_hash):
        reasons.append("candidate_binding_mismatch")
    if (request.target is not policy.target or request.scope is not policy.scope
            or request.policy_hash != policy.policy_hash):
        reasons.append("policy_binding_mismatch")
    if evidence is None:
        reasons.append("evidence_missing")
    else:
        reasons.extend(_evidence_reasons(request, policy, evidence))
    if reasons:
        return DeliveryDecision(request, DeliveryStatus.BLOCKED,
                                tuple(dict.fromkeys(reasons)))
    return DeliveryDecision(request, DeliveryStatus.ALLOWED,
                            receipt_id=evidence.receipt_id,
                            evidence_core_hash=evidence.evidence_core_hash,
                            evidence_reused=evidence.original_run != request.run)


def _evidence_reasons(request, policy, evidence):
    reasons = []
    if (evidence.target is not request.target or evidence.scope is not request.scope
            or evidence.component_id != request.component_id
            or evidence.material != request.material or evidence.bundle_hash != request.bundle_hash
            or evidence.policy_hash != request.policy_hash
            or evidence.validation_key != request.validation_key):
        reasons.append("evidence_binding_mismatch")
    if (evidence.runner_qualification_hash != policy.runner_qualification_hash
            or evidence.environment_hash != policy.environment_hash):
        reasons.append("runner_qualification_mismatch")
    suite = evidence.suite
    if (suite.source_snapshot_id != request.material.source_snapshot_id
            or suite.interface_hash != request.material.interface_hash
            or suite.support_profile != policy.support_profile):
        reasons.append("test_spec_mismatch")
    if not suite.case_ids or not suite.entrypoints or not suite.required_categories:
        reasons.append("test_suite_empty")
    if suite.oracle_kind not in _INDEPENDENT_ORACLES:
        reasons.append("oracle_not_independent")
    if evidence.completed_case_ids != suite.case_ids:
        reasons.append("test_cases_incomplete_or_unplanned")
    if set(evidence.invoked_entrypoints) != set(suite.entrypoints):
        reasons.append("entrypoints_not_invoked")
    if evidence.assertion_count <= 0 or evidence.comparison is not CheckStatus.PASSED:
        reasons.append("assertions_not_passed")
    if evidence.build is not CheckStatus.PASSED:
        reasons.append("target_build_not_passed")
    if evidence.cleanup is not CheckStatus.PASSED:
        reasons.append("execution_cleanup_unproven")
    if evidence.exit_code != 0 or evidence.timed_out or evidence.canceled:
        reasons.append("test_execution_not_successful")
    if policy.require_fresh_execution and evidence.original_run != request.run:
        reasons.append("fresh_execution_required")
    return reasons
