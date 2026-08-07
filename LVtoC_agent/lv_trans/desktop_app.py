"""Windows desktop conversation workspace for GLM and compatible LLMs."""

from __future__ import annotations

import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    canonical_provider_base_url,
    load_conversations,
    model_provider_preset,
    normalize_model_provider,
    persisted_tool_memory,
    remembered_subvi_paths,
    requests_remembered_subvi_collection,
    save_conversations,
    upsert_persisted_tool_memory,
)
from .common.logger import log_event, set_log_file
from .desktop_drop import TkFileDrop, discover_vi_files, merge_attachments
from .desktop_runtime import desktop_runtime_problem
from .desktop_tools import DesktopToolRegistry, extract_vi_paths


INK = "#13202b"
NAVY = "#0d1b26"
NAVY_LIGHT = "#162a38"
PAPER = "#f4f1ea"
WHITE = "#fffdf8"
CYAN = "#19b6c9"
CYAN_DARK = "#0a8fa2"
CORAL = "#f06a4f"
MUTED = "#6f797f"
LINE = "#d8d4cb"

VI_PERMISSION_ASK = "ask"
VI_PERMISSION_AUTO = "auto"
VI_PERMISSION_FULL = "full"
DEFAULT_VI_PERMISSION_MODE = VI_PERMISSION_ASK
VI_PERMISSION_OPTIONS = {
    VI_PERMISSION_ASK: (
        "请求批准",
        "每次读取新的本地 VI 前都向你确认",
        "✋",
    ),
    VI_PERMISSION_AUTO: (
        "替我审批",
        "Agent 的读取申请自动同意，不弹窗、不需你确认；每次放行都记录并展示",
        "⌁",
    ),
    VI_PERMISSION_FULL: (
        "完全访问权限",
        "Agent 自行读取本地 VI，无需申请；每次访问都记录并展示",
        "⚠",
    ),
}


def normalize_vi_permission_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    if mode in VI_PERMISSION_OPTIONS:
        return mode
    return DEFAULT_VI_PERMISSION_MODE


class ViPermissionDialog(tk.Toplevel):
    """Application-native approval and permission mode dialog."""

    def __init__(
        self,
        parent: tk.Misc,
        current_mode: str,
        pending_paths: Optional[List[str]] = None,
    ) -> None:
        super().__init__(parent)
        self.title("本地访问权限")
        self.configure(bg=WHITE)
        self.resizable(False, False)
        self.transient(parent)
        self.pending_paths = list(pending_paths or [])
        self.initial_mode = normalize_vi_permission_mode(current_mode)
        self.selected_mode = self.initial_mode
        self.result: Optional[Tuple[bool, str]] = None
        self.mode_buttons: Dict[str, tk.Button] = {}

        height = 610 if self.pending_paths else 485
        self.geometry("620x{}".format(height))
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _event: self._cancel())
        self.bind("<Return>", lambda _event: self._confirm())

        header = tk.Frame(self, bg=WHITE)
        header.pack(fill="x", padx=34, pady=(28, 12))
        tk.Label(
            header,
            text="LV AGENT ACCESS",
            bg=WHITE,
            fg=CORAL,
            font=("Consolas", 9, "bold"),
        ).pack(anchor="w")
        tk.Label(
            header,
            text=(
                "允许读取这些本地 VI？"
                if self.pending_paths
                else "如何批准 LV Agent 操作？"
            ),
            bg=WHITE,
            fg=INK,
            font=("Microsoft YaHei UI", 20, "bold"),
        ).pack(anchor="w", pady=(5, 0))
        tk.Label(
            header,
            text=(
                "选择本次操作的处理方式。权限设置仅保存在当前对话中。"
                if self.pending_paths
                else "为当前对话选择本地 VI 的访问策略。"
            ),
            bg=WHITE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(7, 0))

        if self.pending_paths:
            path_panel = tk.Frame(
                self,
                bg="#f7f5f0",
                highlightbackground=LINE,
                highlightthickness=1,
            )
            path_panel.pack(fill="x", padx=34, pady=(0, 15))
            shown = self.pending_paths[:4]
            path_text = "\n".join("• {}".format(path) for path in shown)
            if len(self.pending_paths) > len(shown):
                path_text += "\n• 另有 {} 个路径".format(
                    len(self.pending_paths) - len(shown)
                )
            tk.Label(
                path_panel,
                text=path_text,
                bg="#f7f5f0",
                fg=INK,
                justify="left",
                anchor="w",
                wraplength=525,
                font=("Consolas", 8),
                padx=14,
                pady=11,
            ).pack(fill="x")

        modes = tk.Frame(self, bg=WHITE)
        modes.pack(fill="x", padx=34)
        for mode, (_title, _description, _icon) in VI_PERMISSION_OPTIONS.items():
            button = tk.Button(
                modes,
                command=lambda selected=mode: self._select_mode(selected),
                bg=WHITE,
                fg=INK,
                activebackground="#eef7f8",
                activeforeground=INK,
                relief="flat",
                bd=0,
                highlightthickness=1,
                highlightbackground=LINE,
                anchor="w",
                justify="left",
                wraplength=500,
                font=("Microsoft YaHei UI", 10),
                padx=16,
                pady=10,
            )
            button.pack(fill="x", pady=(0, 8))
            self.mode_buttons[mode] = button
        self._render_modes()

        footer = tk.Frame(self, bg=WHITE)
        footer.pack(side="bottom", fill="x", padx=34, pady=(12, 25))
        tk.Button(
            footer,
            text="暂不允许" if self.pending_paths else "取消",
            command=self._cancel,
            bg=WHITE,
            fg=INK,
            activebackground="#ece9e2",
            relief="flat",
            highlightthickness=1,
            highlightbackground=LINE,
            font=("Microsoft YaHei UI", 9),
            padx=18,
            pady=8,
        ).pack(side="right")
        tk.Button(
            footer,
            text="允许并继续" if self.pending_paths else "保存权限设置",
            command=self._confirm,
            bg=CYAN,
            fg=NAVY,
            activebackground="#3ac8d7",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=18,
            pady=9,
        ).pack(side="right", padx=(0, 9))

        self.grab_set()
        self.after_idle(self._center_over_parent)

    def _center_over_parent(self) -> None:
        self.update_idletasks()
        parent = self.master
        x = parent.winfo_rootx() + max(
            0, (parent.winfo_width() - self.winfo_width()) // 2
        )
        y = parent.winfo_rooty() + max(
            0, (parent.winfo_height() - self.winfo_height()) // 2
        )
        self.geometry("+{}+{}".format(x, y))

    def _select_mode(self, mode: str) -> None:
        self.selected_mode = normalize_vi_permission_mode(mode)
        self._render_modes()

    def _render_modes(self) -> None:
        for mode, button in self.mode_buttons.items():
            title, description, icon = VI_PERMISSION_OPTIONS[mode]
            selected = mode == self.selected_mode
            recommended = "  ·  推荐" if mode == VI_PERMISSION_AUTO else ""
            button.configure(
                text="{}  {}{}\n     {}".format(
                    "✓" if selected else icon,
                    title,
                    recommended,
                    description,
                ),
                bg="#eef7f8" if selected else WHITE,
                fg=CYAN_DARK if selected else INK,
                highlightbackground=CYAN if selected else LINE,
            )

    def _confirm(self) -> None:
        self.result = (True, self.selected_mode)
        self.destroy()

    def _cancel(self) -> None:
        self.result = (False, self.initial_mode)
        self.destroy()

    def show(self) -> Tuple[bool, str]:
        self.wait_window()
        return self.result or (False, self.initial_mode)


class SettingsDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        settings: ModelSettings,
        on_save: Callable[[ModelSettings], None],
    ) -> None:
        super().__init__(parent)
        self.title("模型设置")
        self.configure(bg=WHITE)
        self.geometry("680x850")
        self.minsize(620, 760)
        self.transient(parent)
        self.grab_set()
        self.on_save = on_save
        self._base_url = settings.base_url
        self._api_protocol = settings.api_protocol

        self.provider = tk.StringVar(
            value=normalize_model_provider(
                settings.provider,
                settings.base_url,
            )
        )
        self.model = tk.StringVar(value=settings.model)
        # Never bind the decrypted runtime value to a Tk variable/widget.
        self.api_key = tk.StringVar(value="")
        self.timeout = tk.StringVar(value=str(settings.timeout_seconds))
        self.temperature = tk.StringVar(value=str(settings.temperature))
        self.max_output_tokens = tk.StringVar(value=str(settings.max_output_tokens))
        self.max_output_chars = tk.StringVar(value=str(settings.max_output_chars))
        self.max_input_chars = tk.StringVar(value=str(settings.max_input_chars))
        self.thinking_enabled = tk.BooleanVar(value=settings.thinking_enabled)
        self.show_thinking = tk.BooleanVar(value=settings.show_thinking)
        self._existing_api_key = settings.api_key

        head = tk.Frame(self, bg=WHITE)
        head.pack(fill="x", padx=32, pady=(28, 18))
        tk.Label(
            head,
            text="MODEL CONNECTION",
            bg=WHITE,
            fg=CORAL,
            font=("Consolas", 9, "bold"),
        ).pack(anchor="w")
        tk.Label(
            head,
            text="接入你的大模型",
            bg=WHITE,
            fg=INK,
            font=("Microsoft YaHei UI", 22, "bold"),
        ).pack(anchor="w", pady=(5, 0))
        tk.Label(
            head,
            text="选择模型提供商，LV Agent 会自动使用对应的官方服务地址。",
            bg=WHITE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 10),
        ).pack(anchor="w", pady=(7, 0))

        body = tk.Frame(self, bg=WHITE)
        body.pack(fill="both", expand=True, padx=32)

        self._label(body, "模型提供方")
        self.provider_select = ttk.Combobox(
            body,
            textvariable=self.provider,
            values=tuple(MODEL_PROVIDER_PRESETS),
            state="readonly",
            font=("Microsoft YaHei UI", 10),
        )
        self.provider_select.pack(fill="x", ipady=5, pady=(0, 6))
        self.provider_select.bind("<<ComboboxSelected>>", self._provider_changed)
        self.endpoint_note = tk.Label(
            body,
            text="服务地址由 LV Agent 内置管理，无需填写。",
            bg=WHITE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
        )
        self.endpoint_note.pack(anchor="w", pady=(0, 14))
        self._entry(body, "模型名称", self.model)

        self._label(body, "API Key（由 Windows 加密保存在本机，输入新值可替换）")
        key_row = tk.Frame(body, bg=WHITE)
        key_row.pack(fill="x", pady=(0, 14))
        self.key_entry = tk.Entry(
            key_row,
            textvariable=self.api_key,
            show="●",
            relief="solid",
            bd=1,
            font=("Consolas", 10),
        )
        self.key_entry.pack(side="left", fill="x", expand=True, ipady=8)
        self.key_status = tk.Label(
            key_row,
            text="已安全保存" if self._existing_api_key else "尚未配置",
            bg=WHITE,
            fg=CYAN_DARK if self._existing_api_key else MUTED,
            font=("Microsoft YaHei UI", 8),
        )
        self.key_status.pack(side="left", padx=(10, 0))
        tk.Button(
            key_row,
            text="清除",
            command=self._clear_key,
            bg=WHITE,
            fg=MUTED,
            relief="flat",
        ).pack(side="left", padx=(6, 0))

        numbers = tk.Frame(body, bg=WHITE)
        numbers.pack(fill="x", pady=(0, 14))
        left = tk.Frame(numbers, bg=WHITE)
        right = tk.Frame(numbers, bg=WHITE)
        left.pack(side="left", fill="x", expand=True, padx=(0, 7))
        right.pack(side="left", fill="x", expand=True, padx=(7, 0))
        self._entry(left, "超时（秒）", self.timeout, bottom=0)
        self._entry(right, "Temperature", self.temperature, bottom=0)

        limits = tk.Frame(body, bg=WHITE)
        limits.pack(fill="x", pady=(0, 14))
        limit_left = tk.Frame(limits, bg=WHITE)
        limit_right = tk.Frame(limits, bg=WHITE)
        limit_left.pack(side="left", fill="x", expand=True, padx=(0, 7))
        limit_right.pack(side="left", fill="x", expand=True, padx=(7, 0))
        self._entry(limit_left, "最大输出 Tokens", self.max_output_tokens, bottom=8)
        self._entry(limit_right, "输入字符预算", self.max_input_chars, bottom=8)
        self._entry(limit_left, "单次回答保存字符上限", self.max_output_chars, bottom=0)

        thinking_row = tk.Frame(body, bg=WHITE)
        thinking_row.pack(fill="x", pady=(0, 14))
        tk.Checkbutton(
            thinking_row,
            text="启用模型思考模式",
            variable=self.thinking_enabled,
            bg=WHITE,
            activebackground=WHITE,
            fg=INK,
        ).pack(side="left")
        tk.Checkbutton(
            thinking_row,
            text="在对话中显示 Think（默认隐藏）",
            variable=self.show_thinking,
            bg=WHITE,
            activebackground=WHITE,
            fg=INK,
        ).pack(side="left", padx=(18, 0))

        self._label(body, "Agent 系统提示词")
        self.prompt = ScrolledText(
            body,
            height=5,
            wrap="word",
            relief="solid",
            bd=1,
            font=("Microsoft YaHei UI", 9),
            padx=9,
            pady=8,
        )
        self.prompt.pack(fill="both", expand=True)
        self.prompt.insert("1.0", settings.system_prompt)

        footer = tk.Frame(self, bg=WHITE)
        footer.pack(fill="x", padx=32, pady=24)
        tk.Button(
            footer,
            text="取消",
            command=self.destroy,
            bg=WHITE,
            fg=INK,
            relief="solid",
            bd=1,
            padx=22,
            pady=9,
        ).pack(side="right")
        tk.Button(
            footer,
            text="保存并使用",
            command=self._save,
            bg=INK,
            fg="white",
            activebackground=NAVY_LIGHT,
            activeforeground="white",
            relief="flat",
            padx=22,
            pady=10,
        ).pack(side="right", padx=(0, 10))

    @staticmethod
    def _label(parent: tk.Misc, text: str) -> None:
        tk.Label(
            parent,
            text=text,
            bg=WHITE,
            fg=INK,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 6))

    def _entry(
        self,
        parent: tk.Misc,
        label: str,
        variable: tk.StringVar,
        bottom: int = 14,
    ) -> tk.Entry:
        self._label(parent, label)
        entry = tk.Entry(
            parent,
            textvariable=variable,
            relief="solid",
            bd=1,
            font=("Microsoft YaHei UI", 10),
        )
        entry.pack(fill="x", ipady=8, pady=(0, bottom))
        return entry

    def _provider_changed(self, _event: object = None) -> None:
        preset = model_provider_preset(self.provider.get())
        self.provider.set(preset.name)
        self.model.set(preset.default_model)
        # Switching away from GLM Coding Plan drops the coding endpoint.
        self._base_url = canonical_provider_base_url(preset.name, self._base_url)

    def _clear_key(self) -> None:
        self._existing_api_key = ""
        self.api_key.set("")
        self.key_status.configure(text="保存后清除", fg=CORAL)

    def _save(self) -> None:
        try:
            timeout = max(1, int(self.timeout.get()))
            temperature = float(self.temperature.get())
            max_output_tokens = max(256, int(self.max_output_tokens.get()))
            max_output_chars = max(1000, int(self.max_output_chars.get()))
            max_input_chars = max(4000, int(self.max_input_chars.get()))
        except ValueError:
            messagebox.showerror(
                "配置错误",
                "超时和预算必须为整数，Temperature 必须为数字。",
                parent=self,
            )
            return
        if not self.model.get().strip():
            messagebox.showerror("配置错误", "请填写模型名称。", parent=self)
            return
        preset = model_provider_preset(self.provider.get(), self._base_url)
        settings = ModelSettings(
            provider=preset.name,
            base_url=canonical_provider_base_url(preset.name, self._base_url),
            model=self.model.get().strip(),
            api_key=self.api_key.get().strip() or self._existing_api_key,
            api_protocol=self._api_protocol,
            timeout_seconds=timeout,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            max_output_chars=max_output_chars,
            max_input_chars=max_input_chars,
            thinking_enabled=bool(self.thinking_enabled.get()),
            show_thinking=bool(self.show_thinking.get()),
            system_prompt=self.prompt.get("1.0", "end-1c").strip(),
        )
        try:
            settings.save_local()
        except (OSError, RuntimeError) as exc:
            messagebox.showerror(
                "保存失败",
                "API Key 无法使用 Windows 用户级加密写入本地配置：{}".format(exc),
                parent=self,
            )
            return
        self.on_save(settings)
        self.destroy()


class RenameDialog(tk.Toplevel):
    """Inline rename dialog; follows the ViPermissionDialog/SettingsDialog pattern."""

    def __init__(self, parent: tk.Misc, current_title: str) -> None:
        super().__init__(parent)
        self.title("重命名对话")
        self.configure(bg=WHITE)
        self.resizable(False, False)
        self.transient(parent)
        self.result: Optional[str] = None
        self.geometry("440x170")
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _event: self._cancel())
        self.bind("<Return>", lambda _event: self._confirm())

        header = tk.Frame(self, bg=WHITE)
        header.pack(fill="x", padx=30, pady=(24, 10))
        tk.Label(
            header,
            text="RENAME",
            bg=WHITE,
            fg=CORAL,
            font=("Consolas", 9, "bold"),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="对话标题",
            bg=WHITE,
            fg=INK,
            font=("Microsoft YaHei UI", 16, "bold"),
        ).pack(anchor="w", pady=(4, 0))

        self.entry = tk.Entry(
            self,
            bg=WHITE,
            fg=INK,
            relief="solid",
            bd=1,
            highlightthickness=1,
            highlightbackground=LINE,
            highlightcolor=CYAN,
            insertbackground=INK,
            font=("Microsoft YaHei UI", 11),
        )
        self.entry.pack(fill="x", padx=30, pady=(0, 14))
        self.entry.insert(0, current_title)
        self.entry.select_range(0, "end")
        self.entry.focus_set()

        footer = tk.Frame(self, bg=WHITE)
        footer.pack(side="bottom", fill="x", padx=30, pady=(0, 22))
        tk.Button(
            footer,
            text="取消",
            command=self._cancel,
            bg=WHITE,
            fg=INK,
            activebackground="#ece9e2",
            relief="flat",
            highlightthickness=1,
            highlightbackground=LINE,
            font=("Microsoft YaHei UI", 9),
            padx=16,
            pady=8,
        ).pack(side="right")
        tk.Button(
            footer,
            text="保存",
            command=self._confirm,
            bg=CYAN,
            fg=NAVY,
            activebackground="#3ac8d7",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=18,
            pady=9,
        ).pack(side="right", padx=(0, 9))

        self.grab_set()
        self.after_idle(self._center_over_parent)

    def _center_over_parent(self) -> None:
        self.update_idletasks()
        parent = self.master
        x = parent.winfo_rootx() + max(
            0, (parent.winfo_width() - self.winfo_width()) // 2
        )
        y = parent.winfo_rooty() + max(
            0, (parent.winfo_height() - self.winfo_height()) // 2
        )
        self.geometry("+{}+{}".format(x, y))

    def _confirm(self) -> None:
        value = self.entry.get().strip()
        # Empty input falls back to None so the caller leaves the title untouched.
        self.result = value or None
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class LVAgentDesktop:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("LV Agent · 大模型工作台")
        self.root.configure(bg=PAPER)
        self.root.geometry("1180x780")
        self.root.minsize(940, 640)

        self.settings = ModelSettings.load()
        self.tool_registry = DesktopToolRegistry()
        # No console in the packaged app: without a file sink, access grants and
        # the last event before a hang are both lost.
        set_log_file(
            self.tool_registry.output_root
            / "logs"
            / "lv_agent_{}.log".format(time.strftime("%Y%m%d"))
        )
        log_event("LV Agent 启动，模型={}".format(self.settings.model))
        self.conversations: List[Dict[str, object]] = load_conversations()
        self.active_id: Optional[str] = None
        self.attachments: List[Path] = []
        self.vi_folders: List[Dict[str, object]] = []
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False
        self.stream_buffer = ""
        self.reasoning_buffer = ""
        self.thinking_activity_notified = False
        self.sending_conversation_id: Optional[str] = None
        self.file_drop: Optional[TkFileDrop] = None
        self.request_client: Optional[CompatibleChatClient] = None
        # 侧边栏当前生成行的脉冲指示（与全局 busy 生命周期一致）
        self._pulse_after_id: Optional[str] = None
        self._pulse_phase = 0
        self._pulse_glyphs = ("●  ", "◉  ", "○  ")

        self._build_ui()
        self.file_drop = TkFileDrop(self.root, self._handle_dropped_files)
        self.drop_hint.configure(
            text=(
                "可将 VI/文本文件直接拖入窗口"
                if self.file_drop.enabled
                else "点击左侧按钮选择 VI/文本文件"
            )
        )
        if not self.conversations:
            self._new_conversation()
        else:
            self.active_id = str(self.conversations[0]["id"])
            self._refresh_conversation_list()
            self._render_active()
        self._update_model_status()
        self.root.after(80, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        if not self.settings.api_key:
            self.root.after(250, self._open_settings)

    def _build_ui(self) -> None:
        self.sidebar = tk.Frame(self.root, bg=NAVY, width=270)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)

        brand = tk.Frame(self.sidebar, bg=NAVY)
        brand.pack(fill="x", padx=20, pady=(24, 22))
        tk.Label(
            brand,
            text="LV",
            bg=CYAN,
            fg=NAVY,
            width=3,
            height=1,
            font=("Georgia", 16, "bold"),
        ).pack(side="left", ipady=7)
        brand_text = tk.Frame(brand, bg=NAVY)
        brand_text.pack(side="left", padx=(11, 0))
        tk.Label(brand_text, text="LV Agent", bg=NAVY, fg="white", font=("Georgia", 18, "bold")).pack(anchor="w")
        tk.Label(brand_text, text="大模型工作台", bg=NAVY, fg="#7e8e98", font=("Microsoft YaHei UI", 8)).pack(anchor="w")

        self.new_button = tk.Button(
            self.sidebar,
            text="＋  新建对话",
            command=self._new_conversation,
            bg=CYAN,
            fg=NAVY,
            activebackground="#3ac8d7",
            relief="flat",
            font=("Microsoft YaHei UI", 10, "bold"),
            pady=11,
        )
        self.new_button.pack(fill="x", padx=20, pady=(0, 22))
        tk.Label(self.sidebar, text="最近对话", bg=NAVY, fg="#6d7c86", font=("Microsoft YaHei UI", 8, "bold")).pack(anchor="w", padx=24, pady=(0, 7))

        self.conversation_list = tk.Listbox(
            self.sidebar,
            bg=NAVY,
            fg="#eaf0f2",
            selectbackground=NAVY_LIGHT,
            selectforeground="white",
            highlightthickness=0,
            bd=0,
            font=("Microsoft YaHei UI", 10),
            activestyle="none",
        )
        self.conversation_list.pack(fill="both", expand=True, padx=12)
        self.conversation_list.bind("<<ListboxSelect>>", self._select_conversation)
        self.conversation_list.bind("<Button-3>", self._open_conversation_menu)
        self.conversation_list.bind("<Double-Button-1>", self._rename_conversation)
        self.conversation_menu = tk.Menu(self.root, tearoff=False)
        self.conversation_menu.add_command(
            label="重命名",
            command=self._rename_conversation,
        )
        self.conversation_menu.add_separator()
        self.conversation_menu.add_command(
            label="删除对话",
            command=self._delete_conversation,
        )

        delete_button = tk.Button(
            self.sidebar,
            text="删除当前对话",
            command=self._delete_conversation,
            bg=NAVY,
            fg="#8d9aa2",
            activebackground=NAVY_LIGHT,
            activeforeground="white",
            relief="flat",
            font=("Microsoft YaHei UI", 8),
        )
        delete_button.pack(fill="x", padx=20, pady=7)

        status_frame = tk.Frame(self.sidebar, bg=NAVY)
        status_frame.pack(fill="x", padx=20, pady=(5, 20))
        self.status_dot = tk.Label(status_frame, text="●", bg=NAVY, fg="#7f8c93", font=("Arial", 9))
        self.status_dot.pack(side="left")
        self.status_label = tk.Label(status_frame, text="", bg=NAVY, fg="#c5d0d5", font=("Microsoft YaHei UI", 8), anchor="w")
        self.status_label.pack(side="left", fill="x", expand=True, padx=6)
        self.settings_button = tk.Button(
            status_frame,
            text="⚙",
            command=self._open_settings,
            bg=NAVY_LIGHT,
            fg="white",
            activebackground="#234151",
            relief="flat",
            width=3,
        )
        self.settings_button.pack(side="right")
        # 模型思考期（工具完成后到首字前的静默期）的 loading 指示；默认隐藏，按需 pack。
        self.thinking_bar = ttk.Progressbar(
            status_frame, mode="indeterminate", length=70, maximum=100
        )
        self._thinking_active = False

        self.main = tk.Frame(self.root, bg=PAPER)
        self.main.pack(side="left", fill="both", expand=True)
        header = tk.Frame(self.main, bg=PAPER, height=68, highlightbackground=LINE, highlightthickness=1)
        header.pack(fill="x")
        header.pack_propagate(False)
        self.title_label = tk.Label(header, text="新对话", bg=PAPER, fg=INK, font=("Microsoft YaHei UI", 11, "bold"))
        self.title_label.pack(side="left", padx=30)
        self.title_label.configure(cursor="hand2")
        self.title_label.bind("<Button-1>", lambda _event: self._rename_conversation())
        self.model_label = tk.Label(header, text="", bg=WHITE, fg=INK, relief="solid", bd=1, font=("Consolas", 9), padx=12, pady=7)
        self.model_label.pack(side="right", padx=30)

        self.chat = ScrolledText(
            self.main,
            bg=PAPER,
            fg=INK,
            insertbackground=INK,
            relief="flat",
            bd=0,
            wrap="word",
            padx=48,
            pady=28,
            font=("Microsoft YaHei UI", 10),
            state="disabled",
        )
        self.chat.pack(fill="both", expand=True)
        self.chat.tag_configure("assistant_head", foreground=CYAN_DARK, font=("Microsoft YaHei UI", 9, "bold"), spacing1=12)
        self.chat.tag_configure("user_head", foreground=CORAL, font=("Microsoft YaHei UI", 9, "bold"), spacing1=12)
        self.chat.tag_configure("body", foreground=INK, font=("Microsoft YaHei UI", 10), lmargin1=4, lmargin2=4, spacing3=10)
        self.chat.tag_configure("code", foreground="#dce9eb", background="#102531", font=("Consolas", 9), lmargin1=12, lmargin2=12, rmargin=12, spacing1=5, spacing3=8)
        self.chat.tag_configure("error", foreground="#9b3522", font=("Microsoft YaHei UI", 10), spacing3=10)
        self.chat.tag_configure("tool", foreground=CYAN_DARK, font=("Microsoft YaHei UI", 9), lmargin1=4, lmargin2=4, spacing3=5)
        self.chat.tag_configure("thinking_head", foreground="#7c62a3", font=("Microsoft YaHei UI", 8, "bold"), spacing1=6)
        self.chat.tag_configure("thinking", foreground="#756b82", font=("Microsoft YaHei UI", 9), lmargin1=12, lmargin2=12, spacing3=7)
        self.chat.tag_configure("empty_title", foreground=INK, font=("Microsoft YaHei UI", 25, "bold"), justify="center", spacing1=80, spacing3=12)
        self.chat.tag_configure("empty_body", foreground=MUTED, font=("Microsoft YaHei UI", 10), justify="center", spacing3=20)

        composer_wrap = tk.Frame(self.main, bg=PAPER)
        composer_wrap.pack(fill="x", padx=34, pady=(7, 18))
        # A fixed-height horizontal strip prevents many attachment chips from
        # growing vertically and pushing the composer actions off-screen.
        self.attachment_host = tk.Frame(
            composer_wrap,
            bg=PAPER,
            height=48,
        )
        self.attachment_host.pack(fill="x")
        self.attachment_host.pack_propagate(False)
        self.attachment_canvas = tk.Canvas(
            self.attachment_host,
            bg=PAPER,
            height=34,
            highlightthickness=0,
            bd=0,
        )
        self.attachment_scroll = ttk.Scrollbar(
            self.attachment_host,
            orient="horizontal",
            command=self.attachment_canvas.xview,
        )
        self.attachment_canvas.configure(
            xscrollcommand=self.attachment_scroll.set,
        )
        self.attachment_canvas.pack(fill="both", expand=True)
        self.attachment_scroll.pack(fill="x")
        self.attachment_bar = tk.Frame(self.attachment_canvas, bg=PAPER)
        self._attachment_window = self.attachment_canvas.create_window(
            (0, 0),
            window=self.attachment_bar,
            anchor="nw",
        )
        self.attachment_bar.bind(
            "<Configure>",
            lambda _event: self.attachment_canvas.configure(
                scrollregion=self.attachment_canvas.bbox("all")
            ),
        )
        composer = tk.Frame(composer_wrap, bg=WHITE, highlightbackground="#9aa1a1", highlightthickness=1)
        composer.pack(fill="x", pady=(4, 0))
        self.input = tk.Text(
            composer,
            height=4,
            wrap="word",
            relief="flat",
            bd=0,
            bg=WHITE,
            fg=INK,
            insertbackground=INK,
            font=("Microsoft YaHei UI", 10),
            padx=14,
            pady=11,
        )
        self.input.pack(fill="x")
        self.input.bind("<Return>", self._on_enter)
        self.actions = tk.Frame(composer, bg=WHITE)
        self.actions.pack(fill="x", padx=10, pady=(0, 9))
        actions = self.actions
        self.attach_button = tk.Button(actions, text="＋ 添加文件", command=self._attach_files, bg=WHITE, fg=INK, relief="flat", font=("Microsoft YaHei UI", 8))
        self.attach_button.pack(side="left")
        self.folder_button = tk.Button(actions, text="▣ 选择文件夹", command=self._select_vi_folder, bg=WHITE, fg=INK, relief="flat", font=("Microsoft YaHei UI", 8))
        self.folder_button.pack(side="left", padx=(4, 0))
        self.drop_hint = tk.Label(actions, text="", bg=WHITE, fg="#90999d", font=("Microsoft YaHei UI", 8))
        self.drop_hint.pack(side="left", padx=12)
        tk.Label(actions, text="Enter 发送 · Shift + Enter 换行", bg=WHITE, fg="#90999d", font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.send_button = tk.Button(actions, text="发送 ↑", command=self._send, bg=CYAN, fg=NAVY, activebackground="#3ac8d7", relief="flat", font=("Microsoft YaHei UI", 9, "bold"), padx=17, pady=7)
        self.send_button.pack(side="right")
        self.permission_button = tk.Button(
            actions,
            text="",
            command=self._open_vi_permission_settings,
            bg=WHITE,
            fg=MUTED,
            activebackground="#eef7f8",
            activeforeground=CYAN_DARK,
            relief="flat",
            highlightthickness=1,
            highlightbackground=LINE,
            font=("Microsoft YaHei UI", 8),
            padx=10,
            pady=6,
        )
        self.permission_button.pack(side="right", padx=(0, 8))
        self.stop_button = tk.Button(actions, text="停止 ■", command=self._stop, bg=CORAL, fg=NAVY, relief="flat", font=("Microsoft YaHei UI", 9, "bold"), padx=17, pady=7)

    def _active(self) -> Optional[Dict[str, object]]:
        return next((item for item in self.conversations if str(item.get("id")) == self.active_id), None)

    def _new_conversation(self) -> None:
        if self.busy:
            return
        conversation: Dict[str, object] = {
            "id": uuid.uuid4().hex,
            "title": "新对话",
            "updated_at": time.time(),
            "messages": [],
            "approved_vi_paths": [],
            "approved_vi_folders": [],
            "vi_permission_mode": DEFAULT_VI_PERMISSION_MODE,
        }
        self.conversations.insert(0, conversation)
        self.active_id = str(conversation["id"])
        self._persist()
        self._refresh_conversation_list()
        self._render_active()
        self.input.focus_set()

    def _delete_conversation(self) -> None:
        if self.busy or not self.active_id:
            return
        self.conversations = [item for item in self.conversations if str(item.get("id")) != self.active_id]
        if not self.conversations:
            self._new_conversation()
            return
        self.active_id = str(self.conversations[0]["id"])
        self._persist()
        self._refresh_conversation_list()
        self._render_active()

    def _rename_conversation(self, _event: object = None) -> None:
        if self.busy:
            return
        conversation = self._active()
        if conversation is None:
            return
        old = str(conversation.get("title", "新对话"))
        dialog = RenameDialog(self.root, old)
        self.root.wait_window(dialog)
        new_title = dialog.result
        if not new_title or new_title == old:
            return
        conversation["title"] = new_title
        conversation["renamed"] = True
        conversation["updated_at"] = time.time()
        self._persist()
        self._refresh_conversation_list()
        self._render_active()

    def _refresh_conversation_list(self) -> None:
        self.conversation_list.delete(0, "end")
        selected = 0
        for index, conversation in enumerate(self.conversations):
            self.conversation_list.insert("end", "  " + str(conversation.get("title", "新对话")))
            if str(conversation.get("id")) == self.active_id:
                selected = index
        if self.conversations:
            self.conversation_list.selection_set(selected)
            self.conversation_list.activate(selected)

    def _select_conversation(self, _event: object = None) -> None:
        if self.busy:
            return
        selection = self.conversation_list.curselection()
        if selection:
            self.active_id = str(self.conversations[selection[0]]["id"])
            self._render_active()

    def _open_conversation_menu(self, event: tk.Event) -> str:
        if self.busy or self.conversation_list.size() == 0:
            return "break"
        index = self.conversation_list.nearest(event.y)
        self.conversation_list.selection_clear(0, "end")
        self.conversation_list.selection_set(index)
        self.conversation_list.activate(index)
        self.active_id = str(self.conversations[index]["id"])
        self._render_active()
        try:
            self.conversation_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.conversation_menu.grab_release()
        return "break"

    def _insert_content(self, content: str, error: bool = False) -> None:
        if error:
            self.chat.insert("end", content + "\n", "error")
            return
        blocks = content.split("```")
        for index, block in enumerate(blocks):
            if index % 2:
                lines = block.split("\n", 1)
                code = lines[1] if len(lines) > 1 else block
                self.chat.insert("end", code.strip() + "\n", "code")
            else:
                self.chat.insert("end", block, "body")
        self.chat.insert("end", "\n", "body")

    def _render_active(self) -> None:
        conversation = self._active()
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        if not conversation:
            self._update_permission_button()
            self.chat.configure(state="disabled")
            return
        self.title_label.configure(text=str(conversation.get("title", "新对话")))
        self._update_permission_button()
        messages = conversation.get("messages", [])
        if not isinstance(messages, list) or not messages:
            self.chat.insert("end", "把复杂的 VI，变成清晰的代码\n", "empty_title")
            self.chat.insert("end", "默认连接 GLM，也可切换到其他兼容模型。\n输入或添加本地 VI，Agent 会调用真实提取与转换工具。", "empty_body")
        else:
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if message.get("hidden") or message.get("kind") == "tool_memory":
                    continue
                role = message.get("role")
                self.chat.insert("end", "你\n" if role == "user" else "LV Agent\n", "user_head" if role == "user" else "assistant_head")
                reasoning = str(message.get("reasoning", ""))
                if role == "assistant" and self.settings.show_thinking and reasoning:
                    self.chat.insert("end", "Think\n", "thinking_head")
                    self.chat.insert("end", reasoning + "\n", "thinking")
                self._insert_content(str(message.get("content", "")), bool(message.get("error")))
        self.chat.configure(state="disabled")
        self.chat.see("end")

    def _attach_files(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="选择 LabVIEW VI、文本或代码文件",
            filetypes=[
                ("LabVIEW VI", "*.vi"),
                ("文本与代码", "*.txt *.md *.json *.py *.c *.h *.hpp *.xml"),
                ("所有文件", "*.*"),
            ],
        )
        self._add_attachments([Path(raw) for raw in paths])

    def _handle_dropped_files(self, paths: List[Path]) -> None:
        if self.busy:
            return
        folders = [path for path in paths if path.is_dir()]
        files = [path for path in paths if not path.is_dir()]
        self._add_attachments(files)
        for folder in folders:
            self._add_vi_folder(folder)
        self.input.focus_set()

    def _select_vi_folder(self) -> None:
        raw = filedialog.askdirectory(
            parent=self.root,
            title="选择包含 LabVIEW VI 的文件夹",
            mustexist=True,
        )
        if raw:
            self._add_vi_folder(Path(raw))

    def _add_vi_folder(self, folder: Path) -> None:
        resolved = folder.resolve()
        vi_files = discover_vi_files(resolved, recursive=True)
        if not vi_files:
            messagebox.showinfo(
                "未发现 VI",
                "所选文件夹及其子文件夹中没有 .vi 文件。",
                parent=self.root,
            )
            return
        if len(vi_files) > 50 and not messagebox.askyesno(
            "确认批量解析",
            "递归发现 {} 个 VI。真实解析可能耗时较长，是否仍添加整个文件夹？".format(
                len(vi_files)
            ),
            parent=self.root,
        ):
            return
        key = str(resolved).lower()
        if any(str(item.get("path", "")).lower() == key for item in self.vi_folders):
            return
        self.vi_folders.append(
            {
                "path": resolved,
                "count": len(vi_files),
            }
        )
        self._render_attachments()

    def _add_attachments(self, paths: List[Path]) -> None:
        self.attachments = merge_attachments(self.attachments, paths)
        self._render_attachments()

    def _remove_attachment(self, path: Path) -> None:
        self.attachments = [item for item in self.attachments if item != path]
        self._render_attachments()

    def _remove_vi_folder(self, folder: Path) -> None:
        self.vi_folders = [
            item for item in self.vi_folders if Path(str(item.get("path"))) != folder
        ]
        self._render_attachments()

    def _render_attachments(self) -> None:
        for child in self.attachment_bar.winfo_children():
            child.destroy()
        for path in self.attachments:
            chip = tk.Frame(
                self.attachment_bar,
                bg="#dcecef",
                highlightbackground="#9fc9cf",
                highlightthickness=1,
            )
            chip.pack(side="left", padx=(0, 7), pady=(0, 4))
            tk.Label(
                chip,
                text=path.name,
                bg="#dcecef",
                fg=INK,
                font=("Microsoft YaHei UI", 8),
                padx=7,
                pady=4,
            ).pack(side="left")
            tk.Button(
                chip,
                text="×",
                command=lambda selected=path: self._remove_attachment(selected),
                bg="#dcecef",
                fg="#6f797f",
                activebackground="#f3c9c0",
                activeforeground="#8f2f1f",
                relief="flat",
                bd=0,
                padx=5,
                pady=2,
            ).pack(side="left")
        for item in self.vi_folders:
            folder = Path(str(item.get("path")))
            count = int(item.get("count", 0))
            chip = tk.Frame(
                self.attachment_bar,
                bg="#e7e1f3",
                highlightbackground="#b9a9d3",
                highlightthickness=1,
            )
            chip.pack(side="left", padx=(0, 7), pady=(0, 4))
            tk.Label(
                chip,
                text="📁 {}（{} 个 VI）".format(folder.name, count),
                bg="#e7e1f3",
                fg=INK,
                font=("Microsoft YaHei UI", 8),
                padx=7,
                pady=4,
            ).pack(side="left")
            tk.Button(
                chip,
                text="×",
                command=lambda selected=folder: self._remove_vi_folder(selected),
                bg="#e7e1f3",
                fg="#6f797f",
                activebackground="#f3c9c0",
                activeforeground="#8f2f1f",
                relief="flat",
                bd=0,
                padx=5,
                pady=2,
            ).pack(side="left")
        self.attachment_canvas.update_idletasks()
        self.attachment_canvas.configure(
            scrollregion=self.attachment_canvas.bbox("all"),
        )
        self.attachment_canvas.xview_moveto(
            1.0 if (self.attachments or self.vi_folders) else 0.0
        )

    def _on_enter(self, event: tk.Event) -> Optional[str]:
        if event.state & 0x0001:
            return None
        self._send()
        return "break"

    def _prepare_vi_access_approvals(
        self,
        conversation: Dict[str, object],
        text: str,
        selected_vi_paths: List[Path],
        selected_vi_folders: List[Path],
    ) -> List[str]:
        """Apply the conversation policy to newly referenced VI paths."""

        approved_paths = [
            str(Path(value).resolve())
            for value in conversation.get("approved_vi_paths", [])
            if str(value).strip()
        ]
        approved_folders = [
            str(Path(value).resolve())
            for value in conversation.get("approved_vi_folders", [])
            if str(value).strip()
        ]

        def add_unique(values: List[str], raw_values: List[Path]) -> None:
            keys = {value.casefold() for value in values}
            for raw in raw_values:
                value = str(Path(raw).resolve())
                key = value.casefold()
                if key not in keys:
                    keys.add(key)
                    values.append(value)

        # Picking or dropping a file/folder is already an explicit user action.
        add_unique(approved_paths, selected_vi_paths)
        add_unique(approved_folders, selected_vi_folders)

        messages = conversation.get("messages", [])
        history = messages if isinstance(messages, list) else []
        candidates = approval_candidate_vi_paths(text, history)
        approved_keys = {value.casefold() for value in approved_paths}
        pending: List[str] = []
        for raw in candidates:
            value = str(Path(raw).resolve())
            if value.casefold() not in approved_keys:
                pending.append(value)

        mode = normalize_vi_permission_mode(
            conversation.get("vi_permission_mode")
        )
        conversation["vi_permission_mode"] = mode
        explicit_keys = {
            str(Path(raw).resolve()).casefold()
            for raw in extract_vi_paths(text)
        }
        if requests_remembered_subvi_collection(text):
            explicit_keys.update(path.casefold() for path in pending)
        # "替我审批" is the elevated mode: a subVI found inside a VI the user
        # already had parsed is covered by that decision and is read-only, so it
        # no longer prompts.  Narrower than 完全访问权限 by construction — this
        # admits only user-named paths and discovered dependencies, never a path
        # of some other provenance.
        dependency_keys = {
            str(Path(raw).resolve()).casefold()
            for raw in remembered_subvi_paths(history)
        }
        automatic: List[str] = []
        approval_required = list(pending)
        if mode == VI_PERMISSION_FULL:
            automatic = list(pending)
            approval_required = []
        elif mode == VI_PERMISSION_AUTO:
            auto_keys = explicit_keys | dependency_keys
            automatic = [
                path for path in pending if path.casefold() in auto_keys
            ]
            approval_required = [
                path for path in pending if path.casefold() not in auto_keys
            ]
        if automatic:
            add_unique(approved_paths, [Path(path) for path in automatic])

        denied: List[str] = []
        if approval_required:
            granted, selected_mode = self._request_vi_access_approval(
                approval_required,
                mode,
            )
            mode = normalize_vi_permission_mode(selected_mode)
            conversation["vi_permission_mode"] = mode
            if granted:
                add_unique(
                    approved_paths,
                    [Path(path) for path in approval_required],
                )
            else:
                denied = approval_required
        conversation["approved_vi_paths"] = approved_paths
        conversation["approved_vi_folders"] = approved_folders
        if getattr(self, "permission_button", None) is not None:
            self._update_permission_button()
        return denied

    def _request_vi_access_approval(
        self,
        pending_paths: List[str],
        current_mode: str,
    ) -> Tuple[bool, str]:
        dialog = ViPermissionDialog(
            self.root,
            current_mode=current_mode,
            pending_paths=pending_paths,
        )
        return dialog.show()

    def _open_vi_permission_settings(self) -> None:
        if self.busy:
            return
        conversation = self._active()
        if not conversation:
            return
        current_mode = normalize_vi_permission_mode(
            conversation.get("vi_permission_mode")
        )
        confirmed, selected_mode = ViPermissionDialog(
            self.root,
            current_mode=current_mode,
        ).show()
        if not confirmed:
            return
        conversation["vi_permission_mode"] = normalize_vi_permission_mode(
            selected_mode
        )
        conversation["updated_at"] = time.time()
        self._persist()
        self._update_permission_button()

    def _update_permission_button(self) -> None:
        button = getattr(self, "permission_button", None)
        if button is None:
            return
        conversation = self._active()
        mode = normalize_vi_permission_mode(
            conversation.get("vi_permission_mode") if conversation else None
        )
        title, _description, icon = VI_PERMISSION_OPTIONS[mode]
        button.configure(
            text="{}  {}  ▾".format(icon, title),
            fg=CORAL if mode == VI_PERMISSION_FULL else MUTED,
            state="normal" if conversation and not self.busy else "disabled",
        )

    def _send(self) -> None:
        if self.busy:
            return
        conversation = self._active()
        if not conversation:
            return
        text = self.input.get("1.0", "end-1c").strip()
        selected_vi_paths = [
            path.resolve()
            for path in self.attachments
            if path.suffix.lower() == ".vi"
        ]
        selected_vi_folders = [
            Path(str(item.get("path"))).resolve()
            for item in self.vi_folders
        ]
        denied_paths = self._prepare_vi_access_approvals(
            conversation, text, selected_vi_paths, selected_vi_folders
        )
        file_blocks = []
        text_file_count = sum(
            1 for path in self.attachments if path.suffix.lower() != ".vi"
        )
        file_char_limit = max(
            2000,
            min(
                12000,
                int(self.settings.max_input_chars) // max(2, text_file_count + 1),
            ),
        )
        for path in self.attachments:
            if path.suffix.lower() == ".vi":
                file_blocks.append(
                    "\n\n本地 VI 路径：`{}`\n请使用本地工具读取该 VI。".format(path.resolve())
                )
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(content) > file_char_limit:
                marker = (
                    "\n...[附件中间内容已压缩；原文件仍保留在本地路径]...\n"
                )
                remaining = max(200, file_char_limit - len(marker))
                head = remaining // 2
                content = (
                    content[:head]
                    + marker
                    + content[-(remaining - head):]
                )
            file_blocks.append("\n\n文件：{}\n```\n{}\n```".format(path.name, content))
        for item in self.vi_folders:
            folder = Path(str(item.get("path"))).resolve()
            count = int(item.get("count", 0))
            file_blocks.append(
                "\n\n本地 VI 文件夹：`{}`\n"
                "递归发现 {} 个 VI。请使用本地批量工具解析该文件夹中的全部 VI。".format(
                    folder,
                    count,
                )
            )
        text += "".join(file_blocks)
        if denied_paths:
            text += (
                "\n\n[本地访问审批结果：用户未授权桌面宿主读取以下路径：\n{}\n"
                "不得调用本地工具或声称已读取这些文件。]"
            ).format("\n".join(denied_paths))
        if not text:
            return
        if not self.settings.api_key:
            self._open_settings()
            return

        messages = conversation.setdefault("messages", [])
        assert isinstance(messages, list)
        messages.append({"role": "user", "content": text})
        if str(conversation.get("title")) == "新对话" and not conversation.get("renamed"):
            conversation["title"] = text.replace("\n", " ")[:24]
        conversation["updated_at"] = time.time()
        self.input.delete("1.0", "end")
        self.attachments = []
        self.vi_folders = []
        self._render_attachments()
        self._persist()
        self._refresh_conversation_list()
        self._render_active()
        self.tool_registry.set_user_approved_paths(
            conversation.get("approved_vi_paths", []),
            conversation.get("approved_vi_folders", []),
        )
        self.tool_registry.set_permission_mode(
            normalize_vi_permission_mode(conversation.get("vi_permission_mode"))
        )

        self.busy = True
        self.stream_buffer = ""
        self.reasoning_buffer = ""
        self.thinking_activity_notified = False
        self.sending_conversation_id = self.active_id
        self.stop_event = threading.Event()
        self._set_busy_ui(True)
        self.chat.configure(state="normal")
        self.chat.insert("end", "LV Agent · {}\n".format(self.settings.model), "assistant_head")
        self.chat.configure(state="disabled")
        self.chat.see("end")
        history = []
        for item in messages:
            if not isinstance(item, dict):
                continue
            record = {
                "role": str(item.get("role")),
                "content": str(item.get("content", "")),
            }
            if item.get("kind") == "tool_memory":
                for key in (
                    "kind",
                    "memory_key",
                    "tool_name",
                    "local_path",
                    "target",
                    "ok",
                    "subvi_paths",
                    "degraded",
                ):
                    record[key] = item.get(key)
            history.append(record)
        threading.Thread(target=self._request_worker, args=(history,), daemon=True).start()
        # 进入第一轮模型调用前先亮起思考指示，避免到首字之间的静默被误认为死机。
        self.events.put(("model_thinking", True))

    def _request_worker(self, history: List[Dict[str, object]]) -> None:
        client: Optional[CompatibleChatClient] = None
        try:
            client = CompatibleChatClient(self.settings)
            self.request_client = client
            for chunk in client.agent_stream(
                history,
                self.stop_event,
                self.tool_registry,
                on_tool=self._queue_tool_event,
                on_reasoning=self._queue_reasoning_event,
            ):
                self.events.put(("chunk", chunk))
            self.events.put(("done", None))
        except Exception as exc:  # UI boundary: show a concise provider error.
            self.events.put(
                ("done", None)
                if self.stop_event.is_set()
                else ("error", str(exc))
            )
        finally:
            if self.request_client is client:
                self.request_client = None

    def _queue_tool_event(
        self,
        phase: str,
        name: str,
        value: Dict[str, object],
    ) -> None:
        if name == "read_vi_section":
            return
        local_path = str(value.get("vi_path") or value.get("folder_path") or "")
        display_name = Path(local_path).name if local_path else ""
        labels = {
            "inspect_vi": "读取 VI",
            "read_vi_section": "续读 VI 伪代码",
            "convert_vi": "转换 VI",
            "inspect_vi_folder": "批量读取文件夹",
            "convert_vi_folder": "批量转换文件夹",
        }
        label = labels.get(name, "执行本地工具")
        if phase == "start":
            text = "🔧 正在{}{}…\n".format(label, "：" + display_name if display_name else "")
        elif phase == "progress":
            text = "  ↳ {}/{}：{}\n".format(
                value.get("current", "?"),
                value.get("total", "?"),
                display_name or "VI",
            )
        elif value.get("canceled"):
            text = "■ 已停止{}{}\n".format(
                label,
                "：" + display_name if display_name else "",
            )
        elif value.get("ok"):
            state = "已完成（有降级项）" if value.get("degraded") else "已完成"
            text = "✓ {}{}{}\n".format(state, label, "：" + display_name if display_name else "")
        else:
            text = "⚠ {}未成功：{}\n".format(label, value.get("error", "请查看最终说明"))
        self.events.put(("tool", text))
        if phase == "done":
            self.events.put(
                ("tool_memory", persisted_tool_memory(name, value))
            )
            # 工具完成后会进入下一轮模型调用；重新亮起思考指示直到下一个首字。
            self.events.put(("model_thinking", True))

    def _queue_reasoning_event(self, text: str) -> None:
        if not text:
            return
        if self.settings.show_thinking:
            self.events.put(("thinking", text))
        elif not self.thinking_activity_notified:
            self.thinking_activity_notified = True
            self.events.put(("tool", "🧠 模型正在思考（Think 已隐藏）…\n"))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "tool":
                    self.chat.configure(state="normal")
                    self.chat.insert("end", str(value), "tool")
                    self.chat.configure(state="disabled")
                    self.chat.see("end")
                elif kind == "tool_memory" and isinstance(value, dict):
                    conversation = next(
                        (
                            item
                            for item in self.conversations
                            if str(item.get("id")) == self.sending_conversation_id
                        ),
                        None,
                    )
                    if conversation:
                        messages = conversation.setdefault("messages", [])
                        if isinstance(messages, list):
                            upsert_persisted_tool_memory(messages, value)
                            conversation["updated_at"] = time.time()
                            self._persist()
                elif kind == "model_thinking":
                    self._set_thinking(True)
                elif kind == "thinking":
                    # 推理已开始 → 模型正在响应，关闭静默期的 loading 指示。
                    if self._thinking_active:
                        self._set_thinking(False)
                    self.chat.configure(state="normal")
                    if not self.reasoning_buffer:
                        self.chat.insert("end", "Think\n", "thinking_head")
                    self.reasoning_buffer += str(value)
                    self.chat.insert("end", str(value), "thinking")
                    self.chat.configure(state="disabled")
                    self.chat.see("end")
                elif kind == "chunk":
                    # 首字到达 → 关闭 loading（一次性，后续 chunk 不再触发）。
                    if self._thinking_active:
                        self._set_thinking(False)
                    self.stream_buffer += str(value)
                    self.chat.configure(state="normal")
                    self.chat.insert("end", str(value), "body")
                    self.chat.configure(state="disabled")
                    self.chat.see("end")
                elif kind == "done":
                    self._finish_stream(self.stream_buffer or ("已停止生成。" if self.stop_event.is_set() else "模型没有返回内容。"), False)
                elif kind == "error":
                    partial = self.stream_buffer
                    content = (
                        partial + "\n\n[后续处理失败：{}]".format(value)
                        if partial
                        else str(value)
                    )
                    self._finish_stream(content, True)
        except queue.Empty:
            pass
        self.root.after(80, self._poll_events)

    def _finish_stream(self, content: str, error: bool) -> None:
        # 兜底关闭思考指示，避免空响应/出错时进度条一直转。
        if self._thinking_active:
            self._set_thinking(False)
        conversation = next(
            (item for item in self.conversations if str(item.get("id")) == self.sending_conversation_id),
            None,
        )
        if conversation:
            messages = conversation.setdefault("messages", [])
            if isinstance(messages, list):
                messages.append(
                    {
                        "role": "assistant",
                        "content": content,
                        "reasoning": self.reasoning_buffer,
                        "error": error,
                    }
                )
            conversation["updated_at"] = time.time()
        self.busy = False
        self._set_busy_ui(False)
        self._persist()
        self._render_active()

    def _set_thinking(self, busy: bool) -> None:
        """模型思考期（工具完成→首字之间的静默）的 loading 指示。

        indeterminate 进度条 + 状态文字；在主线程 _poll_events 内调用，可直接操作控件。
        """

        self._thinking_active = busy
        try:
            if busy:
                self.status_label.configure(text="模型思考中…")
                if not self.thinking_bar.winfo_ismapped():
                    self.thinking_bar.pack(
                        side="right", padx=(0, 6), before=self.settings_button
                    )
                self.thinking_bar.start(12)
            else:
                if self.thinking_bar.winfo_ismapped():
                    self.thinking_bar.stop()
                    self.thinking_bar.pack_forget()
                self.status_label.configure(
                    text="{} · {}".format(
                        self.settings.provider, self.settings.model
                    )
                )
        except tk.TclError:
            pass

    def _start_pulse(self) -> None:
        """开始当前生成行的脉冲指示；幂等。"""
        if self._pulse_after_id is not None:
            self.root.after_cancel(self._pulse_after_id)
        self._pulse_phase = 0
        self._pulse_after_id = self.root.after(350, self._pulse_tick)

    def _pulse_tick(self) -> None:
        self._pulse_after_id = None
        try:
            target_id = self.sending_conversation_id or self.active_id
            index = None
            title = ""
            for offset, conversation in enumerate(self.conversations):
                if str(conversation.get("id")) == target_id:
                    index = offset
                    title = str(conversation.get("title", "新对话"))
                    break
            if index is None:
                return
            glyph = self._pulse_glyphs[self._pulse_phase % len(self._pulse_glyphs)]
            new_text = "  " + glyph + title
            # 单行就地替换：delete 会清掉选中高亮，必须立即 selection_set 恢复。
            self.conversation_list.delete(index)
            self.conversation_list.insert(index, new_text)
            self.conversation_list.selection_set(index)
            self.conversation_list.activate(index)
            self._pulse_phase += 1
            self._pulse_after_id = self.root.after(350, self._pulse_tick)
        except tk.TclError:
            # 窗口已销毁等情形；与 _set_thinking 同样的防护。
            self._pulse_after_id = None

    def _stop_pulse(self) -> None:
        """停止脉冲并还原纯标题列表。"""
        if self._pulse_after_id is not None:
            try:
                self.root.after_cancel(self._pulse_after_id)
            except tk.TclError:
                pass
            self._pulse_after_id = None
        try:
            self._refresh_conversation_list()
        except tk.TclError:
            pass

    def _set_busy_ui(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        self.new_button.configure(state=state)
        self.conversation_list.configure(state=state)
        self.attach_button.configure(state=state)
        self.folder_button.configure(state=state)
        self.permission_button.configure(state=state)
        self.send_button.configure(state=state)
        if busy:
            self.send_button.pack_forget()
            self.stop_button.pack(side="right")
            self._start_pulse()
        else:
            self.stop_button.configure(text="停止 ■", state="normal")
            self.stop_button.pack_forget()
            self.send_button.pack(side="right")
            self._stop_pulse()

    def _stop(self) -> None:
        if not self.busy:
            return
        self.stop_event.set()
        self.tool_registry.cancel_current()
        client = self.request_client
        if client is not None:
            client.cancel()
        self.stop_button.configure(text="正在停止…", state="disabled")
        self.root.after(2500, self._force_stop_if_needed)

    def _force_stop_if_needed(self) -> None:
        if not self.busy or not self.stop_event.is_set():
            return
        self.stop_button.configure(text="正在强制中止 LabVIEW…", state="disabled")
        threading.Thread(target=self._force_stop_worker, daemon=True).start()

    def _force_stop_worker(self) -> None:
        try:
            forced = self.tool_registry.cancel_current(force=True)
            if forced:
                self.events.put(
                    (
                        "tool",
                        "■ 当前 LabVIEW COM 调用未及时退出，已强制关闭 LabVIEW。\n",
                    )
                )
        except Exception as exc:
            self.events.put(
                ("tool", "⚠ 强制停止 LabVIEW 时出现问题：{}\n".format(exc))
            )

    def _open_settings(self) -> None:
        # 设置可在任意时刻打开：与 agent 流互不依赖（新设置在下次发送才生效），
        # 故不再因 busy 静默忽略。捕获并呈现对话框构造异常——打包版无 stderr，
        # 否则一次异常会让齿轮“点击无任何反应”。
        try:
            SettingsDialog(self.root, self.settings, self._apply_settings)
        except Exception as exc:
            log_event("open_settings_error: {}".format(exc))
            messagebox.showerror("设置", "打开设置失败：{}".format(exc), parent=self.root)

    def _apply_settings(self, settings: ModelSettings) -> None:
        self.settings = settings
        self._update_model_status()
        self._render_active()

    def _update_model_status(self) -> None:
        ready = bool(self.settings.api_key and self.settings.base_url and self.settings.model)
        self.status_dot.configure(fg="#42d7a1" if ready else "#7f8c93")
        self.status_label.configure(text="{} · {}".format(self.settings.provider, self.settings.model))
        self.model_label.configure(text="{}  /  {}".format(self.settings.provider, self.settings.model))

    def _persist(self) -> None:
        save_conversations(self.conversations)

    def _close(self) -> None:
        if self.busy:
            self.stop_event.set()
            self.tool_registry.cancel_current()
            client = self.request_client
            if client is not None:
                client.cancel()
        if self.file_drop is not None:
            self.file_drop.close()
        self._stop_pulse()
        self._persist()
        self.root.destroy()


def main() -> None:
    runtime_problem = desktop_runtime_problem()
    if runtime_problem:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("LV Agent 本地工具不可用", runtime_problem, parent=root)
        root.destroy()
        return
    from tkinterdnd2 import TkinterDnD

    root = TkinterDnD.Tk()
    LVAgentDesktop(root)
    root.mainloop()


if __name__ == "__main__":
    main()
