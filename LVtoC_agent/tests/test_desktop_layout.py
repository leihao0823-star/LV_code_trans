from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import os
import sys
from unittest.mock import patch

import pytest


tk = pytest.importorskip("tkinter")

from lv_trans.desktop import ConversationRuntime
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


@contextmanager
def _desktop(folder):
    with patch("lv_trans.desktop_client.app_data_dir", return_value=Path(folder)):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        try:
            yield root, app
        finally:
            app._close()


def _button_texts(widget):
    values = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Button):
            values.append(str(child.cget("text")))
        values.extend(_button_texts(child))
    return values


def test_many_attachment_chips_keep_composer_actions_in_fixed_layout():
    with TemporaryDirectory() as folder, _desktop(folder) as (root, app):
        app.runtimes[app.active_id].attachments = [
            Path(folder) / ("very_long_labview_file_name_{:02d}.vi".format(index))
            for index in range(40)
        ]
        app._render_attachments()
        root.update_idletasks()

        assert app.attachment_host.winfo_reqheight() == 48
        assert app.attachment_bar.winfo_reqheight() < 48
        assert app.actions.winfo_manager() == "pack"
        assert app.agent_controls.winfo_manager() == "pack"
        assert app.send_button.winfo_manager() == "pack"
        assert app.settings_button.winfo_manager() == "pack"
        assert "📊" not in _button_texts(app.sidebar)
        assert "分析 VI" not in _button_texts(app.main)
        assert "Python" not in _button_texts(app.main)
        assert "C" not in _button_texts(app.main)


def test_settings_dialog_never_binds_saved_plaintext_key_to_widget():
    with TemporaryDirectory() as folder, _desktop(folder) as (root, app):
        app.settings.api_key = "runtime-secret"
        dialog = SettingsDialog(root, app.settings, lambda _settings: None)
        dialog.withdraw()
        root.update_idletasks()

        assert dialog.api_key.get() == ""
        assert dialog.key_entry.cget("show") == "●"
        assert not hasattr(dialog, "show_key")
        assert not hasattr(dialog, "vi_batch_size")
        assert isinstance(dialog.base_url, tk.StringVar)
        assert dialog.base_url.get() == app.settings.base_url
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


def test_send_preserves_conversation_text_without_language_prefixes():
    class Scheduler:
        submitted = False

        def submit(self, callback, **_kwargs):
            self.submitted = True
            self.callback = callback
            return object()

        def close(self, **_kwargs):
            pass

    with TemporaryDirectory() as folder, _desktop(folder) as (root, app):
        app.settings.api_key = "session-only"
        app.io_scheduler = Scheduler()
        original = "请转换这个 VI，但先说明你需要什么信息"
        app.input.insert("1.0", original)

        app._send()

        runtime = app.runtimes[app.active_id]
        assert app.io_scheduler.submitted
        assert runtime.pending_text == original
        assert "【请转换为" not in runtime.pending_text
        assert "【只读取分析" not in runtime.pending_text
        runtime.finish("canceled")


def test_layout_cleanup_stops_writer_after_failed_assertion():
    with TemporaryDirectory() as folder:
        with pytest.raises(AssertionError, match="simulated layout failure"):
            with _desktop(folder) as (_root, app):
                writer = app.persistence_writer
                assert writer.is_alive
                raise AssertionError("simulated layout failure")
        assert not writer.is_alive


def test_stop_signals_labview_registry_and_active_model_stream():
    class Registry:
        calls = 0

        def cancel_current(self, *, force=False):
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
    runtime = ConversationRuntime("conversation-1")
    runtime.status = "running"
    runtime.tool_registry = Registry()
    runtime.client = Client()
    app.active_id = runtime.conversation_id
    app.runtimes = {runtime.conversation_id: runtime}
    app.stop_button = Button()
    app.root = Root()
    app._refresh_conversation_list = lambda: None

    app._stop()

    assert runtime.stop_event.is_set()
    assert runtime.tool_registry.calls == 1
    assert runtime.client.calls == 1
    assert app.stop_button.config == {"text": "正在停止…", "state": "disabled"}
    assert app.root.scheduled[0][0] == 2500
