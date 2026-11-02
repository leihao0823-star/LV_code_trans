"""fetch-SSE 一致性协议核心（设计 §7.3/§7.4），UI/transport 无关。

关键顺序保证：**先订阅、后读 high-water**。RunCommitter 保证 commit→
publish 顺序（runs.py），因此任何在 H 读取时已提交的事件必然 ≤H（走
DB snapshot/replay），任何晚于 H 提交的事件必然在我们订阅之后才发布、
必然落入订阅队列——两者按 `<=H` 去重即无丢失也无重复，等价于设计
"subscriber 与 high-water 捕获在同一发布锁下完成"的意图而无需拿锁。

规则映射（§7.4）：初次订阅 ready(H)+live `>H`；cursor=S 重连先构造截至
S 的 snapshot、ready(S)、顺序 replay S+1..H 再切 live；队列满由 hub 关闭
订阅并在此表现为 closed 帧（明确要求重连）；cursor 超前/跨 run 返回
cursor_invalid/run_not_found；terminal 后发 complete 并关流，重连到已
terminal 的 run 只发 complete，不新增 durable terminal；断线只撤销
subscriber，run 继续执行。
"""

from __future__ import annotations

import json
import queue
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .errors import WorkbenchError, WorkbenchErrorCode
from .events import EventEnvelope, EventSubscription, EventType, replay_events
from .models import TERMINAL_RUN_STATUSES

FRAME_READY = "ready"
FRAME_EVENT = "event"
FRAME_COMPLETE = "complete"
FRAME_CLOSED = "closed"

#: 每条 SSE 消息的 id 行：``<request_id>:<sequence>``（§7.3）。
SSE_ID_TEMPLATE = "{request_id}:{sequence}"


@dataclass(frozen=True)
class StreamFrame:
    """transport 帧_ready/_event/_complete/_closed 不占 durable sequence。"""

    kind: str
    watermark: int
    snapshot: Optional[Dict[str, Any]] = None
    event: Optional[EventEnvelope] = None

    def sse_id(self, request_id: str) -> str:
        return SSE_ID_TEMPLATE.format(request_id=request_id, sequence=self.watermark)

    def data_json(self) -> str:
        body: Dict[str, Any] = {"kind": self.kind, "watermark": self.watermark}
        if self.snapshot is not None:
            body["snapshot"] = self.snapshot
        if self.event is not None:
            body["event"] = self.event.to_dict()
        return json.dumps(
            body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )

    def encode(self, request_id: str) -> bytes:
        """CRLF、UTF-8 的 SSE 文本块；data 恒为单行紧凑 JSON。"""

        name = {
            FRAME_READY: "run.ready",
            FRAME_EVENT: "run.event",
            FRAME_COMPLETE: "run.complete",
            FRAME_CLOSED: "stream.closed",
        }[self.kind]
        lines = [
            "event: {}".format(name),
            "id: {}".format(self.sse_id(request_id)),
            "data: {}".format(self.data_json()),
        ]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


class RunStreamSession:
    """一个 (conversation, run) 的订阅会话；由 coordinator 构造。"""

    def __init__(
        self,
        *,
        conversation_id: str,
        request_id: str,
        subscription: EventSubscription,
        replay: List[EventEnvelope],
        snapshot: Dict[str, Any],
        start_cursor: int,
        terminal: bool,
        unsubscribe: Optional[Callable[[EventSubscription], None]] = None,
    ) -> None:
        self.conversation_id = conversation_id
        self.request_id = request_id
        self._subscription = subscription
        self._pending = list(replay)
        self._watermark = start_cursor
        self._snapshot = snapshot
        self._done = terminal and not replay
        self._closed_by_us = False
        self._complete_emitted = False
        self._unsubscribe = unsubscribe

    # -- 初始帧 ------------------------------------------------------------------

    def initial_frames(self) -> List[StreamFrame]:
        """ready(cursor, snapshot) + 顺序 replay（可能以 complete 收尾）。"""

        frames = [
            StreamFrame(
                kind=FRAME_READY,
                watermark=self._watermark,
                snapshot=dict(self._snapshot),
            )
        ]
        self._snapshot = {}
        frames.extend(self._drain_pending())
        if self._done and not self._complete_emitted:
            self._complete_emitted = True
            frames.append(
                StreamFrame(kind=FRAME_COMPLETE, watermark=self._watermark)
            )
        return frames

    # -- live 泵 -------------------------------------------------------------------

    def next_frame(self, timeout: Optional[float] = None) -> Optional[StreamFrame]:
        """取下一帧；超时返回 None（调用方可发心跳）。会话结束后恒返回 None。"""

        if self._complete_emitted or self._closed_by_us:
            return None
        frame = self._drain_pending_frame()
        if frame is not None:
            return frame
        if self._done and not self._complete_emitted:
            self._complete_emitted = True
            return StreamFrame(kind=FRAME_COMPLETE, watermark=self._watermark)
        while True:
            if self._subscription.closed.is_set():
                # 队列满被 hub 关闭：明确的重连信号，不是成功完成。
                self._closed_by_us = True
                return StreamFrame(kind=FRAME_CLOSED, watermark=self._watermark)
            try:
                envelope = self._subscription.events.get(
                    timeout=timeout if timeout is not None else 0.05
                )
            except queue.Empty:
                return None
            if envelope.request_id != self.request_id:
                continue  # hub 是进程级的：过滤其他 run 的事件
            if envelope.sequence <= self._watermark:
                continue  # `<=H` 去重（§7.4 规则 3）
            self._watermark = envelope.sequence
            self._done = self._done or envelope.type is EventType.run_terminal
            return StreamFrame(kind=FRAME_EVENT, watermark=self._watermark, event=envelope)

    def close(self) -> None:
        """断线/结束只撤销 subscriber；run 继续执行并存档（§7.4 规则 7）。"""

        self._closed_by_us = True
        if self._unsubscribe is not None:
            self._unsubscribe(self._subscription)
        else:
            self._subscription.closed.set()

    @property
    def watermark(self) -> int:
        return self._watermark

    # -- 内部 --------------------------------------------------------------------

    def _drain_pending(self) -> List[StreamFrame]:
        frames: List[StreamFrame] = []
        while True:
            frame = self._drain_pending_frame()
            if frame is None:
                return frames
            frames.append(frame)

    def _drain_pending_frame(self) -> Optional[StreamFrame]:
        while self._pending:
            envelope = self._pending.pop(0)
            if envelope.sequence <= self._watermark:
                continue
            self._watermark = envelope.sequence
            if envelope.type is EventType.run_terminal:
                self._done = True
            return StreamFrame(
                kind=FRAME_EVENT, watermark=self._watermark, event=envelope
            )
        return None


class RunStreamCoordinator:
    """按 (conversation, run, cursor) 构造一致性会话。"""

    def __init__(self, *, hub: Any, runs: Any) -> None:
        self._hub = hub
        self._runs = runs

    def open(
        self,
        conversation_id: str,
        request_id: str,
        *,
        cursor: Optional[int] = None,
        maxsize: Optional[int] = None,
    ) -> RunStreamSession:
        record = self._runs.get_run(request_id)
        if record is None or record.conversation_id != conversation_id:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在或不属于该会话",
                details={"request_id": request_id},
            )
        if cursor is not None and (isinstance(cursor, bool) or not isinstance(cursor, int)):
            raise WorkbenchError(
                WorkbenchErrorCode.cursor_invalid, "cursor 必须是整数"
            )
        # 先订阅、后读 high-water：见模块 docstring 的顺序论证。
        subscription = self._hub.subscribe(maxsize=maxsize)
        try:
            fresh = self._runs.get_run(request_id)
            if fresh is None:  # pragma: no cover - 删除竞争路径，防御性处理
                raise WorkbenchError(
                    WorkbenchErrorCode.run_not_found, "run 不存在"
                )
            high_water = fresh.last_sequence
            if cursor is not None and cursor > high_water:
                raise WorkbenchError(
                    WorkbenchErrorCode.cursor_invalid,
                    "cursor 超前于已提交事件，请用 fresh snapshot 重连",
                    details={"cursor": cursor, "high_water": high_water},
                )
            start = high_water if cursor is None else max(cursor, 0)
            if start == high_water:
                snapshot = dict(fresh.projection)
                replay: List[EventEnvelope] = []
            else:
                envelopes = self._runs.load_events(request_id, after_sequence=0)
                upto = [item for item in envelopes if item.sequence <= start]
                beyond = [item for item in envelopes if item.sequence > start]
                snapshot = replay_events(upto)
                replay = beyond
            terminal = fresh.status in {status.value for status in TERMINAL_RUN_STATUSES}
            return RunStreamSession(
                conversation_id=conversation_id,
                request_id=request_id,
                subscription=subscription,
                unsubscribe=self._hub.unsubscribe,
                replay=replay,
                snapshot=snapshot,
                start_cursor=start,
                terminal=terminal,
            )
        except BaseException:
            self._hub.unsubscribe(subscription)
            raise
