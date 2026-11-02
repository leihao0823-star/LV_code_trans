"""fetch-SSE 一致性协议测试（设计 §7.3/§7.4、§12 SSE 行）。

全部离线：真实 WorkbenchStore/RunRepository/RunCommitter/CommittedEventHub，
不需要 engine 或网络。覆盖：terminal 快照收尾、live 顺序与 `<=H` 去重、
cursor 重连 replay 无重无漏、cursor 超前、跨 run、队列满 closed 帧、
其他 run 事件过滤、断线不取消 run、SSE 文本块编码格式。
"""

from __future__ import annotations

import pytest

from lv_trans.workbench.conversations import ConversationRepository
from lv_trans.workbench.errors import WorkbenchError
from lv_trans.workbench.events import CommittedEventHub, EventType
from lv_trans.workbench.models import CreateRunInput, RunStatus
from lv_trans.workbench.runs import RunCommitter, RunRepository
from lv_trans.workbench.sse import (
    FRAME_CLOSED,
    FRAME_COMPLETE,
    FRAME_EVENT,
    FRAME_READY,
    RunStreamCoordinator,
    StreamFrame,
)
from lv_trans.workbench.store import WorkbenchStore


class Stack:
    """离线装配：真实仓库 + hub + coordinator，无 engine。"""

    def __init__(self, store):
        self.conversations = ConversationRepository(store)
        self.runs = RunRepository(store)
        self.hub = CommittedEventHub()
        self.committer = RunCommitter(self.runs, self.hub)
        self.streams = RunStreamCoordinator(hub=self.hub, runs=self.runs)
        self._counter = 0

    def new_run(self):
        summary = self.conversations.create("c")
        self._counter += 1
        created = self.committer.create_run(
            CreateRunInput(
                conversation_id=summary.id,
                idempotency_key="key-{}".format(self._counter),
                request_digest="digest-{}".format(self._counter),
            )
        )
        return summary.id, created.record


@pytest.fixture
def stack(tmp_path):
    store = WorkbenchStore(tmp_path / "wb.db")
    yield Stack(store)
    store.close()


def _deltas(*texts):
    return [
        (EventType.assistant_delta, {"text": text}) for text in texts
    ]


def _finish(stack, request_id):
    """合法状态机路径 preparing→queued→running→completed。"""

    stack.committer.set_status(request_id, RunStatus.queued)
    stack.committer.set_status(request_id, RunStatus.running)
    stack.committer.set_status(request_id, RunStatus.completed)


def _sequences(frames):
    return [frame.event.sequence for frame in frames]


def test_terminal_run_ready_snapshot_then_complete(stack):
    conversation_id, record = stack.new_run()
    stack.committer.append_events(record.request_id, _deltas("a", "b"))
    _finish(stack, record.request_id)
    high_water = stack.runs.get_run(record.request_id).last_sequence

    session = stack.streams.open(conversation_id, record.request_id)
    frames = session.initial_frames()
    # 重连到已 terminal 的 run：ready(H, snapshot) + complete，无新增事件。
    assert [frame.kind for frame in frames] == [FRAME_READY, FRAME_COMPLETE]
    assert frames[0].watermark == high_water
    assert frames[0].snapshot  # 截至 H 的投影，非空
    assert session.next_frame(timeout=0.05) is None  # 流已结束


def test_live_order_and_dedupe_no_loss(stack):
    conversation_id, record = stack.new_run()
    high_water = stack.runs.get_run(record.request_id).last_sequence

    session = stack.streams.open(conversation_id, record.request_id)
    frames = session.initial_frames()
    assert [frame.kind for frame in frames] == [FRAME_READY]
    assert frames[0].watermark == high_water

    # 订阅之后才提交的事件必须全部、按序、不重复地到达（<=H 去重）。
    stack.committer.append_events(record.request_id, _deltas("a", "b", "c"))
    _finish(stack, record.request_id)
    final = stack.runs.get_run(record.request_id).last_sequence
    received = []
    while True:
        frame = session.next_frame(timeout=0.5)
        if frame is None:
            break
        received.append(frame)
        if frame.kind == FRAME_COMPLETE:
            break
    event_frames = [item for item in received if item.kind == FRAME_EVENT]
    assert _sequences(event_frames) == list(
        range(high_water + 1, final + 1)
    )  # 无重、无漏、严格递增
    assert received[-1].kind == FRAME_COMPLETE
    assert received[-1].watermark == final
    assert session.next_frame(timeout=0.05) is None


def test_reconnect_cursor_replay_exact(stack):
    conversation_id, record = stack.new_run()
    envelopes = stack.committer.append_events(
        record.request_id, _deltas("a", "b", "c")
    )
    _finish(stack, record.request_id)
    cursor = envelopes[1].sequence  # seq 3（run.created=1, a=2, b=3）

    session = stack.streams.open(
        conversation_id, record.request_id, cursor=cursor
    )
    frames = session.initial_frames()
    assert frames[0].kind == FRAME_READY
    assert frames[0].watermark == cursor
    assert frames[0].snapshot  # 截至cursor 的重建
    replay = [item for item in frames[1:] if item.kind == FRAME_EVENT]
    # 只补 S+1..H（c=4，queued=5，running=6，terminal=7），无重复无遗漏。
    assert _sequences(replay) == [4, 5, 6, 7]
    assert frames[-1].kind == FRAME_COMPLETE
    session.close()


def test_cursor_ahead_of_high_water_rejected(stack):
    conversation_id, record = stack.new_run()
    high_water = stack.runs.get_run(record.request_id).last_sequence
    with pytest.raises(WorkbenchError) as exc_info:
        stack.streams.open(
            conversation_id, record.request_id, cursor=high_water + 99
        )
    assert exc_info.value.code.value == "cursor_invalid"
    with pytest.raises(WorkbenchError) as exc_info:
        stack.streams.open(conversation_id, record.request_id, cursor="3")
    assert exc_info.value.code.value == "cursor_invalid"


def test_stream_close_removes_subscription_without_canceling_run(stack):
    conversation_id, record = stack.new_run()
    for _ in range(20):
        session = stack.streams.open(conversation_id, record.request_id)
        assert len(stack.hub._subscriptions) == 1
        session.close()
        session.close()
        assert stack.hub._subscriptions == []
    assert stack.runs.get_run(record.request_id).status == record.status


def test_stream_snapshot_failure_releases_subscription(stack, monkeypatch):
    conversation_id, record = stack.new_run()
    original = stack.runs.get_run
    calls = []
    def fail_second_read(request_id):
        calls.append(request_id)
        if len(calls) == 2:
            raise OSError("store read failed")
        return original(request_id)
    monkeypatch.setattr(stack.runs, "get_run", fail_second_read)
    with pytest.raises(OSError, match="store read failed"):
        stack.streams.open(conversation_id, record.request_id)
    assert stack.hub._subscriptions == []


def test_http_stream_open_failure_does_not_exhaust_limit():
    pytest.importorskip("fastapi")
    from types import SimpleNamespace
    from lv_trans.workbench.api.app import StreamLimiter
    from lv_trans.workbench.api.routes import runs
    limiter = StreamLimiter(limit=2)
    def fail_open(*args, **kwargs):
        raise OSError("stream unavailable")
    service = SimpleNamespace(get_conversation=lambda key: object(), open_run_stream=fail_open)
    router = runs.build(SimpleNamespace(service=service, stream_limiter=limiter))
    endpoint = next(route.endpoint for route in router.routes if route.path.endswith("/events"))
    for _ in range(8):
        with pytest.raises(OSError, match="stream unavailable"):
            endpoint("conversation", "run", after=None, last_event_id=None)
        assert limiter._active == 0
    limiter.acquire()
    limiter.release()


@pytest.mark.parametrize("failure", [None, "disconnect", "close"])
def test_http_response_releases_unconsumed_stream(monkeypatch, failure):
    pytest.importorskip("fastapi")
    from types import SimpleNamespace
    from lv_trans.workbench.api.app import StreamLimiter
    from lv_trans.workbench.api.routes import runs
    limiter = StreamLimiter(limit=1)
    limiter.acquire()
    closed = []
    async def send_without_consuming(self, scope, receive, send):
        if failure == "disconnect":
            raise OSError("client disconnected")
    def close():
        closed.append(True)
        if failure == "close":
            raise RuntimeError("close failed")
    monkeypatch.setattr(runs.StreamingResponse, "__call__", send_without_consuming)
    response = runs._RunStreamingResponse(iter(()), session=SimpleNamespace(close=close), limiter=limiter)
    call = response({}, None, None)
    # The stub above has no suspension: no event loop/network is needed here.
    expected = StopIteration if failure is None else (OSError if failure == "disconnect" else RuntimeError)
    with pytest.raises(expected):
        call.send(None)
    assert closed == [True] and limiter._active == 0


def test_cross_conversation_rejected(stack):
    conversation_id, record = stack.new_run()
    other_conversation, other_record = stack.new_run()
    with pytest.raises(WorkbenchError) as exc_info:
        stack.streams.open(conversation_id, other_record.request_id)
    assert exc_info.value.code.value == "run_not_found"
    with pytest.raises(WorkbenchError) as exc_info:
        stack.streams.open(conversation_id, "不存在")
    assert exc_info.value.code.value == "run_not_found"


def test_queue_overflow_emits_closed_frame(stack):
    conversation_id, record = stack.new_run()
    session = stack.streams.open(
        conversation_id, record.request_id, maxsize=1
    )
    assert session.initial_frames()[0].kind == FRAME_READY
    # 超过订阅容量：hub 关闭订阅，会话给出明确的重连信号而非静默丢事件。
    stack.committer.append_events(record.request_id, _deltas("a", "b", "c"))
    frame = session.next_frame(timeout=0.5)
    assert frame is not None and frame.kind == FRAME_CLOSED
    assert session.next_frame(timeout=0.05) is None
    assert stack.hub._subscriptions == []


def test_hub_close_all_releases_all_subscription_references(stack):
    conversation_id, record = stack.new_run()
    sessions = [stack.streams.open(conversation_id, record.request_id) for _ in range(3)]
    stack.hub.close_all()
    assert stack.hub._subscriptions == []
    assert all(session.next_frame(timeout=0).kind == FRAME_CLOSED for session in sessions)


def test_other_run_events_filtered(stack):
    conversation_id, record = stack.new_run()
    _, other = stack.new_run()
    session = stack.streams.open(conversation_id, record.request_id)
    session.initial_frames()
    # hub 是进程级的：其他 run 的事件进入队列但被过滤掉。
    stack.committer.append_events(other.request_id, _deltas("x", "y"))
    stack.committer.append_events(record.request_id, _deltas("mine"))
    frame = session.next_frame(timeout=0.5)
    assert frame is not None and frame.kind == FRAME_EVENT
    assert frame.event.request_id == record.request_id
    assert frame.event.payload["text"] == "mine"
    assert session.next_frame(timeout=0.05) is None
    session.close()


def test_disconnect_keeps_run_running(stack):
    conversation_id, record = stack.new_run()
    session = stack.streams.open(conversation_id, record.request_id)
    session.initial_frames()
    session.close()  # 断线只撤销订阅（§7.4 规则 7）
    envelopes = stack.committer.append_events(
        record.request_id, _deltas("after-disconnect")
    )
    assert envelopes[0].sequence > 1  # run 继续提交存档
    fresh = stack.runs.get_run(record.request_id)
    assert fresh.last_sequence == envelopes[-1].sequence


def test_sse_wire_encoding(stack):
    conversation_id, record = stack.new_run()
    envelopes = stack.committer.append_events(
        record.request_id, _deltas("第一行\n第二行")
    )
    frame = StreamFrame(
        kind=FRAME_EVENT,
        watermark=envelopes[0].sequence,
        event=envelopes[0],
    )
    block = frame.encode(record.request_id).decode("utf-8")
    assert block.startswith("event: run.event\r\n")
    assert "id: {}:{}\r\n".format(
        record.request_id, envelopes[0].sequence
    ) in block
    body = [
        line for line in block.split("\r\n") if line.startswith("data: ")
    ][0]
    assert "\n" not in body  # data 恒为单行（内嵌换行由 JSON 转义）
    assert block.endswith("\r\n\r\n")
    ready = StreamFrame(kind=FRAME_READY, watermark=0, snapshot={"s": 1})
    assert (
        ready.encode(record.request_id).decode("utf-8").startswith(
            "event: run.ready\r\n"
        )
    )
    closed = StreamFrame(kind=FRAME_CLOSED, watermark=3)
    assert closed.encode(record.request_id).decode("utf-8").startswith(
        "event: stream.closed\r\n"
    )
