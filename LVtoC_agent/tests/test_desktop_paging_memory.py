# Domain split from test_desktop_agent.py; original test bodies and final helper bindings retained.
from __future__ import annotations

import sys

from pathlib import Path

from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.batch.orchestrator import BatchResult

from lv_trans.bridge import labview_bitness

from lv_trans.bridge.client import (
    BlockingDialogError,
    OperationCanceledError,
    run_vi_async_with_polling,
    run_vi_with_timeout,
)

from lv_trans.common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractError,
    ExtractErrorCode,
)

from lv_trans.common.logger import set_log_file

from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    assistant_message_from_payload,
    compact_messages,
    content_from_payload,
    fallback_conversion_target,
    labview_instability_reason,
    model_provider_preset,
    normalize_anthropic_endpoint,
    normalize_chat_endpoint,
    normalize_model_provider,
    persisted_tool_memory,
    remembered_subvi_paths,
    recently_operated_folder_paths,
    recently_operated_vi_paths,
    requests_complete_vi_analysis,
    tool_calls_from_message,
    upsert_persisted_tool_memory,
)

from lv_trans.desktop_client import (
    _CONTINUATION_TAIL_CHARS,
    _SECTION_STUB_HEADER,
    _collect_artifact_paths,
    _continuation_bridge_message,
    _fit_messages_to_budget,
    _is_refetchable_section,
    agent_may_analyze_discovered_subvis,
    agent_may_self_read,
    pending_subvi_reads,
)

from lv_trans.desktop_client import announces_pending_tool_work

from lv_trans.desktop_client import vi_access_instruction

from lv_trans.desktop_runtime import (
    desktop_runtime_problem,
    missing_desktop_modules,
)

from lv_trans.desktop_tools import (
    DesktopToolRegistry,
    discover_existing_subvi_paths,
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    DesktopToolRegistry,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_AUTO,
    DesktopToolRegistry,
    _compact_model_value,
    build_pseudocode_outline,
    tool_result_text,
)

from lv_trans.desktop_tools import DesktopToolRegistry, VI_PERMISSION_AUTO

from lv_trans.desktop_tools import discover_existing_subvi_paths

from tempfile import TemporaryDirectory

from types import SimpleNamespace

from unittest.mock import patch

import json

import os

import pytest

import struct

import threading

import time

def _registry(mode, output_root):
    registry = DesktopToolRegistry(output_root=output_root)
    registry.set_user_approved_paths([], [])
    registry.authorize_from_messages([])
    registry.set_permission_mode(mode)
    return registry

def _write_vis(tmp_path, names):
    paths = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"RSRC")
        paths.append(path)
    return paths

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

def test_detects_empty_title_lvdchild():
    g = dg.DialogGuard()
    assert g._is_dialog("LVDChild", "")
    assert g._is_dialog("LVDChild", "   ")
    # 有标题的正常窗口不误判
    assert not g._is_dialog("LVDChild", "AI_Agent_Full Block Diagram")
    assert not g._is_dialog("LVFrame", "")  # 主窗口空标题也不算弹窗

def test_title_pattern_opt_in():
    g = dg.DialogGuard(title_patterns=r"Error|错误")
    assert g._is_dialog("SomeClass", "Error 1055")
    assert g._is_dialog("X", "运行时错误")
    assert not g._is_dialog("X", "Normal Window")

def test_detects_standard_labview_modal_titles_without_opt_in():
    g = dg.DialogGuard()
    assert g._is_dialog("#32770", "Authentication")
    assert g._is_dialog("#32770", "Password")
    assert g._is_dialog("LVDChild", "Error 1099")
    assert g._is_dialog("#32770", "LabVIEW Warning")
    assert not g._is_dialog("#32770", "Open")
    assert not g._is_dialog("LVFrame", "Authentication")

def test_sweep_closes_and_counts(monkeypatch):
    """两轮：首轮命中弹窗发关闭；次轮弹窗消失 → closed_count 结算。"""
    posted: list[int] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted))

    windows = [
        [(0x111, "LVDChild", ""), (0x222, "LVFrame", "LabVIEW")],  # 轮1: 一个弹窗
        [(0x222, "LVFrame", "LabVIEW")],  # 轮2: 弹窗已消失
    ]
    calls = {"i": 0}

    def fake_list():
        idx = min(calls["i"], len(windows) - 1)
        calls["i"] += 1
        return windows[idx]

    monkeypatch.setattr(dg, "_labview_windows", fake_list)

    g = dg.DialogGuard()
    hit1 = g.sweep_once()
    assert hit1 == 1
    assert 0x111 in posted  # 发了 WM_CLOSE
    assert g.closed_count == 0  # 尚未确认消失

    hit2 = g.sweep_once()
    assert hit2 == 0
    assert g.closed_count == 1  # 消失后结算

def test_escalates_to_esc_on_persistent_dialog(monkeypatch):
    posted: list[tuple[int, int]] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted, record_msg=True))
    monkeypatch.setattr(dg, "_labview_windows", lambda: [(0x333, "LVDChild", "")])

    g = dg.DialogGuard()
    g.sweep_once()  # attempt 1 → WM_CLOSE
    g.sweep_once()  # attempt 2 → ESC 升级
    msgs = [m for _, m in posted]
    assert dg.WM_CLOSE in msgs
    assert dg.WM_KEYDOWN in msgs  # 升级发了 ESC

def test_escalates_to_cancel_on_third_attempt(monkeypatch):
    posted: list[tuple[int, int]] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted, record_msg=True))
    monkeypatch.setattr(
        dg,
        "_labview_windows",
        lambda: [(0x444, "#32770", "Authentication")],
    )

    g = dg.DialogGuard()
    g.sweep_once()
    g.sweep_once()
    g.sweep_once()

    assert (0x444, dg.WM_COMMAND) in posted
    assert g.handled_count == 1
    assert g.handled_log == ["class=#32770 title=Authentication"]

def test_close_advisor_tool_windows_closes_vi2python_but_not_user_vi(monkeypatch):
    posted: list[tuple[int, int]] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted, record_msg=True))
    monkeypatch.setattr(
        dg,
        "_labview_windows",
        lambda: [
            (0x555, "LVFrame", "VI2Python_SubVI.vi"),
            (0x556, "LVFrame", "StarSim User Model.vi"),
        ],
    )

    assert dg.close_advisor_tool_windows() == 1
    assert (0x555, dg.WM_CLOSE) in posted
    assert all(hwnd != 0x556 for hwnd, _msg in posted)

class _FakeUser32:
    """最小化替身：只实现 sweep 路径用到的 API。"""

    def __init__(self, sink, record_msg=False):
        self._sink = sink
        self._record_msg = record_msg

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        if self._record_msg:
            self._sink.append((hwnd, msg))
        else:
            self._sink.append(hwnd)
        return 1

_MARKER = "HW_AO_Mapping_field_needle"

@pytest.fixture
def registry_paging(tmp_path, monkeypatch):
    vi_path = tmp_path / "Big.vi"
    vi_path.write_bytes(b"RSRC")
    long_pseudo = ("x" * 30000) + _MARKER + ("y" * 9000)

    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    monkeypatch.setattr(
        DesktopToolRegistry,
        "_inspect_vi",
        lambda self, path: {"ok": True, "pseudo_code": long_pseudo},
    )
    return reg, vi_path, long_pseudo

def test_outline_indexes_nested_clusters_by_offset():
    """The reported miss: a nested cluster is where the asked-about fields live."""

    pseudo = "\n".join(
        [
            'ctl_Extra_Info=panel.addCluster(data={},is_indicator=False,label="Extra Info")',
            '_=ctl_Extra_Info.panel.addArray(data=[],is_indicator=False,label="AI_Scale")',
            'ctl_HW_AO_Mapping=ctl_Mapping_Info.panel.addCluster(data={},'
            'is_indicator=False,label="HW AO Mapping")',
            '_=ctl_HW_AO_Mapping.panel.addArray(data=[],is_indicator=False,label="Index")',
            'a,b=vibridge.subvi(r"D:\\x\\Child.vi",p)',
            "main_diagram.addCaseStructure(1)",
        ]
    )
    outline = build_pseudocode_outline(pseudo)
    by_name = {item["n"]: item for item in outline}

    assert by_name["Extra Info"]["k"] == "control"
    # ctl_X=ctl_Y.panel.addCluster is a container, not a leaf field.
    assert by_name["HW AO Mapping"]["k"] == "cluster"
    assert by_name["AI_Scale"]["k"] == "field"
    assert by_name["Child.vi"]["k"] == "subvi"
    assert any(item["k"] == "casestructure" for item in outline)
    # Offsets must land on the declaration itself.
    hit = by_name["HW AO Mapping"]
    assert pseudo[hit["o"]:].startswith("ctl_HW_AO_Mapping=")

def test_outline_keeps_containers_when_fields_overflow_the_cap():
    """Dropping every field once cost exactly the entry the user asked about."""

    lines = ['ctl_Root=panel.addCluster(data={},is_indicator=False,label="Root")']
    lines += [
        '_=ctl_Root.panel.addArray(data=[],is_indicator=False,label="f{}")'.format(i)
        for i in range(400)
    ]
    lines.append(
        'ctl_Deep=ctl_Root.panel.addCluster(data={},is_indicator=False,label="Deep")'
    )
    outline = build_pseudocode_outline("\n".join(lines))
    kinds = {item["n"]: item["k"] for item in outline}

    assert len(outline) <= 80
    assert kinds["Root"] == "control"
    assert kinds["Deep"] == "cluster"
    # Sampled fields still span the file instead of only its head.
    fields = [item for item in outline if item["k"] == "field"]
    assert fields and fields[-1]["o"] > fields[0]["o"]
    assert outline == sorted(outline, key=lambda item: item["o"])

def test_outline_survives_ahead_of_the_previews(registry_paging):
    """Truncation eats the tail; the index must not be what gets eaten."""

    reg, vi_path, long_pseudo = registry_paging
    payload = {
        "tool": "inspect_vi",
        "subvi_paths": [],
        "pseudo_outline": [{"o": 10, "k": "cluster", "n": "Needle"}],
        "pseudo_code": long_pseudo,
        "subvi_info": long_pseudo,
    }

    text = tool_result_text(payload)

    assert "pseudo_outline" in text
    assert "Needle" in text

def test_inspect_preview_is_marked_as_partial(registry_paging):
    reg, vi_path, long_pseudo = registry_paging
    compacted = _compact_model_value({"pseudo_code": long_pseudo}["pseudo_code"],
                                     key="pseudo_code")

    assert compacted["chars"] == len(long_pseudo)
    assert len(compacted["preview"]) < len(long_pseudo)
    # The model must be told how to get the rest, not just that it is truncated.
    assert "read_vi_section" in compacted["note"]

def test_paging_reaches_content_past_the_preview(registry_paging, scenario_execution_context):
    reg, vi_path, long_pseudo = registry_paging
    reg.bind_execution_context(scenario_execution_context(20, owner_resources=reg.owner_resources()))

    offset = 0
    seen = ""
    for _ in range(20):
        page = reg.execute(
            "read_vi_section",
            {"vi_path": str(vi_path), "offset": offset, "max_chars": 9000},
        )
        seen += page["section_text"]
        offset = page["next_offset"]
        if page["eof"]:
            break

    assert seen == long_pseudo
    assert _MARKER in seen

def test_section_text_survives_model_compaction(registry_paging):
    """A re-trim in _compact_model_value would defeat paging entirely."""

    reg, vi_path, _ = registry_paging
    page = reg.execute(
        "read_vi_section",
        {"vi_path": str(vi_path), "offset": 29000, "max_chars": 4000},
    )

    assert _MARKER in page["section_text"]
    assert _MARKER in tool_result_text(page)

def test_offset_past_the_end_is_reported_not_crashed(registry_paging):
    reg, vi_path, long_pseudo = registry_paging

    page = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "offset": 10 ** 9}
    )

    assert page["eof"] is True
    assert page["section_text"] == ""
    assert page["total_chars"] == len(long_pseudo)

@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"offset": -5}, 0),
        ({"offset": "abc"}, 0),
        ({"offset": None}, 0),
    ],
)
def test_bad_offsets_are_rejected_at_shared_schema_gate(registry_paging, raw, expected):
    reg, vi_path, _ = registry_paging
    # No implicit coercion may hide malformed model arguments at execution.
    with pytest.raises(ValueError, match='Invalid argument: offset'):
        reg.execute("read_vi_section", dict(raw, vi_path=str(vi_path)))

def test_max_chars_is_clamped(registry_paging):
    reg, vi_path, _ = registry_paging

    huge = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "max_chars": 10 ** 6}
    )
    tiny = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "max_chars": 1}
    )

    assert huge["returned_chars"] <= 9000
    assert tiny["returned_chars"] >= 500

def test_paging_still_honours_the_permission_gate(tmp_path, monkeypatch):
    vi_path = tmp_path / "Unapproved.vi"
    vi_path.write_bytes(b"RSRC")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode("ask")

    with pytest.raises(PermissionError):
        reg.execute("read_vi_section", {"vi_path": str(vi_path)})

@pytest.mark.parametrize(
    "text",
    [
        "我需要进一步解析子 VI 来整理完整逻辑。让我检查直接依赖的子 VI。",
        "好的，接下来我会逐个读取这 4 个子 VI。",
        "正在读取核心子 VI…",
    ],
)
def test_announced_reads_are_detected(text):
    assert announces_pending_tool_work(text) is True

@pytest.mark.parametrize(
    "text",
    [
        "以上就是完整的代码逻辑整理，四个数组均已说明。",
        "该 VI 只对 AI/AO 的 scale 与 offset 做校准，其余字段原样透传。",
        "",
    ],
)
def test_finished_answers_are_not_nudged(text):
    assert announces_pending_tool_work(text) is False

def test_complete_coverage_ledger_lists_every_unseen_range(registry_paging, scenario_execution_context):
    reg, vi_path, long_pseudo = registry_paging
    reg.bind_execution_context(scenario_execution_context(20, owner_resources=reg.owner_resources()))
    reg._record_inspection(
        vi_path,
        {
            "pseudo_code": long_pseudo,
            "pseudo_total_chars": len(long_pseudo),
            "subvi_paths": [],
        },
    )

    report = reg.pseudocode_coverage()[0]

    assert report["covered_chars"] == 2400
    assert report["coverage_complete"] is False
    assert report["missing_ranges"][0] == {"offset": 2400, "max_chars": 9000}
    assert sum(item["max_chars"] for item in report["missing_ranges"]) == (
        len(long_pseudo) - 2400
    )

    for request in list(report["missing_ranges"]):
        reg.execute("read_vi_section", {"vi_path": str(vi_path), **request})

    completed = reg.pseudocode_coverage()[0]
    assert completed["covered_chars"] == len(long_pseudo)
    assert completed["coverage_percent"] == 100.0

def test_mark_subvi_analyzed_clears_pending_and_marks_full_coverage(tmp_path):
    """子 Agent 分析完成的子 VI：清 pending + 覆盖台账直接记满，不再催主上下文。"""
    main, child = _write_vis(tmp_path, ["Main.vi", "Child Sub.vi"])
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    registry._record_inspection(
        main,
        {"pseudo_code": "main = 1\n", "subvi_paths": [str(child)]},
    )

    assert registry.pending_subvi_paths() == [str(child)]

    registry.mark_subvi_analyzed(child, 42000)

    assert registry.pending_subvi_paths() == []
    reports = {
        report["vi_path"]: report
        for report in registry.pseudocode_coverage()
    }
    child_report = reports[str(child)]
    assert child_report["total_chars"] == 42000
    assert child_report["covered_chars"] == 42000
    assert child_report["coverage_complete"] is True
    assert child_report["missing_ranges"] == []

def test_compact_logic_completes_analysis_without_marking_raw_offsets(tmp_path):
    main, child = _write_vis(tmp_path, ["Main.vi", "Child.vi"])
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    registry._record_inspection(main, {"pseudo_code": "call", "subvi_paths": [str(child)]})
    registry._record_pseudocode_coverage(child, 42000, 0, 500)
    original = registry._pseudocode_coverage_report(child)
    registry.mark_subvi_analyzed(child, None)
    assert registry.pending_subvi_paths() == []
    assert registry._pseudocode_coverage_report(child) == original
    assert original["covered_chars"] == 500 and not original["coverage_complete"]


def test_full_source_cache_keeps_code_beyond_tool_preview_limit(registry_paging):
    reg, vi_path, _ = registry_paging
    long_pseudo = ("a" * 65000) + "TAIL_BRANCH_NEEDLE" + ("z" * 2000)
    revision = reg._inspection_cache_key(vi_path)
    reg._pseudo_source_cache[revision] = long_pseudo

    page = reg.execute(
        "read_vi_section",
        {"vi_path": str(vi_path), "offset": 64000, "max_chars": 4000},
    )

    assert "TAIL_BRANCH_NEEDLE" in page["section_text"]
    assert page["total_chars"] == len(long_pseudo)
    assert page["coverage"]["coverage_complete"] is False

@pytest.fixture
def registry(tmp_path, monkeypatch):
    main = tmp_path / "Main.vi"
    child_a = tmp_path / "Child A.vi"
    child_b = tmp_path / "Child B.vi"
    for item in (main, child_a, child_b):
        item.write_bytes(b"RSRC")

    payloads = {
        main.name: [str(child_a), str(child_b)],
        child_a.name: [],
        child_b.name: [],
    }

    def fake_inspect(self, vi_path):
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "pseudo_code": "x" * 500,
            "subvi_paths": payloads[Path(vi_path).name],
        }
        self._record_inspection(Path(vi_path), payload)
        return payload

    monkeypatch.setattr(DesktopToolRegistry, "_inspect_vi", fake_inspect)
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    return reg, main, child_a, child_b

def test_recursive_logic_tree_autobuild_is_gated_by_permission_and_root(
    registry,
    monkeypatch,
):
    reg, main, child_a, _ = registry
    calls = []

    class FakeTree:
        artifact_path = str(main.parent / "out" / "Main.vi_logic_tree.json")
        total = 2
        succeeded = 2
        degraded = 0
        failed = 0
        skipped = 0
        truncated_reason = ""
        edges = {str(main).lower(): [str(child_a)], str(child_a).lower(): []}
        nodes_by_path = {
            "main": SimpleNamespace(vi_path=str(main)),
            "child": SimpleNamespace(vi_path=str(child_a)),
        }

        def compact_text(self):
            return "Main.vi\n  ChildA.vi: child role"

    class FakeCoordinator:
        def __init__(self, _output_root):
            pass

        def parse_recursively(self, request, *, stop_event=None, on_progress=None):
            assert callable(on_progress)
            calls.append((request, stop_event))
            return FakeTree()

    monkeypatch.setattr(
        "lv_trans.desktop_tools.RecursiveParseCoordinator",
        FakeCoordinator,
    )
    result = SimpleNamespace(pseudo_code="root", subvi_info="SubVI: ChildA.vi")

    tree = reg._build_logic_tree(main, result, object(), revision=reg._inspection_cache_key(main))

    assert tree is not None
    assert tree["logic_tree_paths"] == [str(child_a)]
    assert calls[0][0].main_vi_path == str(main)
    assert calls[0][0].execution_mode == "auto"

    reg._record_inspection(
        main,
        {"pseudo_code": "root", "subvi_paths": [str(child_a)]},
    )
    assert reg._should_build_logic_tree(child_a) is False

    reg.set_permission_mode("ask")
    assert reg._build_logic_tree(main, result, object(), revision=reg._inspection_cache_key(main)) is None
    assert len(calls) == 1

    # 请求批准模式只要主 VI 已明确批准，其真实调用图后代属于同一解析任务；
    # 递归子 Agent 自行读取，不再要求用户逐个提交子 VI。
    reg.set_user_approved_paths([str(main)], [])
    reg.authorize_from_messages([])
    tree = reg._build_logic_tree(main, result, object(), revision=reg._inspection_cache_key(main))
    assert tree is not None
    assert len(calls) == 2

def test_recursive_logic_tree_stops_child_after_nonretryable_com_timeout(tmp_path):
    main, child = _write_vis(tmp_path, ["Main.vi", "Child.vi"])
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    calls = []
    child_attempts = 0

    class FakeAgent:
        def extract(self, task):
            nonlocal child_attempts
            calls.append(task.vi_path.name)
            if task.vi_path == child:
                child_attempts += 1
                if child_attempts == 1:
                    return SimpleNamespace(
                        pseudo_code="",
                        subvi_info="",
                        errors=["LabVIEW COM call timed out"],
                        error_codes=["COM_TIMEOUT"],
                    )
            return SimpleNamespace(
                pseudo_code="value = 1\n",
                subvi_info="",
                errors=[],
                error_codes=[],
            )

    restarts = []
    result = SimpleNamespace(
        pseudo_code="result = 1\n",
        subvi_info='SubVI: "{}"'.format(child),
    )
    with patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        tree = registry._build_logic_tree(main, result, FakeAgent(), revision=registry._inspection_cache_key(main))

    assert tree is not None
    assert calls == ["Child.vi"]
    assert child_attempts == 1
    assert restarts == []
    assert tree["logic_tree_stats"] == {
        "total": 2,
        "succeeded": 1,
        "degraded": 0,
        "failed": 1,
        "skipped": 0,
        "truncated_reason": "",
    }
    nodes = json.loads(Path(tree["logic_tree_file"]).read_text(encoding="utf-8"))["nodes_by_path"]
    child_node = next(node for node in nodes.values() if node["vi_name"] == "Child")
    assert child_node["status"] == "failed"
    assert child_node["skipped_reason"] == "extraction_failed"
    assert child_node["extraction_diagnostics"][0]["code"] == "COM_TIMEOUT"
    assert child_node["extraction_diagnostics"][0]["retryable"] is False
    assert child_node["extraction_diagnostics"][0]["session_valid"] is False

def test_build_logic_tree_caches_child_extractions_and_writes_records(tmp_path):
    """树遍历提取的子 VI 伪代码必须留缓存 + 落 record：树外再读零 COM。"""
    main, child = _write_vis(tmp_path, ["Main.vi", "Child Sub.vi"])
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    extract_calls = []

    class FakeAgent:
        def extract(self, task):
            extract_calls.append(task.vi_path)
            return SimpleNamespace(
                pseudo_code="child_needle = 1\n",
                subvi_info="",
                errors=[],
                error_codes=[],
            )

    # 子节点经 AST dependencies（vibridge.subvi 调用）解析——与 2026-09-02
    # 带空格路径案例同路径，不再依赖 subvi_info 正则。
    result = SimpleNamespace(
        pseudo_code='result = vibridge.subvi(r"{}", left)\n'.format(child),
        subvi_info="",
    )

    tree = registry._build_logic_tree(main, result, FakeAgent(), revision=registry._inspection_cache_key(main))

    assert tree is not None
    assert extract_calls == [child]
    assert registry._full_pseudo_for(child) == "child_needle = 1\n"
    child_key = os.path.normcase(os.path.normpath(str(child)))
    assert registry._logic_tree_pseudo_by_path[child_key] == "child_needle = 1\n"

    record_path = Path(registry._logic_tree_record_by_path[child_key])
    assert record_path.is_file()
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["ok"] is True
    # record 里是全文（_full_pseudo_for 缓存覆盖预览截断）
    assert record["pseudo_code"] == "child_needle = 1\n"

    # 树外再读同一路径：命中 _inspect_cache，FakeAgent 不再被调用（零 COM）。
    section = registry.execute(
        "read_vi_section",
        {"vi_path": str(child), "offset": 0, "max_chars": 500},
    )
    assert extract_calls == [child]
    assert section["section_text"].startswith("child_needle")

def test_recursive_logic_tree_skips_poisoned_session_even_with_restart_budget(tmp_path, monkeypatch):
    main, timeout_a, timeout_b, good = _write_vis(
        tmp_path,
        ["Main.vi", "Timeout A.vi", "Timeout B.vi", "Good.vi"],
    )
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    monkeypatch.setenv("LV_TRANS_BATCH_MAX_RESTARTS", "1")
    calls = []

    class FakeAgent:
        def extract(self, task):
            calls.append(task.vi_path.name)
            if task.vi_path in {timeout_a, timeout_b}:
                return SimpleNamespace(
                    pseudo_code="",
                    subvi_info="",
                    errors=["LabVIEW COM call timed out"],
                    error_codes=["COM_TIMEOUT"],
                )
            return SimpleNamespace(
                pseudo_code="value = 1\n",
                subvi_info="",
                errors=[],
                error_codes=[],
            )

    restarts = []
    result = SimpleNamespace(
        pseudo_code="result = 1\n",
        subvi_info='\n'.join(
            'SubVI: "{}"'.format(path)
            for path in (timeout_a, timeout_b, good)
        ),
    )
    with patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        tree = registry._build_logic_tree(main, result, FakeAgent(), revision=registry._inspection_cache_key(main))

    assert tree is not None
    assert calls == ["Timeout A.vi"]
    assert restarts == []
    assert tree["logic_tree_stats"] == {
        "total": 4,
        "succeeded": 1,
        "degraded": 0,
        "failed": 1,
        "skipped": 2,
        "truncated_reason": "",
    }
    nodes = json.loads(Path(tree["logic_tree_file"]).read_text(encoding="utf-8"))["nodes_by_path"]
    by_name = {node["vi_name"]: node for node in nodes.values()}
    assert by_name["Timeout A"]["status"] == "failed"
    assert by_name["Timeout A"]["extraction_diagnostics"][0]["code"] == "COM_TIMEOUT"
    for name in ("Timeout B", "Good"):
        assert by_name[name]["status"] == "skipped"
        assert by_name[name]["skipped_reason"] == "session_unhealthy"
        diagnostic = by_name[name]["extraction_diagnostics"][0]
        assert diagnostic["code"] == "LV_SESSION_UNHEALTHY"
        assert diagnostic["details"]["stage"] == "session_gate"
        assert diagnostic["details"]["previous_code"] == "COM_TIMEOUT"

def test_unparsed_subvis_are_reported_after_the_parent_is_read(registry):
    reg, main, child_a, child_b = registry
    assert pending_subvi_reads(reg) == []

    reg.execute("inspect_vi", {"vi_path": str(main)})

    assert sorted(pending_subvi_reads(reg)) == sorted([str(child_a), str(child_b)])

def test_pending_shrinks_as_children_are_read(registry, scenario_execution_context):
    reg, main, child_a, child_b = registry
    reg.bind_execution_context(scenario_execution_context(3, owner_resources=reg.owner_resources()))
    reg.execute("inspect_vi", {"vi_path": str(main)})
    reg.execute("inspect_vi", {"vi_path": str(child_a)})

    assert pending_subvi_reads(reg) == [str(child_b)]

    reg.execute("inspect_vi", {"vi_path": str(child_b)})
    assert pending_subvi_reads(reg) == []

def _memory(local_path, children):
    return {
        "role": "system",
        "kind": "tool_memory",
        "local_path": str(local_path),
        "subvi_paths": [str(child) for child in children],
        "content": "记忆",
    }

def test_pending_comes_from_tool_memory_when_the_registry_is_cold(registry):
    """The reported miss: host reused a remembered result, so nothing re-parsed.

    A fresh registry knows nothing, but the conversation plainly lists unread
    children — reading only the registry returned [] on exactly the turns that
    needed the nudge.
    """

    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    cold.set_permission_mode(VI_PERMISSION_AUTO)
    work = [_memory(main, [child_a, child_b])]

    assert cold.pending_subvi_paths() == []
    assert sorted(pending_subvi_reads(cold, work)) == sorted(
        [str(child_a), str(child_b)]
    )

def test_memory_marks_its_own_vi_as_already_read(registry):
    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    work = [_memory(main, [child_a, child_b]), _memory(child_a, [])]

    assert pending_subvi_reads(cold, work) == [str(child_b)]

    work.append(_memory(child_b, []))
    assert pending_subvi_reads(cold, work) == []

def test_recursive_logic_tree_keeps_descendants_pending_model_analysis(registry):
    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    cold.set_permission_mode(VI_PERMISSION_AUTO)
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": str(main),
            "ok": True,
            "pseudo_code": "root logic",
            "subvi_paths": [str(child_a)],
            "logic_tree": {
                "logic_tree_file": str(main.parent / "out" / "Main.vi_logic_tree.json"),
                "logic_tree_paths": [str(child_a), str(child_b)],
                "logic_tree_summary": "Main -> Child A -> Child B",
            },
        },
    )

    assert pending_subvi_reads(cold, [memory]) == [str(child_a), str(child_b)]
    assert memory["logic_tree_paths"] == [str(child_a), str(child_b)]
    assert "确定性子 Agent" in str(memory["content"])

def test_pending_dedupes_across_memory_and_registry(registry):
    reg, main, child_a, child_b = registry
    reg.execute("inspect_vi", {"vi_path": str(main)})
    work = [_memory(main, [child_a, child_b])]

    pending = pending_subvi_reads(reg, work)

    assert sorted(pending) == sorted([str(child_a), str(child_b)])
    assert len(pending) == len(set(pending))

def test_path_casing_does_not_resurrect_a_read_vi(registry):
    _, main, child_a, _ = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    work = [
        _memory(main, [str(child_a).upper()]),
        _memory(str(child_a).lower(), []),
    ]

    assert pending_subvi_reads(cold, work) == []

def test_self_read_is_gated_on_the_permission_mode(registry):
    reg, main, child_a, _ = registry
    assert agent_may_self_read(reg) is True
    assert agent_may_analyze_discovered_subvis(reg) is True

    reg.set_permission_mode("ask")
    assert agent_may_self_read(reg) is False
    assert agent_may_analyze_discovered_subvis(reg) is False

    # 用户只批准主 VI；真实 inspection 发现的直接子 VI 由宿主自动授权，
    # 但这不会把 ask 模式扩大成任意文件自助读取。
    reg.set_user_approved_paths([str(main)], [])
    reg.authorize_from_messages(
        [{"role": "user", "content": "解析 `{}` 及子 VI".format(main)}]
    )
    reg.execute("inspect_vi", {"vi_path": str(main)})
    assert agent_may_self_read(reg) is False
    assert agent_may_analyze_discovered_subvis(reg) is True
    assert reg.execute("inspect_vi", {"vi_path": str(child_a)})["ok"] is True

def test_missing_registry_api_is_tolerated():
    assert pending_subvi_reads(object()) == []
    assert agent_may_self_read(object()) is False
    assert agent_may_analyze_discovered_subvis(object()) is False

def _section_message(offset=0, size=6000):
    return {
        "role": "tool",
        "name": "read_vi_section",
        "content": json.dumps(
            {
                "vi_path": r"D:\x\Big.vi",
                "offset": offset,
                "next_offset": offset + size,
                "section_text": "s" * size,
            },
            ensure_ascii=False,
        ),
    }

def test_sections_are_evicted_before_other_tool_output():
    section = _section_message()
    other = {"role": "tool", "name": "inspect_vi", "content": "y" * 6000}
    messages = [section, other, {"role": "user", "content": "问题"}]

    # Budget that dropping the section alone satisfies.
    _fit_messages_to_budget(messages, budget=8000)

    assert messages[0]["content"].startswith("[伪代码分段已从上下文移除")
    # The non-refetchable result keeps its content until sections are exhausted.
    assert messages[1]["content"] == "y" * 6000

def test_stub_carries_enough_to_fetch_the_same_slice_again():
    messages = [_section_message(offset=18000, size=9000)]

    _fit_messages_to_budget(messages, budget=200)

    stub = messages[0]["content"]
    assert "offset=18000" in stub
    assert r"D:\x\Big.vi" in stub
    assert "read_vi_section" in stub

def test_already_stubbed_sections_are_not_reprocessed():
    messages = [_section_message(), _section_message(offset=9000)]
    _fit_messages_to_budget(messages, budget=100)

    assert all(
        str(m["content"]).startswith("[伪代码分段已从上下文移除") for m in messages
    )
    assert all(not _is_refetchable_section(m) for m in messages)

def test_unparseable_section_still_yields_a_usable_stub():
    messages = [{"role": "tool", "name": "read_vi_section", "content": "not json" * 200}]

    _fit_messages_to_budget(messages, budget=100)

    assert messages[0]["content"].startswith("[伪代码分段已从上下文移除")
    assert "read_vi_section" in messages[0]["content"]

def test_complete_analysis_page_is_preserved_until_coverage_note_exists():
    section = _section_message(size=6000)
    section["coverage_note_pending"] = True
    assistant = {"role": "assistant", "content": "a" * 6000}
    latest = {"role": "user", "content": "继续完整解析"}
    messages = [section, assistant, latest]

    _fit_messages_to_budget(messages, budget=7600)

    assert messages[0]["content"] == section["content"]
    assert not str(messages[0]["content"]).startswith(_SECTION_STUB_HEADER)
    assert len(str(messages[1]["content"])) < 6000

def test_validated_vi_path_auto_grants_subvi_of_approved_main(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry, _path_key

    main = tmp_path / "Main.vi"
    main.write_bytes(b"")
    child = tmp_path / "Child.vi"
    child.write_bytes(b"")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg._permission_mode = "ask"
    reg._approved_vi_paths.add(_path_key(main))
    reg._record_inspection(
        main, {"pseudo_code": "x", "pseudo_total_chars": 1, "subvi_paths": [str(child)]}
    )
    # 子 VI 命中“已审批主 VI 的子 VI”→ 自动授权，不抛 PermissionError
    resolved = reg._validated_vi_path(str(child))
    assert resolved.resolve() == child.resolve()
    assert any("Child.vi" in entry for entry in reg._auto_granted_log)

def test_validated_vi_path_denies_subvi_of_unapproved_main(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry

    main = tmp_path / "Main.vi"
    main.write_bytes(b"")
    child = tmp_path / "Child.vi"
    child.write_bytes(b"")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg._permission_mode = "ask"
    # 记录了父子关系，但主 VI 未审批 → 仍拒绝
    reg._record_inspection(
        main, {"pseudo_code": "x", "pseudo_total_chars": 1, "subvi_paths": [str(child)]}
    )
    with pytest.raises(PermissionError):
        reg._validated_vi_path(str(child))

def test_validated_vi_path_denies_unrelated_path(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry

    other = tmp_path / "Other.vi"
    other.write_bytes(b"")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg._permission_mode = "ask"
    with pytest.raises(PermissionError):
        reg._validated_vi_path(str(other))

@pytest.fixture(autouse=True)
def _isolate_model_io(monkeypatch, tmp_path):
    """No test may use user settings, credentials, or a real model endpoint."""
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
        def set_api_key(self, *args, **kwargs):
            pass
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    for module in ('lv_trans.llm.model_settings', 'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.app_data_dir', lambda: tmp_path / 'settings')
    def deny_network(*args, **kwargs):
        raise AssertionError('Real network access forbidden in offline tests')
    monkeypatch.setattr('urllib.request.urlopen', deny_network)

pytestmark = pytest.mark.integration
