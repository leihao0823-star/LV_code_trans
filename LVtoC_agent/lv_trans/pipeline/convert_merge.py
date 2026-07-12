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

import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ..batch.orchestrator import BatchItemResult, BatchResult
from ..batch.state import BatchState, TaskStatus
from ..bridge.agent import TargetLanguage
from ..output_layout import extract_record_path, guide_ir_dir
from ..registry import ConversionRegistry
from ..registry.hashing import compute_record_hash, sha256_file
from ..sdk import MergeReport, SDKLibrary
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


@contextmanager
def shared_sdk_lock(shared_dir: Path, timeout: float = 30.0, stale_after: float = 300.0):
    """
    共享SDK存档的跨进程互斥锁（O_CREAT|O_EXCL 锁文件）。

    两个项目同时回灌是读-改-写竞争，后写者会覆盖先写者的成果，必须串行。
    锁文件超过 stale_after 秒视为宿主进程已死，自动破锁。
    """
    shared_dir.mkdir(parents=True, exist_ok=True)
    lock = shared_dir / ".lock"
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > stale_after:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError(f"shared SDK lock busy: {lock}")
            time.sleep(0.2)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def seed_sdk_from_shared(sdk: SDKLibrary, shared_dir: Path) -> "MergeReport | None":
    """
    M3：批量转换开始前加载共享SDK存档，命中的签名/已转换函数零工具调用。
    项目本地SDK优先（existing wins），共享库只做补充。
    目录不存在返回 None（首次运行属正常情况）。
    """
    if not shared_dir.is_dir():
        return None
    with shared_sdk_lock(shared_dir):
        loaded = SDKLibrary.load(shared_dir)
    return sdk.merge(loaded)


def merge_sdk_into_shared(sdk: SDKLibrary, shared_dir: Path) -> "MergeReport":
    """
    M3：批量转换结束后把项目SDK回灌进共享存档并落盘。
    共享库优先；枚举/Cluster冲突时项目定义改名合入，
    合入代码的引用按 report.renamed 自动重写。
    整个读-改-写过程持锁，防止并发回灌互相覆盖；
    同时刷新共享目录下可 import 的 bundle 文件（enums.py 等）。
    """
    with shared_sdk_lock(shared_dir):
        shared = SDKLibrary.load(shared_dir)
        report = shared.merge(sdk)
        shared.save(shared_dir)
        shared.write_bundle_files(shared_dir)
    return report


def sync_sdk_from_registry(sdk: SDKLibrary, registry: ConversionRegistry) -> None:
    """Pull registry entries into SDK so later VIs resolve CALL targets.

    SDK 里已有的键跳过——拓扑阶段存入的 IR（含 ops）和真实代码
    比 registry 的 3 字段摘要更完整，不能被覆盖。
    新增条目尽量从 source_file 读回生成代码，保证共享SDK回灌时代码非空。
    """
    for rec in registry.all_entries():
        key = str(Path(rec.vi_path).resolve()).lower()
        if key in sdk.converted_functions:
            continue
        code = ""
        if rec.source_file:
            try:
                code = Path(rec.source_file).read_text(encoding="utf-8")
            except OSError:
                code = ""
        sdk.add_converted_vi(
            rec.vi_path,
            {
                "vi_name": rec.vi_name,
                "function_name": rec.function_name,
                "source_file": rec.source_file,
            },
            code,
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
