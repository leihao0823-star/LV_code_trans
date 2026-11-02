"""Versioned, credential-free TaskPlan candidates; revalidation never grants execution."""
import json
import re
from dataclasses import dataclass, field
from typing import Tuple

from lv_trans.contracts.budgets import OwnerResourceObservation
from lv_trans.contracts.errors import InternalContractError

_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_ACTIONS = frozenset(("inspect", "read", "parse", "generate", "review", "summarize", "deliver_candidate"))
_PERMISSIONS = frozenset(("read_source", "extract_source", "generate_python", "generate_c",
                          "review_candidate", "request_delivery"))
_CONFIRMATIONS = frozenset(("missing_approval", "source_changed", "config_changed",
                            "resource_pending", "skill_changed", "target_required", "recovery_pending"))


def _id(value):
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise InternalContractError("Invalid plan identity")


def _sha(value):
    if type(value) is not str or _SHA.fullmatch(value) is None:
        raise InternalContractError("Invalid plan digest")


def _ids(values, allowed=None):
    if type(values) is not tuple:
        raise InternalContractError("Expected immutable plan identities")
    for value in values:
        _id(value)
        if allowed is not None and value not in allowed:
            raise InternalContractError("Unknown plan capability")
    if len(set(values)) != len(values):
        raise InternalContractError("Duplicate plan identity")


def _bindings(values):
    if type(values) is not tuple:
        raise InternalContractError("Expected immutable plan bindings")
    keys = []
    for pair in values:
        if type(pair) is not tuple or len(pair) != 2:
            raise InternalContractError("Invalid plan binding")
        _id(pair[0])
        _sha(pair[1])
        keys.append(pair[0])
    if len(set(keys)) != len(keys):
        raise InternalContractError("Duplicate plan binding")


@dataclass(frozen=True)
class PlanStep:
    step_id: str
    action: str
    target: str
    sources: Tuple[str, ...] = ()
    depends_on: Tuple[str, ...] = ()
    permissions: Tuple[str, ...] = ()
    completed_facts: Tuple[Tuple[str, str], ...] = ()
    needs_confirmation: Tuple[str, ...] = ()

    def __post_init__(self):
        _id(self.step_id)
        if (type(self.action) is not str or type(self.target) is not str
                or self.action not in _ACTIONS or self.target not in ("", "python", "c")):
            raise InternalContractError("Unknown plan action or target")
        _ids(self.sources)
        _ids(self.depends_on)
        _ids(self.permissions, _PERMISSIONS)
        _bindings(self.completed_facts)
        _ids(self.needs_confirmation, _CONFIRMATIONS)

    def to_dict(self):
        return dict(step_id=self.step_id, action=self.action, target=self.target,
                    sources=list(self.sources), depends_on=list(self.depends_on),
                    permissions=list(self.permissions),
                    completed_facts=[list(pair) for pair in self.completed_facts],
                    needs_confirmation=list(self.needs_confirmation))


@dataclass(frozen=True)
class ResumeAssessment:
    revalidation_passed: bool
    reasons: Tuple[str, ...]
    execution_authorized: bool = field(default=False, init=False)


@dataclass(frozen=True)
class TaskPlan:
    plan_id: str
    request_id: str
    source_bindings: Tuple[Tuple[str, str], ...]
    configuration_sha256: str
    skill_bindings: Tuple[Tuple[str, str], ...]
    resource_identity_sha256: str
    steps: Tuple[PlanStep, ...]
    version: int = 1

    def __post_init__(self):
        if type(self.version) is not int or self.version != 1:
            raise InternalContractError("Unsupported plan version")
        _id(self.plan_id)
        _id(self.request_id)
        _bindings(self.source_bindings)
        _sha(self.configuration_sha256)
        _bindings(self.skill_bindings)
        _sha(self.resource_identity_sha256)
        if type(self.steps) is not tuple or any(type(step) is not PlanStep for step in self.steps):
            raise InternalContractError("Expected immutable plan steps")
        by_id = {step.step_id: step for step in self.steps}
        if len(by_id) != len(self.steps):
            raise InternalContractError("Duplicate plan step")
        source_keys = {key for key, _ in self.source_bindings}
        for step in self.steps:
            if not set(step.depends_on) <= set(by_id) or not set(step.sources) <= source_keys:
                raise InternalContractError("Unknown plan dependency or source")
        remaining = {key: len(step.depends_on) for key, step in by_id.items()}
        dependents = {key: [] for key in by_id}
        for key, step in by_id.items():
            for parent in step.depends_on:
                dependents[parent].append(key)
        ready = [key for key, count in remaining.items() if count == 0]
        completed = 0
        while ready:
            key = ready.pop()
            completed += 1
            for child in dependents[key]:
                remaining[child] -= 1
                if remaining[child] == 0:
                    ready.append(child)
        if completed != len(by_id):
            raise InternalContractError("Cyclic plan dependency")

    def to_dict(self):
        return dict(version=self.version, plan_id=self.plan_id, request_id=self.request_id,
                    source_bindings=[list(pair) for pair in self.source_bindings],
                    configuration_sha256=self.configuration_sha256,
                    skill_bindings=[list(pair) for pair in self.skill_bindings],
                    resource_identity_sha256=self.resource_identity_sha256,
                    steps=[step.to_dict() for step in self.steps])

    def to_json(self):
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    @classmethod
    def from_dict(cls, value):
        fields = {"version", "plan_id", "request_id", "source_bindings", "configuration_sha256",
                  "skill_bindings", "resource_identity_sha256", "steps"}
        if type(value) is not dict or set(value) != fields:
            raise InternalContractError("Invalid plan fields")
        def pairs(rows):
            if type(rows) is not list or any(type(pair) is not list for pair in rows):
                raise InternalContractError("Invalid plan binding encoding")
            return tuple(tuple(pair) for pair in rows)
        if type(value["steps"]) is not list:
            raise InternalContractError("Invalid plan steps encoding")
        steps = []
        expected = {"step_id", "action", "target", "sources", "depends_on", "permissions",
                    "completed_facts", "needs_confirmation"}
        for row in value["steps"]:
            if type(row) is not dict or set(row) != expected:
                raise InternalContractError("Invalid step fields")
            for key in ("sources", "depends_on", "permissions", "needs_confirmation"):
                if type(row[key]) is not list:
                    raise InternalContractError("Invalid step identity encoding")
            steps.append(PlanStep(row["step_id"], row["action"], row["target"],
                                  tuple(row["sources"]), tuple(row["depends_on"]), tuple(row["permissions"]),
                                  pairs(row["completed_facts"]), tuple(row["needs_confirmation"])))
        return cls(value["plan_id"], value["request_id"], pairs(value["source_bindings"]),
                   value["configuration_sha256"], pairs(value["skill_bindings"]),
                   value["resource_identity_sha256"], tuple(steps), value["version"])

    @classmethod
    def from_json(cls, text):
        def object_pairs(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise InternalContractError("Duplicate plan field")
                value[key] = item
            return value
        def invalid_constant(value):
            raise InternalContractError("Invalid plan number")
        return cls.from_dict(json.loads(text, object_pairs_hook=object_pairs, parse_constant=invalid_constant))

    def assess_resume(self, *, sources, configuration_sha256, skills, resource_identity_sha256,
                      resource_observation, permission_check, fact_check):
        """Compare fresh observations; callers must separately re-admit execution."""
        if type(sources) is not dict or type(skills) is not dict:
            raise InternalContractError("Expected current identity maps")
        for mapping in (sources, skills):
            _bindings(tuple(mapping.items()))
        _sha(configuration_sha256)
        _sha(resource_identity_sha256)
        if type(resource_observation) is not OwnerResourceObservation:
            raise InternalContractError("Expected current resource observation")
        if any(type(getattr(resource_observation, name)) is not bool
               for name in ("worker_alive", "pending", "healthy", "supported")):
            raise InternalContractError("Expected boolean resource observations")
        reasons = []
        if dict(self.source_bindings) != sources:
            reasons.append("source_changed")
        if self.configuration_sha256 != configuration_sha256:
            reasons.append("config_changed")
        if dict(self.skill_bindings) != skills:
            reasons.append("skill_changed")
        if (self.resource_identity_sha256 != resource_identity_sha256
                or not resource_observation.supported or not resource_observation.healthy
                or resource_observation.pending):
            reasons.append("resource_pending")
        for step in self.steps:
            if step.needs_confirmation:
                reasons.extend(step.needs_confirmation)
            if any(permission_check(step.step_id, code) is not True for code in step.permissions):
                reasons.append("missing_approval")
            if any(fact_check(key, digest) is not True for key, digest in step.completed_facts):
                reasons.append("facts_unverified")
        reasons = tuple(dict.fromkeys(reasons))
        return ResumeAssessment(not reasons, reasons)
