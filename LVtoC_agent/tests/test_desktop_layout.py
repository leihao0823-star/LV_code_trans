from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import os
import sys
from unittest.mock import patch

import pytest


tk = pytest.importorskip("tkinter")

from lv_trans.desktop_app import (
    LVAgentDesktop,
    SettingsDialog,
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    ViPermissionDialog,
)
from lv_trans.desktop_tools import discover_existing_subvi_paths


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
        assert app.permission_button.winfo_manager() == "pack"
        root.destroy()


def test_typed_vi_path_requires_and_persists_conversation_approval(tmp_path):
    vi_path = tmp_path / "Typed Path.vi"
    vi_path.write_bytes(b"")
    conversation = {
        "messages": [],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(
        app,
        "_request_vi_access_approval",
        return_value=(True, VI_PERMISSION_ASK),
    ) as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解析 {}".format(vi_path),
            [],
            [],
        )

    assert denied == []
    approval.assert_called_once()
    assert conversation["approved_vi_paths"] == [str(vi_path.resolve())]

    with patch.object(app, "_request_vi_access_approval") as approval:
        app._prepare_vi_access_approvals(
            conversation,
            "重新解析 {}".format(vi_path),
            [],
            [],
        )
    approval.assert_not_called()


def test_remembered_subvi_basename_is_offered_for_approval_and_can_be_denied(
    tmp_path,
):
    """请求批准 still gates a subVI referenced only by its file name."""

    child = tmp_path / "Remembered Child.vi"
    child.write_bytes(b"")
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": [str(child.resolve())]}
        ],
        "vi_permission_mode": VI_PERMISSION_ASK,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(
        app,
        "_request_vi_access_approval",
        return_value=(False, VI_PERMISSION_ASK),
    ) as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解释 Remembered Child.vi 的功能",
            [],
            [],
        )

    assert denied == [str(child.resolve())]
    approval.assert_called_once_with([str(child.resolve())], VI_PERMISSION_ASK)
    assert conversation["approved_vi_paths"] == []


def test_auto_permission_approves_subvis_found_inside_a_parsed_vi(tmp_path):
    """替我审批 is the elevated mode: discovered subVIs need no second consent.

    They are read-only reads of dependencies of a VI the user already had
    parsed, so re-asking per file was pure friction.
    """

    child = tmp_path / "Remembered Child.vi"
    child.write_bytes(b"")
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": [str(child.resolve())]}
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解释 Remembered Child.vi 的功能",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [str(child.resolve())]


def test_full_permission_approves_indirect_subvi_without_prompt(tmp_path):
    child = tmp_path / "Indirect Child.vi"
    child.write_bytes(b"")
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": [str(child.resolve())]}
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_FULL,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解释 Indirect Child.vi 的功能",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [str(child.resolve())]


def test_auto_permission_approves_collectively_confirmed_subvis(tmp_path):
    first = tmp_path / "First Child.vi"
    second = tmp_path / "Second Child.vi"
    first.write_bytes(b"")
    second.write_bytes(b"")
    paths = [str(first.resolve()), str(second.resolve())]
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": paths},
            {
                "role": "assistant",
                "content": "将读取：`{}`、`{}`".format(*paths),
            },
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "已提供权限，可以继续解析这些子VI",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == paths


def test_auto_permission_approves_read_only_vi_without_prompt(tmp_path):
    vi_path = tmp_path / "Auto Approved.vi"
    vi_path.write_bytes(b"")
    conversation = {
        "messages": [],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解析 {}".format(vi_path),
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [str(vi_path.resolve())]


def test_polymorphic_instance_is_auto_approved_under_auto_mode(tmp_path):
    """The reported failure, end to end.

    Instances appear in no diagram, so they never entered tool memory and could
    not become approval candidates: no dialog appeared in any permission mode and
    the tool simply denied.  Expanding the wrapper registers them as discovered
    subVIs, which 替我审批 then approves without a prompt.
    """

    subvis = tmp_path / "subVIs"
    subvis.mkdir()
    wrapper = tmp_path / "SaveTo_I32Data.vi"
    names = ["Save_I32.vi", "Save_I32_Array.vi"]
    table = b"RSRC"
    for name in names:
        table += bytes([len(name)]) + name.encode()
        (subvis / name).write_bytes(b"")
    wrapper.write_bytes(table)
    caller = tmp_path / "Caller.vi"
    caller.write_bytes(b"")

    pseudo = 'out=vibridge.polymorphicSubVI(r"{}",selection=1,inputs=[a])\n'.format(
        wrapper
    )
    remembered = discover_existing_subvi_paths(caller, pseudo)
    assert str(subvis / "Save_I32_Array.vi") in remembered

    conversation = {
        "messages": [{"kind": "tool_memory", "subvi_paths": remembered}],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "Save_I32_Array.vi，解析这个实例vi",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [
        str((subvis / "Save_I32_Array.vi").resolve())
    ]


def test_permission_dialog_offers_three_conversation_modes():
    root = _hidden_root()
    dialog = ViPermissionDialog(root, VI_PERMISSION_ASK)
    dialog.withdraw()
    root.update_idletasks()

    assert set(dialog.mode_buttons) == {
        VI_PERMISSION_ASK,
        VI_PERMISSION_AUTO,
        VI_PERMISSION_FULL,
    }
    assert "请求批准" in dialog.mode_buttons[VI_PERMISSION_ASK].cget("text")
    assert "替我审批" in dialog.mode_buttons[VI_PERMISSION_AUTO].cget("text")
    assert "完全访问权限" in dialog.mode_buttons[VI_PERMISSION_FULL].cget("text")
    dialog.destroy()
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


def test_internal_vi_section_events_are_not_rendered_or_persisted():
    class Events:
        def __init__(self):
            self.items = []

        def put(self, item):
            self.items.append(item)

    app = object.__new__(LVAgentDesktop)
    app.events = Events()
    value = {
        "vi_path": r"C:\Project\Long Logic.vi",
        "offset": 41017,
        "next_offset": 45017,
        "section_text": "内部读取内容",
    }

    app._queue_tool_event("start", "read_vi_section", value)
    app._queue_tool_event("done", "read_vi_section", value)

    assert app.events.items == []
