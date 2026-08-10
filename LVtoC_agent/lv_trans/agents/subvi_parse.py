"""Deterministic SubVI parsing agent with artifact-based outputs."""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

from ..compat import normalize_advisor_output, parse_raw_output
from ..graph.interface_parser import parse_interface
from ..ir.serialize import compute_ir_hash, module_to_dict
from ..parser import PseudocodeParser
from ..pipeline.ir_stage import build_module_from_pseudo
from ..sdk import SDKLibrary
from .contracts import (
    AgentDiagnostic,
    AgentStatus,
    ArtifactRef,
    DiagnosticSeverity,
    SubVIParseRequest,
    SubVIParseResult,
)


class SubVIParseAgent:
    """Parse one already-extracted VI without carrying chat history."""

    def __init__(self, output_root: str | Path):
        self.output_root = Path(output_root).resolve()

    def run(self, request: SubVIParseRequest, stop_event: object = None) -> SubVIParseResult:
        started = time.monotonic()
        vi_path = Path(request.vi_path).resolve()
        result = SubVIParseResult(
            context=request.context,
            vi_path=str(vi_path),
            vi_name=vi_path.stem,
            status=AgentStatus.RUNNING,
        )
        try:
            if _stopped(stop_event):
                result.status = AgentStatus.CANCELED
                return result
            pseudo, subvi_info = self._source_text(request)
            if not pseudo.strip():
                raise ValueError("extraction artifact contains no pseudo code")
            parser = PseudocodeParser()
            ast = parser.parse(vi_path, pseudo)
            if _stopped(stop_event):
                result.status = AgentStatus.CANCELED
                return result

            raw = parse_raw_output(vi_path, pseudo, subvi_info)
            internal = normalize_advisor_output(raw)
            sdk = (
                SDKLibrary.load(request.sdk_snapshot_path)
                if request.sdk_snapshot_path
                else SDKLibrary()
            )
            module = build_module_from_pseudo(
                vi_path,
                internal.pseudo,
                internal.subvi_info,
                sdk,
                scc_strategy=request.scc_strategy,
            )
            if _stopped(stop_event):
                result.status = AgentStatus.CANCELED
                return result
            iface = parse_interface(subvi_info)
            operation_counts = Counter(op.op_kind.value for op in ast.operations)
            task_dir = self.output_root / request.context.run_id / request.context.task_id
            task_dir.mkdir(parents=True, exist_ok=True)
            ir_path = task_dir / "ir.json"
            ir_path.write_text(
                json.dumps(module_to_dict(module), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            interface = {
                "description": iface.description,
                "interface_hash": iface.interface_hash,
                "terminals": [
                    {
                        "name": terminal.name,
                        "direction": terminal.direction.value,
                        "type": terminal.lv_type.kind.value,
                        "required": terminal.required,
                        "default": terminal.default,
                    }
                    for terminal in iface.terminals
                ],
            }
            signature_delta = {
                "path": str(vi_path),
                "params": [
                    terminal
                    for terminal in interface["terminals"]
                    if terminal["direction"] in {"input", "input_output"}
                ],
                "returns": [
                    terminal
                    for terminal in interface["terminals"]
                    if terminal["direction"] in {"output", "input_output"}
                ],
            }
            result.interface = interface
            result.dependencies = sorted(set(ast.subvi_dependencies), key=str.lower)
            result.operation_counts = dict(sorted(operation_counts.items()))
            result.ast_operations = len(ast.operations)
            result.ir_hash = compute_ir_hash(module)
            result.ir_artifact = ArtifactRef.from_path(
                ir_path,
                schema="lv-trans.ir",
                version=str(module.ir_version),
            )
            result.signature_delta = signature_delta
            result.semantic_summary = self._summary(result)
            if _stopped(stop_event):
                result.status = AgentStatus.CANCELED
                return result
            summary_path = task_dir / "summary.json"
            summary_path.write_text(
                json.dumps(
                    {
                        "vi_path": result.vi_path,
                        "status": AgentStatus.SUCCEEDED.value,
                        "interface": result.interface,
                        "dependencies": result.dependencies,
                        "operation_counts": result.operation_counts,
                        "ast_operations": result.ast_operations,
                        "ir_hash": result.ir_hash,
                        "signature_delta": result.signature_delta,
                        "semantic_summary": result.semantic_summary,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            result.summary_artifact = ArtifactRef.from_path(
                summary_path,
                schema="lv-trans.agent.subvi-summary",
            )
            result.status = AgentStatus.SUCCEEDED
        except Exception as exc:
            result.status = AgentStatus.FAILED
            result.diagnostics.append(
                AgentDiagnostic(
                    code="subvi_parse_failed",
                    stage="parse",
                    severity=DiagnosticSeverity.ERROR,
                    message="{}: {}".format(type(exc).__name__, exc),
                    retryable=False,
                )
            )
        finally:
            result.elapsed_seconds = round(time.monotonic() - started, 6)
        return result

    @staticmethod
    def _source_text(request: SubVIParseRequest) -> tuple[str, str]:
        if request.pseudo_code:
            return request.pseudo_code, request.subvi_info
        artifact = request.extraction_artifact
        if artifact is None:
            return "", request.subvi_info
        data = json.loads(Path(artifact.path).read_text(encoding="utf-8"))
        pseudo = str(data.get("pseudo") or data.get("pseudo_code") or "")
        subvi_info = str(data.get("subvi_info") or request.subvi_info or "")
        return pseudo, subvi_info

    @staticmethod
    def _summary(result: SubVIParseResult) -> str:
        controls = result.interface.get("terminals", [])
        kinds = ", ".join(
            "{}={}".format(name, count)
            for name, count in list(result.operation_counts.items())[:8]
        )
        return (
            "端子 {terminals} 个，操作 {ops} 个，依赖 {deps} 个；"
            "主要操作：{kinds}；IR={ir_hash}"
        ).format(
            terminals=len(controls),
            ops=result.ast_operations,
            deps=len(result.dependencies),
            kinds=kinds or "无",
            ir_hash=result.ir_hash[:12],
        )


def _stopped(stop_event: object) -> bool:
    return bool(
        stop_event is not None
        and getattr(stop_event, "is_set", lambda: False)()
    )
