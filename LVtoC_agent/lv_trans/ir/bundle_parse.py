"""Parse NamedBundle field maps and fold diagram constants in values."""

from __future__ import annotations

import ast as py_ast
import re

_KEY_RE = re.compile(r"""["']([^"']+)["']\s*:""")
_DIAGRAM_CONST_START_RE = re.compile(
    r"(?:main_diagram|diagram_\d+)\.(?:RingConstant|NumericConstant|Constant)\(",
    re.I,
)


def fold_diagram_constants(expr: str) -> str:
    """Replace inline ``main_diagram.RingConstant(..., value=N, ...).t`` with ``N``."""
    if not expr or "Constant(" not in expr:
        return expr
    out = expr
    guard = 0
    while guard < 8:
        guard += 1
        m = _DIAGRAM_CONST_START_RE.search(out)
        if not m:
            break
        open_paren = m.end() - 1
        close = _matching_paren(out, open_paren)
        if close is None:
            break
        end = close + 1
        if end < len(out) and out[end : end + 2] == ".t":
            end += 2
        args = out[open_paren + 1 : close]
        vm = re.search(r"\bvalue\s*=\s*([^,]+)", args)
        replacement = vm.group(1).strip() if vm else "None"
        out = out[: m.start()] + replacement + out[end:]
    return out


def parse_bundle_fields(inner: str) -> dict[str, str]:
    """Parse ``{"K": expr}``; values may contain nested calls with commas."""
    if not (inner or "").strip():
        return {}
    try:
        parsed = py_ast.literal_eval("{" + inner + "}")
        if isinstance(parsed, dict):
            return {str(k): fold_diagram_constants(str(v)) for k, v in parsed.items()}
    except (SyntaxError, ValueError):
        pass

    fields: dict[str, str] = {}
    for m in _KEY_RE.finditer(inner):
        key = m.group(1)
        val, _ = _read_value(inner, m.end())
        if val:
            fields[key] = fold_diagram_constants(val.strip())
    return fields


def _matching_paren(s: str, open_idx: int) -> int | None:
    depth = 0
    in_str: str | None = None
    i = open_idx
    while i < len(s):
        c = s[i]
        if in_str:
            if c == "\\" and i + 1 < len(s):
                i += 2
                continue
            if c == in_str:
                in_str = None
            i += 1
            continue
        if c in "\"'":
            in_str = c
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _read_value(s: str, start: int) -> tuple[str, int]:
    depth_paren = depth_brack = depth_brace = 0
    in_str: str | None = None
    i = start
    while i < len(s):
        c = s[i]
        if in_str:
            if c == "\\" and i + 1 < len(s):
                i += 2
                continue
            if c == in_str:
                in_str = None
            i += 1
            continue
        if c in "\"'":
            in_str = c
            i += 1
            continue
        if c == "(":
            depth_paren += 1
        elif c == ")":
            depth_paren = max(0, depth_paren - 1)
        elif c == "[":
            depth_brack += 1
        elif c == "]":
            depth_brack = max(0, depth_brack - 1)
        elif c == "{":
            depth_brace += 1
        elif c == "}":
            if depth_paren == depth_brack == depth_brace == 0:
                return s[start:i].strip(), i
            depth_brace = max(0, depth_brace - 1)
        elif c == "," and depth_paren == depth_brack == depth_brace == 0:
            return s[start:i].strip(), i
        i += 1
    return s[start:].strip(), len(s)


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
