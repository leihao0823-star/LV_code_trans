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
        window.resizable(False, False)
        body = ttk.Frame(window, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=message, wraplength=420, justify="left").pack(fill="x", pady=(0, 16))
        controls = ttk.Frame(body)
        controls.pack(anchor="e")
        for index, label in enumerate(buttons):
            button = ttk.Button(controls, text=label, command=lambda index=index: choose(index))
            button.pack(side="left", padx=(6, 0))
            if index == 0:
                button.focus_set()
        window.protocol("WM_DELETE_WINDOW", lambda: choose(len(buttons) - 1))
        window.bind("<Escape>", lambda event: choose(len(buttons) - 1))
        window.bind("<Return>", lambda event: choose(0))
        window.wait_visibility()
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
