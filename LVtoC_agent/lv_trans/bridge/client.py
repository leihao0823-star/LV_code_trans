"""Python client for LabVIEW vi_advisor tool VIs via ActiveX/COM."""

from __future__ import annotations

import os
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..application.ports import ResourceOwner
from ..common.exceptions import ComDisconnectedError, ComTimeoutError, ExtractError, ExtractErrorCode
from .readiness import EXEC_BAD, EXEC_IDLE, EXEC_RUNNING, read_vi_readiness
from ..common.polymorphic import instance_names, resolve_names_to_paths
from . import com_binding, labview_bitness
from .config import OUTPUT_TERMINALS, OUTPUT_TERMINALS_LEGACY, TOOL_VIS
from .modal_observer import observe_labview_blocker


_LOG = logging.getLogger(__name__)
_LABVIEW_RESTART_LOCK = threading.Lock()
_LABVIEW_RESTART_GENERATION = 0
_FALSE_ENV_VALUES = {"0", "false", "no", "off"}

# LabVIEW ActiveX ``VI.VIType``: 1=Standard VI, 2=Control, 3=Global, 4=Polymorphic.
_VITYPE_POLYMORPHIC = 4

# 无标题 LVDChild 弹窗几乎都是工具 VI 自己的运行时报错框（Error 1055 等），
# 之后 LabVIEW 想打开加密工具 VI 的框图高亮错误，又会弹 Authentication 密码框。
# 守卫关掉正文就没了，所以把复现办法写进消息，避免被误判成本机环境故障。
_BLOCKING_DIALOG_HINT = (
    "这通常是 vi_advisor 工具 VI 自身的运行时报错框（及其后续 Authentication "
    "密码框），而非本机 LabVIEW 环境故障；设 LV_TRANS_NO_DIALOG_GUARD=1 复跑可看到弹窗原文。"
)


class ViAdvisorError(RuntimeError):
    """Raised when vi_advisor tool invocation fails."""


class OperationCanceledError(ViAdvisorError):
    """Raised when the desktop stop event interrupts a LabVIEW operation."""

    def __init__(
        self,
        message: str = "LabVIEW operation canceled by user",
        *,
        session_valid: bool = True,
    ) -> None:
        super().__init__(message)
        self.session_valid = session_valid


class BlockingDialogError(ViAdvisorError):
    """A LabVIEW modal was closed; abort the owning advisor VI immediately."""

    def __init__(self, message: str, *, session_valid: bool = True) -> None:
        super().__init__(message)
        self.session_valid = session_valid


class PolymorphicViError(ExtractError, ViAdvisorError):
    """Target VI is polymorphic; vi_advisor cannot extract a block diagram from it.

    A polymorphic VI is only an instance table — it has no panel or diagram of
    its own.  ``VI2Python_Panel_Controls_to_Code.vi`` therefore hits a Property
    Node on a nonexistent panel object and raises LabVIEW Error 1055 ("Object
    reference is invalid"), whose modal dialog stalls COM until DialogGuard
    dismisses it.  Detecting the VI type up front keeps that whole path unused.
    """

    def __init__(
        self,
        vi_path: str,
        instances: list[str],
        *,
        ordered: bool = False,
        stage: str = "advisory_type_probe",
    ) -> None:
        self.vi_path = vi_path
        self.instances = list(instances)
        self.ordered = bool(ordered) and bool(instances)
        if self.ordered:
            listing = "\n".join(
                f"  selection={index} -> {item}"
                for index, item in enumerate(self.instances)
            )
        else:
            listing = "\n".join(f"  - {item}" for item in self.instances)
        super().__init__(
            ExtractErrorCode.LV_POLYMORPHIC,
            "{} 是多态 VI（VIType={}），本身没有程序框图，"
            "get_labview_vi_content 无法解析它。请改为解析它的实例 VI：\n{}{}".format(
                vi_path,
                _VITYPE_POLYMORPHIC,
                listing or "  （未能读取实例列表）",
                "" if self.ordered else "\n  （顺序未知，勿用于对应 selection 索引）",
            ),
            vi_path,
            details={
                "stage": stage,
                "classification": "polymorphic",
                "vi_type": _VITYPE_POLYMORPHIC,
                "instances": self.instances,
                "ordered": self.ordered,
            },
        )


def _cancel_requested(cancel_event: Any | None) -> bool:
    return bool(
        cancel_event is not None
        and getattr(cancel_event, "is_set", lambda: False)()
    )


def _com_timeout_seconds(default: float = 120.0) -> float:
    """Read the legacy timeout; STA operations normalize nonpositive/invalid values."""
    raw = os.environ.get("LV_TRANS_COM_TIMEOUT", str(default)).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _subvi_timeout_seconds() -> float:
    """Shorter default for connector-pane fetches (batch-friendly)."""
    raw = os.environ.get("LV_TRANS_SUBVI_TIMEOUT", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    # Prefer explicit COM timeout when set, else 25s for signature-only calls
    if os.environ.get("LV_TRANS_COM_TIMEOUT", "").strip():
        return _com_timeout_seconds()
    return 25.0


def _polymorphic_instance_order(vi_path: str, names: list[str]) -> list[str] | None:
    """Order instance names the way ``selection=N`` indexes them, or None.

    ``VI.Callees`` comes back in an arbitrary order, but the pseudo-code emits
    ``vibridge.polymorphicSubVI(..., selection=N, ...)`` where N indexes the
    polymorphic VI's own instance table, which ``graph.polymorphic`` reads from
    the file.  Two call sites pin this down — in both, the ``Callees`` index
    named a different instance whose connector pane did not match the call:

    * ``StarSim_File_GetElement.vi`` selection=0 → ``(ByName)``
    * ``StarSim_File_Data_To_String.vi`` selection=1 → ``(1DArray)``

    Returns None when the table is unreadable or misses a name, so callers can
    avoid publishing a bogus index.
    """

    table = {leaf.casefold(): index for index, leaf in enumerate(instance_names(vi_path))}
    if not table:
        return None

    ranked: list[tuple[int, str]] = []
    for name in names:
        index = table.get(str(name).split(":")[-1].casefold())
        if index is None:
            return None
        ranked.append((index, str(name)))
    return [name for _, name in sorted(ranked)]


def _resolve_callee_paths(vi_path: str, names: list[str]) -> list[str]:
    """Map library-qualified callee names onto files near ``vi_path``."""

    return resolve_names_to_paths(vi_path, names)


def _vi_type_probe_timeout_seconds(default: float = 20.0) -> float:
    """Metadata-only probe: GetVIReference plus two property reads."""
    raw = os.environ.get("LV_TRANS_VITYPE_TIMEOUT", str(default)).strip()
    try:
        value = float(raw)
        return value if 0 < value <= 60 else default
    except ValueError:
        return default


def _vi_type_probe_enabled() -> bool:
    """Pre-check target VIType before get_labview_vi_content unless disabled."""
    return os.environ.get("LV_TRANS_VITYPE_PROBE", "1").strip().lower() not in _FALSE_ENV_VALUES


def _win32com_client():
    """Import pywin32 only when COM extraction is actually used."""
    try:
        import win32com.client
    except ImportError as exc:
        raise ViAdvisorError(
            "pywin32 is required for LabVIEW COM (vi_advisor). Install: pip install pywin32"
        ) from exc
    return win32com.client


def _dispatch_labview_application() -> Any:
    """Return the callable LabVIEW dispatch interface regardless of makepy cache.

    ``win32com.client.Dispatch`` may select LabVIEW's property-only
    ``_IApplication`` interface after makepy has generated wrappers.  The
    dynamic dispatch exposes ``GetVIReference`` consistently in both cached
    and uncached environments.
    """
    bitness_problem = labview_bitness.labview_com_bitness_problem()
    if bitness_problem:
        raise ViAdvisorError(bitness_problem)
    return com_binding.attach_existing_application().application


def _isolated_com_enabled() -> bool:
    """Read the legacy flag; strict attachment rejects it rather than opening a project."""
    return os.environ.get("LV_TRANS_ISOLATED_COM", "0").strip().lower() not in _FALSE_ENV_VALUES


def _auto_restart_enabled() -> bool:
    """Environment budget gate; process restart still requires explicit policy."""
    return os.environ.get("LV_TRANS_AUTO_RESTART", "1").strip().lower() not in _FALSE_ENV_VALUES


def _com_restart_attempts(default: int = 1) -> int:
    """Maximum automatic process restarts for one advisor tool invocation."""
    raw = os.environ.get("LV_TRANS_COM_RESTARTS", str(default)).strip()
    try:
        return max(0, min(3, int(raw)))
    except ValueError:
        return default


def _restart_timeout_seconds(default: float = 60.0) -> float:
    """Maximum time to wait for a newly launched COM server."""
    raw = os.environ.get("LV_TRANS_RESTART_TIMEOUT", str(default)).strip()
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


def _restart_guard_delay_seconds(default: float = 8.0) -> float:
    """Keep DialogGuard paused while LabVIEW creates its startup windows."""
    raw = os.environ.get("LV_TRANS_RESTART_GUARD_DELAY", str(default)).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _connect_settle_timeout_seconds(default: float = 10.0) -> float:
    """Allow COM registration to settle on the caller thread after restart."""

    raw = os.environ.get(
        "LV_TRANS_CONNECT_SETTLE_TIMEOUT",
        str(default),
    ).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _labview_process_image() -> str:
    """Process image to terminate; basename-only prevents arbitrary commands."""
    raw = os.environ.get("LV_TRANS_LABVIEW_IMAGE", "LabVIEW.exe").strip()
    image = Path(raw).name
    if not image.lower().endswith(".exe") or image != raw:
        raise ViAdvisorError(
            "LV_TRANS_LABVIEW_IMAGE must be an executable basename, e.g. LabVIEW.exe"
        )
    return image


def _is_com_disconnect_error(exc: BaseException) -> bool:
    seen = set()
    messages = []
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if com_binding._hresult(current) in {
            -2147023170, -2147023174, -2147221231, -2147417848, -2147418111,
        }:
            return True
        messages.append(str(current))
        current = current.__cause__ or current.__context__
    text = "\n".join(messages).lower()
    return any(token in text for token in (
        "remote procedure call failed",
        "远程过程调用失败",
        "rpc server is unavailable",
        "rpc 服务器不可用",
        "rpc_e_disconnected",
        "object invoked has disconnected from its clients",
        "被调用的对象已与其客户端断开连接",
        "call was rejected by callee",
        "被呼叫方拒绝接收呼叫",
        "classfactory cannot supply requested class",
        "classfactory 无法供应请求的类",
        "labview.application.version",
        "-2147023170",
        "-2147023174",
        "-2147221231",
        "-2147417848",
        "-2147418111",
        "0x80010108",
        "0x80010001",
        "0x800706ba",
        "0x800706be",
    ))


def _terminate_labview_process() -> None:
    """Compatibility rejection: no verified COM-to-PID process control."""
    raise ViAdvisorError("Safe LabVIEW process termination is unavailable: COM-to-PID identity is unverified")


def _labview_executable(*, require_existing: bool = True) -> Path:
    """Resolve the configured LabVIEW installation for owned activation."""
    configured = os.environ.get("LV_TRANS_LABVIEW_EXE", "").strip()
    if configured:
        executable = Path(configured)
        if not require_existing or executable.is_file():
            return executable
        raise ViAdvisorError(f"LV_TRANS_LABVIEW_EXE does not exist: {executable}")

    try:
        target_bitness = labview_bitness.requested_labview_bitness()
    except ValueError as exc:
        raise ViAdvisorError(str(exc)) from exc

    candidates: list[Path] = []
    if target_bitness == 32:
        for tool_path in TOOL_VIS.values():
            for parent in Path(tool_path).parents:
                candidate = parent / "LabVIEW.exe"
                if candidate not in candidates:
                    candidates.append(candidate)

    root_names = (
        ("ProgramFiles(x86)",)
        if target_bitness == 32
        else ("ProgramW6432", "ProgramFiles")
    )
    for root_name in root_names:
        root = os.environ.get(root_name, "").strip()
        if root:
            candidates.append(
                Path(root) / "National Instruments" / "LabVIEW 2020" / "LabVIEW.exe"
            )
    default_root = (
        r"C:\Program Files (x86)"
        if target_bitness == 32
        else r"C:\Program Files"
    )
    candidates.append(
        Path(default_root) / "National Instruments" / "LabVIEW 2020" / "LabVIEW.exe"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    if not require_existing:
        return candidates[-1]
    raise ViAdvisorError(
        "LabVIEW.exe was not found; set LV_TRANS_LABVIEW_EXE to the installed executable"
    )


def _launch_labview_process() -> None:
    """Compatibility rejection: attachment never launches a server."""
    raise ViAdvisorError("Strict attach-only binding cannot launch LabVIEW")


def _start_labview_application(timeout_seconds: float | None = None) -> str:
    """Retired startup probe; never activate/retry through this entry."""
    raise ViAdvisorError("Strict attach-only binding cannot start LabVIEW")


def _restart_labview_process(
    reason: str,
    *,
    observed_generation: int | None = None,
) -> tuple[str, bool]:
    """Retired restart entry: authorization is not proof of process identity."""
    raise ViAdvisorError("Safe LabVIEW process restart is unavailable: COM-to-PID identity is unverified")


def call_with_timeout(
    fn,
    timeout_seconds: float,
    *,
    label: str = "LabVIEW COM",
    on_timeout=None,
    cancel_event=None,
    abort_condition=None,
    deadline_provider=None,
):
    """Bound the caller's wait; timeout does not terminate a blocked COM thread."""
    if _cancel_requested(cancel_event):
        raise OperationCanceledError(
            f"{label} canceled before start",
            session_valid=True,
        )
    if timeout_seconds <= 0:
        return fn()

    done = threading.Event()
    box: dict[str, Any] = {}
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=_worker, name="lv-com-call", daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout_seconds
    while not done.is_set():
        stage_deadline = deadline_provider() if callable(deadline_provider) else None
        remaining = min(deadline, stage_deadline if stage_deadline is not None else deadline) - time.monotonic()
        if remaining <= 0:
            if on_timeout is not None:
                try:
                    on_timeout()
                except Exception:
                    pass
            raise ComTimeoutError(
                f"{label} timed out after {timeout_seconds:.0f}s",
                timeout_seconds=timeout_seconds,
            )
        done.wait(min(0.05, remaining))
        reason = abort_condition() if callable(abort_condition) else ""
        if not done.is_set() and reason:
            raise BlockingDialogError(
                "{} blocked by an automatically closed LabVIEW window: {}. {}".format(
                    label,
                    reason,
                    _BLOCKING_DIALOG_HINT,
                ),
                session_valid=False,
            )
        if not done.is_set() and _cancel_requested(cancel_event):
            raise OperationCanceledError(
                f"{label} canceled while COM was blocked",
                session_valid=False,
            )
    thread.join(timeout=5)
    if errors:
        raise errors[0]
    return box.get("result")


def run_vi_with_timeout(vi: Any, timeout_seconds: float) -> None:
    """
    Run a LabVIEW VI synchronously with an optional wall-clock timeout.

    ``vi.Run(False)`` can block forever on broken/password/dialog VIs; we abort
    and raise ComTimeoutError so batch/pipeline can skip instead of hanging.
    """
    call_with_timeout(
        lambda: vi.Run(False),
        timeout_seconds,
        label="LabVIEW COM Run",
        on_timeout=lambda: vi.Abort(),
    )


def run_vi_async_with_polling(
    vi: Any,
    timeout_seconds: float,
    *,
    poll_interval: float = 0.05,
    cancel_event=None,
    abort_condition=None,
    checkpoint=None,
    vi_path: str = "",
) -> None:
    """Run and, if needed, abort a VI from the same COM apartment.

    LabVIEW's ActiveX type library defines ``Run(async)`` and ``ExecState``.
    Calling ``Run(False)`` blocks the COM apartment, which made the previous
    timeout callback attempt ``Abort`` through a foreign apartment.  Starting
    asynchronously keeps this thread able to poll and call ``Abort`` safely.
    ExecState values 2 and 3 are Run Top Level and Running respectively.
    """
    if _cancel_requested(cancel_event):
        raise OperationCanceledError()
    if checkpoint:
        checkpoint()
    vi.Run(True)
    # A disabled legacy timeout must not disable the mandatory readiness guard.
    deadline = time.monotonic() + (timeout_seconds if timeout_seconds > 0 else 60.0)
    while True:
        if checkpoint:
            checkpoint()
        reason = abort_condition() if callable(abort_condition) else ""
        if reason:
            try:
                vi.Abort()
            finally:
                raise BlockingDialogError(
                    "LabVIEW 阻塞窗口已自动关闭，当前工具 VI 已中止：{}。{}".format(
                        reason,
                        _BLOCKING_DIALOG_HINT,
                    )
                )
        if _cancel_requested(cancel_event):
            try:
                vi.Abort()
            finally:
                raise OperationCanceledError(session_valid=True)
        try:
            state = vi.ExecState
        except Exception as exc:
            raise ExtractError(ExtractErrorCode.LV_STATE_PROBE_FAILED, "无法确认 VI 已正常结束", vi_path,
                               details={"stage": "tool_completion", "property_error": str(exc)[:2000]}) from exc
        if checkpoint:
            checkpoint()
        if isinstance(state, int) and not isinstance(state, bool) and state == EXEC_IDLE:
            return
        if not isinstance(state, int) or isinstance(state, bool) or state not in EXEC_RUNNING:
            code = (ExtractErrorCode.LV_BROKEN if isinstance(state, int) and not isinstance(state, bool)
                    and state == EXEC_BAD else ExtractErrorCode.LV_STATE_UNKNOWN)
            raise ExtractError(code, "VI 未正常结束；不读取可能陈旧的输出", vi_path,
                               details={"stage": "tool_completion", "raw_exec_state": repr(state)[:200],
                                        "classification": "broken" if code == ExtractErrorCode.LV_BROKEN else "unknown"})
        if time.monotonic() >= deadline:
            vi.Abort()
            raise ComTimeoutError(
                f"LabVIEW COM Run timed out after {timeout_seconds:.0f}s",
                timeout_seconds=timeout_seconds,
            )
        try:
            import pythoncom

            pythoncom.PumpWaitingMessages()
        except Exception:
            pass
        time.sleep(max(0.001, poll_interval))


def _wrap_existing_vi(value: Any) -> Any:
    if value is None or isinstance(value, (str, bytes)):
        raise ViAdvisorError("GetVIReference must return an existing COM interface, not a ProgID")
    return _win32com_client().dynamic.Dispatch(value)


def _close_vi_front_panel(vi: Any, *, checkpoint=None) -> None:
    """Only close this exact tool reference, never globally matched windows."""
    try:
        if checkpoint:
            checkpoint()
        vi.FPWinOpen = False
    except Exception:
        try:
            if checkpoint:
                checkpoint()
            vi._FlagAsMethod("CloseFrontPanel")
            if checkpoint:
                checkpoint()
            vi.CloseFrontPanel()
        except Exception:
            pass


class ViAdvisorClient(ResourceOwner):
    """Invoke vi_advisor LabVIEW tool VIs through LabVIEW.Application COM."""

    # Legacy diagnostic slot only: strict binding never starts a global guard.
    _dialog_guard = None

    def __init__(self, tools_root: Path | None = None, *, allow_process_restart: bool = False,
                 readiness_timeout_seconds: float = 10.0,
                 expected_executable: Path | None = None, allow_com_activation: bool = False,
                 pinned_application: bool = False):
        if type(allow_com_activation) is not bool:
            raise TypeError("allow_com_activation must be an explicit bool")
        if allow_com_activation and expected_executable is None:
            raise ValueError("Explicit COM activation requires expected_executable")
        if type(pinned_application) is not bool or (pinned_application and not allow_com_activation):
            raise ValueError("Pinned application requires explicit COM activation")
        self._pinned_application = pinned_application
        # Kept for caller compatibility, not authority to activate/kill a server.
        self.allow_process_restart = bool(allow_process_restart)
        self._expected_executable = expected_executable
        self._sta_session = com_binding.StaSession(
            bind=lambda **kwargs: (com_binding.activate_pinned_application if pinned_application else
                                  com_binding.activate_application if allow_com_activation
                                  else com_binding.attach_existing_application)(
                expected_executable=self._expected_executable, **kwargs),
            cancel_error=OperationCanceledError, generic_error=ViAdvisorError,
            observe_blocker=(lambda: observe_labview_blocker(self._expected_executable))
            if self._expected_executable is not None else None,
            binding_mode=(com_binding.PINNED_ACTIVATION_MODE if pinned_application else
                          com_binding.ACTIVATION_MODE if allow_com_activation else com_binding.BINDING_MODE),
        )
        self.readiness_timeout_seconds = readiness_timeout_seconds
        self._lv: Any | None = None
        self._com_owner_thread: int | None = None
        self._session_valid = True
        self._restart_count = 0
        self._last_restart_reason = ""
        self._cancel_event: Any = threading.Event()
        if tools_root is not None:
            advisor_root = tools_root / "vi_advisor"
            self._tool_vis = {
                name: advisor_root / name / f"{name}.vi"
                for name in TOOL_VIS
            }
        else:
            self._tool_vis = dict(TOOL_VIS)

    def _connect_once(self) -> str:
        """Compatibility alias; no caller-apartment COM reference is cached."""
        return self.connect()

    def _connection_probe_once(self) -> str:
        def probe(lv, attempt):
            attempt.set_stage("connect_readiness", self._readiness_timeout())
            version = str(lv.Version)
            attempt.checkpoint()
            return version
        return self._call_session(probe, self._readiness_timeout(), label="LabVIEW COM connection readiness")

    def _call_session(self, operation, timeout, *, label="LabVIEW COM", vi_path=""):
        if not self.session_valid:
            raise ExtractError(ExtractErrorCode.LV_SESSION_UNHEALTHY,
                               "LabVIEW 会话失效；不重新附着", str(vi_path), details={"stage": "session_gate"})

        def guarded(lv, attempt):
            try:
                return operation(lv, attempt)
            except Exception as exc:
                # Classify RPC errors while their cause still belongs to this STA.
                if isinstance(exc, ExtractError) and not exc.session_valid:
                    raise
                if _is_com_disconnect_error(exc):
                    error = ComDisconnectedError("LabVIEW COM disconnected: {}".format(exc), vi_path=str(vi_path))
                    error.details.update(stage=attempt.stage, classification="disconnected")
                    if isinstance(exc, ExtractError):
                        error.details["probe_diagnostic"] = exc.to_dict()
                    raise error from exc
                raise

        try:
            return self._sta_session.call(guarded, timeout, self._cancel_event, label=label,
                                          binding_timeout=self._readiness_timeout())
        except (ExtractError, OperationCanceledError) as exc:
            if not exc.session_valid:
                self._session_valid = False
            if isinstance(exc, ExtractError) and not exc.vi_path:
                exc.vi_path = str(vi_path)
            if isinstance(exc, ExtractError) and exc.code == ExtractErrorCode.LV_POLYMORPHIC:
                error = PolymorphicViError(exc.vi_path, exc.details.get("instances", []),
                                           ordered=bool(exc.details.get("ordered")),
                                           stage=exc.details.get("stage", "target_readiness"))
                error.details = exc.details
                raise error from exc
            raise

    def _readiness_timeout(self) -> float:
        try:
            value = float(self.readiness_timeout_seconds)
            return value if 0 < value <= 60 else 10.0
        except (TypeError, ValueError):
            return 10.0

    def connect(self) -> str:
        """Bind once using the explicit policy; probe the pinned Application."""
        return self._connection_probe_once()

    def close(self) -> None:
        """Release refs on the STA, waiting at most one second for blocked COM."""
        self._session_valid = False
        if not self._sta_session.close(1.0):
            _LOG.warning("LabVIEW COM owner remains blocked after close; no process termination or replacement")

    @property
    def session_valid(self) -> bool:
        """Whether the latest COM call left the automation session reusable."""
        return self._session_valid and self._sta_session.session_valid

    @property
    def binding_state(self) -> str:
        return self._sta_session.state

    def resource_observation(self):
        return self._sta_session.resource_observation()

    def resource_ledger(self):
        return self._sta_session.owner_resources

    def resource_identity(self):
        return self._sta_session

    @property
    def restart_count(self) -> int:
        """Number of LabVIEW process restarts initiated by this client."""
        return self._restart_count

    @property
    def last_restart_reason(self) -> str:
        """Most recent COM failure that caused an automatic/manual restart."""
        return self._last_restart_reason

    @property
    def cancel_requested(self) -> bool:
        return _cancel_requested(self._cancel_event)

    def set_cancel_event(self, cancel_event: Any | None) -> None:
        self._cancel_event = cancel_event or threading.Event()

    def request_cancel(self) -> None:
        try:
            self._cancel_event.set()
        except Exception:
            pass

    def capture_resource_cancel(self):
        event = self._cancel_event
        return event.set

    def force_cancel(self) -> None:
        """Authorization cannot replace a verified COM-to-PID mapping."""
        raise ViAdvisorError("Safe LabVIEW force stop is unavailable: COM-to-PID identity is unverified")

    def restart_labview(
        self,
        reason: str = "manual restart",
        *,
        observed_generation: int | None = None,
    ) -> str:
        if not self.allow_process_restart:
            raise ViAdvisorError("LabVIEW process restart is not authorized by this client policy")
        raise ViAdvisorError("Safe LabVIEW process restart is unavailable: COM-to-PID identity is unverified")

    def _ensure_connected(self) -> Any:
        raise ViAdvisorError("COM references cannot leave the owning STA; use the session operation boundary")

    @classmethod
    def _ensure_dialog_guard(cls) -> None:
        """No global window messages without verified ownership of a PID."""
        return

    @classmethod
    def _dialog_checkpoint(cls) -> int:
        guard = cls._dialog_guard
        values = getattr(guard, "handled_log", []) if guard is not None else []
        return len(values) if isinstance(values, list) else 0

    @classmethod
    def _blocking_dialog_since(cls, checkpoint: int) -> str:
        guard = cls._dialog_guard
        if guard is None:
            return ""
        try:
            values = list(guard.handled_since(checkpoint))
        except Exception:
            values = list(getattr(guard, "handled_log", [])[checkpoint:])
        return "；".join(str(value) for value in values)

    def _invoke_tool(
        self,
        tool_name: str,
        inputs: dict[str, Any],
        output_terminal: str | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Invoke once; no implicit recovery, activation or instance replacement."""
        if self.cancel_requested:
            raise OperationCanceledError()
        try:
            return self._invoke_tool_once(tool_name, inputs, output_terminal, timeout_seconds=timeout_seconds)
        except (ExtractError, OperationCanceledError, BlockingDialogError) as exc:
            if not exc.session_valid:
                self._session_valid = False
            raise

    def _invoke_tool_once(
        self,
        tool_name: str,
        inputs: dict[str, Any],
        output_terminal: str | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        tool_path = self._tool_vis.get(tool_name)
        if tool_path is None:
            raise ViAdvisorError(f"Unknown tool: {tool_name}")
        if not tool_path.exists():
            raise ViAdvisorError(f"Tool VI not found: {tool_path}")
        timeout = com_binding.positive_timeout(_com_timeout_seconds() if timeout_seconds is None else timeout_seconds)
        target_path = str(inputs.get("vi_path", ""))

        def operation(lv, attempt):
            def stage(name):
                attempt.set_stage(name, self._readiness_timeout() if name in
                                  {"project_context", "target_readiness", "target_recheck",
                                   "tool_readiness", "tool_recheck"} else None)
            if self._pinned_application and target_path:
                stage("project_context")
                lv = self._advisor_application(lv, target_path, attempt.checkpoint)
            return self._invoke_tool_body(tool_name, tool_path, inputs, output_terminal,
                                          lv=lv, run_timeout_seconds=timeout,
                                          stage=stage, checkpoint=attempt.checkpoint,
                                          cancel_event=attempt.cancel_event)

        return self._call_session(operation, timeout + 2.0, label=f"LabVIEW COM {tool_name}",
                                  vi_path=target_path)

    @staticmethod
    def _advisor_application(lv: Any, target_path: str, checkpoint) -> Any:
        """Prefer the already open local project that contains this exact VI."""
        target = Path(target_path)
        matching_project = None
        try:
            for raw_project in lv.AllProjects or ():
                checkpoint()
                project = _wrap_existing_vi(raw_project)
                project_path = Path(project.Path)
                if not project_path.is_absolute() or project_path.parent not in target.parents:
                    continue
                computer = _wrap_existing_vi(project.MyComputer)
                computer._FlagAsMethod("GetAllDescendents")
                items = computer.GetAllDescendents("VI", False, True, True) or ()
                for raw_item in items:
                    checkpoint()
                    item = _wrap_existing_vi(raw_item)
                    if Path(item.Path) != target:
                        continue
                    if matching_project is not None:
                        return lv  # Both projects contain the target. Keep the original context.
                    matching_project = project
                    break
            if matching_project is not None:
                checkpoint()
                application = _wrap_existing_vi(matching_project.Application)
                checkpoint()
                if application is not None:
                    return application
        except (ExtractError, OperationCanceledError):
            raise
        except Exception as exc:  # Project metadata is optional on older VI Server configurations.
            checkpoint()
            if _is_com_disconnect_error(exc):
                raise
            _LOG.debug("Advisor project context unavailable for %s: %s", target_path, exc)
        checkpoint()
        return lv

    @staticmethod
    def _require_vi_idle(vi: Any, vi_path: str, stage: str, checkpoint=None) -> None:
        check = checkpoint or (lambda: None)
        metadata = read_vi_readiness(vi, vi_path, stage, checkpoint=check)
        if metadata["classification"] == "polymorphic":
            check()
            try:
                callees = [str(name) for name in (vi.Callees or [])]
            except Exception:
                check()
                callees = []
            check()
            ordered = _polymorphic_instance_order(vi_path, callees)
            raise PolymorphicViError(
                vi_path,
                _resolve_callee_paths(vi_path, ordered or callees),
                ordered=ordered is not None,
                stage=stage,
            )

    def _require_tool_idle(self, vi: Any, vi_path: str, checkpoint=None) -> None:
        """Allow a newly opened Advisor a bounded loading/compile settle window.

        Only metadata is polled. A persistent bad state still refuses Run;
        target readiness, busy/unknown states and completion remain strict.
        """
        check = checkpoint or (lambda: None)
        deadline = time.monotonic() + min(2.0, self._readiness_timeout() / 2)
        probes = 0
        while True:
            probes += 1
            try:
                self._require_vi_idle(vi, vi_path, "tool_readiness", check)
                return
            except ExtractError as error:
                if error.code != ExtractErrorCode.LV_BROKEN:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    error.details.update(readiness_probes=probes, loading_settle_exhausted=True)
                    raise
                check()
                time.sleep(min(0.05, remaining))
                check()

    @staticmethod
    def _require_reference_path(vi: Any, requested: str, stage: str, checkpoint=None) -> None:
        check = checkpoint or (lambda: None)
        actual = None
        try:
            check()
            actual = vi.Path
            check()
            if not isinstance(actual, str) or not Path(actual).is_absolute():
                raise ValueError("VI reference Path is not an absolute string")
            if Path(actual).resolve() != Path(requested).resolve():
                raise ValueError("VI reference points to a different file")
        except Exception as exc:
            if getattr(exc, "session_valid", True) is False:
                raise
            raise ExtractError(ExtractErrorCode.COM_BINDING_MISMATCH,
                "LabVIEW 返回的 VI 实际路径与请求不一致或无法核验；不读取同名副本：{}".format(requested),
                vi_path=requested, details={"stage": stage, "requested_path": requested,
                    "actual_path": actual if isinstance(actual, str) else None,
                    "property_error": str(exc)[:1000]}) from exc

    def _invoke_tool_body(
        self,
        tool_name: str,
        tool_path: Path,
        inputs: dict[str, Any],
        output_terminal: str | None,
        *,
        lv: Any,
        run_timeout_seconds: float = 0,
        stage=None,
        abort_condition=None,
        checkpoint=None,
        cancel_event=None,
    ) -> Any:
        target = None
        target_path = str(inputs.get("vi_path", ""))
        if target_path:
            if stage:
                stage("target_readiness")
            try:
                raw_target = lv.GetVIReference(target_path, "", False, 0x20)
                if checkpoint:
                    checkpoint()
                target = _wrap_existing_vi(raw_target)
            except Exception as exc:
                raise ExtractError(ExtractErrorCode.LV_STATE_PROBE_FAILED, "无法打开目标 VI 进行只读状态检查", target_path,
                                   details={"stage": "target_readiness", "property_error": str(exc)[:2000]}) from exc
            if checkpoint:
                checkpoint()
            if self._pinned_application:
                self._require_reference_path(target, target_path, "target_reference_identity", checkpoint)
            self._require_vi_idle(target, target_path, "target_readiness", checkpoint)
            if checkpoint:
                checkpoint()
        if stage:
            stage("get_vi_reference")
        try:
            raw_vi = lv.GetVIReference(str(tool_path), "", False, 0x20)
        except Exception as exc:
            msg = str(exc)
            if "0x408" in msg or "access denied" in msg.lower():
                raise ViAdvisorError(
                    "LabVIEW VI Server access denied (GetVIReference). "
                    "In LabVIEW: Tools → Options → VI Server → enable TCP/IP, "
                    "Exported VIs = *, Machine Access includes localhost. "
                    f"Detail: {exc}"
                ) from exc
            raise ViAdvisorError(f"GetVIReference failed for {tool_path}: {exc}") from exc
        if checkpoint:
            checkpoint()
        vi = _wrap_existing_vi(raw_vi)
        if self._pinned_application:
            self._require_reference_path(vi, str(tool_path), "tool_reference_identity", checkpoint)
        if stage:
            stage("tool_readiness")
        # An earlier tool can still be resetting after its UI prompt goes away.
        self._require_tool_idle(vi, str(tool_path), checkpoint)

        for method in ("Run", "GetControlValue", "SetControlValue", "Abort"):
            if checkpoint:
                checkpoint()
            try:
                vi._FlagAsMethod(method)
            except Exception:
                pass

        for terminal, value in inputs.items():
            if stage:
                stage("set_control_values")
            vi.SetControlValue(terminal, value)

        if target is not None:
            if stage:
                stage("target_recheck")
            self._require_vi_idle(target, target_path, "target_recheck", checkpoint)
            if checkpoint:
                checkpoint()
        if stage:
            stage("tool_recheck")
        self._require_vi_idle(vi, str(tool_path), "tool_recheck", checkpoint)
        if checkpoint:
            checkpoint()
        if stage:
            stage("run")
        if tool_name == "get_labview_vi_content":
            # This Advisor completes with synchronous ActiveX Run. Keep the
            # blocking call on its owner STA; caller deadlines/cancellation
            # still retain pending ownership until COM actually returns.
            if _cancel_requested(cancel_event):
                raise OperationCanceledError()
            if checkpoint:
                checkpoint()
            vi.Run(False)
            if checkpoint:
                checkpoint()
            self._require_vi_idle(vi, str(tool_path), "tool_completion", checkpoint)
        else:
            run_vi_async_with_polling(
                vi,
                run_timeout_seconds,
                cancel_event=cancel_event,
                abort_condition=abort_condition,
                checkpoint=checkpoint,
                vi_path=str(tool_path),
            )

        candidates: list[str] = []
        if output_terminal:
            candidates.append(output_terminal)
        candidates.append(OUTPUT_TERMINALS[tool_name])
        legacy = OUTPUT_TERMINALS_LEGACY.get(tool_name)
        if legacy:
            candidates.append(legacy)
        candidates.append("result")

        seen: set[str] = set()
        if stage:
            stage("read_outputs")
        for out_name in candidates:
            if out_name in seen:
                continue
            seen.add(out_name)
            if checkpoint:
                checkpoint()
            try:
                value = vi.GetControlValue(out_name)
            except Exception:
                continue
            if checkpoint:
                checkpoint()
            if value not in (None, ""):
                return value
        for out_name in seen:
            if checkpoint:
                checkpoint()
            try:
                value = vi.GetControlValue(out_name)
            except Exception:
                continue
            if checkpoint:
                checkpoint()
            return value
        return ""

    def run_vi(
        self,
        vi_path: str | Path,
        inputs: dict[str, Any] | None = None,
        output_terminals: list[str] | tuple[str, ...] = (),
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run a target VI with named controls and return named indicator values.

        This is the behavior-validation counterpart to advisor extraction.  It
        uses the pinned COM STA and bounded deadlines, with no activation,
        retry or process restart. Unlike extraction, this explicit API runs
        the target; it never guesses connector-pane names.
        """

        if self.cancel_requested:
            raise OperationCanceledError()
        target = Path(vi_path).resolve()
        if not target.is_file():
            raise FileNotFoundError(str(target))
        outputs = tuple(dict.fromkeys(str(name).strip() for name in output_terminals if str(name).strip()))
        if not outputs:
            raise ValueError("output_terminals must contain at least one named indicator")

        try:
            return self._run_target_vi_once(target, dict(inputs or {}), outputs, timeout_seconds=timeout_seconds)
        except (ExtractError, OperationCanceledError, BlockingDialogError) as exc:
            if not exc.session_valid:
                self._session_valid = False
            raise

    def _run_target_vi_once(
        self,
        vi_path: Path,
        inputs: dict[str, Any],
        output_terminals: tuple[str, ...],
        *,
        timeout_seconds: float | None,
    ) -> dict[str, Any]:
        timeout = com_binding.positive_timeout(_com_timeout_seconds() if timeout_seconds is None else timeout_seconds)

        def operation(lv, attempt):
            return self._run_target_vi_body(vi_path, inputs, output_terminals, lv=lv,
                                            run_timeout_seconds=timeout, stage=attempt.set_stage,
                                            checkpoint=attempt.checkpoint, cancel_event=attempt.cancel_event)

        return self._call_session(operation, timeout + 2.0, label=f"LabVIEW COM target VI {vi_path.name}",
                                  vi_path=str(vi_path))

    def _run_target_vi_body(
        self,
        vi_path: Path,
        inputs: dict[str, Any],
        output_terminals: tuple[str, ...],
        *,
        lv: Any,
        run_timeout_seconds: float,
        stage=None,
        abort_condition=None,
        checkpoint=None,
        cancel_event=None,
    ) -> dict[str, Any]:
        if stage:
            stage("get_vi_reference")
        raw_vi = lv.GetVIReference(str(vi_path))
        if checkpoint:
            checkpoint()
        vi = _wrap_existing_vi(raw_vi)
        if self._pinned_application:
            self._require_reference_path(vi, str(vi_path), "target_reference_identity", checkpoint)
        for method in ("Run", "GetControlValue", "SetControlValue", "Abort"):
            if checkpoint:
                checkpoint()
            try:
                vi._FlagAsMethod(method)
            except Exception:
                pass

        try:
            if stage:
                stage("abort_previous_run")
            vi.Abort()
        except Exception:
            pass

        if stage:
            stage("set_control_values")
        for terminal, value in inputs.items():
            if checkpoint:
                checkpoint()
            vi.SetControlValue(terminal, value)

        if stage:
            stage("run")
        try:
            run_vi_async_with_polling(
                vi,
                run_timeout_seconds,
                cancel_event=cancel_event,
                abort_condition=abort_condition,
                checkpoint=checkpoint,
            )

            if stage:
                stage("read_outputs")
            outputs = {}
            for name in output_terminals:
                if checkpoint:
                    checkpoint()
                value = vi.GetControlValue(name)
                if checkpoint:
                    checkpoint()
                outputs[name] = value
            return outputs
        finally:
            _close_vi_front_panel(vi, checkpoint=checkpoint)

    def probe_vi_type(self, vi_path: str | Path) -> tuple[int, list[str]]:
        """Return ``(VIType, callee names)`` for a target VI.

        Metadata only: ``GetVIReference`` plus two property reads. The pinned
        client uses the same project selection as Advisor extraction. For a
        polymorphic VI ``Callees`` is exactly its instance list.  Names come back
        library-qualified (``FileFormat.lvlib:Foo.vi``); ``GetVIReference`` only
        accepts paths, so mapping them to files is the caller's job.
        """

        vi_path = str(Path(vi_path).resolve())

        def operation(lv, attempt):
            if self._pinned_application:
                attempt.set_stage("project_context", self._readiness_timeout())
                lv = self._advisor_application(lv, vi_path, attempt.checkpoint)
            attempt.set_stage("vi_type_probe")
            raw = (lv.GetVIReference(vi_path, "", False, 0x20) if self._pinned_application
                   else lv.GetVIReference(vi_path))
            attempt.checkpoint()
            vi = _wrap_existing_vi(raw)
            if self._pinned_application:
                self._require_reference_path(vi, vi_path, "vi_type_reference_identity", attempt.checkpoint)
            attempt.checkpoint()
            vi_type = int(vi.VIType)
            attempt.checkpoint()
            names = [str(name) for name in (vi.Callees or [])]
            attempt.checkpoint()
            return vi_type, names

        return self._call_session(operation, _vi_type_probe_timeout_seconds(),
                                  label="LabVIEW COM VIType probe", vi_path=vi_path)

    def probe_source_state(self, vi_path: str | Path) -> dict:
        """Read documented ActiveX revision/modification properties on the owner STA.

        This is an explicit diagnostic, not an extraction or SourceBindingProof.
        RevisionNumber tracks saved revisions; zero modification bits do not
        establish object identity, atomic capture or memory/disk equivalence.
        Unsupported properties remain null with errors, never saved defaults.
        """
        vi_path = str(Path(vi_path).resolve())

        def operation(lv, attempt):
            attempt.set_stage("source_state_probe")
            raw = lv.GetVIReference(vi_path)
            attempt.checkpoint()
            vi = _wrap_existing_vi(raw)
            if self._pinned_application:
                self._require_reference_path(vi, vi_path, "source_state_reference_identity", attempt.checkpoint)
            errors: dict[str, str] = {}

            def read(name, expected):
                attempt.set_stage("source_state_probe." + name)
                value = self._read_probe_property(vi, name, errors, attempt,
                                                  stop_on_access_denied=True)
                if name not in errors and type(value) is not expected:
                    errors[name] = "unexpected_property_type"
                    return None
                return value

            return {
                "requested_path": vi_path,
                "path": read("Path", str),
                "qualified_name": read("Name", str),
                "revision_number": read("RevisionNumber", int),
                "bd_modification_bits": read("BDModificationBitSet", int),
                "fp_modification_bits": read("FPModificationBitSet", int),
                "property_errors": errors,
                "proof_status": "not_established",
            }

        return self._call_session(operation, _vi_type_probe_timeout_seconds(),
                                  label="LabVIEW COM source state probe", vi_path=vi_path)

    def probe_reentrancy(self, vi_path: str | Path) -> dict:
        """Read-only reentrancy metadata probe for one VI.

        Same pinned COM STA as ``probe_vi_type`` and extraction: metadata reads
        only — no Run/Abort/Save, no global dialog guard, no restart.
        Every property is read behind its own guard so a failed read stays
        distinguishable from an empty list (``callees=None`` vs ``[]``);
        raw values are preserved instead of being coerced to defaults.
        """

        vi_path = str(Path(vi_path).resolve())

        def operation(lv, attempt):
            attempt.set_stage("reentrancy_probe")
            raw = lv.GetVIReference(vi_path)
            attempt.checkpoint()
            vi = _wrap_existing_vi(raw)
            if self._pinned_application:
                self._require_reference_path(vi, vi_path, "reentrancy_reference_identity", attempt.checkpoint)
            errors: dict[str, str] = {}

            def read(name):
                return self._read_probe_property(vi, name, errors, attempt)

            def as_int(value):
                if value is None or isinstance(value, bool):
                    return None
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return None

            raw_flag = read("IsReentrant")
            is_reentrant = None
            if isinstance(raw_flag, bool):
                is_reentrant = raw_flag
            elif isinstance(raw_flag, int) and raw_flag in (0, 1):
                is_reentrant = bool(raw_flag)
            names, paths = read("Callees"), read("_CalleesPaths")
            return {
                "path": vi_path, "qualified_name": read("Name"),
                "vi_type": as_int(read("VIType")), "exec_state": as_int(read("ExecState")),
                "is_reentrant": is_reentrant, "reentrancy_type": as_int(read("ReentrancyType")),
                "callees": None if names is None else [str(item) for item in names],
                "callee_paths": None if paths is None else [str(item) for item in paths],
                "callee_paths_error": errors.get("_CalleesPaths"),
                "property_errors": errors, "probe_error": None,
            }

        return self._call_session(operation, _vi_type_probe_timeout_seconds(),
                                  label="LabVIEW COM reentrancy probe", vi_path=vi_path)

    @staticmethod
    def _read_probe_property(obj, name, errors, attempt, *, stop_on_access_denied=False):
        attempt.checkpoint()
        try:
            value = getattr(obj, name)
        except Exception as exc:
            attempt.checkpoint()
            if (_is_com_disconnect_error(exc) or (stop_on_access_denied and (
                    isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 5
                    or com_binding._hresult(exc) == -2147024891))):
                raise
            errors[name] = str(exc)[:2000]
            return None
        attempt.checkpoint()
        return value

    def probe_application_info(self) -> dict:
        """Guarded LabVIEW.Application runtime info for report headers.

        Optional metadata: a failure only nulls the field and records the
        error string after binding. Binding/session failures propagate and stop
        the audit; nullable report fields do not prove attachment succeeded.
        """

        def operation(lv, attempt):
            attempt.set_stage("application_info_probe")
            errors: dict[str, str] = {}
            version = self._read_probe_property(lv, "Version", errors, attempt)
            directory = self._read_probe_property(lv, "ApplicationDirectory", errors, attempt)
            return {"labview_version": None if version is None else str(version),
                    "application_directory": None if directory is None else str(directory),
                    "property_errors": errors}

        return self._call_session(operation, _vi_type_probe_timeout_seconds(),
                                  label="LabVIEW COM application info probe")

    def polymorphic_instances(self, vi_path: str | Path) -> list[str]:
        """Instance VI paths of a polymorphic VI, indexed by ``selection=N``.

        Empty when ``vi_path`` is not polymorphic or the order cannot be
        established — never a list in an order that must not be indexed.
        """

        vi_path = str(Path(vi_path).resolve())
        vi_type, callees = self.probe_vi_type(vi_path)
        if vi_type != _VITYPE_POLYMORPHIC:
            return []
        ordered = _polymorphic_instance_order(vi_path, callees)
        if ordered is None:
            return []
        return _resolve_callee_paths(vi_path, ordered)

    def _reject_polymorphic_target(self, vi_path: str) -> None:
        """Fail fast on polymorphic VIs instead of letting Error 1055 stall COM."""

        if not _vi_type_probe_enabled():
            return
        try:
            vi_type, callees = self.probe_vi_type(vi_path)
        except OperationCanceledError:
            raise
        except (ComTimeoutError, ComDisconnectedError) as exc:
            self._session_valid = False
            exc.vi_path = vi_path
            exc.details.update(stage="advisory_type_probe")
            raise
        except ExtractError as exc:
            if not exc.session_valid:
                self._session_valid = False
                exc.vi_path = vi_path
                raise
            _LOG.debug("VIType probe skipped for %s: %s", vi_path, exc)
            return
        except Exception as exc:  # noqa: BLE001 - unknown advisory errors still require the actual-context gate
            _LOG.debug("VIType probe skipped for %s: %s", vi_path, exc)
            return
        if vi_type == _VITYPE_POLYMORPHIC:
            ordered = _polymorphic_instance_order(vi_path, callees)
            raise PolymorphicViError(
                vi_path,
                _resolve_callee_paths(vi_path, ordered or callees),
                ordered=ordered is not None,
            )

    def get_vi_content(self, vi_path: str | Path, need_pic: bool = False) -> str:
        """Extract block-diagram pseudo-Python for a VI."""
        vi_path = str(Path(vi_path).resolve())
        if not os.path.exists(vi_path):
            raise FileNotFoundError(vi_path)

        self._reject_polymorphic_target(vi_path)

        tool_path = self._tool_vis["get_labview_vi_content"]
        content = self._invoke_tool(
            "get_labview_vi_content",
            {"vi_path": vi_path, "need_pic": need_pic},
        )
        if not content:
            raise ViAdvisorError(
                f"get_labview_vi_content ({tool_path}) returned empty for {vi_path}. "
                "The tool VI ran via COM but the result terminal was blank — "
                "open the target VI in LabVIEW and confirm it is executable."
            )
        return str(content)

    def get_subvi_info(self, vi_path: str | Path, need_pic: bool = False) -> str:
        """Get connector-pane / subVI call interface pseudo-code."""
        vi_path = str(Path(vi_path).resolve())
        content = self._invoke_tool(
            "get_subvi_info",
            {"vi_path": vi_path, "need_pic": need_pic},
            timeout_seconds=_subvi_timeout_seconds(),
        )
        return str(content or "")

    def get_vis_of_a_folder(self, folder: str | Path) -> str:
        """List all VIs and subfolders under a directory."""
        folder = str(Path(folder).resolve())
        content = self._invoke_tool(
            "get_vis_of_a_folder",
            {"folder": folder},
        )
        return str(content or "")

    def get_labview_example_folder(self) -> str:
        """Return LabVIEW Example Finder root path."""
        content = self._invoke_tool("get_labview_example_folder", {})
        return str(content or "")


def default_vi_advisor_client() -> ViAdvisorClient:
    """Create the VI tool client used by the Agent and desktop broker."""
    return ViAdvisorClient(
        expected_executable=_labview_executable(require_existing=False),
        allow_com_activation=True,
        pinned_application=True,
    )
