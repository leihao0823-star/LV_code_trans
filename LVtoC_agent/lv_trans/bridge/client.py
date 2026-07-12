"""Python client for LabVIEW vi_advisor tool VIs via ActiveX/COM."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from ..common.exceptions import ComTimeoutError
from .config import OUTPUT_TERMINALS, OUTPUT_TERMINALS_LEGACY, TOOL_VIS


class ViAdvisorError(RuntimeError):
    """Raised when vi_advisor tool invocation fails."""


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


def _win32com_client():
    """Import pywin32 only when COM extraction is actually used."""
    try:
        import win32com.client
    except ImportError as exc:
        raise ViAdvisorError(
            "pywin32 is required for LabVIEW COM (vi_advisor). Install: pip install pywin32"
        ) from exc
    return win32com.client


def call_with_timeout(
    fn,
    timeout_seconds: float,
    *,
    label: str = "LabVIEW COM",
    on_timeout=None,
):
    """Run ``fn`` on a daemon thread; raise ComTimeoutError if it exceeds the limit."""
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
    if not done.wait(timeout_seconds):
        if on_timeout is not None:
            try:
                on_timeout()
            except Exception:
                pass
        raise ComTimeoutError(
            f"{label} timed out after {timeout_seconds:.0f}s",
            timeout_seconds=timeout_seconds,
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


class ViAdvisorClient:
    """Invoke vi_advisor LabVIEW tool VIs through LabVIEW.Application COM."""

    # 进程级共享弹窗守卫：损坏VI触发的报错对话框会阻塞COM调用，
    # 守卫自动关闭（LV_TRANS_NO_DIALOG_GUARD=1 可禁用）
    _dialog_guard = None

    def __init__(self, tools_root: Path | None = None):
        self._lv: Any | None = None
        if tools_root is not None:
            advisor_root = tools_root / "vi_advisor"
            self._tool_vis = {
                name: advisor_root / name / f"{name}.vi"
                for name in TOOL_VIS
            }
        else:
            self._tool_vis = dict(TOOL_VIS)

    def connect(self) -> str:
        """Connect to LabVIEW runtime; returns version string."""
        raw_lv = _win32com_client().Dispatch("LabVIEW.Application")
        self._lv = raw_lv.Application if hasattr(raw_lv, "Application") else raw_lv
        return str(self._lv.Version)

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

    def _invoke_tool(
        self,
        tool_name: str,
        inputs: dict[str, Any],
        output_terminal: str | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        self._ensure_dialog_guard()
        tool_path = self._tool_vis.get(tool_name)
        if tool_path is None:
            raise ViAdvisorError(f"Unknown tool: {tool_name}")
        if not tool_path.exists():
            raise ViAdvisorError(f"Tool VI not found: {tool_path}")

        timeout = _com_timeout_seconds() if timeout_seconds is None else max(0.0, float(timeout_seconds))
        holder: dict[str, Any] = {"vi": None}

        def _body() -> Any:
            # COM STA: Dispatch + GetVIReference + Run must share one thread.
            # Reusing self._lv from the caller thread causes GetVIReference to fail.
            import pythoncom

            pythoncom.CoInitialize()
            try:
                raw_lv = _win32com_client().Dispatch("LabVIEW.Application")
                lv = raw_lv.Application if hasattr(raw_lv, "Application") else raw_lv
                return self._invoke_tool_body(
                    tool_name,
                    tool_path,
                    inputs,
                    output_terminal,
                    lv=lv,
                    vi_holder=holder,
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
                vi_holder=holder,
            )

        return call_with_timeout(
            _body,
            timeout,
            label=f"LabVIEW COM {tool_name}",
            on_timeout=lambda: holder["vi"].Abort() if holder.get("vi") is not None else None,
        )

    def _invoke_tool_body(
        self,
        tool_name: str,
        tool_path: Path,
        inputs: dict[str, Any],
        output_terminal: str | None,
        *,
        lv: Any,
        vi_holder: dict[str, Any] | None = None,
    ) -> Any:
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
        if vi_holder is not None:
            vi_holder["vi"] = vi

        for method in ("Run", "GetControlValue", "SetControlValue", "Abort"):
            try:
                vi._FlagAsMethod(method)
            except Exception:
                pass

        for terminal, value in inputs.items():
            vi.SetControlValue(terminal, value)

        try:
            vi.Abort()
        except Exception:
            pass

        # Timeout wraps the whole invoke; Run is sync here.
        vi.Run(False)

        candidates: list[str] = []
        if output_terminal:
            candidates.append(output_terminal)
        candidates.append(OUTPUT_TERMINALS[tool_name])
        legacy = OUTPUT_TERMINALS_LEGACY.get(tool_name)
        if legacy:
            candidates.append(legacy)
        candidates.append("result")

        seen: set[str] = set()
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

    def get_vi_content(self, vi_path: str | Path, need_pic: bool = False) -> str:
        """Extract block-diagram pseudo-Python for a VI."""
        vi_path = str(Path(vi_path).resolve())
        if not os.path.exists(vi_path):
            raise FileNotFoundError(vi_path)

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
