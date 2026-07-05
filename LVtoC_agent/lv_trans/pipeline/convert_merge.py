"""TopologyConverter ↔ BatchConverter merge (guide §5.3 / §5.6).

Topology runs first and writes ``vi_modules/`` via SingleVIPipeline.
BatchConverter still owns capability plans, registry hashes, and resume
state — but must not regenerate VIs Topology already produced.

This module:
1. Registers topology outputs into ConversionRegistry (incremental cache).
2. Marks BatchState so resume treats them as done.
3. Builds ``skip_path_keys`` for BatchConverter.convert_folder.
4. Syncs SDK signatures from the registry for later callers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..batch.orchestrator import BatchItemResult, BatchResult
from ..batch.state import BatchState, TaskStatus
from ..bridge.agent import TargetLanguage
from ..output_layout import extract_record_path, guide_ir_dir
from ..registry import ConversionRegistry
from ..registry.hashing import compute_record_hash, sha256_file
from ..sdk import SDKLibrary
from .paths import path_key
from .single_vi import SingleVIResult
from .topology_convert import TopologyConvertResult


@dataclass
class ConvertedIndex:
    """Coverage snapshot after topology; drives Batch skip set."""

    converted: dict[str, SingleVIResult] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    # SDK/cache hits — already in converted_python, not re-run
    reused: set[str] = field(default_factory=set)

    @classmethod
    def from_topology(cls, topo: TopologyConvertResult) -> "ConvertedIndex":
        idx = cls(
            failed=dict(topo.failed),
            skipped={path_key(p) for p in topo.skipped},
            reused={path_key(p) for p in topo.reused},
        )
        for item in topo.converted:
            idx.converted[path_key(item.vi_path)] = item
        return idx

    def skip_keys_for_batch(self) -> set[str]:
        """Keys Batch must treat as REUSED (converted or SDK-cached)."""
        return set(self.converted.keys()) | self.reused

    def merge_batch(self, batch: BatchResult) -> dict[str, int]:
        """Combined counters for reports/merge_stats.json."""
        return {
            "topology_converted": len(self.converted),
            "topology_reused": len(self.reused),
            "topology_failed": len(self.failed),
            "topology_skipped": len(self.skipped),
            "batch_success": batch.success,
            "batch_reused": batch.reused,
            "batch_failed": batch.failed,
            "batch_skipped": batch.skipped,
        }


def register_topology_results(
    topo: TopologyConvertResult,
    registry: ConversionRegistry,
    output_dir: Path,
    *,
    target: TargetLanguage = TargetLanguage.PYTHON,
) -> int:
    """
    Publish topology outputs into the incremental registry.

    Uses file hashes (not full IR rebuild) so Batch ``is_stale`` can
    recognize guide-pipeline artifacts without re-parsing.
    """
    del target  # reserved for multi-backend registry partitions
    registered = 0
    for item in topo.converted:
        vi_path = Path(item.vi_path).resolve()
        source_file = Path(item.source_file)
        if not source_file.is_file():
            continue
        ir_file_str = item.validation.get("ir_file", "")
        ir_file = (
            Path(ir_file_str)
            if ir_file_str
            else guide_ir_dir(output_dir) / f"{vi_path.stem.replace(' ', '_')}.json"
        )
        # Prefer IR file hash; empty hash still registers so path is known.
        ir_hash = sha256_file(ir_file) if ir_file.is_file() else ""
        pseudo_path = extract_record_path(output_dir, vi_path.stem)
        registry.register(
            vi_path,
            source_file,
            signature="",
            pseudo_file=pseudo_path if pseudo_path.is_file() else None,
            ir_file=ir_file if ir_file.is_file() else None,
            ir_hash=ir_hash or compute_record_hash("", "", {}),
            interface_hash="",
            semantic_hash="",
            dep_hashes={},
            capability_strategy="guide_topology",
        )
        registered += 1
    return registered


def mark_batch_state_from_topology(batch_state: BatchState, topo: TopologyConvertResult) -> None:
    """Align resume state with topology outcomes (avoids re-extract on --resume)."""
    for item in topo.converted:
        task = batch_state.get(Path(item.vi_path))
        task.touch(
            status=TaskStatus.REUSED.value,
            source_file=item.source_file,
            message="guide TopologyConverter",
        )
    for vi_path, reason in topo.failed.items():
        task = batch_state.get(Path(vi_path))
        task.touch(status=TaskStatus.FAILED.value, message=reason, error_kind="topology")
    for vi_path in topo.reused:
        task = batch_state.get(Path(vi_path))
        task.touch(status=TaskStatus.REUSED.value, message="sdk cache hit")


def sync_sdk_from_registry(sdk: SDKLibrary, registry: ConversionRegistry) -> None:
    """Pull registry entries into SDK so later VIs resolve CALL targets."""
    for rec in registry.all_entries():
        sdk.add_converted_vi(
            rec.vi_path,
            {
                "vi_name": rec.vi_name,
                "function_name": rec.function_name,
                "source_file": rec.source_file,
            },
            "",
        )


def batch_item_from_topology(item: SingleVIResult) -> BatchItemResult:
    """Map a guide SingleVIResult into BatchItemResult for unified reports."""
    return BatchItemResult(
        vi_path=item.vi_path,
        status=TaskStatus.REUSED.value,
        vi_name=item.vi_name,
        source_file=item.source_file,
        message="guide TopologyConverter",
        capability_strategy="guide_topology",
        pipeline=["topology"],
    )


def dedupe_pseudo_maps(
    pseudo_by_path: dict[str, str],
    subvi_by_path: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """
    Collapse case/separator variants of the same VI path.

    Extract JSON and scanners may key the same file differently; both
    converters must see one entry per VI.
    """
    pseudo: dict[str, str] = {}
    subvi: dict[str, str] = {}
    for key, value in pseudo_by_path.items():
        if not value:
            continue
        canonical = str(Path(key).resolve()) if Path(key).exists() else key
        pseudo[path_key(canonical)] = value
        pseudo[canonical] = value
    for key, value in subvi_by_path.items():
        if not value:
            continue
        canonical = str(Path(key).resolve()) if Path(key).exists() else key
        subvi[path_key(canonical)] = value
        subvi[canonical] = value
    return pseudo, subvi
