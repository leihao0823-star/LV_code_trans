from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import os
import sys
from unittest.mock import patch

import pytest


tk = pytest.importorskip("tkinter")

from lv_trans.desktop_app import LVAgentDesktop, SettingsDialog


def _hidden_root():
    tcl_root = Path(sys.base_prefix) / "tcl"
    os.environ.setdefault("TCL_LIBRARY", str(tcl_root / "tcl8.6"))
    os.environ.setdefault("TK_LIBRARY", str(tcl_root / "tk8.6"))
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip("Tk display is unavailable: {}".format(exc))
    root.withdraw()
    return root


def test_many_attachment_chips_keep_composer_actions_in_fixed_layout():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        app.attachments = [
            Path(folder) / ("very_long_labview_file_name_{:02d}.vi".format(index))
            for index in range(40)
        ]
        app._render_attachments()
        root.update_idletasks()

        assert app.attachment_host.winfo_reqheight() == 48
        assert app.attachment_bar.winfo_reqheight() < 48
        assert app.actions.winfo_manager() == "pack"
        assert app.send_button.winfo_manager() == "pack"
        root.destroy()


def test_settings_dialog_never_binds_saved_plaintext_key_to_widget():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        app.settings.api_key = "runtime-secret"
        dialog = SettingsDialog(root, app.settings, lambda _settings: None)
        dialog.withdraw()
        root.update_idletasks()

        assert dialog.api_key.get() == ""
        assert dialog.key_entry.cget("show") == "●"
        assert not hasattr(dialog, "show_key")
        assert not hasattr(dialog, "vi_batch_size")
        assert not hasattr(dialog, "base_url")
        assert tuple(dialog.provider_select.cget("values")) == (
            "GLM",
            "GPT",
            "DeepSeek",
        )
        assert "内置管理" in dialog.endpoint_note.cget("text")
        dialog.provider.set("DeepSeek")
        dialog._provider_changed()
        assert dialog.model.get() == "deepseek-v4-flash"
        dialog.destroy()
        root.destroy()


def test_stop_signals_labview_registry_and_active_model_stream():
    class Registry:
        calls = 0

        def cancel_current(self):
            self.calls += 1
            return True

    class Client:
        calls = 0

        def cancel(self):
            self.calls += 1

    class Button:
        config = {}

        def configure(self, **kwargs):
            self.config.update(kwargs)

    class Root:
        scheduled = []

        def after(self, delay, callback):
            self.scheduled.append((delay, callback))

    app = object.__new__(LVAgentDesktop)
    app.busy = True
    app.stop_event = threading.Event()
    app.tool_registry = Registry()
    app.request_client = Client()
    app.stop_button = Button()
    app.root = Root()

    app._stop()

    assert app.stop_event.is_set()
    assert app.tool_registry.calls == 1
    assert app.request_client.calls == 1
    assert app.stop_button.config == {"text": "正在停止…", "state": "disabled"}
    assert app.root.scheduled[0][0] == 2500
