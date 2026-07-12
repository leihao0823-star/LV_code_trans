#!/usr/bin/env python3
"""C backend coverage report over real IR corpus (milestone M4).

对 IR json 语料批量运行 CGenerator，统计真实C语句 vs 注释兜底比例，
并按兜底原因分类，指导下一步映射优先级。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.codegen.c_gen import CGenerator
from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode

# 注释兜底行的归因规则（顺序匹配）
_REASONS = [
    # 图结构标记：case分支/循环体归属信息，非翻译失败；从可翻译分母中剔除
    ("diagram_structure", re.compile(
        r"with (?:CaseStructure|ForLoop|WhileLoop|FlatSequence)_"
        r"|add(?:CaseStructure|ForLoop|WhileLoop|FlatSequence)\("
        r"|RingConstant\(|main_diagram\.|\.diagrams?\["
        r"|TODO case on|-- frame "  # 字符串帧 Case 的分支标记，结构性非失败
    )),
    ("vistring", re.compile(r"\bvistring\.")),
    ("unresolved_subvi", re.compile(r"unresolved subvi call")),
    # 输出接线降级注释：模块未带端子信息时才出现，非翻译失败
    ("output_wire", re.compile(r"output wire:")),
    ("vibridge", re.compile(r"\bvibridge\.")),
    ("viarray", re.compile(r"\bviarray\.")),
    ("vicluster", re.compile(r"\bvicluster\.")),
    ("vilogic", re.compile(r"\bvilogic\.")),
    ("vimath_unknown", re.compile(r"\bvimath\.")),
    ("tunnel_ref", re.compile(r"\bTunnel_\w+")),
    ("cluster_note", re.compile(r"declare struct type")),
    ("array_rebuild", re.compile(r"TODO rebuild array")),
]

# 这些归因不算翻译失败（结构标记/提示性注释）
_NON_FAILURE = {"diagram_structure", "cluster_note"}


def _classify(comment: str) -> str:
    for name, pattern in _REASONS:
        if pattern.search(comment):
            return name
    return "other"


def load_module(fp: Path) -> IrModule | None:
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        body = [
            TypedIrNode(
                IrNodeKind(n["kind"]),
                attrs=n.get("attrs", {}),
                source_line=n.get("source_line"),
            )
            for n in data.get("body", [])
        ]
    except (OSError, ValueError, KeyError):
        return None
    if not body:
        return None
    name = data.get("vi_name", fp.stem)
    return IrModule(
        vi_path=f"D:/corpus/{name}.vi",
        vi_name=name,
        mode=data.get("mode", "function"),
        body=body,
    )


def module_from_pseudo(fp: Path) -> IrModule | None:
    """从 *.extract.json 伪代码缓存用**当前** M1 路径重建 IR（含 indent 透传）。

    磁盘上的 ir/*.json 可能是旧代码产物（无 indent，结构折叠失效），导致覆盖率
    失真。此路径始终反映当前代码，且不触发 COM。
    """
    from lv_trans.parser import PseudocodeParser
    from lv_trans.ir import build_ir_from_enriched
    from lv_trans.ir.ast_builder import EnrichedVI_AST
    from lv_trans.sdk import SDKLibrary

    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pseudo = data.get("pseudo")
    if not pseudo:
        return None
    vi = Path(data.get("vi_path") or f"D:/corpus/{fp.stem}.vi")
    ast = PseudocodeParser().parse(str(vi), pseudo)
    return build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        data.get("subvi_info") or "",
        SDKLibrary(),
        pseudo=pseudo,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="C backend coverage over IR corpus")
    ap.add_argument("corpus", type=Path, nargs="?", default=ROOT / "output",
                    help="Directory scanned recursively for ir/*.json (default: output/)")
    ap.add_argument("--json", action="store_true", help="Machine-readable output")
    ap.add_argument("--from-pseudo", action="store_true",
                    help="Rebuild IR from pseudo/*.extract.json with current code (honest; no stale IR, no COM)")
    ap.add_argument("--per-file", action="store_true", help="Show per-file coverage")
    args = ap.parse_args()

    stmt = comment = files = fails = 0
    reasons: Counter[str] = Counter()
    per_file: list[dict] = []

    if args.from_pseudo:
        sources = sorted(args.corpus.rglob("pseudo/*.extract.json"))
        loader = module_from_pseudo
    else:
        sources = sorted(args.corpus.rglob("ir/*.json"))
        loader = load_module

    for fp in sources:
        module = loader(fp)
        if module is None:
            continue
        try:
            _, source = CGenerator().generate(module, [])
        except Exception as exc:  # 生成器崩溃是最高优先级问题
            fails += 1
            per_file.append({"file": str(fp), "error": repr(exc)})
            continue
        files += 1
        f_stmt = f_comment = 0
        for line in source.splitlines()[4:-2]:
            s = line.strip()
            if not s:
                continue
            if s.startswith("/*"):
                f_comment += 1
                reasons[_classify(s)] += 1
            else:
                f_stmt += 1
        stmt += f_stmt
        comment += f_comment
        total = f_stmt + f_comment
        per_file.append({
            "file": str(fp.relative_to(args.corpus)),
            "stmt": f_stmt,
            "comment": f_comment,
            "coverage": round(f_stmt / total * 100, 1) if total else 100.0,
        })

    total = stmt + comment
    structural = sum(c for r, c in reasons.items() if r in _NON_FAILURE)
    translatable = total - structural
    summary = {
        "files": files,
        "generator_failures": fails,
        "real_c_statements": stmt,
        "comment_fallbacks": comment,
        "coverage_pct": round(stmt / total * 100, 1) if total else 100.0,
        # 剔除结构标记后的口径：真正的翻译成功率
        "translatable_coverage_pct": round(stmt / translatable * 100, 1) if translatable else 100.0,
        "fallback_reasons": dict(reasons.most_common()),
    }

    if args.json:
        out = dict(summary)
        if args.per_file:
            out["per_file"] = per_file
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"files: {files}  (generator failures: {fails})")
        print(f"real C statements: {stmt}")
        print(f"comment fallbacks: {comment}")
        print(f"coverage: {summary['coverage_pct']}%")
        print(f"translatable coverage (excl. structure markers): {summary['translatable_coverage_pct']}%")
        print("fallback reasons:")
        for name, count in reasons.most_common():
            print(f"  {name:20s} {count}")
        if args.per_file:
            for rec in sorted(per_file, key=lambda r: r.get("coverage", 0)):
                if "error" in rec:
                    print(f"  FAIL {rec['file']}: {rec['error']}")
                else:
                    print(f"  {rec['coverage']:5.1f}%  {rec['file']}")

    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
