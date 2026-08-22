"""Reusable Tkinter controls for desktop Agent mode and model selection."""

from __future__ import annotations

import tkinter as tk
from typing import Callable, Dict, Optional

from lv_trans.desktop.action_policy import AgentMode
from lv_trans.llm.contracts import (
    EffortLevel,
    KNOWN_MODELS,
    resolve_model_descriptor,
)


_MODE_OPTIONS = (
    (
        AgentMode.MANUAL.value,
        "Manual",
        "转换写入前逐次请求确认",
        "☝",
    ),
    (
        AgentMode.EDIT.value,
        "Edit automatically",
        "明确授权的转换可自动写入",
        "</>",
    ),
    (
        AgentMode.PLAN.value,
        "Plan",
        "读取并制定计划，不生成文件",
        "▱",
    ),
    (
        AgentMode.AUTO.value,
        "Auto",
        "自动执行安全操作，风险操作暂停",
        "ϟ",
    ),
)
_MODE_LABELS = {key: label for key, label, _description, _icon in _MODE_OPTIONS}
_MODE_ICONS = {key: icon for key, _label, _description, icon in _MODE_OPTIONS}
_EFFORT_LABELS = {
    EffortLevel.OFF.value: "Default",
    EffortLevel.LOW.value: "Low",
    EffortLevel.MEDIUM.value: "Medium",
    EffortLevel.HIGH.value: "High",
    EffortLevel.XHIGH.value: "Extra high",
}


class _AnchoredPopup(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Widget,
        anchor: tk.Widget,
        *,
        width: int,
        bg: str = "#202224",
    ) -> None:
        super().__init__(parent.winfo_toplevel())
        self.withdraw()
        self.overrideredirect(True)
        self.configure(bg=bg, highlightbackground="#4b4f52", highlightthickness=1)
        self.resizable(False, False)
        self._anchor = anchor
        self._width = width
        self.bind("<Escape>", lambda _event: self.destroy())
        self.bind("<FocusOut>", self._close_after_focus_out)

    def show(self) -> None:
        self.update_idletasks()
        width = max(self._width, self.winfo_reqwidth())
        height = self.winfo_reqheight()
        x = self._anchor.winfo_rootx()
        y = self._anchor.winfo_rooty() - height - 7
        screen_width = self.winfo_screenwidth()
        if x + width > screen_width - 8:
            x = max(8, screen_width - width - 8)
        if y < 8:
            y = self._anchor.winfo_rooty() + self._anchor.winfo_height() + 7
        self.geometry("{}x{}+{}+{}".format(width, height, x, y))
        self.deiconify()
        self.lift()
        self.focus_force()

    def _close_after_focus_out(self, _event: object) -> None:
        self.after_idle(self._close_if_focus_left)

    def _close_if_focus_left(self) -> None:
        if not self.winfo_exists():
            return
        focused = self.focus_get()
        if focused is None or focused.winfo_toplevel() is not self:
            self.destroy()


class AgentControlBar(tk.Frame):
    """Compact composer controls with Claude Code-style selection popovers."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        on_mode_change: Optional[Callable[[str], None]] = None,
        on_model_change: Optional[Callable[[str], None]] = None,
        on_effort_change: Optional[Callable[[str], None]] = None,
        on_thinking_change: Optional[Callable[[bool], None]] = None,
        on_open_settings: Optional[Callable[[], None]] = None,
        bg: str = "#ffffff",
    ) -> None:
        super().__init__(parent, bg=bg)
        self._on_mode_change = on_mode_change
        self._on_model_change = on_model_change
        self._on_effort_change = on_effort_change
        self._on_thinking_change = on_thinking_change
        self._on_open_settings = on_open_settings
        self._popup: Optional[_AnchoredPopup] = None

        self.current_mode = AgentMode.AUTO.value
        self.current_model = "glm-5.3"
        self.current_effort = EffortLevel.OFF.value
        self.thinking_enabled = True

        button_options = {
            "bg": bg,
            "fg": "#334047",
            "activebackground": "#edf2f4",
            "activeforeground": "#13202b",
            "relief": "flat",
            "bd": 0,
            "font": ("Microsoft YaHei UI", 8),
            "padx": 7,
            "pady": 4,
        }
        self.mode_button = tk.Button(
            self,
            command=self.open_mode_popup,
            **button_options,
        )
        self.mode_button.pack(side="left")
        self.model_button = tk.Button(
            self,
            command=self.open_model_popup,
            **button_options,
        )
        self.model_button.pack(side="left", padx=(4, 0))
        self._refresh_labels()

    def sync(
        self,
        *,
        mode: str,
        model: str,
        effort: str,
        thinking_enabled: bool,
        provider: str = "",
    ) -> None:
        self.current_mode = AgentMode.parse(mode).value
        descriptor = resolve_model_descriptor(model, provider)
        self.current_model = model
        for key, known in KNOWN_MODELS.items():
            if known == descriptor:
                self.current_model = key
                break
        self.current_effort = EffortLevel.parse(effort).value
        self.thinking_enabled = bool(thinking_enabled)
        self._refresh_labels()

    def set_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.mode_button.configure(state=state)
        self.model_button.configure(state=state)
        if not enabled:
            self.close_popup()

    def set_mode(self, mode: str, *, notify: bool = True) -> None:
        self.current_mode = AgentMode.parse(mode).value
        self._refresh_labels()
        self.close_popup()
        if notify and self._on_mode_change:
            self._on_mode_change(self.current_mode)

    def set_model(self, model: str, *, notify: bool = True) -> None:
        self.current_model = str(model)
        self._refresh_labels()
        self.close_popup()
        if notify and self._on_model_change:
            self._on_model_change(self.current_model)

    def set_effort(self, effort: str, *, notify: bool = True) -> None:
        self.current_effort = EffortLevel.parse(effort).value
        self._refresh_labels()
        self.close_popup()
        if notify and self._on_effort_change:
            self._on_effort_change(self.current_effort)

    def set_thinking(self, enabled: bool, *, notify: bool = True) -> None:
        self.thinking_enabled = bool(enabled)
        self._refresh_labels()
        if notify and self._on_thinking_change:
            self._on_thinking_change(self.thinking_enabled)

    def close_popup(self) -> None:
        popup = self._popup
        self._popup = None
        if popup is not None and popup.winfo_exists():
            popup.destroy()

    def open_mode_popup(self) -> None:
        self.close_popup()
        popup = _AnchoredPopup(self, self.mode_button, width=350)
        self._popup = popup
        tk.Label(
            popup,
            text="Modes",
            bg="#202224",
            fg="#858b90",
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", padx=14, pady=(10, 5))
        for key, label, description, icon in _MODE_OPTIONS:
            active = key == self.current_mode
            row = tk.Button(
                popup,
                text="{}  {}\n    {}{}".format(
                    icon,
                    label,
                    description,
                    "    ✓" if active else "",
                ),
                command=lambda selected=key: self.set_mode(selected),
                bg="#343638" if active else "#202224",
                fg="#f3f4f4" if active else "#d6d9db",
                activebackground="#3b3e40",
                activeforeground="#ffffff",
                relief="flat",
                anchor="w",
                justify="left",
                padx=13,
                pady=7,
                font=("Microsoft YaHei UI", 9),
            )
            row.pack(fill="x", padx=6, pady=1)
        popup.show()

    def open_model_popup(self) -> None:
        self.close_popup()
        popup = _AnchoredPopup(self, self.model_button, width=360)
        self._popup = popup
        tk.Label(
            popup,
            text="Model",
            bg="#202224",
            fg="#858b90",
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", padx=14, pady=(10, 5))
        current_descriptor = resolve_model_descriptor(self.current_model)
        for key, descriptor in KNOWN_MODELS.items():
            active = descriptor == current_descriptor
            row = tk.Button(
                popup,
                text="{}  {}{}".format(
                    "●" if active else "  ",
                    descriptor.display_name,
                    "    ✓" if active else "",
                ),
                command=lambda selected=key: self.set_model(selected),
                bg="#343638" if active else "#202224",
                fg="#f3f4f4" if active else "#d6d9db",
                activebackground="#3b3e40",
                activeforeground="#ffffff",
                relief="flat",
                anchor="w",
                padx=13,
                pady=6,
                font=("Microsoft YaHei UI", 9),
            )
            row.pack(fill="x", padx=6, pady=1)

        tk.Frame(popup, bg="#45494c", height=1).pack(fill="x", padx=10, pady=7)
        tk.Label(
            popup,
            text="Effort",
            bg="#202224",
            fg="#858b90",
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", padx=14, pady=(0, 4))
        effort_row = tk.Frame(popup, bg="#202224")
        effort_row.pack(fill="x", padx=10)
        for value, label in _EFFORT_LABELS.items():
            active = value == self.current_effort
            tk.Button(
                effort_row,
                text=label,
                command=lambda selected=value: self.set_effort(selected),
                bg="#4a4d50" if active else "#292b2d",
                fg="#ffffff" if active else "#c7cbce",
                activebackground="#55595c",
                activeforeground="#ffffff",
                relief="flat",
                padx=6,
                pady=4,
                font=("Microsoft YaHei UI", 7),
            ).pack(side="left", padx=2)

        thinking_var = tk.BooleanVar(value=self.thinking_enabled)

        def _toggle_thinking() -> None:
            self.set_thinking(thinking_var.get())

        tk.Checkbutton(
            popup,
            text="Thinking",
            variable=thinking_var,
            command=_toggle_thinking,
            bg="#202224",
            fg="#d6d9db",
            selectcolor="#343638",
            activebackground="#202224",
            activeforeground="#ffffff",
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", padx=13, pady=(9, 4))
        tk.Button(
            popup,
            text="模型连接设置…",
            command=self._open_settings,
            bg="#202224",
            fg="#9bcce7",
            activebackground="#343638",
            activeforeground="#ffffff",
            relief="flat",
            anchor="w",
            padx=13,
            pady=7,
            font=("Microsoft YaHei UI", 9),
        ).pack(fill="x", padx=6, pady=(0, 7))
        popup.show()

    def _open_settings(self) -> None:
        self.close_popup()
        if self._on_open_settings:
            self._on_open_settings()

    def _refresh_labels(self) -> None:
        mode = AgentMode.parse(self.current_mode).value
        mode_label = _MODE_LABELS[mode]
        mode_icon = _MODE_ICONS[mode]
        descriptor = resolve_model_descriptor(self.current_model)
        effort_label = _EFFORT_LABELS[
            EffortLevel.parse(self.current_effort).value
        ]
        thinking_mark = " · Think" if self.thinking_enabled else ""
        self.mode_button.configure(text="{}  {}  ▾".format(mode_icon, mode_label))
        self.model_button.configure(
            text="{} · {}{}  ▾".format(
                descriptor.display_name,
                effort_label,
                thinking_mark,
            )
        )
