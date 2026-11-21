"""主线程 native dialog 队列与 grant 签发（设计 §4.4）。

调用方只提交 kind/purpose/conversation，不提交任意本地 path；主线程
``serve_one()`` 按队列弹出请求并调用注入的 dialog runner（D2 为 fake，
生产接 Windows 原生 STA runner），后端负责 canonical path、类型
与存在性校验并签发单次 grant。关闭服务时未处理请求立即以 picker_closed
释放，不挂住调用方。
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PurePath
from typing import Callable, Dict, Optional

from .authorization import GrantService, PathValidator
from .errors import WorkbenchError, WorkbenchErrorCode
from .models import new_id

PICKER_KINDS = frozenset({"file", "folder"})
PROJECT_FOLDER_PURPOSE = "workspace-project-folder"
LABVIEW_INSTALL_PURPOSE = "labview-install-folder"


class PickerKind(str, Enum):
    file = "file"
    folder = "folder"


@dataclass(frozen=True)
class PickerRequest:
    request_id: str
    kind: str
    purpose: str
    conversation_id: str
    launch_session: str


@dataclass(frozen=True)
class PickerResult:
    request_id: str
    grant_id: str
    kind: str
    display_name: str
    conversation_id: str
    purpose: str
    canonical_path: str = ""


@dataclass
class _Outcome:
    event: threading.Event = field(default_factory=threading.Event)
    result: Optional[PickerResult] = None
    error: Optional[WorkbenchError] = None
    abandoned: bool = False


class NativePickerService:
    """队列串行的 native picker；runner 由外部注入，服务本身不碰 Tk/COM。"""

    def __init__(
        self,
        dialog_runner: Callable[[PickerRequest], Optional[str]],
        *,
        grants: GrantService,
        launch_session: str,
        validator: Optional[PathValidator] = None,
    ) -> None:
        self._runner = dialog_runner
        self._grants = grants
        self._launch_session = launch_session
        self._validator = validator or PathValidator()
        self._lock = threading.Lock()
        self._queue: "queue.Queue[PickerRequest]" = queue.Queue()
        self._outcomes: Dict[str, _Outcome] = {}
        self._closed = False

    def request(
        self,
        *,
        kind: str,
        purpose: str,
        conversation_id: str,
        launch_session: str,
        timeout_seconds: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> PickerResult:
        if kind not in PICKER_KINDS:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "picker kind 必须是 file/folder",
                details={"kind": str(kind)},
            )
        folder_selection = purpose in (PROJECT_FOLDER_PURPOSE, LABVIEW_INSTALL_PURPOSE)
        if (launch_session != self._launch_session or
                (folder_selection and (kind != "folder" or conversation_id)) or
                (not folder_selection and not conversation_id)):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "picker 请求身份不合法"
            )
        request = PickerRequest(
            request_id=new_id(),
            kind=kind,
            purpose=purpose,
            conversation_id=conversation_id,
            launch_session=launch_session,
        )
        outcome = _Outcome()
        with self._lock:
            if self._closed:
                raise WorkbenchError(
                    WorkbenchErrorCode.picker_closed, "picker 服务已关闭"
                )
            self._outcomes[request.request_id] = outcome
            self._queue.put(request)
        if cancel_event is not None:
            deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
            while not outcome.event.wait(0.1):
                if cancel_event.is_set() or (deadline is not None and time.monotonic() >= deadline):
                    with self._lock:
                        outcome.abandoned = True
                        self._outcomes.pop(request.request_id, None)
                    raise WorkbenchError(WorkbenchErrorCode.picker_canceled, "目录选择已取消或超时")
        elif not outcome.event.wait(timeout_seconds):
            with self._lock:
                outcome.abandoned = True
            outcome.event.wait()  # serve/close 必然置位，不长期挂住调用方
        if outcome.error is not None:
            raise outcome.error
        assert outcome.result is not None
        return outcome.result

    def serve_one(self, *, timeout_seconds: Optional[float] = None) -> bool:
        """在主线程处理队首请求；返回 False 表示队列空或服务已关闭。"""

        while True:
            try:
                request = self._queue.get(timeout=timeout_seconds)
            except queue.Empty:
                return False
            with self._lock:
                outcome = self._outcomes.pop(request.request_id, None)
                closed = self._closed
            if outcome is None:
                continue
            if outcome.abandoned or closed:
                outcome.error = WorkbenchError(
                    WorkbenchErrorCode.picker_closed, "picker 请求已失效"
                )
                outcome.event.set()
                continue
            self._serve(request, outcome)
            return True

    def _serve(self, request: PickerRequest, outcome: _Outcome) -> None:
        try:
            path = self._runner(request)
        except Exception:
            # 错误消息固定，不插入 runner 的任意异常文本（§7.1 防泄漏）。
            outcome.error = WorkbenchError(
                WorkbenchErrorCode.picker_failed, "native 选择器执行失败"
            )
            outcome.event.set()
            return
        if path is None:
            outcome.error = WorkbenchError(
                WorkbenchErrorCode.picker_canceled, "用户取消了选择"
            )
            outcome.event.set()
            return
        check = self._validator.check(str(path), kind=request.kind)
        if not check.ok:
            outcome.error = WorkbenchError(
                WorkbenchErrorCode.picker_failed,
                "选择的路径不可用（{}）".format(check.reason),
                details={"kind": request.kind, "reason": check.reason},
            )
            outcome.event.set()
            return
        if request.purpose in (PROJECT_FOLDER_PURPOSE, LABVIEW_INSTALL_PURPOSE):
            # These folder selections return metadata, never a conversation grant.
            outcome.result = PickerResult(
                request_id=request.request_id, grant_id="", kind="folder",
                display_name=PurePath(check.canonical).name or check.canonical,
                conversation_id="", purpose=request.purpose,
                canonical_path=check.canonical,
            )
            outcome.event.set()
            return
        try:
            grant = self._grants.issue(
                conversation_id=request.conversation_id,
                purpose=request.purpose,
                kind=request.kind,
                path=check.canonical,
                launch_session=request.launch_session,
            )
        except WorkbenchError as error:
            outcome.error = WorkbenchError(
                WorkbenchErrorCode.picker_failed,
                "选择结果无法授权：{}".format(error.message),
            )
            outcome.event.set()
            return
        outcome.result = PickerResult(
            request_id=request.request_id,
            grant_id=grant.grant_id,
            kind=request.kind,
            display_name=PurePath(grant.canonical_path).name
            or grant.canonical_path,
            conversation_id=request.conversation_id,
            purpose=request.purpose,
        )
        outcome.event.set()

    def close(self) -> int:
        """关闭后拒绝未处理请求并释放所有等待方（§4.4 规则 5）。"""

        with self._lock:
            self._closed = True
            outcomes = list(self._outcomes.values())
            self._outcomes.clear()
        released = 0
        for outcome in outcomes:
            outcome.error = WorkbenchError(
                WorkbenchErrorCode.picker_closed, "picker 服务已关闭"
            )
            outcome.event.set()
            released += 1
        return released
