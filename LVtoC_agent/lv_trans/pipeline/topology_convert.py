"""Guide §5.3 — convert project VIs leaf-first via SingleVIPipeline.

Levels come from ProjectScanner (Kahn order: callees before callers).
Each VI shares one SDKLibrary so signatures and converted_python accumulate
within the batch; ``skip_converted`` avoids re-running VIs already in SDK.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..ai.service import resolve_ai_client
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
    # Already in sdk.converted_python — intentionally not re-run
    reused: list[str] = field(default_factory=list)


class TopologyConverter:
    """Step 2.5 — walk ``dep_graph.levels`` and reuse stage-1 pipeline."""

    def __init__(
        self,
        *,
        output_dir: Path,
        sdk: SDKLibrary | None = None,
        ai_client=None,
        use_ai: bool | None = None,
    ):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self._ai_client = resolve_ai_client(ai_client, use_ai=use_ai)

    def convert(
        self,
        dep_graph: GuideDependencyGraph,
        pseudo_cache: dict[str, str],
        *,
        subvi_cache: dict[str, str] | None = None,
        use_fixture: bool = True,
        run_exec: bool = False,
        on_progress: ProgressFn | None = None,
        skip_converted: bool = True,
    ) -> TopologyConvertResult:
        """
        Parameters
        ----------
        skip_converted:
            When True, VIs present in ``sdk.converted_python`` are listed
            under ``reused`` and not passed to SingleVIPipeline (dedupe with
            prior runs / BatchConverter registry sync).
        use_fixture:
            When True and pseudo is missing, try fixture load inside
            SingleVIPipeline. When False, missing pseudo → ``skipped``.
        """
        result = TopologyConvertResult()
        subvi_cache = subvi_cache or {}
        # Shared pipeline so SDK grows as lower levels finish.
        pipeline = SingleVIPipeline(
            output_dir=self.output_dir,
            sdk=self.sdk,
            ai_client=self._ai_client,
        )

        all_paths = [p for level in sorted(dep_graph.levels.keys()) for p in dep_graph.levels[level]]
        total = len(all_paths)
        done = 0

        for level in sorted(dep_graph.levels.keys()):
            for vi_path in dep_graph.levels[level]:
                key = path_key(vi_path)
                if skip_converted and self._is_converted(key):
                    result.reused.append(vi_path)
                    done += 1
                    self._tick(done, total, vi_path, on_progress, result)
                    continue

                # Accept both original and path_key forms from extract JSON.
                pseudo = pseudo_cache.get(vi_path) or pseudo_cache.get(key, "")
                subvi_info = subvi_cache.get(vi_path) or subvi_cache.get(key)
                if not pseudo and not use_fixture:
                    result.skipped.append(vi_path)
                    done += 1
                    self._tick(done, total, vi_path, on_progress, result)
                    continue
                try:
                    item = pipeline.run(
                        Path(vi_path),
                        use_fixture=use_fixture and not pseudo,
                        pseudo=pseudo or None,
                        subvi_info=subvi_info,
                        run_exec=run_exec,
                    )
                except Exception as exc:
                    result.failed[vi_path] = str(exc)
                    done += 1
                    self._tick(done, total, vi_path, on_progress, result)
                    continue
                if item.errors:
                    result.failed[vi_path] = "; ".join(item.errors)
                elif item.warnings:
                    result.degraded[vi_path] = "; ".join(item.warnings)
                    result.converted.append(item)
                else:
                    result.converted.append(item)
                done += 1
                self._tick(done, total, vi_path, on_progress, result)
        return result

    def _is_converted(self, key: str) -> bool:
        """Match by full path key or VI stem (registry may use either)."""
        if key in self.sdk.converted_python:
            return True
        stem = Path(key).stem.lower()
        for k in self.sdk.converted_python:
            if Path(k).stem.lower() == stem:
                return True
        return False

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
        (self.output_dir / "reports" / "progress.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
