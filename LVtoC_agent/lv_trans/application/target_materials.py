"""Same-root generated C declarations; no stage cache or delivery qualification."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import threading


class _Unsupported(ValueError):
    pass


def _encoded(value):
    active = set()

    def check(item):
        kind = type(item)
        if item is None or any(kind is known for known in (str, bool, int)):
            if kind is str:
                item.encode("utf-8")
            return
        if kind is float:
            if not math.isfinite(item):
                raise _Unsupported("nonfinite_material")
            return
        if not any(kind is known for known in (dict, list, tuple)) or id(item) in active:
            raise _Unsupported("opaque_or_cyclic_material")
        active.add(id(item))
        try:
            if kind is dict:
                if any(type(key) is not str for key in item):
                    raise _Unsupported("material_key")
                children = item.values()
            else:
                children = item
            for child in children:
                check(child)
        finally:
            active.remove(id(item))

    check(value)
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _key(path):
    from ..registry.hashing import canonical_path_key
    return canonical_path_key(path)


def _observe(path):
    from ..batch.freshness import SourceIdentity
    path = Path(path)
    stat = path.lstat()
    if path.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
        raise _Unsupported("reparse_material")
    return SourceIdentity.capture(path).to_dict()


@dataclass(frozen=True)
class _Entry:
    payload: bytes
    seal: str
    dependencies: tuple


class _Session:
    def __init__(self, context):
        self.context = context
        self.ledger = context.ledger
        self.generation = context.ledger.generation
        self.scope = context.scope
        self.epoch = self.scope.epoch()
        self.active = True
        self.entries = {}
        self.tickets = {}
        self.reverse = {}
        self.serial = 0

    def matches(self, context):
        return (self.active and context is self.context and context.ledger is self.ledger
                and context.ledger.generation == self.generation
                and context.scope is self.scope and self.scope.accepts(self.epoch))

    def invalidate(self, key):
        pending, seen = [key], set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(self.reverse.pop(current, ()))
            entry = self.entries.get(current)
            if type(entry) is _Entry:
                for dependency, _seal in entry.dependencies:
                    parents = self.reverse.get(dependency)
                    if parents is not None:
                        parents.discard(current)
                        if not parents:
                            self.reverse.pop(dependency, None)
            self.entries[current] = None


class RequestGeneratedMaterials:
    """Borrow fresh declarations within one dynamic root; never skip generation."""

    def __init__(self):
        self._local = threading.local()

    @contextmanager
    def request(self, context):
        from .context import AdmissionRejected, ExecutionContext, LedgerScope, TaskLedger
        if (type(context) is not ExecutionContext or type(context.ledger) is not TaskLedger
                or type(context.scope) is not LedgerScope):
            yield
            return
        previous = getattr(self._local, "session", None)
        if previous is not None and previous.matches(context):
            yield
            return
        try:
            session = _Session(context)
        except AdmissionRejected:
            yield
            return
        self._local.session = session
        try:
            yield
        finally:
            session.active = False
            session.entries.clear()
            session.tickets.clear()
            session.reverse.clear()
            self._local.session = previous

    def _session(self, context):
        session = getattr(self._local, "session", None)
        return session if session is not None and session.matches(context) else None

    def view(self, sdk, context, output_dir):
        from ..sdk import SDKLibrary
        if (self._session(context) is None or type(sdk) is not SDKLibrary
                or type(sdk.converted_functions) is not dict
                or any(type(key) is not str for key in sdk.converted_functions)):
            return None
        return CDeclarationView(self, context, sdk, (output_dir / "c").resolve())

    def _lookup(self, session, key, directory):
        if key not in session.entries:
            return False, None, None
        states, values, observed = {}, {}, {}
        pending = [(key, False)]

        def unchanged():
            return (self._session(session.context) is session
                    and all(session.entries.get(name) is entry
                            for name, entry in observed.items()))

        def reject(current):
            if unchanged():
                session.invalidate(current)
            states[current] = 3

        while pending:
            current, leaving = pending.pop()
            if not unchanged():
                return True, None, None
            if not leaving and states.get(current) == 2:
                continue
            entry = session.entries.get(current)
            if type(entry) is not _Entry:
                states[current] = 3
                continue
            observed.setdefault(current, entry)
            if leaving:
                if any(states.get(dep) != 2 or session.entries.get(dep) is not observed.get(dep)
                       or observed[dep].seal != seal for dep, seal in entry.dependencies):
                    reject(current)
                else:
                    states[current] = 2
                continue
            if states.get(current) == 1:
                reject(current)
                continue
            value = json.loads(entry.payload.decode("utf-8"))
            try:
                _check_files(value)
            except (OSError, ValueError, TypeError):
                reject(current)
                continue
            if not unchanged():
                return True, None, None
            values[current] = value
            states[current] = 1
            pending.append((current, True))
            for dependency, seal in reversed(entry.dependencies):
                child = session.entries.get(dependency)
                if type(child) is not _Entry or child.seal != seal:
                    reject(current)
                    break
                pending.append((dependency, False))
        if not unchanged() or states.get(key) != 2:
            return True, None, None
        value = values[key]
        if value["c_directory"] != str(directory):
            return True, None, None
        return True, value["metadata"], observed[key].seal


def _check_files(value):
    if _observe(value["source_path"]) != value["source_observation"]:
        raise _Unsupported("source_changed")
    for row in value["files"]:
        if _observe(row["path"]) != row["identity"]:
            raise _Unsupported("output_changed")


def _ir_snapshot(module):
    from types import GetSetDescriptorType
    from ..ir.nodes import IrModule
    from ..semantic.rule_frontend import SemanticBinding
    from . import ir_materials

    if type(module) is not IrModule:
        raise _Unsupported("opaque_ir_module")
    bindings = module.semantic_bindings
    if type(bindings) is not list:
        raise _Unsupported("opaque_semantic_bindings")
    records = []
    for binding in bindings:
        if (type(binding) is not SemanticBinding or type(SemanticBinding) is not type
                or type(vars(SemanticBinding).get("__dict__")) is not GetSetDescriptorType):
            raise _Unsupported("opaque_semantic_binding")
        # Read only the native instance dictionary; no serializer or field descriptor.
        fields = object.__getattribute__(binding, "__dict__")
        raw = _encoded(fields)
        if type(fields) is not dict or set(fields) != {
                "id", "semantic_name", "description", "confidence", "source",
                "algorithm", "constant_value"}:
            raise _Unsupported("semantic_binding_fields")
        records.append(json.loads(raw.decode("utf-8")))
    detached = object.__new__(IrModule)
    detached.__dict__.update(vars(module))
    detached.semantic_bindings = records
    return ir_materials.freeze(detached)


@dataclass
class CDeclarationMaterial:
    """Detached lookup semantics, including known-invalid declaration masks."""
    base: object
    entries: dict

    def __getattr__(self, name):
        return getattr(self.base, name)

    def get_converted_function(self, path):
        key = _key(path)
        if key in self.entries:
            return json.loads(_encoded(self.entries[key]).decode('utf-8'))
        return self.base.get_converted_function(path)

    def get_subvi_signature(self, path):
        from ..sdk import SDKLibrary
        if _key(path) in self.entries:
            value = self.get_converted_function(path)
            return SDKLibrary._ir_to_signature(path, value) if value is not None else None
        return self.base.get_subvi_signature(path)

    @property
    def converted_functions(self):
        result = {key: value for key, value in self.base.converted_functions.items()
                  if _key(key) not in self.entries}
        result.update((key, self.get_converted_function(key)) for key, value in self.entries.items()
                      if value is not None)
        return result


class CDeclarationView:
    """Route original declaration writes to base; return detached C-only values."""

    def __init__(self, pool, context, sdk, directory):
        self._pool = pool
        self._context = context
        self._session = pool._session(context)
        self._base = sdk
        self._directory = directory
        self._source_key = self._ticket = None
        self._consumed = {}
        self._published = False
        self._published_entry = None

    def __getattr__(self, name):
        return getattr(self._base, name)

    def _require(self):
        from .context import AdmissionRejected
        if (self._pool._session(self._context) is not self._session
                or (self._source_key is not None
                    and self._session.tickets.get(self._source_key) != self._ticket)):
            raise AdmissionRejected("Generated C declaration scope ended")

    def retry_material(self):
        """Capture all current lookup masks while retaining the live root fence."""
        self._require()
        entries = {}
        for key in tuple(self._session.entries):
            known, value, _seal = self._pool._lookup(self._session, key, self._directory)
            if not known:
                raise _Unsupported('declaration_snapshot_changed')
            entries[key] = value
        self._require()
        binding = (self._session, self._source_key, self._ticket, self._published,
                   dict(self._session.entries))
        return CDeclarationMaterial(self._base, entries), binding

    def matches_retry_binding(self, binding):
        self._require()
        return (self._session is binding[0] and self._source_key == binding[1]
                and self._ticket == binding[2] and self._published == binding[3]
                and len(self._session.entries) == len(binding[4])
                and all(key in self._session.entries and self._session.entries[key] is entry
                        for key, entry in binding[4].items()))

    def begin(self, path):
        if self._pool._session(self._context) is not self._session:
            return
        key = _key(path)
        self._consumed.clear()
        self._published = False
        self._published_entry = None
        self._session.invalidate(key)
        self._session.serial += 1
        self._session.tickets[key] = self._session.serial
        self._source_key, self._ticket = key, self._session.serial

    def _lookup(self, path):
        self._require()
        key = _key(path)
        known, value, seal = self._pool._lookup(self._session, key, self._directory)
        self._require()
        if known:
            previous = self._consumed.get(key, seal)
            self._consumed[key] = seal if previous == seal else None
        return known, value

    def get_converted_function(self, path):
        known, value = self._lookup(path)
        result = value if known else self._base.get_converted_function(path)
        self._require()
        return result

    def get_subvi_signature(self, path):
        from ..sdk import SDKLibrary
        known, value = self._lookup(path)
        if known:
            result = SDKLibrary._ir_to_signature(path, value) if value is not None else None
        else:
            result = self._base.get_subvi_signature(path)
        self._require()
        return result

    @property
    def converted_functions(self):
        self._require()
        result = {key: value for key, value in self._base.converted_functions.items()
                  if _key(key) not in self._session.entries}
        for key in tuple(self._session.entries):
            _known, value, _seal = self._pool._lookup(self._session, key, self._directory)
            if value is not None:
                result[key] = value
        self._require()
        return result

    def publish(self, *, module, source_observation, source, header, artifact,
                call_contract, member_facts, unlowered, errors):
        from . import ir_materials
        key, ticket = self._source_key, self._ticket

        def current():
            return (key is not None and self._pool._session(self._context) is self._session
                    and self._source_key == key and self._ticket == ticket
                    and self._session.tickets.get(key) == ticket and not self._published)

        if not current():
            return {"state": "not_retained", "reason": "scope_or_attempt_changed"}
        try:
            if not ir_materials.native():
                raise _Unsupported("non_native_ir")
            before = _ir_snapshot(module)
            detached = ir_materials.thaw(before)
            payload, dependencies = _declaration(
                self, detached, source_observation, source, header, artifact,
                call_contract, member_facts, unlowered, errors)
            raw = _encoded(payload)
            value = json.loads(raw.decode("utf-8"))
            dependency_entries = {}
            for dependency, seal in dependencies:
                known, metadata, observed = self._pool._lookup(
                    self._session, dependency, self._directory)
                if not known or metadata is None or observed != seal:
                    raise _Unsupported("dependency_changed_or_unsealed")
                dependency_entries[dependency] = self._session.entries[dependency]
            if not ir_materials.native() or _ir_snapshot(module) != before:
                raise _Unsupported("producer_ir_changed")
            _check_files(value)
            entry = _Entry(raw, hashlib.sha256(raw).hexdigest(), tuple(dependencies))
            if (not current() or any(self._session.entries.get(name) is not entry
                                     for name, entry in dependency_entries.items())):
                return {"state": "not_retained", "reason": "scope_or_attempt_changed"}
        except (OSError, ValueError, TypeError, AttributeError,
                RecursionError, UnicodeError) as error:
            if current():
                self._session.invalidate(key)
            return {"state": "not_retained", "reason": str(error) or "unsupported_declaration"}
        self._session.entries[key] = entry
        self._published = True
        self._published_entry = entry
        for dependency, _seal in dependencies:
            self._session.reverse.setdefault(dependency, set()).add(key)
        return {"state": "retained_candidate_declaration", "seal": entry.seal,
                "qualification": "not_verified"}

    def discard_owned_publication(self):
        """Undo only this attempt's declaration after a later local failure."""
        if (self._published_entry is not None and self._session.active
                and self._session.tickets.get(self._source_key) == self._ticket
                and self._session.entries.get(self._source_key) is self._published_entry):
            self._session.invalidate(self._source_key)
        self._published_entry = None


def _declaration(view, module, observation, source, header, artifact, contract, facts,
                 unlowered, errors):
    from ..ir.nodes import IrModule, IrNodeKind, TypedIrNode
    from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
    from ..ir.type_codec import terminal_to_dict, type_to_dict
    from ..types.naming import vi_to_function_name
    from ..contracts.targets import TargetLanguage
    from ..types.type_system import terminal_to_c
    from ..registry.hashing import GENERATOR_VERSION

    _encoded((observation, artifact, contract, facts, unlowered, errors))
    if (type(module) is not IrModule or module.mode != "function"
            or module.interface_status != "declared" or module.dataflow_status != "complete"
            or module.scc_strategy == "forward_decl" or unlowered or errors
            or type(source) is not str or type(header) is not str or type(observation) is not dict):
        raise _Unsupported("unsupported_scalar_declaration")
    # Snapshot inert metadata before comparing; never execute custom serializers.
    if (type(artifact) is not dict or type(artifact.get("contract")) is not dict
            or type(facts) is not dict or facts.get("source") != observation
            or set(facts) != {"source", "pseudo", "subvi", "ir", "interface", "semantic",
                              "semantic_state", "capability", "vi_mode", "ai_policy", "generator"}
            or any(type(facts[name]) is not str or len(facts[name]) != 64
                   or any(char not in "0123456789abcdef" for char in facts[name])
                   for name in ("pseudo", "subvi", "ir", "interface", "semantic"))
            or type(facts["ai_policy"]) is not dict
            or type(facts["generator"]) is not int or facts["generator"] != GENERATOR_VERSION
            or any(type(facts[name]) is not str for name in
                   ("semantic_state", "capability", "vi_mode"))):
        raise _Unsupported("incomplete_member_facts")
    source_path = Path(module.vi_path)
    if _key(source_path) != view._source_key or _observe(source_path) != observation:
        raise _Unsupported("source_changed")
    scalar = [type_to_dict(LvType(kind)) for kind in
              (LvTypeKind.DBL, LvTypeKind.I32, LvTypeKind.BOOLEAN)]
    if (type(module.terminals) is not list or not module.terminals
            or any(type(item) is not Terminal or item.direction not in
                   (TerminalDirection.INPUT, TerminalDirection.OUTPUT)
                   or type_to_dict(item.lv_type) not in scalar for item in module.terminals)):
        raise _Unsupported("unsupported_scalar_interface")
    symbol = vi_to_function_name(source_path, TargetLanguage.C)
    terminals = [terminal_to_dict(item) for item in module.terminals]
    expected = {"abi": "legacy-scalar-v1", "vi_path": module.vi_path, "symbol": symbol,
                "mode": "function", "return_type": "void", "terminals": terminals}
    if contract != expected or artifact.get("contract", {}).get("violations"):
        raise _Unsupported("scalar_contract_mismatch")
    prototype = "void " + symbol + "(" + (", ".join(terminal_to_c(item)
                 for item in module.terminals) or "void") + ");"
    if prototype not in header.splitlines() or '#include "' + symbol + '.h"' not in source:
        raise _Unsupported("scalar_prototype_mismatch")
    files = []
    for suffix, text, field in ((".c", source, "source_file"), (".h", header, "header_file")):
        path = Path(artifact[field])
        if path.name != symbol + suffix or path.parent.resolve() != view._directory:
            raise _Unsupported("different_c_output_directory")
        identity = _observe(path)
        if identity["sha256"] != hashlib.sha256(text.encode("utf-8")).hexdigest():
            raise _Unsupported("producer_output_changed")
        files.append({"path": str(path), "identity": identity})
    dependencies, discovered, pending, seen = [], set(), list(module.body), set()
    while pending:
        node = pending.pop()
        if type(node) is not TypedIrNode or id(node) in seen:
            raise _Unsupported("opaque_or_alias_ir")
        seen.add(id(node))
        pending.extend(node.children)
        if node.kind == IrNodeKind.CALL and node.attrs.get("call_kind") == "subvi":
            path = node.attrs.get("subvi_path")
            if type(path) is not str or not Path(path).is_absolute() or not node.attrs.get("resolved"):
                raise _Unsupported("unbound_c_dependency")
            discovered.add(_key(path))
    if discovered != {_key(path) for path in module.callees}:
        raise _Unsupported("incomplete_c_dependency_set")
    for key in sorted(discovered):
        known, value, seal = view._pool._lookup(view._session, key, view._directory)
        if not known or value is None or view._consumed.get(key) != seal:
            raise _Unsupported("dependency_changed_or_unsealed")
        dependencies.append((key, seal))
    metadata = {"vi_name": module.vi_name, "function_name": symbol,
                "source_file": artifact["source_file"], "c_source_file": artifact["source_file"],
                "c_header_file": artifact["header_file"], "c_call_contract": contract,
                "params": [terminal_to_dict(item) for item in module.terminals
                           if item.direction == TerminalDirection.INPUT],
                "returns": [terminal_to_dict(item) for item in module.terminals
                            if item.direction == TerminalDirection.OUTPUT],
                "interface_status": module.interface_status, "output_slots": dict(module.output_slots),
                "target_abis": {}}
    return {"profile": "generated-scalar-c-declaration-v1", "qualification": "not_verified",
            "source_path": str(source_path), "source_observation": observation,
            "c_directory": str(view._directory), "metadata": metadata, "files": files,
            "member_facts": facts, "dependencies": dependencies}, dependencies


from ..common.native_snapshot import capture_native_namespace as _capture_retry_native
_RETRY_NATIVE = _capture_retry_native({
    "__name__": __name__, "CDeclarationMaterial": CDeclarationMaterial,
    "CDeclarationView": CDeclarationView, "RequestGeneratedMaterials": RequestGeneratedMaterials,
    "_Session": _Session, "_Entry": _Entry, "_observe": _observe, "_check_files": _check_files,
    "_key": _key, "_encoded": _encoded,
})
_RETRY_NATIVE = (globals(),) + _RETRY_NATIVE[1:]
