"""可重入审计工具入口：主窗口图形界面 + 命令行双模式。

用法（默认 64 位 Python/LabVIEW；显式 32 位须同时匹配解释器与工具目录）：
    python -B scripts/run_reentrancy_audit.py            # 无参数时启动主窗口
    python -B scripts/run_reentrancy_audit.py <目录或单个 .vi> [-o 输出目录]

退出码：0=完成；1=PARTIAL/运行失败；2=参数/环境错误。
"""

from __future__ import annotations

import argparse
import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path

from lv_trans.audit import DEFAULT_MAX_VIS, run_audit
from lv_trans.bridge.client import ViAdvisorError


def _ensure_utf8_stdout() -> None:
    """Best-effort UTF-8 stdout for CJK report paths under cp936 consoles."""

    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:  # windowed exe / pythonw: 无控制台
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 编码兜底不致命
            pass


def _say(message: str) -> None:
    """print 的窗口模式安全版本：无控制台时静默丢弃。"""

    if sys.stdout is None:
        return
    try:
        print(message)
    except Exception:  # noqa: BLE001 - 输出失败不致命
        pass


def _say_err(message: str) -> None:
    if sys.stderr is None:
        return
    try:
        print(message, file=sys.stderr)
    except Exception:  # noqa: BLE001 - 输出失败不致命
        pass


def _fatal_box(message: str) -> None:
    """无控制台（windowed exe）时用 Win32 弹窗兜底展示致命错误。"""

    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "ReentrancyAudit", 0x10)
    except Exception:  # noqa: BLE001 - 弹窗失败只能放弃
        pass


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"max-vis 必须是整数: {value!r}") from None
    if number <= 0:
        raise argparse.ArgumentTypeError(f"max-vis 必须为正: {number}")
    return number


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_reentrancy_audit.py",
        description="只读扫描 VI 可重入模式，输出 Excel+JSON 报告（不修改任何 VI）。",
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="目标目录或单个 .vi；省略时启动图形主窗口",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="报告输出目录（默认：源码运行 output/reentrancy_audit/，exe 运行 exe 所在目录）",
    )
    parser.add_argument(
        "--max-vis",
        type=_positive_int,
        default=DEFAULT_MAX_VIS,
        help=f"最多探测的 VI 数量（默认 {DEFAULT_MAX_VIS}）",
    )
    parser.add_argument(
        "--extra-skip-dir",
        action="append",
        default=[],
        metavar="DIR",
        help="额外按目录跳过的依赖根（可多次）",
    )
    parser.add_argument(
        "--probe-external",
        action="store_true",
        default=True,
        help="探测安装目录下的依赖（vi.lib 等；NI 核心库仅作上下游判定触发源，不进候选表）"
        "（默认开启；--no-probe-external 关闭以加速扫描）",
    )
    parser.add_argument(
        "--no-probe-external",
        dest="probe_external",
        action="store_false",
        help="关闭安装目录依赖探测",
    )
    return parser


class AuditGui:
    """审计主窗口：选目标、看进度、定位报告。"""

    def __init__(self, root) -> None:  # noqa: ANN001 - tk.Tk
        import tkinter as tk
        from tkinter import scrolledtext, ttk

        from lv_trans.audit.reentrancy import _default_output_root

        self.root = root
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.done: dict[str, object] = {}
        self.running = False

        root.title("VI 可重入审计（只读）")
        root.geometry("920x680")
        root.minsize(720, 560)
        root.configure(background="#f4f6fb")
        style = ttk.Style(root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TFrame", background="#ffffff")
        style.configure("TLabel", background="#ffffff", foreground="#16233d", font=("Microsoft YaHei UI", 10))
        style.configure("Hint.TLabel", foreground="#53647e", font=("Microsoft YaHei UI", 9))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 15, "bold"))
        style.configure("Section.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TCheckbutton", background="#ffffff", foreground="#16233d")
        style.configure("TButton", padding=(10, 5), background="#f5f7fc", bordercolor="#b8c6dc", foreground="#16233d")
        style.configure("Primary.TButton", background="#2456ce", foreground="#ffffff", padding=(16, 7))
        style.map("Primary.TButton", background=[("disabled", "#dfe5ef"), ("active", "#1742af")],
                  foreground=[("disabled", "#53647e")])
        style.configure("Horizontal.TProgressbar", background="#2456ce", troughcolor="#e1eaff",
                        borderwidth=0, thickness=7)
        header = ttk.Frame(root, padding=(20, 14))
        header.pack(fill="x")
        ttk.Label(header, text="VI 可重入审计", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="只读扫描，不运行、保存或修改 VI", style="Hint.TLabel").pack(side="right")

        form = ttk.Frame(root, padding=(18, 12))
        form.pack(fill="x", padx=16, pady=(12, 0))
        form.columnconfigure(1, weight=1)
        for row, label in enumerate(("扫描目标", "报告目录", "探测上限")):
            ttk.Label(form, text=label, style="Section.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 16))
        self.target_var = tk.StringVar(master=root)
        self.target_entry = ttk.Entry(form, textvariable=self.target_var, state="readonly")
        self.target_entry.grid(row=0, column=1, sticky="ew", pady=5)
        self.folder_btn = ttk.Button(form, text="选择文件夹…", command=self._pick_folder)
        self.folder_btn.grid(row=0, column=2, padx=8)
        self.file_btn = ttk.Button(form, text="选择 VI 文件…", command=self._pick_file)
        self.file_btn.grid(row=0, column=3)
        self.out_var = tk.StringVar(master=root)
        self.output_entry = ttk.Entry(form, textvariable=self.out_var)
        self.output_entry.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 8), pady=6)
        self.out_btn = ttk.Button(form, text="浏览…", command=self._pick_output)
        self.out_btn.grid(row=1, column=3, sticky="ew")

        options = ttk.Frame(form)
        options.grid(row=2, column=1, columnspan=3, sticky="ew", pady=5)
        self.maxvis_var = tk.IntVar(master=root, value=DEFAULT_MAX_VIS)
        self.limit = ttk.Spinbox(options, from_=1, to=1_000_000, textvariable=self.maxvis_var, width=9)
        self.limit.pack(side="left")
        self.probe_external_var = tk.BooleanVar(master=root, value=True)
        self.probe = ttk.Checkbutton(options, text="探测安装目录依赖（vi.lib 等）", variable=self.probe_external_var)
        self.probe.pack(side="left", padx=16)
        hint = f"留空时输出到 …\\{_default_output_root().name}，生成 Excel 和 JSON。NI 核心库仅用于判定。"
        ttk.Label(form, text=hint, style="Hint.TLabel", wraplength=520).grid(
            row=3, column=1, columnspan=3, sticky="w", pady=(4, 0))

        run = ttk.Frame(root, padding=(18, 10))
        run.pack(fill="x", padx=16, pady=(2, 0))
        self.start_btn = ttk.Button(run, text="开始扫描", style="Primary.TButton", command=self._start)
        self.start_btn.pack(side="right", padx=(12, 0))
        self.status_var = tk.StringVar(master=root, value="就绪，请选择文件夹或 VI 文件")
        ttk.Label(run, textvariable=self.status_var).pack(anchor="w")
        self.progress = ttk.Progressbar(run, mode="determinate")
        self.progress.pack(fill="x", pady=(6, 0))

        self.result_frame = ttk.Frame(root, padding=(18, 10))
        self.excel_var = tk.StringVar(master=root)
        actions = ttk.Frame(self.result_frame)
        actions.pack(side="right")
        ttk.Button(actions, text="打开 Excel", command=self._open_excel).pack(side="left", padx=8)
        ttk.Button(actions, text="打开报告目录", command=self._open_folder).pack(side="left")
        ttk.Label(self.result_frame, textvariable=self.excel_var, style="Section.TLabel").pack(side="left")

        log_panel = ttk.Frame(root, padding=(18, 12))
        log_panel.pack(fill="both", expand=True, padx=16, pady=12)
        self.log_panel = log_panel
        ttk.Label(log_panel, text="扫描记录", style="Section.TLabel").pack(anchor="w", pady=(0, 6))
        self.log = scrolledtext.ScrolledText(
            log_panel, wrap="word", state="disabled", height=6, width=36, padx=12, pady=10,
            background="#f5f7fc", foreground="#16233d", borderwidth=0, font=("Microsoft YaHei UI", 9))
        self.log.pack(fill="both", expand=True)

        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- 目标与输出选择 -------------------------------------------------

    def _pick_folder(self) -> None:
        from tkinter import filedialog

        target = filedialog.askdirectory(parent=self.root, title="选择要审计的 VI 目录")
        if target:
            self._apply_target(target)

    def _pick_file(self) -> None:
        from tkinter import filedialog

        target = filedialog.askopenfilename(
            parent=self.root,
            title="选择单个 .vi 文件",
            filetypes=[("LabVIEW VI", "*.vi"), ("所有文件", "*.*")],
        )
        if target:
            self._apply_target(target)

    def _pick_output(self) -> None:
        from tkinter import filedialog

        folder = filedialog.askdirectory(parent=self.root, title="选择报告输出目录")
        if folder:
            self.out_var.set(folder)

    def _apply_target(self, target: str) -> None:
        self.target_var.set(target)
        self.result_frame.pack_forget()

    # ---- 扫描 -----------------------------------------------------------

    def _validate(self) -> str | None:
        target = self.target_var.get().strip()
        if not target:
            return "请先选择要扫描的文件夹或 VI 文件。"
        path = Path(target)
        if not path.exists():
            return f"目标不存在: {target}"
        try:
            max_vis = int(self.maxvis_var.get())
        except Exception:  # noqa: BLE001 - IntVar 可能被清空
            return "“探测上限”必须是正整数。"
        if max_vis <= 0:
            return "“探测上限”必须是正整数。"
        return None

    def _set_controls_enabled(self, enabled: bool) -> None:
        for control in (self.start_btn, self.folder_btn, self.file_btn, self.out_btn,
                        self.output_entry, self.limit, self.probe):
            control.configure(state="normal" if enabled else "disabled")

    def _start(self) -> None:
        from tkinter import messagebox

        error = self._validate()
        if error:
            messagebox.showwarning("无法开始", error, parent=self.root)
            return

        target = self.target_var.get().strip()
        output = self.out_var.get().strip() or None
        max_vis = int(self.maxvis_var.get())
        probe_external = self.probe_external_var.get()

        self.running = True
        self.done.clear()
        self.events = queue.Queue()
        self._set_controls_enabled(False)
        self.result_frame.pack_forget()
        self.progress.configure(value=0)
        self.status_var.set("扫描中…（只读：不运行、不保存、不修改任何 VI）")
        self._append_log(f"目标: {target}")
        self._append_log(f"输出根目录: {output or '（默认）'}")
        if probe_external:
            self._append_log("外部库探测: 开启（NI 目录依赖也会评估，较慢）")

        def _on_progress(stage: str, current: int, total: int, message: str) -> None:
            self.events.put(("scan", current, total, message))

        def _worker() -> None:
            try:
                result = run_audit(
                    target,
                    output=output,
                    max_vis=max_vis,
                    probe_external=probe_external,
                    on_progress=_on_progress,
                )
                self.done["result"] = result
            except Exception as exc:  # noqa: BLE001 - 展示给用户
                self.done["error"] = "".join(traceback.format_exception(exc)).strip()
                self.done["error_brief"] = str(exc)

        threading.Thread(target=_worker, daemon=True).start()
        self.root.after(150, self._poll)

    def _poll(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event[0] == "scan":
                _, current, total, message = event
                if total:
                    self.progress.configure(maximum=total, value=min(current, total))
                self._append_log(message)
        if "result" in self.done or "error" in self.done:
            self._finish()
            return
        self.root.after(150, self._poll)

    def _finish(self) -> None:
        from tkinter import messagebox

        self.running = False
        self._set_controls_enabled(True)
        self.start_btn.configure(text="再次扫描")

        result = self.done.get("result")
        if result is not None:
            self.status_var.set(f"完成: {result.status}")
            lines = [
                f"状态: {result.status}"
                + (f"（停止原因: {result.stopped_reason}）" if result.stopped_reason else ""),
                f"候选(待评估): {len(result.candidates)} 项",
                f"上下文筛除(上下游无可重入 VI): {len(result.graph.filtered_candidates)} 项",
                f"人工复核: {len(result.manual_review)} 项",
                f"报告目录: {result.output_dir}",
                f"Excel: {result.xlsx_path}",
                f"JSON:  {result.json_path}",
                "注意: 候选为上下游存在可重入 VI 的待评估项，不是必须修改结论。",
            ]
            for line in lines:
                self._append_log(line)
            self.excel_var.set(f"待评估 {len(result.candidates)} 项    人工复核 {len(result.manual_review)} 项")
            self.result_frame.pack(fill="x", padx=16, pady=(10, 0), before=self.log_panel)
            if result.status == "OK":
                messagebox.showinfo("审计完成", "\n".join(lines), parent=self.root)
            else:
                messagebox.showwarning(
                    "审计完成（PARTIAL）",
                    "\n".join(lines) + "\n可点击“打开报告目录”查看已生成的报告。",
                    parent=self.root,
                )
        else:
            self.status_var.set("失败")
            brief = str(self.done.get("error_brief", "未知错误"))
            error_text = self.done.get("error")
            self._append_log(error_text if isinstance(error_text, str) else brief)
            messagebox.showerror("审计失败", brief, parent=self.root)

    # ---- 报告定位与窗口管理 ---------------------------------------------

    def _open_excel(self) -> None:
        result = self.done.get("result")
        if result is None:
            return
        try:
            os.startfile(str(result.xlsx_path))
        except Exception as exc:  # noqa: BLE001 - 打开失败给用户看
            from tkinter import messagebox

            messagebox.showerror("打开失败", str(exc), parent=self.root)

    def _open_folder(self) -> None:
        result = self.done.get("result")
        if result is None:
            return
        try:
            subprocess.run(["explorer", f"/select,{result.xlsx_path}"], check=False)
        except Exception as exc:  # noqa: BLE001 - 打开失败给用户看
            from tkinter import messagebox

            messagebox.showerror("打开失败", str(exc), parent=self.root)

    def _on_close(self) -> None:
        from tkinter import messagebox

        if self.running:
            confirmed = messagebox.askyesno(
                "扫描进行中",
                "关闭窗口会中止扫描，且不会生成报告。\n确定要关闭吗？",
                parent=self.root,
            )
            if not confirmed:
                return
        self.root.destroy()

    def _append_log(self, message: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", message + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")


def _run_graphical(args: argparse.Namespace) -> int:
    try:
        import tkinter as tk
    except ImportError:
        message = "本机无 tkinter，无法启动图形界面；请以参数传入目录或 .vi。"
        _say_err(message)
        _fatal_box(message)
        return 2

    root = tk.Tk()
    AuditGui(root)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdout()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.target is None:
        return _run_graphical(args)

    try:
        result = run_audit(
            args.target,
            output=args.output,
            max_vis=args.max_vis,
            extra_skip_dirs=args.extra_skip_dir,
            probe_external=args.probe_external,
        )
    except ValueError as exc:
        message = f"目标不可用: {exc}"
        _say_err(message)
        if sys.stderr is None:
            _fatal_box(message)
        return 1
    except ViAdvisorError as exc:
        message = str(exc)
        _say_err(message)
        if sys.stderr is None:
            _fatal_box(message)
        return 1

    stopped = f"\n停止原因: {result.stopped_reason}" if result.stopped_reason else ""
    _say(
        f"状态: {result.status}{stopped}\n"
        f"候选(待评估): {len(result.candidates)} 项\n"
        f"上下文筛除(上下游无可重入 VI): {len(result.graph.filtered_candidates)} 项\n"
        f"人工复核: {len(result.manual_review)} 项\n"
        f"Excel: {result.xlsx_path}\n"
        f"JSON:  {result.json_path}\n"
        "注意: 候选为上下游存在可重入 VI 的待评估项，不是必须修改结论。"
    )
    return 0 if result.status == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
