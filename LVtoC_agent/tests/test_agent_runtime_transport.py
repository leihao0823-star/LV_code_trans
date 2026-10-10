"""Offline end-to-end runtime tests: real loop/transport, fake HTTP and Advisor only."""
from __future__ import annotations

import json
import threading
import urllib.error
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lv_trans.agent.config import EffectiveRunConfig
from lv_trans.agent.contracts import TerminationReason, thaw
from lv_trans.agent.runtime import AgentRuntime, persisted_tool_memory
from lv_trans.agent.skills import SkillRegistry
from lv_trans.agent.tools import ToolCatalog, ToolDispatcher, ToolBudgetExceeded
from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop_client import CompatibleChatClient, ModelSettings
from lv_trans.desktop_tools import DesktopToolRegistry
from lv_trans.llm.compatible_client import CompatibleChatClient as SingleCallClient
from lv_trans.llm.contracts import LLMRequest, resolve_model_descriptor
from lv_trans.llm.profiles import LLMProfile
from lv_trans.llm.protocol import AssistantTurn
from lv_trans.llm.transport import ProviderTransport


@pytest.fixture(autouse=True)
def no_real_model_io(monkeypatch, tmp_path):
    monkeypatch.setenv('APPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('USERPROFILE', str(tmp_path / 'home'))
    class Store:
        def get_api_key(self, *args, **kwargs):
            raise AssertionError('Credentials must be explicitly supplied in runtime tests')
        def set_api_key(self, *args, **kwargs):
            raise AssertionError('Runtime must not save credentials')
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.desktop_client', 'lv_trans.llm.compatible_client', 'lv_trans.llm.profiles'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    def deny(*args, **kwargs):
        raise AssertionError('Real HTTP forbidden in offline regression')
    monkeypatch.setattr('urllib.request.urlopen', deny)


class Response:
    def __init__(self, message=None, *, events=None):
        self.headers = {'Content-Type': 'application/json' if events is None else 'text/event-stream'}
        self.body = json.dumps({'choices': [{'message': message, 'finish_reason': 'stop'}]}).encode('utf-8')
        self.events = events or []
        self.closed = False
    def read(self):
        return self.body
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()
    def close(self):
        self.closed = True
    def __iter__(self):
        for event in self.events:
            if isinstance(event, BaseException):
                raise event
            yield ('data: ' + json.dumps(event) + '\n\n').encode('utf-8')


def tool_message(name='inspect_vi', args=None, call_id='call'):
    return {'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': call_id, 'type': 'function', 'function': {
            'name': name, 'arguments': json.dumps(args or {'vi_path': 'D:/approved.vi'})}}]}


class Registry:
    """Authority fake; no COM, generated code, real paths or local settings."""
    agent_mode = AgentMode.AUTO
    permission_mode = 'ask'
    def __init__(self):
        self.executed = []
        self.cancelled = 0
    def authorize_from_messages(self, messages):
        self.raw_messages = [dict(item) for item in messages]
    def schemas(self):
        return ToolCatalog.schemas()
    def effective_conversion_target(self):
        return None
    def execute(self, name, arguments):
        assert name == 'inspect_vi'
        self.executed.append((name, arguments))
        return {'tool': name, 'ok': True, 'vi_path': arguments['vi_path'],
                'pseudo_code': 'value = 1', 'subvi_paths': [], 'errors': []}
    def cancel_current(self):
        self.cancelled += 1


def replay(monkeypatch, responses, captured=None):
    remaining = iter(responses)
    def open_response(request, **kwargs):
        if captured is not None:
            captured.append(json.loads(request.data.decode('utf-8')))
        response = next(remaining)
        if isinstance(response, BaseException):
            raise response
        return response
    monkeypatch.setattr('urllib.request.urlopen', open_response)


def test_real_runtime_loop_facade_and_same_key_memory_versions(monkeypatch):
    assert CompatibleChatClient.agent_stream is AgentRuntime.agent_stream
    assert '_run_turns' not in CompatibleChatClient.__dict__
    client = CompatibleChatClient(ModelSettings(api_key='test-key'))
    registry = Registry()
    memory = persisted_tool_memory('inspect_vi', {'ok': True, 'vi_path': 'D:/approved.vi', 'pseudo_code': 'old'})
    memory['memory_version'] = 4
    original = [memory, {'role': 'user', 'content': '使用已批准材料核对结构'}]
    requests = []
    replay(monkeypatch, [Response(tool_message()), Response(tool_message(call_id='second')),
                         Response({'role': 'assistant', 'content': 'Grounded answer'})], requests)
    result = ''.join(client.agent_stream(original, threading.Event(), registry))
    assert result == 'Grounded answer'
    assert len(registry.executed) == 1  # Same-run repeat is cache-reused, not re-executed.
    assert [update.version for update in client.memory_updates] == [5, 6]
    assert original[0]['memory_version'] == 4
    assert thaw(client.memory_updates[-1].payload)['tool_name'] == 'inspect_vi'
    assert client.memory_updates[-1].payload['local_path'] == 'D:/approved.vi'
    with pytest.raises(TypeError):
        client.memory_updates[-1].payload['ok'] = False
    assert client.termination.reason == TerminationReason.COMPLETED
    assert requests[1]['messages'][0] == requests[2]['messages'][0]
    assert sum('必须遵守的核心规则' in m['content'] for m in requests[-1]['messages']) <= 1


def test_memory_available_when_next_provider_request_fails(monkeypatch):
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    registry = Registry()
    replay(monkeypatch, [Response(tool_message()), Response(events=[RuntimeError('fake model failure')])])
    with pytest.raises(RuntimeError, match='fake model failure'):
        list(client.agent_stream([{'role': 'user', 'content': '检查批准材料'}], threading.Event(), registry))
    assert client.memory_updates and client.memory_updates[0].version == 1
    assert client.termination.reason == TerminationReason.FAILED


def test_plan_model_reads_authorized_vi_and_never_exposes_writes(monkeypatch, tmp_path):
    path = tmp_path / 'Authorized.vi'
    path.write_bytes(b'RSRC')
    config = EffectiveRunConfig(chat_fields={'max_input_chars': 48000}, agent_mode='plan',
                                approved_paths=(str(path),), api_key='test-key')
    registry = DesktopToolRegistry(output_root=tmp_path / 'out', agent_mode='plan')
    client = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    requests = []
    replay(monkeypatch, [Response(tool_message(name='read_vi_section', args={'vi_path': str(path)})),
                         Response({'role': 'assistant', 'content': 'Read-only plan'})], requests)
    advisor = SimpleNamespace(
        client=SimpleNamespace(close=lambda: None),
        extract=lambda task: SimpleNamespace(pseudo_code='value = 2', subvi_info='', errors=[], error_codes=[]),
    )
    with patch('lv_trans.desktop_tools.LvTransAgent', return_value=advisor), \
         patch.object(registry, '_convert_vi', side_effect=AssertionError('PLAN wrote')):
        registry.set_user_approved_paths((str(path),))
        registry.authorize_from_messages([{'role': 'user', 'content': '`{}`'.format(path)}])
        registry.execute('inspect_vi', {'vi_path': str(path)})  # Prior Advisor extraction, now paged by model.
        text = ''.join(client.agent_stream([
            {'role': 'user', 'content': '材料 `{}`'.format(path)},
            {'role': 'system', 'kind': 'tool_memory', 'local_path': str(path),
             'tool_name': 'inspect_vi', 'ok': True, 'subvi_paths': [], 'content': ''},
            {'role': 'user', 'content': '检查已经批准的材料'}], threading.Event(), registry))
    assert text == 'Read-only plan'
    assert client.memory_updates[-1].payload['ok']
    assert all(not tool['function']['name'].startswith('convert') for tool in requests[0]['tools'])


@pytest.mark.parametrize('args', [ {'vi_path': 'D:/x.vi', 'extra': 1}, {'vi_path': 1},
                                 {'vi_path': 'D:/x.vi', 'offset': True},
                                 {'vi_path': 'D:/x.vi', 'offset': -1}, {'vi_paths': []}])
def test_catalog_rejects_unknown_keys_and_types(args):
    name = 'inspect_vi_batch' if 'vi_paths' in args else 'read_vi_section'
    with pytest.raises(ValueError):
        ToolCatalog.validate(name, args)


def test_mode_target_and_skills_fail_closed():
    registry = Registry()
    with pytest.raises(ValueError):
        ToolDispatcher(registry, mode='unknown')
    with pytest.raises(PermissionError):
        ToolDispatcher(registry, mode='plan', target='python').execute('convert_vi', {'vi_path': 'D:/x.vi'})
    with pytest.raises(PermissionError):
        ToolDispatcher(registry, target=None).execute('convert_vi', {'vi_path': 'D:/x.vi'})
    with pytest.raises(PermissionError):
        ToolDispatcher(registry, allowed_tools=frozenset()).execute('inspect_vi', {'vi_path': 'D:/x.vi'})
    with pytest.raises(PermissionError):
        ToolDispatcher(registry, mode='manual', target='python').execute('convert_vi', {'vi_path': 'D:/x.vi'})
    assert not registry.executed


def test_single_call_and_runtime_share_transport_and_actual_usage(monkeypatch):
    chunks = [ {'choices': [{'delta': {'reasoning_content': 'reason', 'content': 'answer'}, 'finish_reason': 'stop'}]},
               {'usage': {'prompt_tokens': 11, 'completion_tokens': 7, 'total_tokens': 18}}]
    replay(monkeypatch, [Response(events=chunks)])
    client = SingleCallClient(profile=LLMProfile())
    response = client.stream_chat(LLMRequest(messages=[{'role': 'user', 'content': 'Hello'}], api_key='test-key'))
    assert isinstance(client._transport, ProviderTransport)
    assert response.content == 'answer' and response.reasoning == 'reason'
    assert response.usage.total_tokens == 18 and response.usage.estimated is False


def test_anthropic_shared_transport_normalizes_arguments_and_usage(monkeypatch):
    events = [ {'type': 'message_start', 'message': {'usage': {'input_tokens': 9}}},
               {'type': 'content_block_start', 'index': 0, 'content_block': {
                    'type': 'tool_use', 'id': 'anthropic-call', 'name': 'inspect_vi', 'input': {}}},
               {'type': 'content_block_delta', 'index': 0, 'delta': {
                    'type': 'input_json_delta', 'partial_json': '{"vi_path":"D:/approved.vi"}'}},
               {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 4}} ]
    replay(monkeypatch, [Response(events=events)])
    client = SingleCallClient(profile=LLMProfile(provider='Custom', base_url='https://example.test/v1'))
    response = client.chat(LLMRequest(api_key='test-key', model='custom-claude', api_protocol='anthropic',
                                     messages=[{'role': 'user', 'content': 'Inspect'}]))
    assert response.finish_reason == 'tool_calls'
    assert json.loads(response.tool_calls[0]['function']['arguments']) == {'vi_path': 'D:/approved.vi'}
    assert response.usage.total_tokens == 13


def test_partial_stream_never_replays_or_executes_incomplete_tool(monkeypatch):
    response = Response(events=[ {'choices': [{'delta': {'content': 'partial'}}]},
                                 {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'x',
                                      'function': {'name': 'inspect_vi', 'arguments': '{'}}]}}]},
                                 ConnectionResetError('fake reset') ])
    requests = []
    replay(monkeypatch, [response], requests)
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    registry = Registry()
    text = ''.join(client.agent_stream([{'role': 'user', 'content': 'hello'}], threading.Event(), registry))
    assert 'partial' in text and len(requests) == 1
    assert not registry.executed


def test_context_overflow_is_controlled_before_http(monkeypatch):
    client = AgentRuntime(ModelSettings(api_key='test-key', max_input_chars=16000))
    with pytest.raises(ValueError):
        list(client.agent_stream([{'role': 'user', 'content': 'X' * 17000}], threading.Event(), Registry()))
    assert client.termination.reason == TerminationReason.CONTEXT_BUDGET


def test_tool_budget_covers_deterministic_pretools(monkeypatch):
    config = EffectiveRunConfig(agent_fields={'max_tool_calls': 1}, api_key='test-key')
    client = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    registry = Registry()
    responses = [Response(tool_message(args={'vi_path': 'D:/a.vi'})),
                 Response({'role': 'assistant', 'content': 'Bounded final answer'})]
    replay(monkeypatch, responses)
    list(client.agent_stream([{'role': 'user', 'content': 'Inspect approved material'}], threading.Event(), registry))
    assert len(registry.executed) == 1
    assert client.termination.reason == TerminationReason.TOOL_BUDGET
    assert client.memory_updates


def test_child_phase_skills_and_configuration_are_frozen():
    skills = SkillRegistry().resolve(['analysis-plan', 'result-review'])
    config = EffectiveRunConfig(skills=skills, api_key='test-key')
    client = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    child = client._new_child_client(ModelSettings(api_key='test-key', max_input_chars=70000))
    assert child.run_configuration.phase == 'analysis'
    assert [skill.id for skill in child.run_configuration.skills] == ['analysis-plan']
    child.set_phase('refinement')
    assert [skill.id for skill in child.run_configuration.skills] == ['result-review']
    assert child.run_configuration.chat_fields['max_input_chars'] == 70000
    assert client.run_configuration.phase == 'main'
    assert child.transport is not client.transport
    assert resolve_model_descriptor('unknown').supports_tools is None


@pytest.mark.parametrize('complete,nested,rounds,calls', [
    (False, False, 8, 32), (True, False, 16, 64), (True, True, 24, 128)])
def test_phase_defaults_preserve_historical_caps_and_explicit_caps_only_narrow(complete, nested, rounds, calls):
    normal = AgentRuntime(ModelSettings(api_key='test-key'))
    assert normal.phase_budgets(complete, nested).agent_rounds == rounds
    assert normal.phase_budgets(complete, nested).tool_calls == calls
    limited = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=EffectiveRunConfig(
        agent_fields={'max_agent_rounds': 1, 'max_tool_calls': 1}, api_key='test-key'))
    assert limited.phase_budgets(complete, nested).agent_rounds == 1
    assert limited.phase_budgets(complete, nested).tool_calls == 1
    ordinary_limits = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=EffectiveRunConfig(
        agent_fields={'max_agent_rounds': 8, 'max_tool_calls': 32}, api_key='test-key'))
    assert ordinary_limits.phase_budgets(complete, nested).agent_rounds == 8
    assert ordinary_limits.phase_budgets(complete, nested).tool_calls == 32


def test_supplied_snapshot_identity_and_digest_do_not_change():
    config = EffectiveRunConfig(chat_fields={'provider': 'Custom', 'model': 'private-model'}, api_key='test-key')
    settings = ModelSettings(api_key='other-key', temperature=0.3)
    client = AgentRuntime(settings, run_configuration=config)
    settings.temperature = 1.0
    assert client.run_configuration is config
    assert client.run_configuration.digest == config.digest
    assert client.settings.temperature == 0.3
    assert client.settings.api_key == 'test-key'


def test_explicit_native_capability_error_has_exactly_one_no_tools_fallback(monkeypatch):
    requests = []
    error = urllib.error.HTTPError('https://example.test', 400, 'bad request', {}, BytesIO(b'tools unsupported'))
    replay(monkeypatch, [error, Response({'role': 'assistant', 'content': 'Compatible answer'})], requests)
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    text = ''.join(client.agent_stream([{'role': 'user', 'content': 'Hello'}], threading.Event(), Registry()))
    assert 'Compatible answer' in text
    assert len(requests) == 2 and 'tools' in requests[0] and 'tools' not in requests[1]


def test_cancel_closes_active_response_and_registry_without_force(monkeypatch):
    reading = threading.Event()
    released = threading.Event()
    class BlockingResponse(Response):
        def __iter__(self):
            reading.set()
            assert released.wait(3), 'Canceled response did not close'
            return
            yield b''
        def close(self):
            super().close()
            released.set()
    response = BlockingResponse(events=[{}])
    replay(monkeypatch, [response])
    registry = Registry()
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    failures = []
    def run():
        try:
            list(client.agent_stream([{'role': 'user', 'content': 'Hello'}], threading.Event(), registry))
        except Exception as exc:
            failures.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    assert reading.wait(2)
    client.cancel()
    worker.join(2)
    assert not worker.is_alive() and not failures
    assert response.closed and registry.cancelled == 1
    assert client.termination.reason == TerminationReason.CANCELLED


def test_manual_confirmation_and_singleton_target_remain_registry_authority(monkeypatch, tmp_path):
    path = tmp_path / 'Input.vi'
    path.write_bytes(b'RSRC')
    decisions = []
    registry = DesktopToolRegistry(output_root=tmp_path / 'out', agent_mode='manual',
                                   approval_callback=lambda request: decisions.append(request) or False)
    registry.set_user_approved_paths((str(path),))
    registry.authorize_from_messages([{'role': 'user', 'content': '转换 `{}` 为 C'.format(path)}])
    schema = next(item for item in registry.available_schemas() if item['function']['name'] == 'convert_vi')
    assert schema['function']['parameters']['properties']['target']['enum'] == ['c']
    assert 'target' not in schema['function']['parameters']['required']
    dispatcher = ToolDispatcher(registry, mode='manual', target='c')
    with patch.object(registry, '_convert_vi', side_effect=AssertionError('Unapproved conversion executed')):
        with pytest.raises(PermissionError):
            dispatcher.execute('convert_vi', {'vi_path': str(path)})
    assert decisions and decisions[0].arguments['target'] == 'c'


def test_actual_run_deadline_closes_pending_io_and_emits_typed_terminal_event(monkeypatch):
    import time
    reading, closed = threading.Event(), threading.Event()
    class WaitingResponse(Response):
        def __iter__(self):
            reading.set()
            assert closed.wait(2), 'Run deadline did not close IO'
            return
            yield b''
        def close(self):
            super().close()
            closed.set()
    response = WaitingResponse(events=[{}])
    replay(monkeypatch, [response])
    client, registry, events = AgentRuntime(ModelSettings(api_key='test-key')), Registry(), []
    list(client.agent_stream([{'role': 'user', 'content': 'Hello'}], threading.Event(), registry,
                             deadline=time.monotonic() + 0.1, on_event=events.append))
    assert reading.is_set() and response.closed
    assert client.termination.reason == TerminationReason.DEADLINE
    assert events[-1].kind == 'termination' and events[-1].data['reason'] == 'deadline'
    assert registry.cancelled == 1


def test_round_exhaustion_retains_bounded_synthesis_but_is_not_success(monkeypatch):
    config = EffectiveRunConfig(agent_fields={'max_agent_rounds': 1}, api_key='test-key')
    client, registry, events = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config), Registry(), []
    replay(monkeypatch, [Response(tool_message()), Response({'role': 'assistant', 'content': 'Bounded synthesis'})])
    text = ''.join(client.agent_stream([{'role': 'user', 'content': 'Inspect approved material'}],
                                      threading.Event(), registry, on_event=events.append))
    assert text == 'Bounded synthesis' and len(registry.executed) == 1
    assert client.termination.reason == TerminationReason.ROUND_BUDGET
    assert any(event.kind == 'tool' for event in events)
    assert any(event.kind == 'memory_update' for event in events)
    assert any(event.kind == 'text' and event.text == text for event in events)
    assert all('choices' not in event.data for event in events)


def test_public_registry_and_runtime_dispatch_share_one_adapter_gate(tmp_path):
    registry = DesktopToolRegistry(output_root=tmp_path / 'out', agent_mode='plan')
    with patch.object(registry, '_execute_authorized', return_value={'ok': True}) as adapter:
        assert registry.execute('inspect_vi', {'vi_path': 'D:/approved.vi'}) == {'ok': True}
        assert ToolDispatcher(registry, mode='plan').execute('inspect_vi', {'vi_path': 'D:/approved.vi'}) == {'ok': True}
        assert adapter.call_count == 2
        with pytest.raises(ValueError):
            registry.execute('inspect_vi', {'vi_path': 'D:/approved.vi', 'extra': True})
        with pytest.raises(PermissionError):
            registry.execute('convert_vi', {'vi_path': 'D:/approved.vi'})
        assert adapter.call_count == 2


def test_subvi_real_transport_phase_caps_and_root_snapshot_are_stable(monkeypatch, tmp_path):
    from lv_trans.desktop_subvi_analysis import PAGE_CHARS, SubVIAnalysisJob, SubVIAnalysisRunner
    config = EffectiveRunConfig(
        chat_fields={'max_input_chars': 48000}, agent_fields={'max_agent_rounds': 5},
        skills=SkillRegistry().resolve(['analysis-plan', 'result-review']), api_key='test-key')
    parent = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    root_digest = config.digest
    child = parent._new_child_client(ModelSettings(api_key='test-key', max_input_chars=70000))
    replies = iter([
        Response({'role': 'assistant', 'content': 'Page one facts'}),
        Response({'role': 'assistant', 'content': 'Page two facts'}),
        Response({'role': 'assistant', 'content': 'Page three facts'}),
        Response({'role': 'assistant', 'content': 'Grounded draft\n【关键事实台账】[]'}),
        Response({'role': 'assistant', 'content': 'Organized draft\n【精简摘要】Compact facts'}),
    ])
    observed = []
    def open_response(request, **kwargs):
        payload = json.loads(request.data.decode('utf-8'))
        observed.append((child.run_configuration.phase,
                         child.run_configuration.chat_fields['max_input_chars'],
                         child.settings.max_input_chars))
        assert payload['messages'] and parent.run_configuration is config
        assert parent.run_configuration.digest == root_digest
        return next(replies)
    monkeypatch.setattr('urllib.request.urlopen', open_response)
    runner = SubVIAnalysisRunner(parent, tmp_path / 'out', client_factory=lambda: child)
    outcomes = runner.analyze_many([SubVIAnalysisJob(
        vi_path='D:/approved.vi', pseudo_code='x' * (PAGE_CHARS * 3))], threading.Event())
    assert outcomes[0].status == 'succeeded'
    assert observed == [('analysis', 70000, 70000), ('analysis', 70000, 70000),
                        ('analysis', 70000, 70000), ('synthesis', 70000, 70000),
                        ('refinement', 70000, 70000)]
    assert parent.run_configuration.digest == root_digest


@pytest.mark.parametrize('kind', ['pages', 'continuation', 'retry'])
def test_subvi_absolute_round_cap_covers_actual_single_call_attempts(monkeypatch, tmp_path, kind):
    from lv_trans.desktop_subvi_analysis import PAGE_CHARS, SubVIAnalysisJob, SubVIAnalysisRunner
    config = EffectiveRunConfig(agent_fields={'max_agent_rounds': 1}, api_key='test-key')
    parent = AgentRuntime(ModelSettings(api_key='test-key', max_retries=0), run_configuration=config)
    child = parent._new_child_client(ModelSettings(api_key='test-key', max_retries=0))
    requests = []
    if kind == 'retry':
        replies = [RuntimeError('fake routing failure')]
    elif kind == 'continuation':
        replies = [Response(events=[{'choices': [{'delta': {'content': 'Partial draft'},
                                                  'finish_reason': 'length'}]}])]
    else:
        replies = [Response({'role': 'assistant', 'content': 'First page facts'})]
    replay(monkeypatch, replies, requests)
    runner = SubVIAnalysisRunner(parent, tmp_path / 'out', client_factory=lambda: child)
    pseudo = 'x' * (PAGE_CHARS * 3) if kind == 'pages' else 'value = 1'
    outcome = runner.analyze_many([SubVIAnalysisJob(vi_path='D:/approved.vi', pseudo_code=pseudo)],
                                  threading.Event())[0]
    assert len(requests) == 1
    assert outcome.status == 'failed' and '轮次预算耗尽' in outcome.error
    assert parent.run_configuration is config


def test_subvi_polish_cannot_exceed_explicit_round_cap(monkeypatch, tmp_path):
    from lv_trans.desktop_subvi_analysis import SubVIAnalysisJob, SubVIAnalysisRunner
    config = EffectiveRunConfig(agent_fields={'max_agent_rounds': 1}, api_key='test-key')
    parent = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    requests = []
    replay(monkeypatch, [Response({'role': 'assistant', 'content': 'Draft\n【关键事实台账】[]'})], requests)
    runner = SubVIAnalysisRunner(parent, tmp_path / 'out',
                                client_factory=lambda: parent._new_child_client(parent.settings))
    outcome = runner.analyze_many([SubVIAnalysisJob(vi_path='D:/approved.vi', pseudo_code='value = 1')],
                                  threading.Event())[0]
    assert len(requests) == 1
    assert outcome.status == 'degraded' and outcome.polish_status == 'fallback'
    assert any('轮次预算耗尽' in reason for reason in outcome.degradation_reasons)


def batch_report(count=1):
    return {'tool': 'inspect_vi_batch', 'ok': True, 'total': count,
            'succeeded': count, 'failed': 0, 'results': [
                {'vi_path': 'D:/approved{}.vi'.format(index), 'ok': True,
                 'pseudo_chars': 10, 'pseudo_preview': 'value = 1'} for index in range(count)]}


def test_batch_transport_keeps_entire_latest_request_including_middle_and_tail(monkeypatch):
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    request = 'Start' + 'x' * 2100 + 'Critical middle requirement' + 'x' * 2100 + 'Tail constraint'
    captured = []
    replay(monkeypatch, [Response({'role': 'assistant', 'content': 'Batch answer'})], captured)
    text = ''.join(client._stream_batch_reports([batch_report()], request, threading.Event(), None))
    assert 'Batch answer' in text and len(captured) == 1
    assert request in captured[0]['messages'][-1]['content']


def test_batch_request_overflow_fails_before_actual_http(monkeypatch):
    from lv_trans.agent.context import ContextBudgetExceeded
    client = AgentRuntime(ModelSettings(api_key='test-key', max_input_chars=16000))
    with pytest.raises(ContextBudgetExceeded):
        list(client._stream_batch_reports([batch_report()], 'x' * 17000, threading.Event(), None))


@pytest.mark.parametrize('continuation', [False, True])
def test_batch_absolute_round_cap_limits_jobs_and_length_calls(monkeypatch, continuation):
    config = EffectiveRunConfig(agent_fields={'max_agent_rounds': 1}, api_key='test-key')
    client = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    captured = []
    response = (Response(events=[{'choices': [{'delta': {'content': 'Partial'}, 'finish_reason': 'length'}]}])
                if continuation else Response({'role': 'assistant', 'content': 'First VI answer'}))
    replay(monkeypatch, [response], captured)
    text = ''.join(client._stream_batch_reports([batch_report(2)], 'Explain approved VI material',
                                               threading.Event(), None))
    assert len(captured) == 1 and '预算耗尽' in text
    assert client.termination.reason == TerminationReason.ROUND_BUDGET
