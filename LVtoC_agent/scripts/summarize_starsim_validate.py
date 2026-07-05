#!/usr/bin/env python3
"""Summarize StarSimFPGA Trans validation run under output/starsim_validate/."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "output" / "starsim_validate" / "m2_trans"


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    report_path = out_dir / "reports" / "batch_report.json"
    if not report_path.is_file():
        print(f"missing {report_path}", file=sys.stderr)
        return 1

    report = json.loads(report_path.read_text(encoding="utf-8"))
    pseudo_dir = out_dir / ".lv_trans" / "pseudo"
    quality_dir = out_dir / ".lv_trans" / "quality"
    py_dir = out_dir / "python"

    status = Counter(i["status"] for i in report["items"])
    failed = [i["vi_name"] for i in report["items"] if i["status"] == "FAILED"]
    success = [i["vi_name"] for i in report["items"] if i["status"] == "SUCCESS"]
    degraded = [
        {"name": i["vi_name"], "message": i.get("message", "")}
        for i in report["items"]
        if i["status"] == "DEGRADED"
    ]

    pseudo_count = len(list(pseudo_dir.glob("*.extract.json"))) if pseudo_dir.is_dir() else 0
    py_files = list(py_dir.glob("*.py")) if py_dir.is_dir() else []

    syntax_fail: list[dict[str, str]] = []
    residual: list[str] = []
    for py in sorted(py_files):
        src = py.read_text(encoding="utf-8", errors="replace")
        try:
            compile(src, py.name, "exec")
        except SyntaxError as exc:
            syntax_fail.append({"file": py.name, "error": str(exc)})
        if re.search(r"\bter_[0-9A-Fa-f]+\b", src) or re.search(r"ctl_\w+\.t\b", src):
            residual.append(py.name)

    unlowered = Counter()
    if quality_dir.is_dir():
        for qf in quality_dir.glob("*.quality_report.json"):
            q = json.loads(qf.read_text(encoding="utf-8"))
            for u in q.get("unsupported", []) or []:
                kind = u.get("kind", "?")
                detail = u.get("detail") or u.get("source_line", "")[:120]
                if kind == "UnresolvedCall":
                    m = re.search(r'subvi\(r"([^"]+)"', detail)
                    key = m.group(1).split("/")[-1] if m else detail[:60]
                else:
                    key = f"{kind}:{detail[:50]}"
                unlowered[key] += 1

    summary = {
        "root": report.get("root"),
        "total": report.get("total"),
        "status": dict(status),
        "success_vi": success,
        "failed_vi": failed,
        "degraded_count": len(degraded),
        "pseudo_cached": pseudo_count,
        "python_modules": len(py_files),
        "syntax_errors": len(syntax_fail),
        "ter_ctl_residual_files": sorted(set(residual)),
        "top_unlowered": [{"item": k, "count": c} for k, c in unlowered.most_common(20)],
        "degraded_by_unlowered": sorted(
            degraded,
            key=lambda x: int(re.search(r"unlowered \((\d+)\)", x["message"] or "").group(1))
            if re.search(r"unlowered \((\d+)\)", x["message"] or "")
            else 0,
            reverse=True,
        )[:15],
    }

    dest = out_dir.parent / "validation_summary.json"
    dest.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\nWrote {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
