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
            "_convert_dependency_closure",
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
            "_convert_dependency_closure",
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
            "include_dependencies": True,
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


@pytest.mark.parametrize("target,contract,generated,status", [
    ("python", "passed", True, "succeeded"),
    ("c", "not_verified", True, "not_verified"),
    ("c", "failed", True, "failed"),
    ("c", "not_verified", False, "failed"),
])
def test_conversion_summary_uses_requested_artifact(tmp_path, target, contract, generated, status):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"")
    py = tmp_path / "demo.py"
    py.write_text("def demo():\n    return 1\n", encoding="utf-8")
    artifact = {
        "generated": generated, "contract": {"status": contract},
        "syntax": "passed" if target == "python" else "not_run",
        "lowering": "SUCCESS" if target == "python" else "NOT_VERIFIED",
        "compile": "not_run", "runtime": "not_run", "behavior": "not_verified",
    }
    artifact["source_file"] = str(py)
    if target == "c":
        c_source, header = tmp_path / "demo.c", tmp_path / "demo.h"
        if generated:
            c_source.write_text("int demo(void) { return 1; }", encoding="utf-8")
            header.write_text("int demo(void);", encoding="utf-8")
        artifact.update(source_file=str(c_source), header_file=str(header))
    result = SimpleNamespace(
        source_file=str(py), errors=[], warnings=[], steps=[], ast_ops=1, subvi_deps=[],
        validation={"syntax_ok": True, "result_ok": True, "lowering_status": "SUCCESS",
                    "artifacts": {target: artifact}},
    )
    registry = DesktopToolRegistry(output_root=tmp_path / "output")
    with patch("lv_trans.desktop_tools.SingleVIPipeline") as pipeline, patch.object(
        registry, "_invalidate_stale_signatures"
    ), patch.object(registry, "_snapshot_signature_mtimes"), patch.object(registry, "_save_sdk_cache"):
        pipeline.return_value.run.return_value = result
        values, succeeded, degraded, failed, unstable = registry._convert_vi_paths(
            [vi], MagicMock(), target,
        )
    summary = values[0]
    from lv_trans.artifacts import reduce_artifact
    assert summary["requested_artifact"] == reduce_artifact(target, artifact)
    assert summary["requested_target_status"] == status
    assert summary["ok"] is (status != "failed")
    assert summary["syntax_ok"] is (True if target == "python" else None)
    assert summary["lowering_status"] == artifact["lowering"]
    assert summary["result_ok"] is (True if target == "python" else None)
    assert summary["validation"]["syntax_ok"] is True  # Legacy Python field is unchanged.
    assert failed == int(status == "failed")
    assert succeeded == int(status != "failed")
    if status == "not_verified":
        assert degraded == 1
        assert summary["degraded"]
    if status == "failed":
        assert summary["errors"]
    assert not unstable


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


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("failed_child", [False, True])
def test_single_conversion_traverses_only_real_dependencies(tmp_path, target, failed_child):
    from types import SimpleNamespace

    main = tmp_path / "Main.vi"
    child = tmp_path / "Child.vi"
    leaf = tmp_path / "Grandchild.vi"
    unrelated = tmp_path / "Unrelated.vi"
    for path in (main, child, leaf, unrelated):
        path.write_bytes(b"")
    links = {main: [child, leaf], child: [leaf], leaf: []}
    extracted = []
    converted = []
    output_dirs = []
    sdk_ids = []

    def extract(task):
        extracted.append(task.vi_path)
        return SimpleNamespace(
            pseudo_code="left=1\nright=2\nresult=left+right\n",
            subvi_info="\n".join('SubVI: "{}"'.format(p) for p in links[task.vi_path]),
            errors=[], error_codes=[],
        )

    def convert(path, selected_target, agent=None, **kwargs):
        converted.append(path)
        assert selected_target == target
        assert kwargs["pseudo"]
        output_dirs.append(kwargs["output_dir"])
        sdk_ids.append(id(kwargs["sdk"]))
        return {
            "vi_path": str(path), "target": selected_target,
            "ok": not (failed_child and path == leaf), "degraded": False,
            "errors": ["child failed"] if failed_child and path == leaf else [],
            "validation": {"syntax_ok": True},
        }

    registry = DesktopToolRegistry(output_root=tmp_path / "output")
    registry.set_user_approved_paths([str(main)])
    registry.authorize_from_messages([
        {"role": "user", "content": "把 `{}` 转换为 {}".format(main, target)},
    ])
    with patch("lv_trans.desktop_tools.BrokeredAdvisorClient"), patch(
        "lv_trans.desktop_tools.LvTransAgent"
    ) as agent_type, patch.object(registry, "_convert_vi", side_effect=convert):
        agent_type.return_value.extract.side_effect = extract
        result = registry.execute("convert_vi", {"vi_path": str(main), "target": target})

    assert extracted == [main, child, leaf]
    assert converted == [leaf, child, main]
    assert len(set(output_dirs)) == 1
    assert len(set(sdk_ids)) == 1
    assert result["dependency_total"] == 2
    assert result["ok"] is (not failed_child)
    assert result["failed"] == int(failed_child)
    if failed_child:
        assert result["degraded"]
        assert result["dependency_results"][-1]["degraded"]
    assert Path(result["report_file"]).is_file()

    cold = DesktopToolRegistry(output_root=tmp_path / "output")
    cold.set_user_approved_paths([str(main)])
    cold.authorize_from_messages([
        {"role": "user", "content": "完整解析 `{}`".format(main)},
    ])
    assert cold.restore_logic_tree(result["logic_tree"]["logic_tree_file"])
    assert cold._cached_extraction(child) is not None
    assert cold._cached_extraction(leaf) is not None
    with pytest.raises(PermissionError):
        cold._validated_vi_path(str(unrelated))
    main.write_bytes(b"changed")
    stale = DesktopToolRegistry(output_root=tmp_path / "output")
    stale.set_user_approved_paths([str(main)])
    assert not stale.restore_logic_tree(result["logic_tree"]["logic_tree_file"])
    assert stale._cached_extraction(child) is None
