#!/usr/bin/env python3
"""Summarize m2_ai topology-only run (vi_modules + failures)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "output" / "starsim_validate" / "m2_ai"


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    vi_dir = out / "vi_modules"
    pseudo_dir = out / ".lv_trans" / "pseudo"

    modules = list(vi_dir.glob("*.py")) if vi_dir.is_dir() else []
    syntax_fail: list[str] = []
    ctl_fail: list[str] = []
    not_impl: list[str] = []
    for py in modules:
        src = py.read_text(encoding="utf-8", errors="replace")
        try:
            compile(src, py.name, "exec")
        except SyntaxError:
            syntax_fail.append(py.name)
        if re.search(r"ctl_\w+\.t", src):
            ctl_fail.append(py.name)
        if "NotImplementedError" in src:
            not_impl.append(py.name)

    empty_pseudo: list[str] = []
    ok_pseudo = 0
    if pseudo_dir.is_dir():
        for f in pseudo_dir.glob("*.extract.json"):
            d = json.loads(f.read_text(encoding="utf-8"))
            if (d.get("pseudo") or "").strip():
                ok_pseudo += 1
            else:
                empty_pseudo.append(f.stem)

    topo = {}
    tp = out / "reports" / "topology_only.json"
    if tp.is_file():
        topo = json.loads(tp.read_text(encoding="utf-8"))

    failed_lines: dict[str, str] = {}
    err_path = out / "errors.txt"
    if err_path.is_file():
        for line in err_path.read_text(encoding="utf-8").splitlines():
            if "\t" in line:
                p, r = line.split("\t", 1)
                failed_lines[p] = r

    summary = {
        "output": str(out),
        "vi_modules": len(modules),
        "pseudo_ok": ok_pseudo,
        "pseudo_empty": len(empty_pseudo),
        "empty_pseudo_vi": empty_pseudo,
        "syntax_errors": syntax_fail,
        "ctl_residual": ctl_fail,
        "not_implemented_stub": len(not_impl),
        "topology_report": topo,
        "failed_count": len(failed_lines),
        "failed_sample": dict(list(failed_lines.items())[:8]),
    }
    dest = out.parent / "m2_ai_summary.json"
    dest.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
