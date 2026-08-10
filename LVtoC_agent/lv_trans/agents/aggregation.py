"""Compact deterministic summaries for the main chat agent."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from .contracts import (
    AgentStatus,
    AggregateItem,
    RunAggregate,
    SubVIParseResult,
)

_STATUS_PRIORITY = {
    "failed": 0,
    "timed_out": 0,
    "degraded": 1,
    "canceled": 2,
    "succeeded": 3,
    "success": 3,
    "reused": 4,
    "skipped": 5,
}


def _path_key(value: str) -> str:
    return os.path.normcase(os.path.normpath(value or ""))


def _trim(value: object, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    marker = "…[已压缩]…"
    remaining = max(0, limit - len(marker))
    head = remaining // 2
    return text[:head] + marker + text[-(remaining - head):]


def aggregate_subvi_results(
    results: Iterable[SubVIParseResult],
    *,
    max_items: int = 80,
    max_summary_chars: int = 500,
) -> RunAggregate:
    values = list(results)
    aggregate = RunAggregate(total=len(values))
    ordered = sorted(
        values,
        key=lambda item: (
            _STATUS_PRIORITY.get(item.status.value, 9),
            _path_key(item.vi_path),
        ),
    )
    for result in ordered:
        if result.status == AgentStatus.SUCCEEDED:
            aggregate.succeeded += 1
        elif result.status == AgentStatus.DEGRADED:
            aggregate.degraded += 1
        elif result.status in {AgentStatus.CANCELED, AgentStatus.TIMED_OUT}:
            aggregate.canceled += 1
        elif result.status == AgentStatus.FAILED:
            aggregate.failed += 1
        diagnostics = tuple(item.message for item in result.diagnostics[:3])
        if len(aggregate.items) >= max_items:
            aggregate.omitted_results += 1
            continue
        summary = result.semantic_summary or (
            "ops={}; dependencies={}; ir_hash={}".format(
                result.ast_operations,
                len(result.dependencies),
                result.ir_hash[:12],
            )
        )
        artifacts = tuple(
            artifact.path
            for artifact in (result.ir_artifact, result.summary_artifact)
            if artifact is not None
        )
        aggregate.items.append(
            AggregateItem(
                vi_path=result.vi_path,
                status=result.status.value,
                summary=_trim(summary, max_summary_chars),
                artifact_paths=artifacts,
                diagnostics=diagnostics,
            )
        )
        aggregate.top_diagnostics.extend(
            message for message in diagnostics if message not in aggregate.top_diagnostics
        )
    return aggregate


def aggregate_batch_reports(
    reports: Iterable[dict[str, Any]],
    *,
    max_items: int = 80,
    max_summary_chars: int = 500,
) -> RunAggregate:
    """Compress desktop batch tool reports without forwarding source-sized fields."""

    raw_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
    aggregate = RunAggregate()
    for report in reports:
        report_path = str(report.get("report_file", "")).strip()
        if report_path:
            aggregate.report_paths.append(report_path)
        results = report.get("results")
        values = list(results) if isinstance(results, list) else []
        if report_path and report.get("omitted_from_response"):
            try:
                saved = json.loads(Path(report_path).read_text(encoding="utf-8"))
                if isinstance(saved.get("results"), list):
                    values = list(saved["results"])
            except (OSError, ValueError, TypeError):
                pass
        if not values:
            values = [report]
        for item in values:
            if isinstance(item, dict):
                raw_items.append((report, item))

    aggregate.total = len(raw_items)
    ordered = sorted(
        raw_items,
        key=lambda pair: (
            _STATUS_PRIORITY.get(_item_status(pair[1]), 9),
            _path_key(str(pair[1].get("vi_path") or pair[0].get("folder_path") or "")),
        ),
    )
    for report, item in ordered:
        status = _item_status(item)
        if status == "failed":
            aggregate.failed += 1
        elif status == "degraded":
            aggregate.degraded += 1
        elif status == "canceled":
            aggregate.canceled += 1
        else:
            aggregate.succeeded += 1
        if len(aggregate.items) >= max_items:
            aggregate.omitted_results += 1
            continue
        vi_path = str(item.get("vi_path") or report.get("folder_path") or "")
        diagnostics = tuple(
            _trim(value, 220)
            for value in [
                *list(item.get("errors") or []),
                *list(item.get("warnings") or []),
            ][:3]
        )
        artifacts = tuple(
            str(value)
            for value in (
                item.get("source_file"),
                item.get("record_file"),
                item.get("output_dir"),
            )
            if value
        )
        summary = _batch_item_summary(report, item)
        aggregate.items.append(
            AggregateItem(
                vi_path=vi_path,
                status=status,
                summary=_trim(summary, max_summary_chars),
                artifact_paths=artifacts,
                diagnostics=diagnostics,
            )
        )
        aggregate.top_diagnostics.extend(
            message for message in diagnostics if message not in aggregate.top_diagnostics
        )
    return aggregate


def _item_status(item: dict[str, Any]) -> str:
    if item.get("canceled"):
        return "canceled"
    if not item.get("ok", False):
        return "failed"
    if item.get("degraded"):
        return "degraded"
    return "succeeded"


def _batch_item_summary(report: dict[str, Any], item: dict[str, Any]) -> str:
    parts = []
    target = item.get("target") or report.get("target")
    if target:
        parts.append("target={}".format(target))
    for key in ("ast_ops", "pseudo_chars", "subvi_info_chars"):
        if item.get(key) is not None:
            parts.append("{}={}".format(key, item.get(key)))
    for key in ("syntax_ok", "result_ok", "lowering_status"):
        if item.get(key) is not None:
            parts.append("{}={}".format(key, item.get(key)))
    preview = item.get("pseudo_preview")
    if preview:
        parts.append("logic={}".format(_trim(preview, 180)))
    return "; ".join(parts) or "本地工具已完成，详细信息保存在产物/报告路径。"
