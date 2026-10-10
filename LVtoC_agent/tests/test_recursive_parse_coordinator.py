from __future__ import annotations

from pathlib import Path

from lv_trans.agents import RecursiveParseCoordinator, RecursiveParseRequest
from lv_trans.agents.contracts import AgentStatus


PSEUDO = "left=1\nright=2\nresult=left+right\n"


def _make_vi(root: Path, name: str) -> Path:
    path = root / name
    path.write_bytes(b"")
    return path.resolve()


def _subvi_info(*callees: Path) -> str:
    return "\n".join('SubVI: "{}"'.format(path) for path in callees)


def _request(root: Path, main: Path, links: dict[Path, list[Path]], *, cap: int = 32):
    return RecursiveParseRequest(
        main_vi_path=str(main),
        project_root=root,
        run_id="recursive-test",
        pseudo_by_path={str(path): PSEUDO for path in links},
        subvi_by_path={
            str(path): _subvi_info(*callees)
            for path, callees in links.items()
        },
        total_vi_cap=cap,
    )


def test_recursive_parse_visits_all_reachable_subvis(tmp_path: Path):
    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    grandchild = _make_vi(tmp_path, "Grandchild.vi")
    request = _request(
        tmp_path,
        main,
        {main: [child], child: [grandchild], grandchild: []},
    )

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert set(nodes) == {"Main.vi", "Child.vi", "Grandchild.vi"}
    assert nodes["Main.vi"].depth == 0
    assert nodes["Child.vi"].depth == 1
    assert nodes["Grandchild.vi"].depth == 2
    assert nodes["Child.vi"].parent_task_id == nodes["Main.vi"].task_id
    assert nodes["Grandchild.vi"].parent_task_id == nodes["Child.vi"].task_id
    assert all(node.status == AgentStatus.SUCCEEDED.value for node in nodes.values())


def test_recursive_parse_deduplicates_diamond_dependency(tmp_path: Path):
    main = _make_vi(tmp_path, "Main.vi")
    left = _make_vi(tmp_path, "Left.vi")
    right = _make_vi(tmp_path, "Right.vi")
    shared = _make_vi(tmp_path, "Shared.vi")
    request = _request(
        tmp_path,
        main,
        {main: [left, right], left: [shared], right: [shared], shared: []},
    )

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert set(nodes) == {"Main.vi", "Left.vi", "Right.vi", "Shared.vi"}
    assert nodes["Shared.vi"].cycle_truncated
    assert str(shared) in nodes["Left.vi"].resolved_children
    assert str(shared) in nodes["Right.vi"].resolved_children


def test_recursive_parse_truncates_cycle_without_reparsing(tmp_path: Path):
    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    request = _request(tmp_path, main, {main: [child], child: [main]})

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert set(nodes) == {"Main.vi", "Child.vi"}
    assert nodes["Main.vi"].cycle_truncated
    assert tree.max_depth_reached == 1


def test_recursive_parse_enforces_total_vi_cap_and_persists_compact_artifact(tmp_path: Path):
    main = _make_vi(tmp_path, "Main.vi")
    first = _make_vi(tmp_path, "First.vi")
    second = _make_vi(tmp_path, "Second.vi")
    request = _request(tmp_path, main, {main: [first], first: [second], second: []}, cap=2)

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert nodes["Second.vi"].status == AgentStatus.SKIPPED.value
    assert nodes["Second.vi"].skipped_reason == "total_vi_cap_reached"
    assert tree.truncated_reason == "total_vi_cap"
    assert Path(tree.artifact_path).is_file()
    assert "left=1" not in tree.compact_text()


def test_recursive_parse_skips_missing_extraction_and_continues_siblings(tmp_path: Path):
    main = _make_vi(tmp_path, "Main.vi")
    left = _make_vi(tmp_path, "Left.vi")
    right = _make_vi(tmp_path, "Right.vi")
    request = RecursiveParseRequest(
        main_vi_path=str(main),
        project_root=tmp_path,
        run_id="recursive-test",
        pseudo_by_path={str(main): PSEUDO, str(right): PSEUDO},
        subvi_by_path={str(main): _subvi_info(left, right), str(right): ""},
    )

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert nodes["Left.vi"].status == AgentStatus.SKIPPED.value
    assert nodes["Left.vi"].skipped_reason == "missing_extraction"
    assert nodes["Right.vi"].status == AgentStatus.SUCCEEDED.value


def test_resolve_callees_merges_parse_dependencies_with_spaces(tmp_path: Path):
    """回归：subvi_info 解析不出时，AST 依赖必须兜底进子节点遍历。

    2026-09-02 Mapping_Trans 案例：根 VI 解析结果的 dependencies 里有
    4 个带空格的完整路径，但 _resolve_callees 只信 subvi_info 正则，
    树只长出根节点（total=1, resolved_children=[]）。
    """

    project = tmp_path / "Download model"
    project.mkdir()
    main = _make_vi(project, "Main.vi")
    child = _make_vi(project, "Child Sub.vi")
    main_pseudo = 'result = vibridge.subvi(r"{}", left, right)\n'.format(child)
    request = RecursiveParseRequest(
        main_vi_path=str(main),
        project_root=project,
        run_id="recursive-test",
        pseudo_by_path={str(main): main_pseudo, str(child): PSEUDO},
        # subvi_info 完全不含路径：子节点只能来自 AST dependencies。
        subvi_by_path={str(main): "无引用文本", str(child): ""},
    )

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert set(nodes) == {"Main.vi", "Child Sub.vi"}
    assert nodes["Child Sub.vi"].depth == 1
    assert str(child) in nodes["Main.vi"].resolved_children
    assert nodes["Child Sub.vi"].status == AgentStatus.SUCCEEDED.value


def test_recursive_parse_resolves_children_outside_project_root(tmp_path: Path):
    """跨目录子 VI 不在 project_root 索引内，只能靠依赖直连解析。"""

    project = tmp_path / "proj"
    project.mkdir()
    external = tmp_path / "StarSim FPGA"
    external.mkdir()
    main = _make_vi(project, "Main.vi")
    child = _make_vi(external, "External Child.vi")
    main_pseudo = 'result = vibridge.subvi(r"{}", left, right)\n'.format(child)
    request = RecursiveParseRequest(
        main_vi_path=str(main),
        project_root=project,
        run_id="recursive-test",
        pseudo_by_path={str(main): main_pseudo, str(child): PSEUDO},
        subvi_by_path={str(main): "", str(child): ""},
    )

    tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)

    nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
    assert set(nodes) == {"Main.vi", "External Child.vi"}
    assert nodes["External Child.vi"].depth == 1
    assert nodes["External Child.vi"].status == AgentStatus.SUCCEEDED.value


def test_empty_cached_extraction_fails_without_retry_and_sibling_continues(tmp_path):
    main = _make_vi(tmp_path, "Main.vi")
    empty = _make_vi(tmp_path, "Empty.vi")
    sibling = _make_vi(tmp_path, "Sibling.vi")

    def forbidden_extract(path):
        raise AssertionError("explicit cached extraction must not retry COM")

    for pseudo in ("", " \r\n\t "):
        request = RecursiveParseRequest(
            main_vi_path=str(main), project_root=tmp_path, run_id="empty-cache",
            pseudo_by_path={str(main): PSEUDO, str(empty): pseudo, str(sibling): PSEUDO},
            subvi_by_path={str(main): _subvi_info(empty, sibling), str(empty): "", str(sibling): ""},
            extract_fn=forbidden_extract,
        )
        tree = RecursiveParseCoordinator(tmp_path / "agent-output").parse_recursively(request)
        nodes = {Path(node.vi_path).name: node for node in tree.nodes_by_path.values()}
        assert nodes["Empty.vi"].extraction_status == "failed"
        assert nodes["Empty.vi"].parse_status != "succeeded"
        assert nodes["Empty.vi"].skipped_reason == "missing_extraction"
        assert any("no pseudo code" in item for item in nodes["Empty.vi"].diagnostics)
        assert nodes["Sibling.vi"].status == AgentStatus.SUCCEEDED.value


def test_whitespace_fresh_extraction_is_not_cached(tmp_path):
    from types import SimpleNamespace

    main = _make_vi(tmp_path, "Main.vi")
    pseudo_cache, info_cache = {}, {}
    pseudo, info, error = RecursiveParseCoordinator._resolve_extraction(
        main, pseudo_cache, info_cache,
        lambda path: SimpleNamespace(ok=True, pseudo_code=" \n\t", subvi_info=""),
    )
    assert error and "no pseudo code" in error
    assert not pseudo and not info
    assert pseudo_cache == {} and info_cache == {}
