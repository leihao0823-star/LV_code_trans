"""Dependency First batch planning (指南 §10, 转换框架说明)."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .call_graph import _extract_vi_paths
from .discovery import ViIndex, discover_vis


@dataclass
class CalleeRank:
    path: str
    count: int
    stem: str
    resolved_path: Path | None = None


def load_pseudo_cache(cache_dir: Path) -> dict[str, str]:
    """vi_path.lower() → pseudo + subvi_info combined text."""
    out: dict[str, str] = {}
    if not cache_dir.is_dir():
        return out
    for p in cache_dir.glob("*.extract.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        vi = str(data.get("vi_path", "")).lower()
        if not vi:
            continue
        blob = (data.get("pseudo") or "") + "\n" + (data.get("subvi_info") or "")
        out[vi] = blob
    return out


def load_pseudo_records(cache_dir: Path) -> dict[str, dict[str, str]]:
    """vi_path → {pseudo, subvi_info} from extract JSON cache."""
    out: dict[str, dict[str, str]] = {}
    if not cache_dir.is_dir():
        return out
    for p in cache_dir.glob("*.extract.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        vi = str(data.get("vi_path", ""))
        if not vi:
            continue
        out[vi] = {
            "pseudo": data.get("pseudo") or "",
            "subvi_info": data.get("subvi_info") or "",
        }
        out[vi.lower()] = out[vi]
    return out


def rank_external_callees(
    project_keys: set[str],
    texts: dict[str, str],
    *,
    top_n: int = 20,
) -> list[CalleeRank]:
    """Count callee .vi paths referenced but outside the project set."""
    counter: Counter[str] = Counter()
    for blob in texts.values():
        for raw in _extract_vi_paths(blob):
            key = raw.replace("\\", "/").lower()
            if not key.endswith(".vi"):
                continue
            if key in project_keys:
                continue
            if any(pk.endswith(Path(key).name.lower()) for pk in project_keys):
                continue
            counter[raw] += 1

    ranks = [
        CalleeRank(path=p, count=c, stem=Path(p).stem)
        for p, c in counter.most_common(top_n)
    ]
    return ranks


def resolve_callee_paths(ranks: list[CalleeRank], search_index: ViIndex) -> list[CalleeRank]:
    for rank in ranks:
        hit = search_index.resolve_path_string(rank.path)
        if hit is None:
            hit = search_index.resolve_by_name(rank.stem)
        rank.resolved_path = hit
    return ranks


def plan_deps_first(
    business_root: Path,
    *,
    pseudo_cache_dir: Path | None = None,
    search_roots: list[Path] | None = None,
    top_n: int = 20,
) -> tuple[list[Path], list[CalleeRank]]:
    """
    Return (callee_vi_paths_to_convert_first, rank_report).
    """
    business_root = business_root.resolve()
    project_index = discover_vis(business_root, recursive=True)
    project_keys = set(project_index.by_path.keys())

    texts = load_pseudo_cache(pseudo_cache_dir) if pseudo_cache_dir else {}
    if not texts:
        for key in project_keys:
            texts[key] = ""

    ranks = rank_external_callees(project_keys, texts, top_n=top_n)

    search_index = ViIndex(root=business_root)
    for root in search_roots or []:
        if root.is_dir():
            sub = discover_vis(root.resolve(), recursive=True)
            search_index.by_path.update(sub.by_path)
            search_index.by_name_key.update(sub.by_name_key)

    resolve_callee_paths(ranks, search_index)

    to_convert: list[Path] = []
    seen: set[str] = set()
    for rank in ranks:
        if rank.resolved_path is None:
            continue
        key = str(rank.resolved_path).lower()
        if key in project_keys or key in seen:
            continue
        seen.add(key)
        to_convert.append(rank.resolved_path)

    return to_convert, ranks


def default_search_roots(business_root: Path) -> list[Path]:
    """Heuristic: StarSim tool VI directories relative to repo."""
    roots: list[Path] = []
    for parent in [business_root, *business_root.parents]:
        for name in ("Source_code", "StarSim", "StarSimFPGA"):
            candidate = parent / name
            if candidate.is_dir():
                roots.append(candidate)
        if (parent / "Source_code").is_dir():
            roots.append(parent / "Source_code")
            break
    return list(dict.fromkeys(roots))
