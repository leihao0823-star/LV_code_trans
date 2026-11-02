"""Semantic enrichment per 落地实施指南 §4.2 (steps 1.4–1.7)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..ast.models import OpKind, VI_AST
from ..graph.interface_parser import parse_interface
from ..ir.types import TerminalDirection
from ..sdk.library import ParamSignature, SDKLibrary, SubVISignature
from .rule_frontend import SemanticBinding

_TER_RE = re.compile(r"^ter_[0-9A-Fa-f]+$")


@dataclass
class ParamFix:
    """Call-site vs SDK signature mismatch for one subVI arg/return slot.

    ``need_swap`` / ``status`` drive later rewrite or manual_review — not silent rename.
    """

    position: int
    pseudo_name: str
    signature_name: str
    need_swap: bool = False
    status: str = "ok"  # ok | mapped | swapped | manual


@dataclass
class ValidationReport:
    """Accumulate subVI checks so the pipeline can surface review items."""

    subvi_checks: list[dict[str, Any]] = field(default_factory=list)
    connector_ok: bool = True
    manual_review: list[str] = field(default_factory=list)


@dataclass
class EnrichedVI_AST:
    """VI_AST plus param fixes / var names / validation for IR builders."""

    ast: VI_AST
    param_fixes: dict[str, list[ParamFix]] = field(default_factory=dict)
    var_semantics: dict[str, str] = field(default_factory=dict)
    validation: ValidationReport = field(default_factory=ValidationReport)


class SemanticAnalyzer:
    """Automatic subset of §4.2; AI hooks deferred to existing ai/semantic_adapter."""

    def verify_params(self, ast: VI_AST, sdk: SDKLibrary) -> tuple[dict[str, list[ParamFix]], ValidationReport]:
        """Compare each SUBVI_CALL against SDK signatures; collect ParamFix + report."""
        fixes: dict[str, list[ParamFix]] = {}
        report = ValidationReport()
        for op in ast.operations:
            if op.op_kind != OpKind.SUBVI_CALL:
                continue
            callee = op.attrs.get("callee_path", "")
            sig = sdk.get_subvi_signature(callee)
            check: dict[str, Any] = {"callee": callee, "status": "skipped"}
            if sig is None:
                check["status"] = "no_signature"
                report.subvi_checks.append(check)
                continue
            op_fixes = self._compare_subvi_call(op, sig)
            if op_fixes:
                fixes[callee] = op_fixes
                check["status"] = "fixed" if any(f.need_swap for f in op_fixes) else "ok"
            else:
                check["status"] = "ok"
            report.subvi_checks.append(check)
        return fixes, report

    def trace_variables(self, ast: VI_AST, sdk: SDKLibrary) -> dict[str, str]:
        """Rule-based naming: ctl labels, unbundle fields, subvi returns → ter_* map."""
        semantics: dict[str, str] = {}
        label_by_ctl = {c.ctl_name: c.label for c in ast.all_controls() if c.label}

        for op in ast.operations:
            for rv in op.result_vars:
                if not _TER_RE.match(rv):
                    continue
                if op.op_kind == OpKind.NAMED_UNBUNDLE:
                    fields = list(op.attrs.get("fields") or [])
                    index = op.result_vars.index(rv) if rv in op.result_vars else -1
                    if 0 <= index < len(fields):
                        semantics[rv] = self._sanitize(str(fields[index]))
                        continue
                    m = re.search(r"fieldName=\"([^\"]+)\"", op.source_line)
                    if m:
                        semantics[rv] = self._sanitize(m.group(1))
                        continue
                if op.op_kind == OpKind.ARITHMETIC and op.result_vars:
                    semantics[rv] = self._arith_name(op.attrs.get("expr", ""), semantics)
                    continue
                if op.op_kind == OpKind.ASSIGN:
                    expr = op.attrs.get("expr", "")
                    if ".t" in expr:
                        ctl = expr.split(".t")[0].strip()
                        if ctl in label_by_ctl:
                            semantics[rv] = self._sanitize(label_by_ctl[ctl])
                            continue
                if op.op_kind == OpKind.SUBVI_CALL and op.result_vars:
                    callee = op.attrs.get("callee_path", "")
                    sig = sdk.get_subvi_signature(callee)
                    for i, name in enumerate(op.result_vars):
                        if not _TER_RE.match(name):
                            continue
                        if sig and i < len(sig.returns) and sig.returns[i].label:
                            semantics[name] = self._sanitize(sig.returns[i].label)
                        elif i < len(op.result_vars):
                            semantics[name] = self._sanitize(Path(callee).stem) + f"_out{i}"

        for ctl, label in label_by_ctl.items():
            semantics.setdefault(ctl, self._sanitize(label))
        return semantics

    def apply_semantic_bindings(
        self,
        var_semantics: dict[str, str],
        bindings: list[SemanticBinding],
    ) -> dict[str, str]:
        """Merge AI/rule semantic bindings over rule-based ``trace_variables`` output."""
        merged = dict(var_semantics)
        for binding in bindings:
            if not binding.semantic_name:
                continue
            key = binding.id
            if _TER_RE.match(key) or key.startswith("ctl_"):
                if binding.confidence >= 0.55:
                    merged[key] = self._sanitize(binding.semantic_name)
        return merged

    def enrich(
        self,
        ast: VI_AST,
        fixes: dict[str, list[ParamFix]],
        var_semantics: dict[str, str],
        sdk: SDKLibrary,
        *,
        report: ValidationReport | None = None,
    ) -> EnrichedVI_AST:
        """Attach enum/cluster SDK names on panel controls, then wrap EnrichedVI_AST."""
        for ctrl in ast.all_controls():
            if ctrl.control_type == "Ring" and ctrl.label:
                names = ctrl.attrs.get("ring_names") or []
                values = ctrl.attrs.get("ring_values") or list(range(len(names)))
                if names:
                    ctrl.attrs["enum_name"] = sdk.get_or_create_enum(ctrl.label, names, values)
            elif ctrl.control_type == "Cluster" and ctrl.label:
                fields = ctrl.attrs.get("cluster_fields") or {}
                if fields:
                    ctrl.attrs["cluster_name"] = sdk.get_or_create_cluster(ctrl.label, fields)

        return EnrichedVI_AST(
            ast=ast,
            param_fixes=fixes,
            var_semantics=var_semantics,
            validation=report or ValidationReport(),
        )

    @staticmethod
    def parse_subvi_signature(path: str, subvi_info: str) -> SubVISignature:
        """Bridge get_subvi_info text → SDK SubVISignature for verify_params."""
        iface = parse_interface(subvi_info)
        from ..ir.type_codec import type_to_dict

        if iface.declaration_status == "failed":
            raise ValueError("; ".join(iface.diagnostics))
        params = [
            ParamSignature(name=t.name, label=t.name, type_name=t.lv_type.kind.value,
                           is_indicator=False, type_details=type_to_dict(t.lv_type))
            for t in iface.terminals
            if t.direction == TerminalDirection.INPUT
        ]
        returns = [
            ParamSignature(name=t.name, label=t.name, type_name=t.lv_type.kind.value,
                           is_indicator=True, type_details=type_to_dict(t.lv_type))
            for t in iface.terminals
            if t.direction == TerminalDirection.OUTPUT
        ]
        return SubVISignature(
            path=path,
            description=iface.description,
            params=params,
            returns=returns,
            declaration_status=iface.declaration_status,
            output_slots=dict(iface.output_slots),
        )

    def _compare_subvi_call(self, op, sig: SubVISignature) -> list[ParamFix]:
        fixes: list[ParamFix] = []
        # Full positional compare deferred until call-site arg extraction is in Parser.
        if len(op.result_vars) != len(sig.returns) and op.result_vars:
            for i, rv in enumerate(op.result_vars):
                if i < len(sig.returns):
                    fixes.append(
                        ParamFix(
                            position=i,
                            pseudo_name=rv,
                            signature_name=sig.returns[i].name,
                            status="mapped",
                        )
                    )
        return fixes

    @staticmethod
    def _sanitize(label: str) -> str:
        s = re.sub(r"[^a-zA-Z0-9]+", "_", (label or "").strip()).strip("_").lower()
        return s or "value"

    @staticmethod
    def _arith_name(expr: str, known: dict[str, str]) -> str:
        parts = re.split(r"[\+\-\*/]", expr)
        names = [known.get(p.strip(), p.strip()) for p in parts if p.strip()]
        if len(names) >= 2:
            return "_".join(n for n in names if n and not n.startswith("ctl_"))[:48] or "expr"
        return "expr"



from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
