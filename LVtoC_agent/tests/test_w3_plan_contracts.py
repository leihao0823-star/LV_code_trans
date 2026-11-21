"""Executable W3 preparation oracles, not a production planner/cache.

The private reference profile below is deliberately test-local. Primitive,
reference and fault-witness tests have separate names so results cannot be
reported as production W3 conformance or real concurrent linearizability.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
from collections import Counter
from pathlib import Path

import pytest

from lv_trans.batch.freshness import SourceIdentity, resolve_source_dependencies
from lv_trans.graph.dependency import DependencyGraph, find_scc_groups, dependency_layers
from lv_trans.graph.discovery import ViIndex
from lv_trans.registry import hashing


class _Denied(ValueError):
    pass


def _failed_frontend_retry(tmp_path, monkeypatch, *, max_bytes=1024 * 1024, partial=False, signature=False):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    application = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'retry-output',
        ai_runtime=application.model_runtime, conversion_application=application, use_llm_codegen=False)
    if partial:
        shared = {'value': 7}
        pipeline.sdk.enums.update(one=shared, two=shared)
    attempt = application.attempt
    def fault(stage, callback, *args, **kwargs):
        if stage == 'semantic':
            def fail():
                if partial:
                    callback()
                    pipeline.sdk.enums['partial_failure'] = {'value': 9}
                raise RuntimeError('controlled initial frontend failure')
            return attempt(stage, fail, *args, **kwargs)
        return attempt(stage, callback, *args, **kwargs)
    monkeypatch.setattr(application, 'attempt', fault)
    session = pipeline.frontend_retry_materials(max_bytes=max_bytes, max_attempts=2)
    session.__enter__()
    try:
        with pytest.raises(RuntimeError, match='controlled initial'):
            pipeline.run(tmp_path / 'synthetic.vi', pseudo='result = 1',
                subvi_info=('#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(tmp_path / 'synthetic.vi') + '")[0]\n' + chr(96) * 3) if signature else '',
                use_fixture=True, export_ir=False)
    except BaseException:
        session.__exit__(None, None, None)
        raise
    monkeypatch.setattr(application, 'attempt', attempt)
    return pipeline, application, session


def test_frontend_retry_restores_pre_failure_sdk_and_internal_aliases(tmp_path, monkeypatch):
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch, partial=True)
    try:
        assert 'partial_failure' in pipeline.sdk.enums
        result = retry.retry('fresh-stage')
        candidate = result['sdk_candidate']
        assert 'partial_failure' not in candidate.enums
        assert candidate.enums['one'] is candidate.enums['two']
        assert candidate.enums['one'] is not pipeline.sdk.enums['one']
        assert 'partial_failure' in pipeline.sdk.enums
    finally:
        retry.__exit__(None, None, None)


@pytest.mark.parametrize('enabled', [False, True])
def test_frontend_retry_does_not_change_successful_single_flow(tmp_path, enabled):
    from contextlib import ExitStack
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'success', ai_runtime=app.model_runtime,
                                conversion_application=app, use_llm_codegen=False)
    with ExitStack() as stack:
        retry = stack.enter_context(pipeline.frontend_retry_materials(max_bytes=1024 * 1024,
            max_attempts=1)) if enabled else None
        result = pipeline.run(tmp_path / 'synthetic.vi', pseudo='result = 1', subvi_info='',
                              use_fixture=True, export_ir=False)
        assert '1.8 ir_ast' in result.steps
        assert len([item for item in app.stage_attempts if item.stage == 'semantic']) == 1
        if retry is not None:
            assert retry.reason == 'original_frontend_succeeded' and retry._payload is None
            with pytest.raises(FrontendRetryError, match='original_frontend_succeeded'):
                retry.retry('not-a-failure')


def test_single_records_consumed_quality_policy_after_environment_changes(tmp_path, monkeypatch):
    from lv_trans.pipeline import single_vi
    app = _pure_facts_application()
    pipeline = single_vi.SingleVIPipeline(output_dir=tmp_path / 'policy', ai_runtime=app.model_runtime,
                                         conversion_application=app, use_llm_codegen=False)
    original = single_vi.run_code_quality_gate
    observed = []
    def gate(**kwargs):
        result = original(**kwargs)
        observed.append(result)
        monkeypatch.setenv('LV_AGENT_MAX_PATCH_LINES', 'invalid-after-review')
        return result
    monkeypatch.setenv('LV_AGENT_MAX_PATCH_LINES', '29')
    monkeypatch.setattr(single_vi, 'run_code_quality_gate', gate)
    result = pipeline.run(tmp_path / 'synthetic.vi', pseudo='result = 1', subvi_info='',
                          use_fixture=True, export_ir=False)
    assert observed and result.registration_facts['ai_identity']['quality_gate']['max_changed_lines'] == 29
    assert observed[0].policy.max_changed_lines == 29


def test_frontend_retry_restores_material_and_detached_sdk_only(tmp_path, monkeypatch):
    from lv_trans.application import producer_materials as values
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch)
    try:
        assert retry.reason == 'captured_failed_frontend'
        before = values._capture(pipeline.sdk)
        files = lambda: {str(p): p.read_bytes() for p in (tmp_path / 'retry-output').rglob('*') if p.is_file()}
        before_files = files()
        count = len(app.stage_attempts)
        result = retry.retry('once')
        assert len(app.stage_attempts) == count + 1 and app.stage_attempts[-1].stage == 'semantic'
        assert result['prepared'].internal.pseudo == 'result = 1'
        assert result['effects']['applied'] is False and result['effects']['execution_authorized'] is False
        assert values._capture(pipeline.sdk) == before
        expected = values._capture(result)
        result['sdk_candidate'].enums['mutated'] = {'x': 1}
        assert values._capture(retry.retry('once')) == expected
        assert len(app.stage_attempts) == count + 1
        with pytest.raises(FrontendRetryError, match='attempt_limit'):
            retry.retry('different')
        assert files() == before_files
    finally:
        retry.__exit__(None, None, None)


@pytest.mark.parametrize('failure', ['exception', 'cancel', 'result_limit', 'late_version', 'late_request'])
def test_frontend_retry_failure_is_charged_and_never_applies_effects(tmp_path, monkeypatch, failure):
    from lv_trans.application import producer_materials as values
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch)
    try:
        before = values._capture(pipeline.sdk)
        attempt = app.attempt
        def fault(stage, callback, *args, **kwargs):
            def fail():
                value = callback()
                if failure == 'cancel':
                    app.context.cancel()
                    return value
                if failure == 'late_version':
                    monkeypatch.setattr(hashing, 'SEMANTIC_VERSION', hashing.SEMANTIC_VERSION + 1)
                    return value
                if failure == 'late_request':
                    app.last_request = None
                    return value
                raise RuntimeError('controlled retry failure')
            return attempt(stage, fail, *args, **kwargs)
        if failure == 'result_limit':
            retry.max_bytes = len(retry._payload) + len(retry._post_failure)
        else:
            monkeypatch.setattr(app, 'attempt', fault)
        count = len(app.stage_attempts)
        with pytest.raises((RuntimeError, AdmissionRejected, FrontendRetryError)):
            retry.retry('failed-key')
        assert len(app.stage_attempts) == count + 1
        assert app.stage_attempts[-1].ledger_finish_succeeded
        assert retry._result is None and values._capture(pipeline.sdk) == before
        monkeypatch.setattr(app, 'attempt', attempt)
        with pytest.raises((FrontendRetryError, AdmissionRejected)):
            retry.retry('failed-key')
        assert len(app.stage_attempts) == count + 1
        if failure == 'exception':
            assert retry.retry('new-explicit-attempt')['effects']['applied'] is False
            assert retry.attempts == 2
    finally:
        retry.__exit__(None, None, None)
    assert retry._payload is None and retry._result is None
    with pytest.raises(FrontendRetryError, match='closed'):
        retry.retry('once')


@pytest.mark.parametrize('change', ['cancel', 'sdk', 'version', 'limit', 'request'])
def test_frontend_retry_rejects_missing_or_changed_material(tmp_path, monkeypatch, change):
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application.context import AdmissionRejected
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch,
        max_bytes=1 if change == 'limit' else 1024 * 1024)
    try:
        count = len(app.stage_attempts)
        if change == 'cancel': app.context.cancel()
        elif change == 'sdk': pipeline.sdk.enums['new'] = {'value': 1}
        elif change == 'version': monkeypatch.setattr(hashing, 'SEMANTIC_VERSION', hashing.SEMANTIC_VERSION + 1)
        elif change == 'request': app.last_request = None
        with pytest.raises((FrontendRetryError, AdmissionRejected)):
            retry.retry('blocked')
        assert len(app.stage_attempts) == count
    finally:
        retry.__exit__(None, None, None)


class _ContractViolation(AssertionError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if condition is not True:
        raise _ContractViolation(code)


def _json_value(value, ancestors=None, depth=0):
    if depth > 32:
        raise _Denied("json_depth")
    kind = type(value)
    if kind is str:
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeError:
            raise _Denied("json_unicode")
    elif kind is float:
        if not math.isfinite(value):
            raise _Denied("json_nonfinite")
    elif kind is list or kind is dict:
        ancestors = set() if ancestors is None else ancestors
        if id(value) in ancestors:
            raise _Denied("json_cycle")
        ancestors.add(id(value))
        try:
            if kind is dict:
                for key, child in value.items():
                    if type(key) is not str:
                        raise _Denied("json_key")
                    _json_value(key, ancestors, depth + 1)
                    _json_value(child, ancestors, depth + 1)
            else:
                for child in value:
                    _json_value(child, ancestors, depth + 1)
        finally:
            ancestors.remove(id(value))
    elif value is not None and kind is not bool and kind is not int:
        raise _Denied("json_type")


def _freeze(value):
    _json_value(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _decode(raw):
    if type(raw) is not bytes:
        raise _Denied("json_bytes")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise _Denied("json_duplicate")
            result[key] = value
        return result

    def constant(value):
        raise _Denied("json_nonfinite")

    try:
        result = json.loads(raw.decode("utf-8", errors="strict"),
                            object_pairs_hook=pairs, parse_constant=constant)
    except (UnicodeError, json.JSONDecodeError):
        raise _Denied("json_encoding")
    _json_value(result)
    return result


_FIELDS = {
    "extract": ("source", "extractor"),
    "syntax": ("material", "parser", "resolver", "graph"),
    "ir": ("syntax", "dependencies", "semantic", "support", "model"),
    "code": ("ir", "dependencies", "target", "abi", "naming", "formatter", "generator"),
    "validation": ("code", "suite", "comparator", "runner"),
    "eligibility": ("validation", "binding_revision", "policy"),
}
_BASE = ("domain", "origin", "binding")
_META = ("run_id", "receipt_clock", "transport")
_HASH_FIELDS = {"source", "material", "graph", "syntax", "dependencies",
                "semantic", "ir", "code", "validation"}


def _facts(**changes):
    names = set(_BASE + _META)
    names.update(name for values in _FIELDS.values() for name in values)
    result = {name: name + "-v1" for name in names}
    result.update({name: "0" * 64 for name in _HASH_FIELDS})
    result.update(schema="w3-offline-spec-v1", domain="team-A",
                  origin="fixture", binding="diagnostic", target="python")
    result.update(changes)
    return result


def _phase_key(stage, facts, reads=None):
    if type(stage) is not str or stage not in _FIELDS or type(facts) is not dict:
        raise _Denied("key_schema")
    allowed = set(_facts())
    if any(type(key) is not str or key not in allowed for key in facts):
        raise _Denied("key_field")
    if any(type(value) is not str for value in facts.values()):
        raise _Denied("key_value")
    required = set(_BASE + _FIELDS[stage])
    if facts.get("schema") != "w3-offline-spec-v1":
        raise _Denied("key_schema")
    if reads is not None and (type(reads) is not set or
                              any(type(name) is not str for name in reads) or not reads <= required):
        raise _Denied("undeclared_read")
    if not required <= set(facts):
        raise _Denied("key_missing")
    for name in required:
        value = facts[name]
        if type(value) is not str or not value:
            raise _Denied("key_value")
        if name == "target" and value not in ("python", "c"):
            raise _Denied("key_value")
        if name in _HASH_FIELDS and (len(value) != 64 or any(c not in "0123456789abcdef" for c in value)):
            raise _Denied("key_fingerprint")
    payload = {"schema": facts["schema"], "stage": stage,
               "facts": {name: facts[name] for name in sorted(required)}}
    return hashlib.sha256(_freeze(payload)).hexdigest()


class _PureFlight:
    """Finite serial-event specification; no actual worker or authority."""

    def __init__(self, capacity=1, logical_limit=2):
        if (type(capacity) is not int or capacity < 0 or
                type(logical_limit) is not int or logical_limit < 0):
            raise _Denied("budget_value")
        self.capacity = capacity
        self.logical_limit = logical_limit
        self.auth = {}
        self.logical = Counter()
        self.starts = 0
        self.generation = 0
        self.owners = set()
        self.current = {}
        self.flights = {}
        self.subscribers = {}
        self.cache = {}

    def authorize(self, subscriber, domain):
        if any(type(value) is not str or not value for value in (subscriber, domain)):
            raise _Denied("identity")
        self.auth[subscriber] = domain

    def _cache_key(self, domain, key):
        return domain, key

    def admit(self, subscriber, domain="team-A", key="key", account=None, kind="pure"):
        if any(type(value) is not str or not value for value in (subscriber, domain, key)):
            raise _Denied("identity")
        if type(kind) is not str or kind != "pure":
            raise _Denied("effectful")
        if subscriber in self.subscribers:
            raise _Denied("subscriber_terminal")
        if self.auth.get(subscriber) != domain:
            raise _Denied("unauthorized")
        account = subscriber if account is None else account
        if type(account) is not str or not account:
            raise _Denied("identity")
        if self.logical[account] >= self.logical_limit:
            raise _Denied("logical_budget")
        identity = self._cache_key(domain, key)
        cached = self.cache.get(identity)
        generation = self.current.get(identity)
        if cached is not None:
            _decode(cached)
            generation = None
        elif generation is not None:
            if self.flights[generation]["state"] != "working":
                raise _Denied("resource_pending")
        elif len(self.owners) >= self.capacity:
            raise _Denied("resource_pending")
        # Admission and begun logical charge are one reference-model event.
        self.logical[account] += 1
        if cached is None and generation is None:
            self.generation += 1
            generation = self.generation
            self.starts += 1
            self.owners.add(generation)
            self.current[identity] = generation
            self.flights[generation] = {"identity": identity, "state": "working",
                                        "members": [], "payload": None}
        self.subscribers[subscriber] = {"domain": domain, "account": account,
                                        "state": "active", "generation": generation,
                                        "payload": cached}
        if generation is not None:
            self.flights[generation]["members"].append(subscriber)
        return generation

    def _retire_if_empty(self, generation):
        if generation is not None:
            flight = self.flights[generation]
            if (flight["state"] == "working" and
                    not any(self.subscribers[s]["state"] == "active" for s in flight["members"])):
                flight["state"] = "retiring"

    def cancel(self, subscriber):
        sub = self.subscribers[subscriber]
        if sub["state"] != "active":
            return False
        sub["state"] = "cancelled"
        self._retire_if_empty(sub["generation"])
        return True

    def revoke(self, subscriber):
        self.auth.pop(subscriber, None)
        sub = self.subscribers.get(subscriber)
        if sub is not None and sub["state"] == "active":
            sub["state"] = "revoked"
            self._retire_if_empty(sub["generation"])

    def finish(self, generation, value):
        flight = self.flights[generation]
        if generation not in self.owners or flight["state"] != "working":
            return False
        payload = _freeze(value)
        flight["payload"] = payload
        flight["state"] = "ready"
        self.cache[flight["identity"]] = payload
        return True

    def fail(self, generation, outcome="failed"):
        if type(outcome) is not str or outcome not in ("failed", "partial"):
            raise _Denied("failure_outcome")
        flight = self.flights[generation]
        if flight["state"] != "working":
            return False
        flight["state"] = outcome
        for subscriber in flight["members"]:
            if self.subscribers[subscriber]["state"] == "active":
                self.subscribers[subscriber]["state"] = outcome
        return True

    def _copy_payload(self, payload):
        return _decode(payload)

    def deliver(self, subscriber):
        sub = self.subscribers[subscriber]
        if sub["state"] != "active":
            raise _Denied("terminal")
        if self.auth.get(subscriber) != sub["domain"]:
            raise _Denied("unauthorized")
        payload = sub["payload"]
        if sub["generation"] is not None:
            flight = self.flights[sub["generation"]]
            if flight["state"] != "ready":
                raise _Denied("not_ready")
            payload = flight["payload"]
        result = self._copy_payload(payload)
        sub["state"] = "delivered"
        return result

    def exit(self, generation):
        if generation not in self.owners:
            return False
        self.owners.remove(generation)
        flight = self.flights[generation]
        if flight["state"] == "working":
            self.fail(generation)
        if self.current.get(flight["identity"]) == generation:
            self.current.pop(flight["identity"])
        return True


def _authorized(profile, *names, domain="team-A"):
    for name in names:
        profile.authorize(name, domain)
    return profile


def _denial(callback):
    try:
        callback()
    except _Denied as exc:
        return str(exc)
    return "allowed"


def _dag_exports(edges, revisions):
    """Compose actual hash primitives in actual dependency_layers order."""
    paths = [Path(name) for name in edges]
    exports = {}
    for layer in dependency_layers(paths, edges):
        for path in layer:
            node = str(path).lower()
            intrinsic = hashing.member_intrinsic_fingerprint({"revision": revisions[node]})
            component = hashing.component_fingerprint({node: intrinsic}, [])
            exports[node] = hashing.exported_dependency_fingerprint(
                component, {child: exports[child] for child in edges[node]})
    return exports


def test_d01_aliases_primitive(tmp_path):
    path = tmp_path / "a.vi"
    path.write_bytes(b"a")
    assert hashing.canonical_path_key(path) == hashing.canonical_path_key(path.parent / "." / path.name)
    assert SourceIdentity.capture(path) == SourceIdentity.capture(path.parent / "." / path.name)


def test_d02_ambiguous_relative_names_primitive(tmp_path):
    paths = [tmp_path / name / "same.vi" for name in ("one", "two")]
    for path in paths:
        path.parent.mkdir()
        path.write_bytes(b"a")
    resolved, unresolved = resolve_source_dependencies(["same.vi"], paths)
    assert resolved == [] and unresolved == ["same.vi"]
    resolved, unresolved = resolve_source_dependencies([str(paths[0])], paths)
    assert resolved == [paths[0].resolve()] and unresolved == []


def test_d03_same_bytes_distinct_locator_primitive(tmp_path):
    paths = [tmp_path / name for name in ("a.vi", "b.vi")]
    for path in paths:
        path.write_bytes(b"same")
    a, b = [SourceIdentity.capture(path) for path in paths]
    assert a.sha256 == b.sha256 and a.path_key != b.path_key


def test_d04_diamond_work_and_copy_reference():
    p = _authorized(_PureFlight(), "a", "b", "cached")
    first = p.admit("a")
    assert p.admit("b") == first  # Full capacity permits zero-slot join.
    assert p.starts == 1 and p.owners == {first}
    source = {"nested": {"values": [1]}}
    p.finish(first, source)
    source["nested"]["values"].append(9)
    a = p.deliver("a")
    a["nested"]["values"].append(8)
    assert p.deliver("b") == {"nested": {"values": [1]}}
    assert p.admit("cached") is None  # Hit also needs no new slot.
    assert p.deliver("cached") == {"nested": {"values": [1]}}
    assert dict(p.logical) == {"a": 1, "b": 1, "cached": 1}
    assert p.starts == 1 and p.owners == {first}


def _callsite_key(sites):
    _json_value(sites)
    if (type(sites) is not list or
            any(type(row) is not list or len(row) != 3 or
                any(type(value) is not str for value in row) for row in sites)):
        raise _Denied("callsite")
    return hashlib.sha256(_freeze(sorted(sites))).hexdigest()


def test_d05_callsite_multiplicity_reference_and_primitive():
    one = [("a.vi", "b.vi", "call-1")]
    two = one + [("a.vi", "b.vi", "call-2")]
    # Encode the explicit fixture records as JSON arrays, not live tuples.
    one_json, two_json = [[list(x) for x in rows] for rows in (one, two)]
    assert _callsite_key(one_json) != _callsite_key(two_json)
    assert _callsite_key(two_json) == _callsite_key(list(reversed(two_json)))
    members = {"a.vi": "a", "b.vi": "b"}
    assert hashing.component_fingerprint(members, [x[:2] for x in one]) == (
        hashing.component_fingerprint(members, [x[:2] for x in two]))
    from lv_trans.graph.call_graph import parse_call_graph
    assert parse_call_graph("SubVI: b.vi\nSubVI: b.vi").callee_paths == ["b.vi"]


@pytest.mark.parametrize("edges,expected,cyclic", [
    ({"a.vi": ["a.vi"]}, {frozenset({"a.vi"})}, True),
    ({"a.vi": ["b.vi"], "b.vi": ["a.vi"]}, {frozenset({"a.vi", "b.vi"})}, True),
    ({"a.vi": ["b.vi"], "b.vi": []}, {frozenset({"a.vi"}), frozenset({"b.vi"})}, False),
])
def test_d06_scc_partition_primitive_support_reference(edges, expected, cyclic):
    for order in (list(edges), list(reversed(edges))):
        index = ViIndex(root=Path("."))
        index.by_path = {name: Path(name) for name in order}
        graph = DependencyGraph({name: edges[name] for name in order})
        groups = find_scc_groups(graph, index)
        actual = {frozenset(str(path) for path in group.vi_paths) for group in groups}
        assert actual == expected
        if len(edges) == 1:
            assert groups[0].strategy.value == "none"  # Existing classifier, not recursion proof.
        # Independent reachability oracle for the test-only acyclic support profile.
        reach = {name: set(edges[name]) for name in edges}
        for _ in edges:
            reach = {n: children | set().union(*(reach[c] for c in children))
                     for n, children in reach.items()}
        assert any(n in children for n, children in reach.items()) is cyclic
        blocked = any(len(group.vi_paths) > 1 for group in groups) or any(
            node in children for node, children in edges.items())
        assert blocked is cyclic  # Reference acyclic-only support, not production acceptance.


def test_d06_component_hash_boundaries_primitive():
    members = {"a.vi": "revision-a", "b.vi": "revision-b"}
    edges = [("a.vi", "b.vi"), ("b.vi", "a.vi")]
    component = hashing.component_fingerprint(members, edges)
    assert hashing.component_fingerprint(dict(reversed(list(members.items()))),
                                         list(reversed(edges))) == component
    assert hashing.component_fingerprint(dict(members, **{"b.vi": "changed"}), edges) != component
    assert hashing.component_fingerprint(members, edges[:1]) != component
    assert hashing.exported_dependency_fingerprint(component, {"outside.vi": "old"}) != (
        hashing.exported_dependency_fingerprint(component, {"outside.vi": "new"}))


def _closure_view(edges, materials, frontier=()):
    retained = list(frontier)
    for node, children in edges.items():
        if materials.get(node) != "ready":
            retained.append((node, "material_unavailable"))
        for child in children:
            if child not in edges:
                retained.append((child, "unknown_dependency"))
    return {"nodes": sorted(edges), "frontier": sorted(set(retained)), "complete": not retained}


@pytest.mark.parametrize("edges,materials,frontier,expected", [
    ({"a.vi": ["missing.vi"]}, {"a.vi": "ready"}, (), [("missing.vi", "unknown_dependency")]),
    ({"a.vi": []}, {"a.vi": "failed"}, (), [("a.vi", "material_unavailable")]),
    ({"a.vi": []}, {"a.vi": "ready"}, (("a.vi", "budget_truncated"),), [("a.vi", "budget_truncated")]),
])
def test_d07_incomplete_closure_reference(edges, materials, frontier, expected):
    observed = _closure_view(edges, materials, frontier)
    assert observed["frontier"] == expected and not observed["complete"]
    assert _closure_view({"a.vi": []}, {"a.vi": "ready"}) == {
        "nodes": ["a.vi"], "frontier": [], "complete": True}


def test_d07_missing_absolute_identity_primitive(tmp_path):
    missing = tmp_path / "missing.vi"
    resolved, unresolved = resolve_source_dependencies([str(missing)], [])
    assert resolved == [missing.resolve()] and unresolved == []
    assert not missing.exists()  # Retained identity still has no source proof.


_BRANCHES = {"a.vi": ["b.vi", "c.vi"], "b.vi": ["d.vi"], "c.vi": ["e.vi"],
             "d.vi": [], "e.vi": [], "z.vi": []}


@pytest.mark.parametrize("changed,expected", [
    ("d.vi", {"a.vi", "b.vi", "d.vi"}),
    ("a.vi", {"a.vi"}),
])
def test_d08_d09_reverse_changes_primitive(changed, expected):
    before = {name: "old" for name in _BRANCHES}
    after = dict(before, **{changed: "new"})
    a, b = _dag_exports(_BRANCHES, before), _dag_exports(_BRANCHES, after)
    assert {name for name in a if a[name] != b[name]} == expected
    reordered = {name: list(reversed(_BRANCHES[name])) for name in reversed(list(_BRANCHES))}
    assert _dag_exports(reordered, before) == a


def _reference_reusable(edges, states):
    reusable = set()
    for root in edges:
        pending, visited = [root], set()
        good = True
        while pending:
            node = pending.pop()
            if node in visited:
                continue
            visited.add(node)
            if states.get(node) != "success" or node not in edges:
                good = False
                break
            pending.extend(edges[node])
        if good:
            reusable.add(root)
    return reusable


@pytest.mark.parametrize("state", ["failed", "unresolved", "truncated"])
def test_d08_dependency_failure_no_ancestor_reuse_reference(state):
    states = {name: "success" for name in _BRANCHES}
    states["d.vi"] = state
    assert _reference_reusable(_BRANCHES, states) == {"c.vi", "e.vi", "z.vi"}
    assert _reference_reusable(_BRANCHES, dict(states, **{"d.vi": "success"})) == set(_BRANCHES)


@pytest.mark.parametrize("field", ["naming", "formatter", "generator", "target", "abi"])
def test_d10_generation_inputs_reference(field):
    before, after = _facts(), _facts(**{field: "c" if field == "target" else "changed"})
    assert _phase_key("syntax", before) == _phase_key("syntax", after)
    assert _phase_key("ir", before) == _phase_key("ir", after)
    assert _phase_key("code", before) != _phase_key("code", after)
    if field == "target":
        assert hashing.target_entry_hash("export", "python") != hashing.target_entry_hash("export", "c")
    else:
        assert hashing.target_entry_hash("export", "python", **{field: "old"}) != (
            hashing.target_entry_hash("export", "python", **{field: "new"}))


@pytest.mark.parametrize("field", ["suite", "comparator", "runner"])
def test_d11_validation_inputs_reference(field):
    before, after = _facts(), _facts(**{field: "changed"})
    assert _phase_key("code", before) == _phase_key("code", after)
    assert _phase_key("validation", before) != _phase_key("validation", after)
    assert _denial(lambda: _phase_key("code", before, reads={field})) == "undeclared_read"


def _serial_stage_keys(facts):
    """Test-only key composition, not an execution/cache implementation."""
    inputs = dict(facts)
    result = {"extract": _phase_key("extract", inputs)}
    inputs["material"] = hashlib.sha256(_freeze(
        {"extract": result["extract"], "material": facts["material"]})).hexdigest()
    result["syntax"] = _phase_key("syntax", inputs)
    inputs["syntax"] = result["syntax"]
    result["ir"] = _phase_key("ir", inputs)
    inputs["ir"] = result["ir"]
    result["code"] = _phase_key("code", inputs)
    inputs["code"] = result["code"]
    result["validation"] = _phase_key("validation", inputs)
    inputs["validation"] = result["validation"]
    result["eligibility"] = _phase_key("eligibility", inputs)
    return result


@pytest.mark.parametrize("field,expected", [
    ("naming", {"code", "validation", "eligibility"}),
    ("formatter", {"code", "validation", "eligibility"}),
    ("generator", {"code", "validation", "eligibility"}),
    ("suite", {"validation", "eligibility"}),
    ("comparator", {"validation", "eligibility"}),
    ("runner", {"validation", "eligibility"}),
    ("binding_revision", {"eligibility"}),
    ("policy", {"eligibility"}),
    ("run_id", set()), ("receipt_clock", set()), ("transport", set()),
])
def test_d10_d11_d12_downstream_stage_sets_reference(field, expected):
    before = _serial_stage_keys(_facts())
    after = _serial_stage_keys(_facts(**{field: "changed"}))
    assert {stage for stage in before if before[stage] != after[stage]} == expected


@pytest.mark.parametrize("field", ["run_id", "receipt_clock", "transport"])
def test_d12_equivalent_transport_metadata_reference(field):
    assert _phase_key("code", _facts()) == _phase_key("code", _facts(**{field: "new"}))
    # True binding equivalence is an input assumption, not a proof fabricated by this key.
    assert _phase_key("eligibility", _facts()) != _phase_key(
        "eligibility", _facts(binding_revision="non-equivalent"))


def test_d12_revocation_and_cross_domain_reference():
    p = _authorized(_PureFlight(), "a")
    g = p.admit("a")
    p.finish(g, {"domain": "A"})
    p.revoke("a")
    assert _denial(lambda: p.deliver("a")) == "terminal"
    p.exit(g)
    p.authorize("b", "team-B")
    second = p.admit("b", domain="team-B")
    assert second != g and p.starts == 2
    assert _denial(lambda: p.deliver("b")) == "not_ready"
    p.finish(second, {"domain": "B"})
    assert p.deliver("b") == {"domain": "B"}
    assert _denial(lambda: p.admit("unknown")) == "unauthorized"
    assert p.logical["unknown"] == 0


@pytest.mark.parametrize("origin,binding", [
    ("fixture", "diagnostic"), ("raw", "unbound"), ("disk", "observed"),
    ("qualified-memory", "test-only-proof"), ("legacy", "candidate"),
])
def test_d13_provenance_reference(origin, binding):
    actual = _phase_key("syntax", _facts(origin=origin, binding=binding))
    base = _phase_key("syntax", _facts())
    assert (actual == base) is (origin == "fixture" and binding == "diagnostic")
    assert _phase_key("syntax", _facts(origin=origin, binding=binding, transport="cache")) == actual


@pytest.mark.parametrize("order,delivered", [
    (("finish", "deliver", "cancel"), True),
    (("finish", "cancel", "deliver"), False),
    (("cancel", "finish", "deliver"), False),
    (("cancel", "deliver", "finish"), False),
    (("deliver", "finish", "cancel"), False),
    (("deliver", "cancel", "finish"), False),
])
def test_d14_finite_cancel_orders_reference(order, delivered):
    p = _authorized(_PureFlight(), "a")
    g = p.admit("a")
    values = []
    for event in order:
        if event == "finish":
            p.finish(g, {"value": 1})
        elif event == "cancel":
            p.cancel("a")
        elif _denial(lambda: values.append(p.deliver("a"))) == "allowed":
            pass
    assert bool(values) is delivered
    assert p.logical["a"] == 1 and p.starts == 1 and p.owners == {g}
    p.exit(g)
    assert p.owners == set()


@pytest.mark.parametrize("order", list(itertools.permutations(("finish", "deliver", "revoke"))))
def test_d14_finite_revoke_orders_reference(order):
    p = _authorized(_PureFlight(), "a")
    g = p.admit("a")
    values = []
    for event in order:
        if event == "finish":
            p.finish(g, [1])
        elif event == "revoke":
            p.revoke("a")
        else:
            _denial(lambda: values.append(p.deliver("a")))
    assert bool(values) is (order == ("finish", "deliver", "revoke"))
    assert p.owners == {g}


def test_d14_all_cancel_retry_generation_reference():
    p = _authorized(_PureFlight(), "a", "b", "retry")
    g = p.admit("a")
    p.admit("b")
    p.cancel("a")
    assert p.flights[g]["state"] == "working"
    p.cancel("b")
    assert not p.finish(g, ["late"])
    assert not p.cache and p.owners == {g}
    assert _denial(lambda: p.admit("retry", account="a")) == "resource_pending"
    assert p.logical["a"] == 1  # Rejection consumes nothing.
    p.exit(g)
    second = p.admit("retry", account="a")
    assert second == g + 1 and p.logical["a"] == 2 and p.starts == 2
    assert not p.finish(g, ["stale"]) and not p.exit(g)
    assert p.owners == {second} and not p.cache
    p.finish(second, ["current"])
    assert p.deliver("retry") == ["current"]


def test_d14_failure_is_not_cached_reference():
    p = _authorized(_PureFlight(), "a", "retry")
    g = p.admit("a")
    p.fail(g)
    assert not p.cache and _denial(lambda: p.deliver("a")) == "terminal"
    assert _denial(lambda: p.admit("retry", account="a")) == "resource_pending"
    p.exit(g)
    second = p.admit("retry", account="a")
    assert second == 2 and p.logical["a"] == 2


@pytest.mark.parametrize("operation,terminal", [("cancel", "cancelled"), ("revoke", "revoked")])
@pytest.mark.parametrize("outcome", ["failed", "partial"])
def test_d14_failure_preserves_other_terminals_reference(operation, terminal, outcome):
    p = _authorized(_PureFlight(), "a", "b")
    g = p.admit("a")
    p.admit("b")
    getattr(p, operation)("a")
    assert p.fail(g, outcome=outcome)
    assert {name: sub["state"] for name, sub in p.subscribers.items()} == {
        "a": terminal, "b": outcome}
    assert not p.cache and p.owners == {g}
    assert _denial(lambda: p.deliver("a")) == "terminal"
    assert _denial(lambda: p.deliver("b")) == "terminal"
    p.exit(g)
    assert not p.owners


@pytest.mark.parametrize("outcome", ["success", None, False])
def test_d14_unknown_failure_outcome_no_transition_reference(outcome):
    p = _authorized(_PureFlight(), "a")
    g = p.admit("a")
    assert _denial(lambda: p.fail(g, outcome=outcome)) == "failure_outcome"
    assert p.flights[g]["state"] == "working" and p.subscribers["a"]["state"] == "active"
    assert p.owners == {g} and not p.cache and p.logical["a"] == 1


def test_d14_exit_without_result_reference():
    p = _authorized(_PureFlight(), "a")
    g = p.admit("a")
    assert p.exit(g) and not p.owners and not p.cache
    assert _denial(lambda: p.deliver("a")) == "terminal"
    assert not p.finish(g, ["late"])


def test_d14_logical_budget_and_effectful_rejection_reference():
    p = _authorized(_PureFlight(logical_limit=1), "a", "retry", "effect")
    assert _denial(lambda: p.admit("effect", kind="COM")) == "effectful"
    assert p.starts == 0 and p.logical["effect"] == 0
    g = p.admit("a")
    p.cancel("a")
    p.exit(g)
    assert _denial(lambda: p.admit("retry", account="a")) == "logical_budget"
    assert p.logical["a"] == 1 and p.starts == 1


def test_d15_targets_existing_dto_primitive():
    from lv_trans.contracts.conversion import ConversionOptions, ConversionRequest, PolicyRef, SourceSelection
    from lv_trans.contracts.targets import TargetLanguage
    for target in (TargetLanguage.PYTHON, TargetLanguage.C):
        request = ConversionRequest("w2-internal-v1", "test", SourceSelection("single", ("a.vi",)),
                                    (target,), ConversionOptions(target=target),
                                    PolicyRef("legacy-cli", "test", None), "generate")
        assert ConversionRequest.from_dict(request.to_dict()) == request
        assert request.targets == (target,)
    # No new C-only facade was invoked or qualified by this DTO test.


def _target_projection(entry, targets, available):
    if (type(entry) is not str or entry not in ("single", "batch", "topology") or type(targets) is not tuple or
            not targets or any(type(target) is not str for target in targets) or
            len(set(targets)) != len(targets) or any(target not in ("python", "c") for target in targets)):
        raise _Denied("targets")
    return {"internal_candidates": {target: available[target] for target in targets},
            "source_file": "", "requested": targets}


@pytest.mark.parametrize("entry", ["single", "batch", "topology"])
@pytest.mark.parametrize("targets", [("python",), ("c",), ("python", "c")])
def test_d15_entry_projection_reference(entry, targets):
    # Explicit fixture projection; actual entry consumers remain unexercised.
    available = {"python": "private/candidate.py", "c": "private/candidate.c"}
    observed = _target_projection(entry, targets, available)
    expected = {("python",): {"python": "private/candidate.py"},
                ("c",): {"c": "private/candidate.c"},
                ("python", "c"): available}[targets]
    assert observed == {"internal_candidates": expected, "source_file": "", "requested": targets}
    assert _phase_key("ir", _facts()) == _phase_key("ir", _facts(run_id=entry))
    # Legacy emit_c=True remains Python+C; this profile does not redefine that API.
    assert _target_projection(entry, ("python", "c"), available)["requested"] == ("python", "c")


def test_d16_literal_key_preimage_reference():
    facts = _facts(binding="disk", extractor="e1")
    expected = (b'{"facts":{"binding":"disk","domain":"team-A","extractor":"e1",'
                b'"origin":"fixture","source":"' + b"0" * 64 +
                b'"},"schema":"w3-offline-spec-v1","stage":"extract"}')
    assert _phase_key("extract", facts) == hashlib.sha256(expected).hexdigest()
    assert _freeze({"v": True}) != _freeze({"v": 1}) != _freeze({"v": 1.0})


@pytest.mark.parametrize("changes,reason", [
    ({"schema": "future"}, "key_schema"), ({"unknown": "value"}, "key_field"),
    ({"source": True}, "key_value"), ({"source": "not-a-digest"}, "key_fingerprint"),
])
def test_d16_malformed_keys_reference(changes, reason):
    assert _denial(lambda: _phase_key("extract", _facts(**changes))) == reason
    missing = _facts()
    missing.pop("source")
    assert _denial(lambda: _phase_key("extract", missing)) == "key_missing"


@pytest.mark.parametrize("raw,reason", [
    (b'{"a":1,"a":2}', "json_duplicate"), (b"NaN", "json_nonfinite"),
    (b"1e999", "json_nonfinite"), (b'"\xff"', "json_encoding"),
    (b'"\\ud800"', "json_unicode"),
])
def test_d16_decode_rejects_reference(raw, reason):
    assert _denial(lambda: _decode(raw)) == reason


def test_d16_json_no_hooks_cycles_depth_and_unicode_reference():
    calls = []

    class Unknown:
        def __str__(self):
            calls.append("str")
            return "unknown"

        def __iter__(self):
            calls.append("iter")
            return iter(())

    class StringSubclass(str):
        pass

    for value in (Unknown(), StringSubclass("x"), {1: "x"}, (1,), float("inf")):
        assert _denial(lambda: _freeze(value)).startswith("json_")
    assert calls == []
    cycle = []
    cycle.append(cycle)
    assert _denial(lambda: _freeze(cycle)) == "json_cycle"
    nested = 0
    for _ in range(32):
        nested = [nested]
    assert _decode(_freeze(nested)) == nested
    assert _denial(lambda: _freeze([nested])) == "json_depth"
    assert _decode(_freeze({"普通": ["🙂"]})) == {"普通": ["🙂"]}


@pytest.mark.parametrize("value", [True, -1, "1"])
def test_d16_existing_budget_types_primitive(value):
    from lv_trans.contracts.budgets import BudgetPolicy
    with pytest.raises(ValueError):
        BudgetPolicy(stage_attempt=value)


def test_d16_hostile_metaclass_and_instance_hooks_reference():
    calls = []

    class HostileMeta(type):
        def __eq__(cls, other):
            calls.append("meta_eq")
            raise AssertionError("unexpected metaclass equality")

        def __getattribute__(cls, name):
            calls.append("meta_getattribute")
            raise AssertionError("unexpected metaclass attribute")

    class Hostile(metaclass=HostileMeta):
        def __getattribute__(self, name):
            calls.append("instance_getattribute")
            raise AssertionError("unexpected instance attribute")

        def __str__(self):
            calls.append("instance_str")
            raise AssertionError("unexpected string hook")

    value = Hostile()
    inputs = [value, {"value": value}, [value]]
    facts = _facts(schema=value)
    calls.clear()  # Object construction is outside the tested entry points.
    for item in inputs:
        assert _denial(lambda: _freeze(item)) == "json_type"
    assert _denial(lambda: _decode(value)) == "json_bytes"
    assert _denial(lambda: _callsite_key([value])) == "json_type"
    assert _denial(lambda: _phase_key("extract", facts)) == "key_value"
    assert calls == []


class _FaultFlight(_PureFlight):
    """Specific bad implementations used only to validate named oracles."""

    def __init__(self, fault):
        super().__init__()
        self.fault = fault
        self.shared = None

    def _cache_key(self, domain, key):
        return ("all", key) if self.fault == "cross_domain" else super()._cache_key(domain, key)

    def _copy_payload(self, payload):
        if self.fault != "shared_result":
            return super()._copy_payload(payload)
        if self.shared is None:
            self.shared = _decode(payload)
        return self.shared

    def admit(self, subscriber, domain="team-A", key="key", account=None, kind="pure"):
        before = self.starts
        generation = super().admit(subscriber, domain, key, account, kind)
        owner = subscriber if account is None else account
        if self.fault == "free_hit" and generation is None:
            self.logical[owner] -= 1
        if self.fault == "double_worker" and generation is not None and self.starts == before:
            self.starts += 1
        return generation

    def cancel(self, subscriber):
        changed = super().cancel(subscriber)
        if changed and self.fault == "refund":
            self.logical[self.subscribers[subscriber]["account"]] -= 1
        if changed and self.fault == "early_release":
            self.owners.clear()
        return changed

    def deliver(self, subscriber):
        if self.fault == "late_disclosure":
            self.subscribers[subscriber]["state"] = "active"
        return super().deliver(subscriber)

    def exit(self, generation):
        result = super().exit(generation)
        if not result and self.fault == "stale_exit":
            self.owners.clear()
        return result


def _flight_oracle(profile, assertion):
    p = _authorized(profile, "a", "b", "hit")
    g = p.admit("a")
    p.admit("b")
    if assertion == "one_worker":
        _require(p.starts == 1, "one_worker")
    elif assertion in ("no_refund", "owner_until_exit"):
        p.cancel("a")
        _require(p.logical["a"] == 1, "no_refund")
        _require(p.owners == {g}, "owner_until_exit")
    else:
        p.finish(g, {"nested": [1]})
        if assertion == "result_isolation":
            p.deliver("a")["nested"].append(2)
            _require(p.deliver("b") == {"nested": [1]}, "result_isolation")
        elif assertion == "logical_hit":
            p.admit("hit")
            _require(p.logical["hit"] == 1, "logical_hit")
        elif assertion == "late_result":
            p.cancel("a")
            _require(_denial(lambda: p.deliver("a")) == "terminal", "late_result")
        elif assertion == "domain_separation":
            p.exit(g)
            p.authorize("hit", "team-B")
            p.admit("hit", domain="team-B")
            _require(p.starts == 2, "domain_separation")
        elif assertion == "stale_generation":
            p.cancel("a")
            p.cancel("b")
            p.exit(g)
            # Use a different content key to force another physical generation.
            new = p.admit("hit", key="new")
            p.exit(g)
            _require(p.owners == {new}, "stale_generation")


@pytest.mark.parametrize("fault,assertion", [
    ("shared_result", "result_isolation"), ("cross_domain", "domain_separation"),
    ("free_hit", "logical_hit"), ("double_worker", "one_worker"),
    ("refund", "no_refund"), ("early_release", "owner_until_exit"),
    ("late_disclosure", "late_result"), ("stale_exit", "stale_generation"),
])
def test_d04_d12_d14_specific_flight_fault_witness(fault, assertion):
    _flight_oracle(_PureFlight(), assertion)
    with pytest.raises(_ContractViolation, match="^" + assertion + "$") as caught:
        _flight_oracle(_FaultFlight(fault), assertion)
    assert type(caught.value) is _ContractViolation and caught.value.code == assertion
    assert caught.value.args == (assertion,)


@pytest.mark.parametrize("fault", ["whole_graph", "missing_suite", "lost_callsite", "unknown_value"])
def test_d05_d08_d11_d16_specific_value_fault_witness(fault):
    if fault == "whole_graph":
        def oracle(producer):
            before = {name: "old" for name in _BRANCHES}
            after = dict(before, **{"d.vi": "new"})
            _require(producer(before, after) == {"a.vi", "b.vi", "d.vi"}, fault)
        def good(before, after):
            a, b = _dag_exports(_BRANCHES, before), _dag_exports(_BRANCHES, after)
            return {name for name in a if a[name] != b[name]}
        bad = lambda before, after: set(_BRANCHES)
    elif fault == "missing_suite":
        def oracle(producer):
            _require(producer(_facts(suite="one")) != producer(_facts(suite="two")), fault)
        good = lambda facts: _phase_key("validation", facts)
        bad = lambda facts: _phase_key("validation", dict(facts, suite="ignored"))
    elif fault == "lost_callsite":
        def oracle(producer):
            _require(producer([["a", "b", "site1"]]) != producer(
                [["a", "b", "site1"], ["a", "b", "site2"]]), fault)
        good = _callsite_key
        # A reachability-only bad digest deliberately discards the callsite ID.
        bad = lambda sites: hashlib.sha256(_freeze(
            [list(row) for row in sorted({tuple(row[:2]) for row in sites})])).hexdigest()
    else:
        def oracle(producer):
            _require(_denial(lambda: producer(object())) == "json_type", fault)
        good = _freeze
        bad = lambda value: b"{}"
    oracle(good)
    with pytest.raises(_ContractViolation, match="^" + fault + "$") as caught:
        oracle(bad)
    assert type(caught.value) is _ContractViolation and caught.value.code == fault
    assert caught.value.args == (fault,)


# W3-P01: actual pure API assertions; earlier reference profiles remain separate.
def _p01_graph(edges, roots=None, frontier=()):
    from lv_trans.graph import plan as p
    names = set(edges) | {child for values in edges.values() for child in values}
    roots = list(edges) if roots is None else roots
    names.update(roots)
    keys = {name: p.NodeKey(name, "ctx") for name in names}
    value = p.build_dependency_plan(
        [keys[name] for name in edges],
        [p.PlanEdge(keys[parent], keys[child]) for parent, children in edges.items() for child in children],
        roots=[keys[name] for name in roots], frontier=frontier)
    return p, value, keys


def test_p01_d04_literal_closure_layers_and_detached_ownership():
    from dataclasses import FrozenInstanceError
    from lv_trans.graph import plan as p
    a, b, c, d, z = [p.NodeKey(name, "ctx") for name in "abcdz"]
    nodes = [a, b, c, d, z]
    edges = [p.PlanEdge(a, b, "ab"), p.PlanEdge(a, c, "ac"),
             p.PlanEdge(b, d, "bd"), p.PlanEdge(c, d, "cd")]
    roots = [a]
    value = p.build_dependency_plan(nodes, edges, roots=roots)
    assert value.nodes == (a, b, c, d)
    assert value.layers == ((d,), (b, c), (a,))
    assert value.is_closed and value.is_acyclic and value.callsite_complete
    assert len([node for node in value.nodes if node == d]) == 1
    before = value.plan_hash
    nodes.clear()
    edges.clear()
    roots.clear()
    object.__setattr__(a, "locator", "mutated input")
    assert value.nodes[0] == p.NodeKey("a", "ctx") and value.plan_hash == before
    with pytest.raises(FrozenInstanceError):
        value.origin = "changed"
    with pytest.raises(FrozenInstanceError):
        value.nodes[0].context = "changed"


def test_p01_d01_d02_d03_declared_identity_never_guesses_aliases():
    from lv_trans.graph import plan as p
    first = p.NodeKey("/one/same.vi", "lib")
    second = p.NodeKey("/two/same.vi", "lib")
    context = p.NodeKey("/one/same.vi", "other")
    value = p.build_dependency_plan([first, second, context, first], [], roots=[context, second, first])
    assert value.nodes == tuple(sorted((first, second, context)))
    assert len(value.nodes) == 3
    assert value.roots == value.nodes
    assert not hasattr(value, "allowed")  # Identity declarations do not grant qualification.


def test_p01_d05_d16_literal_hash_and_callsite_multiset():
    from lv_trans.graph import plan as p
    a, b = p.NodeKey("a.vi", "ctx"), p.NodeKey("b.vi", "ctx")
    edge = p.PlanEdge(a, b, "call1")
    value = p.build_dependency_plan([b, a], [edge], roots=[a])
    literal = ('{"edges":[[["a.vi","ctx"],["b.vi","ctx"],"call1"]],"frontier":[],'
               '"nodes":[["a.vi","ctx"],["b.vi","ctx"]],"origin":"declared",'
               '"plan_schema":1,"roots":[["a.vi","ctx"]]}')
    assert value.plan_hash == hashlib.sha256(literal.encode("utf-8")).hexdigest()
    assert value.plan_hash == p.build_dependency_plan([a, b], [edge], roots=[a, a]).plan_hash
    more = p.build_dependency_plan([a, b], [edge, p.PlanEdge(a, b, "call2")], roots=[a])
    assert more.plan_hash != value.plan_hash and more.layers == value.layers
    blank = p.PlanEdge(a, b)
    one = p.build_dependency_plan([a, b], [blank], roots=[a])
    two = p.build_dependency_plan([a, b], [blank, blank], roots=[a])
    assert len(two.edges) == 2 and one.plan_hash != two.plan_hash
    assert one.layers == two.layers and not two.callsite_complete
    with pytest.raises(p.PlanInputError, match="^duplicate_callsite$"):
        p.build_dependency_plan([a, b], [edge, edge], roots=[a])


def test_p01_d06_all_three_node_graphs_against_reachability_oracle():
    names = ("a", "b", "c")
    for mask in range(1 << 9):
        edges = {name: [child for j, child in enumerate(names) if mask & (1 << (i * 3 + j))]
                 for i, name in enumerate(names)}
        _, value, keys = _p01_graph(edges)
        reach = {}
        for name in names:
            pending, seen = [name], {name}
            while pending:
                for child in edges[pending.pop()]:
                    if child not in seen:
                        seen.add(child)
                        pending.append(child)
            reach[name] = seen
        expected = {frozenset(other for other in names
                              if other in reach[name] and name in reach[other]) for name in names}
        assert {frozenset(node.locator for node in group.members)
                for group in value.components} == expected, mask
        owner = {node: i for i, group in enumerate(value.components) for node in group.members}
        position = {node: i for i, layer in enumerate(value.layers) for node in layer}
        for group in value.components:
            assert group.cyclic is (len(group.members) > 1 or
                                    group.members[0].locator in edges[group.members[0].locator])
        for parent, children in edges.items():
            for child in children:
                if owner[keys[parent]] != owner[keys[child]]:
                    assert position[keys[child]] < position[keys[parent]], mask


@pytest.mark.parametrize("count,extra", [(1200, False), (10000, True)])
def test_p01_d06_deep_capacity_without_recursion_or_new_limit(count, extra):
    import sys
    names = ["n{:05d}".format(i) for i in range(count)]
    edges = {name: [names[i + 1]] if i + 1 < count else [] for i, name in enumerate(names)}
    if extra:
        for i in range(count - 7):
            edges[names[i]].append(names[i + 7])
    limit = sys.getrecursionlimit()
    _, value, keys = _p01_graph(edges, [names[0]])
    assert len(value.nodes) == count and len(value.components) == count
    assert value.layers == tuple((keys[name],) for name in reversed(names))
    assert value.affected_by([keys[names[-1]]]) == tuple(keys[name] for name in names)
    assert value.is_closed and sys.getrecursionlimit() == limit


@pytest.mark.parametrize("reason", ["failed", "unresolved", "budget_truncated"])
def test_p01_d07_preserves_frontier_and_never_upgrades_failure(reason):
    from lv_trans.graph import plan as p
    a, b, z = [p.NodeKey(name, "ctx") for name in "abz"]
    issue = p.PlanIssue(b, "raw", reason)
    value = p.build_dependency_plan([a, b, z], [p.PlanEdge(a, b)], roots=[a],
                                    frontier=[issue, p.PlanIssue(z, "", "irrelevant")])
    assert value.frontier == (issue,) and not value.is_closed
    assert value.nodes == (a, b)


def test_p01_d07_unknown_root_child_and_issue_are_distinct():
    from lv_trans.graph import plan as p
    a, missing = p.NodeKey("a", "ctx"), p.NodeKey("missing", "ctx")
    edge = p.PlanEdge(a, missing, "call")
    value = p.build_dependency_plan([a], [edge], roots=[a])
    assert value.edges == (edge,) and value.nodes == (a,)
    assert value.frontier == (p.PlanIssue(a, "missing", "unknown_dependency"),)
    assert value.affected_by([missing]) == (a,) and not value.is_closed
    absent = p.build_dependency_plan([a], [], roots=[missing])
    assert absent.nodes == () and absent.layers == ()
    assert absent.frontier == (p.PlanIssue(missing, "", "missing_root"),)
    assert not absent.is_closed
    with pytest.raises(p.PlanInputError, match="^unknown_caller$"):
        p.build_dependency_plan([a], [p.PlanEdge(missing, a)], roots=[a])
    with pytest.raises(p.PlanInputError, match="^unknown_issue_node$"):
        p.build_dependency_plan([a], [], roots=[a], frontier=[p.PlanIssue(missing, "", "failed")])
    empty = p.build_dependency_plan([], [], roots=[])
    assert empty.nodes == empty.layers == empty.components == () and empty.is_closed


@pytest.mark.parametrize("changed,expected", [
    ("d.vi", ("a.vi", "b.vi", "d.vi")), ("a.vi", ("a.vi",)),
])
def test_p01_d08_d09_literal_ancestors_and_unrelated_identity(changed, expected):
    _, value, keys = _p01_graph(_BRANCHES)
    assert tuple(node.locator for node in value.affected_by([keys[changed]])) == expected
    _, one, _ = _p01_graph(_BRANCHES, ["b.vi"])
    other = dict(_BRANCHES, **{"z.vi": ["c.vi"]})
    _, two, _ = _p01_graph(other, ["b.vi"])
    assert one.plan_hash == two.plan_hash  # Truly unreachable sibling is outside readset.
    from lv_trans.graph import plan as p
    reordered = p.build_dependency_plan(list(reversed(value.nodes)), list(reversed(value.edges)),
                                         roots=list(reversed(value.roots)))
    assert reordered == value and reordered.plan_hash == value.plan_hash


def test_p01_d16_no_input_hooks_and_clean_nominal_snapshots():
    from lv_trans.graph import plan as p
    calls = []
    def hook(*args):
        calls.append("called")
        raise AssertionError("opaque hook")
    class Opaque:
        __str__ = __repr__ = __hash__ = __iter__ = __bool__ = __eq__ = hook
    a, b = p.NodeKey("a", "ctx"), p.NodeKey("b", "ctx")
    edge, issue = p.PlanEdge(a, b, "call"), p.PlanIssue(b, "", "failed")
    for item in (a, edge, issue):
        object.__setattr__(item, "__post_init__", hook)
    value = p.build_dependency_plan([a, b], [edge], roots=[a], frontier=[issue])
    assert value.nodes[0] is not a and value.edges[0] is not edge and value.frontier[0] is not issue
    assert "__post_init__" not in value.nodes[0].__dict__
    object.__setattr__(a, "locator", Opaque())
    with pytest.raises(p.PlanInputError, match="^invalid_text$"):
        p.build_dependency_plan([a, b], [], roots=[])
    with pytest.raises(p.PlanInputError, match="^invalid_node$"):
        p.build_dependency_plan([Opaque()], [], roots=[])
    with pytest.raises(p.PlanInputError, match="^invalid_sequence$"):
        p.build_dependency_plan(Opaque(), [], roots=[])
    assert calls == []


@pytest.mark.parametrize("kind,code", [
    ("node", "invalid_text"), ("edge", "invalid_node"), ("issue", "invalid_node"),
])
def test_p01_d16_missing_nominal_fields_reject_stably(kind, code):
    from lv_trans.graph import plan as p
    a = p.NodeKey("a", "ctx")
    cls = {"node": p.NodeKey, "edge": p.PlanEdge, "issue": p.PlanIssue}[kind]
    broken = object.__new__(cls)
    kwargs = {"nodes": [a], "edges": [], "roots": [a], "frontier": []}
    kwargs[{"node": "nodes", "edge": "edges", "issue": "frontier"}[kind]] = [broken]
    with pytest.raises(p.PlanInputError, match="^" + code + "$"):
        p.build_dependency_plan(**kwargs)


@pytest.mark.parametrize("value", ["", "\ud800", None, False, 1])
def test_p01_d16_bad_identity_strings(value):
    from lv_trans.graph import plan as p
    with pytest.raises(p.PlanInputError, match="^invalid_text$"):
        p.NodeKey(value, "ctx")
    with pytest.raises(p.PlanInputError, match="^invalid_text$"):
        p.NodeKey("a", value)


def test_p01_no_filesystem_or_discovery_in_builder_and_adapters(monkeypatch):
    from lv_trans.graph import plan as p
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.dependency import DependencyGraph
    a, b = p.NodeKey("a", "ctx"), p.NodeKey("b", "ctx")
    def denied(*args, **kwargs):
        raise AssertionError("unexpected filesystem/discovery")
    with monkeypatch.context() as patch:
        for name in ("resolve", "open", "is_file", "stat", "glob"):
            patch.setattr(Path, name, denied)
        patch.setattr("lv_trans.graph.discovery.discover_vis", denied)
        patch.setattr("lv_trans.graph.call_graph.parse_call_graph", denied)
        value = p.build_dependency_plan([a, b], [p.PlanEdge(a, b)], roots=[a])
        legacy = p.adapt_dependency_graph(DependencyGraph({"a": ["b"], "b": []}),
                                          ViIndex(Path("."), by_path={"a": None, "b": None}),
                                          {"a": a, "b": b}, roots=[a])
        guide = p.adapt_guide_graph(GuideDependencyGraph(nodes={
            "a": VINode("a", callees=["b"]), "b": VINode("b")}), {"a": a, "b": b}, roots=[a])
    assert value.layers == legacy.layers == guide.layers == ((b,), (a,))
    assert legacy.origin == "legacy_dependency" and guide.origin == "legacy_guide"
    assert not legacy.callsite_complete and not guide.callsite_complete
    assert value.plan_hash != legacy.plan_hash  # Descriptor provenance differs.


def test_p01_legacy_readset_ignores_poisoned_fields_and_never_guesses_stem():
    from lv_trans.graph import plan as p
    from lv_trans.graph.dependency import DependencyGraph
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    class Poison:
        def __getattribute__(self, name):
            raise AssertionError("non-readset accessed")
        def __str__(self):
            raise AssertionError("non-readset stringified")
    a, b = p.NodeKey("/a.vi", "ctx"), p.NodeKey("/one/same.vi", "ctx")
    index = ViIndex(Poison(), by_path={"a": Poison(), "full": Poison()}, by_name_key=Poison())
    graph = DependencyGraph({"a": ["same.vi"], "full": []})
    value = p.adapt_dependency_graph(graph, index, {"a": a, "full": b}, roots=[a])
    assert value.nodes == (a,) and value.edges == ()
    assert value.frontier == (p.PlanIssue(a, "same.vi", "unresolved_dependency"),)
    assert value.affected_by([b]) == ()  # Raw unresolved text cannot invent a NodeKey.
    node = VINode(Poison(), callees=[], callers=Poison(), level=Poison())
    guide = GuideDependencyGraph(nodes={"a": node}, project_vi_paths=Poison(),
                                 library_vi_paths=Poison(), levels=Poison(), conversion_order=Poison())
    result = p.adapt_guide_graph(guide, {"a": a}, roots=[a])
    assert result.nodes == (a,) and result.is_closed and not result.callsite_complete


@pytest.mark.parametrize("mode", ["both_edges", "missing_adjacency", "unresolved"])
def test_p01_legacy_alias_merge_preserves_every_source(mode):
    from lv_trans.graph import plan as p
    from lv_trans.graph.dependency import DependencyGraph
    from lv_trans.graph.discovery import ViIndex
    a, x, y = [p.NodeKey(name, "ctx") for name in ("a", "x", "y")]
    mapping = {"alias1": a, "alias2": a, "x": x, "y": y}
    edges = {"alias1": ["x"], "alias2": ["y"], "x": [], "y": []}
    if mode == "missing_adjacency":
        del edges["alias2"]
    elif mode == "unresolved":
        edges["alias2"] = ["raw missing"]
    graph = DependencyGraph(edges)
    value = p.adapt_dependency_graph(graph, ViIndex(Path("."), by_path=dict.fromkeys(mapping)),
                                     mapping, roots=[a])
    assert value.edges[0] == p.PlanEdge(a, x)
    if mode == "both_edges":
        assert value.nodes == (a, x, y) and value.edges == (p.PlanEdge(a, x), p.PlanEdge(a, y))
        assert value.is_closed
    else:
        assert value.nodes == (a, x) and not value.is_closed
        reason = "legacy_adjacency_missing" if mode == "missing_adjacency" else "unresolved_dependency"
        reference = "alias2" if mode == "missing_adjacency" else "raw missing"
        assert value.frontier == (p.PlanIssue(a, reference, reason),)
    graph.edges.clear()
    mapping.clear()
    assert value.edges[0] == p.PlanEdge(a, x)


def test_p01_guide_alias_library_unknown_is_not_erased():
    from lv_trans.graph import plan as p
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    a, x, y = [p.NodeKey(name, "ctx") for name in ("a", "x", "y")]
    guide = GuideDependencyGraph(nodes={
        "a1": VINode("a1", callees=["x"]), "a2": VINode("a2", is_project_vi=False, callees=["y"]),
        "x": VINode("x"), "y": VINode("y")})
    value = p.adapt_guide_graph(guide, {"a1": a, "a2": a, "x": x, "y": y}, roots=[a])
    assert value.edges == (p.PlanEdge(a, x), p.PlanEdge(a, y))
    assert value.frontier == (p.PlanIssue(a, "a2", "legacy_library_dependencies_unknown"),)
    assert not value.is_closed
    guide.nodes["a1"].callees.append("changed")
    assert len(value.edges) == 2


@pytest.mark.parametrize("bad", ["missing_map", "extra_map", "unknown_caller", "invalid_children"])
def test_p01_legacy_structural_errors_are_explicit(bad):
    from lv_trans.graph import plan as p
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.dependency import DependencyGraph
    a = p.NodeKey("a", "ctx")
    mapping, edges = {"a": a}, {"a": []}
    if bad == "missing_map":
        mapping.clear()
    elif bad == "extra_map":
        mapping["other"] = a
    elif bad == "unknown_caller":
        edges["other"] = []
    else:
        edges["a"] = "not a sequence"
    reason = "identity_map" if bad.endswith("map") else (
        "unknown_caller" if bad == "unknown_caller" else "invalid_sequence")
    with pytest.raises(p.PlanInputError, match="^" + reason + "$"):
        p.adapt_dependency_graph(DependencyGraph(edges), ViIndex(Path("."), by_path={"a": None}),
                                 mapping, roots=[a])


def test_p01_full_project_factory_shares_partition_and_keeps_legacy_projection(monkeypatch):
    from lv_trans.graph import plan as p
    from lv_trans.graph.scc_strategy import SccStrategy
    from lv_trans.graph.discovery import ViIndex

    edges = {'a.vi': ['b.vi', 'c.vi', 'outside.vi'], 'b.vi': ['d.vi'],
             'c.vi': ['d.vi'], 'd.vi': [], 'x.vi': ['y.vi'], 'y.vi': ['x.vi'],
             'self.vi': ['self.vi'], 'solo.vi': []}
    graph = DependencyGraph(edges)
    index = ViIndex(Path('.'), by_path={key: Path(key) for key in edges})
    mapping = {key: p.NodeKey(key, 'fixture') for key in edges}
    issue = p.PlanIssue(mapping['c.vi'], 'c.vi', 'extraction_unavailable')
    calls = []
    original = p.find_scc_partition

    def partition(*args):
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(p, 'find_scc_partition', partition)
    value, groups = p.plan_and_classify_dependency_graph(
        graph, index, mapping, roots=list(mapping.values()), frontier=[issue])
    assert calls == [True]
    assert [[node.locator for node in layer] for layer in value.layers] == [
        ['d.vi', 'self.vi', 'solo.vi', 'x.vi', 'y.vi'],
        ['b.vi', 'c.vi'], ['a.vi']]
    assert [group.group_id for group in groups] == [
        'scc_0_d', 'scc_1_b', 'scc_2_c', 'scc_3_a',
        'scc_4_self', 'scc_5_solo', 'scc_6_y']
    assert groups[-1].strategy is SccStrategy.FORWARD_DECL
    assert all(group.strategy is SccStrategy.NONE for group in groups[:-1])
    assert [(x.node.locator, x.reference, x.reason) for x in value.frontier] == [
        ('a.vi', 'outside.vi', 'unresolved_dependency'),
        ('c.vi', 'c.vi', 'extraction_unavailable')]
    assert not value.is_closed and not value.is_acyclic and not value.callsite_complete
    assert {node.locator for node in value.nodes} == set(edges)
    assert value.roots == value.nodes
    expected = p.adapt_dependency_graph(graph, index, mapping,
        roots=list(mapping.values()), frontier=[issue])
    assert value == expected and value.plan_hash == expected.plan_hash
    before = value.plan_hash
    groups[-1].vi_paths.append(Path('not-in-plan.vi'))
    graph.edges.clear()
    index.by_path.clear()
    object.__setattr__(mapping['a.vi'], 'locator', 'mutated input')
    assert value.nodes[0].locator == 'a.vi' and value.plan_hash == before


@pytest.mark.parametrize('damage,code', [
    ('subset', 'full_roots_required'), ('extra_root', 'full_roots_required'),
    ('alias_locator', 'index_identity'), ('alias_path', 'index_identity'),
    ('two_contexts', 'resolution_context'), ('unknown_caller', 'unknown_caller'),
    ('set_children', 'invalid_sequence'), ('object_child', 'invalid_text'),
    ('object_pseudo', 'invalid_legacy'),
])
def test_p01_full_project_factory_rejects_ambiguous_or_partial_identity(damage, code):
    from lv_trans.graph import plan as p
    from lv_trans.graph.discovery import ViIndex

    graph = DependencyGraph({'a.vi': ['b.vi'], 'b.vi': []})
    index = ViIndex(Path('.'), by_path={key: Path(key) for key in graph.edges})
    mapping = {key: p.NodeKey(key, 'fixture') for key in graph.edges}
    roots = list(mapping.values())
    pseudo = None
    if damage == 'subset':
        roots = roots[:1]
    elif damage == 'extra_root':
        roots.append(p.NodeKey('outside.vi', 'fixture'))
    elif damage == 'alias_locator':
        mapping['b.vi'] = mapping['a.vi']
        roots = list(mapping.values())
    elif damage == 'alias_path':
        index.by_path['b.vi'] = Path('other/b.vi')
    elif damage == 'two_contexts':
        mapping['b.vi'] = p.NodeKey('b.vi', 'other')
        roots = list(mapping.values())
    elif damage == 'unknown_caller':
        graph.edges['outside.vi'] = []
    elif damage == 'set_children':
        graph.edges['a.vi'] = {'b.vi'}
    elif damage == 'object_child':
        graph.edges['a.vi'] = [object()]
    else:
        pseudo = object()
    with pytest.raises(p.PlanInputError, match='^' + code + '$'):
        p.plan_and_classify_dependency_graph(
            graph, index, mapping, roots=roots, pseudo_by_path=pseudo)


def test_p01_full_project_factory_uses_no_filesystem_or_discovery(monkeypatch):
    from lv_trans.graph import plan as p
    from lv_trans.graph.discovery import ViIndex

    paths = {'a.vi': Path('a.vi'), 'b.vi': Path('b.vi')}
    mapping = {key: p.NodeKey(key, 'fixture') for key in paths}
    graph = DependencyGraph({'a.vi': ['b.vi'], 'b.vi': []})
    index = ViIndex(Path('.'), by_path=paths)

    def forbidden(*args, **kwargs):
        raise AssertionError('full project facts attempted filesystem/discovery')

    with monkeypatch.context() as patch:
        for name in ('resolve', 'open', 'is_file', 'stat', 'glob'):
            patch.setattr(Path, name, forbidden)
        patch.setattr('lv_trans.graph.discovery.discover_vis', forbidden)
        patch.setattr('lv_trans.graph.call_graph.parse_call_graph', forbidden)
        value, groups = p.plan_and_classify_dependency_graph(
            graph, index, mapping, roots=list(mapping.values()))
    assert value.layers == ((mapping['b.vi'],), (mapping['a.vi'],))
    assert [group.group_id for group in groups] == ['scc_0_b', 'scc_1_a']


# Actual run-local stage identity contracts; no reference cache/flight is invoked.
def _actual_stage_identity(**changes):
    from lv_trans.application.stages import StageInputIdentity

    values = dict(stage="semantic", domain="accepted-domain",
                  materials=(("pseudo", "x = 1"), ("sdk", {"a": [1, True, None]})),
                  targets=("python",), options={"use_ai": False, "mode": "dev"},
                  epochs=(("generator", 10), ("semantic", 1)),
                  blockers=("source_binding_unverified",))
    values.update(changes)
    return StageInputIdentity.capture(**values)


@pytest.mark.parametrize("change", ["pseudo", "sdk", "order", "target", "options",
                                   "epoch", "domain", "role", "representation"])
def test_actual_stage_identity_invalidates_each_declared_input(change):
    before = _actual_stage_identity()
    changes = {
        "pseudo": {"materials": (("pseudo", "x = 2"), ("sdk", {"a": [1, True, None]}))},
        "sdk": {"materials": (("pseudo", "x = 1"), ("sdk", {"a": [2, True, None]}))},
        "order": {"materials": (("sdk", {"a": [1, True, None]}), ("pseudo", "x = 1"))},
        "target": {"targets": ("python", "c")},
        "options": {"options": {"use_ai": False, "mode": "ci"}},
        "epoch": {"epochs": (("generator", 11), ("semantic", 1))},
        "domain": {"domain": "other-domain"},
        "role": {"materials": (("other-pseudo", "x = 1"), ("sdk", {"a": [1, True, None]}))},
        "representation": {"materials": (("pseudo", b'"x = 1"'), ("sdk", {"a": [1, True, None]}))},
    }
    after = _actual_stage_identity(**changes[change])
    assert before.content_hash != after.content_hash
    assert before.cache_eligible is after.cache_eligible is False
    assert before == _actual_stage_identity()


def test_actual_stage_identity_has_literal_preimage_and_detached_material():
    from dataclasses import FrozenInstanceError
    from lv_trans.application.stages import StageInputIdentity, freeze_stage_value

    material = {"z": [1, False], "a": None}
    encoded = b'["dict",[["z",["list",[1,false]]],["a",null]]]'
    assert freeze_stage_value(material) == encoded
    one = StageInputIdentity.capture("semantic", "domain", (("sdk", material),),
                                    ("python",), {}, (("generator", 10),), ("unverified",))
    assert one.materials == (("sdk", hashlib.sha256(b"json:" + encoded).hexdigest()),)
    key = one.content_hash
    material["z"].append(7)
    assert one.content_hash == key
    other = {"a": None, "z": [1, False]}
    assert freeze_stage_value(other) != encoded
    assert _actual_stage_identity(materials=(("sdk", other),)).content_hash != key
    with pytest.raises(FrozenInstanceError):
        one.domain = "changed"


@pytest.mark.parametrize("damage", ["custom", "subclass", "cycle", "nan", "surrogate", "key"])
def test_actual_stage_identity_refuses_non_inert_values_without_hooks(damage):
    from lv_trans.application.stages import StageIdentityError

    calls = []
    class Custom:
        def __str__(self):
            calls.append("str")
            raise AssertionError("custom hook")
        def __iter__(self):
            calls.append("iter")
            raise AssertionError("custom hook")
    class CustomDict(dict):
        def items(self):
            calls.append("items")
            raise AssertionError("custom hook")
    cycle = []
    cycle.append(cycle)
    value = {"custom": Custom(), "subclass": CustomDict(a=1), "cycle": cycle,
             "nan": float("nan"), "surrogate": "\ud800", "key": {1: "bad"}}[damage]
    with pytest.raises(StageIdentityError):
        _actual_stage_identity(materials=(("sdk", value),))
    assert calls == []


@pytest.mark.parametrize("damage", ["duplicate", "target", "epoch", "blockers", "hash", "schema"])
def test_actual_stage_identity_validates_immutable_contract(damage):
    from dataclasses import replace
    from lv_trans.application.stages import StageIdentityError

    original = _actual_stage_identity()
    changes = {"duplicate": {"materials": original.materials + original.materials[:1]},
               "target": {"targets": ("python", "unknown")},
               "epoch": {"epochs": (("generator", True),)}, "blockers": {"blockers": ()},
               "hash": {"options_sha256": "wrong"}, "schema": {"schema": "future"}}
    with pytest.raises(StageIdentityError):
        replace(original, **changes[damage])


@pytest.mark.parametrize("case", ["material", "schema", "sdk", "sdk_fields", "stage"])
def test_actual_stage_identity_rejects_comparison_hooks_before_invocation(case):
    from dataclasses import replace
    from lv_trans.application.stages import StageIdentityError, StageExecutor
    from lv_trans.application.context import ExecutionContext
    from lv_trans.pipeline.single_vi import _stage_sdk_snapshot
    from lv_trans.sdk import SDKLibrary

    calls = []
    class Meta(type):
        def __eq__(cls, other):
            calls.append("type_eq")
            raise AssertionError("type comparison hook invoked")
        __hash__ = type.__hash__
    class Opaque(metaclass=Meta):
        def __eq__(self, other):
            calls.append("value_eq")
            raise AssertionError("value comparison hook invoked")
        def __ne__(self, other):
            calls.append("value_ne")
            raise AssertionError("value comparison hook invoked")
        def __hash__(self):
            return hash("enums")
    identity = _actual_stage_identity()
    opaque = Opaque()
    sdk = SDKLibrary()
    if case == "sdk_fields":
        del sdk.__dict__["enums"]
        sdk.__dict__[opaque] = {}
        calls.clear()
    with pytest.raises(StageIdentityError):
        if case == "material":
            _actual_stage_identity(materials=(("input", opaque),))
        elif case == "schema":
            replace(identity, schema=opaque)
        elif case == "sdk":
            _stage_sdk_snapshot(opaque)
        elif case == "sdk_fields":
            _stage_sdk_snapshot(sdk)
        else:
            context = ExecutionContext()
            StageExecutor(context, [], []).run(opaque, lambda: pytest.fail("callback entered"),
                                                identity=identity)
            pytest.fail("invalid stage admitted")
    assert calls == []


def _execution_diamond():
    from lv_trans.graph.plan import NodeKey, PlanEdge, build_dependency_plan
    keys = {name: NodeKey(name, "execution-test") for name in ("root", "left", "right", "leaf", "other")}
    links = [("root", "left"), ("root", "right"), ("left", "leaf"), ("right", "leaf")]
    edges = [PlanEdge(keys[a], keys[b], str(index)) for index, (a, b) in enumerate(links)]
    edges.append(PlanEdge(keys["left"], keys["leaf"], "second-callsite"))
    plan = build_dependency_plan(list(keys.values()), edges, roots=[keys["root"], keys["other"]])
    return keys, plan


def test_dependency_executor_real_ready_queue_shared_leaf_and_existing_stage_fees():
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.stages import DependencyExecutor, StageExecutor
    keys, plan = _execution_diamond()
    context = ExecutionContext()
    dispatched, stages, stage_observations, observations = [], [], [], []
    executor = DependencyExecutor(context, observations)
    def component(part):
        StageExecutor(context, stages, stage_observations).run(
            "semantic", lambda: dispatched.append(part.members[0].locator))
    # A caller-first preference cannot bypass dependency readiness or layer order.
    executor.run(plan, component, order=tuple((keys[name],) for name in
        ("root", "left", "right", "leaf", "other")))
    assert dispatched == ["leaf", "other", "left", "right", "root"]
    assert dispatched.count("leaf") == 1
    assert context.ledger.observation()["stage_attempt"] == len(stages) == 5
    assert all(row.status == "returned" and row.callback_exited for row in observations)
    assert all(row.request_id == context.ledger.request_id for row in observations)
    assert len(stage_observations) == len(observations) == 5
    with pytest.raises(ValueError, match="already_started"):
        executor.run(plan, lambda unused: pytest.fail("executed twice"))


def test_dependency_executor_scc_returned_failure_and_frontier_do_not_grant_proof():
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.stages import DependencyExecutor
    from lv_trans.graph.plan import NodeKey, PlanEdge, PlanIssue, build_dependency_plan
    a, b, caller = [NodeKey(name, "scc") for name in ("a", "b", "caller")]
    plan = build_dependency_plan([a, b, caller], [PlanEdge(a, b), PlanEdge(b, a), PlanEdge(caller, a)],
        roots=[caller], frontier=[PlanIssue(a, "outside", "unresolved_dependency")])
    observed, dispatched = [], []
    def callback(part):
        dispatched.append(tuple(node.locator for node in part.members))
        return {"failed": True}
    DependencyExecutor(ExecutionContext(), observed).run(plan, callback)
    assert dispatched == [("a", "b"), ("caller",)]
    assert not plan.is_closed and not plan.is_acyclic
    assert [row.status for row in observed] == ["returned", "returned"]
    assert all(not hasattr(row, "cache_eligible") and not hasattr(row, "execution_authorized")
               for row in observed)


@pytest.mark.parametrize("kind", [RuntimeError, InterruptedError, KeyboardInterrupt, GeneratorExit])
def test_dependency_executor_propagates_original_exception_without_dispatching_caller(kind):
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.stages import DependencyExecutor
    keys, plan = _execution_diamond()
    error = kind("owned component failure")
    called, observed = [], []
    def callback(part):
        called.append(part.members)
        raise error
    with pytest.raises(kind) as raised:
        DependencyExecutor(ExecutionContext(), observed).run(plan, callback,
            order=tuple((keys[name],) for name in ("leaf", "other", "left", "right", "root")))
    assert raised.value is error and len(called) == 1
    assert len(observed) == 1 and observed[0].status == "raised" and observed[0].callback_exited


@pytest.mark.parametrize("damage", ["missing_component", "repeated_member", "wrong_layer",
    "cycle_flag", "foreign_root", "foreign_frontier", "missing_order", "duplicate_order"])
def test_dependency_executor_invalid_plan_is_rejected_before_any_callback(damage):
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.stages import DependencyExecutor
    from lv_trans.graph.plan import NodeKey, PlanIssue, PlanInputError
    keys, plan = _execution_diamond()
    order = None
    if damage == "missing_component":
        plan = replace(plan, components=plan.components[:-1])
    elif damage == "repeated_member":
        plan = replace(plan, components=plan.components + (plan.components[0],))
    elif damage == "wrong_layer":
        plan = replace(plan, layers=tuple(reversed(plan.layers)))
    elif damage == "cycle_flag":
        plan = replace(plan, components=(replace(plan.components[0], cyclic=True),) + plan.components[1:])
    elif damage == "foreign_root":
        plan = replace(plan, roots=(NodeKey("outside", "execution-test"),))
    elif damage == "foreign_frontier":
        plan = replace(plan, frontier=(PlanIssue(NodeKey("outside", "execution-test"), "x", "missing"),))
    elif damage == "missing_order":
        order = tuple(part.members for part in plan.components[:-1])
    else:
        order = tuple(plan.components[0].members for unused in plan.components)
    observed = []
    with pytest.raises(PlanInputError, match="invalid_execution_plan"):
        DependencyExecutor(ExecutionContext(), observed).run(plan,
            lambda unused: pytest.fail("invalid plan executed"), order=order)
    assert observed == []


def test_dependency_executor_deep_graph_dispatches_each_recorded_node_once():
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.stages import DependencyExecutor
    from lv_trans.graph.plan import NodeKey, PlanEdge, build_dependency_plan
    nodes = [NodeKey(str(index), "deep-execution") for index in range(10000)]
    plan = build_dependency_plan(nodes, [PlanEdge(nodes[i], nodes[i - 1]) for i in range(1, len(nodes))],
                                 roots=[nodes[-1]])
    called, observed = [], []
    DependencyExecutor(ExecutionContext(), observed).run(plan,
        lambda part: called.append(int(part.members[0].locator)))
    assert called == list(range(10000)) and len(observed) == 10000


def test_dependency_executor_child_uses_same_application_context_and_observation_bank():
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    keys, plan = _execution_diamond()
    application = compose_conversion(ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
    child = application.child()
    child.execute_dependency_plan(plan, lambda unused: None)
    assert child.context is application.context
    assert child.dependency_attempts is application.dependency_attempts
    assert len(application.dependency_attempts) == 5
    assert application.context.ledger.observation()["stage_attempt"] == 0


@pytest.mark.parametrize("damage", ["paths", "edges", "levels", "order", "extra_level", "opaque_callee"])
def test_scanner_execution_candidate_rejects_changed_public_graph(damage):
    from lv_trans.graph.project_scanner import GuideDependencyGraph, ProjectScanner, VINode, _norm_key
    graph = GuideDependencyGraph(project_vi_paths=["leaf.vi", "caller.vi"], nodes={
        "leaf.vi": VINode("leaf.vi"), "caller.vi": VINode("caller.vi", callees=["leaf.vi"])})
    ProjectScanner._topological_sort(graph, {_norm_key(path): path for path in graph.project_vi_paths})
    assert ProjectScanner._execution_plan(graph) is not None
    if damage == "paths": graph.project_vi_paths.reverse()
    elif damage == "edges": graph.nodes["caller.vi"].callees.clear()
    elif damage == "levels": graph.levels[0].append("outside.vi")
    elif damage == "order": graph.conversion_order.reverse()
    elif damage == "extra_level": graph.levels[99] = []
    else:
        class Opaque:
            def __eq__(self, other):pytest.fail("opaque comparison called")
        graph.nodes["caller.vi"].callees.append(Opaque())
    assert ProjectScanner._execution_plan(graph) is None


@pytest.mark.parametrize('stage', ['semantic', 'codegen', 'review'])
@pytest.mark.parametrize('change', ['none', 'source', 'record', 'unbound'])
def test_nonfixture_stage_recovery_requires_current_extraction_material(tmp_path, monkeypatch, stage, change):
    import json
    from lv_trans.batch.freshness import make_extraction_record
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'output', ai_runtime=app.model_runtime,
        conversion_application=app, use_llm_codegen=False)
    path = tmp_path / 'source.vi'
    path.write_bytes(b'explicit synthetic VI bytes; not a LabVIEW fixture')
    record = tmp_path / 'extract.json'
    record.write_text(json.dumps(make_extraction_record(path, 'result = 1', '',
        producer='isolated-test')), encoding='utf-8')
    original = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail():
                raise RuntimeError('controlled source-bound stage failure')
            return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    factory = pipeline.frontend_retry_materials if stage == 'semantic' else pipeline.artifact_retry_materials
    with factory(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        options = dict(pseudo='result = 1', subvi_info='') if change == 'unbound' else dict(extraction_record=record)
        with pytest.raises(RuntimeError, match='controlled source-bound'):
            pipeline.run(path, use_fixture=False, export_ir=False, **options)
        monkeypatch.setattr(app, 'attempt', original)
        if change == 'source':
            path.write_bytes(b'changed')
        elif change == 'record':
            record.write_text('{}', encoding='utf-8')
        before = len(app.stage_attempts)
        if change != 'none':
            with pytest.raises(FrontendRetryError):
                retry.retry('only-selected-stage')
            assert len(app.stage_attempts) == before
        else:
            value = retry.retry('only-selected-stage')
            assert value['effects']['applied'] is False
            retry.retry('only-selected-stage')
            assert len(app.stage_attempts) == before + 1
            assert app.stage_attempts[-1].stage == stage


def _polymorphic_source(tmp_path, name='library'):
    library = tmp_path / name
    library.mkdir()
    wrapper, instance = library / 'poly.vi', library / 'child.vi'
    wrapper.write_bytes(b'\x08child.vi')
    instance.write_bytes(b'explicit synthetic instance')
    return wrapper, instance, 'result = vibridge.polymorphicSubVI(r"' + str(wrapper) + '", selection=0, args=[value])'


@pytest.mark.parametrize('stage', ['semantic', 'codegen', 'review'])
@pytest.mark.parametrize('change', ['none', 'wrapper', 'instance'])
def test_nonfixture_polymorphic_stage_recovery(tmp_path, monkeypatch, stage, change):
    import json
    from lv_trans.batch.freshness import make_extraction_record
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application.polymorphic_materials import ResolutionMaterialError
    from lv_trans.common.polymorphic import active_resolution
    wrapper, instance, pseudo = _polymorphic_source(tmp_path)
    source, record = tmp_path / 'source.vi', tmp_path / 'extract.json'
    source.write_bytes(b'explicit synthetic root')
    record.write_text(json.dumps(make_extraction_record(source, pseudo, '', producer='isolated-test')), encoding='utf-8')
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'out', ai_runtime=app.model_runtime,
        conversion_application=app, use_llm_codegen=False)
    fetched = []
    def fetch(path, need_pic=False):
        fetched.append(str(path))
        return '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(instance) + '", value)[0]\n' + chr(96) * 3
    monkeypatch.setattr(pipeline.agent.client, 'get_subvi_info', fetch)
    monkeypatch.setattr(app, 'owner_call', lambda owner, callback: callback())
    original = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail():
                callback()
                raise RuntimeError('controlled polymorphic stage failure')
            return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    factory = pipeline.frontend_retry_materials if stage == 'semantic' else pipeline.artifact_retry_materials
    with factory(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='controlled polymorphic'):
            pipeline.run(source, use_fixture=False, extraction_record=record, export_ir=False)
        monkeypatch.setattr(app, 'attempt', original)
        assert retry._payload is not None, retry.reason
        assert retry._source_material.resolutions
        assert list(retry._source_material.resolutions[0].rows.values())[0]['result'] == str(instance)
        calls, attempts = list(fetched), len(app.stage_attempts)
        if change != 'none':
            (wrapper if change == 'wrapper' else instance).write_bytes(b'changed bytes')
            with pytest.raises((FrontendRetryError, ResolutionMaterialError)):
                retry.retry('polymorphic')
            assert len(app.stage_attempts) == attempts
        else:
            candidate = retry.retry('polymorphic')
            assert candidate['effects']['applied'] is False
            retry.retry('polymorphic')
            assert len(app.stage_attempts) == attempts + 1
            assert app.stage_attempts[-1].stage == stage
        assert fetched == calls
        assert active_resolution() is None


@pytest.mark.parametrize('change', ['none', 'directory', 'resolver', 'validator', 'version', 'cancel', 'alias', 'exception', 'missing'])
def test_polymorphic_material_dispatch_and_invalidation(tmp_path, monkeypatch, change):
    from contextlib import nullcontext
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.application.polymorphic_materials import ResolutionMaterial, ResolutionMaterialError, replay_resolutions
    from lv_trans.common import polymorphic
    from lv_trans.parser import PseudocodeParser
    from lv_trans.registry import hashing
    app = _pure_facts_application()
    captured = []
    for name in ('first', 'second'):
        wrapper, instance, pseudo = _polymorphic_source(tmp_path, name)
        material = ResolutionMaterial(app.context, tmp_path / (name + '.vi'), pseudo, 65536)
        material.parse(PseudocodeParser())
        material.check()
        captured.append((material, wrapper, instance))
    material, wrapper, instance = captured[0]
    if change == 'directory':
        instance.rename(instance.with_name('other.vi'))
    elif change == 'resolver':
        monkeypatch.setattr(polymorphic, '_resolve_selection', lambda *args: str(instance))
    elif change == 'validator':
        from lv_trans.batch import freshness
        monkeypatch.setattr(freshness, '_capture_file', lambda *args: pytest.fail('changed validator executed'))
    elif change == 'version':
        monkeypatch.setattr(hashing, 'IR_VERSION', hashing.IR_VERSION + 1)
    elif change == 'cancel':
        app.context.cancel()
    elif change == 'alias':
        next(iter(material.rows.values()))['selection'] = 9
    if change in ('directory', 'resolver', 'validator', 'version', 'cancel', 'alias'):
        with pytest.raises((ResolutionMaterialError, AdmissionRejected, OSError)):
            with replay_resolutions(item[0] for item in captured):
                pytest.fail('invalid material entered execution')
    else:
        with pytest.raises(RuntimeError, match='original exception') if change == 'exception' else nullcontext():
            with replay_resolutions(item[0] for item in captured):
                for _, path, child in captured:
                    assert polymorphic.resolve_selection(path, 0) == str(child)
                if change == 'missing':
                    with pytest.raises(ResolutionMaterialError, match='not_captured'):
                        polymorphic.resolve_selection(wrapper, 1)
                if change == 'exception':
                    raise RuntimeError('original exception')
    assert polymorphic.active_resolution() is None
    assert polymorphic._TRACE.get() is None


@pytest.mark.parametrize('locator', ['wrapper', 'instance', 'directory'])
def test_polymorphic_original_locator_revalidated_without_link_creation(tmp_path, monkeypatch, locator):
    from pathlib import Path
    from lv_trans.application.polymorphic_materials import ResolutionMaterial, ResolutionMaterialError
    from lv_trans.parser import PseudocodeParser
    wrapper, instance, pseudo = _polymorphic_source(tmp_path)
    observed = {'wrapper': wrapper, 'instance': instance, 'directory': wrapper.parent}[locator]
    native_resolve = Path.resolve
    # Synthetic locator mapping exercises identity logic without OS link creation.
    target = [tmp_path / 'original-target']
    def redirected(path, *args, **kwargs):
        return target[0] if path == observed else native_resolve(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'resolve', redirected)
    app = _pure_facts_application()
    material = ResolutionMaterial(app.context, tmp_path / 'root.vi', pseudo, 65536)
    material.parse(PseudocodeParser())
    material.check()
    target[0] = tmp_path / 'replacement-target'
    with pytest.raises(ResolutionMaterialError, match='(source|search)_changed'):
        material.check()


def test_polymorphic_dynamic_helper_keeps_normal_parse_but_cannot_recover(tmp_path, monkeypatch):
    from lv_trans.common import polymorphic
    from lv_trans.parser import PseudocodeParser
    from lv_trans.application.polymorphic_materials import ResolutionMaterialError
    _, _, pseudo = _polymorphic_source(tmp_path)
    app = _pure_facts_application()
    calls = []
    def helper(path, selection):
        calls.append(selection)
        return str(tmp_path / ('instance-{}.vi'.format(len(calls))))
    monkeypatch.setattr(polymorphic, '_resolve_selection', helper)
    with app.facts_pool.request(app.context):
        values = [app.facts_access.parse(PseudocodeParser(), tmp_path / 'root.vi', pseudo) for _ in range(2)]
        with pytest.raises(ResolutionMaterialError, match='unavailable'):
            app.facts_access.resolution_materials(tmp_path / 'root.vi')
    assert calls == [0, 0]
    assert values[0].operations[0].attrs['instance_path'] != values[1].operations[0].attrs['instance_path']
    assert app.facts_pool.last_observation.hits == 0


@pytest.mark.parametrize('change', ['budget', 'read_race', 'unresolved'])
def test_polymorphic_material_incomplete_capture_never_enables_recovery(tmp_path, monkeypatch, change):
    from pathlib import Path
    from lv_trans.application.polymorphic_materials import ResolutionMaterial, ResolutionMaterialError
    from lv_trans.parser import PseudocodeParser
    wrapper, instance, pseudo = _polymorphic_source(tmp_path)
    if change == 'unresolved':
        pseudo = pseudo.replace('selection=0', 'selection=2')
    if change == 'read_race':
        read = Path.read_bytes
        def changed_read(path):
            value = read(path)
            if path == wrapper:
                path.write_bytes(b'\x08other.vi')
            return value
        monkeypatch.setattr(Path, 'read_bytes', changed_read)
    app = _pure_facts_application()
    material = ResolutionMaterial(app.context, tmp_path / 'root.vi', pseudo, 64 if change == 'budget' else 65536)
    ast = material.parse(PseudocodeParser())
    assert ast.operations
    with pytest.raises(ResolutionMaterialError):
        material.check()
    if change == 'budget':
        assert material.reason == 'polymorphic_material_byte_limit'
        assert not material.rows


@pytest.mark.parametrize('change', ['instance', 'cancel', 'replacement'])
def test_polymorphic_recovered_material_rechecked_at_component_commit(tmp_path, change):
    from lv_trans.application.polymorphic_materials import ResolutionMaterial, ResolutionMaterialError
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.parser import PseudocodeParser
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.component import ComponentEffects
    _, instance, pseudo = _polymorphic_source(tmp_path)
    root = tmp_path / 'root.vi'
    app = _pure_facts_application()
    material = ResolutionMaterial(app.context, root, pseudo, 65536)
    material.parse(PseudocodeParser())
    base = SDKLibrary()
    component = ComponentEffects(base, app.context, [root])
    component.retain_source_material(material)
    component.working.enums['candidate'] = {'value': 1}
    independent = {'value': 9}
    def final_validation():
        if change == 'instance':
            instance.write_bytes(b'replaced after successful recovery')
        elif change == 'cancel':
            app.context.cancel()
        else:
            base.enums['independent'] = independent
    with pytest.raises((ResolutionMaterialError, AdmissionRejected, ValueError)):
        component.commit_local(final_validation)
    assert not component.committed and 'candidate' not in base.enums
    if change == 'replacement':
        assert base.enums['independent'] is independent
    component.close()
    assert not component.active and not component._source_materials


@pytest.mark.parametrize('stage', ['syntax', 'ir', 'code'])
def test_cross_request_actual_pure_stage_consumers(tmp_path, stage):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.parser import PseudocodeParser
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    shared = SharedPureFacts()
    path, pseudo = tmp_path / 'shared.vi', 'result = 1'
    results = []
    for unused in range(2):
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        with app.facts_pool.request(app.context):
            if stage == 'syntax':
                value = app.facts_access.parse(PseudocodeParser(), path, pseudo)
            elif stage == 'ir':
                enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
                value = build_module_from_enriched(enriched, path, '', SDKLibrary(), pseudo=pseudo,
                    facts_access=app.facts_access)
            else:
                value = app.facts_access.emit_typed(_typed_emission_prepared(tmp_path), 'python', TypedPythonEmitter)
            results.append(value)
        assert app.facts_pool.last_observation.computed == 1
    assert shared.computed == 1 and shared.hits == 1
    assert results[0] is not results[1]
    assert shared._pending == {}


def _pure_facts_application():
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    return compose_conversion(ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)


def test_cross_request_ir_binds_complete_native_sdk_and_repeats_effects(tmp_path):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.application.ir_materials import freeze
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.sdk import SDKLibrary
    shared = SharedPureFacts()
    path, child = tmp_path / 'parent.vi', tmp_path / 'child.vi'
    pseudo = 'result = vibridge.subvi(r"' + str(child) + '", value)[0]'
    outputs = []
    for function in ('original', 'original', 'replacement'):
        sdk = SDKLibrary()
        sdk.add_converted_vi(str(child), {'function_name': function, 'params': [{'name': 'value'}],
            'returns': [{'name': 'result'}]}, 'def ' + function + '(value): return value')
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        baseline = build_module_from_pseudo(path, pseudo, '', sdk)
        from lv_trans.application.producer_materials import _capture
        before = _capture(sdk)
        with app.facts_pool.request(app.context):
            module = app.attempt('semantic', lambda: build_module_from_pseudo(path, pseudo, '', sdk,
                facts_access=app.facts_access))
        assert freeze(module) == freeze(baseline)
        assert _capture(sdk) == before
        assert len(app.stage_attempts) == 1
        outputs.append(freeze(module))
    assert outputs[0] == outputs[1] and outputs[1] != outputs[2]
    # Syntax is shared across all three; IR is reused only for the exact SDK.
    assert shared.computed == 3 and shared.hits == 3


@pytest.mark.parametrize('stage', ['semantic', 'codegen', 'review'])
@pytest.mark.parametrize('change', ['none', 'profile', 'implementation'])
def test_nonfixture_source_text_profile_stage_recovery(tmp_path, monkeypatch, stage, change):
    import json
    from test_ir_dataflow import _source_ledger_text
    from lv_trans.batch.freshness import make_extraction_record
    from lv_trans.ir import source_ledger
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    app = _pure_facts_application()
    app.source_text_profile = source_ledger.SourceTextProfile()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'out', ai_runtime=app.model_runtime,
        conversion_application=app, use_llm_codegen=False)
    path = tmp_path / 'Calculation.vi'
    path.write_bytes(b'synthetic source bytes only')
    pseudo = _source_ledger_text()
    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(path) + '", x)[0]\n' + chr(96) * 3
    record = tmp_path / 'extract.json'
    record.write_text(json.dumps(make_extraction_record(path, pseudo, info, producer='isolated-test')), encoding='utf-8')
    original = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail():
                raise RuntimeError('controlled source profile failure')
            return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    factory = pipeline.frontend_retry_materials if stage == 'semantic' else pipeline.artifact_retry_materials
    with factory(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='controlled source profile'):
            pipeline.run(path, use_fixture=False, extraction_record=record, export_ir=False)
        monkeypatch.setattr(app, 'attempt', original)
        assert retry._payload is not None, retry.reason
        if change == 'profile':
            app.source_text_profile = source_ledger.SourceTextProfile()
        elif change == 'implementation':
            monkeypatch.setattr(source_ledger, 'validate_module', lambda *a, **kw: None)
        if change != 'none':
            with pytest.raises(FrontendRetryError):
                retry.retry('profile-stage')
        else:
            result = retry.retry('profile-stage')
            assert not result['effects']['applied']
            if stage == 'semantic':
                assert result['prepared'].internal.pseudo == pseudo
            elif stage == 'codegen':
                assert result['value'][2]['source_operation_ledger']['qualification'] == 'text-completeness-only'
            else:
                assert result['value'].source
        assert source_ledger.active_profile() is None


def test_cross_request_validation_reuses_only_static_rules(tmp_path):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.pipeline.validate import validate_conversion_result
    shared = SharedPureFacts()
    rows = []
    for success in (True, False):
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        with app.facts_pool.request(app.context):
            rows.append(validate_conversion_result(source='result = 1', vi_name='one',
                run_result={'run_ok': success}, subvi_checks=[] if success else [{'status': 'manual'}]))
    assert shared.computed == shared.hits == 1
    assert rows[0]['result_ok'] and not rows[1]['result_ok']
    assert rows[0]['checks'][-1] == {'item': 'runtime', 'ok': True}
    assert rows[1]['checks'][-1] == {'item': 'runtime', 'ok': False}
    assert rows[1]['checks'][2]['pending'] == 1


def test_shared_validation_rejects_changed_regex_defaults(monkeypatch):
    import re
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.pipeline.validate import validate_conversion_result
    shared = SharedPureFacts()
    def invoke():
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        with app.facts_pool.request(app.context):
            return validate_conversion_result(source='CTL_X.t', vi_name='default-flags')
    assert invoke()['checks'][1]['ok']
    assert shared.computed == 1
    monkeypatch.setattr(re.search, '__defaults__', (re.IGNORECASE,))
    assert not invoke()['checks'][1]['ok']
    assert shared.hits == 0


def test_shared_sdk_ir_restores_only_current_request_aliases(tmp_path):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    shared = SharedPureFacts()
    path, child = tmp_path / 'parent.vi', tmp_path / 'child.vi'
    text = 'result = vibridge.subvi(r"' + str(child) + '", value)[0]'
    items = []
    for unused in range(2):
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        enriched = EnrichedVI_AST(PseudocodeParser().parse(path, text))
        sdk = SDKLibrary()
        with app.facts_pool.request(app.context):
            module = build_module_from_enriched(enriched, path, '', sdk, pseudo=text,
                facts_access=app.facts_access)
        assert module.body[0].attrs['targets'] is enriched.ast.operations[0].result_vars
        items.append((enriched, module))
    assert shared.computed == shared.hits == 1
    items[1][1].body[0].attrs['targets'].append('current consumer')
    assert items[1][0].ast.operations[0].result_vars[-1] == 'current consumer'
    assert items[0][0].ast.operations[0].result_vars == ['result']
    assert items[0][1].body[0].attrs['targets'] == ['result']


@pytest.mark.parametrize('kind', ['constant', 'named_bundle', 'index_array', 'for_loop', 'case',
                                  'polymorphic_subvi_call', 'advisor_graph_cycle'])
def test_complex_ir_shared_consumer_preserves_native_output_and_nested_identity(tmp_path, kind):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.application.ir_materials import freeze
    from lv_trans.ast.models import OpKind, OpNode, VI_AST
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.sdk import SDKLibrary
    shared = SharedPureFacts()
    path = tmp_path / 'complex.vi'
    for nested in ('first', 'first', 'changed'):
        op = OpNode(OpKind(kind), 'value = main_diagram.addNumericConstant(value=3)',
            result_vars=['value'], attrs={'base': 'cluster', 'fields': {'a': 'value'}},
            body_ops=[OpNode(OpKind.ASSIGN, attrs={'expr': nested})],
            case_branches={'True': [OpNode(OpKind.RAW, source_line=nested)]})
        enriched = EnrichedVI_AST(VI_AST(str(path), path.stem, operations=[op]))
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        baseline = build_module_from_enriched(enriched, path, '', SDKLibrary())
        with app.facts_pool.request(app.context):
            actual = build_module_from_enriched(enriched, path, '', SDKLibrary(), facts_access=app.facts_access)
        assert freeze(actual) == freeze(baseline)
        assert actual is not baseline
    assert shared.computed == 2 and shared.hits == 1


@pytest.mark.parametrize('target', ['python', 'c'])
def test_source_bound_ir_and_emission_reuse_values_without_reusing_qualification(tmp_path, target):
    from test_ir_dataflow import _source_ledger_text
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.ir.source_ledger import SourceTextProfile, source_text_support, validate_module
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.codegen import generate_from_ir
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.sdk import SDKLibrary
    shared = SharedPureFacts()
    path = tmp_path / 'source_bound.vi'
    pseudo = _source_ledger_text()
    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(path) + '", x)[0]\n' + chr(96) * 3
    results = []
    for unused in range(2):
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        with source_text_support(SourceTextProfile()), app.facts_pool.request(app.context):
            module = build_module_from_pseudo(path, pseudo, info, SDKLibrary(), facts_access=app.facts_access)
            validate_module(module, required=True)
            results.append(generate_from_ir(module, [], TargetLanguage(target), sdk=SDKLibrary(),
                facts_access=app.facts_access))
        assert results[-1][2]['source_operation_ledger']['qualification'] == 'text-completeness-only'
    assert results[0] == results[1]
    assert shared.computed == shared.hits and shared.hits >= 3


@pytest.mark.parametrize('change', ['none', 'dependency', 'uncaptured', 'fetch_error', 'reply_budget'])
def test_nonfixture_frontend_replays_only_observed_dependency_text(tmp_path, monkeypatch, change):
    import json
    from lv_trans.batch.freshness import make_extraction_record
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'output', ai_runtime=app.model_runtime,
        conversion_application=app, use_llm_codegen=False)
    source, child = tmp_path / 'parent.vi', tmp_path / 'child.vi'
    source.write_bytes(b'parent'); child.write_bytes(b'child')
    pseudo = 'result = vibridge.subvi(r"' + str(child) + '", value)[0]'
    record = tmp_path / 'extract.json'
    record.write_text(json.dumps(make_extraction_record(source, pseudo, '', producer='isolated-test')), encoding='utf-8')
    fetched = []
    def fetch(path, need_pic=False):
        fetched.append(str(path))
        if change == 'fetch_error':
            raise RuntimeError('synthetic unavailable dependency')
        if change == 'reply_budget':
            # The response individually fits the session limit but exceeds the
            # capacity left after retaining the original SDK and source record.
            material = pipeline._frontend_retry._source_material
            return 'x' * (material.response_budget + 1)
        return '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(child) + '", value)[0]\n' + chr(96) * 3
    monkeypatch.setattr(pipeline.agent.client, 'get_subvi_info', fetch)
    # The synthetic owner never activates COM; the original callback still runs.
    monkeypatch.setattr(app, 'owner_call', lambda owner, callback: callback())
    original = app.attempt
    def fault(stage, callback, *args, **kwargs):
        if stage == 'semantic':
            def fail():
                if change != 'uncaptured':
                    callback()
                raise RuntimeError('controlled dependency stage failure')
            return original(stage, fail, *args, **kwargs)
        return original(stage, callback, *args, **kwargs)
    with pipeline.frontend_retry_materials(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='controlled dependency'):
            pipeline.run(source, extraction_record=record, use_fixture=False, export_ir=False)
        monkeypatch.setattr(app, 'attempt', original)
        if change == 'dependency':
            child.write_bytes(b'changed child')
        calls = list(fetched)
        if change == 'none':
            result = retry.retry('replay')
            assert not result['prepared'].pending_signatures
            assert result['sdk_candidate'].get_subvi_signature(str(child)) is not None
        else:
            with pytest.raises(FrontendRetryError):
                retry.retry('replay')
        assert fetched == calls


@pytest.mark.parametrize('stage', ['syntax', 'ir', 'code', 'validation'])
def test_cross_request_pure_consumer_version_and_value_invalidation(tmp_path, monkeypatch, stage):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.registry import hashing
    from lv_trans.parser import PseudocodeParser
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.pipeline.validate import validate_conversion_result
    shared = SharedPureFacts()
    def invoke(text):
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        path = tmp_path / 'version.vi'
        with app.facts_pool.request(app.context):
            if stage == 'syntax':
                return app.facts_access.parse(PseudocodeParser(), path, text)
            if stage == 'ir':
                return build_module_from_enriched(EnrichedVI_AST(PseudocodeParser().parse(path, text)),
                    path, '', SDKLibrary(), pseudo=text, facts_access=app.facts_access)
            if stage == 'code':
                prepared = _typed_emission_prepared(tmp_path)
                prepared.module.vi_name = text
                return app.facts_access.emit_typed(prepared, 'python', TypedPythonEmitter)
            return validate_conversion_result(source=text, vi_name='version')
    invoke('result = 1'); invoke('result = 1')
    assert shared.computed == 1 and shared.hits == 1
    invoke('result = 2')
    assert shared.computed == 2
    monkeypatch.setattr(hashing, 'COMPAT_VERSION', str(hashing.COMPAT_VERSION) + '-changed')
    invoke('result = 1')
    assert shared.computed == 3 and shared.hits == 1


@pytest.mark.parametrize('stage', ['normalize', 'syntax', 'scanner', 'references'])
def test_shared_syntax_rejects_in_place_implementation_change(tmp_path, monkeypatch, stage):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.compat import normalizer, parse_raw_output
    from lv_trans.parser.pseudocode_parser import PseudocodeParser
    from lv_trans.graph import project_scanner, call_graph
    shared = SharedPureFacts()
    def invoke():
        app = _pure_facts_application()
        app.facts_pool._shared_rules = shared
        with app.facts_pool.request(app.context):
            if stage == 'normalize':
                return app.facts_access.normalize(parse_raw_output(tmp_path / 'x.vi', 'result = 1', ''), normalizer.normalize_advisor_output)
            if stage == 'syntax':
                return app.facts_access.parse(PseudocodeParser(), tmp_path / 'x.vi', 'result = 1')
            if stage == 'scanner':
                return app.facts_access.scanner_dependencies('x', '', project_scanner.ProjectScanner._extract_dependencies)
            return app.facts_access.subvi_references('x', '', call_graph.parse_call_graph)
    invoke()
    assert shared.computed == 1
    original = {'normalize': normalizer.normalize_advisor_output, 'syntax': PseudocodeParser.parse,
                'scanner': project_scanner.ProjectScanner._extract_dependencies, 'references': call_graph.parse_call_graph}[stage]
    def replacement(*args, **kwargs):
        return 'current changed implementation'
    monkeypatch.setattr(original, '__code__', replacement.__code__)
    assert invoke() == 'current changed implementation'
    assert shared.hits == 0


def test_pure_facts_native_ast_and_normalized_material_are_detached(tmp_path):
    from dataclasses import asdict
    from lv_trans.compat import normalize_advisor_output, parse_raw_output
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    raw = parse_raw_output(tmp_path / "one.vi",
        'ctl_Input=panel.addNumericControl(label="Input", is_indicator=False, dtype="DBL", data=[1,2])\nresult = 1\n', "")
    access = application.facts_access
    with application.facts_pool.request(application.context):
        internal = access.normalize(raw, normalize_advisor_output)
        expected = asdict(internal)
        internal.connector_contract["unexpected"] = "consumer mutation"
        internal.pseudo = "wrong"
        second = access.normalize(raw, normalize_advisor_output)
        assert asdict(second) == expected
        first = access.parse(PseudocodeParser(), tmp_path / "one.vi", second.pseudo)
        expected_ast = asdict(first)
        first.input_controls[0].attrs["default"].append(99)
        first.operations[0].inputs.append("mutated")
        third = access.parse(PseudocodeParser(), tmp_path / "one.vi", second.pseudo)
        assert asdict(third) == expected_ast and third is not first
        assert third.input_controls[0].attrs["default"] == [1, 2]
    observation = application.facts_pool.last_observation
    assert observation.computed == 2 and observation.hits == 2
    assert application.facts_pool._session(application.context) is None


def test_pure_facts_child_shares_only_active_root_and_finally_clears(tmp_path):
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    child = application.child()
    assert child.facts_pool is application.facts_pool
    original = RuntimeError("original business failure")
    def parse():
        return application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
    def nested(targets):
        first = parse()
        other = child._execute_unprojected(lambda unused: parse(), targets)
        assert first is not other and first.operations == other.operations
        return first
    for unused in range(2):
        application._execute_unprojected(nested, ())
        assert application.facts_pool.last_observation.computed == 1
        assert application.facts_pool.last_observation.hits == 1
        assert application.facts_pool._session(application.context) is None
    def fail(unused):
        parse()
        raise original
    with pytest.raises(RuntimeError) as caught:
        application._execute_unprojected(fail, ())
    assert caught.value is original
    assert application.facts_pool._session(application.context) is None


def test_pure_facts_independent_threads_have_separate_root_sessions(tmp_path):
    import threading
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    barrier = threading.Barrier(2)
    observations, results, failures = [], [], []
    def work():
        try:
            access = application.facts_access
            with application.facts_pool.request(application.context):
                first = access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
                barrier.wait(timeout=5)
                second = access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
                results.append((first, second))
            observations.append(application.facts_pool.last_observation)
        except BaseException as error:
            failures.append(error)
    threads = [threading.Thread(target=work) for unused in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads) and not failures
    assert len(observations) == len(results) == 2
    assert all(value.computed == value.hits == 1 for value in observations)
    assert results[0][0] is not results[1][0]
    assert application.facts_pool._session(application.context) is None


@pytest.mark.parametrize("replacement", ["staticmethod", "method", "helper", "split_helper", "instance"])
def test_pure_facts_parser_binding_changes_bypass_completed_snapshot(tmp_path, monkeypatch, replacement):
    from lv_trans.parser import pseudocode_parser as module
    from lv_trans.lowering.rules import subvi
    application = _pure_facts_application()
    parser = module.PseudocodeParser()
    with application.facts_pool.request(application.context):
        access = application.facts_access
        first = access.parse(parser, tmp_path / "one.vi", "result = 1")
        expected = RuntimeError("changed parser binding")
        def fail(*args, **kwargs):
            raise expected
        if replacement == "staticmethod":
            monkeypatch.setattr(module.PseudocodeParser, "_collect_subvi_deps", staticmethod(fail))
        elif replacement == "method":
            monkeypatch.setattr(module.PseudocodeParser, "_parse_operation", fail)
        elif replacement == "helper":
            monkeypatch.setattr(module, "_iter_statements", fail)
        elif replacement == "split_helper":
            # This helper is imported inside _split_args, beyond the module alias.
            monkeypatch.setattr(subvi, "split_top_level_args", fail)
            with pytest.raises(RuntimeError) as caught:
                access.parse(parser, tmp_path / "one.vi", "result = viarray.build_array(1,2)")
            assert caught.value is expected
            return
        else:
            monkeypatch.setattr(parser, "parse", fail)
        with pytest.raises(RuntimeError) as caught:
            access.parse(parser, tmp_path / "one.vi", "result = 1")
        assert caught.value is expected
        assert first.vi_name == "one"


def test_pure_facts_slotted_parser_replacement_keeps_original_call(tmp_path, monkeypatch):
    from lv_trans.parser import pseudocode_parser as module
    application = _pure_facts_application()
    calls = []
    class Replacement:
        __slots__ = ()
        def parse(self, path, pseudo):
            calls.append((path, pseudo))
            return "custom result"
    monkeypatch.setattr(module, "PseudocodeParser", Replacement)
    with application.facts_pool.request(application.context):
        assert application.facts_access.parse(Replacement(), tmp_path / "one.vi", "x") == "custom result"
    assert calls == [(tmp_path / "one.vi", "x")]


@pytest.mark.parametrize("mutation", ["consumer_alias", "interface_helper", "interface_entry"])
def test_pure_facts_normalization_dynamic_bindings_are_not_skipped(tmp_path, monkeypatch, mutation):
    from lv_trans.compat import parse_raw_output
    from lv_trans.compat import normalizer
    from lv_trans.graph import interface_parser
    application = _pure_facts_application()
    raw = parse_raw_output(tmp_path / "one.vi", "result = 1", "Connector description")
    expected = RuntimeError("changed normalization binding")
    def fail(*args, **kwargs):
        raise expected
    with application.facts_pool.request(application.context):
        access = application.facts_access
        access.normalize(raw, normalizer.normalize_advisor_output)
        callback = normalizer.normalize_advisor_output
        if mutation == "consumer_alias":
            callback = fail
        elif mutation == "interface_entry":
            monkeypatch.setattr(interface_parser, "parse_interface", fail)
        else:
            monkeypatch.setattr(interface_parser, "_extract_terminals", fail)
        with pytest.raises(RuntimeError) as caught:
            access.normalize(raw, callback)
        assert caught.value is expected


def test_pure_facts_poly_keeps_external_resolution_live_without_real_vi(tmp_path, monkeypatch):
    from lv_trans.parser import pseudocode_parser as module
    application = _pure_facts_application()
    calls = []
    def resolve(path, selection):
        calls.append((path, selection))
        return "instance-{}.vi".format(len(calls))
    monkeypatch.setattr(module, "resolve_selection", resolve)
    with application.facts_pool.request(application.context):
        pseudo = 'result = vibridge.polymorphicSubVI(r"poly.vi", selection=1)'
        first = application.facts_access.parse(module.PseudocodeParser(), tmp_path / "one.vi", pseudo)
        second = application.facts_access.parse(module.PseudocodeParser(), tmp_path / "one.vi", pseudo)
    assert len(calls) == 2
    assert first.operations[0].attrs["instance_path"] == "instance-1.vi"
    assert second.operations[0].attrs["instance_path"] == "instance-2.vi"
    assert application.facts_pool.last_observation.hits == 0


def test_pure_facts_mutable_ast_alias_is_preserved_by_bypass(tmp_path):
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        values = [application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi",
                    "result = viarray.build_array(1,2)") for unused in range(2)]
        assert values[0] is not values[1]
        for value in values:
            op = value.operations[0]
            assert op.inputs is op.attrs["args"]
    assert application.facts_pool.last_observation.hits == 0


@pytest.mark.parametrize("literal", ["b'abc'", "{1,2}", "1+2j"])
def test_pure_facts_unsupported_legal_literal_preserves_original_ast(tmp_path, literal):
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    pseudo = 'ctl_Value=panel.addNumericControl(label="Value", is_indicator=False, data={})'.format(literal)
    with application.facts_pool.request(application.context):
        first = application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", pseudo)
        second = application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", pseudo)
        assert type(first.input_controls[0].attrs["default"]) is type(second.input_controls[0].attrs["default"])
        assert first.input_controls[0].attrs["default"] == second.input_controls[0].attrs["default"]
    assert application.facts_pool.last_observation.hits == 0


def test_pure_facts_capacity_never_refuses_business_work(tmp_path):
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    application.facts_pool._max_entries = 0
    with application.facts_pool.request(application.context):
        values = [application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
                  for unused in range(2)]
    assert values[0].operations == values[1].operations
    assert application.facts_pool.last_observation.computed == 2
    assert application.facts_pool.last_observation.retained_entries == 0


def test_pure_facts_scope_cancellation_only_disables_reuse(tmp_path):
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
        application.context.ledger.cancel()
        second = application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
        assert first.operations == second.operations and first is not second
    assert application.facts_pool.last_observation.hits == 0


def test_pure_facts_prepare_and_ir_reuse_syntax_but_repeat_sdk_and_semantic_work(tmp_path, monkeypatch):
    from lv_trans.pipeline import prepare_vi as frontend
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.ir.serialize import module_to_dict
    from lv_trans.sdk import SDKLibrary
    from lv_trans.semantic import SemanticAnalyzer
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    calls = []
    original_register = frontend.register_subvi_from_info
    def register(*args, **kwargs):
        calls.append("register")
        return original_register(*args, **kwargs)
    monkeypatch.setattr(frontend, "register_subvi_from_info", register)
    semantic = SemanticAnalyzer()
    original_verify = semantic.verify_params
    def verify(*args, **kwargs):
        calls.append("verify")
        return original_verify(*args, **kwargs)
    monkeypatch.setattr(semantic, "verify_params", verify)
    baseline = build_module_from_pseudo(path, pseudo, "", SDKLibrary())
    with application.facts_pool.request(application.context):
        first = frontend.prepare_vi(path, pseudo, "", SDKLibrary(),
                                    semantic=semantic, facts_access=application.facts_access)
        second = frontend.prepare_vi(path, pseudo, "", SDKLibrary(),
                                     semantic=semantic, facts_access=application.facts_access)
        module = build_module_from_pseudo(path, second.internal.pseudo, "", SDKLibrary(),
                                         facts_access=application.facts_access)
    assert calls == ["register", "verify", "register", "verify"]
    assert first.ast is not second.ast and first.enriched is not second.enriched
    assert module_to_dict(module) == module_to_dict(baseline)
    assert (application.facts_pool.last_observation.hits, application.facts_pool.last_observation.computed) == (4, 4)


def test_pure_facts_graph_reference_profiles_preserve_distinct_legacy_lists(tmp_path):
    from lv_trans.graph.project_scanner import ProjectScanner
    from lv_trans.graph.call_graph import parse_call_graph
    application = _pure_facts_application()
    text = 'result = vibridge.subvi(r"C:\\folder\\leaf.vi")'
    locator = str(tmp_path / "one.vi")
    expected_scanner = ProjectScanner._extract_dependencies(text)
    expected_batch = parse_call_graph(text).callee_paths
    assert expected_scanner != expected_batch
    with application.facts_pool.request(application.context):
        access = application.facts_access
        scanner = access.scanner_dependencies(locator, text, ProjectScanner._extract_dependencies)
        batch = access.subvi_references(locator, text, parse_call_graph)
        scanner.append("mutated.vi")
        batch.callee_paths.append("mutated.vi")
        assert access.scanner_dependencies(locator, text, ProjectScanner._extract_dependencies) == expected_scanner
        assert access.subvi_references(locator, text, parse_call_graph).callee_paths == expected_batch
    assert application.facts_pool.last_observation.hits == 2


def test_pure_facts_opaque_results_never_execute_encoding_hooks():
    application = _pure_facts_application()
    hooks, calls = [], []
    class TrapType(type):
        def __hash__(cls):
            hooks.append("hash")
            raise AssertionError("custom type hash")
        def __eq__(cls, other):
            hooks.append("eq")
            raise AssertionError("custom type equality")
    class Opaque(metaclass=TrapType):
        def __repr__(self):
            hooks.append("repr")
            raise AssertionError("custom repr")
    value = Opaque()
    def produce():
        calls.append(1)
        return value
    with application.facts_pool.request(application.context):
        for unused in range(2):
            assert application.facts_pool._get(application.context, "opaque-test", ("exact",),
                                               produce) is value
    assert len(calls) == 2 and hooks == []
    assert application.facts_pool.last_observation.hits == 0


def test_pure_facts_cancellation_during_key_freeze_prevents_old_session_hit(tmp_path, monkeypatch):
    from lv_trans.application import materials
    from lv_trans.parser import PseudocodeParser
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
        original = materials._freeze
        def freeze(value):
            result = original(value)
            application.context.ledger.cancel()
            return result
        monkeypatch.setattr(materials, "_freeze", freeze)
        second = application.facts_access.parse(PseudocodeParser(), tmp_path / "one.vi", "result = 1")
        assert second is not first and second.operations == first.operations
    assert application.facts_pool.last_observation.hits == 0


def test_pure_facts_cancellation_during_payload_freeze_does_not_retain(tmp_path, monkeypatch):
    from lv_trans.application import materials
    application = _pure_facts_application()
    original = materials._freeze
    value = [1, 2]
    def freeze(item):
        payload = original(item)
        if item is value:
            application.context.ledger.cancel()
        return payload
    with application.facts_pool.request(application.context):
        monkeypatch.setattr(materials, "_freeze", freeze)
        result = application.facts_pool._get(application.context, "payload-cancel",
                                             ("exact",), lambda: value)
        assert result is value
    assert application.facts_pool.last_observation.retained_entries == 0
    assert application.facts_pool._session(application.context) is None



def test_native_leaf_ir_profile_is_live_and_reuses_detached_complete_values(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.application import ir_materials
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path = tmp_path / "one.vi"
    baseline = build_module_from_pseudo(path, "result = 1", "", SDKLibrary())
    assert ir_materials.native()
    with application.facts_pool.request(application.context):
        first = build_module_from_pseudo(path, "result = 1", "", SDKLibrary(),
                                         facts_access=application.facts_access)
        first.body[0].attrs["consumer_edit"] = True
        second = build_module_from_pseudo(path, "result = 1", "", SDKLibrary(),
                                          facts_access=application.facts_access)
        assert ir_materials.freeze(second) == ir_materials.freeze(baseline)
        assert first is not second and "consumer_edit" not in second.body[0].attrs
    assert application.facts_pool.last_observation.hits == 2
    assert application.facts_pool._session(application.context) is None


def test_native_leaf_ir_single_frontend_and_batch_lowering_share_only_pure_work(tmp_path, monkeypatch):
    from lv_trans.pipeline import prepare_vi as frontend
    from lv_trans.pipeline.ir_stage import build_module_from_enriched, build_module_from_pseudo
    from lv_trans.application import ir_materials
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    calls = []
    original = frontend.register_subvi_from_info
    def register(*args, **kwargs):
        calls.append("register")
        return original(*args, **kwargs)
    monkeypatch.setattr(frontend, "register_subvi_from_info", register)
    path, pseudo = tmp_path / "one.vi", "result = 1"
    with application.facts_pool.request(application.context):
        prepared = frontend.prepare_vi(path, pseudo, "", SDKLibrary(),
                                        facts_access=application.facts_access)
        first = build_module_from_enriched(prepared.enriched, path, "", SDKLibrary(),
                                            pseudo=pseudo, facts_access=application.facts_access)
        second = build_module_from_pseudo(path, pseudo, "", SDKLibrary(),
                                          facts_access=application.child().facts_access)
        again = frontend.prepare_vi(path, pseudo, "", SDKLibrary(),
                                     facts_access=application.facts_access)
        assert ir_materials.freeze(first) == ir_materials.freeze(second)
        assert first is not second and prepared is not again
    assert calls == ["register", "register"]
    assert (application.facts_pool.last_observation.hits, application.facts_pool.last_observation.computed) == (5, 4)


def test_native_leaf_ir_graph_codec_keeps_all_fields_and_mutable_aliases(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.application import ir_materials
    from lv_trans.sdk import SDKLibrary
    module = build_module_from_pseudo(tmp_path / "one.vi", "result = 1", "", SDKLibrary())
    alias = {"value": [1, 2]}
    module.body[0].attrs["left"] = alias
    module.body[0].attrs["right"] = alias
    module.pseudo_params = ["explicit_parameter"]
    module.extraction_source = "diagnostic origin"
    module.semantic_bindings = [{"id": "x", "semantic_name": "preserved"}]
    result = ir_materials.thaw(ir_materials.freeze(module))
    assert result.pseudo_params == ["explicit_parameter"]
    assert result.extraction_source == "diagnostic origin"
    assert result.semantic_bindings == module.semantic_bindings
    assert result.body[0].attrs["left"] is result.body[0].attrs["right"]
    assert result.body[0].attrs["left"] is not alias
    assert ir_materials.freeze(result) == ir_materials.freeze(module)


@pytest.mark.parametrize("replacement", ["helper", "class_method", "mutable_table", "callback"])
def test_native_leaf_ir_changed_bindings_bypass_without_skipping_old_calls(tmp_path, monkeypatch, replacement):
    from lv_trans.pipeline import ir_stage
    from lv_trans.ir import ast_builder, dataflow
    from lv_trans.types import vi_mode
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    original = RuntimeError("changed lowering implementation")
    def fail(*args, **kwargs):
        raise original
    with application.facts_pool.request(application.context):
        access = application.facts_access
        ir_stage.build_module_from_enriched(enriched, path, "", SDKLibrary(),
                                             pseudo=pseudo, facts_access=access)
        if replacement == "helper":
            monkeypatch.setattr(ast_builder, "_op_to_ir_node", fail)
        elif replacement == "class_method":
            from lv_trans.ast.models import VI_AST
            monkeypatch.setattr(VI_AST, "all_controls", fail)
        elif replacement == "callback":
            monkeypatch.setattr(ir_stage, "_lower_module", fail)
        else:
            vi_mode._PATTERNS.append((vi_mode.ViMode.STREAM, "result"))
            try:
                value = ir_stage.build_module_from_enriched(enriched, path, "", SDKLibrary(),
                                                             pseudo=pseudo, facts_access=access)
                assert value.mode == "stream"
            finally:
                vi_mode._PATTERNS.pop()
            return
        with pytest.raises(RuntimeError) as caught:
            ir_stage.build_module_from_enriched(enriched, path, "", SDKLibrary(),
                                                 pseudo=pseudo, facts_access=access)
        assert caught.value is original


@pytest.mark.parametrize("pseudo", [
    'result = vibridge.subvi(r"leaf.vi")',
    'result = viarray.build_array(1, 2)',
])
def test_native_leaf_ir_unsupported_domain_keeps_original_lowering(tmp_path, pseudo):
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.application import ir_materials
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path = tmp_path / "one.vi"
    baseline = build_module_from_pseudo(path, pseudo, "", SDKLibrary())
    with application.facts_pool.request(application.context):
        first = build_module_from_pseudo(path, pseudo, "", SDKLibrary(),
                                         facts_access=application.facts_access)
        second = build_module_from_pseudo(path, pseudo, "", SDKLibrary(),
                                          facts_access=application.facts_access)
        assert ir_materials.freeze(first) == ir_materials.freeze(baseline)
        assert ir_materials.freeze(second) == ir_materials.freeze(baseline)
        entries = application.facts_pool._session(application.context).entries
        assert not any((key[0][0] if type(key[0]) is tuple else key[0]).startswith("native-call-free-ir")
                       for key in entries)


def test_native_leaf_ir_codec_rejects_cycles_and_opaque_without_hooks():
    from lv_trans.application import ir_materials
    from lv_trans.application.materials import _Unfreezable
    hooks = []
    class TrapType(type):
        def __hash__(cls):
            hooks.append("hash")
            raise AssertionError("opaque hash")
        def __eq__(cls, other):
            hooks.append("equality")
            raise AssertionError("opaque equality")
    class Opaque(metaclass=TrapType):
        def __repr__(self):
            hooks.append("repr")
            raise AssertionError("opaque repr")
    cycle = []
    cycle.append(cycle)
    for value in (Opaque(), cycle, {1, 2}):
        with pytest.raises(_Unfreezable):
            ir_materials.freeze(value)
    assert hooks == []


def test_native_leaf_ir_material_edge_identity_detects_equal_replacements(tmp_path):
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.application import ir_materials
    enriched = EnrichedVI_AST(PseudocodeParser().parse(tmp_path / "one.vi", "result = 1"))
    before, edges = ir_materials.capture(enriched)
    enriched.ast.operations[0].result_vars = list(enriched.ast.operations[0].result_vars)
    after, changed_edges = ir_materials.capture(enriched)
    assert before == after and edges != changed_edges



@pytest.mark.parametrize("target", ["python", "c"])
def test_native_leaf_ir_cached_lowering_preserves_both_generator_outputs(tmp_path, target):
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.codegen import get_generator
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.application import ir_materials
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    baseline = build_module_from_pseudo(path, pseudo, "", SDKLibrary())
    with application.facts_pool.request(application.context):
        build_module_from_pseudo(path, pseudo, "", SDKLibrary(), facts_access=application.facts_access)
        module = build_module_from_pseudo(path, pseudo, "", SDKLibrary(), facts_access=application.facts_access)
    language = TargetLanguage(target)
    assert get_generator(language).generate(module, []) == get_generator(language).generate(baseline, [])
    assert ir_materials.native()
    assert ir_materials.freeze(module) == ir_materials.freeze(baseline)
    assert application.facts_pool.last_observation.hits == 2


@pytest.mark.parametrize("changed", ["pseudo", "subvi", "strategy", "semantic_names"])
def test_native_leaf_ir_exact_material_changes_cannot_hit_old_entry(tmp_path, changed):
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    with application.facts_pool.request(application.context):
        access = application.facts_access
        build_module_from_enriched(enriched, path, "", SDKLibrary(), pseudo=pseudo, facts_access=access)
        subvi, strategy = "", "none"
        if changed == "pseudo":
            pseudo += "\n# different exact text"
        elif changed == "subvi":
            subvi = "Different connector description"
        elif changed == "strategy":
            strategy = "recursive"
        else:
            enriched.var_semantics["result"] = "changed semantic name"
        build_module_from_enriched(enriched, path, subvi, SDKLibrary(), pseudo=pseudo,
                                   scc_strategy=strategy, facts_access=access)
    assert application.facts_pool.last_observation.hits == 0
    assert application.facts_pool.last_observation.computed == 2


def test_native_leaf_ir_alias_to_input_default_prevents_retention(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path = tmp_path / "one.vi"
    pseudo = 'ctl_Value=panel.addNumericControl(label="Value", is_indicator=False, data=[1,2])\nresult = 1'
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    original = enriched.ast.input_controls[0].attrs["default"]
    with application.facts_pool.request(application.context):
        value = build_module_from_enriched(enriched, path, "", SDKLibrary(),
                                             pseudo=pseudo, facts_access=application.facts_access)
        assert value.panel_defaults["Value"] is original
    assert application.facts_pool.last_observation.retained_entries == 0


def test_native_leaf_ir_cancelled_scope_disables_reuse_without_new_business_rejection(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.application import ir_materials
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    with application.facts_pool.request(application.context):
        access = application.facts_access
        first = build_module_from_enriched(enriched, path, "", SDKLibrary(), pseudo=pseudo, facts_access=access)
        application.context.ledger.cancel()
        second = build_module_from_enriched(enriched, path, "", SDKLibrary(), pseudo=pseudo, facts_access=access)
        assert first is not second and ir_materials.freeze(first) == ir_materials.freeze(second)
    assert application.facts_pool.last_observation.hits == 0


def test_native_leaf_ir_equal_new_roots_do_not_share_entries(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    for unused in range(2):
        with application.facts_pool.request(application.context):
            enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
            build_module_from_enriched(enriched, path, "", SDKLibrary(), pseudo=pseudo,
                                         facts_access=application.facts_access)
        assert application.facts_pool.last_observation.computed == 1
        assert application.facts_pool.last_observation.hits == 0
        assert application.facts_pool._session(application.context) is None



def test_native_leaf_ir_path_hit_cannot_suppress_original_string_input_error(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    with pytest.raises(AttributeError):
        build_module_from_enriched(enriched, str(path), "", SDKLibrary(), pseudo=pseudo)
    with application.facts_pool.request(application.context):
        access = application.facts_access
        build_module_from_enriched(enriched, path, "", SDKLibrary(), pseudo=pseudo, facts_access=access)
        with pytest.raises(AttributeError):
            build_module_from_enriched(enriched, str(path), "", SDKLibrary(), pseudo=pseudo, facts_access=access)
    assert application.facts_pool.last_observation.hits == 0



@pytest.mark.parametrize("error_kind", [ValueError, AttributeError, OSError])
def test_native_leaf_ir_unsupported_callback_exception_is_not_retried(tmp_path, error_kind):
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    application = _pure_facts_application()
    path = tmp_path / "one.vi"
    pseudo = 'result = vibridge.subvi(r"leaf.vi")'
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    original = error_kind("original SDK failure")
    calls = []
    class BrokenSDK:
        def get_converted_function(self, callee):
            calls.append(callee)
            raise original
    with application.facts_pool.request(application.context):
        with pytest.raises(error_kind) as caught:
            build_module_from_enriched(enriched, path, "", BrokenSDK(),
                                         pseudo=pseudo, facts_access=application.facts_access)
        assert caught.value is original
    assert len(calls) == 1


def test_explicit_c_topology_retains_detached_dependency_seals_only_within_root(tmp_path, monkeypatch):
    from lv_trans.registry.hashing import canonical_path_key
    from lv_trans.contracts.targets import TargetLanguage
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application.context import AdmissionRejected

    def observe(done, data):
        view = data.views[-1]
        current = data.paths[done - 1]
        first = view.get_converted_function(current)
        assert first is not None, data.publications[-1][2]
        first["c_call_contract"]["symbol"] = "mutated"
        assert view.get_converted_function(current)["c_call_contract"]["symbol"] != "mutated"
        signature = view.get_subvi_signature(current)
        signature.params.clear()
        assert view.get_subvi_signature(current).params
        entry = data.snapshots[-1][canonical_path_key(current)]
        assert len(entry.dependencies) == int(done > 1)
        assert view.converted_functions[canonical_path_key(current)]["c_source_file"]

    data = _c_declaration_project(tmp_path, monkeypatch, mutate=observe)
    assert len(data.result.converted) == 3 and not data.result.failed
    assert not data.sdk.converted_functions and not data.sdk.converted_python
    assert data.converter._application.last_request.targets == (TargetLanguage.C,)
    for view in data.views:
        with pytest.raises(AdmissionRejected):
            view.get_converted_function(data.paths[0])


@pytest.mark.parametrize("damage", ["source", "header", "body"])
def test_generated_c_transitive_change_invalidates_parent_and_masks_old_sdk(tmp_path, monkeypatch, damage):
    from lv_trans.registry.hashing import canonical_path_key
    import os
    from test_topology_pipeline import _c_declaration_project

    def mutate(done, data):
        if done != 2:
            return
        leaf = canonical_path_key(data.paths[0])
        middle = canonical_path_key(data.paths[1])
        view = data.views[-1]
        metadata = view.get_converted_function(data.paths[0])
        data.sdk.converted_functions[data.paths[0]] = metadata
        if damage == "source":
            path = Path(data.paths[0])
            stat = path.stat()
            raw = path.read_bytes()
            path.write_bytes(b"X" + raw[1:])
            os.utime(str(path), ns=(stat.st_atime_ns, stat.st_mtime_ns))
        else:
            path = Path(metadata["c_header_file" if damage == "header" else "c_source_file"])
            path.write_text(path.read_text(encoding="utf-8") + "\n/* changed */\n", encoding="utf-8")
        assert view.get_converted_function(data.paths[1]) is None
        assert view.get_subvi_signature(data.paths[0]) is None
        assert not view.converted_functions
        session = data.sessions[-1]
        assert session.entries[leaf] is session.entries[middle] is None

    data = _c_declaration_project(tmp_path, monkeypatch, mutate=mutate)
    root = data.publications[-1][2]
    assert root["state"] == "not_retained"
    assert not data.result.registered_keys
    assert data.result.failed or any(item.validation["artifacts"]["c"]["lowering"] != "SUCCESS"
                                    for item in data.result.converted)


@pytest.mark.parametrize("fail", [False, True])
def test_generated_c_late_publish_never_overwrites_or_erases_new_attempt(tmp_path, monkeypatch, fail):
    from lv_trans.registry.hashing import canonical_path_key
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application import target_materials as materials

    def mutate(done, data):
        if done != 1:
            return
        old, kwargs, _value = data.publications[-1]
        old.begin(data.paths[0])
        original = materials._observe
        fired, fresh = [], []

        def observe(path):
            if not fired:
                fired.append(True)
                new = old._pool.view(data.sdk, old._context, tmp_path / "generated")
                new.begin(data.paths[0])
                result = new.publish(**kwargs)
                assert result["state"] == "retained_candidate_declaration", result
                fresh.append(old._session.entries[canonical_path_key(data.paths[0])])
                if fail:
                    raise OSError("late old observation failed")
            return original(path)

        with monkeypatch.context() as patch:
            patch.setattr(materials, "_observe", observe)
            rejected = old.publish(**kwargs)
        assert rejected["state"] == "not_retained"
        assert old._session.entries[canonical_path_key(data.paths[0])] is fresh[0]

    data = _c_declaration_project(tmp_path, monkeypatch, mutate=mutate)
    assert len(data.result.converted) == 3 and not data.result.failed


def test_generated_c_lookup_reentrancy_cannot_mix_old_payload_and_new_seal(tmp_path, monkeypatch):
    from lv_trans.registry.hashing import canonical_path_key
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application import target_materials as materials

    def mutate(done, data):
        if done != 1:
            return
        old, kwargs, _value = data.publications[-1]
        session = old._session
        original = materials._observe
        fired, fresh = [], []

        def observe(path):
            if not fired:
                fired.append(True)
                new = old._pool.view(data.sdk, old._context, tmp_path / "generated")
                new.begin(data.paths[0])
                assert new.publish(**kwargs)["state"] == "retained_candidate_declaration"
                fresh.append(session.entries[canonical_path_key(data.paths[0])])
            return original(path)

        with monkeypatch.context() as patch:
            patch.setattr(materials, "_observe", observe)
            known, value, seal = old._pool._lookup(session, canonical_path_key(data.paths[0]), old._directory)
        assert known and value is None and seal is None
        assert session.entries[canonical_path_key(data.paths[0])] is fresh[0]

    data = _c_declaration_project(tmp_path, monkeypatch, mutate=mutate)
    assert len(data.result.converted) == 3 and not data.result.failed


@pytest.mark.parametrize("field", ["body", "terminal", "metadata", "errors"])
def test_generated_c_opaque_material_rejects_without_invoking_hooks(tmp_path, monkeypatch, field):
    import copy
    from test_topology_pipeline import _c_declaration_project

    hooks = []
    class TrapMeta(type):
        def __eq__(self, other):
            hooks.append("metaclass")
            raise AssertionError("opaque equality invoked")
    class Trap(metaclass=TrapMeta):
        def __iter__(self):
            hooks.append("iter")
            raise AssertionError("opaque iterator invoked")
        def __bool__(self):
            hooks.append("bool")
            raise AssertionError("opaque truth invoked")
        def __getattribute__(self, name):
            hooks.append("attribute")
            raise AssertionError("opaque attribute invoked")

    def mutate(done, data):
        if done != 1:
            return
        view, kwargs, _value = data.publications[-1]
        value = dict(kwargs)
        value["module"] = copy.deepcopy(kwargs["module"])
        if field == "body":
            value["module"].body = Trap()
        elif field == "terminal":
            value["module"].terminals[0].lv_type = Trap()
        elif field == "metadata":
            value["call_contract"] = {"opaque": Trap()}
        else:
            value["errors"] = Trap()
        view.begin(data.paths[0])
        rejected = view.publish(**value)
        assert rejected["state"] == "not_retained"
        assert not hooks

    data = _c_declaration_project(tmp_path, monkeypatch, depth=1, mutate=mutate)
    assert not hooks and len(data.result.converted) == 1


@pytest.mark.parametrize("damage", ["missing", "source", "digest"])
def test_generated_c_missing_intrinsic_facts_cannot_be_retained(tmp_path, monkeypatch, damage):
    import copy
    from test_topology_pipeline import _c_declaration_project

    def mutate(done, data):
        view, kwargs, _value = data.publications[-1]
        value = dict(kwargs)
        facts = copy.deepcopy(kwargs["member_facts"])
        if damage == "missing":
            facts = None
        elif damage == "source":
            facts["source"] = {}
        else:
            facts["ir"] = "not-a-digest"
        value["member_facts"] = facts
        view.begin(data.paths[0])
        assert view.publish(**value)["state"] == "not_retained"
        assert view.get_converted_function(data.paths[0]) is None

    data = _c_declaration_project(tmp_path, monkeypatch, depth=1, mutate=mutate)
    assert len(data.result.converted) == 1


def test_generated_c_layout_scope_and_thread_are_not_transferable(tmp_path, monkeypatch):
    import threading
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application.context import AdmissionRejected, ExecutionContext

    def mutate(done, data):
        view = data.views[-1]
        pool, context = view._pool, view._context
        foreign = pool.view(data.sdk, context, tmp_path / "different")
        assert foreign.get_converted_function(data.paths[0]) is None
        assert view.get_converted_function(data.paths[0]) is not None
        results = []
        worker = threading.Thread(target=lambda: results.append(pool.view(
            data.sdk, context, tmp_path / "generated")))
        worker.start()
        worker.join(2)
        assert not worker.is_alive() and results == [None]
        with pool.request(ExecutionContext()):
            with pytest.raises(AdmissionRejected):
                view.get_converted_function(data.paths[0])
        assert view.get_converted_function(data.paths[0]) is not None

    data = _c_declaration_project(tmp_path, monkeypatch, depth=1, mutate=mutate)
    assert len(data.result.converted) == 1


def test_generated_c_failed_same_path_single_attempt_does_not_revive_leaf(tmp_path, monkeypatch):
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.registry.hashing import canonical_path_key

    def mutate(done, data):
        if done != 1:
            return
        app = data.converter._application
        single = SingleVIPipeline(output_dir=tmp_path / "generated", sdk=data.sdk,
            ai_runtime=app.model_runtime, conversion_application=app.child())
        value = single.run_target(Path(data.paths[0]), TargetLanguage.C,
            pseudo="unsupported_magic()\n", subvi_info=data.info[data.paths[0]], use_fixture=True)
        assert value.validation["c_declaration_materials"]["state"] == "not_retained"
        assert app.generated_materials._session(app.context).entries[
            canonical_path_key(data.paths[0])] is None

    data = _c_declaration_project(tmp_path, monkeypatch, mutate=mutate)
    assert not data.result.registered_keys
    assert all(value["state"] == "not_retained" for _view, _kwargs, value in data.publications[1:])


@pytest.mark.parametrize("change", ["generation", "cancel"])
def test_generated_c_scope_revocation_rejects_retention_and_reads(tmp_path, monkeypatch, change):
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    from lv_trans.application.target_materials import RequestGeneratedMaterials

    data = _c_declaration_project(tmp_path, monkeypatch, depth=1)
    kwargs = data.publications[0][1]
    pool, context = RequestGeneratedMaterials(), ExecutionContext()
    with pool.request(context):
        view = pool.view(data.sdk, context, tmp_path / "generated")
        view.begin(data.paths[0])
        assert view.publish(**kwargs)["state"] == "retained_candidate_declaration"
        view.begin(data.paths[0])
        if change == "generation":
            context.ledger._generation += 1
        else:
            context.cancel()
        assert view.publish(**kwargs)["state"] == "not_retained"
        with pytest.raises(AdmissionRejected):
            view.get_converted_function(data.paths[0])
        with pytest.raises(AdmissionRejected):
            _ = view.converted_functions
    assert not view._session.entries


def test_generated_c_duplicate_publish_requires_a_new_attempt(tmp_path, monkeypatch):
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.registry.hashing import canonical_path_key

    def observe(done, data):
        view, kwargs, value = data.publications[-1]
        entry = view._session.entries[canonical_path_key(data.paths[0])]
        assert value["state"] == "retained_candidate_declaration"
        assert view.publish(**kwargs)["state"] == "not_retained"
        assert view._session.entries[canonical_path_key(data.paths[0])] is entry

    data = _c_declaration_project(tmp_path, monkeypatch, depth=1, mutate=observe)
    assert len(data.result.converted) == 1


@pytest.mark.parametrize("nodes,edges", [(True, 2), (2, False), (-1, 2), (2, -1), (1.0, 2), (2, None)])
def test_dependency_plan_limits_reject_non_counts(nodes, edges):
    from lv_trans.graph.plan import DependencyPlanLimits, PlanInputError
    with pytest.raises(PlanInputError, match="invalid_plan_limits"):
        DependencyPlanLimits(nodes, edges)


@pytest.mark.parametrize("limit", ["nodes", "edges"])
def test_dependency_plan_limits_reject_full_input_before_scc_or_closure(monkeypatch, limit):
    from lv_trans.graph import plan as module
    nodes = [module.NodeKey(str(index), "limits") for index in range(4)]
    edges = [module.PlanEdge(nodes[0], nodes[1]), module.PlanEdge(nodes[2], nodes[3])]
    limits = module.DependencyPlanLimits(3 if limit == "nodes" else 4, 1 if limit == "edges" else 2)
    monkeypatch.setattr(module, "_components_and_layers", lambda *a, **k: pytest.fail("SCC ran over budget"))
    with pytest.raises(module.PlanInputError, match="plan_" + ("node" if limit == "nodes" else "edge") + "_budget"):
        module.build_dependency_plan(nodes, edges, roots=[nodes[0]], limits=limits)


def test_dependency_plan_limits_exact_boundary_keeps_plan_hash_and_shared_leaf():
    from lv_trans.graph.plan import DependencyPlanLimits, build_dependency_plan
    keys, expected = _execution_diamond()
    limited = build_dependency_plan(expected.nodes, expected.edges,
        roots=expected.roots, limits=DependencyPlanLimits(5, 5))
    assert limited == expected
    assert limited.plan_hash == expected.plan_hash
    app = _pure_facts_application()
    seen = []
    app.child().execute_dependency_plan(limited,
        lambda part: seen.extend(node.locator for node in part.members),
        limits=DependencyPlanLimits(5, 5))
    assert seen.count("leaf") == 1 and len(seen) == 5
    assert app.context.ledger.observation()["stage_attempt"] == 0
    assert len(app.dependency_attempts) == 5


@pytest.mark.parametrize("limit", ["nodes", "edges", "invalid", "forged"])
def test_dependency_executor_limits_reject_before_callbacks_and_observations(limit):
    from lv_trans.graph.plan import DependencyPlanLimits, PlanInputError
    keys, plan = _execution_diamond()
    app = _pure_facts_application()
    limits = DependencyPlanLimits(4, 5) if limit == "nodes" else DependencyPlanLimits(5, 4)
    if limit == "invalid":
        limits = {"max_nodes": 5, "max_edges": 5}
    elif limit == "forged":
        object.__setattr__(limits, "max_edges", True)
    with pytest.raises(PlanInputError):
        app.execute_dependency_plan(plan, lambda unused: pytest.fail("callback ran"), limits=limits)
    assert not app.dependency_attempts
    assert app.context.ledger.observation()["stage_attempt"] == 0


@pytest.mark.parametrize("adapter", ["dependency", "classified", "guide"])
def test_dependency_plan_legacy_limits_count_unresolved_edges_before_partition(tmp_path, monkeypatch, adapter):
    from lv_trans.graph import plan as module
    from lv_trans.graph.dependency import DependencyGraph
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    path = tmp_path / "one.vi"
    key = str(path).lower()
    node = module.NodeKey(key, "limits")
    graph = DependencyGraph({key: ["unresolved-a.vi", "unresolved-b.vi"]})
    index = ViIndex(tmp_path, by_path={key: path})
    limits = module.DependencyPlanLimits(1, 1)
    monkeypatch.setattr(module, "find_scc_partition", lambda *a, **k: pytest.fail("partition ran over budget"))
    with pytest.raises(module.PlanInputError, match="plan_edge_budget"):
        if adapter == "dependency":
            module.adapt_dependency_graph(graph, index, {key: node}, roots=[node], limits=limits)
        elif adapter == "classified":
            module.plan_and_classify_dependency_graph(graph, index, {key: node}, roots=[node], limits=limits)
        else:
            guide = GuideDependencyGraph(nodes={key: VINode(key, callees=graph.edges[key])})
            module.adapt_guide_graph(guide, {key: node}, roots=[node], limits=limits)


def test_dependency_plan_limits_deep_chain_no_recursion_or_default_size_change():
    from lv_trans.graph.plan import DependencyPlanLimits, NodeKey, PlanEdge, build_dependency_plan
    count = 1600
    nodes = [NodeKey(str(index), "deep-limits") for index in range(count)]
    edges = [PlanEdge(nodes[index], nodes[index + 1]) for index in range(count - 1)]
    plan = build_dependency_plan(nodes, edges, roots=nodes[:1],
        limits=DependencyPlanLimits(count, count - 1))
    assert len(plan.components) == len(plan.layers) == count
    assert plan.layers[0] == (nodes[-1],) and plan.layers[-1] == (nodes[0],)
    assert build_dependency_plan(nodes, edges, roots=nodes[:1]) == plan


def test_dependency_plan_limits_empty_and_duplicate_input_counts_are_explicit():
    from lv_trans.graph.plan import DependencyPlanLimits, NodeKey, PlanInputError, build_dependency_plan
    assert not build_dependency_plan([], [], roots=[], limits=DependencyPlanLimits(0, 0)).nodes
    node = NodeKey("one", "duplicates")
    with pytest.raises(PlanInputError, match="plan_node_budget"):
        build_dependency_plan([node, node], [], roots=[node], limits=DependencyPlanLimits(1, 0))


def _rule_material_input():
    from lv_trans.compat.normalizer import InternalFormat
    return InternalFormat("one.vi", "PLL example",
        "ter_AB = 6.283185307\nter_CD = viarray.index_array(ctl_Base_Frequency.t,0)",
        "Inputs: Base Frequency", connector_pane=[{"name": "Base Frequency", "type": "DBL"}],
        source="local-fixture", diagram_image="diagram", terminal_image="terminal",
        connector_contract={"terminals": [{"name": "Base Frequency", "type": {"kind": "double"}}]})


def test_native_rule_material_profile_is_live_complete_and_detached():
    from dataclasses import asdict
    from lv_trans.application import semantic_materials as values
    from lv_trans.semantic.rule_frontend import analyze_rules
    internal = _rule_material_input()
    expected = asdict(analyze_rules(internal))
    application = _pure_facts_application()
    assert values.native()
    with application.facts_pool.request(application.context):
        first = application.facts_access.semantic_rules(internal, analyze_rules)
        first.bindings[0].semantic_name = "consumer mutation"
        first.domain_terms.append("consumer mutation")
        second = application.child().facts_access.semantic_rules(internal, analyze_rules)
        assert asdict(second) == expected and first is not second
        session = application.facts_pool._session(application.context)
        assert session.computed == session.hits == 1 and len(session.entries) == 1
        assert session.bytes > 0
    assert not session.entries


def test_cross_request_native_rules_reuse_bytes_and_invalidate_material_and_version(monkeypatch):
    from dataclasses import asdict
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.semantic.rule_frontend import analyze_rules
    from lv_trans.registry import hashing
    shared = SharedPureFacts(max_entries=3, max_bytes=1048576)
    apps = [_pure_facts_application() for _ in range(4)]
    for app in apps:
        app.facts_pool._shared_rules = shared
    internal = _rule_material_input()
    expected = asdict(analyze_rules(internal))
    def consume(app):
        with app.facts_pool.request(app.context):
            return app.attempt('semantic', lambda: app.facts_access.semantic_rules(internal, analyze_rules))
    first = consume(apps[0])
    first.domain_terms.append('caller-only mutation')
    assert asdict(consume(apps[1])) == expected
    assert shared.computed == shared.hits == 1
    internal.pseudo += '\nchanged material'
    assert asdict(consume(apps[2])) == asdict(analyze_rules(internal))
    monkeypatch.setattr(hashing, 'SEMANTIC_VERSION', hashing.SEMANTIC_VERSION + 1)
    assert asdict(consume(apps[3])) == asdict(analyze_rules(internal))
    assert shared.computed == 3 and shared.hits == 1
    assert all(app.context.ledger.observation()['stage_attempt'] == 1 for app in apps)
    assert not shared._pending and shared._bytes <= shared.max_bytes


@pytest.mark.parametrize('during', [False, True])
def test_shared_rule_version_fence_also_covers_local_entries(monkeypatch, during):
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.application import semantic_materials
    from lv_trans.semantic.rule_frontend import analyze_rules
    from lv_trans.registry import hashing
    app = _pure_facts_application()
    shared = app.facts_pool._shared_rules = SharedPureFacts()
    internal = _rule_material_input()
    before = hashing.SEMANTIC_VERSION
    if during:
        encode = semantic_materials._freeze
        def encode_then_change(value):
            payload = encode(value)
            if type(value) is semantic_materials._RESULT_CLASS:
                monkeypatch.setattr(hashing, 'SEMANTIC_VERSION', before + 1)
            return payload
        # Exercise the pool boundary with the real producer and its complete
        # value codec; production native monitoring separately rejects mutation.
        callback = lambda: analyze_rules(internal)
        with app.facts_pool.request(app.context):
            app.facts_pool._get(app.context, 'version-fence-test', ('input',), callback,
                codec=(encode_then_change, semantic_materials._thaw), shared=True)
            assert not app.facts_pool._session(app.context).entries
        assert not shared._entries and not shared._pending and shared._bytes == 0
    else:
        with app.facts_pool.request(app.context):
            app.facts_access.semantic_rules(internal, analyze_rules)
            monkeypatch.setattr(hashing, 'SEMANTIC_VERSION', before + 1)
            app.facts_access.semantic_rules(internal, analyze_rules)
            assert shared.computed == 2 and shared.hits == 0
            assert len(app.facts_pool._session(app.context).entries) == 2


def test_shared_flight_publication_and_eviction_charge_key_exactly_once():
    import threading
    from lv_trans.application.materials import SharedPureFacts
    shared = SharedPureFacts(max_entries=1, max_bytes=8)
    published, release = threading.Event(), threading.Event()
    key = ('rules', b'first')
    class PauseAfterPublication(threading.Condition):
        armed = True
        def __exit__(self, *args):
            pause = self.armed and key in shared._entries
            if pause:
                self.armed = False
            result = super().__exit__(*args)
            if pause:
                published.set()
                assert release.wait(3)
            return result
    shared._condition = PauseAfterPublication(threading.RLock())
    errors = []
    def get(k):
        return shared.get(k, lambda: 'x', encode=lambda value: value.encode(),
            decode=lambda value: value.decode(), current=lambda: True, permitted=lambda: True, accept=None)
    def first():
        try:
            assert get(key) == 'x'
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=first)
    worker.start()
    try:
        assert published.wait(2)
        assert get(('rules', b'next')) == 'x'
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive() and not errors and not shared._pending
    assert shared._bytes == sum(len(k[-1]) + len(value) for k, value in shared._entries.items()) == 5


@pytest.mark.parametrize('outcome', ['success', 'cancel_waiter', 'producer_failure', 'oversize'])
def test_shared_pure_flight_preserves_subscriber_cancel_and_releases_capacity(outcome):
    import threading
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.application.context import AdmissionRejected
    shared = SharedPureFacts(max_entries=1, max_bytes=16)
    entered, release, waiter_entered, cancelled = (threading.Event() for _ in range(4))
    results, errors, calls = [], [], []
    def produce():
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(3)
        if outcome == 'producer_failure' and len(calls) == 1:
            raise ValueError('synthetic producer failure')
        return 'x' * (32 if outcome == 'oversize' else 2)
    def run(waiter):
        if waiter:
            waiter_entered.set()
        try:
            results.append(shared.get(('rules', b'key'), produce,
                encode=lambda value: value.encode(), decode=lambda value: value.decode(),
                current=lambda: not (waiter and cancelled.is_set()),
                permitted=lambda: True, accept=None))
        except BaseException as error:
            errors.append(error)
    leader = threading.Thread(target=run, args=(False,))
    follower = threading.Thread(target=run, args=(True,))
    leader.start()
    try:
        assert entered.wait(2)
        follower.start()
        assert waiter_entered.wait(2)
        if outcome == 'cancel_waiter':
            cancelled.set()
            follower.join(2)
            assert not follower.is_alive() and leader.is_alive()
        release.set()
    finally:
        release.set()
        leader.join(3)
        if follower.ident is not None:
            follower.join(3)
    assert not leader.is_alive() and not follower.is_alive()
    assert not shared._pending and shared._bytes <= shared.max_bytes
    if outcome == 'success':
        assert results == ['xx', 'xx'] and not errors and len(calls) == 1
    elif outcome == 'cancel_waiter':
        assert results == ['xx'] and len(calls) == 1
        assert len(errors) == 1 and isinstance(errors[0], AdmissionRejected)
    elif outcome == 'producer_failure':
        assert results == ['xx'] and len(calls) == 2
        assert len(errors) == 1 and isinstance(errors[0], ValueError)
    else:
        assert len(results) == len(calls) == 2 and not errors
        assert not shared._entries and shared._bytes == 0


@pytest.mark.parametrize("field", [
    "vi_path", "vi_name", "pseudo", "subvi_info", "connector_pane",
    "source", "diagram_image", "terminal_image", "compat_version", "connector_contract",
])
def test_native_rule_material_key_includes_every_internal_format_field(field):
    from copy import deepcopy
    from dataclasses import asdict
    from lv_trans.semantic.rule_frontend import analyze_rules
    original = _rule_material_input()
    changed = deepcopy(original)
    old = getattr(changed, field)
    if type(old) is str:
        setattr(changed, field, old + " changed")
    elif type(old) is int:
        setattr(changed, field, old + 1)
    elif type(old) is list:
        old.append({"name": "changed"})
    else:
        old["extra"] = ["changed"]
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        application.facts_access.semantic_rules(original, analyze_rules)
        result = application.facts_access.semantic_rules(changed, analyze_rules)
        assert asdict(result) == asdict(analyze_rules(changed))
        session = application.facts_pool._session(application.context)
        assert session.computed == 2 and session.hits == 0 and len(session.entries) == 2


def test_native_rule_codec_preserves_graph_aliases_without_expanding_ir_allowlist():
    from lv_trans.application import semantic_materials, ir_materials
    from lv_trans.application.materials import _Unfreezable
    from lv_trans.semantic.rule_frontend import SemanticBinding, analyze_rules
    internal = _rule_material_input()
    shared = ["same"]
    internal.connector_contract = {"left": shared, "right": shared}
    copied = semantic_materials._thaw(semantic_materials._freeze(internal))
    assert copied.connector_contract["left"] is copied.connector_contract["right"]
    assert copied.connector_contract["left"] is not shared
    binding = SemanticBinding("one", "name", description="full", confidence=0.9,
        algorithm="PLL", constant_value="2*pi")
    assert semantic_materials._thaw(semantic_materials._freeze(binding)) == binding
    with pytest.raises(_Unfreezable):
        ir_materials.freeze(binding)
    assert semantic_materials._thaw(semantic_materials._freeze(analyze_rules(internal))) == analyze_rules(internal)


@pytest.mark.parametrize("damage", ["helper", "helper-code", "table", "class", "regex", "regex-code", "regex-flag"])
def test_native_rule_material_changed_implementation_never_hits_completed_value(monkeypatch, damage):
    from lv_trans.application import semantic_materials
    from lv_trans.semantic import rule_frontend as rules
    internal = _rule_material_input()
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        application.facts_access.semantic_rules(internal, rules.analyze_rules)
        if damage == "helper":
            monkeypatch.setattr(rules, "_infer_mode", lambda blob: "changed-mode")
        elif damage == "helper-code":
            monkeypatch.setattr(rules._infer_mode, "__code__", (lambda blob: "changed-mode").__code__)
        elif damage == "table":
            monkeypatch.setitem(rules._KNOWN_CONSTANTS, 6.283185307, ("CUSTOM", "changed", 0.95))
        elif damage == "class":
            monkeypatch.setattr(rules.SemanticBinding, "new_marker", True, raising=False)
        elif damage == "regex":
            original = rules.re.search
            monkeypatch.setattr(rules.re, "search", lambda *a, **k: original(*a, **k))
        elif damage == "regex-code":
            # Preserve the real signature while changing the original function object.
            monkeypatch.setattr(rules.re.search, "__code__", rules.re.match.__code__)
        else:
            monkeypatch.setattr(rules.re, "IGNORECASE", 0)
        assert semantic_materials.native() is False
        expected = rules.analyze_rules(internal)
        observed = application.facts_access.semantic_rules(internal, rules.analyze_rules)
        assert observed == expected
        session = application.facts_pool._session(application.context)
        assert session.computed == 1 and session.hits == 0


def test_native_rule_material_unused_opaque_field_bypasses_without_encoding_hooks():
    from lv_trans.semantic.rule_frontend import analyze_rules
    class Opaque:
        def __repr__(self):pytest.fail("opaque repr")
        def __str__(self):pytest.fail("opaque str")
        def __iter__(self):pytest.fail("opaque iteration")
        def __eq__(self, other):pytest.fail("opaque equality")
    internal = _rule_material_input()
    internal.diagram_image = Opaque()
    expected = analyze_rules(internal)
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        assert application.facts_access.semantic_rules(internal, analyze_rules) == expected
        session = application.facts_pool._session(application.context)
        assert not session.entries and session.computed == session.hits == 0


def test_native_rule_material_callback_failure_is_not_retried_or_replaced():
    application = _pure_facts_application()
    calls = []
    failure = RuntimeError("one original rule failure")
    def custom(internal):
        calls.append(internal)
        raise failure
    with application.facts_pool.request(application.context):
        with pytest.raises(RuntimeError) as caught:
            application.facts_access.semantic_rules(_rule_material_input(), custom)
        assert caught.value is failure and len(calls) == 1


@pytest.mark.parametrize("change", ["cancel", "generation", "new-root", "capacity"])
def test_native_rule_material_scope_and_retention_never_refuse_original_computation(change):
    from lv_trans.semantic.rule_frontend import analyze_rules
    internal = _rule_material_input()
    application = _pure_facts_application()
    if change == "capacity":
        application.facts_pool._max_entries = 0
    with application.facts_pool.request(application.context):
        first = application.facts_access.semantic_rules(internal, analyze_rules)
        session = application.facts_pool._session(application.context)
        if change == "cancel":
            application.context.cancel()
        elif change == "generation":
            application.context.ledger._generation += 1
        if change != "new-root":
            second = application.facts_access.semantic_rules(internal, analyze_rules)
            assert first == second and first is not second and session.hits == 0
    assert not session.entries
    if change == "new-root":
        with application.facts_pool.request(application.context):
            second = application.facts_access.semantic_rules(internal, analyze_rules)
            assert first == second and first is not second
            assert application.facts_pool._session(application.context).hits == 0


def test_native_rule_material_hit_rechecks_input_after_decode(tmp_path, monkeypatch):
    from lv_trans.semantic.rule_frontend import analyze_rules
    internal = _rule_material_input()
    application = _pure_facts_application()
    original_get = application.facts_pool._get
    with application.facts_pool.request(application.context):
        application.facts_access.semantic_rules(internal, analyze_rules)
        def get(context, profile, materials, callback, **kwargs):
            encode, decode = kwargs["codec"]
            def changed_decode(payload):
                value = decode(payload)
                internal.vi_name = "changed while decoding"
                return value
            kwargs["codec"] = (encode, changed_decode)
            return original_get(context, profile, materials, callback, **kwargs)
        monkeypatch.setattr(application.facts_pool, "_get", get)
        result = application.facts_access.semantic_rules(internal, analyze_rules)
        assert result.vi_name == internal.vi_name
        assert application.facts_pool._session(application.context).hits == 0


def test_native_rule_material_store_rechecks_input_after_payload_encode(monkeypatch):
    from lv_trans.semantic.rule_frontend import analyze_rules
    internal = _rule_material_input()
    application = _pure_facts_application()
    original_get = application.facts_pool._get
    def get(context, profile, materials, callback, **kwargs):
        encode, decode = kwargs["codec"]
        from lv_trans.semantic.rule_frontend import RuleSemanticResult
        def changed_encode(value):
            payload = encode(value)
            if isinstance(value, RuleSemanticResult):
                internal.vi_name = "changed while freezing output"
            return payload
        kwargs["codec"] = (changed_encode, decode)
        return original_get(context, profile, materials, callback, **kwargs)
    monkeypatch.setattr(application.facts_pool, "_get", get)
    with application.facts_pool.request(application.context):
        result = application.facts_access.semantic_rules(internal, analyze_rules)
        assert result.vi_name != internal.vi_name
        assert not application.facts_pool._session(application.context).entries


def test_native_rule_reuse_keeps_each_model_contribution_and_stage_charge():
    from lv_trans.semantic.document import build_semantic_document
    from lv_trans.semantic.rule_frontend import SemanticBinding
    internal = _rule_material_input()
    application = _pure_facts_application()
    calls = []
    def contribution(value):
        assert value is internal
        calls.append(True)
        return [SemanticBinding("ter_AB", "ai_name_" + str(len(calls)), confidence=0.99, source="local-test")]
    with application.facts_pool.request(application.context):
        def run():
            return application.attempt("semantic", lambda: build_semantic_document(
                internal, ai_fn=contribution, facts_access=application.facts_access))
        first, second = run(), run()
        session = application.facts_pool._session(application.context)
        assert session.computed == session.hits == 1
    assert len(calls) == application.context.ledger.observation()["stage_attempt"] == 2
    assert next(b for b in first.bindings if b.id == "ter_AB").semantic_name == "ai_name_1"
    assert next(b for b in second.bindings if b.id == "ter_AB").semantic_name == "ai_name_2"
    assert first.ai_contribution["outcome"] == second.ai_contribution["outcome"] == "contributed"


@pytest.mark.parametrize("helper,change", [
    ("capture", "binding"), ("thaw", "binding"),
    ("capture", "code"), ("thaw", "code"),
])
def test_native_leaf_ir_changed_shared_codec_never_reuses_values(tmp_path, monkeypatch, helper, change):
    from lv_trans.application import ir_materials, value_graph
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary
    application = _pure_facts_application()
    path, pseudo = tmp_path / "one.vi", "result = 1"
    enriched = EnrichedVI_AST(PseudocodeParser().parse(path, pseudo))
    assert ir_materials.native()
    assert value_graph.freeze({"full": [1, 2]}, ()) == value_graph.capture({"full": [1, 2]}, ())[0]
    def forbidden(*args, **kwargs):
        pytest.fail("changed codec must be bypassed")
    with application.facts_pool.request(application.context):
        first = build_module_from_enriched(enriched, path, "", SDKLibrary(),
            pseudo=pseudo, facts_access=application.facts_access)
        if change == "binding":
            monkeypatch.setattr(value_graph, helper, forbidden)
        else:
            monkeypatch.setattr(getattr(value_graph, helper), "__code__", forbidden.__code__)
        assert not ir_materials.native()
        second = build_module_from_enriched(enriched, path, "", SDKLibrary(),
            pseudo=pseudo, facts_access=application.facts_access)
        assert second == first and second is not first
        assert application.facts_pool._session(application.context).hits == 0


def _typed_emission_prepared(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.codegen.readability_plan import prepare_codegen
    from lv_trans.sdk import SDKLibrary
    path = tmp_path / "Calculation.vi"
    pseudo = ('ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="double")\n'
              'ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="double")\n'
              'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n')
    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(path) + '", values)[0]\n' + chr(96) * 3
    module = build_module_from_pseudo(path, pseudo, info, SDKLibrary())
    assert module.interface_status == "declared" and module.dataflow_status == "complete"
    return prepare_codegen(module, [])


@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_emission_reuses_complete_detached_report_and_fresh_miss(tmp_path, target):
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared = _typed_emission_prepared(tmp_path)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    assert values.native()
    before = values._freeze(prepared)
    baseline = emitter(prepared).generate()
    with application.facts_pool.request(application.context):
        first = application.facts_access.emit_typed(prepared, target, emitter)
        first[-1].status = "consumer mutation"
        first[-1].unsupported.append("consumer mutation")
        second = application.child().facts_access.emit_typed(prepared, target, emitter)
        assert values._freeze(second) == values._freeze(baseline)
        assert first[-1] is not second[-1]
        session = application.facts_pool._session(application.context)
        assert session.hits == session.computed == 1 and len(session.entries) == 1
        assert values._freeze(prepared) == before
    assert not session.entries


@pytest.mark.parametrize("field", ["module", "naming_symbols", "naming_diagnostics", "naming_policy",
                                   "contract", "pass_diagnostics", "semantic_bindings", "target"])
def test_native_typed_emission_key_keeps_complete_prepared_fields(tmp_path, field):
    from copy import deepcopy
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.semantic.rule_frontend import SemanticBinding
    original = _typed_emission_prepared(tmp_path)
    changed = deepcopy(original)
    if field == "module":
        changed.module.extraction_source += "-changed"
    elif field == "naming_symbols":
        from lv_trans.codegen.readability_plan import PlannedName, SymbolIdentity
        changed.name_plan.symbols.append(PlannedName(
            SymbolIdentity("Calculation", "body", "local", "unused"), "unused",
            "rule", 0.125, "local", "unused_python", "unused_c"))
    elif field == "naming_diagnostics":
        changed.name_plan.diagnostics.append({"unused": "complete input"})
    elif field == "naming_policy":
        changed.name_plan.policy_version += 1
    elif field == "contract":
        changed.contract.policy_version += 1
    elif field == "pass_diagnostics":
        changed.pass_diagnostics.append({"unused": "complete input"})
    elif field == "semantic_bindings":
        changed.module.semantic_bindings.append(SemanticBinding("terminal", "annotation"))
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        application.facts_access.emit_typed(original, "python", TypedPythonEmitter)
        target, emitter = ("c", TypedCEmitter) if field == "target" else ("python", TypedPythonEmitter)
        actual = application.facts_access.emit_typed(changed, target, emitter)
        assert values._freeze(actual) == values._freeze(emitter(changed).generate())
        session = application.facts_pool._session(application.context)
        assert session.computed == 2 and session.hits == 0


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("change", ["emitter", "runtime", "naming", "lowering_record", "lowering_patterns",
                                    "lowering_pattern_row", "lowering_pattern_name", "catalog_record", "ast", "codec"])
def test_native_typed_emission_changed_implementation_bypasses_old_value(tmp_path, monkeypatch, request, target, change):
    from lv_trans.application import emission_materials as values, value_graph
    from lv_trans.codegen import typed_python, typed_c, python_runtime, c_runtime, readability_plan
    from lv_trans.lowering.report import LoweringReport
    import ast
    prepared = _typed_emission_prepared(tmp_path)
    emitter = typed_python.TypedPythonEmitter if target == "python" else typed_c.TypedCEmitter
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.emit_typed(prepared, target, emitter)
        if change == "emitter":
            original = emitter.generate
            def changed(self):
                value = original(self)
                return ("changed native implementation",) + value[1:]
            monkeypatch.setattr(emitter, "generate", changed)
        elif change == "runtime":
            if target == "python":
                monkeypatch.setitem(python_runtime._RUNTIME, "unused-test-template", ("", ""))
            else:
                monkeypatch.setattr(c_runtime, "ABI_VERSION", c_runtime.ABI_VERSION + "-changed")
        elif change == "naming":
            original = readability_plan.NamePlan.mapping
            monkeypatch.setattr(readability_plan.NamePlan, "mapping", lambda self, target: original(self, target))
        elif change == "lowering_record":
            monkeypatch.setattr(LoweringReport, "add", lambda self, entry: None)
        elif change == "lowering_patterns":
            from lv_trans.lowering import report as report_module
            monkeypatch.setattr(report_module, "_KIND_PATTERNS", [])
        elif change in ("lowering_pattern_row", "lowering_pattern_name"):
            import re
            from lv_trans.lowering import report as report_module
            table = report_module._KIND_PATTERNS
            saved = table[0]
            request.addfinalizer(lambda: table.__setitem__(0, saved))
            table[0] = ((saved[0], re.compile("different")) if change == "lowering_pattern_row"
                        else ("different", saved[1]))
        elif change == "catalog_record":
            from lv_trans.registry import ConvertedVI
            monkeypatch.setattr(ConvertedVI, "__getattribute__", object.__getattribute__)
        elif change == "ast":
            original = ast.literal_eval
            monkeypatch.setattr(ast, "literal_eval", lambda value: original(value))
        else:
            original = value_graph.thaw
            def forbidden(*args, **kwargs):
                pytest.fail("changed decode must not run")
            monkeypatch.setattr(value_graph, "thaw", forbidden)
        assert not values.native()
        second = application.facts_access.emit_typed(prepared, target, emitter)
        assert application.facts_pool._session(application.context).hits == 0
        if change == "emitter":
            assert first[0] != second[0] == "changed native implementation"
        else:
            assert second[-1] is not first[-1]


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("reason", ["opaque", "callees", "foreign_catalog", "regex", "cancel", "generation", "capacity"])
def test_native_typed_emission_no_qualification_never_refuses_original_work(tmp_path, target, reason):
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.registry import ConvertedVI
    prepared = _typed_emission_prepared(tmp_path)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    if reason == "opaque":
        class Opaque:
            def __str__(self):pytest.fail("opaque str hook")
            def __repr__(self):pytest.fail("opaque repr hook")
            def __eq__(self, value):pytest.fail("opaque eq hook")
            def __iter__(self):pytest.fail("opaque iter hook")
        prepared.pass_diagnostics.append(Opaque())
    elif reason == "callees":
        prepared.module.callees.append("child.vi")
    elif reason == "foreign_catalog":
        from types import SimpleNamespace
        prepared.subvis.append(SimpleNamespace(function_name="child", source_file="child.py"))
    elif reason == "regex":
        import re
        prepared.pass_diagnostics.append(re.compile("business regex is not inert input"))
    elif reason == "capacity":
        application.facts_pool._max_entries = 0
    with application.facts_pool.request(application.context):
        session = application.facts_pool._session(application.context)
        if reason == "cancel":
            application.context.cancel()
        elif reason == "generation":
            application.context.ledger._generation += 1
        first = application.facts_access.emit_typed(prepared, target, emitter)
        second = application.facts_access.emit_typed(prepared, target, emitter)
        assert first == second and first[-1] is not second[-1]
        if reason == "callees":
            assert len(session.entries) == 1 and session.computed == session.hits == 1
        else:
            assert not session.entries


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("race", ["decode", "encode"])
def test_native_typed_emission_rechecks_input_after_codec_work(tmp_path, monkeypatch, target, race):
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared = _typed_emission_prepared(tmp_path)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    original = application.facts_pool._get
    with application.facts_pool.request(application.context):
        if race == "decode":
            application.facts_access.emit_typed(prepared, target, emitter)
        def get(context, profile, materials, callback, **kwargs):
            encode, decode = kwargs["codec"]
            if race == "decode":
                def changed(payload):
                    result = decode(payload)
                    prepared.module.vi_name = "changed while decoding"
                    return result
                kwargs["codec"] = (encode, changed)
            else:
                calls = []
                def changed(value):
                    payload = encode(value)
                    calls.append(True)
                    if len(calls) == 2:
                        prepared.module.vi_name = "changed while encoding"
                    return payload
                kwargs["codec"] = (changed, decode)
            return original(context, profile, materials, callback, **kwargs)
        monkeypatch.setattr(application.facts_pool, "_get", get)
        result = application.facts_access.emit_typed(prepared, target, emitter)
        session = application.facts_pool._session(application.context)
        assert session.hits == 0
        if race == "decode":
            assert result[-1].vi_name == prepared.module.vi_name
        else:
            assert not session.entries


@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_emission_hit_repeats_prepare_format_assess_ai_and_stage_fees(tmp_path, monkeypatch, target):
    import sys
    from lv_trans import codegen
    from lv_trans.codegen import readability_plan, artifact_contract, typed_python, typed_c
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.ai import codegen_adapter
    from types import SimpleNamespace
    prepared = _typed_emission_prepared(tmp_path)
    application = _pure_facts_application()
    calls, ai_calls = {}, []
    watched = {readability_plan.prepare_codegen.__code__: "prepare",
               readability_plan.format_source.__code__: "format",
               artifact_contract.GeneratedArtifactContract.assess_execution.__code__: "assess",
               readability_plan.measure_readability.__code__: "readability",
               (typed_python.TypedPythonEmitter if target == "python" else typed_c.TypedCEmitter).generate.__code__: "emit"}
    def observe(frame, event, arg):
        if event == "call" and frame.f_code in watched:
            key = watched[frame.f_code]
            calls[key] = calls.get(key, 0) + 1
            if key == "readability" and frame.f_back.f_code in (
                    codegen.PythonGenerator.generate.__code__, codegen.CGenerator.generate.__code__):
                calls["outer_readability"] = calls.get("outer_readability", 0) + 1
    def contribution(*args, **kwargs):
        ai_calls.append(True)
        return None
    monkeypatch.setattr(codegen_adapter, "llm_generate_python", contribution)
    previous = sys.getprofile()
    with application.facts_pool.request(application.context):
        try:
            sys.setprofile(observe)
            def run():
                return application.attempt("codegen", lambda: codegen.generate_from_ir(
                    prepared.module, [], TargetLanguage(target), use_llm=True,
                    ai_client=SimpleNamespace(enabled=True), facts_access=application.facts_access))
            first, second = run(), run()
        finally:
            sys.setprofile(previous)
        assert calls == dict(prepare=2, format=2, assess=2, readability=6, outer_readability=2, emit=1)
        assert len(ai_calls) == (2 if target == "python" else 0)
        assert application.context.ledger.observation()["stage_attempt"] == 2
        assert application.facts_pool._session(application.context).hits == 1
    assert first == second and first[-1] is not second[-1]


@pytest.mark.parametrize("change", ["binding", "code"])
def test_codegen_optional_facts_keeps_replaced_old_assessment_signature(tmp_path, monkeypatch, change):
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    prepared = _typed_emission_prepared(tmp_path)
    def old(prepared, target, *, use_llm=False, ai_client=None):
        return type("Legacy", (), dict(source="legacy", header=None, report={}, lowering=None))()
    if change == "binding":
        monkeypatch.setattr(codegen, "generate_and_assess", old)
    else:
        monkeypatch.setattr(codegen.generate_and_assess, "__code__", old.__code__)
    result = codegen.generate_from_ir(prepared.module, [], TargetLanguage.PYTHON,
                                     facts_access=_pure_facts_application().facts_access)
    assert result == ("legacy", None, {}, None)


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("change", ["binding", "code", "instance", "subclass", "slotted", "attribute_access"])
def test_codegen_optional_facts_keeps_custom_generator_old_call(tmp_path, monkeypatch, target, change):
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    from types import MethodType
    prepared = _typed_emission_prepared(tmp_path)
    kind = codegen.PythonGenerator if target == "python" else codegen.CGenerator
    def old(self, module, subvis):
        return "left", "right"
    if change == "subclass":
        class Legacy(kind):
            generate = old
        generator = Legacy()
    elif change == "slotted":
        class Legacy:
            __slots__ = ("prepared_context",)
            generate = old
        generator = Legacy()
    else:
        generator = kind()
        if change == "binding":
            monkeypatch.setattr(kind, "generate", old)
        elif change == "code":
            monkeypatch.setattr(kind.generate, "__code__", old.__code__)
        elif change == "instance":
            generator.generate = MethodType(old, generator)
        else:
            def legacy_get(self, name):
                return MethodType(old, self) if name == "generate" else object.__getattribute__(self, name)
            monkeypatch.setattr(kind, "__getattribute__", legacy_get)
    monkeypatch.setattr(codegen, "get_generator", lambda target: generator)
    result = codegen.generate_and_assess(prepared, TargetLanguage(target),
        facts_access=_pure_facts_application().facts_access)
    assert result.source == ("left" if target == "python" else "right")
    assert generator.prepared_context is prepared



@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_emission_checks_class_before_reading_prepared_fields(tmp_path, monkeypatch, target):
    from lv_trans.codegen.readability_plan import PreparedCodegen
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared = _typed_emission_prepared(tmp_path)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    reads = []
    def read(self, name):
        reads.append(name)
        return object.__getattribute__(self, name)
    monkeypatch.setattr(PreparedCodegen, "__getattribute__", read)
    expected = emitter(prepared).generate()
    expected_reads = list(reads)
    reads.clear()
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        actual = application.facts_access.emit_typed(prepared, target, emitter)
        assert reads == expected_reads
        assert actual == expected
        assert application.facts_pool._session(application.context).computed == 0



@pytest.mark.parametrize("target", ["python", "c"])
def test_native_call_free_typed_emission_catalog_keeps_every_record_field(tmp_path, target):
    from copy import deepcopy
    from dataclasses import fields
    from lv_trans.application import emission_materials as values
    from lv_trans.registry import ConvertedVI
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared = _typed_emission_prepared(tmp_path)
    record = ConvertedVI("catalog.vi", "catalog", "catalog", target, "catalog.py",
                         header_file="catalog.h", converted_at="fixture-recorded-time")
    prepared.subvis.append(record)
    restored = values._thaw(values._freeze(prepared))
    assert vars(restored.subvis[0]) == vars(record) and restored.subvis[0] is not record
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        application.facts_access.emit_typed(prepared, target, emitter)
        for index, field in enumerate(fields(record), 2):
            changed = deepcopy(prepared)
            old = getattr(changed.subvis[0], field.name)
            if type(old) is str:
                new = {"source_file": "changed.py", "header_file": "changed.h",
                       "function_name": "changed_catalog"}.get(field.name, old + "-changed")
            elif type(old) is bool:
                new = not old
            elif type(old) is int:
                new = old + 1
            elif type(old) is dict:
                new = {"complete": "record metadata"}
            else:
                assert old is None
                new = "changed"
            setattr(changed.subvis[0], field.name, new)
            result = application.facts_access.emit_typed(changed, target, emitter)
            assert values._freeze(result) == values._freeze(emitter(changed).generate())
            session = application.facts_pool._session(application.context)
            assert session.computed == index and session.hits == 0


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("change", ["sub_binding", "sub_code", "sub_defaults", "sub_keywords",
                                    "compile", "ascii", "ignorecase", "keyword"])
def test_native_typed_emission_rechecks_actual_naming_stdlib_bindings(tmp_path, monkeypatch, target, change):
    import keyword
    import re
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared = _typed_emission_prepared(tmp_path)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.emit_typed(prepared, target, emitter)
        session = application.facts_pool._session(application.context)
        assert session.computed == 1 and session.hits == 0 and session.entries
        with monkeypatch.context() as patch:
            if change == "sub_binding":
                original = re.sub
                patch.setattr(re, "sub", lambda *args, **kwargs: original(*args, **kwargs))
            elif change == "sub_code":
                def changed(pattern, repl, string, count=0, flags=0):
                    return "altered_name"
                patch.setattr(re.sub, "__code__", changed.__code__)
            elif change == "sub_defaults":
                patch.setattr(re.sub, "__defaults__", (0, re.IGNORECASE))
            elif change == "sub_keywords":
                patch.setattr(re.sub, "__kwdefaults__", {"unused": "changed"})
            elif change == "compile":
                original = re._compile
                patch.setattr(re, "_compile", lambda *args, **kwargs: original(*args, **kwargs))
            elif change == "ascii":
                patch.setattr(re, "ASCII", 0)
            elif change == "ignorecase":
                patch.setattr(re, "IGNORECASE", 0)
            else:
                patch.setattr(keyword, "iskeyword", lambda name: True)
            assert not values.native()
            expected = emitter(prepared).generate()
            second = application.facts_access.emit_typed(prepared, target, emitter)
            assert second == expected and second[-1] is not first[-1]
            if change == "sub_code":
                assert second[0] != first[0]
            assert session.hits == 0 and session.computed == 1
        assert values.native()
        restored = application.facts_access.emit_typed(prepared, target, emitter)
        assert restored == first and restored[-1] is not first[-1] and session.hits == 1


def _typed_subvi_emission_prepared(tmp_path):
    from test_typed_c_codegen import _module, _panel, _generated
    from lv_trans.ir.serialize import module_to_dict
    from lv_trans.ir.ast_builder import subvis_from_sdk
    from lv_trans.codegen.readability_plan import prepare_codegen
    from lv_trans.sdk import SDKLibrary
    child_path = tmp_path / "Child.vi"
    child = _module(_panel() + 'x=ctl_values.t[0]*2.0\nx.connectTo(ctl_result.t)\n', path=child_path)
    child_source, child_header = _generated(child)
    sdk = SDKLibrary()
    metadata = module_to_dict(child)
    metadata.update(function_name="Child", source_file=str(tmp_path / "Child.py"))
    sdk.add_converted_vi(str(child_path), metadata, 'def Child(values):\n    return values[0] * 2.0\n')
    parent = _module(_panel() + 'value=vibridge.subvi(r"' + str(child_path) + '",ctl_values.t)[0]\n'
                     + 'value.connectTo(ctl_result.t)\n', sdk=sdk, path=tmp_path / "Parent.vi")
    prepared = prepare_codegen(parent, subvis_from_sdk(sdk, parent.callees), sdk=sdk)
    assert prepared.module.callees and prepared.subvis and prepared.module.dataflow_status == "complete"
    return prepared, sdk


@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_called_module_reuses_full_call_text_and_detached_report(tmp_path, target):
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared, sdk = _typed_subvi_emission_prepared(tmp_path)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    expected = values._freeze(emitter(prepared).generate())
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.emit_typed(prepared, target, emitter)
        assert "Child" in first[0] or "Child" in first[1]
        first[-1].unsupported.append("consumer mutation")
        second = application.child().facts_access.emit_typed(prepared, target, emitter)
        assert values._freeze(second) == expected and first[-1] is not second[-1]
        session = application.facts_pool._session(application.context)
        assert session.computed == session.hits == 1
    assert not session.entries


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("change", ["callee", "call_function", "call_abi", "call_arity",
                                    "argument", "return_type", "catalog", "contract"])
def test_native_typed_called_module_keys_complete_declarations_and_call_operands(tmp_path, target, change):
    from copy import deepcopy
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.ir.nodes import walk_ir_nodes
    prepared, sdk = _typed_subvi_emission_prepared(tmp_path)
    changed = deepcopy(prepared)
    call = next(node.attrs["call_expression"] for node in walk_ir_nodes(changed.module.body)
                if "call_expression" in node.attrs)
    if change == "callee":
        changed.module.callees.append("unread-declared-only.vi")
    elif change == "call_function":
        call["function"] = "DifferentChild"
    elif change == "call_abi":
        call["c_abi"] = "unproven-ABI"
    elif change == "call_arity":
        call["return_arity"] += 1
    elif change == "argument":
        call["args"][0]["type"]["detail"] = {"complete": "argument metadata"}
    elif change == "return_type":
        call["all_return_types"][0]["detail"] = {"complete": "return metadata"}
    elif change == "catalog":
        changed.subvis[0].manifest = {"complete": "catalog metadata"}
    else:
        changed.contract.policy_version += 1
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    expected = values._freeze(emitter(changed).generate())
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        application.facts_access.emit_typed(prepared, target, emitter)
        actual = application.facts_access.emit_typed(changed, target, emitter)
        assert values._freeze(actual) == expected
        session = application.facts_pool._session(application.context)
        assert session.computed == 2 and session.hits == 0


@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_called_module_raw_does_not_read_callee_files_or_sdk(tmp_path, monkeypatch, target):
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.sdk import SDKLibrary
    prepared, sdk = _typed_subvi_emission_prepared(tmp_path)
    prepared.subvis[0].source_file = str(tmp_path / "absent" / "Child.py")
    prepared.subvis[0].header_file = str(tmp_path / "absent" / "Child.h")
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    expected = values._freeze(emitter(prepared).generate())
    def forbidden(*args, **kwargs):
        pytest.fail("raw typed emission must use only captured in-memory call material")
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        application.facts_access.emit_typed(prepared, target, emitter)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", forbidden)
            patch.setattr(Path, "read_text", forbidden)
            for name in ("resolve", "is_file", "exists", "stat"):
                patch.setattr(Path, name, forbidden)
            patch.setattr(SDKLibrary, "get_subvi_signature", forbidden)
            patch.setattr(SDKLibrary, "get_converted_function", forbidden)
            assert values.native()
            actual = application.facts_access.emit_typed(prepared, target, emitter)
            assert values._freeze(actual) == expected
            assert values._freeze(emitter(prepared).generate()) == expected
            from copy import deepcopy
            changed = deepcopy(prepared)
            changed.module.callees.append("different-complete-key.vi")
            miss = application.facts_access.emit_typed(changed, target, emitter)
            assert values._freeze(miss) == expected
        session = application.facts_pool._session(application.context)
        assert session.computed == 2 and session.hits == 1


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("shape", ["tuple", "foreign_item", "opaque_attribute"])
def test_native_typed_called_module_foreign_declaration_keeps_original_bypass(tmp_path, target, shape):
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    prepared, sdk = _typed_subvi_emission_prepared(tmp_path)
    if shape == "tuple":
        prepared.module.callees = tuple(prepared.module.callees)
    elif shape == "foreign_item":
        prepared.module.callees.append(1)
    else:
        prepared.module.extra_runtime_field = "unsupported complete record shape"
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    expected = emitter(prepared).generate()
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.emit_typed(prepared, target, emitter)
        second = application.facts_access.emit_typed(prepared, target, emitter)
        assert first == second == expected and first[-1] is not second[-1]
        assert not application.facts_pool._session(application.context).entries


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("style", ["tuple", "index0", "index1", "nested"])
def test_native_typed_called_module_preserves_multi_output_slots_and_nested_calls(tmp_path, target, style):
    from test_typed_c_codegen import _module, _panel, _generated
    from lv_trans.application import emission_materials as values
    from lv_trans.ir.serialize import module_to_dict
    from lv_trans.ir.ast_builder import subvis_from_sdk
    from lv_trans.codegen.readability_plan import prepare_codegen
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.sdk import SDKLibrary
    child_path = tmp_path / "MultiChild.vi"
    child = _module(_panel() + 'ctl_other=panel.addNumericControl(label="other",is_indicator=True,dtype="double")\n'
        + 'x=ctl_values.t[0]*2.0\nx.connectTo(ctl_result.t)\n'
        + 'y=ctl_values.t[0]+1.0\ny.connectTo(ctl_other.t)\n',
        prototype='result,other=vibridge.subvi("' + str(child_path) + '",values)', path=child_path)
    _generated(child)
    sdk = SDKLibrary()
    metadata = module_to_dict(child)
    metadata.update(function_name="MultiChild", source_file=str(tmp_path / "MultiChild.py"))
    sdk.add_converted_vi(str(child_path), metadata,
                         'def MultiChild(values):\n    return values[0]*2.0,values[0]+1.0\n')
    call = 'vibridge.subvi(r"' + str(child_path) + '",ctl_values.t)'
    if style == "tuple":
        body = "first,second=" + call + "\nvalue=first+second\n"
    elif style == "nested":
        body = ("ForLoop_1=main_diagram.addForLoop(N=1)\n"
                "inputTunnel=ForLoop_1.addInput(ctl_values.t,index=False)\n"
                "reg_1=ForLoop_1.addShiftRegister(init=0.000000)\nwrite=reg_1.tri\n"
                "with ForLoop_1.diagram as diagram_1:\n    value="
                + call.replace("ctl_values.t", "inputTunnel.ti")
                + "[1]\n    value.connectTo(write)\nvalue=reg_1.tro\n")
    else:
        body = "value=" + call + ("[0]\n" if style == "index0" else "[1]\n")
    parent = _module(_panel() + body + "value.connectTo(ctl_result.t)\n",
                     sdk=sdk, path=tmp_path / "Parent.vi")
    prepared = prepare_codegen(parent, subvis_from_sdk(sdk, parent.callees), sdk=sdk)
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    expected = values._freeze(emitter(prepared).generate())
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        first = application.facts_access.emit_typed(prepared, target, emitter)
        second = application.facts_access.emit_typed(prepared, target, emitter)
        assert values._freeze(first) == values._freeze(second) == expected
        assert not second[-1].has_unlowered and "MultiChild" in first[-2]
        assert application.facts_pool._session(application.context).hits == 1


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("change", ["order", "duplicate", "unused"])
def test_native_typed_declared_callee_order_and_duplicates_are_complete_key_material(tmp_path, target, change):
    from copy import deepcopy
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    first, sdk = _typed_subvi_emission_prepared(tmp_path)
    first.module.callees.append("metadata-only.vi")
    second = deepcopy(first)
    if change == "order":
        second.module.callees.reverse()
    elif change == "duplicate":
        second.module.callees.append(second.module.callees[0])
    else:
        second.module.callees.append("other-metadata-only.vi")
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        a = application.facts_access.emit_typed(first, target, emitter)
        b = application.facts_access.emit_typed(second, target, emitter)
        assert values._freeze(a) == values._freeze(b)
        session = application.facts_pool._session(application.context)
        assert session.computed == 2 and session.hits == 0


@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_called_module_keeps_python_exception_and_c_degraded_report(tmp_path, target):
    from lv_trans.application import emission_materials as values
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.ir.nodes import walk_ir_nodes
    prepared, sdk = _typed_subvi_emission_prepared(tmp_path)
    call = next(node.attrs["call_expression"] for node in walk_ir_nodes(prepared.module.body)
                if "call_expression" in node.attrs)
    del call["args"]
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        session = application.facts_pool._session(application.context)
        if target == "python":
            for _ in range(2):
                with pytest.raises(KeyError) as caught:
                    application.facts_access.emit_typed(prepared, target, emitter)
                assert caught.value.args == ("args",)
            assert session.computed == 2 and session.hits == 0 and not session.entries
        else:
            expected = values._freeze(emitter(prepared).generate())
            first = application.facts_access.emit_typed(prepared, target, emitter)
            second = application.facts_access.emit_typed(prepared, target, emitter)
            assert values._freeze(first) == values._freeze(second) == expected
            assert second[-1].has_unlowered and first[-1] is not second[-1]
            assert session.computed == session.hits == 1


@pytest.mark.parametrize("target", ["python", "c"])
def test_native_typed_called_module_facade_repeats_preparation_assessment_and_fees(tmp_path, target):
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.application import emission_materials as values
    prepared, sdk = _typed_subvi_emission_prepared(tmp_path)
    application = _pure_facts_application()
    with application.facts_pool.request(application.context):
        def run():
            return application.attempt("codegen", lambda: codegen.generate_from_ir(
                prepared.module, prepared.subvis, TargetLanguage(target), sdk=sdk,
                use_llm=False, facts_access=application.facts_access))
        first, second = run(), run()
        assert first == second and first[-1] is not second[-1]
        session = application.facts_pool._session(application.context)
        assert session.computed == session.hits == 1
        assert application.context.ledger.observation()["stage_attempt"] == 2
        assert not first[-1].has_unlowered
    assert not session.entries


def test_producer_audit_is_explicit_and_default_factories_are_lazy():
    from lv_trans.application.materials import _producer_call, _producer_artifact
    application = _pure_facts_application()
    calls = []
    def forbidden():
        raise AssertionError("default diagnostics evaluated a material factory")
    with application.facts_pool.request(application.context):
        result = _producer_call("single.frontend", lambda: calls.append(1), forbidden)
        _producer_artifact("single.python-artifact", forbidden)
    assert result is None and calls == [1]


@pytest.mark.parametrize("target", ["python", "c"])
def test_producer_audit_actual_prepared_quality_and_artifact_are_correlated(tmp_path, target):
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.application.materials import _producer_artifact
    from lv_trans.application import producer_materials
    from lv_trans.pipeline.code_quality_gate import CodeQualityGateConfig, run_code_quality_gate
    prepared = _typed_emission_prepared(tmp_path)
    application = _pure_facts_application()
    assert producer_materials.native()
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            generated = codegen.generate_from_ir(prepared.module, [], TargetLanguage(target),
                                                facts_access=application.facts_access)
            source, header, report, lowering = generated
            gate = run_code_quality_gate(
                vi_name="Calculation", target=target, source=source, output_dir=tmp_path,
                quality_report=report, lowering_report=lowering,
                config=CodeQualityGateConfig(optimize_with_ai=False, review_with_ai=False),
            )
            assert Path(gate.report_file).is_file()
            _producer_artifact("batch.artifact", lambda: dict(
                source=gate.source, header=header, quality_report=report, quality_gate=gate, target=target))
            observations = audit.observations
            recipes = [item.recipe for item in observations]
            assert recipes == ["codegen.prepared", "codegen.request",
                               "quality.post-codegen", "batch.artifact"]
            assert all(item.status == "observed" and not item.cache_eligible for item in observations)
            assert observations[-1].links == (observations[0].sequence, observations[2].sequence)
            assert len(observations[0].input_sha256) == len(observations[2].output_sha256) == 64
            assert audit.retained_correlations == 1
            assert application.facts_pool._session(application.context).computed == 1
        assert audit.retained_correlations == 0 and not audit._pending and not audit._roots
    assert audit.closed and len(audit.observations) == 4


def test_producer_audit_frontend_keeps_sdk_effects_and_distinct_recipe_order(tmp_path):
    from lv_trans.pipeline.prepare_vi import prepare_vi
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.sdk import SDKLibrary
    from lv_trans.application.producer_materials import RECIPES
    application = _pure_facts_application()
    sdk = SDKLibrary()
    path = tmp_path / "One.vi"
    pseudo = 'panel.addNumericControl(label="result",is_indicator=True,dtype="double")'
    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(path) + '")[0]\n' + chr(96) * 3
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            first = prepare_vi(path, pseudo, info, sdk, facts_access=application.facts_access)
            assert sdk.subvi_signatures
            sdk.helper_functions["full-unused-input"] = "sentinel"
            second = prepare_vi(path, pseudo, info, sdk, facts_access=application.facts_access)
            module = build_module_from_pseudo(path, first.internal.pseudo, "", sdk,
                                             facts_access=application.facts_access)
            assert first is not second and module is not None
            frontend = [item for item in audit.observations if item.recipe == "single.frontend"]
            assert len(frontend) == 2 and all(item.status == "observed" for item in frontend)
            assert frontend[0].input_sha256 != frontend[1].input_sha256
            assert frontend[0].output_sha256 != frontend[1].output_sha256
            assert audit.observations[-1].recipe == "batch.ir"
            assert audit.observations[-1].status == "observed"
    recipes = dict(RECIPES)
    assert "register-signature" in recipes["single.frontend"]
    assert "register-signature" not in recipes["batch.ir"]
    assert recipes["batch.semantic-document"] != recipes["single.frontend"]


@pytest.mark.parametrize("change", ["cancel", "generation", "new-root", "foreign-pool", "capacity"])
def test_producer_audit_scope_and_capacity_never_skip_business_callback(change):
    from lv_trans.application.materials import RequestFactsPool, _producer_call
    application = _pure_facts_application()
    calls = []
    options = dict(max_entries=0) if change == "capacity" else {}
    with application.facts_pool.producer_audit(**options) as audit:
        with application.facts_pool.request(application.context):
            _producer_call("batch.semantic-document", lambda: calls.append("first"),
                           lambda: {"input": "first"})
            if change == "cancel":
                application.context.cancel()
            elif change == "generation":
                application.context.ledger._generation += 1
            if change == "foreign-pool":
                foreign = RequestFactsPool()
                with foreign.request(application.context):
                    _producer_call("batch.semantic-document", lambda: calls.append("second"),
                                   lambda: {"input": "second"})
            else:
                _producer_call("batch.semantic-document", lambda: calls.append("second"),
                               lambda: {"input": "second"})
        if change == "new-root":
            with application.facts_pool.request(application.context):
                _producer_call("batch.semantic-document", lambda: calls.append("third"),
                               lambda: {"input": "third"})
    assert calls[:2] == ["first", "second"]
    assert not audit._pending and not audit._roots and audit.retained_correlations == 0
    if change == "capacity":
        assert audit.observations == () and audit.dropped == 2
    elif change in ("cancel", "generation", "foreign-pool"):
        assert len(audit.observations) == 1 and audit.observations[0].status == "observed"
    elif change == "new-root":
        assert [item.root for item in audit.observations] == [1, 1, 2]


def test_producer_audit_nested_borrow_keeps_root_but_restores_outer_audit():
    from lv_trans.application.materials import _producer_call
    application = _pure_facts_application()
    with application.facts_pool.producer_audit() as outer:
        with application.facts_pool.request(application.context):
            with application.facts_pool.request(application.context):
                _producer_call("batch.semantic-document", lambda: 1, lambda: ("one",))
            with application.facts_pool.producer_audit() as inner:
                _producer_call("batch.semantic-document", lambda: 2, lambda: ("two",))
            _producer_call("batch.semantic-document", lambda: 3, lambda: ("three",))
            assert not outer.closed and inner.closed
    assert len(outer.observations) == 2 and len(inner.observations) == 1


@pytest.mark.parametrize("failure", ["opaque-input", "opaque-output", "exception", "factory"])
def test_producer_audit_unavailable_material_never_invokes_hooks_or_retries(failure):
    from lv_trans.application.materials import _producer_call
    application = _pure_facts_application()
    calls = []
    class Opaque:
        def __repr__(self):
            raise AssertionError("repr hook")
        def to_dict(self):
            raise AssertionError("serialization hook")
    opaque = Opaque()
    error = RuntimeError("same original failure")
    def callback():
        calls.append(1)
        if failure == "exception":
            raise error
        return opaque if failure == "opaque-output" else "original"
    def inputs():
        if failure == "factory":
            raise RuntimeError("diagnostic factory")
        return opaque if failure == "opaque-input" else ("safe",)
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            if failure == "exception":
                with pytest.raises(RuntimeError) as caught:
                    _producer_call("batch.semantic-document", callback, inputs)
                assert caught.value is error
            else:
                result = _producer_call("batch.semantic-document", callback, inputs)
                assert result is opaque if failure == "opaque-output" else result == "original"
    assert calls == [1] and len(audit.observations) == 1
    assert audit.observations[0].status in ("unavailable", "aborted")


def test_producer_audit_changed_implementation_does_not_evaluate_material_factory(monkeypatch):
    from lv_trans.application import materials, producer_materials
    from lv_trans.sdk import library
    application = _pure_facts_application()
    monkeypatch.setattr(library.SDKLibrary, "get_subvi_signature", lambda *args: None)
    assert not producer_materials.native()
    def forbidden():
        raise AssertionError("unsupported native implementation read input material")
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            assert materials._producer_call("single.frontend", lambda: "preserved", forbidden) == "preserved"
    assert audit.observations[0].blockers == ("unsupported-recipe-or-implementation",)


def test_producer_audit_wrong_report_identity_cannot_correlate_equal_material(tmp_path):
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.application.materials import _producer_artifact
    prepared = _typed_emission_prepared(tmp_path)
    application = _pure_facts_application()
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            source, header, report, _ = codegen.generate_from_ir(
                prepared.module, [], TargetLanguage.C, facts_access=application.facts_access)
            _producer_artifact("single.c-artifact", lambda: dict(
                source=source, header=header, quality_report=dict(report), quality_gate=None, target="c"))
            assert not audit.observations[-1].links
            assert "generation-quality-correlation-unavailable" in audit.observations[-1].blockers
            _producer_artifact("single.c-artifact", lambda: dict(
                source=source, header=header, quality_report=report, quality_gate=None, target="c"))
            assert audit.observations[-1].links == (audit.observations[0].sequence,)
            assert "quality-gate-not-run" in audit.observations[-1].blockers


@pytest.mark.parametrize("change", ["source", "target"])
def test_producer_audit_quality_cannot_rebind_an_unrelated_generation(tmp_path, change):
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.application.materials import _producer_artifact
    from lv_trans.pipeline.code_quality_gate import CodeQualityGateConfig, run_code_quality_gate
    application = _pure_facts_application()
    prepared = _typed_emission_prepared(tmp_path)
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            source, header, report, lowering = codegen.generate_from_ir(
                prepared.module, [], TargetLanguage.PYTHON, facts_access=application.facts_access)
            quality_source = source + "\n# other baseline\n" if change == "source" else source
            quality_target = "c" if change == "target" else "python"
            gate = run_code_quality_gate(
                vi_name="Other", target=quality_target, source=quality_source, output_dir=tmp_path,
                quality_report=report, lowering_report=lowering,
                config=CodeQualityGateConfig(optimize_with_ai=False, review_with_ai=False))
            _producer_artifact("batch.artifact", lambda: dict(
                source=gate.source, header=header, quality_report=report,
                quality_gate=gate, target=quality_target))
            assert not audit.observations[-1].links
            assert "generation-quality-correlation-unavailable" in audit.observations[-1].blockers


@pytest.mark.parametrize("phase", ["input", "output"])
@pytest.mark.parametrize("change", ["cancel", "generation"])
def test_producer_audit_rechecks_root_after_material_encoding(monkeypatch, phase, change):
    from lv_trans.application import producer_materials as module
    from lv_trans.application.materials import _producer_call
    application = _pure_facts_application()
    original = module._capture
    calls = []
    encoded = []
    def capture(value):
        payload = original(value)
        encoded.append(value)
        if (phase == "input" and len(encoded) == 1
                or phase == "output" and len(encoded) == 2):
            if change == "cancel":
                application.context.cancel()
            else:
                application.context.ledger._generation += 1
        return payload
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            monkeypatch.setattr(module, "_capture", capture)
            assert _producer_call("batch.semantic-document", lambda: calls.append(1),
                                  lambda: ("input",)) is None
            assert not audit._pending and audit.retained_correlations == 0
            assert all(item.status != "observed" for item in audit.observations)
    assert calls == [1]


def test_producer_audit_custom_module_projection_never_reads_properties():
    from lv_trans.application.materials import _producer_artifact, _producer_extraction_source
    application = _pure_facts_application()
    class CustomModule:
        @property
        def extraction_source(self):
            raise AssertionError("diagnostic property read")
    with application.facts_pool.producer_audit() as audit:
        with application.facts_pool.request(application.context):
            _producer_artifact("batch.artifact",
                               lambda: dict(extraction_source=_producer_extraction_source(CustomModule())))
    assert len(audit.observations) == 1 and audit.retained_correlations == 0
    assert audit.observations[0].status == "unavailable"
    assert audit.observations[0].blockers == ("artifact-observation-failed",)


@pytest.mark.parametrize("enabled", [False, True])
def test_producer_audit_keeps_assessment_lookup_before_prepare_rebinding(tmp_path, monkeypatch, enabled):
    from contextlib import ExitStack
    from lv_trans import codegen
    from lv_trans.contracts.targets import TargetLanguage
    import sys
    application = _pure_facts_application()
    facts = application.facts_access
    prepared = _typed_emission_prepared(tmp_path)
    original_prepare = codegen.prepare_codegen
    original_assess = codegen.generate_and_assess
    calls, actual_facts = [], []
    def old(prepared, target, *, use_llm=False, ai_client=None):
        calls.append("old")
        return original_assess(prepared, target, use_llm=use_llm, ai_client=ai_client)
    def prepare(*args, **kwargs):
        result = original_prepare(*args, **kwargs)
        monkeypatch.setattr(codegen, "generate_and_assess", old)
        return result
    def observe(frame, event, arg):
        if event == "call" and frame.f_code is original_assess.__code__:
            actual_facts.append(frame.f_locals["facts_access"])
    monkeypatch.setattr(codegen, "prepare_codegen", prepare)
    previous = sys.getprofile()
    with ExitStack() as stack:
        if enabled:
            stack.enter_context(application.facts_pool.producer_audit())
        stack.enter_context(application.facts_pool.request(application.context))
        try:
            sys.setprofile(observe)
            first = codegen.generate_from_ir(prepared.module, [], TargetLanguage.PYTHON,
                                             facts_access=facts)
            assert calls == []
            second = codegen.generate_from_ir(prepared.module, [], TargetLanguage.PYTHON,
                                              facts_access=facts)
        finally:
            sys.setprofile(previous)
    assert first == second and calls == ["old"]
    assert actual_facts == [facts, None]


@pytest.mark.parametrize('stage', ['codegen', 'review', 'review_changed'])
def test_artifact_stage_retry_captures_policy_without_file_replay(tmp_path, monkeypatch, stage):
    changed = stage == 'review_changed'
    stage = 'review' if changed else stage
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'artifact-retry', ai_runtime=app.model_runtime,
                                conversion_application=app, use_llm_codegen=False)
    original = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail():
                raise RuntimeError('controlled artifact failure')
            return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    with pipeline.artifact_retry_materials(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='controlled artifact'):
            pipeline.run(tmp_path / 'synthetic.vi', pseudo='result = 1', subvi_info='',
                         use_fixture=True, export_ir=False)
        monkeypatch.setattr(app, 'attempt', original)
        assert retry._payload is not None and retry.stage == stage
        files = lambda: {str(p): p.read_bytes() for p in pipeline.output_dir.rglob('*') if p.is_file()}
        before = files()
        # Captured review policy wins over subsequent process configuration.
        monkeypatch.setenv('LV_AGENT_MAX_PATCH_LINES', 'invalid-after-capture')
        count = len(app.stage_attempts)
        if changed:
            from lv_trans.agents.code_reviewer import CodeReviewAgent
            from lv_trans.pipeline.frontend_retry import FrontendRetryError
            def forbidden(*args, **kwargs):
                pytest.fail('changed reviewer must not execute')
            monkeypatch.setattr(CodeReviewAgent, '_rules_review', staticmethod(forbidden))
            with pytest.raises(FrontendRetryError, match='quality_implementation_changed'):
                retry.retry('artifact-once')
            assert len(app.stage_attempts) == count and files() == before
            return
        value = retry.retry('artifact-once')
        assert len(app.stage_attempts) == count + 1 and app.stage_attempts[-1].stage == stage
        assert files() == before
        assert value['effects']['applied'] is False
        if stage == 'review':
            assert value['value'].report_file == ''
        else:
            assert type(value['value']) is tuple and len(value['value']) == 4
        retry.retry('artifact-once')
        assert len(app.stage_attempts) == count + 1


@pytest.mark.parametrize('change', ['none', 'returned_copy', 'cancel', 'independent', 'syntax',
    'runtime', 'hard_rule', 'source', 'source_checker', 'repeat_source'])
def test_artifact_review_candidate_commits_converted_triplet(tmp_path, monkeypatch, change):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.application import producer_materials as values
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'stage-commit', ai_runtime=app.model_runtime,
                                conversion_application=app, use_llm_codegen=False)
    original = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == 'review':
            def fail():
                raise RuntimeError('controlled review failure')
            return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    path = tmp_path / 'synthetic.vi'
    key = str(path.resolve()).lower()
    if change in ('source', 'source_checker', 'repeat_source'):
        path.write_bytes(b'explicit synthetic VI bytes')
    if change in ('syntax', 'hard_rule'):
        original_quality = pipeline._attempt_quality
        def damaged(work, sdk, **arguments):
            arguments['source'] = 'def broken(' if change == 'syntax' else 'ter_123 = 1'
            return original_quality(work, sdk, **arguments)
        monkeypatch.setattr(pipeline, '_attempt_quality', damaged)
    with pipeline.artifact_retry_materials(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='controlled review'):
            pipeline.run(path, pseudo='result = 1', subvi_info='', use_fixture=True, export_ir=False,
                         run_exec=change == 'runtime')
        monkeypatch.setattr(app, 'attempt', original)
        candidate = retry.retry('once')
        source = candidate['value'].source
        if change == 'returned_copy':
            candidate['value'].source = 'untrusted returned copy'
            candidate['sdk_candidate'].converted_python[key] = 'untrusted'
        if change == 'cancel':
            app.context.cancel()
        elif change == 'independent':
            pipeline.sdk.add_converted_vi(str(path), {'params': [], 'returns': []}, 'independent')
        elif change == 'source':
            path.write_bytes(b'replaced synthetic VI bytes')
        elif change == 'source_checker':
            from lv_trans.batch import freshness
            def forbidden(*args, **kwargs):
                pytest.fail('changed source checker must not execute')
            monkeypatch.setattr(freshness, '_capture_file', forbidden)
        before = values._capture(pipeline.sdk)
        files = {str(p): p.read_bytes() for p in pipeline.output_dir.rglob('*') if p.is_file()}
        count = len(app.stage_attempts)
        if change in ('cancel', 'independent', 'syntax', 'runtime', 'hard_rule', 'source', 'source_checker'):
            with pytest.raises((AdmissionRejected, FrontendRetryError)):
                retry.commit_converted_artifact('once')
            assert values._capture(pipeline.sdk) == before
        else:
            assert key not in pipeline.sdk.converted_python
            assert retry.commit_converted_artifact('once')
            assert pipeline.sdk.converted_python[key] == source
            assert key in pipeline.sdk.converted_functions and key in pipeline.sdk.subvi_signatures
            after = values._capture(pipeline.sdk)
            assert not retry.commit_converted_artifact('once')
            assert not retry.commit_sdk_effects('once')
            assert values._capture(pipeline.sdk) == after
            if change == 'repeat_source':
                path.write_bytes(b'changed after accepted SDK candidate')
                with pytest.raises(FrontendRetryError, match='artifact_source_changed'):
                    retry.commit_converted_artifact('once')
                assert values._capture(pipeline.sdk) == after
        assert len(app.stage_attempts) == count
        assert {str(p): p.read_bytes() for p in pipeline.output_dir.rglob('*') if p.is_file()} == files


@pytest.mark.parametrize('change', ['none', 'new_attempt', 'closed_root', 'file_checker', 'budget'])
@pytest.mark.parametrize('stage', ['semantic', 'codegen'])
def test_c_view_actual_codegen_retry_retains_root_and_attempt_fence(tmp_path, monkeypatch, change, stage):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.contracts.targets import TargetLanguage
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'c-retry', ai_runtime=app.model_runtime,
                                conversion_application=app, use_llm_codegen=False)
    original = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail():
                raise RuntimeError('controlled C generation failure')
            return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    factory = pipeline.frontend_retry_materials if stage == 'semantic' else pipeline.artifact_retry_materials
    with factory(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        with app.generated_materials.request(app.context):
            monkeypatch.setattr(app, 'attempt', fault)
            with pytest.raises(RuntimeError, match='controlled C'):
                pipeline.run_target(tmp_path / 'synthetic.vi', TargetLanguage.C, pseudo='result = 1',
                                    subvi_info='', use_fixture=True, export_ir=False)
            monkeypatch.setattr(app, 'attempt', original)
            assert retry._payload is not None and retry._view is not None, retry.reason
            if change == 'budget':
                assert len(retry._view_entries) == len(retry._declaration_binding.digest) == 32
                assert retry._extra_material_bytes == 64
                retry.max_bytes = len(retry._payload) + len(retry._post_failure) + 63
                retry.failed(retry._view)
                assert retry._payload is None and retry.reason == 'failed_sdk_material_unavailable'
            elif change == 'file_checker':
                from lv_trans.application import target_materials
                def forbidden(*args):
                    pytest.fail('changed file checker must not execute')
                monkeypatch.setattr(target_materials, '_check_files', forbidden)
                with pytest.raises(FrontendRetryError, match='owner_changed'):
                    retry.retry('C-once')
            elif change == 'new_attempt':
                retry._view.begin(tmp_path / 'synthetic.vi')
                with pytest.raises((FrontendRetryError, AdmissionRejected)):
                    retry.retry('C-once')
            elif change == 'none':
                value = retry.retry('C-once')
                if stage == 'codegen':
                    assert type(value['value']) is tuple and value['value'][1]
                else:
                    assert value['prepared'].internal.pseudo == 'result = 1'
                assert not pipeline.sdk.converted_python
                assert retry.retry('C-once')[retry.result_key] == value[retry.result_key]
        if change == 'closed_root':
            with pytest.raises(AdmissionRejected):
                retry.retry('C-once')


@pytest.mark.parametrize('replace_dependency', [False, True])
def test_c_recovered_frontend_keeps_original_dependency_through_final_commit(tmp_path, monkeypatch, replace_dependency):
    import threading
    from dataclasses import replace
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application.target_materials import CDeclarationView
    from lv_trans.application.stage_selection import StageSelection, StageSelectionPolicy, selection_scope
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.registry.hashing import canonical_path_key
    publish = CDeclarationView.publish
    frontend, lower = SingleVIPipeline._attempt_single_frontend, SingleVIPipeline._lower_single_frontend
    run_target = SingleVIPipeline.run_target
    state = {}

    def progress(done, data):
        if done != 1:
            return
        # The project helper observes the leaf publication. Restore the native
        # method before capturing the parent's actual retry material.
        monkeypatch.setattr(CDeclarationView, 'publish', publish)
        selection = StageSelection(data.converter._application.context, threading.Event(),
                                   StageSelectionPolicy(4 * 1024 * 1024, 1, 2, 8))
        monkeypatch.setattr(selection._condition, 'wait', lambda timeout=None:
                           selection.submit(selection.snapshot()[-1]['ticket'], 'C-parent-once'))
        scope = selection_scope(selection)
        scope.__enter__()
        state.update(selection=selection, scope=scope, data=data)

    def run_bound(self, path, target, *args, **kwargs):
        if state and str(path) == state['data'].paths[1]:
            import json
            from lv_trans.batch.freshness import make_extraction_record
            record = tmp_path / 'parent-extraction.json'
            record.write_text(json.dumps(make_extraction_record(Path(path), state['data'].pseudo[str(path)],
                state['data'].info[str(path)], producer='isolated-test')), encoding='utf-8')
            kwargs['extraction_record'] = record
        return run_target(self, path, target, *args, **kwargs)

    def fail_first(self, work, sdk, fetch):
        if state and str(work.vi_path) == state['data'].paths[1] and 'failed' not in state:
            state['failed'] = True
            self.sdk.enums['partial'] = {'value': 1}
            raise RuntimeError('controlled parent semantic failure')
        return frontend(self, work, sdk, fetch)

    def before_lower(self, work, sdk, prepared):
        if state and str(work.vi_path) == state['data'].paths[1]:
            state['lowered'] = True
            assert state['selection'].snapshot()[0]['status'] == 'recovered'
            assert self._artifact_effects._source_materials
            if replace_dependency:
                key = canonical_path_key(state['data'].paths[0])
                independent = replace(sdk._session.entries[key])
                sdk._session.entries[key] = independent
                state.update(view=sdk, key=key, independent=independent)
                self._artifact_effects.observe_commit(lambda success:
                    state.update(committed=success, replacement_preserved=
                                 sdk._session.entries.get(key) is independent))
        return lower(self, work, sdk, prepared)

    monkeypatch.setattr(SingleVIPipeline, '_attempt_single_frontend', fail_first)
    monkeypatch.setattr(SingleVIPipeline, '_lower_single_frontend', before_lower)
    monkeypatch.setattr(SingleVIPipeline, 'run_target', run_bound)
    try:
        data = _c_declaration_project(tmp_path, monkeypatch, depth=2, mutate=progress)
        assert state.get('lowered'), [item['reason'] for item in state['selection'].snapshot()]
        assert 'partial' not in data.sdk.enums
        if replace_dependency:
            assert data.result.failed and len(data.result.converted) == 1
            assert state['committed'] is False and state['replacement_preserved']
            assert 'c_declaration_dependency_changed' in str(data.result.failed)
        else:
            assert not data.result.failed and len(data.result.converted) == 2
            assert data.result.converted[-1].validation['c_declaration_materials']['state'] == 'retained_candidate_declaration'
    finally:
        if 'scope' in state:
            state['scope'].__exit__(None, None, None)
            state['selection'].close()


@pytest.mark.parametrize('damage', ['none', 'file', 'base'])
def test_complex_ir_c_view_cache_rechecks_live_declarations_and_records_current_consumption(tmp_path, monkeypatch, damage):
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application.target_materials import CDeclarationView
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.application.ir_materials import freeze
    from lv_trans.parser import PseudocodeParser
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.registry.hashing import canonical_path_key
    publish, observed = CDeclarationView.publish, []

    def after_leaf(done, data):
        if done != 1:
            return
        monkeypatch.setattr(CDeclarationView, 'publish', publish)
        owner = data.converter._application
        path, child = Path(data.paths[1]), data.paths[0]
        view = owner.generated_materials.view(data.sdk, owner.context, tmp_path / 'generated')
        view.begin(path)
        shared, results = SharedPureFacts(), []
        for index in range(2):
            if index and damage == 'file':
                metadata = view.get_converted_function(child)
                header = Path(metadata['c_header_file'])
                header.write_text(header.read_text(encoding='utf-8') + '\n/* independent change */\n', encoding='utf-8')
            app = _pure_facts_application()
            app.context = owner.context
            app.facts_pool._shared_rules = shared
            if index and damage == 'base':
                from copy import deepcopy
                from lv_trans.application import producer_materials as values
                previous = view._base
                replacement = deepcopy(previous)
                assert values._capture(previous) == values._capture(replacement)
                original_get = app.facts_pool._get
                def swap(*args, **kwargs):
                    view._base = replacement
                    return original_get(*args, **kwargs)
                monkeypatch.setattr(app.facts_pool, '_get', swap)
            enriched = EnrichedVI_AST(PseudocodeParser().parse(path, data.pseudo[str(path)]))
            view._consumed.clear()
            with app.facts_pool.request(app.context):
                results.append(build_module_from_enriched(enriched, path, data.info[str(path)], view,
                    facts_access=app.facts_access))
            assert canonical_path_key(child) in view._consumed
        if damage == 'file':
            assert shared.computed == 2 and shared.hits == 0
            assert freeze(results[0]) != freeze(results[1])
            assert view._consumed[canonical_path_key(child)] is None
        elif damage == 'none':
            assert shared.computed == shared.hits == 1
            assert freeze(results[0]) == freeze(results[1])
            assert view._consumed[canonical_path_key(child)] is not None
        else:
            assert shared.computed == 1 and shared.hits == 0
            assert view._base is replacement
            assert freeze(results[0]) == freeze(results[1])
        observed.append(True)
    _c_declaration_project(tmp_path, monkeypatch, depth=2, mutate=after_leaf)
    assert observed == [True]


def test_c_declaration_detached_material_preserves_known_invalid_mask(tmp_path):
    from lv_trans.sdk import SDKLibrary
    from lv_trans.registry.hashing import canonical_path_key
    from lv_trans.application import producer_materials as values, value_graph
    app = _pure_facts_application()
    sdk = SDKLibrary()
    path = str(tmp_path / 'leaf.vi')
    key = canonical_path_key(path)
    sdk.add_converted_vi(path, {'params': [{'name': 'x'}], 'returns': []}, 'old')
    with app.generated_materials.request(app.context):
        view = app.generated_materials.view(sdk, app.context, tmp_path)
        view._session.entries[key] = None
        material, binding = view.retry_material()
        kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
        detached = value_graph.thaw(values._capture(material), kinds)
        assert view.matches_retry_binding(binding)
        assert detached.get_converted_function(path) is None
        assert detached.get_subvi_signature(path) is None
        assert not detached.converted_functions
        assert detached.base.converted_python[path.lower()] == 'old'


@pytest.mark.parametrize('replacement', [False, True])
def test_c_declaration_discard_respects_attempt_and_entry_owner(tmp_path, monkeypatch, replacement):
    from test_topology_pipeline import _c_declaration_project
    seen = []
    def observe(done, data):
        if done != 1:
            return
        view = data.views[-1]
        key = view._source_key
        assert view._published_entry is view._session.entries[key]
        if replacement:
            from dataclasses import replace
            newer = replace(view._session.entries[key])
            view._session.entries[key] = newer
        view.discard_owned_publication()
        if replacement:
            assert view._session.entries[key] is newer
        else:
            assert view._session.entries[key] is None
            assert all(key not in parents for parents in view._session.reverse.values())
        seen.append(True)
    _c_declaration_project(tmp_path, monkeypatch, depth=1, mutate=observe)
    assert seen == [True]


@pytest.mark.parametrize('damage', [False, True])
def test_c_retry_material_uses_actual_declared_file_binding(tmp_path, monkeypatch, damage):
    from test_topology_pipeline import _c_declaration_project
    from lv_trans.application import producer_materials as values, value_graph
    seen = []
    def observe(done, data):
        if done != 1:
            return
        view = data.views[-1]
        material, binding = view.retry_material()
        kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
        detached = value_graph.thaw(values._capture(material), kinds)
        path = data.paths[0]
        metadata = detached.get_converted_function(path)
        assert metadata == view.get_converted_function(path)
        assert detached.get_subvi_signature(path).params
        metadata['c_call_contract']['symbol'] = 'returned-copy-only'
        assert detached.get_converted_function(path)['c_call_contract']['symbol'] != 'returned-copy-only'
        assert view.matches_retry_binding(binding)
        if damage:
            header = Path(detached.get_converted_function(path)['c_header_file'])
            header.write_text(header.read_text(encoding='utf-8') + '\n/* changed */\n', encoding='utf-8')
            current, _ = view.retry_material()
            assert not view.matches_retry_binding(binding)
            assert current.get_converted_function(path) is None
        seen.append(True)
    _c_declaration_project(tmp_path, monkeypatch, mutate=observe)
    assert seen == [True]


@pytest.mark.parametrize('change', ['none', 'cancel', 'replacement'])
def test_frontend_sdk_effect_commit_is_explicit_and_fenced(tmp_path, monkeypatch, change):
    from lv_trans.application import producer_materials as values
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application.context import AdmissionRejected
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch, partial=True)
    try:
        result = retry.retry('candidate')
        result['sdk_candidate'].enums['caller_mutation'] = {'x': 1}
        if change == 'cancel': app.context.cancel()
        elif change == 'replacement':
            pipeline.sdk.add_converted_vi(str(tmp_path / 'independent.vi'), {'params': [], 'returns': []}, 'pass')
        before = values._capture(pipeline.sdk)
        if change == 'none':
            assert retry.commit_sdk_effects('candidate') is True
            assert 'partial_failure' not in pipeline.sdk.enums and 'caller_mutation' not in pipeline.sdk.enums
            assert pipeline.sdk.enums['one'] is pipeline.sdk.enums['two']
            after = values._capture(pipeline.sdk)
            assert retry.commit_sdk_effects('candidate') is False
            assert values._capture(pipeline.sdk) == after
        else:
            with pytest.raises((FrontendRetryError, AdmissionRejected)):
                retry.commit_sdk_effects('candidate')
            assert values._capture(pipeline.sdk) == before
    finally:
        retry.__exit__(None, None, None)


@pytest.mark.parametrize('change', ['none', 'identical_write'])
def test_retry_sdk_new_signature_commit_and_independent_write_token(tmp_path, monkeypatch, change):
    from lv_trans.application import producer_materials as values
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch, signature=True)
    try:
        candidate = retry.retry('signature')
        assert not pipeline.sdk.subvi_signatures and candidate['sdk_candidate'].subvi_signatures
        assert retry.commit_sdk_effects('signature')
        before = values._capture(pipeline.sdk)
        assert not retry.commit_sdk_effects('signature')
        assert retry.retry('signature')['sdk_candidate'].subvi_signatures
        if change == 'identical_write':
            # Record a successful independent write of identical existing values.
            from lv_trans.sdk.library import _converted_write
            key = next(iter(pipeline.sdk.subvi_signatures))
            _converted_write(pipeline.sdk, key, record=True)
            assert values._capture(pipeline.sdk) == before
            with pytest.raises(FrontendRetryError, match='owner_changed'):
                retry.commit_sdk_effects('signature')
            assert values._capture(pipeline.sdk) == before
    finally:
        retry.__exit__(None, None, None)


def test_sdk_effect_commit_refuses_new_signature_for_existing_converted_key(tmp_path):
    from copy import deepcopy
    from lv_trans.sdk.library import SDKLibrary, SubVISignature
    from lv_trans.application import producer_materials as values
    app = _pure_facts_application()
    sdk = SDKLibrary(converted_functions={'existing': {'params': []}}, converted_python={'existing': 'pass'})
    candidate = deepcopy(sdk)
    candidate.subvi_signatures['existing'] = SubVISignature('different')
    before = values._capture(sdk)
    with pytest.raises(ValueError, match='converted_signature_effect_contract_required'):
        sdk._commit_candidate_state(candidate, before, sdk._effect_tokens(), app.context, app.context.scope.epoch())
    assert values._capture(sdk) == before


@pytest.mark.parametrize('strict', [False, True])
def test_artifact_review_retry_keeps_failed_and_degraded_status(tmp_path, monkeypatch, strict):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    app = _pure_facts_application()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'quality', ai_runtime=app.model_runtime,
                                conversion_application=app, use_llm_codegen=False)
    monkeypatch.setenv('LV_AGENT_STRICT_REVIEW', '1' if strict else '0')
    quality = pipeline._attempt_quality
    def invalid_source(work, sdk, **arguments):
        arguments['source'] = 'def broken('
        return quality(work, sdk, **arguments)
    monkeypatch.setattr(pipeline, '_attempt_quality', invalid_source)
    original = app.attempt
    def fault(stage, callback, *args, **kwargs):
        if stage == 'review':
            def fail(): raise RuntimeError('controlled quality failure')
            return original(stage, fail, *args, **kwargs)
        return original(stage, callback, *args, **kwargs)
    with pipeline.artifact_retry_materials(max_bytes=4 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='controlled quality'):
            pipeline.run(tmp_path / 'synthetic.vi', pseudo='result = 1', subvi_info='', use_fixture=True, export_ir=False)
        monkeypatch.setattr(app, 'attempt', original)
        value = retry.retry('quality')['value']
        assert value.degraded and value.blocked is strict
        assert app.stage_results[-1].status == ('failed' if strict else 'degraded')
        if strict:
            with pytest.raises(FrontendRetryError, match='quality_stage_blocked'):
                retry.commit_sdk_effects('quality')


def test_sdk_failed_outer_writer_preserves_completed_independent_replacement(tmp_path, monkeypatch):
    from lv_trans.sdk.library import SDKLibrary
    sdk = SDKLibrary()
    path = str(tmp_path / 'same.vi')
    first = {'params': [], 'returns': [], 'vi_name': 'outer'}
    independent = {'params': [], 'returns': [], 'vi_name': 'independent'}
    original = sdk._store_converted_signature
    nested = []
    def fail_after_independent(path, ir, key):
        if not nested:
            nested.append(True)
            sdk.add_converted_vi(path, independent, 'independent_code')
            raise RuntimeError('outer failure after completed independent write')
        return original(path, ir, key)
    monkeypatch.setattr(sdk, '_store_converted_signature', fail_after_independent)
    with pytest.raises(RuntimeError, match='outer failure'):
        sdk.add_converted_vi(path, first, 'outer_code')
    key = str(Path(path).resolve()).lower()
    assert sdk.converted_functions[key] is independent
    assert sdk.converted_python[key] == 'independent_code'
    assert key in sdk.subvi_signatures



def _synthetic_ai_reentry_runtime():
    import io
    import json
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.llm.http_session import HttpSession
    class SyntheticSession(HttpSession):
        def __init__(self):
            super().__init__()
            self.requests = []
        def _attempt(self, request, timeout, token, ledger, before_open, stop_event=None):
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError('synthetic cancellation')
            if before_open: before_open()
            reservation = ledger.record_model_attempt()
            try:
                self.requests.append((json.loads(request.data), timeout))
                callback = getattr(self, 'on_request', None)
                if callback: callback()
                body = {'choices': [{'message': {'content': '{}'}}]}
                response = io.BytesIO(json.dumps(body).encode('utf-8'))
                self.activate(response, token)
                return response
            finally:
                ledger.ledger.finish(reservation)
    runtime = resolve_ai_runtime(AiClient(AiConfig(enabled=True, api_key='synthetic-not-a-secret',
        base_url='https://example.invalid/v1', model='synthetic-model', timeout_seconds=7)), use_ai=True)
    session = SyntheticSession()
    runtime.client.gateway.session = session
    runtime.client.gateway.owner_resources = session.owner_resources
    return runtime, session


@pytest.mark.parametrize('stage', ['semantic', 'codegen', 'review'])
def test_enabled_ai_stage_reentry_uses_original_wire_and_lease(tmp_path, monkeypatch, stage):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    runtime, session = _synthetic_ai_reentry_runtime()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'ai-retry', ai_runtime=runtime)
    app = pipeline._application
    from lv_trans.ai.retry_policy import AiReentryPolicy
    assert AiReentryPolicy(runtime, app, pipeline._ai_fn).size > 0
    attempt = app.attempt
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail(): raise RuntimeError('synthetic stage interruption')
            return attempt(name, fail, *args, **kwargs)
        return attempt(name, callback, *args, **kwargs)
    factory = pipeline.frontend_retry_materials if stage == 'semantic' else pipeline.artifact_retry_materials
    with factory(max_bytes=8 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='synthetic stage interruption'):
            pipeline.run(tmp_path / 'Demo.vi', pseudo='result = 1', subvi_info='', use_fixture=True, export_ir=False)
        monkeypatch.setattr(app, 'attempt', attempt)
        assert retry._payload is not None, retry.reason
        before = len(session.requests)
        result = retry.retry('ai-once')
        assert len(session.requests) > before
        assert all(payload['model'] == 'synthetic-model' and timeout == 7 for payload, timeout in session.requests)
        assert result['effects']['applied'] is False
        assert b'synthetic-not-a-secret' not in retry._payload + retry._result + retry._ai_binding.policy
        calls = len(session.requests)
        retry.retry('ai-once')
        assert len(session.requests) == calls
        runtime.client._bound_profile._lease.close()
        with pytest.raises(ValueError): retry.retry('ai-once')
        assert len(session.requests) == calls



@pytest.mark.parametrize('change', ['lease', 'model', 'endpoint', 'timeout', 'prompt', 'client_receiver',
                                   'session_receiver', 'gateway_receiver', 'late_gateway', 'late_context',
                                   'late_lease', 'late_cancel', 'view_only'])
def test_ai_reentry_rejects_policy_and_receiver_changes_before_new_calls(tmp_path, monkeypatch, change):
    from types import MappingProxyType
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.ai import codegen_adapter
    runtime, session = _synthetic_ai_reentry_runtime()
    other, other_session = _synthetic_ai_reentry_runtime()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'ai-boundary', ai_runtime=runtime)
    app = pipeline._application
    attempt = app.attempt
    late = change.startswith('late_')
    stage = 'review' if late else 'codegen'
    def fault(name, callback, *args, **kwargs):
        if name == stage:
            def fail(): raise RuntimeError('synthetic failure')
            return attempt(name, fail, *args, **kwargs)
        return attempt(name, callback, *args, **kwargs)
    with pipeline.artifact_retry_materials(max_bytes=8 * 1024 * 1024, max_attempts=1) as retry:
        monkeypatch.setattr(app, 'attempt', fault)
        with pytest.raises(RuntimeError, match='synthetic failure'):
            pipeline.run(tmp_path / 'Demo.vi', pseudo='result = 1', subvi_info='', use_fixture=True, export_ir=False)
        monkeypatch.setattr(app, 'attempt', attempt)
        assert retry._payload is not None, retry.reason
        count = len(session.requests)
        if change == 'lease': runtime.client._bound_profile._lease.close()
        elif change in ('model', 'endpoint', 'timeout'):
            fields = dict(runtime.client._bound_profile._fields)
            key, value = {'model': ('model', 'other'), 'endpoint': ('base_url', 'https://other.invalid'),
                          'timeout': ('timeout_seconds', 999)}[change]
            fields[key] = value
            runtime.client._bound_profile._fields = MappingProxyType(fields)
        elif change == 'prompt': monkeypatch.setattr(codegen_adapter, '_SYSTEM', 'changed prompt')
        elif change == 'client_receiver': runtime.client.chat = other.client.chat
        elif change == 'session_receiver': session.open_sync = other_session.open_sync
        elif change == 'gateway_receiver': runtime.client.gateway.open_turn = other.client.gateway.open_turn
        elif change == 'late_gateway':
            session.on_request = lambda: setattr(runtime.client, 'gateway', other.client.gateway)
        elif change == 'late_context':
            session.on_request = lambda: setattr(runtime.client.gateway, 'execution_context', None)
        elif change == 'late_lease': session.on_request = runtime.client._bound_profile._lease.close
        elif change == 'late_cancel': session.on_request = app.context.cancel
        elif change == 'view_only': runtime.client.config.model = 'non-executing-view'
        if change == 'view_only':
            retry.retry('bound')
            assert len(session.requests) > count
            assert all(payload['model'] == 'synthetic-model' for payload, _ in session.requests)
        else:
            from lv_trans.application.context import AdmissionRejected
            with pytest.raises((ValueError, AdmissionRejected)): retry.retry('bound')
            assert retry._result is None
            assert len(session.requests) == count + int(late)
            if late: assert app.stage_attempts[-1].ledger_finish_succeeded
        assert not other_session.requests
        from lv_trans.ai.client import _AI_REENTRY_LOCAL
        assert getattr(_AI_REENTRY_LOCAL, 'policy', None) is None


@pytest.mark.parametrize('owner', ['client', 'gateway'])
def test_ai_reentry_rejects_instance_producer_override_at_capture(tmp_path, owner):
    from types import MethodType
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.ai.retry_policy import AiReentryPolicy
    runtime, session = _synthetic_ai_reentry_runtime()
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'ai-override', ai_runtime=runtime)
    def forbidden(self, *args, **kwargs): pytest.fail('custom producer must not execute')
    target = runtime.client if owner == 'client' else runtime.client.gateway
    setattr(target, 'chat' if owner == 'client' else 'open_turn', MethodType(forbidden, target))
    with pytest.raises(ValueError, match='native_ai_client_and_gateway_required'):
        AiReentryPolicy(runtime, pipeline._application, pipeline._ai_fn)
    assert not session.requests



def test_ai_without_reentry_keeps_synthetic_default_gateway_behavior():
    runtime, session = _synthetic_ai_reentry_runtime()
    assert runtime.client.chat('synthetic system', 'synthetic input', max_tokens=17) == '{}'
    assert len(session.requests) == runtime.client.call_count == runtime.client.success_count == 1
    payload, timeout = session.requests[0]
    assert payload['max_tokens'] == 17 and timeout == 7
    assert session.observation().released
