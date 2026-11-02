"""Explicit request-local producer diagnostics; never cache or execution authority."""

from dataclasses import dataclass, is_dataclass
from enum import Enum
import hashlib
from pathlib import Path
import sys

from ..common.native_snapshot import matches_native_namespace
from ..pipeline import ir_stage, prepare_vi, code_quality_gate
from .. import codegen
from ..capability import strategy
from . import emission_materials, semantic_materials, value_graph, target_materials
from .materials import _Unfreezable, _PRODUCER_ROOT


# Ordering is part of the recipe; a shared stage label does not imply equivalence.
RECIPES = (
    ("single.frontend", ("normalize", "parse", "register-signature", "fetch-signatures",
                         "verify", "trace", "semantic-document", "bind", "enrich-sdk")),
    ("batch.semantic-document", ("rule", "ai-contribution", "merge")),
    ("batch.ir", ("parse", "verify", "trace", "enrich-sdk", "lower")),
    ("codegen.request", ("prepare", "generate", "assess")),
    ("codegen.prepared", ("raw-emission", "format", "contract", "readability", "ai")),
    ("quality.post-codegen", ("baseline-review", "optional-optimize", "review", "report-write")),
    ("single.python-artifact", ("quality-result", "source-write")),
    ("single.c-artifact", ("assessment", "header-write", "source-write")),
    ("batch.artifact", ("quality-result", "source-write")),
)
_RECIPE_NAMES = tuple(name for name, _ in RECIPES)
_MODULE_NAMES = (
    "lv_trans.sdk.library", "lv_trans.compat.raw_parser", "lv_trans.parser.pseudocode_parser",
    "lv_trans.pipeline.prepare_vi", "lv_trans.semantic.document", "lv_trans.codegen",
    "lv_trans.pipeline.code_quality_gate", "lv_trans.agents.contracts", "lv_trans.capability.strategy",
)
_MODULES = tuple(sys.modules[name] for name in _MODULE_NAMES) + (target_materials,)
_SNAPSHOTS = tuple(module._PRODUCER_RECORDS_NATIVE for module in _MODULES[:-1]) + (target_materials._RETRY_NATIVE,)
_RECORDS = tuple(dict.fromkeys(emission_materials._RECORDS + semantic_materials._RECORDS
                 + tuple(kind for snapshot in _SNAPSHOTS for kind, _ in snapshot[2]
                         if is_dataclass(kind))))
_ENUMS = tuple(dict.fromkeys((codegen.TargetLanguage,) + emission_materials._ENUMS
               + tuple(kind for snapshot in _SNAPSHOTS for kind, _ in snapshot[2]
                       if issubclass(kind, Enum))))
_PATH = type(Path())


def locator(value):
    """Lexical identity only: no resolution, stat, source reads or path hooks."""
    if value is None or type(value) is str:
        return value
    if type(value) is _PATH:
        return str(value)
    raise _Unfreezable()


def frontend_inputs(vi_path, pseudo, subvi_info, sdk, parser, semantic, ai, fetch):
    from ..parser.pseudocode_parser import PseudocodeParser
    from ..semantic.enrich import SemanticAnalyzer
    for value, kind in ((parser, PseudocodeParser), (semantic, SemanticAnalyzer)):
        if value is not None and (type(value) is not kind or vars(value)):
            raise _Unfreezable()
    return dict(vi_path=locator(vi_path), pseudo=pseudo, subvi_info=subvi_info, sdk=sdk,
                parser="native", semantic="native", ai_configured=ai, fetch_configured=fetch)


def extraction_source(module):
    if type(module) is not emission_materials._MODULE:
        raise _Unfreezable()
    return vars(module)["extraction_source"]


def _capture(value):
    return value_graph.capture(value, _RECORDS, _ENUMS)[0]


def _metadata(value):
    # Only trusted function defaults may contain native lexical Path values.
    if type(value) is _PATH:
        return _capture(("native-default-path", str(value)))
    try:
        return value_graph.capture(value, _RECORDS, _ENUMS, tables=True)[0]
    except _Unfreezable:
        return emission_materials._metadata_freeze(value)


def native():
    try:
        from . import polymorphic_materials
        return (all(sys.modules.get(module.__name__) is module for module in _MODULES)
                and polymorphic_materials._native()
                and matches_native_namespace(polymorphic_materials._MATERIAL_NATIVE, _metadata)
                and emission_materials.native() and semantic_materials.native()
                and all(matches_native_namespace(snapshot, _metadata)
                        for snapshot in _SNAPSHOTS))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


@dataclass(frozen=True)
class ProducerObservation:
    sequence: int
    root: int
    recipe: str
    status: str
    input_sha256: str = ""
    output_sha256: str = ""
    links: tuple = ()
    blockers: tuple = ()
    cache_eligible: bool = False


class ProducerMaterialAudit:
    """Hashes of actual observations, explicitly enabled; soft diagnostic limits only."""

    def __init__(self, pool, *, max_entries=64, max_bytes=4 * 1024 * 1024):
        if (type(max_entries) is not int or max_entries < 0
                or type(max_bytes) is not int or max_bytes < 0):
            raise ValueError("Diagnostic limits must be nonnegative integers")
        self.pool = pool
        self.closed = False
        self._max_entries, self._max_bytes = max_entries, max_bytes
        self._observations, self._pending, self._correlations = [], {}, {}
        self._roots, self._next_root = {}, 0
        self._bytes = 0
        self.dropped = 0

    @property
    def observations(self):
        return tuple(self._observations)

    @property
    def retained_correlations(self):
        return len(self._correlations)

    def _root(self):
        current = getattr(_PRODUCER_ROOT, "current", None)
        if (self.closed or current is None or current[0] is not self.pool
                or current[1] is None or not current[1].matches(current[1].context)):
            raise _Unfreezable()
        session = current[1]
        key = id(session)
        if key not in self._roots:
            self._next_root += 1
            self._roots[key] = (session, self._next_root)
        return session, self._roots[key][1]

    def _current(self, session):
        current = getattr(_PRODUCER_ROOT, "current", None)
        return (not self.closed and current is not None and current[0] is self.pool
                and current[1] is session and session.matches(session.context))

    def _append(self, root, recipe, status, before="", after="", links=(), blockers=()):
        if len(self._observations) + len(self._pending) >= self._max_entries:
            self.dropped += 1
            return None
        sequence = len(self._observations) + 1
        observation = ProducerObservation(sequence, root, recipe, status, before, after,
                                          tuple(links), tuple(blockers))
        self._observations.append(observation)
        return sequence

    def unavailable(self, recipe, reason):
        try:
            _, root = self._root()
            self._append(root, recipe, "unavailable", blockers=(reason,))
        except _Unfreezable:
            pass

    def ready(self, recipe):
        if recipe not in _RECIPE_NAMES or not native():
            self.unavailable(recipe, "unsupported-recipe-or-implementation")
            return False
        self._root()
        return True

    def begin(self, recipe, inputs):
        session, root = self._root()
        if len(self._observations) + len(self._pending) >= self._max_entries:
            self.dropped += 1
            return None
        try:
            payload = _capture(inputs)
        except _Unfreezable:
            self.unavailable(recipe, "unsupported-input-material")
            return None
        if not self._current(session) or not native():
            self.unavailable(recipe, "root-or-implementation-changed-during-input")
            return None
        if self._bytes + len(payload) > self._max_bytes:
            self.dropped += 1
            return None
        ticket = object()
        self._bytes += len(payload)
        # Only a digest and the owning root token survive input encoding.
        self._pending[ticket] = (session, root, recipe, hashlib.sha256(payload).hexdigest())
        return ticket

    def abort(self, ticket):
        pending = self._pending.pop(ticket, None)
        if pending is not None:
            self._append(pending[1], pending[2], "aborted",
                         pending[3], blockers=("producer-failed-or-observation-unavailable",))

    def end(self, ticket, outputs):
        pending = self._pending.pop(ticket, None)
        if pending is None:
            return
        session, root, recipe, before = pending
        try:
            current, _ = self._root()
            if current is not session or not native():
                raise _Unfreezable()
            payload = _capture(outputs)
        except _Unfreezable:
            self._append(root, recipe, "unavailable", before,
                         blockers=("changed-root-or-unsupported-output",))
            return
        if not self._current(session) or not native():
            self._append(root, recipe, "unavailable", before,
                         blockers=("root-or-implementation-changed-during-output",))
            return
        if self._bytes + len(payload) > self._max_bytes:
            self.dropped += 1
            return
        self._bytes += len(payload)
        after = hashlib.sha256(payload).hexdigest()
        sequence = self._append(root, recipe, "observed", before, after,
                                blockers=("observation-only", "source-runner-policy-unverified",
                                          "sdk-effects-not-replayable", "ai-policy-unbound"))
        if sequence is None or type(outputs) is not dict:
            return
        result = outputs.get("result")
        if recipe == "codegen.prepared" and type(result) is _GENERATION:
            report = result.report
            if type(report) is dict:
                self._correlations[(root, id(report))] = (
                    report, sequence, result.source, result.header, None, None,
                    _target(outputs.get("target")))
        elif recipe == "quality.post-codegen":
            report = outputs.get("quality_report")
            prior = self._correlations.get((root, id(report)))
            if (prior is not None and prior[0] is report and type(result) is _GATE
                    and _target(outputs.get("target")) == prior[6]
                    and outputs.get("baseline_source") == prior[2]
                    and result.baseline_sha256 == hashlib.sha256(prior[2].encode("utf-8")).hexdigest()
                    and self._current(session)):
                self._correlations[(root, id(report))] = (
                    report, prior[1], result.source, prior[3], result, sequence, prior[6])

    def artifact(self, recipe, inputs):
        if not self.ready(recipe):
            return
        ticket = self.begin(recipe, inputs)
        if ticket is None:
            return
        pending = self._pending.pop(ticket)
        session, root, _, before = pending
        if not self._current(session) or not native():
            self._append(root, recipe, "unavailable", before,
                         blockers=("root-or-implementation-changed-during-artifact",))
            return
        report, gate = inputs.get("quality_report"), inputs.get("quality_gate")
        prior = self._correlations.get((root, id(report)))
        links = ()
        if (prior is not None and prior[0] is report and _target(inputs.get("target")) == prior[6]
                and inputs.get("source") == prior[2]
                and inputs.get("header") == prior[3]
                and (gate is prior[4] and (gate is not None or recipe == "single.c-artifact"))):
            links = tuple(item for item in (prior[1], prior[5]) if item is not None)
        blockers = ("observation-only", "source-runner-policy-unverified", "artifact-replay-unqualified")
        if not links:
            blockers += ("generation-quality-correlation-unavailable",)
        if gate is None:
            blockers += ("quality-gate-not-run",)
        self._append(root, recipe, "observed", before, links=links, blockers=blockers)

    def root_exited(self, session):
        key = id(session)
        root = self._roots.pop(key, (None, None))[1]
        self._pending = {ticket: item for ticket, item in self._pending.items()
                         if item[0] is not session}
        self._correlations = {key: item for key, item in self._correlations.items()
                              if key[0] != root}

    def close(self):
        self.closed = True
        self._pending.clear()
        self._correlations.clear()
        self._roots.clear()


def _target(value):
    if type(value) is codegen.TargetLanguage:
        return value.value
    if type(value) is str and value in ("python", "c"):
        return value
    raise _Unfreezable()


_GENERATION = sys.modules["lv_trans.codegen"].GenerationOutcome
_GATE = sys.modules["lv_trans.pipeline.code_quality_gate"].CodeQualityGateResult
