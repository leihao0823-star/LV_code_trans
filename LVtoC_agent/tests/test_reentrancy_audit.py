"""Offline tests for lv_trans.audit (reentrancy inventory, read-only)."""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.audit import (
    DEFAULT_MAX_VIS,
    ReentrancyMode,
    SkipReason,
    analyze,
    classify_mode,
    collect,
    is_external_path,
    is_packed_member,
    run_audit,
)
from lv_trans.audit.reentrancy import _default_output_root
from lv_trans.bridge.client import ViAdvisorError
from lv_trans.common.exceptions import ComTimeoutError


@pytest.fixture(autouse=True)
def _matching_bitness(monkeypatch):
    """run_audit 拒绝位宽不匹配；测试进程按自身位宽对齐目标。"""

    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", str(struct.calcsize("P") * 8))


def _meta(**overrides):
    base = {
        "path": None,
        "qualified_name": None,
        "vi_type": 1,
        "exec_state": 1,
        "is_reentrant": False,
        "reentrancy_type": 1,
        "callees": [],
        "callee_paths": [],
        "callee_paths_error": None,
        "property_errors": {},
        "probe_error": None,
    }
    base.update(overrides)
    return base


class FakeClient:
    """Probe double: results keyed by resolved path, tracking close()."""

    def __init__(self, results=None):
        self.results = {str(Path(p).resolve()): v for p, v in (results or {}).items()}
        self.probe_calls: list[str] = []
        self.closed = False

    def probe_reentrancy(self, vi_path):
        path = str(Path(vi_path).resolve())
        self.probe_calls.append(path)
        value = self.results[path]
        if isinstance(value, Exception):
            raise value
        info = dict(value)
        info["path"] = path
        return info

    def probe_application_info(self):
        return {
            "labview_version": "20.0.1f1",
            "application_directory": r"C:\Program Files\National Instruments\LabVIEW 2020",
            "property_errors": {},
        }

    def close(self):
        self.closed = True


# ===== M: 分类与路径策略 =====


@pytest.mark.parametrize(
    ("flag", "rtype", "expected"),
    [
        (False, 1, ReentrancyMode.NON_REENTRANT),  # 旧样本陷阱：非重入也存 type=1
        (False, 0, ReentrancyMode.NON_REENTRANT),
        (True, 0, ReentrancyMode.SHARED_CLONE),
        (True, 1, ReentrancyMode.PREALLOCATED_CLONE),
        (True, 2, ReentrancyMode.UNKNOWN),
        (True, None, ReentrancyMode.UNKNOWN),
        (0, 1, ReentrancyMode.NON_REENTRANT),  # COM 整数 0/1
        (1, 1, ReentrancyMode.PREALLOCATED_CLONE),
        (None, 1, ReentrancyMode.UNKNOWN),
        (2, 0, ReentrancyMode.UNKNOWN),
    ],
)
def test_classify_mode(flag, rtype, expected):
    assert classify_mode(flag, rtype) is expected


def test_packed_member_detection(tmp_path):
    packed = tmp_path / "lib" / "Core.lvlibp" / "2026" / "wrapper.vi"
    assert is_packed_member(packed)
    assert not is_packed_member(tmp_path / "wrapper.vi")


def test_external_path_boundary(tmp_path):
    root = tmp_path / "skipdir"
    assert is_external_path(root / "a.vi", [root])
    assert is_external_path(root, [root])
    # 前缀相同但目录不同：不是边界内
    assert not is_external_path(tmp_path / "skipdir2" / "a.vi", [root])


def test_control_file_targets_rejected(tmp_path):
    from lv_trans.audit.reentrancy import is_control_file

    assert is_control_file(tmp_path / "a.ctl")
    assert is_control_file(tmp_path / "b.CTT")
    assert not is_control_file(tmp_path / "c.vi")


# ===== G: 收集 =====


def test_collect_walks_chain_with_witness_and_callers(tmp_path):
    root = tmp_path / "root.vi"
    mid = tmp_path / "mid.vi"
    leaf = tmp_path / "leaf.vi"
    client = FakeClient(
        {
            root: _meta(callees=["mid.vi"], callee_paths=[str(mid)]),
            mid: _meta(callees=["leaf.vi"], callee_paths=[str(leaf)]),
            leaf: _meta(),
        }
    )

    graph = collect([root], client)

    assert [n.path for n in graph.nodes.values()].count(str(root)) == 1
    mid_node = graph.nodes[_k(mid)]
    leaf_node = graph.nodes[_k(leaf)]
    assert mid_node.callers == [str(root)]
    assert leaf_node.callers == [str(mid)]
    assert leaf_node.witness_chain == [str(root), str(mid), str(leaf)]
    assert leaf_node.witness_root == str(root)
    assert (_k(root), _k(leaf)) not in graph.edges
    assert client.probe_calls == [str(root), str(mid), str(leaf)]


def _k(path) -> str:
    import os

    return os.path.normcase(str(Path(path).resolve()))


def test_collect_skips_controls_and_external_deps(tmp_path):
    root = tmp_path / "root.vi"
    control = tmp_path / "panel.ctl"
    external = tmp_path / "NI" / "vi.lib" / "builtin.vi"
    client = FakeClient(
        {
            root: _meta(
                callees=["panel.ctl", "builtin.vi"],
                callee_paths=[str(control), str(external)],
            )
        }
    )

    graph = collect([root], client, external_roots=[tmp_path / "NI"])

    control_node = graph.nodes[_k(control)]
    external_node = graph.nodes[_k(external)]
    assert control_node.skip_reason is SkipReason.CONTROL_FILE
    assert control_node.probe_attempted is False
    assert external_node.skip_reason is SkipReason.EXTERNAL_LIB
    assert external_node.probe_attempted is False
    assert str(external) not in client.probe_calls
    assert (_k(root), _k(control)) in graph.edges  # 边仍记录


def test_collect_probe_external_probes_install_dir_deps(tmp_path):
    """probe_external=True 只放行自装工具包位置；NI 核心库与显式 skip_dirs 仍跳过。"""
    root = tmp_path / "root.vi"
    external = tmp_path / "NI" / "vi.lib" / "addons" / "addon.vi"
    user_lib = tmp_path / "NI" / "user.lib" / "mine.vi"
    core = tmp_path / "NI" / "vi.lib" / "core.vi"
    skipped = tmp_path / "NI" / "vi.lib" / "legacy.vi"
    client = FakeClient(
        {
            root: _meta(
                callees=["addon.vi", "mine.vi", "core.vi", "legacy.vi"],
                callee_paths=[str(external), str(user_lib), str(core), str(skipped)],
            ),
            external: _meta(is_reentrant=True, reentrancy_type=0),
            user_lib: _meta(),
            core: _meta(),
            skipped: _meta(),
        }
    )

    graph_on = collect(
        [root], client, external_roots=[tmp_path / "NI"], probe_external=True,
        skip_dirs=[tmp_path / "NI" / "vi.lib" / "legacy.vi"],
    )
    ext_node = graph_on.nodes[_k(external)]
    assert ext_node.probe_attempted is True
    assert ext_node.skip_reason is SkipReason.NONE
    assert ext_node.mode is ReentrancyMode.SHARED_CLONE
    user_node = graph_on.nodes[_k(user_lib)]
    assert user_node.probe_attempted is True  # user.lib 属自装位置，放行
    assert user_node.core_lib is False
    core_node = graph_on.nodes[_k(core)]
    # NI 核心库：同样探测（模式可作触发源），但标记 core_lib、不进候选
    assert core_node.probe_attempted is True
    assert core_node.skip_reason is SkipReason.NONE
    assert core_node.core_lib is True
    assert any("NI 核心库" in note for note in core_node.notes)
    skipped_node = graph_on.nodes[_k(skipped)]
    assert skipped_node.skip_reason is SkipReason.EXTERNAL_LIB
    assert skipped_node.probe_attempted is False

    client2 = FakeClient(
        {
            root: _meta(callees=["addon.vi"], callee_paths=[str(external)]),
            external: _meta(is_reentrant=True, reentrancy_type=0),
        }
    )
    graph_off = collect([root], client2, external_roots=[tmp_path / "NI"])
    off_node = graph_off.nodes[_k(external)]
    assert off_node.skip_reason is SkipReason.EXTERNAL_LIB
    assert off_node.probe_attempted is False
    assert any("NI 安装目录" in note for note in off_node.notes)


def test_resolve_target_allows_explicit_install_dir(tmp_path, monkeypatch):
    """目标目录自身位于安装根内（如 vi.lib\\addons 工具包）是审计对象，不按外部依赖跳过。"""
    import lv_trans.audit.reentrancy as reentrancy_module
    from lv_trans.audit.reentrancy import _resolve_target

    pkg = tmp_path / "NI" / "vi.lib" / "addons" / "StarSim FPGA"
    main = pkg / "StarSim FPGA Desktop Main.vi"
    sim = pkg / "Sim" / "Init Machine State.vi"
    for vi in (main, sim):
        vi.parent.mkdir(parents=True, exist_ok=True)
        vi.write_bytes(b"")
    (pkg / "panel.ctl").write_bytes(b"")
    (pkg / "MT_lib.lvlibp").write_bytes(b"")
    monkeypatch.setattr(
        reentrancy_module, "_default_external_roots", lambda: [str(tmp_path / "NI")]
    )

    target, roots = _resolve_target(pkg)

    assert _k(target) == _k(pkg)
    assert sorted(_k(r) for r in roots) == sorted([_k(main), _k(sim)])


def test_resolve_target_filters_external_subtree_inside_target(tmp_path, monkeypatch):
    """目标目录包含安装子树时（如整盘扫描），其中的 NI 库 VI 仍不作为入口。"""
    import lv_trans.audit.reentrancy as reentrancy_module
    from lv_trans.audit.reentrancy import _resolve_target

    own = tmp_path / "project" / "main.vi"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"")
    builtin = tmp_path / "NI" / "vi.lib" / "builtin.vi"
    builtin.parent.mkdir(parents=True)
    builtin.write_bytes(b"")
    monkeypatch.setattr(
        reentrancy_module, "_default_external_roots", lambda: [str(tmp_path / "NI")]
    )

    _, roots = _resolve_target(tmp_path)

    assert [_k(r) for r in roots] == [_k(own)]


def test_collect_probes_explicit_root_in_install_dir_without_probe_external(tmp_path):
    """--no-probe-external 只关闭范围外依赖探测；位于 addons 的显式入口仍探测。"""
    pkg_root = tmp_path / "NI" / "vi.lib" / "addons" / "pkg" / "main.vi"
    core_dep = tmp_path / "NI" / "vi.lib" / "builtin.vi"
    client = FakeClient(
        {
            pkg_root: _meta(callees=["builtin.vi"], callee_paths=[str(core_dep)]),
            core_dep: _meta(),
        }
    )

    graph = collect(
        [pkg_root], client, external_roots=[tmp_path / "NI"], probe_external=False
    )

    root_node = graph.nodes[_k(pkg_root)]
    assert root_node.probe_attempted is True
    assert root_node.skip_reason is SkipReason.NONE
    assert root_node.core_lib is False  # addons 属自装位置，可进正常判定流
    dep_node = graph.nodes[_k(core_dep)]
    assert dep_node.skip_reason is SkipReason.EXTERNAL_LIB
    assert dep_node.probe_attempted is False


def test_collect_explicit_core_lib_root_probed_but_core_lib(tmp_path):
    """显式指定 NI 核心库入口：照常只读探测，但 core_lib 标记使其不进候选。"""
    core_root = tmp_path / "NI" / "vi.lib" / "tool.vi"
    core_root.parent.mkdir(parents=True)
    client = FakeClient({core_root: _meta()})

    graph = collect(
        [core_root], client, external_roots=[tmp_path / "NI"], probe_external=False
    )

    node = graph.nodes[_k(core_root)]
    assert node.probe_attempted is True
    assert node.core_lib is True
    candidates, _ = analyze(graph)
    assert str(core_root) not in {n.path for n in candidates}


def test_run_audit_default_core_lib_triggers_but_not_candidate(tmp_path, monkeypatch):
    """默认运行：addons 自装包可进候选；NI 核心库探测但不进候选，有重入上游时留痕。"""
    import lv_trans.audit.reentrancy as reentrancy_module

    target = tmp_path / "proj"
    target.mkdir()
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    addon = tmp_path / "NI" / "vi.lib" / "addons" / "wrapper.vi"
    core = tmp_path / "NI" / "vi.lib" / "Clear Errors.vi"
    monkeypatch.setattr(
        reentrancy_module, "_default_external_roots", lambda: [str(tmp_path / "NI")]
    )

    def _factory() -> FakeClient:
        return FakeClient(
            {
                root: _meta(
                    is_reentrant=True,
                    reentrancy_type=1,
                    callees=["wrapper.vi", "Clear Errors.vi"],
                    callee_paths=[str(addon), str(core)],
                ),
                addon: _meta(),
                core: _meta(),
            }
        )

    result = run_audit(target, output=tmp_path / "out", client_factory=_factory)

    assert result.status == "OK"
    assert [n.path for n in result.candidates] == [str(addon)]
    graph = result.graph
    assert graph.nodes[_k(addon)].mode is ReentrancyMode.NON_REENTRANT
    core_node = graph.nodes[_k(core)]
    assert core_node.probe_attempted is True
    assert core_node.core_lib is True
    assert core_node.skip_reason is SkipReason.NONE
    entries = {(e.path, e.reason_code) for e in result.manual_review}
    assert (str(core), "EXTERNAL_LIB_REENTRANT_CONTEXT") in entries


def test_core_lib_reentrant_callee_triggers_candidate(tmp_path, monkeypatch):
    """pro_compare 场景：候选调用可重入的 NI 核心库 VI，下游触发不漏判。"""
    import lv_trans.audit.reentrancy as reentrancy_module

    target = tmp_path / "proj"
    target.mkdir()
    cand = target / "pro_compare.vi"
    cand.write_bytes(b"RSRC")
    reentrant_core = tmp_path / "NI" / "vi.lib" / "Analysis" / "baseanly.llb" / "A x Vector.vi"
    monkeypatch.setattr(
        reentrancy_module, "_default_external_roots", lambda: [str(tmp_path / "NI")]
    )
    client_factory = lambda: FakeClient(
        {
            cand: _meta(callees=["A x Vector.vi"], callee_paths=[str(reentrant_core)]),
            reentrant_core: _meta(is_reentrant=True, reentrancy_type=1),
        }
    )

    result = run_audit(
        target,
        output=tmp_path / "out",
        client_factory=client_factory,
        probe_external=True,
    )

    assert [n.path for n in result.candidates] == [str(cand)]
    assert any(
        "下游可重入(传递): A x Vector.vi" in note for note in result.graph.nodes[_k(cand)].notes
    )
    core_node = result.graph.nodes[_k(reentrant_core)]
    assert core_node.mode is ReentrancyMode.PREALLOCATED_CLONE
    assert core_node.core_lib is True
    assert reentrant_core not in {n.path for n in result.candidates}


def test_analyze_flags_external_lib_with_reentrant_upstream(tmp_path, monkeypatch):
    """有可重入上游的未探测外部库依赖进 manual_review（不再静默消失），且不降级 PARTIAL。"""
    import lv_trans.audit.reentrancy as reentrancy_module

    target = tmp_path / "proj"
    target.mkdir()
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    external = tmp_path / "NI" / "vi.lib" / "addons" / "wrapper.vi"
    monkeypatch.setattr(
        reentrancy_module, "_default_external_roots", lambda: [str(tmp_path / "NI")]
    )

    def _factory() -> FakeClient:
        return FakeClient(
            {
                root: _meta(
                    is_reentrant=True,
                    reentrancy_type=1,
                    callees=["wrapper.vi"],
                    callee_paths=[str(external)],
                ),
                external: _meta(),
            }
        )

    result = run_audit(
        target, output=tmp_path / "out", client_factory=_factory, probe_external=False
    )

    entries = {(e.path, e.reason_code) for e in result.manual_review}
    assert (str(external), "EXTERNAL_LIB_REENTRANT_CONTEXT") in entries
    entry = next(e for e in result.manual_review if e.path == str(external))
    assert "上游可重入(传递): root.vi" in entry.detail
    # 已披露边界而非探测失败：状态保持 OK
    assert result.status == "OK"
    data = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert data["options"] == {"probe_external": False}


def test_analyze_ignores_external_lib_without_reentrant_upstream(tmp_path):
    """无可重入上游的未探测外部库依赖保持静默排除，不进 manual_review。"""
    root = tmp_path / "root.vi"
    external = tmp_path / "NI" / "vi.lib" / "addon.vi"
    client = FakeClient(
        {
            root: _meta(callees=["addon.vi"], callee_paths=[str(external)]),
            external: _meta(),
        }
    )

    graph = collect([root], client, external_roots=[tmp_path / "NI"])
    candidates, manual = analyze(graph)

    assert str(external) not in {e.path for e in manual}
    assert str(external) not in {n.path for n in candidates}


def test_collect_probes_packed_members_as_opaque(tmp_path):
    root = tmp_path / "root.vi"
    packed = tmp_path / "Core.lvlibp" / "wrapper.vi"
    client = FakeClient(
        {
            root: _meta(callees=["wrapper.vi"], callee_paths=[str(packed)]),
            packed: _meta(
                qualified_name="Core.lvlibp:wrapper.vi",
                is_reentrant=True,
                callee_paths=[],
                callees=[],
            ),
        }
    )

    graph = collect([root], client)

    packed_node = graph.nodes[_k(packed)]
    assert packed_node.probe_attempted is True
    assert packed_node.opaque is True
    assert packed_node.mode is ReentrancyMode.PREALLOCATED_CLONE
    candidates, manual = analyze(graph)
    assert packed_node not in candidates  # PREALLOCATED 不进候选
    codes = {e.reason_code for e in manual}
    assert "PACKED_OPAQUE" in codes


def test_collect_expands_polymorphic_from_callee_paths(tmp_path):
    root = tmp_path / "poly.vi"
    inst_a = tmp_path / "a.vi"
    inst_b = tmp_path / "b.vi"
    client = FakeClient(
        {
            root: _meta(
                vi_type=4,
                is_reentrant=False,
                callees=["Lib:a.vi", "Lib:b.vi"],
                callee_paths=[str(inst_a), str(inst_b)],
            ),
            inst_a: _meta(),
            inst_b: _meta(),
        }
    )

    graph = collect([root], client)

    poly_node = graph.nodes[_k(root)]
    assert poly_node.poly_instances == [str(inst_a), str(inst_b)]
    assert str(inst_a) in client.probe_calls
    candidates, manual = analyze(graph)
    assert all(n.path != str(root) for n in candidates)  # 外壳不进候选
    # 实例 VI 上下游均无可重入 VI：筛除而非输出
    assert {n.path for n in graph.filtered_candidates} == {str(inst_a), str(inst_b)}


def test_collect_records_unresolved_polymorphic(tmp_path):
    root = tmp_path / "poly.vi"
    client = FakeClient(
        {root: _meta(vi_type=4, callees=["Lib:ghost.vi"], callee_paths=[])}
    )

    graph = collect([root], client)
    candidates, manual = analyze(graph)

    codes = {(e.path, e.reason_code) for e in manual}
    assert (str(root), "POLYMORPHIC_UNRESOLVED") in codes


def test_collect_stops_on_session_error(tmp_path):
    root = tmp_path / "root.vi"
    bad = tmp_path / "bad.vi"
    pending = tmp_path / "pending.vi"
    client = FakeClient(
        {
            root: _meta(callees=["bad.vi", "pending.vi"], callee_paths=[str(bad), str(pending)]),
            bad: ComTimeoutError("timeout after 20s"),
        }
    )

    graph = collect([root], client)

    assert graph.stopped_reason and "ComTimeoutError" in graph.stopped_reason
    bad_node = graph.nodes[_k(bad)]
    pending_node = graph.nodes[_k(pending)]
    assert bad_node.skip_reason is SkipReason.NOT_SCANNED_STOPPED
    assert bad_node.probe_error and "ComTimeoutError" in bad_node.probe_error
    assert pending_node.skip_reason is SkipReason.NOT_SCANNED_STOPPED
    assert pending_node.probe_attempted is False
    # 会话失败后不得再发起 COM 调用（软超时线程不可回收）
    assert client.probe_calls == [str(root), str(bad)]


def test_collect_continues_past_single_vi_failure(tmp_path):
    root = tmp_path / "root.vi"
    broken = tmp_path / "broken.vi"
    good = tmp_path / "good.vi"
    client = FakeClient(
        {
            root: _meta(callees=["broken.vi", "good.vi"], callee_paths=[str(broken), str(good)]),
            broken: RuntimeError("GetVIReference failed"),
            good: _meta(),
        }
    )

    graph = collect([root], client)

    broken_node = graph.nodes[_k(broken)]
    assert broken_node.probe_error and "GetVIReference failed" in broken_node.probe_error
    assert str(good) in client.probe_calls
    candidates, manual = analyze(graph)
    assert (str(broken), "PROBE_FAILED") in {(e.path, e.reason_code) for e in manual}


def test_collect_enforces_max_vis_budget(tmp_path):
    root = tmp_path / "root.vi"
    a = tmp_path / "a.vi"
    b = tmp_path / "b.vi"
    client = FakeClient(
        {
            root: _meta(callees=["a.vi", "b.vi"], callee_paths=[str(a), str(b)]),
            a: _meta(callees=["b.vi"], callee_paths=[str(b)]),
            b: _meta(),
        }
    )

    graph = collect([root], client, max_vis=2)

    assert "max_vis=2" in graph.stopped_reason
    a_node = graph.nodes[_k(a)]
    b_node = graph.nodes[_k(b)]
    assert a_node.probe_attempted is True
    assert b_node.skip_reason is SkipReason.NOT_SCANNED_LIMIT
    candidates, manual = analyze(graph)
    codes = {(e.path, e.reason_code) for e in manual}
    assert (str(b), "NOT_SCANNED_LIMIT") in codes


# ===== R: 分析与报告 =====


def test_analyze_candidate_and_manual_split(tmp_path):
    root = tmp_path / "root.vi"
    shared = tmp_path / "shared.vi"
    shared_trigger = tmp_path / "shared_trigger.vi"
    pre = tmp_path / "pre.vi"
    glob = tmp_path / "global.vi"
    unknown_type = tmp_path / "unknown_type.vi"
    client = FakeClient(
        {
            root: _meta(callees=["shared.vi", "pre.vi", "global.vi", "u.vi"],
                        callee_paths=[str(shared), str(pre), str(glob), str(unknown_type)]),
            shared: _meta(
                is_reentrant=True,
                reentrancy_type=0,
                callees=["t.vi"],
                callee_paths=[str(shared_trigger)],
            ),
            shared_trigger: _meta(is_reentrant=True, reentrancy_type=1),
            pre: _meta(is_reentrant=True, reentrancy_type=1),
            glob: _meta(vi_type=3),
            unknown_type: _meta(vi_type=None),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    cand_paths = {n.path for n in candidates}
    assert str(root) in cand_paths  # NON_REENTRANT 普通 VI，下游有 shared/pre
    assert str(shared) in cand_paths  # SHARED_CLONE 候选：下游有 PREALLOCATED 触发
    assert str(pre) not in cand_paths
    codes = {(e.path, e.reason_code) for e in manual}
    assert (str(glob), "UNSUPPORTED_TYPE") in codes
    assert (str(unknown_type), "VI_TYPE_UNKNOWN") in codes


# ===== F: 上下游可重入关联筛选 =====


def test_analyze_drops_candidates_without_reentrant_context(tmp_path):
    """全链无非重入上下文：候选全部筛除（如 Circuit_demo 的 test.vi 链）。"""

    root = tmp_path / "root.vi"
    mid = tmp_path / "mid.vi"
    leaf = tmp_path / "leaf.vi"
    client = FakeClient(
        {
            root: _meta(callees=["mid.vi"], callee_paths=[str(mid)]),
            mid: _meta(callees=["leaf.vi"], callee_paths=[str(leaf)]),
            leaf: _meta(),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    assert candidates == []
    assert manual == []
    assert {n.path for n in graph.filtered_candidates} == {str(root), str(mid), str(leaf)}
    dropped_notes = {n.path: "; ".join(n.notes) for n in graph.filtered_candidates}
    assert all("上下游均无可重入 VI" in note for note in dropped_notes.values())


def test_analyze_keeps_candidate_with_upstream_reentrant(tmp_path):
    root = tmp_path / "root.vi"  # PREALLOCATED 入口
    child = tmp_path / "child.vi"
    client = FakeClient(
        {
            root: _meta(is_reentrant=True, reentrancy_type=1,
                        callees=["child.vi"], callee_paths=[str(child)]),
            child: _meta(),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    assert [n.path for n in candidates] == [str(child)]
    assert any("上游可重入(传递): root.vi" in note for note in graph.nodes[_k(child)].notes)


def test_analyze_keeps_candidate_with_downstream_reentrant(tmp_path):
    root = tmp_path / "root.vi"
    pre = tmp_path / "pre.vi"
    client = FakeClient(
        {
            root: _meta(callees=["pre.vi"], callee_paths=[str(pre)]),
            pre: _meta(is_reentrant=True, reentrancy_type=1),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    assert [n.path for n in candidates] == [str(root)]
    assert any("下游可重入(传递): pre.vi" in note for note in graph.nodes[_k(root)].notes)


def test_analyze_keeps_candidate_when_context_mode_unknown(tmp_path):
    root = tmp_path / "root.vi"
    weird = tmp_path / "weird.vi"
    client = FakeClient(
        {
            root: _meta(callees=["weird.vi"], callee_paths=[str(weird)]),
            weird: _meta(is_reentrant=None, reentrancy_type=None),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    # weird 自身进 manual_review(MODE_UNKNOWN)；root 因链上模式未确认而保守保留
    assert [n.path for n in candidates] == [str(root)]
    assert any("保守保留" in note for note in graph.nodes[_k(root)].notes)
    assert (str(weird), "MODE_UNKNOWN") in {(e.path, e.reason_code) for e in manual}


def test_analyze_poly_shell_unknown_mode_does_not_block_filtering(tmp_path):
    """多态外壳模式 UNKNOWN 是预期（外壳不执行），不算不确定性也不进复核。

    Debug_plot_warefrom 场景：候选调用 Read Delimited Spreadsheet.vi 等
    核心多态外壳（实例均已确认非重入），不应被"保守保留"留在候选表。
    """

    root = tmp_path / "Debug_plot_warefrom.vi"
    poly = tmp_path / "Read Delimited Spreadsheet.vi"
    inst = tmp_path / "Read Delimited Spreadsheet (DBL).vi"
    client = FakeClient(
        {
            root: _meta(
                callees=["Read Delimited Spreadsheet.vi"],
                callee_paths=[str(poly)],
            ),
            poly: _meta(
                vi_type=4,
                is_reentrant=None,
                reentrancy_type=None,
                callees=["(DBL).vi"],
                callee_paths=[str(inst)],
            ),
            inst: _meta(),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    # 上下游无可重入 VI 且无未确认（外壳豁免）：候选被筛除而非保守保留
    # （实例本身也是无重入上下文的非重入 VI，同样筛除）
    assert candidates == []
    assert {n.path for n in graph.filtered_candidates} == {str(root), str(inst)}
    assert any("已从候选筛除" in note for note in graph.nodes[_k(root)].notes)
    # 外壳与已解析实例都不再产生 MODE_UNKNOWN 复核条目（不是数据缺口）
    assert not any(
        e.reason_code == "MODE_UNKNOWN"
        for e in manual
        if e.path in (str(poly), str(inst))
    )


def test_analyze_drops_despite_unprobeable_guid_instances(tmp_path):
    """GUID 虚拟实例（xxx.vi\\{GUID}.vi）不可探测，不阻塞上下文筛选（test.vi 场景）。"""

    root = tmp_path / "test.vi"
    root.write_bytes(b"RSRC")
    virtual = tmp_path / "test.vi" / "b6cf851e-bd44-4e71-bd35-4e722771ec6d.vi"
    client = FakeClient(
        {
            root: _meta(callees=["inst.vi"], callee_paths=[str(virtual)]),
            virtual: RuntimeError("GetVIReference failed"),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    assert candidates == []
    assert {n.path for n in graph.filtered_candidates} == {str(root)}
    # 虚拟实例仍如实进 manual_review 留痕
    assert (str(virtual), "PROBE_FAILED") in {(e.path, e.reason_code) for e in manual}


def test_analyze_mode_unknown_and_dependency_gaps(tmp_path):
    root = tmp_path / "root.vi"
    weird = tmp_path / "weird.vi"
    unread = tmp_path / "unread.vi"
    partial = tmp_path / "partial.vi"
    client = FakeClient(
        {
            root: _meta(
                callees=["weird.vi", "unread.vi", "partial.vi"],
                callee_paths=[str(weird), str(unread), str(partial)],
            ),
            weird: _meta(is_reentrant=None, reentrancy_type=None),
            unread: _meta(callees=["x.vi"], callee_paths=None, callee_paths_error="0x3F4"),
            partial: _meta(callees=["a.vi", "ghost.vi"], callee_paths=[str(tmp_path / "a.vi")]),
        }
    )
    graph = collect([root], client)
    candidates, manual = analyze(graph)

    codes = {(e.path, e.reason_code) for e in manual}
    assert (str(weird), "MODE_UNKNOWN") in codes
    assert (str(unread), "DEPENDENCY_READ_FAILED") in codes
    assert (str(partial), "DEPENDENCY_RESOLUTION_INCOMPLETE") in codes
    assert str(unread) not in {n.path for n in candidates}


def _write_result(tmp_path, **run_kwargs):
    target = tmp_path / "proj"
    target.mkdir(exist_ok=True)
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    inner = target / "inner.vi"
    inner.write_bytes(b"RSRC")
    pre = target / "pre.vi"
    pre.write_bytes(b"RSRC")
    outside = tmp_path / "outside.vi"
    outside.write_bytes(b"RSRC")
    results = {
        root: _meta(
            callees=["inner.vi", "pre.vi", "outside.vi"],
            callee_paths=[str(inner), str(pre), str(outside)],
        ),
        inner: _meta(),
        pre: _meta(is_reentrant=True, reentrancy_type=1),
        outside: _meta(),
    }
    return run_audit(target, output=tmp_path / "out", client_factory=lambda: FakeClient(results), **run_kwargs)


def test_write_reports_xlsx_and_json(tmp_path):
    result = _write_result(tmp_path)

    assert result.status == "OK"
    assert result.xlsx_path.is_file()
    assert result.json_path.is_file()

    from openpyxl import load_workbook

    workbook = load_workbook(result.xlsx_path, read_only=False)
    assert workbook.sheetnames == ["needs_preallocated", "manual_review", "all_vis"]
    sheet = workbook["needs_preallocated"]
    assert sheet["A3"].value == "序号"
    assert sheet["C3"].value == "绝对路径"
    assert sheet["D3"].value == "直连调用者数"
    headers = [sheet.cell(row=3, column=c).value for c in range(1, sheet.max_column + 1)]
    assert "是否审计入口" not in headers
    assert "当前可重入模式" not in headers
    assert "IsReentrant(原始值)" not in headers
    assert "ReentrancyType(原始值)" not in headers
    assert "必须修改为可重入" not in headers
    assert "LabVIEW限定名" not in headers
    # 原始值仍保留在 all_vis 表
    all_vis_headers = [
        workbook["all_vis"].cell(row=3, column=c).value
        for c in range(1, workbook["all_vis"].max_column + 1)
    ]
    assert "当前可重入模式" in all_vis_headers
    assert "IsReentrant" in all_vis_headers
    assert "ReentrancyType" in all_vis_headers
    assert "LabVIEW限定名" in all_vis_headers
    assert sheet.freeze_panes == "C4"
    paths = [sheet.cell(row=r, column=3).value for r in range(4, sheet.max_row + 1)]
    assert paths and all(Path(p).suffix == ".vi" for p in paths)
    for row in sheet.iter_rows(min_row=4):
        for cell in row:
            assert cell.number_format == "@"

    data = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == "0.2-reentrancy-audit-metadata"
    assert data["status"] == "OK"
    # 依赖 VI 默认扫描（probe_external 默认 True）并写入 JSON 留痕
    assert data["options"] == {"probe_external": True}
    assert data["needs_preallocated"] == [str(tmp_path / "proj" / "root.vi")]
    assert set(data["filtered_no_reentrant_context"]) == {
        str(tmp_path / "proj" / "inner.vi"),
        str(tmp_path / "outside.vi"),
    }
    assert data["graph"]["node_count"] == 4
    assert data["graph"]["edge_count"] == 3
    assert data["labview"]["labview_version"] == "20.0.1f1"


def test_write_reports_marks_conservative_keep_in_notes(tmp_path):
    """保守保留（链上有未确认模式节点）的候选在备注列可见"保守保留"字样。"""
    target = tmp_path / "proj"
    target.mkdir()
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    weird = tmp_path / "weird.vi"
    weird.write_bytes(b"RSRC")
    results = {
        root: _meta(callees=["weird.vi"], callee_paths=[str(weird)]),
        weird: _meta(is_reentrant=None, reentrancy_type=None),
    }
    result = run_audit(target, output=tmp_path / "out", client_factory=lambda: FakeClient(results))

    from openpyxl import load_workbook

    sheet = load_workbook(result.xlsx_path, read_only=False)["needs_preallocated"]
    notes = [sheet.cell(row=r, column=6).value for r in range(4, sheet.max_row + 1)]
    assert any("保守保留" in note for note in notes)


def test_write_reports_keeps_formula_like_text_inert(tmp_path):
    target = tmp_path / "proj"
    target.mkdir()
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    evil = "=cmd|'/c calc'!A0"
    result = run_audit(
        target,
        output=tmp_path / "out",
        client_factory=lambda: FakeClient(
            {root: _meta(qualified_name=evil, property_errors={"ExecState": evil})}
        ),
    )

    from openpyxl import load_workbook

    workbook = load_workbook(result.xlsx_path)
    sheet = workbook["all_vis"]
    values = [str(cell.value) for row in sheet.iter_rows(min_row=4) for cell in row]
    assert any(v == evil for v in values)  # 原样保留为文本
    assert any(evil in v for v in values)  # 拼接字段里也保持子串
    data = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert data["graph"]["nodes"][0]["qualified_name"] == evil


def test_write_reports_truncates_cells_not_json(tmp_path):
    target = tmp_path / "proj"
    target.mkdir()
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    long_name = "非" * 2500
    result = run_audit(
        target,
        output=tmp_path / "out",
        client_factory=lambda: FakeClient({root: _meta(qualified_name=long_name)}),
    )

    from openpyxl import load_workbook

    workbook = load_workbook(result.xlsx_path)
    sheet = workbook["all_vis"]
    cells = [str(cell.value) for row in sheet.iter_rows(min_row=4) for cell in row]
    truncated = [v for v in cells if "截断" in v]
    assert truncated and all(len(v) <= 1100 for v in truncated)
    data = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert data["graph"]["nodes"][0]["qualified_name"] == long_name


# ===== C: run_audit 集成 =====


def test_run_audit_directory_mode_marks_scope(tmp_path):
    result = _write_result(tmp_path)

    outside_norm = _k(tmp_path / "outside.vi")
    outside_node = result.graph.nodes[outside_norm]
    assert outside_node.in_root_scope is False
    assert outside_node.probe_attempted is True
    # 目录外依赖仍被探测；无可重入上下文时进筛除表而不是候选表
    assert str(tmp_path / "outside.vi") in {n.path for n in result.graph.filtered_candidates}
    assert str(tmp_path / "proj" / "root.vi") in {n.path for n in result.candidates}


def test_run_audit_single_vi_target(tmp_path):
    vi = tmp_path / "single.vi"
    vi.write_bytes(b"RSRC")
    result = run_audit(
        vi,
        output=tmp_path / "out",
        client_factory=lambda: FakeClient({vi: _meta(is_reentrant=True, reentrancy_type=1)}),
    )

    assert result.status == "OK"
    assert result.candidates == []
    assert result.graph.roots == [str(vi.resolve())]


def test_run_audit_closes_client_on_session_stop(tmp_path):
    target = tmp_path / "proj"
    target.mkdir()
    root = target / "root.vi"
    root.write_bytes(b"RSRC")
    child = target / "child.vi"
    client = FakeClient(
        {
            root: _meta(callees=["child.vi"], callee_paths=[str(child)]),
            child: ComTimeoutError("boom"),
        }
    )

    result = run_audit(target, output=tmp_path / "out", client_factory=lambda: client)

    assert result.status == "PARTIAL"
    assert result.stopped_reason
    assert client.closed is True
    assert result.xlsx_path.is_file()  # PARTIAL 也要导出
    data = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert data["status"] == "PARTIAL"


@pytest.mark.parametrize("phase", ["header", "first_vi"])
def test_binding_failure_stops_audit_without_repeated_vi_probes(tmp_path, phase):
    from lv_trans.common.exceptions import ExtractError, ExtractErrorCode
    target = tmp_path / "proj"
    target.mkdir()
    for name in ("a.vi", "b.vi"):
        (target / name).write_bytes(b"RSRC")
    error = ExtractError(ExtractErrorCode.COM_ATTACH_UNAVAILABLE, "ROT unavailable", details={
        "stage": "active_object", "hresult_hex": "0x800401E3", "binding_mode": "attach_existing_only",
    })
    client = FakeClient({target / "a.vi": error, target / "b.vi": error})
    if phase == "header":
        def failed_header():
            raise error
        client.probe_application_info = failed_header
    result = run_audit(target, output=tmp_path / "out", client_factory=lambda: client)
    assert result.status == "PARTIAL"
    assert result.stopped_reason and client.closed
    assert len(client.probe_calls) == (0 if phase == "header" else 1)
    remaining = [node for node in result.graph.nodes.values() if not node.probe_attempted]
    # A session-rejected first probe has no usable VI metadata; the established
    # report contract marks that root, as well as queued roots, unscanned.
    assert len(remaining) == 2
    assert sum(bool(node.probe_error) for node in remaining) == (0 if phase == "header" else 1)
    assert all(node.skip_reason == SkipReason.NOT_SCANNED_STOPPED for node in remaining)
    data = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert data["status"] == "PARTIAL"
    assert result.xlsx_path.is_file()


def test_run_audit_rejects_bad_targets(tmp_path):
    with pytest.raises(ValueError):
        run_audit(tmp_path / "missing.vi", output=tmp_path / "out")
    control = tmp_path / "panel.ctl"
    control.write_bytes(b"RSRC")
    with pytest.raises(ValueError):
        run_audit(control, output=tmp_path / "out")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError):
        run_audit(empty, output=tmp_path / "out")


def test_run_audit_rejects_bitness_mismatch(monkeypatch, tmp_path):
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", "64" if struct.calcsize("P") * 8 == 32 else "32")
    target = tmp_path / "proj"
    target.mkdir()
    (target / "root.vi").write_bytes(b"RSRC")
    with pytest.raises(ViAdvisorError):
        run_audit(target, output=tmp_path / "out")


def test_default_output_root_respects_frozen_build(monkeypatch, tmp_path):
    assert "output" in str(_default_output_root())
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    fake_exe = tmp_path / "ReentrancyAudit" / "ReentrancyAudit.exe"
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    # exe 相对路径：audit_* 子目录直接生成在 exe 所在目录，无需固定名称。
    assert _default_output_root() == fake_exe.parent


def test_run_audit_uses_unique_timestamped_dirs(tmp_path):
    first = _write_result(tmp_path)
    second = _write_result(tmp_path)

    assert first.output_dir != second.output_dir
    assert first.output_dir.is_dir() and second.output_dir.is_dir()
    assert DEFAULT_MAX_VIS == 1000


# ===== scripts/build_reentrancy_audit_exe.py 离线构建前置检查 =====

@pytest.fixture
def audit_build_module():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "build_reentrancy_audit_exe.py"
    spec = importlib.util.spec_from_file_location("audit_build_under_test", path)
    module = importlib.util.module_from_spec(spec)
    original_path = list(sys.path)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original_path
    return module


@pytest.mark.parametrize("target,actual", [(32, 64), (64, 32)])
def test_audit_build_rejects_bitness_mismatch_before_output(
    audit_build_module, monkeypatch, capsys, target, actual,
):
    module = audit_build_module
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", str(target))
    monkeypatch.setattr(module, "current_python_bitness", lambda: actual)
    monkeypatch.setattr(Path, "is_file", lambda self: pytest.fail("must reject before filesystem/build"))
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert f"必须用 {target} 位 Python 构建（当前 {actual} 位）" in message


@pytest.mark.parametrize("target", [None, "32", "64"])
def test_audit_build_accepts_default64_and_explicit_targets(
    audit_build_module, monkeypatch, capsys, target,
):
    module = audit_build_module
    if target is None:
        monkeypatch.delenv("LV_TRANS_LABVIEW_BITNESS", raising=False)
    else:
        monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", target)
    monkeypatch.setattr(module, "current_python_bitness", lambda: int(target or "64"))
    # Stop safely immediately after the bitness gate: no PyInstaller or outputs.
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 1
    assert "入口脚本不存在" in capsys.readouterr().err


def test_audit_build_rejects_invalid_target(audit_build_module, monkeypatch, capsys):
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", "auto")
    with pytest.raises(SystemExit) as error:
        audit_build_module.main()
    assert error.value.code == 1
    assert "LV_TRANS_LABVIEW_BITNESS must be 32 or 64" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["PyInstaller", "openpyxl"])
def test_audit_build_missing_dependencies_use_current_interpreter(
    audit_build_module, monkeypatch, capsys, missing,
):
    from types import ModuleType

    module = audit_build_module
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", "64")
    monkeypatch.setattr(module, "current_python_bitness", lambda: 64)
    monkeypatch.setitem(sys.modules, "PyInstaller", ModuleType("PyInstaller"))
    monkeypatch.setitem(sys.modules, missing, None)
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert f"缺少 {missing}" in message
    assert f'"{sys.executable}" -B -m pip install' in message


@pytest.mark.parametrize("bits", [32, 64])
def test_audit_build_readme_reports_actual_package_bitness(audit_build_module, bits):
    readme = audit_build_module.README_TEMPLATE.format(
        name="", timestamp="test", python_version="3.10", bits=bits,
        pyinstaller_version="fake", openpyxl_version="fake",
    )
    assert f"本包 {bits} 位 LabVIEW 2020" in readme
    assert "默认目标为 64 位" in readme
    assert "LV_TRANS_LABVIEW_BITNESS=32" in readme


# ===== scripts/run_reentrancy_audit.py 主窗口界面 =====

tkinter = pytest.importorskip("tkinter")


@pytest.fixture(scope="module")
def entry_module():
    """以文件路径加载入口脚本（scripts/ 不是包）。"""

    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "run_reentrancy_audit.py"
    spec = importlib.util.spec_from_file_location("run_reentrancy_audit_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hidden_root():
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    return root


@pytest.mark.parametrize("status,exit_code", [("OK", 0), ("PARTIAL", 1)])
def test_packaged_audit_entry_preserves_cli_and_script_identity(entry_module, monkeypatch, capsys, status, exit_code):
    from types import SimpleNamespace
    from lv_trans.audit import entrypoint

    assert entry_module.main is entrypoint.main
    assert entry_module.AuditGui is entrypoint.AuditGui
    calls = []

    def audit(target, **kwargs):
        calls.append((target, kwargs))
        return SimpleNamespace(
            status=status, stopped_reason="", candidates=[], manual_review=[],
            graph=SimpleNamespace(filtered_candidates=[]),
            xlsx_path=Path("synthetic.xlsx"), json_path=Path("synthetic.json"),
        )

    monkeypatch.setattr(entrypoint, "run_audit", audit)
    monkeypatch.setattr(entrypoint, "_ensure_utf8_stdout", lambda: None)
    assert entry_module.main([
        "synthetic.vi", "-o", "synthetic-output", "--max-vis", "7",
        "--extra-skip-dir", "synthetic-skip", "--no-probe-external",
    ]) == exit_code
    assert calls == [("synthetic.vi", {
        "output": "synthetic-output", "max_vis": 7,
        "extra_skip_dirs": ["synthetic-skip"], "probe_external": False,
    })]
    assert status in capsys.readouterr().out


def test_packaged_audit_entry_keeps_failure_and_graphical_dispatch(entry_module, monkeypatch):
    from lv_trans.audit import entrypoint

    monkeypatch.setattr(entrypoint, "_ensure_utf8_stdout", lambda: None)
    monkeypatch.setattr(entrypoint, "_run_graphical", lambda args: 23)
    assert entry_module.main([]) == 23

    def fail(*args, **kwargs):
        raise ValueError("synthetic bad target")

    monkeypatch.setattr(entrypoint, "run_audit", fail)
    assert entry_module.main(["synthetic.vi"]) == 1


def test_audit_parser_supports_python38_boolean_flags():
    from lv_trans.audit.entrypoint import _build_parser

    parser = _build_parser()
    assert parser.parse_args([]).probe_external is True
    assert parser.parse_args(['--no-probe-external']).probe_external is False
    assert parser.parse_args(['--probe-external']).probe_external is True
    assert parser.parse_args(['--no-probe-external', '--probe-external']).probe_external is True
    assert parser.parse_args(['--probe-external', '--no-probe-external']).probe_external is False


def test_gui_start_without_target_warns_and_stays_idle(entry_module, monkeypatch):
    import tkinter.messagebox as messagebox

    warnings: list[tuple] = []
    monkeypatch.setattr(messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    root = _hidden_root()
    try:
        gui = entry_module.AuditGui(root)
        root.update_idletasks()

        assert gui.target_var.get() == ""
        gui._start()

        assert warnings, "空目标应弹出提示而不是启动扫描"
        assert gui.running is False
        assert str(gui.start_btn["state"]) == "normal"
    finally:
        root.destroy()


def test_gui_target_and_output_validation(entry_module, tmp_path):
    root = _hidden_root()
    try:
        gui = entry_module.AuditGui(root)
        root.update_idletasks()

        assert gui._validate() is not None  # 未选目标

        gui._apply_target(str(tmp_path))
        assert gui.target_var.get() == str(tmp_path)
        assert gui._validate() is None

        gui._apply_target(str(tmp_path / "missing.vi"))
        assert gui._validate() is not None

        assert gui.out_var.get() == ""  # 留空即默认（界面以 ...\目录名 缩写提示）
        # 依赖 VI 默认扫描：外部库探测复选框默认勾选
        assert gui.probe_external_var.get() is True
    finally:
        root.destroy()


def test_gui_close_guard_while_running(entry_module, monkeypatch):
    import tkinter as tk
    import tkinter.messagebox as messagebox

    monkeypatch.setattr(messagebox, "askyesno", lambda *args, **kwargs: False)
    root = _hidden_root()
    gui = entry_module.AuditGui(root)
    root.update_idletasks()

    gui.running = True
    gui._on_close()
    assert root.winfo_exists(), "运行中取消关闭不应销毁窗口"

    gui.running = False
    gui._on_close()
    with pytest.raises(tk.TclError):
        root.winfo_exists()


def test_audit_options_follow_scan_state(entry_module):
    from unittest.mock import Mock

    gui = entry_module.AuditGui.__new__(entry_module.AuditGui)
    controls = ["start_btn", "folder_btn", "file_btn", "out_btn", "output_entry", "limit", "probe"]
    for name in controls:
        setattr(gui, name, Mock())
    for enabled, state in [(False, "disabled"), (True, "normal")]:
        gui._set_controls_enabled(enabled)
        for name in controls:
            getattr(gui, name).configure.assert_called_with(state=state)
