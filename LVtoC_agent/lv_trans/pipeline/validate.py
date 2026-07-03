"""Step 1.10 — syntax validation for generated Python."""

from __future__ import annotations

import py_compile
from pathlib import Path
from typing import Any


def validate_python_file(path: Path) -> dict[str, Any]:
    path = path.resolve()
    if not path.is_file():
        return {"syntax_ok": False, "error": f"missing file: {path}"}
    try:
        py_compile.compile(str(path), doraise=True)
        return {"syntax_ok": True, "path": str(path)}
    except py_compile.PyCompileError as exc:
        return {"syntax_ok": False, "path": str(path), "error": str(exc)}


def validate_python_source(source: str, *, label: str = "<generated>") -> dict[str, Any]:
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(source)
        tmp = Path(f.name)
    try:
        result = validate_python_file(tmp)
        result["label"] = label
        return result
    finally:
        tmp.unlink(missing_ok=True)
