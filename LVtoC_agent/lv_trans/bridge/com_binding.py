"""Attach-by-default LabVIEW binding and a pinned, single-apartment session.

Process observations reject ambiguity; they are NOT a COM-to-PID mapping.
Explicit activation stays on the owner STA; no process control or window messages.
"""
from __future__ import annotations

import ctypes
import math
import os
import queue
import struct
import threading
import time
import traceback
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..common.exceptions import ComDisconnectedError, ComTimeoutError, ExtractError, ExtractErrorCode
from . import labview_bitness
from ..contracts.budgets import OwnerResourceObservation
from ..application.context import ResourceLedger


BINDING_MODE = "attach_existing_only"
ACTIVATION_MODE = "explicit_activation"
PINNED_ACTIVATION_MODE = "installation_pinned_activation"


def positive_timeout(value: Any, default: float = 60.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _win32com_client():
    import win32com.client
    return win32com.client


def _hresult(exc: BaseException) -> int | None:
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        value = getattr(exc, "hresult", None)
        if not isinstance(value, int) and exc.args:
            value = exc.args[0]
        if isinstance(value, int) and not isinstance(value, bool):
            value &= 0xFFFFFFFF
            return value if value < 0x80000000 else value - 0x100000000
        exc = exc.__cause__ or exc.__context__
    return None


def binding_error(code: ExtractErrorCode, message: str, stage: str,
                  exc: BaseException | None = None, **details: Any) -> ExtractError:
    hr = _hresult(exc) if exc is not None else None
    return ExtractError(code, message, details={
        "binding_mode": BINDING_MODE, "stage": stage,
        "classification": details.pop("classification", code.value.lower()),
        "hresult": hr, "hresult_hex": None if hr is None else "0x{:08X}".format(hr & 0xFFFFFFFF),
        "exception_type": None if exc is None else type(exc).__name__,
        "property_error": None if exc is None else str(exc)[:2000], **details,
    })


@dataclass(frozen=True)
class ProcessObservation:
    pid: int
    created: int
    executable: str


@dataclass
class BoundApplication:
    # This container must remain in the owning STA, never in a caller result.
    application: Any
    observation: ProcessObservation | None
    metadata: dict[str, Any]


def labview_process_inventory() -> tuple[ProcessObservation, ...]:
    """Read only LabVIEW.exe identities using Toolhelp and limited query access."""
    if os.name != "nt":
        raise OSError("LabVIEW instance observation requires Windows")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        fn = getattr(kernel, name)
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        fn.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                               wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    rows = []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.casefold() == "labview.exe":
                process = kernel.OpenProcess(0x1000, False, entry.th32ProcessID)
                if not process:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    buffer = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(buffer))
                    if not kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
                    if not kernel.GetProcessTimes(process, ctypes.byref(created), ctypes.byref(exited),
                                                  ctypes.byref(system), ctypes.byref(user)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    stamp = (created.dwHighDateTime << 32) | created.dwLowDateTime
                    rows.append(ProcessObservation(int(entry.th32ProcessID), stamp,
                                                   str(Path(buffer.value).resolve(strict=True))))
                finally:
                    kernel.CloseHandle(process)
            ok = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES, not a partial inventory
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(snapshot)
    return tuple(sorted(rows, key=lambda row: row.pid))


def executable_bitness(path: str | Path) -> int:
    with Path(path).open("rb") as stream:
        dos = stream.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise ValueError("LabVIEW.exe has no DOS/PE header")
        offset = struct.unpack_from("<I", dos, 60)[0]
        if offset < 64 or offset > 16 * 1024 * 1024:
            raise ValueError("Invalid PE header offset")
        stream.seek(offset)
        header = stream.read(6)
    if len(header) != 6 or header[:4] != b"PE\0\0":
        raise ValueError("Invalid PE signature")
    machine = struct.unpack_from("<H", header, 4)[0]
    if machine not in (0x14C, 0x8664, 0xAA64):
        raise ValueError("Unsupported PE machine: 0x{:04X}".format(machine))
    return 32 if machine == 0x14C else 64


def _observations(stage: str) -> tuple[ProcessObservation, ...]:
    try:
        return labview_process_inventory()
    except Exception as exc:
        raise binding_error(ExtractErrorCode.COM_INSTANCE_UNVERIFIED,
                            "无法完整读取 LabVIEW 实例身份；不附着或换绑", stage, exc) from exc


def _unique_observation(stage: str) -> ProcessObservation:
    rows = _observations(stage)
    if len(rows) != 1:
        code = (ExtractErrorCode.COM_INSTANCE_AMBIGUOUS if len(rows) > 1
                else ExtractErrorCode.COM_INSTANCE_UNVERIFIED)
        raise binding_error(code, "需要唯一可观察的 LabVIEW 实例；不自动启动或选择实例", stage,
                            candidate_count=len(rows))
    return rows[0]


def verify_observation(observation: ProcessObservation, checkpoint=lambda: None) -> None:
    checkpoint()
    current = _unique_observation("instance_recheck")
    checkpoint()
    if current != observation:
        raise binding_error(ExtractErrorCode.COM_INSTANCE_UNVERIFIED,
                            "LabVIEW 实例观察身份已变化；原会话失效，不重新附着", "instance_recheck")


def attach_existing_application(*, checkpoint=lambda: None,
                                expected_executable: Path | None = None) -> BoundApplication:
    """Bind once to ROT; dynamic wrapping receives only an existing interface."""
    return _bind_application(checkpoint=checkpoint, expected_executable=expected_executable)


def activate_application(*, expected_executable: Path, checkpoint=lambda: None) -> BoundApplication:
    """Explicitly authorized activation; retain its reference on the caller STA.

    This is a separate policy, never a fallback after attachment fails. The
    caller must obtain execution authorization before selecting this entry.
    """
    return _bind_application(checkpoint=checkpoint, expected_executable=expected_executable,
                             activate=True)


def _pinned_metadata(application, expected_executable: Path, checkpoint) -> dict:
    version = application.Version
    checkpoint()
    directory = application.ApplicationDirectory
    checkpoint()
    if not isinstance(version, str) or not version.strip() or not isinstance(directory, str):
        raise ValueError("Application Version/Directory must be nonempty strings")
    if not Path(directory).is_absolute():
        raise ValueError("ApplicationDirectory must be absolute")
    executable = (Path(directory) / "LabVIEW.exe").resolve(strict=True)
    if executable != expected_executable:
        raise ValueError("COM ApplicationDirectory does not match the configured installation")
    bits = executable_bitness(executable)
    checkpoint()
    if bits != labview_bitness.current_python_bitness() or bits != labview_bitness.requested_labview_bitness():
        raise ValueError("COM installation bitness does not match Python/configuration")
    return {"labview_version": version.strip(), "application_directory": str(executable.parent),
            "executable": str(executable), "actual_bitness": bits}


def activate_pinned_application(*, expected_executable: Path, checkpoint=lambda: None) -> BoundApplication:
    """Keep one verified installation's COM interface, without choosing a PID.

    This is an explicit binding policy, not recovery after strict binding fails.
    It grants no process termination or global-window capabilities. Every VI
    reference must separately prove its actual path before extraction.
    """
    application = raw = None
    stage = "binding_policy"
    try:
        checkpoint()
        if os.environ.get("LV_TRANS_ISOLATED_COM", "0").strip().lower() not in {"0", "false", "no", "off"}:
            raise ValueError("Pinned activation does not support isolated/OpenProject binding")
        problem = labview_bitness.labview_com_bitness_problem()
        if problem:
            raise ValueError(problem)
        expected = Path(expected_executable).resolve(strict=True)
        if executable_bitness(expected) != labview_bitness.current_python_bitness():
            raise ValueError("Configured LabVIEW installation bitness does not match Python")
        checkpoint()
        stage = "activate"
        raw = _win32com_client().Dispatch("LabVIEW.Application")
        checkpoint()
        if raw is None or isinstance(raw, (str, bytes)):
            raise TypeError("Activation must return an existing interface")
        application = _win32com_client().dynamic.Dispatch(raw)
        stage = "metadata_verification"
        metadata = _pinned_metadata(application, expected, checkpoint)
        stage = "application_lifetime"
        application.AutomaticClose = False
        checkpoint()
        if application.AutomaticClose is not False:
            raise ValueError("LabVIEW AutomaticClose could not be disabled")
        return BoundApplication(application, None, {**metadata, "binding_mode": PINNED_ACTIVATION_MODE,
            "automatic_close_disabled": True, "process_identity_verified": False,
            "observed_pid": None, "observed_created": None})
    except Exception as exc:
        if getattr(exc, "session_valid", True) is False:
            raise
        raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                            "LabVIEW COM 对象与指定安装核验失败；不重试或换绑", stage, exc,
                            binding_mode=PINNED_ACTIVATION_MODE) from exc
    finally:
        application = raw = None


def verify_pinned_application(bound: BoundApplication, checkpoint=lambda: None) -> None:
    try:
        metadata = _pinned_metadata(bound.application, Path(bound.metadata["executable"]), checkpoint)
        if any(metadata[key] != bound.metadata[key] for key in metadata):
            raise ValueError("Pinned COM application metadata changed")
    except Exception as exc:
        if getattr(exc, "session_valid", True) is False:
            raise
        raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                            "已绑定的 LabVIEW COM 对象身份已变化；不重新附着", "pinned_recheck", exc,
                            binding_mode=PINNED_ACTIVATION_MODE) from exc


def _bind_application(*, checkpoint, expected_executable, activate=False) -> BoundApplication:
    mode = ACTIVATION_MODE if activate else BINDING_MODE
    stage = "binding_policy"
    application = raw = interface = None
    metadata = {"labview_version": None, "application_directory": None}
    try:
        checkpoint()
        if os.environ.get("LV_TRANS_ISOLATED_COM", "0").strip().lower() not in {"0", "false", "no", "off"}:
            raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                                "严格附着模式不支持 LV_TRANS_ISOLATED_COM/OpenProject", stage)
        problem = labview_bitness.labview_com_bitness_problem()
        if problem:
            raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH, problem, "bitness_precheck")
        if activate:
            if expected_executable is None:
                raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                                    "显式启动必须指定 LabVIEW 可执行文件", stage)
            expected_executable = Path(expected_executable).resolve(strict=True)
            if executable_bitness(expected_executable) != labview_bitness.current_python_bitness():
                raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                                    "指定 LabVIEW 可执行文件与 Python 位数不一致", "bitness_precheck")
        stage = "instance_before"
        if activate:
            rows = _observations(stage)
            if len(rows) > 1:
                raise binding_error(ExtractErrorCode.COM_INSTANCE_AMBIGUOUS,
                                    "存在多个 LabVIEW 实例；不启动或选择实例", stage,
                                    candidate_count=len(rows))
            before = rows[0] if rows else None
            if before is not None and Path(before.executable).resolve(strict=True) != expected_executable:
                raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                                    "已有 LabVIEW 实例与指定安装不一致；不启动", stage)
        else:
            before = _unique_observation(stage)
        checkpoint()
        if activate:
            stage = "activate"
            raw = _win32com_client().Dispatch("LabVIEW.Application")
            checkpoint()
            interface = raw
        else:
            stage = "resolve_class"
            import pythoncom
            import pywintypes
            clsid = pywintypes.IID("LabVIEW.Application")
            checkpoint()
            stage = "active_object"
            raw = pythoncom.GetActiveObject(clsid)
            checkpoint()
            stage = "query_interface"
            interface = raw.QueryInterface(pythoncom.IID_IDispatch)
            checkpoint()
        stage = "dynamic_wrap"
        if interface is None or isinstance(interface, (str, bytes)):
            raise TypeError("QueryInterface must return an existing IDispatch, not a ProgID")
        application = _win32com_client().dynamic.Dispatch(interface)
        checkpoint()
        if activate:
            stage = "instance_after_activation"
            after = _unique_observation(stage)
            checkpoint()
            if before is not None and after != before:
                raise binding_error(ExtractErrorCode.COM_INSTANCE_UNVERIFIED,
                                    "启动期间已有 LabVIEW 实例身份发生变化；不换绑", stage)
            before = after
        stage = "metadata"
        version = application.Version
        checkpoint()
        if isinstance(version, str):
            metadata["labview_version"] = version.strip()
        directory = application.ApplicationDirectory
        checkpoint()
        if isinstance(directory, str):
            metadata["application_directory"] = directory.strip()
        if not isinstance(version, str) or not isinstance(directory, str):
            raise ValueError("Application Version/Directory must be strings")
        version, directory = version.strip(), directory.strip()
        if not version or not directory or not Path(directory).is_absolute():
            raise ValueError("Application Version/Directory must be nonempty runtime metadata")
        stage = "metadata_verification"
        executable = (Path(directory) / "LabVIEW.exe").resolve(strict=True)
        observed = Path(before.executable).resolve(strict=True)
        if executable != observed or (expected_executable is not None
                                     and executable != Path(expected_executable).resolve(strict=True)):
            raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                                "COM ApplicationDirectory 与唯一进程/指定安装不一致", stage)
        bits = executable_bitness(executable)
        checkpoint()
        if bits != labview_bitness.current_python_bitness() or bits != labview_bitness.requested_labview_bitness():
            raise binding_error(ExtractErrorCode.COM_BINDING_MISMATCH,
                                "实际 LabVIEW.exe PE 位数与 Python/配置不一致", stage, actual_bitness=bits)
        verify_observation(before, checkpoint)
        if activate:
            # Releasing our automation reference must not quit the user's
            # LabVIEW or trigger save/discard prompts for its open VIs.
            stage = "application_lifetime"
            application.AutomaticClose = False
            checkpoint()
            if application.AutomaticClose is not False:
                raise ValueError("LabVIEW AutomaticClose could not be disabled")
            metadata["automatic_close_disabled"] = True
        return BoundApplication(application, before, {
            **metadata, "binding_mode": mode, "labview_version": version,
            "application_directory": directory, "executable": str(executable),
            "actual_bitness": bits, "observed_pid": before.pid,
            "observed_created": before.created, "process_identity_verified": False,
        })
    except ExtractError as exc:
        exc.details.update(metadata, binding_mode=mode)
        raise
    except Exception as exc:
        # A checkpoint's cancellation must not become a generic binding failure.
        if getattr(exc, "session_valid", True) is False:
            raise
        unavailable = stage == "active_object" and _hresult(exc) == -2147221021
        code = (ExtractErrorCode.COM_ATTACH_UNAVAILABLE if unavailable else
                ExtractErrorCode.COM_BINDING_MISMATCH if stage == "metadata_verification" else
                ExtractErrorCode.COM_BINDING_FAILED)
        raise binding_error(code,
                            ("LabVIEW 显式启动绑定失败；不重试、不换绑" if activate else
                             "LabVIEW 只附着失败；不启动、不重试、不回退到 COM 激活"), stage, exc,
                            classification="active_object_unavailable" if unavailable else "binding_failed",
                            binding_mode=mode, **metadata) from exc
    finally:
        # On failure, even intermediate interface references are released here.
        application = interface = raw = None


def _plain(value: Any) -> Any:
    """Copy only public value data; reject COM references (including nested ones)."""
    if value is None or type(value) in (bool, int, float, str, bytes):
        return value
    if type(value) in (list, tuple):
        values = [_plain(item) for item in value]
        return tuple(values) if type(value) is tuple else values
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise TypeError("COM result mapping keys must be strings")
        return {key: _plain(item) for key, item in value.items()}
    raise TypeError("Only plain values may leave the COM apartment: " + type(value).__name__)


def _release_error_frames(error: BaseException) -> None:
    """Release failed callback COM locals on the STA, not during caller GC."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        previous = error.__cause__ or error.__context__
        if error.__traceback__ is not None:
            traceback.clear_frames(error.__traceback__)
        error.__traceback__ = error.__cause__ = error.__context__ = None
        error = previous


class SessionCanceledError(RuntimeError):
    def __init__(self, message="LabVIEW operation canceled", *, session_valid=False):
        super().__init__(message)
        self.session_valid = session_valid


class Attempt:
    def __init__(self, session, operation, timeout, cancel_event, label, binding_timeout):
        self.session, self.operation = session, operation
        self.cancel_event, self.label = cancel_event, label
        self.done = threading.Event()
        self.deadline = time.monotonic() + positive_timeout(timeout)
        self.binding_timeout = positive_timeout(binding_timeout, 10.0)
        self.stage, self.stage_deadline = "queued", None
        self.abandoned = False
        self.result = self.error = None
        self.attempt_id = session._next_id

    def _failure(self):
        if self.abandoned or self.session._state in ("invalid", "closed"):
            return self.session._cancel_error("COM attempt 已失效；忽略迟到调用", session_valid=False)
        if self.cancel_event is not None and self.cancel_event.is_set():
            return self.session._cancel_error("LabVIEW operation canceled", session_valid=False)
        deadline = min(self.deadline, self.stage_deadline or self.deadline)
        if time.monotonic() >= deadline:
            return ComTimeoutError(self.label + " timed out", timeout_seconds=deadline - self.started)
        return None

    @property
    def started(self):
        return self.deadline - self.timeout

    @property
    def timeout(self):
        return self._timeout

    def checkpoint(self):
        with self.session._lock:
            error = self._failure()
            if error is not None:
                self.session._abandon(self, error)
                raise error

    def set_stage(self, name: str, timeout: float | None = None):
        self.checkpoint()
        with self.session._lock:
            self.stage = name
            self.stage_deadline = None if timeout is None else time.monotonic() + positive_timeout(timeout, 10.0)


class StaSession:
    """A single pinned STA. Caller deadlines cannot terminate its blocked COM call."""
    def __init__(self, *, bind=None, verify=None, cancel_error=SessionCanceledError,
                 generic_error=RuntimeError, binding_mode=BINDING_MODE, observe_blocker=None):
        self._bind = bind or attach_existing_application
        self._verify = verify or verify_observation
        self._cancel_error = cancel_error
        self._generic_error = generic_error
        self._binding_mode = binding_mode
        self._observe_blocker = observe_blocker
        self._lock = threading.RLock()
        self._queue = queue.Queue()
        self._thread = None
        self._state = "unbound"
        self._first_error = None
        self._next_id = 0
        self._pending = []
        self._operation_active = False
        self.owner_resources = ResourceLedger()

    def resource_observation(self):
        with self._lock:
            alive = self._thread is not None and self._thread.is_alive()
            healthy = self._state in ('unbound', 'attached')
            pending = alive and (self._operation_active or not healthy)
        return OwnerResourceObservation(alive, pending, healthy)

    @property
    def state(self):
        with self._lock:
            return self._state

    @property
    def session_valid(self):
        return self.state in ("unbound", "attached")

    def _gate_error(self):
        return ExtractError(ExtractErrorCode.LV_SESSION_UNHEALTHY,
                            "LabVIEW 会话已失效或关闭；不重新附着", details={
                                "stage": "session_gate", "binding_mode": self._binding_mode,
                                "previous_code": getattr(getattr(self._first_error, "code", None), "value", None),
                            })

    def _dialog_error(self):
        if self._observe_blocker is None:
            return None
        try:
            kind = self._observe_blocker()
        except Exception:
            # Window observation may be unavailable on another Windows desktop.
            # Keep the existing COM deadline and owner checks in that case.
            return None
        label = {
            "save_changes": "保存更改提示",
            "advisor_error_74": "解析工具 Error 74",
            "advisor_resetting": "正在重置 VI",
            "untitled_modal": "阻塞对话框",
        }.get(kind)
        if label is None:
            return None
        return ExtractError(ExtractErrorCode.LV_BLOCKING_DIALOG,
                            "LabVIEW 出现{}，已停止本轮后续读取。请在 LabVIEW 处理窗口，"
                            "等解析工具退出运行或重置后重新发起。".format(label),
                            details={"classification": "blocking_dialog", "dialog_kind": kind,
                                     "observation_scope": "configured_installation"})

    def _safe_error(self, error):
        # Never publish an exception traceback/cause holding owning-STA locals.
        if isinstance(error, ExtractError):
            if isinstance(error, ComTimeoutError):
                copied = ComTimeoutError(str(error), vi_path=error.vi_path,
                                         timeout_seconds=error.details.get("timeout_seconds", 0))
            elif isinstance(error, ComDisconnectedError):
                copied = ComDisconnectedError(str(error), vi_path=error.vi_path)
            else:
                copied = ExtractError(error.code, str(error), error.vi_path)
            try:
                copied.details = _plain(error.details)
                copied.details["binding_mode"] = self._binding_mode
            except (TypeError, RecursionError) as exc:
                return binding_error(ExtractErrorCode.COM_BINDING_FAILED,
                                     "COM 异常详情不是纯值；会话失效，不发布引用",
                                     "diagnostic_transfer", exc, classification="non_plain_diagnostic")
            return copied
        if isinstance(error, self._cancel_error):
            return self._cancel_error(str(error), session_valid=error.session_valid)
        return self._generic_error(str(error)[:2000])

    def _abandon(self, attempt, error):
        if attempt.done.is_set():
            return
        attempt.abandoned = True
        if isinstance(error, ExtractError):
            error.details.setdefault("stage", attempt.stage)
            error.details.update(attempt_id=attempt.attempt_id, binding_mode=self._binding_mode)
        attempt.error = self._safe_error(error)
        self._state = "invalid" if self._state != "closed" else "closed"
        self._first_error = self._first_error or attempt.error
        attempt.done.set()
        for pending in self._pending:
            if pending is not attempt and not pending.done.is_set():
                pending.abandoned = True
                pending.error = self._gate_error()
                pending.done.set()

    def call(self, operation: Callable, timeout: float, cancel_event=None, *,
             label="LabVIEW COM", binding_timeout=10.0):
        blocker = self._dialog_error() if self.session_valid else None
        with self._lock:
            if not self.session_valid:
                raise self._gate_error()
            if cancel_event is not None and cancel_event.is_set():
                raise self._cancel_error(label + " canceled before start", session_valid=True)
            self._next_id += 1
            attempt = Attempt(self, operation, timeout, cancel_event, label, binding_timeout)
            attempt._timeout = positive_timeout(timeout)
            self._pending.append(attempt)
            if blocker is not None:
                attempt.stage = "dialog_preflight"
                self._abandon(attempt, blocker)
                attempt.operation = None
            else:
                self._queue.put(attempt)
            if blocker is None and self._thread is None:
                self._thread = threading.Thread(target=self._worker, name="lv-com-sta", daemon=True)
                try:
                    self._thread.start()
                except Exception as exc:
                    self._thread = None
                    self._abandon(attempt, binding_error(
                        ExtractErrorCode.COM_BINDING_FAILED, "无法启动专用 STA；不创建替代会话",
                        "sta_start", exc))
                    attempt.operation = None
        next_dialog_check = time.monotonic() + 0.2
        while not attempt.done.wait(0.02):
            blocker = None
            if self._observe_blocker is not None and time.monotonic() >= next_dialog_check:
                blocker = self._dialog_error()
                next_dialog_check = time.monotonic() + 0.2
            with self._lock:
                if not attempt.done.is_set():
                    error = blocker or attempt._failure()
                    if error is not None:
                        self._abandon(attempt, error)
        with self._lock:
            self._pending.remove(attempt)
            if attempt.error is not None:
                raise attempt.error
            return attempt.result

    def close(self, timeout: float = 1.0) -> bool:
        with self._lock:
            for attempt in self._pending:
                self._abandon(attempt, self._gate_error())
            self._state = "closed"
            self._queue.put(None)
            thread = self._thread
        if thread is not None and thread.ident != threading.get_ident():
            thread.join(positive_timeout(timeout, 1.0))
        return thread is None or not thread.is_alive()

    def _worker(self):
        bound = None
        pythoncom = None
        initialized = False
        try:
            while True:
                try:
                    attempt = self._queue.get(timeout=0.05)
                except queue.Empty:
                    if self.state in ("invalid", "closed"):
                        return
                    if initialized:
                        try:
                            pythoncom.PumpWaitingMessages()
                        except Exception as exc:
                            error = binding_error(ExtractErrorCode.COM_BINDING_FAILED,
                                                  "专用 STA 消息泵失败；不创建替代会话", "sta_pump", exc)
                            with self._lock:
                                self._first_error = self._first_error or error
                                self._state = "invalid" if self._state != "closed" else "closed"
                                for pending in self._pending:
                                    self._abandon(pending, error)
                            _release_error_frames(exc)
                            return
                    continue
                if attempt is None:
                    return
                with self._lock:
                    self._operation_active = True
                try:
                    attempt.checkpoint()
                    if not initialized:
                        attempt.set_stage("sta_initialize", attempt.binding_timeout)
                        try:
                            import pythoncom
                            pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
                            initialized = True
                        except Exception as exc:
                            raise binding_error(ExtractErrorCode.COM_BINDING_FAILED,
                                                "无法初始化专用 COM STA", "sta_initialize", exc) from exc
                    attempt.set_stage("connect_readiness", attempt.binding_timeout)
                    try:
                        if bound is None:
                            bound = self._bind(checkpoint=attempt.checkpoint)
                        else:
                            if bound.metadata.get("binding_mode") == PINNED_ACTIVATION_MODE:
                                verify_pinned_application(bound, attempt.checkpoint)
                            else:
                                self._verify(bound.observation, attempt.checkpoint)
                        if not isinstance(bound, BoundApplication) or bound.application is None:
                            raise TypeError("Binding must return a pinned BoundApplication")
                    except Exception as exc:
                        if getattr(exc, "session_valid", True) is False:
                            raise
                        raise binding_error(ExtractErrorCode.COM_BINDING_FAILED,
                                            "COM 绑定或身份复核失败；会话失效", attempt.stage, exc) from exc
                    attempt.checkpoint()
                    with self._lock:
                        attempt.checkpoint()
                        self._state = "attached"
                    attempt.set_stage("operation")
                    value = attempt.operation(bound.application, attempt)
                    attempt.checkpoint()
                    blocker = self._dialog_error()
                    if blocker is not None:
                        raise blocker
                    try:
                        value = _plain(value)
                    except (TypeError, RecursionError) as exc:
                        raise binding_error(ExtractErrorCode.COM_BINDING_FAILED,
                                            "COM 返回结果不是纯值；会话失效，不发布引用",
                                            attempt.stage, exc, classification="non_plain_result") from exc
                    with self._lock:
                        attempt.checkpoint()
                        attempt.result = value
                    value = None
                except BaseException as exc:
                    with self._lock:
                        if not attempt.done.is_set():
                            error = self._safe_error(exc)
                            if getattr(error, "session_valid", True) is False:
                                self._abandon(attempt, error)
                            else:
                                attempt.error = error
                                attempt.done.set()
                    _release_error_frames(exc)
                finally:
                    # Drop callback/exception/result locals before releasing the STA.
                    value = None
                    attempt.operation = None
                    with self._lock:
                        self._operation_active = False
                        attempt.done.set()
                    attempt = None
                if self.state in ("invalid", "closed"):
                    return
        finally:
            bound = None
            if initialized:
                pythoncom.CoUninitialize()
