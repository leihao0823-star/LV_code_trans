"""Request-local converted triplet proposal; never publication qualification."""

import threading
import weakref


class ConvertedProposalRejected(ValueError):
    pass


def _versions():
    from ..registry import hashing
    return tuple(getattr(hashing, name) for name in (
        'REGISTRY_SCHEMA_VERSION', 'IR_VERSION', 'SEMANTIC_VERSION',
        'GENERATOR_VERSION', 'TYPE_SYSTEM_VERSION', 'COMPAT_VERSION'))


def _entry(sdk, key):
    return tuple((key in table, table.get(key)) for table in (
        sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures))


class ConvertedVIProposal:
    """Detached IR/source/signature, bound to one SDK entry and version set.

    The consumer supplies its live qualification/policy check on every commit.
    This is an in-memory single-owner transaction, not a durable receipt. Native
    writers share the SDK lock; concurrent direct public-dictionary edits remain
    unsupported. Legacy add_converted_vi retains its input-identity behavior.
    """

    def __init__(self, sdk, path, ir, code, *, validate, context=None):
        from pathlib import Path
        from .library import SDKLibrary, _SDK_EFFECT_LOCK, _converted_write
        from ..application import producer_materials as values, value_graph
        if (type(sdk) is not SDKLibrary or type(ir) is not dict or type(code) is not str
                or not callable(validate)):
            raise ConvertedProposalRejected('converted_proposal_native_material_required')
        self._key = str(Path(path).resolve()).lower()
        self._path = str(path)
        self._sdk = weakref.ref(sdk)
        self._thread = threading.get_ident()
        self._committed = False
        self._write_token = object()
        self._validate = validate
        self._context = context
        self._epoch = context.scope.epoch() if context is not None else None
        with _SDK_EFFECT_LOCK:
            if any(type(table) is not dict for table in (
                    sdk.converted_functions, sdk.converted_python, sdk.subvi_signatures)):
                raise ConvertedProposalRejected('converted_proposal_native_tables_required')
            self._owner = sdk.publication_owner()
            self._versions = _versions()
            self._token = _converted_write(sdk, self._key)
            self._expected = values._capture(_entry(sdk, self._key))
            kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
            detached = value_graph.thaw(values._capture(ir), kinds)
            signature = SDKLibrary._ir_to_signature(self._path, detached)
            existing = sdk.subvi_signatures.get(self._key)
            if not (signature.params or signature.returns or
                    signature.declaration_status == 'declared' or existing is None):
                signature = existing
            self._payload = values._capture((detached, code, signature))

    def commit(self):
        """Apply once; refusal/exception restores only this attempt's triplet.

        The preparation's validator must raise (or return False) if its original
        binding is no longer current. Its scope is checked before/after effects.
        Repeated success still checks qualification, versions and exact SDK state.
        """
        from .library import _SDK_EFFECT_LOCK, _converted_write, _restore_converted_write
        from ..application import producer_materials as values, value_graph
        from ..application.context import AdmissionRejected
        validate, context, epoch = self._validate, self._context, self._epoch
        sdk = self._sdk()
        if sdk is None or threading.get_ident() != self._thread:
            raise ConvertedProposalRejected('converted_proposal_owner_unavailable')

        def check():
            if self._versions != _versions() or sdk.publication_owner() is not self._owner:
                raise ConvertedProposalRejected('converted_proposal_binding_changed')
            if context is not None and not context.scope.accepts(epoch):
                raise AdmissionRejected('Converted proposal scope no longer current')
            if validate() is False:
                raise ConvertedProposalRejected('converted_proposal_consumer_rejected')
            if self._versions != _versions() or sdk.publication_owner() is not self._owner:
                raise ConvertedProposalRejected('converted_proposal_binding_changed')
            if context is not None and not context.scope.accepts(epoch):
                raise AdmissionRejected('Converted proposal scope no longer current')

        # Consumer checks may read source/artifact bytes. Never hold the task
        # ledger lock across those reads; the final scope check linearizes
        # acceptance and a cancellation observed before it rolls back our token.
        with _SDK_EFFECT_LOCK:
            check()
            if (_converted_write(sdk, self._key) is not self._token or
                    values._capture(_entry(sdk, self._key)) != self._expected):
                raise ConvertedProposalRejected('converted_proposal_precondition_changed')
            if self._committed:
                return False
            kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
            ir, code, signature = value_graph.thaw(self._payload, kinds)
            previous = _entry(sdk, self._key)
            token = self._token
            written = self._write_token
            try:
                sdk._add_converted_vi(self._path, ir, code, _write_token=written)
                expected = values._capture(((True, ir), (True, code), (True, signature)))
                check()
                if (_converted_write(sdk, self._key) is not written or
                        values._capture(_entry(sdk, self._key)) != expected):
                    raise ConvertedProposalRejected('converted_proposal_effect_changed')
            except BaseException:
                if _converted_write(sdk, self._key) is written:
                    for table, (present, value) in zip((sdk.converted_functions,
                            sdk.converted_python, sdk.subvi_signatures), previous):
                        if present:
                            table[self._key] = value
                        else:
                            table.pop(self._key, None)
                    _restore_converted_write(sdk, self._key, written, token)
                raise
            self._token, self._expected = written, expected
            self._committed = True
            return True
