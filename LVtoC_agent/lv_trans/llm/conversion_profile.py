"""Conversion's original wire, raw-value acceptance and no-retry policy."""
from __future__ import annotations

import copy
import json
import urllib.request
from types import MappingProxyType

from lv_trans.contracts.budgets import estimate_context_chars
from lv_trans.contracts.model import CredentialLease
from lv_trans.llm.gateway import CompatibilityProfile, ModelEvent
from lv_trans.llm.http_session import HttpSession


class _ResponseTooLargeError(RuntimeError):
    """A non-streaming response exceeded the wire-byte budget."""



class ConversionProfile:
    """Execution memory; preserve legacy field values without new validation."""
    __slots__ = ('_fields', '_lease', '_legacy_key', '_provider', '_identity', '_configuration_resolution')

    def __init__(self, config):
        self._fields = MappingProxyType({name: copy.deepcopy(getattr(config, name)) for name in (
            'enabled', 'base_url', 'model', 'timeout_seconds', 'api_protocol', 'provider_hint')})
        self._provider = 'conversion_chat_v1'
        self._identity = self._fields['base_url']
        key = config.api_key
        self._lease = (CredentialLease(key, domain='conversion', provider=self._provider,
                                      service_identity=self._identity)
                       if isinstance(key, str) and isinstance(self._identity, str)
                       and self._identity else None)
        self._legacy_key = key if self._lease is None else None

    def __repr__(self):
        return 'ConversionProfile(<execution-only>)'

    def __getattr__(self, name):
        if name == 'api_key':
            return (self._lease.reveal(domain='conversion', provider=self._provider,
                                       service_identity=self._identity)
                    if self._lease is not None else self._legacy_key)
        try:
            return copy.deepcopy(self._fields[name])
        except KeyError:
            raise AttributeError(name) from None

    @property
    def enabled(self):
        return self._fields['enabled'] and bool(self.api_key)

    def check_credential(self):
        if self._lease is not None:
            self._lease.reveal(domain='conversion', provider=self._provider,
                               service_identity=self._identity)

    def with_enabled(self, enabled):
        profile = object.__new__(type(self))
        profile._lease = self._lease
        profile._legacy_key = self._legacy_key
        profile._provider = self._provider
        profile._identity = self._identity
        fields = copy.deepcopy(dict(self._fields))
        fields['enabled'] = enabled
        profile._fields = MappingProxyType(fields)
        from ..configuration import ConfigurationResolution, FieldSource, POLICIES, _fingerprint
        resolution = getattr(self, '_configuration_resolution', None)
        if type(resolution) is ConfigurationResolution:
            sources = tuple(FieldSource(item.field, 'derived', 'request-policy') if item.field == 'enabled'
                            else item for item in resolution.sources)
            profile._configuration_resolution = ConfigurationResolution(
                'conversion-ai', POLICIES['conversion-ai'], sources, (), _fingerprint(fields),
                resolution.trace + tuple(item for item in sources if item.field == 'enabled'))
        return profile

    def apply_view(self, config):
        for name, value in self._fields.items():
            setattr(config, name, copy.deepcopy(value))
        config.api_key = self.api_key


class ConversionExecution:
    profile_kind = CompatibilityProfile.CONVERSION_CHAT_V1

    def __init__(self, profile, system, user, max_tokens, *, limit, chunk_size):
        self.profile = profile
        self.limit = limit
        self.chunk_size = chunk_size
        self.anthropic = profile.api_protocol.strip().lower() == 'anthropic'
        if self.anthropic:
            root = profile.base_url.strip().rstrip('/')
            url = root if root.endswith('/v1/messages') else (
                root + '/messages' if root.endswith('/v1') else root + '/v1/messages')
            payload = {'model': profile.model, 'system': system,
                       'messages': [{'role': 'user', 'content': user}],
                       'max_tokens': max_tokens or 4096, 'temperature': 0.1}
            headers = {'Content-Type': 'application/json',
                       'Authorization': 'Bearer ' + profile.api_key,
                       'anthropic-version': '2023-06-01'}
        else:
            url = profile.base_url.rstrip('/') + '/chat/completions'
            payload = {'model': profile.model, 'messages': [
                {'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                'temperature': 0.1}
            if max_tokens:
                payload['max_tokens'] = max_tokens
            headers = {'Content-Type': 'application/json',
                       'Authorization': 'Bearer ' + profile.api_key}
        self.context_chars = estimate_context_chars([
            {'role': 'system', 'content': system}, {'role': 'user', 'content': user}])
        self.request = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'),
                                              headers=headers, method='POST')

    def bind_turn(self, turn):
        if hasattr(self, 'turn'):
            raise RuntimeError('Model execution is already bound to a turn')
        self.turn = turn

    def run_turn(self):
        turn = self.turn
        if turn.execution_context is not None:
            with turn.execution_context.preparing_context():
                turn.execution_context.measure_context(self.context_chars)
        class Stop:
            def is_set(self):
                return turn.is_canceled()
        with turn.session.response_context(turn.session.open_sync(
                self.request, timeout=self.profile.timeout_seconds, token=turn.token,
                ledger=turn.ledger, before_open=self.profile.check_credential,
                stop_event=Stop()), turn.token) as response:
            body = json.loads(HttpSession.read_bytes(response, Stop(), limit=self.limit,
                chunk_size=self.chunk_size, overflow_error=_ResponseTooLargeError, ledger=turn.ledger).decode('utf-8'))
        if self.anthropic:
            blocks = body.get('content', []) if isinstance(body, dict) else []
            content = ''.join(str(block.get('text', '')) for block in blocks
                              if isinstance(block, dict) and block.get('type') == 'text')
        else:
            content = body['choices'][0]['message']['content']
        yield (ModelEvent('content', text=content) if isinstance(content, str)
               else ModelEvent('legacy_value', data=content))
        return content


from ..common.native_snapshot import capture_native_namespace as _capture_ai_reentry
_AI_REENTRY_NATIVE = _capture_ai_reentry(globals())

_AI_LEASE_METHODS = tuple((name, getattr(CredentialLease, name), getattr(CredentialLease, name).__code__)
                          for name in ("reveal", "close"))
_AI_REENTRY_PROPERTIES = ((ConversionProfile, 'enabled', ConversionProfile.enabled.fget,
                           ConversionProfile.enabled.fget.__code__),)
_AI_READ_BYTES = (HttpSession.read_bytes, HttpSession.read_bytes.__code__)
