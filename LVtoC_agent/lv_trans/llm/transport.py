"""Legacy transport facade over the shared model gateway."""
from __future__ import annotations

import copy
import time
import urllib.request
from dataclasses import dataclass, field
from types import MappingProxyType

from lv_trans.contracts.model import CredentialLease
from lv_trans.llm.defaults import DEFAULT_MODEL_FIELDS
from lv_trans.llm.gateway import CompatibilityProfile, ModelGateway, ModelRequest
from lv_trans.llm.gateway_profiles import ChatWireProfile
from lv_trans.llm.http_session import HttpSession
from lv_trans.llm.protocol import wire_adapter


_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_RESPONSE_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True, repr=False)
class CredentialBinding:
    lease: CredentialLease = field(repr=False)
    domain: str
    provider: str
    service_identity: str

    def __repr__(self):
        return 'CredentialBinding(<execution-only>)'

    def reveal(self):
        return self.lease.reveal(domain=self.domain, provider=self.provider,
                                 service_identity=self.service_identity)


class _ExecutionSettings:
    __slots__ = ('_fields', '_legacy_key', '_binding')

    def __init__(self, settings, binding, execution_profile):
        values = (execution_profile.to_dict() if execution_profile is not None else
                  {name: copy.deepcopy(getattr(settings, name)) for name in DEFAULT_MODEL_FIELDS})
        self._fields = MappingProxyType(values)
        self._binding = binding
        self._legacy_key = settings.api_key if binding is None else None

    def __repr__(self):
        return 'ExecutionSettings(<execution-only>)'

    def __getattr__(self, name):
        if name == 'api_key':
            return self._binding.reveal() if self._binding is not None else self._legacy_key
        try:
            return self._fields[name]
        except KeyError:
            raise AttributeError(name) from None


class ProviderTransport(ChatWireProfile):
    """Preserve legacy payload/parser hooks without owning HTTP handles."""

    def __init__(self, settings, *, context_preparer=None,
                 profile=CompatibilityProfile.CHAT_STREAM_V1,
                 credential_binding=None, execution_profile=None):
        self.settings = settings
        self.context_preparer = context_preparer
        self.scope = None
        self.last_usage = None
        self.wire = wire_adapter(settings.api_protocol.strip().lower())
        self.profile_kind = CompatibilityProfile(profile)
        if self.profile_kind not in (CompatibilityProfile.CHAT_STREAM_V1,
                                     CompatibilityProfile.SINGLE_CALL_V1):
            raise ValueError('Provider transport requires a chat compatibility profile')
        self.gateway = ModelGateway()
        self._binding = credential_binding
        self._execution_profile = execution_profile
        self._last_turn = None
        self._turn = None
        self._legacy_owner = None

    def cancel(self):
        # The old no-scope direct API closed handles without adding a stop event.
        if self.scope is not None:
            self.scope.cancel()
        self.gateway.session.request_cancel()

    def resource_observation(self):
        completed = (self._last_turn.resource_observation().request_completed
                     if self._last_turn is not None else True)
        return self.gateway.session.observation(request_completed=completed)

    def _credential_check(self):
        if self._binding is not None:
            self._binding.reveal()

    def _open_response(self, request, stop_event):
        return self.gateway.session.open_async(
            request, stop_event, timeout=self.settings.timeout_seconds,
            token=self._turn.token if self._turn is not None else None,
            ledger=self._turn.ledger if self._turn is not None else None,
            before_open=self._credential_check)

    def _request(self, payload, accept):
        request = super()._request(payload, accept)
        if self._turn is not None and self._binding is None:
            provider = self.settings.provider
            if not isinstance(provider, str) or not provider:
                provider = 'legacy-chat'
            self._binding = CredentialBinding(CredentialLease(
                self.settings.api_key, domain='chat', provider=provider,
                service_identity=request.full_url), 'chat', provider, request.full_url)
        return request

    def _read_response_bytes(self, response, stop_event):
        return HttpSession.read_bytes(response, stop_event,
            limit=_MAX_RESPONSE_BYTES, chunk_size=_RESPONSE_READ_CHUNK_BYTES,
            ledger=self._turn.ledger if self._turn is not None else None)

    def _capture_usage(self, chunk, adapter):
        super()._capture_usage(chunk, adapter)
        if self._legacy_owner is not None:
            self._legacy_owner.last_usage = self.last_usage

    def bind_turn(self, turn):
        if self._turn is not None:
            raise RuntimeError('Model execution is already bound to a turn')
        self._turn = turn
        self.scope = turn.scope

    def run_turn(self):
        return self._perform_turn(*self._call_args, **self._call_kwargs)

    def open_turn(self, messages, stop_event, *, ledger=None, **kwargs):
        execution = copy.copy(self)
        execution.settings = _ExecutionSettings(self.settings, self._binding, self._execution_profile)
        execution._legacy_owner = self
        execution._call_args = (copy.deepcopy(list(messages)), stop_event)
        execution._call_kwargs = {name: value if callable(value) else copy.deepcopy(value)
                                 for name, value in kwargs.items()}
        turn = self.gateway.open_turn(ModelRequest(self.profile_kind, execution), self.scope, ledger)
        self._last_turn = turn
        return turn

    def _stream_turn(self, messages, stop_event, **kwargs):
        self.last_usage = None
        turn = self.open_turn(messages, stop_event, **kwargs)
        iterator = turn.events()
        try:
            for event in iterator:
                if event.kind == 'content':
                    yield event.text
            return turn.result().assistant
        finally:
            iterator.close()
