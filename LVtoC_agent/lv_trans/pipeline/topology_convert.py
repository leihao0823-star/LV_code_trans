"""Guide §5.3 — convert project VIs leaf-first via SingleVIPipeline.

Levels come from ProjectScanner (Kahn order: callees before callers).
Each VI shares one SDKLibrary so signatures and converted_python accumulate
within the batch. SDK hits are candidates only, never freshness proof.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..ai.service import AiRuntime, resolve_ai_runtime
from ..artifacts import artifact_accepted, reduce_artifact
from ..common.atomic import atomic_write_text
from ..registry.hashing import canonical_path_key
from ..types.naming import normalize_filename, vi_to_function_name
from ..bridge.agent import TargetLanguage
from ..lowering.mode import ConversionMode
from ..graph.project_scanner import GuideDependencyGraph
from ..output_layout import ensure_reports_dir
from ..sdk import SDKLibrary
from .paths import path_key
from .single_vi import SingleVIPipeline, SingleVIResult

# (done, total, vi_path) — guide §8.4 expects progress every ~10 VIs
ProgressFn = Callable[[int, int, str], None]


@dataclass
class TopologyConvertResult:
    converted: list[SingleVIResult] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    # syntax_ok / written but AI or soft rule warnings (UNLOWERED, pending subVI)
    degraded: dict[str, str] = field(default_factory=dict)
    # No pseudo and use_fixture=False — cannot convert this pass
    skipped: list[str] = field(default_factory=list)
    # Reserved for independently qualified reuse, never populated by SDK presence.
    reused: list[str] = field(default_factory=list)
    artifacts: dict[str, dict] = field(default_factory=dict)
    producer_outcomes: dict[str, str] = field(default_factory=dict)
    target: str = "python"
    mode: str = "dev"
    registered_keys: set[str] = field(default_factory=set)
    registration_reasons: dict[str, str] = field(default_factory=dict)


class TopologyConverter:
    """Step 2.5 — walk ``dep_graph.levels`` and reuse stage-1 pipeline."""

    def __init__(
        self,
        *,
        output_dir: Path,
        sdk: SDKLibrary | None = None,
        ai_client=None,
        use_ai: bool | None = None,
        ai_runtime: AiRuntime | None = None,
    ):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self._ai_runtime = ai_runtime or resolve_ai_runtime(ai_client, use_ai=use_ai)
        self._ai_client = self._ai_runtime.client

    def convert(
        self,
        dep_graph: GuideDependencyGraph,
        pseudo_cache: dict[str, str],
        *,
        subvi_cache: dict[str, str] | None = None,
        extraction_records: dict[str, Path] | None = None,
        use_fixture: bool = True,
        run_exec: bool = False,
        on_progress: ProgressFn | None = None,
        skip_converted: bool = True,
        target: TargetLanguage = TargetLanguage.PYTHON,
        mode: ConversionMode = ConversionMode.DEV,
    ) -> TopologyConvertResult:
        """
        Parameters
        ----------
        skip_converted:
            Report exact-path SDK candidates. Presence alone never skips conversion.
        extraction_records:
            Source-bound records supplied by the cache loader. Single revalidates
            source identity and both text fields before issuing registration facts.
        use_fixture:
            When True and pseudo is missing, try fixture load inside
            SingleVIPipeline. When False, missing pseudo → ``skipped``.
        """
        target = TargetLanguage(target)
        mode = ConversionMode.parse(getattr(mode, "value", mode))
        result = TopologyConvertResult(target=target.value, mode=mode.value)
        subvi_cache = subvi_cache or {}
        extraction_records = extraction_records or {}
        # Shared pipeline so SDK grows as lower levels finish.
        pipeline = SingleVIPipeline(
            output_dir=self.output_dir,
            sdk=self.sdk,
            ai_client=self._ai_client,
            ai_runtime=self._ai_runtime,
        )

        all_paths = [p for level in sorted(dep_graph.levels.keys()) for p in dep_graph.levels[level]]
        total = len(all_paths)
        done = 0
        owners: dict[str, set[str]] = {}
        for vi_path in all_paths:
            identities = ["python-file:" + normalize_filename(Path(vi_path).name).lower(),
                          "python-symbol:" + vi_to_function_name(Path(vi_path), TargetLanguage.PYTHON)]
            if target == TargetLanguage.C:
                identities.append("c-symbol:" + vi_to_function_name(Path(vi_path), target))
            for identity in identities:
                owners.setdefault(identity, set()).add(canonical_path_key(vi_path))
        collisions = {key for keys in owners.values() if len(keys) > 1 for key in keys}

        for level in sorted(dep_graph.levels.keys()):
            for vi_path in dep_graph.levels[level]:
                key = path_key(vi_path)
                if canonical_path_key(vi_path) in collisions:
                    result.failed[vi_path] = "artifact_path_collision"
                    result.producer_outcomes[vi_path] = "failed"
                    done += 1
                    self._tick(done, total, vi_path, on_progress, result)
                    continue
                # An exact SDK hit is a candidate, never artifact/freshness proof.
                if skip_converted and self._is_converted(key):
                    result.registration_reasons[key] = "sdk_candidate_requires_current_facts"

                # Accept both original and path_key forms from extract JSON.
                pseudo = pseudo_cache.get(vi_path) or pseudo_cache.get(key, "")
                subvi_info = subvi_cache.get(vi_path) or subvi_cache.get(key)
                if not pseudo and not use_fixture:
                    result.skipped.append(vi_path)
                    result.producer_outcomes[vi_path] = "skipped"
                    done += 1
                    self._tick(done, total, vi_path, on_progress, result)
                    continue
                try:
                    item = pipeline.run(
                        Path(vi_path),
                        use_fixture=use_fixture and not pseudo,
                        pseudo=pseudo or None,
                        subvi_info=subvi_info,
                        extraction_record=(extraction_records.get(vi_path)
                                           or extraction_records.get(key)
                                           or extraction_records.get(canonical_path_key(vi_path))),
                        run_exec=run_exec,
                        emit_c=target == TargetLanguage.C,
                    )
                except Exception as exc:
                    result.failed[vi_path] = str(exc)
                    result.producer_outcomes[vi_path] = "failed"
                    done += 1
                    self._tick(done, total, vi_path, on_progress, result)
                    continue
                artifact = reduce_artifact(target.value, item.validation.get("artifacts", {}).get(target.value, {}))
                item.validation.setdefault("artifacts", {})[target.value] = artifact
                result.artifacts[vi_path] = artifact
                result.producer_outcomes[vi_path] = "generated"
                if not artifact_accepted(artifact["status"], mode):
                    result.failed[vi_path] = "; ".join(artifact["reasons"] or ["artifact_policy"])
                elif item.errors:
                    # Unknown producer errors remain visible, not attributed to another target.
                    result.failed[vi_path] = "; ".join(item.errors)
                else:
                    if artifact["status"] != "succeeded":
                        result.degraded[vi_path] = "; ".join(artifact["reasons"])
                    result.converted.append(item)
                done += 1
                self._tick(done, total, vi_path, on_progress, result)
        return result

    def _is_converted(self, key: str) -> bool:
        """Exact source identity only; a positive result is still just a candidate."""
        return key in {path_key(k) for k in self.sdk.converted_python if Path(k).is_absolute()}

    def _tick(
        self,
        done: int,
        total: int,
        vi_path: str,
        on_progress: ProgressFn | None,
        result: TopologyConvertResult,
    ) -> None:
        """Callback + periodic progress.json with live success/failed counts."""
        if on_progress:
            on_progress(done, total, vi_path)
        if done == 0 or done % 10 == 0 or done == total:
            self.write_progress(
                done,
                total,
                vi_path,
                success=len(result.converted),
                failed=len(result.failed),
                degraded=len(result.degraded),
            )

    def write_progress(
        self,
        done: int,
        total: int,
        vi_path: str,
        *,
        success: int,
        failed: int,
        degraded: int = 0,
    ) -> None:
        """Persist progress.json for long batch runs (guide §8.4)."""
        ensure_reports_dir(self.output_dir)
        pct = int(100 * done / total) if total else 0
        payload = {
            "progress": f"{done}/{total} ({pct}%)",
            "success": success,
            "failed": failed,
            "degraded": degraded,
            "last_vi": Path(vi_path).name if vi_path else "",
        }
        atomic_write_text(
            self.output_dir / "reports" / "progress.json",
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
