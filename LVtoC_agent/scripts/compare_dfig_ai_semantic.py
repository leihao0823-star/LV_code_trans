"""Compare rule-only vs AI semantic for StarSim DFIG VI."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.ai.client import AiClient
from lv_trans.ai.semantic_adapter import make_ai_semantic_fn
from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.compat.normalizer import normalize_advisor_output
from lv_trans.compat.raw_parser import AdvisorSource, RawAdvisorOutput
from lv_trans.ir.builder import build_ir
from lv_trans.semantic.document import build_semantic_document, save_semantic_json
from lv_trans.semantic.merge import apply_semantic_to_ir
from lv_trans.types.naming import vi_to_module_name

OUT = (ROOT / "output" / "dfig_ai_compare").resolve()
OUT_PYTHON = OUT / "python"
OUT_REPORTS = OUT / "reports"
_DFIG_STEM = "StarSim FPGA AC Machine Para To DFIG Para"


def _ensure_out_dirs() -> tuple[Path, Path]:
    OUT_PYTHON.mkdir(parents=True, exist_ok=True)
    OUT_REPORTS.mkdir(parents=True, exist_ok=True)
    return OUT_PYTHON, OUT_REPORTS


def _write_text(path: Path, content: str) -> Path:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _find_extract_json() -> Path | None:
    candidates = [
        ROOT / "output/starsim_trans_v3/.lv_trans/pseudo" / f"{_DFIG_STEM}.extract.json",
        ROOT / "output/starsim_trans_v4/.lv_trans/pseudo" / f"{_DFIG_STEM}.extract.json",
        ROOT / "output/.lv_trans/pseudo" / f"{_DFIG_STEM}.extract.json",
    ]
    for path in candidates:
        if path.is_file():
            return path
    out_root = ROOT / "output"
    if out_root.is_dir():
        for path in sorted(out_root.rglob(f"{_DFIG_STEM}.extract.json")):
            return path
    return None


def _load_internal():
    extract = _find_extract_json()
    if extract is not None:
        data = json.loads(extract.read_text(encoding="utf-8"))
        raw = RawAdvisorOutput(
            vi_path=data["vi_path"],
            vi_name=Path(data["vi_path"]).stem,
            pseudo=data["pseudo"],
            subvi_info=data["subvi_info"],
            source=AdvisorSource.AI_AGENT,
        )
        return normalize_advisor_output(raw)

    from tests.test_dfig_inverse_matrix import DFIG_PSEUDO, DFIG_SUBVI

    vi_path = ROOT.parent / "Source_code/StarSimFPGA/Trans" / f"{_DFIG_STEM}.vi"
    raw = RawAdvisorOutput(
        vi_path=str(vi_path),
        vi_name=_DFIG_STEM,
        pseudo=DFIG_PSEUDO,
        subvi_info=DFIG_SUBVI,
        source=AdvisorSource.AI_AGENT,
    )
    print(
        f"WARNING: no vi_advisor extract at output/**/{_DFIG_STEM}.extract.json\n"
        "  Using expanded fixture pseudo (approximates reference C). For full fidelity run:\n"
        f'  python -m lv_trans "{vi_path}" --output output/starsim_trans_v4'
    )
    return normalize_advisor_output(raw)


def _generate(internal, *, use_ai: bool) -> tuple[str, object, dict]:
    if use_ai:
        client = AiClient()
        elapsed = 0.0
        if client.enabled:
            pseudo_len = len(internal.pseudo)
            subvi_len = len(internal.subvi_info)
            print(
                f"AI request: model={client.config.model} "
                f"timeout={client.config.timeout_seconds}s "
                f"pseudo≈{min(pseudo_len, 8000)} chars subvi≈{min(subvi_len, 4000)} chars "
                f"(GLM-4.x 通常需 1–3 分钟，请耐心等待)"
            )
            t0 = time.perf_counter()
            doc = build_semantic_document(internal, ai_fn=make_ai_semantic_fn(client))
            elapsed = time.perf_counter() - t0
            print(f"AI finished in {elapsed:.1f}s (calls={client.call_count}, ok={client.success_count})")
        else:
            print("AI disabled (no api_key in config/ai_config.json)")
            doc = build_semantic_document(internal, ai_fn=make_ai_semantic_fn(client))
        stats = {
            "ai_calls": client.call_count,
            "ai_ok": client.success_count,
            "ai_elapsed_s": round(elapsed, 1),
        }
    else:
        doc = build_semantic_document(internal, ai_fn=None, use_ai_if_configured=False)
        stats = {"ai_calls": 0, "ai_ok": 0, "ai_elapsed_s": 0}

    module = build_ir(Path(internal.vi_path), internal.pseudo, internal.subvi_info)
    module = apply_semantic_to_ir(module, doc)
    module.extraction_source = "vi_advisor"
    module.capability_strategy = "semantic_enhanced"
    src, _ = PythonGenerator().generate(module, [])
    return src, doc, stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare rule vs AI semantic for DFIG VI")
    parser.add_argument(
        "--rule-only",
        action="store_true",
        help="Skip AI call (seconds instead of minutes)",
    )
    args = parser.parse_args()

    py_dir, reports_dir = _ensure_out_dirs()
    internal = _load_internal()
    module_stem = vi_to_module_name(Path(internal.vi_path))
    rule_path = py_dir / f"{module_stem}.py"
    ai_path = py_dir / f"{module_stem}.ai.py"

    print("Generating rule-only semantic + Python...")
    rule_py, rule_doc, rule_stats = _generate(internal, use_ai=False)
    _write_text(rule_path, rule_py)
    save_semantic_json(rule_doc, reports_dir / "semantic_rule.json")
    print(f"Wrote {rule_path}")

    ai_py = None
    ai_doc = None
    ai_stats = {"ai_calls": 0, "ai_ok": 0, "ai_elapsed_s": 0}
    if not args.rule_only:
        print("Generating AI semantic + Python...")
        ai_py, ai_doc, ai_stats = _generate(internal, use_ai=True)
        _write_text(ai_path, ai_py)
        save_semantic_json(ai_doc, reports_dir / "semantic_ai.json")
        print(f"Wrote {ai_path}")
    else:
        print("Skipped AI (--rule-only).")

    ai_bindings = [b for b in (ai_doc.bindings if ai_doc else []) if getattr(b, "source", "") == "ai"]
    rule_bindings = [b for b in rule_doc.bindings if b.semantic_name.startswith("wire_")]

    summary = {
        "rule": {
            "sources": rule_doc.sources,
            "confidence": rule_doc.confidence,
            "binding_count": len(rule_doc.bindings),
            "wire_bindings": len(rule_bindings),
            **rule_stats,
        },
        "ai": {
            "sources": ai_doc.sources if ai_doc else [],
            "confidence": ai_doc.confidence if ai_doc else 0,
            "binding_count": len(ai_doc.bindings) if ai_doc else 0,
            "ai_binding_count": len(ai_bindings),
            "sample_ai_names": [
                {"id": b.id, "name": b.semantic_name, "desc": b.description, "conf": b.confidence}
                for b in ai_bindings[:12]
            ],
            **ai_stats,
        },
        "outputs": {
            "rule_py": str(rule_path),
            "ai_py": str(ai_path) if ai_py else None,
            "module_stem": module_stem,
        },
    }
    _write_text(reports_dir / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
