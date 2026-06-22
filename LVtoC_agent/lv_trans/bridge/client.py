"""Python client for LabVIEW vi_advisor tool VIs via ActiveX/COM."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import OUTPUT_TERMINALS, OUTPUT_TERMINALS_LEGACY, TOOL_VIS


class ViAdvisorError(RuntimeError):
    """Raised when vi_advisor tool invocation fails."""


def _win32com_client():
    """Import pywin32 only when COM extraction is actually used."""
    try:
        import win32com.client
    except ImportError as exc:
        raise ViAdvisorError(
            "pywin32 is required for LabVIEW COM (vi_advisor). Install: pip install pywin32"
        ) from exc
    return win32com.client


class ViAdvisorClient:
    """Invoke vi_advisor LabVIEW tool VIs through LabVIEW.Application COM."""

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

    def _invoke_tool(
        self,
        tool_name: str,
        inputs: dict[str, Any],
        output_terminal: str | None = None,
    ) -> Any:
        tool_path = self._tool_vis.get(tool_name)
        if tool_path is None:
            raise ViAdvisorError(f"Unknown tool: {tool_name}")
        if not tool_path.exists():
            raise ViAdvisorError(f"Tool VI not found: {tool_path}")

        lv = self._ensure_connected()
        raw_vi = lv.GetVIReference(str(tool_path))
        vi = _win32com_client().dynamic.Dispatch(raw_vi)

        for method in ("Run", "GetControlValue", "SetControlValue"):
            try:
                vi._FlagAsMethod(method)
            except Exception:
                pass

        for terminal, value in inputs.items():
            vi.SetControlValue(terminal, value)

        # Run(False) = synchronous (default). Run(True) returns immediately before
        # vi_advisor finishes (LLM extraction can take tens of seconds).
        for method in ("Abort",):
            try:
                vi._FlagAsMethod(method)
            except Exception:
                pass
        try:
            vi.Abort()
        except Exception:
            pass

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
        # Return last readable terminal even if empty.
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
