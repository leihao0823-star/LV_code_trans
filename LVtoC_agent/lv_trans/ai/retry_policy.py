"""Execution-only AI reentry binding; credentials never enter stage materials."""
import hashlib
import re
from contextlib import contextmanager
from types import FunctionType, MethodType

from . import client, semantic_adapter, codegen_adapter
from ..agents import code_optimizer, code_reviewer
from ..llm import conversion_profile, gateway
from ..contracts.model import CredentialLease
from ..common.native_snapshot import matches_native_namespace


class AiReentryError(ValueError):
    pass


def _encode(value):
    from ..application import producer_materials as values
    pattern = type(re.compile(''))
    def convert(item):
        if type(item) is pattern:
            return ('native-pattern', item.pattern, item.flags)
        if type(item) is list:
            return [convert(part) for part in item]
        if type(item) is tuple:
            return tuple(convert(part) for part in item)
        if type(item) is dict:
            return {key: convert(part) for key, part in item.items()}
        return item
    return values._metadata(convert(value))


def _native():
    modules = (client, semantic_adapter, codegen_adapter, code_optimizer, conversion_profile, gateway)
    return (all(matches_native_namespace(module._AI_REENTRY_NATIVE, _encode) for module in modules)
            and matches_native_namespace(code_reviewer._RETRY_POLICY_NATIVE, _encode)
            and all(getattr(CredentialLease, name) is function and function.__code__ is code
                    for name, function, code in conversion_profile._AI_LEASE_METHODS)
            and all(getattr(kind, name).fget is function and function.__code__ is code
                    for module in (client, conversion_profile)
                    for kind, name, function, code in module._AI_REENTRY_PROPERTIES)
            and conversion_profile.HttpSession.read_bytes is conversion_profile._AI_READ_BYTES[0]
            and conversion_profile.HttpSession.read_bytes.__code__ is conversion_profile._AI_READ_BYTES[1])


def _method(owner, name):
    value = getattr(owner, name)
    if type(value) is not MethodType or value.__self__ is not owner:
        raise AiReentryError('unsupported_ai_transport_method')
    function = value.__func__
    return (name, owner, function, function.__code__, function.__defaults__,
            _encode(function.__defaults__), _encode(function.__kwdefaults__))


class AiReentryPolicy:
    """Keep the original runtime, lease, gateway and producer policy in memory.

    A new attempt still uses the original ledger and original HTTP capability.
    This does not make an AI response deterministic or confer publication proof.
    """
    def __init__(self, runtime, application, semantic_fn):
        from .service import AiRuntime
        if (type(runtime) is not AiRuntime or not runtime.effective
                or type(runtime.client) is not client.AiClient or not _native()):
            raise AiReentryError('unsupported_ai_reentry_runtime')
        self.runtime, self.application = runtime, application
        self.client = runtime.client
        self.profile = self.client._bound_profile
        self.gateway = self.client.gateway
        if (type(self.profile) is not conversion_profile.ConversionProfile
                or type(self.profile._lease) is not CredentialLease
                or self.profile._legacy_key is not None
                or type(self.gateway) is not gateway.ModelGateway):
            raise AiReentryError('bound_ai_profile_required')
        self.lease = self.profile._lease
        self.execution_profile = self.profile.with_enabled(runtime.effective)
        self.session = self.gateway.session
        self.owner_resources = self.gateway.owner_resources
        self.context = application.context
        self.epoch = self.context.scope.epoch()
        self.semantic_fn = semantic_fn
        self._methods = tuple(_method(self.session, name) for name in (
            'open_sync', '_attempt', 'response_context', 'request_cancel', 'observation', 'finish_errors',
            'activate', 'release', 'close_owned', '_prune_openers'))
        self._client_methods = tuple(_method(self.client, name) for name in ('chat', 'chat_json'))
        self._gateway_methods = tuple(_method(self.gateway, name) for name in ('open_turn', 'bind_execution_context'))
        for owner, methods in ((self.client, self._client_methods), (self.gateway, self._gateway_methods)):
            if any(row[2] is not getattr(type(owner), row[0]) for row in methods):
                raise AiReentryError('native_ai_client_and_gateway_required')
        self.policy = _encode(self._policy())
        self.check(runtime, application, semantic_fn)

    def _policy(self):
        return dict(schema='conversion-ai-reentry-v1', requested=self.runtime.requested,
            available=self.runtime.available, effective=self.runtime.effective,
            fields=dict(self.profile._fields), provider=self.profile._provider,
            service_identity=self.profile._identity,
            response_bytes=client._MAX_RESPONSE_BYTES, response_chunk=client._RESPONSE_READ_CHUNK_BYTES,
            retry='one-original-stage-attempt', prompt_and_output_policy='definition-bound-producers')

    @property
    def size(self):
        return len(self.policy)

    @property
    def digest(self):
        return hashlib.sha256(self.policy).hexdigest()

    def check(self, runtime, application, semantic_fn):
        if (runtime is not self.runtime or application is not self.application
                or application.model_runtime is not runtime or runtime.client is not self.client
                or application.context is not self.context or self.client._bound_profile is not self.profile
                or self.profile._lease is not self.lease or self.client.gateway is not self.gateway
                or self.execution_profile._lease is not self.lease
                or dict(self.execution_profile._fields) != dict(self.profile._fields)
                or self.gateway.session is not self.session or self.gateway.owner_resources is not self.owner_resources
                or self.session.owner_resources is not self.owner_resources
                or self.gateway.execution_context is not self.context or semantic_fn is not self.semantic_fn
                or not _native() or _encode(self._policy()) != self.policy):
            raise AiReentryError('ai_reentry_policy_changed')
        for owner, methods in ((self.client, self._client_methods), (self.session, self._methods),
                               (self.gateway, self._gateway_methods)):
            for before in methods:
                after = _method(owner, before[0])
                if (any(after[i] is not before[i] for i in (1, 2, 3, 4)) or after[5:] != before[5:]):
                    raise AiReentryError('ai_reentry_transport_changed')
        if not self.context.scope.accepts(self.epoch):
            raise AiReentryError('ai_reentry_scope_revoked')
        expected = semantic_adapter.make_ai_semantic_fn(self.client)
        if (type(semantic_fn) is not FunctionType or semantic_fn.__code__ is not expected.__code__
                or tuple(cell.cell_contents for cell in (semantic_fn.__closure__ or ())) != (self.client,)):
            raise AiReentryError('ai_semantic_binding_changed')
        # Reveal only for the existing lease's validity check; retain no key copy.
        self.profile.check_credential()
        if not self.profile.enabled:
            raise AiReentryError('ai_credential_unavailable')

    def semantic(self):
        return semantic_adapter.make_ai_semantic_fn(self.client)

    @contextmanager
    def activate(self):
        self.check(self.runtime, self.application, self.semantic_fn)
        previous = getattr(client._AI_REENTRY_LOCAL, 'policy', None)
        if previous is not None and previous is not self:
            raise AiReentryError('another_ai_reentry_is_active')
        client._AI_REENTRY_LOCAL.policy = self
        try:
            yield
        finally:
            client._AI_REENTRY_LOCAL.policy = previous
