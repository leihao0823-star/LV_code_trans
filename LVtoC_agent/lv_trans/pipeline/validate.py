"""步骤 1.10–1.11 — 语法 / exec 运行 / 规则结果清单。

exec 始终 ``python -X utf8``（指南 §2.5，避免 Windows GBK）。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any


def validate_python_file(path: Path) -> dict[str, Any]:
    try:
        path = path.resolve()
        source = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        return {
            "syntax_ok": False,
            "path": str(path),
            "error": "{}: {}".format(type(exc).__name__, exc),
            "error_kind": (
                "missing_file" if isinstance(exc, FileNotFoundError)
                else "decode" if isinstance(exc, UnicodeError) else "io"
            ),
        }
    result = validate_python_source(source, label=str(path))
    result["path"] = str(path)
    return result


def validate_python_source(source: str, *, label: str = "<generated>") -> dict[str, Any]:
    """Check compilation without executing code or writing bytecode/cache files."""
    try:
        compile(source, label, "exec", dont_inherit=True)
        return {"syntax_ok": True, "label": label}
    except (SyntaxError, ValueError, TypeError) as exc:
        result: dict[str, Any] = {
            "syntax_ok": False,
            "label": label,
            "error": "{}: {}".format(type(exc).__name__, exc),
            "error_kind": "syntax",
        }
        if isinstance(exc, SyntaxError):
            result.update(line=exc.lineno, offset=exc.offset, text=(exc.text or "")[:500])
        return result


def exec_python_file(
    path: Path,
    *,
    working_directory: Path | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Guide §2.5 — run generated module with ``python -X utf8``."""
    path = path.resolve()
    if not path.is_file():
        return {"run_ok": False, "exit_code": -1, "error": f"missing file: {path}"}

    cwd = (working_directory or path.parent).resolve()
    try:
        rel = path.relative_to(cwd)
    except ValueError:
        cwd = path.parent
        rel = path.name

    cmd = [sys.executable, "-X", "utf8", str(rel)]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "run_ok": False,
            "exit_code": -1,
            "error": f"timeout after {timeout}s",
            "cmd": " ".join(cmd),
            "cwd": str(cwd),
        }
    except OSError as exc:
        return {"run_ok": False, "exit_code": -1, "error": str(exc)}

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    combined = stdout + stderr
    has_traceback = "Traceback" in combined or "Error" in combined or "Exception" in combined
    run_ok = proc.returncode == 0 and not has_traceback
    return {
        "run_ok": run_ok,
        "exit_code": proc.returncode,
        "stdout": stdout[-4000:],
        "stderr": stderr[-2000:],
        "cmd": " ".join(cmd),
        "cwd": str(cwd),
    }


def validate_conversion_result(
    *,
    source: str,
    vi_name: str,
    input_control_count: int = 0,
    output_control_count: int = 0,
    subvi_checks: list[dict[str, Any]] | None = None,
    run_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Guide §4.2 step 1.11 — rule-based result checklist (AI hook optional)."""
    checks: list[dict[str, Any]] = []
    ter_left, ctl_left, honest_stub, none_index = _source_rule_facts(source)
    checks.append({"item": "no_ter_residual", "ok": not ter_left})
    checks.append({"item": "no_ctl_terminal_residual", "ok": not ctl_left})

    unresolved = [c for c in (subvi_checks or []) if c.get("status") in ("no_signature", "manual")]
    checks.append({"item": "subvi_signatures", "ok": len(unresolved) == 0, "pending": len(unresolved)})

    # Whole-body honest stub (state_machine / heavy unlowered) must not look like success.
    checks.append({"item": "no_honest_stub", "ok": not honest_stub})

    # ``None[i]`` from unavailable subscript substitution — invalid at runtime.
    checks.append({"item": "no_none_subscript", "ok": not none_index})

    if run_result is not None:
        checks.append({"item": "runtime", "ok": run_result.get("run_ok", False)})

    all_ok = all(c["ok"] for c in checks)
    return {
        "result_ok": all_ok,
        "checks": checks,
        "vi_name": vi_name,
        "input_controls": input_control_count,
        "output_controls": output_control_count,
    }


def _compute_source_rules(source):
    return tuple(bool(re.search(pattern, source)) for pattern in (
        r"\bter_[0-9A-Fa-f]+\b", r"\bctl_\w+\.t\b",
        r"""raise\s+NotImplementedError\(\s*['\"]UNLOWERED:""", r"\bNone\s*\[",
    ))


def _source_rule_facts(source):
    from ..application.materials import _PRODUCER_ROOT
    root = getattr(_PRODUCER_ROOT, 'current', None)
    if root is None or root[1] is None or type(source) is not str:
        return _compute_source_rules(source)
    pool, session = root
    def native():
        return (_compute_source_rules is _RULE_COMPUTE and _RULE_COMPUTE.__code__ is _RULE_CODE
                and all(getattr(re, name) is value and getattr(value, '__code__', None) is code
                        and getattr(value, '__defaults__', None) is defaults
                        and tuple((getattr(value, '__kwdefaults__', None) or {}).items()) == keywords
                        for name, value, code, defaults, keywords in _REGEX_BINDINGS))
    return pool._get(session.context, 'validation-static-source-rules-v1', source,
        lambda: _compute_source_rules(source), native=native, shared=True)


_RULE_COMPUTE = _compute_source_rules
_RULE_CODE = _RULE_COMPUTE.__code__
_REGEX_BINDINGS = tuple((name, getattr(re, name), getattr(getattr(re, name), '__code__', None),
                        getattr(getattr(re, name), '__defaults__', None),
                        tuple((getattr(getattr(re, name), '__kwdefaults__', None) or {}).items()))
                        for name in ('search', '_compile'))
