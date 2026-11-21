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
import inspect
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from lv_trans.contracts.budgets import default_finite_budget_profile
from ..agent.runtime import RuntimeCore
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
from .tool_results import TrustedToolResult, normalize_tool_status
from ..application.context import ExecutionContext, ResourceLedger, TaskLedger
from ..application.ports import ExecutionContextConsumer, ResourceOwnerProvider

FORCE_CHALLENGE_TTL_SECONDS = 60.0
SHUTDOWN_WAIT_TIMEOUT_SECONDS = 10.0
_ERROR_TEXT_MAX_CHARS = 512
_CONVERSION_TOOLS = frozenset({"convert_vi", "convert_vi_batch", "convert_vi_folder"})
_GRAPH_PROGRESS_PHASES = {
    "graph_start": "graph_read", "graph_read": "graph_read", "graph_ready": "graph_ready",
    "graph_naming": "graph_naming", "graph_emit": "graph_emit", "graph_register": "graph_register",
}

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


def _create_client(factory: Callable[..., Any], configuration: Any) -> Any:
    """Adapt declared legacy no-argument factories, not exceptions inside them."""
    signature = inspect.signature(factory)
    if configuration is not None:
        try:
            signature.bind(configuration)
        except TypeError:
            try:
                signature.bind(run_configuration=configuration)
            except TypeError:
                signature.bind()  # invalid factories fail before their invocation
            else:
                return factory(run_configuration=configuration)
        else:
            return factory(configuration)
    return factory()


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _activity_target(value: Any, key: str) -> str:
    raw = value.get(key)
    if not isinstance(raw, str) or len(raw) > 2048 or not raw.isprintable():
        return ""
    path = PureWindowsPath(raw)
    if key == "vi_path" and path.suffix.lower() != ".vi":
        return ""
    return path.name[:240]


def _tool_start_note(name: str, value: Any) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    labels = {"inspect_vi": "解析", "inspect_vi_folder": "解析目录", "inspect_vi_batch": "批量解析",
              "read_vi_section": "读取片段", "convert_vi": "转换", "convert_vi_folder": "转换目录",
              "convert_vi_batch": "批量转换"}
    if name not in labels:
        return None
    if name.endswith("_batch"):
        paths = value.get("vi_paths")
        target = "{} 个 VI".format(len(paths)) if isinstance(paths, list) else ""
    else:
        target = _activity_target(value, "folder_path" if name.endswith("_folder") else "vi_path")
    if not target:
        return None
    if name == "read_vi_section":
        offset = value.get("offset", 0)
        if type(offset) is int and 0 <= offset < 2 ** 63:
            target += "（从字符位置 {:,} 开始）".format(offset)
    elif name in _CONVERSION_TOOLS and value.get("target") in ("python", "c"):
        target += " → " + ("Python" if value["target"] == "python" else "C")
    return "开始{} · {}".format(labels[name], target)


def _section_result_note(value: Any, status: str) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    target = _activity_target(value, "vi_path")
    if not target:
        return None
    start, end, total = (value.get(key) for key in ("offset", "next_offset", "total_chars"))
    if status in ("succeeded", "degraded") and all(type(n) is int and 0 <= n < 2 ** 63 for n in (start, end, total)):
        if start < end <= total:
            return "已读取 {} 第 {:,}–{:,} 个字符，共 {:,} 个字符{}".format(
                target, start + 1, end, total, "（解析结果有降级）" if status == "degraded" else "")
        if start >= total and end == total:
            return "{} 已到末尾，共 {:,} 个字符".format(target, total)
    return "读取失败 · " + target if status == "failed" else None


def _graph_progress_note(stage: str, current: Any, total: Any) -> Optional[str]:
    if type(current) is not int or type(total) is not int or current < 0 or total < 0:
        return None
    if stage == "graph_start":
        return "正在读取 {} 个根 VI 及其依赖。".format(total)
    if stage == "graph_read":
        # The dependency total is unknown until the closure is built.
        if current in (1, 4, 8) or (current > 0 and current % (16 if current <= 128 else 64) == 0):
            return "已处理 {} 个 VI 的读取。".format(current)
    if stage == "graph_ready" and current <= total:
        return "已整理调用树，{}/{} 个 VI 获得 IR。".format(current, total)
    if stage == "graph_naming":
        return "正在整理模型提供的变量命名建议。"
    if stage == "graph_emit" and current <= total:
        if current == 0:
            return "正在生成并检查代码，共 {} 个 VI。".format(total)
        step = max(1, (total + 7) // 8)
        if current in (1, total) or current % step == 0:
            return "代码处理进度 {}/{} 个 VI。".format(current, total)
    if stage == "graph_register":
        return "正在汇总转换结果并登记工件。"
    return None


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
    run_configuration: Any = field(default=None, repr=False)
    execution_context: Optional[ExecutionContext] = field(default=None, repr=False)
    request_cancel: Optional[Callable[[], bool]] = None
    force_cancel: Optional[Callable[[], bool]] = None
    request_approval: Optional[Callable[..., bool]] = None
    publish_tool_result: Optional[Callable[[TrustedToolResult], None]] = None
    publication_service: Any = field(default=None, repr=False)
    publication_failures: List[Any] = field(default_factory=list, repr=False)
    stage_selection: Any = field(default=None, repr=False)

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
    tool_progress_phases: Dict[str, str] = field(default_factory=dict)
    progress_notes: List[str] = field(default_factory=list)
    tool_result_statuses: Dict[str, str] = field(default_factory=dict)
    artifact_keys: Dict[Tuple[Any, ...], str] = field(default_factory=dict)
    dropped_events: int = 0
    publication_close_requested: bool = False
    storage_activity: Any = None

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
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None

    def add_text(self, chunk: str) -> None:
        with self._lock:
            self.text += chunk
            self._pending_text += chunk
            self._schedule_flush()

    def add_reasoning(self, chunk: str) -> None:
        with self._lock:
            self.reasoning += chunk
            self._pending_reasoning += chunk
            self._schedule_flush()

    def _schedule_flush(self) -> None:
        if not (self._pending_text or self._pending_reasoning):
            return
        now = self._monotonic()
        if (self._policy.should_flush(self._pending_text, self._last_flush, now)
                or self._policy.should_flush(self._pending_reasoning, self._last_flush, now)):
            self._flush_pending()
        elif self._timer is None:
            remaining = self._policy.max_interval_seconds - (now - self._last_flush)
            self._timer = threading.Timer(remaining, self._flush_when_due)
            self._timer.daemon = True
            self._timer.start()

    def _flush_when_due(self) -> None:
        with self._lock:
            if self._timer is threading.current_thread():
                try:
                    self._flush_pending()
                except Exception:
                    # Keep the batch for the worker's next write or final flush.
                    pass

    def finish(self) -> None:
        with self._lock:
            self._flush_pending()

    def _flush_pending(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        events = []
        if self._pending_text:
            events.append((EventType.assistant_delta, {"text": self._pending_text}))
        if self._pending_reasoning:
            events.append((EventType.assistant_reasoning_delta, {"text": self._pending_reasoning}))
        if events:
            self._append(events)
            self._pending_text = ""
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
        artifacts: Optional[Any] = None,
        storage: Optional[Any] = None,
        publication_factory: Optional[Callable[[ToolExecutionContext], Any]] = None,
        text_policy: Optional[TextBatchPolicy] = None,
        hooks_factory: Optional[Callable[[threading.Event], CancelHooks]] = None,
        force_ttl_seconds: float = FORCE_CHALLENGE_TTL_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
        finite_budget_profile=None,
    ) -> None:
        self._committer = run_committer
        self._runs = run_repository
        self._conversations = conversations
        self._approvals = approvals
        self._scheduler = scheduler
        self._client_factory = client_factory
        self._registry_factory = registry_factory
        self._artifacts = artifacts
        self._storage = storage
        self._publication_factory = publication_factory
        self._text_policy = text_policy or TextBatchPolicy()
        self._hooks_factory = hooks_factory
        self._force_ttl = float(force_ttl_seconds)
        self._monotonic = monotonic
        from ..contracts.budgets import FiniteBudgetProfile
        self._finite_budget_profile = (default_finite_budget_profile()
                                       if finite_budget_profile is None else finite_budget_profile)
        if type(self._finite_budget_profile) is not FiniteBudgetProfile:
            raise TypeError("Expected a FiniteBudgetProfile")
        # RLock：submit 的关闭分支在持锁状态下也会走 _fail_silent 的句柄清理。
        self._lock = threading.RLock()
        self._handles: Dict[str, _ActiveRun] = {}
        self._challenges: Dict[str, ForceChallenge] = {}
        self._closed = False
        self._owner_resources = ResourceLedger()
        self._resource_ledgers = [self._owner_resources]
        from ..application.stage_selection import DEFAULT_STAGE_SELECTION
        self._stage_selection_policy = DEFAULT_STAGE_SELECTION
        self._stage_history = {}

    def resource_observation(self):
        return tuple(ledger.observation() for ledger in self._resource_ledgers)

    # -- 入队 ----------------------------------------------------------------

    def submit(
        self,
        *,
        conversation_id: str,
        idempotency_key: str,
        request_digest: str,
        messages: Union[Sequence[Dict[str, Any]], ExecutionContextConsumer],
        user_text: str = "",
        quoted_message: Optional[Dict[str, Any]] = None,
        config_summary: Optional[Dict[str, Any]] = None,
        run_configuration: Any = None,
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
            ),
            user_text=user_text, quoted_message=quoted_message,
        )
        if not created.created:
            return created.record
        request_id = created.record.request_id

        stop_event = threading.Event()
        execution = ToolExecutionContext(
            context=CapturedContext(
                conversation_id=conversation_id, request_id=request_id, generation=1
            ),
            stop_event=stop_event,
            tool_registry=None,
            client=None,
            config_summary=dict(config_summary or {}),
            run_configuration=run_configuration,
            execution_context=ExecutionContext(TaskLedger(request_id, finite_profile=self._finite_budget_profile), owner_resources=self._owner_resources),
        )
        handle = _ActiveRun(execution=execution)
        execution.publish_tool_result = lambda result: self._publish_tool_result(handle, result)
        execution.request_approval = (
            lambda kind, tool_name, summary: self._request_approval(
                handle, kind=kind, tool_name=tool_name, summary=summary
            )
        )
        with self._lock:
            current = self._runs.get_run(request_id)
            if current is not None and current.status in {status.value for status in TERMINAL_RUN_STATUSES}:
                return current
            self._handles[request_id] = handle
        try:
            if self._storage is not None:
                handle.storage_activity = self._storage.begin_activity()
            hooks_source = hooks_factory or self._hooks_factory
            hooks = hooks_source(stop_event) if hooks_source else CancelHooks()
            execution.request_cancel = hooks.request
            execution.force_cancel = hooks.force
            if self._publication_factory is None:
                execution.tool_registry = self._registry_factory()
            else:
                from ..delivery.publication import PublicationService
                pair = self._publication_factory(execution)
                if (type(pair) is not tuple or len(pair) != 2
                        or type(pair[0]) is not PublicationService
                        or pair[0].context is not execution.execution_context
                        or getattr(pair[1], '_publication_service', None) is not pair[0]):
                    raise TypeError('Publication factory must bind the actual root context and registry')
                execution.publication_service, execution.tool_registry = pair
                if self._artifacts is None:
                    raise TypeError('Publication artifact reader required')
                self._artifacts.bind_publication(pair[0])
            if isinstance(execution.tool_registry, ResourceOwnerProvider):
                resources = execution.tool_registry.owner_resources()
                if execution.publication_service is None:
                    execution.execution_context = ExecutionContext(execution.execution_context.ledger,
                                                                   owner_resources=resources)
                else:
                    ledger = execution.execution_context.ledger
                    with ledger._lock:
                        if any(ledger._counts.values()) or any(ledger._reserved.values()):
                            raise ValueError('Publication registry must bind before task work')
                        execution.execution_context._owner_resources = resources
                with self._lock:
                    if resources not in self._resource_ledgers:
                        self._resource_ledgers.append(resources)
            execution.client = _create_client(self._client_factory, run_configuration)
            if isinstance(execution.tool_registry, ExecutionContextConsumer):
                execution.tool_registry.bind_execution_context(execution.execution_context)
            if isinstance(execution.client, ExecutionContextConsumer):
                execution.client.bind_execution_context(execution.execution_context)
            if isinstance(messages, ExecutionContextConsumer):
                messages.bind_execution_context(execution.execution_context)
                try:
                    messages = list(messages)
                except Exception:
                    if not stop_event.is_set():
                        raise
                    messages = []  # Follow the existing pre-queue cancellation path.
            attacher = getattr(execution.tool_registry, "attach_context", None)
            if callable(attacher):
                attacher(execution)
            with self._lock:
                if stop_event.is_set():
                    self._close_client(execution.client)
                    self._finish_storage(handle)
                    current = self._runs.get_run(request_id)
                    self._finalize_without_worker(current)
                    self._handles.pop(request_id, None)
                    return self._runs.get_run(request_id)
                self._append_status(handle, RunStatus.queued)
                if execution.publication_service is not None:
                    # Minted only by this newly created, root-bound engine run.
                    # Canonical event projection stays identical at every H.
                    self._artifacts._event_owned_requests.add(request_id)
        except Exception as error:
            stop_event.set()
            self._finish_storage(handle)
            if execution.publication_service is not None:
                execution.publication_failures.append(error)
            quota_exceeded = isinstance(error, WorkbenchError) and error.code is WorkbenchErrorCode.storage_quota
            message = str(error) if quota_exceeded else "请求初始化失败，请检查本地诊断"
            try:
                self._fail_silent(handle, message)
            except BaseException as cleanup_error:
                if execution.publication_service is None:
                    raise
                execution.publication_failures.append(cleanup_error)
            if quota_exceeded:
                raise
            raise WorkbenchError(WorkbenchErrorCode.internal, message) from error
        with self._lock:
            if self._closed:
                try:
                    self._fail_silent(handle, "工作台关闭")
                finally:
                    self._finish_storage(handle)
                raise WorkbenchError(
                    WorkbenchErrorCode.workbench_closing, "工作台正在关闭，拒绝新请求"
                )
            self._handles[request_id] = handle
        if execution.publication_service is not None:
            messages = [dict(message) if message.get('role') == 'user' else {
                'role': message.get('role', 'system'),
                'content': 'Prior message is unverified for this publication request.'}
                for message in messages]
        try:
            future = self._scheduler.submit(
                lambda: self._run_worker(handle, list(messages)),
                cancel_event=stop_event,
            )
        except Exception as error:
            with self._lock:
                self._handles.pop(request_id, None)
            try:
                self._fail_silent(handle, "请求未能入队")
            finally:
                self._finish_storage(handle)
            raise WorkbenchError(
                WorkbenchErrorCode.internal,
                "请求未能入队",
                details={},
            ) from error
        handle.future = future
        future.add_done_callback(lambda done: self._on_future_done(handle, done))
        if stop_event.is_set() and not future.running():
            self._scheduler.cancel(future)
        record = self._runs.get_run(request_id)
        return record if record is not None else created.record

    # -- worker ----------------------------------------------------------------

    def _run_worker(self, handle: _ActiveRun, messages: List[Dict[str, Any]]) -> None:
        from ..application.stage_selection import StageSelection, selection_scope
        execution = handle.execution
        selection = StageSelection(execution.execution_context, execution.stop_event,
                                   self._stage_selection_policy)
        with self._lock:
            execution.stage_selection = selection
        try:
            with selection_scope(selection):
                self._run_worker_body(handle, messages)
        finally:
            # Closed selections retain only bounded public receipts and keys,
            # never a material session, credential, SDK or live task context.
            with self._lock:
                self._stage_history[handle.request_id] = selection
                while len(self._stage_history) > self._stage_selection_policy.max_runs:
                    self._stage_history.pop(next(iter(self._stage_history)))

    def stage_selection(self, request_id):
        with self._lock:
            handle = self._handles.get(request_id)
            return (handle.execution.stage_selection if handle is not None
                    else self._stage_history.get(request_id))

    def _run_worker_body(self, handle: _ActiveRun, messages: List[Dict[str, Any]]) -> None:
        buffers = _StreamBuffers(
            self._text_policy,
            lambda events: self._append(handle, events),
            self._monotonic,
        )
        publication = handle.execution.publication_service
        rendered = [False]
        def finish_buffers():
            if publication is not None and not rendered[0]:
                rendered[0] = True
                try:
                    text = publication.summary_text()
                except Exception:
                    text = 'Delivery: blocked. Current publication check unavailable.'
                buffers.add_text(text)
            buffers.finish()
        try:
            if handle.execution.stop_event.is_set():
                finish_buffers()
                self._finish_canceled(handle, buffers)
                return
            self._append_status(handle, RunStatus.running, quiet=True)
            phase_observer = {}
            if isinstance(handle.execution.client, RuntimeCore):
                phase_observer["on_event"] = lambda event: self._on_agent_event(handle, event)
            stream = handle.execution.client.agent_stream(
                messages,
                handle.execution.stop_event,
                handle.execution.tool_registry,
                on_tool=lambda phase, name, value: self._on_tool_event(
                    handle, phase, name, value
                ),
                on_reasoning=(buffers.add_reasoning if publication is None else
                              lambda value: publication.retain_model_output('reasoning', value)),
                **phase_observer,
            )
            if publication is not None:
                stream = publication.model_stream(stream, owner=handle.execution.client)
            try:
                for chunk in stream:
                    if handle.execution.stop_event.is_set():
                        break
                    if publication is None:
                        buffers.add_text(str(chunk))
                    else:
                        publication.retain_model_output('text', str(chunk))
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            finish_buffers()
        except _RunCancelled:
            finish_buffers()
            self._persist_memory_updates(handle)
            self._finish_canceled(handle, buffers)
            return
        except Exception as error:
            if publication is not None:
                publication.retain_model_output('worker_failure', error)
            finish_buffers()
            self._persist_memory_updates(handle)
            if handle.execution.stop_event.is_set() or self._termination_reason(handle) == "cancelled":
                self._finish_canceled(handle, buffers)
            else:
                self._finish_failed(handle, buffers, self._termination_error(handle) or "请求执行失败，请检查本地诊断")
            return
        if handle.execution.stop_event.is_set() or self._termination_reason(handle) == "cancelled":
            self._persist_memory_updates(handle)
            self._finish_canceled(handle, buffers)
            return
        self._persist_memory_updates(handle)
        termination_error = self._termination_error(handle)
        if termination_error:
            self._finish_failed(handle, buffers, termination_error)
        else:
            self._finish_completed(handle, buffers)

    @staticmethod
    def _termination_reason(handle: _ActiveRun) -> str:
        termination = getattr(handle.execution.client, "termination", None)
        reason = getattr(termination, "reason", None)
        value = getattr(reason, "value", reason)
        return value if value in ("completed", "failed", "cancelled", "deadline", "round_budget", "tool_budget", "context_budget") else ""

    @classmethod
    def _termination_error(cls, handle: _ActiveRun) -> str:
        # Persist canonical reasons, never runtime/provider detail or raw args.
        messages = {
            "failed": "请求执行失败，请检查本地诊断",
            "deadline": "请求达到执行时限",
            "round_budget": "请求达到 Agent 轮次预算",
            "tool_budget": "请求达到工具调用预算",
            "context_budget": "当前问题、必需规则或待核对材料超过模型上下文。请缩小本轮分析范围，或在新对话中引用目标 VI 和具体问题。",
        }
        reason = cls._termination_reason(handle)
        return "[{}] {}".format(reason, messages[reason]) if reason in messages else ""

    def _persist_memory_updates(self, handle: _ActiveRun) -> None:
        """Append explicit client-owned versions, including existing memory keys.

        The input history is not an output channel. Immutable payloads are
        converted to JSON containers only here, never serialized with secrets.
        """
        for update in getattr(handle.execution.client, "memory_updates", ()):
            publication = handle.execution.publication_service
            if publication is not None:
                publication.retain_model_output('memory_update', update)
            key = update.key
            if not isinstance(key, str) or not key:
                continue
            if publication is not None:
                body = {'content': publication.summary_text(), 'kind': 'tool_memory'}
            else:
                body = _json_value(update.payload)
                if not isinstance(body, dict):
                    continue
            body.pop("role", None)
            body["memory_key"] = key
            body["memory_version"] = update.version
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

    def _cancel_task(self, handle):
        context = handle.execution.execution_context
        if context is None:
            return
        try:
            context.cancel()
        except BaseException as error:
            if handle.execution.publication_service is not None:
                handle.execution.publication_failures.append(error)
                handle.execution.publication_service.retain_model_output('durable_cancel_failure', error)
                handle.execution.stop_event.set()
                self._close_cancelled_publication(handle)
            raise

    def _close_cancelled_publication(self, handle):
        with self._lock:
            if handle.publication_close_requested:
                return
            handle.publication_close_requested = True
        self._close_client(handle.execution.client)
        self._approvals.resolve_for_request(handle.request_id, 'canceled')
        callback = handle.execution.request_cancel
        if callback is not None:
            try:
                callback()
            except Exception as error:
                handle.execution.publication_failures.append(error)

    @staticmethod
    def _close_client(client: Any) -> None:
        cancel = getattr(client, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass

    def _on_agent_event(self, handle: _ActiveRun, event) -> None:
        if event.kind != "phase":
            return
        phase = event.data.get("phase")
        if phase not in ("planning", "reuse_vi", "analyze_subvi", "analyzing", "responding"):
            return
        with self._lock:
            if (self._handles.get(handle.request_id) is not handle
                    or handle.execution.stop_event.is_set()):
                return
            record = self._runs.get_run(handle.request_id)
            if record is not None and record.status == RunStatus.running.value and record.phase != phase:
                self._append(handle, [(EventType.run_status, {"status": record.status, "phase": phase})])

    def _on_tool_event(
        self,
        handle: _ActiveRun,
        phase: str,
        name: str,
        value: Any,
    ) -> None:
        """只发布白名单阶段及按读取事实构造的简短说明。"""

        phase = str(phase)
        name = str(name)
        if handle.execution.publication_service is not None:
            from ..agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME
            if name not in TOOL_DEFINITIONS_BY_NAME:
                return
        if phase == "start":
            tool_call_id = new_id()
            handle.tool_call_ids[name] = tool_call_id
            self._append(
                handle,
                [(EventType.tool_started, {"tool_call_id": tool_call_id, "tool_name": name})],
            )
            note = _tool_start_note(name, value)
            if note:
                self._publish_progress_note(handle, note)
            return
        tool_call_id = handle.tool_call_ids.get(name)
        if not tool_call_id:
            return  # 无 start 的迟到回调，直接丢弃
        if phase == "progress":
            phase_text = value.get("phase", value.get("stage")) if isinstance(value, dict) else None
            graph_progress = (name in _CONVERSION_TOOLS and isinstance(phase_text, str)
                              and phase_text in _GRAPH_PROGRESS_PHASES)
            if graph_progress:
                note = _graph_progress_note(phase_text, value.get("current"), value.get("total"))
                phase_text = _GRAPH_PROGRESS_PHASES[phase_text]
            else:
                note = None
            if name in ("inspect_vi", "inspect_vi_batch", "inspect_vi_folder") and phase_text in (
                    "node_ready", "node_failed"):
                target = _activity_target(value, "vi_path")
                if target:
                    label = "已取得框图" if phase_text == "node_ready" else "未取得框图"
                    self._publish_progress_note(handle, "{} · {}".format(label, target))
                return
            if name in ("inspect_vi", "inspect_vi_batch", "inspect_vi_folder") and phase_text in (
                    "extract", "root_read", "tree_ready", "tree_blocked"):
                path = value.get("vi_path")
                current, total = value.get("current"), value.get("total")
                if isinstance(path, str) and type(current) is int and type(total) is int:
                    notes = {
                        "extract": "正在读取 VI {}".format(path),
                        "root_read": "已读取 {} 的框图，共 {:,} 个伪代码字符。".format(path, current),
                        "tree_ready": "调用树已整理，{} 个 VI 有可用分析，共发现 {} 个 VI。".format(current, total),
                        "tree_blocked": "LabVIEW 弹窗阻断了子 VI 读取：{}".format(path),
                    }
                    self._publish_progress_note(handle, notes[phase_text])
                if phase_text != "extract":
                    return
            if not graph_progress and phase_text not in ("run", "extract", "parse", "generate", "parsing",
                                                        "recursive", "read_subvi", "parse_tree"):
                phase_text = ""
            with self._lock:
                if (handle.tool_call_ids.get(name) == tool_call_id
                        and not handle.execution.stop_event.is_set()):
                    if handle.tool_progress_phases.get(tool_call_id) != phase_text:
                        self._append(handle, [(EventType.tool_progress, {
                            "tool_call_id": tool_call_id, "phase": phase_text,
                        })])
                        handle.tool_progress_phases[tool_call_id] = phase_text
                    if note is not None:
                        self._publish_progress_note(handle, note)
            return
        if phase != "done":
            return
        # Consume once: duplicate/unknown phase callbacks cannot complete twice.
        handle.tool_call_ids.pop(name, None)
        previous_phase = handle.tool_progress_phases.pop(tool_call_id, None)
        sink_status = handle.tool_result_statuses.pop(name, None)
        status = sink_status or normalize_tool_status(name, value)
        if handle.execution.publication_service is not None:
            definition = TOOL_DEFINITIONS_BY_NAME.get(name)
            if definition is not None and definition.artifact_role == 'convert' and sink_status is None:
                status = 'failed'  # A producer done DTO cannot replace the root registry sink.
        if name in _CONVERSION_TOOLS and previous_phase in _GRAPH_PROGRESS_PHASES.values():
            notes = {"succeeded": "转换处理已结束。", "degraded": "转换处理已结束，结果或验证待确认。",
                     "failed": "转换失败，请查看本轮诊断。", "canceled": "转换已取消。"}
            self._publish_progress_note(handle, notes[status])
        if name == "read_vi_section":
            note = _section_result_note(value, status)
            if note:
                self._publish_progress_note(handle, note)
        if status == "failed":
            self._append(handle, [(EventType.tool_failed, {
                "tool_call_id": tool_call_id, "error": "工具执行失败，请查看产物报告",
            })])
        else:
            events = []
            if status != "succeeded":
                events.append((EventType.tool_progress, {
                    "tool_call_id": tool_call_id, "phase": status,
                }))
            events.append((EventType.tool_completed, {
                "tool_call_id": tool_call_id, "ok": status == "succeeded",
            }))
            self._append(handle, events)

    def _publish_progress_note(self, handle: _ActiveRun, note: str) -> None:
        with self._lock:
            if (self._handles.get(handle.request_id) is not handle
                    or handle.execution.stop_event.is_set()
                    or len(handle.progress_notes) >= 128):
                return
            note = note[:2048]
            if handle.progress_notes and handle.progress_notes[-1] == note:
                return
            if len(handle.progress_notes) == 127:
                note = "执行明细已达显示上限，后续结果可在本轮报告中查看。"
            self._append(handle, [(EventType.assistant_progress, {"text": note})])
            handle.progress_notes.append(note)

    def _publish_tool_result(self, handle: _ActiveRun, result: TrustedToolResult) -> None:
        """Registry-only sink. Register first, then commit/publish IDs before terminal.

        The engine lock fences terminal commits against registration; canceled,
        detached, mismatched and late contexts cannot add artifacts after a run.
        ArtifactService owns existence/containment/hash/extension validation.
        """

        with self._lock:
            record = self._runs.get_run(handle.request_id)
            if (self._handles.get(handle.request_id) is not handle
                    or handle.execution.stop_event.is_set()
                    or record is None
                    or record.conversation_id != handle.execution.context.conversation_id
                    or record.status in {status.value for status in TERMINAL_RUN_STATUSES}):
                return
            publication = handle.execution.publication_service
            if publication is not None:
                from ..agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME
                definition = TOOL_DEFINITIONS_BY_NAME.get(result.tool_name)
                if definition is None:
                    return
                if definition.artifact_role != 'convert':
                    handle.tool_result_statuses[result.tool_name] = result.status
                    return
                def append_root(outbox_id, artifacts):
                    if handle.execution.stop_event.is_set():
                        return False
                    committed = {(event.payload.get('artifact_id'), event.payload.get('revision'))
                                 for event in self._runs.load_events(handle.request_id)
                                 if event.type == EventType.artifact_updated.value}
                    events = [(EventType.artifact_updated, {
                        'artifact_id': item['artifact_id'], 'revision': item['revision']})
                        for item in artifacts
                        if (item['artifact_id'], item['revision']) not in committed]
                    if events:
                        self._append(handle, events)
                    return True
                publication.publish_wakeups(append_root)
                # The concrete registry rendered this operation's actual root
                # result. Preserve an explicit failure/cancel; never upgrade it
                # using some other previously published request unit.
                handle.tool_result_statuses[result.tool_name] = result.status
                return
            status = result.status
            # A root replaced by a junction/symlink cannot rebind this policy.
            root = Path(result.output_root)
            try:
                root_bound = root.is_absolute() and root.resolve(strict=True) == root
            except (OSError, RuntimeError, ValueError):
                root_bound = False
            if result.artifacts and not root_bound:
                handle.tool_result_statuses[result.tool_name] = "failed"
                return
            if self._artifacts is not None:
                for artifact in result.artifacts:
                    try:
                        key = (str(Path(artifact.backend_path).resolve(strict=True)).casefold(),
                               artifact.target, artifact.kind, result.status,
                               tuple(sorted(artifact.proof.items())))
                        previous = handle.artifact_keys.get(key)
                        if previous:
                            try:
                                # Reuse only unchanged evidence; a later real tool
                                # may regenerate this path with different contents.
                                self._artifacts.preview(previous, max_bytes=0)
                            except WorkbenchError as error:
                                if error.code is not WorkbenchErrorCode.artifact_changed:
                                    raise
                            else:
                                continue
                        registered = self._artifacts.register(
                            handle.request_id, output_root=result.output_root,
                            backend_path=artifact.backend_path, target=artifact.target,
                            kind=artifact.kind, manifest={
                                "tool_name": result.tool_name,
                                "operation_status": result.status,
                                "proof": artifact.proof,
                            },
                        )
                        retainer = getattr(handle.execution.tool_registry, "retain_registered_artifact", None)
                        if artifact.kind == "code" and getattr(self._artifacts, "storage", None) is not None and callable(retainer):
                            retainer(registered)
                    except (WorkbenchError, OSError, RuntimeError, ValueError):
                        # No backend exception/path/source text escapes to events.
                        status = "failed"
                        continue
                    handle.artifact_keys[key] = registered.artifact_id
                    events = [(EventType.artifact_updated, {
                        "artifact_id": registered.artifact_id, "revision": registered.revision,
                    })]
                    if artifact.kind == "report":
                        events.append((EventType.artifact_report_available, {
                            "artifact_id": registered.artifact_id,
                        }))
                    self._append(handle, events)
            handle.tool_result_statuses[result.tool_name] = status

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
        if handle.execution.execution_context is not None:
            self._cancel_task(handle)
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
            if buffers.text or handle.progress_notes:
                self._append_assistant_message(handle, buffers, "canceled")
        except WorkbenchError:
            pass
        self._append_terminal_quiet(handle, RunStatus.canceled, "")
        self._approvals.resolve_for_request(handle.request_id, "canceled")

    def _finish_failed(
        self, handle: _ActiveRun, buffers: _StreamBuffers, error_text: str
    ) -> None:
        try:
            if buffers.text or buffers.reasoning or handle.progress_notes:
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
        publication = handle.execution.publication_service
        body: Dict[str, Any] = {"content": buffers.text, "status": status}
        if handle.progress_notes:
            body["progress"] = list(handle.progress_notes)
        if publication is not None:
            body['content'] = publication.summary_text()
            body['delivery'] = publication.report()
        if buffers.reasoning and publication is None:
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
        publication = handle.execution.publication_service
        if publication is not None:
            # Stop acceptance in the canonical runtime before the UI projection.
            publication.finish()
            if error_text:
                publication.retain_model_output('terminal_error', error_text)
                error_text = 'Request failed; see owned diagnostics.'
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
        handle.execution.stop_event.set()
        try:
            self._cancel_task(handle)
            record = self._runs.get_run(handle.request_id)
            if record is not None and record.status == RunStatus.canceling.value:
                self._finalize_without_worker(record)
            else:
                self._append_terminal_quiet(handle, RunStatus.failed, error_text)
        finally:
            if handle.execution.publication_service is None:
                self._close_client(handle.execution.client)
            else:
                self._close_cancelled_publication(handle)
            with self._lock:
                self._handles.pop(handle.request_id, None)
            self._approvals.resolve_for_request(handle.request_id, "worker_error")

    def _append(
        self, handle: _ActiveRun, events: List[Tuple[EventType, Dict[str, Any]]]
    ) -> List[Any]:
        try:
            with self._lock:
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
            publications = getattr(self._artifacts, 'publication_requests', None)
            publication = publications.get(request_id) if publications is not None else None
            if publication is not None:
                # A removed/failed worker is not proof that canonical cancel
                # committed. A fenced authority must still refuse acceptance.
                publication.context.cancel()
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
        try:
            if handle.execution.execution_context is not None:
                self._cancel_task(handle)
        finally:
            if handle.execution.publication_service is not None:
                self._close_cancelled_publication(handle)
            else:
                self._close_client(handle.execution.client)
                if handle.execution.request_cancel is not None:
                    try:
                        handle.execution.request_cancel()
                    except Exception:
                        pass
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
        if handle.execution.force_cancel is None:
            raise WorkbenchError(WorkbenchErrorCode.forbidden,
                                 "当前客户端不支持安全的 LabVIEW 进程强停；请使用普通取消")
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
        if handle.execution.force_cancel is None:
            raise WorkbenchError(WorkbenchErrorCode.forbidden,
                                 "当前客户端不支持安全的 LabVIEW 进程强停")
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
        failure, traceback = None, None
        try:
            self._cancel_task(handle)
        except BaseException as error:
            failure, traceback = error, error.__traceback__
        finally:
            self._approvals.resolve_for_request(request_id, "canceled")
            if handle.future is not None and not handle.future.running():
                self._scheduler.cancel(handle.future)
        try:
            accepted = handle.execution.force_cancel()
        except Exception as exc:
            if failure is not None:
                handle.execution.publication_failures.append(exc)
                raise failure.with_traceback(traceback)
            raise WorkbenchError(WorkbenchErrorCode.forbidden,
                                 "强停操作未完成；已请求普通取消，不宣称进程已终止") from exc
        if failure is not None:
            raise failure.with_traceback(traceback)
        if accepted is False:
            raise WorkbenchError(WorkbenchErrorCode.forbidden,
                                 "强停操作未接受；已请求普通取消，不宣称进程已终止")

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
        failures, failed_requests = [], set()
        for handle in handles:
            try:
                self.cancel(
                    conversation_id=handle.execution.context.conversation_id,
                    request_id=handle.request_id,
                )
                canceled.append(handle.request_id)
            except WorkbenchError:
                pass
            except BaseException as error:
                if handle.execution.publication_service is None:
                    raise
                failures.append((error, error.__traceback__))
                failed_requests.add(handle.request_id)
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
                   or handle.request_id in failed_requests
            )
        )
        summary = ShutdownSummary(canceled=tuple(sorted(canceled)), stuck=stuck)
        self._last_shutdown_summary = summary
        if failures:
            raise failures[0][0].with_traceback(failures[0][1])
        return summary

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
        self._finish_storage(handle)
        seal_failure = None
        if handle.execution.execution_context is not None:
            try:
                handle.execution.execution_context.ledger.seal()
            except BaseException as error:
                seal_failure = error
                handle.execution.publication_failures.append(error)
                handle.execution.stop_event.set()
                handle.execution.execution_context.owner_resources.request_close_for(
                    handle.execution.execution_context.scope)
                if handle.execution.publication_service is not None:
                    self._close_cancelled_publication(handle)
                else:
                    self._close_client(handle.execution.client)
        if future.cancelled():
            # A physical queued cancellation cannot stand in for a failed
            # canonical commit. Preserve pending/failure instead of minting
            # a successful canceled terminal.
            if seal_failure is None:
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
        if error is not None or seal_failure is not None:
            # No successful business terminal may be minted after a failed
            # canonical seal. Preserve failure in the future/host diagnostics.
            if seal_failure is None:
                self._append_terminal_quiet(handle, RunStatus.failed, "请求执行失败，请检查本地诊断")
            self._approvals.resolve_for_request(handle.request_id, "worker_error")

    @staticmethod
    def _finish_storage(handle: _ActiveRun) -> None:
        finalizer = getattr(handle.execution.tool_registry, "finish_storage", None)
        if callable(finalizer):
            try:
                finalizer()
            except Exception as error:
                # Keep an uncertain owner protected; do not turn failed cleanup
                # into a new business success or discard the original exception.
                handle.execution.publication_failures.append(error)
        if handle.storage_activity is not None:
            def released() -> bool:
                resources = handle.execution.execution_context.owner_resources.observation()
                return resources.active == 0 and resources.pending == 0 and resources.unsupported == 0
            handle.storage_activity.finish(released=released)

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
