"""Tests for the isolated per-VI analysis and polish pipeline."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from lv_trans.desktop_subvi_analysis import (
    ARTIFACT_SCHEMA_VERSION,
    PAGE_CHARS,
    PAGE_OVERLAP_CHARS,
    PROMPT_CONTRACT_VERSION,
    SINGLE_SHOT_CHARS,
    SubVIAnalysisJob,
    SubVIAnalysisRunner,
)


class FakeClient:
    """Record each provider-neutral model turn and replay scripted replies."""

    def __init__(self, script=None):
        self.calls = []
        self.script = list(script or [])

    def _stream_turn(
        self,
        messages,
        stop_event,
        *,
        tools=None,
        on_reasoning=None,
        output_char_limit=None,
        max_tokens=None,
        mark_length=True,
        emit_content=True,
    ):
        self.calls.append(
            {
                "messages": [dict(item) for item in messages],
                "tools": tools,
                "emit_content": emit_content,
            }
        )
        if self.script:
            reply = self.script.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return {"content": "默认回复"}
        yield  # pragma: no cover - generator contract


def _make_vi(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_bytes(b"RSRC")
    return path


def _paged_pseudo(pages: int) -> str:
    return "".join(
        "段落{:02d}_".format(index) + "a" * (PAGE_CHARS - len("段落00_"))
        for index in range(pages)
    )


def _grounded(body: str, facts=None) -> dict:
    return {
        "content": "{}\n【关键事实台账】{}".format(
            body,
            json.dumps(facts or [], ensure_ascii=False),
        )
    }


def _polished(body: str, compact: str) -> dict:
    return {"content": "{}\n{}{}".format(body, "【精简摘要】", compact)}


def test_analyze_one_pages_then_polishes_and_stubs_old_pages(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    pseudo = _paged_pseudo(4)
    grounded = "映射输入通道，并把工程量写到顶层输出。"
    client = FakeClient(
        script=[
            {"content": "笔记1：读取输入通道"},
            {"content": "笔记2：应用映射"},
            {"content": "笔记3：按条件选择量程"},
            {"content": "笔记4：写出工程量"},
            _grounded(grounded),
            _polished("将输入映射为工程量并写出。", "输入映射为工程量"),
        ]
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out")
    job = SubVIAnalysisJob(
        vi_path=str(vi),
        pseudo_code=pseudo,
        subvi_info="输入：原始值；输出：工程量",
    )

    outcome = runner.analyze_one(job)

    assert outcome.status == "succeeded"
    assert outcome.polish_status == "succeeded"
    assert outcome.grounded_draft == grounded
    assert outcome.summary == "将输入映射为工程量并写出。"
    assert outcome.compact_summary == "输入映射为工程量"
    assert outcome.pages == 4
    assert outcome.total_chars == len(pseudo)
    assert outcome.coverage_complete is True
    assert outcome.covered_chars == len(pseudo)
    assert outcome.page_notes == [
        "笔记1：读取输入通道",
        "笔记2：应用映射",
        "笔记3：按条件选择量程",
        "笔记4：写出工程量",
    ]
    assert len(client.calls) == 6
    assert all(
        call["tools"] is None and call["emit_content"] is False
        for call in client.calls
    )

    synthesis_text = "".join(
        str(item.get("content")) for item in client.calls[-2]["messages"]
    )
    assert "段落00_" not in synthesis_text
    assert "段落03_" not in synthesis_text
    assert "〔第 1/4 段已读取并记笔记〕" in synthesis_text
    assert "笔记1：读取输入通道" in synthesis_text

    polish_text = "".join(
        str(item.get("content")) for item in client.calls[-1]["messages"]
    )
    assert grounded in polish_text
    assert pseudo not in polish_text
    assert "中间变量" in polish_text

    page2_text = "".join(
        str(item.get("content")) for item in client.calls[1]["messages"]
    )
    assert "段落00_" not in page2_text
    assert "段落01_" in page2_text

    artifact = json.loads(Path(outcome.artifact_path).read_text(encoding="utf-8"))
    assert artifact["schema_version"] == ARTIFACT_SCHEMA_VERSION
    assert artifact["prompt_contract_version"] == PROMPT_CONTRACT_VERSION
    assert artifact["polish_status"] == "succeeded"
    assert artifact["grounded_draft"] == grounded
    assert artifact["compact_summary"] == "输入映射为工程量"
    assert artifact["fact_schema_version"] == 1
    assert artifact["critical_facts"] == []
    assert artifact["fact_capture_complete"] is True


def test_analyze_one_single_shot_uses_grounded_then_polish_turn(tmp_path):
    vi = _make_vi(tmp_path, "Small.vi")
    pseudo = "left=1\nright=2\nresult=left+right\n"
    client = FakeClient(
        script=[
            _grounded("把两个顶层输入相加后输出。"),
            _polished("将两个输入相加并输出结果。", "两输入相加并输出"),
        ]
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out")

    outcome = runner.analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code=pseudo)
    )

    assert outcome.status == "succeeded"
    assert outcome.pages == 1
    assert len(pseudo) <= SINGLE_SHOT_CHARS
    assert len(client.calls) == 2
    system_text = str(client.calls[0]["messages"][0]["content"])
    synthesis_text = str(client.calls[0]["messages"][1]["content"])
    polish_text = str(client.calls[1]["messages"][1]["content"])
    assert "数组追加" in system_text
    assert "不得转交用户补充" in system_text
    assert "精确来源路径" in synthesis_text
    assert "N=3" in synthesis_text
    assert "索引 0、1、2" in synthesis_text
    assert "逐迭代 selector" in synthesis_text
    assert "初值、本次使用值、回写规则" in synthesis_text
    assert "dataflow" in synthesis_text
    assert "declaration" in synthesis_text
    assert "when_true" in synthesis_text
    assert "最大值、最大值索引、最小值、最小值索引" in synthesis_text
    assert "【关键事实台账】" in synthesis_text
    assert pseudo in synthesis_text
    assert pseudo not in polish_text
    assert outcome.coverage_complete is True


def test_model_view_coverage_and_cache_remain_bound_to_original_report(tmp_path):
    from lv_trans.ir.serialize import module_to_dict
    from lv_trans.saved_graph.saved_graph_ir import build_saved_graph_module
    import ast

    path = _make_vi(tmp_path, "Child.vi")
    graph = {"sha256": "a" * 64, "module": "child", "calls": []}
    module = build_saved_graph_module(str(path), graph, ast.parse("def child():\n    pass"),
                                      [], source_sha256=graph["sha256"])
    raw = json.dumps({"representation": "saved-graph-ir-json", "ir": module_to_dict(module)}, indent=2)
    job = SubVIAnalysisJob(str(path), raw)
    client = FakeClient([_grounded("无输出"), _polished("无输出", "无输出")])
    runner = SubVIAnalysisRunner(client, tmp_path / "out")
    outcome = runner.analyze_one(job)
    assert outcome.status == "succeeded" and outcome.job.pseudo_code == raw
    assert outcome.covered_chars == outcome.total_chars < len(raw)
    assert json.loads(Path(outcome.artifact_path).read_text(encoding="utf8"))["coverage"]["original_chars"] == len(raw)
    assert "/ir/body/0/attrs/saved_graph" in client.calls[0]["messages"][-1]["content"]
    assert '"structured_profile"' not in client.calls[0]["messages"][-1]["content"]
    assert runner.load_cached(job).evidence_kind == outcome.evidence_kind
    assert runner.load_cached(SubVIAnalysisJob(str(path), raw, parse_degraded=True)) is None


def _restore_report_pages(pages):
    """Independent reader for the structural page format, including split arrays."""
    def place(existing, path, value, offset):
        if path:
            key, *rest = path
            if isinstance(key, int):
                existing = existing or []
                existing.extend([None] * max(0, key + 1 - len(existing)))
                existing[key] = place(existing[key], rest, value, offset)
            else:
                existing = existing or {}
                existing[key] = place(existing.get(key), rest, value, offset)
            return existing
        if isinstance(value, list):
            existing = existing or []
            assert len(existing) == offset
            existing.extend(value)
            return existing
        if isinstance(value, dict):
            return dict(existing or {}, **value)
        return value

    tree = {}
    templates = json.loads(pages[0].splitlines()[0])["templates"]
    for page in pages:
        header, *records = page.split("\n")
        assert json.loads(header)["templates"] == templates
        for record in map(json.loads, records):
            tree = place(tree, record["path"], record["value"], record["offset"])

    def expand(item):
        if isinstance(item, list):
            return [expand(v) for v in item]
        if isinstance(item, dict):
            if set(item) == {"$vi_ref"}:
                return expand(tree["definitions"][str(item["$vi_ref"])])
            if set(item) == {"$row"}:
                number, *values = item["$row"]
                shape = templates[number]
                assert len(values) == len(shape["fields"])
                return dict(shape["fixed"], **{k: expand(v) for k, v in zip(shape["fields"], values)})
            return {k: expand(v) for k, v in item.items()}
        return item
    return expand(tree["root"])


def test_structural_report_pages_roundtrip_with_independent_windows():
    from lv_trans.agent.context import encoded_text_chars
    from lv_trans.agent.report_pages import saved_graph_pages

    repeated = {"type": "array", "label": "端子", "values": [1, True, "字段\n值"] * 20}
    doc = {"representation": "saved-graph-ir-json", "ir": {"body": [
        {"source": i, "default": None, "arg": repeated, "calls": [repeated] * (i % 4)}
        for i in range(800)], "results": [repeated, None, -2.5]}}
    text = json.dumps(doc, ensure_ascii=False, indent=2)
    pages = saved_graph_pages(text, 3200)
    assert len(pages) > 2 and max(map(encoded_text_chars, pages)) <= 3200
    assert json.dumps(_restore_report_pages(pages), sort_keys=True) == json.dumps(doc, sort_keys=True)
    assert saved_graph_pages('{"representation":"saved-graph-ir-json","ir":{"$vi_ref":1}}', 2000) is None


def test_dependency_scheduling_prioritizes_distinct_callers(tmp_path):
    paths = {name: str(_make_vi(tmp_path, name + ".vi")) for name in ("A", "Z", "P", "Q")}
    jobs = [SubVIAnalysisJob(vi_path=paths[name], pseudo_code="logic_" + name,
                             child_paths=[paths[child] for child in children])
            for name, children in [("P", "AAAAZ"), ("Q", "Z"), ("A", ""), ("Z", "")]]
    client = FakeClient([reply for name in ("Z", "A", "P", "Q")
                         for reply in (_grounded(name), _polished(name, name))])
    outcomes = SubVIAnalysisRunner(client, tmp_path / "out").analyze_many(jobs)
    assert len(outcomes) == 4 and all(item.status == "succeeded" for item in outcomes)
    assert "logic_Z" in client.calls[0]["messages"][-1]["content"]
    assert "logic_A" in client.calls[2]["messages"][-1]["content"]
    assert [child.vi_name for child in jobs[0].child_summaries] == ["A", "Z"]


def test_parent_folds_wide_dependency_evidence_with_real_budget(tmp_path, monkeypatch):
    import re
    from lv_trans.agent.context import ContextEngine
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.agent.subtask_contracts import ChildAnalysisSummary
    from lv_trans.desktop_client import ModelSettings

    client = AgentRuntime(ModelSettings(api_key="test-key", max_input_chars=20000))
    groups, synthesis = [], []
    def stream(messages, _stop, **kwargs):
        prepared = ContextEngine().prepare(messages, [], client.compiled_prompt, client.run_configuration,
                                           model_input_cap_chars=20000)
        assert prepared.estimated_chars <= 20000
        content = messages[-1]["content"]
        if "请把以下材料压缩" in content:
            markers = re.findall(r"VALUE_\d{3}", content)
            groups.extend(markers)
            return {"content": " ".join(markers)}
        if "root_source" in content:
            synthesis.append(content)
            return _grounded("父 VI 汇总映射。")
        return _polished("父 VI 汇总映射。", "映射输出")
        yield

    monkeypatch.setattr(client, "_stream_turn", stream)
    markers = ["VALUE_{:03d}".format(i) for i in range(100)]
    children = [ChildAnalysisSummary(vi_path=marker + ".vi", status="succeeded",
                                     compact_summary="映射\n\t" * 150 + marker, fact_capture_complete=True)
                for marker in markers]
    outcome = SubVIAnalysisRunner(client, tmp_path / "out").analyze_one(SubVIAnalysisJob(
        vi_path=str(_make_vi(tmp_path, "Root.vi")), pseudo_code="root_source", child_summaries=children))
    assert outcome.status == "succeeded", outcome.error
    assert set(groups) == set(markers)
    assert len(synthesis) == 1 and all(marker in synthesis[0] for marker in markers)


def test_cache_hit_makes_zero_model_calls_and_preserves_current_job(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    pseudo = "value = 1\n" * 200
    root = tmp_path / "out"
    initial_job = SubVIAnalysisJob(
        vi_path=str(vi),
        pseudo_code=pseudo,
        subvi_info="输出：常量",
        depth=0,
        child_paths=[],
    )
    first = FakeClient(
        script=[
            _grounded("输出固定常量。"),
            _polished("输出固定常量。", "输出常量"),
        ]
    )
    SubVIAnalysisRunner(first, root).analyze_one(initial_job)
    assert len(first.calls) == 2

    current_job = SubVIAnalysisJob(
        vi_path=str(vi),
        pseudo_code=pseudo,
        subvi_info="输出：常量",
        depth=0,
        child_paths=[],
    )
    second = FakeClient()
    outcome = SubVIAnalysisRunner(second, root).analyze_one(current_job)

    assert outcome.cached is True
    assert outcome.status == "succeeded"
    assert second.calls == []
    assert outcome.job is current_job
    assert outcome.job.depth == 0
    assert outcome.compact_summary == "输出常量"


def test_cache_invalidates_when_interface_or_contract_changes(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    pseudo = "value = 1\n"
    root = tmp_path / "out"
    client = FakeClient(
        script=[
            _grounded("输出一个值。"),
            _polished("输出一个值。", "输出值"),
        ]
    )
    first = SubVIAnalysisRunner(client, root).analyze_one(
        SubVIAnalysisJob(
            vi_path=str(vi),
            pseudo_code=pseudo,
            subvi_info="输出：A",
        )
    )

    changed_interface = SubVIAnalysisJob(
        vi_path=str(vi),
        pseudo_code=pseudo,
        subvi_info="输出：B",
    )
    assert SubVIAnalysisRunner(FakeClient(), root).load_cached(changed_interface) is None

    artifact_path = Path(first.artifact_path)
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    artifact.pop("prompt_contract_version")
    artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    assert SubVIAnalysisRunner(FakeClient(), root).load_cached(
        SubVIAnalysisJob(
            vi_path=str(vi),
            pseudo_code=pseudo,
            subvi_info="输出：A",
        )
    ) is None


def test_polish_failure_uses_grounded_fallback_and_is_not_reused(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    pseudo = "value = 1\n"
    root = tmp_path / "out"
    grounded = "读取输入并将结果写到顶层输出。"
    client = FakeClient(
        script=[
            _grounded(grounded),
            RuntimeError("route reset 1"),
            RuntimeError("route reset 2"),
        ]
    )

    outcome = SubVIAnalysisRunner(client, root).analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code=pseudo)
    )

    assert outcome.status == "degraded"
    assert outcome.polish_status == "fallback"
    assert outcome.summary == grounded
    assert outcome.compact_summary == grounded
    assert any("逻辑整理失败" in item for item in outcome.degradation_reasons)
    assert outcome.artifact_path
    assert SubVIAnalysisRunner(FakeClient(), root).load_cached(outcome.job) is None


def test_stop_event_cancels_without_artifact(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    pseudo = _paged_pseudo(3)
    client = FakeClient(script=[{"content": "笔记1"}])
    stop = threading.Event()

    def on_progress(stage, payload):
        if stage == "page":
            stop.set()

    runner = SubVIAnalysisRunner(client, tmp_path / "out", on_progress=on_progress)
    outcome = runner.analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code=pseudo),
        stop_event=stop,
    )

    assert outcome.status == "canceled"
    assert outcome.artifact_path == ""
    analysis_root = tmp_path / "out" / ".lv_trans" / "subvi_analysis"
    assert list(analysis_root.glob("*.json")) == []
    assert client.calls == []


def test_single_vi_failure_does_not_block_others(tmp_path):
    vi_a = _make_vi(tmp_path, "A.vi")
    vi_b = _make_vi(tmp_path, "B.vi")
    client = FakeClient(
        script=[
            RuntimeError("route reset 1"),
            RuntimeError("route reset 2"),
            _grounded("B 把输入写到输出。"),
            _polished("B 把输入写到输出。", "B 输出输入值"),
        ]
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out")
    jobs = [
        SubVIAnalysisJob(vi_path=str(vi_a), pseudo_code="value = 1\n"),
        SubVIAnalysisJob(vi_path=str(vi_b), pseudo_code="value = 2\n"),
    ]

    outcomes = {
        Path(item.job.vi_path).name: item for item in runner.analyze_many(jobs)
    }

    assert outcomes["A.vi"].status == "failed"
    assert "route reset" in outcomes["A.vi"].error
    assert outcomes["B.vi"].status == "succeeded"
    assert outcomes["B.vi"].compact_summary == "B 输出输入值"
    assert outcomes["A.vi"].artifact_path == ""


def test_empty_note_degrades_but_polish_and_coverage_complete(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    pseudo = _paged_pseudo(3)
    client = FakeClient(
        script=[
            {"content": ""},
            {"content": ""},
            {"content": "笔记2 正常"},
            {"content": "笔记3 正常"},
            _grounded("根据现有事实完成映射。"),
            _polished("根据现有事实完成映射。", "完成映射"),
        ]
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out")

    outcome = runner.analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code=pseudo)
    )

    assert outcome.status == "degraded"
    assert outcome.polish_status == "succeeded"
    assert outcome.page_notes == ["", "笔记2 正常", "笔记3 正常"]
    assert outcome.coverage_complete is True
    assert outcome.covered_chars == len(pseudo)
    assert outcome.fact_capture_complete is True
    assert any("无效分段事实笔记" in item for item in outcome.degradation_reasons)


def test_leaf_first_parent_receives_only_two_polished_compacts(tmp_path):
    parent = _make_vi(tmp_path, "Parent.vi")
    child_a = _make_vi(tmp_path, "LeafA.vi")
    child_b = _make_vi(tmp_path, "LeafB.vi")
    client = FakeClient(
        script=[
            _grounded(
                "A 全量事实草稿 SECRET_A。",
                [
                    {
                        "kind": "loop",
                        "statement": "A 循环执行 3 次",
                        "source": "显式 N=3",
                        "effect": "处理索引 0、1、2",
                        "evidence": "dataflow",
                    }
                ],
            ),
            _polished("A 最终正文 FULL_A。", "A 负责初始化"),
            _grounded("B 全量事实草稿 SECRET_B。"),
            _polished("B 最终正文 FULL_B。", "B 负责采集"),
            _grounded("父 VI 组合两个子 VI 的结果。"),
            _polished("父 VI 完成组合。", "父 VI 汇总"),
        ]
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out")
    jobs = [
        SubVIAnalysisJob(
            vi_path=str(parent),
            pseudo_code="parent_raw_pseudo = 1\n",
            depth=1,
            child_paths=[str(child_a), str(child_b)],
        ),
        SubVIAnalysisJob(
            vi_path=str(child_b),
            pseudo_code="child_b_raw_pseudo = 2\n",
            depth=2,
        ),
        SubVIAnalysisJob(
            vi_path=str(child_a),
            pseudo_code="child_a_raw_pseudo = 3\n",
            depth=2,
        ),
    ]

    outcomes = runner.analyze_many(jobs)

    assert [Path(item.job.vi_path).name for item in outcomes] == [
        "LeafA.vi",
        "LeafB.vi",
        "Parent.vi",
    ]
    parent_grounded_text = "".join(
        str(item.get("content")) for item in client.calls[4]["messages"]
    )
    assert "A 负责初始化" in parent_grounded_text
    assert "B 负责采集" in parent_grounded_text
    assert "A 循环执行 3 次" in parent_grounded_text
    assert "来源：显式 N=3" in parent_grounded_text
    assert "FULL_A" not in parent_grounded_text
    assert "FULL_B" not in parent_grounded_text
    assert "SECRET_A" not in parent_grounded_text
    assert "SECRET_B" not in parent_grounded_text
    assert "child_a_raw_pseudo" not in parent_grounded_text
    assert "child_b_raw_pseudo" not in parent_grounded_text


def test_cached_leaf_flows_through_uncached_parent_to_root(tmp_path):
    leaf = _make_vi(tmp_path, "Leaf.vi")
    parent = _make_vi(tmp_path, "Parent.vi")
    root_vi = _make_vi(tmp_path, "Root.vi")
    output_root = tmp_path / "out"
    leaf_job = SubVIAnalysisJob(
        vi_path=str(leaf),
        pseudo_code="leaf = 1\n",
        depth=2,
    )
    SubVIAnalysisRunner(
        FakeClient(
            script=[
                _grounded("叶子事实。"),
                _polished("叶子逻辑。", "缓存叶子逻辑"),
            ]
        ),
        output_root,
    ).analyze_one(leaf_job)

    client = FakeClient(
        script=[
            _grounded("父节点使用缓存叶子。"),
            _polished("父节点逻辑。", "父节点紧凑逻辑"),
            _grounded("根节点使用父节点。"),
            _polished("根节点逻辑。", "根节点紧凑逻辑"),
        ]
    )
    jobs = [
        SubVIAnalysisJob(
            vi_path=str(root_vi),
            pseudo_code="root = 1\n",
            depth=0,
            child_paths=[str(parent)],
        ),
        SubVIAnalysisJob(
            vi_path=str(parent),
            pseudo_code="parent = 1\n",
            depth=1,
            child_paths=[str(leaf)],
        ),
        leaf_job,
    ]

    outcomes = SubVIAnalysisRunner(client, output_root).analyze_many(jobs)

    assert outcomes[0].cached is True
    parent_text = "".join(
        str(item.get("content")) for item in client.calls[0]["messages"]
    )
    root_text = "".join(
        str(item.get("content")) for item in client.calls[2]["messages"]
    )
    assert "缓存叶子逻辑" in parent_text
    assert "父节点紧凑逻辑" in root_text


def test_max_vis_reserves_one_uncached_slot_for_root(tmp_path):
    root_vi = _make_vi(tmp_path, "Root.vi")
    leaves = [_make_vi(tmp_path, "V{}.vi".format(index)) for index in range(3)]
    client = FakeClient(
        script=[
            _grounded("叶子事实"),
            _polished("叶子正文", "叶子摘要"),
            _grounded("根事实"),
            _polished("根正文", "根摘要"),
        ]
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out", max_vis=2)
    jobs = [
        SubVIAnalysisJob(
            vi_path=str(root_vi),
            pseudo_code="root = 1\n",
            depth=0,
            child_paths=[str(path) for path in leaves],
        ),
        *[
            SubVIAnalysisJob(
                vi_path=str(path),
                pseudo_code="v = {}\n".format(index),
                depth=1,
            )
            for index, path in enumerate(leaves)
        ],
    ]

    outcomes = runner.analyze_many(jobs)

    root_outcome = next(item for item in outcomes if item.job.depth == 0)
    leaf_outcomes = [item for item in outcomes if item.job.depth == 1]
    assert root_outcome.status == "succeeded"
    assert sum(item.status == "succeeded" for item in leaf_outcomes) == 1
    assert sum(item.status == "skipped" for item in leaf_outcomes) == 2


def test_max_vis_cap_without_root_skips_beyond_limit(tmp_path):
    vis = [_make_vi(tmp_path, "V{}.vi".format(index)) for index in range(3)]
    client = FakeClient(
        script=[
            _grounded("事实"),
            _polished("正文", "摘要"),
        ]
        * 3
    )
    runner = SubVIAnalysisRunner(client, tmp_path / "out", max_vis=2)
    jobs = [
        SubVIAnalysisJob(
            vi_path=str(path),
            pseudo_code="v = {}\n".format(index),
        )
        for index, path in enumerate(vis)
    ]

    outcomes = runner.analyze_many(jobs)

    statuses = [item.status for item in outcomes]
    assert statuses.count("succeeded") == 2
    assert statuses.count("skipped") == 1
    assert "上限" in outcomes[-1].error


def test_dependency_scheduler_isolates_parallel_clients_and_failures(tmp_path, monkeypatch):
    import threading
    from lv_trans.desktop_subvi_analysis import SubVIAnalysisOutcome

    left = _make_vi(tmp_path, "Left.vi")
    right = _make_vi(tmp_path, "Right.vi")
    root = _make_vi(tmp_path, "Root.vi")
    barrier = threading.Barrier(2)
    clients = []
    seen = {}

    class Client:
        def cancel(self):
            pass

    def factory():
        client = Client()
        clients.append(client)
        return client

    runner = SubVIAnalysisRunner(None, tmp_path / "out", client_factory=factory, max_workers=2)

    def analyze(job, **kwargs):
        seen[job.vi_name] = runner._thread_client.value
        if job.depth:
            barrier.wait(timeout=3)
        if job.vi_name == "Left":
            raise RuntimeError("isolated failure")
        if job.depth == 0:
            assert {item.status for item in job.child_summaries} == {"failed", "succeeded"}
        return SubVIAnalysisOutcome(job=job, status="succeeded", compact_summary=job.vi_name)

    monkeypatch.setattr(runner, "analyze_one", analyze)
    outcomes = runner.analyze_many([
        SubVIAnalysisJob(str(root), "root=1", depth=0, child_paths=[str(left), str(right)]),
        SubVIAnalysisJob(str(left), "left=1", depth=1),
        SubVIAnalysisJob(str(right), "right=1", depth=1),
    ])
    assert [item.job.vi_name for item in outcomes][-1] == "Root"
    assert len(clients) == len({id(client) for client in seen.values()}) == 3
    assert sum(item.status == "failed" for item in outcomes) == 1


def test_stop_closes_all_active_subvi_clients(tmp_path, monkeypatch):
    import threading
    from lv_trans.desktop_subvi_analysis import SubVIAnalysisOutcome

    stop = threading.Event()
    barrier = threading.Barrier(2)
    clients = []

    class Client:
        def __init__(self):
            self.closed = threading.Event()

        def cancel(self):
            self.closed.set()

    def factory():
        client = Client()
        clients.append(client)
        return client

    runner = SubVIAnalysisRunner(None, tmp_path / "out", client_factory=factory, max_workers=2)

    def analyze(job, **kwargs):
        client = runner._thread_client.value
        barrier.wait(timeout=3)
        stop.set()
        assert client.closed.wait(timeout=3), "active request was not canceled"
        return SubVIAnalysisOutcome(job=job, status="canceled")

    monkeypatch.setattr(runner, "analyze_one", analyze)
    jobs = [SubVIAnalysisJob(str(_make_vi(tmp_path, "V{}.vi".format(i))), "x=1") for i in range(3)]
    outcomes = runner.analyze_many(jobs, stop_event=stop)
    assert len(clients) == 2
    assert all(client.closed.is_set() for client in clients)
    assert all(item.status == "canceled" for item in outcomes)


def test_analysis_cache_tracks_model_and_source_identity(tmp_path):
    first_dir = tmp_path / "one"
    second_dir = tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    first = _make_vi(first_dir, "Same.vi")
    second = _make_vi(second_dir, "Same.vi")
    client = FakeClient(script=[_grounded("事实"), _polished("正文", "摘要")] * 2)
    runner = SubVIAnalysisRunner(client, tmp_path / "out", provenance={"wire_model": "model-a"})
    job = SubVIAnalysisJob(str(first), "x=1")
    a = runner.analyze_one(job)
    b = runner.analyze_one(SubVIAnalysisJob(str(second), "x=1"))
    assert a.artifact_path != b.artifact_path
    assert runner.load_cached(job) is not None
    other = SubVIAnalysisRunner(client, tmp_path / "out", provenance={"wire_model": "model-b"})
    assert other.load_cached(job) is None


def test_timeout_marks_failed_without_model_calls(tmp_path):
    vi = _make_vi(tmp_path, "Child.vi")
    client = FakeClient()
    runner = SubVIAnalysisRunner(client, tmp_path / "out", timeout_seconds=0)

    outcome = runner.analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code="value = 1\n")
    )

    assert outcome.status == "failed"
    assert "超时" in outcome.error
    assert client.calls == []


def test_critical_fact_ledger_preserves_exact_loop_and_selector_logic(tmp_path):
    vi = _make_vi(tmp_path, "Mapping.vi")
    pseudo = """channel_count = targetInfo.Analog.PWM
for i in range(3):
    selector = vilogic.Select(i == 2, original_selector, -1)
    next_index = current_index + channel_count
"""
    facts = [
        {
            "kind": "channel",
            "statement": "Analog PWM 通道数为 30，并从目标能力簇读取",
            "source": "targetInfo.6020FPGA.Analog.PWM",
            "effect": "决定通道容量和后续编号范围",
            "evidence": "dataflow",
        },
        {
            "kind": "loop",
            "statement": "内循环 N=3，对应索引 0、1、2",
            "source": "For 循环显式 N=3",
            "effect": "每项展开为三个映射位置",
            "evidence": "dataflow",
        },
        {
            "kind": "branch",
            "statement": "i=0、1 时 selector=-1，i=2 时使用原 selector",
            "source": "vilogic.Select(i == 2, original_selector, -1)",
            "effect": "仅最后一次循环保留原选择值",
            "evidence": "dataflow",
        },
        {
            "kind": "state",
            "statement": "计数器使用本次迭代当前值并回写下一值 reg_123",
            "source": "reg_123 初值与本轮 channel_count",
            "effect": "为下一迭代提供起始编号",
            "evidence": "dataflow",
        },
        {
            "kind": "declaration",
            "statement": "PWMTypeForCode 仅在配置中声明",
            "source": "Target_Constants.PWMTypeForCode",
            "effect": "未证明驱动当前转换路径",
            "evidence": "declaration",
        },
    ]
    client = FakeClient(
        script=[
            _grounded("按目标能力和逐迭代选择构造映射。", facts),
            _polished("按目标能力构造三项映射。", "构造三项映射"),
        ]
    )

    outcome = SubVIAnalysisRunner(client, tmp_path / "out").analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code=pseudo)
    )

    assert outcome.status == "succeeded"
    assert outcome.fact_capture_complete is True
    assert [fact["kind"] for fact in outcome.critical_facts[:3]] == [
        "loop",
        "branch",
        "state",
    ]
    assert any("0、1" in fact["statement"] and "i=2" in fact["statement"] for fact in outcome.critical_facts)
    assert all("reg_123" not in json.dumps(fact, ensure_ascii=False) for fact in outcome.critical_facts)
    declaration = next(
        fact for fact in outcome.critical_facts if fact["evidence"] == "declaration"
    )
    assert "未证明驱动" in declaration["effect"]
    artifact = json.loads(Path(outcome.artifact_path).read_text(encoding="utf-8"))
    assert artifact["critical_facts"] == outcome.critical_facts


def test_missing_fact_ledger_is_corrected_once(tmp_path):
    vi = _make_vi(tmp_path, "Corrected.vi")
    fact = {
        "kind": "loop",
        "statement": "循环执行 3 次",
        "source": "显式 N=3",
        "effect": "处理索引 0、1、2",
        "evidence": "dataflow",
    }
    client = FakeClient(
        script=[
            {"content": "初始事实草稿缺少台账。"},
            _grounded("", [fact]),
            _polished("循环执行三次。", "三次循环"),
        ]
    )

    outcome = SubVIAnalysisRunner(client, tmp_path / "out").analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code="for i in range(3): pass\n")
    )

    assert outcome.status == "succeeded"
    assert outcome.grounded_draft == "初始事实草稿缺少台账。"
    assert outcome.critical_facts == [fact]
    assert len(client.calls) == 3
    correction_text = str(client.calls[1]["messages"][-1]["content"])
    assert "只输出 【关键事实台账】" in correction_text


def test_invalid_fact_ledger_degrades_and_is_not_cached(tmp_path):
    vi = _make_vi(tmp_path, "Invalid.vi")
    root = tmp_path / "out"
    client = FakeClient(
        script=[
            {"content": "事实草稿\n【关键事实台账】not-json"},
            {"content": "仍然无效"},
            _polished("事实正文。", "事实摘要"),
        ]
    )

    outcome = SubVIAnalysisRunner(client, root).analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code="value = 1\n")
    )

    assert outcome.status == "degraded"
    assert outcome.fact_capture_complete is False
    assert any("关键事实台账" in item for item in outcome.degradation_reasons)
    assert SubVIAnalysisRunner(FakeClient(), root).load_cached(outcome.job) is None


def test_page_overlap_and_truncated_note_use_raw_fallback(tmp_path):
    vi = _make_vi(tmp_path, "Paged.vi")
    pseudo = _paged_pseudo(3)
    client = FakeClient(
        script=[
            {"content": "第一页笔记"},
            {"content": "被截断", "finish_reason": "length"},
            {"content": "仍被截断", "truncated": True},
            {"content": "第三页笔记"},
            _grounded("根据笔记和回退原文综合。"),
            _polished("完成综合。", "完成综合"),
        ]
    )

    outcome = SubVIAnalysisRunner(client, tmp_path / "out").analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code=pseudo)
    )

    second_page_text = "".join(
        str(item.get("content")) for item in client.calls[1]["messages"]
    )
    assert pseudo[PAGE_CHARS - PAGE_OVERLAP_CHARS:PAGE_CHARS] in second_page_text
    synthesis_text = "".join(
        str(item.get("content")) for item in client.calls[4]["messages"]
    )
    assert "【第 2 段回退原文】" in synthesis_text
    assert outcome.fact_capture_complete is True
    assert outcome.status == "degraded"


def test_parent_cache_invalidates_when_child_critical_fact_changes(tmp_path):
    parent = _make_vi(tmp_path, "ParentFacts.vi")
    root = tmp_path / "out"
    first_fact = {
        "kind": "channel",
        "statement": "通道数为 30",
        "source": "targetInfo.Analog.PWM",
        "effect": "决定容量",
        "evidence": "dataflow",
    }
    initial_job = SubVIAnalysisJob(
        vi_path=str(parent),
        pseudo_code="parent = child_result\n",
        child_summaries=[
            {
                "vi_path": str(tmp_path / "Child.vi"),
                "status": "succeeded",
                "compact_summary": "构造映射",
                "critical_facts": [first_fact],
                "fact_capture_complete": True,
            }
        ],
    )
    first = SubVIAnalysisRunner(
        FakeClient(
            script=[
                _grounded("父节点使用子映射。"),
                _polished("父节点使用子映射。", "使用子映射"),
            ]
        ),
        root,
    ).analyze_one(initial_job)
    assert first.artifact_path

    changed_fact = dict(first_fact)
    changed_fact["statement"] = "通道数为 31"
    changed_job = SubVIAnalysisJob(
        vi_path=str(parent),
        pseudo_code="parent = child_result\n",
        child_summaries=[
            {
                "vi_path": str(tmp_path / "Child.vi"),
                "status": "succeeded",
                "compact_summary": "构造映射",
                "critical_facts": [changed_fact],
                "fact_capture_complete": True,
            }
        ],
    )

    assert SubVIAnalysisRunner(FakeClient(), root).load_cached(changed_job) is None


def test_compact_truncation_keeps_critical_facts(tmp_path):
    vi = _make_vi(tmp_path, "LongCompact.vi")
    fact = {
        "kind": "branch",
        "statement": "最后一次迭代使用原 selector",
        "source": "i == 2",
        "effect": "前两次保持 -1 占位",
        "evidence": "dataflow",
    }
    client = FakeClient(
        script=[
            _grounded("事实草稿。", [fact]),
            _polished("最终正文。", "x" * 2200),
        ]
    )

    outcome = SubVIAnalysisRunner(client, tmp_path / "out").analyze_one(
        SubVIAnalysisJob(vi_path=str(vi), pseudo_code="selector = value\n")
    )

    assert outcome.status == "degraded"
    assert len(outcome.compact_summary) == 2000
    assert outcome.critical_facts == [fact]
    assert outcome.fact_capture_complete is True
    assert any("精简摘要超过" in item for item in outcome.degradation_reasons)
def test_host_runner_cancel_does_not_claim_blocked_worker_completion(tmp_path):
    import threading
    from unittest.mock import patch
    from lv_trans.composition.agent_host import LegacyAnalysisRunner
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob, SubVIAnalysisOutcome
    entered = threading.Event()
    release = threading.Event()
    stopped = threading.Event()
    runner = SubVIAnalysisRunner(object(), tmp_path)
    wrapper = LegacyAnalysisRunner(runner)
    job = SubVIAnalysisJob('leaf.vi', 'value = 1')
    def work(current_job, stop_event, cyclic):
        entered.set()
        assert release.wait(3)
        return SubVIAnalysisOutcome(current_job, 'canceled')
    result = []
    thread = threading.Thread(target=lambda: result.extend(wrapper.analyze_many([job], stop_event=stopped)))
    with patch.object(runner, '_run_job', side_effect=work):
        thread.start()
        try:
            assert entered.wait(3)
            stopped.set()
            wrapper.cancel()
            assert not wrapper.completed and thread.is_alive()
        finally:
            release.set()
            thread.join(3)
    assert not thread.is_alive() and wrapper.completed
    assert result[0].status == 'canceled'

def test_shared_plan_reaches_actual_analysis_scheduler_with_failed_sibling(tmp_path, monkeypatch):
    from lv_trans.graph import plan as plan_module

    plans = []
    original = plan_module.plan_and_classify_dependency_graph

    def observe(*args, **kwargs):
        value, groups = original(*args, **kwargs)
        plans.append(value)
        return value, groups

    monkeypatch.setattr(plan_module, 'plan_and_classify_dependency_graph', observe)
    test_dependency_scheduler_isolates_parallel_clients_and_failures(tmp_path, monkeypatch)
    assert len(plans) == 1 and len(plans[0].nodes) == len(plans[0].roots) == 3
    assert [[Path(node.locator).name for node in layer] for layer in plans[0].layers] == [
        ['left.vi', 'right.vi'], ['root.vi']]
    assert not plans[0].callsite_complete
