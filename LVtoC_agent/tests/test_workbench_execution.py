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


def test_tool_events_recorded_without_raw_args(tmp_path):
    captured = {}

    def build():
        return ScriptedClient(
            chunks=("完成",),
            tool_script=[
                ("start", "inspect_vi", {"vi_path": "C:/secret/ctl.vi", "extra": {"深": True}}),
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
        assert EventType.tool_progress in types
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
        assert "模型崩溃" in final.projection["error"]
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

    def build():
        return ScriptedClient(chunks=("慢",), gate=gate, captured=captured)

    harness = _Harness(tmp_path)
    harness.configure(build)
    conversation = harness.new_conversation()
    other = harness.new_conversation("other")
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
