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
from lv_trans.llm.protocol import AssistantTurn, MissingModelCredential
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



@pytest.mark.parametrize("url,protocol", [
    ("http://127.0.0.1:11434/v1", "openai"),
    ("http://localhost:11434/v1", "openai"),
    ("http://[::1]:11434/v1", "anthropic"),
])
def test_loopback_chat_without_key_opens_directly_without_credentials(monkeypatch, url, protocol):
    import urllib.request
    from lv_trans.llm.http_session import NoModelRedirect

    sent = []
    def build(*handlers):
        assert len(handlers) == 2
        assert isinstance(handlers[0], urllib.request.ProxyHandler) and handlers[0].proxies == {}
        assert isinstance(handlers[1], NoModelRedirect)
        assert handlers[1].redirect_request(None, None, 307, "", {}, "https://example.test") is None

        def open_direct(request, *, timeout):
            sent.append(request)
            if protocol == "anthropic":
                response = Response()
                response.body = json.dumps({"content": [{"type": "text", "text": "Local reply"}]}).encode()
                return response
            return Response({"role": "assistant", "content": "Local reply"})

        return SimpleNamespace(open=open_direct)

    monkeypatch.setattr("urllib.request.build_opener", build)
    client = AgentRuntime(ModelSettings(base_url=url, api_key="", api_protocol=protocol))
    assert "".join(client.stream([{"role": "user", "content": "Hello"}], threading.Event())) == "Local reply"
    request, = sent
    assert request.full_url == url + ("/messages" if protocol == "anthropic" else "/chat/completions")
    assert request.get_header("Authorization") is None
    assert request.get_header("X-api-key") is None
    assert request.get_header("Anthropic-version") == ("2023-06-01" if protocol == "anthropic" else None)


@pytest.mark.parametrize("url", ["https://provider.example/v1", "http://192.168.1.10:8080/v1",
                                 "http://localhost.example/v1"])
def test_non_loopback_chat_still_requires_key(url):
    client = AgentRuntime(ModelSettings(base_url=url, api_key=""))
    with pytest.raises(MissingModelCredential):
        list(client.stream([{"role": "user", "content": "Hello"}], threading.Event()))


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
    assert "输入来源 → 关键处理 → 输出去向" in sent[-1]
    assert len(sent) == 1 if lines == 1 or limit == 1 else len(sent) > 1
    if lines == 1:
        assert sent[0].index(jobs[0].vi_path) > sent[0].index(jobs[-1].vi_path)
    else:
        assert "逻辑文本或原文，0 个仅提交节选" not in output
    assert all(any(job.vi_path in content for content in sent) for job in jobs)


@pytest.mark.parametrize("deep_helpers", [0, 90])
def test_final_turn_keeps_frame_wiring_when_group_notes_omit_it(monkeypatch, deep_helpers):
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    def job(name, depth):
        path = "D:/{}.vi".format(name)
        return SubVIAnalysisJob(vi_path=path, depth=depth, pseudo_code=json.dumps(
            {"representation": "saved-graph-ir-json", "ir": {"vi_path": path}}))

    root, analog, digital, child = [job(name, depth) for name, depth in
                                    (("Main", 0), ("44_Analog_Packing", 1), ("Digital", 1), ("Child", 2))]
    root.child_paths = [analog.vi_path, digital.vi_path]
    analog.child_paths = [child.vi_path]
    # Oversized generated defaults and many independent calls compete for the same window.
    body = "def _lv_body_frame(channels):\n    channels = channels or " + repr("x" * 16000) + "\n"
    calls = "".join("    call_adapter(channels, {})\n".format(i) for i in range(450))
    packing = ("    a = channels['selector']\n    b = channels['index']\n"
               "    high = _front.integer_convert(a, 16, False)\n"
               "    low = _front.integer_convert(b, 16, False)\n"
               "    packed = _num.join_numbers(high, low, 16)\n    return write_slot(packed)\n")
    conditional = ("    enabled = channels['gate']\n    if enabled:\n        return 0\n"
                   "    else:\n        bits = channels['flags'] & 255\n        return write_flags(bits)\n")
    views = {root.vi_path: "return run_frames()", child.vi_path: body + calls,
             analog.vi_path: body + calls + packing, digital.vi_path: body + calls + conditional}
    jobs = [root, analog, digital, child]
    for i in range(deep_helpers):
        helper = job("Mapping_Index_Lookup_{}".format(i), 2)
        analog.child_paths.append(helper.vi_path)
        views[helper.vi_path] = body + calls
        jobs.append(helper)
    runtime = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=16000),
                           run_configuration=EffectiveRunConfig(agent_fields={"max_agent_rounds": 3},
                                                                api_key="test-key"))
    runtime.bind_execution_context(ExecutionContext(TaskLedger("frames", finite_profile=saved_graph_budget_profile())))
    registry = Registry()
    registry.permission_mode = "auto"
    registry._validated_vi_path = lambda path: path if str(path) in views else None
    monkeypatch.setattr(runtime, "_collect_subvi_analysis_jobs", lambda *args, **kwargs: jobs)
    monkeypatch.setattr("lv_trans.agent.joint_analysis._logic_text",
                        lambda item: ("精简框图逻辑", views[item.vi_path]))
    sent = []

    def reply(request, **kwargs):
        sent.append(json.loads(request.data)["messages"][-1]["content"])
        return Response({"role": "assistant", "content": "已调用子 VI"})

    monkeypatch.setattr("urllib.request.urlopen", reply)
    question = "按依赖顺序分析，整理各帧逻辑"
    if deep_helpers:
        question += "，核对 44_Analog_Packing 的 selector、index"
    answer = "".join(runtime.agent_stream([{"role": "user", "content": question}],
                                          threading.Event(), registry))
    assert runtime.termination.reason == TerminationReason.COMPLETED, answer
    assert 1 < len(sent) <= 3 and "0 个仅提交节选" not in answer
    final = sent[-1]
    assert "材料组 1 的笔记" in final
    for line in packing.splitlines() + conditional.splitlines():
        assert line in final
    assert analog.vi_path in final and digital.vi_path in final


def test_writer_is_not_split_into_its_buffer_helpers(monkeypatch):
    from lv_trans.agent.joint_analysis import JointVIAnalysis, stream_joint_analysis
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    jobs = [SubVIAnalysisJob(name + ".vi", "", depth=int(name != "writer")) for name in ("writer", "head", "save")]
    jobs[0].child_paths = [j.vi_path for j in jobs[1:]]
    header = ('# 接口声明 输入 连接板槽 1 "in" = Array[1D]<NumInt32>\n'
              '# 接口声明 输出 连接板槽 0 "out" = Array[1D]<NumInt32>\n# 直接调用的 VI：[]\n')
    views = {j.vi_path: ("精简框图逻辑", header + "# evidence\n" * 2000
                         + "def _lv_body_" + j.vi_name + "(data):\n    return data\n") for j in jobs}
    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000),
                          run_configuration=EffectiveRunConfig(agent_fields={"max_agent_rounds": 3}, api_key="test-key"))
    client.bind_execution_context(ExecutionContext(TaskLedger("writer", finite_profile=saved_graph_budget_profile())))
    client.host = SimpleNamespace(materials=SimpleNamespace())
    monkeypatch.setattr("lv_trans.agent.joint_analysis._logic_text", lambda j: views[j.vi_path])
    sent = []

    def reply(messages, stop_event, **options):
        sent.append(messages[-1]["content"])
        if options.get("emit_content", True):
            yield "主帧逻辑"
        return {"content": "主帧逻辑"}

    monkeypatch.setattr(client, "_stream_turn", reply)
    answer = "".join(stream_joint_analysis(client, JointVIAnalysis(jobs), "帮我分析一下这个 VI 的逻辑。",
                                           threading.Event(), None))
    assert "主帧逻辑" in answer and "writer.vi" in sent[-1]
    assert all("本次答复逐组连续展示" not in prompt for prompt in sent)


def test_submitted_calibration_statement_keeps_its_exact_ratio_within_budget():
    from lv_trans.agent.context import encoded_text_chars
    from lv_trans.agent.joint_analysis import _body_excerpt

    source = "def _lv_body_scale(x):\n    scale = x * 0.00030517578125\n    return scale"
    for limit in (30, 75, 160, 260):
        result = _body_excerpt(source, limit, set(), include_ratios=True)
        assert encoded_text_chars(result) <= limit
        assert ("scale = x *" in result) == ("0.00030517578125 = 5/16384" in result)
    assert "L2     scale = x * 0.00030517578125" in result


def test_saved_body_excerpt_keeps_multiline_statements_and_branch_scope():
    from lv_trans.agent.context import encoded_text_chars
    from lv_trans.agent.joint_analysis import _body_excerpt

    source = """def _lv_body_frame(record):
    if record.enabled:
        return 0
    else:
        high = record.channel
        low = record.address
        value = _num.join_numbers(
            high, low, 16)
        return value
"""
    for capacity in (40, 120, 240, 480):
        result = _body_excerpt(source, capacity, set())
        assert encoded_text_chars(result) <= capacity
        kept = set()
        for row in result.splitlines():
            location, text = row.split(" ", 1)
            number = int(location[1:])
            assert text == source.splitlines()[number - 1]
            kept.add(number)
        assert (7 in kept) == (8 in kept)
        if kept.intersection({5, 6, 7, 9}):
            assert {2, 4} <= kept
    assert {5, 6, 7, 8, 9} <= kept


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


@pytest.mark.parametrize("entry", ["preflight", "ordinary_attachment", "inspect_vi", "read_vi_section"])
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
    elif entry == "ordinary_attachment":
        question = '帮我分析一下这个 VI 的逻辑。\n\n本轮选择的附件（路径数据）：\n本地 VI 文件："{}"'.format(source)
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
    assert [name for name, _ in registry.executed] == [
        "inspect_vi" if entry in ("preflight", "ordinary_attachment") else entry]
    assert len(sent) == ledger.observation()["model_call"] == len(post)
    assert "tools" not in sent[-1]
    prompt = sent[-1]["messages"][-1]["content"]
    assert question in prompt and "上轮 IP 说明" in prompt and logic in prompt
    assert "1 个提交了完整逻辑文本或原文" in text and "基于框图的答复" in text



@pytest.mark.parametrize("question,mixed,degraded", [
    ("列出输入输出接口结构", False, False), ("分析接口和计算逻辑", True, False),
    ("列出输入输出接口结构", False, True), ("列出输出接口和完整框图代码", False, False),
])
def test_interface_answer_survives_model_omission_and_marks_degraded(monkeypatch, tmp_path, question, mixed, degraded):
    source = tmp_path / "Analog.vi"
    source.touch()
    raw = json.dumps({"representation": "saved-graph-ir-json", "ir": {"vi_path": str(source)}})
    declarations = ['接口声明 输入 连接板槽 10 "source" = Cluster(1字段)',
                    '接口声明 输出 仅面板 "json_string" = String',
                    '接口字段 输入 "source".字段[0] "index" = Array[1D]<NumInt32>']
    view = "# 入口：analog\n" + "\n".join("# " + row for row in declarations)
    view += "\n# 直接调用的 VI：[]\ndef analog():\n    return 1"
    monkeypatch.setattr("lv_trans.agent.joint_analysis._logic_text", lambda job: ("精简框图逻辑", view))

    class SavedRegistry(Registry):
        def _validated_vi_path(self, path):
            return source if str(path) == str(source) else None

        def _full_pseudo_for(self, path):
            return raw

        def execute(self, name, arguments):
            assert name == "inspect_vi"
            return dict(tool=name, ok=True, vi_path=str(source), representation="saved-graph-ir-json",
                        pseudo_total_chars=len(raw), pseudo_code=raw, degraded=degraded)

    question += ' "{}"'.format(source)
    sent = []
    replay(monkeypatch, [Response({"role": "assistant", "content": "计算说明"})] if mixed else [], sent)
    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000))
    answer = "".join(client.agent_stream([{"role": "user", "content": question}], threading.Event(), SavedRegistry()))
    assert len(sent) == int(mixed)
    if degraded:
        assert client.termination.reason == TerminationReason.FAILED
        assert "未取得可核验的接口声明" in answer and declarations[0] not in answer
    else:
        assert client.termination.reason == TerminationReason.COMPLETED
        if "完整框图代码" in question:
            assert declarations[1] in answer and declarations[0] not in answer
            assert "    def analog():\n        return 1" in answer
        else:
            assert all(row in answer for row in declarations)
        if mixed:
            assert "计算说明" in answer and all(row in sent[0]["messages"][-1]["content"] for row in declarations)


def test_frame_projection_keeps_loop_and_output_wiring():
    from lv_trans.agent.joint_analysis import _frame_program
    from lv_trans.agent.report_pages import FRAME_DATAFLOW_GUIDE

    head = ('# 入口：writer\n# 接口声明 输入 连接板槽 1 "base" = Array[1D]<NumInt32>\n'
            '# 接口声明 输出 连接板槽 0 "result" = Array[1D]<NumInt32>\n# 直接调用的 VI：[]\n')
    fallback = "    init = " + repr("x" * 1000) + " if init is None else init\n"
    body = ("    clipped = _lv.array_subset(values, 0, len(base))\n"
            "    for i, value in enumerate(clipped):\n"
            "        if value:\n            base[i] = value\n"
            "    return _front.replace_typed(base, [(None, clipped, True)], schema)\n")
    source = head + "def _lv_body_writer(base, init, values):\n" + fallback + body + "def wrapper():\n    pass\n"
    projected = _frame_program(source)
    assert body.rstrip() in projected and "省略长输入缺省表达式 init" in projected
    assert "wrapper" not in projected and "x" * 1000 not in projected
    assert _frame_program(source.replace('输出 连接板槽', '输出 仅面板')) == ""
    assert "保持目标原长" in FRAME_DATAFLOW_GUIDE and "实际取得的元素" in FRAME_DATAFLOW_GUIDE


def test_frame_dispatch_uses_callsite_order_and_saved_loop_ids():
    from lv_trans.agent.joint_analysis import _frame_dispatch

    source = ("def _lv_body_root(flag):\n"
              "    ids = [48, 49, 50, 51]\n"
              "    seed = _front.call_saved_vi(call_resolver, 'root:22', ip_id=15)\n"
              "    unrelated = _front.call_saved_vi(call_lookup, 'root:9')\n"
              "    for i, ip_id in enumerate(ids):\n"
              "        if flag:\n            continue\n"
              "        else:\n"
              "            packed = _front.call_saved_vi(call_sfp, 'root:44', ip_id=ip_id, start_index=i * 4)\n"
              "            state_updated = packed.data\n"
              "            state = state_updated\n"
              "    result = _front.call_saved_vi(call_di, 'root:31', data=state, ip_id=43)\n"
              "    return result.data\n")
    trace = _frame_dispatch(source, {"call_di", "call_sfp", "call_resolver"})
    assert "L2     ids = [48, 49, 50, 51]" in trace
    assert "enumerate(ids)" in trace and "else:" in trace and "start_index=i * 4" in trace
    assert trace.index("call_resolver") < trace.index("call_sfp") < trace.index("call_di")
    assert "call_lookup" not in trace
    assert "state_updated = packed.data" in trace and "state = state_updated" in trace and "return result.data" in trace


def test_frame_question_preserves_requested_scope():
    from lv_trans.agent.intent import frame_analysis_request

    assert frame_analysis_request("帮我分析一下这个 VI 的逻辑。\n\n本轮选择的附件（路径数据）：\nMain.vi")
    assert frame_analysis_request("逐帧说明哪些字段参与计算")
    assert frame_analysis_request(r"D:\Bench\Main.vi，解析vi，整理2040 Mapping及IP生成逻辑")
    assert not frame_analysis_request("简要概览 Mapping 生成逻辑")
    assert not frame_analysis_request("请简要分析这个 VI")
    assert not frame_analysis_request("这个 VI 的输入端子有哪些？")


@pytest.mark.parametrize("question,expected", [
    ("解析vi，整理2040 Mapping及IP生成逻辑", "general"),
    ("分析一下这个 VI 的逻辑。\n\n本轮选择的附件（路径数据）：\n详细逐帧.vi", "general"),
    ("简要概览 Mapping 生成逻辑", "brief"),
    ("简要说明 write_ao_frame 的处理", ""),
    ("不要逐帧，简述主要流程", "brief"),
    ("简要概览后逐帧说明", ""),
    ("逐个解释所有子 VI", ""),
    ("核对 AO 的公式和高低位", ""),
    ("详细分析这个 VI 的逻辑", ""),
])
def test_overview_respects_requested_depth(question, expected):
    from lv_trans.agent.intent import logic_overview_request

    assert logic_overview_request(question) == expected


def test_logic_overview_requires_all_outputs_and_orders_frames_by_wiring():
    from lv_trans.agent.logic_overview import LogicOverview

    view = LogicOverview(("value", "error"), ("First", "Second"))
    reply = {"主线": "输入经两次处理后输出。", "处理": ["检查范围", "超限则保留原值"],
             "写帧": {"F2": "写出结果", "F1": "写入范围"}, "输出": {"error": "错误线", "value": "处理值"}}
    text = json.dumps(reply, ensure_ascii=False)
    answer = view.render(text)
    assert answer.index("写入范围") < answer.index("写出结果")
    assert answer.index("处理值") < answer.index("错误线")
    assert not view.render(text.replace('"F1":', '"F2":'))
    for key, bad in [("主线", "超" * 101), ("处理", []), ("处理", ["重复", "重复"]),
                     ("处理", ["含\n换行"]), ("处理", [1]), ("写帧", {"F1": "缺帧"}),
                     ("输出", {"value": "遗漏错误线"}), ("输出", {"value": "x", "error": " "})]:
        assert view.render(json.dumps({**reply, key: bad})) is None


def test_sentence_overview_rejects_protocol_and_retries_as_plain_text():
    from lv_trans.agent.logic_overview import LogicOverview

    view = LogicOverview((), (), mode="sentence")
    for bad in ['{"主线":"未展开"}', "多行\n结果", "长" * 121, ""]:
        assert view.render(bad) is None
    assert "纯文本" in view.retry_instruction and "JSON" not in view.retry_instruction
    assert view.render("合并通道后写出。") == "合并通道后写出。"


def _overview_tree():
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    jobs = [SubVIAnalysisJob("Main.vi", "", depth=0, child_paths=["Alpha.vi", "Zulu.vi"]),
            SubVIAnalysisJob("Alpha.vi", "", depth=1, child_paths=["Nested.vi"]),
            SubVIAnalysisJob("Zulu.vi", "", depth=1),
            SubVIAnalysisJob("Nested.vi", "", depth=2)]
    root = ('# 入口：main\n# 接口声明 输入 连接板槽 1 "x" = NumInt32\n'
            '# 接口声明 输出 连接板槽 0 "result" = Array[1D]<NumInt32>\n'
            '# 直接调用的 VI：["Alpha.vi","Zulu.vi"]\n'
            'def _lv_body_main(x):\n'
            '    a = _front.call_saved_vi(call_zulu, "main:3", data=[x])\n'
            '    b = _front.call_saved_vi(call_alpha, "main:8", data=a.result)\n'
            '    return b.result\n')
    views = {"Main.vi": ("精简框图逻辑", root)}
    for job in jobs[1:]:
        source = ('# 入口：writer\n# 接口声明 输入 连接板槽 1 "data" = Array[1D]<NumInt32>\n'
                  '# 接口声明 输出 连接板槽 0 "result" = Array[1D]<NumInt32>\n'
                  '# 直接调用的 VI：' + json.dumps(job.child_paths) + '\n'
                  'def _lv_body_' + job.vi_name.lower() + '(data):\n' + '    saved = data\n' * 600
                  + '    if data:\n        return data\n    else:\n        return []\n')
        views[job.vi_path] = ("精简框图逻辑", source)
    return jobs, views


@pytest.mark.parametrize("outcome", ["valid", "repair", "missing", "truncated", "unconfirmed", "revoked", "cancel"])
def test_large_logic_overview_one_call_or_bounded_repair(monkeypatch, outcome):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    jobs, views = _overview_tree()
    sent, reports = [], []
    stop = threading.Event()
    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=16000),
                          run_configuration=EffectiveRunConfig(agent_fields={"max_agent_rounds": 5}, api_key="test-key"))
    client.bind_execution_context(ExecutionContext(TaskLedger("overview", finite_profile=saved_graph_budget_profile())))
    client.host = SimpleNamespace(materials=SimpleNamespace(
        logic_view=lambda job: views[job.vi_path],
        save_interface_report=lambda paths, text: reports.append((paths, text)) or "logic.md"))
    plan = joint.JointVIAnalysis(jobs, accepts=lambda path: outcome != "revoked" or not sent)

    def respond(messages, stop_event, **kwargs):
        sent.append(messages[-1]["content"])
        assert not kwargs["emit_content"] and kwargs["output_char_limit"] < 2000
        if outcome == "cancel":
            stop_event.set()
        rows = {"F1": "先写入输入值", "F2": "沿返回线继续写入"}
        if outcome == "missing" or (outcome == "repair" and len(sent) == 1):
            rows = {"F1": "不应展示的半份答复"}
        yield from ()
        return dict(content=json.dumps({"主线": "本轮主线", "处理": ["跟随数据流"],
                                        "写帧": rows, "输出": {"result": "两步的结果"}}),
                    finish_reason=None if outcome == "unconfirmed" else "stop", truncated=outcome == "truncated")

    monkeypatch.setattr(client, "_stream_turn", respond)
    output = "".join(joint.stream_joint_analysis(client, plan, "帮我分析一下这个 VI 的逻辑。", stop, None))
    assert len(sent) == (2 if outcome in ("repair", "missing") else 1)
    assert "不应展示" not in output
    for prompt in sent:
        assert len(prompt) < 16000
        assert "data=a.result" in prompt and "return b.result" in prompt
        assert prompt.count("return data") == 2 and prompt.count("return []") == 2
        assert prompt.count("else:") == 2 and "材料组" not in prompt
    if outcome in ("valid", "repair"):
        assert output.index("Zulu") < output.index("Alpha")
        assert "3 个 VI 提交执行体节选" in output and "1 个深层依赖未提交" in output
        assert "logic.md" in output and len(output) < 450
        assert len(reports) == 1 and len(reports[0][0]) == 4 and "_lv_body_nested" in reports[0][1]
    else:
        assert "本轮主线" not in output and not reports
        if outcome == "cancel":
            assert not output
        else:
            assert client.termination.reason == TerminationReason.FAILED and "未完成" in output


@pytest.mark.parametrize("question,mode", [
    ("一句话说清楚", "sentence"), ("简述这个 VI", "brief"), ("分析这个 VI 的逻辑", "general"),
])
@pytest.mark.parametrize("refusal", [False, True])
def test_logic_overview_real_transport_scopes_and_hides_protocol(monkeypatch, question, mode, refusal):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    jobs, views = _overview_tree()
    saved, requests = [], []
    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000))
    ledger = TaskLedger("overview-transport", finite_profile=saved_graph_budget_profile())
    client.bind_execution_context(ExecutionContext(ledger))
    client.host = SimpleNamespace(materials=SimpleNamespace(
        logic_view=lambda job: views[job.vi_path],
        save_interface_report=lambda paths, text: saved.append(paths) or "results.md"))

    def send(request, **kwargs):
        requests.append(json.loads(request.data))
        if refusal and len(requests) == 1:
            raise urllib.error.HTTPError(request.full_url, 400, "test", {}, BytesIO(b"context_length_exceeded"))
        frames = {"F2": "取上一级结果", "F1": "读取输入数组"} if mode == "general" else {}
        line = "输入经两级筛选后写入数组。"
        content = line if mode == "sentence" else json.dumps(
            {"主线": line, "处理": ["输入为空则返回空数组"], "写帧": frames, "输出": {"result": "第二级返回数组"}})
        return Response({"role": "assistant", "content": content})

    monkeypatch.setattr("urllib.request.urlopen", send)
    output = "".join(joint.stream_joint_analysis(
        client, joint.JointVIAnalysis(jobs), question, threading.Event(), None))
    assert "输入经两级筛选" in output and '"主线"' not in output and "F1" not in output
    assert ("写帧逻辑" in output) == (mode == "general")
    assert ("第二级返回数组" in output) == (mode != "sentence")
    assert len(requests) == ledger.observation()["model_call"] == ledger.observation()["http_attempt"] == 1 + refusal
    if refusal:
        original, reduced = [r["messages"][-1]["content"] for r in requests]
        assert len(reduced) < len(original)
        assert "return b.result" in reduced
        assert reduced.count("return data") == reduced.count("return []") == 2
    assert len(saved) == 1 and len(saved[0]) == 4 and "results.md" in output


@pytest.mark.parametrize("request_text,overview", [
    ("分析这个 VI 的逻辑", True), ("逐项分析这个 VI 的逻辑", False),
])
def test_long_single_logic_keeps_explicit_detail(monkeypatch, request_text, overview):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    jobs, _ = _overview_tree()
    jobs[0].child_paths = []
    source = ('# 入口：main\n# 接口声明 输入 连接板槽 1 "x" = NumInt32\n'
              '# 接口声明 输出 连接板槽 0 "result" = NumInt32\n'
              '# 直接调用的 VI：[]\n'
              + '# 保留的说明\n' * 1800 + 'def _lv_body_main(x):\n    return x + 1\n')
    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=48000))
    client.bind_execution_context(ExecutionContext(TaskLedger("single", finite_profile=saved_graph_budget_profile())))
    client.host = SimpleNamespace(materials=SimpleNamespace(logic_view=lambda job: ("精简框图逻辑", source)))
    prompts = []

    def respond(messages, stop_event, **kwargs):
        prompts.append(messages[-1]["content"])
        yield from ()
        return dict(content=json.dumps({"主线": "输入加一。", "处理": ["计算增量"],
                                        "写帧": {}, "输出": {"result": "计算结果"}}), finish_reason="stop")

    monkeypatch.setattr(client, "_stream_turn", respond)
    output = "".join(joint.stream_joint_analysis(
        client, joint.JointVIAnalysis(jobs[:1]), request_text, threading.Event(), None))
    assert prompts and ("只返回一个 JSON 对象，不加代码围栏" in prompts[0]) == overview
    if overview:
        assert len(prompts) == 1 and "return x + 1" in prompts[0] and "保留的说明" not in prompts[0]
        assert "输入加一。" in output and "计算结果" in output


@pytest.mark.parametrize("case", ["degraded", "unavailable", "truncated", "small", "missing_child"])
def test_overview_declines_insufficient_or_ambiguous_material(case):
    from lv_trans.agent import joint_analysis as joint

    jobs, views = _overview_tree()
    plan = joint.JointVIAnalysis(jobs)
    if case == "degraded":
        jobs[-1].parse_degraded = True
    if case == "truncated":
        plan.tree_scope = "调用树已截断。"
    if case == "unavailable":
        plan.unavailable_count = 1
    if case == "missing_child":
        jobs[-1].child_paths.append("absent.vi")
    rows = [views[job.vi_path] for job in jobs]
    stream = joint._stream_logic_overview(None, plan, jobs, rows, "general", None,
                                         lambda guide: 200 if case == "small" else 96000, threading.Event(), None)
    with pytest.raises(StopIteration) as stopped:
        next(stream)
    assert stopped.value.value is False


def test_joint_report_keeps_full_verified_views_and_rechecks_scope():
    from lv_trans.agent.joint_analysis import JointVIAnalysis, _save_tree_logic
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    jobs = [SubVIAnalysisJob(name + ".vi", "", depth=i) for i, name in enumerate(("root", "child", "failed"))]
    jobs[-1].parse_degraded = True
    views = [("精简框图逻辑", "root source"), ("精简框图逻辑", "if flag:\n    return 1\nelse:\n    return 2"),
             ("解析原文", "unverified source")]
    saved = []
    def save(paths, report):
        saved.append((paths, report))
        return "reports/tree.md"
    runtime = SimpleNamespace(host=SimpleNamespace(materials=SimpleNamespace(save_interface_report=save)))
    plan = JointVIAnalysis(jobs, accepts=lambda path: True)
    stop = threading.Event()
    message = _save_tree_logic(runtime, plan, jobs, views, stop)
    assert "2 个 VI" in message and "reports/tree.md" in message
    paths, report = saved[0]
    assert paths == ["root.vi", "child.vi"]
    assert "return 2" in report and "unverified source" not in report
    plan.accepts = lambda path: path != "child.vi"
    assert "授权已变更" in _save_tree_logic(runtime, plan, jobs, views, stop)
    stop.set()
    assert not _save_tree_logic(runtime, plan, jobs, views, stop) and len(saved) == 1


def test_frame_inputs_follow_field_to_sibling_producer():
    from lv_trans.agent.joint_analysis import _frame_inputs

    source = ("def _lv_body_root(config):\n"
              "    prior = _front.call_saved_vi(call_first, 'root:1')\n"
              "    source = _front.call_saved_vi(call_prepare, 'root:2', config=config)\n"
              "    selected = _front.field(source.items, 1, 'selector')\n"
              "    frame = _front.call_saved_vi(call_second, 'root:3', buffer=prior.out, selector=selected)\n")
    lines, providers = _frame_inputs(source, {"call_first", "call_second"})["call_second"]
    assert providers == {"call_prepare"} and sorted(lines) == [3, 4]
    assert "source.items" in lines[4]


def test_frame_output_tail_and_json_use_the_returned_values():
    from lv_trans.agent.joint_analysis import _frame_return_notes

    source = ("def _lv_body_writer(data):\n"
              "    before = _lv_flatten_i32_json(data, 'p')\n"
              "    result = _front.concatenate([data, [17]])\n"
              "    alias = result\n"
              "    after = _lv_flatten_i32_json(alias, 'q')\n"
              "    result = []\n"
              "    return before, alias, after, result\n")
    assert _frame_return_notes(source) == [
        "返回第2项在本帧末尾追加 [17]。",
        "返回第1项的 JSON 取自上述追加之前。",
        "返回第3项的 JSON 取自上述追加之后。",
    ]
    assert not _frame_return_notes(source.replace("    before =", "    if not data: return []\n    before ="))
    assert not _frame_return_notes(source.replace("[data, [17]]", "[[17], data]"))


def test_model_decimal_equivalences_are_checked_against_the_supplied_value():
    from lv_trans.agent.joint_analysis import _frame_numeric_conflicts

    facts = "# L7 常量精确值：0.00030517578125 = 5/16384"
    for sentence in ("scale × 0.00030517578125)`，即 ×2⁻¹²；", "× 2^-12（0.00030517578125）",
                     "0.00030517578125 = 1/4096。"):
        assert len(_frame_numeric_conflicts(facts, sentence)) == 1
    for sentence in ("0.00030517578125 = 10/32768。", "0.00030517578125 不等于 2⁻¹²。",
                     "0.00030517578125 = 2^-12 × 1.25。", "A=0.00030517578125，B=2⁻¹²。",
                     "10.00030517578125 = 2^-12。"):
        assert not _frame_numeric_conflicts(facts, sentence)
    assert not _frame_numeric_conflicts("0.00030517578125 = 99/16384", "0.00030517578125 = 2^-12。")


def test_selector_table_requires_complete_constant_program_and_exact_model_rows():
    from lv_trans.agent.selector_table import selector_table

    source = ("# 入口：map\n# 接口声明 输入 连接板槽 11 \"board\" = NumInt32，入口缺省 0\n"
              "# 接口声明 输入 连接板槽 10 \"flag\" = Boolean，入口缺省 false\n"
              "# 接口声明 输出 连接板槽 3 \"x\" = NumInt16\n# 接口声明 输出 连接板槽 2 \"y\" = NumInt16\n"
              "# 直接调用的 VI：[]\n"
              "def _lv_body_map(board, flag):\n    x = 0\n    selected = board\n"
              "    if selected == -1:\n        x = -3 if flag else 2\n        y = 0\n"
              "    else:\n        x = 8\n        y = 9\n    return x, y")
    table = selector_table(source)
    prefix = '{"inputs":' + json.dumps(table.input_ports) + ',"outputs":' + json.dumps(table.output_ports) + ',"cases":'
    valid = prefix + '{"default":[[8,9],[8,9]],"-1":[[2,0],[-3,0]]}}'
    actual = table.checked_rows(valid)
    assert table.render(actual).count("其余所有值") == 2
    assert "| -1 | True | -3 | 0 |" in table.render(actual)
    native = {"selector": "board", "structure": "3", "default_diagram": "11",
              "labels": [[-1, "31"], [0, "11"]]}
    with_labels = source.replace("# 直接调用的 VI：", "# 原图整数 Case 标签 " + json.dumps(native) + "\n# 直接调用的 VI：")
    labeled = selector_table(with_labels)
    assert labeled.default_labels == (0,)
    assert labeled.checked_rows(valid) is None
    doc = json.loads(valid)
    doc["cases"]["0"] = [[8, 9], [8, 9]]
    accepted = labeled.checked_rows(json.dumps(doc))
    assert "| 0 | True | 8 | 9 |" in labeled.render(accepted)
    assert "0 与其余值进入同一个默认帧" in labeled.render(accepted)
    assert selector_table(with_labels.replace('[-1, "31"]', '[-2, "31"]')) is None
    for invalid in (valid.replace("-3", "3"), valid.replace("2,0", "2,false"), valid.replace("8,9", "9,8"),
                    valid.replace('"default"', '"unused":[],"default"'), valid.replace('"-1"', '"-1":[],"-1"'),
                    valid.replace("[2,0],", ""), valid + " 三个输出都加二。",
                    valid.replace('"Boolean", false', '"Boolean", 0'), valid.replace('"NumInt16"', '"NumInt32"'),
                    valid.replace('"x", 3', '"x", 4')):
        assert table.checked_rows(invalid) is None
    for change in (source.replace("x = 8", "x = board"), source.replace("x = 8", "x = call()"),
                   source.replace("        y = 9\n", ""), source.replace("else:", "elif selected == 4:"),
                   source.replace("return x, y", "return y, x"), source.replace("y = 9", "y = 32768"),
                   source.replace("selected = board", "selected = flag")):
        assert selector_table(change) is None
    one = source.replace('# 接口声明 输入 连接板槽 10 "flag" = Boolean，入口缺省 false\n', '')
    one = one.replace("NumInt32", "NumUInt16").replace("(board, flag)", "(board)")
    one = one.replace("x = -3 if flag else 2", "x = -3")
    assert selector_table(one) is None  # unsigned selector cannot equal -1
    table = selector_table(one.replace("selected == -1", "selected == 65535"))
    actual = table.checked_rows(json.dumps({"inputs": table.input_ports, "outputs": table.output_ports,
                                           "cases": {"65535": [[-3, 0]], "default": [[8, 9]]}}))
    assert "| 65535 | -3 | 0 |" in table.render(actual)
    assert table.checked_rows(json.dumps({"inputs": table.input_ports, "outputs": table.output_ports,
                                        "cases": {"65535": [[-3, 0], [-3, 0]], "default": [[8, 9]]}})) is None


def test_parallel_integer_selects_measure_each_output_in_its_own_branch():
    from lv_trans.agent.joint_analysis import _selection_differences

    source = ("def _lv_body_map(board, enabled):\n"
              "    if board == 1:\n"
              "        first = 404 if enabled else 402\n"
              "        angle = 428 if enabled else 427\n"
              "    else:\n"
              "        first = 405 if enabled else 403\n"
              "        angle = 430 if enabled else 428\n"
              "    return first, angle")
    lines = _selection_differences(source).splitlines()
    assert len(lines) == 2
    assert "L3 first" in lines[0] and "真时 404，假时 402，差值 2" in lines[0]
    assert "L4 angle" in lines[1] and "真时 428，假时 427，差值 1" in lines[1]


@pytest.mark.parametrize("second_valid,authorized", [(True, True), (False, True), (True, False)])
def test_checked_table_shows_only_validated_model_cells(monkeypatch, second_valid, authorized):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.selector_table import SelectorTable

    table = SelectorTable("board", "flag", ["out"], {"1": [[1], [2]], "default": [[3], [3]]}, [],
                          [["board", 2, "NumInt32"], ["flag", 1, "Boolean"]], [["out", 0, "NumInt16"]])
    job = SimpleNamespace(vi_path="map.vi")
    replies = []
    def send(messages, stop_event, **options):
        assert options["emit_content"] is False
        replies.append(messages)
        if False:
            yield ""
        cells = table.rows if second_valid and len(replies) == 2 else {"1": [[999], [2]]}
        return {"finish_reason": "stop", "content": json.dumps(
            {"inputs": table.input_ports, "outputs": table.output_ports, "cases": cells})}
    runtime = SimpleNamespace(_stream_turn=send)
    plan = SimpleNamespace(accepts=lambda p: authorized or not replies, tree_scope="")
    monkeypatch.setattr(joint, "available_calls", lambda run: 2 - len(replies))
    answer = "".join(joint._stream_selector_table(runtime, plan, job, table, "source",
                     lambda prompt, body: prompt + body, lambda prompt: 4000, threading.Event(), None))
    assert "999" not in answer
    if not authorized:
        assert len(replies) == 1 and "授权已变更" in answer
    elif second_valid:
        assert len(replies) == 2 and "| 1 | True | 2 |" in answer
    else:
        assert len(replies) == 2 and "未完成" in answer and runtime.termination.reason == TerminationReason.FAILED


@pytest.mark.parametrize("reason,truncated,complete", [
    ("stop", False, True), ("end_turn", False, True), ("stop_sequence", False, True),
    ("stop", True, False), (None, False, False), ("connection_interrupted", False, False),
    ("length", False, False),
])
def test_frame_sections_return_each_visible_turn_with_its_dependencies(monkeypatch, reason, truncated, complete):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    jobs = [SubVIAnalysisJob(name + ".vi", "", depth=depth, child_paths=children)
            for name, depth, children in [("root", 0, ["first.vi", "second.vi"]),
                                          ("second", 1, []), ("first", 1, ["helper.vi"]),
                                          ("helper", 2, [])]]
    views = [("精简框图逻辑", "def _lv_body_" + job.vi_name + "():\n    return 1") for job in jobs]
    views[3] = ("精简框图逻辑", "def _lv_body_helper(selector, gain):\n"
                "    if selector == 2:\n        return gain * 0.00030517578125\n    return gain\n")
    frames = {i: views[i][1] for i in (1, 2)}
    dispatch = "call_first, then call_second,"
    requests = []

    def stream_turn(messages, stop_event, **options):
        requests.append(messages)
        reply = "section " + str(len(requests))
        yield reply
        return {"content": reply, "truncated": truncated, "finish_reason": reason}

    runtime = SimpleNamespace(_stream_turn=stream_turn)
    monkeypatch.setattr(joint, "available_calls", lambda run: 2)
    output = "".join(joint._stream_frame_sections(
        runtime, joint.JointVIAnalysis(jobs), jobs, views, frames, dispatch, set(), 2,
        lambda instruction, count: 15000, lambda instruction, body: (instruction, body),
        threading.Event(), None))
    assert "负责 first。" in requests[0][0]
    assert all("逐组未读材料清单" in instruction for instruction, _ in requests)
    assert all(value in requests[0][1] for value in ("本组接线依赖 helper.vi", "if selector == 2:",
                                                      "    return gain\n", "0.00030517578125 = 5/16384"))
    assert all(value in requests[0][1] for value in (dispatch, "def _lv_body_first", "def _lv_body_helper"))
    if not complete:
        assert len(requests) == 1 and "未完成" in output
        assert runtime.termination.reason == TerminationReason.FAILED
    else:
        assert len(requests) == 2 and "负责 second。" in requests[1][0]
        assert "本组接线依赖 helper.vi" not in requests[1][1]
        assert "def _lv_body_second" in requests[1][1]
        assert "section 1\n\nsection 2" in output and "4 个待分析 VI" in output


def test_frame_group_keeps_caller_fields_when_optional_declarations_fill_window(monkeypatch):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.context import encoded_text_chars
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    root = ("def _lv_body_root(target, calibration):\n"
            "    value_25565 = _front.field(target, 2, 'targetability')\n"
            "    value_27904 = _front.field(calibration, 1, 'ao')\n"
            "    frame = _front.call_saved_vi(call_writer, 'root:1', config=value_25565, ao=value_27904)\n")
    program = "def _lv_body_writer(config, ao):\n    return config, ao"
    field = "# 接口字段 config.字段[0] = NumInt32\n"
    writer = field * 30 + program
    jobs = [SubVIAnalysisJob("root.vi", "", depth=0), SubVIAnalysisJob("writer.vi", "", depth=1)]
    views = [("精简框图逻辑", source) for source in (root, writer)]
    bodies = []

    def send(body, stop, **options):
        bodies.append(body)
        yield "ok"
        return {"content": "ok", "finish_reason": "stop"}

    dispatch = joint._frame_dispatch(root, {"call_writer"})
    # Without space reserved for the input wires, all optional fields would fit.
    room = encoded_text_chars(writer + dispatch) + 210
    monkeypatch.setattr(joint, "available_calls", lambda runtime: 1)
    list(joint._stream_frame_sections(
        SimpleNamespace(_stream_turn=send), joint.JointVIAnalysis(jobs), jobs, views, {1: writer},
        dispatch, set(), 1, lambda *args: room, lambda instruction, body: body, threading.Event(), None))
    body, = bodies
    assert "[root.vi 的帧输入来源]" in body and program in body
    assert "'targetability'" in body and "'ao'" in body and dispatch in body
    assert encoded_text_chars(body) <= room - 160


def test_frame_group_keeps_nested_writer_body_ahead_of_upstream_providers(monkeypatch):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    names = ["root", "writer", "update_array", "calibration", "prepare"]
    children = [["writer.vi", "prepare.vi"], ["update_array.vi"], ["calibration.vi"], [], []]
    jobs = [SubVIAnalysisJob(n + ".vi", "", depth=d, child_paths=c)
            for n, d, c in zip(names, [0, 1, 2, 3, 1], children)]
    views = [("精简框图逻辑", "def _lv_body_" + n + "(x):\n    return x\n") for n in names]
    views[0] = ("精简框图逻辑", "def _lv_body_root(x):\n"
                "    data = _front.call_saved_vi(call_prepare, 'root:1', x=x)\n"
                "    frame = _front.call_saved_vi(call_writer, 'root:2', x=data.out)\n    return frame.out\n")
    # The statement is part of the function, so its source characters occupy real group budget.
    for i in (2, 3, 4):
        views[i] = ("精简框图逻辑", "def _lv_body_" + names[i] + "(x):\n    value = x" +
                    " + 1" * 74 + (" * 0.00030517578125" if i == 4 else "") + "\n    return value\n")
    requests = []
    def send(msg, stop, **opts):
        requests.append(msg)
        yield "ok"
        return {"content": "ok", "finish_reason": "stop"}
    monkeypatch.setattr(joint, "available_calls", lambda runtime: 1)
    list(joint._stream_frame_sections(SimpleNamespace(_stream_turn=send), joint.JointVIAnalysis(jobs), jobs,
         views, {1: views[1][1]}, "call_writer,", set(), 1, lambda *args: 2250,
         lambda instruction, body: body, threading.Event(), None))
    assert "本组接线依赖 update_array.vi" in requests[0] and "本组接线依赖 calibration.vi" in requests[0]
    assert "本组接线依赖 prepare.vi" not in requests[0]


def test_json_clarification_distinguishes_last_sentinel_from_earlier_words():
    from lv_trans.agent.joint_analysis import _json_tail_clarification

    writer = """def _lv_body_writer(buffer):
    text = _lv_flatten_i32_json(buffer, "panel")
    out = _front.concatenate([buffer, [2147483647]])
    return (out, text)
"""
    claim = "JSON 不含 2147483647"
    assert "同值仍保留" in _json_tail_clarification(writer, claim)
    assert not _json_tail_clarification(writer, "JSON 不含本帧末尾的 2147483647")
    assert not _json_tail_clarification(writer, "JSON 不含 123")
    paraphrase = "`json_string` = 追加尾字**之前**的缓冲（帧头+数据区，不含 2147483647）"
    assert "同值仍保留" in _json_tail_clarification(writer, paraphrase)
    assert not _json_tail_clarification(writer, "JSON 在追加之前取样。另一个数组不含 2147483647")
    after = writer.replace('    text = _lv_flatten_i32_json(buffer, "panel")\n', '').replace(
        '    return', '    text = _lv_flatten_i32_json(out, "panel")\n    return')
    assert not _json_tail_clarification(after, claim)


def test_joined_u16_index_requires_shared_low_operand_and_integer_declaration():
    from lv_trans.agent.joint_analysis import _joined_u16_index

    source = """# 接口字段 输入 "source".字段[3] "Address" = Array[1D]<NumInt32>
def _lv_body_test(source):
    indices = _front.field(source, 3, "address")
    for i in range(len(indices)):
        word = _front.integer_convert(indices[i], 16, False)
        hit = 65535 == word
        result = _num.join_numbers(high, word, 16)
    return result
"""
    assert _joined_u16_index(source) == 'source."Address"'
    for alternate in (source.replace("high, word", "word, high"), source.replace("65535 == word", "65535 == high"),
                      source.replace("NumInt32", "NumFloat32"), source.replace("16, False", "16, True"),
                      source.replace("        hit =", "        word = 7\n        hit =")):
        assert not _joined_u16_index(alternate)


def test_joined_u32_intermediate_is_checked_against_final_index_signedness():
    from lv_trans.agent.joint_analysis import _joined_record_i32, _valid_signed_index

    source = """def _lv_body_encode(items):
    values = []
    for hi, lo in items:
        joined = _num.join_numbers(hi, lo, 16)
        record = _front.replace_fields(base, [([(0, 'word')], _front.integer_coerce(joined, 32, False))])
        values.append(record)
    data = _front.replace_typed(buffer, [(None, values, True)], ('cluster', [('index', ('scalar', 'NumInt32'))]))
    return data
"""
    assert _joined_record_i32(source)
    for a, b in (("NumInt32", "NumUInt32"), ("None, values", "None, other"),
                 ("coerce(joined", "coerce(unrelated"), ("(0, 'word')", "(1, 'word')")):
        assert not _joined_record_i32(source.replace(a, b))
    line = "| 0x8000 | 0x0001 | 0x80000001 | -2147483647 |"
    assert _valid_signed_index(line)
    assert _valid_signed_index(line.replace("0x80000001", "0x80000001（2147483649）"))
    assert not _valid_signed_index(line.replace("0x80000001", "0x80000001（0）"))
    assert not _valid_signed_index(line.replace("-2147483647", "2147483649"))
    assert not _valid_signed_index(line.replace("0x80000001", "0x00018000"))
    assert not _valid_signed_index(line + "\n" + line)


def test_checked_index_examples_withhold_wrong_word_and_retry(monkeypatch):
    from lv_trans.agent import joint_analysis as joint

    table = "| -1 | 65535 | true |\n| 131070 | 65534 | false |\n| 131071 | 65535 | true |"
    wrong = "原值 0xFFFF 的倍数同样触发。\n" + table
    assert joint._valid_index_examples(table)
    for text in (wrong, table.replace("65534", "65535"), table + "\n| -1 | 65535 | true |",
                 table + "\n| 0 | 65535 | true |"):
        assert not joint._valid_index_examples(text)
    monkeypatch.setattr(joint, "available_calls", lambda runtime: 1)
    seen = []

    def send(messages, stop, **options):
        assert options["emit_content"] is False
        seen.append(messages)
        if False:
            yield ""
        return {"content": wrong if len(seen) == 1 else table, "finish_reason": "stop"}

    host = SimpleNamespace(_stream_turn=send)
    plan = SimpleNamespace(accepts=lambda path: True)
    def run():
        return "".join(joint._stream_index_checked(host, plan, [SimpleNamespace(vi_path="x.vi")],
            lambda instruction, body: instruction + body, lambda instruction: 1000,
            "分析", "source", threading.Event(), None))
    assert run() == table and len(seen) == 2
    seen.clear()
    plan.accepts = lambda path: False
    assert "授权已变更" in run() and len(seen) == 1



def test_statement_answer_rechecks_output_slots_conditions_and_operand_order():
    from copy import deepcopy
    from lv_trans.agent.semantic_answer import statement_contract

    program = """# 入口：compare
# 接口声明 输入 连接板槽 9 "x" = NumInt32，入口缺省 0
# 接口声明 输出 连接板槽 1 "first" = NumInt32
# 接口声明 输出 连接板槽 0 "second" = NumInt32
# 直接调用的 VI：[]
def _lv_body_compare(x):
    if x >= 2:
        y = 7 - x
    else:
        y = x - 7
    return (y, x)
"""
    contract = statement_contract(program)
    answer = {"ports": [["input", 9, "x", "NumInt32", 0], ["output", 1, "first", "NumInt32"],
                        ["output", 0, "second", "NumInt32"]],
              "steps": [[0, "if", "", "x >= 2"], [1, "set", "y", "7 - x"], [0, "else", "", ""],
                        [1, "set", "y", "x - 7"], [0, "write", "first", "y"], [0, "write", "second", "x"]]}
    assert contract.checked_rows(json.dumps(answer))["ports"][0][0] == "输入"
    for section, index, cell, changed in (("ports", 0, 4, False), ("ports", 1, 1, 0), ("steps", 0, 3, "x > 2"),
                                           ("steps", 1, 3, "x - 7"), ("steps", 3, 0, 0),
                                           ("steps", 4, 3, "x"), ("steps", 5, 3, "x # always zero")):
        bad = deepcopy(answer)
        bad[section][index][cell] = changed
        assert contract.checked_rows(json.dumps(bad)) is None
    assert contract.checked_rows(json.dumps(dict(answer, extra="unchecked"))) is None
    assert contract.checked_rows(json.dumps(answer) + " additional explanation") is None
    assert contract.checked_rows(json.dumps(dict(answer, steps=answer["steps"][:-1]))) is None
    assert statement_contract(program.replace("return (y, x)", "return y")) is None
    assert statement_contract(program.replace("y = 7 - x", "arbitrary_side_effect(x)")) is None


def test_statement_answer_binds_synthetic_slot_name_to_original_panel_label():
    from lv_trans.agent.semantic_answer import statement_contract
    from scripts.verify_vi_answer_batch import visible_statements

    source = """# 入口：read_slot
# 接口声明 输入 连接板槽 9 "connector_slot_9"（标签 "IP Key"） = NumUInt16，入口缺省 0
# 接口声明 输出 连接板槽 3 "key" = NumUInt16
# 直接调用的 VI：[]
def _lv_body_read_slot(connector_slot_9):
    return connector_slot_9
"""
    contract = statement_contract(source)
    reply = dict(ports=contract.ports, steps=contract.steps)
    assert contract.checked_rows(json.dumps(reply)) is None
    reply["panel_labels"] = [["connector_slot_9", "IP Key"]]
    checked = contract.checked_rows(json.dumps(reply))
    assert checked == reply and visible_statements(contract.render(checked)) == checked
    reply["panel_labels"][0][1] = "IP Index"
    assert contract.checked_rows(json.dumps(reply)) is None

    source = source.replace('"key" = NumUInt16', '"key"（标签 "Key Out"） = NumUInt16')
    contract = statement_contract(source)
    labels = [["connector_slot_9", "IP Key"], ["key", "Key Out"]]
    for accepted in (labels, labels[:1]):
        checked = contract.checked_rows(json.dumps(dict(reply, panel_labels=accepted)))
        assert checked["panel_labels"] == accepted
        assert visible_statements(contract.render(checked)) == checked
    for rejected in (labels[1:], labels[::-1], labels + labels[1:], labels[:1] + [["key", "Fake"]]):
        assert contract.checked_rows(json.dumps(dict(reply, panel_labels=rejected))) is None


def test_statement_answer_requires_saved_unconsumed_tunnel_and_unwired_constant():
    import xml.etree.ElementTree as ET
    from lv_trans.agent.semantic_answer import statement_contract
    from lv_trans.saved_graph.direct_graph_frontend import unused_diagram_connections
    from scripts.verify_vi_answer_batch import original_unused_records, source_with_unused_records, visible_statements

    diagram = ET.fromstring("""<VI><root class="diag" uid="1"><nodeList>
      <n class="sRN" uid="2"><termList>
        <t class="term" uid="3"><dco class="bDConstDCO" uid="4">
          <typeDesc>TypeID(17)</typeDesc><ConstValue>FF80</ConstValue></dco></t>
        <t class="term" uid="5"/></termList></n>
      <n class="forLoop" uid="6"><termList><t class="term" uid="7"><dco uid="8"/></t></termList>
        <diagramList><d class="diag" uid="10"><signalList/></d></diagramList></n></nodeList>
      <signalList><s uid="11"><termList><t uid="5"/><t uid="7"/></termList></s></signalList></root>
      <dco class="lpTun" uid="8"><termList><t uid="9"/><t uid="7"/></termList></dco></VI>""")
    original = original_unused_records(diagram)
    notes = unused_diagram_connections(diagram)
    assert [r["text"] for r in original] == notes == [
        "图 1 中的常量端子 3 未接线，类型 TypeID(17)，保存字节 ff80。",
        "图 1 的接线 11 从端子 5 接入 forLoop 6 的外端子 7，内端子 9 未接线。"]
    source = ('# 入口：unused\n# 接口声明 输入 连接板槽 1 "x" = NumInt32\n'
              '# 接口声明 输出 连接板槽 2 "y" = NumInt32\n# 直接调用的 VI：[]\n'
              'def _lv_body_unused(x):\n    return x\n')
    contract = statement_contract(source_with_unused_records(source, original))
    answer = dict(ports=contract.ports, steps=contract.steps, unused_connections=notes)
    checked = contract.checked_rows(json.dumps(answer))
    assert checked == answer and visible_statements(contract.render(checked)) == answer
    for wrong in ([], notes[:1], list(reversed(notes)), [notes[0].replace("ff80", "0080"), notes[1]]):
        assert contract.checked_rows(json.dumps(dict(answer, unused_connections=wrong))) is None
    inner = diagram.find(".//d/signalList")
    inner.append(ET.fromstring('<s uid="12"><termList><t uid="9"/><t uid="13"/></termList></s>'))
    assert unused_diagram_connections(diagram) == notes[:1]


def test_statement_answer_retains_cluster_fields_panel_and_precision():
    from lv_trans.agent.semantic_answer import statement_contract

    source = """# 入口：field
# 接口声明 输入 连接板槽 9 "point" = Cluster(2字段)，入口缺省 null
# 接口声明 输出 仅面板 "result" = NumFloat32
# 接口字段 输入 "point".字段[0] "x" = NumFloat64
# 接口字段 输入 "point".字段[1] "y" = NumFloat32
# 直接调用的 VI：[]
def _lv_body_field(point):
    return _num.sgl(_front.field(point, 0, 'x'))
"""
    contract = statement_contract(source)
    assert contract.ports[-1][1] is None
    doc = dict(ports=contract.ports, steps=contract.steps, fields=contract.fields)
    assert contract.checked_rows(json.dumps(doc)) == doc
    for value in ([], list(reversed(contract.fields)), [contract.fields[0]] * 2):
        assert contract.checked_rows(json.dumps(dict(doc, fields=value))) is None
    assert statement_contract(source.replace('# 接口字段 输入 "point".字段[1] "y" = NumFloat32\n', '')) is None
    assert contract.checked_rows(json.dumps(dict(doc, steps=[[0, "write", "result", "_front.field(point, 0, 'x')"]]))) is None


def test_statement_pages_preserve_native_rows_across_branch_and_writes(monkeypatch):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.semantic_answer import statement_contract

    program = ('# 入口：page\n# 接口声明 输入 连接板槽 1 "x" = NumInt32\n'
               '# 接口声明 输出 连接板槽 2 "y" = NumInt32\n# 直接调用的 VI：[]\n'
               'def _lv_body_page(x):\n    if x:\n' + '        x = x + 1\n' * 140 +
               '    else:\n        x = 9\n    return x\n')
    check = statement_contract(program)
    pages = check.pages()
    assert len(pages) > 1 and [s for p in pages for s in p.steps] == check.steps
    whole, = joint._statement_pages(check, program, target_chars=20000)
    assert "第 142 项 else 的深度为 0" in whole[1]
    assert all(p.page_source(program).startswith("# 入口：page") for p in pages)
    assert statement_contract(program.replace("VI：[]", 'VI：["child.vi"]')) is None
    assert statement_contract(program.replace("VI：[]", 'VI：["child.vi"]'), ["child.vi"]) is not None
    job = SimpleNamespace(vi_path="page.vi", vi_name="page.vi")
    plan = SimpleNamespace(accepts=lambda path: True, tree_scope="完整范围")
    entries = [(job, "精简框图逻辑", check, program)]
    monkeypatch.setattr(joint, "available_calls", lambda rt: len(pages) + 1)

    def run(bad=False):
        replies = [dict(ports=p.ports, steps=p.steps) for p in pages]
        if bad:
            replies[-1] = dict(ports=check.ports, steps=[])
            replies.append(replies[-1])
        calls = []

        def send(messages, stop, **opts):
            calls.append(messages)
            assert not opts["emit_content"]
            yield from ()
            return {"content": json.dumps(replies[len(calls)-1]), "finish_reason": "stop"}

        runtime = SimpleNamespace(_stream_turn=send, termination=None)
        result = list(joint._stream_statement_jobs(runtime, plan, entries, lambda *p: p, lambda *p: 100000,
                                                   threading.Event(), None))
        return result, calls, runtime

    result, calls, runtime = run()
    assert len(result) == 1 and len(calls) == len(pages) and runtime.termination is None
    assert check.render(dict(ports=check.ports, steps=check.steps)) in result[0]
    result, calls, runtime = run(True)
    assert len(calls) == len(pages) + 1 and "未完成" in result[0] and "**接口**" not in result[0]
    assert runtime.termination.reason == joint.TerminationReason.FAILED


def test_large_field_type_reference_requires_exact_owner_and_type():
    from lv_trans.agent.semantic_answer import StatementContract

    name = "long_label_" * 30
    fields = ['输入 "a".字段[0] "x" = Cluster{"' + name + '": NumInt32}',
              '输出 "b".字段[0] "x" = Cluster{"' + name + '": NumUInt32}']
    contract = StatementContract([], [], fields)
    refs = contract.field_references()
    def read(items):
        return contract.checked_rows(json.dumps(dict(ports=[], steps=[], fields=items)))
    actual = read([refs[0], refs[1]])
    assert actual["fields"] == fields and actual["expanded_fields"] == [1, 2]
    assert "类型引用展开" in contract.render(actual)
    assert read([refs[1], refs[0]]) is None
    assert read([[refs[1][0], refs[0][1]], refs[1]]) is None
    assert read([refs[0], [refs[1][0], refs[0][1]]]) is None
    assert read([refs[0]]) is None
    assert "expanded_fields" not in read(fields)
    payload = dict(ports=[], steps=[], fields=[refs[0], refs[1]])
    declared = {key: fields[i][len(path) + 3:] for i, (path, key) in refs.items()}
    assert contract.checked_rows(json.dumps(dict(payload, types=declared))) == actual
    assert contract.checked_rows(json.dumps(dict(payload, **declared))) == actual
    for changed in ({"T1": declared["T1"]}, dict(declared, T1=declared["T2"]), dict(declared, types=declared)):
        assert contract.checked_rows(json.dumps(dict(payload, **changed))) is None
    for bad in ({}, {"T1": declared["T1"]}, dict(declared, T3=declared["T1"]),
                dict(declared, T1=declared["T2"]), [declared]):
        raw = json.dumps(dict(payload, types=bad))
        assert contract.checked_rows(raw) is None
        assert "types" in contract.repair_hint(raw)
    assert contract.checked_rows(json.dumps(dict(payload, types=declared, extra={}))) is None
    assert StatementContract([], [], []).checked_rows('{"ports":[],"steps":[],"types":{}}') is None



def test_joint_statement_group_checks_each_subject_before_delivery(monkeypatch):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.semantic_answer import statement_contract

    def source(name, value):
        return ('# 入口：' + name + '\n# 接口声明 输出 连接板槽 2 "y" = NumInt32\n'
                '# 直接调用的 VI：[]\ndef _lv_body_result():\n    return ' + str(value))

    entries = []
    for name, digit, value in (("one.vi", "1", 5), ("two.vi", "2", 6)):
        job = SimpleNamespace(vi_name=name, vi_path=name)
        text = source(name, value)
        entries.append((job, "精简框图逻辑（源 VI SHA-256 " + digit * 64 + "）", statement_contract(text), text))
    groups = joint._joint_statement_groups(entries, 1)
    assert len(groups) == 1 and len(groups[0]) == 2
    group = groups[0]
    docs = [[key, dict(ports=page.ports, steps=page.steps)] for _, page, _, _, key in group]
    assert joint._group_checked(group, json.dumps(dict(parts=docs)))[0] is not None
    assert joint._group_checked(group, json.dumps(dict(parts=docs[::-1])))[0] is None
    assert joint._group_checked(group, json.dumps(dict(parts=docs[:1])))[0] is None
    docs[0][1]["steps"] = docs[1][1]["steps"]
    assert joint._group_checked(group, json.dumps(dict(parts=docs)))[0] is None
    for name, digit in (("three.vi", "3"), ("four.vi", "4")):
        text = source(name, int(digit))
        entries.append((SimpleNamespace(vi_name=name, vi_path=name), "精简框图逻辑（源 VI SHA-256 " + digit * 64 + "）",
                        statement_contract(text), text))
    retry_groups = joint._joint_statement_groups(entries, 3)
    replies = ["当前附件和所给成员名称不同。"]
    for subset in retry_groups:
        documents = [[key, dict(ports=c.ports, steps=c.steps)] for _, c, _, _, key in subset]
        replies.append(json.dumps(dict(parts=documents) if len(subset) > 1 else documents[0][1]))
    used = []
    def respond(messages, stop, **opts):
        used.append(messages)
        yield from ()
        return {"content": replies[len(used)-1], "finish_reason": "stop"}
    monkeypatch.setattr(joint, "available_calls", lambda runtime: 4 - len(used))
    runtime = SimpleNamespace(_stream_turn=respond, termination=None)
    answer = list(joint._stream_statement_jobs(runtime, SimpleNamespace(accepts=lambda p: True, tree_scope="完整范围"), entries,
        lambda a, b: a + b, lambda *args: 100000, threading.Event(), None))
    assert len(used) == 1 + len(retry_groups) <= 4 and runtime.termination is None
    assert "内部子任务解析成员" in used[0] and "### four.vi" in answer[-1]


def test_nested_answer_material_preserves_whole_function_within_budget():
    from lv_trans.agent.joint_analysis import _nested_answer_material
    from lv_trans.agent.joint_analysis import encoded_text_chars

    program = "def _lv_body_leaf(flag, values):\n    if flag:\n        return []\n    return values\n"
    job = SimpleNamespace(depth=2, parse_degraded=False, vi_name="leaf.vi")
    views = [("精简框图逻辑", program)]
    material = _nested_answer_material([job], views, 5000)
    assert program in material and "leaf.vi" in material
    assert not _nested_answer_material([job], views, encoded_text_chars(material) - 1)
    assert not _nested_answer_material([job], [("精简框图逻辑（节选）", program)], 5000)
    names = ("ip_ao_scale", "ip_ao_offset", "calibration", "ao_calibration", "ao_start_index")
    rows = "".join('# 接口声明 输入 连接板槽 {} "{}" = test\n'.format(i, n) for i, n in enumerate(names))
    source = "# 入口：leaf.vi\n" + rows + "# 直接调用的 VI：无\n" + program
    example = _nested_answer_material([job], [("精简框图逻辑", source)], 5000)
    assert "ip_ao_offset=[]" in example and "实际覆盖记录数" in example
    assert "ip_ao_offset=[]" not in material
    job.depth = 1
    assert not _nested_answer_material([job], views, 5000)


def test_frame_capacity_follows_runtime_field_and_rejects_rebound_sources():
    from lv_trans.agent.joint_analysis import _frame_capacity_note

    source = """def _lv_body_test(target):
    target = default if target is None else target
    n = _front.field(_front.field(target, 0, "hardwareio"), 1, "ao")
    table = _front.initialize_array(0, [n])
    return table
"""
    assert _frame_capacity_note(source) == "数组 table 的初始化长度取自 target.hardwareio.ao。"
    assert _frame_capacity_note(source.replace("table", "value_25565")) == "数组的初始化长度取自 target.hardwareio.ao。"
    assert not _frame_capacity_note(source.replace("    table =", "    n = 48\n    table ="))
    assert not _frame_capacity_note(source.replace("default if target is None else target", "other"))
    assert not _frame_capacity_note(source.replace("[n]", "[n, n]"))


def test_frame_group_reserves_executable_excerpts_for_background_jobs(monkeypatch):
    from lv_trans.agent import joint_analysis as joint
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    paths = ["root.vi", "writer.vi", "a/shared.vi", "b/shared.vi", "library/unique.vi"]
    jobs = [SubVIAnalysisJob(path, "", depth=0 if i == 0 else 1) for i, path in enumerate(paths)]
    views = [("精简框图逻辑", "def _lv_body_job{}(x):\n    return x + {}\n".format(i, 701 + i))
             for i in range(len(jobs))]
    writer = "def _lv_body_writer(x):\n" + "".join("    x = x + {}\n".format(i) for i in range(280)) + "    return x\n"
    views[1] = ("精简框图逻辑", writer)
    requests = []

    def send(messages, stop, **options):
        requests.append(messages)
        yield "ok"
        return {"content": "ok", "finish_reason": "stop"}

    monkeypatch.setattr(joint, "available_calls", lambda runtime: 1)
    text = "".join(joint._stream_frame_sections(
        SimpleNamespace(_stream_turn=send), joint.JointVIAnalysis(jobs), jobs, views, {1: writer},
        "call_writer,", set(), 1, lambda *args: 1900, lambda instruction, body: body, threading.Event(), None))
    assert "0 个未提交" in text
    for path, token in (("a/shared.vi", 703), ("b/shared.vi", 704), ("unique.vi", 705)):
        assert path in requests[0] and "return x + {}".format(token) in requests[0]


    # Long nested field declarations must not evict a writer body that fits in full.
    declaration = '# 接口声明 输入 连接板槽 0 "source" = Cluster(80字段)\n'
    fields = "".join('# 接口字段 source.字段[{}] = NumInt32\n'.format(i) for i in range(80))
    program = "def _lv_body_writer(x):\n" + "".join("    x = x + {}\n".format(i) for i in range(48)) + "    return x\n"
    full = declaration + fields + program
    views[1] = ("精简框图逻辑", full)
    requests.clear()
    text = "".join(joint._stream_frame_sections(
        SimpleNamespace(_stream_turn=send), joint.JointVIAnalysis(jobs), jobs, views, {1: full},
        "call_writer,", set(), 1, lambda *args: 2300, lambda instruction, body: body, threading.Event(), None))
    assert "0 个未提交" in text
    assert declaration in requests[0] and program.strip() in requests[0]
    assert "return x + 703" in requests[0] and "return x + 704" in requests[0]


def test_large_interface_answer_links_to_complete_request_report(tmp_path):
    from types import SimpleNamespace
    from lv_trans.agent.joint_analysis import JointVIAnalysis, stream_joint_analysis
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob
    from lv_trans.saved_graph.saved_graph_workbench import SavedGraphWorkbenchRegistry

    path = str(tmp_path / "Large.vi")
    # UTF-8 bytes reach the publication threshold before character count does.
    field = '# 接口字段 输入 "source".字段[0] "字段" = ' + "测" * 50000
    source = "# 入口：large\n# 接口声明 输入 连接板槽 0 source = Cluster(1字段)\n" + field
    source += "\n# 直接调用的 VI：[]\ndef large():\n    return 42"
    job = SubVIAnalysisJob(vi_path=path, depth=0, pseudo_code="")
    plan = JointVIAnalysis([job], focused_view=("精简框图逻辑", source), accepts=lambda p: p == path)
    owner = SimpleNamespace(session=SimpleNamespace(workspace=SimpleNamespace(path=tmp_path)))
    def save(paths, content):
        assert paths == [path]
        return SavedGraphWorkbenchRegistry.save_interface_report(owner, content)
    client = SimpleNamespace(host=SimpleNamespace(materials=SimpleNamespace(save_interface_report=save)))
    answer = "".join(stream_joint_analysis(client, plan, "列出输入输出接口和完整框图代码", threading.Event(), None))
    files = list((tmp_path / "reports").glob("interfaces-*.md"))
    assert len(files) == 1 and str(files[0]) in answer and len(answer) < 1000
    result = files[0].read_text(encoding="utf-8")
    assert field[2:] in result and "    def large():\n        return 42" in result


def test_interface_scope_and_authority_at_delivery():
    from types import SimpleNamespace
    from lv_trans.agent.joint_analysis import JointVIAnalysis, _interface_targets, stream_joint_analysis
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob

    root = SubVIAnalysisJob(vi_path="D:/Main.vi", depth=0, pseudo_code="")
    ao = SubVIAnalysisJob(vi_path="D:/X_44_AO_Mapping.vi", depth=1, pseudo_code="")
    jobs = [root, ao]
    assert _interface_targets(jobs, '列出 "D:/Main.vi" 中 44_AO_Mapping 的接口') == [ao]
    assert _interface_targets(jobs, '列出所有子 VI 的接口') == [ao]
    assert _interface_targets(jobs, '列出 99_Missing 的接口') == []
    assert _interface_targets(jobs, '列出 Missing.vi 的接口') == []
    accepts = iter([True, False])
    plan = JointVIAnalysis([ao], accepts=lambda p: next(accepts),
                           focused_view=("精简框图逻辑", '# 入口：ao\n# 接口声明 输出 仅面板 secret\n# 直接调用的 VI：[]\n'))
    client = SimpleNamespace(host=SimpleNamespace(materials=SimpleNamespace()))
    result = "".join(stream_joint_analysis(client, plan, '列出 44_AO_Mapping 的接口', threading.Event(), None))
    assert "来源或授权已变更" in result and "secret" not in result
    assert client.termination.reason == TerminationReason.FAILED


def test_saved_graph_followup_synthesizes_one_group_of_multiple_vis(monkeypatch, tmp_path):
    from pathlib import Path

    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.saved_graph.saved_graph_budget import saved_graph_budget_profile

    sources = [tmp_path / "{}.vi".format(name) for name in ("SourceA", "SourceB", "SourceC")]
    for source in sources:
        source.touch()
    reports = {source: json.dumps({"vi_path": str(source), "data": "x" * 60000}) for source in sources}
    inspected = set()

    class MultiSavedRegistry(Registry):
        def _validated_vi_path(self, path):
            assert Path(path) in reports
            return Path(path)

        def _full_pseudo_for(self, path):
            return reports[Path(path)] if Path(path) in inspected else ""

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            path = Path(arguments["vi_path"])
            result = {"tool": name, "ok": True, "vi_path": str(path), "representation": "saved-graph-ir-json"}
            if name == "read_vi_section":
                return dict(result, total_chars=len(reports[path]), section_text=reports[path][:100])
            assert name == "inspect_vi"
            inspected.add(path)
            return dict(result, pseudo_total_chars=len(reports[path]), ir_file=path.name + "-ir.json")

    def group(tool):
        rows = []
        for index, source in enumerate(sources):
            arguments = {"vi_path": str(source)}
            if tool == "read_vi_section":
                arguments.update(offset=0, max_chars=500)
            rows.extend(tool_message(tool, arguments, "{}-{}".format(tool, index))["tool_calls"])
        return Response({"role": "assistant", "content": "", "tool_calls": rows})

    monkeypatch.setattr("lv_trans.agent.joint_analysis._logic_text",
                        lambda job: ("verified logic", "computed_result_{} = input + 1".format(job.vi_name)))
    sent = []
    replay(monkeypatch, [group("read_vi_section"), group("inspect_vi"),
                         Response({"role": "assistant", "content": "Combined answer"})], sent)
    config = EffectiveRunConfig(agent_fields={"max_agent_rounds": 3}, api_key="test-key")
    runtime = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000), run_configuration=config)
    ledger = TaskLedger("saved-vi-group", finite_profile=saved_graph_budget_profile())
    runtime.bind_execution_context(ExecutionContext(ledger))
    registry = MultiSavedRegistry()
    answer = "".join(runtime.agent_stream([{"role": "user", "content": "继续分析"}],
                                          threading.Event(), registry))
    assert "Combined answer" in answer and "3 个提交了完整逻辑文本或原文" in answer
    assert runtime.termination.reason == TerminationReason.COMPLETED
    assert ledger.observation()["model_call"] == len(sent) == 3
    assert "tools" not in sent[-1]
    assert [name for name, _ in registry.executed] == ["read_vi_section"] * 3 + ["inspect_vi"] * 3
    prompt = sent[-1]["messages"][-1]["content"]
    assert all("computed_result_{}".format(source.name) in prompt for source in sources)


def test_root_page_followup_sends_child_logic_to_model(monkeypatch, tmp_path):
    root, child = (tmp_path / name for name in ("Main.vi", "BCC.vi"))
    reports = {str(root): "main logic", str(child): "bcc_channel_flag = int(enabled)"}
    for path in (root, child):
        path.touch()
    tree_file = tmp_path / "tree.json"
    nodes = {str(path): dict(vi_path=str(path), status="succeeded", depth=depth,
                             resolved_children=[str(child)] if depth == 0 else [])
             for depth, path in enumerate((root, child))}
    tree_file.write_text(json.dumps(dict(representation="saved-graph-ir", root_path=str(root),
                                         nodes_by_path=nodes)), encoding="utf-8")

    class FrameRegistry(Registry):
        def _validated_vi_path(self, path):
            assert str(path) in reports
            return path

        def _full_pseudo_for(self, path):
            return reports[str(path)]

        def execute(self, name, arguments):
            assert name == "read_vi_section" and arguments["vi_path"] == str(root)
            return dict(tool=name, ok=True, vi_path=str(root), representation="saved-graph-ir-json",
                        total_chars=len(reports[str(root)]), section_text="main", logic_tree_file=str(tree_file))

    sent = []
    replay(monkeypatch, [Response(tool_message("read_vi_section", {"vi_path": str(root), "offset": 0})),
                         Response({"role": "assistant", "content": "逐帧答复"})], sent)
    runtime = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000))
    answer = "".join(runtime.agent_stream([{"role": "assistant", "content": "上轮只说明了主流程"},
                                           {"role": "user", "content": "完善各帧的详细逻辑"}],
                                          threading.Event(), FrameRegistry()))
    assert "2 个提交了完整逻辑文本或原文" in answer
    assert all(text in sent[-1]["messages"][-1]["content"] for text in reports.values())


def test_multiple_turns_keep_the_latest_analysis_roots(monkeypatch, tmp_path):
    roots = [tmp_path / (name + ".vi") for name in ("Filter", "Ramp", "Counter")]
    reports = {str(p): "logic_for_" + p.stem for p in roots}
    for p in roots:
        p.touch()

    class RunRegistry(Registry):
        def _validated_vi_path(self, path):
            assert str(path) in reports
            return path

        def _full_pseudo_for(self, path):
            return reports[str(path)]

        def execute(self, name, arguments):
            paths = arguments["vi_paths"] if name == "inspect_vi_batch" else [arguments["vi_path"]]
            self.executed.extend(paths)
            rows = [dict(tool="inspect_vi", vi_path=p, ok=True, representation="saved-graph-ir-json",
                         pseudo_total_chars=len(reports[p]), pseudo_code=reports[p]) for p in paths]
            return dict(tool=name, ok=True, results=rows) if name == "inspect_vi_batch" else rows[0]

    history = []
    turns = [('"{}"'.format(roots[0]), roots[:1]), ("继续分析", roots[:1]),
             ('"{}" "{}"'.format(*roots[1:]), roots[1:]), ("再详细解释一下", roots[1:]),
             ("继续", roots[1:]), ('返回 "{}"'.format(roots[0]), roots[:1]),
             ("继续写一封邮件", []), ("继续", [])]
    for question, expected in turns:
        history.append({"role": "user", "content": question})
        sent = []
        def respond(request, **kwargs):
            sent.append(json.loads(request.data)["messages"])
            return Response({"role": "assistant", "content": "分析结果"})
        monkeypatch.setattr("urllib.request.urlopen", respond)
        runtime = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=24000))
        registry = RunRegistry()
        answer = "".join(runtime.agent_stream(history, threading.Event(), registry))
        assert registry.executed == list(map(str, expected))
        assert "分析结果" in answer
        assert all(any(reports[str(path)] in str(messages) for messages in sent) for path in expected)
        history.extend(thaw(update.payload) for update in runtime.memory_updates)
        history.append({"role": "assistant", "content": answer})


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


def test_long_unused_constant_preserves_literal_bytes_and_explicit_default_frame():
    from lv_trans.agent.semantic_answer import StatementContract
    from scripts.verify_vi_answer_batch import visible_statements

    value = (b"\x00Stator q-axis Flux \xff" * 4).hex()
    note = "图 3 中的常量端子 1251 未接线，类型 TypeID(48)，保存字节 " + value + "。"
    case = dict(selector="ring", structure="219", default_diagram="227", labels=[[0, "227"], [1, "233"]])
    contract = StatementContract([["输入", 11, "ring", "NumUInt16"]], [[0, "write", "out", "ring"]], [], unused_connections=[note],
                                 case_frames=case, require_case_frames=True)
    parts = contract.unused_literal_parts()[0]
    raw = dict(ports=contract.ports, steps=contract.steps, case_frames=case, unused_connections=[parts])
    answer = contract.checked_rows(json.dumps(raw))
    assert answer and answer["unused_connections"] == [note]
    assert visible_statements(contract.render(answer)) == answer
    wrong = json.loads(json.dumps(raw))
    wrong["unused_connections"][0][1][1] = "Stator q-avis Flux "
    assert contract.checked_rows(json.dumps(wrong)) is None
    wrong["unused_connections"] = [note]
    wrong["case_frames"]["labels"][0][1] = "233"
    assert contract.checked_rows(json.dumps(wrong)) is None
    del wrong["case_frames"]
    assert contract.checked_rows(json.dumps(wrong)) is None


def test_final_string_matrix_requires_partial_and_all_empty_rows():
    from lv_trans.agent.joint_analysis import _string_row_padding, _valid_string_row_examples

    program = "def f(rows):\n    rows = _front.concatenate([rows], 2, '')\n    return rows"
    assert _string_row_padding(program)
    for change in (program.replace("[rows]", "[other]"), program.replace("2, ''", "1, ''"),
                   program.replace("2, ''", "2, 0"), program.replace("_front.", "external.")):
        assert not _string_row_padding(change)
    examples = '{"部分非空":[["A","B"],["",""],["",""],["",""]],"全部为空":[[],[],[],[]]}'
    assert _valid_string_row_examples(examples)
    assert not _valid_string_row_examples(examples.replace('["",""]', '[]', 1))
    assert not _valid_string_row_examples(examples.replace('"全部为空":', '"部分非空":null,"全部为空":'))
    assert not _valid_string_row_examples(examples + "\n" + examples)



@pytest.mark.parametrize("root_status,expected", [("succeeded", False), ("degraded", True)])
def test_dependency_error_does_not_discard_usable_root_logic(root_status, expected):
    from types import SimpleNamespace
    from lv_trans.agent.runtime import RuntimeCore

    root, child = "D:/source/root.vi", "D:/source/dependency.vi"
    raw = "r" * 25001
    state = SimpleNamespace(accepts=lambda path: True, begin=lambda paths: None)
    tree = {"representation": "saved-graph-ir", "root_path": root, "nodes_by_path": {
        root: {"vi_path": root, "status": root_status, "diagnostics": [], "resolved_children": [child], "depth": 0},
        child: {"vi_path": child, "status": "timed_out", "diagnostics": [], "resolved_children": [], "depth": 1}}}
    host = SimpleNamespace(analysis_state=state, materials=SimpleNamespace(
        read=lambda path: SimpleNamespace(pseudo=raw), read_tree=lambda path: tree))
    runtime = SimpleNamespace(host=host, profile=SimpleNamespace(max_input_chars=24000))
    result = {"ok": True, "vi_path": root, "degraded": True, "representation": "saved-graph-ir-json",
              "tool": "inspect_vi", "pseudo_total_chars": len(raw), "logic_tree_file": "root-tree.json"}
    plan = RuntimeCore._focused_saved_graph_plan(runtime, result, [], "帮我分析一下这个 VI 的逻辑。")
    assert plan.jobs[0].pseudo_code == raw and plan.jobs[0].parse_degraded is expected
    assert plan.unavailable_count == 1 and len(plan.jobs) == 1

@pytest.mark.parametrize("code,detail,history,reject_twice", [
    (400, "context_length_exceeded", True, False), (422, "prompt is too long", True, True),
    (413, "maximum context length", False, False), (400, "invalid schema", True, False),
    (403, "context_length_exceeded", True, False),
])
def test_context_refusal_only_retries_a_shorter_request(monkeypatch, code, detail, history, reject_twice):
    from lv_trans.agent.context import ContextBudgetExceeded
    from lv_trans.llm.protocol import ProviderRequestError

    client = AgentRuntime(ModelSettings(api_key="test-key"))
    sent = []

    def send(request, **kwargs):
        sent.append(json.loads(request.data))
        if len(sent) == 1 or reject_twice:
            raise urllib.error.HTTPError(request.full_url, code, "test", {}, BytesIO(detail.encode()))
        return Response({"role": "assistant", "content": "ok"})

    monkeypatch.setattr("urllib.request.urlopen", send)
    old = [{"role": "user", "content": "旧问"}, {"role": "assistant", "content": "历史" * 1500}]
    current = [{"role": "system", "content": "本轮必需规则"},
               {"role": "user", "content": "本轮问题", "_current_task": True},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "type": "function",
                "function": {"name": "inspect_vi", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "a", "content": "原始材料", "coverage_note_pending": True}]
    stream = client.stream((old if history else []) + current, threading.Event())
    if code == 403 or "schema" in detail:
        with pytest.raises(ProviderRequestError):
            list(stream)
        assert len(sent) == 1
    elif reject_twice or not history:
        with pytest.raises(ContextBudgetExceeded):
            list(stream)
        assert len(sent) == (2 if history else 1)
    else:
        assert "".join(stream) == "ok" and len(sent) == 2
        assert len(str(sent[1])) < len(str(sent[0]))
        assert "旧问" not in str(sent[1])
        assert all(word in str(sent[1]) for word in ("本轮必需规则", "本轮问题", "原始材料"))
        assert sent[1]["messages"][-2:] == sent[0]["messages"][-2:]
        assert client.execution_context.ledger.observation()["http_attempt"] == 2
