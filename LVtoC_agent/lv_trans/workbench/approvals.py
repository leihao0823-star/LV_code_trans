"""UI 无关的审批等待与决策（设计 §4.3）。

对外只暴露 approval_id、run 身份、kind、工具名与白名单摘要；raw args
只留在调用方栈内，不进入本服务（内存 waiter 也不持有）。timeout、普通
取消、shutdown、worker 异常都会使 pending 审批失效并释放 waiter，任何
路径都不允许审批线程悬挂阻塞关闭。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import looks_like_credential_field, new_id, utc_now_iso

MAX_APPROVAL_SUMMARY_BYTES = 8 * 1024

_APPROVAL_STATES = frozenset(
    {"pending", "approved", "denied", "canceled", "expired"}
)
_RELEASE_REASONS = frozenset({"decision", "timeout", "canceled", "shutdown", "worker_error"})


class ApprovalKind(str, Enum):
    """操作审批与路径审批是两类授权（§4.3：批一个不等于批任意 VI/目录）。"""

    action = "action"
    path = "path"


class ApprovalDecision(str, Enum):
    approved = "approved"
    denied = "denied"


@dataclass(frozen=True)
class ApprovalSnapshot:
    approval_id: str
    conversation_id: str
    request_id: str
    kind: str
    tool_name: str
    summary: Dict[str, Any]
    created_at: str
    state: str


@dataclass(frozen=True)
class ApprovalOutcome:
    """wait() 的结果；decision 为空表示非决策原因释放（timeout/取消/关闭）。"""

    decision: Optional[ApprovalDecision]
    reason: str


@dataclass
class _Approval:
    approval_id: str
    conversation_id: str
    request_id: str
    kind: ApprovalKind
    tool_name: str
    summary: Dict[str, Any]
    created_at: str
    state: str = "pending"
    decision: Optional[ApprovalDecision] = None
    release_reason: str = ""
    event: threading.Event = field(default_factory=threading.Event)

    def snapshot(self) -> ApprovalSnapshot:
        return ApprovalSnapshot(
            approval_id=self.approval_id,
            conversation_id=self.conversation_id,
            request_id=self.request_id,
            kind=self.kind.value,
            tool_name=self.tool_name,
            summary=dict(self.summary),
            created_at=self.created_at,
            state=self.state,
        )


def _validate_summary(summary: Any) -> Dict[str, Any]:
    """摘要按字段白名单语义校验：凭据字段名直接拒绝，值只收 JSON 标量。"""

    if not isinstance(summary, dict):
        raise WorkbenchError(
            WorkbenchErrorCode.invalid_argument, "审批摘要必须是 JSON 对象"
        )
    clean: Dict[str, Any] = {}
    for key, value in summary.items():
        if not isinstance(key, str) or not key:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "审批摘要字段名必须是非空字符串"
            )
        if looks_like_credential_field(key):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "审批摘要含疑似凭据字段 {}".format(key),
                details={"field": key},
            )
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "审批摘要字段 {} 只接受标量值".format(key),
                details={"field": key},
            )
        clean[key] = value
    try:
        encoded = json.dumps(
            clean, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise WorkbenchError(
            WorkbenchErrorCode.invalid_argument, "审批摘要不可序列化为 JSON"
        ) from error
    if len(encoded) > MAX_APPROVAL_SUMMARY_BYTES:
        raise WorkbenchError(
            WorkbenchErrorCode.invalid_argument,
            "审批摘要超过 {} 字节上限".format(MAX_APPROVAL_SUMMARY_BYTES),
            details={"size": len(encoded)},
        )
    return clean


class ApprovalService:
    """内存审批登记与 waiter；不落库、不持有 raw args。"""

    def __init__(self, *, launch_session: str) -> None:
        self._launch_session = launch_session
        self._lock = threading.Lock()
        self._items: Dict[str, _Approval] = {}
        self._by_request: Dict[str, List[str]] = {}

    # -- 登记 --------------------------------------------------------------

    def create(
        self,
        *,
        conversation_id: str,
        request_id: str,
        kind: ApprovalKind,
        tool_name: str,
        summary: Dict[str, Any],
    ) -> ApprovalSnapshot:
        if not conversation_id or not request_id:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "审批必须绑定会话与请求"
            )
        if not isinstance(tool_name, str) or not tool_name:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "审批必须携带工具名"
            )
        clean = _validate_summary(summary)
        item = _Approval(
            approval_id=new_id(),
            conversation_id=conversation_id,
            request_id=request_id,
            kind=ApprovalKind(kind),
            tool_name=tool_name,
            summary=clean,
            created_at=utc_now_iso(),
        )
        with self._lock:
            self._items[item.approval_id] = item
            self._by_request.setdefault(request_id, []).append(item.approval_id)
        return item.snapshot()

    def get(self, approval_id: str) -> Optional[ApprovalSnapshot]:
        with self._lock:
            item = self._items.get(approval_id)
            return item.snapshot() if item is not None else None

    def list_pending(self, request_id: Optional[str] = None) -> List[ApprovalSnapshot]:
        with self._lock:
            items = [
                self._items[approval_id]
                for approval_id in (
                    self._by_request.get(request_id, [])
                    if request_id is not None
                    else list(self._items)
                )
                if approval_id in self._items
            ]
            return [item.snapshot() for item in items if item.state == "pending"]

    # -- 等待与决策 ---------------------------------------------------------

    def wait(self, approval_id: str, *, timeout_seconds: Optional[float] = None) -> ApprovalOutcome:
        """阻塞 worker 直到决策/超时/取消/关闭；超时按 §4.3 记为 expired。"""

        with self._lock:
            item = self._items.get(approval_id)
        if item is None:
            raise WorkbenchError(
                WorkbenchErrorCode.approval_not_found,
                "审批不存在",
                details={"approval_id": approval_id},
            )
        if not item.event.is_set():
            item.event.wait(timeout_seconds)
        with self._lock:
            if item.event.is_set():
                decision = item.decision if item.release_reason == "decision" else None
                return ApprovalOutcome(decision=decision, reason=item.release_reason)
            # 首次等待超时：置 expired 并释放后续等待者。
            item.state = "expired"
            item.release_reason = "timeout"
            item.event.set()
            return ApprovalOutcome(decision=None, reason="timeout")

    def decide(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        launch_session: str,
        conversation_id: str,
        request_id: str,
    ) -> ApprovalSnapshot:
        """幂等决策：重复同决策成功，不同决策 409 语义，失效后不可再决策。"""

        with self._lock:
            item = self._items.get(approval_id)
            if (
                item is None
                or launch_session != self._launch_session
                or item.conversation_id != conversation_id
                or item.request_id != request_id
            ):
                # 身份不匹配按不存在处理，不向探测方泄漏审批存在性（§7.1 404 语义）。
                raise WorkbenchError(
                    WorkbenchErrorCode.approval_not_found,
                    "审批不存在或不属于当前会话请求",
                    details={"approval_id": approval_id},
                )
            if item.state == "pending":
                item.state = decision.value
                item.decision = decision
                item.release_reason = "decision"
                item.event.set()
                return item.snapshot()
            if item.state == decision.value:
                return item.snapshot()
            if item.state in {"approved", "denied"}:
                raise WorkbenchError(
                    WorkbenchErrorCode.approval_conflict,
                    "审批已被不同决策解决",
                    details={"approval_id": approval_id, "state": item.state},
                )
            raise WorkbenchError(
                WorkbenchErrorCode.approval_unavailable,
                "审批已失效（{}），不能再决策".format(item.state),
                details={"approval_id": approval_id, "state": item.state},
            )

    # -- 失效与释放 ---------------------------------------------------------

    def resolve_for_request(self, request_id: str, reason: str = "canceled") -> int:
        """取消/worker 异常路径：该 run 的全部 pending 审批失效并释放。"""

        if reason not in _RELEASE_REASONS or reason == "decision":
            reason = "canceled"
        released = 0
        with self._lock:
            for approval_id in list(self._by_request.get(request_id, [])):
                item = self._items.get(approval_id)
                if item is not None and item.state == "pending":
                    item.state = "canceled"
                    item.release_reason = reason
                    item.event.set()
                    released += 1
        return released

    def release_all(self, reason: str = "shutdown") -> int:
        if reason not in _RELEASE_REASONS or reason == "decision":
            reason = "shutdown"
        released = 0
        with self._lock:
            for item in list(self._items.values()):
                if item.state == "pending":
                    item.state = "canceled"
                    item.release_reason = reason
                    item.event.set()
                    released += 1
        return released
