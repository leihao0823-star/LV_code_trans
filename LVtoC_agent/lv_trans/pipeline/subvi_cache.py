"""子VI签名缓存（指南 §4 步骤1.3 / §5 步骤2.4）。

硬规则：调用 get_subvi_info 前必须先查 SDK；命中则零工具调用。
``fetch_fn`` 可选——fixture/离线模式只返回 pending，不访问 LabVIEW。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..ast.models import VI_AST
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer


def ensure_subvi_signatures(
    ast: VI_AST,
    sdk: SDKLibrary,
    *,
    fetch_fn: Callable[[str], str] | None = None,
) -> list[str]:
    """
    Fill ``sdk.subvi_signatures`` for AST dependencies not yet cached.

    Returns paths still missing after optional fetch (caller may log or defer).
    """
    analyzer = SemanticAnalyzer()
    pending: list[str] = []
    for dep in ast.subvi_dependencies:
        if sdk.get_subvi_signature(dep) is not None:
            continue
        if fetch_fn is not None:
            try:
                info = fetch_fn(dep)
            except Exception:
                info = ""
            if info.strip():
                sig = analyzer.parse_subvi_signature(dep, info)
                sdk.subvi_signatures[dep] = sig
                continue
        pending.append(dep)
    return pending


def register_subvi_from_info(sdk: SDKLibrary, path: str, subvi_info: str) -> None:
    """Parse one get_subvi_info blob into SDK (no-op on empty text)."""
    if not subvi_info.strip():
        return
    sig = SemanticAnalyzer.parse_subvi_signature(path, subvi_info)
    sdk.subvi_signatures[path] = sig


def ensure_library_signatures(
    library_paths: list[str],
    sdk: SDKLibrary,
    *,
    fetch_fn: Callable[[str], str] | None = None,
) -> list[str]:
    """
    Step 2.4 — preload library VI connector panes (project-external only).

    Dedupes by path key; returns still-missing paths when fetch is absent
    or LabVIEW returns empty (e.g. display-only VIs).
    """
    pending: list[str] = []
    analyzer = SemanticAnalyzer()
    seen: set[str] = set()
    for path in library_paths:
        key = str(Path(path)).lower()
        if key in seen:
            continue
        seen.add(key)
        if sdk.get_subvi_signature(path) is not None:
            continue
        if fetch_fn is not None:
            try:
                info = fetch_fn(path)
            except Exception:
                info = ""
            if info.strip():
                sdk.subvi_signatures[path] = analyzer.parse_subvi_signature(path, info)
                continue
        pending.append(path)
    return pending
