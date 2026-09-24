"""request-scoped 执行引擎：run 编排、事件落库与取消（设计 §3/§4.1/§4.5）。

每个 run 新建 registry、client、stop_event 与配置快照（§3 规则 3）；事件先
经 RunCommitter 提交再由 hub 发布；迟到回调按 captured context 身份与终态
校验丢弃。普通取消绝不触发 LabVIEW 强停；强停必须消费后端签发、绑定 run
与 context generation 的短时 challenge——本层不存在任何“N 秒后自动强停”
定时器（旧桌面 2.5 秒自动强停语义在此移除，不在新工作台复现）。断开
SSE、切换会话或关闭浏览器都不构成取消，取消只能来自显式 cancel 调用。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .approvals import ApprovalDecision, ApprovalKind, ApprovalService
from .conversations import ConversationRepository
from .errors import WorkbenchError, WorkbenchErrorCode
from .events import EventType, TextBatchPolicy
from .models import (
    CreateRunInput,
    MessageKind,
    MessageRole,
    RunRecord,
    RunStatus,
    TERMINAL_RUN_STATUSES,
    new_id,
    utc_now_iso,
)
from .runs import RunCommitter, RunRepository

FORCE_CHALLENGE_TTL_SECONDS = 60.0
SHUTDOWN_WAIT_TIMEOUT_SECONDS = 10.0
_ERROR_TEXT_MAX_CHARS = 512

FORCE_CHALLENGE_IMPACT = (
    "强制停止会立即中断当前 LabVIEW 操作（含 COM 提取），"
    "可能影响同一 LabVIEW 实例中正在进行的其他工作。"
)

_DROP_EVENT_CODES = frozenset(
    {
        WorkbenchErrorCode.event_after_terminal,
        WorkbenchErrorCode.run_already_terminal,
        WorkbenchErrorCode.invalid_transition,
    }
)


class _RunCancelled(Exception):
    """审批释放（取消/关闭）导致的内部停止信号，不越过引擎边界。"""


@dataclass(frozen=True)
class CapturedContext:
    """迟到回调的精确身份：会话、请求与代次（§4.1/§4.5）。"""

    conversation_id: str
    request_id: str
    generation: int


@dataclass(frozen=True)
class CancelHooks:
    """run 级取消钩子工厂的产物；真实实现绑定 broker 的精确 cancel_event。"""

    request: Optional[Callable[[], bool]] = None
    force: Optional[Callable[[], bool]] = None


@dataclass
class ToolExecutionContext:
    """每个 run 独立的执行上下文（§3 规则 3）；COM 调用留在所属 apartment。"""

    context: CapturedContext
    stop_event: threading.Event
    tool_registry: Any
    client: Any
    config_summary: Dict[str, Any]
    request_cancel: Optional[Callable[[], bool]] = None
    force_cancel: Optional[Callable[[], bool]] = None
    request_approval: Optional[Callable[..., bool]] = None

    def is_cancelled(self) -> bool:
        return self.stop_event.is_set()


@dataclass(frozen=True)
class ForceChallenge:
    challenge_id: str
    conversation_id: str
    request_id: str
    generation: int
    impact: str
    issued_at: str
    expires_at: float


@dataclass(frozen=True)
class ShutdownSummary:
    canceled: Tuple[str, ...]
    stuck: Tuple[str, ...]  # 仍在 canceling 的无响应请求，如实保留不伪称已关闭


@dataclass
class _ActiveRun:
    execution: ToolExecutionContext
    future: Any = None
    tool_call_ids: Dict[str, str] = field(default_factory=dict)
    dropped_events: int = 0

    @property
    def request_id(self) -> str:
        return self.execution.context.request_id


class _StreamBuffers:
    """文本/reasoning 增量按 8KiB/50ms 策略批量落库（§5.2）。"""

    def __init__(
        self,
        policy: TextBatchPolicy,
        append: Callable[[List[Tuple[EventType, Dict[str, Any]]]], Any],
        monotonic: Callable[[], float],
    ) -> None:
        self._policy = policy
        self._append = append
        self._monotonic = monotonic
        self.text = ""
        self.reasoning = ""
        self._pending_text = ""
        self._pending_reasoning = ""
        self._last_flush = monotonic()

    def add_text(self, chunk: str) -> None:
        self.text += chunk
        self._pending_text += chunk

    def add_reasoning(self, chunk: str) -> None:
        self.reasoning += chunk
        self._pending_reasoning += chunk

    def tick(self) -> None:
        now = self._monotonic()
        if self._policy.should_flush(self._pending_text, self._last_flush, now):
            self._flush_text()
        if self._policy.should_flush(self._pending_reasoning, self._last_flush, now):
            self._flush_reasoning()
        if not self._pending_text and not self._pending_reasoning:
            self._last_flush = now

    def finish(self) -> None:
        self._flush_text()
        self._flush_reasoning()

    def _flush_text(self) -> None:
        if self._pending_text:
            self._append([(EventType.assistant_delta, {"text": self._pending_text})])
            self._pending_text = ""
            self._last_flush = self._monotonic()

    def _flush_reasoning(self) -> None:
        if self._pending_reasoning:
            self._append(
                [(EventType.assistant_reasoning_delta, {"text": self._pending_reasoning})]
            )
            self._pending_reasoning = ""
            self._last_flush = self._monotonic()


class ExecutionEngine:
    """UI 无关的 run 编排：入队、流式事件、审批暂停与两类取消。"""

    def __init__(
        self,
        *,
        run_committer: RunCommitter,
        run_repository: RunRepository,
        conversations: ConversationRepository,
        approvals: ApprovalService,
        scheduler: Any,
        client_factory: Callable[[], Any],
        registry_factory: Callable[[], Any],
        text_policy: Optional[TextBatchPolicy] = None,
        hooks_factory: Optional[Callable[[threading.Event], CancelHooks]] = None,
        force_ttl_seconds: float = FORCE_CHALLENGE_TTL_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._committer = run_committer
        self._runs = run_repository
        self._conversations = conversations
        self._approvals = approvals
        self._scheduler = scheduler
        self._client_factory = client_factory
        self._registry_factory = registry_factory
        self._text_policy = text_policy or TextBatchPolicy()
        self._hooks_factory = hooks_factory
        self._force_ttl = float(force_ttl_seconds)
        self._monotonic = monotonic
        # RLock：submit 的关闭分支在持锁状态下也会走 _fail_silent 的句柄清理。
        self._lock = threading.RLock()
        self._handles: Dict[str, _ActiveRun] = {}
        self._challenges: Dict[str, ForceChallenge] = {}
        self._closed = False

    # -- 入队 ----------------------------------------------------------------

    def submit(
        self,
        *,
        conversation_id: str,
        idempotency_key: str,
        request_digest: str,
        messages: Sequence[Dict[str, Any]],
        user_text: str = "",
        config_summary: Optional[Dict[str, Any]] = None,
        hooks_factory: Optional[Callable[[threading.Event], CancelHooks]] = None,
    ) -> RunRecord:
        if self._closed:
            raise WorkbenchError(
                WorkbenchErrorCode.workbench_closing, "工作台正在关闭，拒绝新请求"
            )
        # §4.1：run.created 持久化成功后才入队；同 key 同摘要幂等返回。
        created = self._committer.create_run(
            CreateRunInput(
                conversation_id=conversation_id,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
                config_summary=config_summary or {},
            )
        )
        if not created.created:
            return created.record
        request_id = created.record.request_id

        stop_event = threading.Event()
        hooks_source = hooks_factory or self._hooks_factory
        hooks = hooks_source(stop_event) if hooks_source else CancelHooks()
        registry = self._registry_factory()
        execution = ToolExecutionContext(
            context=CapturedContext(
                conversation_id=conversation_id, request_id=request_id, generation=1
            ),
            stop_event=stop_event,
            tool_registry=registry,
            client=self._client_factory(),
            config_summary=dict(config_summary or {}),
            request_cancel=hooks.request,
            force_cancel=hooks.force,
        )
        # 工具层经 attach_context 拿到 request-scoped 上下文（审批/取消入口）。
        attacher = getattr(registry, "attach_context", None)
        if callable(attacher):
            attacher(execution)
        handle = _ActiveRun(execution=execution)
        execution.request_approval = (
            lambda kind, tool_name, summary: self._request_approval(
                handle, kind=kind, tool_name=tool_name, summary=summary
            )
        )
        try:
            self._conversations.append_message(
                conversation_id,
                request_id=request_id,
                role=MessageRole.user,
                kind=MessageKind.message,
                body={"content": str(user_text)},
            )
            self._append_status(handle, RunStatus.queued)
        except WorkbenchError as error:
            self._fail_silent(handle, error.message)
            raise
        with self._lock:
            if self._closed:
                self._fail_silent(handle, "工作台关闭")
                raise WorkbenchError(
                    WorkbenchErrorCode.workbench_closing, "工作台正在关闭，拒绝新请求"
                )
            self._handles[request_id] = handle
        try:
            future = self._scheduler.submit(
                lambda: self._run_worker(handle, list(messages)),
                cancel_event=stop_event,
            )
        except Exception as error:
            with self._lock:
                self._handles.pop(request_id, None)
            self._fail_silent(handle, "请求未能入队")
            raise WorkbenchError(
                WorkbenchErrorCode.internal,
                "请求未能入队",
                details={"error": str(error)},
            ) from error
        handle.future = future
        future.add_done_callback(lambda done: self._on_future_done(handle, done))
        record = self._runs.get_run(request_id)
        return record if record is not None else created.record

    # -- worker ----------------------------------------------------------------

    def _run_worker(self, handle: _ActiveRun, messages: List[Dict[str, Any]]) -> None:
        buffers = _StreamBuffers(
            self._text_policy,
            lambda events: self._append(handle, events),
            self._monotonic,
        )
        # client 会在本列表内 upsert 工具记忆（旧链持久化等价物）；记下起点
        # 键集，run 结束后只落新增条目（append-only 表无法表达原地更新）。
        known_memory_keys = {
            str(item.get("memory_key") or "")
            for item in messages
            if isinstance(item, dict) and item.get("kind") == "tool_memory"
        }
        try:
            self._append_status(handle, RunStatus.running, quiet=True)
            for chunk in handle.execution.client.agent_stream(
                messages,
                handle.execution.stop_event,
                handle.execution.tool_registry,
                on_tool=lambda phase, name, value: self._on_tool_event(
                    handle, phase, name, value
                ),
                on_reasoning=buffers.add_reasoning,
            ):
                if handle.execution.stop_event.is_set():
                    break
                buffers.add_text(str(chunk))
                buffers.tick()
            buffers.finish()
        except _RunCancelled:
            buffers.finish()
            self._persist_new_tool_memory(handle, messages, known_memory_keys)
            self._finish_canceled(handle, buffers)
            return
        except Exception as error:
            buffers.finish()
            self._persist_new_tool_memory(handle, messages, known_memory_keys)
            self._finish_failed(handle, buffers, str(error))
            return
        if handle.execution.stop_event.is_set():
            self._persist_new_tool_memory(handle, messages, known_memory_keys)
            self._finish_canceled(handle, buffers)
            return
        self._persist_new_tool_memory(handle, messages, known_memory_keys)
        self._finish_completed(handle, buffers)

    def _persist_new_tool_memory(
        self,
        handle: _ActiveRun,
        messages: List[Dict[str, Any]],
        known_memory_keys: set,
    ) -> None:
        """把 client 在本轮新增的工具记忆落库，供下一轮 authorize_from_messages。

        旧链由宿主把消息列表整体写回 JSON 档案；本层等价地只追加新 memory_key。
        持久化失败（会话已删/载荷超限）不影响本轮结论——记忆是增强而非承诺。
        """

        for item in messages:
            if not isinstance(item, dict) or item.get("kind") != "tool_memory":
                continue
            key = str(item.get("memory_key") or "")
            if not key or key in known_memory_keys:
                continue
            known_memory_keys.add(key)
            body = {k: v for k, v in item.items() if k != "role"}
            try:
                self._conversations.append_message(
                    handle.execution.context.conversation_id,
                    request_id=handle.request_id,
                    role=MessageRole.system,
                    kind=MessageKind.tool_memory,
                    body=body,
                )
            except WorkbenchError:
                continue

    def _on_tool_event(
        self,
        handle: _ActiveRun,
        phase: str,
        name: str,
        value: Any,
    ) -> None:
        """client 工具回调 → 事件；value 是内存对象，绝不落库（§3 规则 5）。"""

        phase = str(phase)
        name = str(name)
        if phase == "start":
            tool_call_id = new_id()
            handle.tool_call_ids[name] = tool_call_id
            self._append(
                handle,
                [(EventType.tool_started, {"tool_call_id": tool_call_id, "tool_name": name})],
            )
            return
        tool_call_id = handle.tool_call_ids.get(name)
        if not tool_call_id:
            return  # 无 start 的迟到回调，直接丢弃
        if phase == "progress":
            phase_text = ""
            if isinstance(value, dict):
                phase_text = str(value.get("phase") or "")
            self._append(
                handle,
                [(
                    EventType.tool_progress,
                    {"tool_call_id": tool_call_id, "phase": phase_text},
                )],
            )
            return
        error_text = ""
        if isinstance(value, dict) and value.get("error"):
            error_text = str(value.get("error"))
        if error_text:
            self._append(
                handle,
                [(
                    EventType.tool_failed,
                    {
                        "tool_call_id": tool_call_id,
                        "error": error_text[:_ERROR_TEXT_MAX_CHARS],
                    },
                )],
            )
        else:
            self._append(
                handle,
                [(EventType.tool_completed, {"tool_call_id": tool_call_id, "ok": True})],
            )

    # -- 审批暂停 --------------------------------------------------------------

    def _request_approval(
        self,
        handle: _ActiveRun,
        *,
        kind: Any,
        tool_name: str,
        summary: Dict[str, Any],
    ) -> bool:
        snapshot = self._approvals.create(
            conversation_id=handle.execution.context.conversation_id,
            request_id=handle.request_id,
            kind=ApprovalKind(kind),
            tool_name=tool_name,
            summary=summary,
        )
        self._append(
            handle,
            [(
                EventType.approval_requested,
                {
                    "approval_id": snapshot.approval_id,
                    "kind": snapshot.kind,
                    "tool_name": snapshot.tool_name,
                },
            )],
        )
        outcome = self._approvals.wait(snapshot.approval_id)
        decision_text = (
            outcome.decision.value if outcome.decision is not None else "canceled"
        )
        self._append(
            handle,
            [(
                EventType.approval_resolved,
                {"approval_id": snapshot.approval_id, "decision": decision_text},
            )],
        )
        if outcome.reason == "decision":
            return outcome.decision is ApprovalDecision.approved
        if outcome.reason == "timeout":
            return False  # §4.3：timeout 按拒绝处理，模型可继续
        # canceled/shutdown：停止本请求
        handle.execution.stop_event.set()
        raise _RunCancelled()

    # -- 终态收口 ----------------------------------------------------------------

    def _finish_completed(
        self, handle: _ActiveRun, buffers: _StreamBuffers
    ) -> None:
        try:
            self._append_assistant_message(handle, buffers, "completed")
        except WorkbenchError as error:
            self._finish_failed(handle, buffers, error.message)
            return
        self._append_terminal_quiet(handle, RunStatus.completed, "")

    def _finish_canceled(
        self, handle: _ActiveRun, buffers: _StreamBuffers
    ) -> None:
        record = self._runs.get_run(handle.request_id)
        if (
            record is not None
            and record.status not in {status.value for status in TERMINAL_RUN_STATUSES}
            and record.status != RunStatus.canceling.value
        ):
            try:
                self._append_status(handle, RunStatus.canceling)
            except WorkbenchError:
                pass
        try:
            if buffers.text:
                self._append_assistant_message(handle, buffers, "canceled")
        except WorkbenchError:
            pass
        self._append_terminal_quiet(handle, RunStatus.canceled, "")
        self._approvals.resolve_for_request(handle.request_id, "canceled")

    def _finish_failed(
        self, handle: _ActiveRun, buffers: _StreamBuffers, error_text: str
    ) -> None:
        try:
            if buffers.text or buffers.reasoning:
                self._append_assistant_message(handle, buffers, "failed", error_text)
        except WorkbenchError:
            pass
        self._append_terminal_quiet(handle, RunStatus.failed, error_text)
        self._approvals.resolve_for_request(handle.request_id, "worker_error")

    def _append_assistant_message(
        self,
        handle: _ActiveRun,
        buffers: _StreamBuffers,
        status: str,
        error_text: str = "",
    ) -> None:
        body: Dict[str, Any] = {"content": buffers.text, "status": status}
        if buffers.reasoning:
            body["reasoning"] = buffers.reasoning
        if error_text:
            body["error"] = error_text[:_ERROR_TEXT_MAX_CHARS]
        self._conversations.append_message(
            handle.execution.context.conversation_id,
            request_id=handle.request_id,
            role=MessageRole.assistant,
            kind=MessageKind.message,
            body=body,
        )

    def _append_terminal_quiet(
        self, handle: _ActiveRun, status: RunStatus, error_text: str
    ) -> None:
        try:
            self._append(
                handle,
                [(
                    EventType.run_terminal,
                    {"status": status.value, "error": error_text[:_ERROR_TEXT_MAX_CHARS]},
                )],
            )
        except WorkbenchError:
            pass

    def _fail_silent(self, handle: _ActiveRun, error_text: str) -> None:
        self._append_terminal_quiet(handle, RunStatus.failed, error_text)
        with self._lock:
            self._handles.pop(handle.request_id, None)
        self._approvals.resolve_for_request(handle.request_id, "worker_error")

    # -- 事件与状态辅助 -----------------------------------------------------------

    def _append(
        self, handle: _ActiveRun, events: List[Tuple[EventType, Dict[str, Any]]]
    ) -> List[Any]:
        try:
            return self._committer.append_events(
                handle.request_id,
                events,
                expected_conversation_id=handle.execution.context.conversation_id,
            )
        except WorkbenchError as error:
            if error.code in _DROP_EVENT_CODES:
                # 迟到回调：终态后事件按 §4.1 丢弃，不影响已落库结论。
                handle.dropped_events += len(events)
                return []
            raise

    def _append_status(
        self, handle: _ActiveRun, target: RunStatus, *, quiet: bool = False
    ) -> None:
        record = self._runs.get_run(handle.request_id)
        if record is None:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在",
                details={"request_id": handle.request_id},
            )
        phase = record.phase
        try:
            self._append(
                handle,
                [(EventType.run_status, {"status": target.value, "phase": phase})],
            )
        except WorkbenchError:
            if not quiet:
                raise

    # -- 取消与强停 ---------------------------------------------------------------

    def cancel(self, *, conversation_id: str, request_id: str) -> str:
        """普通取消：精确 captured context，绝不触发强停（§4.5）。"""

        record = self._runs.get_run(request_id)
        if record is None or record.conversation_id != conversation_id:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在或不属于该会话",
                details={"request_id": request_id, "conversation_id": conversation_id},
            )
        if record.status in {status.value for status in TERMINAL_RUN_STATUSES}:
            return "already_terminal"
        with self._lock:
            handle = self._handles.get(request_id)
        if handle is None:
            # 无活 worker（例如重启后遗留的 active run）：直接收口。
            self._finalize_without_worker(record)
            return "canceled"
        if record.status != RunStatus.canceling.value:
            try:
                self._append(
                    handle,
                    [(EventType.run_cancel_requested, {"request_id": request_id})],
                )
                self._append_status(handle, RunStatus.canceling)
            except WorkbenchError as error:
                if error.code in _DROP_EVENT_CODES:
                    return "already_terminal"
                raise
        handle.execution.stop_event.set()
        if handle.execution.request_cancel is not None:
            try:
                handle.execution.request_cancel()
            except Exception:
                pass
        # §4.3：普通取消使该 run 的 pending 审批失效并释放 waiter。
        self._approvals.resolve_for_request(request_id, "canceled")
        if handle.future is not None and not handle.future.running():
            self._scheduler.cancel(handle.future)
        return "canceling"

    def _finalize_without_worker(self, record: RunRecord) -> None:
        events: List[Tuple[EventType, Dict[str, Any]]] = []
        if record.status != RunStatus.canceling.value:
            events.append(
                (
                    EventType.run_cancel_requested,
                    {"request_id": record.request_id},
                )
            )
            events.append(
                (
                    EventType.run_status,
                    {"status": RunStatus.canceling.value, "phase": record.phase},
                )
            )
        events.append(
            (
                EventType.run_terminal,
                {"status": RunStatus.canceled.value, "error": ""},
            )
        )
        try:
            self._committer.append_events(
                record.request_id,
                events,
                expected_conversation_id=record.conversation_id,
            )
        except WorkbenchError as error:
            if error.code not in _DROP_EVENT_CODES:
                raise

    def issue_force_challenge(
        self, *, conversation_id: str, request_id: str
    ) -> ForceChallenge:
        record = self._runs.get_run(request_id)
        if record is None or record.conversation_id != conversation_id:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在或不属于该会话",
                details={"request_id": request_id},
            )
        if record.status in {status.value for status in TERMINAL_RUN_STATUSES}:
            raise WorkbenchError(
                WorkbenchErrorCode.run_already_terminal,
                "run 已结束，无需强停",
                details={"request_id": request_id, "status": record.status},
            )
        with self._lock:
            handle = self._handles.get(request_id)
        if handle is None:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "无可强停的活动执行",
                details={"request_id": request_id},
            )
        challenge = ForceChallenge(
            challenge_id=new_id(),
            conversation_id=conversation_id,
            request_id=request_id,
            generation=handle.execution.context.generation,
            impact=FORCE_CHALLENGE_IMPACT,
            issued_at=utc_now_iso(),
            expires_at=self._monotonic() + self._force_ttl,
        )
        with self._lock:
            self._challenges[challenge.challenge_id] = challenge
        return challenge

    def consume_force_challenge(
        self,
        *,
        challenge_id: str,
        conversation_id: str,
        request_id: str,
        confirmed: bool,
    ) -> None:
        """消费短时 challenge 触发强停；仅布尔 confirmed 不是充分身份绑定。"""

        if confirmed is not True:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "强停必须显式确认影响说明",
                details={"challenge_id": challenge_id},
            )
        with self._lock:
            challenge = self._challenges.pop(challenge_id, None)
        if (
            challenge is None
            or self._monotonic() > challenge.expires_at
            or challenge.conversation_id != conversation_id
            or challenge.request_id != request_id
        ):
            raise WorkbenchError(
                WorkbenchErrorCode.force_challenge_invalid,
                "强停凭证无效或已过期",
                details={"challenge_id": challenge_id},
            )
        with self._lock:
            handle = self._handles.get(request_id)
        if handle is None or handle.execution.context.generation != challenge.generation:
            # 旧请求不能终止接替它的新请求（§4.5）。
            raise WorkbenchError(
                WorkbenchErrorCode.force_challenge_invalid,
                "强停凭证与当前执行不匹配",
                details={"challenge_id": challenge_id},
            )
        record = self._runs.get_run(request_id)
        if record is None or record.status in {
            status.value for status in TERMINAL_RUN_STATUSES
        }:
            raise WorkbenchError(
                WorkbenchErrorCode.force_challenge_invalid,
                "run 已结束",
                details={"challenge_id": challenge_id},
            )
        if record.status != RunStatus.canceling.value:
            try:
                self._append(
                    handle,
                    [(EventType.run_force_cancel_requested, {"request_id": request_id})],
                )
                self._append_status(handle, RunStatus.canceling)
            except WorkbenchError as error:
                if error.code not in _DROP_EVENT_CODES:
                    raise
        handle.execution.stop_event.set()
        if handle.execution.force_cancel is not None:
            try:
                handle.execution.force_cancel()
            except Exception:
                pass
        # 强停同样是取消语义：pending 审批立即失效（§4.3）。
        self._approvals.resolve_for_request(request_id, "canceled")
        if handle.future is not None and not handle.future.running():
            self._scheduler.cancel(handle.future)

    # -- 关闭 ----------------------------------------------------------------------

    def shutdown(
        self, *, wait_timeout: float = SHUTDOWN_WAIT_TIMEOUT_SECONDS
    ) -> ShutdownSummary:
        """§6.4 顺序：停新命令 → 释放审批 → 普通取消 → 有界等待。"""

        with self._lock:
            already = self._closed
            self._closed = True
            handles = list(self._handles.values())
        if already:
            return ShutdownSummary(canceled=(), stuck=())
        self._approvals.release_all("shutdown")
        canceled: List[str] = []
        for handle in handles:
            try:
                self.cancel(
                    conversation_id=handle.execution.context.conversation_id,
                    request_id=handle.request_id,
                )
                canceled.append(handle.request_id)
            except WorkbenchError:
                pass
        self._scheduler.close(wait=False)
        deadline = self._monotonic() + max(0.0, float(wait_timeout))
        for handle in handles:
            future = handle.future
            if future is None:
                continue
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            if future.done():
                continue
            try:
                future.result(timeout=remaining)
            except BaseException:
                # 取消/异常都算结束；仍不结束的留在 stuck 中如实上报。
                pass
        stuck = tuple(
            sorted(
                handle.request_id
                for handle in handles
                if handle.future is None or not handle.future.done()
            )
        )
        return ShutdownSummary(canceled=tuple(sorted(canceled)), stuck=stuck)

    # -- 观测 ----------------------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def active_request_ids(self) -> Tuple[str, ...]:
        """当前仍在执行/取消中的 request_id 快照（§6.4 shutdown 预检用）。"""

        with self._lock:
            return tuple(sorted(self._handles))

    def get_execution(self, request_id: str) -> Optional[ToolExecutionContext]:
        with self._lock:
            handle = self._handles.get(request_id)
        return handle.execution if handle is not None else None

    def _on_future_done(self, handle: _ActiveRun, future: Any) -> None:
        if future.cancelled():
            # 排队中被取消：worker 从未启动，由这里收口 queued→canceling→canceled。
            self._finalize_prestart_cancel(handle)
            with self._lock:
                self._handles.pop(handle.request_id, None)
            return
        error = None
        try:
            error = future.exception()
        except BaseException as failure:  # 已取消的 future
            error = failure
        with self._lock:
            self._handles.pop(handle.request_id, None)
        if error is not None:
            # worker 不该让异常逃逸；防御性收口为 failed。
            self._append_terminal_quiet(handle, RunStatus.failed, str(error))
            self._approvals.resolve_for_request(handle.request_id, "worker_error")

    def _finalize_prestart_cancel(self, handle: _ActiveRun) -> None:
        record = self._runs.get_run(handle.request_id)
        if record is None or record.status in {
            status.value for status in TERMINAL_RUN_STATUSES
        }:
            return
        events: List[Tuple[EventType, Dict[str, Any]]] = []
        if record.status != RunStatus.canceling.value:
            events.append(
                (
                    EventType.run_cancel_requested,
                    {"request_id": handle.request_id},
                )
            )
            events.append(
                (
                    EventType.run_status,
                    {"status": RunStatus.canceling.value, "phase": record.phase},
                )
            )
        events.append(
            (
                EventType.run_terminal,
                {"status": RunStatus.canceled.value, "error": ""},
            )
        )
        try:
            self._committer.append_events(
                handle.request_id,
                events,
                expected_conversation_id=handle.execution.context.conversation_id,
            )
        except WorkbenchError as error:
            if error.code not in _DROP_EVENT_CODES:
                raise
        self._approvals.resolve_for_request(handle.request_id, "canceled")
