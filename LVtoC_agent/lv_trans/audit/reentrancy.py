"""Reentrancy audit: read-only COM metadata inventory of reachable VIs.

设计基线见 docs/可重入审计工具设计说明.html。本模块只读：
不对目标 VI 执行 Run/Abort/Save，不写任何 VI 属性，不写注册表，
也不重启或结束 LabVIEW 进程。报告中的 needs_preallocated 是
"未设为预分配副本、且上下游（传递调用链）存在可重入 VI 的候选"，
xlsx "必须修改为可重入" 列给出上下文判定（是/待评估），
基于静态调用图判断，不保证修改后无功能影响；
上下游均无可重入 VI 的候选被筛除（graph.filtered_candidates 留痕）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from ..bridge.client import OperationCanceledError, ViAdvisorClient, ViAdvisorError
from ..bridge.labview_bitness import labview_com_bitness_problem
from ..common.exceptions import ComDisconnectedError, ComTimeoutError, ExtractError
from ..common.polymorphic import instance_names, resolve_names_to_paths

from ..common.output import write_output_text

SCHEMA_VERSION = "0.2-reentrancy-audit-metadata"
AUDIT_KIND = "CURRENT_MODE_INVENTORY"

# LabVIEW ActiveX ``VI.VIType``: 1=Standard VI, 2=Control, 3=Global, 4=Polymorphic.
VI_TYPE_STANDARD = 1
VI_TYPE_CONTROL = 2
VI_TYPE_GLOBAL = 3
VI_TYPE_POLYMORPHIC = 4

DEFAULT_MAX_VIS = 1000
_CONTROL_EXTENSIONS = {".ctl", ".ctt"}
_PACKED_LIBRARY_EXTENSIONS = {".lvlibp"}

# 会话级失败：call_with_timeout 是软超时，超时线程不会真正结束；
# 首次命中即停止后续 COM 调用并导出 PARTIAL，避免堆积工作线程。
SESSION_ERRORS = (ComTimeoutError, ComDisconnectedError, OperationCanceledError)

# 复核原因中属于"数据缺口"的子集：任一出现即降级为 PARTIAL。
_DATA_GAP_REASONS = frozenset(
    {
        "PROBE_FAILED",
        "DEPENDENCY_READ_FAILED",
        "DEPENDENCY_RESOLUTION_INCOMPLETE",
        "POLYMORPHIC_UNRESOLVED",
        "PACKED_OPAQUE",
        "NOT_SCANNED_LIMIT",
        "NOT_SCANNED_STOPPED",
    }
)

_REVIEW_REASONS: dict[str, str] = {
    "PROBE_FAILED": "COM 探测失败，未获得可重入元数据",
    "MODE_UNKNOWN": "IsReentrant/ReentrancyType 组合无法判定当前模式",
    "VI_TYPE_UNKNOWN": "VIType 读取失败，无法确认是否普通执行 VI",
    "UNSUPPORTED_TYPE": "特殊类型 VI（全局/控件等），不套用普通执行 VI 的候选条件",
    "POLYMORPHIC_UNRESOLVED": "多态外壳未能解析出实例 VI 列表",
    "PACKED_OPAQUE": "打包库(.lvlibp)成员，下游依赖不可见",
    "DEPENDENCY_READ_FAILED": "_CalleesPaths 读取失败，依赖不可遍历",
    "DEPENDENCY_RESOLUTION_INCOMPLETE": "部分被调名称未能解析为磁盘路径",
    "NOT_SCANNED_LIMIT": "达到 max_vis 上限，未扫描",
    "NOT_SCANNED_STOPPED": "会话级 COM 失败后停止扫描，未扫描",
    # 不计入 _DATA_GAP_REASONS：这是披露的边界而非探测失败，默认扫描不至于全量降级 PARTIAL；
    # NI 核心库已探测模式（可作触发源）但不可自行修改，仅参考留痕；
    # 未开启探测时（--no-probe-external）自装位置同理留痕。
    "EXTERNAL_LIB_REENTRANT_CONTEXT": "安装目录依赖且上游存在可重入 VI（NI 核心库不可自行修改/未开启探测）",
}

_MODE_LABELS = {
    "NON_REENTRANT": "非重入(NON_REENTRANT)",
    "SHARED_CLONE": "共享副本(SHARED_CLONE)",
    "PREALLOCATED_CLONE": "预分配副本(PREALLOCATED_CLONE)",
    "UNKNOWN": "未知(UNKNOWN)",
}

_SKIP_LABELS = {
    "NONE": "",
    "EXTERNAL_LIB": "外部依赖(NI 安装目录/显式跳过目录)",
    "CONTROL_FILE": "控件文件(.ctl/.ctt)",
    "NOT_SCANNED_LIMIT": "达上限未扫描",
    "NOT_SCANNED_STOPPED": "会话停止未扫描",
}


class ReentrancyMode(Enum):
    """Current reentrancy mode read from COM metadata."""

    NON_REENTRANT = "NON_REENTRANT"
    SHARED_CLONE = "SHARED_CLONE"
    PREALLOCATED_CLONE = "PREALLOCATED_CLONE"
    UNKNOWN = "UNKNOWN"


class SkipReason(Enum):
    """Why a discovered node was not probed/traversed."""

    NONE = "NONE"
    EXTERNAL_LIB = "EXTERNAL_LIB"
    CONTROL_FILE = "CONTROL_FILE"
    NOT_SCANNED_LIMIT = "NOT_SCANNED_LIMIT"
    NOT_SCANNED_STOPPED = "NOT_SCANNED_STOPPED"


def classify_mode(is_reentrant: bool | int | None, reentrancy_type: int | None) -> ReentrancyMode:
    """Map raw COM flags onto the audit mode.

    IsReentrant=False 一票判定非重入，与存储的 ReentrancyType 无关
    （旧样本中非重入 VI 也恒返回 type=1，只读 type 会误判）。
    """

    if isinstance(is_reentrant, bool):
        flag: bool | None = is_reentrant
    elif isinstance(is_reentrant, int) and not isinstance(is_reentrant, bool) and is_reentrant in (0, 1):
        flag = bool(is_reentrant)
    else:
        flag = None
    if flag is False:
        return ReentrancyMode.NON_REENTRANT
    if flag is True:
        if reentrancy_type == 0:
            return ReentrancyMode.SHARED_CLONE
        if reentrancy_type == 1:
            return ReentrancyMode.PREALLOCATED_CLONE
    return ReentrancyMode.UNKNOWN


# ---------------------------------------------------------------------------
# Path helpers


def _norm(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _default_external_roots() -> list[str]:
    roots: list[str] = []
    for name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        value = os.environ.get(name, "").strip()
        if value:
            roots.append(_norm(value))
    return roots


def _is_under(path_norm: str, root_norm: str) -> bool:
    root_norm = root_norm.rstrip("\\/") or root_norm
    return path_norm == root_norm or path_norm.startswith(root_norm + "\\")


def is_external_path(path: str | Path, external_roots: Iterable[str | Path] = ()) -> bool:
    """True when ``path`` sits under an install/skip root (boundary compare)."""

    target = _norm(path)
    for root in external_roots:
        if _is_under(target, _norm(root)):
            return True
    return False


def is_probeable_external_install_path(path: str | Path) -> bool:
    """自装工具包位置（vi.lib\\addons、user.lib）返回 True；NI 核心库 False。

    True = 探测后可进修改候选（自研/第三方自装包，如 StarSim）；
    False = NI 核心库（vi.lib 本体、instr.lib 等自带库）：同样探测
    （模式作为上下游可重入触发源），但标记 core_lib、永不进候选表
    （Clear Errors.vi 之类的核心工具 VI 进候选表只有噪音）。
    """

    lowered = [part.lower() for part in Path(path).parts]
    for index, part in enumerate(lowered):
        if part == "user.lib":
            return True
        if part == "vi.lib" and index + 1 < len(lowered) and lowered[index + 1] == "addons":
            return True
    return False


def is_packed_member(path: str | Path) -> bool:
    """True when ``path`` lives inside a packed library (.lvlibp)."""

    return any(
        part.lower().endswith(tuple(_PACKED_LIBRARY_EXTENSIONS)) for part in Path(path).parts
    )


def is_control_file(path: str | Path) -> bool:
    return Path(path).suffix.lower() in _CONTROL_EXTENSIONS


# ---------------------------------------------------------------------------
# Data model


@dataclass
class ViAuditInfo:
    path: str
    name: str
    norm: str
    is_root: bool = False
    in_root_scope: bool = True
    probe_attempted: bool = False
    skip_reason: SkipReason = SkipReason.NONE
    opaque: bool = False
    # NI 核心库（vi.lib 本体等，非 addons/user.lib 自装位置）：
    # 探测开启时仍只读探测——作为上下游可重入触发源参与判定，
    # 但自身永不进修改候选表（2026-09-22 pro_compare 漏检修复）。
    core_lib: bool = False
    qualified_name: str | None = None
    vi_type: int | None = None
    exec_state: int | None = None
    mode: ReentrancyMode = ReentrancyMode.UNKNOWN
    is_reentrant: bool | None = None
    reentrancy_type: int | None = None
    callees: list[str] | None = None
    callee_paths: list[str] | None = None
    callee_paths_error: str | None = None
    property_errors: dict[str, str] = field(default_factory=dict)
    probe_error: str | None = None
    notes: list[str] = field(default_factory=list)
    callers: list[str] = field(default_factory=list)
    witness_root: str | None = None
    witness_chain: list[str] = field(default_factory=list)
    poly_instances: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "qualified_name": self.qualified_name,
            "is_root": self.is_root,
            "in_root_scope": self.in_root_scope,
            "probe_attempted": self.probe_attempted,
            "skip_reason": self.skip_reason.value,
            "opaque": self.opaque,
            "core_lib": self.core_lib,
            "vi_type": self.vi_type,
            "exec_state": self.exec_state,
            "mode": self.mode.value,
            "is_reentrant": self.is_reentrant,
            "reentrancy_type": self.reentrancy_type,
            "callees": self.callees,
            "callee_paths": self.callee_paths,
            "callee_paths_error": self.callee_paths_error,
            "property_errors": self.property_errors,
            "probe_error": self.probe_error,
            "notes": list(self.notes),
            "callers": list(self.callers),
            "witness_root": self.witness_root,
            "witness_chain": list(self.witness_chain),
            "poly_instances": self.poly_instances,
        }


@dataclass
class AuditGraph:
    roots: list[str] = field(default_factory=list)
    scope_dir: str | None = None
    nodes: dict[str, ViAuditInfo] = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)
    stopped_reason: str | None = None
    # 因"上下游均无可重入 VI"被筛除的候选（2026-09-21 需求：只输出需要改的）。
    filtered_candidates: list[ViAuditInfo] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "roots": list(self.roots),
            "scope_dir": self.scope_dir,
            "stopped_reason": self.stopped_reason,
            "node_count": len(self.nodes),
            "edge_count": len(self.edges),
            "filtered_no_reentrant_context": [node.path for node in self.filtered_candidates],
            "nodes": [node.to_dict() for node in self.nodes.values()],
            "edges": [
                {"caller": self.nodes[c].path if c in self.nodes else c,
                 "callee": self.nodes[d].path if d in self.nodes else d}
                for c, d in self.edges
            ],
        }


@dataclass
class ManualReviewEntry:
    path: str
    name: str
    reason_code: str
    mode: ReentrancyMode
    is_root: bool
    witness_chain: list[str]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "reason_code": self.reason_code,
            "reason_label": _REVIEW_REASONS.get(self.reason_code, self.reason_code),
            "mode": self.mode.value,
            "is_root": self.is_root,
            "witness_chain": list(self.witness_chain),
            "detail": self.detail,
        }


@dataclass
class AuditResult:
    status: str  # "OK" | "PARTIAL"
    stopped_reason: str | None
    target: str
    output_dir: Path
    xlsx_path: Path
    json_path: Path
    graph: AuditGraph
    candidates: list[ViAuditInfo]
    manual_review: list[ManualReviewEntry]
    labview_info: dict[str, Any] | None
    generated_at: str
    probe_external: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "audit_kind": AUDIT_KIND,
            "generated_at": self.generated_at,
            "status": self.status,
            "stopped_reason": self.stopped_reason,
            "target": self.target,
            "options": {"probe_external": self.probe_external},
            "labview": self.labview_info,
            "summary": {
                "candidate_count": len(self.candidates),
                "dropped_no_reentrant_context_count": len(self.graph.filtered_candidates),
                "manual_review_count": len(self.manual_review),
                "node_count": len(self.graph.nodes),
                "edge_count": len(self.graph.edges),
                "interpretation": (
                    "needs_preallocated 为自身未设预分配副本、且上下游（传递调用/被调链）"
                    "存在可重入 VI 的候选；判定基于静态调用图，不是必须修改的证明。"
                    "上下游均无可重入 VI 的候选已筛除，见 filtered_no_reentrant_context。"
                ),
            },
            "needs_preallocated": [node.path for node in self.candidates],
            "filtered_no_reentrant_context": [
                node.path for node in self.graph.filtered_candidates
            ],
            "manual_review": [entry.to_dict() for entry in self.manual_review],
            "graph": self.graph.to_dict(),
        }


# ---------------------------------------------------------------------------
# Collect


def _discover_root_vis(target_dir: Path, skip_roots: Sequence[str]) -> list[str]:
    """发现目标目录下的入口 VI。

    外部根只过滤"目标目录内包含的安装子树"（如整盘扫描不把 NI 库当入口）；
    目标目录自身位于安装根内（如 vi.lib\\addons\\StarSim FPGA）时，用户已
    显式选择该子树作为审计对象，等同单文件目标，不按外部依赖跳过
    （2026-09-28：此前 addons 目录目标被整体跳过，误报"未找到可审计 VI"）。
    """

    target_norm = _norm(target_dir)
    target_in_external = any(_is_under(target_norm, _norm(root)) for root in skip_roots)
    roots: dict[str, str] = {}
    for vi_path in target_dir.rglob("*.vi"):
        if is_packed_member(vi_path) or is_control_file(vi_path):
            continue
        if not target_in_external and is_external_path(vi_path, skip_roots):
            continue
        roots[_norm(vi_path)] = str(vi_path)
    return [roots[norm] for norm in sorted(roots)]


def collect(
    roots: Sequence[str | Path],
    client: Any,
    *,
    max_vis: int = DEFAULT_MAX_VIS,
    skip_dirs: Sequence[str | Path] = (),
    scope_dirs: Sequence[str | Path] = (),
    external_roots: Sequence[str | Path] | None = None,
    probe_external: bool = False,
    on_progress: Callable[[str, int, int, str], None] | None = None,
    session_error: BaseException | None = None,
) -> AuditGraph:
    """BFS-probe reachable VIs; per-VI failures are recorded, session failures stop.

    任何会话级错误（超时/断连/取消）都终止扫描：软超时线程无法真正回收，
    继续调用只会堆积工作线程。剩余队列标记 NOT_SCANNED_STOPPED。

    probe_external=True 时仍只读，探测安装目录下的全部可达依赖：
    自装工具包位置（vi.lib\\addons、user.lib——StarSim 等自研包常驻
    addons）可进修改候选；NI 核心库（vi.lib 本体、instr.lib 等）同样探测
    但标记 core_lib——只作为上下游可重入触发源，自身不进候选表。
    显式 skip_dirs 始终跳过。入口 VI 本身不受探测开关限制：目标位于
    安装目录内（目录或单文件）时，入口照常探测，开关只影响范围外依赖。
    """

    default_roots = [
        _norm(root) for root in (external_roots if external_roots is not None else _default_external_roots())
    ]
    skip_norms = [_norm(d) for d in skip_dirs]
    scope_norms = [_norm(d) for d in scope_dirs]

    graph = AuditGraph()
    root_paths = [str(Path(r).resolve()) for r in roots]
    graph.roots = list(root_paths)
    graph.scope_dir = scope_norms[0] if scope_norms else None

    def _node(path_str: str) -> ViAuditInfo:
        norm = _norm(path_str)
        node = graph.nodes.get(norm)
        if node is None:
            node = ViAuditInfo(
                path=str(Path(path_str).resolve()),
                name=Path(path_str).name,
                norm=norm,
                in_root_scope=not scope_norms or any(_is_under(norm, s) for s in scope_norms),
                opaque=is_packed_member(path_str),
            )
            graph.nodes[norm] = node
        return node

    queue: list[str] = []
    seen: set[str] = set()
    for root_path in root_paths:
        node = _node(root_path)
        node.is_root = True
        node.witness_root = node.path
        node.witness_chain = [node.path]
        if node.norm in seen:
            continue
        seen.add(node.norm)
        queue.append(node.path)

    if session_error is not None:
        graph.stopped_reason = f"会话级 COM 失败，停止后续扫描: {type(session_error).__name__}: {session_error}"
        for node in graph.nodes.values():
            node.skip_reason = SkipReason.NOT_SCANNED_STOPPED
        return graph

    scanned = 0
    while queue:
        current = queue.pop(0)
        node = graph.nodes[_norm(current)]
        if is_control_file(node.path):
            node.skip_reason = SkipReason.CONTROL_FILE
            node.notes.append("控件文件，未探测")
            continue
        if is_external_path(node.path, skip_norms):
            node.skip_reason = SkipReason.EXTERNAL_LIB
            node.notes.append("位于显式跳过目录，未探测")
            continue
        # 探测开关只约束"目标范围外发现的依赖"；用户显式指定的入口
        # （含位于安装目录内的目标，如 addons 工具包）始终是审计对象。
        if (
            not node.is_root
            and is_external_path(node.path, default_roots)
            and not probe_external
        ):
            node.skip_reason = SkipReason.EXTERNAL_LIB
            node.notes.append(
                "位于 NI 安装目录，未探测；vi.lib\\addons 与 user.lib 下的自装工具包"
                "可开启外部库探测评估"
            )
            continue
        if is_external_path(node.path, default_roots) and not is_probeable_external_install_path(
            node.path
        ):
            # NI 核心库：仍只读探测（模式可作为上下游可重入触发源——
            # 否则 pro_compare.vi 调用可重入的 A x Vector.vi 会漏判），
            # 但 core_lib 标记使其永不进修改候选表（analyze）。
            node.core_lib = True
            node.notes.append("位于 NI 核心库：只读探测用于上下游判定，不进修改候选")
        if scanned >= max_vis:
            node.skip_reason = SkipReason.NOT_SCANNED_LIMIT
            graph.stopped_reason = (
                f"达到 max_vis={max_vis} 扫描上限，剩余 {len(queue) + 1} 个 VI 未扫描"
            )
            continue

        node.probe_attempted = True
        scanned += 1
        if on_progress is not None:
            try:
                on_progress("scan", scanned, max_vis, f"探测 {node.name}")
            except Exception:
                pass
        try:
            info = client.probe_reentrancy(node.path)
        except Exception as exc:  # per-VI data gaps differ from invalid bindings
            if not (isinstance(exc, SESSION_ERRORS) or isinstance(exc, ExtractError) and not exc.session_valid):
                node.probe_error = f"{type(exc).__name__}: {exc}"
                node.notes.append("COM 探测失败；下游依赖不可知")
                continue
            node.probe_error = f"{type(exc).__name__}: {exc}"
            graph.stopped_reason = f"会话级 COM 失败，停止后续扫描: {type(exc).__name__}: {exc}"
            node.skip_reason = SkipReason.NOT_SCANNED_STOPPED
            node.probe_attempted = False
            for remaining_path in queue:
                remaining = graph.nodes.get(_norm(remaining_path))
                if remaining is not None and remaining.skip_reason == SkipReason.NONE:
                    remaining.skip_reason = SkipReason.NOT_SCANNED_STOPPED
            queue.clear()
            break

        node.qualified_name = info.get("qualified_name")
        node.vi_type = info.get("vi_type")
        node.exec_state = info.get("exec_state")
        node.is_reentrant = info.get("is_reentrant")
        node.reentrancy_type = info.get("reentrancy_type")
        node.mode = classify_mode(node.is_reentrant, node.reentrancy_type)
        node.callees = info.get("callees")
        node.callee_paths = info.get("callee_paths")
        node.callee_paths_error = info.get("callee_paths_error")
        node.property_errors = dict(info.get("property_errors") or {})

        children: list[str] = []
        if node.callee_paths is not None:
            children = list(node.callee_paths)
        else:
            node.notes.append("_CalleesPaths 读取失败，依赖不可遍历")

        if node.vi_type == VI_TYPE_POLYMORPHIC:
            node.notes.append("多态外壳，不作为普通执行 VI 候选")
            if children:
                node.poly_instances = list(children)
            elif node.callees:
                try:
                    ordered = _order_poly_instances(node.path, node.callees)
                except Exception as exc:  # noqa: BLE001 - 解析失败转人工
                    ordered = None
                    node.notes.append(f"多态实例表解析失败: {exc}")
                if ordered:
                    children = resolve_names_to_paths(node.path, ordered)
                    node.poly_instances = list(children)
                else:
                    node.notes.append("未能从文件实例表确定多态实例顺序/路径")

        for callee in children:
            callee = str(callee)
            if not callee:
                continue
            child_node = _node(callee)
            graph.edges.append((node.norm, child_node.norm))
            if node.path not in child_node.callers and node.path != child_node.path:
                child_node.callers.append(node.path)
            if child_node.witness_root is None:
                child_node.witness_root = node.witness_root or node.path
                child_node.witness_chain = list(node.witness_chain) + [child_node.path]
            if child_node.norm not in seen:
                seen.add(child_node.norm)
                queue.append(child_node.path)

    return graph


def _order_poly_instances(vi_path: str, callees: Sequence[str]) -> list[str] | None:
    """Instance names in ``selection=N`` order via the .vi binary table."""

    table = {leaf.casefold(): index for index, leaf in enumerate(instance_names(vi_path))}
    if not table:
        return None
    ranked: list[tuple[int, str]] = []
    for name in callees:
        index = table.get(str(name).split(":")[-1].casefold())
        if index is None:
            return None
        ranked.append((index, str(name)))
    return [name for _, name in sorted(ranked)]


# ---------------------------------------------------------------------------
# Analyze


def _witness_text(node: ViAuditInfo) -> str:
    if not node.witness_chain:
        return ""
    return " -> ".join(Path(p).name for p in node.witness_chain)


_REENTRANT_CONTEXT_MODES = (ReentrancyMode.SHARED_CLONE, ReentrancyMode.PREALLOCATED_CLONE)


def _reachable(start: str, adjacency: dict[str, set[str]]) -> set[str]:
    """Transitive closure over ``adjacency`` from ``start`` (excluding start)."""

    seen: set[str] = set()
    stack = [start]
    while stack:
        current = stack.pop()
        for nxt in adjacency.get(current, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def _context_hit_names(nodes: Iterable[ViAuditInfo]) -> str:
    names = sorted({node.name for node in nodes})
    shown = "、".join(names[:5])
    if len(names) > 5:
        shown += f" 等{len(names)}个"
    return shown


_GUID_INSTANCE_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\.vi$"
)


def _is_virtual_instance_path(path: str) -> bool:
    """LabVIEW 虚拟多态实例路径："xxx.vi\\{GUID}.vi"（GetVIReference 不可探测）。

    实测（Circuit_demo_x64）中 test.vi 的实例即此形态：COM 无法读取其属性，
    已单独进入 manual_review；不应再作为"未确认模式"阻塞上下文筛选，
    否则多态家族的根 VI 永远无法被筛除。
    """

    p = Path(path)
    return _GUID_INSTANCE_RE.match(p.name) is not None and p.parent.suffix.lower() == ".vi"


def _mode_uncertain(node: ViAuditInfo) -> bool:
    """True when the node's mode is unknown in a way that matters for filtering.

    未扫描（上限/会话停止）或已探测但模式未知的节点保守视为"不能确认非重入"；
    外部库与控件文件是预期内不探测的边界；
    GUID 虚拟实例路径物理不可探测（manual_review 已留痕），均不计入不确定性；
    多态外壳自身不执行、模式无意义（COM 常读出 UNKNOWN），实例 VI 独立探测
    判定——外壳不计入不确定性（2026-09-22 Debug_plot_warefrom 误保留修复），
    否则调用 Read Delimited Spreadsheet.vi 等核心多态外壳的候选被无谓保守保留。
    """

    if _is_virtual_instance_path(node.path):
        return False
    if node.skip_reason in (SkipReason.NOT_SCANNED_LIMIT, SkipReason.NOT_SCANNED_STOPPED):
        return True
    if node.vi_type == VI_TYPE_POLYMORPHIC:
        return False
    return node.probe_attempted and node.mode is ReentrancyMode.UNKNOWN


def _filter_by_reentrant_context(
    graph: AuditGraph, candidates: list[ViAuditInfo]
) -> tuple[list[ViAuditInfo], list[ViAuditInfo]]:
    """按"上下游是否存在可重入 VI"筛选候选（2026-09-21 需求）。

    保留：传递调用链（上游）或被调链（下游）中出现 SHARED_CLONE/PREALLOCATED_CLONE，
    或链上存在模式未确认节点（保守保留）。
    筛除：上下游均无任何可重入 VI 且无未确认节点 —— 认为不会被并发调用。
    """

    callees_of: dict[str, set[str]] = {}
    callers_of: dict[str, set[str]] = {}
    for caller, callee in graph.edges:
        callees_of.setdefault(caller, set()).add(callee)
        callers_of.setdefault(callee, set()).add(caller)

    kept: list[ViAuditInfo] = []
    dropped: list[ViAuditInfo] = []
    for node in candidates:
        upstream = _reachable(node.norm, callers_of)
        downstream = _reachable(node.norm, callees_of)
        up_hits = [
            graph.nodes[n]
            for n in sorted(upstream)
            if n in graph.nodes and graph.nodes[n].mode in _REENTRANT_CONTEXT_MODES
        ]
        down_hits = [
            graph.nodes[n]
            for n in sorted(downstream)
            if n in graph.nodes and graph.nodes[n].mode in _REENTRANT_CONTEXT_MODES
        ]
        if up_hits or down_hits:
            if up_hits:
                node.notes.append(f"上游可重入(传递): {_context_hit_names(up_hits)}")
            if down_hits:
                node.notes.append(f"下游可重入(传递): {_context_hit_names(down_hits)}")
            kept.append(node)
            continue
        uncertain = [
            n
            for n in sorted(upstream | downstream)
            if n in graph.nodes and _mode_uncertain(graph.nodes[n])
        ]
        if uncertain:
            node.notes.append(
                f"上下游含未确认模式的 VI {len(uncertain)} 个，保守保留（详见 manual_review）"
            )
            kept.append(node)
            continue
        node.notes.append("上下游均无可重入 VI，判定无需修改，已从候选筛除")
        dropped.append(node)
    kept.sort(key=lambda n: n.norm)
    dropped.sort(key=lambda n: n.norm)
    return kept, dropped


def analyze(graph: AuditGraph) -> tuple[list[ViAuditInfo], list[ManualReviewEntry]]:
    """Split probed nodes into candidates and manual-review entries.

    候选 = 已探测、未跳过、普通执行 VI（VIType=1）且模式为非重入/共享副本，
    且上下游（传递）存在可重入 VI（无重入关联者筛除，见 graph.filtered_candidates）。
    两表允许重叠：PREALLOCATED 不进候选，但 opaque/依赖未解析仍可进 manual_review。
    """

    candidates: list[ViAuditInfo] = []
    manual: list[ManualReviewEntry] = []
    external_callers_of: dict[str, set[str]] = {}
    for caller, callee in graph.edges:
        external_callers_of.setdefault(callee, set()).add(caller)
    for node in graph.nodes.values():
        reasons: list[str] = []
        if node.skip_reason == SkipReason.NOT_SCANNED_LIMIT:
            reasons.append("NOT_SCANNED_LIMIT")
        elif node.skip_reason == SkipReason.NOT_SCANNED_STOPPED:
            reasons.append("NOT_SCANNED_STOPPED")
        elif node.skip_reason == SkipReason.CONTROL_FILE:
            continue  # 预期内排除，无需人工复核
        elif node.skip_reason == SkipReason.EXTERNAL_LIB:
            # 2026-09-21 PES_Circuit_Trans：被可重入 VI 调用的外部库依赖不再静默消失，
            # 进 manual_review 留痕并给出处置建议；无重入上游的外部库依赖仍静默排除。
            upstream = _reachable(node.norm, external_callers_of)
            hits = [
                graph.nodes[n]
                for n in sorted(upstream)
                if n in graph.nodes and graph.nodes[n].mode in _REENTRANT_CONTEXT_MODES
            ]
            if not hits:
                continue
            node.notes.append(f"上游可重入(传递): {_context_hit_names(hits)}")
            reasons.append("EXTERNAL_LIB_REENTRANT_CONTEXT")

        if node.probe_attempted:
            if node.probe_error:
                reasons.append("PROBE_FAILED")
            if node.vi_type is None:
                reasons.append("VI_TYPE_UNKNOWN")
            elif node.vi_type not in (VI_TYPE_STANDARD, VI_TYPE_POLYMORPHIC):
                reasons.append("UNSUPPORTED_TYPE")
            if node.mode == ReentrancyMode.UNKNOWN and node.vi_type != VI_TYPE_POLYMORPHIC:
                # 多态外壳模式未知是预期（外壳不执行，实例独立判定），
                # 不是数据缺口——否则核心库多态（Read Delimited Spreadsheet 等）
                # 会让默认扫描恒为 PARTIAL。
                reasons.append("MODE_UNKNOWN")
            if node.vi_type == VI_TYPE_POLYMORPHIC and node.poly_instances is None and not (node.callee_paths or []):
                reasons.append("POLYMORPHIC_UNRESOLVED")
            if node.callee_paths is None:
                reasons.append("DEPENDENCY_READ_FAILED")
            elif node.callees is not None and len(node.callee_paths) < len(node.callees):
                reasons.append("DEPENDENCY_RESOLUTION_INCOMPLETE")
            if node.opaque and not (node.callee_paths or []):
                reasons.append("PACKED_OPAQUE")

            if (
                not reasons
                and node.vi_type == VI_TYPE_STANDARD
                and node.mode in (ReentrancyMode.NON_REENTRANT, ReentrancyMode.SHARED_CLONE)
                and not node.core_lib
            ):
                candidates.append(node)
                continue
            if not reasons:
                if not (
                    node.core_lib
                    and node.mode in (ReentrancyMode.NON_REENTRANT, ReentrancyMode.SHARED_CLONE)
                ):
                    # 已确认 PREALLOCATED 等干净节点：仅入 all_vis/JSON，无需复核。
                    continue
                # NI 核心库未设预分配且上游存在可重入 VI：不可自行修改，留痕供参考
                upstream = _reachable(node.norm, external_callers_of)
                hits = [
                    graph.nodes[n]
                    for n in sorted(upstream)
                    if n in graph.nodes and graph.nodes[n].mode in _REENTRANT_CONTEXT_MODES
                ]
                if not hits:
                    continue
                node.notes.append(f"上游可重入(传递): {_context_hit_names(hits)}")
                reasons.append("EXTERNAL_LIB_REENTRANT_CONTEXT")

        for reason in _rank_reasons(reasons):
            manual.append(
                ManualReviewEntry(
                    path=node.path,
                    name=node.name,
                    reason_code=reason,
                    mode=node.mode,
                    is_root=node.is_root,
                    witness_chain=list(node.witness_chain),
                    detail=_manual_detail(node, reason),
                )
            )
    candidates, dropped = _filter_by_reentrant_context(graph, candidates)
    graph.filtered_candidates = dropped
    candidates.sort(key=lambda n: n.norm)
    manual.sort(key=lambda e: (e.path.casefold(), e.reason_code))
    return candidates, manual


_REASON_ORDER = [
    "PROBE_FAILED",
    "NOT_SCANNED_STOPPED",
    "NOT_SCANNED_LIMIT",
    "DEPENDENCY_READ_FAILED",
    "POLYMORPHIC_UNRESOLVED",
    "PACKED_OPAQUE",
    "DEPENDENCY_RESOLUTION_INCOMPLETE",
    "VI_TYPE_UNKNOWN",
    "UNSUPPORTED_TYPE",
    "MODE_UNKNOWN",
    "EXTERNAL_LIB_REENTRANT_CONTEXT",
]


def _rank_reasons(reasons: list[str]) -> list[str]:
    present = set(reasons)
    ranked = [r for r in _REASON_ORDER if r in present]
    ranked.extend(sorted(present - set(ranked)))
    return ranked


def _manual_detail(node: ViAuditInfo, reason: str) -> str:
    parts: list[str] = [_REVIEW_REASONS.get(reason, reason)]
    if node.probe_error:
        parts.append(f"probe_error={node.probe_error}")
    if node.callee_paths_error:
        parts.append(f"_CalleesPaths error={node.callee_paths_error}")
    if node.property_errors:
        parts.append("属性读取失败: " + ", ".join(sorted(node.property_errors)))
    for note in node.notes:
        if note not in parts:
            parts.append(note)
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Reports

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")
_TRUNCATE_LIMIT = 1000
_TRUNCATE_SUFFIX = "…(已截断，完整内容见JSON)"


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    text = _ILLEGAL_XML_RE.sub("", text).strip()
    if len(text) > _TRUNCATE_LIMIT:
        text = text[:_TRUNCATE_LIMIT] + _TRUNCATE_SUFFIX
    return text


def _atomic_write(path: Path, writer: Callable[[Path], None]) -> None:
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:6]}")
    try:
        writer(tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_reports(result: AuditResult) -> None:
    """Write audit.xlsx and audit.json into ``result.output_dir``."""

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter
    except ImportError as exc:  # pragma: no cover - environment guard
        raise RuntimeError(
            "生成 Excel 报告需要 openpyxl：pip install \"openpyxl>=3.1,<4\""
        ) from exc

    workbook = Workbook()

    def _fill_sheet(sheet_name: str, description: str, headers: list[str], widths: list[int],
                    rows: list[list[Any]]) -> None:
        ws = workbook.create_sheet(sheet_name)
        ws["A1"] = description
        ws["A2"] = (
            f"生成时间: {result.generated_at} | 状态: {result.status}"
            + (f" | {result.stopped_reason}" if result.stopped_reason else "")
            + f" | 候选 {len(result.candidates)} 项"
            + f" | 上下文筛除 {len(result.graph.filtered_candidates)} 项"
            + f" | 人工复核 {len(result.manual_review)} 项"
            + " | 报告不是必须修改结论"
        )
        for col, header in enumerate(headers, start=1):
            cell = ws.cell(row=3, column=col, value=_cell(header))
            cell.font = Font(bold=True)
            cell.number_format = "@"
        for row_index, row in enumerate(rows, start=4):
            for col, value in enumerate(row, start=1):
                cell = ws.cell(row=row_index, column=col, value=_cell(value))
                cell.number_format = "@"
        ws.freeze_panes = "C4"
        last_col = get_column_letter(len(headers))
        ws.auto_filter.ref = f"A3:{last_col}3"
        for index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(index)].width = width
        ws.row_dimensions[1].height = 16

    candidate_rows = []
    for index, node in enumerate(result.candidates, start=1):
        candidate_rows.append([
            index,
            node.name,
            node.path,
            len(node.callers),
            _witness_text(node),
            "; ".join(node.notes),
        ])
    _fill_sheet(
        "needs_preallocated",
        "未设为预分配副本、且上下游（传递调用/被调链）存在可重入 VI 的候选"
        "（普通执行 VI；备注列标注触发关联，含“保守保留”字样者为链上存在未确认模式节点）。"
        "判定基于静态调用图，不保证修改后无功能影响。"
        "上下游均无可重入 VI 的候选已筛除（完整清单见 JSON filtered_no_reentrant_context）；"
        "IsReentrant/ReentrancyType 等原始值见 all_vis 表与 JSON。",
        ["序号", "VI名称", "绝对路径", "直连调用者数", "调用链(主vi→本VI)", "备注"],
        [6, 32, 70, 12, 60, 50],
        candidate_rows,
    )

    manual_rows = []
    for index, entry in enumerate(result.manual_review, start=1):
        manual_rows.append([
            index,
            entry.name,
            entry.path,
            entry.reason_code,
            _REVIEW_REASONS.get(entry.reason_code, entry.reason_code),
            _MODE_LABELS.get(entry.mode.value, entry.mode.value),
            "是" if entry.is_root else "否",
            " -> ".join(Path(p).name for p in entry.witness_chain),
            entry.detail,
        ])
    _fill_sheet(
        "manual_review",
        "需人工复核的条目：数据缺口或特殊类型，按 reason_code 区分；与候选表允许重叠。",
        ["序号", "VI名称", "绝对路径", "复核原因代码", "原因说明", "当前模式",
         "是否审计入口", "调用链(主vi→本VI)", "详情"],
        [6, 32, 70, 30, 40, 24, 10, 60, 80],
        manual_rows,
    )

    all_rows = []
    for index, node in enumerate(sorted(result.graph.nodes.values(), key=lambda n: n.norm), start=1):
        all_rows.append([
            index,
            node.name,
            node.path,
            "是" if node.in_root_scope else "否",
            "是" if node.is_root else "否",
            _SKIP_LABELS.get(node.skip_reason.value, node.skip_reason.value),
            "是" if node.opaque else "否",
            _MODE_LABELS.get(node.mode.value, node.mode.value) if node.probe_attempted else "",
            "true" if node.is_reentrant else ("false" if node.is_reentrant is False else ""),
            "" if node.reentrancy_type is None else node.reentrancy_type,
            "" if node.vi_type is None else node.vi_type,
            "" if node.exec_state is None else node.exec_state,
            node.qualified_name or "",
            "" if node.callee_paths is None else len(node.callee_paths),
            len(node.callers),
            node.probe_error or "",
            "; ".join(f"{k}: {v}" for k, v in sorted(node.property_errors.items())),
            _witness_text(node),
            "; ".join(node.notes),
        ])
    _fill_sheet(
        "all_vis",
        "本次审计发现的全部节点（含跳过/未扫描），完整原始数据见同名 JSON。",
        ["序号", "VI名称", "绝对路径", "目标目录内", "是否审计入口", "跳过原因",
         "打包库成员", "当前可重入模式", "IsReentrant", "ReentrancyType", "VIType",
         "ExecState", "LabVIEW限定名", "直连被调数", "直连调用者数", "探测错误",
         "属性读取失败", "调用链(主vi→本VI)", "备注"],
        [6, 32, 70, 10, 10, 24, 12, 24, 12, 14, 8, 10, 40, 12, 12, 50, 50, 60, 50],
        all_rows,
    )

    del workbook["Sheet"]
    workbook.active = 0

    _atomic_write(result.xlsx_path, workbook.save)
    _atomic_write(
        result.json_path,
        lambda target: write_output_text(target,
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        ),
    )


# ---------------------------------------------------------------------------
# Orchestration


def _default_output_root() -> Path:
    if getattr(sys, "frozen", False):
        # exe 相对路径：audit_* 报告子目录直接生成在 exe 所在目录，
        # 无需用户指定相对路径名称（不可写时用户可在界面/-o 改输出目录）。
        return Path(sys.executable).resolve().parent
    package_root = Path(__file__).resolve().parents[2]
    return package_root / "output" / "reentrancy_audit"


def _resolve_target(target: str | Path) -> tuple[Path, list[str]]:
    path = Path(target).expanduser().resolve()
    if not path.exists():
        raise ValueError(f"目标不存在: {path}")
    if path.is_file():
        if is_control_file(path):
            raise ValueError(f"目标是控件文件(.ctl/.ctt)，不是可审计的 VI: {path}")
        return path, [str(path)]
    roots = _discover_root_vis(path, _default_external_roots())
    if not roots:
        raise ValueError(f"目录内未找到可审计的 .vi 文件（打包库成员与控件不计为入口）: {path}")
    return path, roots


def run_audit(
    target: str | Path,
    *,
    output: str | Path | None = None,
    max_vis: int = DEFAULT_MAX_VIS,
    extra_skip_dirs: Sequence[str | Path] = (),
    probe_external: bool = True,
    client_factory: Callable[[], Any] | None = None,
    on_progress: Callable[[str, int, int, str], None] | None = None,
) -> AuditResult:
    """Run one read-only audit and write xlsx+json reports.

    Raises ValueError for unusable targets and ViAdvisorError for startup
    failures (bitness mismatch); session failures downgrade to PARTIAL.

    probe_external 默认 True（2026-09-22 需求）：依赖 VI 默认扫描，
    含 NI 安装目录（vi.lib 等）下的可达依赖——自装工具包（如 StarSim）
    由此进入正常判定流；不想要时传 False（CLI --no-probe-external）。
    """

    problem = labview_com_bitness_problem()
    if problem:
        raise ViAdvisorError(problem)

    target_path, roots = _resolve_target(target)
    scope_dirs = [str(target_path)] if target_path.is_dir() else [str(target_path.parent)]
    client = (client_factory or ViAdvisorClient)()
    try:
        labview_info: dict[str, Any] | None = None
        session_error = None
        try:
            labview_info = client.probe_application_info()
        except Exception as exc:
            if isinstance(exc, SESSION_ERRORS) or isinstance(exc, ExtractError) and not exc.session_valid:
                session_error = exc
                labview_info = {"labview_version": None, "application_directory": None,
                                "binding_error": exc.to_dict() if isinstance(exc, ExtractError) else str(exc)}
            # Optional header properties are data gaps, not binding failures.
        if on_progress is not None:
            try:
                on_progress("start", 0, len(roots), f"审计入口 {len(roots)} 个")
            except Exception:
                pass
        graph = collect(
            roots,
            client,
            max_vis=max_vis,
            skip_dirs=list(extra_skip_dirs),
            scope_dirs=scope_dirs,
            probe_external=probe_external,
            on_progress=on_progress,
            session_error=session_error,
        )
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不掩盖审计结果
            pass

    candidates, manual_review = analyze(graph)
    stopped = graph.stopped_reason
    data_gap = any(entry.reason_code in _DATA_GAP_REASONS for entry in manual_review)
    status = "PARTIAL" if (stopped or data_gap) else "OK"

    out_root = Path(output).expanduser().resolve() if output else _default_output_root()
    out_dir = out_root / f"audit_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    xlsx_path = out_dir / "reentrancy_audit.xlsx"
    json_path = out_dir / "reentrancy_audit.json"

    result = AuditResult(
        status=status,
        stopped_reason=stopped,
        target=str(target_path),
        output_dir=out_dir,
        xlsx_path=xlsx_path,
        json_path=json_path,
        graph=graph,
        candidates=candidates,
        manual_review=manual_review,
        labview_info=labview_info,
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        probe_external=probe_external,
    )
    write_reports(result)
    return result
