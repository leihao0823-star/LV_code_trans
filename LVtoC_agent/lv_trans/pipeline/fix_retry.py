"""运行错误自动修复（指南 §7.2–7.4）。

只改生成源码并重跑，不回写 IR；无法匹配的错误返回 None 交人工。
"""

from __future__ import annotations

import re
from typing import Any


def try_auto_fix(source: str, run_result: dict[str, Any]) -> str | None:
    """
    Apply one rule-based patch from stderr/stdout keywords.

    Returns patched source, or None if no rule matched (caller stops retry).
    """
    combined = (run_result.get("stderr") or "") + (run_result.get("stdout") or "")

    # Generated modules live under vi_modules/; sdk/ is the project root sibling.
    if "No module named 'sdk'" in combined or "ModuleNotFoundError: No module named 'sdk'" in combined:
        if "import sys" not in source:
            header = (
                "import sys\n"
                "from pathlib import Path\n"
                "_root = Path(__file__).resolve().parents[1]\n"
                "if str(_root) not in sys.path:\n"
                "    sys.path.insert(0, str(_root))\n\n"
            )
            return header + source
        return None

    if "cannot import name" in combined:
        m = re.search(r"cannot import name '([^']+)'", combined)
        if m:
            missing = m.group(1)
            if missing in source and f"def {missing}" not in source:
                stub = f"\n\ndef {missing}(*args, **kwargs):\n    raise NotImplementedError('auto-stub for {missing}')\n"
                return source + stub
        return None

    if "generic types must be types" in combined or "unexpected keyword argument" in combined:
        return _fix_dataclass_field_names(source)

    if re.search(r"\bter_[0-9A-Fa-f]+\b", source):
        return _rename_ter_vars(source)

    return None


def _fix_dataclass_field_names(source: str) -> str | None:
    """Field name == type name breaks typing generics (guide §7.2)."""
    changed = False
    lines = source.splitlines()
    out: list[str] = []
    in_dataclass = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("@dataclass"):
            in_dataclass = True
            out.append(line)
            continue
        if in_dataclass and stripped.startswith("class "):
            in_dataclass = True
            out.append(line)
            continue
        if in_dataclass and stripped and not stripped.startswith("#") and ":" in stripped:
            m = re.match(r"(\s*)(\w+)\s*:\s*(\w+)", line)
            if m and m.group(2) == m.group(3):
                indent, name, typ = m.group(1), m.group(2), m.group(3)
                out.append(f"{indent}{name}_field: {typ} = None")
                changed = True
                continue
        if in_dataclass and stripped == "":
            in_dataclass = False
        out.append(line)
    return "\n".join(out) + ("\n" if source.endswith("\n") else "") if changed else None


def _rename_ter_vars(source: str) -> str | None:
    """Last-resort rename when semantic naming left ter_* in output."""
    names = sorted(set(re.findall(r"\bter_[0-9A-Fa-f]+\b", source)), key=len, reverse=True)
    if not names:
        return None
    patched = source
    for i, name in enumerate(names):
        patched = re.sub(rf"\b{re.escape(name)}\b", f"wire_{i + 1}", patched)
    return patched
