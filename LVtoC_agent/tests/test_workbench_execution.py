"""ExecutionEngine / WorkbenchService 请求执行语义测试（设计 §11.2）。

全部使用 fake client/registry/scheduler，不触碰 COM、远端模型或真实
%APPDATA%。覆盖 §12 execution/cancel 两行：多会话、排队取消、旧事件迟到、
worker 异常、pending approval 退出；normal 不 force、stale context、
broker handoff、SSE 断开不取消。
"""

from __future__ import annotations

import threading
from concurrent.futures import Future
from time import monotonic, sleep

import pytest

from lv_trans.workbench.approvals import ApprovalDecision, ApprovalService
from lv_trans.workbench.conversations import ConversationRepository
from lv_trans.workbench.errors import WorkbenchError
from lv_trans.workbench.events import CommittedEventHub, EventType
from lv_trans.workbench.execution import CancelHooks, ExecutionEngine
from lv_trans.workbench.models import RunStatus
from lv_trans.workbench.runs import RunCommitter, RunRepository
from lv_trans.workbench.service import WorkbenchService
from lv_trans.workbench.store import WorkbenchStore


# -- fakes ---------------------------------------------------------------------


class FakeScheduler:
    """可控调度器：submit 只入队，测试决定何时/何线程执行。"""

    def __init__(self):
        self._entries = []
        self._lock = threading.Lock()
        self._closed = False

    def submit(self, target, *, cancel_event=None, on_queued=None, **kwargs):
        future = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("fake scheduler is closed")
            self._entries.append({"future": future, "target": target})
        if on_queued is not None:
            on_queued()
        return future

    def cancel(self, future):
        with self._lock:
            entry = next(
                (item for item in self._entries if item["future"] is future), None
            )
        if entry is None or future.running() or future.done():
            return False
        future.cancel()
        return True

    def pending(self):
        with self._lock:
            return [item for item in self._entries if not item["future"].done()]

    def run_next(self):
        """在调用线程同步执行队首未完成任务。"""

        with self._lock:
            entry = next(
                (item for item in self._entries if not item["future"].done()), None
            )
        if entry is None:
            return False
        if not entry["future"].set_running_or_notify_cancel():
            return True
        try:
            entry["future"].set_result(entry["target"]())
        except BaseException as error:
            entry["future"].set_exception(error)
        return True

    def run_next_async(self):
        thread = threading.Thread(target=self.run_next, daemon=True)
        thread.start()
        return thread

    def close(self, *, wait=False):
        with self._lock:
            self._closed = True
            entries = list(self._entries)
        for entry in entries:
            if not entry["future"].done():
                entry["future"].cancel()
        if wait:
            for entry in entries:
                pass  # FakeScheduler 均在测试线程执行，无需 join


class ScriptedClient:
    """按脚本输出的 fake 模型客户端。"""

    def __init__(
        self,
        chunks=("你好", "，世界"),
        tool_script=(),
        reasoning_chunks=(),
        fail_with=None,
        gate=None,
        captured=None,
    ):
        self.chunks = list(chunks)
        self.tool_script = list(tool_script)
        self.reasoning_chunks = list(reasoning_chunks)
        self.fail_with = fail_with
        self.gate = gate  # threading.Event：流开始前等待（模拟长请求）
        self.captured = captured if captured is not None else {}
        self.calls = []

    def agent_stream(
        self, messages, stop_event, tool_registry, on_tool=None, on_reasoning=None
    ):
        self.calls.append({"messages": list(messages), "registry": tool_registry})
        self.captured["on_tool"] = on_tool
        self.captured["stop_event"] = stop_event
        if self.gate is not None:
            self.gate.wait(timeout=10)
        for item in self.tool_script:
            if on_tool is not None:
                on_tool(*item)
        for chunk in self.reasoning_chunks:
            if on_reasoning is not None:
                on_reasoning(chunk)
        for chunk in self.chunks:
            if stop_event.is_set():
                return
            yield chunk
        if self.fail_with is not None:
            raise self.fail_with


class ApprovalRegistry:
    """在 agent_stream 中经 attach_context 触发审批的 fake registry。"""

    def __init__(self, *, kind="path", tool_name="inspect_vi", summary=None):
        self.kind = kind
        self.tool_name = tool_name
        self.summary = summary if summary is not None else {"vi_path": "C:/x.vi"}
        self.context = None
        self.result = None

    def attach_context(self, execution):
        self.context = execution

    def agent_stream_entry(self):
        assert self.context is not None
        self.result = self.context.request_approval(
            self.kind, self.tool_name, self.summary
        )
        return self.result


class ApprovalClient:
    """调用 registry 审批入口的 fake 客户端。"""

    def __init__(self):
        self.calls = []

    def agent_stream(
        self, messages, stop_event, tool_registry, on_tool=None, on_reasoning=None
    ):
        self.calls.append(list(messages))
        approved = tool_registry.agent_stream_entry()
        if approved:
            yield "已批准"
        else:
            yield "已拒绝"


class _Harness:
    def __init__(self, tmp_path):
        self.scheduler = FakeScheduler()
        self.clients = []
        self.registries = []
        self.service = WorkbenchService.open(
            tmp_path / "workbench.db",
            launch_session="sess-1",
            client_factory=self._make_client,
            registry_factory=self._make_registry,
            scheduler_factory=lambda: self.scheduler,
        )

    def _make_client(self):
        raise AssertionError("client factory 必须由测试先行配置")

    def _make_registry(self):
        raise AssertionError("registry factory 必须由测试先行配置")

    def configure(self, client_builder, registry_builder=lambda: object()):
        self.service.engine._client_factory = client_builder
        self.service.engine._registry_factory = registry_builder

    def new_conversation(self, title="t"):
        return self.service.create_conversation(title)

    def send(self, conversation_id, text="hi", **kwargs):
        return self.service.send_message(conversation_id, text, **kwargs)

    def close(self):
        self.service.close()


def _wait_until(predicate, timeout=5.0, interval=0.01):
    end = monotonic() + timeout
    while monotonic() < end:
        if predicate():
            return True
        sleep(interval)
    return False


def _events_of(harness, conversation_id, request_id):
    return [
        envelope.type
        for envelope in harness.service.get_run_events(conversation_id, request_id)
    ]


# -- 基本执行流 ------------------------------------------------------------------


def test_queued_snapshot_and_idempotency_ignore_later_global_changes(tmp_path):
    from dataclasses import replace
    harness = _Harness(tmp_path)
    seen = []
    def factory(configuration):
        seen.append(configuration)
        return ScriptedClient()
    harness.configure(factory)
    conversation = harness.new_conversation()
    try:
        first = harness.send(conversation.id, "inspect", idempotency_key="same", skill_ids=["vi-inspection"],
                             config_summary={"provider": "GLM", "chat_revision": 0})
        before = first.config_summary["effective_config_digest"]
        harness.service.update_settings("chat", 0, {"provider": "DeepSeek"})
        harness.service.update_settings("agent", 0, {"supplemental_prompt": "changed", "enabled_skill_ids": []})
        state = harness.service.get_conversation_state(conversation.id)
        harness.service.save_conversation_state(conversation.id, state.revision, replace(state, agent_mode="manual"))
        retry = harness.send(conversation.id, "inspect", idempotency_key="same", skill_ids=["vi-inspection"],
                             config_summary={"provider": "DeepSeek", "chat_revision": 1})
        assert retry.request_id == first.request_id and len(seen) == 1
        assert retry.config_summary["effective_config_digest"] == before
        assert seen[0].agent_mode == "auto" and seen[0].chat_fields["provider"] == "GLM"
        assert seen[0].agent_fields["supplemental_prompt"] == ""
        assert len(harness.service.list_messages(conversation.id)) == 1
        with pytest.raises(WorkbenchError) as error:
            harness.send(conversation.id, "different", idempotency_key="same", skill_ids=["vi-inspection"])
        assert error.value.code.value == "idempotency_conflict"
        harness.scheduler.run_next()
    finally:
        harness.close()


def test_cancel_during_initialization_is_terminal_and_not_queued(tmp_path):
    harness = _Harness(tmp_path)
    entered, release = threading.Event(), threading.Event()
    client = ScriptedClient()
    canceled = []
    client.cancel = lambda: canceled.append(True)
    def factory(configuration):
        entered.set()
        assert release.wait(5)
        return client
    harness.configure(factory)
    conversation = harness.new_conversation()
    accepted, errors = [], []
    def submit():
        try:
            accepted.append(harness.send(conversation.id, idempotency_key="initializing"))
        except Exception as error:
            errors.append(error)
    thread = threading.Thread(target=submit)
    thread.start()
    try:
        assert entered.wait(5)
        record = harness.service.get_run_by_idempotency_key(conversation.id, "initializing")
        harness.service.cancel_run(conversation.id, record.request_id)
        release.set()
        thread.join(5)
        assert not errors and accepted[0].status == "canceled"
        assert canceled and not harness.scheduler.pending()
        assert len(harness.service.list_messages(conversation.id)) == 1
    finally:
        release.set()
        thread.join(5)
        harness.close()


def test_transport_exception_after_cancel_finishes_canceled_not_stuck(tmp_path):
    harness = _Harness(tmp_path)
    entered, closed = threading.Event(), threading.Event()
    class BrokenStreamClient(ScriptedClient):
        def cancel(self):
            closed.set()
        def agent_stream(self, messages, stop_event, tool_registry, **kwargs):
            entered.set()
            assert closed.wait(5)
            raise ConnectionResetError("fake transport closed")
            yield ""
    harness.configure(lambda: BrokenStreamClient())
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id)
        worker = harness.scheduler.run_next_async()
        assert entered.wait(5)
        harness.service.cancel_run(conversation.id, record.request_id)
        worker.join(5)
        assert not worker.is_alive()
        assert harness.service.get_run(conversation.id, record.request_id).status == "canceled"
        assert _events_of(harness, conversation.id, record.request_id).count(EventType.run_terminal) == 1
    finally:
        closed.set()
        harness.close()


def test_cancel_closes_generator_before_final_memory_capture(tmp_path):
    from lv_trans.agent.contracts import RunMemoryUpdate
    harness = _Harness(tmp_path)
    class ClosingClient(ScriptedClient):
        memory_updates = ()
        def agent_stream(self, messages, stop_event, tool_registry, **kwargs):
            try:
                stop_event.set()
                yield "canceled chunk"
            finally:
                self.memory_updates = (RunMemoryUpdate("finally", 1, {"content": "finalized"}),)
    harness.configure(lambda: ClosingClient())
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id)
        harness.scheduler.run_next()
        assert harness.service.get_run(conversation.id, record.request_id).status == "canceled"
        memory = [m for m in harness.service.list_messages(conversation.id) if m.kind == "tool_memory"]
        assert len(memory) == 1 and memory[0].payload["memory_key"] == "finally"
    finally:
        harness.close()


@pytest.mark.parametrize("reason,status", [("completed", "completed"), ("cancelled", "canceled"),
    ("failed", "failed"), ("deadline", "failed"), ("round_budget", "failed"),
    ("tool_budget", "failed"), ("context_budget", "failed")])
def test_runtime_termination_reason_is_terminal_and_detail_is_private(tmp_path, reason, status):
    from lv_trans.agent.contracts import TurnTermination, TerminationReason
    harness = _Harness(tmp_path)
    client = ScriptedClient(chunks=("partial synthesis",))
    client.termination = TurnTermination(TerminationReason(reason), "PRIVATE provider detail secret-path")
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id)
        harness.scheduler.run_next()
        record = harness.service.get_run(conversation.id, record.request_id)
        assert record.status == status
        if status == "failed":
            assert "[{}]".format(reason) in record.projection["error"]
        assert "PRIVATE" not in repr(record.projection)
        terminal = [e for e in harness.service.get_run_events(conversation.id, record.request_id) if e.type is EventType.run_terminal]
        assert len(terminal) == 1
        assert "PRIVATE" not in repr([e.payload for e in terminal])
    finally:
        harness.close()


def test_keyword_only_snapshot_client_factory(tmp_path):
    harness = _Harness(tmp_path)
    snapshots = []
    def factory(*, run_configuration):
        snapshots.append(run_configuration)
        return ScriptedClient()
    harness.configure(factory)
    conversation = harness.new_conversation()
    try:
        harness.send(conversation.id)
        assert len(snapshots) == 1 and snapshots[0].agent_mode == "auto"
        harness.scheduler.run_next()
    finally:
        harness.close()


def test_factory_internal_typeerror_is_terminal_not_retried(tmp_path):
    harness = _Harness(tmp_path)
    calls = []
    def factory(configuration):
        calls.append(configuration)
        raise TypeError("private initialization details")
    harness.configure(factory)
    conversation = harness.new_conversation()
    try:
        with pytest.raises(WorkbenchError) as error:
            harness.send(conversation.id, "hi", idempotency_key="init")
        assert error.value.code.value == "internal"
        record = harness.service.get_run_by_idempotency_key(conversation.id, "init")
        assert record.status == "failed" and len(calls) == 1
        retry = harness.send(conversation.id, "hi", idempotency_key="init")
        assert retry.request_id == record.request_id and len(calls) == 1
        assert len(harness.service.list_messages(conversation.id)) == 1
        assert "private initialization" not in repr(record.projection)
    finally:
        harness.close()


def test_ordinary_cancel_closes_only_matching_client_without_force(tmp_path):
    harness = _Harness(tmp_path)
    clients = []
    class CancelClient(ScriptedClient):
        def __init__(self):
            super().__init__()
            self.cancel_calls = 0
        def cancel(self):
            self.cancel_calls += 1
    def factory():
        client = CancelClient()
        clients.append(client)
        return client
    harness.configure(factory)
    first, second = harness.new_conversation(), harness.new_conversation()
    try:
        a, b = harness.send(first.id), harness.send(second.id)
        with pytest.raises(WorkbenchError):
            harness.service.cancel_run(second.id, a.request_id)
        assert [c.cancel_calls for c in clients] == [0, 0]
        harness.service.cancel_run(first.id, a.request_id)
        assert [c.cancel_calls for c in clients] == [1, 0]
        assert harness.service.get_run(second.id, b.request_id).status == "queued"
        assert EventType.run_force_cancel_requested not in _events_of(harness, first.id, a.request_id)
    finally:
        harness.close()


def test_explicit_memory_versions_finalize_and_project_latest(tmp_path):
    from lv_trans.agent.contracts import RunMemoryUpdate
    harness = _Harness(tmp_path)
    clients = []
    class MemoryClient(ScriptedClient):
        memory_updates = ()
        def agent_stream(self, messages, stop_event, tool_registry, **kwargs):
            self.calls.append(messages)
            messages.append({"kind": "tool_memory", "memory_key": "mutation", "content": "must not persist"})
            try:
                yield "ok"
            finally:
                self.memory_updates = (RunMemoryUpdate("same", len(clients), {"content": "latest", "subvi_paths": ["D:/child.vi"]}),)
    def factory():
        client = MemoryClient()
        clients.append(client)
        return client
    harness.configure(factory)
    conversation = harness.new_conversation()
    try:
        harness.send(conversation.id, "one")
        harness.scheduler.run_next()
        harness.send(conversation.id, "two")
        harness.scheduler.run_next()
        memory = [m for m in harness.service.list_messages(conversation.id) if m.kind == "tool_memory"]
        assert [m.payload["memory_version"] for m in memory] == [1, 2]
        assert all(m.payload["memory_key"] == "same" for m in memory)
        harness.send(conversation.id, "three")
        harness.scheduler.run_next()
        selected = [m for m in clients[-1].calls[0] if m.get("memory_key") == "same"]
        assert len(selected) == 1 and selected[0]["memory_version"] == 2
        assert selected[0]["subvi_paths"] == ["D:/child.vi"]
    finally:
        harness.close()


def test_submit_completes_with_events_and_messages(tmp_path):
    harness = _Harness(tmp_path)
    clients = []

    def build():
        client = ScriptedClient(chunks=("你好", "，世界"), reasoning_chunks=("思考中",))
        clients.append(client)
        return client

    harness.configure(build)
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "打个招呼")
        assert record.status == RunStatus.queued.value
        assert harness.scheduler.run_next() is True
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.completed.value
        types = _events_of(harness, conversation.id, record.request_id)
        # 头三个与末一个事件固定；中间文本批次数受 50ms 策略影响，只断言类型。
        assert types[:3] == [
            EventType.run_created,
            EventType.run_status,  # queued
            EventType.run_status,  # running
        ]
        assert types[-1] is EventType.run_terminal
        assert EventType.assistant_delta in types
        assert EventType.assistant_reasoning_delta in types
        messages = harness.service.list_messages(conversation.id)
        assert [message.role for message in messages] == ["user", "assistant"]
        assert messages[0].request_id == record.request_id
        assert messages[1].payload["content"] == "你好，世界"
        assert messages[1].payload["reasoning"] == "思考中"
        assert messages[1].payload["status"] == "completed"
    finally:
        harness.close()


def test_stage_and_sparse_output_are_committed_while_the_stream_is_waiting(tmp_path):
    from lv_trans.agent.contracts import AgentEvent
    from lv_trans.agent.runtime import RuntimeCore

    release = threading.Event()
    reached_wait = threading.Event()

    class StagedClient(ScriptedClient, RuntimeCore):
        def agent_stream(self, messages, stop_event, registry, on_tool=None, on_reasoning=None, *, on_event=None):
            for phase in ("planning", "reuse_vi", "responding", "responding"):
                on_event(AgentEvent("phase", data={"phase": phase}))
            on_reasoning("检查输入")
            yield "已读取主 VI。"
            reached_wait.set()
            assert release.wait(5)
            yield "开始总结。"

    harness = _Harness(tmp_path)
    # No callback can flush on the injected clock alone before the real timer fires.
    harness.service.engine._monotonic = lambda: 0.0
    harness.configure(lambda: StagedClient())
    conversation = harness.new_conversation()
    record = harness.send(conversation.id, "继续解析")
    worker = harness.scheduler.run_next_async()
    try:
        assert reached_wait.wait(5)
        def running():
            return harness.service.get_run(conversation.id, record.request_id)
        assert _wait_until(lambda: running().projection["text"] == "已读取主 VI。")
        live = running()
        assert live.status == "running" and live.phase == "responding"
        assert live.projection["reasoning"] == "检查输入"
        phases = [event.payload["phase"] for event in harness.service.get_run_events(conversation.id, record.request_id)
                  if event.type is EventType.run_status and event.payload["phase"]]
        assert phases == ["planning", "reuse_vi", "responding"]
    finally:
        release.set()
        worker.join(timeout=5)
        harness.close()


def test_tool_events_recorded_without_raw_args(tmp_path):
    captured = {}

    def build():
        return ScriptedClient(
            chunks=("完成",),
            tool_script=[
                ("start", "inspect_vi", {"vi_path": "C:/secret/ctl.vi", "extra": {"深": True}}),
                ("progress", "inspect_vi", {"phase": "parsing"}),
                ("progress", "inspect_vi", {"phase": "parsing"}),
                ("done", "inspect_vi", {"ok": True}),
            ],
            captured=captured,
        )

    harness = _Harness(tmp_path)
    harness.configure(build)
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "看一下")
        harness.scheduler.run_next()
        events = harness.service.get_run_events(conversation.id, record.request_id)
        types = [event.type for event in events]
        assert EventType.tool_started in types
        assert types.count(EventType.tool_progress) == 1
        assert EventType.tool_completed in types
        blob = repr([event.payload for event in events])
        assert "secret" not in blob  # raw args 绝不上事件（§3 规则 5）
        # 迟到的工具回调：终态后丢弃，不新增事件。
        last_sequence = harness.service.get_run(
            conversation.id, record.request_id
        ).last_sequence
        late = captured.get("on_tool")
        assert late is not None
        late("start", "inspect_vi", {"vi_path": "C:/late.vi"})
        assert (
            harness.service.get_run(conversation.id, record.request_id).last_sequence
            == last_sequence
        )
    finally:
        harness.close()


def test_submit_idempotent_and_conflict(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(chunks=("ok",)))
    conversation = harness.new_conversation()
    try:
        first = harness.send(conversation.id, "同一请求", idempotency_key="k1")
        second = harness.send(conversation.id, "同一请求", idempotency_key="k1")
        assert second.request_id == first.request_id
        assert len(harness.scheduler.pending()) == 1  # 幂等重入不重复入队
        with pytest.raises(WorkbenchError) as exc_info:
            harness.send(conversation.id, "不同内容", idempotency_key="k1")
        assert exc_info.value.code.value == "idempotency_conflict"
    finally:
        harness.close()


def test_active_run_blocks_second_submit(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(chunks=("ok",)))
    conversation = harness.new_conversation()
    try:
        harness.send(conversation.id, "第一")
        with pytest.raises(WorkbenchError) as exc_info:
            harness.send(conversation.id, "第二")
        assert exc_info.value.code.value == "active_run_exists"
    finally:
        harness.close()


def test_multi_conversation_runs_concurrently(tmp_path):
    made_clients = []
    made_registries = []

    harness = _Harness(tmp_path)
    harness.configure(
        lambda: (made_clients.append(ScriptedClient(chunks=("a",))) or made_clients[-1]),
        lambda: (made_registries.append(object()) or made_registries[-1]),
    )
    conversation_a = harness.new_conversation("a")
    conversation_b = harness.new_conversation("b")
    try:
        record_a = harness.send(conversation_a.id, "A")
        record_b = harness.send(conversation_b.id, "B")
        assert record_a.request_id != record_b.request_id
        harness.scheduler.run_next()
        harness.scheduler.run_next()
        assert (
            harness.service.get_run(conversation_a.id, record_a.request_id).status
            == RunStatus.completed.value
        )
        assert (
            harness.service.get_run(conversation_b.id, record_b.request_id).status
            == RunStatus.completed.value
        )
        # §3 规则 3：每个 run 新建 registry/client。
        assert len(made_clients) == 2
        assert len(made_registries) == 2
    finally:
        harness.close()


# -- 取消 ------------------------------------------------------------------------


def test_queued_cancel_never_starts_worker(tmp_path):
    force_calls = []

    def hooks(stop_event):
        return CancelHooks(
            request=lambda: True, force=lambda: force_calls.append(True) or True
        )

    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(chunks=("ok",)))
    harness.service.engine._hooks_factory = hooks
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "排队后取消")
        outcome = harness.service.cancel_run(conversation.id, record.request_id)
        assert outcome == "canceling"
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.canceled.value
        types = _events_of(harness, conversation.id, record.request_id)
        assert EventType.run_cancel_requested in types
        assert force_calls == []  # 普通取消绝不触发强停（§4.5）
    finally:
        harness.close()


def test_running_cancel_normal_never_force(tmp_path):
    force_calls = []
    request_calls = []
    gate = threading.Event()
    captured = {}

    def hooks(stop_event):
        return CancelHooks(
            request=lambda: request_calls.append(True) or True,
            force=lambda: force_calls.append(True) or True,
        )

    def build():
        return ScriptedClient(chunks=("慢",), gate=gate, captured=captured)

    harness = _Harness(tmp_path)
    harness.configure(build)
    harness.service.engine._hooks_factory = hooks
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "长请求")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: "stop_event" in captured)
        outcome = harness.service.cancel_run(conversation.id, record.request_id)
        assert outcome == "canceling"
        assert request_calls == [True]
        gate.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.canceled.value
        types = _events_of(harness, conversation.id, record.request_id)
        assert EventType.run_force_cancel_requested not in types
        assert force_calls == []
    finally:
        gate.set()
        harness.close()


def test_cancel_is_idempotent_and_stale_context_rejected(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(chunks=("ok",)))
    conversation = harness.new_conversation()
    other = harness.new_conversation("other")
    try:
        record = harness.send(conversation.id, "hi")
        harness.scheduler.run_next()
        assert (
            harness.service.cancel_run(conversation.id, record.request_id)
            == "already_terminal"
        )
        # stale context：错误会话的取消被拒绝，不影响原 run。
        with pytest.raises(WorkbenchError) as exc_info:
            harness.service.cancel_run(other.id, record.request_id)
        assert exc_info.value.code.value == "run_not_found"
        assert (
            harness.service.get_run(conversation.id, record.request_id).status
            == RunStatus.completed.value
        )
    finally:
        harness.close()


def test_sse_disconnect_does_not_cancel(tmp_path):
    captured = {}
    gate = threading.Event()

    def build():
        return ScriptedClient(chunks=("流",), gate=gate, captured=captured)

    harness = _Harness(tmp_path)
    harness.configure(build)
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "流式")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: "stop_event" in captured)
        subscription = harness.service.subscribe_events()
        subscription.drain()
        subscription.closed.set()  # 模拟 SSE 断开/EOF
        assert (
            harness.service.get_run(conversation.id, record.request_id).status
            == RunStatus.running.value
        )
        gate.set()
        worker.join(timeout=5)
        assert (
            harness.service.get_run(conversation.id, record.request_id).status
            == RunStatus.completed.value
        )
    finally:
        gate.set()
        harness.close()


# -- worker 异常与审批 ------------------------------------------------------------


def test_worker_exception_marks_failed(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(
        lambda: ScriptedClient(chunks=("部分",), fail_with=RuntimeError("模型崩溃"))
    )
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "会失败")
        harness.scheduler.run_next()
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.failed.value
        assert final.projection["error"] == "请求执行失败，请检查本地诊断"
        assert "模型崩溃" not in repr(final.projection)
        messages = harness.service.list_messages(conversation.id)
        assert messages[-1].payload["status"] == "failed"
        assert messages[-1].payload["content"] == "部分"
    finally:
        harness.close()


def test_approval_approve_and_deny(tmp_path):
    harness = _Harness(tmp_path)

    def build_registry():
        return ApprovalRegistry()

    conversation = harness.new_conversation()
    try:
        harness.configure(lambda: ApprovalClient(), build_registry)
        record = harness.send(conversation.id, "需要审批")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(
            lambda: harness.service.pending_approvals(conversation.id, record.request_id)
        )
        pending = harness.service.pending_approvals(conversation.id, record.request_id)
        assert pending[0].kind == "path"
        assert pending[0].tool_name == "inspect_vi"
        harness.service.decide_approval(
            pending[0].approval_id,
            ApprovalDecision.approved,
            conversation_id=conversation.id,
            request_id=record.request_id,
        )
        worker.join(timeout=5)
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.completed.value
        assert final.projection["text"] == "已批准"

        # deny：工具拒绝但请求正常完成。
        harness.configure(lambda: ApprovalClient(), build_registry)
        record2 = harness.send(conversation.id, "再批一次")
        worker2 = harness.scheduler.run_next_async()
        assert _wait_until(
            lambda: harness.service.pending_approvals(conversation.id, record2.request_id)
        )
        pending2 = harness.service.pending_approvals(conversation.id, record2.request_id)
        harness.service.decide_approval(
            pending2[0].approval_id,
            ApprovalDecision.denied,
            conversation_id=conversation.id,
            request_id=record2.request_id,
        )
        worker2.join(timeout=5)
        final2 = harness.service.get_run(conversation.id, record2.request_id)
        assert final2.status == RunStatus.completed.value
        assert final2.projection["text"] == "已拒绝"
    finally:
        harness.close()


def test_pending_approval_released_by_cancel(tmp_path):
    harness = _Harness(tmp_path)

    def build_registry():
        return ApprovalRegistry()

    harness.configure(lambda: ApprovalClient(), build_registry)
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "审批中取消")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(
            lambda: harness.service.pending_approvals(conversation.id, record.request_id)
        )
        pending = harness.service.pending_approvals(conversation.id, record.request_id)
        harness.service.cancel_run(conversation.id, record.request_id)
        worker.join(timeout=5)
        assert not worker.is_alive()
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.canceled.value
        snapshot = harness.service.approvals.get(pending[0].approval_id)
        assert snapshot.state == "canceled"
        with pytest.raises(WorkbenchError) as exc_info:
            harness.service.decide_approval(
                pending[0].approval_id,
                ApprovalDecision.approved,
                conversation_id=conversation.id,
                request_id=record.request_id,
            )
        assert exc_info.value.code.value == "approval_unavailable"
    finally:
        harness.close()


def test_pending_approval_released_by_shutdown(tmp_path):
    harness = _Harness(tmp_path)

    def build_registry():
        return ApprovalRegistry()

    harness.configure(lambda: ApprovalClient(), build_registry)
    conversation = harness.new_conversation()
    record = harness.send(conversation.id, "审批中关闭")
    worker = harness.scheduler.run_next_async()
    assert _wait_until(
        lambda: harness.service.pending_approvals(conversation.id, record.request_id)
    )
    summary = harness.service.shutdown(wait_timeout=2.0)
    worker.join(timeout=5)
    assert summary.stuck == ()
    assert (
        harness.service.runs.get_run(record.request_id).status
        == RunStatus.canceled.value
    )
    harness.service.close()  # shutdown 已收口，仅释放存储


def test_shutdown_stuck_run_stays_canceling(tmp_path):
    force_calls = []
    gate = threading.Event()
    captured = {}

    class HungClient(ScriptedClient):
        def agent_stream(self, *args, **kwargs):
            self.calls.append("hung")
            captured["started"] = True
            gate.wait(timeout=15)  # 无响应资源：忽略 stop_event
            yield "迟到"

    def hooks(stop_event):
        return CancelHooks(
            request=lambda: True, force=lambda: force_calls.append(True) or True
        )

    harness = _Harness(tmp_path)
    harness.configure(lambda: HungClient(gate=gate, captured=captured))
    harness.service.engine._hooks_factory = hooks
    conversation = harness.new_conversation()
    record = harness.send(conversation.id, "挂死")
    worker = harness.scheduler.run_next_async()
    assert _wait_until(lambda: captured.get("started"))
    summary = harness.service.shutdown(wait_timeout=0.3)
    assert record.request_id in summary.stuck
    # 如实保留 canceling，不伪称已关闭（§4.5）。
    assert (
        harness.service.runs.get_run(record.request_id).status
        == RunStatus.canceling.value
    )
    gate.set()
    worker.join(timeout=5)
    harness.service.close()


def test_submit_rejected_after_shutdown(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient())
    conversation = harness.new_conversation()
    try:
        harness.service.shutdown()
        with pytest.raises(WorkbenchError) as exc_info:
            harness.send(conversation.id, "关闭后")
        assert exc_info.value.code.value == "workbench_closing"
    finally:
        harness.close()


# -- 强停 challenge --------------------------------------------------------------


def test_force_challenge_issue_and_consume(tmp_path):
    force_calls = []
    gate = threading.Event()
    captured = {}

    def hooks(stop_event):
        return CancelHooks(
            request=lambda: True, force=lambda: force_calls.append(True) or True
        )

    def build():
        return ScriptedClient(chunks=("慢",), gate=gate, captured=captured)

    harness = _Harness(tmp_path)
    harness.configure(build)
    harness.service.engine._hooks_factory = hooks
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "长请求")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: "stop_event" in captured)
        challenge = harness.service.issue_force_challenge(
            conversation.id, record.request_id
        )
        assert "LabVIEW" in challenge.impact
        with pytest.raises(WorkbenchError) as exc_info:
            harness.service.consume_force_challenge(
                challenge_id=challenge.challenge_id,
                conversation_id=conversation.id,
                request_id=record.request_id,
                confirmed=False,
            )
        assert exc_info.value.code.value == "invalid_argument"
        # challenge 单次消费：重复消费无效。
        challenge2 = harness.service.issue_force_challenge(
            conversation.id, record.request_id
        )
        harness.service.consume_force_challenge(
            challenge_id=challenge2.challenge_id,
            conversation_id=conversation.id,
            request_id=record.request_id,
            confirmed=True,
        )
        assert force_calls == [True]
        with pytest.raises(WorkbenchError) as exc_info:
            harness.service.consume_force_challenge(
                challenge_id=challenge2.challenge_id,
                conversation_id=conversation.id,
                request_id=record.request_id,
                confirmed=True,
            )
        assert exc_info.value.code.value == "force_challenge_invalid"
        gate.set()
        worker.join(timeout=5)
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.status == RunStatus.canceled.value
        types = _events_of(harness, conversation.id, record.request_id)
        assert EventType.run_force_cancel_requested in types
    finally:
        gate.set()
        harness.close()


def test_force_challenge_rejects_wrong_identity(tmp_path):
    gate = threading.Event()
    captured = {}
    force_calls = []

    def build():
        return ScriptedClient(chunks=("慢",), gate=gate, captured=captured)

    harness = _Harness(tmp_path)
    harness.configure(build)
    conversation = harness.new_conversation()
    other = harness.new_conversation("other")
    harness.service.engine._hooks_factory = lambda stop_event: CancelHooks(
        request=lambda: True, force=lambda: force_calls.append(True) or True
    )
    try:
        record = harness.send(conversation.id, "长请求")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: "stop_event" in captured)
        challenge = harness.service.issue_force_challenge(
            conversation.id, record.request_id
        )
        for kwargs in (
            {
                "challenge_id": challenge.challenge_id,
                "conversation_id": other.id,
                "request_id": record.request_id,
            },
            {
                "challenge_id": challenge.challenge_id,
                "conversation_id": conversation.id,
                "request_id": "不存在",
            },
            {
                "challenge_id": "不存在",
                "conversation_id": conversation.id,
                "request_id": record.request_id,
            },
        ):
            with pytest.raises(WorkbenchError) as exc_info:
                harness.service.consume_force_challenge(confirmed=True, **kwargs)
            assert exc_info.value.code.value == "force_challenge_invalid"
        assert force_calls == []
        gate.set()
        worker.join(timeout=5)
    finally:
        gate.set()
        harness.close()


def test_force_challenge_expired(tmp_path):
    store = WorkbenchStore(tmp_path / "direct.db")
    conversations = ConversationRepository(store)
    runs = RunRepository(store)
    hub = CommittedEventHub()
    committer = RunCommitter(runs, hub)
    approvals = ApprovalService(launch_session="s")
    engine = ExecutionEngine(
        run_committer=committer,
        run_repository=runs,
        conversations=conversations,
        approvals=approvals,
        scheduler=FakeScheduler(),
        client_factory=lambda: ScriptedClient(chunks=("x",)),
        registry_factory=lambda: object(),
        hooks_factory=lambda stop_event: CancelHooks(request=lambda: True, force=lambda: True),
        force_ttl_seconds=-1.0,  # 立即过期
    )
    conversation = conversations.create()
    record = engine.submit(
        conversation_id=conversation.id,
        idempotency_key="k",
        request_digest="d",
        messages=[{"role": "user", "content": "x"}],
        user_text="x",
    )
    try:
        challenge = engine.issue_force_challenge(
            conversation_id=conversation.id, request_id=record.request_id
        )
        with pytest.raises(WorkbenchError) as exc_info:
            engine.consume_force_challenge(
                challenge_id=challenge.challenge_id,
                conversation_id=conversation.id,
                request_id=record.request_id,
                confirmed=True,
            )
        assert exc_info.value.code.value == "force_challenge_invalid"
        # 强停对已终态 run 不签发。
        engine.cancel(conversation_id=conversation.id, request_id=record.request_id)
        with pytest.raises(WorkbenchError) as exc_info:
            engine.issue_force_challenge(
                conversation_id=conversation.id, request_id=record.request_id
            )
        assert exc_info.value.code.value == "run_already_terminal"
    finally:
        store.close()


def test_no_safe_force_hook_cannot_issue_challenge_or_change_run(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient())
    harness.service.engine._hooks_factory = lambda event: CancelHooks(request=lambda: True, force=None)
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "queued")
        with pytest.raises(WorkbenchError) as caught:
            harness.service.issue_force_challenge(conversation.id, record.request_id)
        assert caught.value.code.value == "forbidden"
        assert harness.service.engine._challenges == {}
        assert harness.service.get_run(conversation.id, record.request_id).status == RunStatus.queued.value
        assert EventType.run_force_cancel_requested not in _events_of(harness, conversation.id, record.request_id)
        harness.service.cancel_run(conversation.id, record.request_id)
        assert harness.service.get_run(conversation.id, record.request_id).status == RunStatus.canceled.value
    finally:
        harness.close()


@pytest.mark.parametrize("outcome", ["false", "raise", "unavailable"])
def test_failed_force_hook_never_reports_success(tmp_path, outcome):
    gate, captured, actions = threading.Event(), {}, []
    def force():
        actions.append("force")
        if outcome == "raise":
            raise RuntimeError("unsafe process identity")
        return False
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(gate=gate, captured=captured))
    harness.service.engine._hooks_factory = lambda event: CancelHooks(request=lambda: True, force=force)
    conversation = harness.new_conversation()
    worker = None
    try:
        record = harness.send(conversation.id, "long")
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: "stop_event" in captured)
        challenge = harness.service.issue_force_challenge(conversation.id, record.request_id)
        if outcome == "unavailable":
            harness.service.engine._handles[record.request_id].execution.force_cancel = None
        with pytest.raises(WorkbenchError) as caught:
            harness.service.consume_force_challenge(challenge_id=challenge.challenge_id,
                conversation_id=conversation.id, request_id=record.request_id, confirmed=True)
        assert caught.value.code.value == "forbidden"
        assert actions == ([] if outcome == "unavailable" else ["force"])
        assert captured["stop_event"].is_set() == (outcome != "unavailable")
        with pytest.raises(WorkbenchError) as caught:
            harness.service.consume_force_challenge(challenge_id=challenge.challenge_id,
                conversation_id=conversation.id, request_id=record.request_id, confirmed=True)
        assert caught.value.code.value == "force_challenge_invalid"
    finally:
        gate.set()
        if worker is not None:
            worker.join(5)
            assert not worker.is_alive()
        harness.close()


# -- 重启语义 --------------------------------------------------------------------


def test_open_marks_stale_runs_interrupted(tmp_path):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(chunks=("ok",)))
    conversation = harness.new_conversation()
    record = harness.send(conversation.id, "重启前入队")
    harness.service._store.close()  # 模拟进程退出（未执行 queued run）

    reopened = WorkbenchService.open(
        tmp_path / "workbench.db",
        launch_session="sess-2",
        client_factory=lambda: ScriptedClient(),
        registry_factory=lambda: object(),
        scheduler_factory=FakeScheduler,
    )
    try:
        assert reopened.interrupted_runs == (record.request_id,)
        assert (
            reopened.get_run(conversation.id, record.request_id).status
            == RunStatus.interrupted.value
        )
    finally:
        reopened.close()


# -- U4 trusted tool results / artifact delivery (all offline) ------------------


class TrustedRegistryClient:
    """Fake provider; executes the production registry, not forged callbacks."""

    def __init__(self, tool_name, arguments, *, repeat=1, after_execute=None):
        self.tool_name = tool_name
        self.arguments = arguments
        self.repeat = repeat
        self.after_execute = after_execute
        self.registry = None
        self.on_tool = None

    def agent_stream(self, messages, stop_event, tool_registry, on_tool=None, on_reasoning=None):
        self.registry = tool_registry
        self.on_tool = on_tool
        tool_registry.authorize_from_messages(messages)
        for _ in range(self.repeat):
            on_tool("start", self.tool_name, self.arguments)
            result = tool_registry.execute(self.tool_name, self.arguments)
            on_tool("done", self.tool_name, result)
            on_tool("done", self.tool_name, result)  # duplicate done is ignored
        if self.after_execute:
            self.after_execute(tool_registry)
        yield "工具已返回；生成不代表编译或行为验证。"


def _trusted_setup(tmp_path, monkeypatch, *, name, result, target="", repeat=1, grant=True):
    from lv_trans import desktop_tools
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.workbench.service import ATTACHMENT_GRANT_PURPOSE

    monkeypatch.setattr(desktop_tools, "log_event", lambda *args, **kwargs: None)
    method = {"inspect_vi": "_inspect_vi", "convert_vi": "_convert_dependency_closure"}[name]
    monkeypatch.setattr(WorkbenchToolRegistry, method, lambda *args, **kwargs: result)
    root = tmp_path / "out"
    root.mkdir(exist_ok=True)
    vi_file = tmp_path / "Main.vi"
    vi_file.write_bytes(b"fake VI; never extracted")
    arguments = {"vi_path": str(vi_file)}
    if target:
        arguments["target"] = target
    client = TrustedRegistryClient(name, arguments, repeat=repeat)
    harness = _Harness(tmp_path)
    harness.configure(lambda: client, lambda: WorkbenchToolRegistry(
        com_broker=object(), conversations=harness.service.conversations, output_root=root,
    ))
    conversation = harness.new_conversation()
    if grant:
        issued = harness.service.grants.issue(conversation_id=conversation.id,
            purpose=ATTACHMENT_GRANT_PURPOSE, kind="file", path=str(vi_file))
        harness.service.apply_grants_to_policy(conversation.id, attachment_grant_ids=[issued.grant_id])
    text = '转换为 {} "{}"'.format(target, vi_file) if target else '解析 "{}"'.format(vi_file)
    return harness, conversation, client, text


def _proof(path, *, target="python", status="succeeded", **extra):
    return dict(target=target, generated=True, source_file=str(path), status=status,
                contract="passed", code_review="passed", lowering="SUCCESS",
                syntax="passed" if target == "python" else "not_run",
                compile="not_run", runtime="not_run", behavior="not_run", **extra)


def test_conversion_code_artifacts_require_completed_review(tmp_path):
    from lv_trans.workbench.tool_results import adapt_tool_result

    source = tmp_path / "generated.py"
    source.write_text("print(1)\n", encoding="utf-8")
    for review in (None, "not_verified", "failed"):
        proof = _proof(source)
        if review is None:
            proof.pop("code_review")
        else:
            proof["code_review"] = review
        result = {"ok": True, "target": "python", "source_file": str(source),
                  "requested_artifact": proof, "requested_target_status": "succeeded"}
        adapted = adapt_tool_result("convert_vi", result, output_root=str(tmp_path), target="python")
        assert all(artifact.kind != "code" for artifact in adapted.artifacts)
    proof["code_review"] = "passed"
    result["requested_artifact"] = proof
    adapted = adapt_tool_result("convert_vi", result, output_root=str(tmp_path), target="python")
    assert [artifact.backend_path for artifact in adapted.artifacts if artifact.kind == "code"]


def test_trusted_production_inspect_artifact_before_terminal_and_replay(tmp_path, monkeypatch):
    root = tmp_path / "out"
    root.mkdir()
    report = root / "logic_tree.json"
    report.write_text('{"schema_version":2}', encoding="utf-8")
    result = {"tool": "inspect_vi", "ok": True, "degraded": False, "errors": [],
              "logic_tree": {"logic_tree_file": str(report)}, "pseudo_code": "secret-pseudo"}
    harness, conversation, client, text = _trusted_setup(
        tmp_path, monkeypatch, name="inspect_vi", result=result, repeat=2)
    try:
        subscription = harness.service.subscribe_events()
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        events = harness.service.get_run_events(conversation.id, record.request_id)
        terminal = events[-1]
        registered = harness.service.list_run_artifacts(conversation.id, record.request_id)
        assert len(registered) == 1  # identical trusted paths dedup across tool calls
        artifact = registered[0]
        assert artifact.kind == "report" and artifact.target == ""
        assert artifact.manifest["output_root"] == str(root.resolve())
        artifact_events = [e for e in events if e.type in {EventType.artifact_updated, EventType.artifact_report_available}]
        assert len(artifact_events) == 2
        assert all(e.sequence < terminal.sequence for e in artifact_events)
        assert terminal.type is EventType.run_terminal
        live = subscription.drain()
        assert [e.to_dict() for e in live] == [e.to_dict() for e in events]
        assert sum(e.type is EventType.tool_completed for e in events) == 2
        assert "secret-pseudo" not in repr([e.payload for e in events])
        assert str(root) not in repr([e.payload for e in artifact_events])
        assert harness.service.preview_artifact(conversation.id, record.request_id, artifact.artifact_id).text == '{"schema_version":2}'
        revealed = []
        harness.service.reveal_artifact(conversation.id, record.request_id, artifact.artifact_id, adapter=revealed.append)
        assert revealed == [str(root.resolve())]
        other = harness.new_conversation("other")
        with pytest.raises(WorkbenchError):
            harness.service.preview_artifact(other.id, record.request_id, artifact.artifact_id)
        # A real late execute still cannot publish after terminal, nor can callbacks.
        from lv_trans.application.context import TaskEndedError
        ledger = client.registry._execution_context.ledger
        before_calls = ledger.observation()['tool_call']
        with pytest.raises(TaskEndedError):
            client.registry.execute("inspect_vi", client.arguments)
        assert ledger.observation()['tool_call'] == before_calls
        client.on_tool("start", "inspect_vi", {})
        client.on_tool("done", "inspect_vi", result)
        assert len(harness.service.list_run_artifacts(conversation.id, record.request_id)) == 1
        assert harness.service.get_run(conversation.id, record.request_id).last_sequence == terminal.sequence
        report.write_text("changed", encoding="utf-8")
        with pytest.raises(WorkbenchError) as exc:
            harness.service.preview_artifact(conversation.id, record.request_id, artifact.artifact_id)
        assert exc.value.code.value == "artifact_changed"
    finally:
        harness.close()


def test_trusted_c_generated_python_and_c_proofs_stay_separate(tmp_path, monkeypatch):
    root = tmp_path / "out"
    root.mkdir()
    python_file = root / "main.py"
    c_file = root / "main.c"
    header = root / "main.h"
    report = root / "main.c.json"
    for file in (python_file, c_file, header, report):
        file.write_text("fake generated fixture", encoding="utf-8")
    python_proof = _proof(python_file)
    c_proof = _proof(c_file, target="c", status="not_verified", header_file=str(header), report_file=str(report))
    c_proof["contract"] = {"status": "passed", "violations": [], "internal": "secret-contract-details"}
    result = {"tool": "convert_vi", "target": "c", "ok": True, "degraded": True,
              "source_file": str(python_file), "requested_artifact": c_proof,
              "requested_target_status": "not_verified", "errors": [],
              "validation": {"syntax_ok": True, "result_ok": True,
                             "artifacts": {"python": python_proof, "c": c_proof},
                             "c_files": [str(c_file), str(header)]},
              "generated_source": "secret-source", "c_sources": {str(c_file): "secret-source"}}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="convert_vi", result=result, target="c")
    try:
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        artifacts = harness.service.list_run_artifacts(conversation.id, record.request_id)
        assert len(artifacts) == 4
        codes = [a for a in artifacts if a.kind == "code"]
        assert [a.target for a in codes].count("c") == 2
        assert [a.target for a in codes].count("python") == 1
        for artifact in codes:
            proof = artifact.manifest["proof"]
            assert proof["generated"] is True
            assert proof["contract"] == "passed"
            assert "secret-contract" not in repr(artifact.manifest)
            assert proof["compile"] == proof["runtime"] == proof["behavior"] == "not_run"
            assert proof["syntax"] == ("passed" if artifact.target == "python" else "not_run")
        events = harness.service.get_run_events(conversation.id, record.request_id)
        completed = [e for e in events if e.type is EventType.tool_completed]
        assert completed[0].payload["ok"] is False
        assert any(e.payload.get("phase") == "degraded" for e in events)
        assert events[-1].payload["status"] == "completed"  # conversation delivery, not conversion success
        assert "secret-source" not in repr([e.payload for e in events])
        assert all(e.sequence < events[-1].sequence for e in events if e.type is EventType.artifact_updated)
    finally:
        harness.close()


@pytest.mark.parametrize("result, expected", [
    ({"ok": False}, "failed"),
    ({"ok": True, "errors": ["private-path/secret-provider-response"]}, "failed"),
    ({"ok": True, "error": "api_key=secret"}, "failed"),
    ({"ok": True, "degraded": True}, "degraded"),
    ({"ok": True, "canceled": True}, "canceled"),
    ({}, "failed"),
])
def test_tool_callback_status_normalization_and_sanitization(tmp_path, result, expected):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(tool_script=[("start", "inspect_vi", {}), ("done", "inspect_vi", result)]))
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "parse")
        harness.scheduler.run_next()
        final = harness.service.get_run(conversation.id, record.request_id)
        tool = final.projection["tools"][0]
        if expected == "failed":
            assert tool["status"] == "failed"
            assert tool["error"] == "工具执行失败，请查看产物报告"
        else:
            assert tool["ok"] is False and tool["phase"] == expected
        blob = repr([e.payload for e in harness.service.get_run_events(conversation.id, record.request_id)])
        assert "secret-provider" not in blob and "api_key" not in blob
    finally:
        harness.close()


def test_markdown_and_forged_tool_paths_never_register(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    source = root / "result.py"
    source.write_text("x=1", encoding="utf-8")
    harness = _Harness(tmp_path)
    # on_tool is provider-facing: even a perfectly shaped result isn't trusted.
    harness.configure(lambda: ScriptedClient(chunks=("[result]({})".format(source),), tool_script=[
        ("start", "convert_vi", {"vi_path": "secret.vi"}),
        ("done", "convert_vi", {"ok": True, "target": "python", "source_file": str(source),
                                  "requested_artifact": _proof(source), "requested_target_status": "succeeded"}),
    ]))
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "convert python")
        harness.scheduler.run_next()
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
        assert EventType.artifact_updated not in _events_of(harness, conversation.id, record.request_id)
    finally:
        harness.close()


@pytest.mark.parametrize("decision", ["approved", "denied", "canceled"])
def test_trusted_execute_preserves_path_permission_gate(tmp_path, monkeypatch, decision):
    from lv_trans.workbench.production import WorkbenchToolRegistry
    root = tmp_path / "out"
    root.mkdir()
    report = root / "tree.json"
    report.write_text("{}", encoding="utf-8")
    result = {"ok": True, "logic_tree": {"logic_tree_file": str(report)}}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="inspect_vi", result=result, grant=False)
    calls = []
    monkeypatch.setattr(WorkbenchToolRegistry, "_inspect_vi", lambda *args, **kwargs: calls.append(True) or result)
    try:
        record = harness.send(conversation.id, text)
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: harness.service.pending_approvals(conversation.id, record.request_id))
        pending = harness.service.pending_approvals(conversation.id, record.request_id)[0]
        assert pending.kind == "path" and pending.summary["vi_path"] == client.arguments["vi_path"]
        assert worker.is_alive() and calls == []
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
        assert EventType.approval_requested in _events_of(harness, conversation.id, record.request_id)
        if decision == "canceled":
            harness.service.cancel_run(conversation.id, record.request_id)
        else:
            harness.service.decide_approval(pending.approval_id, ApprovalDecision(decision),
                conversation_id=conversation.id, request_id=record.request_id)
        worker.join(5)
        assert not worker.is_alive()
        status = harness.service.get_run(conversation.id, record.request_id).status
        if decision == "approved":
            assert status == "completed" and calls == [True]
            assert len(harness.service.list_run_artifacts(conversation.id, record.request_id)) == 1
        else:
            assert status == ("canceled" if decision == "canceled" else "failed")
            assert calls == [] and harness.service.list_run_artifacts(conversation.id, record.request_id) == []
    finally:
        harness.close()


@pytest.mark.parametrize("bad_path", ["outside", "missing"])
def test_trusted_registration_uses_frozen_policy_root_not_result_root(tmp_path, monkeypatch, bad_path):
    root = tmp_path / "out"
    root.mkdir()
    file = tmp_path / "outside.py" if bad_path == "outside" else root / "missing.py"
    if bad_path == "outside":
        file.write_text("x=1", encoding="utf-8")
    proof = _proof(file)
    result = {"ok": True, "target": "python", "source_file": str(file), "requested_artifact": proof,
              "requested_target_status": "succeeded", "output_dir": str(tmp_path), "errors": []}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="convert_vi", result=result, target="python")
    try:
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
        final = harness.service.get_run(conversation.id, record.request_id)
        assert final.projection["tools"][0]["status"] == "failed"
        assert str(file) not in repr(final.projection["tools"])
    finally:
        harness.close()


def test_batch_and_dependency_allowlist_and_target_failure(tmp_path):
    from lv_trans.workbench.tool_results import adapt_tool_result, normalize_tool_status

    root = tmp_path / "out"
    source = root / "one.py"
    proof = _proof(source)
    member = {"ok": True, "target": "python", "source_file": str(source), "requested_artifact": proof,
              "requested_target_status": "succeeded", "record_file": str(root / "extract.json"),
              "agent_parse": {"ir_file": str(root / "ir.json"), "summary_file": str(root / "summary.json")}}
    for field, name in (("results", "convert_vi_batch"), ("dependency_results", "convert_vi")):
        result = {"ok": True, "target": "python", field: [member], "report_file": str(root / "batch.json"),
                  "raw": {"source_file": str(root / "forged.py")}, "text": "[fake]({})".format(root / "fake.py")}
        if name == "convert_vi":
            result.update(requested_artifact=proof, requested_target_status="succeeded")
        adapted = adapt_tool_result(name, result, output_root=str(root), target="python")
        assert adapted.status == "succeeded"
        paths = {a.backend_path for a in adapted.artifacts}
        assert paths == {str(source), str(root / "extract.json"), str(root / "ir.json"), str(root / "summary.json"), str(root / "batch.json")}
        member["requested_target_status"] = "failed"
        assert normalize_tool_status(name, result) == "failed"
        member["requested_target_status"] = "succeeded"
    for name in ("inspect_vi_batch", "inspect_vi_folder"):
        value = {"ok": True, "results": [member], "agent_report_file": str(root / "agent.json")}
        paths = {a.backend_path for a in adapt_tool_result(name, value, output_root=str(root)).artifacts}
        assert str(source) not in paths
        assert str(root / "agent.json") in paths
    # Forged success cannot borrow Python's syntax/result_ok for a C target.
    assert normalize_tool_status("convert_vi", {"ok": True, "target": "c", "validation": {"syntax_ok": True, "result_ok": True}}) == "failed"
    assert adapt_tool_result("unknown", {"report_file": str(root / "secret.json")}, output_root=str(root)).artifacts == ()


def test_trusted_artifact_and_event_committed_before_publication(tmp_path, monkeypatch):
    root = tmp_path / "out"
    root.mkdir()
    report = root / "tree.json"
    report.write_text("{}", encoding="utf-8")
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="inspect_vi",
        result={"ok": True, "logic_tree": {"logic_tree_file": str(report)}})
    original = harness.service._hub.publish
    observed = []

    def publish(envelope):
        if envelope.type is EventType.artifact_updated:
            artifact = harness.service.get_artifact(conversation.id, envelope.request_id, envelope.payload["artifact_id"])
            assert artifact.request_id == envelope.request_id
            replay = harness.service.get_run_events(conversation.id, envelope.request_id)
            assert any(event.sequence == envelope.sequence and event.payload == envelope.payload for event in replay)
            assert harness.service.get_run(conversation.id, envelope.request_id).status == "running"
            observed.append(artifact.artifact_id)
        original(envelope)

    monkeypatch.setattr(harness.service._hub, "publish", publish)
    try:
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        assert len(observed) == 1
        assert harness.service.get_run(conversation.id, record.request_id).status == "completed"
    finally:
        harness.close()


def test_trusted_regeneration_does_not_reuse_stale_file_proof(tmp_path, monkeypatch):
    from lv_trans.workbench.production import WorkbenchToolRegistry

    root = tmp_path / "out"
    root.mkdir()
    report = root / "tree.json"
    result = {"ok": True, "logic_tree": {"logic_tree_file": str(report)}}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="inspect_vi", result=result, repeat=2)
    calls = []

    def regenerate(*args):
        calls.append(True)
        report.write_text(str(len(calls)), encoding="utf-8")
        return result

    monkeypatch.setattr(WorkbenchToolRegistry, "_inspect_vi", regenerate)
    try:
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        artifacts = harness.service.list_run_artifacts(conversation.id, record.request_id)
        assert len(artifacts) == 2
        old, new = artifacts
        with pytest.raises(WorkbenchError):
            harness.service.preview_artifact(conversation.id, record.request_id, old.artifact_id)
        assert harness.service.preview_artifact(conversation.id, record.request_id, new.artifact_id).text == "2"
        assert sum(e.type is EventType.artifact_updated for e in harness.service.get_run_events(conversation.id, record.request_id)) == 2
    finally:
        harness.close()


def test_cancellation_before_backend_result_blocks_registration(tmp_path, monkeypatch):
    from lv_trans.workbench.production import WorkbenchToolRegistry

    root = tmp_path / "out"
    root.mkdir()
    report = root / "tree.json"
    report.write_text("{}", encoding="utf-8")
    result = {"ok": True, "logic_tree": {"logic_tree_file": str(report)}}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="inspect_vi", result=result)
    try:
        record = harness.send(conversation.id, text)

        def canceled_backend(*args):
            harness.service.cancel_run(conversation.id, record.request_id)
            return result

        monkeypatch.setattr(WorkbenchToolRegistry, "_inspect_vi", canceled_backend)
        harness.scheduler.run_next()
        assert harness.service.get_run(conversation.id, record.request_id).status == "canceled"
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
        assert _events_of(harness, conversation.id, record.request_id).count(EventType.run_terminal) == 1
    finally:
        harness.close()


@pytest.mark.parametrize("request_target", ["", "python"])
def test_trusted_execute_cannot_change_current_requested_target(tmp_path, monkeypatch, request_target):
    root = tmp_path / "out"
    root.mkdir()
    source = root / "wrong.c"
    source.write_text("int x;", encoding="utf-8")
    result = {"ok": True, "target": "c", "requested_artifact": _proof(source, target="c"), "requested_target_status": "succeeded"}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="convert_vi", result=result, target="c")
    text = '解析 "{}"'.format(client.arguments["vi_path"]) if not request_target else '转换为 python "{}"'.format(client.arguments["vi_path"])
    try:
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        assert harness.service.get_run(conversation.id, record.request_id).status == "failed"
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
    finally:
        harness.close()


@pytest.mark.parametrize("decision", [ApprovalDecision.approved, ApprovalDecision.denied])
def test_trusted_conversion_preserves_manual_action_approval(tmp_path, monkeypatch, decision):
    root = tmp_path / "out"
    root.mkdir()
    source = root / "main.py"
    source.write_text("x=1", encoding="utf-8")
    result = {"ok": True, "target": "python", "source_file": str(source),
              "requested_artifact": _proof(source), "requested_target_status": "succeeded"}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="convert_vi", result=result, target="python")
    from dataclasses import replace
    state = harness.service.get_conversation_state(conversation.id)
    harness.service.save_conversation_state(conversation.id, state.revision, replace(state, agent_mode="manual"))
    try:
        record = harness.send(conversation.id, text)
        worker = harness.scheduler.run_next_async()
        assert _wait_until(lambda: harness.service.pending_approvals(conversation.id, record.request_id))
        pending = harness.service.pending_approvals(conversation.id, record.request_id)
        assert pending[0].kind == "action"
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
        harness.service.decide_approval(pending[0].approval_id, decision,
            conversation_id=conversation.id, request_id=record.request_id)
        worker.join(timeout=5)
        assert not worker.is_alive()
        artifacts = harness.service.list_run_artifacts(conversation.id, record.request_id)
        assert len(artifacts) == (1 if decision is ApprovalDecision.approved else 0)
    finally:
        harness.close()


def test_result_adapter_fail_closed_missing_proof_target_and_progress(tmp_path):
    from lv_trans.workbench.tool_results import adapt_tool_result, normalize_tool_status, proof_summary

    file = tmp_path / "one.py"
    proof = _proof(file)
    result = {"ok": True, "target": "python", "requested_artifact": proof, "requested_target_status": "succeeded"}
    assert adapt_tool_result("convert_vi", result, output_root=str(tmp_path), target="c").artifacts == ()
    assert adapt_tool_result("convert_vi", result, output_root=str(tmp_path), target="c").status == "failed"
    assert normalize_tool_status("convert_vi", {"ok": True, "target": "python"}) == "failed"
    assert normalize_tool_status("inspect_vi_batch", {"ok": True, "results": [{"ok": False}]}) == "failed"
    assert normalize_tool_status("read_vi_section", {"section_text": "raw"}) == "failed"
    assert normalize_tool_status("read_vi_section", {"total_chars": 2, "section_text": "raw"}) == "succeeded"
    assert normalize_tool_status("read_vi_section", {"total_chars": 2, "section_text": "raw", "degraded": True}) == "degraded"
    assert normalize_tool_status("read_vi_section", {"total_chars": 0, "degraded": True}) == "failed"
    assert normalize_tool_status("read_vi_section", {"total_chars": 2, "degraded": True, "canceled": True}) == "canceled"
    assert proof_summary(dict(proof, error="secret", runtime="private-path", source="raw", compile="passed")) == {
            "generated": True, "status": "succeeded", "contract": "passed", "code_review": "passed",
            "lowering": "success",
        "syntax": "passed", "compile": "passed", "behavior": "not_run",
    }
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(tool_script=[
        ("start", "inspect_vi", {}),
        ("progress", "inspect_vi", {"stage": "extract", "vi_path": "secret-path"}),
        ("progress", "inspect_vi", {"phase": "secret-prompt", "error": "raw-error"}),
        ("done", "inspect_vi", {"ok": True}),
    ]))
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "parse")
        harness.scheduler.run_next()
        events = harness.service.get_run_events(conversation.id, record.request_id)
        progress = [e.payload["phase"] for e in events if e.type is EventType.tool_progress]
        assert progress == ["extract", ""]
        assert "secret" not in repr([e.payload for e in events])
    finally:
        harness.close()


def test_vi_stage_result_is_available_before_reply_and_survives_history(tmp_path):
    release = threading.Event()
    vi_path = str(tmp_path / "Main.vi")

    class PausedReply(ScriptedClient):
        def agent_stream(self, messages, stop_event, tool_registry, on_tool=None, on_reasoning=None):
            on_tool("start", "inspect_vi", {})
            on_tool("progress", "inspect_vi", {"stage": "root_read", "vi_path": vi_path,
                                               "current": 123, "total": 0})
            release.wait(timeout=5)
            on_tool("done", "inspect_vi", {"ok": True})
            yield "最终结果"

    harness = _Harness(tmp_path)
    harness.configure(lambda: PausedReply())
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "parse")
        worker = harness.scheduler.run_next_async()
        run = lambda: harness.service.get_run(conversation.id, record.request_id)
        assert _wait_until(lambda: bool(run().projection.get("progress")))
        assert run().status == "running" and run().projection["text"] == ""
        notes = run().projection["progress"]
        assert len(notes) == 1 and vi_path in notes[0] and "123" in notes[0]
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive() and run().status == "completed"
        events = harness.service.get_run_events(conversation.id, record.request_id)
        types = [event.type for event in events]
        assert types.index(EventType.assistant_progress) < types.index(EventType.assistant_delta)
        history = harness.service.list_messages(conversation.id)
        assert history[-1].payload["progress"] == notes
        assert history[-1].payload["content"] == "最终结果"
    finally:
        release.set()
        harness.close()


def test_vi_operations_show_file_and_actual_section_in_live_events_and_history(tmp_path):
    vi_path = str(tmp_path / "Motor.vi")
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient(tool_script=[
        ("start", "inspect_vi", {"vi_path": vi_path}),
        ("progress", "inspect_vi", {"stage": "node_ready", "vi_path": vi_path}),
        ("done", "inspect_vi", {"ok": True}),
        ("start", "read_vi_section", {"vi_path": vi_path, "offset": 100, "secret": "NEVER_PRINT"}),
        ("done", "read_vi_section", {"ok": True, "vi_path": vi_path, "offset": 100,
                                     "next_offset": 115, "total_chars": 115, "returned_chars": 15,
                                     "section_text": "NEVER_PRINT"}),
    ]))
    conversation = harness.new_conversation()
    try:
        record = harness.send(conversation.id, "parse")
        harness.scheduler.run_next()
        events = harness.service.get_run_events(conversation.id, record.request_id)
        notes = [event.payload["text"] for event in events if event.type is EventType.assistant_progress]
        assert notes == ["开始解析 · Motor.vi", "已取得框图 · Motor.vi",
                         "开始读取片段 · Motor.vi（从字符位置 100 开始）",
                         "已读取 Motor.vi 第 101–115 个字符，共 115 个字符"]
        assert harness.service.list_messages(conversation.id)[-1].payload["progress"] == notes
        assert "NEVER_PRINT" not in repr(notes)
    finally:
        harness.close()


@pytest.mark.parametrize("rebound", ["root", "file"])
def test_trusted_resolution_rebinding_fails_closed(tmp_path, monkeypatch, rebound):
    from pathlib import Path
    from lv_trans.workbench.production import WorkbenchToolRegistry

    root = tmp_path / "out"
    root.mkdir()
    report = root / "tree.json"
    report.write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    escaped = outside / "tree.json"
    escaped.write_text("outside", encoding="utf-8")
    result = {"ok": True, "logic_tree": {"logic_tree_file": str(report)}}
    harness, conversation, client, text = _trusted_setup(tmp_path, monkeypatch, name="inspect_vi", result=result)
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        # Deterministic fake of a Windows junction/symlink rebound after attach.
        if rebound == "root" and path == root:
            return outside
        if rebound == "file" and path == report:
            return escaped
        return original(path, *args, **kwargs)

    def backend(*args):
        monkeypatch.setattr(Path, "resolve", resolve)
        return result

    monkeypatch.setattr(WorkbenchToolRegistry, "_inspect_vi", backend)
    try:
        record = harness.send(conversation.id, text)
        harness.scheduler.run_next()
        assert harness.service.list_run_artifacts(conversation.id, record.request_id) == []
        assert harness.service.get_run(conversation.id, record.request_id).projection["tools"][0]["status"] == "failed"
    finally:
        monkeypatch.setattr(Path, "resolve", original)
        harness.close()


# Fixed-watermark history integration: real service/store, no provider calls.
def _prefix_message(repository, conversation_id, content, *, memory_version=None):
    from lv_trans.workbench.models import MessageKind, MessageRole
    body = {"content": content}
    if memory_version is not None:
        body.update(memory_key="prefix-memory", memory_version=memory_version,
                    nested={"values": [memory_version]})
    return repository.append_message(
        conversation_id, request_id="", role=MessageRole.user,
        kind=MessageKind.tool_memory if memory_version is not None else MessageKind.message,
        body=body)


@pytest.mark.parametrize("count", [0, 400])
def test_submit_uses_one_prefix_despite_committed_appends(tmp_path, monkeypatch, count):
    harness = _Harness(tmp_path)
    clients = []
    def build():
        client = ScriptedClient()
        clients.append(client)
        return client
    harness.configure(build)
    repository = harness.service.conversations
    conversation = harness.new_conversation()
    other = WorkbenchStore(tmp_path / "workbench.db")
    writer = ConversationRepository(other)
    try:
        for ordinal in range(max(0, count - 1)):
            _prefix_message(repository, conversation.id, str(ordinal))
        if count:
            _prefix_message(repository, conversation.id, "old memory", memory_version=1)
        capture = repository.capture_history_ordinal
        listing = repository.list_messages
        captures, boundaries = [], []
        def capture_then_append(cid):
            upper = capture(cid)
            captures.append(upper)
            _prefix_message(writer, cid, "new memory", memory_version=2)
            return upper
        def append_between_pages(cid, **kwargs):
            boundaries.append(kwargs["through_ordinal"])
            rows = listing(cid, **kwargs)
            if kwargs["after_ordinal"] == 0:
                _prefix_message(writer, cid, "between pages")
            return rows
        monkeypatch.setattr(repository, "capture_history_ordinal", capture_then_append)
        monkeypatch.setattr(repository, "list_messages", append_between_pages)
        harness.send(conversation.id, "current")
        harness.scheduler.run_next()
        request = clients[0].calls[0]["messages"]
        assert captures == [count] and boundaries == [count] * (count // 200 + 1)
        assert [m["content"] for m in request] == ([str(i) for i in range(count - 1)] + ["old memory"] if count else []) + ["current"]
        monkeypatch.setattr(repository, "capture_history_ordinal", capture)
        monkeypatch.setattr(repository, "list_messages", listing)
        harness.send(conversation.id, "next")
        harness.scheduler.run_next()
        latest = [m for m in clients[1].calls[0]["messages"] if m.get("memory_key") == "prefix-memory"]
        assert len(latest) == 1 and latest[0]["memory_version"] == 2
        latest[0]["nested"]["values"].append("client mutation")
        persisted = [m for m in listing(conversation.id, after_ordinal=count) if m.kind == "tool_memory"]
        assert persisted[0].payload["nested"]["values"] == [2]
    finally:
        other.close()
        harness.close()


def test_submit_crosses_page_boundary_without_inheriting_cleared_memory_paths(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry
    from lv_trans.workbench.models import MessageKind, MessageRole

    harness = _Harness(tmp_path)
    client = ScriptedClient()
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    repository = harness.service.conversations
    local_path = str(tmp_path / "main.vi")
    try:
        for ordinal in range(1, 199):
            _prefix_message(repository, conversation.id, str(ordinal))
        repository.append_message(conversation.id, request_id="", role=MessageRole.system,
            kind=MessageKind.tool_memory, body={"content": "obsolete memory", "memory_key": "main",
                "local_path": local_path, "subvi_paths": [str(tmp_path / "stale.vi")],
                "obsolete": {"must_disappear": True}})
        repository.append_message(conversation.id, request_id="", role=MessageRole.assistant,
            kind=MessageKind.message, body={"content": "assistant at boundary"})
        repository.append_message(conversation.id, request_id="", role=MessageRole.system,
            kind=MessageKind.tool_memory, body={"content": "cleared memory", "memory_key": "main",
                "local_path": local_path, "subvi_paths": []})
        repository.append_message(conversation.id, request_id="", role=MessageRole.system,
            kind=MessageKind.message, body={"content": "tool result content"})
        _prefix_message(repository, conversation.id, "next user")
        assert repository.capture_history_ordinal(conversation.id) == 203
        harness.send(conversation.id, "current")
        assert harness.scheduler.run_next()
        messages = client.calls[0]["messages"]
        assert [item["content"] for item in messages] == [str(i) for i in range(1, 199)] + [
            "assistant at boundary", "cleared memory", "tool result content", "next user", "current"]
        memory = [item for item in messages if item.get("memory_key") == "main"]
        assert len(memory) == 1 and memory[0]["subvi_paths"] == []
        assert "obsolete" not in memory[0]
        registry = DesktopToolRegistry(output_root=tmp_path / "projection-output")
        registry.authorize_from_messages(messages)
        assert registry.authorized_vi_paths() == []
        assert registry._discovered_subvi_paths == []
        assert all(not children for children in registry._main_to_subvis.values())
    finally:
        harness.close()


@pytest.mark.parametrize("page_size", [1, 2, 200])
def test_streamed_history_projection_preserves_memory_order_and_copies(page_size):
    from copy import deepcopy
    from lv_trans.workbench.models import MessageRecord
    from lv_trans.workbench.service import (
        _project_model_request_pages, project_model_request,
    )

    def row(ordinal, role, kind, payload):
        return MessageRecord(str(ordinal), "fixture", ordinal, "", role, kind, 1, payload)

    quote = {"source": {"content": "quoted", "nested": [1]}}
    records = [
        row(1, "user", "message", {"content": "first", "quoted_message": quote}),
        row(8, "system", "tool_memory", {"content": "winner", "memory_key": "a", "nested": [8]}),
        row(3, "assistant", "message", {"content": ""}),
        row(7, "system", "tool_memory", {"content": "older", "memory_key": "a"}),
        row(8, "system", "tool_memory", {"content": "equal ordinal loses", "memory_key": "a"}),
        row(9, "system", "tool_memory", {"content": "unkeyed", "nested": [9]}),
        row(10, "assistant", "message", {"content": "last"}),
    ]
    expected = project_model_request(records, "current", quote)
    pages = (records[index:index + page_size] for index in range(0, len(records), page_size))
    result = _project_model_request_pages(pages, "current", quote)
    assert result == expected
    assert [item["content"] for item in result] == ["first", "winner", "unkeyed", "last", "current"]
    original = deepcopy([record.payload for record in records])
    result[0]["quoted_message"]["source"]["nested"].append("changed")
    result[1]["nested"].append("changed")
    result[-1]["quoted_message"]["source"]["nested"].append("changed")
    assert [record.payload for record in records] == original
    assert quote["source"]["nested"] == [1]


@pytest.mark.parametrize('page_size', [1, 2, 200])
@pytest.mark.parametrize('current_reset', [True, False])
def test_history_reset_boundary_persists_across_later_requests_without_deleting_facts(page_size, current_reset):
    from copy import deepcopy
    from lv_trans.workbench.models import MessageRecord
    from lv_trans.workbench.service import _project_model_request_pages, project_model_request

    def row(ordinal, role, kind, payload):
        return MessageRecord(str(ordinal), 'fixture', ordinal, '', role, kind, 1, payload)
    records = [
        row(1, 'user', 'message', {'content': '分析 D:/source/Main.vi\n本地 VI 文件夹："C:/copy"'}),
        row(2, 'system', 'tool_memory', {'memory_key': 'old', 'content': 'old pseudo'}),
        row(3, 'assistant', 'message', {'content': 'old explanation'}),
    ]
    if not current_reset:
        records += [row(4, 'user', 'message', {'content': '删除记忆，重新解析'}),
                    row(5, 'system', 'tool_memory', {'memory_key': 'fresh', 'content': 'fresh pseudo'}),
                    row(6, 'assistant', 'message', {'content': 'fresh explanation'})]
    original = deepcopy(records)
    text = '删除记忆，重新解析' if current_reset else '继续说明'
    expected = project_model_request(records, text)
    pages = (records[i:i + page_size] for i in range(0, len(records), page_size))
    result = _project_model_request_pages(pages, text)
    assert result == expected and records == original
    assert 'old pseudo' not in str(result) and 'old explanation' not in str(result)
    assert 'D:/source/Main.vi' in str(result) and 'C:/copy' not in str(result)
    assert ('fresh pseudo' in str(result)) is (not current_reset)


@pytest.mark.parametrize("count", [1000, 10000])
def test_submit_bounds_raw_history_to_page_and_latest_memories(count):
    import weakref
    from types import SimpleNamespace
    from lv_trans.workbench.models import MessageRecord
    from lv_trans.workbench.run_application import RunApplicationService
    from lv_trans.application.context import ExecutionContext

    references, boundaries, observed_live = [], [], []
    def listing(cid, *, after_ordinal=0, through_ordinal=None):
        live = sum(reference() is not None for reference in references)
        observed_live.append(live)
        # No complete raw prefix survives into the next repository query.
        assert live <= 200 + 16 + 1
        boundaries.append(through_ordinal)
        rows = []
        for ordinal in range(after_ordinal + 1, min(after_ordinal + 200, count) + 1):
            memory = ordinal % 10 != 0
            payload = {"content": str(ordinal), "unused_metadata": "x" * 4096 + str(ordinal)}
            if memory:
                payload.update(memory_key=str(ordinal % 16), memory_version=ordinal)
            record = MessageRecord(str(ordinal), cid, ordinal, "", "system" if memory else "user",
                                   "tool_memory" if memory else "message", 1, payload)
            references.append(weakref.ref(record))
            rows.append(record)
        observed_live.append(sum(reference() is not None for reference in references))
        assert observed_live[-1] <= 217
        return rows

    captures = []
    def capture(cid):
        captures.append(cid)
        return count
    def consume(**kwargs):
        history = kwargs["messages"]
        history.bind_execution_context(ExecutionContext())
        return list(history)
    service = SimpleNamespace(
        _require_visible_conversation=lambda cid: None,
        runs=SimpleNamespace(get_run_by_idempotency_key=lambda *args: None),
        settings=SimpleNamespace(capture_run=lambda *args: SimpleNamespace(summary=lambda: {})),
        conversations=SimpleNamespace(capture_history_ordinal=capture, list_messages=listing),
        engine=SimpleNamespace(submit=consume),
    )
    result = RunApplicationService(service).submit("fixture", "current", idempotency_key="fixture")
    latest = {}
    for ordinal in range(1, count + 1):
        if ordinal % 10:
            latest[str(ordinal % 16)] = ordinal
    expected = [str(ordinal) for ordinal in range(1, count + 1)
                if ordinal % 10 == 0 or latest[str(ordinal % 16)] == ordinal] + ["current"]
    assert [item["content"] for item in result] == expected
    assert captures == ["fixture"] and boundaries == [count] * (count // 200 + 1)
    assert max(observed_live) <= 217
    assert not any(reference() is not None for reference in references)


def test_explicit_tool_pairs_and_idempotency_skip_history_capture(tmp_path, monkeypatch):
    harness = _Harness(tmp_path)
    client = ScriptedClient()
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    def forbidden(*args, **kwargs):
        raise AssertionError("explicit messages/idempotent replay must not read history")
    monkeypatch.setattr(harness.service.conversations, "capture_history_ordinal", forbidden)
    monkeypatch.setattr(harness.service.conversations, "list_messages", forbidden)
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "inspect", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call-1", "content": "result"},
        {"role": "user", "content": "current"},
    ]
    try:
        first = harness.send(conversation.id, "current", idempotency_key="same", messages=messages)
        harness.scheduler.run_next()
        assert client.calls[0]["messages"] == messages
        replay = harness.send(conversation.id, "current", idempotency_key="same")
        assert replay.request_id == first.request_id and len(harness.scheduler._entries) == 1
    finally:
        harness.close()


@pytest.mark.parametrize("failure", ["capture", "second_page", "soft_delete"])
def test_history_failure_acceptance_boundary_and_consumed_grant(tmp_path, monkeypatch, failure):
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient())
    repository = harness.service.conversations
    conversation = harness.new_conversation()
    for ordinal in range(201):
        source = _prefix_message(repository, conversation.id, str(ordinal))
    grant = harness.service.grants.issue(conversation_id=conversation.id,
        purpose="composer-attachment", kind="folder", path=str(tmp_path))
    capture = repository.capture_history_ordinal
    listing = repository.list_messages
    seen = []
    def checked_capture(cid):
        assert harness.service.get_conversation_state(cid).approved_vi_folders
        seen.append("capture after grant")
        if failure == "capture":
            raise OSError("history capture failed")
        return capture(cid)
    def checked_page(cid, **kwargs):
        if failure == "second_page" and kwargs["after_ordinal"]:
            raise OSError("history page failed")
        rows = listing(cid, **kwargs)
        if failure == "soft_delete" and not kwargs["after_ordinal"]:
            current = repository.get(cid)
            repository.delete(cid, current.revision)
        return rows
    monkeypatch.setattr(repository, "capture_history_ordinal", checked_capture)
    monkeypatch.setattr(repository, "list_messages", checked_page)
    try:
        expected_error = OSError if failure == "capture" else WorkbenchError
        with pytest.raises(expected_error) as error:
            harness.send(conversation.id, "must not persist", quote_message_id=source.id,
                         attachment_grant_ids=[grant.grant_id], idempotency_key="history-failure")
        if failure == "capture":
            assert str(error.value) == "history capture failed"
        else:
            assert error.value.code.value == "internal"
            assert isinstance(error.value.__cause__, OSError if failure == "second_page" else WorkbenchError)
            if failure == "soft_delete":
                # Acceptance makes this a refused deletion, not a deleted source.
                assert error.value.__cause__.code.value == "active_run_exists"
                assert repository.get(conversation.id).deleted is False
        assert seen == ["capture after grant"] and harness.scheduler._entries == []
        accepted = int(failure != "capture")
        assert harness.service._store.execute(lambda connection: connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]) == accepted
        assert capture(conversation.id) == 201 + accepted
        persisted = listing(conversation.id) + listing(conversation.id, after_ordinal=200)
        assert sum(m.payload["content"].startswith("must not persist") for m in persisted) == accepted
        if accepted:
            record = harness.service.runs.get_run_by_idempotency_key(conversation.id, "history-failure")
            assert record.status == "failed"
            replay = harness.send(conversation.id, "must not persist", quote_message_id=source.id,
                                  attachment_grant_ids=[grant.grant_id], idempotency_key="history-failure")
            assert replay.request_id == record.request_id
            assert all(state.active == 0 for state in harness.service.engine.resource_observation())
        if failure != "soft_delete":
            # Redemption is intentionally independent; the failed read cannot refund it.
            monkeypatch.setattr(repository, "capture_history_ordinal", capture)
            monkeypatch.setattr(repository, "list_messages", listing)
            with pytest.raises(WorkbenchError):
                harness.send(conversation.id, "retry", attachment_grant_ids=[grant.grant_id])
    finally:
        harness.close()


@pytest.mark.parametrize("at", ["last_page", "projection"])
def test_accepted_history_cancel_keeps_one_fact_without_queueing(tmp_path, monkeypatch, at):
    import lv_trans.workbench.service as service_module
    harness = _Harness(tmp_path)
    client = ScriptedClient()
    harness.configure(lambda: client)
    cid = harness.new_conversation().id
    repository = harness.service.conversations
    _prefix_message(repository, cid, "before")
    original = repository.list_messages if at == "last_page" else service_module._project_model_request_pages
    def cancel_after(*args, **kwargs):
        result = original(*args, **kwargs)
        record = harness.service.runs.get_run_by_idempotency_key(cid, "cancel-prefix")
        assert record is not None
        harness.service.cancel_run(cid, record.request_id)
        return result
    if at == "last_page":
        monkeypatch.setattr(repository, "list_messages", cancel_after)
    else:
        monkeypatch.setattr(service_module, "_project_model_request_pages", cancel_after)
    try:
        record = harness.send(cid, "current", idempotency_key="cancel-prefix")
        assert record.status == "canceled" and not harness.scheduler.pending() and not client.calls
        assert harness.send(cid, "current", idempotency_key="cancel-prefix").request_id == record.request_id
        monkeypatch.undo()
        assert [m.payload["content"] for m in repository.list_messages(cid)] == ["before", "current"]
        assert all(state.active == 0 for state in harness.service.engine.resource_observation())
        assert not harness.service.engine._handles
    finally:
        harness.close()


def test_accepted_projection_error_is_private_and_concurrent_retry_keeps_one_fact(tmp_path, monkeypatch):
    import lv_trans.workbench.service as service_module
    harness = _Harness(tmp_path)
    client = ScriptedClient()
    harness.configure(lambda: client)
    cid = harness.new_conversation().id
    entered, release, retry_started = threading.Event(), threading.Event(), threading.Event()
    outcomes, errors = [], []
    def broken(*args, **kwargs):
        assert harness.service.runs.get_run_by_idempotency_key(cid, "same-failure") is not None
        entered.set()
        assert release.wait(5)
        raise RuntimeError("private projection diagnostic")
    monkeypatch.setattr(service_module, "_project_model_request_pages", broken)
    def submit(first):
        if not first:
            retry_started.set()
        try:
            outcomes.append(harness.send(cid, "current", idempotency_key="same-failure"))
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=submit, args=(True,))
    retry = threading.Thread(target=submit, args=(False,))
    try:
        worker.start()
        assert entered.wait(5)
        retry.start()
        assert retry_started.wait(5)
    finally:
        release.set()
        worker.join(5)
        if retry.ident is not None:
            retry.join(5)
    try:
        assert not worker.is_alive() and not retry.is_alive()
        assert len(errors) == len(outcomes) == 1
        assert isinstance(errors[0], WorkbenchError) and errors[0].code.value == "internal"
        assert "private projection diagnostic" not in str(errors[0])
        assert outcomes[0].status == "failed" and not harness.scheduler.pending()
        assert [m.payload["content"] for m in harness.service.conversations.list_messages(cid)] == ["current"]
        assert not client.calls and not harness.service.engine._handles
        assert all(state.active == 0 for state in harness.service.engine.resource_observation())
    finally:
        harness.close()


def test_real_cancel_completes_while_history_waits_between_pages(tmp_path, monkeypatch):
    from lv_trans.agent.contracts import RunMemoryUpdate
    import lv_trans.workbench.conversations as module
    harness = _Harness(tmp_path)
    ready, first, release, queued, canceled = (threading.Event() for _ in range(5))
    closed = threading.Event()
    captured = {}
    class WaitingClient:
        memory_updates = (RunMemoryUpdate("cancel-fact", 1, {"content": "kept"}),)
        def agent_stream(self, messages, stop_event, tool_registry, **kwargs):
            captured["stop"] = stop_event
            ready.set()
            assert stop_event.wait(10)
            return
            yield ""
        def cancel(self):
            closed.set()
    clients = iter([WaitingClient(), ScriptedClient()])
    harness.configure(lambda: next(clients))
    active = harness.new_conversation("active")
    history = harness.new_conversation("history")
    for ordinal in range(401):
        _prefix_message(harness.service.conversations, history.id, str(ordinal))
    run = harness.send(active.id, "waiting")
    worker = harness.scheduler.run_next_async()
    assert ready.wait(5)
    decode = module._row_to_message
    listing = harness.service.conversations.list_messages
    queue = harness.service._store._executor._queue
    put = queue.put
    decoded, errors = [], []
    def gated_decode(row):
        if row[1] == history.id:
            if not decoded:
                first.set()
                assert release.wait(5)
            decoded.append(row[3])
        return decode(row)
    def between_pages(cid, **kwargs):
        if cid == history.id and kwargs["after_ordinal"]:
            # Deliberately park only the caller. The executor must be free for cancel.
            assert canceled.wait(5)
        return listing(cid, **kwargs)
    def observed_put(item, *args, **kwargs):
        put(item, *args, **kwargs)
        if threading.current_thread().name == "prefix-cancel":
            queued.set()
    monkeypatch.setattr(module, "_row_to_message", gated_decode)
    monkeypatch.setattr(harness.service.conversations, "list_messages", between_pages)
    monkeypatch.setattr(queue, "put", observed_put)
    def submit():
        try:
            harness.send(history.id, "new request")
        except BaseException as error:
            errors.append(error)
    def cancel():
        try:
            harness.service.cancel_run(active.id, run.request_id)
            assert len(decoded) == 200 and captured["stop"].is_set()
            canceled.set()
        except BaseException as error:
            errors.append(error)
    reader = threading.Thread(target=submit)
    canceller = threading.Thread(target=cancel, name="prefix-cancel")
    try:
        reader.start()
        assert first.wait(5)
        canceller.start()
        assert queued.wait(5)
        release.set()
        for thread in (reader, canceller, worker):
            thread.join(10)
        assert not errors and not any(thread.is_alive() for thread in (reader, canceller, worker))
        assert decoded == list(range(1, 402)) and canceled.is_set() and closed.is_set()
        assert harness.service.get_run(active.id, run.request_id).status == "canceled"
        events = _events_of(harness, active.id, run.request_id)
        assert events.count(EventType.run_terminal) == 1 and EventType.run_force_cancel_requested not in events
        memory = listing(active.id)
        assert any(item.kind == "tool_memory" and item.payload["content"] == "kept" for item in memory)
    finally:
        release.set()
        captured["stop"].set()
        for thread in (reader, canceller, worker):
            if thread.ident is not None:
                thread.join(10)
        monkeypatch.undo()
        harness.close()
    assert not harness.service._store._executor._thread.is_alive()


# W2.5 uses the actual accepted factory/runtime/gateway/registry/adapter chain.
def _w25_production_harness(tmp_path, monkeypatch, *, cleanup_gate=None):
    from lv_trans.concurrency.com_broker import ComExtractionBroker
    from lv_trans.contracts.budgets import OwnerResourceObservation
    from lv_trans.workbench import production
    from lv_trans.llm.model_settings import ModelSettings
    monkeypatch.setattr(ModelSettings, 'load', lambda *a, **k: pytest.fail('accepted task must not reload settings'))
    clients, registries, advisor_calls, captures = [], [], [], []
    class Secret:
        def load(self, identity): return 'synthetic-w25'
    class Advisor:
        session_valid = True
        restart_count = 0
        last_restart_reason = ''
        parsed = False
        def resource_observation(self): return OwnerResourceObservation(False, False, True)
        def connect(self): advisor_calls.append('connect'); return 'synthetic-advisor'
        def get_subvi_info(self, path, need_pic=False):
            assert registries[0]._execution_context.ledger.observation()['resource'] == 1
            advisor_calls.append('info'); return 'Inputs:\n  Input (Double)\nOutputs:\n  Output (Double)\n'
        def get_vi_content(self, path, need_pic=False):
            assert registries[0]._execution_context.ledger.observation()['resource'] == 1
            advisor_calls.append('pseudo')
            self.parsed = True
            return 'from viscriptpy import *\nVI=vi.VI("main.vi")\nmain_diagram=VI.diagram\nter_1=ctl_Input.t+1\nter_1.connectTo(ctl_Output.t)\n'
        def set_cancel_event(self, event):
            if event is None and self.parsed and cleanup_gate is not None:
                cleanup_gate[0].set()
                assert cleanup_gate[1].wait(5)
            self.event = event
        def request_cancel(self): self.event.set()
        def close(self): pass
    broker = ComExtractionBroker(Advisor)
    harness = _Harness(tmp_path)
    harness.service.settings._secret_store = Secret()
    capture = harness.service.settings.capture_run
    def captured(*args, **kwargs):
        value = capture(*args, **kwargs); captures.append(value); return value
    monkeypatch.setattr(harness.service.settings, 'capture_run', captured)
    factory = production.make_client_factory(settings_reader=lambda: pytest.fail('worker reread'), secret_store=Secret())
    def build(configuration):
        client = factory(configuration); clients.append(client); return client
    def registry():
        value = production.WorkbenchToolRegistry(com_broker=broker,
            conversations=harness.service.conversations, output_root=tmp_path / 'out')
        registries.append(value); return value
    harness.configure(build, registry)
    return harness, broker, clients, registries, advisor_calls, captures


@pytest.mark.parametrize("model_fails", [False, True])
def test_com_completion_waits_for_owner_cleanup_before_model(tmp_path, monkeypatch, model_fails):
    import json
    from lv_trans.workbench.service import ATTACHMENT_GRANT_PURPOSE
    cleanup_started, cleanup_release = threading.Event(), threading.Event()
    harness, broker, clients, registries, advisor_calls, captures = _w25_production_harness(
        tmp_path, monkeypatch, cleanup_gate=(cleanup_started, cleanup_release))
    vi = tmp_path / 'main.vi'
    vi.write_bytes(b'synthetic source')
    requests = []

    class Response:
        headers = {'Content-Type': 'application/json'}
        def __init__(self):
            self.body = json.dumps({'choices': [{'message': {'role': 'assistant', 'content': 'analysis done'},
                                                 'finish_reason': 'stop'}]}).encode()
        def read(self, size=-1):
            value = self.body if size < 0 else self.body[:size]
            self.body = self.body[len(value):]
            return value
        def __enter__(self): return self
        def __exit__(self, *args): self.close()
        def close(self): pass

    def opened(request, timeout):
        root = clients[0].execution_context
        assert root.ledger.observation()['resource'] == 1
        assert broker.resource_observation().worker_alive and not broker.resource_observation().pending
        requests.append(request)
        if model_fails:
            raise RuntimeError('private provider failure')
        return Response()

    monkeypatch.setattr('urllib.request.urlopen', opened)
    conversation = harness.new_conversation()
    grant = harness.service.grants.issue(conversation_id=conversation.id,
        purpose=ATTACHMENT_GRANT_PURPOSE, kind='file', path=str(vi))
    try:
        run = harness.send(conversation.id, '解析 ' + str(vi), idempotency_key='com-then-model',
                           attachment_grant_ids=[grant.grant_id])
        root = clients[0].execution_context
        worker = harness.scheduler.run_next_async()
        assert cleanup_started.wait(2)
        assert not requests and harness.service.get_run(conversation.id, run.request_id).status == 'running'
        cleanup_release.set()
        worker.join(5)
        assert not worker.is_alive()
        record = harness.service.get_run(conversation.id, run.request_id)
        assert record.status == ('failed' if model_fails else 'completed'), clients[0].termination.detail
        assert advisor_calls == ['connect', 'info', 'pseudo'] and len(requests) == 1, clients[0].termination.detail
        assert root.ledger.observation()['resource'] == 0
        assert root.owner_resources.observation().unsupported == 0
        assert 'private provider failure' not in str(record.projection)
        assert _events_of(harness, conversation.id, run.request_id).count(EventType.run_terminal) == 1
    finally:
        cleanup_release.set()
        harness.close()
        broker.close()
    assert _wait_until(lambda: root.owner_resources.observation().active == 0)
    assert root.ledger.observation()['resource'] == 0


def test_actual_production_accept_tool_capture_and_terminal_share_one_task(tmp_path, monkeypatch):
    import json
    from lv_trans.application.context import TaskEndedError
    from lv_trans.workbench.service import ATTACHMENT_GRANT_PURPOSE
    harness, broker, clients, registries, advisor_calls, captures = _w25_production_harness(tmp_path, monkeypatch)
    vi = tmp_path / 'main.vi'; vi.write_bytes(b'synthetic source')
    requests, responses = [], []
    class Response:
        headers = {'Content-Type': 'application/json'}
        def __init__(self, message):
            self.body = json.dumps({'choices': [{'message': message, 'finish_reason': 'stop'}]}).encode(); self.offset = 0; self.closed = False
        def read(self, size=-1):
            end = len(self.body) if size < 0 else self.offset + size
            data = self.body[self.offset:end]; self.offset += len(data); return data
        def __enter__(self): return self
        def __exit__(self, *args): self.close()
        def close(self): self.closed = True
    def opened(request, timeout):
        requests.append(json.loads(request.data))
        message = {'role': 'assistant', 'content': 'finished'}
        if len(requests) == 1:
            message = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'inspect', 'type': 'function',
                'function': {'name': 'inspect_vi', 'arguments': json.dumps({'vi_path': str(vi)})}}]}
        response = Response(message); responses.append(response); return response
    monkeypatch.setattr('urllib.request.urlopen', opened)
    conversation = harness.new_conversation()
    grant = harness.service.grants.issue(conversation_id=conversation.id, purpose=ATTACHMENT_GRANT_PURPOSE, kind='file', path=str(vi))
    try:
        run = harness.send(conversation.id, 'inspect', idempotency_key='w25', skill_ids=['vi-inspection'], attachment_grant_ids=[grant.grant_id])
        root = clients[0].execution_context
        assert root is registries[0]._execution_context
        assert root.ledger.request_id == run.request_id and root.snapshot_status == 'captured'
        harness.service.update_settings('chat', 0, {'provider': 'DeepSeek'})
        replay = harness.send(conversation.id, 'inspect', idempotency_key='w25', skill_ids=['vi-inspection'], attachment_grant_ids=[grant.grant_id])
        assert replay.request_id == run.request_id and len(clients) == len(registries) == len(captures) == 1
        harness.scheduler.run_next()
        record = harness.service.get_run(conversation.id, run.request_id)
        assert record.status == 'completed'
        assert advisor_calls == ['connect', 'info', 'pseudo']
        assert len(requests) == 2 and all(r['model'] == captures[0].model_profile.model for r in requests)
        assert all(r.closed for r in responses)
        counts = root.ledger.observation()
        # Runtime performs its initial inspection, then the model asks for a cached inspection.
        assert counts['model_call'] == counts['http_attempt'] == counts['tool_call'] == 2 and counts['resource'] == 0
        assert clients[0].host.executor.execution_context is root
        assert _events_of(harness, conversation.id, run.request_id).count(EventType.run_terminal) == 1
        with pytest.raises(TaskEndedError): registries[0].execute('inspect_vi', {'vi_path': str(vi)})
        assert root.ledger.observation()['tool_call'] == 2
    finally:
        harness.close(); broker.close()


def test_actual_production_cancel_keeps_opener_capacity_after_handle_removal(tmp_path, monkeypatch):
    from lv_trans.llm.protocol import _RequestCanceled
    harness, broker, clients, registries, advisor_calls, captures = _w25_production_harness(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    closed = threading.Event()
    class Response:
        headers = {'Content-Type': 'application/json'}
        def close(self): closed.set()
    def opened(request, timeout):
        entered.set(); assert release.wait(5); return Response()
    monkeypatch.setattr('urllib.request.urlopen', opened)
    conversation = harness.new_conversation()
    try:
        run = harness.send(conversation.id, 'hello', idempotency_key='cancel-w25')
        root = clients[0].execution_context
        worker = harness.scheduler.run_next_async(); assert entered.wait(2)
        harness.service.cancel_run(conversation.id, run.request_id); worker.join(2)
        assert not worker.is_alive() and harness.service.get_run(conversation.id, run.request_id).status == 'canceled'
        assert run.request_id not in harness.service.engine._handles
        states = harness.service.engine.resource_observation()
        assert sum(state.pending for state in states) >= 1 and root.ledger.observation()['resource'] == 1
        assert advisor_calls == []
        release.set(); assert closed.wait(2)
        assert _wait_until(lambda: root.owner_resources.observation().active == 0)
        assert root.ledger.observation()['resource'] == 0 and root.ledger.observation()['http_attempt'] == 1
        assert _events_of(harness, conversation.id, run.request_id).count(EventType.run_terminal) == 1
    finally:
        release.set(); harness.close(); broker.close()


def test_actual_production_repeated_tasks_do_not_retain_empty_http_banks(tmp_path, monkeypatch):
    import json
    harness, broker, clients, registries, advisor_calls, captures = _w25_production_harness(tmp_path, monkeypatch)
    class Response:
        headers = {'Content-Type': 'application/json'}
        def __init__(self):
            self.body = json.dumps({'choices': [{'message': {'role': 'assistant', 'content': 'done'}, 'finish_reason': 'stop'}]}).encode()
        def read(self, size=-1):
            value = self.body if size < 0 else self.body[:size]
            self.body = self.body[len(value):]
            return value
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def close(self): pass
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: Response())
    conversation = harness.new_conversation()
    try:
        bank = broker.owner_resources
        baseline = len(bank._related)
        for index in range(8):
            run = harness.send(conversation.id, 'hello', idempotency_key='bank-{}'.format(index))
            harness.scheduler.run_next()
            assert harness.service.get_run(conversation.id, run.request_id).status == 'completed'
            assert bank.observation().active == 0
            assert len(bank._related) == baseline and not bank._related_users
        assert len(clients) == 8 and advisor_calls == []
    finally:
        harness.close(); broker.close()


def test_production_default_profile_snapshot_and_child_use_the_accepted_ledger(tmp_path, monkeypatch):
    import json
    from lv_trans.contracts.budgets import default_finite_budget_profile
    harness, broker, clients, registries, advisor_calls, captures = _w25_production_harness(tmp_path, monkeypatch)
    class Response:
        headers = {"Content-Type": "application/json"}
        def __init__(self):
            self.body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "done"},
                                                 "finish_reason": "stop"}]}).encode()
        def read(self, size=-1):
            data = self.body if size < 0 else self.body[:size]
            self.body = self.body[len(data):]
            return data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.close()
        def close(self):
            pass
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: Response())
    conversation = harness.new_conversation()
    child = None
    try:
        run = harness.send(conversation.id, "hello", idempotency_key="finite-default")
        context = clients[0].execution_context
        profile = default_finite_budget_profile()
        assert context is registries[0]._execution_context
        assert context.ledger.request_id == run.request_id
        assert context.ledger.finite_profile == profile
        assert context.snapshot.budget_policy_identity == context.ledger.budget_identity
        child = clients[0]._new_child_client(clients[0].profile)
        assert child.execution_context.ledger is context.ledger
        assert child.execution_context.ledger.budget_identity == context.ledger.budget_identity
        child.close_scope()
        child = None
        assert not context.scope.event.is_set()
        harness.scheduler.run_next()
        assert harness.service.get_run(conversation.id, run.request_id).status == "completed"
        counts = context.ledger.observation()
        assert counts["model_call"] == counts["http_attempt"] == 1 and counts["resource"] == 0
        assert context.ledger.measurements()["context_chars"] > 6000
    finally:
        if child is not None:
            child.close_scope()
        harness.close()
        broker.close()


def test_cached_section_result_cannot_register_inspection_or_conversion_artifacts(tmp_path):
    from lv_trans.workbench.tool_results import adapt_tool_result

    report = str(tmp_path / 'report.json')
    source = str(tmp_path / 'source.py')
    value = {
        'ok': True, 'total_chars': 10, 'section_text': 'cached', 'target': 'python',
        'report_file': report, 'record_file': report, 'source_file': source,
        'logic_tree': {'logic_tree_file': report},
        'requested_artifact': _proof(source),
        'requested_target_status': 'succeeded',
        'results': [{'ok': True, 'report_file': report, 'source_file': source}],
    }
    result = adapt_tool_result('read_vi_section', value, output_root=str(tmp_path), target='python')
    assert result.status == 'succeeded'
    assert result.artifacts == ()


@pytest.mark.parametrize("boundary", ["quote", "grant", "configuration"])
def test_history_input_preacceptance_checks_never_enter_engine(tmp_path, monkeypatch, boundary):
    from lv_trans.workbench import run_application
    harness = _Harness(tmp_path)
    harness.configure(lambda: ScriptedClient())
    cid = harness.new_conversation().id
    reached = []
    def broken(*args, **kwargs):
        reached.append(boundary)
        raise OSError("preacceptance fixture")
    def forbidden(*args, **kwargs):
        pytest.fail("Failed preacceptance checks must not capture or accept")
    monkeypatch.setattr(harness.service.engine, "submit", forbidden)
    monkeypatch.setattr(harness.service.conversations, "capture_history_ordinal", forbidden)
    kwargs = {}
    if boundary == "quote":
        monkeypatch.setattr(run_application, "resolve_message_quote", broken)
        kwargs["quote_message_id"] = "synthetic"
    elif boundary == "grant":
        monkeypatch.setattr(harness.service, "apply_grants_to_policy", broken)
        kwargs["attachment_grant_ids"] = ["synthetic"]
    else:
        monkeypatch.setattr(harness.service.settings, "capture_run", broken)
    try:
        with pytest.raises(OSError, match="preacceptance fixture"):
            harness.send(cid, "current", idempotency_key="before-acceptance", **kwargs)
        assert reached == [boundary]
        assert harness.service.runs.get_run_by_idempotency_key(cid, "before-acceptance") is None
        assert harness.service.conversations.list_messages(cid) == []
        assert not harness.scheduler.pending()
    finally:
        harness.close()
