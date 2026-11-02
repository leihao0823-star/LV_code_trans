"""LLM 直读 IR 生成 Python（codegen LLM 路径）。

AI 启用时由 ``generate_from_ir`` 调用：把优化后的 IR + 原始伪代码 + 语义绑定
喂给 LLM，让它直接生成一段可读 Python。任何失败（网络/超时/JSON/语法/词法清单）
都返回 None，由调用方回退规则 codegen——AI 是增强而非必需。

安全边界：本模块只返回字符串，从不直接写源码文件；写入仍由 ``single_vi.py``
既有的 ``out_path.write_text`` 完成（与规则路径同一个写入点）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..ir.nodes import IrModule
from ..ir.serialize import module_to_dict
from ..lowering.report import LoweringReport, UnsupportedEntry
from ..pipeline.validate import validate_conversion_result, validate_python_source
from ..registry import ConvertedVI

_SYSTEM = """You convert a LabVIEW VI IR into ONE idiomatic, self-contained Python function.
Return JSON only: {"source": "...", "confidence": 0.0-1.0, "notes": ""}
Rules:
- Keep the exact connector-pane signature: function name + params from the input terminals.
- Return exactly the output terminals as a tuple, in connector-pane order; match numeric/array types.
- Rename ter_*/Tunnel_*/tmp_* wires to meaningful snake_case names using semantic_bindings.
- Fold nested Case structures and tunnel lists into clean Python (dict lookups, simple arithmetic).
- Only call subVIs listed in "subvi_signatures"; do not invent function or module names.
- Never emit `raise NotImplementedError`, `pass`, or any placeholder stub — if a construct is
  unclear, produce your best faithful lowering and record the uncertainty in "notes".
- Output a complete function with a docstring and any required imports.
"""

# 完整自包含函数（docstring + imports）对复杂 VI 可能较长；8192 覆盖典型规模。
_MAX_TOKENS = 8192
# 伪代码片段裁剪：避免上下文爆炸，同时保留足够语义供 LLM 重命名/折叠。
_PSEUDO_LIMIT = 6000


def llm_generate_python(
    module: IrModule,
    subvis: list[ConvertedVI],
    ai_client: Any,
    *,
    trace: dict | None = None,
) -> tuple[str, dict[str, Any], LoweringReport] | None:
    """Return ``(source, meta, lowering)`` on success; ``None`` on any failure.

    失败时若传入 ``trace``，写入 ``trace["reason"]`` 供调用方观测回退原因
    （disabled / chat_error / non_dict / empty_source / syntax / rule）。门禁为
    词法级（语法编译 + 规则清单），保证回退发生在源码落盘之前；通过门禁后由
    ``_scan_llm_lowering`` 扫描 LLM 自身产出的降阶标记（stub / 占位注释），如实
    填充 lowering 报告——这是规则清单 ``no_honest_stub``（仅匹配 ``UNLOWERED:``）
    覆盖不到的盲区。
    """

    def _fail(reason: str) -> None:
        if trace is not None:
            trace["reason"] = reason

    if not getattr(ai_client, "enabled", False):
        _fail("disabled")
        return None

    context = {
        **module_to_dict(module),
        "pseudo_source": (module.pseudo_source or "")[:_PSEUDO_LIMIT],
        "semantic_bindings": _bindings_for_llm(module),
        "subvi_signatures": _subvi_signatures(subvis),
    }
    user = json.dumps(context, ensure_ascii=False)

    # 网络/超时/空响应/JSON 解析失败一律回退规则 codegen，绝不抛到调用方。
    try:
        data = ai_client.chat_json(_SYSTEM, user, max_tokens=_MAX_TOKENS)
    except Exception:
        _fail("chat_error")
        return None
    if not isinstance(data, dict):
        _fail("non_dict")
        return None

    source = str(data.get("source", "")).strip()
    if not source:
        _fail("empty_source")
        return None

    # 门禁 1：语法编译（py_compile）。
    syntax = validate_python_source(source, label=module.vi_name)
    if not syntax.get("syntax_ok"):
        _fail("syntax")
        return None

    # 门禁 2：词法规则清单（无 ter_* / 无 ctl_*.t / 无 None[ / 无 honest stub）。
    # 注：此处不带 subvi_checks（adapter 无 vreport），subvi 签名一致性由下游
    # 单 VI 管线的完整 validate_conversion_result 复核。
    rules = validate_conversion_result(source=source, vi_name=module.vi_name)
    if not rules.get("result_ok"):
        _fail("rule")
        return None

    meta = {
        "confidence": data.get("confidence"),
        "source": "llm",
        "notes": str(data.get("notes", ""))[:1000],
    }
    lowering = _scan_llm_lowering(source=source, vi_name=module.vi_name, vi_path=module.vi_path)
    return source, meta, lowering


# LLM 产出中的降阶标记：规则清单抓不到（no_honest_stub 仅匹配 'UNLOWERED:'），
# 这里补扫，如实填进 lowering 报告。词法启发式，抓不到"看似正确实则语义错误"的
# 产出——后者需运行期 / 差分验证。
_LLM_DEGRADATION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("LlmStub", re.compile(r"\braise\s+NotImplementedError\b")),
    ("LlmStub", re.compile(r"\breturn\s+NotImplemented\b")),
    ("LlmPlaceholder", re.compile(r"#.*\b(TODO|FIXME|XXX|placeholder|not\s+implemented)\b", re.I)),
]


def _scan_llm_lowering(*, source: str, vi_name: str, vi_path: str) -> LoweringReport:
    """扫描 LLM 源码中的 stub / 占位标记，构造 lowering 报告。

    无标记 → SUCCESS（空报告，如实反映 LLM 已降阶）；有标记 → DEGRADED。
    """
    report = LoweringReport(vi_name=vi_name, vi_path=vi_path)
    for kind, pat in _LLM_DEGRADATION_PATTERNS:
        for m in pat.finditer(source):
            line_hint = source.count("\n", 0, m.start()) + 1
            report.add(
                UnsupportedEntry(
                    kind=kind,
                    source_line=source[m.start() : m.start() + 160].strip(),
                    line_hint=line_hint,
                    detail="LLM-generated; flagged by source scan (not rule codegen)",
                )
            )
    return report


def _bindings_for_llm(module: IrModule) -> list[dict[str, Any]]:
    """提取 ``{id, semantic_name, description}`` 供 LLM 重命名 wire。"""
    out: list[dict[str, Any]] = []
    for b in module.semantic_bindings or []:
        out.append(
            {
                "id": getattr(b, "id", ""),
                "semantic_name": getattr(b, "semantic_name", ""),
                "description": getattr(b, "description", ""),
            }
        )
    return out


def _subvi_signatures(subvis: list[ConvertedVI]) -> list[dict[str, str]]:
    """从 ``ConvertedVI`` 提取可调用签名。

    ``ConvertedVI`` 无结构化 params/returns 字段，只有 ``signature`` 字符串；原样
    透传，让 LLM 按既有签名约定调用，避免臆造参数或函数名。
    """
    out: list[dict[str, str]] = []
    for s in subvis or []:
        out.append(
            {
                "function_name": getattr(s, "function_name", ""),
                "signature": getattr(s, "signature", ""),
            }
        )
    return out


from ..common.native_snapshot import capture_native_namespace as _capture_ai_reentry
_AI_REENTRY_NATIVE = _capture_ai_reentry(globals())
