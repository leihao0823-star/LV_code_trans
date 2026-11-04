"""Folder/dependency sequencing over one borrowed batch converter."""
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..common.output import write_output_text


@dataclass(frozen=True)
class FolderBatchOutcome:
    value: Any
    failed: bool


class FolderBatchUseCase:
    """Keep legacy plan writes, callback order and failure accumulation intact."""

    def __init__(self, converter: Any):
        self._converter = converter

    def run(
        self, input_path: Path, target, output_dir: Path, cfg, *,
        fallback_cache_factory: Callable[[], Path],
        on_plan: Callable[[Path, Any], None],
        on_tool: Callable[[Path], None],
    ) -> FolderBatchOutcome:
        batch = self._converter
        batch_failed = False

        if cfg.deps_first:
            from ..graph.deps_first import default_search_roots, plan_deps_first
            from ..output_layout import pseudo_dir, report_path

            cache = pseudo_dir(output_dir)
            if not any(cache.glob("*.extract.json")):
                alt = fallback_cache_factory()
                if alt.is_dir():
                    cache = alt
            callee_paths, ranks = plan_deps_first(
                input_path,
                pseudo_cache_dir=cache,
                search_roots=default_search_roots(input_path),
                top_n=cfg.top_callees,
            )
            plan_file = report_path(output_dir, "deps_first_plan.json")
            plan_file.parent.mkdir(parents=True, exist_ok=True)
            import json

            write_output_text(plan_file,
                json.dumps(
                    {
                        "business_root": str(input_path),
                        "ranks": [
                            {"path": r.path, "count": r.count, "stem": r.stem, "resolved": str(r.resolved_path)}
                            for r in ranks
                        ],
                        "convert_first": [str(p) for p in callee_paths],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            on_plan(plan_file, ranks)
            tool_dirs = sorted({p.parent for p in callee_paths})
            for tool_dir in tool_dirs:
                on_tool(tool_dir)
                tool_result = batch.convert_folder(tool_dir, target, output_dir, recursive=False)
                batch_failed = batch_failed or tool_result.failed > 0

        result = batch.convert_folder(
            input_path,
            target,
            output_dir,
            recursive=cfg.recursive,
        )
        batch_failed = batch_failed or result.failed > 0
        return FolderBatchOutcome(result, batch_failed)
