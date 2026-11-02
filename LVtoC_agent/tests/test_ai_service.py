"""Offline request-policy and shared-client isolation regressions."""

import asyncio
import json
import urllib.error
from concurrent.futures import CancelledError
from dataclasses import FrozenInstanceError, asdict
from io import BytesIO

import pytest

from lv_trans.ai.client import AiClient, AiConfig
from lv_trans.ai.service import resolve_ai_client, resolve_ai_runtime


@pytest.fixture(autouse=True)
def forbid_network_and_default_settings(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected network or settings access")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(AiConfig, "load", forbidden)


@pytest.mark.parametrize("requested", [False, None, True])
@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("credentials", [False, True])
def test_runtime_policy_matrix(requested, configured, credentials):
    config = AiConfig(enabled=configured, api_key="test-token" if credentials else "")
    shared = AiClient(config)
    before = asdict(config)

    runtime = resolve_ai_runtime(shared, use_ai=requested)

    expected = credentials and (configured if requested is None else requested)
    assert runtime.requested is requested
    assert runtime.available is credentials
    assert runtime.effective is expected
    assert runtime.client.enabled is expected
    assert runtime.client.config.enabled is expected
    assert runtime.client is not shared
    assert runtime.client.config is not config
    assert asdict(config) == before
    assert shared.call_count == 0
    with pytest.raises(FrozenInstanceError):
        runtime.effective = not expected
    if not expected:
        with pytest.raises(RuntimeError, match="not enabled"):
            runtime.client.chat("system", "user")
        assert runtime.client.call_count == 0


def test_disabled_request_does_not_poison_later_requests():
    shared = AiClient(AiConfig(enabled=True, api_key="test-token"))
    disabled = resolve_ai_runtime(shared, use_ai=False)
    default = resolve_ai_runtime(shared)
    enabled = resolve_ai_runtime(shared, use_ai=True)

    assert not disabled.effective
    assert default.effective
    assert enabled.effective
    assert shared.enabled
    disabled.client.config.api_key = ""
    disabled.client.call_count += 1
    assert shared.config.api_key == "test-token"
    assert default.client.config.api_key == "test-token"
    assert enabled.client.config.api_key == "test-token"
    assert shared.call_count == default.client.call_count == enabled.client.call_count == 0


def test_injected_subclass_behavior_is_preserved():
    class FakeClient(AiClient):
        def chat(self, system, user, *, max_tokens=None):
            self.call_count += 1
            return "fake response"

    shared = FakeClient(AiConfig(enabled=False, api_key="test-token"))
    runtime = resolve_ai_runtime(shared, use_ai=True)
    assert isinstance(runtime.client, FakeClient)
    assert runtime.client.chat("system", "user") == "fake response"
    assert runtime.client.call_count == 1
    assert shared.call_count == 0
    assert shared.config.enabled is False


def test_legacy_subclass_without_super_initialization_keeps_injection():
    class LegacyClient(AiClient):
        def __init__(self):
            self.config = AiConfig(enabled=True, api_key='test-token')
            self.call_count = self.success_count = self.fail_count = 0
        def chat(self, system, user, *, max_tokens=None):
            self.call_count += 1
            return 'legacy override'
    shared = LegacyClient()
    assert shared.enabled
    runtime = resolve_ai_runtime(shared)
    assert type(runtime.client) is LegacyClient and runtime.client.enabled
    assert runtime.client.chat('system', 'user') == 'legacy override'
    assert runtime.client.call_count == 1 and shared.call_count == 0


@pytest.mark.parametrize("requested", [False, None, True])
def test_default_config_is_loaded_once_and_not_modified(monkeypatch, requested):
    config = AiConfig(enabled=True, api_key="test-token")
    loads = []

    def load():
        loads.append(True)
        return config

    monkeypatch.setattr(AiConfig, "load", load)
    runtime = resolve_ai_runtime(use_ai=requested)
    assert loads == [True]
    assert runtime.client.config is not config
    assert config.enabled is True
    assert runtime.effective is (requested is not False)


def test_compatibility_wrapper_returns_request_local_disabled_client():
    shared = AiClient(AiConfig(enabled=True, api_key="test-token"))
    resolved = resolve_ai_client(shared, use_ai=False)
    assert isinstance(resolved, AiClient)
    assert resolved is not shared
    assert not resolved.enabled
    assert shared.enabled
    with pytest.raises(RuntimeError, match="not enabled"):
        resolved.chat_json("system", "user")


def test_captured_conversion_profile_survives_view_mutation_and_second_resolution(monkeypatch):
    from lv_trans.batch.freshness import ai_policy_identity
    config = AiConfig(enabled=True, api_key='test-token', model={'legacy': ['original']})
    first = resolve_ai_runtime(AiClient(config))
    original_identity = ai_policy_identity(first)
    config.model['legacy'].append('source mutation')
    first.client.config.model['legacy'].append('view mutation')
    first.client.config.base_url = 'https://changed.invalid'
    first.client.config.api_key = ''
    first.client.config.enabled = False
    second = resolve_ai_runtime(first.client)
    assert first.client.enabled and second.effective and second.available
    assert second.client.config.model == {'legacy': ['original']}
    assert second.client.gateway is not first.client.gateway
    assert ai_policy_identity(first) == original_identity == ai_policy_identity(second)
    detached_model = second.client.execution_config.model
    detached_model['legacy'].append('consumer mutation')
    assert ai_policy_identity(second) == original_identity
    assert resolve_ai_runtime(first.client, use_ai=False).effective is False
    requests = []
    def opened(request, **kwargs):
        requests.append(request)
        return CountingResponse({'choices': [{'message': {'content': 'reply'}}]})
    monkeypatch.setattr('urllib.request.urlopen', opened)
    assert second.client.chat('system', 'user') == 'reply'
    assert json.loads(requests[0].data)['model'] == {'legacy': ['original']}
    assert 'changed.invalid' not in requests[0].full_url
    assert second.client.call_count == 1 and first.client.call_count == 0


def test_conversion_consumers_share_real_gateway_without_second_loader(monkeypatch):
    import hashlib
    from lv_trans.agents.code_optimizer import CodeOptimizerAgent
    from lv_trans.agents.code_reviewer import CodeReviewAgent
    from lv_trans.agents.contracts import AgentTaskContext, AgentStatus, CodeOptimizationRequest, CodeReviewRequest
    from lv_trans.ai.codegen_adapter import llm_generate_python
    from lv_trans.ai.result_validate import ai_validate_conversion
    from lv_trans.ai.semantic_adapter import make_ai_semantic_fn
    from lv_trans.compat.normalizer import InternalFormat
    from lv_trans.ir.nodes import IrModule
    from lv_trans.llm.gateway import CompatibilityProfile

    source = 'def example():\n    return 1\n'
    responses = iter([
        {'bindings': [{'id': 'x', 'semantic_name': 'input_value', 'confidence': 0.8}]},
        {'source': source, 'confidence': 0.8},
        {'patches': [], 'improvements': []},
        {'verdict': 'pass', 'findings': [], 'confidence': 0.8},
        {'passed': True, 'issues': [], 'confidence': 0.8},
    ])
    requests, profiles = [], []
    runtime = resolve_ai_runtime(AiClient(AiConfig(enabled=True, api_key='test-token')))
    client = runtime.client
    open_turn = client.gateway.open_turn
    def observed_turn(request, *args, **kwargs):
        profiles.append(request.profile)
        return open_turn(request, *args, **kwargs)
    monkeypatch.setattr(client.gateway, 'open_turn', observed_turn)
    def opened(request, **kwargs):
        requests.append(request)
        return CountingResponse(openai_body(json.dumps(next(responses))))
    monkeypatch.setattr('urllib.request.urlopen', opened)
    internal = InternalFormat('example.vi', 'example', 'x = 1', '')
    semantic = make_ai_semantic_fn(client)(internal)
    assert semantic.outcome == 'contributed' and semantic[0].semantic_name == 'input_value'
    generated = llm_generate_python(IrModule('example.vi', 'example', 'function'), [], client)
    assert generated is not None and generated[0] == source.strip()
    context = AgentTaskContext('run', 'task')
    digest = hashlib.sha256(source.encode('utf-8')).hexdigest()
    optimized = CodeOptimizerAgent(client).optimize(CodeOptimizationRequest(
        context, 'example', 'python', source, digest))
    assert optimized.status == AgentStatus.SKIPPED
    reviewed = CodeReviewAgent(client).review(CodeReviewRequest(context, 'example', 'python', source))
    assert reviewed.source == 'rules+ai'
    validated = ai_validate_conversion(vi_name='example', source=source,
        rule_checks=[{'item': 'syntax', 'ok': True}], ai_client=client)
    assert validated['source'] == 'ai' and validated['passed']
    assert profiles == [CompatibilityProfile.CONVERSION_CHAT_V1] * 5
    assert len(requests) == 5 and (client.call_count, client.success_count, client.fail_count) == (5, 5, 0)


def test_falsey_injected_semantic_client_does_not_reload_defaults():
    from lv_trans.ai.semantic_adapter import make_ai_semantic_fn
    from lv_trans.compat.normalizer import InternalFormat
    class FalseyClient(AiClient):
        def __bool__(self):
            return False
        def chat(self, system, user, *, max_tokens=None):
            self.call_count += 1
            return '{"bindings": []}'
    client = FalseyClient(AiConfig(enabled=True, api_key='test-token'))
    assert make_ai_semantic_fn(client)(InternalFormat('example.vi', 'example', '', '')).outcome == 'empty'
    assert client.call_count == 1


class CountingResponse:
    """Deterministic failures at each context-managed attempt boundary."""

    def __init__(self, body=None, *, errors=None):
        self.stream = BytesIO(json.dumps(body).encode('utf-8'))
        self.errors = errors or {}
        self.enters = 0
        self.exits = 0

    def __enter__(self):
        self.enters += 1
        if 'enter' in self.errors:
            raise self.errors['enter']
        return self

    def read(self, size=-1):
        if 'read' in self.errors:
            raise self.errors['read']
        return self.stream.read(size)

    def __exit__(self, *args):
        self.exits += 1
        self.stream.close()
        if 'exit' in self.errors:
            raise self.errors['exit']


def count_client(monkeypatch, response, *, protocol='openai', open_error=None):
    opened = []
    def urlopen(*args, **kwargs):
        opened.append(True)
        if open_error is not None:
            raise open_error
        return response
    monkeypatch.setattr('urllib.request.urlopen', urlopen)
    client = AiClient(AiConfig(enabled=True, api_key='test-token', api_protocol=protocol, max_retries=99))
    return client, opened


def openai_body(content='reply'):
    return {'choices': [{'message': {'content': content}}]}


@pytest.mark.parametrize('stage', ['open', 'enter', 'read', 'exit'])
@pytest.mark.parametrize('error_type', [ValueError, TypeError, RuntimeError, OSError,
                                       InterruptedError, CancelledError])
def test_attempt_ordinary_exception_counts_once_and_preserves_identity(monkeypatch, stage, error_type):
    error = error_type('synthetic error')
    cause = LookupError('existing cause')
    error.__cause__ = cause
    response = CountingResponse(openai_body(), errors={stage: error})
    client, opened = count_client(monkeypatch, response, open_error=error if stage == 'open' else None)
    with pytest.raises(error_type) as caught:
        client.chat('system', 'user')
    assert caught.value is error and caught.value.__cause__ is cause
    assert (client.call_count, client.success_count, client.fail_count) == (1, 0, 1)
    assert opened == [True]
    assert response.enters == int(stage != 'open')
    assert response.exits == int(stage in {'read', 'exit'})
    assert response.stream.closed == (stage in {'read', 'exit'})
    response.stream.close()  # Unentered fake response remains owned by the fixture.


@pytest.mark.parametrize('stage', ['open', 'enter', 'read', 'exit'])
@pytest.mark.parametrize('kind', ['url', 'http', 'key', 'json', 'timeout'])
def test_attempt_existing_wrappers_keep_message_cause_and_single_failure(monkeypatch, stage, kind):
    errors = {
        'url': lambda: urllib.error.URLError('synthetic URL failure'),
        'http': lambda: urllib.error.HTTPError('https://example.test', 400, 'synthetic HTTP failure', {}, BytesIO()),
        'key': lambda: KeyError('choices'),
        'json': lambda: json.JSONDecodeError('synthetic JSON failure', '{}', 1),
        'timeout': lambda: TimeoutError('synthetic timeout'),
    }
    error = errors[kind]()
    response = CountingResponse(openai_body(), errors={stage: error})
    client, opened = count_client(monkeypatch, response, open_error=error if stage == 'open' else None)
    with pytest.raises(RuntimeError) as caught:
        client.chat('system', 'user')
    assert type(caught.value) is RuntimeError
    assert str(caught.value) == 'AI call failed: {}'.format(error)
    assert caught.value.__cause__ is error
    assert (client.call_count, client.success_count, client.fail_count) == (1, 0, 1)
    assert opened == [True]
    assert response.exits == int(stage in {'read', 'exit'})
    response.stream.close()
    if isinstance(error, urllib.error.HTTPError):
        error.close()


@pytest.mark.parametrize('error_type', [KeyboardInterrupt, SystemExit, GeneratorExit, asyncio.CancelledError])
@pytest.mark.parametrize('stage', ['open', 'read', 'exit'])
def test_attempt_base_exception_termination_is_not_reclassified(monkeypatch, error_type, stage):
    error = error_type('synthetic termination')
    response = CountingResponse(openai_body(), errors={stage: error})
    client, opened = count_client(monkeypatch, response, open_error=error if stage == 'open' else None)
    with pytest.raises(error_type) as caught:
        client.chat('system', 'user')
    assert caught.value is error
    assert (client.call_count, client.success_count, client.fail_count) == (1, 0, 0)
    assert opened == [True] and response.exits == int(stage != 'open')
    response.stream.close()


@pytest.mark.parametrize('preflight', ['disabled', 'serialization', 'request', 'protocol'])
def test_preflight_failure_does_not_start_attempt(monkeypatch, preflight):
    client, opened = count_client(monkeypatch, CountingResponse(openai_body()))
    if preflight == 'disabled':
        client.config.enabled = False
        expected = RuntimeError
    elif preflight == 'serialization':
        client.config.model = object()
        expected = TypeError
    elif preflight == 'protocol':
        client.config.api_protocol = None
        expected = AttributeError
    else:
        def fail_request(*args, **kwargs):
            raise ValueError('synthetic request construction failure')
        monkeypatch.setattr('urllib.request.Request', fail_request)
        expected = ValueError
    with pytest.raises(expected):
        client.chat('system', 'user')
    assert opened == []
    assert (client.call_count, client.success_count, client.fail_count) == (0, 0, 0)


@pytest.mark.parametrize('content', ['', 'text', None, [], ['part'], {}, {'text': 'part'}, 0, False])
def test_openai_previously_accepted_content_is_still_success(monkeypatch, content):
    response = CountingResponse(openai_body(content))
    client, opened = count_client(monkeypatch, response)
    result = client.chat('system', 'user')
    assert result == content and type(result) is type(content)
    assert (client.call_count, client.success_count, client.fail_count) == (1, 1, 0)
    assert opened == [True] and response.exits == 1


@pytest.mark.parametrize('body,expected', [
    (None, ''), ([], ''), (7, ''), ({}, ''), ({'content': []}, ''),
    ({'content': [{'type': 'tool_use', 'input': {'value': 1}}]}, ''),
    ({'content': [None, 'noise', {'type': 'thinking', 'thinking': 'reason'}]}, ''),
    ({'content': [{'type': 'text'}]}, ''),
    ({'content': [{'type': 'text', 'text': None}]}, 'None'),
    ({'content': [{'type': 'text', 'text': 3}]}, '3'),
    ({'content': [{'type': 'text', 'text': {'x': 1}}]}, "{'x': 1}"),
    ({'content': [{'type': 'text', 'text': 'one'}, {'type': 'text', 'text': 'two'}]}, 'onetwo'),
])
def test_anthropic_previously_accepted_shapes_are_still_success(monkeypatch, body, expected):
    response = CountingResponse(body)
    client, opened = count_client(monkeypatch, response, protocol='anthropic')
    assert client.chat('system', 'user') == expected
    assert (client.call_count, client.success_count, client.fail_count) == (1, 1, 0)
    assert opened == [True] and response.exits == 1


@pytest.mark.parametrize('protocol,body,error_type,wrapped', [
    ('openai', {}, KeyError, True), ('openai', {'choices': []}, IndexError, False),
    ('openai', [], TypeError, False), ('openai', {'choices': [None]}, TypeError, False),
    ('openai', {'choices': [{'message': None}]}, TypeError, False),
    ('openai', {'choices': [{'message': {}}]}, KeyError, True),
    ('anthropic', {'content': None}, TypeError, False),
    ('anthropic', {'content': 2}, TypeError, False),
])
def test_existing_rejected_response_shapes_count_failure_without_new_error_mapping(
        monkeypatch, protocol, body, error_type, wrapped):
    response = CountingResponse(body)
    client, opened = count_client(monkeypatch, response, protocol=protocol)
    with pytest.raises(RuntimeError if wrapped else error_type) as caught:
        client.chat('system', 'user')
    if wrapped:
        assert isinstance(caught.value.__cause__, error_type)
    assert (client.call_count, client.success_count, client.fail_count) == (1, 0, 1)
    assert opened == [True] and response.exits == 1


@pytest.mark.parametrize('content', ['', 'not JSON', '[]', 'null', '```json\n{}\n```'])
def test_chat_json_content_fallback_does_not_count_transport_failure(monkeypatch, content):
    response = CountingResponse(openai_body(content))
    client, opened = count_client(monkeypatch, response)
    assert client.chat_json('system', 'user') == {}
    assert (client.call_count, client.success_count, client.fail_count) == (1, 1, 0)
    assert opened == [True] and response.exits == 1


@pytest.mark.parametrize('content', [None, [], {}, 2])
def test_chat_json_postprocessing_exception_does_not_recount_successful_attempt(monkeypatch, content):
    response = CountingResponse(openai_body(content))
    client, opened = count_client(monkeypatch, response)
    with pytest.raises(AttributeError):
        client.chat_json('system', 'user')
    assert (client.call_count, client.success_count, client.fail_count) == (1, 1, 0)
    assert opened == [True] and response.exits == 1


def test_exit_replacing_read_error_counts_only_final_attempt_failure(monkeypatch):
    read_error, exit_error = ValueError('read failure'), RuntimeError('exit failure')
    response = CountingResponse(openai_body(), errors={'read': read_error, 'exit': exit_error})
    client, opened = count_client(monkeypatch, response)
    with pytest.raises(RuntimeError) as caught:
        client.chat('system', 'user')
    assert caught.value is exit_error and caught.value.__context__ is read_error
    assert (client.call_count, client.success_count, client.fail_count) == (1, 0, 1)
    assert opened == [True] and response.exits == 1 and response.stream.closed


def test_sequential_outcomes_and_copied_counter_baseline(monkeypatch):
    responses = iter([CountingResponse(openai_body()), CountingResponse({}),
                      CountingResponse({'choices': []}), CountingResponse(openai_body())])
    opened = []
    def urlopen(*args, **kwargs):
        opened.append(True)
        return next(responses)
    monkeypatch.setattr('urllib.request.urlopen', urlopen)
    client = AiClient(AiConfig(enabled=True, api_key='test-token'))
    assert client.chat('system', 'user') == 'reply'
    for error in (RuntimeError, IndexError):
        with pytest.raises(error):
            client.chat('system', 'user')
    assert (client.call_count, client.success_count, client.fail_count) == (3, 1, 2)
    # A historical gap is not rewritten; the request-local copy retains its baseline.
    client.call_count += 4
    local = resolve_ai_runtime(client).client
    assert (local.call_count, local.success_count, local.fail_count) == (7, 1, 2)
    assert local.chat('system', 'user') == 'reply'
    assert (local.call_count, local.success_count, local.fail_count) == (8, 2, 2)
    assert (client.call_count, client.success_count, client.fail_count) == (7, 1, 2)
    assert len(opened) == 4


def test_conversion_copies_and_child_producers_share_model_and_http_accounts(monkeypatch):
    from lv_trans.composition.conversion import compose_conversion
    application = compose_conversion(ai_client=AiClient(AiConfig(enabled=True, api_key='test-token')))
    opened = []
    def opener(*args, **kwargs):
        opened.append(True)
        return CountingResponse(openai_body())
    monkeypatch.setattr('urllib.request.urlopen', opener)
    application.model_runtime.client.chat('system', 'one')
    copied = resolve_ai_runtime(application.model_runtime.client).client
    assert copied.gateway.execution_context is application.context
    copied.chat('system', 'two')
    child = application.child()
    assert child.context.ledger is application.context.ledger
    assert child.model_runtime is application.model_runtime
    assert len(opened) == 2
    counts = application.context.ledger.observation()
    assert counts['model_call'] == counts['http_attempt'] == 2
    assert counts['resource'] == 0
    assert application.context.owner_resources.observation().active == 0
    measurements = application.context.ledger.measurements()
    assert measurements['request_bytes'] > 0 and measurements['response_bytes'] > 0
    assert measurements['output_chars'] == len('reply') * 2
    assert measurements['total_tokens'] is None  # Missing usage is not a measured zero.


def test_cancelled_conversion_task_cannot_start_another_http_attempt(monkeypatch):
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.llm.protocol import _RequestCanceled
    application = compose_conversion(ai_client=AiClient(AiConfig(enabled=True, api_key='test-token')))
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: pytest.fail('late HTTP'))
    application.context.cancel()
    with pytest.raises(_RequestCanceled): application.model_runtime.client.chat('system', 'user')
    counts = application.context.ledger.observation()
    assert counts['model_call'] == counts['http_attempt'] == counts['resource'] == 0


def test_direct_ai_calls_have_distinct_tasks_keep_mutable_config_and_owner_bank(monkeypatch):
    from lv_trans.application.context import TaskEndedError
    turns, requests = [], []
    client = AiClient(AiConfig(enabled=True, api_key='synthetic', model='first'))
    class Response:
        headers = {'Content-Type': 'application/json'}
        def __init__(self): self.body = b'{"choices":[{"message":{"content":"ok"}}]}'; self.offset = 0
        def read(self, size=-1):
            end = len(self.body) if size < 0 else self.offset + size
            data = self.body[self.offset:end]; self.offset += len(data); return data
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def close(self): pass
    monkeypatch.setattr('urllib.request.urlopen', lambda request, timeout: requests.append(json.loads(request.data)) or Response())
    opened = client.gateway.open_turn
    def capture(*args, **kwargs):
        turn = opened(*args, **kwargs); turns.append(turn); return turn
    monkeypatch.setattr(client.gateway, 'open_turn', capture)
    assert client.chat('s', 'u') == 'ok'
    client.config.model = 'second'
    assert client.chat('s', 'u') == 'ok'
    assert [r['model'] for r in requests] == ['first', 'second']
    assert turns[0].execution_context.ledger is not turns[1].execution_context.ledger
    for turn in turns:
        counts = turn.execution_context.ledger.observation()
        assert counts['model_call'] == counts['http_attempt'] == 1 and counts['resource'] == 0
        with pytest.raises(TaskEndedError): turn.execution_context.scope.begin('model_call')
    bank = client.gateway.owner_resources
    client.bind_runtime_profile()
    assert client.gateway.owner_resources is bank
    assert (client.call_count, client.success_count, client.fail_count) == (2, 2, 0)


def test_shared_actual_http_session_preserves_pending_bank_after_gateway_replacement(monkeypatch):
    import gc
    import threading
    import time
    import weakref
    from lv_trans.application.context import ExecutionContext, ResourceLedger, ResourcePendingError
    from lv_trans.llm.gateway import ModelGateway
    from lv_trans.llm.http_session import HttpSession
    from lv_trans.llm.protocol import _RequestCanceled
    session = HttpSession()
    first, second = ModelGateway(session), ModelGateway(session)
    bank = session.owner_resources
    assert first.owner_resources is second.owner_resources is bank
    with pytest.raises(ValueError): ModelGateway(session, owner_resources=ResourceLedger())
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    class Response:
        def close(self): closed.set()
    def opener(*args, **kwargs):
        entered.set(); assert release.wait(3); return Response()
    monkeypatch.setattr('urllib.request.urlopen', opener)
    from lv_trans.llm.transport import ProviderTransport
    from lv_trans.llm.model_settings import ModelSettings
    client = ProviderTransport(ModelSettings(api_key='synthetic', max_retries=0))
    client.gateway = first
    turns, errors = [], []
    original = first.open_turn
    def capture(*args, **kwargs):
        turn = original(*args, **kwargs); turns.append(turn); return turn
    first.open_turn = capture
    def call():
        try: list(client._stream_turn([{'role': 'user', 'content': 'synthetic'}], threading.Event()))
        except BaseException as exc: errors.append(exc)
    worker = threading.Thread(target=call); worker.start()
    try:
        assert entered.wait(2)
        turns[0].execution_context.cancel()
        worker.join(2)
        assert not worker.is_alive() and isinstance(errors[0], _RequestCanceled)
        assert bank.observation().pending == 1
        client.gateway = second
        ref = weakref.ref(first)
        del first, original, capture, client
        turns.clear(); errors.clear()
        gc.collect()
        # The actual opener may retain its execution until physical exit.
        assert session.owner_resources is bank
        assert bank.observation().pending == 1
        with pytest.raises(ResourcePendingError):
            bank.acquire(session, lambda: True, ExecutionContext(owner_resources=bank).scope)
        release.set(); assert closed.wait(2)
        end = time.monotonic() + 2
        while bank.observation().active and time.monotonic() < end: time.sleep(0.01)
        assert bank.observation().active == 0
        gc.collect()
        assert ref() is None
    finally:
        release.set(); worker.join(3)
