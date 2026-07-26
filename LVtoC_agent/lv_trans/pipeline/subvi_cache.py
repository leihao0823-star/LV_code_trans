"""子VI签名缓存（指南 §4 步骤1.3 / §5 步骤2.4）。

硬规则：调用 get_subvi_info 前必须先查 SDK；命中则零工具调用。
``fetch_fn`` 可选——fixture/离线模式只返回 pending，不访问 LabVIEW。
缺失磁盘路径时，从调用点推断占位签名，避免 soft ``subvi_signatures`` 误伤。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from ..ast.models import OpKind, VI_AST
from ..sdk.library import ParamSignature, SDKLibrary, SubVISignature
from ..semantic import SemanticAnalyzer

_SUBVI_ARGS_RE = re.compile(
    r"vibridge\.subvi\(\s*(?:BASE_PATH\s*\+\s*)?r?[\"'][^\"']+[\"']\s*,?(.*)\)\s*(?:\[[^\]]*\])?\s*$",
    re.I | re.DOTALL,
)


def ensure_subvi_signatures(
    ast: VI_AST,
    sdk: SDKLibrary,
    *,
    fetch_fn: Callable[[str], str] | None = None,
    max_fetch_failures: int = 3,
) -> list[str]:
    """
    Fill ``sdk.subvi_signatures`` for AST dependencies not yet cached.

    Returns paths still missing after optional fetch (caller may log or defer).
    Skips COM fetch when the .vi path is missing on disk, and stops further
    fetches after ``max_fetch_failures`` consecutive empty/error results so a
    broken LabVIEW session cannot stall a whole batch (90s × N deps).

    Missing-on-disk callees get a call-site–inferred placeholder signature so
    verify_params does not soft-fail the whole VI for an absent library file.
    """
    analyzer = SemanticAnalyzer()
    pending: list[str] = []
    consecutive_fail = 0
    fetch_disabled = False
    for dep in ast.subvi_dependencies:
        if sdk.get_subvi_signature(dep) is not None:
            continue
        dep_path = Path(dep)
        missing_on_disk = dep in ("D:/x.vi", "D:\\x.vi") or (
            dep_path.suffix.lower() == ".vi" and not dep_path.is_file()
        )
        # Missing path or offline (no fetch_fn): infer from call site, never COM.
        if missing_on_disk or fetch_fn is None:
            sig = _infer_signature_from_ast(ast, dep)
            if sig is not None:
                sdk.subvi_signatures[dep] = sig
            else:
                pending.append(dep)
            continue
        if not fetch_disabled:
            try:
                info = fetch_fn(dep)
            except Exception:
                info = ""
            if info.strip():
                sig = analyzer.parse_subvi_signature(dep, info)
                sdk.subvi_signatures[dep] = sig
                consecutive_fail = 0
                continue
            consecutive_fail += 1
            if consecutive_fail >= max_fetch_failures:
                fetch_disabled = True
            # COM empty — still try call-site inference before soft-failing.
            sig = _infer_signature_from_ast(ast, dep)
            if sig is not None:
                sdk.subvi_signatures[dep] = sig
                continue
        pending.append(dep)
    return pending


def _infer_signature_from_ast(ast: VI_AST, callee: str) -> SubVISignature | None:
    """Build a placeholder SubVISignature from the first matching SUBVI_CALL."""
    stem = Path(callee).stem.lower()
    for op in ast.operations:
        if op.op_kind != OpKind.SUBVI_CALL:
            continue
        path = op.attrs.get("callee_path", "")
        if path != callee and Path(path).stem.lower() != stem:
            continue
        return infer_signature_from_call(callee, list(op.result_vars), op.source_line or "")
    return None


def infer_signature_from_call(
    callee: str,
    result_vars: list[str],
    source_line: str,
) -> SubVISignature:
    """Infer params/returns from ``a,b=vibridge.subvi(r'path', x, y)`` text."""
    args_blob = ""
    m = _SUBVI_ARGS_RE.search((source_line or "").strip())
    if m:
        args_blob = (m.group(1) or "").strip().rstrip(",")
    params = [
        ParamSignature(name=n, label=n, type_name="ANY")
        for n in _split_call_args(args_blob)
    ]
    returns = [
        ParamSignature(name=n, label=n, type_name="ANY", is_indicator=True)
        for n in (result_vars or [])
    ]
    return SubVISignature(
        path=callee,
        description="inferred_from_call_site",
        params=params,
        returns=returns,
    )


def _split_call_args(args_blob: str) -> list[str]:
    if not args_blob.strip():
        return []
    parts: list[str] = []
    depth = 0
    in_str: str | None = None
    start = 0
    s = args_blob
    i = 0
    while i < len(s):
        ch = s[i]
        if in_str:
            if ch == "\\" and i + 1 < len(s):
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(s[start:i].strip())
            start = i + 1
        i += 1
    tail = s[start:].strip()
    if tail:
        parts.append(tail)
    names: list[str] = []
    for idx, part in enumerate(parts):
        if re.fullmatch(r"[A-Za-z_]\w*", part or ""):
            names.append(part)
        else:
            names.append(f"arg_{idx}")
    return names


def register_subvi_from_info(sdk: SDKLibrary, path: str, subvi_info: str) -> None:
    """Parse one get_subvi_info blob into SDK (no-op on empty text)."""
    if not subvi_info.strip():
        return
    sig = SemanticAnalyzer.parse_subvi_signature(path, subvi_info)
    # Resolve-key matches add_converted_vi so codegen param order can overwrite COM order.
    p = Path(path)
    key = str(p.resolve()).lower() if p.suffix.lower() == ".vi" and p.is_file() else path
    sdk.subvi_signatures[key] = sig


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
    analyzer = SemanticAnalyzer()
    pending: list[str] = []
    seen: set[str] = set()
    for path in library_paths:
        key = str(Path(path)).lower()
        if key in seen:
            continue
        seen.add(key)
        if sdk.get_subvi_signature(path) is not None:
            continue
        if fetch_fn is None:
            pending.append(path)
            continue
        try:
            info = fetch_fn(path)
        except Exception:
            info = ""
        if info.strip():
            sdk.subvi_signatures[path] = analyzer.parse_subvi_signature(path, info)
        else:
            pending.append(path)
    return pending
