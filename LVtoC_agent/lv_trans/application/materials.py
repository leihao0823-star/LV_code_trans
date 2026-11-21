"""Request-local exact text facts; never semantic, source or publication proof."""

from __future__ import annotations

from contextlib import contextmanager
from collections import OrderedDict
from dataclasses import dataclass, fields
import ast
import json
import math
from pathlib import Path
import re
import threading


class _Unfreezable(ValueError):
    pass


def _types():
    from ..ast import models
    from ..compat import normalizer, raw_parser
    from ..graph import call_graph

    return {kind.__name__: kind for module in (
        models, raw_parser, normalizer, call_graph,
    ) for kind in module._PURE_FACT_TYPES}

def _freeze(value):
    """Freeze exact values; repeated mutable values keep the original path."""
    kinds = _types()
    records = {kind for kind in kinds.values() if hasattr(kind, "__dataclass_fields__")}
    enums = {kinds["OpKind"], kinds["AdvisorSource"]}
    seen = set()

    def visit(item):
        kind = type(item)
        if item is None:
            return ["none"]
        if kind is str or kind is bool or kind is int:
            if kind is str:
                item.encode("utf-8")
            return [kind.__name__, item]
        if kind is float:
            if not math.isfinite(item):
                raise _Unfreezable()
            return ["float", item]
        if any(kind is value for value in enums):
            return ["enum", kind.__name__, item.value]
        if kind is tuple:
            return ["tuple", [visit(child) for child in item]]
        if kind is not list and kind is not dict and not any(kind is value for value in records):
            raise _Unfreezable()
        if id(item) in seen:
            # AST inputs and attrs can alias; do not change that legacy relation.
            raise _Unfreezable()
        seen.add(id(item))
        if kind is list:
            return ["list", [visit(child) for child in item]]
        if kind is dict:
            return ["dict", [[visit(key), visit(child)] for key, child in item.items()]]
        names = tuple(field.name for field in fields(kind))
        if set(vars(item)) != set(names):
            raise _Unfreezable()
        return ["record", kind.__name__, [[name, visit(vars(item)[name])] for name in names]]

    try:
        return json.dumps(visit(value), ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (RecursionError, UnicodeError, ValueError) as error:
        raise _Unfreezable() from error


def _thaw(payload):
    kinds = _types()

    def visit(item):
        tag = item[0]
        if tag == "none":
            return None
        if tag in ("str", "bool", "int", "float"):
            return item[1]
        if tag == "enum":
            return kinds[item[1]](item[2])
        if tag == "list":
            return [visit(child) for child in item[1]]
        if tag == "tuple":
            return tuple(visit(child) for child in item[1])
        if tag == "dict":
            return {visit(key): visit(child) for key, child in item[1]}
        return kinds[item[1]](**{name: visit(child) for name, child in item[2]})

    return visit(json.loads(payload.decode("utf-8")))


@dataclass(frozen=True)
class FactsObservation:
    hits: int
    computed: int
    bypassed: int
    retained_entries: int
    retained_bytes: int


class _Session:
    def __init__(self, context):
        self.context = context
        self.ledger = context.ledger
        self.generation = context.ledger.generation
        self.scope = context.scope
        self.epoch = self.scope.epoch()
        self.entries = {}
        self.resolutions = {}
        self.resolution_incomplete = False
        self.bytes = 0
        self.hits = self.computed = self.bypassed = 0

    def matches(self, context):
        return (context is self.context and context.ledger is self.ledger
                and context.ledger.generation == self.generation
                and context.scope is self.scope and self.scope.accepts(self.epoch))


class SharedPureFacts:
    """Bounded process-local bytes and single-flight, with no shared authority.

    Producers run on their original caller, never a new worker. A subscriber
    leaving does not release an in-flight producer or authorize another task.
    """
    def __init__(self, *, max_entries=64, max_bytes=4 * 1024 * 1024):
        if type(max_entries) is not int or type(max_bytes) is not int or min(max_entries, max_bytes) < 0:
            raise ValueError('Nonnegative shared retention limits required')
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self._condition = threading.Condition(threading.RLock())
        self._entries, self._pending = OrderedDict(), {}
        self._bytes = 0
        self.computed = self.hits = self.waits = 0

    def get(self, key, compute, *, encode, decode, current, permitted, accept):
        from .context import AdmissionRejected
        identity = threading.get_ident()
        size = len(key[-1])
        owned = False
        with self._condition:
            while True:
                if not current():
                    raise AdmissionRejected('Shared facts subscriber scope ended')
                if not permitted():
                    break
                if key in self._entries:
                    payload = self._entries.pop(key)
                    self._entries[key] = payload
                    self.hits += 1
                    break
                if key in self._pending:
                    if self._pending[key] == identity:
                        break  # Reentrant calls cannot wait on themselves.
                    self.waits += 1
                    self._condition.wait(.05)
                    continue
                while self._entries and (len(self._entries) + len(self._pending) >= self.max_entries
                                         or self._bytes + size > self.max_bytes):
                    old, value = self._entries.popitem(last=False)
                    self._bytes -= len(old[-1]) + len(value)
                if (len(self._pending) >= self.max_entries or self._bytes + size > self.max_bytes):
                    break
                self._pending[key] = identity
                self._bytes += size
                self.computed += 1
                owned = True
                break
        if not owned:
            if 'payload' in locals():
                value = decode(payload)
                if not current():
                    raise AdmissionRejected('Shared facts subscriber scope ended')
                if permitted() and (accept is None or accept(value)):
                    return value
            return compute()
        try:
            value = compute()
            if current() and permitted() and (accept is None or accept(value)):
                try:
                    payload = encode(value)
                except _Unfreezable:
                    payload = None
                if payload is not None and current() and permitted():
                    with self._condition:
                        while self._entries and self._bytes + len(payload) > self.max_bytes:
                            old, data = self._entries.popitem(last=False)
                            self._bytes -= len(old[-1]) + len(data)
                        if self._bytes + len(payload) <= self.max_bytes:
                            self._entries[key] = payload
                            self._bytes += len(payload)
                            # Transfer the reserved key charge to the completed
                            # entry before another subscriber can evict it.
                            self._pending.pop(key)
                            owned = False
                            self._condition.notify_all()
            return value
        finally:
            with self._condition:
                if owned and self._pending.get(key) == identity:
                    self._pending.pop(key)
                    self._bytes -= size
                self._condition.notify_all()


_SHARED_RULE_FACTS = SharedPureFacts()


class RequestFactsPool:
    """Completed facts only, owned by a dynamic root call on the current thread."""

    def __init__(self):
        self._local = threading.local()
        # Opportunistic retention limits only; exhaustion never refuses work.
        self._max_entries = 64
        self._max_bytes = 4 * 1024 * 1024
        self._shared_rules = _SHARED_RULE_FACTS

    @contextmanager
    def request(self, context):
        previous = getattr(_PRODUCER_ROOT, "current", None)
        _PRODUCER_ROOT.current = (self, None)
        try:
            with self._request_owned(context):
                yield
        finally:
            _PRODUCER_ROOT.current = previous

    @contextmanager
    def producer_audit(self, *, max_entries=64, max_bytes=4 * 1024 * 1024):
        """Explicit diagnostics only; preserve normal task/cache/credential policy."""
        from .producer_materials import ProducerMaterialAudit
        audit = ProducerMaterialAudit(self, max_entries=max_entries, max_bytes=max_bytes)
        previous = getattr(_PRODUCER_AUDITS, "current", None)
        _PRODUCER_AUDITS.current = audit
        try:
            yield audit
        finally:
            try:
                audit.close()
            finally:
                _PRODUCER_AUDITS.current = previous

    @contextmanager
    def _request_owned(self, context):
        from .context import AdmissionRejected, ExecutionContext, LedgerScope, TaskLedger
        if (type(context) is not ExecutionContext or type(context.ledger) is not TaskLedger
                or type(context.scope) is not LedgerScope):
            yield
            return
        previous = getattr(self._local, "session", None)
        if previous is not None and previous.matches(context):
            _PRODUCER_ROOT.current = (self, previous)
            yield
            return
        try:
            session = _Session(context)
        except AdmissionRejected:
            yield
            return
        self._local.session = session
        _PRODUCER_ROOT.current = (self, session)
        try:
            yield
        finally:
            _producer_root_exited(self, session)
            self._local.last = FactsObservation(
                session.hits, session.computed, session.bypassed,
                len(session.entries) + len(session.resolutions), session.bytes,
            )
            session.entries.clear()
            session.resolutions.clear()
            session.bytes = 0
            self._local.session = previous

    @property
    def last_observation(self):
        return getattr(self._local, "last", FactsObservation(0, 0, 0, 0, 0))

    def for_context(self, context):
        return _FactsAccess(self, context)

    def _session(self, context):
        session = getattr(self._local, "session", None)
        return session if session is not None and session.matches(context) else None

    def _get(self, context, profile, materials, callback, *, native=True, accept=None, codec=None,
             shared=False):
        session = self._session(context)
        if session is None:
            return callback()
        if shared:
            from ..registry import hashing
            version_names = ('REGISTRY_SCHEMA_VERSION', 'IR_VERSION', 'SEMANTIC_VERSION',
                             'GENERATOR_VERSION', 'TYPE_SYSTEM_VERSION', 'COMPAT_VERSION')
            versions = tuple(getattr(hashing, name) for name in version_names)
            original_native = native
            native = lambda: (versions == tuple(getattr(hashing, name) for name in version_names)
                              and (original_native() if callable(original_native) else original_native))
            profile = profile, versions
        permitted = native() if callable(native) else native
        if not permitted:
            if session is not None:
                session.bypassed += 1
            return callback()
        encode, decode = (_freeze, _thaw) if codec is None else codec
        try:
            key = (profile, encode(materials))
        except _Unfreezable:
            session.bypassed += 1
            return callback()
        if shared:
            implementation_current = native
            def material_current():
                try:
                    return implementation_current() and encode(materials) == key[1]
                except _Unfreezable:
                    return False
            native = material_current
        permitted = native() if callable(native) else native
        if not session.matches(context) or not permitted:
            return callback()
        if key in session.entries:
            value = decode(session.entries[key])
            permitted = native() if callable(native) else native
            if not session.matches(context) or not permitted or (accept is not None and not accept(value)):
                return callback()
            session.hits += 1
            return value
        session.computed += 1
        if shared and self._max_entries > 0 and self._max_bytes > 0:
            value = self._shared_rules.get(key, callback,
                encode=encode, decode=decode, current=lambda: session.matches(context),
                permitted=native, accept=accept)
        else:
            value = callback()
        permitted = native() if callable(native) else native
        if not session.matches(context) or not permitted or (accept is not None and not accept(value)):
            session.bypassed += 1
            return value
        try:
            payload = encode(value)
        except _Unfreezable:
            session.bypassed += 1
            return value
        size = len(key[1]) + len(payload)
        if (len(session.entries) + len(session.resolutions) >= self._max_entries
                or size > self._max_bytes - session.bytes):
            session.bypassed += 1
            return value
        permitted = native() if callable(native) else native
        if not session.matches(context) or not permitted:
            session.bypassed += 1
            return value
        session.entries[key] = payload
        session.bytes += size
        return value


class _FactsAccess:
    def __init__(self, pool, context):
        self._pool = pool
        self._context = context

    def normalize(self, raw, callback):
        if self._pool._session(self._context) is None:
            return callback(raw)
        from ..compat import normalizer
        from ..graph import interface_parser
        native = lambda: (callback is normalizer._PURE_NORMALIZE
                  and _syntax_native(normalizer._RULE_MATERIAL_NATIVE, interface_parser._LOWERING_NATIVE)
                  and all(vars(normalizer).get(name) is value
                          for name, value in normalizer._PURE_NORMALIZE_HELPERS)
                  and all(vars(interface_parser).get(name) is value
                          for name, value in interface_parser._PURE_INTERFACE_HELPERS)
                  and normalizer._normalize_pseudo is normalizer._PURE_NORMALIZE_PSEUDO
                  and normalizer._normalize_subvi_info is normalizer._PURE_NORMALIZE_SUBVI
                  and interface_parser.parse_interface is interface_parser._PURE_PARSE_INTERFACE)
        return self._pool._get(
            self._context, "normalized-materials-v1:codec-v1", raw,
            lambda: callback(raw), native=native, shared=True,
        )

    def parse(self, parser, vi_path, pseudo):
        if self._pool._session(self._context) is None:
            return parser.parse(vi_path, pseudo)
        from ..parser import pseudocode_parser as module
        from ..lowering.rules import subvi
        native = lambda: (type(parser) is module._PURE_PARSE_CLASS
                  and _syntax_native(module._PURE_FACT_NATIVE, subvi._LOWERING_NATIVE)
                  and vars(module).get("PseudocodeParser") is module._PURE_PARSE_CLASS and not vars(parser)
                  and subvi.split_top_level_args is subvi._PURE_SPLIT_TOP_LEVEL_ARGS
                  and len(vars(module.PseudocodeParser)) == len(module._PURE_PARSE_METHODS)
                  and all(vars(module.PseudocodeParser).get(name) is value
                          for name, value in module._PURE_PARSE_METHODS)
                  and all(vars(module).get(name) is value
                          for name, value in module._PURE_PARSE_HELPERS)
                  and type(pseudo) is str
                  and (type(vi_path) is str or type(vi_path) is type(Path())))
        if not native() or self._pool._session(self._context) is None:
            return parser.parse(vi_path, pseudo)
        if 'polymorphicsubvi' in pseudo.lower():
            from ..common.polymorphic import active_resolution
            from .polymorphic_materials import ResolutionMaterial, _native as resolution_native
            if active_resolution() is not None:
                return parser.parse(vi_path, pseudo)
            session = self._pool._session(self._context)
            key = (str(Path(vi_path).resolve()), pseudo)
            retained = session.resolutions.get(key)
            if retained is not None:
                result = retained.parse(parser)
                session.hits += 1
                return result
            if not resolution_native():
                session.resolution_incomplete = True
                session.bypassed += 1
                return parser.parse(vi_path, pseudo)
            remaining = self._pool._max_bytes - session.bytes
            if (remaining <= 0 or len(pseudo.encode('utf-8')) > remaining
                    or len(session.entries) + len(session.resolutions) >= self._pool._max_entries):
                session.resolution_incomplete = True
                return parser.parse(vi_path, pseudo)
            material = ResolutionMaterial(self._context, vi_path, pseudo, remaining)
            result = material.parse(parser)
            session.computed += 1
            if not material.reason and material.size <= remaining:
                session.resolutions[key] = material
                session.bytes += material.size
            else:
                session.resolution_incomplete = True
            return result
        try:
            path = Path(vi_path)
            locator, stem = str(path.resolve()), path.stem
        except (OSError, ValueError):
            return parser.parse(vi_path, pseudo)
        return self._pool._get(
            self._context, "normalized-syntax-v1:codec-v1",
            (locator, stem, pseudo), lambda: parser.parse(vi_path, pseudo), native=native, shared=True,
            accept=lambda value: (type(value) is module.VI_AST
                                  and value.vi_path == locator and value.vi_name == stem),
        )

    def resolution_materials(self, vi_path, pseudo=None):
        session = self._pool._session(self._context)
        if session is None:
            return ()
        if session.resolution_incomplete:
            from .polymorphic_materials import ResolutionMaterialError
            raise ResolutionMaterialError('polymorphic_material_unavailable')
        path = str(Path(vi_path).resolve())
        return tuple(material for (source, text), material in session.resolutions.items()
                     if source == path and (pseudo is None or text == pseudo))

    def scanner_dependencies(self, locator, pseudo, callback):
        if self._pool._session(self._context) is None:
            return callback(pseudo)
        from ..graph import project_scanner as module
        native = lambda: (callback is module._PURE_SCANNER_DEPENDENCIES
                  and _syntax_native(module._PURE_FACT_NATIVE)
                  and module._extract_vi_paths is module._PURE_SCANNER_PATHS
                  and module._SUBVI_PATTERN is module._PURE_SCANNER_PATTERN)
        return self._pool._get(
            self._context, "scanner-raw-deps-v1:codec-v1",
            (locator, pseudo), lambda: callback(pseudo), native=native, shared=True,
        )

    def subvi_references(self, locator, text, callback):
        if self._pool._session(self._context) is None:
            return callback(text)
        from ..graph import call_graph as module
        native = lambda: (callback is module._PURE_CALL_GRAPH
                  and _syntax_native(module._PURE_FACT_NATIVE)
                  and module._extract_vi_paths is module._PURE_CALL_GRAPH_PATHS)
        return self._pool._get(
            self._context, "batch-subvi-refs-v1:codec-v1",
            (locator, text), lambda: callback(text), native=native, shared=True,
        )

    def semantic_rules(self, internal, callback):
        if self._pool._session(self._context) is None:
            return callback(internal)
        from .semantic_materials import rules
        return rules(self, internal, callback)

    def emit_typed(self, prepared, target, emitter, *, with_receipt=False):
        if self._pool._session(self._context) is None:
            instance = emitter(prepared)
            value = instance.generate()
            return (value, getattr(instance, 'source_ledger_receipt', None)) if with_receipt else value
        from .emission_materials import emit
        return emit(self, prepared, target, emitter, with_receipt=with_receipt)

    def lower_ir(self, callback, enriched, vi_path, subvi_info, sdk, *, pseudo, scc_strategy):
        if self._pool._session(self._context) is None:
            return callback(enriched, vi_path, subvi_info, sdk,
                            pseudo=pseudo, scc_strategy=scc_strategy)
        from .ir_materials import lower
        return lower(self, callback, enriched, vi_path, subvi_info, sdk,
                     pseudo=pseudo, scc_strategy=scc_strategy)


def _syntax_native(*snapshots):
    from ..common.native_snapshot import matches_native_namespace
    from .producer_materials import _metadata
    try:
        return (all(getattr(module, name) is value and getattr(value, '__code__', None) is code
                    and getattr(value, '__defaults__', None) is defaults
                    and tuple((getattr(value, '__kwdefaults__', None) or {}).items()) == keywords
                    for module, name, value, code, defaults, keywords in _SYNTAX_STANDARD)
                and all(matches_native_namespace(snapshot, _metadata) for snapshot in snapshots))
    except (_Unfreezable, ValueError, TypeError, AttributeError):
        return False


_SYNTAX_STANDARD = tuple((module, name, getattr(module, name),
                         getattr(getattr(module, name), '__code__', None),
                         getattr(getattr(module, name), '__defaults__', None),
                         tuple((getattr(getattr(module, name), '__kwdefaults__', None) or {}).items()))
    for module, names in ((ast, ('parse', 'literal_eval')),
                          (re, ('match', 'search', 'findall', 'finditer', 'sub', 'split', 'compile', '_compile')))
    for name in names)


_PRODUCER_AUDITS = threading.local()
_PRODUCER_ROOT = threading.local()


def _producer_audit():
    audit = getattr(_PRODUCER_AUDITS, "current", None)
    if audit is None:
        return None
    current = getattr(_PRODUCER_ROOT, "current", None)
    if current is None or current[0] is not audit.pool or current[1] is None:
        return None
    session = current[1]
    return audit if (not audit.closed and session.matches(session.context)) else None


def _producer_root_exited(pool, session):
    audit = getattr(_PRODUCER_AUDITS, "current", None)
    if audit is not None and audit.pool is pool:
        try:
            audit.root_exited(session)
        except Exception:
            # Explicit diagnostics never replace task failure or cleanup.
            pass


def _producer_call(recipe, callback, inputs, outputs=None):
    """Factories run only inside an explicitly enabled, current root audit."""
    audit = _producer_audit()
    if audit is None:
        return callback()
    ticket = None
    try:
        if audit.ready(recipe):
            ticket = audit.begin(recipe, inputs())
    except Exception:
        _producer_note(audit, recipe, "input-observation-failed")
    try:
        value = callback()
    except BaseException:
        if ticket is not None:
            try:
                audit.abort(ticket)
            except Exception:
                pass
        raise
    if ticket is not None:
        try:
            audit.end(ticket, outputs(value) if outputs is not None else {"result": value})
        except Exception:
            try:
                audit.abort(ticket)
            except Exception:
                pass
    return value


def _producer_artifact(recipe, inputs):
    audit = _producer_audit()
    if audit is not None:
        try:
            if audit.ready(recipe):
                audit.artifact(recipe, inputs())
        except Exception:
            _producer_note(audit, recipe, "artifact-observation-failed")


def _producer_locator(value):
    from .producer_materials import locator
    return locator(value)


def _producer_frontend_inputs(*args):
    from .producer_materials import frontend_inputs
    return frontend_inputs(*args)


def _producer_extraction_source(module):
    from .producer_materials import extraction_source
    return extraction_source(module)


def _producer_note(audit, recipe, reason):
    try:
        audit.unavailable(recipe, reason)
    except Exception:
        pass
