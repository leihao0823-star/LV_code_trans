"""Request-owned resolver observations; never VI or publication qualification."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import threading

from ..common import polymorphic
from ..common.native_snapshot import matches_native_namespace
from ..batch import freshness
from ..batch.freshness import SourceIdentity
from .context import AdmissionRejected


class ResolutionMaterialError(ValueError):
    pass


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _versions():
    from ..registry import hashing
    return tuple(getattr(hashing, name) for name in (
        'REGISTRY_SCHEMA_VERSION', 'IR_VERSION', 'SEMANTIC_VERSION',
        'GENERATOR_VERSION', 'TYPE_SYSTEM_VERSION', 'COMPAT_VERSION'))


def _native():
    from ..parser import pseudocode_parser
    return (pseudocode_parser.resolve_selection is polymorphic.resolve_selection
            and os.walk is _WALK and _WALK.__code__ is _WALK_CODE
            and SourceIdentity.capture.__func__ is _CAPTURE and _CAPTURE.__code__ is _CAPTURE_CODE
            and freshness.SourceIdentity is SourceIdentity
            and all(getattr(owner, name) is function and function.__code__ is code
                    for owner, name, function, code in _SOURCE_FUNCTIONS)
            and matches_native_namespace(polymorphic._MATERIAL_NATIVE, _encode))


class ResolutionMaterial:
    def __init__(self, context, path, pseudo, max_bytes):
        self.context, self.epoch = context, context.scope.epoch()
        self.thread, self.versions = threading.get_ident(), _versions()
        self.path, self.pseudo = str(Path(path).resolve()), pseudo
        self.max_bytes = max_bytes
        self.rows = {}
        self.payload = None
        self.reason = ''
        self.size = len(_encode((self.path, pseudo, self.versions)))

    def _identity(self, path):
        return SourceIdentity.capture(Path(path)).to_dict()

    def _current(self):
        if threading.get_ident() != self.thread or not self.context.scope.accepts(self.epoch):
            raise AdmissionRejected('Polymorphic material scope ended')
        if not _native() or _versions() != self.versions:
            raise ResolutionMaterialError('polymorphic_resolver_changed')

    def _resolve(self, path, selection, native):
        self._current()
        key = json.dumps((str(Path(path).resolve()), selection))
        if key in self.rows:
            if self.payload is not None:
                self.check(complete=False)
            return self.rows[key]['result']
        if self.payload is not None:
            raise ResolutionMaterialError('polymorphic_resolution_not_captured')
        row = dict(wrapper=str(Path(path).absolute()), selection=selection,
                   result='', files={}, directories={}, wrapper_sha256='')
        try:
            before = self._identity(path)
        except (OSError, ValueError):
            self.reason = 'polymorphic_wrapper_unavailable'
            return native(path, selection)

        def trace(kind, location, value):
            if self.reason:
                return
            if kind == 'wrapper':
                row['wrapper_sha256'] = hashlib.sha256(value).hexdigest()
            else:
                # os.walk already owns these names. Check the retention allowance
                # before making an additional list/encoded copy of the listing.
                cost = len(str(location).encode('utf-8')) + 64
                for group in (value[0] or (), value[1], value[3]):
                    for name in group:
                        cost += len(name.encode('utf-8')) + 16
                        if cost > self.max_bytes - self.size:
                            self.reason = 'polymorphic_material_byte_limit'
                            return
                self.size += cost
                row['directories'][str(Path(location).absolute())] = [
                    list(value[0]) if value[0] is not None else None, list(value[1]), value[2],
                    list(value[3]), str(Path(location).resolve())]
        with polymorphic.resolution_scope(None, trace):
            result = native(path, selection)
        row['result'] = result
        try:
            after = self._identity(path)
            if before != after or row['wrapper_sha256'] != before['sha256']:
                self.reason = 'polymorphic_wrapper_changed'
            row['files'][row['wrapper']] = before
            if result:
                row['files'][str(Path(result).absolute())] = self._identity(result)
        except (OSError, ValueError):
            self.reason = 'polymorphic_instance_unavailable'
        if not self.reason:
            self.rows[key] = row
            if len(self._bytes()) > self.max_bytes:
                self.reason = 'polymorphic_material_byte_limit'
                self.rows.clear()
        return result

    def _bytes(self):
        return _encode(dict(path=self.path, pseudo=self.pseudo, versions=self.versions, rows=self.rows))

    def parse(self, parser):
        self._current()
        if self.payload is not None:
            if self.reason:
                return parser.parse(Path(self.path), self.pseudo)
            self.check(complete=False)
        with polymorphic.resolution_scope(self._resolve):
            result = parser.parse(Path(self.path), self.pseudo)
        if self.payload is None:
            self.payload = self._bytes()
            self.size = len(self.payload)
        if not self.reason:
            self.check(complete=False)
        return result

    def check(self, *, complete=True):
        self._current()
        if self.reason or self.payload is None or self._bytes() != self.payload:
            raise ResolutionMaterialError(self.reason or 'polymorphic_material_changed')
        if complete and (not self.rows or any(not row['result'] for row in self.rows.values())):
            raise ResolutionMaterialError('resolved_polymorphic_material_required')
        for row in self.rows.values():
            for path, identity in row['files'].items():
                if self._identity(path) != identity:
                    raise ResolutionMaterialError('polymorphic_source_changed')
            for path, names in row['directories'].items():
                if str(Path(path).resolve()) != names[4]:
                    raise ResolutionMaterialError('polymorphic_search_changed')
                walker = os.walk(path)
                try:
                    observed = next(walker, None)
                finally:
                    walker.close()
                if (observed is None or (names[0] is not None and observed[1] != names[0])
                        or [name for name in observed[2] if name in names[3]] != names[1]
                        or (names[2] is not None and len(observed[2]) != names[2])):
                    raise ResolutionMaterialError('polymorphic_search_changed')
        self._current()

    @contextmanager
    def replay(self):
        with replay_resolutions((self,)):
            yield


@contextmanager
def replay_resolutions(materials):
    materials = tuple(materials)
    bindings = {}
    for material in materials:
        material.check()
        for key, row in material.rows.items():
            if key in bindings and bindings[key].rows[key] != row:
                raise ResolutionMaterialError('polymorphic_resolution_conflict')
            bindings[key] = material

    def resolve(path, selection, native):
        key = json.dumps((str(Path(path).resolve()), selection))
        material = bindings.get(key)
        if material is None:
            raise ResolutionMaterialError('polymorphic_resolution_not_captured')
        return material._resolve(path, selection, native)

    # One dispatcher covers every captured source, rather than nesting handlers
    # which would hide all but the last source. Exceptions retain their identity.
    with polymorphic.resolution_scope(resolve):
        yield
    for material in materials:
        material.check()


_WALK, _WALK_CODE = os.walk, os.walk.__code__
_CAPTURE = SourceIdentity.capture.__func__
_CAPTURE_CODE = _CAPTURE.__code__
_SOURCE_FUNCTIONS = tuple((owner, name, getattr(owner, name), getattr(owner, name).__code__)
    for owner, name in ((SourceIdentity, 'to_dict'), (freshness, '_capture_file'),
                        (freshness, '_resolve_file_path'), (freshness, '_file_state'),
                        (freshness, 'canonical_path_key')))

from ..common.native_snapshot import capture_native_namespace as _capture_native
_MATERIAL_NATIVE = _capture_native(globals())
