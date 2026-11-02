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


def test_recursive_plan_reuses_only_unchanged_run_local_graph(tmp_path, monkeypatch):
    from lv_trans.agents import recursive_coordinator as module
    from lv_trans.graph import plan as plan_module

    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    leaf = _make_vi(tmp_path, "Leaf.vi")
    request = _request(tmp_path, main, {main: [child], child: [leaf], leaf: []})
    builds, plans = [], []
    build = module.build_dependency_graph_from_subvi
    factory = plan_module.plan_and_classify_dependency_graph

    def observe_build(*args):
        graph = build(*args)
        builds.append(tuple((key, tuple(value)) for key, value in graph.edges.items()))
        return graph

    def observe_plan(*args, **kwargs):
        plan, groups = factory(*args, **kwargs)
        plans.append(plan)
        return plan, groups

    monkeypatch.setattr(module, "build_dependency_graph_from_subvi", observe_build)
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", observe_plan)
    coordinator = RecursiveParseCoordinator(tmp_path / "out")
    for _ in range(2):
        tree = coordinator.parse_recursively(request)
        assert tree.total == tree.succeeded == 3
        assert all(node.parse_status == node.status for node in tree.nodes_by_path.values())
    # Three breadth graphs are still resolved per call; one frontier and one exact tree plan.
    assert len(builds) == 6 and len(plans) == 4
    assert builds[0] == builds[1] == builds[2] == builds[3]
    assert plans[0] is not plans[2] and plans[1] is not plans[3]
    assert all(len(plan.nodes) == len(plan.roots) == 3 for plan in plans)
    assert all(not plan.callsite_complete for plan in plans)


def test_recursive_plan_fresh_text_changes_only_next_frontier(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans.graph import plan as plan_module

    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    leaf = _make_vi(tmp_path, "Leaf.vi")
    request = _request(tmp_path, main, {main: [child]})
    extracted, snapshots = [], []
    factory = plan_module.plan_and_classify_dependency_graph

    def extract(path):
        extracted.append(path.name)
        return SimpleNamespace(ok=True, pseudo_code=PSEUDO,
            subvi_info=_subvi_info(leaf) if path == child else "")

    def observe(*args, **kwargs):
        snapshots.append(dict(kwargs["pseudo_by_path"]))
        return factory(*args, **kwargs)

    request.extract_fn = extract
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", observe)
    tree = RecursiveParseCoordinator(tmp_path / "out").parse_recursively(request)
    key = lambda path: str(path).lower()
    assert tree.total == tree.succeeded == 3 and extracted == ["Child.vi", "Leaf.vi"]
    assert len(snapshots) == 3
    assert set(snapshots[0]) == {key(main)}
    assert set(snapshots[1]) == {key(main), key(child)}
    assert set(snapshots[2]) == {key(main), key(child), key(leaf)}


def test_recursive_plan_rechecks_resolved_edges_even_with_unchanged_text(tmp_path, monkeypatch):
    from lv_trans.agents import recursive_coordinator as module
    from lv_trans.graph import plan as plan_module

    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    request = _request(tmp_path, main, {main: [child], child: []})
    build = module.build_dependency_graph_from_subvi
    factory = plan_module.plan_and_classify_dependency_graph
    snapshots, builds = [], []

    def observe_build(index, texts):
        graph = build(index, texts)
        builds.append(tuple(texts.items()))
        if len(builds) == 2:
            # Resolution can change with name-index/file state while all source maps stay equal.
            graph.edges[str(child).lower()] = [str(main).lower()]
        return graph

    def observe(*args, **kwargs):
        plan, groups = factory(*args, **kwargs)
        snapshots.append((plan, [group.strategy.value for group in groups]))
        return plan, groups

    monkeypatch.setattr(module, "build_dependency_graph_from_subvi", observe_build)
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", observe)
    tree = RecursiveParseCoordinator(tmp_path / "out").parse_recursively(request)
    assert builds[0] == builds[1] and len(snapshots) == 3
    assert snapshots[0][1] == ["none", "none"]
    assert snapshots[1][1] == ["forward_decl"]
    # Final exact traversal tree is independent of the temporary frontier edge.
    assert tree.total == tree.succeeded == 2
    assert all(node.scc_strategy == "none" for node in tree.nodes_by_path.values())


def test_recursive_plan_path_text_case_change_invalidates_snapshot(tmp_path, monkeypatch):
    from lv_trans.agents import recursive_coordinator as module
    from lv_trans.graph import plan as plan_module

    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    request = _request(tmp_path, main, {main: [child], child: []})
    build = module.build_dependency_graph_from_subvi
    factory = plan_module.plan_and_classify_dependency_graph
    snapshots, builds = [], []

    def observe_build(index, texts):
        graph = build(index, texts)
        builds.append(1)
        if len(builds) == 2:
            index.by_path = {key: Path(str(path).swapcase())
                             for key, path in index.by_path.items()}
        return graph

    def observe(*args, **kwargs):
        value = factory(*args, **kwargs)
        snapshots.append(tuple(str(path) for path in args[1].by_path.values()))
        return value

    monkeypatch.setattr(module, "build_dependency_graph_from_subvi", observe_build)
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", observe)
    tree = RecursiveParseCoordinator(tmp_path / "out").parse_recursively(request)
    assert tree.total == tree.succeeded == 2 and len(snapshots) == 3
    assert snapshots[0] != snapshots[1]
    assert set(snapshots[2]) == set(snapshots[0])
    assert snapshots[2] == (str(main), str(child))


def test_recursive_plan_pseudo_insertion_order_invalidates_snapshot(tmp_path, monkeypatch):
    from lv_trans.agents import recursive_coordinator as module
    from lv_trans.graph import plan as plan_module

    main = _make_vi(tmp_path, "Main.vi")
    child = _make_vi(tmp_path, "Child.vi")
    request = _request(tmp_path, main, {main: [child], child: []})
    build = module.build_dependency_graph_from_subvi
    factory = plan_module.plan_and_classify_dependency_graph
    plans, builds, caches = [], [], []

    def observe_build(index, texts):
        graph = build(index, texts)
        builds.append(1)
        if len(builds) == 2:
            pseudo = caches[0]
            key = next(iter(pseudo))
            value = pseudo.pop(key)
            pseudo[key] = value
        return graph

    def observe(*args, **kwargs):
        caches.append(kwargs["pseudo_by_path"])
        plans.append(tuple(kwargs["pseudo_by_path"].items()))
        return factory(*args, **kwargs)

    monkeypatch.setattr(module, "build_dependency_graph_from_subvi", observe_build)
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", observe)
    tree = RecursiveParseCoordinator(tmp_path / "out").parse_recursively(request)
    assert tree.total == tree.succeeded == 2 and len(plans) == 3
    assert dict(plans[0]) == dict(plans[1]) and plans[0] != plans[1]


def test_recursive_plan_preserves_same_stem_classification_and_legacy_domain(monkeypatch):
    from lv_trans.graph.dependency import DependencyGraph, find_scc_groups
    from lv_trans.graph.discovery import ViIndex

    left, right = Path("left/Twin.vi"), Path("right/Twin.vi")
    keys = [str(path).lower() for path in (left, right)]
    index = ViIndex(Path("."), by_path=dict(zip(keys, (left, right))))
    graph = DependencyGraph({keys[0]: [keys[1]], keys[1]: [keys[0]]})
    for pseudo, expected in [
        ({keys[0]: "action", keys[1]: "left=1"}, "forward_decl"),
        ({keys[1]: "left=1", keys[0]: "action"}, "action_engine"),
    ]:
        plan, groups = RecursiveParseCoordinator._plan_scc_groups(graph, index, pseudo)
        assert plan is not None and len(plan.components) == 1
        assert groups == find_scc_groups(graph, index, pseudo)
        assert groups[0].strategy.value == expected

    from lv_trans.graph import plan as plan_module
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("legacy domain")))
    for key, path in [("UPPER", Path("Upper.vi")), ("bad\ud800.vi", Path("bad\ud800.vi"))]:
        legacy_index = ViIndex(Path("."), by_path={key: path})
        legacy_graph = DependencyGraph({key: []})
        plan, groups = RecursiveParseCoordinator._plan_scc_groups(legacy_graph, legacy_index, {})
        assert plan is None and groups == find_scc_groups(legacy_graph, legacy_index, {})


def test_recursive_plan_factory_failure_is_not_silently_retried(monkeypatch):
    import pytest
    from lv_trans.graph import plan as plan_module
    from lv_trans.graph.dependency import DependencyGraph
    from lv_trans.graph.discovery import ViIndex

    path = Path("main.vi")
    key = str(path).lower()
    failure = plan_module.PlanInputError("full_roots_required")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", fail)
    with pytest.raises(plan_module.PlanInputError) as captured:
        RecursiveParseCoordinator._plan_scc_groups(
            DependencyGraph({key: []}), ViIndex(Path("."), by_path={key: path}), {})
    assert captured.value is failure


def test_recursive_plan_registers_external_nodes_before_next_snapshot(tmp_path, monkeypatch):
    from lv_trans.graph import plan as plan_module

    plans = []
    factory = plan_module.plan_and_classify_dependency_graph

    def observe(*args, **kwargs):
        value, groups = factory(*args, **kwargs)
        plans.append(value)
        return value, groups

    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph", observe)
    test_recursive_parse_resolves_children_outside_project_root(tmp_path)
    assert [len(plan.nodes) for plan in plans] == [1, 2, 2]
    assert [len(plan.roots) for plan in plans] == [1, 2, 2]
    assert all(not plan.callsite_complete for plan in plans)


def test_recursive_plan_custom_materials_keep_legacy_lookup(monkeypatch):
    from lv_trans.graph import plan as plan_module
    from lv_trans.graph.dependency import DependencyGraph, find_scc_groups
    from lv_trans.graph.discovery import ViIndex

    class CustomDict(dict):
        pass

    class CustomIndex(ViIndex):
        pass

    class CustomPath(type(Path())):
        pass

    class CustomText(str):
        pass

    path = Path("main.vi")
    key = str(path).lower()
    ordinary = lambda: ViIndex(Path("."), by_path={key: path})
    index = ordinary()
    index.by_path = CustomDict(index.by_path)
    custom_path_index = ViIndex(Path("."), by_path={key: CustomPath(path)})
    cases = [
        (DependencyGraph({key: []}), index, {}),
        (DependencyGraph({key: []}), CustomIndex(Path("."), by_path={key: path}), {}),
        (DependencyGraph({key: []}), custom_path_index, {}),
        (DependencyGraph(CustomDict({key: []})), ordinary(), {}),
        (DependencyGraph({key: []}), ordinary(), {key: CustomText("left=1")}),
    ]
    monkeypatch.setattr(plan_module, "plan_and_classify_dependency_graph",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("custom domain")))
    for graph, index, pseudo in cases:
        assert RecursiveParseCoordinator._scc_snapshot(graph, index, pseudo) is None
        plan, groups = RecursiveParseCoordinator._plan_scc_groups(graph, index, pseudo)
        assert plan is None and groups == find_scc_groups(graph, index, pseudo)
