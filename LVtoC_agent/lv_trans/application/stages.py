"""Run-local stage identity observations and synchronous execution; no artifact reuse."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Optional, Tuple

from ..contracts.conversion import STAGES, StageResult
from ..contracts.errors import DomainDiagnostic
from .context import AdmissionRejected


class StageIdentityError(ValueError):
    """A complete, inert input snapshot could not be formed."""


def freeze_stage_value(value) -> bytes:
    """Encode exact JSON values, retaining mapping order without invoking hooks."""
    active = set()

    def visit(item):
        kind = type(item)
        if kind is str:
            try:
                item.encode("utf-8")
            except UnicodeError as exc:
                raise StageIdentityError("stage_unicode") from exc
            return item
        if item is None or (kind is bool or kind is int):
            return item
        if kind is float:
            if not math.isfinite(item):
                raise StageIdentityError("stage_nonfinite")
            return item
        if kind is not list and kind is not dict:
            raise StageIdentityError("stage_value_type")
        if id(item) in active:
            raise StageIdentityError("stage_cycle")
        active.add(id(item))
        try:
            if kind is list:
                return ["list", [visit(child) for child in item]]
            pairs = []
            for key, child in item.items():
                if type(key) is not str:
                    raise StageIdentityError("stage_key_type")
                pairs.append([visit(key), visit(child)])
            return ["dict", pairs]
        finally:
            active.remove(id(item))

    try:
        return json.dumps(visit(value), ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (RecursionError, ValueError, UnicodeError) as exc:
        raise StageIdentityError("stage_encoding") from exc


def _text(value):
    if type(value) is not str or not value or "\x00" in value:
        raise StageIdentityError("stage_identity_text")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise StageIdentityError("stage_unicode") from exc


def _digest(value):
    if (type(value) is not str or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)):
        raise StageIdentityError("stage_digest")


@dataclass(frozen=True)
class StageInputIdentity:
    """Content observation only; never source proof, cache admission or authority."""

    stage: str
    domain: str
    materials: Tuple[Tuple[str, str], ...]
    targets: Tuple[str, ...]
    options_sha256: str
    epochs: Tuple[Tuple[str, int], ...]
    blockers: Tuple[str, ...]
    schema: str = "w3-stage-observation-v1"

    def __post_init__(self):
        if type(self.stage) is not str or self.stage not in STAGES:
            raise StageIdentityError("stage_name")
        _text(self.domain)
        if type(self.schema) is not str or self.schema != "w3-stage-observation-v1":
            raise StageIdentityError("stage_schema")
        if type(self.materials) is not tuple or not self.materials:
            raise StageIdentityError("stage_materials")
        roles = []
        for row in self.materials:
            if type(row) is not tuple or len(row) != 2:
                raise StageIdentityError("stage_material")
            _text(row[0])
            _digest(row[1])
            roles.append(row[0])
        if len(set(roles)) != len(roles):
            raise StageIdentityError("stage_duplicate_material")
        if (type(self.targets) is not tuple or not self.targets
                or any(type(t) is not str or t not in ("python", "c") for t in self.targets)
                or len(set(self.targets)) != len(self.targets)):
            raise StageIdentityError("stage_targets")
        _digest(self.options_sha256)
        if type(self.epochs) is not tuple or not self.epochs:
            raise StageIdentityError("stage_epochs")
        names = []
        for row in self.epochs:
            if type(row) is not tuple or len(row) != 2:
                raise StageIdentityError("stage_epoch")
            _text(row[0])
            if type(row[1]) is not int or row[1] < 1:
                raise StageIdentityError("stage_epoch")
            names.append(row[0])
        if len(set(names)) != len(names):
            raise StageIdentityError("stage_duplicate_epoch")
        if type(self.blockers) is not tuple or not self.blockers:
            raise StageIdentityError("stage_blockers")
        for reason in self.blockers:
            _text(reason)

    @classmethod
    def capture(cls, stage, domain, materials, targets, options, epochs, blockers):
        if type(materials) is not tuple:
            raise StageIdentityError("stage_materials")
        rows = []
        for row in materials:
            if type(row) is not tuple or len(row) != 2:
                raise StageIdentityError("stage_material")
            role, value = row
            _text(role)
            data = b"bytes:" + value if type(value) is bytes else b"json:" + freeze_stage_value(value)
            rows.append((role, hashlib.sha256(data).hexdigest()))
        return cls(stage, domain, tuple(rows), targets,
                   hashlib.sha256(freeze_stage_value(options)).hexdigest(), epochs, blockers)

    @property
    def content_hash(self):
        payload = dict(schema=self.schema, stage=self.stage, domain=self.domain,
                       materials=[list(row) for row in self.materials],
                       targets=list(self.targets), options=self.options_sha256,
                       epochs=[list(row) for row in self.epochs], blockers=list(self.blockers))
        return hashlib.sha256(freeze_stage_value(payload)).hexdigest()

    @property
    def cache_eligible(self):
        return False


@dataclass(frozen=True)
class StageAttemptObservation:
    """A synchronous callback exit does not prove physical owner resource exit."""

    stage: str
    identity: Optional[StageInputIdentity]
    identity_status: str
    request_id: str
    generation: int
    scope_id: int
    epoch: Optional[Tuple[int, ...]]
    status: str
    callback_exited: bool
    ledger_finish_succeeded: bool


class StageExecutor:
    """Borrow the existing scope/ledger; own no worker, cache or persistent state."""

    def __init__(self, context, results, observations):
        self.context = context
        self.results = results
        self.observations = observations

    def run(self, stage, callback, classify=None, *, identity=None, capture_identity=None):
        if identity is not None and (type(identity) is not StageInputIdentity
                                     or type(stage) is not str or identity.stage != stage):
            raise StageIdentityError("stage_identity_mismatch")
        if identity is not None and capture_identity is not None:
            raise StageIdentityError("stage_identity_sources")
        identity_status = ("captured" if identity is not None else
                           "not_started" if capture_identity is not None else "not_requested")
        reservation = None
        callback_exited = False

        def record(status, finished=False):
            self.observations.append(StageAttemptObservation(
                stage, identity, identity_status, self.context.ledger.request_id,
                self.context.ledger.generation, self.context.scope.identity,
                reservation.epoch if reservation is not None else None,
                status, callback_exited, finished,
            ))

        try:
            reservation = self.context.scope.begin("stage_attempt")
        except BaseException:
            record("rejected")
            raise
        terminal_status = "failed"
        try:
            try:
                if capture_identity is not None:
                    identity_status = "unavailable"
                    try:
                        identity = capture_identity()
                        if (type(identity) is not StageInputIdentity
                                or type(stage) is not str or identity.stage != stage):
                            identity = None
                        else:
                            identity_status = "captured"
                    except Exception:
                        # Observation failure cannot replace the legacy callback.
                        identity = None
                    if not self.context.scope.accepts(reservation.epoch):
                        raise AdmissionRejected("Late conversion stage result rejected")
                try:
                    value = callback()
                finally:
                    callback_exited = True
                if not self.context.scope.accepts(reservation.epoch):
                    raise AdmissionRejected("Late conversion stage result rejected")
            except BaseException:
                status = "cancelled" if self.context.scope.event.is_set() else "failed"
                self.results.append(StageResult(stage, status, 1,
                    (DomainDiagnostic("stage_failed", stage, "conversion", "unknown", "unknown", "stage_failed"),), ()))
                terminal_status = status
                raise
            # Retain the old classifier/StageResult boundary and exception semantics.
            status = classify(value) if classify is not None else "success"
            self.results.append(StageResult(stage, status, 1, (), ()))
            terminal_status = status
            return value
        finally:
            finished = False
            try:
                self.context.ledger.finish(reservation)
                finished = True
            finally:
                record(terminal_status, finished)


@dataclass(frozen=True)
class DependencyAttemptObservation:
    """A component callback returned or raised; neither is a qualification proof."""

    members: tuple
    request_id: str
    generation: int
    scope_id: int
    status: str
    callback_exited: bool


class DependencyExecutor:
    """Dispatch each recorded component once, borrowing existing stage admission."""

    def __init__(self, context, observations):
        self.context = context
        self.observations = observations
        self._started = False

    def run(self, plan, callback, *, order=None, limits=None, observe=None):
        from heapq import heappop, heappush
        from ..graph.plan import (DependencyPlan, NodeKey, PlanComponent, PlanEdge,
                                  PlanIssue, PlanInputError, _check_plan_limits)

        if self._started:
            raise PlanInputError("dependency_execution_already_started")
        self._started = True
        def reject():
            raise PlanInputError("invalid_execution_plan")

        if (type(plan) is not DependencyPlan or type(plan.nodes) is not tuple
                or type(plan.edges) is not tuple):
            reject()
        _check_plan_limits(limits, len(plan.nodes), len(plan.edges))
        for node in plan.nodes:
            if type(node) is not NodeKey:
                reject()
            NodeKey(node.locator, node.context)
        nodes = set(plan.nodes)
        if len(nodes) != len(plan.nodes) or type(plan.components) is not tuple:
            reject()
        if (type(plan.roots) is not tuple
                or any(type(node) is not NodeKey or node not in nodes for node in plan.roots)
                or len(set(plan.roots)) != len(plan.roots) or type(plan.frontier) is not tuple):
            reject()
        for issue in plan.frontier:
            if type(issue) is not PlanIssue or type(issue.node) is not NodeKey or issue.node not in nodes:
                reject()
        components = plan.components
        owner = {}
        for index, component in enumerate(components):
            if (type(component) is not PlanComponent or type(component.members) is not tuple
                    or not component.members or type(component.cyclic) is not bool):
                reject()
            for node in component.members:
                if type(node) is not NodeKey or node not in nodes or node in owner:
                    reject()
                owner[node] = index
        if set(owner) != nodes or type(plan.layers) is not tuple:
            reject()
        levels = {}
        for level, members in enumerate(plan.layers):
            if type(members) is not tuple or not members:
                reject()
            for node in members:
                if type(node) is not NodeKey or node not in nodes or node in levels:
                    reject()
                levels[node] = level
        if set(levels) != nodes:
            reject()
        tiers = []
        for component in components:
            current = {levels[node] for node in component.members}
            if len(current) != 1:
                reject()
            tiers.append(current.pop())
        if type(plan.edges) is not tuple:
            reject()
        dependencies = [set() for component in components]
        dependents = [set() for component in components]
        internal = {node: set() for node in nodes}
        reverse = {node: set() for node in nodes}
        for edge in plan.edges:
            if (type(edge) is not PlanEdge or type(edge.caller) is not NodeKey
                    or type(edge.callee) is not NodeKey
                    or edge.caller not in nodes or edge.callee not in nodes):
                reject()
            caller, callee = owner[edge.caller], owner[edge.callee]
            if caller == callee:
                internal[edge.caller].add(edge.callee)
                reverse[edge.callee].add(edge.caller)
            else:
                if tiers[callee] >= tiers[caller]:
                    reject()
                dependencies[caller].add(callee)
                dependents[callee].add(caller)
        for component in components:
            members = set(component.members)
            if component.cyclic != (len(members) > 1 or any(node in internal[node] for node in members)):
                reject()
            if len(members) > 1:
                for adjacency in (internal, reverse):
                    seen = {component.members[0]}
                    pending = list(seen)
                    while pending:
                        for node in adjacency[pending.pop()]:
                            if node not in seen:
                                seen.add(node)
                                pending.append(node)
                    if seen != members:
                        reject()
        members_to_index = {frozenset(component.members): index
                            for index, component in enumerate(components)}
        if order is None:
            ranks = dict(enumerate(range(len(components))))
        else:
            if type(order) is not tuple or len(order) != len(components):
                reject()
            ranks = {}
            for rank, members in enumerate(order):
                if type(members) is not tuple or any(type(node) is not NodeKey for node in members):
                    reject()
                key = frozenset(members)
                if len(key) != len(members) or key not in members_to_index:
                    reject()
                index = members_to_index[key]
                if index in ranks:
                    reject()
                ranks[index] = rank
        if observe is not None:
            observe(plan)
        remaining = [len(values) for values in dependencies]
        ready = []
        for index, count in enumerate(remaining):
            if count == 0:
                heappush(ready, (tiers[index], ranks[index], index))
        returned = 0
        while ready:
            unused_level, unused_rank, index = heappop(ready)
            component = components[index]
            status = "raised"
            try:
                callback(component)
                status = "returned"
            finally:
                self.observations.append(DependencyAttemptObservation(
                    component.members, self.context.ledger.request_id,
                    self.context.ledger.generation, self.context.scope.identity, status, True))
            returned += 1
            for caller in dependents[index]:
                remaining[caller] -= 1
                if remaining[caller] == 0:
                    heappush(ready, (tiers[caller], ranks[caller], caller))
        if returned != len(components):
            reject()
