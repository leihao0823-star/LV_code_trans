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
        self.offset = 0
    def read(self, size=-1):
        end = len(self.body) if size < 0 else self.offset + size
        chunk = self.body[self.offset:end]
        self.offset += len(chunk)
        return chunk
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


def test_parent_and_child_transport_retries_share_logical_and_actual_accounts(monkeypatch):
    runtime = AgentRuntime(ModelSettings(api_key='synthetic-key', max_retries=1))
    child = runtime._new_child_client(runtime.profile)
    sibling = runtime._new_child_client(runtime.profile)
    calls = []
    def opener(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise urllib.error.URLError(ConnectionResetError('connection reset'))
        return Response({'role': 'assistant', 'content': 'answer'})
    monkeypatch.setattr('urllib.request.urlopen', opener)
    monkeypatch.setattr('lv_trans.llm.gateway_profiles.time.sleep', lambda value: None)
    try:
        assert ''.join(child.stream([], threading.Event())) == 'answer'
        child.cancel()
        assert not runtime.execution_context.scope.event.is_set()
        assert not sibling.execution_context.scope.event.is_set()
        assert ''.join(sibling.stream([], threading.Event())) == 'answer'
        counts = runtime.execution_context.ledger.observation()
        assert counts['model_call'] == 2 and counts['http_attempt'] == 3
        assert counts['resource'] == 0
        assert child.execution_context.ledger is runtime.execution_context.ledger
        assert child.execution_context.owner_resources is runtime.execution_context.owner_resources
    finally:
        runtime.close_scope(); child.close_scope(); sibling.close_scope()


def test_shared_tool_account_does_not_reduce_each_child_local_budget():
    from lv_trans.application.context import ExecutionContext, AdmissionRejected, TaskLedger
    context = ExecutionContext(TaskLedger("independent-child-local-limits"))
    class Executor:
        def __init__(self): self.calls = 0
        def execute(self, name, arguments): self.calls += 1; return {'ok': True}
    executor = Executor()
    children = [context.child(), context.child()]
    dispatchers = [ToolDispatcher(None, max_calls=2, executor=executor, execution_context=child)
                   for child in children]
    for dispatcher in dispatchers:
        dispatcher.execute('inspect_vi', {'vi_path': 'one.vi'})
        dispatcher.execute('inspect_vi', {'vi_path': 'one.vi'})
        with pytest.raises(ToolBudgetExceeded): dispatcher.execute('inspect_vi', {'vi_path': 'one.vi'})
    assert executor.calls == context.ledger.observation()['tool_call'] == 4
    context.cancel()
    late = ToolDispatcher(None, executor=executor, execution_context=context)
    with pytest.raises(AdmissionRejected): late.execute('inspect_vi', {'vi_path': 'one.vi'})
    assert executor.calls == 4


def test_child_logical_cancel_keeps_http_capacity_until_late_opener_exits(monkeypatch):
    import time
    runtime = AgentRuntime(ModelSettings(api_key='synthetic-key', max_retries=0))
    child = runtime._new_child_client(runtime.profile)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    response = Response({'role': 'assistant', 'content': 'late'})
    errors = []
    def opener(*args, **kwargs):
        entered.set()
        release.wait(2)
        return response
    monkeypatch.setattr('urllib.request.urlopen', opener)
    def consume():
        try: list(child.stream([], threading.Event()))
        except Exception as exc: errors.append(exc)
        finally: finished.set()
    worker = threading.Thread(target=consume)
    try:
        worker.start(); assert entered.wait(1)
        child.cancel(); assert finished.wait(1); worker.join(1)
        from lv_trans.llm.protocol import _RequestCanceled
        assert len(errors) == 1 and isinstance(errors[0], _RequestCanceled)
        assert not runtime.execution_context.scope.event.is_set()
        resources = runtime.execution_context.owner_resources
        assert resources.observation().pending == 1
        assert runtime.execution_context.ledger.observation()['resource'] == 1
        child.close_scope()
        assert resources.observation().pending == 1
        release.set()
        deadline = time.monotonic() + 1
        while resources.observation().pending and time.monotonic() < deadline: time.sleep(0.005)
        assert resources.observation().active == 0
        assert runtime.execution_context.ledger.observation()['resource'] == 0
        assert response.closed
    finally:
        release.set(); worker.join(1); runtime.close_scope(); child.close_scope()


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


def test_legacy_executor_never_probes_private_authority():
    class LegacyRegistry(Registry):
        @property
        def _execute_authorized(self):
            raise AssertionError('An undeclared private hook is not an execution port')

    registry = LegacyRegistry()
    dispatcher = ToolDispatcher(registry)
    result = dispatcher.execute('inspect_vi', {'vi_path': 'D:/approved.vi'})
    assert result['ok'] and len(registry.executed) == 1
    assert dispatcher.calls == 1 and dispatcher.adapter_entered


def test_undeclared_provider_method_does_not_change_legacy_execution():
    class LegacyRegistry(Registry):
        def tool_executor(self):
            raise AssertionError('Only nominal providers opt in')

    registry = LegacyRegistry()
    assert ToolDispatcher(registry).execute('inspect_vi', {'vi_path': 'D:/approved.vi'})['ok']
    assert len(registry.executed) == 1


@pytest.mark.parametrize('failure', ['binding', 'execution'])
def test_declared_provider_failure_never_falls_back(failure):
    from lv_trans.agent.ports import CallableToolExecutor, ToolExecutorProvider

    class Provider(Registry, ToolExecutorProvider):
        def tool_executor(self):
            if failure == 'binding':
                raise RuntimeError('binding failed')
            return CallableToolExecutor(self.fail)

        def fail(self, name, arguments):
            raise RuntimeError('execution failed')

    registry = Provider()
    with pytest.raises(RuntimeError, match=failure + ' failed'):
        ToolDispatcher(registry).execute('inspect_vi', {'vi_path': 'D:/approved.vi'})
    assert registry.executed == []


@pytest.mark.parametrize('fail', [False, True])
def test_explicit_executor_is_used_once_without_binding_or_fallback(fail):
    from lv_trans.agent.ports import ToolExecutorProvider

    class Provider(Registry, ToolExecutorProvider):
        def tool_executor(self):
            raise AssertionError('Explicit executor must take priority')

    class Executor:
        def __bool__(self):
            return False

        def execute(self, name, arguments):
            calls.append((name, arguments))
            if fail:
                raise RuntimeError('port failed')
            return {'ok': True}

    registry, calls = Provider(), []
    dispatcher = ToolDispatcher(registry, executor=Executor())
    if fail:
        with pytest.raises(RuntimeError, match='port failed'):
            dispatcher.execute('inspect_vi', {'vi_path': 'D:/approved.vi'})
    else:
        assert dispatcher.execute('inspect_vi', {'vi_path': 'D:/approved.vi'}) == {'ok': True}
    assert len(calls) == 1 and registry.executed == []
    assert dispatcher.calls == 1 and dispatcher.adapter_entered


@pytest.mark.parametrize('denial', ['cancel', 'budget', 'skill', 'argument', 'plan', 'target', 'manual'])
def test_executor_port_cannot_bypass_pre_execution_gates(denial):
    from lv_trans.agent.ports import CallableToolExecutor

    calls, stop = [], threading.Event()
    options = {'stop_event': stop, 'executor': CallableToolExecutor(lambda *args: calls.append(args))}
    name, args, error = 'inspect_vi', {'vi_path': 'D:/approved.vi'}, PermissionError
    if denial == 'cancel':
        stop.set()
        error = InterruptedError
    elif denial == 'budget':
        options['max_calls'] = 0
        error = ToolBudgetExceeded
    elif denial == 'skill':
        options['allowed_tools'] = frozenset()
    elif denial == 'argument':
        args['extra'] = True
        error = ValueError
    else:
        name = 'convert_vi'
        options.update(mode=denial if denial != 'target' else 'auto', target='c')
        if denial == 'target':
            args['target'] = 'python'
    dispatcher = ToolDispatcher(Registry(), **options)
    with pytest.raises(error):
        dispatcher.execute(name, args)
    assert calls == [] and dispatcher.calls == 0 and not dispatcher.adapter_entered


def test_tool_ports_and_catalog_have_no_direct_host_imports():
    import ast
    from pathlib import Path
    from lv_trans.agent import contracts, ports, tools

    forbidden = ('desktop', 'desktop_tools', 'desktop_subvi_analysis', 'workbench', 'bridge')
    for module in (contracts, ports, tools):
        tree = ast.parse(Path(module.__file__).read_text(encoding='utf-8'), feature_version=(3, 8))
        for node in ast.walk(tree):
            names = [node.module or ''] if isinstance(node, ast.ImportFrom) else (
                [item.name for item in node.names] if isinstance(node, ast.Import) else [])
            assert not any(part in forbidden for name in names for part in name.split('.'))
    assert AgentMode is contracts.AgentMode
    assert list(AgentMode) == [AgentMode.MANUAL, AgentMode.EDIT, AgentMode.PLAN, AgentMode.AUTO]
    assert AgentMode.parse(' PLAN ') is AgentMode.PLAN
    assert AgentMode.parse('unknown', AgentMode.MANUAL) is AgentMode.MANUAL


def test_workbench_port_preserves_virtual_hook_and_one_dispatch(tmp_path):
    from lv_trans.workbench.production import WorkbenchToolRegistry

    registry = WorkbenchToolRegistry(com_broker=None, conversations=None, output_root=tmp_path / 'out')
    published, dispatched = [], []
    registry._wb_execution = SimpleNamespace(publish_tool_result=published.append)
    original = ToolDispatcher.execute

    def counted(dispatcher, name, arguments):
        dispatched.append(dispatcher)
        return original(dispatcher, name, arguments)

    with patch.object(DesktopToolRegistry, '_execute_authorized', return_value={'ok': True}) as backend, \
         patch.object(ToolDispatcher, 'execute', counted):
        for invoke in (registry.execute, ToolDispatcher(registry).execute):
            assert invoke('inspect_vi', {'vi_path': 'D:/approved.vi'}) == {'ok': True}
            assert len(dispatched) == backend.call_count == len(published)
            assert dispatched[-1].calls == 1
        assert len(dispatched) == 2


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


@pytest.mark.parametrize("count, lines, limit, prior_http", [(6, 1, 5, 0), (12, 1000, 5, 0), (8, 120, 1, 0), (12, 1000, 5, 3)])
def test_joint_saved_graph_analysis_keeps_a_final_shared_call(monkeypatch, count, lines, limit, prior_http):
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    jobs = []
    for i in range(count):
        path = "D:/Motor{:02d}.vi".format(i)
        raw = {"representation": "saved-graph-ir-json",
               "ir": {"vi_path": path, "lines": ["MAPPING_{} = {}".format(i, n) for n in range(lines)]}}
        jobs.append(SubVIAnalysisJob(vi_path=path, pseudo_code=json.dumps(raw, indent=2), depth=int(i != 0)))
    jobs[0].child_paths = [job.vi_path for job in jobs[1:]]
    config = EffectiveRunConfig(agent_fields={"max_agent_rounds": limit}, api_key="test-key")
    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000), run_configuration=config)
    ledger = TaskLedger("joint-vi", finite_profile=saved_graph_budget_profile())
    context = ExecutionContext(ledger)
    for _ in range(prior_http):
        reservation = ledger.reserve("http_attempt", context.scope)
        ledger.begin(reservation)
        ledger.finish(reservation)
    client.bind_execution_context(context)
    registry = Registry()
    registry.permission_mode = "auto"
    registry._validated_vi_path = lambda path: path if any(j.vi_path == str(path) for j in jobs) else None
    monkeypatch.setattr(client, "_collect_subvi_analysis_jobs", lambda *args, **kwargs: jobs)
    sent = []
    def reply(request, **kwargs):
        content = json.loads(request.data)["messages"][-1]["content"]
        sent.append(content)
        return Response({"role": "assistant", "content": "已综合材料" if "现在回答用户问题" in content else "分组事实"})
    monkeypatch.setattr("urllib.request.urlopen", reply)
    output = "".join(client.agent_stream([{"role": "user", "content": "按依赖顺序分析，整理 Mapping 逻辑"}],
                                         threading.Event(), registry))
    assert client.termination.reason == TerminationReason.COMPLETED, (output, client.termination)
    assert "已综合材料" in output and "材料范围" in output
    assert len(sent) == ledger.observation()["model_call"]
    assert len(sent) + prior_http == ledger.observation()["http_attempt"] <= 5
    assert len(sent) <= limit and "现在回答用户问题" in sent[-1]
    assert len(sent) == 1 if lines == 1 or limit == 1 else len(sent) > 1
    if lines == 1:
        assert sent[0].index(jobs[0].vi_path) > sent[0].index(jobs[-1].vi_path)
    else:
        assert "逻辑文本或原文，0 个仅提交节选" not in output
    assert all(any(job.vi_path in content for content in sent) for job in jobs)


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
    assert all(item['function']['name'] != 'convert_vi' for item in registry.available_schemas())
    assert registry.effective_conversion_target() == 'c'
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
    phases = [event.data['phase'] for event in events if event.kind == 'phase']
    assert phases[0] == 'planning' and phases[-1] == 'responding'
    assert all('choices' not in event.data for event in events)


@pytest.mark.parametrize("entry", ["preflight", "inspect_vi", "read_vi_section"])
def test_focused_large_saved_graph_uses_budgeted_synthesis(monkeypatch, tmp_path, entry):
    from pathlib import Path

    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    source = tmp_path / "IOExpansion_Tran_2040_IPTrans_44_AO_Mapping.vi"
    source.touch()
    raw = json.dumps({"representation": "saved-graph-ir-json", "ir": {
        "vi_path": str(source), "padding": "x" * 712000}})
    logic = "ip_selector = ip_selector_array[slot]\npacked = join_numbers(ip_selector, ip_index, 16)"
    rendered = []

    def render(job):
        rendered.append(job.pseudo_code)
        return "框图逻辑文本", logic

    monkeypatch.setattr("lv_trans.agent.joint_analysis._logic_text", render)

    class SavedRegistry(Registry):
        def _validated_vi_path(self, path):
            assert Path(path) == source
            return source

        def _full_pseudo_for(self, path):
            assert Path(path) == source
            return raw

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            assert Path(arguments["vi_path"]) == source
            result = {"tool": name, "ok": True, "vi_path": str(source),
                      "representation": "saved-graph-ir-json"}
            if name == "read_vi_section":
                result.update(total_chars=len(raw), section_text=raw[:500], offset=0, next_offset=500)
            else:
                assert name == "inspect_vi"
                result.update(pseudo_total_chars=len(raw), pseudo_code=raw[:12000])
            return result

    registry = SavedRegistry()
    profile = ModelSettings(api_key="test-key", max_input_chars=24000)
    runtime = AgentRuntime(profile)
    ledger = TaskLedger("focused-saved-vi", finite_profile=saved_graph_budget_profile())
    runtime.bind_execution_context(ExecutionContext(ledger))
    question = "IP44 AO 中补充 selector 和 index 拼成 I32 之前的数据结构"
    post = [Response({"role": "assistant", "content": "基于框图的答复"})]
    if entry == "preflight":
        question = '解析 "{}"。'.format(source) + question
    else:
        args = {"vi_path": str(source)}
        if entry == "read_vi_section":
            args.update(offset=0, max_chars=500)
        post.insert(0, Response(tool_message(entry, args)))
    sent = []
    replay(monkeypatch, post, sent)
    messages = [{"role": "user", "content": "整理各 IP 的数据生成逻辑"},
                {"role": "assistant", "content": "上轮 IP 说明"},
                {"role": "user", "content": question}]
    text = "".join(runtime.agent_stream(messages, threading.Event(), registry))
    assert runtime.termination.reason == TerminationReason.COMPLETED
    assert rendered == [raw]
    assert [name for name, _ in registry.executed] == ["inspect_vi" if entry == "preflight" else entry]
    assert len(sent) == ledger.observation()["model_call"] == len(post)
    assert "tools" not in sent[-1]
    prompt = sent[-1]["messages"][-1]["content"]
    assert question in prompt and "上轮 IP 说明" in prompt and logic in prompt
    assert "1 个提交了完整逻辑文本或原文" in text and "基于框图的答复" in text


def test_focused_view_preserves_small_report_and_explicit_raw_access(monkeypatch):
    from lv_trans.agent.runtime import RuntimeCore

    path, raw = "D:/test.vi", "x" * 4000
    result = dict(ok=True, tool="inspect_vi", representation="saved-graph-ir-json",
                  vi_path=path, pseudo_total_chars=len(raw), ir_file="test-ir.json")
    registry = SimpleNamespace(materials=SimpleNamespace(read=lambda p: SimpleNamespace(pseudo=raw)),
                               analysis_state=SimpleNamespace(accepts=lambda p: True, begin=lambda paths: None))
    runtime = SimpleNamespace(host=registry, profile=SimpleNamespace(max_input_chars=24000))
    monkeypatch.setattr("lv_trans.agent.runtime.analysis_logic", lambda p, text: ("核验逻辑", "return 1"))
    plan = RuntimeCore._focused_saved_graph_plan(runtime, result, [], "解释计算过程")
    assert plan.jobs[0].pseudo_code == raw and plan.focused_view == ("核验逻辑", "return 1")
    assert result["ir_file"] in plan.tree_scope
    assert RuntimeCore._focused_saved_graph_plan(runtime, result, [], "查看原始框图") is None
    monkeypatch.setattr("lv_trans.agent.runtime.analysis_logic", lambda p, text: ("解析原文", text))
    assert RuntimeCore._focused_saved_graph_plan(runtime, result, [], "解释计算过程") is None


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


@pytest.mark.parametrize("tool", ["inspect_vi_batch", "inspect_vi_folder"])
def test_saved_graph_batch_uses_representation_on_each_result(monkeypatch, tool):
    config = EffectiveRunConfig(agent_fields={"max_agent_rounds": 1}, api_key="test-key")
    client = AgentRuntime(ModelSettings(api_key="test-key"), run_configuration=config)
    report = batch_report(7)
    report["tool"] = tool
    sources = {}
    for item in report["results"]:
        path = item["vi_path"]
        item["representation"] = "saved-graph-ir-json"
        sources[path] = json.dumps({"representation": "saved-graph-ir-json", "ir": {"vi_path": path}})
    client.host = SimpleNamespace(materials=SimpleNamespace(read=lambda p: SimpleNamespace(pseudo=sources[p])),
                                  analysis_state=SimpleNamespace(begin=lambda paths: None, accepts=sources.__contains__))
    sent = []
    replay(monkeypatch, [Response({"role": "assistant", "content": "Combined"})], sent)
    result = "".join(client._stream_batch_reports([report], "整理调用关系", threading.Event(), None))
    assert "7 个提交了完整逻辑文本或原文" in result and len(sent) == 1
    assert all(path in sent[0]["messages"][-1]["content"] for path in sources)


def test_batch_transport_keeps_entire_latest_request_including_middle_and_tail(monkeypatch):
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    request = 'Start' + 'x' * 2100 + 'Critical middle requirement' + 'x' * 2100 + 'Tail constraint'
    captured = []
    replay(monkeypatch, [Response({'role': 'assistant', 'content': 'Batch answer'})], captured)
    text = ''.join(client._stream_batch_reports([batch_report()], request, threading.Event(), None))
    assert 'Batch answer' in text and len(captured) == 1
    assert request in captured[0]['messages'][-1]['content']


@pytest.mark.parametrize('all_failed', [False, True])
def test_saved_graph_conversion_summarizes_closure_in_one_bounded_model_turn(monkeypatch, all_failed):
    config = EffectiveRunConfig(agent_fields={'max_agent_rounds': 1}, api_key='test-key')
    client = AgentRuntime(ModelSettings(api_key='test-key'), run_configuration=config)
    report = {'tool': 'convert_vi_batch', 'representation': 'saved-graph-ir',
              'ok': False, 'total_files': 35, 'processed_files': 156,
              'succeeded': 0, 'degraded_files': 0 if all_failed else 155, 'failed': 156 if all_failed else 1,
              'shared_sdk': {'loaded': 156, 'used': 154}, 'results': [
                  {'vi_path': 'D:/approved{}.vi'.format(i), 'ok': i != 155 and not all_failed,
                   'degraded': i != 155 and not all_failed, 'syntax_ok': i != 155 and not all_failed,
                   'requested_target_status': 'not_verified' if i != 155 and not all_failed else 'failed',
                   'error_codes': [] if i != 155 and not all_failed else ['GRAPH_DEPENDENCY_FAILED'],
                   'generated_source': 'excluded large generated body'} for i in range(156)]}
    captured = []
    replay(monkeypatch, [Response({'role': 'assistant', 'content': 'Candidate summary'})], captured)
    text = ''.join(client._stream_batch_reports([report], 'Convert approved VIs to Python',
                                               threading.Event(), None))
    assert text == 'Candidate summary' and len(captured) == 1
    prompt = captured[0]['messages'][-1]['content']
    assert 'approved155.vi' in prompt and 'GRAPH_DEPENDENCY_FAILED' in prompt
    assert ('not_verified' in prompt) is not all_failed
    assert '"total_files": 35' in prompt
    assert '"used": 154' in prompt and 'excluded large generated body' not in prompt
    assert 'pseudo_chars=0' not in prompt
    if all_failed:
        assert client.termination.reason == TerminationReason.FAILED
    else:
        assert client.termination is None


def test_batch_request_overflow_fails_before_actual_http(monkeypatch):
    from lv_trans.agent.context import ContextBudgetExceeded
    client = AgentRuntime(ModelSettings(api_key='test-key', max_input_chars=16000))
    with pytest.raises(ContextBudgetExceeded):
        list(client._stream_batch_reports([batch_report()], 'x' * 17000, threading.Event(), None))


@pytest.mark.parametrize('account,reason', [('model_call', TerminationReason.ROUND_BUDGET),
                                         ('http_attempt', TerminationReason.ROUND_BUDGET),
                                         ('context_chars', TerminationReason.CONTEXT_BUDGET)])
def test_task_budget_exhaustion_preserves_runtime_failure_reason(monkeypatch, account, reason):
    from dataclasses import replace
    from lv_trans.application.context import BudgetExceeded, ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import default_finite_budget_profile
    profile = default_finite_budget_profile()
    profile = (replace(profile, context_chars=1) if account == 'context_chars' else
               replace(profile, accounts=replace(profile.accounts, **{account: 0})))
    client = AgentRuntime(ModelSettings(api_key='test-key'))
    client.bind_execution_context(ExecutionContext(TaskLedger('budget-diagnostic', finite_profile=profile)))
    captured = []
    replay(monkeypatch, [], captured)
    with pytest.raises(BudgetExceeded) as caught:
        list(client.agent_stream([{'role': 'user', 'content': 'Hello'}], threading.Event(), Registry()))
    assert caught.value.account == account and not captured
    assert client.termination.reason == reason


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


@pytest.mark.parametrize('name', ['inspect_vi', 'convert_vi', 'inspect_vi_folder',
                                 'read_vi_section', 'convert_vi_folder', 'inspect_vi_batch', 'convert_vi_batch'])
def test_catalog_capability_descriptions_match_facade_and_selection(name):
    canonical = {item['function']['name']: item for item in ToolCatalog.schemas()}
    facade = {item['function']['name']: item for item in DesktopToolRegistry.schemas()}
    description = canonical[name]['function']['description']
    assert facade[name] == canonical[name]
    assert '遇崩自动重启' not in description
    if name == 'read_vi_section':
        assert '不重新调用 COM' in description
    else:
        assert 'vi_advisor' in description
        assert '不自动重启或换绑' in description
    old = canonical[name]
    old['function']['description'] = '遇崩自动重启续跑'
    selected = ToolCatalog.select([old], target='c')
    assert old['function']['description'] == '遇崩自动重启续跑'
    assert {item['function']['name']: item for item in ToolCatalog.schemas()}[name]['function']['description'] == description
    if name.startswith('convert'):
        assert selected == []
        assert ToolCatalog.select([old], mode='plan', target='c') == []
    else:
        assert selected[0]['function']['description'] == description
        selected[0]['function']['description'] = 'modified by caller'
    assert ToolCatalog.select([old], allowed_tools=frozenset(), target='c') == []


def test_catalog_description_does_not_grant_unsupported_process_actions():
    registry = Registry()
    for name in ('restart_labview', 'force_cancel'):
        assert ToolCatalog.select([{'function': {'name': name}}], target='c') == []
        with pytest.raises(ValueError, match='Unknown tool'):
            ToolDispatcher(registry).execute(name, {})
    with pytest.raises(ValueError, match='Unknown or missing'):
        ToolDispatcher(registry).execute('inspect_vi_batch', {'vi_paths': ['D:/x.vi'], 'allow_process_restart': True})
    assert registry.executed == []


class ByteResponse(Response):
    """HTTP-sized reads, including short reads and deterministic read-time races."""

    def __init__(self, body, *, short_read=None, content_length=None, on_read=None):
        super().__init__()
        self.body = body
        self.short_read = short_read
        self.on_read = on_read
        self.read_sizes = []
        if content_length is not None:
            self.headers['Content-Length'] = content_length

    def read(self, size=-1):
        self.read_sizes.append(size)
        if self.on_read is not None:
            self.on_read(self)
        if self.short_read is not None and size >= 0:
            size = min(size, self.short_read)
        return super().read(size)


def bounded_response_body(protocol='openai', text='reply', padding=''):
    if protocol == 'anthropic':
        body = {'content': [{'type': 'text', 'text': text}],
                'usage': {'input_tokens': 3, 'output_tokens': 2}}
    else:
        body = {'choices': [{'message': {'role': 'assistant', 'content': text},
                             'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5}}
    body['extra'] = padding
    return json.dumps(body, ensure_ascii=False).encode('utf-8')


def bounded_request(monkeypatch, kind, response, protocol='openai', *, stop=None):
    from lv_trans.ai.client import AiClient, AiConfig

    requests = []
    replay(monkeypatch, [response], requests)
    if kind == 'ai':
        client = AiClient(AiConfig(enabled=True, api_key='test-token', api_protocol=protocol))
        invoke = lambda: client.chat('system', 'user')
    else:
        client = ProviderTransport(ModelSettings(api_key='test-token', api_protocol=protocol))
        invoke = lambda: ''.join(client._stream_turn(
            [{'role': 'user', 'content': 'hello'}], stop or threading.Event()))
    return client, invoke, requests


def response_budget(monkeypatch, size):
    # raising=False allows red tests to exercise the old unbounded implementation.
    for module in ('lv_trans.ai.client', 'lv_trans.llm.transport'):
        monkeypatch.setattr(module + '._MAX_RESPONSE_BYTES', size, raising=False)


@pytest.mark.parametrize('kind', ['ai', 'provider'])
@pytest.mark.parametrize('protocol', ['openai', 'anthropic'])
@pytest.mark.parametrize('spare', [0, 1])
def test_nonstream_byte_boundary_accepts_complete_short_reads(monkeypatch, kind, protocol, spare):
    body = bounded_response_body(protocol, text='reply\u4e2d')
    response_budget(monkeypatch, len(body) + spare)
    response = ByteResponse(body, short_read=1, content_length='999999999')
    client, invoke, requests = bounded_request(monkeypatch, kind, response, protocol)
    assert invoke() == 'reply\u4e2d'
    assert len(requests) == 1 and response.closed
    assert response.offset == len(body) and all(size > 0 for size in response.read_sizes)
    assert len(response.read_sizes) == len(body) + 1  # Includes EOF after the exact limit.
    if kind == 'ai':
        assert (client.call_count, client.fail_count, client.success_count) == (1, 0, 1)
    else:
        assert client.last_usage.total_tokens == 5 and client.resource_observation().active_responses == 0


@pytest.mark.parametrize('kind', ['ai', 'provider'])
@pytest.mark.parametrize('protocol', ['openai', 'anthropic'])
@pytest.mark.parametrize('declared', [None, '0', '1', '999999999'])
def test_nonstream_oversize_is_failure_before_parsing(monkeypatch, kind, protocol, declared):
    body = bounded_response_body(protocol, padding='PRIVATE_BODY' * 50)
    limit = len(body) - 1
    response_budget(monkeypatch, limit)
    response = ByteResponse(body, short_read=13, content_length=declared)
    client, invoke, requests = bounded_request(monkeypatch, kind, response, protocol)
    if kind == 'provider':
        client.last_usage = SimpleNamespace(total_tokens=999)
    with pytest.raises(RuntimeError, match='response exceeds') as error:
        invoke()
    assert 'PRIVATE_BODY' not in str(error.value)
    assert str(limit) in str(error.value)
    assert response.offset == limit + 1 and response.closed and len(requests) == 1
    if kind == 'ai':
        assert (client.call_count, client.fail_count, client.success_count) == (1, 1, 0)
        with pytest.raises(RuntimeError, match='response exceeds'):
            replay(monkeypatch, [ByteResponse(body)])
            client.chat_json('system', 'user')
        assert (client.call_count, client.fail_count, client.success_count) == (2, 2, 0)
    else:
        assert client.last_usage is None and client.resource_observation().active_responses == 0


@pytest.mark.parametrize('kind', ['ai', 'provider'])
@pytest.mark.parametrize('extra', [0, 1])
def test_nonstream_real_default_limit_and_chunk_budget(monkeypatch, kind, extra):
    import lv_trans.ai.client as ai_module
    import lv_trans.llm.transport as transport_module

    limit = 16 * 1024 * 1024
    assert ai_module._MAX_RESPONSE_BYTES == transport_module._MAX_RESPONSE_BYTES == limit
    body = bounded_response_body()
    body += b' ' * (limit - len(body) + extra)
    response = ByteResponse(body)
    client, invoke, requests = bounded_request(monkeypatch, kind, response)
    if extra:
        with pytest.raises(RuntimeError, match='response exceeds'):
            invoke()
    else:
        assert invoke() == 'reply'
    assert response.offset == limit + extra and response.closed and len(requests) == 1
    assert response.read_sizes == [64 * 1024] * 256 + [1]


@pytest.mark.parametrize('kind', ['ai', 'provider'])
@pytest.mark.parametrize('body,error,ai_wrapped', [
    (b'', json.JSONDecodeError, 1), (b'{bad', json.JSONDecodeError, 1),
    (b'\xff', UnicodeDecodeError, 0), (b'[]', TypeError, 0)])
def test_nonstream_existing_decode_failures_remain_explicit(monkeypatch, kind, body, error, ai_wrapped):
    response = ByteResponse(body)
    client, invoke, requests = bounded_request(monkeypatch, kind, response)
    expected = RuntimeError if kind == 'ai' and ai_wrapped else error
    if kind == 'provider' and body == b'[]':
        expected = AttributeError
    with pytest.raises(expected):
        invoke()
    assert response.closed and len(requests) == 1
    if kind == 'ai':
        assert (client.call_count, client.fail_count, client.success_count) == (1, 1, 0)
    else:
        assert client.last_usage is None and client.resource_observation().active_responses == 0


@pytest.mark.parametrize('kind', ['ai', 'provider'])
@pytest.mark.parametrize('error', [TimeoutError, ConnectionResetError])
def test_nonstream_read_failure_never_reopens(monkeypatch, kind, error):
    def fail(response):
        raise error('synthetic read failure')

    response = ByteResponse(b'', on_read=fail)
    client, invoke, requests = bounded_request(monkeypatch, kind, response)
    expected = error if kind == 'ai' and error is ConnectionResetError else RuntimeError
    with pytest.raises(expected):
        invoke()
    assert len(requests) == 1 and response.closed
    if kind == 'ai':
        assert (client.call_count, client.fail_count, client.success_count) == (
            1, 1, 0)
    else:
        assert client.last_usage is None and client.resource_observation().active_responses == 0


@pytest.mark.parametrize('signal', ['external', 'scope'])
@pytest.mark.parametrize('outcome', ['eof', 'oversize', 'invalid_utf8', 'exception'])
def test_nonstream_cancel_during_read_takes_precedence(monkeypatch, signal, outcome):
    from lv_trans.llm.protocol import _RequestCanceled

    external, scoped = threading.Event(), threading.Event()
    body = {'eof': b'', 'oversize': b'X' * 100, 'invalid_utf8': b'\xff', 'exception': b''}[outcome]
    response_budget(monkeypatch, 10)
    def cancel_during_read(response):
        assert id(response) in client.resource_observation().response_ids
        (external if signal == 'external' else scoped).set()
        if outcome == 'exception':
            raise ValueError('closed while reading')
    response = ByteResponse(body, on_read=cancel_during_read)
    client, invoke, requests = bounded_request(monkeypatch, 'provider', response, stop=external)
    client.scope = SimpleNamespace(event=scoped, cancel=scoped.set)
    with pytest.raises(_RequestCanceled):
        invoke()
    assert response.closed and len(requests) == 1
    assert client.last_usage is None and client.resource_observation().active_responses == 0


def test_nonstream_stop_after_open_prevents_read(monkeypatch):
    from lv_trans.llm.protocol import _RequestCanceled

    stop = threading.Event()
    class CanceledResponse(ByteResponse):
        def __enter__(self):
            stop.set()
            return self
    response = CanceledResponse(b'')
    client, invoke, requests = bounded_request(monkeypatch, 'provider', response, stop=stop)
    with pytest.raises(_RequestCanceled):
        invoke()
    assert response.read_sizes == [] and response.closed and len(requests) == 1
    assert client.resource_observation().active_responses == 0


def test_nonstream_open_transient_retry_is_preserved(monkeypatch):
    response = ByteResponse(bounded_response_body())
    client = ProviderTransport(ModelSettings(api_key='test-key', max_retries=1))
    attempts = []
    def opened(*args):
        attempts.append(True)
        if len(attempts) == 1:
            raise TimeoutError('synthetic open timeout')
        return response
    monkeypatch.setattr(client, '_open_response', opened)
    clock = iter(range(10))
    monkeypatch.setattr('lv_trans.llm.transport.time.monotonic', lambda: next(clock))
    assert ''.join(client._stream_turn([], threading.Event())) == 'reply'
    assert len(attempts) == 2 and response.closed


def test_sse_path_does_not_use_nonstream_budget(monkeypatch):
    response_budget(monkeypatch, 1)
    response = Response(events=[{'choices': [{'delta': {'content': 'SSE remains separate'}}]}])
    client, invoke, requests = bounded_request(monkeypatch, 'provider', response)
    assert invoke() == 'SSE remains separate'
    assert len(requests) == 1 and response.closed


@pytest.mark.parametrize('kind', ['ai', 'provider'])
@pytest.mark.parametrize('protocol', ['openai', 'anthropic'])
def test_nonstream_typical_large_wire_fixture_fits_budget(monkeypatch, kind, protocol):
    # Escaped JSON deliberately costs more wire bytes than the visible character count.
    text = '\u4e2d' * 60000
    body = json.loads(bounded_response_body(protocol, text=text, padding='x' * 100000))
    body['reasoning_content'] = text
    wire = json.dumps(body, ensure_ascii=True).encode('ascii')
    assert len(wire) < 2 * 1024 * 1024
    response = ByteResponse(wire)
    client, invoke, requests = bounded_request(monkeypatch, kind, response, protocol)
    assert invoke() == text
    assert len(requests) == 1 and response.closed



def test_nonstream_cancel_closes_blocked_read(monkeypatch):
    from lv_trans.llm.protocol import _RequestCanceled

    reading, released, canceled = threading.Event(), threading.Event(), threading.Event()
    class BlockingResponse(ByteResponse):
        def read(self, size=-1):
            reading.set()
            assert released.wait(3), 'Cancel did not close the active response'
            raise ValueError('synthetic closed response')

        def close(self):
            super().close()
            released.set()

    response = BlockingResponse(b'')
    client, invoke, requests = bounded_request(monkeypatch, 'provider', response)
    client.scope = SimpleNamespace(event=canceled, cancel=canceled.set)
    failures = []
    def run():
        try:
            invoke()
        except Exception as exc:
            failures.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert reading.wait(2)
        client.cancel()
    finally:
        released.set()
        worker.join(3)
    assert not worker.is_alive() and len(failures) == 1
    assert isinstance(failures[0], _RequestCanceled)
    assert response.closed and len(requests) == 1
    assert client.last_usage is None and client.resource_observation().active_responses == 0


def test_nonstream_oversize_never_executes_tools_or_falls_back(monkeypatch):
    response_budget(monkeypatch, 32)
    response = Response(tool_message())
    requests, reasoning = [], []
    replay(monkeypatch, [response], requests)
    client, registry = AgentRuntime(ModelSettings(api_key='test-token')), Registry()
    with pytest.raises(RuntimeError, match='response exceeds'):
        list(client.agent_stream([{'role': 'user', 'content': 'hello'}], threading.Event(),
                                 registry, on_reasoning=reasoning.append))
    assert client.termination.reason == TerminationReason.FAILED
    assert not registry.executed and reasoning == [] and len(requests) == 1
    assert response.closed and client.transport.last_usage is None


def test_ai_content_json_fallback_is_distinct_from_wire_failure(monkeypatch):
    response = ByteResponse(bounded_response_body(text='not JSON'))
    client, invoke, requests = bounded_request(monkeypatch, 'ai', response)
    assert client.chat_json('system', 'user') == {}
    assert (client.call_count, client.fail_count, client.success_count) == (1, 0, 1)
    assert len(requests) == 1 and response.closed


def conversion_turn():
    from lv_trans.ai.client import AiConfig
    from lv_trans.llm.conversion_profile import ConversionExecution, ConversionProfile
    from lv_trans.llm.gateway import CompatibilityProfile, ModelGateway, ModelRequest

    execution = ConversionExecution(ConversionProfile(AiConfig(enabled=True, api_key='test-token')),
        'system', 'user', None, limit=1024, chunk_size=128)
    return ModelGateway().open_turn(ModelRequest(CompatibilityProfile.CONVERSION_CHAT_V1, execution))


@pytest.mark.parametrize('profile', ['conversion', 'chat'])
def test_gateway_pre_cancel_never_opens_http(monkeypatch, profile):
    from lv_trans.llm.protocol import _RequestCanceled

    turn = (conversion_turn() if profile == 'conversion' else
            ProviderTransport(ModelSettings(api_key='test-token')).open_turn([], threading.Event()))
    turn.request_cancel()
    with pytest.raises(_RequestCanceled):
        list(turn.events())
    assert turn.result().status == 'canceled'
    assert turn.resource_observation().released


def test_gateway_argument_binding_failure_has_terminal_result():
    turn = ProviderTransport(ModelSettings(api_key='test-token')).open_turn(
        [], threading.Event(), unknown_argument=True)
    with pytest.raises(TypeError, match='unknown_argument'):
        list(turn.events())
    assert turn.result().status == 'failed' and turn.result().safe_diagnostic == 'TypeError'
    assert turn.resource_observation().released


@pytest.mark.parametrize('profile', ['conversion', 'chat'])
def test_gateway_execution_cannot_be_rebound_to_another_turn(profile):
    from lv_trans.llm.gateway import ModelGateway, ModelRequest
    first = (conversion_turn() if profile == 'conversion' else
             ProviderTransport(ModelSettings(api_key='test-token')).open_turn([], threading.Event()))
    with pytest.raises(RuntimeError, match='already bound'):
        ModelGateway().open_turn(ModelRequest(first.request.profile, first.request.execution))
    first.request_cancel()
    from lv_trans.llm.protocol import _RequestCanceled
    with pytest.raises(_RequestCanceled):
        list(first.events())
    assert first.result().status == 'canceled' and first.resource_observation().released


@pytest.mark.parametrize('mode', ['sync', 'async'])
def test_session_cancel_from_attempt_ledger_prevents_actual_send(mode):
    from lv_trans.llm.http_session import HttpSession
    from lv_trans.llm.protocol import _RequestCanceled

    stop = threading.Event()
    ledger = SimpleNamespace(record_model_attempt=stop.set)
    session = HttpSession()
    with pytest.raises(_RequestCanceled):
        if mode == 'sync':
            session.open_sync(object(), timeout=1, stop_event=stop, ledger=ledger)
        else:
            session.open_async(object(), stop, timeout=1, ledger=ledger)
    assert session.observation().released


@pytest.mark.parametrize('close_fails', [False, True])
def test_cancel_tracks_late_http_error_until_worker_and_handle_exit(monkeypatch, close_fails):
    from lv_trans.llm.protocol import _RequestCanceled

    started, proceed, consumed = threading.Event(), threading.Event(), threading.Event()
    stream = BytesIO(b'synthetic HTTP error')
    class LateError(urllib.error.HTTPError):
        fail_close = close_fails
        def close(self):
            if self.fail_close:
                raise OSError('synthetic close failure')
            super().close()
    error = LateError('https://example.invalid', 503, 'unavailable', {}, stream)
    def opened(*args, **kwargs):
        started.set()
        assert proceed.wait(3)
        raise error
    monkeypatch.setattr('urllib.request.urlopen', opened)
    client = ProviderTransport(ModelSettings(api_key='test-token', max_retries=0))
    turn = client.open_turn([], threading.Event())
    failures = []
    def consume():
        try:
            list(turn.events())
        except BaseException as exc:
            failures.append(exc)
        finally:
            consumed.set()
    caller = threading.Thread(target=consume)
    caller.start()
    try:
        assert started.wait(2)
        turn.request_cancel()
        assert consumed.wait(2)
        observed = turn.resource_observation()
        assert observed.request_completed and observed.pending_openers == 1
        assert not observed.released and isinstance(failures[0], _RequestCanceled)
        proceed.set()
        for _ in range(300):
            if turn.resource_observation().pending_openers == 0:
                break
            threading.Event().wait(0.01)
        observed = turn.resource_observation()
        assert observed.pending_openers == 0 and observed.request_completed
        assert stream.closed is (not close_fails)
        assert observed.released is (not close_fails)
        if close_fails:
            assert id(error) in observed.response_ids
            error.fail_close = False
            turn.request_cancel()
            assert stream.closed and turn.resource_observation().released
    finally:
        proceed.set()
        error.fail_close = False
        error.close()
        caller.join(3)
    assert not caller.is_alive()


def test_cancel_closes_owned_http_error_while_error_body_is_blocked(monkeypatch):
    started, released = threading.Event(), threading.Event()
    class BlockingErrorBody(BytesIO):
        def read(self, size=-1):
            started.set()
            assert released.wait(3)
            raise ValueError('synthetic closed error body')
        def close(self):
            super().close()
            released.set()
    body = BlockingErrorBody(b'synthetic error')
    error = urllib.error.HTTPError('https://example.invalid', 400, 'bad request', {}, body)
    def opened(*args, **kwargs):
        raise error
    monkeypatch.setattr('urllib.request.urlopen', opened)
    turn = ProviderTransport(ModelSettings(api_key='test-token', max_retries=0)).open_turn(
        [], threading.Event())
    failures = []
    def consume():
        try:
            list(turn.events())
        except BaseException as exc:
            failures.append(exc)
    caller = threading.Thread(target=consume)
    caller.start()
    try:
        assert started.wait(2)
        assert id(error) in turn.resource_observation().response_ids
        assert not turn.resource_observation().request_completed
        turn.request_cancel()
        assert body.closed and released.is_set()
        caller.join(3)
        assert not caller.is_alive() and len(failures) == 1
        assert turn.result().status == 'canceled' and turn.resource_observation().released
    finally:
        released.set()
        caller.join(3)
        body.close()


def test_gateway_close_failure_still_finishes_request_and_retains_handle(monkeypatch):
    class FailingExit(Response):
        def __exit__(self, *args):
            raise OSError('synthetic exit failure')
    response = FailingExit(events=[{'choices': [{'delta': {'content': 'first'}}]}])
    replay(monkeypatch, [response], [])
    client = ProviderTransport(ModelSettings(api_key='test-token'))
    turn = client.open_turn([], threading.Event())
    events = turn.events()
    with pytest.raises(RuntimeError, match='only after'):
        turn.result()
    assert next(events).text == 'first'
    with pytest.raises(OSError, match='exit failure'):
        events.close()
    assert turn.result().status == 'failed'
    assert turn.result().safe_diagnostic == 'OSError'
    observed = turn.resource_observation()
    assert observed.request_completed and observed.pending_openers == 0
    assert not observed.released and id(response) in observed.response_ids
    turn.request_cancel()
    assert response.closed and turn.resource_observation().released


@pytest.mark.parametrize('close_fails', [False, True])
@pytest.mark.parametrize('legacy_hook', [False, True])
def test_gateway_enter_failure_closes_or_retains_owned_handle(monkeypatch, close_fails, legacy_hook):
    class FailingEnter(Response):
        def __enter__(self):
            raise ValueError('synthetic enter failure')
        def close(self):
            if close_fails:
                raise OSError('synthetic close failure')
            super().close()
    response = FailingEnter({'content': 'unused'})
    replay(monkeypatch, [response], [])
    client = ProviderTransport(ModelSettings(api_key='test-token'))
    if legacy_hook:
        monkeypatch.setattr(client, '_open_response', lambda *args: response)
    turn = client.open_turn([], threading.Event())
    with pytest.raises(ValueError, match='enter failure'):
        list(turn.events())
    assert turn.result().safe_diagnostic == 'ValueError'
    observed = turn.resource_observation()
    assert observed.request_completed and observed.pending_openers == 0
    assert observed.released is (not close_fails)
    assert observed.active_responses == int(close_fails)


def test_gateway_captures_wire_data_but_keeps_live_reasoning_callback(monkeypatch):
    settings = ModelSettings(api_key='test-token', model='captured-model')
    messages = [{'role': 'user', 'content': 'captured-input'}]
    tools = [{'type': 'function', 'function': {'name': 'captured-tool',
             'parameters': {'type': 'object', 'properties': {'x': {'type': 'string'}}}}}]
    requests, reasoning = [], []
    replay(monkeypatch, [Response(events=[{'choices': [{'delta': {
        'content': 'reply', 'reasoning_content': 'reason'}}]}])], requests)
    client = ProviderTransport(settings)
    turn = client.open_turn(messages, threading.Event(), tools=tools, on_reasoning=reasoning.append)
    settings.model = 'changed-model'
    messages[0]['content'] = 'changed-input'
    tools[0]['function']['name'] = 'changed-tool'
    tools[0]['function']['parameters']['properties']['x']['type'] = 'number'
    events = list(turn.events())
    payload = requests[0]
    assert payload['model'] == 'captured-model'
    assert [message['content'] for message in payload['messages']
            if message['role'] == 'user'] == ['captured-input']
    assert payload['tools'][0]['function']['name'] == 'captured-tool'
    assert payload['tools'][0]['function']['parameters']['properties']['x']['type'] == 'string'
    assert reasoning == ['reason'] and [event.kind for event in events] == ['reasoning', 'content']
    assert turn.result().status == 'succeeded' and turn.resource_observation().released


@pytest.mark.parametrize("kind", ["provider", "ai"])
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_context_total_refuses_second_actual_turn_before_http(monkeypatch, kind, protocol):
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded
    from lv_trans.contracts.budgets import default_finite_budget_profile, estimate_context_chars
    from lv_trans.llm.message_context import compact_messages
    response = ByteResponse(bounded_response_body(protocol))
    client, invoke, requests = bounded_request(monkeypatch, kind, response, protocol)
    if kind == "ai":
        messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "user"}]
    else:
        messages = compact_messages([
            {"role": "system", "content": client.settings.system_prompt},
            {"role": "user", "content": "hello"}], client.settings.max_input_chars)
    amount = estimate_context_chars(messages)
    context = ExecutionContext(TaskLedger("shared-model-context", finite_profile=replace(
        default_finite_budget_profile(), context_chars=amount)))
    client.gateway.bind_execution_context(context)
    assert invoke() == "reply"
    assert context.ledger.measurements()["context_chars"] == amount
    with pytest.raises(BudgetExceeded, match="context_chars"):
        invoke()
    if kind == "ai":
        assert client.fail_count == 1
    assert len(requests) == 1
    assert context.ledger.observation()["model_call"] == 2
    assert context.ledger.observation()["http_attempt"] == 1
    assert context.ledger.measurements()["context_chars"] == amount
    assert context.owner_resources.observation().active == 0


def test_actual_runtime_context_is_charged_once_and_successful_http_retry_does_not_recharge(monkeypatch):
    from lv_trans.contracts.budgets import estimate_context_chars
    client = AgentRuntime(ModelSettings(api_key="synthetic-only", max_retries=1))
    expected, opened = [], []
    original = client._prepare_context
    def prepare(messages, tools):
        result = original(messages, tools)
        expected.append(estimate_context_chars(*result))
        return result
    client.transport.context_preparer = prepare
    def opener(*args, **kwargs):
        opened.append(True)
        if len(opened) == 1:
            raise urllib.error.URLError(ConnectionResetError("fixture retry"))
        return Response({"role": "assistant", "content": "done"})
    monkeypatch.setattr("urllib.request.urlopen", opener)
    monkeypatch.setattr("lv_trans.llm.gateway_profiles.time.sleep", lambda unused: None)
    try:
        assert "".join(client.stream([{"role": "user", "content": "hello"}], threading.Event())) == "done"
        assert len(expected) == 1 and len(opened) == 2
        assert client.execution_context.ledger.measurements()["context_chars"] == expected[0]
        counts = client.execution_context.ledger.observation()
        assert counts["model_call"] == 1 and counts["http_attempt"] == 2 and counts["resource"] == 0
    finally:
        client.close_scope()


def test_single_call_context_refuses_before_http_with_existing_request_api(monkeypatch):
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded
    from lv_trans.contracts.budgets import default_finite_budget_profile
    context = ExecutionContext(TaskLedger("single-context", finite_profile=replace(
        default_finite_budget_profile(), context_chars=1)))
    monkeypatch.setattr("lv_trans.llm.compatible_client.ExecutionContext", lambda **kwargs: context)
    opened = []
    replay(monkeypatch, [Response({"role": "assistant", "content": "unused"})], opened)
    client = SingleCallClient(profile=LLMProfile())
    with pytest.raises(BudgetExceeded, match="context_chars"):
        client.chat(LLMRequest(messages=[{"role": "user", "content": "hello"}], api_key="synthetic-only"))
    assert opened == []
    assert context.ledger.observation()["model_call"] == 1
    assert context.ledger.observation()["http_attempt"] == 0
    assert context.owner_resources.observation().active == 0


def test_nested_conversion_turn_cannot_borrow_chat_preparation_credit(monkeypatch):
    from dataclasses import replace
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import default_finite_budget_profile, estimate_context_chars
    profile = default_finite_budget_profile()
    context = ExecutionContext(TaskLedger("nested-context-turns", finite_profile=replace(
        profile, accounts=replace(profile.accounts, resource=2))))
    inner = AiClient(AiConfig(enabled=True, api_key="synthetic-only"))
    inner.gateway.bind_execution_context(context)
    outer = ProviderTransport(ModelSettings(api_key="synthetic-only"))
    outer.gateway.bind_execution_context(context)
    requests, expected = [], []
    replay(monkeypatch, [ByteResponse(bounded_response_body()),
                         Response({"role": "assistant", "content": "outer"})], requests)
    def prepare(messages, tools):
        expected.append(estimate_context_chars(messages, tools))
        context.measure_context(expected[-1])
        assert inner.chat("system", "inner") == "reply"
        return messages, tools
    outer.context_preparer = prepare
    assert "".join(outer._stream_turn([
        {"role": "user", "content": "outer"}], threading.Event())) == "outer"
    inner_amount = estimate_context_chars([
        {"role": "system", "content": "system"}, {"role": "user", "content": "inner"}])
    assert len(expected) == 1 and len(requests) == 2
    assert context.ledger.measurements()["context_chars"] == expected[0] + inner_amount
    counts = context.ledger.observation()
    assert counts["model_call"] == counts["http_attempt"] == 2
    assert counts["resource"] == context.owner_resources.observation().active == 0


def _a10_lifecycle_turn(profile, *, session=None, max_retries=0, context=None):
    from lv_trans.ai.client import AiConfig
    from lv_trans.llm.conversion_profile import ConversionExecution, ConversionProfile
    from lv_trans.llm.gateway import CompatibilityProfile, ModelGateway, ModelRequest

    gateway = ModelGateway(session=session)
    if context is not None:
        gateway.bind_execution_context(context)
    if profile == 'conversion_chat_v1':
        execution = ConversionExecution(
            ConversionProfile(AiConfig(enabled=True, api_key='synthetic-only')),
            'system', 'user', None, limit=1024, chunk_size=128,
        )
        return gateway.open_turn(ModelRequest(CompatibilityProfile(profile), execution))
    transport = ProviderTransport(
        ModelSettings(api_key='synthetic-only', max_retries=max_retries),
        profile=CompatibilityProfile(profile),
    )
    transport.gateway = gateway
    return transport.open_turn([], threading.Event())


def _a10_join_openers(turn):
    session = turn.session
    with session._lock:
        workers = [worker for entries in session._openers.values()
                   for _, worker in entries if worker is not None]
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()


def _a10_consumer(turn):
    values, failures, done = [], [], threading.Event()

    def consume():
        try:
            values.extend(turn.events())
        except BaseException as error:
            failures.append(error)
        finally:
            done.set()

    caller = threading.Thread(target=consume)
    return caller, values, failures, done


@pytest.mark.parametrize('profile', [
    'chat_stream_v1', 'single_call_v1', 'conversion_chat_v1',
])
@pytest.mark.parametrize('close_fails', [False, True])
def test_a10_late_success_cancel_retains_physical_opening_owner(
    monkeypatch, profile, close_fails,
):
    from lv_trans.llm.protocol import _RequestCanceled

    entered, proceed = threading.Event(), threading.Event()

    class LateResponse(Response):
        fail_close = close_fails
        close_error = OSError('synthetic late close failure')

        def close(self):
            if self.fail_close:
                raise self.close_error
            super().close()

    response = LateResponse({'content': 'late'})
    calls = []

    def opener(*args, **kwargs):
        calls.append(True)
        entered.set()
        assert proceed.wait(3)
        return response

    monkeypatch.setattr('urllib.request.urlopen', opener)
    turn = _a10_lifecycle_turn(profile)
    caller, values, failures, done = _a10_consumer(turn)
    caller.start()
    try:
        assert entered.wait(2)
        turn.request_cancel()
        if profile == 'conversion_chat_v1':
            assert not done.is_set()
            assert not turn.resource_observation().request_completed
            with pytest.raises(RuntimeError, match='only after'):
                turn.result()
        else:
            assert done.wait(2)
            assert turn.resource_observation().request_completed
            assert len(failures) == 1 and isinstance(failures[0], _RequestCanceled)
        observed = turn.resource_observation()
        assert observed.pending_openers == 1 and not observed.released
        bank = turn.owner_resources.observation()
        assert bank.active == bank.pending == 1
        assert turn.execution_context.ledger.observation()['resource'] == 1
        proceed.set()
        caller.join(3)
        assert not caller.is_alive() and done.is_set()
        _a10_join_openers(turn)
        observed = turn.resource_observation()
        assert observed.request_completed and observed.pending_openers == 0
        assert observed.active_responses == int(close_fails)
        assert observed.released is (not close_fails)
        assert response.closed is (not close_fails)
        assert not values and len(failures) == 1
        if profile == 'conversion_chat_v1' and close_fails:
            assert failures[0] is response.close_error
        else:
            assert isinstance(failures[0], _RequestCanceled)
        assert turn.result().status == 'canceled' and len(calls) == 1
        bank = turn.owner_resources.observation()
        assert bank.active == bank.pending == int(close_fails)
        response.fail_close = False
        turn.request_cancel()
        turn.request_cancel()
        assert turn.resource_observation().released
        assert turn.owner_resources.observation().active == 0
        counts = turn.execution_context.ledger.observation()
        assert counts['resource'] == 0
        assert counts['model_call'] == counts['http_attempt'] == 1
    finally:
        proceed.set()
        response.fail_close = False
        turn.request_cancel()
        caller.join(3)
        _a10_join_openers(turn)
        assert not caller.is_alive()


@pytest.mark.parametrize('profile', [
    'chat_stream_v1', 'single_call_v1', 'conversion_chat_v1',
])
@pytest.mark.parametrize('close_fails', [False, True])
def test_a10_blocked_read_cancel_never_releases_unclosed_response(
    monkeypatch, profile, close_fails,
):
    from lv_trans.llm.protocol import _RequestCanceled

    reading, unblock = threading.Event(), threading.Event()

    class BlockingResponse(ByteResponse):
        fail_close = close_fails
        close_error = OSError('synthetic blocked close failure')

        def read(self, size=-1):
            reading.set()
            assert unblock.wait(3)
            if self.closed:
                raise ValueError('synthetic closed body')
            return super().read(size)

        def close(self):
            if self.fail_close:
                raise self.close_error
            super().close()
            unblock.set()

    response = BlockingResponse(bounded_response_body())
    calls = []
    replay(monkeypatch, [response], calls)
    turn = _a10_lifecycle_turn(profile)
    caller, values, failures, done = _a10_consumer(turn)
    caller.start()
    try:
        assert reading.wait(2)
        turn.request_cancel()
        if close_fails:
            observed = turn.resource_observation()
            assert not observed.request_completed and observed.active_responses == 1
            assert not observed.released and not done.is_set()
            bank = turn.owner_resources.observation()
            assert bank.active == bank.pending == 1
            assert turn.execution_context.ledger.observation()['resource'] == 1
            unblock.set()
        assert done.wait(2)
        caller.join(2)
        _a10_join_openers(turn)
        assert not caller.is_alive() and not values and len(failures) == 1
        if close_fails:
            assert failures[0] is response.close_error
        else:
            assert isinstance(failures[0], _RequestCanceled)
        assert turn.result().status == 'canceled' and len(calls) == 1
        observed = turn.resource_observation()
        assert observed.request_completed and observed.pending_openers == 0
        assert observed.active_responses == int(close_fails)
        assert observed.released is (not close_fails)
        assert response.closed is (not close_fails)
        response.fail_close = False
        turn.request_cancel()
        turn.request_cancel()
        assert turn.resource_observation().released
        assert turn.owner_resources.observation().active == 0
        counts = turn.execution_context.ledger.observation()
        assert counts['resource'] == 0
        assert counts['model_call'] == counts['http_attempt'] == 1
    finally:
        unblock.set()
        response.fail_close = False
        turn.request_cancel()
        caller.join(3)
        _a10_join_openers(turn)
        assert not caller.is_alive()


@pytest.mark.parametrize('profiles', [
    ('chat_stream_v1', 'single_call_v1'),
    ('single_call_v1', 'conversion_chat_v1'),
    ('conversion_chat_v1', 'chat_stream_v1'),
])
def test_a10_shared_session_token_cancel_preserves_sibling(monkeypatch, profiles):
    from lv_trans.llm.http_session import HttpSession
    from lv_trans.llm.protocol import _RequestCanceled

    class BlockingResponse(ByteResponse):
        def __init__(self):
            super().__init__(bounded_response_body(text='sibling'))
            self.reading, self.unblock = threading.Event(), threading.Event()

        def read(self, size=-1):
            self.reading.set()
            assert self.unblock.wait(3)
            if self.closed:
                raise ValueError('synthetic closed response')
            return super().read(size)

        def close(self):
            super().close()
            self.unblock.set()

    responses, calls = [BlockingResponse(), BlockingResponse()], []
    replay(monkeypatch, list(responses), calls)
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import default_finite_budget_profile

    profile = default_finite_budget_profile()
    assert profile.accounts.resource == 1
    session = HttpSession()
    context = ExecutionContext(TaskLedger('a10-explicit-concurrent-fixture', finite_profile=replace(
        profile, accounts=replace(profile.accounts, resource=2))),
        owner_resources=session.owner_resources)
    turns = [_a10_lifecycle_turn(profile, session=session, context=context.child())
             for profile in profiles]
    consumers = [_a10_consumer(turn) for turn in turns]
    try:
        for response, consumer in zip(responses, consumers):
            consumer[0].start()
            assert response.reading.wait(2)
        assert session.owner_resources.observation().active == 2
        turns[0].request_cancel()
        assert consumers[0][3].wait(2)
        consumers[0][0].join(2)
        _a10_join_openers(turns[0])
        assert turns[0].result().status == 'canceled'
        assert len(consumers[0][2]) == 1 and not consumers[0][1]
        assert isinstance(consumers[0][2][0], _RequestCanceled)
        assert responses[0].closed and turns[0].resource_observation().released
        assert not responses[1].closed and not consumers[1][3].is_set()
        assert not turns[1].is_canceled()
        assert turns[1].resource_observation().active_responses == 1
        assert session.owner_resources.observation().active == 1
        turns[0].request_cancel()
        assert not responses[1].closed
        responses[1].unblock.set()
        assert consumers[1][3].wait(2)
        consumers[1][0].join(2)
        _a10_join_openers(turns[1])
        assert not consumers[1][2]
        result = turns[1].result()
        assert result.status == 'succeeded'
        text = result.raw_value if profiles[1] == 'conversion_chat_v1' else result.assistant['content']
        assert text == 'sibling' and responses[1].closed
        assert turns[1].resource_observation().released
        assert session.owner_resources.observation().active == 0 and len(calls) == 2
        for turn in turns:
            counts = turn.execution_context.ledger.observation()
            assert counts['resource'] == 0
            assert counts['model_call'] == counts['http_attempt'] == 2
    finally:
        for turn, response, consumer in zip(turns, responses, consumers):
            response.unblock.set()
            turn.request_cancel()
            if consumer[0].ident is not None:
                consumer[0].join(3)
                assert not consumer[0].is_alive()
            _a10_join_openers(turn)


@pytest.mark.parametrize('profile', ['chat_stream_v1', 'single_call_v1'])
@pytest.mark.parametrize('cancel_backoff', [False, True])
def test_a10_chat_retry_and_backoff_cancel_keep_attempt_policy(
    monkeypatch, profile, cancel_backoff,
):
    from lv_trans.llm.protocol import _RequestCanceled

    turn = _a10_lifecycle_turn(profile, max_retries=2)
    calls, ticks = [], [0.0]

    def opener(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise urllib.error.URLError(ConnectionResetError('synthetic reset'))
        return Response({'content': 'retried'})

    def monotonic():
        ticks[0] += 0.1
        return ticks[0]

    def sleep(delay):
        if cancel_backoff:
            turn.request_cancel()

    monkeypatch.setattr('urllib.request.urlopen', opener)
    monkeypatch.setattr('lv_trans.llm.gateway_profiles.time',
                        SimpleNamespace(monotonic=monotonic, sleep=sleep))
    if cancel_backoff:
        with pytest.raises(_RequestCanceled):
            list(turn.events())
        assert turn.result().status == 'canceled'
    else:
        list(turn.events())
        assert turn.result().status == 'succeeded'
        assert turn.result().assistant['content'] == 'retried'
    _a10_join_openers(turn)
    assert len(calls) == (1 if cancel_backoff else 2)
    assert turn.resource_observation().released
    assert turn.owner_resources.observation().active == 0
    counts = turn.execution_context.ledger.observation()
    assert counts['model_call'] == 1 and counts['http_attempt'] == len(calls)
    assert counts['resource'] == 0


def test_a10_conversion_public_failure_does_not_retry(monkeypatch):
    from lv_trans.ai.client import AiClient, AiConfig

    client = AiClient(AiConfig(enabled=True, api_key='synthetic-only'))
    calls, turns = [], []
    original = client.gateway.open_turn
    marker = urllib.error.URLError(ConnectionResetError('synthetic reset'))

    def capture(*args, **kwargs):
        turn = original(*args, **kwargs)
        turns.append(turn)
        return turn

    def opener(*args, **kwargs):
        calls.append(True)
        raise marker

    monkeypatch.setattr(client.gateway, 'open_turn', capture)
    monkeypatch.setattr('urllib.request.urlopen', opener)
    with pytest.raises(RuntimeError) as retained:
        client.chat('system', 'user')
    assert retained.value.__cause__ is marker
    assert client.call_count == client.fail_count == len(calls) == len(turns) == 1
    assert client.success_count == 0 and turns[0].result().status == 'failed'
    assert turns[0].resource_observation().released
    assert turns[0].owner_resources.observation().active == 0
    counts = turns[0].execution_context.ledger.observation()
    assert counts['model_call'] == counts['http_attempt'] == 1 and counts['resource'] == 0


def test_tool_definition_freezes_input_and_schema_nested_mutations_are_detached():
    from dataclasses import FrozenInstanceError
    from lv_trans.agent.tool_definitions import ToolDefinition

    parameters = {
        'type': 'object',
        'properties': {'target': {'type': 'string', 'enum': ['python', 'c']}},
        'required': ['target'],
        'additionalProperties': False,
    }
    definition = ToolDefinition(
        name='fixture', description='fixture', parameters=parameters,
        writes_code=True, uses_com=False, path_kind='vi', recent_operation=None,
        refreshes_subvi=False, artifact_role=None, handler_key='_fixture', version='1', skill_order=0,
    )
    parameters['properties']['target']['enum'].clear()
    parameters['required'].append('injected')
    assert definition.parameters['properties']['target']['enum'] == ('python', 'c')
    assert definition.parameters['required'] == ('target',)
    with pytest.raises(FrozenInstanceError):
        definition.writes_code = False
    with pytest.raises(TypeError):
        definition.parameters['properties']['target']['type'] = 'integer'
    with pytest.raises(TypeError):
        definition.parameters['properties']['target']['enum'][0] = 'injected'

    schema = definition.schema()
    schema['function']['parameters']['properties']['target']['enum'].clear()
    schema['function']['parameters']['required'].append('injected')
    fresh = definition.schema()['function']['parameters']
    assert fresh['properties']['target']['enum'] == ['python', 'c']
    assert fresh['required'] == ['target']
    catalog = {item['function']['name']: item for item in ToolCatalog.schemas()}
    catalog['convert_vi']['function']['parameters']['properties']['target']['enum'].clear()
    catalog['convert_vi']['function']['parameters']['required'].append('injected')
    assert ToolCatalog.validate('convert_vi', {'vi_path': 'D:/fixture.vi', 'target': 'c'}) == {
        'vi_path': 'D:/fixture.vi', 'target': 'c',
    }
