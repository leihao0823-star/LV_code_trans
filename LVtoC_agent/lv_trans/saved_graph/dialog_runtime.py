"""Modal dialogs used by generated VI code."""

from contextlib import contextmanager
from contextvars import ContextVar


_handler = ContextVar("labview_dialog_handler", default=None)


@contextmanager
def use_dialog_handler(handler):
    """Use a host callback taking a message and button labels, returning the selected index."""
    token = _handler.set(handler)
    try:
        yield
    finally:
        _handler.reset(token)


def _show_dialog(message, buttons):
    import tkinter as tk
    from tkinter import ttk

    try:
        window = tk.Tk()
    except tk.TclError as error:
        raise RuntimeError("A display or an explicit LabVIEW dialog handler is required") from error
    selected = len(buttons) - 1

    def choose(index):
        nonlocal selected
        selected = index
        window.quit()

    try:
        window.title("LabVIEW")
        window.resizable(True, True)
        style = ttk.Style(window)
        style.configure("Dialog.TFrame", background="#ffffff")
        style.configure("Dialog.TLabel", background="#ffffff", foreground="#16233d",
                        font=("Microsoft YaHei UI", 10))
        style.configure("Dialog.TButton", padding=(12, 6))
        body = ttk.Frame(window, padding=(22, 18), style="Dialog.TFrame")
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="LabVIEW", style="Dialog.TLabel", foreground="#2456ce",
                  font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0, 10))
        controls = ttk.Frame(body, style="Dialog.TFrame")
        controls.pack(side="bottom", fill="x", pady=(16, 0))
        if len(message) > 320 or message.count("\n") >= 8:
            from tkinter.scrolledtext import ScrolledText
            content = ScrolledText(body, width=56, height=12, padx=10, pady=10, wrap="word",
                                   background="#f5f7fc", foreground="#16233d", relief="flat")
            content.insert("1.0", message)
            content.configure(state="disabled")
            content.pack(fill="both", expand=True)
        else:
            ttk.Label(body, text=message, wraplength=420, justify="left", style="Dialog.TLabel").pack(fill="x")
        controls.columnconfigure(0, weight=1)
        for index, label in enumerate(buttons):
            button = ttk.Button(controls, text=label, style="Dialog.TButton", command=lambda index=index: choose(index))
            button.grid(row=0, column=index + 1, padx=(6, 0))
            if index == 0:
                button.focus_set()
        window.protocol("WM_DELETE_WINDOW", lambda: choose(len(buttons) - 1))
        window.bind("<Escape>", lambda event: choose(len(buttons) - 1))
        window.bind("<Return>", lambda event: choose(0))
        window.wait_visibility()
        window.minsize(max(340, controls.winfo_reqwidth() + 44), min(240, window.winfo_reqheight()))
        window.grab_set()
        window.mainloop()
    finally:
        window.destroy()
    return selected


def choose_dialog_button(message, buttons):
    handler = _handler.get() or _show_dialog
    selection = handler(message, buttons)
    if type(selection) is not int or not 0 <= selection < len(buttons):
        raise ValueError("Invalid index from LabVIEW dialog handler")
    return selection == 0
