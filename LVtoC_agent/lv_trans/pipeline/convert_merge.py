"""Topology publication and Batch candidate handoff (guide §5.3 / §5.6).

Only complete current target facts can be published. Registration is not a
permission to bypass Batch's current-source, graph or producer-policy checks.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ..batch.orchestrator import BatchItemResult, BatchResult
from ..batch.state import BatchState, TaskStatus
from ..bridge.agent import TargetLanguage
from ..artifacts import artifact_accepted, reduce_artifact
from ..batch.freshness import build_manifest, component_identity, load_extraction_record, member_facts
from ..graph.dependency import DependencyGraph, find_scc_groups, topological_layers
from ..graph.discovery import ViIndex
from ..graph.plan import NodeKey, plan_and_classify_dependency_graph
from ..registry import ConversionRegistry
from ..registry.hashing import canonical_path_key, sha256_text
from ..sdk import MergeReport, SDKLibrary
from .paths import path_key
from .single_vi import SingleVIResult
from .topology_convert import TopologyConvertResult


@dataclass
class ConvertedIndex:
    """Coverage snapshot; only registered target keys become Batch candidates."""

    converted: dict[str, SingleVIResult] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    # SDK/cache hits — already in converted_python, not re-run
    reused: set[str] = field(default_factory=set)
    registered_keys: set[str] = field(default_factory=set)

    @classmethod
    def from_topology(cls, topo: TopologyConvertResult) -> "ConvertedIndex":
        idx = cls(
            failed=dict(topo.failed),
            skipped={path_key(p) for p in topo.skipped},
            reused={path_key(p) for p in topo.reused},
            registered_keys={canonical_path_key(p) for p in topo.registered_keys},
        )
        for item in topo.converted:
            idx.converted[path_key(item.vi_path)] = item
        return idx

    def skip_keys_for_batch(self) -> set[str]:
        """Candidates only: Batch must still validate current graph and freshness."""
        return set(self.registered_keys)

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
    """Qualify the current result graph and atomically publish complete components.

    Single has no project-level SCC evidence. This boundary derives it from
    current canonical member facts, never from a prior registry's dependency set.
    Missing external results and cycles not handled by Single fall back to Batch.
    """
    target = TargetLanguage(target)
    topo.registered_keys.clear()
    if registry.target != target or topo.target != target.value:
        raise ValueError("artifact_target_mismatch")
    if canonical_path_key(output_dir) != canonical_path_key(registry.output_dir):
        raise ValueError("registry_output_mismatch")
    items = {canonical_path_key(item.vi_path): item for item in topo.converted}
    index = ViIndex(root=Path(output_dir))
    graph_keys = {key: str(Path(item.vi_path).resolve()).lower() for key, item in items.items()}
    index.by_path = {graph_keys[key]: Path(item.vi_path).resolve() for key, item in items.items()}
    edges = {key: list(item.registration_facts.get("dependency_keys", []))
             for key, item in items.items()}
    graph = DependencyGraph({graph_keys[key]: [graph_keys[dep] for dep in deps if dep in items]
                             for key, deps in edges.items()})
    node_keys = {key: NodeKey(key, 'topology:' + canonical_path_key(index.root))
                 for key in index.by_path}
    dependency_plan, groups = plan_and_classify_dependency_graph(
        graph, index, node_keys, roots=list(node_keys.values()))
    group_by_id = {group.group_id: group for group in groups}
    group_by_path = {str(path).lower(): group.group_id
                     for group in groups for path in group.vi_paths}
    by_member = {canonical_path_key(path): group for group in groups for path in group.vi_paths}
    visited = set()
    exports: dict[str, str] = {}
    entries: dict[str, str] = {}
    required = ("source_identity", "ir_file", "ir_hash", "interface_hash", "semantic_hash",
                "semantic_state", "extraction_file", "member_facts", "ai_identity")
    for layer in dependency_plan.layers:
        group_ids = sorted({group_by_path[node.locator] for node in layer})
        for path in (path for group_id in group_ids
                     for path in group_by_id[group_id].vi_paths):
            group = by_member[canonical_path_key(path)]
            if group.group_id in visited:
                continue
            visited.add(group.group_id)
            keys = {canonical_path_key(p) for p in group.vi_paths}
            try:
                # Single currently emits no SCC strategy. Do not certify a cycle
                # using a hash for a strategy which did not produce its code.
                if len(keys) != 1 or any(key in edges[key] for key in keys):
                    raise ValueError("topology_scc_requires_batch")
                staged = []
                for key in sorted(keys):
                    item = items[key]
                    facts = item.registration_facts
                    if (any(not facts.get(name) for name in required)
                            or facts.get("vi_path") != key or "dependency_keys" not in facts
                            or facts.get("unresolved_dependencies")):
                        raise ValueError("registration_facts_incomplete")
                    dependencies = set(edges[key])
                    if any(dep != canonical_path_key(dep) for dep in dependencies):
                        raise ValueError("dependency_identity_invalid")
                    external = dependencies - keys
                    if not external.issubset(topo.registered_keys):
                        raise ValueError("dependency_proof_missing")
                    record, freshness = load_extraction_record(Path(facts["extraction_file"]), Path(item.vi_path))
                    if not freshness.eligible or record["source_identity"] != facts["source_identity"]:
                        raise ValueError("extract_stale")
                    ir_data = json.loads(Path(facts["ir_file"]).read_text(encoding="utf-8"))
                    actual_ir_hash = sha256_text(json.dumps(ir_data, sort_keys=True, ensure_ascii=False))
                    if actual_ir_hash != facts["ir_hash"]:
                        raise ValueError("ir_hash_mismatch")
                    current_member = member_facts(
                        source_identity=facts["source_identity"], pseudo_hash=record["pseudo_hash"],
                        subvi_hash=record["subvi_hash"], ir_hash=actual_ir_hash,
                        interface_hash=facts["interface_hash"], semantic_hash=facts["semantic_hash"],
                        semantic_state=facts["semantic_state"],
                        capability_strategy=facts.get("capability_strategy", "standard"),
                        vi_mode=facts.get("vi_mode", "function"), ai_identity=facts["ai_identity"],
                    )
                    if current_member != facts["member_facts"]:
                        raise ValueError("member_facts_mismatch")
                    artifact = reduce_artifact(target.value, facts.get("artifacts", {}).get(target.value, {}))
                    if not artifact_accepted(artifact["status"], topo.mode):
                        raise ValueError("artifact_policy")
                    identity = component_identity(
                        {member: items[member].registration_facts["member_facts"] for member in keys},
                        [(member, dep) for member in keys for dep in edges[member] if dep in keys],
                        {dep: exports[dep] for dep in external}, target=target,
                        generation_policy="topology_codegen", mode=topo.mode,
                        ai_identity=facts["ai_identity"],
                    )
                    manifest = build_manifest(
                        target.value, artifact["source_file"], artifact.get("header_file") or None,
                        ir=facts["ir_file"], extraction=facts["extraction_file"], report=artifact["report_file"],
                    )
                    dep_hashes = {dep: (identity["target_entry_hash"] if dep in keys else entries[dep])
                                  for dep in dependencies}
                    staged.append(dict(
                        vi_path=Path(item.vi_path), source_file=Path(artifact["source_file"]),
                        header_file=Path(artifact["header_file"]) if artifact.get("header_file") else None,
                        pseudo_file=Path(facts["extraction_file"]), ir_file=Path(facts["ir_file"]),
                        ir_hash=facts["ir_hash"], interface_hash=facts["interface_hash"],
                        semantic_hash=facts["semantic_hash"], semantic_state=facts["semantic_state"],
                        source_identity=facts["source_identity"], dep_hashes=dep_hashes,
                        artifact=artifact, manifest=manifest, generation_policy="topology_codegen", mode=topo.mode,
                        capability_strategy=facts.get("capability_strategy", "standard"),
                        vi_mode=facts.get("vi_mode", "function"), **identity,
                    ))
                records = registry.register_many(staged, component_members=keys)
                for rec in records:
                    topo.registered_keys.add(rec.path_key)
                    exports[rec.path_key] = rec.exported_dependency_fingerprint
                    entries[rec.path_key] = rec.target_entry_hash
                    items[rec.path_key].registration_facts.update(
                        graph_qualified=True, component_members=sorted(keys), dep_hashes=rec.dep_hashes,
                        component_fingerprint=rec.component_fingerprint,
                        exported_dependency_fingerprint=rec.exported_dependency_fingerprint,
                        target_entry_hash=rec.target_entry_hash,
                    )
                    topo.registration_reasons.pop(rec.path_key, None)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                for key in keys:
                    topo.registration_reasons[key] = str(exc)
    return len(topo.registered_keys)


def mark_batch_state_from_topology(batch_state: BatchState, topo: TopologyConvertResult) -> None:
    """Record producer facts, without granting Batch generation/resume identity."""
    for item in topo.converted:
        task = batch_state.get(Path(item.vi_path))
        artifact = reduce_artifact(topo.target, item.validation.get("artifacts", {}).get(topo.target, {}))
        status = TaskStatus.SUCCESS if artifact["status"] == "succeeded" else TaskStatus.DEGRADED
        if item.errors or not artifact_accepted(artifact["status"], topo.mode):
            status = TaskStatus.FAILED
        task.touch(
            status=status.value,
            source_file=artifact.get("source_file", ""),
            artifact=artifact,
            producer="generated",
            message="guide TopologyConverter; candidate only",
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
    if sdk.publication_owner() is not None:
        from ..delivery.publication import PublicationError
        raise PublicationError("unqualified_shared_sdk_input")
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
    owner = sdk.publication_owner()
    if owner is not None:
        # No read or write of the requested legacy/user directory in this mode.
        return owner.export_sdk()
    with shared_sdk_lock(shared_dir):
        shared = SDKLibrary.load(shared_dir)
        report = shared.merge(sdk)
        shared.save(shared_dir)
        shared.write_bundle_files(shared_dir)
    return report


def sync_sdk_from_registry(sdk: SDKLibrary, registry: ConversionRegistry) -> None:
    """Pull registry entries into SDK so later VIs resolve CALL targets.

    Revalidate manifest-bound bytes. Retire prior bridge-owned projections before
    refresh; independently replaced topology/COM values are not revoked by it.
    Registry freshness remains local reuse evidence, not delivery qualification.
    """
    from ..registry.sdk_bridge import sync_sdk_from_registry as sync_qualified
    sync_qualified(sdk, registry)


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
