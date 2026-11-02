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


def test_bound_desktop_task_captures_conversion_model_once_for_multiple_vis(tmp_path, monkeypatch):
    from lv_trans.ai.client import AiConfig
    from lv_trans.application.context import ExecutionContext
    from lv_trans.pipeline.single_vi import SingleVIPipeline, SingleVIResult
    captures, models, runtime_ids = [], [], []
    def load(cls, *args, **kwargs):
        captures.append(True)
        return AiConfig(enabled=False, model='captured-model')
    monkeypatch.setattr(AiConfig, 'load', classmethod(load))
    def run(pipeline, path, **kwargs):
        models.append(pipeline._ai_client.execution_config.model)
        runtime_ids.append(id(pipeline._ai_runtime))
        monkeypatch.setattr(AiConfig, 'load', classmethod(lambda cls, *a, **k: AiConfig(model='late-model')))
        return SingleVIResult(str(path), path.stem)
    monkeypatch.setattr(SingleVIPipeline, '_run_legacy', run)
    registry = DesktopToolRegistry(output_root=tmp_path / 'out', com_broker=object())
    context = ExecutionContext()
    registry.bind_execution_context(context)
    for name in ('_invalidate_stale_signatures', '_snapshot_signature_mtimes', '_save_sdk_cache'):
        monkeypatch.setattr(registry, name, lambda: None)
    from types import SimpleNamespace
    agent = SimpleNamespace(client=SimpleNamespace(), extract=lambda task: None)
    for name in ('one', 'two'):
        path = tmp_path / (name + '.vi'); path.write_bytes(b'fixture')
        registry._convert_vi(path, 'python', agent=agent, pseudo='fixture pseudo')
    assert captures == [True]
    assert models == ['captured-model', 'captured-model']
    assert len(set(runtime_ids)) == 1
    application = registry._task_conversion_application()
    assert application.context is context
    assert application.policy_ref.kind == 'legacy-desktop'


def test_bound_direct_execute_counts_tools_and_cached_read_ignores_pending_com(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.concurrency import ComExtractionBroker
    from lv_trans.contracts.budgets import BudgetPolicy
    broker = ComExtractionBroker(lambda: pytest.fail('COM must not start'))
    registry = DesktopToolRegistry(output_root=tmp_path, com_broker=broker)
    pending_context = ExecutionContext(owner_resources=broker.owner_resources)
    lease = broker.owner_resources.acquire(broker, lambda: False, pending_context.scope)
    lease.request_close()
    context = ExecutionContext(TaskLedger('new', policy=BudgetPolicy(tool_call=2)), owner_resources=broker.owner_resources)
    registry.bind_execution_context(context)
    monkeypatch.setattr(registry, '_execute_inner', lambda name, arguments: {'ok': True, 'text': 'cached'})
    assert registry.execute('read_vi_section', {'vi_path': 'one.vi', 'offset': 0})['text'] == 'cached'
    assert context.ledger.observation()['tool_call'] == 1
    with pytest.raises(InterruptedError): registry.execute('inspect_vi', {'vi_path': 'one.vi'})
    assert broker.stats().submitted == 0
    context.cancel()
    with pytest.raises(InterruptedError): registry.execute('read_vi_section', {'vi_path': 'one.vi'})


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
        assert all(item["function"]["name"] != "convert_vi" for item in schemas)
        assert registry.effective_conversion_target() == "python"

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


@pytest.mark.parametrize("target,contract,generated,review,status", [
    ("python", "passed", True, "passed", "succeeded"),
    ("python", "passed", True, "failed", "failed"),
    ("c", "not_verified", True, "passed", "not_verified"),
    ("c", "not_verified", True, "failed", "failed"),
    ("c", "failed", True, "passed", "failed"),
    ("c", "not_verified", False, "passed", "failed"),
])
def test_conversion_summary_uses_requested_artifact(tmp_path, target, contract, generated, review, status):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"")
    py = tmp_path / "demo.py"
    py.write_text("def demo():\n    return 1\n", encoding="utf-8")
    artifact = {
        "generated": generated, "contract": {"status": contract}, "code_review": review,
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
    def offline_compose(*args, **kwargs):
        assert "ai_client" not in kwargs
        application = compose_conversion(
            *args, ai_client=AiClient(config=AiConfig(enabled=False, api_key="")), **kwargs
        )
        assert application.context is kwargs["context"]
        assert application.policy_ref is kwargs["policy_ref"]
        return application

    with patch("lv_trans.desktop_tools.compose_conversion", side_effect=offline_compose), patch(
        "lv_trans.desktop_tools.SingleVIPipeline"
    ) as pipeline, patch.object(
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
    if review == "failed":
        assert summary.get("generated_source", "") == ""
        assert summary.get("c_sources", {}) == {}
    assert not unstable
    from lv_trans.agent.tool_results import decode_tool_result
    observed = decode_tool_result("convert_vi", summary)
    assert observed.schema_issues == ()
    expected = "failed" if status == "failed" else "degraded" if status != "succeeded" else "succeeded"
    assert observed.operation_status == expected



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


def test_direct_legacy_cancel_rejects_late_result_and_new_event_starts_task(tmp_path, monkeypatch):
    registry = DesktopToolRegistry(output_root=tmp_path, com_broker=object())
    first_event = threading.Event()
    registry.set_stop_event(first_event)
    entered, release = threading.Event(), threading.Event()
    values, failures = [], []
    def blocked(name, arguments):
        entered.set()
        assert release.wait(3)
        return {'ok': True, 'text': 'late'}
    monkeypatch.setattr(registry, '_execute_inner', blocked)
    def execute():
        try: values.append(registry.execute('read_vi_section', {'vi_path': 'one.vi'}))
        except BaseException as exc: failures.append(exc)
    worker = threading.Thread(target=execute)
    worker.start()
    try:
        assert entered.wait(2)
        previous = registry._execution_context
        assert registry.cancel_current() is False
        release.set(); worker.join(2)
        assert not worker.is_alive() and values == [] and len(failures) == 1
        assert isinstance(failures[0], InterruptedError)
        assert previous.ledger.observation()['tool_call'] == 1
        registry.set_stop_event(threading.Event())
        monkeypatch.setattr(registry, '_execute_inner', lambda *a: {'ok': True, 'text': 'new'})
        assert registry.execute('read_vi_section', {'vi_path': 'one.vi'})['text'] == 'new'
        current = registry._execution_context
        assert current is not previous and current.owner_resources is previous.owner_resources
        assert current.ledger.observation()['tool_call'] == 1
    finally:
        release.set(); worker.join(3)


def test_accepted_registry_stop_event_cannot_replace_context(tmp_path):
    from lv_trans.application.context import ExecutionContext
    registry = DesktopToolRegistry(output_root=tmp_path, com_broker=object())
    registry._wb_execution = object()
    context = ExecutionContext()
    registry.bind_execution_context(context)
    registry.set_stop_event(threading.Event())
    registry.cancel_current()
    registry.set_stop_event(threading.Event())
    assert registry._task_execution_context() is context
    assert context.scope.event.is_set()


def test_direct_cancel_freezes_old_event_context_and_client_generation(tmp_path):
    registry = DesktopToolRegistry(output_root=tmp_path, com_broker=object())
    entered, release = threading.Event(), threading.Event()
    class Event:
        def __init__(self): self.value = threading.Event()
        def set(self):
            entered.set()
            assert release.wait(3)
            self.value.set()
        def is_set(self): return self.value.is_set()
    class Client:
        def __init__(self): self.calls = 0
        def set_cancel_event(self, event): self.event = event
        def request_cancel(self): self.calls += 1
    first = Event(); registry.set_stop_event(first)
    old = registry._task_execution_context(); old_client = Client()
    registry._activate_client(old_client)
    worker = threading.Thread(target=registry.cancel_current)
    worker.start()
    try:
        assert entered.wait(2)
        registry.set_stop_event(threading.Event())
        new = registry._task_execution_context(); new_client = Client()
        registry._activate_client(new_client)
        release.set(); worker.join(2)
        assert not worker.is_alive()
        assert old.scope.event.is_set() and not new.scope.event.is_set()
        assert old_client.calls == 1 and new_client.calls == 0
        assert new_client.event is registry._stop_event
    finally:
        release.set(); worker.join(3)


def test_terminal_replay_gate_cannot_admit_old_task_after_new_turn_clears_ledger(tmp_path, monkeypatch):
    from lv_trans.ai.client import AiConfig
    from lv_trans.concurrency.com_broker import ComExtractionBroker
    from lv_trans.contracts.budgets import OwnerResourceObservation
    calls = []
    class Advisor:
        session_valid = True
        cancel_requested = False
        def resource_observation(self): return OwnerResourceObservation(False, False, True)
        def set_cancel_event(self, event): self.event = event
        def connect(self): calls.append('connect'); return 'fixture'
        def get_subvi_info(self, path, need_pic=False): calls.append('info'); return ''
        def get_vi_content(self, path, need_pic=False):
            calls.append('pseudo'); return 'left=1\nright=2\nresult=left+right\n'
        def close(self): pass
    broker = ComExtractionBroker(Advisor)
    registry = DesktopToolRegistry(output_root=tmp_path / 'out', com_broker=broker)
    path = tmp_path / 'one.vi'; path.write_bytes(b'fixture')
    messages = [{'role': 'user', 'content': 'inspect `{}`'.format(path)}]
    registry.set_user_approved_paths([str(path)])
    registry.authorize_from_messages(messages)
    registry.set_stop_event(threading.Event())
    registry._failure_ledger._session_failure = {'code': 'COM_TIMEOUT'}
    monkeypatch.setattr(registry, '_build_logic_tree', lambda *a, **k: None)
    monkeypatch.setattr(AiConfig, 'load', lambda *a, **k: pytest.fail('inspection must not load model config'))
    entered, release = threading.Event(), threading.Event()
    original = registry.requires_resource
    def gate(name):
        result = original(name)
        if threading.current_thread().name == 'old-w25' and result is False:
            entered.set(); assert release.wait(3)
        return result
    monkeypatch.setattr(registry, 'requires_resource', gate)
    failures = []
    def old_call():
        try: registry.execute('inspect_vi', {'vi_path': str(path)})
        except BaseException as exc: failures.append(exc)
    worker = threading.Thread(target=old_call, name='old-w25'); worker.start()
    try:
        assert entered.wait(2)
        old_context = registry._execution_context
        registry.set_stop_event(threading.Event())
        registry.authorize_from_messages(messages)
        new_context = registry._task_execution_context()
        release.set(); worker.join(2)
        assert not worker.is_alive() and len(failures) == 1
        assert isinstance(failures[0], InterruptedError) and calls == []
        assert old_context.scope.event.is_set() and not new_context.scope.event.is_set()
        assert new_context.ledger.observation()['tool_call'] == 0
        assert registry.execute('inspect_vi', {'vi_path': str(path)})['ok']
        assert calls == ['connect', 'info', 'pseudo']
        assert new_context.ledger.observation()['resource'] == 0
    finally:
        release.set(); worker.join(3); broker.close()


def test_terminal_replay_clear_still_checks_pending_physical_owner(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext, ResourcePendingError
    from lv_trans.concurrency.com_broker import ComExtractionBroker
    broker = ComExtractionBroker(lambda: pytest.fail('pending owner must not start COM'))
    registry = DesktopToolRegistry(output_root=tmp_path / 'out', com_broker=broker)
    path = tmp_path / 'one.vi'; path.write_bytes(b'fixture')
    messages = [{'role': 'user', 'content': 'inspect `{}`'.format(path)}]
    registry.set_user_approved_paths([str(path)]); registry.authorize_from_messages(messages)
    context = registry._task_execution_context()
    lease = broker.owner_resources.acquire(broker, lambda: False, context.scope)
    lease.request_close()
    registry._failure_ledger._session_failure = {'code': 'COM_TIMEOUT'}
    entered, release = threading.Event(), threading.Event()
    original = registry.requires_resource
    def gate(name):
        result = original(name)
        assert result is False
        entered.set(); assert release.wait(3)
        return result
    monkeypatch.setattr(registry, 'requires_resource', gate)
    failures = []
    def call():
        try: registry.execute('inspect_vi', {'vi_path': str(path)})
        except BaseException as exc: failures.append(exc)
    worker = threading.Thread(target=call); worker.start()
    try:
        assert entered.wait(2)
        registry.authorize_from_messages(messages)
        release.set(); worker.join(2)
        assert not worker.is_alive() and len(failures) == 1
        assert isinstance(failures[0], ResourcePendingError)
        assert broker.stats().submitted == 0 and broker.owner_resources.observation().pending == 1
        assert context.ledger.observation()['tool_call'] == context.ledger.observation()['resource'] == 1
    finally:
        release.set(); worker.join(3); broker.close()


@pytest.mark.parametrize('entry', ['extract', 'model_capture'])
def test_raw_stop_event_blocks_next_operation_inside_frozen_frame(tmp_path, monkeypatch, entry):
    from lv_trans.ai.client import AiConfig
    from lv_trans.application.context import AdmissionRejected
    registry = DesktopToolRegistry(output_root=tmp_path, com_broker=object())
    event = threading.Event(); registry.set_stop_event(event)
    context, frozen_event = registry._capture_execution()
    calls = []
    monkeypatch.setattr(AiConfig, 'load', lambda *a, **k: calls.append('loader') or pytest.fail('late loader'))
    with registry._execution_frame(context, frozen_event):
        # The extractor was prepared before a slow lookup; stop arrives before invoke.
        extractor = registry._tracked_extractor(lambda task: calls.append('backend'), None)
        event.set()
        with pytest.raises(AdmissionRejected):
            if entry == 'extract': extractor(object())
            else: registry._task_conversion_application()
    assert context.scope.event.is_set() and calls == []
    counts = context.ledger.observation()
    assert counts['resource'] == counts['stage_attempt'] == counts['model_call'] == 0

@pytest.mark.parametrize('target', ['python', 'c'])
def test_shared_plan_reaches_desktop_dependency_closure_without_new_authority(tmp_path, monkeypatch, target):
    from lv_trans.ai.client import AiConfig
    from lv_trans.graph import plan as plan_module

    plans = []
    original = plan_module.plan_and_classify_dependency_graph

    def observe(*args, **kwargs):
        value, groups = original(*args, **kwargs)
        plans.append(value)
        return value, groups

    monkeypatch.setattr(plan_module, 'plan_and_classify_dependency_graph', observe)
    monkeypatch.setattr(AiConfig, 'load',
        classmethod(lambda cls, *args, **kwargs: AiConfig(enabled=False, api_key='')))
    # Preserve the real registry/approval/cache/failure oracle with fake host ports.
    test_single_conversion_traverses_only_real_dependencies(tmp_path, target, True)
    plans = [plan for plan in plans
             if plan.nodes and plan.nodes[0].context.startswith("dependency-layers:")]
    assert len(plans) == 1
    assert len(plans[0].nodes) == len(plans[0].roots) == 3
    assert [[Path(node.locator).name for node in layer] for layer in plans[0].layers] == [
        ['grandchild.vi'], ['child.vi'], ['main.vi']]
    assert not plans[0].callsite_complete


def test_shared_plan_reaches_desktop_folder_generation_after_parse(monkeypatch):
    from lv_trans.ai.client import AiConfig
    from lv_trans.graph import plan as plan_module

    plans = []
    original = plan_module.plan_and_classify_dependency_graph

    def observe(*args, **kwargs):
        value, groups = original(*args, **kwargs)
        plans.append(value)
        return value, groups

    monkeypatch.setattr(plan_module, 'plan_and_classify_dependency_graph', observe)
    monkeypatch.setattr(AiConfig, 'load',
        classmethod(lambda cls, *args, **kwargs: AiConfig(enabled=False, api_key='')))
    test_folder_conversion_preextracts_and_parses_before_publication()
    assert len(plans) == 1 and len(plans[0].nodes) == 2
    assert {Path(node.locator).name for node in plans[0].roots} == {'child.vi', 'parent.vi'}
    assert not plans[0].callsite_complete


@pytest.mark.parametrize("owns,cached,supplied", [
    (False, None, None), (True, ("cached", "signature"), None),
    (False, ("cached", "signature"), "explicit"),
])
def test_desktop_single_use_case_keeps_extraction_and_client_ownership(owns, cached, supplied):
    from types import SimpleNamespace
    from lv_trans.application.desktop_conversion import (
        DesktopSingleConversionPorts, DesktopSingleConversionUseCase,
    )
    calls, values, kwargs_seen = [], [object(), object()], []
    expected = object()
    def extract(task):
        calls.append(("extract", task))
        return values[int(task)]
    def create(extractor):
        calls.append("create")
        def run(path, **kwargs):
            assert path == "one.vi"
            kwargs_seen.append(kwargs)
            assert extractor("0") is values[0] and extractor("1") is values[1]
            return expected
        return SimpleNamespace(run=run)
    def action(name):
        return lambda: calls.append(name)
    use_case = DesktopSingleConversionUseCase(DesktopSingleConversionPorts(
        extract, create, action("invalidate"), lambda path: calls.append("cache") or cached,
        action("activate"), action("release"), action("close"), action("snapshot"), action("save"),
    ))
    result = use_case.run("one.vi", pseudo=supplied, subvi_info="given", emit_c=True, owns_agent=owns)
    assert result.value is expected and result.extraction_result is values[-1]
    assert calls == ["create", "invalidate", "cache", "activate", ("extract", "0"), ("extract", "1"),
                     "release"] + (["close"] if owns else []) + ["snapshot", "save"]
    assert kwargs_seen == [dict(use_fixture=False, pseudo=("cached" if cached and supplied is None else supplied),
                               subvi_info=("signature" if cached and supplied is None else "given"),
                               run_exec=False, export_ir=True, emit_c=True)]


@pytest.mark.parametrize("fail_at", [
    "create", "invalidate", "cache", "activate", "run", "release", "close", "snapshot", "save",
])
def test_desktop_single_use_case_preserves_cleanup_boundaries_and_exception_order(fail_at):
    from types import SimpleNamespace
    from lv_trans.application.desktop_conversion import (
        DesktopSingleConversionPorts, DesktopSingleConversionUseCase,
    )
    calls = []
    original = InterruptedError(fail_at)
    def step(name):
        def invoke(*args, **kwargs):
            calls.append(name)
            if name == fail_at:
                raise original
            if name == "create":
                return SimpleNamespace(run=step("run"))
            return None
        return invoke
    use_case = DesktopSingleConversionUseCase(DesktopSingleConversionPorts(
        step("extract"), step("create"), step("invalidate"), step("cache"), step("activate"),
        step("release"), step("close"), step("snapshot"), step("save"),
    ))
    with pytest.raises(InterruptedError) as caught:
        use_case.run("one.vi", pseudo=None, subvi_info=None, emit_c=False, owns_agent=True)
    assert caught.value is original
    sequence = ["create", "invalidate", "cache", "activate", "run", "release", "close", "snapshot", "save"]
    expected = sequence[:sequence.index(fail_at) + 1]
    if fail_at == "run":
        expected += ["release", "close", "snapshot", "save"]
    assert calls == expected


@pytest.mark.parametrize("owns_agent", [False, True])
def test_desktop_actual_single_exception_releases_only_owned_client(tmp_path, monkeypatch, owns_agent):
    from types import SimpleNamespace
    from lv_trans import desktop_tools
    calls = []
    client = SimpleNamespace(close=lambda: calls.append("close"))
    agent = SimpleNamespace(client=client, extract=lambda task: pytest.fail("real extraction"))
    registry = DesktopToolRegistry(output_root=tmp_path / "out", com_broker=object())
    original = GeneratorExit("consumer closed")
    def create(*args):
        calls.append("create")
        def run(*args, **kwargs):
            calls.append("run")
            raise original
        return SimpleNamespace(run=run)
    monkeypatch.setattr(registry, "_single_conversion_pipeline", create)
    monkeypatch.setattr(registry, "_cached_extraction", lambda path: calls.append("cache"))
    for method, label in [
        ("_invalidate_stale_signatures", "invalidate"), ("_activate_client", "activate"),
        ("_release_client", "release"), ("_snapshot_signature_mtimes", "snapshot"), ("_save_sdk_cache", "save"),
    ]:
        monkeypatch.setattr(registry, method, lambda *args, label=label: calls.append(label))
    if owns_agent:
        monkeypatch.setattr(desktop_tools, "BrokeredAdvisorClient", lambda broker: client)
        monkeypatch.setattr(desktop_tools, "LvTransAgent", lambda supplied: agent)
    with pytest.raises(GeneratorExit) as caught:
        registry._convert_vi(tmp_path / "one.vi", "c", agent=None if owns_agent else agent, pseudo="x = 1")
    assert caught.value is original
    assert calls == ["create", "invalidate", "cache", "activate", "run", "release"] + (
        ["close"] if owns_agent else []) + ["snapshot", "save"]


@pytest.mark.parametrize("scenario", ["healthy", "terminal", "retry_success", "retry_unstable", "no_budget", "restart_failed"])
def test_desktop_path_controller_preserves_retry_and_sibling_boundaries(scenario):
    from lv_trans.application.desktop_conversion import DesktopPathPorts, DesktopPathRun
    calls, seen = [], []
    attempts = {"a": 0, "b": 0}
    def attempt(path):
        attempts[path] += 1
        calls.append(("attempt", path, attempts[path]))
        bad = path == "a" and scenario != "healthy"
        if scenario == "retry_success" and attempts[path] > 1:
            bad = False
        return {"ok": not bad, "unstable": bad, "terminal": scenario == "terminal"}
    def restart(reason):
        calls.append(("restart", reason))
        return scenario != "restart_failed"
    ports = DesktopPathPorts(
        stopped=lambda: False, progress=lambda *a: None, attempt=attempt,
        failure=lambda *a: pytest.fail("unexpected attempt exception"),
        unstable=lambda value: value["unstable"], terminal=lambda value: value["terminal"],
        restart=restart, restart_reason=lambda value: "fixed",
        settle=lambda index, path, value: seen.append((path, value["ok"])),
        skip=lambda path: seen.append((path, "skipped")),
    )
    state = DesktopPathRun(ports).run(["a", "b"], max_restarts=0 if scenario == "no_budget" else 1)
    if scenario in ("terminal", "no_budget", "restart_failed"):
        assert seen == [("a", False), ("b", "skipped")]
        assert state.unstable and state.index == 1 and state.restarts_used == 0
    else:
        assert seen == [("a", scenario != "retry_unstable"), ("b", True)]
        assert not state.unstable and state.index == 2
        assert state.restarts_used == int(scenario in ("retry_success", "retry_unstable"))
    assert attempts["a"] == (2 if scenario in ("retry_success", "retry_unstable") else 1)
    assert sum(row[0] == "restart" for row in calls) == int(
        scenario in ("retry_success", "retry_unstable", "restart_failed"))


@pytest.mark.parametrize("where", ["progress", "settle", "skip"])
def test_desktop_path_controller_does_not_normalize_postprocessing_exceptions(where):
    from lv_trans.application.desktop_conversion import DesktopPathPorts, DesktopPathRun
    original = ValueError(where)
    failures, calls = [], []
    def callback(name):
        def invoke(*args):
            calls.append(name)
            if name == where:
                raise original
        return invoke
    run = DesktopPathRun(DesktopPathPorts(
        stopped=lambda: False, progress=callback("progress"),
        attempt=lambda path: {"ok": False}, failure=lambda *a: failures.append(a),
        unstable=lambda value: True, terminal=lambda value: True,
        restart=lambda reason: pytest.fail("terminal retry"), restart_reason=lambda value: "unused",
        settle=callback("settle"), skip=callback("skip"),
    ))
    with pytest.raises(ValueError) as caught:
        run.run(["a", "b"], max_restarts=1)
    assert caught.value is original and failures == []
    assert calls == {"progress": ["progress"], "settle": ["progress", "settle"],
                     "skip": ["progress", "settle", "skip"]}[where]


@pytest.mark.parametrize("terminal,healthy,restart_ok", [
    (True, False, False), (False, True, False), (False, False, False), (False, False, True),
])
def test_desktop_recursive_recovery_keeps_distinct_restart_charge(terminal, healthy, restart_ok):
    from lv_trans.application.desktop_conversion import DesktopRecursiveRecovery
    recovery = DesktopRecursiveRecovery(1)
    attempts, restarts = [], []
    def attempt():
        attempts.append(1)
        return object(), {"unstable": not healthy, "terminal": terminal}
    def restart(reason):
        restarts.append(reason)
        assert recovery.restarts_used == 1
        return restart_ok
    for _ in range(2):
        recovery.extract(attempt=attempt, unstable=lambda value: value["unstable"],
                         terminal=lambda value: value["terminal"],
                         restart_reason=lambda value: "fixture", restart=restart)
    assert recovery.restarts_used == int(not terminal and not healthy)
    assert len(restarts) == int(not terminal and not healthy)
    assert len(attempts) == 2 + int(not terminal and not healthy and restart_ok)


@pytest.mark.parametrize("error_type", [InterruptedError, GeneratorExit])
def test_desktop_path_attempt_keeps_original_exception_class_boundary(error_type):
    from lv_trans.application.desktop_conversion import DesktopPathPorts, DesktopPathRun
    original = error_type("fixture")
    seen = []
    def attempt(path):
        raise original
    def failure(path, error):
        assert error is original
        seen.append("normalized")
        return {"ok": False}
    run = DesktopPathRun(DesktopPathPorts(
        stopped=lambda: False, progress=lambda *a: None, attempt=attempt, failure=failure,
        unstable=lambda value: False, terminal=lambda value: False,
        restart=lambda reason: False, restart_reason=lambda value: "",
        settle=lambda *a: seen.append("settled"), skip=lambda path: None,
    ))
    if error_type is GeneratorExit:
        with pytest.raises(GeneratorExit) as caught:
            run.run(["one"], max_restarts=0)
        assert caught.value is original and seen == []
    else:
        assert run.run(["one"], max_restarts=0).index == 1
        assert seen == ["normalized", "settled"]


def test_desktop_actual_batch_unpacks_result_before_client_close(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans import desktop_tools
    calls = []
    client = SimpleNamespace(close=lambda: calls.append("close"))
    monkeypatch.setattr(desktop_tools, "BrokeredAdvisorClient", lambda *a: client)
    monkeypatch.setattr(desktop_tools, "LvTransAgent", lambda *a: SimpleNamespace(client=client))
    registry = DesktopToolRegistry(output_root=tmp_path / "out", com_broker=object())
    monkeypatch.setattr(registry, "_validate_batch_paths", lambda values: ([], []))
    monkeypatch.setattr(registry, "_activate_client", lambda client: calls.append("activate"))
    monkeypatch.setattr(registry, "_release_client", lambda client: calls.append("release"))
    def values(*args, **kwargs):
        for index, value in enumerate(([], 0, 0, 0, False)):
            calls.append(("unpack", index))
            yield value
        calls.append("unpack_done")
    monkeypatch.setattr(registry, "_convert_vi_paths", values)
    report = registry._convert_vi_batch([], "c")
    assert report["ok"] and report["target"] == "c"
    assert calls == ["activate"] + [("unpack", i) for i in range(5)] + ["unpack_done", "release", "close"]


@pytest.mark.parametrize("folder", [False, True])
def test_desktop_actual_inspection_retains_batch_and_folder_cancel_difference(tmp_path, monkeypatch, folder):
    from types import SimpleNamespace
    from lv_trans import desktop_tools
    reads, calls = [], []
    class Aggregate:
        usage = {}
        @property
        def canceled(self):
            reads.append("aggregate")
            if not folder:
                pytest.fail("sparse batch must not consult aggregate cancellation")
            return 1
    client = SimpleNamespace(close=lambda: calls.append("close"))
    monkeypatch.setattr(desktop_tools, "BrokeredAdvisorClient", lambda *a: client)
    monkeypatch.setattr(desktop_tools, "LvTransAgent", lambda *a: SimpleNamespace(client=client))
    registry = DesktopToolRegistry(output_root=tmp_path / "out", com_broker=object())
    monkeypatch.setattr(registry, "_folder_vi_paths", lambda *a: [])
    monkeypatch.setattr(registry, "_validate_batch_paths", lambda *a: ([], []))
    monkeypatch.setattr(registry, "_activate_client", lambda *a: calls.append("activate"))
    monkeypatch.setattr(registry, "_release_client", lambda *a: calls.append("release"))
    def inspect(paths, agent, **kwargs):
        assert ("progress_stage" in kwargs) is folder
        return [], 0, 0, 0, False
    monkeypatch.setattr(registry, "_inspect_vi_paths", inspect)
    monkeypatch.setattr(registry, "_parse_extract_records", lambda *a, **k: (
        [], Aggregate(), tmp_path / "parse.json"))
    report = registry._inspect_vi_folder(tmp_path, True) if folder else registry._inspect_vi_batch([])
    assert report["canceled"] is folder and report["ok"] is True
    assert reads == (["aggregate"] if folder else [])
    assert calls == ["activate", "release", "close"]


def test_desktop_actual_empty_dependency_closure_still_releases_client(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans import desktop_tools
    calls = []
    (tmp_path / "one.vi").write_bytes(b"fixture")
    client = SimpleNamespace(close=lambda: calls.append("close"))
    monkeypatch.setattr(desktop_tools, "BrokeredAdvisorClient", lambda *a: client)
    monkeypatch.setattr(desktop_tools, "LvTransAgent", lambda *a: SimpleNamespace(client=client))
    registry = DesktopToolRegistry(output_root=tmp_path / "out", com_broker=object())
    monkeypatch.setattr(registry, "_activate_client", lambda *a: calls.append("activate"))
    monkeypatch.setattr(registry, "_release_client", lambda *a: calls.append("release"))
    monkeypatch.setattr(registry, "_cached_extraction", lambda path: ("x = 1", ""))
    monkeypatch.setattr(registry, "_build_logic_tree", lambda *a, **k: calls.append("tree") or None)
    report = registry._convert_dependency_closure(tmp_path / "one.vi", "python")
    assert not report["ok"] and not report["terminal_failure"] and not report["canceled"]
    assert calls == ["activate", "tree", "release", "close"]


@pytest.mark.parametrize('name,handler,kind', [
    ('inspect_vi', '_inspect_vi', 'vi'),
    ('convert_vi', '_convert_dependency_closure', 'vi'),
    ('inspect_vi_folder', '_inspect_vi_folder', 'folder'),
    ('read_vi_section', '_read_vi_section', 'section'),
    ('convert_vi_folder', '_convert_vi_folder', 'folder'),
    ('inspect_vi_batch', '_inspect_vi_batch', 'batch'),
    ('convert_vi_batch', '_convert_vi_batch', 'batch'),
])
def test_desktop_dispatch_preserves_handler_lookup_order_and_arguments(tmp_path, monkeypatch, name, handler, kind):
    trace = []
    handler_names = {
        '_inspect_vi', '_convert_dependency_closure', '_inspect_vi_folder',
        '_read_vi_section', '_convert_vi_folder', '_inspect_vi_batch',
        '_convert_vi_batch', '_convert_vi',
    }
    result = {'ok': True}

    class ObservedRegistry(DesktopToolRegistry):
        def __getattribute__(self, key):
            if key in handler_names:
                trace.append(('lookup', key))

                def invoke(*args):
                    trace.append(('call', key, args))
                    return result

                return invoke
            return super().__getattribute__(key)

    registry = ObservedRegistry(output_root=tmp_path / 'out')
    registry._allowed_conversion_target = 'c'
    for checkpoint in ('_dialog_checkpoint', 'auto_grant_checkpoint', 'path_resolution_checkpoint'):
        monkeypatch.setattr(registry, checkpoint, lambda: 0)
    for attach in ('_attach_dialog_summary', '_attach_auto_grant_summary', '_attach_path_resolution_summary'):
        monkeypatch.setattr(registry, attach, lambda value, cursor: value)

    def validate_path(value):
        trace.append(('path', value))
        return Path(value)

    monkeypatch.setattr(registry, '_validated_vi_path', validate_path)
    monkeypatch.setattr(registry, '_validated_vi_folder', validate_path)
    monkeypatch.setattr(registry, '_approve_action',
                        lambda tool, args: trace.append(('approve', tool, args)))
    vi = str(tmp_path / 'input.vi')
    folder = str(tmp_path / 'folder')
    writes = name.startswith('convert_')
    if kind == 'batch':
        arguments = {'vi_paths': [vi, str(tmp_path / 'other.vi')]}
        approved = dict(arguments)
        call_args = (arguments['vi_paths'], 'c') if writes else (arguments['vi_paths'],)
        before_lookup = []
    elif kind == 'folder':
        arguments = {'folder_path': folder, 'recursive': False}
        approved = dict(arguments)
        call_args = (Path(folder), 'c', False) if writes else (Path(folder), False)
        before_lookup = [('path', folder)]
    else:
        arguments = {'vi_path': vi}
        approved = dict(arguments)
        call_args = (Path(vi), 'c') if writes else (Path(vi),)
        before_lookup = [('path', vi)]
    if writes:
        arguments['target'] = 'c'
        approved['target'] = 'c'
        if kind == 'vi':
            approved['include_dependencies'] = True
    if kind == 'section':
        arguments.update(offset=0, max_chars=9)
        expected = [('lookup', handler), ('path', vi), ('call', handler, (Path(vi), 0, 9))]
    else:
        expected = before_lookup + [('approve', name, approved), ('lookup', handler),
                                    ('call', handler, call_args)]
    assert registry._execute_inner(name, arguments) is result
    assert trace == expected
