"""Call Graph pipeline — dependency edges from get_subvi_info (no interface/types)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from .discovery import ViIndex
from ..registry.hashing import sha256_text


@dataclass
class CallGraph:
    """仅含被调用 .vi 路径字符串，不含接口/类型信息。"""

    callee_paths: list[str] = field(default_factory=list)
    raw: str = ""

    @property
    def graph_hash(self) -> str:
        """依赖集合哈希；用于判定调用关系是否变化。"""
        return sha256_text("\n".join(sorted(self.callee_paths)) or self.raw)


def parse_call_graph(subvi_info: str) -> CallGraph:
    """Extract only callee .vi references from get_subvi_info output."""
    text = subvi_info or ""
    return CallGraph(callee_paths=_extract_vi_paths(text), raw=text)


def resolve_callees(graph: CallGraph, index: ViIndex, self_path: Path | None = None) -> list[Path]:
    """将原始路径解析为索引内 Path，排除自引用并去重。"""
    self_key = str(self_path.resolve()).lower() if self_path else None
    resolved: dict[str, Path] = {}

    for raw in graph.callee_paths:
        p = _resolve_one(raw, index)
        if p is None:
            continue
        key = str(p).lower()
        if key != self_key:
            resolved[key] = p
    return list(resolved.values())


def _resolve_one(raw: str, index: ViIndex) -> Path | None:
    """绝对路径优先；否则按路径片段 / stem 在索引中查找。"""
    raw = raw.strip().strip("'\"")
    candidate = Path(raw)
    if candidate.suffix.lower() == ".vi":
        if candidate.is_file():
            return candidate.resolve()
        hit = index.resolve_path_string(raw)
        if hit:
            return hit
        if candidate.is_absolute() or PureWindowsPath(raw).is_absolute():
            return None
    return index.resolve_by_name(Path(raw).stem)


def _extract_vi_paths(text: str) -> list[str]:
    """从中英混排的 get_subvi_info 文本中抠出 .vi 引用。"""
    paths: list[str] = []
    patterns = [
        r"['\"]([^'\"]+\.vi)['\"]",
        r"(?:SubVI|子VI|调用|Call|Reference)\s*[:：]\s*([^\s'\"]+\.vi)",
        # 绝对路径容忍空格（Download model\Mapping Trans\…）：习语与
        # desktop_tools._BARE_VI_PATH_RE 一致——惰性量词 + 右边界断言，
        # 线性无回溯爆炸，且不会把 .vix 之类后缀误当 .vi。
        r"""(?<![\w])([A-Za-z]:[\\/][^\r\n<>|"?*`]*?\.vi)(?=$|[^A-Za-z0-9_.\\/])""",
    ]
    seen: set[str] = set()
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            p = m.group(1).replace("\\", "/")
            if p.lower() not in seen:
                seen.add(p.lower())
                paths.append(p)
    return paths


_PURE_CALL_GRAPH = parse_call_graph
_PURE_CALL_GRAPH_PATHS = _extract_vi_paths

_PURE_FACT_TYPES = (CallGraph,)

from ..common.native_snapshot import capture_native_namespace as _capture_fact_native

_PURE_FACT_NATIVE = _capture_fact_native(globals())
