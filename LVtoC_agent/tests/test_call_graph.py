"""call_graph 路径抽取的回归测试（带空格路径，2026-09-02 案例）。"""

from lv_trans.graph.call_graph import parse_call_graph

import pytest


def test_extract_vi_paths_tolerates_unquoted_paths_with_spaces():
    """带空格的无引号绝对路径必须完整抠出（Download model\\Mapping Trans\\…）。"""

    text = (
        r"主 VI 调用 C:\Users\hao.lei\Desktop\HIL_Next_HIL_Next_Dll\Subvi\TA\Download model\Mapping Trans\Mapping_Trans_PWM_Ref_Trans.vi 完成映射"
    )
    graph = parse_call_graph(text)
    assert graph.callee_paths == [
        "C:/Users/hao.lei/Desktop/HIL_Next_HIL_Next_Dll/Subvi/TA/Download model/"
        "Mapping Trans/Mapping_Trans_PWM_Ref_Trans.vi"
    ]


def test_extract_vi_paths_after_prefix_label_with_spaces():
    text = r"SubVI: C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_init_head.vi"
    graph = parse_call_graph(text)
    assert graph.callee_paths == [
        "C:/StarSim FPGA/Source/6020Trans/subVIs/ZynqIP_init_head.vi"
    ]


def test_extract_vi_paths_keeps_adjacent_paths_separate():
    """相邻两个带空格路径不得被贪婪合并成一个。"""

    text = r"C:\a b.vi 和 C:\c d.vi"
    graph = parse_call_graph(text)
    assert graph.callee_paths == ["C:/a b.vi", "C:/c d.vi"]


def test_extract_vi_paths_keeps_bare_names_after_prefix():
    """同目录裸名（无路径）依旧由前缀模式命中，供索引按名解析。

    带空格的裸名（SubVI: Child B.vi）刻意不放宽：无锚点的多词捕获会
    跨填充文本误吞远处的 .vi；这类引用由递归协调器的 AST dependencies
    合并兜底（见 test_resolve_callees_merges_parse_dependencies_with_spaces）。
    """

    graph = parse_call_graph("SubVI: ChildA.vi\n调用: Child B.vi")
    assert graph.callee_paths == ["ChildA.vi"]


def test_extract_vi_paths_rejects_vi_like_suffixes():
    """.vix / .vixx 不是 .vi 文件，右边界断言必须拦截。"""

    graph = parse_call_graph(r"日志 C:\logs\run.vix 与 C:\data\keep.vi2 备份")
    assert graph.callee_paths == []


def test_extract_vi_paths_quoted_paths_still_win():
    text = "'C:\\My Project\\Lib Tool.vi'"
    graph = parse_call_graph(text)
    assert graph.callee_paths == ["C:/My Project/Lib Tool.vi"]


def test_absolute_index_paths_never_match_another_drive_or_same_name():
    from pathlib import Path
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.call_graph import CallGraph, resolve_callees
    from lv_trans.graph.deps_first import CalleeRank, resolve_callee_paths

    first, second = Path("C:/copies/Main.vi"), Path("D:/source/Main.vi")
    index = ViIndex(Path("."), by_path={str(p).lower(): p for p in (first, second)})
    assert index.resolve_path_string(r'D:\source\Main.vi') == second
    assert index.resolve_path_string("E:/missing/Main.vi") is None
    assert index.resolve_path_string("Main.vi") is None
    assert index.resolve_by_name("Main") is None
    assert resolve_callees(CallGraph(["E:/missing/Main.vi"]), index) == []
    ranks = resolve_callee_paths([CalleeRank("E:/missing/Main.vi", 1, "Main")], index)
    assert ranks[0].resolved_path is None


def test_relative_index_path_requires_unique_match(tmp_path):
    from lv_trans.graph.discovery import discover_vis
    for folder in ("one", "two"):
        path = tmp_path / folder / "Child.vi"
        path.parent.mkdir()
        path.write_bytes(b"RSRC")
    index = discover_vis(tmp_path)
    assert index.resolve_path_string("one/Child.vi") == (tmp_path / "one/Child.vi").resolve()
    assert index.resolve_path_string("Child.vi") is None
    assert index.resolve_by_name("Child") is None


@pytest.mark.parametrize("count, extra_edges", [(1200, False), (10000, True)])
def test_dependency_graph_deep_chain_without_recursion_overflow(count, extra_edges):
    """A05: deep chains/DAGs retain every node and leaf-first order."""
    import sys
    from pathlib import Path
    from lv_trans.graph.dependency import DependencyGraph, find_scc_groups, topological_layers
    from lv_trans.graph.discovery import ViIndex

    recursion_limit = sys.getrecursionlimit()
    keys = ["n{:05d}.vi".format(i) for i in range(count)]
    index = ViIndex(Path("benchmark"), by_path={key: Path(key) for key in keys})
    graph = DependencyGraph({key: [keys[i + 1]] if i + 1 < count else [] for i, key in enumerate(keys)})
    if extra_edges:
        for i in range(count - 7):
            graph.edges[keys[i]].append(keys[i + 7])
    groups = find_scc_groups(graph, index)
    assert len(groups) == count
    assert [group.vi_paths for group in groups] == [[Path(key)] for key in reversed(keys)]
    assert topological_layers(graph, index, groups) == [[Path(key)] for key in reversed(keys)]
    assert sys.getrecursionlimit() == recursion_limit


def test_dependency_graph_deep_cycle_is_one_component():
    from pathlib import Path
    from lv_trans.graph.dependency import DependencyGraph, find_scc_groups, topological_layers
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.scc_strategy import SccStrategy

    keys = ["n{:05d}.vi".format(i) for i in range(1200)]
    index = ViIndex(Path("benchmark"), by_path={key: Path(key) for key in keys})
    graph = DependencyGraph({key: [keys[(i + 1) % len(keys)]] for i, key in enumerate(keys)})
    groups = find_scc_groups(graph, index)
    assert len(groups) == 1
    assert groups[0].group_id == "scc_0_n01199"
    assert groups[0].strategy is SccStrategy.CLASS
    assert groups[0].vi_paths == [Path(key) for key in keys]
    assert topological_layers(graph, index, groups) == [[Path(key) for key in keys]]


@pytest.mark.parametrize("pseudo", [None, {"a.vi": "init run"}])
def test_dependency_graph_preserves_component_ids_strategy_and_layers(pseudo):
    from pathlib import Path
    from lv_trans.graph.dependency import DependencyGraph, dependency_layers, find_scc_groups, topological_layers
    from lv_trans.graph.discovery import ViIndex
    from lv_trans.graph.scc_strategy import SccStrategy

    edges = {
        "root.vi": ["b.vi", "shared.vi"],
        "shared.vi": [],
        "loop.vi": ["loop.vi"],
        "isolated.vi": [],
        "b.vi": ["a.vi"],
        "a.vi": ["shared.vi", "b.vi", "missing.vi", "shared.vi"],
    }
    original = {key: list(children) for key, children in edges.items()}
    index = ViIndex(Path("benchmark"), by_path={key: Path(key) for key in edges})
    graph = DependencyGraph(edges)
    groups = find_scc_groups(graph, index, pseudo)
    assert [group.group_id for group in groups] == [
        "scc_0_shared", "scc_1_b", "scc_2_isolated", "scc_3_loop", "scc_4_root",
    ]
    expected_strategy = SccStrategy.STATE_MACHINE if pseudo else SccStrategy.FORWARD_DECL
    assert groups[1].strategy is expected_strategy
    assert groups[1].vi_paths == [Path("a.vi"), Path("b.vi")]
    assert all(group.strategy is SccStrategy.NONE for i, group in enumerate(groups) if i != 1)
    expected_layers = [
        [Path("shared.vi"), Path("isolated.vi"), Path("loop.vi")],
        [Path("a.vi"), Path("b.vi")],
        [Path("root.vi")],
    ]
    assert topological_layers(graph, index, groups) == expected_layers
    assert dependency_layers(list(index.by_path.values()), edges) == expected_layers
    assert edges == original
    assert list(index.by_path) == list(original)


def test_dependency_graph_components_match_mutual_reachability():
    """Exhaust all directed three-node graphs using a non-Tarjan oracle."""
    from pathlib import Path
    from lv_trans.graph.dependency import DependencyGraph, find_scc_groups, topological_layers
    from lv_trans.graph.discovery import ViIndex

    keys = ["a.vi", "b.vi", "c.vi"]
    index = ViIndex(Path("benchmark"), by_path={key: Path(key) for key in keys})
    for mask in range(1 << 9):
        edges = {key: [child for j, child in enumerate(keys) if mask & (1 << (i * 3 + j))]
                 for i, key in enumerate(keys)}
        reachable = {}
        for key in keys:
            seen, pending = {key}, [key]
            while pending:
                for child in edges[pending.pop()]:
                    if child not in seen:
                        seen.add(child)
                        pending.append(child)
            reachable[key] = seen
        expected = {frozenset(child for child in keys if child in reachable[key] and key in reachable[child])
                    for key in keys}
        graph = DependencyGraph(edges)
        groups = find_scc_groups(graph, index)
        actual = {frozenset(str(path) for path in group.vi_paths) for group in groups}
        assert actual == expected, mask
        assert sum(len(group.vi_paths) for group in groups) == len(keys), mask
        layers = topological_layers(graph, index, groups)
        positions = {str(path): i for i, layer in enumerate(layers) for path in layer}
        membership = {str(path): group.group_id for group in groups for path in group.vi_paths}
        for parent, children in edges.items():
            for child in children:
                if membership[parent] != membership[child]:
                    assert positions[child] < positions[parent], mask


def test_dependency_graph_two_cycles_keep_completed_component_separate():
    from pathlib import Path
    from lv_trans.graph.dependency import DependencyGraph, find_scc_groups, topological_layers
    from lv_trans.graph.discovery import ViIndex

    edges = {"a.vi": ["b.vi"], "b.vi": ["a.vi", "c.vi"],
             "c.vi": ["d.vi"], "d.vi": ["c.vi"]}
    index = ViIndex(Path("benchmark"), by_path={key: Path(key) for key in edges})
    graph = DependencyGraph(edges)
    groups = find_scc_groups(graph, index)
    assert [group.group_id for group in groups] == ["scc_0_d", "scc_1_b"]
    expected = [[Path("c.vi"), Path("d.vi")], [Path("a.vi"), Path("b.vi")]]
    assert [group.vi_paths for group in groups] == expected
    assert topological_layers(graph, index, groups) == expected


def test_raw_scc_partition_keeps_pop_order_and_legacy_group_ids():
    from pathlib import Path
    from lv_trans.graph.dependency import (
        DependencyGraph, classify_scc_partition, find_scc_groups, find_scc_partition,
    )
    from lv_trans.graph.discovery import ViIndex

    edges = {'a.vi': ['b.vi'], 'b.vi': ['a.vi', 'c.vi'],
             'c.vi': ['d.vi'], 'd.vi': ['c.vi']}
    index = ViIndex(Path('.'), by_path={key: Path(key) for key in edges})
    graph = DependencyGraph(edges)
    partition = find_scc_partition(graph, index)
    assert partition == (('d.vi', 'c.vi'), ('b.vi', 'a.vi'))
    classified = classify_scc_partition(partition, index)
    assert classified == find_scc_groups(graph, index)
    assert [group.group_id for group in classified] == ['scc_0_d', 'scc_1_b']
    assert [group.vi_paths for group in classified] == [
        [Path('c.vi'), Path('d.vi')], [Path('a.vi'), Path('b.vi')]]
    graph.edges['a.vi'].clear()
    assert partition == (('d.vi', 'c.vi'), ('b.vi', 'a.vi'))
    with pytest.raises(TypeError):
        partition[0][0] = 'changed'


@pytest.mark.parametrize('last_text,expected', [
    ('init run', 'state_machine'), ('ordinary', 'forward_decl'),
])
def test_raw_scc_classification_keeps_same_name_ties_and_pseudo_overwrite(last_text, expected):
    from pathlib import Path
    from lv_trans.graph.dependency import (
        DependencyGraph, classify_scc_partition, find_scc_groups, find_scc_partition,
    )
    from lv_trans.graph.discovery import ViIndex

    left, right = Path('left/Same.vi'), Path('right/Same.vi')
    a, b = str(left).lower(), str(right).lower()
    index = ViIndex(Path('.'), by_path={a: left, b: right})
    graph = DependencyGraph({a: [b], b: [a]})
    pseudo = {a: 'init run' if last_text == 'ordinary' else 'ordinary', b: last_text}
    partition = find_scc_partition(graph, index)
    assert partition == ((b, a),)
    groups = classify_scc_partition(partition, index, pseudo)
    assert groups == find_scc_groups(graph, index, pseudo)
    assert groups[0].group_id == 'scc_0_Same'
    assert groups[0].vi_paths == [right, left]  # Stable p.name tie after gid creation.
    assert groups[0].strategy.value == expected

@pytest.mark.parametrize('case', ['diamond', 'gid', 'same_name', 'duplicate', 'external', 'empty', 'cycles'])
def test_shared_dependency_layers_consumes_one_plan_and_preserves_legacy_order(monkeypatch, case):
    from pathlib import Path
    from types import SimpleNamespace
    from lv_trans.graph import dependency as module, plan as plan_module

    if case == 'diamond':
        names = ['root', 'shared', 'loop', 'isolated', 'b', 'a']
        paths = [Path(name + '.vi') for name in names]
        edges = {'root.vi': ['b.vi', 'shared.vi'], 'shared.vi': [],
                 'loop.vi': ['loop.vi'], 'isolated.vi': [], 'b.vi': ['a.vi'],
                 'a.vi': ['shared.vi', 'b.vi', 'missing.vi', 'shared.vi']}
        expected = [[Path('shared.vi'), Path('isolated.vi'), Path('loop.vi')],
                    [Path('a.vi'), Path('b.vi')], [Path('root.vi')]]
    elif case == 'gid':
        paths = [Path('n{:02d}.vi'.format(i)) for i in reversed(range(12))]
        edges = {}
        expected = [[Path(name + '.vi') for name in
                     ['n00', 'n10', 'n11', 'n01', 'n02', 'n03', 'n04',
                      'n05', 'n06', 'n07', 'n08', 'n09']]]
    elif case == 'same_name':
        left, right = Path('left/Same.vi'), Path('right/Same.vi')
        paths = [left, right]
        edges = {str(left).lower(): [str(right)], str(right).lower(): [str(left)]}
        expected = [[right, left]]
    elif case == 'duplicate':
        paths = [Path('Demo.vi'), Path('demo.vi')]
        edges = {'demo.vi': ['demo.vi', 'missing.vi']}
        expected = [[paths[-1]]]
    elif case == 'external':
        paths = [Path('Root.vi'), Path('Leaf.vi')]
        edges = {'root.vi': ['elsewhere/Leaf.vi', 'missing.vi']}
        expected = [[paths[1], paths[0]]]
    elif case == 'empty':
        paths, edges, expected = [], {'ghost.vi': ['ghost.vi']}, []
    else:
        paths = [Path(name + '.vi') for name in 'abcd']
        edges = {'a.vi': ['b.vi'], 'b.vi': ['a.vi', 'c.vi'],
                 'c.vi': ['d.vi'], 'd.vi': ['c.vi']}
        expected = [[paths[2], paths[3]], [paths[0], paths[1]]]
    before_paths = list(paths)
    before_edges = {key: list(value) for key, value in edges.items()}
    partitions, plans = [], []
    partition = plan_module.find_scc_partition
    factory = plan_module.plan_and_classify_dependency_graph

    def observed_partition(*args):
        partitions.append(True)
        return partition(*args)

    def layers_only(*args, **kwargs):
        value, groups = factory(*args, **kwargs)
        plans.append(value)
        return SimpleNamespace(layers=value.layers), groups

    def forbidden(*args, **kwargs):
        raise AssertionError('normal shared layers used the legacy layer path')

    monkeypatch.setattr(plan_module, 'find_scc_partition', observed_partition)
    monkeypatch.setattr(plan_module, 'plan_and_classify_dependency_graph', layers_only)
    monkeypatch.setattr(module, 'topological_layers', forbidden)
    actual = module.dependency_layers(paths, edges)
    assert actual == expected
    assert len(partitions) == len(plans) == 1
    assert len(plans[0].nodes) == len({str(path).lower() for path in paths})
    assert plans[0].roots == plans[0].nodes
    assert plans[0].origin == 'legacy_dependency' and not plans[0].callsite_complete
    assert paths == before_paths and edges == before_edges
    if case == 'duplicate':
        assert actual[0][0] is paths[-1]


@pytest.mark.parametrize('count', [40, 1200])
def test_shared_dependency_layers_handles_deep_chain_without_recursion(count):
    import sys
    from pathlib import Path
    from lv_trans.graph.dependency import dependency_layers

    paths = [Path('n{:05d}.vi'.format(i)) for i in range(count)]
    edges = {str(path).lower(): [str(paths[i + 1])] if i + 1 < count else []
             for i, path in enumerate(paths)}
    limit = sys.getrecursionlimit()
    assert dependency_layers(paths, edges) == [[path] for path in reversed(paths)]
    assert sys.getrecursionlimit() == limit


@pytest.mark.parametrize('where', ['locator', 'context'])
def test_shared_dependency_layers_retains_legacy_non_utf8_path_domain(monkeypatch, where):
    from pathlib import Path
    from lv_trans.graph import dependency as module, plan as plan_module

    path = Path('odd\ud800.vi') if where == 'locator' else Path('odd\ud800') / 'leaf.vi'
    calls = []
    partition = module.find_scc_partition

    def observed(*args):
        calls.append(True)
        return partition(*args)

    def forbidden(*args, **kwargs):
        raise AssertionError('non-UTF8 compatibility input reached the plan factory')

    monkeypatch.setattr(module, 'find_scc_partition', observed)
    monkeypatch.setattr(plan_module, 'plan_and_classify_dependency_graph', forbidden)
    assert module.dependency_layers([path], {}) == [[path]]
    assert calls == [True]


def test_shared_dependency_layers_does_not_hide_plan_factory_errors(monkeypatch):
    from pathlib import Path
    from lv_trans.graph import dependency as module, plan as plan_module

    denial = plan_module.PlanInputError('identity_map')

    def fail(*args, **kwargs):
        raise denial

    def forbidden(*args, **kwargs):
        raise AssertionError('a genuine plan error was swallowed by legacy fallback')

    monkeypatch.setattr(plan_module, 'plan_and_classify_dependency_graph', fail)
    monkeypatch.setattr(module, 'topological_layers', forbidden)
    with pytest.raises(plan_module.PlanInputError) as error:
        module.dependency_layers([Path('one.vi')], {})
    assert error.value is denial


def test_shared_dependency_layers_never_discovers_or_resolves_paths(monkeypatch):
    from pathlib import Path
    from lv_trans.graph import dependency as module, discovery

    def forbidden(*args, **kwargs):
        raise AssertionError('shared dependency ordering attempted filesystem discovery')

    monkeypatch.setattr(Path, 'resolve', forbidden)
    monkeypatch.setattr(discovery, 'discover_vis', forbidden)
    leaf, parent = Path('leaf.vi'), Path('parent.vi')
    assert module.dependency_layers([parent, leaf],
        {'parent.vi': ['leaf.vi', 'elsewhere/leaf.vi']}) == [[leaf], [parent]]


@pytest.mark.parametrize('case', ['ready_order', 'ties', 'duplicate', 'same_stem',
                                  'external', 'cycle_blocked', 'self_cycle',
                                  'preexisting', 'empty'])
def test_guide_plan_consumes_layers_and_preserves_legacy_ready_order(monkeypatch, case):
    from types import SimpleNamespace
    from lv_trans.graph import plan as plan_module, project_scanner as module

    if case == 'ready_order':
        names = ['q0', 'q2', 'p0', 'p1', 'x', 'q1', 'a', 'z', 'b']
        edges = {'q0': ['p0', 'p1'], 'q2': ['p0'], 'p0': ['a', 'z'],
                 'p1': ['b'], 'x': ['a'], 'q1': ['x', 'p1']}
        expected = [['a', 'b', 'z'], ['x', 'p1', 'p0'], ['q1', 'q0', 'q2']]
    elif case == 'ties':
        names, edges = ['z_parent', 'a_parent', 'leaf'], {'z_parent': ['leaf'], 'a_parent': ['leaf']}
        expected = [['leaf'], ['z_parent', 'a_parent']]
    elif case == 'duplicate':
        names, edges = ['root', 'leaf'], {'root': ['leaf', 'LEAF', 'leaf']}
        expected = [['leaf'], ['root']]
    elif case == 'same_stem':
        names, edges = ['root', 'folder/Leaf'], {'root': ['elsewhere/Leaf']}
        expected = [['folder/Leaf'], ['root']]
    elif case == 'external':
        names, edges, expected = ['root'], {'root': ['outside/Library']}, [['root']]
    elif case == 'cycle_blocked':
        names = ['c', 'top', 'b', 'free', 'a']
        edges = {'a': ['b'], 'b': ['a'], 'c': ['a'], 'top': ['free']}
        expected = [['free'], ['top'], ['a', 'b', 'c']]
    elif case == 'self_cycle':
        names, edges, expected = ['self', 'free'], {'self': ['self']}, [['free'], ['self']]
    elif case == 'preexisting':
        names, edges, expected = ['root', 'leaf'], {'root': ['leaf']}, [['leaf'], ['root']]
    else:
        names, edges, expected = [], {}, []
    paths = [name + '.vi' for name in names]
    graph = module.GuideDependencyGraph(
        nodes={path: module.VINode(path, callees=[name + '.vi' for name in edges.get(path[:-3], [])])
               for path in paths},
        project_vi_paths=paths)
    graph.nodes['library.vi'] = module.VINode('library.vi', is_project_vi=False, level=77)
    graph.library_vi_paths = ['library.vi']
    mapping = {module._norm_key(path): path for path in paths}
    if case in ('preexisting', 'empty'):
        graph.levels = {0: ['old-zero.vi'], 8: ['old-high.vi']}
        graph.conversion_order = ['old-order.vi']
    original_levels = {key: list(value) for key, value in graph.levels.items()}
    plans, fallbacks = [], []
    factory = plan_module.adapt_guide_graph
    legacy = module.ProjectScanner._legacy_topological_sort

    def observe(*args, **kwargs):
        value = factory(*args, **kwargs)
        plans.append(value)
        # Neither a plan hash nor closure may authorize a scan or a conversion.
        return SimpleNamespace(layers=value.layers, is_acyclic=value.is_acyclic)

    def fallback(*args):
        fallbacks.append(True)
        return legacy(*args)

    monkeypatch.setattr(plan_module, 'adapt_guide_graph', observe)
    monkeypatch.setattr(module.ProjectScanner, '_legacy_topological_sort', staticmethod(fallback))
    module.ProjectScanner._topological_sort(graph, mapping)
    expected_paths = [[name + '.vi' for name in layer] for layer in expected]
    for level, layer in enumerate(expected_paths):
        assert graph.levels[level] == layer
    assert graph.conversion_order == [path for layer in expected_paths for path in layer]
    assert graph.nodes['library.vi'].level == 77 and graph.library_vi_paths == ['library.vi']
    assert graph.project_vi_paths == paths
    assert {path: node.callees for path, node in graph.nodes.items() if path in paths} == {
        path: [name + '.vi' for name in edges.get(path[:-3], [])] for path in paths}
    assert fallbacks == ([True] if case in ('cycle_blocked', 'self_cycle') else [])
    assert len(plans) == (0 if case == 'empty' else 1)
    if plans:
        assert {node.locator for node in plans[0].nodes} == set(paths)
        assert set(plans[0].roots) == set(plans[0].nodes)
        assert not plans[0].callsite_complete
    if case == 'external':
        assert [(item.reference, item.reason) for item in plans[0].frontier] == [
            ('outside/Library.vi', 'unresolved_dependency')]
    if case in ('preexisting', 'empty'):
        assert graph.levels[8] == original_levels[8]
        if case == 'empty':
            assert graph.levels == original_levels
    elif case in ('cycle_blocked', 'self_cycle'):
        blocked = {'a.vi', 'b.vi', 'c.vi'} if case == 'cycle_blocked' else {'self.vi'}
        assert all(graph.nodes[path].level == -1 for path in blocked)
    else:
        assert all(graph.nodes[path].level == level
                   for level, layer in enumerate(expected_paths) for path in layer)


@pytest.mark.parametrize('custom', ['graph', 'paths', 'nodes', 'levels', 'mapping',
                                    'node', 'callees', 'text', 'surrogate', 'alias_map'])
def test_guide_plan_keeps_custom_and_non_utf8_inputs_on_legacy_path(monkeypatch, custom):
    from lv_trans.graph import plan as plan_module, project_scanner as module

    class CustomDict(dict):
        pass

    class CustomList(list):
        pass

    class CustomText(str):
        pass

    class CustomGraph(module.GuideDependencyGraph):
        pass

    class CustomNode(module.VINode):
        pass

    name = 'bad\ud800.vi' if custom == 'surrogate' else 'main.vi'
    graph = module.GuideDependencyGraph(nodes={name: module.VINode(name)}, project_vi_paths=[name])
    mapping = {module._norm_key(name): name}
    if custom == 'graph':
        graph = CustomGraph(nodes=graph.nodes, project_vi_paths=graph.project_vi_paths)
    elif custom == 'paths':
        graph.project_vi_paths = CustomList(graph.project_vi_paths)
    elif custom == 'nodes':
        graph.nodes = CustomDict(graph.nodes)
    elif custom == 'levels':
        graph.levels = CustomDict()
    elif custom == 'mapping':
        mapping = CustomDict(mapping)
    elif custom == 'node':
        graph.nodes[name] = CustomNode(name)
    elif custom == 'callees':
        graph.nodes[name].callees = CustomList()
    elif custom == 'text':
        graph.nodes[name].callees = [CustomText('missing.vi')]
    elif custom == 'alias_map':
        mapping['unused-alias'] = 'missing.vi'
    def forbidden(*args, **kwargs):
        raise AssertionError('custom legacy input entered the plan')
    monkeypatch.setattr(plan_module, 'adapt_guide_graph', forbidden)
    module.ProjectScanner._topological_sort(graph, mapping)
    assert graph.levels == {0: [name]} and graph.conversion_order == [name]
    assert graph.nodes[name].level == 0


def test_guide_plan_deep_chain_is_iterative_and_factory_errors_propagate(monkeypatch):
    from lv_trans.graph import plan as plan_module, project_scanner as module
    import sys

    paths = ['n{:04d}.vi'.format(index) for index in range(1200)]
    graph = module.GuideDependencyGraph(
        nodes={path: module.VINode(path, callees=paths[index + 1:index + 2])
               for index, path in enumerate(paths)}, project_vi_paths=paths)
    mapping = {module._norm_key(path): path for path in paths}
    limit = sys.getrecursionlimit()
    module.ProjectScanner._topological_sort(graph, mapping)
    assert graph.conversion_order == list(reversed(paths))
    assert len(graph.levels) == len(paths) and sys.getrecursionlimit() == limit
    failure = plan_module.PlanInputError('invalid_legacy')
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(plan_module, 'adapt_guide_graph', fail)
    with pytest.raises(plan_module.PlanInputError) as caught:
        module.ProjectScanner._topological_sort(graph, mapping)
    assert caught.value is failure


def test_guide_plan_normalized_alias_collision_keeps_both_legacy_nodes(monkeypatch):
    from lv_trans.graph import plan as plan_module, project_scanner as module

    paths = ['nested/./main.vi', 'nested/main.vi']
    graph = module.GuideDependencyGraph(
        nodes={path: module.VINode(path) for path in paths}, project_vi_paths=paths)
    mapping = {module._norm_key(path): path for path in paths}
    def forbidden(*args, **kwargs):
        raise AssertionError('normalized duplicate identities entered a plan')
    monkeypatch.setattr(plan_module, 'adapt_guide_graph', forbidden)
    module.ProjectScanner._topological_sort(graph, mapping)
    assert graph.conversion_order == sorted(paths)
    assert graph.levels == {0: sorted(paths)}
    assert all(graph.nodes[path].level == 0 for path in paths)
