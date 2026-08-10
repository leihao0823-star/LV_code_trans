from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch

import pytest

from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop_tools import (
    DesktopToolRegistry,
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)


def test_extract_vi_paths_handles_quoted_and_bare_windows_paths():
    text = (
        r"先看 `D:\LabVIEW Examples\Waveform Create.vi`，"
        "\n"
        r"再检查 C:\Project\Sub VI\Second.vi。"
    )
    assert extract_vi_paths(text) == [
        r"D:\LabVIEW Examples\Waveform Create.vi",
        r"C:\Project\Sub VI\Second.vi",
    ]


def test_extract_vi_folder_paths_only_accepts_desktop_folder_marker():
    text = (
        r"本地 VI 文件夹：`D:\StarSim\Circuit Analysis`"
        "\n递归发现 10 个 VI。"
    )
    assert extract_vi_folder_paths(text) == [r"D:\StarSim\Circuit Analysis"]


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("解析这个 VI", None),
        ("请转换这个 VI", None),
        ("转换为 Python", "python"),
        ("生成Python代码", "python"),
        ("生成 Python 代码", "python"),
        ("生成C代码", "c"),
        ("转换为 C 语言", "c"),
        ("convert to C", "c"),
        ("转换为 Python 或 C", "c"),
        (r"解析 C:\Project\Parameter Convert.vi", None),
        ("解析这个 C 语言转换逻辑", None),
    ],
)
def test_requested_conversion_target_requires_explicit_action_and_language(
    prompt,
    expected,
):
    assert requested_conversion_target(prompt) == expected


def test_registry_exposes_inspect_and_convert_tools():
    names = [item["function"]["name"] for item in DesktopToolRegistry.schemas()]
    assert names == [
        "inspect_vi",
        "convert_vi",
        "inspect_vi_folder",
        "read_vi_section",
        "convert_vi_folder",
        "inspect_vi_batch",
        "convert_vi_batch",
    ]


def test_registry_hides_and_rejects_conversion_for_inspection_request():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "Parameter Convert.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把 `{}` 转换为 C".format(vi_path),
                },
                {"role": "assistant", "content": "上一轮已处理。"},
                {"role": "user", "content": "现在只解析 `{}`".format(vi_path)},
            ]
        )

        names = [
            item["function"]["name"]
            for item in registry.available_schemas()
        ]
        assert names == [
            "inspect_vi",
            "inspect_vi_folder",
            "read_vi_section",
            "inspect_vi_batch",
        ]
        with pytest.raises(PermissionError, match="禁止自动转换"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )


def test_registry_limits_conversion_tool_to_explicit_current_target():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "allowed.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.authorize_from_messages(
            [
                {"role": "user", "content": "解析 `{}`".format(vi_path)},
                {"role": "assistant", "content": "已解析。"},
                {"role": "user", "content": "把上述 VI 转换为 Python"},
            ]
        )

        schemas = registry.available_schemas()
        conversion = next(
            item
            for item in schemas
            if item["function"]["name"] == "convert_vi"
        )
        target = conversion["function"]["parameters"]["properties"]["target"]
        assert target["enum"] == ["python"]
        assert target["default"] == "python"

        with pytest.raises(PermissionError, match="禁止改为 c"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )
        with patch.object(
            registry,
            "_convert_vi",
            return_value={"tool": "convert_vi", "ok": True},
        ):
            assert registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path)},
            )["ok"]


def test_plan_mode_hides_and_rejects_conversion_tools():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "planned.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(
            output_root=Path(folder) / "output",
            agent_mode=AgentMode.PLAN,
        )
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把 `{}` 转换为 Python".format(vi_path),
                }
            ]
        )

        names = [
            item["function"]["name"]
            for item in registry.available_schemas()
        ]
        assert names == [
            "inspect_vi",
            "inspect_vi_folder",
            "read_vi_section",
            "inspect_vi_batch",
        ]
        assert registry.effective_conversion_target() is None
        with pytest.raises(PermissionError, match="模式禁止"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "python"},
            )


def test_manual_mode_requires_and_honors_conversion_approval():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "manual.vi"
        vi_path.write_bytes(b"")
        approvals = []
        registry = DesktopToolRegistry(
            output_root=Path(folder) / "output",
            agent_mode=AgentMode.MANUAL,
            approval_callback=lambda request: approvals.append(request) or True,
        )
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把 `{}` 转换为 C".format(vi_path),
                }
            ]
        )

        with patch.object(
            registry,
            "_convert_vi",
            return_value={"tool": "convert_vi", "ok": True},
        ):
            result = registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )

        assert result["ok"]
        assert len(approvals) == 1
        assert approvals[0].arguments == {
            "vi_path": str(vi_path.resolve()),
            "target": "c",
        }
        assert approvals[0].output_root == str((Path(folder) / "output").resolve())


def test_manual_mode_rejects_denied_conversion():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "denied.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(
            output_root=Path(folder) / "output",
            agent_mode="manual",
            approval_callback=lambda _request: False,
        )
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把 `{}` 转换为 Python".format(vi_path),
                }
            ]
        )

        with pytest.raises(PermissionError, match="未批准"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "python"},
            )


def test_registry_only_allows_vi_paths_explicitly_supplied_by_user():
    with TemporaryDirectory() as folder:
        allowed = Path(folder) / "allowed.vi"
        other = Path(folder) / "other.vi"
        allowed.write_bytes(b"")
        other.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.authorize_from_messages(
            [{"role": "user", "content": "读取 `{}`".format(allowed)}]
        )

        with patch.object(
            registry,
            "_inspect_vi",
            return_value={"tool": "inspect_vi", "ok": True},
        ):
            assert registry.execute("inspect_vi", {"vi_path": str(allowed)})["ok"]
            with pytest.raises(PermissionError):
                registry.execute("inspect_vi", {"vi_path": str(other)})


def test_registry_batch_inspects_every_vi_in_authorized_folder():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()
        (root / "one.vi").write_bytes(b"")
        (nested / "two.VI").write_bytes(b"")
        registry = DesktopToolRegistry(output_root=root / "output")
        registry.authorize_from_messages(
            [{"role": "user", "content": "本地 VI 文件夹：`{}`".format(root)}]
        )
        progress = []
        registry.set_progress_callback(
            lambda phase, name, value: progress.append((phase, name, value))
        )

        def inspect(vi_path, agent=None):
            assert agent is not None
            return {
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": True,
                "degraded": False,
                "subvi_info": "connector",
                "pseudo_code": "pseudo",
                "errors": [],
                "error_codes": [],
            }

        with patch.object(registry, "_inspect_vi", side_effect=inspect):
            result = registry.execute(
                "inspect_vi_folder",
                {"folder_path": str(root), "recursive": True},
            )

        assert result["ok"]
        assert result["total_files"] == 2
        assert result["processed_files"] == 2
        assert result["succeeded"] == 2
        assert Path(result["report_file"]).is_file()
        assert [event[2]["stage"] for event in progress] == [
            "extract",
            "extract",
            "parse",
            "parse",
        ]
        assert [event[2]["current"] for event in progress] == [1, 2, 1, 2]
        assert result["parallelism"]["tasks"] == 2
        assert all(event[0] == "progress" for event in progress)


def test_folder_conversion_preextracts_and_parses_before_publication():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for name in ("parent.vi", "child.vi"):
            (root / name).write_bytes(b"")
        registry = DesktopToolRegistry(output_root=root / "output")
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把本地 VI 文件夹：`{}` 转换为 Python".format(root),
                }
            ]
        )
        events = []

        def extract(vi_path, *, trim_source):
            events.append(("extract", vi_path.name, trim_source))
            return {
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": True,
                "degraded": False,
                "subvi_info": "",
                "pseudo_code": "left=1\nresult=left+1\n",
                "errors": [],
                "error_codes": [],
            }

        def convert(vi_path, target, **kwargs):
            events.append(("convert", vi_path.name, target))
            assert kwargs["pseudo"] == "left=1\nresult=left+1\n"
            assert kwargs["sdk"] is not None
            return {
                "ok": True,
                "degraded": False,
                "ast_ops": 2,
                "source_file": str(root / (vi_path.stem + ".py")),
                "output_dir": str(root / "generated"),
                "validation": {"syntax_ok": True, "result_ok": True},
                "errors": [],
                "warnings": [],
            }

        with patch.object(
            registry,
            "_extract_vi_payload",
            side_effect=extract,
        ), patch.object(registry, "_convert_vi", side_effect=convert):
            result = registry.execute(
                "convert_vi_folder",
                {
                    "folder_path": str(root),
                    "target": "python",
                    "recursive": False,
                },
            )

        assert result["ok"]
        assert result["succeeded"] == 2
        assert [event[0] for event in events] == [
            "extract",
            "extract",
            "convert",
            "convert",
        ]
        assert all(item["parse_status"] == "succeeded" for item in result["results"])


def test_tool_result_text_does_not_send_full_source_or_pseudo_to_model():
    text = tool_result_text(
        {
            "source_file": r"D:\output\demo.py",
            "generated_source": "a" * 20000,
            "pseudo_code": "b" * 20000,
            "c_sources": {r"D:\output\demo.c": "c" * 20000},
        },
        max_chars=8000,
    )

    assert len(text) <= 8100
    assert r"D:\\output\\demo.py" in text
    assert "a" * 5000 not in text
    assert '"chars": 20000' in text


def test_registry_attaches_auto_closed_dialog_summary(monkeypatch):
    class Guard:
        handled_log = ["class=#32770 title=Authentication"]

        @staticmethod
        def handled_since(index):
            return Guard.handled_log[index:]

    registry = DesktopToolRegistry()
    monkeypatch.setattr(
        DesktopToolRegistry,
        "_dialog_guard",
        classmethod(lambda _cls: Guard()),
    )
    result = registry._attach_dialog_summary({"ok": False}, 0)

    assert result["labview_dialogs_auto_closed"] == 1
    assert "Authentication" in result["labview_dialog_notices"][0]


def test_registry_stop_reaches_active_labview_client_immediately():
    class Client:
        event = None
        requested = 0
        forced = 0

        def set_cancel_event(self, event):
            self.event = event

        def request_cancel(self):
            self.requested += 1
            self.event.set()

        def force_cancel(self):
            self.forced += 1
            self.event.set()

    registry = DesktopToolRegistry()
    event = threading.Event()
    registry.set_stop_event(event)
    client = Client()
    registry._activate_client(client)

    assert registry.cancel_current()
    assert event.is_set()
    assert client.requested == 1
    assert registry.cancel_current(force=True)
    assert client.forced == 1

    registry._release_client(client)
    assert not registry.cancel_current()
