"""Windows desktop conversation workspace for GLM and compatible LLMs."""

from __future__ import annotations

import copy
import queue
import threading
import time
import uuid
from concurrent.futures import CancelledError
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .concurrency import ComExtractionBroker
from .desktop import (
    BUSY_STATUSES,
    AgentMode,
    ConversationPersistenceWriter,
    ConversationRuntime,
    DesktopEvent,
    DesktopRequestScheduler,
    ToolApprovalRequest,
    prepare_message_text_cancellable,
)
from .desktop.ui_components import AgentControlBar
from .desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    apply_known_model,
    canonical_provider_base_url,
    display_model_name,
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
from .llm.contracts import KNOWN_MODELS, resolve_model_descriptor
from .desktop_drop import (
    TkFileDrop,
    count_vi_files,
    merge_attachments,
    normalized_path_key,
)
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

_TOOL_MEMORY_HISTORY_FIELDS = (
    "kind",
    "memory_key",
    "tool_name",
    "local_path",
    "target",
    "ok",
    "degraded",
    "cached",
    "vi_name",
    "subvi_paths",
    "logic_tree_paths",
    "logic_tree_file",
    "compact_summary",
    "critical_facts",
    "fact_capture_complete",
    "polish_status",
    "degradation_reasons",
    "analysis_file",
    "coverage_complete",
    "pseudo_total_chars",
)


def project_request_history(
    messages: List[Dict[str, object]],
    current_request_id: str,
) -> List[Dict[str, object]]:
    """Project durable conversation state into one provider request."""

    history: List[Dict[str, object]] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        if (
            item.get("role") == "assistant"
            and str(item.get("request_id", "")) == current_request_id
        ):
            continue
        record: Dict[str, object] = {
            "role": str(item.get("role")),
            "content": str(item.get("content", "")),
        }
        if item.get("kind") == "tool_memory":
            for key in _TOOL_MEMORY_HISTORY_FIELDS:
                value = item.get(key)
                if isinstance(value, list):
                    record[key] = copy.deepcopy(value)
                elif isinstance(value, dict):
                    record[key] = copy.deepcopy(value)
                else:
                    record[key] = value
        history.append(record)
    return history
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


def _nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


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
        # 点窗口 X 关闭与"保存并使用"等效：此前 X 走 destroy，编辑结果直接丢失，
        # 重开对话框又显示旧模型名（"改了不生效"）。显式放弃用"取消"按钮。
        self.protocol("WM_DELETE_WINDOW", self._save)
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
        self.base_url = tk.StringVar(value=settings.base_url)
        # Never bind the decrypted runtime value to a Tk variable/widget.
        self.api_key = tk.StringVar(value="")
        self.timeout = tk.StringVar(value=str(settings.timeout_seconds))
        self.temperature = tk.StringVar(value=str(settings.temperature))
        self.max_output_tokens = tk.StringVar(value=str(settings.max_output_tokens))
        self.max_output_chars = tk.StringVar(value=str(settings.max_output_chars))
        self.max_input_chars = tk.StringVar(value=str(settings.max_input_chars))
        self.thinking_enabled = tk.BooleanVar(value=settings.thinking_enabled)
        self.show_thinking = tk.BooleanVar(value=settings.show_thinking)
        self._agent_mode = settings.agent_mode
        self._reasoning_effort = settings.reasoning_effort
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
            text="官方端点内置管理；使用三方代理转发时在此填写内网地址（如 http://192.168.20.3:7000/v1）。",
            bg=WHITE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
        )
        self.endpoint_note.pack(anchor="w", pady=(0, 8))
        self._entry(body, "服务地址（可选，仅内网转发生效）", self.base_url)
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
        current_model = self.model.get().strip()
        # 仅当模型名仍为空、等于某个预设默认值、或属于其他提供商的已知模型时，
        # 才跟随切换提供商重置；用户手动输入的模型名（如 glm-5.3）不得被覆盖。
        if self._model_should_follow_provider(current_model, preset.name):
            self.model.set(preset.default_model)
        self.provider.set(preset.name)
        # Switching away from GLM Coding Plan drops the coding endpoint;
        # 内网转发地址在 canonical_provider_base_url 中原样保留。
        self._base_url = canonical_provider_base_url(
            preset.name,
            self.base_url.get().strip(),
        )
        self.base_url.set(self._base_url)

    @staticmethod
    def _model_should_follow_provider(current_model: str, provider_name: str) -> bool:
        if not current_model.strip():
            return True
        preset_defaults = {
            item.default_model.lower()
            for item in MODEL_PROVIDER_PRESETS.values()
        }
        if current_model.lower() in preset_defaults:
            return True
        descriptor = resolve_model_descriptor(current_model, provider_name)
        for known in KNOWN_MODELS.values():
            if known.wire_id == descriptor.wire_id:
                # 命中已知模型（含别名）：仅当它不属于目标提供商时才重置。
                return known.provider.value != provider_name.lower()
        return False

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
        # 服务地址输入框：留空或填官方/公网地址时由内置预设接管；
        # 内网转发地址（私网 IP / localhost）原样保留。
        typed_base_url = self.base_url.get().strip()
        preset = model_provider_preset(self.provider.get(), typed_base_url)
        settings = ModelSettings(
            provider=preset.name,
            base_url=canonical_provider_base_url(preset.name, typed_base_url),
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
            agent_mode=self._agent_mode,
            reasoning_effort=self._reasoning_effort,
            system_prompt=self.prompt.get("1.0", "end-1c").strip(),
        )
        try:
            apply_known_model(settings, settings.model)
        except ValueError:
            pass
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
        self.conversation_lock = threading.RLock()
        self.com_broker = ComExtractionBroker()
        self.request_scheduler = DesktopRequestScheduler(max_concurrent=3)
        self.io_scheduler = DesktopRequestScheduler(max_concurrent=2)
        self._closing = False
        # No console in the packaged app: without a file sink, access grants and
        # the last event before a hang are both lost. Borrow the shared registry's
        # output_root purely to locate the log directory.
        log_output_root = DesktopToolRegistry().output_root
        set_log_file(
            log_output_root
            / "logs"
            / "lv_agent_{}.log".format(time.strftime("%Y%m%d"))
        )
        log_event("LV Agent 启动，模型={}".format(self.settings.model))
        self.conversations: List[Dict[str, object]] = load_conversations()
        self.runtimes: Dict[str, ConversationRuntime] = {}
        self.active_id: Optional[str] = None
        self.events: "queue.Queue[object]" = queue.Queue()
        self.file_drop: Optional[TkFileDrop] = None
        self._recover_interrupted_conversations()
        for conversation in self.conversations:
            conversation_id = str(conversation.get("id", ""))
            if conversation_id:
                runtime = ConversationRuntime(conversation_id)
                self._load_persisted_draft(runtime, conversation)
                self.runtimes[conversation_id] = runtime
        self.persistence_writer = ConversationPersistenceWriter(
            save_conversations,
            debounce_seconds=0.25,
            on_error=self._queue_persistence_error,
            snapshot_lock=self.conversation_lock,
        )
        # 侧边栏当前生成行的脉冲指示（与 busy 生命周期一致）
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
            self._render_attachments()
            self._set_busy_ui(False)
            self._restore_active_draft()
        self._resume_pending_folder_scans()
        self._update_model_status()
        self.root.after(25, self._poll_events)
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
            padx=2,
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
        self.actions.pack(fill="x", padx=10, pady=(5, 9))
        actions = self.actions

        # Left side of the composer action row: attach + folder + flexible
        # drop hint + keyboard hint.  ``drop_hint`` is the ``expand=True``
        # element that soaks up spare width so the buttons keep their natural
        # size instead of being compressed when the window narrows.
        self.attach_button = tk.Button(actions, text="＋ 添加文件", command=self._attach_files, bg=WHITE, fg=INK, relief="flat", font=("Microsoft YaHei UI", 8))
        self.attach_button.pack(side="left")
        self.folder_button = tk.Button(actions, text="▣ 选择文件夹", command=self._select_vi_folder, bg=WHITE, fg=INK, relief="flat", font=("Microsoft YaHei UI", 8))
        self.folder_button.pack(side="left", padx=(4, 0))
        self.drop_hint = tk.Label(actions, text="", bg=WHITE, fg="#90999d", font=("Microsoft YaHei UI", 8), anchor="w")
        self.drop_hint.pack(side="left", fill="x", expand=True, padx=12)
        tk.Label(actions, text="Enter 发送 · Shift + Enter 换行", bg=WHITE, fg="#90999d", font=("Microsoft YaHei UI", 8)).pack(side="left")

        # Right side, packed in reverse order so the final visual order is
        # ``permission | AgentControlBar | 停止/发送``.  The send/stop pair
        # share ``side="right"`` and the same parent (``actions``); the busy
        # toggle in ``_set_busy_ui`` swaps them with ``pack_forget``/``pack``
        # and relies on that invariant, so both must live here (not inside a
        # nested frame that the toggle cannot reach).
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
        self.agent_controls = AgentControlBar(
            actions,
            on_mode_change=self._on_agent_mode_changed,
            on_model_change=self._on_agent_model_changed,
            on_effort_change=self._on_agent_effort_changed,
            on_thinking_change=self._on_agent_thinking_changed,
            on_open_settings=self._open_settings,
            bg=WHITE,
        )
        self.agent_controls.pack(side="right", padx=(0, 8))
        self.stop_button = tk.Button(actions, text="停止 ■", command=self._stop, bg=CORAL, fg=NAVY, relief="flat", font=("Microsoft YaHei UI", 9, "bold"), padx=17, pady=7)
        self.stop_button.pack(side="right")
        self.send_button = tk.Button(actions, text="发送 ↑", command=self._send, bg=CYAN, fg=NAVY, activebackground="#3ac8d7", relief="flat", font=("Microsoft YaHei UI", 9, "bold"), padx=17, pady=7)
        self.send_button.pack(side="right")

    def _recover_interrupted_conversations(self) -> None:
        recovered: List[Dict[str, object]] = []
        seen_ids: set[str] = set()
        for conversation in self.conversations:
            if not isinstance(conversation, dict) or not conversation.get("id"):
                continue
            conversation_id = str(conversation["id"])
            if conversation_id in seen_ids:
                conversation_id = uuid.uuid4().hex
                conversation["id"] = conversation_id
            seen_ids.add(conversation_id)
            recovered.append(conversation)
        self.conversations = recovered
        for conversation in self.conversations:
            conversation["schema_version"] = 2
            messages = conversation.get("messages", [])
            if not isinstance(messages, list):
                messages = []
                conversation["messages"] = messages
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if str(message.get("status", "")) in BUSY_STATUSES:
                    message["status"] = "interrupted"
                    if message.get("role") == "assistant" and not message.get("content"):
                        message["content"] = "上次请求在应用退出前未完成。"

    def _load_persisted_draft(
        self,
        runtime: ConversationRuntime,
        conversation: Dict[str, object],
    ) -> None:
        draft = conversation.get("draft")
        if not isinstance(draft, dict):
            return
        runtime.draft_text = str(draft.get("text", ""))
        attachments = draft.get("attachments", [])
        if isinstance(attachments, list):
            runtime.attachments = [
                Path(str(path)) for path in attachments if str(path)
            ]
        folders = draft.get("vi_folders", [])
        if isinstance(folders, list):
            for raw in folders:
                if not isinstance(raw, dict) or not raw.get("path"):
                    continue
                count = _nonnegative_int(raw.get("count", 0))
                item: Dict[str, object] = {
                    "path": Path(str(raw["path"])),
                    "count": count,
                    # Older snapshots did not persist the pending flag.  A
                    # completed empty folder is removed, so count zero means
                    # the interrupted scan must be resumed.
                    "pending": bool(raw.get("pending")) or count == 0,
                }
                if raw.get("needs_confirmation"):
                    item["needs_confirmation"] = True
                runtime.vi_folders.append(item)
        runtime.composer_notice = str(draft.get("notice", ""))

    def _conversation_guard(self) -> object:
        return getattr(self, "conversation_lock", None) or nullcontext()

    def _conversation_snapshot(self) -> List[Dict[str, object]]:
        with self._conversation_guard():
            return copy.deepcopy(self.conversations)

    def _store_runtime_draft(self, runtime: ConversationRuntime) -> None:
        conversation = self._conversation_for(runtime.conversation_id)
        if conversation is None:
            return
        preparing = runtime.status in {"preparing", "stopping"} and bool(
            runtime.pending_text
            or runtime.pending_attachments
            or runtime.pending_vi_folders
        )
        text = runtime.pending_text if preparing else runtime.draft_text
        attachments = (
            runtime.pending_attachments if preparing else runtime.attachments
        )
        folders = (
            runtime.pending_vi_folders if preparing else runtime.vi_folders
        )
        serialized_folders = []
        for raw in folders:
            if not isinstance(raw, dict) or not raw.get("path"):
                continue
            item: Dict[str, object] = {
                "path": str(raw["path"]),
                "count": _nonnegative_int(raw.get("count", 0)),
            }
            if raw.get("pending"):
                item["pending"] = True
            if raw.get("needs_confirmation"):
                item["needs_confirmation"] = True
            serialized_folders.append(item)
        with self._conversation_guard():
            if text or attachments or serialized_folders or runtime.composer_notice:
                conversation["draft"] = {
                    "text": text,
                    "attachments": [str(path) for path in attachments],
                    "vi_folders": serialized_folders,
                    "notice": runtime.composer_notice,
                }
            else:
                conversation.pop("draft", None)

    def _conversation_for(self, conversation_id: str) -> Optional[Dict[str, object]]:
        return next(
            (
                item
                for item in self.conversations
                if str(item.get("id")) == str(conversation_id)
            ),
            None,
        )

    def _runtime_for(
        self,
        conversation_id: Optional[str] = None,
        *,
        create: bool = True,
    ) -> Optional[ConversationRuntime]:
        selected = str(conversation_id or self.active_id or "")
        if not selected:
            return None
        runtime = self.runtimes.get(selected)
        if runtime is None and create:
            runtime = ConversationRuntime(selected)
            self.runtimes[selected] = runtime
        return runtime

    def _active(self) -> Optional[Dict[str, object]]:
        return self._conversation_for(str(self.active_id or ""))

    def _default_composer_hint(self) -> str:
        file_drop = getattr(self, "file_drop", None)
        return (
            "可将 VI/文本文件直接拖入窗口"
            if file_drop is not None and bool(file_drop.enabled)
            else "点击左侧按钮选择 VI/文本文件"
        )

    def _runtime_hint(self, runtime: ConversationRuntime) -> str:
        if not runtime.busy:
            return runtime.composer_notice or self._default_composer_hint()
        return {
            "preparing": "正在后台读取附件…",
            "queued": "模型请求正在排队",
            "running": "模型正在响应",
            "awaiting_approval": "等待确认转换操作",
            "parsing": "正在解析 VI",
            "optimizing": "正在优化生成代码",
            "reviewing": "正在审查生成代码",
            "stopping": "正在停止当前请求…",
        }.get(runtime.status, "模型正在响应")

    def _capture_active_draft(self) -> None:
        runtime = self._runtime_for(create=False)
        input_widget = getattr(self, "input", None)
        if runtime is None or input_widget is None or runtime.busy:
            return
        runtime.draft_text = input_widget.get("1.0", "end-1c")
        self._store_runtime_draft(runtime)

    def _restore_active_draft(self) -> None:
        runtime = self._runtime_for(create=False)
        input_widget = getattr(self, "input", None)
        if runtime is None or input_widget is None:
            return
        input_widget.configure(state="normal")
        input_widget.delete("1.0", "end")
        input_widget.insert("1.0", runtime.draft_text)
        if runtime.busy:
            input_widget.configure(state="disabled")
        if hasattr(self, "drop_hint"):
            self.drop_hint.configure(text=self._runtime_hint(runtime))

    def _new_conversation(self) -> None:
        self._capture_active_draft()
        conversation: Dict[str, object] = {
            "id": uuid.uuid4().hex,
            "schema_version": 2,
            "title": "新对话",
            "updated_at": time.time(),
            "messages": [],
            "approved_vi_paths": [],
            "approved_vi_folders": [],
            "vi_permission_mode": DEFAULT_VI_PERMISSION_MODE,
        }
        with self._conversation_guard():
            self.conversations.insert(0, conversation)
        self.active_id = str(conversation["id"])
        self.runtimes[self.active_id] = ConversationRuntime(self.active_id)
        self._persist()
        self._refresh_conversation_list()
        self._render_active()
        self._render_attachments()
        self._set_busy_ui(False)
        self._restore_active_draft()
        self.input.focus_set()

    def _delete_conversation(self) -> None:
        if not self.active_id:
            return
        deleted_id = self.active_id
        runtime = self._runtime_for(deleted_id, create=False)
        if runtime is not None:
            self._cancel_folder_scans(runtime)
        if runtime is not None and runtime.busy:
            request_id = runtime.current_request_id
            runtime.deleted = True
            self._cancel_runtime(runtime, request_id=request_id)
            self.root.after(
                2500,
                lambda selected=runtime, expected=request_id: self._force_stop_if_needed(
                    selected,
                    expected,
                ),
            )
        else:
            self.runtimes.pop(deleted_id, None)
        with self._conversation_guard():
            self.conversations = [
                item
                for item in self.conversations
                if str(item.get("id")) != deleted_id
            ]
        if not self.conversations:
            self.active_id = None
            self._new_conversation()
            return
        self.active_id = str(self.conversations[0]["id"])
        self._persist()
        self._refresh_conversation_list()
        self._render_active()
        self._render_attachments()
        runtime = self._runtime_for()
        self._set_busy_ui(bool(runtime and runtime.busy))
        self._restore_active_draft()
        self._confirm_large_vi_folders(runtime)

    def _rename_conversation(self, _event: object = None) -> None:
        runtime = self._runtime_for(create=False)
        if runtime is not None and runtime.busy:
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
        status_labels = {
            "preparing": "准备中",
            "queued": "排队中",
            "running": "运行中",
            "parsing": "解析中",
            "optimizing": "优化中",
            "reviewing": "审查中",
            "stopping": "停止中",
            "completed": "已完成",
            "failed": "失败",
            "canceled": "已取消",
        }
        for index, conversation in enumerate(self.conversations):
            conversation_id = str(conversation.get("id", ""))
            runtime = self._runtime_for(conversation_id, create=False)
            status = status_labels.get(runtime.status if runtime else "", "")
            suffix = "  · {}".format(status) if status else ""
            self.conversation_list.insert(
                "end",
                "  " + str(conversation.get("title", "新对话")) + suffix,
            )
            if conversation_id == self.active_id:
                selected = index
        if self.conversations:
            self.conversation_list.selection_set(selected)
            self.conversation_list.activate(selected)

    def _select_conversation(self, _event: object = None) -> None:
        selection = self.conversation_list.curselection()
        if selection:
            selected_id = str(self.conversations[selection[0]]["id"])
            if selected_id == self.active_id:
                return
            self._capture_active_draft()
            self._persist()
            self.active_id = selected_id
            self._render_active()
            self._render_attachments()
            runtime = self._runtime_for()
            self._set_busy_ui(bool(runtime and runtime.busy))
            self._restore_active_draft()
            self._confirm_large_vi_folders(runtime)

    def _open_conversation_menu(self, event: tk.Event) -> str:
        if self.conversation_list.size() == 0:
            return "break"
        index = self.conversation_list.nearest(event.y)
        self.conversation_list.selection_clear(0, "end")
        self.conversation_list.selection_set(index)
        self.conversation_list.activate(index)
        self._capture_active_draft()
        self._persist()
        self.active_id = str(self.conversations[index]["id"])
        self._render_active()
        self._render_attachments()
        runtime = self._runtime_for()
        self._set_busy_ui(bool(runtime and runtime.busy))
        self._restore_active_draft()
        self._confirm_large_vi_folders(runtime)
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
        runtime = self._runtime_for()
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        if not conversation:
            self._update_permission_button()
            self.chat.configure(state="disabled")
            return
        self.title_label.configure(text=str(conversation.get("title", "新对话")))
        self._update_permission_button()
        messages = conversation.get("messages", [])
        visible_messages = []
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if message.get("hidden") or message.get("kind") == "tool_memory":
                    continue
                if (
                    runtime is not None
                    and runtime.busy
                    and message.get("role") == "assistant"
                    and str(message.get("request_id", ""))
                    == runtime.current_request_id
                ):
                    continue
                visible_messages.append(message)
        if not visible_messages and not (runtime and runtime.busy):
            self.chat.insert("end", "把复杂的 VI，变成清晰的代码\n", "empty_title")
            self.chat.insert("end", "默认连接 GLM，也可切换到其他兼容模型。\n输入或添加本地 VI，Agent 会调用真实提取与转换工具。", "empty_body")
        else:
            for message in visible_messages:
                role = message.get("role")
                model = str(message.get("model", ""))
                heading = (
                    "你\n"
                    if role == "user"
                    else "LV Agent{}\n".format(
                        " · " + model if model else ""
                    )
                )
                self.chat.insert(
                    "end",
                    heading,
                    "user_head" if role == "user" else "assistant_head",
                )
                tool_activity = str(message.get("tool_activity", ""))
                if role == "assistant" and tool_activity:
                    self.chat.insert("end", tool_activity, "tool")
                reasoning = str(message.get("reasoning", ""))
                if role == "assistant" and self.settings.show_thinking and reasoning:
                    self.chat.insert("end", "Think\n", "thinking_head")
                    self.chat.insert("end", reasoning + "\n", "thinking")
                self._insert_content(
                    str(message.get("content", "")),
                    bool(message.get("error")),
                )
        if runtime is not None and runtime.busy:
            runtime.stream_render_start = self.chat.index("end-1c")
            snapshot = runtime.settings_snapshot or self.settings
            self.chat.insert(
                "end",
                "LV Agent · {}\n".format(snapshot.model),
                "assistant_head",
            )
            if snapshot.show_thinking and runtime.reasoning_buffer:
                self.chat.insert("end", "Think\n", "thinking_head")
                self.chat.insert(
                    "end",
                    runtime.reasoning_buffer + "\n",
                    "thinking",
                )
            if runtime.tool_buffer:
                self.chat.insert("end", runtime.tool_buffer, "tool")
            if runtime.stream_buffer:
                self.chat.insert("end", runtime.stream_buffer, "body")
            runtime.frame_stream.clear()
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
        runtime = self._runtime_for()
        if runtime is None or runtime.busy:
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
        runtime = self._runtime_for()
        if runtime is None or runtime.busy:
            return
        resolved = folder.resolve()
        key = normalized_path_key(resolved)
        if any(
            normalized_path_key(Path(str(item.get("path", "")))) == key
            for item in runtime.vi_folders
        ):
            return
        entry: Dict[str, object] = {
            "path": resolved,
            "count": 0,
            "pending": True,
        }
        runtime.vi_folders.append(entry)
        self._store_runtime_draft(runtime)
        self._render_attachments()
        self._schedule_vi_folder_scan(runtime, entry)

    def _resume_pending_folder_scans(self) -> None:
        for runtime in self.runtimes.values():
            for entry in list(runtime.vi_folders):
                if bool(entry.get("pending")):
                    self._schedule_vi_folder_scan(runtime, entry)

    def _schedule_vi_folder_scan(
        self,
        runtime: ConversationRuntime,
        entry: Dict[str, object],
    ) -> None:
        folder = Path(str(entry.get("path", ""))).resolve()
        scan_id = uuid.uuid4().hex
        cancel_event = threading.Event()
        entry["path"] = folder
        entry["count"] = 0
        entry["pending"] = True
        entry["scan_id"] = scan_id
        runtime.folder_scan_cancel_events[scan_id] = cancel_event
        try:
            scheduler = getattr(self, "io_scheduler", None)
            if scheduler is None:
                worker = threading.Thread(
                    target=self._scan_vi_folder_worker,
                    args=(folder, runtime.conversation_id, scan_id, cancel_event),
                    daemon=True,
                )
                worker.start()
                runtime.folder_scan_futures[scan_id] = worker
            else:
                runtime.folder_scan_futures[scan_id] = scheduler.submit(
                    lambda: self._scan_vi_folder_worker(
                        folder,
                        runtime.conversation_id,
                        scan_id,
                        cancel_event,
                    ),
                    cancel_event=cancel_event,
                    thread_name="lvagent-folder-scan",
                )
        except Exception as exc:
            runtime.folder_scan_cancel_events.pop(scan_id, None)
            runtime.folder_scan_futures.pop(scan_id, None)
            if entry in runtime.vi_folders:
                runtime.vi_folders.remove(entry)
            runtime.composer_notice = "文件夹扫描启动失败：{}".format(exc)
            self._store_runtime_draft(runtime)
            self._persist()
            if runtime.conversation_id == self.active_id:
                self._render_attachments()
                self.drop_hint.configure(text=runtime.composer_notice)

    def _scan_vi_folder_worker(
        self,
        folder: Path,
        conversation_id: str,
        scan_id: str,
        cancel_event: threading.Event,
    ) -> None:
        runtime = self._runtime_for(conversation_id, create=False)
        if runtime is None:
            return
        try:
            count = count_vi_files(
                folder,
                recursive=True,
                cancel_event=cancel_event,
            )
            self._queue_event(
                runtime,
                "folder_scanned",
                {"path": str(folder), "count": count, "scan_id": scan_id},
                request_id="",
            )
        except CancelledError:
            return
        except Exception as exc:
            self._queue_event(
                runtime,
                "folder_scanned",
                {
                    "path": str(folder),
                    "count": 0,
                    "scan_id": scan_id,
                    "error": "{}: {}".format(type(exc).__name__, exc),
                },
                request_id="",
            )

    def _add_attachments(self, paths: List[Path]) -> None:
        runtime = self._runtime_for()
        if runtime is None or runtime.busy:
            return
        runtime.attachments = merge_attachments(runtime.attachments, paths)
        self._store_runtime_draft(runtime)
        self._render_attachments()

    def _remove_attachment(self, path: Path) -> None:
        runtime = self._runtime_for()
        if runtime is None or runtime.busy:
            return
        runtime.attachments = [
            item for item in runtime.attachments if item != path
        ]
        self._store_runtime_draft(runtime)
        self._render_attachments()

    def _cancel_folder_scans(self, runtime: ConversationRuntime) -> None:
        for cancel_event in list(runtime.folder_scan_cancel_events.values()):
            cancel_event.set()
        for future in list(runtime.folder_scan_futures.values()):
            cancel = getattr(future, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:
                    pass
        runtime.folder_scan_cancel_events.clear()
        runtime.folder_scan_futures.clear()

    def _remove_vi_folder(self, folder: Path) -> None:
        runtime = self._runtime_for()
        if runtime is None or runtime.busy:
            return
        removed = [
            item
            for item in runtime.vi_folders
            if normalized_path_key(Path(str(item.get("path"))))
            == normalized_path_key(folder)
        ]
        for item in removed:
            scan_id = str(item.get("scan_id", ""))
            cancel_event = runtime.folder_scan_cancel_events.pop(scan_id, None)
            if cancel_event is not None:
                cancel_event.set()
            future = runtime.folder_scan_futures.pop(scan_id, None)
            cancel = getattr(future, "cancel", None)
            if callable(cancel):
                cancel()
        runtime.vi_folders = [
            item for item in runtime.vi_folders if item not in removed
        ]
        self._store_runtime_draft(runtime)
        self._render_attachments()

    def _render_attachments(self) -> None:
        runtime = self._runtime_for()
        attachments = runtime.attachments if runtime is not None else []
        vi_folders = runtime.vi_folders if runtime is not None else []
        for child in self.attachment_bar.winfo_children():
            child.destroy()
        for path in attachments:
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
        for item in vi_folders:
            folder = Path(str(item.get("path")))
            count = int(item.get("count", 0))
            pending = bool(item.get("pending"))
            needs_confirmation = bool(item.get("needs_confirmation"))
            chip = tk.Frame(
                self.attachment_bar,
                bg="#e7e1f3",
                highlightbackground="#b9a9d3",
                highlightthickness=1,
            )
            chip.pack(side="left", padx=(0, 7), pady=(0, 4))
            tk.Label(
                chip,
                text=(
                    "📁 {}（扫描中…）".format(folder.name)
                    if pending
                    else (
                        "📁 {}（{} 个 VI，待确认）".format(folder.name, count)
                        if needs_confirmation
                        else "📁 {}（{} 个 VI）".format(folder.name, count)
                    )
                ),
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
            1.0 if (attachments or vi_folders) else 0.0
        )

    def _on_enter(self, event: tk.Event) -> Optional[str]:
        if event.state & 0x0001:
            return None
        self._send()
        return "break"

    def _apply_conversation_access_policy(
        self,
        conversation: Dict[str, object],
        tool_registry: DesktopToolRegistry,
    ) -> None:
        """把会话的 VI 访问策略下发到按请求重建的工具注册表。

        注册表每次请求新建，构造默认值是“请求批准 + 空已批集合”；若不下发，
        UI 里选择的“完全访问权限/替我审批”和历史批准对注册表不可见，表现为
        子 VI 读取一律 PermissionError(VI_NOT_AUTHORIZED)，系统提示也停留在
        “请求批准”口径。必须与 authorize_from_messages 的调用顺序一致：
        先下发策略，客户端随后按消息上下文重建 allowed 集合。
        """

        tool_registry.set_permission_mode(
            normalize_vi_permission_mode(
                conversation.get("vi_permission_mode")
            )
        )
        tool_registry.set_user_approved_paths(
            [
                str(value).strip()
                for value in conversation.get("approved_vi_paths", [])
                if str(value).strip()
            ],
            [
                str(value).strip()
                for value in conversation.get("approved_vi_folders", [])
                if str(value).strip()
            ],
        )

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
        runtime = self._runtime_for(create=False)
        if runtime is not None and runtime.busy:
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
        runtime = self._runtime_for(create=False)
        mode = normalize_vi_permission_mode(
            conversation.get("vi_permission_mode") if conversation else None
        )
        title, _description, icon = VI_PERMISSION_OPTIONS[mode]
        button.configure(
            text="{}  {}  ▾".format(icon, title),
            fg=CORAL if mode == VI_PERMISSION_FULL else MUTED,
            state="normal" if conversation and not (runtime and runtime.busy) else "disabled",
        )

    def _send(self) -> None:
        runtime = self._runtime_for()
        conversation = self._active()
        if runtime is None or runtime.busy or not conversation:
            return
        if any(bool(item.get("pending")) for item in runtime.vi_folders):
            self.drop_hint.configure(text="文件夹仍在后台扫描，请稍候发送")
            return
        if any(
            bool(item.get("needs_confirmation"))
            for item in runtime.vi_folders
        ):
            self._confirm_large_vi_folders(runtime)
            return
        raw_text = self.input.get("1.0", "end-1c").strip()
        attachments = list(runtime.attachments)
        vi_folders = [dict(item) for item in runtime.vi_folders]
        if not raw_text and not attachments and not vi_folders:
            return
        if not self.settings.api_key:
            self._open_settings()
            return

        # 发送前先落权限策略：新引用的 VI 路径按 ask/auto/full 决定弹窗或自动
        # 放行，并写入会话的 vi_permission_mode / approved_vi_paths。必须运行在
        # UI 线程（弹窗是模态 Toplevel）；_start_request 再把结果下发到注册表。
        selected_vi_paths = [
            path
            for path in attachments
            if str(path).lower().endswith(".vi")
        ]
        selected_vi_folders = [
            Path(str(item["path"]))
            for item in vi_folders
            if item.get("path")
        ]
        self._prepare_vi_access_approvals(
            conversation,
            raw_text,
            selected_vi_paths,
            selected_vi_folders,
        )

        settings_snapshot = copy.deepcopy(self.settings)
        request_id = uuid.uuid4().hex
        runtime.begin(request_id, settings_snapshot)
        runtime.pending_text = raw_text
        runtime.pending_attachments = attachments
        runtime.pending_vi_folders = vi_folders
        runtime.composer_notice = ""
        self._store_runtime_draft(runtime)
        self._persist()
        try:
            scheduler = getattr(self, "io_scheduler", None)
            if scheduler is None:
                worker = threading.Thread(
                    target=self._prepare_message_worker,
                    args=(
                        runtime,
                        request_id,
                        raw_text,
                        attachments,
                        vi_folders,
                        int(settings_snapshot.max_input_chars),
                    ),
                    daemon=True,
                )
                worker.start()
                runtime.worker = worker
            else:
                runtime.worker = scheduler.submit(
                    lambda: self._prepare_message_worker(
                        runtime,
                        request_id,
                        raw_text,
                        attachments,
                        vi_folders,
                        int(settings_snapshot.max_input_chars),
                    ),
                    cancel_event=runtime.stop_event,
                    thread_name="lvagent-message-prep",
                )
        except Exception as exc:
            runtime.finish("failed", str(exc))
            runtime.draft_text = raw_text
            runtime.attachments = attachments
            runtime.vi_folders = vi_folders
            runtime.composer_notice = "附件读取任务启动失败：{}".format(exc)
            self._store_runtime_draft(runtime)
            self._persist()
            self._restore_active_draft()
            self._render_attachments()
            self._runtime_ui_changed(runtime, runtime.composer_notice)
            return
        runtime.draft_text = ""
        self.input.delete("1.0", "end")
        self._set_busy_ui(True)
        self.drop_hint.configure(text="正在后台读取附件…")
        runtime.attachments = []
        runtime.vi_folders = []
        self._render_attachments()
        self._refresh_conversation_list()

    def _prepare_message_worker(
        self,
        runtime: ConversationRuntime,
        request_id: str,
        raw_text: str,
        attachments: List[Path],
        vi_folders: List[Dict[str, object]],
        max_input_chars: int,
    ) -> None:
        try:
            text = prepare_message_text_cancellable(
                raw_text,
                attachments,
                vi_folders,
                max_input_chars=max_input_chars,
                stop_event=runtime.stop_event,
            )
            self._queue_event(
                runtime,
                "message_ready",
                text,
                request_id=request_id,
            )
        except Exception as exc:
            self._queue_event(
                runtime,
                "message_error",
                "{}: {}".format(type(exc).__name__, exc),
                request_id=request_id,
            )

    def _restore_pending_draft(self, runtime: ConversationRuntime) -> None:
        runtime.draft_text = runtime.pending_text
        runtime.attachments = list(runtime.pending_attachments)
        runtime.vi_folders = [
            dict(item) for item in runtime.pending_vi_folders
        ]
        self._store_runtime_draft(runtime)
        if runtime.conversation_id == self.active_id:
            self._restore_active_draft()
            self._render_attachments()

    def _start_request(
        self,
        runtime: ConversationRuntime,
        text: str,
    ) -> None:
        if runtime.stop_event.is_set():
            self._restore_pending_draft(runtime)
            runtime.composer_notice = "已停止发送"
            runtime.finish("canceled")
            self._store_runtime_draft(runtime)
            if runtime.deleted:
                self.runtimes.pop(runtime.conversation_id, None)
            elif runtime.conversation_id == self.active_id:
                self._render_active()
            self._persist()
            self._runtime_ui_changed(runtime, runtime.composer_notice)
            return
        conversation = self._conversation_for(runtime.conversation_id)
        if conversation is None or not text:
            self._restore_pending_draft(runtime)
            runtime.composer_notice = "附件读取后没有可发送内容"
            runtime.finish("failed", runtime.composer_notice)
            self._store_runtime_draft(runtime)
            if runtime.conversation_id == self.active_id:
                self._render_active()
            self._persist()
            self._runtime_ui_changed(runtime, runtime.composer_notice)
            return

        with self._conversation_guard():
            messages = conversation.setdefault("messages", [])
            assert isinstance(messages, list)
            request_metadata = {
                "request_id": runtime.current_request_id,
                "status": "running",
                "model": runtime.settings_snapshot.model,
                "provider": runtime.settings_snapshot.provider,
                "agent_mode": runtime.settings_snapshot.agent_mode,
                "reasoning_effort": runtime.settings_snapshot.reasoning_effort,
            }
            messages.append(
                dict(
                    request_metadata,
                    role="user",
                    content=text,
                )
            )
            messages.append(
                dict(
                    request_metadata,
                    role="assistant",
                    content="",
                    reasoning="",
                    error=False,
                )
            )
            if str(conversation.get("title")) == "新对话":
                conversation["title"] = text.replace("\n", " ")[:24]
            conversation["schema_version"] = 2
            conversation["updated_at"] = time.time()
            conversation.pop("draft", None)

            history = project_request_history(
                messages,
                runtime.current_request_id,
            )
        runtime.pending_text = ""
        runtime.pending_attachments = []
        runtime.pending_vi_folders = []
        request_id = runtime.current_request_id
        runtime.tool_registry = DesktopToolRegistry(
            com_broker=self.com_broker,
            agent_mode=getattr(
                runtime.settings_snapshot,
                "agent_mode",
                AgentMode.AUTO.value,
            ),
            approval_callback=lambda request: self._request_tool_approval(
                runtime,
                request_id,
                request,
            ),
        )
        self._apply_conversation_access_policy(
            conversation,
            runtime.tool_registry,
        )
        runtime.status = "queued"
        self._persist()
        self._refresh_conversation_list()
        if runtime.conversation_id == self.active_id:
            self._render_active()
            self._set_busy_ui(True)
            self.drop_hint.configure(text="模型请求正在排队")

        request_id = runtime.current_request_id
        stop_event = runtime.stop_event
        settings_snapshot = runtime.settings_snapshot
        tool_registry = runtime.tool_registry
        runtime.worker = self.request_scheduler.submit(
            lambda: self._request_worker(
                runtime,
                request_id,
                history,
                stop_event,
                settings_snapshot,
                tool_registry,
            ),
            cancel_event=stop_event,
            on_started=lambda: self._queue_event(
                runtime,
                "request_status",
                "running",
                request_id=request_id,
            ),
            thread_name="lvagent-{}".format(runtime.conversation_id[:8]),
        )
        # 进入第一轮模型调用前先亮起思考指示，避免到首字之间的静默被误认为死机。
        self._queue_event(runtime, "model_thinking", True, request_id=request_id)

    def _request_tool_approval(
        self,
        runtime: ConversationRuntime,
        request_id: str,
        request: ToolApprovalRequest,
    ) -> bool:
        if (
            getattr(self, "_closing", False)
            or runtime.stop_event.is_set()
            or request_id != runtime.current_request_id
        ):
            return False
        self._queue_event(
            runtime,
            "approval_required",
            request,
            request_id=request_id,
        )
        while not request.resolved.wait(0.05):
            if (
                getattr(self, "_closing", False)
                or runtime.stop_event.is_set()
                or request_id != runtime.current_request_id
            ):
                return False
        return request.approved

    def _queue_event(
        self,
        runtime: ConversationRuntime,
        kind: str,
        payload: object = None,
        *,
        request_id: Optional[str] = None,
    ) -> None:
        selected_request_id = (
            runtime.current_request_id if request_id is None else str(request_id)
        )
        normalized_kind = str(kind)
        if getattr(self, "_closing", False) and normalized_kind in {
            "chunk",
            "thinking",
            "tool",
        }:
            return
        with runtime.event_lock:
            if normalized_kind in {"chunk", "thinking", "tool"}:
                text = str(payload or "")
                if not text:
                    return
                runtime.pending_text_events.setdefault(
                    selected_request_id,
                    [],
                ).append((normalized_kind, text))
                if selected_request_id in runtime.queued_text_batches:
                    return
                runtime.queued_text_batches.add(selected_request_id)
                normalized_kind = "text_batch"
                payload = None
            runtime.event_sequence += 1
            self.events.put(
                DesktopEvent.create(
                    normalized_kind,
                    payload,
                    conversation_id=runtime.conversation_id,
                    request_id=selected_request_id,
                    sequence=runtime.event_sequence,
                )
            )

    def _take_text_batch(
        self,
        runtime: ConversationRuntime,
        request_id: str,
    ) -> List[tuple[str, str]]:
        with runtime.event_lock:
            values = runtime.pending_text_events.pop(request_id, [])
            runtime.queued_text_batches.discard(request_id)
            return values

    def _queue_persistence_error(self, exc: BaseException) -> None:
        self.events.put(
            DesktopEvent.create(
                "persistence_error",
                "{}: {}".format(type(exc).__name__, exc),
            )
        )

    def _request_worker(
        self,
        runtime: ConversationRuntime,
        request_id: str,
        history: List[Dict[str, object]],
        stop_event: threading.Event,
        settings_snapshot: ModelSettings,
        tool_registry: DesktopToolRegistry,
    ) -> None:
        client: Optional[CompatibleChatClient] = None
        try:
            if stop_event.is_set():
                self._queue_event(
                    runtime,
                    "done",
                    {"canceled": True},
                    request_id=request_id,
                )
                return
            client = CompatibleChatClient(settings_snapshot)
            if runtime.current_request_id == request_id:
                runtime.client = client
            for chunk in client.agent_stream(
                history,
                stop_event,
                tool_registry,
                on_tool=lambda phase, name, value: self._queue_tool_event(
                    runtime,
                    request_id,
                    phase,
                    name,
                    value,
                ),
                on_reasoning=lambda text: self._queue_reasoning_event(
                    runtime,
                    request_id,
                    settings_snapshot,
                    text,
                ),
            ):
                self._queue_event(
                    runtime,
                    "chunk",
                    chunk,
                    request_id=request_id,
                )
            self._queue_event(
                runtime,
                "done",
                {"canceled": stop_event.is_set()},
                request_id=request_id,
            )
        except Exception as exc:  # UI boundary: show a concise provider error.
            if stop_event.is_set():
                self._queue_event(
                    runtime,
                    "done",
                    {"canceled": True},
                    request_id=request_id,
                )
            else:
                self._queue_event(
                    runtime,
                    "error",
                    str(exc),
                    request_id=request_id,
                )
        finally:
            if runtime.current_request_id == request_id and runtime.client is client:
                runtime.client = None

    def _queue_tool_event(
        self,
        runtime: ConversationRuntime | str,
        request_id: str,
        phase: str | Dict[str, object],
        name: Optional[str] = None,
        value: Optional[Dict[str, object]] = None,
    ) -> None:
        legacy_call = not isinstance(runtime, ConversationRuntime)
        if legacy_call:
            legacy_value = phase if isinstance(phase, dict) else {}
            phase, name, value = str(runtime), request_id, legacy_value
        else:
            phase, name, value = str(phase), str(name or ""), value or {}

        if name == "read_vi_section":
            return
        local_path = str(
            value.get("vi_path")
            or value.get("folder_path")
            or ""
        )
        display_name = Path(local_path).name if local_path else ""
        labels = {
            "inspect_vi": "读取 VI",
            "read_vi_section": "续读 VI 伪代码",
            "convert_vi": "转换 VI",
            "inspect_vi_folder": "批量读取文件夹",
            "inspect_vi_batch": "批量读取 VI",
            "convert_vi_folder": "批量转换文件夹",
            "subvi_agent_analysis": "子Agent解析子VI",
        }
        label = labels.get(name, "执行本地工具")
        if phase == "start":
            text = "🔧 正在{}{}…\n".format(
                label,
                "：" + display_name if display_name else "",
            )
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
            state = (
                "已完成（有降级项）"
                if value.get("degraded")
                else "已完成"
            )
            text = "✓ {}{}{}\n".format(
                state,
                label,
                "：" + display_name if display_name else "",
            )
        else:
            text = "⚠ {}未成功：{}\n".format(
                label,
                value.get("error", "请查看最终说明"),
            )

        if legacy_call:
            self.events.put(("tool", text))
            if phase == "done":
                self.events.put(
                    (
                        "tool_memory",
                        persisted_tool_memory(name, value),
                    )
                )
                self.events.put(("model_thinking", True))
            return

        stage = str(value.get("stage", "")).lower()
        status = {
            "parse": "parsing",
            "parsing": "parsing",
            "optimize": "optimizing",
            "optimizing": "optimizing",
            "review": "reviewing",
            "reviewing": "reviewing",
        }.get(stage)
        if status:
            self._queue_event(
                runtime,
                "request_status",
                status,
                request_id=request_id,
            )
        self._queue_event(
            runtime,
            "tool",
            text,
            request_id=request_id,
        )
        if phase == "done":
            self._queue_event(
                runtime,
                "tool_memory",
                persisted_tool_memory(name, value),
                request_id=request_id,
            )
            self._queue_event(
                runtime,
                "request_status",
                "running",
                request_id=request_id,
            )
            # 工具完成后会进入下一轮模型调用；重新亮起思考指示直到下一个首字。
            self._queue_event(
                runtime,
                "model_thinking",
                True,
                request_id=request_id,
            )

    def _queue_reasoning_event(
        self,
        runtime: ConversationRuntime,
        request_id: str,
        settings_snapshot: ModelSettings,
        text: str,
    ) -> None:
        if not text or runtime.current_request_id != request_id:
            return
        if settings_snapshot.show_thinking:
            self._queue_event(
                runtime,
                "thinking",
                text,
                request_id=request_id,
            )
        elif not runtime.thinking_activity_notified:
            runtime.thinking_activity_notified = True
            self._queue_event(
                runtime,
                "tool",
                "🧠 模型正在思考（Think 已隐藏）…\n",
                request_id=request_id,
            )

    def _poll_events(self) -> None:
        started = time.monotonic()
        processed = 0
        while processed < 256 and time.monotonic() - started < 0.012:
            try:
                event = DesktopEvent.coerce(self.events.get_nowait())
            except queue.Empty:
                break
            except (TypeError, ValueError):
                continue
            processed += 1
            if event.kind == "persistence_error":
                runtime = self._runtime_for(create=False)
                if runtime is not None:
                    runtime.composer_notice = "对话保存失败：{}".format(
                        event.payload
                    )
                    if runtime.conversation_id == self.active_id:
                        self.drop_hint.configure(text=runtime.composer_notice)
                continue
            runtime = self._runtime_for(
                event.conversation_id or self.active_id,
                create=False,
            )
            if runtime is None:
                if event.kind == "approval_required" and isinstance(
                    event.payload,
                    ToolApprovalRequest,
                ):
                    event.payload.resolve(False)
                continue
            if event.kind == "text_batch":
                event = DesktopEvent(
                    kind=event.kind,
                    payload=self._take_text_batch(runtime, event.request_id),
                    conversation_id=event.conversation_id,
                    request_id=event.request_id,
                    sequence=event.sequence,
                    timestamp=event.timestamp,
                )
            if not self._event_is_current(runtime, event):
                continue
            try:
                self._handle_desktop_event(runtime, event)
            except Exception as exc:
                if runtime.busy:
                    try:
                        partial = runtime.stream_buffer
                        content = (
                            partial
                            + "\n\n[桌面事件处理失败：{}]".format(exc)
                            if partial
                            else "桌面事件处理失败：{}".format(exc)
                        )
                        self._finish_stream(runtime, content, True)
                    except Exception:
                        runtime.finish("failed", str(exc))
                        self._runtime_ui_changed(runtime, "请求失败")
                continue
        runtime = self._runtime_for(create=False)
        if runtime is not None:
            self._flush_frame_stream(runtime)
        if not getattr(self, "_closing", False):
            self.root.after(25, self._poll_events)

    def _event_is_current(
        self,
        runtime: ConversationRuntime,
        event: DesktopEvent,
    ) -> bool:
        if event.request_id and event.request_id != runtime.current_request_id:
            return False
        if event.sequence:
            if event.sequence <= runtime.last_event_sequence:
                return False
            runtime.last_event_sequence = event.sequence
        return True

    def _sync_partial_message(self, runtime: ConversationRuntime) -> None:
        conversation = self._conversation_for(runtime.conversation_id)
        if conversation is None:
            return
        should_persist = False
        with self._conversation_guard():
            messages = conversation.get("messages", [])
            if not isinstance(messages, list):
                return
            for message in reversed(messages):
                if not isinstance(message, dict):
                    continue
                if (
                    message.get("role") == "assistant"
                    and str(message.get("request_id", ""))
                    == runtime.current_request_id
                ):
                    message["content"] = runtime.stream_buffer
                    message["reasoning"] = runtime.reasoning_buffer
                    break
            total_chars = len(runtime.stream_buffer) + len(runtime.reasoning_buffer)
            now = time.monotonic()
            if (
                total_chars > runtime.last_persisted_chars
                and (
                    total_chars - runtime.last_persisted_chars >= 8192
                    or now - runtime.last_persisted_at >= 1.0
                )
            ):
                runtime.last_persisted_chars = total_chars
                runtime.last_persisted_at = now
                conversation["updated_at"] = time.time()
                should_persist = True
        if should_persist:
            self._persist()

    def _apply_text_event(
        self,
        runtime: ConversationRuntime,
        kind: str,
        text: str,
        *,
        active: bool,
    ) -> None:
        if not text:
            return
        if kind == "tool":
            runtime.tool_buffer += text
            if active:
                runtime.frame_stream.append("tool", text)
        elif kind == "thinking":
            first = not runtime.reasoning_buffer
            runtime.reasoning_buffer += text
            self._sync_partial_message(runtime)
            if active:
                if first:
                    runtime.frame_stream.append("thinking_head", "Think\n")
                runtime.frame_stream.append("thinking", text)
        elif kind == "chunk":
            runtime.stream_buffer += text
            self._sync_partial_message(runtime)
            if active:
                runtime.frame_stream.append("chunk", text)

    def _handle_desktop_event(
        self,
        runtime: ConversationRuntime,
        event: DesktopEvent,
    ) -> None:
        kind = event.kind
        value = event.payload
        active = runtime.conversation_id == self.active_id
        if kind == "text_batch" and isinstance(value, list):
            runs: List[tuple[str, List[str]]] = []
            for raw in value:
                if not isinstance(raw, tuple) or len(raw) != 2:
                    continue
                item_kind, item_text = str(raw[0]), str(raw[1])
                if runs and runs[-1][0] == item_kind:
                    runs[-1][1].append(item_text)
                else:
                    runs.append((item_kind, [item_text]))
            for item_kind, parts in runs:
                self._apply_text_event(
                    runtime,
                    item_kind,
                    "".join(parts),
                    active=active,
                )
        elif kind == "folder_scanned" and isinstance(value, dict):
            self._finish_folder_scan(runtime, value)
        elif kind == "message_ready":
            self._start_request(runtime, str(value or ""))
        elif kind == "message_error":
            canceled = runtime.stop_event.is_set()
            self._restore_pending_draft(runtime)
            runtime.composer_notice = (
                "已停止发送"
                if canceled
                else "附件读取失败：{}".format(value)
            )
            runtime.finish(
                "canceled" if canceled else "failed",
                "" if canceled else str(value),
            )
            self._store_runtime_draft(runtime)
            if runtime.deleted:
                self.runtimes.pop(runtime.conversation_id, None)
            elif active and hasattr(self, "title_label"):
                self._render_active()
            self._persist()
            self._runtime_ui_changed(runtime, runtime.composer_notice)
        elif kind == "request_status":
            if runtime.busy and not runtime.stop_event.is_set():
                selected_status = str(value or "running")
                runtime.status = (
                    selected_status
                    if selected_status in BUSY_STATUSES
                    else "running"
                )
                self._refresh_conversation_list()
                if active:
                    self.drop_hint.configure(text=self._runtime_hint(runtime))
        elif kind == "approval_required" and isinstance(
            value,
            ToolApprovalRequest,
        ):
            runtime.status = "awaiting_approval"
            self._refresh_conversation_list()
            if active:
                self.drop_hint.configure(text=self._runtime_hint(runtime))
            arguments = value.arguments
            selected_path = str(
                arguments.get("vi_path")
                or arguments.get("folder_path")
                or ""
            )
            target = str(arguments.get("target") or "").upper()
            accepted = messagebox.askyesno(
                "确认转换操作",
                (
                    "Manual 模式要求在写入前确认。\n\n"
                    "操作：{}\n目标：{}\n路径：{}\n输出目录：{}\n\n是否允许执行？"
                ).format(
                    value.tool_name,
                    target or "-",
                    selected_path or "-",
                    value.output_root,
                ),
                parent=self.root,
            )
            value.resolve(accepted)
            if runtime.busy and not runtime.stop_event.is_set():
                runtime.status = "running"
            runtime.composer_notice = (
                "已批准转换操作" if accepted else "已拒绝转换操作"
            )
            self._refresh_conversation_list()
            if active:
                self.drop_hint.configure(text=self._runtime_hint(runtime))
        elif kind == "tool":
            self._apply_text_event(
                runtime,
                "tool",
                str(value or ""),
                active=active,
            )
        elif kind == "tool_memory" and isinstance(value, dict):
            conversation = self._conversation_for(runtime.conversation_id)
            if conversation:
                with self._conversation_guard():
                    messages = conversation.setdefault("messages", [])
                    if isinstance(messages, list):
                        upsert_persisted_tool_memory(messages, value)
                        conversation["updated_at"] = time.time()
                self._persist()
        elif kind == "model_thinking":
            # 工具完成→下一轮首字之间的静默期：亮起 loading 指示（仅当前对话）。
            if active:
                self._set_thinking(True)
        elif kind == "thinking":
            # 推理已开始 → 模型正在响应，关闭静默期的 loading 指示。
            if active and getattr(self, "_thinking_active", False):
                self._set_thinking(False)
            self._apply_text_event(
                runtime,
                "thinking",
                str(value or ""),
                active=active,
            )
        elif kind == "chunk":
            # 首字到达 → 关闭 loading（一次性，后续 chunk 不再触发）。
            if active and getattr(self, "_thinking_active", False):
                self._set_thinking(False)
            self._apply_text_event(
                runtime,
                "chunk",
                str(value or ""),
                active=active,
            )
        elif kind == "done":
            canceled = (
                bool(value.get("canceled"))
                if isinstance(value, dict)
                else runtime.stop_event.is_set()
            )
            if active:
                self._flush_frame_stream(runtime, drain_all=True)
            self._finish_stream(
                runtime,
                runtime.stream_buffer
                or (
                    "已停止生成。"
                    if canceled
                    else "模型没有返回内容。"
                ),
                False,
                canceled=canceled,
            )
        elif kind == "error":
            if active:
                self._flush_frame_stream(runtime, drain_all=True)
            partial = runtime.stream_buffer
            content = (
                partial + "\n\n[后续处理失败：{}]".format(value)
                if partial
                else str(value)
            )
            self._finish_stream(runtime, content, True)

    def _flush_frame_stream(
        self,
        runtime: ConversationRuntime,
        *,
        drain_all: bool = False,
    ) -> None:
        if runtime.conversation_id != self.active_id:
            runtime.frame_stream.clear()
            return
        if not runtime.frame_stream.pending_segments:
            return
        self.chat.configure(state="normal")
        try:
            while runtime.frame_stream.pending_segments:
                segments = runtime.frame_stream.drain(
                    max_segments=256 if drain_all else 64,
                    max_chars=262144 if drain_all else 32768,
                )
                if not segments:
                    break
                for segment in segments:
                    tag = {
                        "chunk": "body",
                        "thinking": "thinking",
                        "thinking_head": "thinking_head",
                        "tool": "tool",
                        "error": "error",
                    }.get(segment.kind, "body")
                    self.chat.insert("end", segment.text, tag)
                if not drain_all:
                    break
        finally:
            self.chat.configure(state="disabled")
            self.chat.see("end")

    def _finish_folder_scan(
        self,
        runtime: ConversationRuntime,
        value: Dict[str, object],
    ) -> None:
        if runtime.deleted:
            return
        path = Path(str(value.get("path", ""))).resolve()
        scan_id = str(value.get("scan_id", ""))
        if scan_id:
            runtime.folder_scan_cancel_events.pop(scan_id, None)
            runtime.folder_scan_futures.pop(scan_id, None)
        target = next(
            (
                item
                for item in runtime.vi_folders
                if Path(str(item.get("path"))).resolve() == path
                and (
                    not scan_id
                    or str(item.get("scan_id", "")) == scan_id
                )
            ),
            None,
        )
        if target is None:
            return
        count = _nonnegative_int(value.get("count", 0))
        error = str(value.get("error", ""))
        if error or count <= 0:
            runtime.vi_folders.remove(target)
            runtime.composer_notice = (
                "文件夹扫描失败：{}".format(error)
                if error
                else "所选文件夹中未发现 VI"
            )
            self._store_runtime_draft(runtime)
            self._persist()
            if runtime.conversation_id == self.active_id:
                self.drop_hint.configure(text=runtime.composer_notice)
                self._render_attachments()
            return
        target["count"] = count
        target["pending"] = False
        if count > 50:
            target["needs_confirmation"] = True
        self._store_runtime_draft(runtime)
        self._persist()
        if count > 50:
            if runtime.conversation_id != self.active_id:
                return
            self._confirm_large_vi_folders(runtime)
            return
        if runtime.conversation_id == self.active_id:
            self.drop_hint.configure(text="已发现 {} 个 VI".format(count))
            self._render_attachments()

    def _confirm_large_vi_folders(
        self,
        runtime: Optional[ConversationRuntime],
    ) -> None:
        if runtime is None or runtime.conversation_id != self.active_id:
            return
        target = next(
            (
                item
                for item in runtime.vi_folders
                if bool(item.get("needs_confirmation"))
            ),
            None,
        )
        if target is None:
            return
        count = int(target.get("count", 0))
        folder = Path(str(target.get("path", "")))
        conversation = self._conversation_for(runtime.conversation_id) or {}
        accepted = messagebox.askyesno(
            "确认批量解析",
            "对话“{}”中的文件夹 {} 递归发现 {} 个 VI。真实解析可能耗时较长，是否仍添加？".format(
                conversation.get("title", "新对话"),
                folder.name,
                count,
            ),
            parent=self.root,
        )
        if accepted:
            target.pop("needs_confirmation", None)
            self.drop_hint.configure(text="已发现 {} 个 VI".format(count))
        else:
            runtime.vi_folders.remove(target)
            self.drop_hint.configure(text="已取消大型 VI 文件夹")
        self._store_runtime_draft(runtime)
        self._persist()
        self._render_attachments()

    def _finish_stream(
        self,
        runtime: ConversationRuntime,
        content: str,
        error: bool,
        *,
        canceled: Optional[bool] = None,
    ) -> None:
        request_id = runtime.current_request_id
        render_start = runtime.stream_render_start
        snapshot = runtime.settings_snapshot or self.settings
        reasoning = runtime.reasoning_buffer
        tool_activity = runtime.tool_buffer
        registry = runtime.tool_registry
        if canceled is None:
            canceled = runtime.stop_event.is_set()
        # 兜底关闭思考指示，避免空响应/出错时进度条一直转（仅当前对话）。
        if runtime.conversation_id == self.active_id and getattr(
            self,
            "_thinking_active",
            False,
        ):
            self._set_thinking(False)
        final_status = "failed" if error else ("canceled" if canceled else "completed")
        conversation = self._conversation_for(runtime.conversation_id)
        if conversation:
            with self._conversation_guard():
                messages = conversation.setdefault("messages", [])
                if isinstance(messages, list):
                    assistant_found = False
                    for message in messages:
                        if not isinstance(message, dict):
                            continue
                        if str(message.get("request_id", "")) != request_id:
                            continue
                        message["status"] = final_status
                        if message.get("role") == "assistant":
                            message["content"] = content
                            message["reasoning"] = reasoning
                            message["tool_activity"] = tool_activity
                            message["error"] = error
                            assistant_found = True
                    if not assistant_found:
                        messages.append(
                            {
                                "role": "assistant",
                                "content": content,
                                "reasoning": reasoning,
                                "tool_activity": tool_activity,
                                "error": error,
                                "request_id": request_id,
                                "status": final_status,
                                "model": snapshot.model,
                                "provider": snapshot.provider,
                            }
                        )
                conversation["updated_at"] = time.time()
        if registry is not None:
            try:
                registry.close()
            except Exception:
                pass
        runtime.finish(final_status, content if error else "")
        if runtime.deleted:
            self.runtimes.pop(runtime.conversation_id, None)
            self._persist()
            return
        if runtime.conversation_id == self.active_id and render_start:
            self.chat.configure(state="normal")
            self.chat.delete(render_start, "end")
            self.chat.insert(
                "end",
                "LV Agent · {}\n".format(snapshot.model),
                "assistant_head",
            )
            if snapshot.show_thinking and reasoning:
                self.chat.insert("end", "Think\n", "thinking_head")
                self.chat.insert(
                    "end",
                    reasoning + "\n",
                    "thinking",
                )
            if tool_activity:
                self.chat.insert("end", tool_activity, "tool")
            self._insert_content(content, error)
            self.chat.configure(state="disabled")
            self.chat.see("end")
        elif runtime.conversation_id == self.active_id:
            self._render_active()
        self._runtime_ui_changed(
            runtime,
            "请求失败" if error else ("已停止生成" if canceled else "请求已完成"),
        )
        self._persist()

    def _runtime_ui_changed(
        self,
        runtime: ConversationRuntime,
        hint: str = "",
    ) -> None:
        self._refresh_conversation_list()
        if runtime.conversation_id != self.active_id:
            return
        self._set_busy_ui(runtime.busy)
        self.drop_hint.configure(text=hint or self._runtime_hint(runtime))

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

    def _cancel_pulse_schedule(self) -> None:
        pulse_after_id = getattr(self, "_pulse_after_id", None)
        if pulse_after_id is not None:
            after_cancel = getattr(self.root, "after_cancel", None)
            if callable(after_cancel):
                try:
                    after_cancel(pulse_after_id)
                except tk.TclError:
                    pass
        self._pulse_after_id = None

    def _start_pulse(self) -> None:
        """开始当前生成行的脉冲指示；幂等。"""
        self._cancel_pulse_schedule()
        self._pulse_phase = 0
        self._pulse_after_id = self.root.after(350, self._pulse_tick)

    def _pulse_tick(self) -> None:
        self._pulse_after_id = None
        try:
            # phase0 架构下没有全局 sending_conversation_id：优先脉冲正在生成的对话，
            # 其次是当前激活对话。
            target_id = ""
            for candidate in self.runtimes.values():
                if candidate.busy:
                    target_id = candidate.conversation_id
                    break
            target_id = target_id or self.active_id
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
        self._cancel_pulse_schedule()
        if hasattr(self, "conversation_list"):
            try:
                self._refresh_conversation_list()
            except tk.TclError:
                pass

    def _set_busy_ui(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        self.new_button.configure(state="normal")
        self.conversation_list.configure(state="normal")
        self.attach_button.configure(state=state)
        self.folder_button.configure(state=state)
        permission_button = getattr(self, "permission_button", None)
        if permission_button is not None:
            permission_button.configure(state=state)
        self.input.configure(state=state)
        self.send_button.configure(state=state)
        controls = getattr(self, "agent_controls", None)
        if controls is not None:
            controls.set_enabled(not busy)
        if busy:
            runtime = self._runtime_for(create=False)
            stopping = bool(runtime and runtime.status == "stopping")
            self.stop_button.configure(
                text="正在停止…" if stopping else "停止 ■",
                state="disabled" if stopping else "normal",
            )
            self.send_button.pack_forget()
            self.stop_button.pack(side="right")
            self._start_pulse()
        else:
            self.stop_button.configure(text="停止 ■", state="normal")
            self.stop_button.pack_forget()
            self.send_button.pack(side="right")
            self._stop_pulse()

    def _cancel_runtime(
        self,
        runtime: ConversationRuntime,
        *,
        force: bool = False,
        request_id: str = "",
        refresh_ui: bool = True,
    ) -> bool:
        expected_request_id = request_id or runtime.current_request_id
        if expected_request_id != runtime.current_request_id:
            return False
        if not runtime.busy and not force:
            return False
        registry = runtime.tool_registry
        client = runtime.client
        worker = runtime.worker
        was_preparing = runtime.status == "preparing"
        runtime.status = "stopping"
        runtime.stop_event.set()
        canceled_tool = False
        if registry is not None:
            try:
                canceled_tool = bool(registry.cancel_current(force=force))
            except Exception:
                canceled_tool = False
        if client is not None:
            try:
                client.cancel()
            except Exception:
                pass
        scheduler = getattr(self, "request_scheduler", None)
        canceled_worker = False
        try:
            if scheduler is not None:
                canceled_worker = bool(scheduler.cancel(worker))
            else:
                cancel = getattr(worker, "cancel", None)
                canceled_worker = bool(callable(cancel) and cancel())
        except Exception:
            canceled_worker = False
        if canceled_worker:
            self._queue_event(
                runtime,
                "message_error" if was_preparing else "done",
                "canceled" if was_preparing else {"canceled": True},
                request_id=expected_request_id,
            )
        if refresh_ui:
            self._refresh_conversation_list()
        return canceled_tool

    def _stop(self) -> None:
        if not hasattr(self, "runtimes") or not hasattr(self, "active_id"):
            self._stop_legacy_request()
            return

        runtime = self._runtime_for(create=False)
        if runtime is None or not runtime.busy:
            return
        self._cancel_runtime(runtime)
        self.stop_button.configure(text="正在停止…", state="disabled")
        request_id = runtime.current_request_id
        self.root.after(
            2500,
            lambda selected=runtime, expected=request_id: self._force_stop_if_needed(
                selected,
                expected,
            ),
        )

    def _stop_legacy_request(self) -> None:
        if not getattr(self, "busy", False):
            return
        self.stop_event.set()
        self.tool_registry.cancel_current()
        client = getattr(self, "request_client", None)
        if client is not None:
            client.cancel()
        self.stop_button.configure(text="正在停止…", state="disabled")
        self.root.after(2500, self._force_stop_legacy_if_needed)

    def _force_stop_legacy_if_needed(self) -> None:
        if not getattr(self, "busy", False) or not self.stop_event.is_set():
            return
        self.stop_button.configure(
            text="正在强制中止 LabVIEW…",
            state="disabled",
        )
        threading.Thread(
            target=self._force_stop_legacy_worker,
            daemon=True,
        ).start()

    def _force_stop_legacy_worker(self) -> None:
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
                (
                    "tool",
                    "⚠ 强制停止 LabVIEW 时出现问题：{}\n".format(exc),
                )
            )

    def _force_stop_if_needed(
        self,
        runtime: ConversationRuntime,
        request_id: str,
    ) -> None:
        if (
            request_id != runtime.current_request_id
            or not runtime.busy
            or not runtime.stop_event.is_set()
        ):
            return
        if runtime.conversation_id == self.active_id:
            self.stop_button.configure(
                text="正在强制中止 LabVIEW…",
                state="disabled",
            )
        threading.Thread(
            target=self._force_stop_worker,
            args=(runtime, request_id),
            daemon=True,
        ).start()
        self.root.after(
            1000,
            lambda selected=runtime, expected=request_id: self._detach_request_if_needed(
                selected,
                expected,
            ),
        )

    def _detach_request_if_needed(
        self,
        runtime: ConversationRuntime,
        request_id: str,
    ) -> None:
        if request_id != runtime.current_request_id or not runtime.busy:
            return
        self._queue_event(
            runtime,
            "tool",
            "■ 后台操作未响应取消，已从当前对话分离。\n",
            request_id=request_id,
        )
        self._queue_event(
            runtime,
            "done",
            {"canceled": True, "detached": True},
            request_id=request_id,
        )

    def _force_stop_worker(
        self,
        runtime: ConversationRuntime,
        request_id: str,
    ) -> None:
        try:
            forced = self._cancel_runtime(
                runtime,
                force=True,
                request_id=request_id,
                refresh_ui=False,
            )
            if forced and request_id == runtime.current_request_id:
                self._queue_event(
                    runtime,
                    "tool",
                    "■ 当前 LabVIEW COM 调用未及时退出，已强制关闭 LabVIEW。\n",
                    request_id=request_id,
                )
        except Exception as exc:
            if request_id == runtime.current_request_id:
                self._queue_event(
                    runtime,
                    "tool",
                    "⚠ 强制停止 LabVIEW 时出现问题：{}\n".format(exc),
                    request_id=request_id,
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

    def _save_agent_preferences(self) -> None:
        try:
            self.settings.save_local()
        except (OSError, RuntimeError) as exc:
            runtime = self._runtime_for(create=False)
            if runtime is not None:
                runtime.composer_notice = "模型偏好保存失败：{}".format(exc)
                if runtime.conversation_id == self.active_id:
                    self.drop_hint.configure(text=runtime.composer_notice)

    def _on_agent_mode_changed(self, mode_key: str) -> None:
        self.settings.agent_mode = AgentMode.parse(mode_key).value
        self._save_agent_preferences()
        self._update_model_status()

    def _on_agent_model_changed(self, model_name: str) -> None:
        try:
            apply_known_model(self.settings, model_name)
        except ValueError as exc:
            messagebox.showerror("模型切换失败", str(exc), parent=self.root)
            self._update_model_status()
            return
        self._save_agent_preferences()
        self._update_model_status()
        if not self.settings.api_key:
            self.root.after(0, self._open_settings)

    def _on_agent_effort_changed(self, effort_name: str) -> None:
        self.settings.reasoning_effort = effort_name
        self._save_agent_preferences()
        self._update_model_status()

    def _on_agent_thinking_changed(self, enabled: bool) -> None:
        self.settings.thinking_enabled = bool(enabled)
        self._save_agent_preferences()
        self._update_model_status()

    def _apply_settings(self, settings: ModelSettings) -> None:
        self.settings = settings
        self._update_model_status()
        self._render_active()

    def _update_model_status(self) -> None:
        ready = bool(self.settings.api_key and self.settings.base_url and self.settings.model)
        display_model = display_model_name(
            self.settings.model,
            self.settings.provider,
        )
        sidebar_text = "{} · {}".format(self.settings.provider, display_model)
        if len(sidebar_text) > 27:
            sidebar_text = sidebar_text[:26] + "…"
        self.status_dot.configure(fg="#42d7a1" if ready else "#7f8c93")
        self.status_label.configure(text=sidebar_text)
        self.model_label.configure(
            text="{}  /  {}  /  {}".format(
                self.settings.provider,
                display_model,
                self.settings.reasoning_effort,
            )
        )
        controls = getattr(self, "agent_controls", None)
        if controls is not None:
            controls.sync(
                mode=self.settings.agent_mode,
                model=self.settings.model,
                effort=self.settings.reasoning_effort,
                thinking_enabled=self.settings.thinking_enabled,
                provider=self.settings.provider,
            )

    def _persist(self, *, immediate: bool = False) -> None:
        try:
            self.persistence_writer.submit(self.conversations)
            if immediate:
                self.persistence_writer.flush(timeout=5.0)
        except RuntimeError:
            if not self.persistence_writer.is_alive:
                try:
                    save_conversations(self._conversation_snapshot())
                except OSError:
                    pass

    def _drain_events_for_shutdown(
        self,
        *,
        max_events: int = 8192,
        max_seconds: float = 0.25,
    ) -> None:
        deadline = time.monotonic() + max(0.01, max_seconds)
        processed = 0
        while processed < max_events and time.monotonic() < deadline:
            try:
                event = DesktopEvent.coerce(self.events.get_nowait())
            except queue.Empty:
                return
            except (TypeError, ValueError):
                continue
            processed += 1
            if event.kind == "approval_required" and isinstance(
                event.payload,
                ToolApprovalRequest,
            ):
                event.payload.resolve(False)
                continue
            if event.kind in {"persistence_error", "folder_scanned"}:
                continue
            runtime = self._runtime_for(
                event.conversation_id or self.active_id,
                create=False,
            )
            if runtime is None:
                if event.kind == "approval_required" and isinstance(
                    event.payload,
                    ToolApprovalRequest,
                ):
                    event.payload.resolve(False)
                continue
            if event.kind == "text_batch":
                event = DesktopEvent(
                    kind=event.kind,
                    payload=self._take_text_batch(runtime, event.request_id),
                    conversation_id=event.conversation_id,
                    request_id=event.request_id,
                    sequence=event.sequence,
                    timestamp=event.timestamp,
                )
            if not self._event_is_current(runtime, event):
                continue
            try:
                self._handle_desktop_event(runtime, event)
            except Exception:
                continue

    def _close(self) -> None:
        self._closing = True
        try:
            self._stop_pulse()
            try:
                self._capture_active_draft()
            except Exception:
                pass
            runtimes = list(self.runtimes.values())
            for runtime in runtimes:
                try:
                    self._store_runtime_draft(runtime)
                except Exception:
                    pass
                self._cancel_folder_scans(runtime)
                if runtime.busy:
                    try:
                        self._cancel_runtime(runtime, refresh_ui=False)
                    except Exception:
                        runtime.stop_event.set()
            try:
                self.io_scheduler.close(wait=False)
            except Exception:
                pass
            try:
                self.request_scheduler.close(wait=False)
            except Exception:
                pass
            self._drain_events_for_shutdown()
            for runtime in runtimes:
                registry = runtime.tool_registry
                if registry is not None:
                    try:
                        registry.close()
                    except Exception:
                        pass
            try:
                if self.file_drop is not None:
                    self.file_drop.close()
            except Exception:
                pass
            try:
                self.com_broker.force_cancel()
            except Exception:
                pass
            try:
                self.com_broker.close(wait=False, cancel_pending=True)
            except Exception:
                pass
            self._persist()
            try:
                closed = self.persistence_writer.close(timeout=None)
            except Exception:
                closed = False
            if not closed and not self.persistence_writer.is_alive:
                try:
                    save_conversations(self._conversation_snapshot())
                except (OSError, TypeError, ValueError):
                    pass
        finally:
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
