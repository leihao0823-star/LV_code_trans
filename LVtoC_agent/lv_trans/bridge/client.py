"""Python client for LabVIEW vi_advisor tool VIs via ActiveX/COM."""

from __future__ import annotations

import os
import logging
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..common.exceptions import ComDisconnectedError, ComTimeoutError
from ..common.polymorphic import instance_names, resolve_names_to_paths
from . import labview_bitness
from .config import OUTPUT_TERMINALS, OUTPUT_TERMINALS_LEGACY, TOOL_VIS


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


class PolymorphicViError(ViAdvisorError):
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
            "{} 是多态 VI（VIType={}），本身没有程序框图，"
            "get_labview_vi_content 无法解析它。请改为解析它的实例 VI：\n{}{}".format(
                vi_path,
                _VITYPE_POLYMORPHIC,
                listing or "  （未能读取实例列表）",
                "" if self.ordered else "\n  （顺序未知，勿用于对应 selection 索引）",
            )
        )


def _cancel_requested(cancel_event: Any | None) -> bool:
    return bool(
        cancel_event is not None
        and getattr(cancel_event, "is_set", lambda: False)()
    )


def _com_timeout_seconds(default: float = 120.0) -> float:
    """LV_TRANS_COM_TIMEOUT (seconds); default 120. Set 0 to disable."""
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
        return max(0.0, float(raw))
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
    return _win32com_client().dynamic.Dispatch("LabVIEW.Application")


def _isolated_com_enabled() -> bool:
    """Use a temporary project application only when explicitly requested.

    LabVIEW 2020 installations can crash during ``Main.OpenProject`` for a
    synthetic project. The default recovery path therefore uses Main in one
    COM STA and restarts the process only when that session becomes poisoned.
    """
    return os.environ.get("LV_TRANS_ISOLATED_COM", "0").strip().lower() not in _FALSE_ENV_VALUES


def _auto_restart_enabled() -> bool:
    """Restart LabVIEW after COM timeout/disconnect unless explicitly disabled."""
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
    text = str(exc).lower()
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
    """Force-stop the registered LabVIEW process after a poisoned COM session."""
    if os.name != "nt":
        raise ViAdvisorError("Automatic LabVIEW process restart is supported only on Windows")
    image = _labview_process_image()
    try:
        result = subprocess.run(
            ["taskkill", "/IM", image, "/T", "/F"],
            capture_output=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ViAdvisorError(f"Unable to terminate {image}: {exc}") from exc
    # taskkill returns 128 when no matching process exists; starting a clean
    # COM server is still the correct recovery action in that case.
    if result.returncode not in (0, 128):
        detail_bytes = (result.stderr or b"") + (result.stdout or b"")
        detail = detail_bytes.decode(errors="replace").strip()
        raise ViAdvisorError(
            f"Unable to terminate {image} (taskkill={result.returncode}): {detail}"
        )


def _labview_executable() -> Path:
    """Resolve the installed LabVIEW executable used for persistent relaunch."""
    configured = os.environ.get("LV_TRANS_LABVIEW_EXE", "").strip()
    if configured:
        executable = Path(configured)
        if executable.is_file():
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
    raise ViAdvisorError(
        "LabVIEW.exe was not found; set LV_TRANS_LABVIEW_EXE to the installed executable"
    )


def _launch_labview_process() -> None:
    """Launch LabVIEW as a persistent desktop process before probing COM."""
    executable = _labview_executable()
    try:
        subprocess.Popen(
            [str(executable)],
            cwd=str(executable.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        raise ViAdvisorError(f"Unable to start {executable}: {exc}") from exc


def _start_labview_application(timeout_seconds: float | None = None) -> str:
    """Launch a persistent LabVIEW process and wait for its COM server."""
    timeout = _restart_timeout_seconds() if timeout_seconds is None else timeout_seconds
    _launch_labview_process()

    def _connect() -> str:
        import pythoncom

        pythoncom.CoInitialize()
        try:
            deadline = time.monotonic() + timeout
            last_error: BaseException | None = None
            while time.monotonic() < deadline:
                try:
                    application = _dispatch_labview_application()
                    return str(application.Version)
                except BaseException as exc:  # noqa: BLE001 - COM startup probe
                    last_error = exc
                    time.sleep(0.25)
            raise ViAdvisorError(
                f"LabVIEW process started but COM did not become ready: {last_error}"
            )
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass

    return str(call_with_timeout(
        _connect,
        timeout,
        label="LabVIEW COM restart",
    ))


def _restart_labview_process(
    reason: str,
    *,
    observed_generation: int | None = None,
) -> tuple[str, bool]:
    """Restart once globally, coalescing concurrent failures from batch workers."""
    global _LABVIEW_RESTART_GENERATION

    with _LABVIEW_RESTART_LOCK:
        if (
            observed_generation is not None
            and observed_generation != _LABVIEW_RESTART_GENERATION
        ):
            return "", False
        _LOG.warning("Restarting LabVIEW after COM failure: %s", reason)
        _terminate_labview_process()
        version = _start_labview_application()
        _LABVIEW_RESTART_GENERATION += 1
        return version, True


_ISOLATED_PROJECT_XML = """<?xml version='1.0' encoding='UTF-8'?>
<Project Type="Project" LVVersion="20008000">
    <Item Name="My Computer" Type="My Computer">
        <Property Name="server.app.propertiesEnabled" Type="Bool">true</Property>
        <Property Name="server.control.propertiesEnabled" Type="Bool">true</Property>
        <Property Name="server.tcp.enabled" Type="Bool">false</Property>
        <Property Name="server.vi.callsEnabled" Type="Bool">true</Property>
    </Item>
</Project>
"""


@contextmanager
def _labview_application_context(stage=None):
    """Yield Main or a disposable project application instance.

    Each temporary project target is an independent LabVIEW application
    instance.  A blocked advisor VI therefore cannot reserve the same
    non-reentrant tool VI used by the user's Main instance or the next call.
    """
    if not _isolated_com_enabled():
        yield _dispatch_labview_application()
        return

    project_path = Path(tempfile.gettempdir()) / (
        f"lv_trans_advisor_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex}.lvproj"
    )
    project_path.write_text(_ISOLATED_PROJECT_XML, encoding="utf-8")
    project = None
    try:
        if stage:
            stage("dispatch")
        main = _dispatch_labview_application()
        if stage:
            stage("open_project")
        raw_project = main.OpenProject(str(project_path))
        project = _win32com_client().dynamic.Dispatch(raw_project)
        if stage:
            stage("project_application")
        lv = _win32com_client().dynamic.Dispatch(project.Application)
        yield lv
    finally:
        if project is not None:
            try:
                if stage:
                    stage("close_project")
                project.Close()
            except Exception:
                pass
        try:
            project_path.unlink(missing_ok=True)
        except TypeError:  # Python 3.7 compatibility
            if project_path.exists():
                project_path.unlink()


def call_with_timeout(
    fn,
    timeout_seconds: float,
    *,
    label: str = "LabVIEW COM",
    on_timeout=None,
    cancel_event=None,
    abort_condition=None,
):
    """Run ``fn`` on a daemon thread; raise ComTimeoutError if it exceeds the limit."""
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
        remaining = deadline - time.monotonic()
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
    if timeout_seconds <= 0:
        vi.Run(False)
        return

    vi.Run(True)
    deadline = time.monotonic() + timeout_seconds
    while True:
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
        state = int(vi.ExecState)
        if state not in (2, 3):
            return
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


def _close_vi_front_panel(vi: Any) -> None:
    """Best-effort close for advisor/tool front panels opened during execution."""

    try:
        vi.FPWinOpen = False
    except Exception:
        try:
            vi._FlagAsMethod("CloseFrontPanel")
            vi.CloseFrontPanel()
        except Exception:
            pass
    try:
        from .dialog_guard import close_advisor_tool_windows

        close_advisor_tool_windows()
    except Exception:
        pass


class ViAdvisorClient:
    """Invoke vi_advisor LabVIEW tool VIs through LabVIEW.Application COM."""

    # 进程级共享弹窗守卫：损坏VI触发的报错对话框会阻塞COM调用，
    # 守卫自动关闭（LV_TRANS_NO_DIALOG_GUARD=1 可禁用）
    _dialog_guard = None

    def __init__(self, tools_root: Path | None = None):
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
        """Perform one COM dispatch while balancing this thread's apartment."""

        current_thread = threading.get_ident()
        initialized_here = False
        if self._com_owner_thread != current_thread:
            import pythoncom

            pythoncom.CoInitialize()
            self._com_owner_thread = current_thread
            initialized_here = True
        try:
            self._lv = _dispatch_labview_application()
            self._session_valid = True
            return str(self._lv.Version)
        except Exception:
            self._lv = None
            self._session_valid = False
            if initialized_here:
                try:
                    import pythoncom

                    pythoncom.CoUninitialize()
                finally:
                    self._com_owner_thread = None
            raise

    def connect(self) -> str:
        """Connect to LabVIEW, restarting once after a poisoned COM server."""

        if self.cancel_requested:
            raise OperationCanceledError()
        restart_attempts = _com_restart_attempts() if _auto_restart_enabled() else 0
        observed_generation = _LABVIEW_RESTART_GENERATION
        for attempt in range(restart_attempts + 1):
            settle_deadline = time.monotonic()
            if attempt:
                settle_deadline += _connect_settle_timeout_seconds()
            last_error: BaseException | None = None
            while True:
                try:
                    return self._connect_once()
                except Exception as exc:
                    if self.cancel_requested:
                        raise OperationCanceledError(
                            session_valid=False,
                        ) from exc
                    if not _is_com_disconnect_error(exc):
                        raise
                    self._session_valid = False
                    if attempt and time.monotonic() < settle_deadline:
                        waiter = getattr(self._cancel_event, "wait", None)
                        if callable(waiter):
                            waiter(0.25)
                        else:
                            time.sleep(0.25)
                        continue
                    last_error = exc
                    break
            assert last_error is not None
            if attempt >= restart_attempts:
                raise ComDisconnectedError(
                    "LabVIEW COM connection failed after automatic recovery: "
                    "{}".format(last_error)
                ) from last_error
            reason = "COM_DISCONNECTED during connect: {}".format(last_error)
            try:
                self.restart_labview(
                    reason,
                    observed_generation=observed_generation,
                )
            except Exception as restart_exc:
                raise ViAdvisorError(
                    "Automatic LabVIEW restart failed during connect after "
                    "{}: {}".format(last_error, restart_exc)
                ) from restart_exc
            observed_generation = _LABVIEW_RESTART_GENERATION
        raise AssertionError("unreachable LabVIEW COM connect retry state")

    def close(self) -> None:
        """Release the cached COM reference and balance this thread's CoInitialize."""
        self._lv = None
        if self._com_owner_thread == threading.get_ident():
            try:
                import pythoncom

                pythoncom.CoUninitialize()
            finally:
                self._com_owner_thread = None

    @property
    def session_valid(self) -> bool:
        """Whether the latest COM call left the automation session reusable."""
        return self._session_valid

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

    def force_cancel(self) -> None:
        """Force-stop a COM process that did not observe cooperative cancel."""

        self.request_cancel()
        self._session_valid = False
        self._lv = None
        _terminate_labview_process()

    def restart_labview(
        self,
        reason: str = "manual restart",
        *,
        observed_generation: int | None = None,
    ) -> str:
        """Restart LabVIEW, clear stale COM references, and mark the session healthy."""
        guard = type(self)._dialog_guard
        if guard is not None:
            guard.stop()
        self._lv = None
        self._session_valid = False
        try:
            version, restarted = _restart_labview_process(
                reason,
                observed_generation=observed_generation,
            )
            self._lv = None
            self._session_valid = True
            self._last_restart_reason = reason
            if restarted:
                self._restart_count += 1
            return version
        finally:
            if guard is not None:
                timer = threading.Timer(
                    _restart_guard_delay_seconds(),
                    guard.start,
                )
                timer.daemon = True
                timer.start()

    def _ensure_connected(self) -> Any:
        if self._lv is None:
            self.connect()
        return self._lv

    @classmethod
    def _ensure_dialog_guard(cls) -> None:
        if os.environ.get("LV_TRANS_NO_DIALOG_GUARD"):
            return
        if cls._dialog_guard is None:
            try:
                from .dialog_guard import DialogGuard

                cls._dialog_guard = DialogGuard().start()
            except Exception:
                cls._dialog_guard = None  # 非Windows或ctypes不可用时静默跳过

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
        """Invoke a tool and recover once from poisoned COM process state."""
        if self.cancel_requested:
            raise OperationCanceledError()
        restart_attempts = _com_restart_attempts() if _auto_restart_enabled() else 0
        observed_generation = _LABVIEW_RESTART_GENERATION

        if not self._session_valid and restart_attempts:
            self.restart_labview(
                "previous LabVIEW COM session is unhealthy",
                observed_generation=observed_generation,
            )
            observed_generation = _LABVIEW_RESTART_GENERATION

        for attempt in range(restart_attempts + 1):
            try:
                return self._invoke_tool_once(
                    tool_name,
                    inputs,
                    output_terminal,
                    timeout_seconds=timeout_seconds,
                )
            except OperationCanceledError as exc:
                self._session_valid = exc.session_valid
                if not exc.session_valid:
                    try:
                        self.force_cancel()
                    except Exception as cleanup_exc:
                        _LOG.warning(
                            "Unable to terminate blocked LabVIEW after cancel: %s",
                            cleanup_exc,
                        )
                raise
            except BlockingDialogError as exc:
                self._session_valid = exc.session_valid
                if not exc.session_valid and _auto_restart_enabled():
                    try:
                        self.restart_labview(
                            str(exc),
                            observed_generation=observed_generation,
                        )
                    except Exception as restart_exc:
                        raise ViAdvisorError(
                            "Automatic LabVIEW restart failed after blocking "
                            "dialog: {}".format(restart_exc)
                        ) from restart_exc
                raise
            except (ComTimeoutError, ComDisconnectedError) as exc:
                if self.cancel_requested:
                    raise OperationCanceledError(
                        session_valid=False,
                    ) from exc
                self._session_valid = False
                if attempt >= restart_attempts:
                    raise
                reason = f"{exc.code.value}: {exc}"
                try:
                    self.restart_labview(
                        reason,
                        observed_generation=observed_generation,
                    )
                except Exception as restart_exc:
                    raise ViAdvisorError(
                        f"Automatic LabVIEW restart failed after {reason}: {restart_exc}"
                    ) from restart_exc
                observed_generation = _LABVIEW_RESTART_GENERATION

        raise AssertionError("unreachable LabVIEW COM retry state")

    def _invoke_tool_once(
        self,
        tool_name: str,
        inputs: dict[str, Any],
        output_terminal: str | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        self._ensure_dialog_guard()
        dialog_checkpoint = self._dialog_checkpoint()
        tool_path = self._tool_vis.get(tool_name)
        if tool_path is None:
            raise ViAdvisorError(f"Unknown tool: {tool_name}")
        if not tool_path.exists():
            raise ViAdvisorError(f"Tool VI not found: {tool_path}")

        timeout = _com_timeout_seconds() if timeout_seconds is None else max(0.0, float(timeout_seconds))
        if not self._session_valid and not _isolated_com_enabled():
            raise ViAdvisorError(
                "LabVIEW automation session is unhealthy after a pre-run COM timeout; "
                "close or restart that LabVIEW session before retrying."
            )

        stage_box = {"name": "start"}

        def _stage(name: str) -> None:
            stage_box["name"] = name

        def _body() -> Any:
            # COM STA: Dispatch + GetVIReference + Run must share one thread.
            # Reusing self._lv from the caller thread causes GetVIReference to fail.
            import pythoncom

            pythoncom.CoInitialize()
            try:
                with _labview_application_context(_stage) as lv:
                    return self._invoke_tool_body(
                        tool_name,
                        tool_path,
                        inputs,
                        output_terminal,
                        lv=lv,
                        run_timeout_seconds=timeout,
                        stage=_stage,
                        abort_condition=lambda: self._blocking_dialog_since(
                            dialog_checkpoint
                        ),
                    )
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        if timeout <= 0:
            # Same-thread path keeps self._lv cache.
            return self._invoke_tool_body(
                tool_name,
                tool_path,
                inputs,
                output_terminal,
                lv=self._ensure_connected(),
                run_timeout_seconds=0,
                abort_condition=lambda: self._blocking_dialog_since(
                    dialog_checkpoint
                ),
            )

        try:
            # The inner polling loop owns the exact Run deadline.  This outer
            # guard covers Dispatch/GetVIReference/SetControlValue stalls only.
            result = call_with_timeout(
                _body,
                timeout + 2.0,
                label=f"LabVIEW COM {tool_name}",
                cancel_event=self._cancel_event,
                abort_condition=lambda: self._blocking_dialog_since(
                    dialog_checkpoint
                ),
            )
            self._session_valid = True
            return result
        except OperationCanceledError as exc:
            self._session_valid = exc.session_valid
            raise
        except BlockingDialogError as exc:
            self._session_valid = exc.session_valid
            raise
        except ComTimeoutError as exc:
            # A timeout raised by the inner loop is recoverable because Abort
            # happened in the owning STA.  An outer-guard timeout is not.
            if str(exc).startswith(f"LabVIEW COM {tool_name} timed out"):
                self._session_valid = False
                raise ComTimeoutError(
                    f"{exc}; stage={stage_box['name']}",
                    timeout_seconds=timeout,
                ) from exc
            raise
        except Exception as exc:
            if _is_com_disconnect_error(exc):
                self._session_valid = False
                raise ComDisconnectedError(
                    f"LabVIEW COM disconnected; stage={stage_box['name']}: {exc}"
                ) from exc
            raise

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
    ) -> Any:
        if stage:
            stage("get_vi_reference")
        try:
            raw_vi = lv.GetVIReference(str(tool_path))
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
        vi = _win32com_client().dynamic.Dispatch(raw_vi)

        for method in ("Run", "GetControlValue", "SetControlValue", "Abort"):
            try:
                vi._FlagAsMethod(method)
            except Exception:
                pass

        for terminal, value in inputs.items():
            if stage:
                stage("set_control_values")
            vi.SetControlValue(terminal, value)

        try:
            if stage:
                stage("abort_previous_run")
            vi.Abort()
        except Exception:
            pass

        if stage:
            stage("run")
        try:
            run_vi_async_with_polling(
                vi,
                run_timeout_seconds,
                cancel_event=self._cancel_event,
                abort_condition=abort_condition,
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
                try:
                    value = vi.GetControlValue(out_name)
                except Exception:
                    continue
                if value not in (None, ""):
                    return value
            for out_name in seen:
                try:
                    return vi.GetControlValue(out_name)
                except Exception:
                    continue
            return ""
        finally:
            _close_vi_front_panel(vi)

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
        uses the same COM STA, timeout, Abort, process restart, and bounded
        retry policy as tool VIs, but never guesses connector-pane names.
        """

        if self.cancel_requested:
            raise OperationCanceledError()
        target = Path(vi_path).resolve()
        if not target.is_file():
            raise FileNotFoundError(str(target))
        outputs = tuple(dict.fromkeys(str(name).strip() for name in output_terminals if str(name).strip()))
        if not outputs:
            raise ValueError("output_terminals must contain at least one named indicator")

        restart_attempts = _com_restart_attempts() if _auto_restart_enabled() else 0
        observed_generation = _LABVIEW_RESTART_GENERATION
        if not self._session_valid and restart_attempts:
            self.restart_labview(
                "previous LabVIEW COM session is unhealthy",
                observed_generation=observed_generation,
            )
            observed_generation = _LABVIEW_RESTART_GENERATION

        for attempt in range(restart_attempts + 1):
            try:
                return self._run_target_vi_once(
                    target,
                    dict(inputs or {}),
                    outputs,
                    timeout_seconds=timeout_seconds,
                )
            except OperationCanceledError as exc:
                self._session_valid = exc.session_valid
                if not exc.session_valid:
                    try:
                        self.force_cancel()
                    except Exception as cleanup_exc:
                        _LOG.warning(
                            "Unable to terminate blocked LabVIEW after cancel: %s",
                            cleanup_exc,
                        )
                raise
            except BlockingDialogError as exc:
                self._session_valid = exc.session_valid
                if not exc.session_valid and _auto_restart_enabled():
                    try:
                        self.restart_labview(
                            str(exc),
                            observed_generation=observed_generation,
                        )
                    except Exception as restart_exc:
                        raise ViAdvisorError(
                            "Automatic LabVIEW restart failed after blocking "
                            "dialog: {}".format(restart_exc)
                        ) from restart_exc
                raise
            except (ComTimeoutError, ComDisconnectedError) as exc:
                if self.cancel_requested:
                    raise OperationCanceledError(
                        session_valid=False,
                    ) from exc
                self._session_valid = False
                if attempt >= restart_attempts:
                    raise
                reason = f"{exc.code.value}: {exc}"
                try:
                    self.restart_labview(
                        reason,
                        observed_generation=observed_generation,
                    )
                except Exception as restart_exc:
                    raise ViAdvisorError(
                        f"Automatic LabVIEW restart failed after {reason}: {restart_exc}"
                    ) from restart_exc
                observed_generation = _LABVIEW_RESTART_GENERATION

        raise AssertionError("unreachable LabVIEW COM retry state")

    def _run_target_vi_once(
        self,
        vi_path: Path,
        inputs: dict[str, Any],
        output_terminals: tuple[str, ...],
        *,
        timeout_seconds: float | None,
    ) -> dict[str, Any]:
        self._ensure_dialog_guard()
        dialog_checkpoint = self._dialog_checkpoint()
        timeout = _com_timeout_seconds() if timeout_seconds is None else max(0.0, float(timeout_seconds))
        if not self._session_valid and not _isolated_com_enabled():
            raise ViAdvisorError(
                "LabVIEW automation session is unhealthy after a pre-run COM timeout; "
                "close or restart that LabVIEW session before retrying."
            )

        stage_box = {"name": "start"}

        def _stage(name: str) -> None:
            stage_box["name"] = name

        def _body() -> dict[str, Any]:
            import pythoncom

            pythoncom.CoInitialize()
            try:
                with _labview_application_context(_stage) as lv:
                    return self._run_target_vi_body(
                        vi_path,
                        inputs,
                        output_terminals,
                        lv=lv,
                        run_timeout_seconds=timeout,
                        stage=_stage,
                        abort_condition=lambda: self._blocking_dialog_since(
                            dialog_checkpoint
                        ),
                    )
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        if timeout <= 0:
            return self._run_target_vi_body(
                vi_path,
                inputs,
                output_terminals,
                lv=self._ensure_connected(),
                run_timeout_seconds=0,
                abort_condition=lambda: self._blocking_dialog_since(
                    dialog_checkpoint
                ),
            )

        label = f"LabVIEW COM target VI {vi_path.name}"
        try:
            result = call_with_timeout(
                _body,
                timeout + 2.0,
                label=label,
                cancel_event=self._cancel_event,
                abort_condition=lambda: self._blocking_dialog_since(
                    dialog_checkpoint
                ),
            )
            self._session_valid = True
            return result
        except OperationCanceledError as exc:
            self._session_valid = exc.session_valid
            raise
        except BlockingDialogError as exc:
            self._session_valid = exc.session_valid
            raise
        except ComTimeoutError as exc:
            self._session_valid = False
            raise ComTimeoutError(
                f"{exc}; stage={stage_box['name']}",
                vi_path=str(vi_path),
                timeout_seconds=timeout,
            ) from exc
        except Exception as exc:
            if _is_com_disconnect_error(exc):
                self._session_valid = False
                raise ComDisconnectedError(
                    f"LabVIEW COM disconnected; stage={stage_box['name']}: {exc}",
                    vi_path=str(vi_path),
                ) from exc
            raise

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
    ) -> dict[str, Any]:
        if stage:
            stage("get_vi_reference")
        raw_vi = lv.GetVIReference(str(vi_path))
        vi = _win32com_client().dynamic.Dispatch(raw_vi)
        for method in ("Run", "GetControlValue", "SetControlValue", "Abort"):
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
            vi.SetControlValue(terminal, value)

        if stage:
            stage("run")
        try:
            run_vi_async_with_polling(
                vi,
                run_timeout_seconds,
                cancel_event=self._cancel_event,
                abort_condition=abort_condition,
            )

            if stage:
                stage("read_outputs")
            return {name: vi.GetControlValue(name) for name in output_terminals}
        finally:
            _close_vi_front_panel(vi)

    def probe_vi_type(self, vi_path: str | Path) -> tuple[int, list[str]]:
        """Return ``(VIType, callee names)`` for a target VI.

        Metadata only: ``GetVIReference`` plus two property reads on the Main
        instance, so it needs neither the isolated project nor a VI run.  For a
        polymorphic VI ``Callees`` is exactly its instance list.  Names come back
        library-qualified (``FileFormat.lvlib:Foo.vi``); ``GetVIReference`` only
        accepts paths, so mapping them to files is the caller's job.
        """

        vi_path = str(Path(vi_path).resolve())

        def _body() -> tuple[int, list[str]]:
            import pythoncom

            pythoncom.CoInitialize()
            try:
                lv = _dispatch_labview_application()
                vi = _win32com_client().dynamic.Dispatch(lv.GetVIReference(vi_path))
                return int(vi.VIType), [str(name) for name in (vi.Callees or [])]
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        return call_with_timeout(
            _body,
            _vi_type_probe_timeout_seconds(),
            label="LabVIEW COM VIType probe",
            cancel_event=self._cancel_event,
        )

    def probe_reentrancy(self, vi_path: str | Path) -> dict:
        """Read-only reentrancy metadata probe for one VI.

        Same shape as ``probe_vi_type``: its own COM STA, metadata reads
        only — no Run/Abort/Save, no dialog guard, no restart handling.
        Every property is read behind its own guard so a failed read stays
        distinguishable from an empty list (``callees=None`` vs ``[]``);
        raw values are preserved instead of being coerced to defaults.
        """

        vi_path = str(Path(vi_path).resolve())

        def _body() -> dict:
            import pythoncom

            pythoncom.CoInitialize()
            try:
                lv = _dispatch_labview_application()
                vi = _win32com_client().dynamic.Dispatch(lv.GetVIReference(vi_path))
                errors: dict[str, str] = {}

                def _read(name: str) -> Any:
                    try:
                        return getattr(vi, name)
                    except Exception as exc:  # noqa: BLE001 - probe is advisory
                        errors[name] = str(exc)
                        return None

                def _as_int(value: Any) -> int | None:
                    if value is None or isinstance(value, bool):
                        return None
                    try:
                        return int(value)
                    except (TypeError, ValueError):
                        return None

                raw_flag = _read("IsReentrant")
                is_reentrant: bool | None = None
                if isinstance(raw_flag, bool):
                    is_reentrant = raw_flag
                elif isinstance(raw_flag, int) and not isinstance(raw_flag, bool) and raw_flag in (0, 1):
                    is_reentrant = bool(raw_flag)

                names = _read("Callees")
                paths = _read("_CalleesPaths")

                return {
                    "path": vi_path,
                    "qualified_name": _read("Name") if "Name" not in errors else None,
                    "vi_type": _as_int(_read("VIType")),
                    "exec_state": _as_int(_read("ExecState")),
                    "is_reentrant": is_reentrant,
                    "reentrancy_type": _as_int(_read("ReentrancyType")),
                    "callees": None if names is None else [str(item) for item in names],
                    "callee_paths": None if paths is None else [str(item) for item in paths],
                    "callee_paths_error": errors.get("_CalleesPaths"),
                    "property_errors": errors,
                    "probe_error": None,
                }
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        return call_with_timeout(
            _body,
            _vi_type_probe_timeout_seconds(),
            label="LabVIEW COM reentrancy probe",
            cancel_event=self._cancel_event,
        )

    def probe_application_info(self) -> dict:
        """Guarded LabVIEW.Application runtime info for report headers.

        Optional metadata: a failure only nulls the field and records the
        error string; it never fails an audit run.
        """

        def _body() -> dict:
            import pythoncom

            pythoncom.CoInitialize()
            try:
                lv = _dispatch_labview_application()
                errors: dict[str, str] = {}

                def _read(name: str) -> Any:
                    try:
                        return getattr(lv, name)
                    except Exception as exc:  # noqa: BLE001 - probe is advisory
                        errors[name] = str(exc)
                        return None

                version = _read("Version")
                app_dir = _read("ApplicationDirectory")
                return {
                    "labview_version": None if version is None else str(version),
                    "application_directory": None if app_dir is None else str(app_dir),
                    "property_errors": errors,
                }
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        return call_with_timeout(
            _body,
            _vi_type_probe_timeout_seconds(),
            label="LabVIEW COM application info probe",
            cancel_event=self._cancel_event,
        )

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
        except Exception as exc:  # noqa: BLE001 - probe is advisory only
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
