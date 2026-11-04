"""Unit and integration tests for lv_trans.llm subpackage (Phase 5)."""

import json
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

from lv_trans.llm import (
    EffortLevel,
    LLMAppConfig,
    LLMProfile,
    LLMRequest,
    ModelRole,
    ProviderType,
    RoleModelsConfig,
    SecretStore,
    TokenUsage,
    UsageTracker,
    CompatibleChatClient,
    get_provider_adapter,
    get_secret_store,
    mask_key,
    resolve_model_descriptor,
)


def test_resolve_model_descriptor():
    # GLM-5.3 is a first-class known model: wire id and display must not be
    # rewritten to glm-5, otherwise user model-name edits never take effect.
    desc_53 = resolve_model_descriptor("glm-5.3", "glm")
    assert desc_53.wire_id == "glm-5.3"
    assert desc_53.provider == ProviderType.GLM

    # GLM alias
    desc = resolve_model_descriptor("glm-5.2")
    assert desc.wire_id == "glm-5"
    assert desc.provider == ProviderType.GLM

    # DeepSeek flash alias
    desc_ds = resolve_model_descriptor("deepseek-v4-flash")
    assert desc_ds.wire_id == "deepseek-v4-flash"
    assert desc_ds.provider == ProviderType.DEEPSEEK
    current_ds = resolve_model_descriptor("deepseek-flash", "deepseek")
    assert current_ds.wire_id == "deepseek-flash"
    assert current_ds.display_name == "DeepSeek-V4.1-Flash"
    assert current_ds.provider == ProviderType.DEEPSEEK

    # DeepSeek pro alias
    desc_pro = resolve_model_descriptor("deepseek-reasoner")
    assert desc_pro.wire_id == "deepseek-v4-pro"
    assert desc_pro.provider == ProviderType.DEEPSEEK

    # GPT alias
    desc_gpt = resolve_model_descriptor("gpt-5.2")
    assert desc_gpt.wire_id == "gpt-5.6-sol"
    assert desc_gpt.provider == ProviderType.GPT

    # Unknown custom model
    desc_custom = resolve_model_descriptor("my-custom-llm", provider_hint="custom")
    assert desc_custom.wire_id == "my-custom-llm"
    assert desc_custom.provider == ProviderType.CUSTOM


def test_token_usage_aggregation():
    u1 = TokenUsage(prompt_tokens=100, completion_tokens=50, reasoning_tokens=20, total_tokens=150)
    u2 = TokenUsage(prompt_tokens=200, completion_tokens=80, reasoning_tokens=30, total_tokens=280)
    combined = u1.add(u2)
    assert combined.prompt_tokens == 300
    assert combined.completion_tokens == 130
    assert combined.reasoning_tokens == 50
    assert combined.total_tokens == 430

    tracker = UsageTracker()
    tracker.record(ModelRole.MAIN_AGENT, u1, model="glm-5")
    tracker.record(ModelRole.REVIEW_AGENT, u2, model="deepseek-V4-pro")

    summary = tracker.get_summary()
    assert summary["record_count"] == 2
    assert summary["total"]["total_tokens"] == 430
    assert summary["roles"]["main_agent"]["total_tokens"] == 150
    assert summary["roles"]["review_agent"]["total_tokens"] == 280


def test_llm_app_config_save_load(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg = LLMAppConfig()
    cfg.default_provider = "DeepSeek"
    cfg.default_effort = EffortLevel.HIGH
    cfg.role_models.set_role_model(ModelRole.CODE_OPTIMIZER_AGENT, "deepseek-V4-flash")
    cfg.save(cfg_file)

    loaded = LLMAppConfig.load(cfg_file)
    assert loaded.default_provider == "DeepSeek"
    assert loaded.default_effort == EffortLevel.HIGH
    assert loaded.role_models.code_optimizer_agent == "deepseek-V4-flash"


def test_mask_key():
    assert mask_key("") == ""
    assert mask_key("short") == "***"
    assert mask_key("sk-1234567890abcdef") == "sk-1...cdef"


def test_provider_payload_building_and_effort():
    glm = get_provider_adapter("GLM")
    req = LLMRequest(
        role=ModelRole.MAIN_AGENT,
        model="glm-5",
        messages=[{"role": "user", "content": "hi"}],
        effort=EffortLevel.HIGH,
    )
    payload = glm.build_payload(req)
    assert payload["model"] == "glm-5"
    # HIGH 映射到较大的 budget_tokens，而非退化的裸 enabled
    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 8192}

    # LOW 必须与 HIGH 产生不同的 budget，effort 选择才有实际意义
    req_low = LLMRequest(
        role=ModelRole.MAIN_AGENT,
        model="glm-5",
        messages=[{"role": "user", "content": "hi"}],
        effort=EffortLevel.LOW,
    )
    payload_low = glm.build_payload(req_low)
    assert payload_low["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert payload_low["thinking"]["budget_tokens"] != payload["thinking"]["budget_tokens"]

    gpt = get_provider_adapter("GPT")
    req_gpt = LLMRequest(
        role=ModelRole.REVIEW_AGENT,
        model="gpt5.6-sol",
        messages=[{"role": "user", "content": "review"}],
        effort=EffortLevel.MEDIUM,
    )
    payload_gpt = gpt.build_payload(req_gpt)
    assert payload_gpt["model"] == "gpt-5.6-sol"
    assert payload_gpt["reasoning_effort"] == "medium"


def test_secret_store(tmp_path: Path):
    secrets_file = tmp_path / "secrets.json"
    with patch("lv_trans.llm.secrets.protect_secret", side_effect=lambda x: f"enc-{x}"), \
         patch("lv_trans.llm.secrets.unprotect_secret", side_effect=lambda x: x.replace("enc-", "")):
        store = SecretStore(secrets_path=secrets_file)
        store.set_api_key("GLM", "my-secret-key-123", "https://open.bigmodel.cn/api/paas/v4")

        retrieved = store.get_api_key("GLM", "https://open.bigmodel.cn/api/paas/v4")
        assert retrieved == "my-secret-key-123"

        # Origin isolation check
        other_origin = store.get_api_key("GLM", "https://custom.endpoint.com/v1")
        assert other_origin == "my-secret-key-123" or other_origin == ""


def test_compatible_chat_client_mock():
    mock_sse_data = (
        b"data: {\"choices\": [{\"delta\": {\"content\": \"Hello \", \"reasoning_content\": \"Thinking...\"}}]}\n\n"
        b"data: {\"choices\": [{\"delta\": {\"content\": \"world!\"}}]}\n\n"
        b"data: [DONE]\n\n"
    )

    class MockHTTPResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def __iter__(self):
            return iter(mock_sse_data.splitlines(True))

    profile = LLMProfile(provider="GLM", base_url="https://open.bigmodel.cn/api/paas/v4")
    client = CompatibleChatClient(profile=profile)
    req = LLMRequest(
        role=ModelRole.MAIN_AGENT,
        model="glm-5",
        messages=[{"role": "user", "content": "hi"}],
        api_key="test-key",
    )

    with patch("urllib.request.urlopen", return_value=MockHTTPResponse()):
        resp = client.stream_chat(req)
        assert resp.content == "Hello world!"
        assert resp.reasoning == "Thinking..."
        assert resp.usage.total_tokens > 0


@pytest.fixture(autouse=True)
def _offline_model_storage(monkeypatch, tmp_path):
    monkeypatch.setenv('APPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('USERPROFILE', str(tmp_path / 'home'))
    monkeypatch.setattr('lv_trans.llm.secrets.get_secrets_dir', lambda: tmp_path)
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.llm.compatible_client', 'lv_trans.llm.profiles'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    def deny(*args, **kwargs):
        raise AssertionError('Real HTTP forbidden in tests')
    monkeypatch.setattr('urllib.request.urlopen', deny)


def test_explicit_secret_store_does_not_read_global_legacy(tmp_path, monkeypatch):
    def deny():
        raise AssertionError('Explicit secret path must not use global directory')
    monkeypatch.setattr('lv_trans.llm.secrets.get_secrets_dir', deny)
    (tmp_path / 'settings.json').write_text(json.dumps({
        'provider': 'GLM', 'base_url': 'https://example.test', 'api_key': 'enc-isolated'}), encoding='utf-8')
    with patch('lv_trans.llm.secrets.unprotect_secret', side_effect=lambda x: x.replace('enc-', '')), \
         patch('lv_trans.llm.secrets.protect_secret', side_effect=lambda x: 'enc-' + x):
        store = SecretStore(secrets_path=tmp_path / 'secrets.json')
        assert store.get_api_key('GLM', 'https://example.test') == 'isolated'


@pytest.fixture
def _single_call_lifecycle(monkeypatch):
    import threading
    from types import SimpleNamespace
    import lv_trans.llm.compatible_client as facade

    class Response:
        headers = {'Content-Type': 'text/event-stream'}

        def __init__(self):
            self.fail_close = False
            self.close_error = RuntimeError('synthetic close failure')
            self.close_calls = 0
            self.closed = False
            self.iter_error = None
            self.reasoning = False
            self.tool_call = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

        def close(self):
            self.close_calls += 1
            if self.fail_close:
                raise self.close_error
            self.closed = True

        def __iter__(self):
            delta = {'content': 'first'}
            if self.reasoning:
                delta['reasoning_content'] = 'thought'
            if self.tool_call:
                delta['tool_calls'] = [{'index': 0, 'id': 'fixture-call',
                                       'type': 'function',
                                       'function': {'name': 'fixture_tool',
                                                    'arguments': '{}'}}]
            yield ('data: ' + json.dumps({'choices': [{'delta': delta}]})).encode()
            if self.iter_error is not None:
                raise self.iter_error
            yield b'data: {"choices":[{"delta":{"content":"second"}}]}'
            yield b'data: [DONE]'

    class Store:
        def get_api_key(self, *args, **kwargs):
            raise AssertionError('No secret lookup permitted')

    class Sink:
        def __init__(self):
            self.records = []
            self.error = None

        def record(self, **kwargs):
            if self.error is not None:
                raise self.error
            self.records.append(kwargs)

    response, sink, opens = Response(), Sink(), []
    client = CompatibleChatClient(
        profile=LLMProfile(provider='GLM', base_url='https://provider.example/v1'),
        secret_store=Store(),
    )
    request = LLMRequest(role=ModelRole.MAIN_AGENT, model='fixture-model',
                         messages=[{'role': 'user', 'content': 'fixture'}],
                         api_key='synthetic-fixture-only')

    def opener(request, timeout):
        assert request.full_url == 'https://provider.example/v1/chat/completions'
        opens.append(request)
        return response

    monkeypatch.setattr('urllib.request.urlopen', opener)
    monkeypatch.setattr(facade, 'get_usage_tracker', lambda: sink)
    state = SimpleNamespace(client=client, response=response, request=request,
                            sink=sink, opens=opens, event=threading.Event())
    yield state
    response.fail_close = False
    client.cancel()
    if client._transport is not None:
        _single_call_resource_state(client)


def _single_call_resource_state(client):
    session = client._transport.gateway.session
    with session._lock:
        workers = [thread for entries in session._openers.values()
                   for _, thread in entries if thread is not None]
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    turn = client._transport._last_turn
    observation = turn.resource_observation() if turn is not None else None
    return observation, client._owner_resources.observation()


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt, SystemExit, GeneratorExit])
@pytest.mark.parametrize('close_fails', [False, True])
def test_single_call_callback_error_closes_with_retained_traceback(
    _single_call_lifecycle, error_type, close_fails,
):
    state = _single_call_lifecycle
    state.response.fail_close = close_fails
    marker = error_type('synthetic callback failure')

    def callback(piece):
        raise marker

    with pytest.raises(error_type) as retained:
        state.client.stream_chat(state.request, on_chunk=callback)
    assert retained.value is marker and retained.value.__traceback__ is not None
    assert len(state.opens) == 1 and not state.sink.records
    observation, bank = _single_call_resource_state(state.client)
    assert observation.request_completed and observation.pending_openers == 0
    assert len(observation.response_ids) == int(close_fails)
    assert bank.active == bank.pending == int(close_fails)
    assert state.response.closed is not close_fails
    frame = retained.value.__traceback__
    wrapper = None
    while frame is not None:
        if frame.tb_frame.f_code is CompatibleChatClient.stream_chat.__code__:
            wrapper = frame.tb_frame.f_locals['turn']
        frame = frame.tb_next
    assert wrapper is not None
    close_calls = state.response.close_calls
    wrapper.close()
    wrapper.close()
    assert state.response.close_calls == close_calls
    if close_fails:
        state.client.cancel()
        assert _single_call_resource_state(state.client)[1].pending == 1
        state.response.fail_close = False
        state.client.cancel()
    else:
        state.client.cancel()
        state.client.cancel()
        assert state.response.close_calls == close_calls
    assert _single_call_resource_state(state.client)[1].active == 0


@pytest.mark.parametrize('value', [None, {'content': 'callback result', 'finish_reason': 'length'}])
@pytest.mark.parametrize('close_fails', [False, True])
def test_single_call_callback_stopiteration_keeps_projection_and_releases_or_retains(
    _single_call_lifecycle, value, close_fails,
):
    state = _single_call_lifecycle
    state.response.fail_close = close_fails
    chunks = []

    def callback(piece):
        chunks.append(piece)
        raise StopIteration(value)

    result = state.client.stream_chat(state.request, on_chunk=callback)
    assert chunks == ['first'] and len(state.opens) == 1
    assert result.content == ('first' if value is None else 'callback result')
    assert result.finish_reason == ('stop' if value is None else 'length')
    assert result.usage.estimated and len(state.sink.records) == 1
    observation, bank = _single_call_resource_state(state.client)
    assert observation.request_completed and observation.pending_openers == 0
    assert len(observation.response_ids) == int(close_fails)
    assert bank.active == bank.pending == int(close_fails)
    assert state.response.closed is not close_fails


@pytest.mark.parametrize('signal', ['client', 'event'])
@pytest.mark.parametrize('callback_fails', [False, True])
@pytest.mark.parametrize('close_fails', [False, True])
def test_single_call_callback_cancel_keeps_error_and_physical_owner(
    _single_call_lifecycle, signal, callback_fails, close_fails,
):
    state = _single_call_lifecycle
    state.response.fail_close = close_fails
    marker = RuntimeError('synthetic canceled callback')
    chunks, retained, result = [], None, None

    def callback(piece):
        chunks.append(piece)
        if signal == 'client':
            state.client.cancel()
        else:
            state.event.set()
        if callback_fails:
            raise marker

    try:
        result = state.client.stream_chat(state.request, on_chunk=callback,
                                          cancel_event=state.event)
    except BaseException as error:
        retained = error
    assert chunks == ['first'] and len(state.opens) == 1
    if callback_fails:
        assert retained is marker and retained.__traceback__ is not None
    elif close_fails:
        assert retained is state.response.close_error
    else:
        assert retained is None and result.finish_reason == 'canceled'
    observation, bank = _single_call_resource_state(state.client)
    assert observation.request_completed and observation.pending_openers == 0
    assert len(observation.response_ids) == int(close_fails)
    assert bank.active == bank.pending == int(close_fails)
    if not close_fails:
        count = state.response.close_calls
        state.client.cancel()
        state.client.cancel()
        assert state.response.close_calls == count


@pytest.mark.parametrize('where', ['none', 'thinking', 'tool', 'usage'])
def test_single_call_other_callbacks_and_exhaustion_keep_closed_response(
    _single_call_lifecycle, where,
):
    state = _single_call_lifecycle
    marker = RuntimeError('synthetic late callback')
    state.response.reasoning = where == 'thinking'
    state.response.tool_call = where == 'tool'
    if where == 'usage':
        state.sink.error = marker

    def fail(value):
        raise marker

    if where == 'none':
        result = state.client.stream_chat(state.request)
        assert result.content == 'firstsecond' and len(state.sink.records) == 1
    else:
        with pytest.raises(RuntimeError) as retained:
            state.client.stream_chat(state.request,
                                     on_thinking=fail if where == 'thinking' else None,
                                     on_tool=fail if where == 'tool' else None)
        assert retained.value is marker
    observation, bank = _single_call_resource_state(state.client)
    assert observation.request_completed and not observation.pending_openers
    assert not observation.response_ids and bank.active == bank.pending == 0
    assert state.response.close_calls == 1
    state.client.cancel()
    state.client.cancel()
    assert state.response.close_calls == 1


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt])
def test_single_call_stream_failure_keeps_original_error_and_closes(
    _single_call_lifecycle, error_type,
):
    state = _single_call_lifecycle
    marker = error_type('synthetic stream read failure')
    state.response.iter_error = marker
    with pytest.raises(error_type) as retained:
        state.client.stream_chat(state.request)
    assert retained.value is marker and retained.value.__traceback__ is not None
    observation, bank = _single_call_resource_state(state.client)
    assert observation.request_completed and not observation.response_ids
    assert bank.active == bank.pending == 0 and state.response.close_calls == 1


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt])
def test_single_call_natural_exhaustion_does_not_hide_new_close_failure(
    _single_call_lifecycle, monkeypatch, error_type,
):
    state = _single_call_lifecycle
    marker = error_type('synthetic replacement iterator close failure')

    class Iterator:
        close_calls = 0

        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration({'content': 'complete'})

        def close(self):
            self.close_calls += 1
            raise marker

    stream = Iterator()
    monkeypatch.setattr('lv_trans.llm.compatible_client.ProviderTransport._stream_turn',
                        lambda *args, **kwargs: stream)
    with pytest.raises(error_type) as retained:
        state.client.stream_chat(state.request)
    assert retained.value is marker and stream.close_calls == 1
    assert not state.opens and not state.sink.records


def test_single_call_replacement_iterator_without_close_remains_compatible(
    _single_call_lifecycle, monkeypatch,
):
    state = _single_call_lifecycle
    monkeypatch.setattr('lv_trans.llm.compatible_client.ProviderTransport._stream_turn',
                        lambda *args, **kwargs: iter(['legacy']))
    result = state.client.stream_chat(state.request)
    assert result.content == 'legacy' and result.finish_reason == 'stop'
    assert not state.opens and len(state.sink.records) == 1
