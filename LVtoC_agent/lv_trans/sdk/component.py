"""Isolated Batch component effects joined to the target-registry commit.

The working SDK is not a published dependency. Only the owning component may
stage effects; its final registry barrier admits and commits the complete SDK.
"""
import threading
from contextlib import contextmanager
from pathlib import Path

from .library import SDKLibrary, _SDK_EFFECT_LOCK
from .converted import _versions


def _values():
    from ..application import producer_materials, value_graph
    kinds = {kind.__name__: kind for kind in producer_materials._RECORDS + producer_materials._ENUMS}
    return producer_materials, lambda payload: value_graph.thaw(payload, kinds)


def _keys(sdk):
    return set(sdk.converted_functions) | set(sdk.converted_python) | set(sdk.subvi_signatures)


def _triplet(sdk, key):
    return tuple((key in table, table.get(key)) for table in (
        sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures))


class ComponentEffects:
    def __init__(self, sdk, context, members):
        from ..registry.hashing import canonical_path_key
        if type(sdk) is not SDKLibrary:
            raise ValueError('component_native_unpublished_sdk_required')
        values, thaw = _values()
        self.base, self.context = sdk, context
        self.members = frozenset(canonical_path_key(path) for path in members)
        self.owner = sdk.publication_owner()
        self._publication_binding = (self.owner.stage_recovery_binding(context, self.members)
                                     if self.owner is not None else None)
        self.thread = threading.get_ident()
        self.epoch = context.scope.epoch()
        self.versions = _versions()
        with _SDK_EFFECT_LOCK:
            self.expected = values._capture(sdk)
            self.tokens = sdk._effect_tokens()
            self.working = thaw(self.expected)
            if self.owner is not None:
                self.working.bind_publication_candidate(self.owner)
        self.active = True
        self.committed = False
        self._prepared = None
        self._receipts = []
        self._source_materials = []

    def check(self):
        from ..application.context import AdmissionRejected
        values, _ = _values()
        if (not self.active or threading.get_ident() != self.thread
                or self.versions != _versions() or not values.native()
                or self.base.publication_owner() is not self.owner
                or self.working.publication_owner() is not self.owner
                or values._capture(self.base) != self.expected or self.base._effect_tokens() != self.tokens):
            raise ValueError('component_sdk_owner_changed')
        if not self.context.scope.accepts(self.epoch):
            raise AdmissionRejected('Component SDK scope no longer current')
        if self._publication_binding is not None:
            self._publication_binding.check()
        for material in self._source_materials:
            material.check()

    def retain_source_material(self, material):
        """Keep a recovered source binding alive through the final barrier."""
        self.check()
        material.check()
        if not any(item is material for item in self._source_materials):
            self._source_materials.append(material)

    def stage_retry(self, session, key):
        from ..registry.hashing import canonical_path_key
        values, thaw = _values()
        with self._owner_guard(), _SDK_EFFECT_LOCK:
            self.check()
            if (session._sdk is not self.working or session._context is not self.context
                    or canonical_path_key(getattr(session, 'vi_path', None) or session._vi_path) not in self.members
                    or session._key != key or session._result is None):
                raise ValueError('component_retry_binding_changed')
            session._check_current()
            material = getattr(session, '_source_material', None)
            if material is not None:
                self.retain_source_material(material)
            request_binding = getattr(session, '_request_binding', None)
            if request_binding is not None:
                self.retain_source_material(request_binding)
            declaration_binding = getattr(session, '_declaration_binding', None)
            if declaration_binding is not None:
                self.retain_source_material(declaration_binding)
            if session._committed:
                return False
            candidate = thaw(session._result)['sdk_candidate']
            from ..application.target_materials import CDeclarationMaterial
            if type(candidate) is CDeclarationMaterial and getattr(session, '_view', None) is not None:
                candidate = candidate.base
            if self.owner is not None and type(candidate) is SDKLibrary:
                candidate.bind_publication_candidate(self.owner)
            if type(candidate) is not SDKLibrary or candidate.publication_owner() is not self.owner:
                raise ValueError('component_retry_native_candidate_required')
            payload = values._capture(candidate)
            from .library import _prepare_converted_writes, _CONVERTED_WRITES
            changes = {k for k in _keys(candidate) | _keys(self.working)
                       if values._capture(_triplet(candidate, k)) != values._capture(_triplet(self.working, k))}
            writes = _prepare_converted_writes(self.working, changes)
            tokens = tuple((k, writes[1].get(k)) for k in sorted(_keys(candidate)))
            session._check_current()
            self.check()
            vars(self.working).update(vars(candidate))
            _CONVERTED_WRITES[id(self.working)] = writes
            session._post_failure, session._tokens = payload, tokens
            session._committed = True
            return True

    def prepare(self, registry, records):
        """Bind converted entries to final reviewed files, not retry text."""
        from .library import _prepare_converted_writes
        from ..registry.sdk_bridge import sdk_from_registry, _PROJECTIONS, _forget_projection
        from ..registry.hashing import canonical_path_key
        import weakref
        values, thaw = _values()
        with self._owner_guard(), _SDK_EFFECT_LOCK:
            self.check()
            if {record.path_key for record in records} != self.members:
                raise ValueError('component_sdk_members_mismatch')
            original = thaw(self.expected)
            candidate = thaw(values._capture(self.working))
            converted = set(original.converted_functions) | set(original.converted_python)
            converted |= set(candidate.converted_functions) | set(candidate.converted_python)
            changed = {key for key in converted
                       if values._capture(_triplet(original, key)) != values._capture(_triplet(candidate, key))}
            if not {canonical_path_key(key) for key in changed}.issubset(self.members):
                raise ValueError('component_external_converted_effect')
            reviewed = {str(Path(record.vi_path).resolve()).lower() for record in records
                        if record.target == 'python'}
            if changed - reviewed:
                raise ValueError('component_reviewed_converted_effect_required')
            # A normal producer need not mutate SDK tables. Every newly accepted
            # Python record still becomes a bound implementation for dependents.
            changed |= reviewed
            if changed:
                projection = sdk_from_registry(registry)
                for key in changed:
                    if key not in projection.converted_python:
                        raise ValueError('component_reviewed_converted_effect_required')
                    for name in ('converted_functions', 'converted_python', 'subvi_signatures'):
                        getattr(candidate, name)[key] = getattr(projection, name)[key]
            # Unchanged contributions keep their existing ownership identities;
            # the registry bridge must still be able to retire its own values.
            material = values._capture(candidate)
            for key in _keys(original) - changed:
                for name in ('converted_functions', 'converted_python', 'subvi_signatures'):
                    table, live = getattr(candidate, name), getattr(self.base, name)
                    if key in table and key in live and values._capture(table[key]) == values._capture(live[key]):
                        table[key] = live[key]
            if values._capture(candidate) != material:
                raise ValueError('component_effect_alias_contract_required')
            prepared = dict(vars(candidate))
            writes = _prepare_converted_writes(self.base, changed)
            prior_projection = _PROJECTIONS.get(id(self.base))
            if prior_projection is not None and prior_projection[0]() is self.base:
                reference, owned = prior_projection[0], dict(prior_projection[1])
            else:
                identity = id(self.base)
                reference = weakref.ref(self.base, lambda ref: _forget_projection(ref, identity))
                owned = {}
            for key in changed:
                owned[key] = (str(registry._path).lower(), writes[1][key], {
                    name: prepared[name][key]
                    for name in ('converted_functions', 'converted_python', 'subvi_signatures')})
            self.check()
            self._working_hash = values._capture(self.working)
            self._prepared = prepared, writes, (reference, owned)

    @contextmanager
    def _owner_guard(self):
        if self.owner is None:
            yield
        else:
            # Publication cancellation takes service/authority locks before the
            # ledger. Keep that order even at the final SDK/registry barrier.
            with self._publication_binding.guard():
                yield

    @contextmanager
    def guard(self):
        with self._owner_guard(), _SDK_EFFECT_LOCK:
            self.check_prepared()
            yield

    def check_prepared(self):
        values, _ = _values()
        self.check()
        if self._prepared is None or values._capture(self.working) != self._working_hash:
            raise ValueError('component_prepared_effects_changed')

    def finish(self):
        """Only builtin reference switches, after the guarded registry replace."""
        from .library import _CONVERTED_WRITES
        from ..registry.sdk_bridge import _PROJECTIONS
        prepared, writes, projection = self._prepared
        vars(self.base).update(prepared)
        _CONVERTED_WRITES[id(self.base)] = writes
        _PROJECTIONS[id(self.base)] = projection
        self.committed = True

    def observe_commit(self, callback):
        self._receipts.append(callback)

    def commit_local(self, validate, *, python_implementation=True):
        """Commit a reviewed Single candidate, without registry qualification."""
        from .library import _prepare_converted_writes, _CONVERTED_WRITES
        from ..registry.hashing import canonical_path_key
        values, thaw = _values()
        with self._owner_guard(), _SDK_EFFECT_LOCK:
            self.check()
            working_material = values._capture(self.working)
            candidate = thaw(working_material)
            original = thaw(self.expected)
            if not python_implementation:
                for name in ('converted_functions', 'converted_python'):
                    if values._capture(getattr(candidate, name)) != values._capture(getattr(original, name)):
                        raise ValueError('c_candidate_python_implementation_changed')
                    setattr(candidate, name, getattr(original, name))
                # C declarations live in CDeclarationView. A signature-only C
                # update must not steal an existing Python triplet's ownership.
                for key in set(original.converted_functions) | set(original.converted_python):
                    if key in original.subvi_signatures:
                        candidate.subvi_signatures[key] = original.subvi_signatures[key]
                    else:
                        candidate.subvi_signatures.pop(key, None)
            changed = {key for key in _keys(original) | _keys(candidate)
                       if values._capture(_triplet(original, key)) != values._capture(_triplet(candidate, key))}
            converted = set(original.converted_functions) | set(original.converted_python)
            converted |= set(candidate.converted_functions) | set(candidate.converted_python)
            if not {canonical_path_key(key) for key in changed & converted}.issubset(self.members):
                raise ValueError('component_external_converted_effect')
            material = values._capture(candidate)
            for key in _keys(original) - changed:
                for name in ('converted_functions', 'converted_python', 'subvi_signatures'):
                    table, live = getattr(candidate, name), getattr(self.base, name)
                    if key in table and key in live:
                        table[key] = live[key]
            if values._capture(candidate) != material:
                raise ValueError('component_effect_alias_contract_required')
            prepared = dict(vars(candidate))
            writes = _prepare_converted_writes(self.base, changed)
            validate()
            with self.context.ledger._lock:
                self.check()
                if values._capture(self.working) != working_material:
                    raise ValueError('component_prepared_effects_changed')
                vars(self.base).update(prepared)
                _CONVERTED_WRITES[id(self.base)] = writes
                self.committed = True

    def close(self):
        self.active = False
        callbacks, self._receipts = self._receipts, []
        try:
            for callback in callbacks:
                callback(self.committed)
        finally:
            self._prepared = None
            self._source_materials.clear()
