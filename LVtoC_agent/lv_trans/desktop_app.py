"""Windows desktop conversation workspace for GLM and compatible LLMs."""

from __future__ import annotations

import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .desktop_client import (
    CompatibleChatClient,
    ModelSettings,
    load_conversations,
    save_conversations,
)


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
        self.geometry("620x700")
        self.minsize(560, 620)
        self.transient(parent)
        self.grab_set()
        self.on_save = on_save

        self.provider = tk.StringVar(value=settings.provider)
        self.base_url = tk.StringVar(value=settings.base_url)
        self.model = tk.StringVar(value=settings.model)
        self.api_key = tk.StringVar(value=settings.api_key)
        self.timeout = tk.StringVar(value=str(settings.timeout_seconds))
        self.temperature = tk.StringVar(value=str(settings.temperature))
        self.show_key = tk.BooleanVar(value=False)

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
            text="默认适配 GLM，也可连接任何兼容 Chat Completions 协议的模型。",
            bg=WHITE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 10),
        ).pack(anchor="w", pady=(7, 0))

        body = tk.Frame(self, bg=WHITE)
        body.pack(fill="both", expand=True, padx=32)

        self._label(body, "模型提供方")
        provider = ttk.Combobox(
            body,
            textvariable=self.provider,
            values=("GLM", "通用兼容"),
            state="readonly",
            font=("Microsoft YaHei UI", 10),
        )
        provider.pack(fill="x", ipady=5, pady=(0, 14))
        provider.bind("<<ComboboxSelected>>", self._provider_changed)

        self._entry(body, "服务地址", self.base_url)
        self._entry(body, "模型名称", self.model)

        self._label(body, "API Key（仅当前进程，不写入本地文件）")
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
        tk.Checkbutton(
            key_row,
            text="显示",
            variable=self.show_key,
            command=self._toggle_key,
            bg=WHITE,
            activebackground=WHITE,
            fg=INK,
        ).pack(side="left", padx=(10, 0))

        numbers = tk.Frame(body, bg=WHITE)
        numbers.pack(fill="x", pady=(0, 14))
        left = tk.Frame(numbers, bg=WHITE)
        right = tk.Frame(numbers, bg=WHITE)
        left.pack(side="left", fill="x", expand=True, padx=(0, 7))
        right.pack(side="left", fill="x", expand=True, padx=(7, 0))
        self._entry(left, "超时（秒）", self.timeout, bottom=0)
        self._entry(right, "Temperature", self.temperature, bottom=0)

        self._label(body, "Agent 系统提示词")
        self.prompt = ScrolledText(
            body,
            height=8,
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
        if self.provider.get() == "GLM":
            self.base_url.set("https://open.bigmodel.cn/api/paas/v4")
            if not self.model.get().strip():
                self.model.set("glm-5.2")

    def _toggle_key(self) -> None:
        self.key_entry.configure(show="" if self.show_key.get() else "●")

    def _save(self) -> None:
        try:
            timeout = max(1, int(self.timeout.get()))
            temperature = float(self.temperature.get())
        except ValueError:
            messagebox.showerror("配置错误", "超时必须为整数，Temperature 必须为数字。", parent=self)
            return
        if not self.base_url.get().strip() or not self.model.get().strip():
            messagebox.showerror("配置错误", "请填写服务地址和模型名称。", parent=self)
            return
        settings = ModelSettings(
            provider=self.provider.get().strip() or "通用兼容",
            base_url=self.base_url.get().strip(),
            model=self.model.get().strip(),
            api_key=self.api_key.get().strip(),
            timeout_seconds=timeout,
            temperature=temperature,
            system_prompt=self.prompt.get("1.0", "end-1c").strip(),
        )
        settings.save_non_secret()
        self.on_save(settings)
        self.destroy()


class LVAgentDesktop:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("LV Agent · 大模型工作台")
        self.root.configure(bg=PAPER)
        self.root.geometry("1180x780")
        self.root.minsize(940, 640)

        self.settings = ModelSettings.load()
        self.conversations: List[Dict[str, object]] = load_conversations()
        self.active_id: Optional[str] = None
        self.attachments: List[Path] = []
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False
        self.stream_buffer = ""
        self.sending_conversation_id: Optional[str] = None

        self._build_ui()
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
        tk.Button(
            status_frame,
            text="⚙",
            command=self._open_settings,
            bg=NAVY_LIGHT,
            fg="white",
            activebackground="#234151",
            relief="flat",
            width=3,
        ).pack(side="right")

        self.main = tk.Frame(self.root, bg=PAPER)
        self.main.pack(side="left", fill="both", expand=True)
        header = tk.Frame(self.main, bg=PAPER, height=68, highlightbackground=LINE, highlightthickness=1)
        header.pack(fill="x")
        header.pack_propagate(False)
        self.title_label = tk.Label(header, text="新对话", bg=PAPER, fg=INK, font=("Microsoft YaHei UI", 11, "bold"))
        self.title_label.pack(side="left", padx=30)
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
        self.chat.tag_configure("empty_title", foreground=INK, font=("Microsoft YaHei UI", 25, "bold"), justify="center", spacing1=80, spacing3=12)
        self.chat.tag_configure("empty_body", foreground=MUTED, font=("Microsoft YaHei UI", 10), justify="center", spacing3=20)

        composer_wrap = tk.Frame(self.main, bg=PAPER)
        composer_wrap.pack(fill="x", padx=34, pady=(7, 18))
        self.attachment_label = tk.Label(composer_wrap, text="", bg=PAPER, fg=CYAN_DARK, font=("Microsoft YaHei UI", 8), anchor="w")
        self.attachment_label.pack(fill="x")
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
        actions = tk.Frame(composer, bg=WHITE)
        actions.pack(fill="x", padx=10, pady=(0, 9))
        self.attach_button = tk.Button(actions, text="＋ 添加上下文", command=self._attach_files, bg=WHITE, fg=INK, relief="flat", font=("Microsoft YaHei UI", 8))
        self.attach_button.pack(side="left")
        tk.Label(actions, text="Enter 发送 · Shift + Enter 换行", bg=WHITE, fg="#90999d", font=("Microsoft YaHei UI", 8)).pack(side="left", padx=12)
        self.send_button = tk.Button(actions, text="发送 ↑", command=self._send, bg=CYAN, fg=NAVY, activebackground="#3ac8d7", relief="flat", font=("Microsoft YaHei UI", 9, "bold"), padx=17, pady=7)
        self.send_button.pack(side="right")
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
            self.chat.configure(state="disabled")
            return
        self.title_label.configure(text=str(conversation.get("title", "新对话")))
        messages = conversation.get("messages", [])
        if not isinstance(messages, list) or not messages:
            self.chat.insert("end", "把复杂的 VI，变成清晰的代码\n", "empty_title")
            self.chat.insert("end", "默认连接 GLM，也可切换到其他兼容模型。\n描述目标、粘贴伪代码，或添加文本文件开始对话。", "empty_body")
        else:
            for message in messages:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                self.chat.insert("end", "你\n" if role == "user" else "LV Agent\n", "user_head" if role == "user" else "assistant_head")
                self._insert_content(str(message.get("content", "")), bool(message.get("error")))
        self.chat.configure(state="disabled")
        self.chat.see("end")

    def _attach_files(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="选择文本或代码文件",
            filetypes=[
                ("文本与代码", "*.txt *.md *.json *.py *.c *.h *.hpp *.xml"),
                ("所有文件", "*.*"),
            ],
        )
        accepted: List[Path] = []
        for raw in paths[:4]:
            path = Path(raw)
            try:
                if path.stat().st_size <= 256 * 1024:
                    accepted.append(path)
            except OSError:
                continue
        self.attachments = accepted
        self.attachment_label.configure(
            text="已添加：" + "、".join(path.name for path in accepted) if accepted else ""
        )

    def _on_enter(self, event: tk.Event) -> Optional[str]:
        if event.state & 0x0001:
            return None
        self._send()
        return "break"

    def _send(self) -> None:
        if self.busy:
            return
        conversation = self._active()
        if not conversation:
            return
        text = self.input.get("1.0", "end-1c").strip()
        file_blocks = []
        for path in self.attachments:
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            file_blocks.append("\n\n文件：{}\n```\n{}\n```".format(path.name, content))
        text += "".join(file_blocks)
        if not text:
            return
        if not self.settings.api_key:
            self._open_settings()
            return

        messages = conversation.setdefault("messages", [])
        assert isinstance(messages, list)
        messages.append({"role": "user", "content": text})
        if str(conversation.get("title")) == "新对话":
            conversation["title"] = text.replace("\n", " ")[:24]
        conversation["updated_at"] = time.time()
        self.input.delete("1.0", "end")
        self.attachments = []
        self.attachment_label.configure(text="")
        self._persist()
        self._refresh_conversation_list()
        self._render_active()

        self.busy = True
        self.stream_buffer = ""
        self.sending_conversation_id = self.active_id
        self.stop_event = threading.Event()
        self._set_busy_ui(True)
        self.chat.configure(state="normal")
        self.chat.insert("end", "LV Agent · {}\n".format(self.settings.model), "assistant_head")
        self.chat.configure(state="disabled")
        self.chat.see("end")
        history = [
            {"role": str(item.get("role")), "content": str(item.get("content", ""))}
            for item in messages[-40:]
            if isinstance(item, dict)
        ]
        threading.Thread(target=self._request_worker, args=(history,), daemon=True).start()

    def _request_worker(self, history: List[Dict[str, str]]) -> None:
        try:
            client = CompatibleChatClient(self.settings)
            for chunk in client.stream(history, self.stop_event):
                self.events.put(("chunk", chunk))
            self.events.put(("done", None))
        except Exception as exc:  # UI boundary: show a concise provider error.
            self.events.put(("error", str(exc)))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "chunk":
                    self.stream_buffer += str(value)
                    self.chat.configure(state="normal")
                    self.chat.insert("end", str(value), "body")
                    self.chat.configure(state="disabled")
                    self.chat.see("end")
                elif kind == "done":
                    self._finish_stream(self.stream_buffer or ("已停止生成。" if self.stop_event.is_set() else "模型没有返回内容。"), False)
                elif kind == "error":
                    self._finish_stream(str(value), True)
        except queue.Empty:
            pass
        self.root.after(80, self._poll_events)

    def _finish_stream(self, content: str, error: bool) -> None:
        conversation = next(
            (item for item in self.conversations if str(item.get("id")) == self.sending_conversation_id),
            None,
        )
        if conversation:
            messages = conversation.setdefault("messages", [])
            if isinstance(messages, list):
                messages.append({"role": "assistant", "content": content, "error": error})
            conversation["updated_at"] = time.time()
        self.busy = False
        self._set_busy_ui(False)
        self._persist()
        self._render_active()

    def _set_busy_ui(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        self.new_button.configure(state=state)
        self.conversation_list.configure(state=state)
        self.attach_button.configure(state=state)
        self.send_button.configure(state=state)
        if busy:
            self.send_button.pack_forget()
            self.stop_button.pack(side="right")
        else:
            self.stop_button.configure(text="停止 ■", state="normal")
            self.stop_button.pack_forget()
            self.send_button.pack(side="right")

    def _stop(self) -> None:
        self.stop_event.set()
        self.stop_button.configure(text="正在停止…", state="disabled")

    def _open_settings(self) -> None:
        if self.busy:
            return
        SettingsDialog(self.root, self.settings, self._apply_settings)

    def _apply_settings(self, settings: ModelSettings) -> None:
        self.settings = settings
        self._update_model_status()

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
        self._persist()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    LVAgentDesktop(root)
    root.mainloop()


if __name__ == "__main__":
    main()
