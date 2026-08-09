#!/usr/bin/env python3
"""Discover and stratify installed NI example VIs for LVGraph validation."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_EXAMPLES_ROOT = Path(
    os.environ.get(
        "LV_EXAMPLES_ROOT",
        r"C:\Program Files (x86)\National Instruments\LabVIEW 2020\examples",
    )
)


@dataclass(frozen=True)
class CategoryRule:
    name: str
    preferred_names: tuple[str, ...]
    keywords: tuple[str, ...]


CATEGORY_RULES = (
    CategoryRule(
        "numeric",
        ("C to F.vi", "Numeric Functions.vi"),
        ("numeric", "mathematics", "formula", "temperature", "addition"),
    ),
    CategoryRule(
        "string_path",
        ("Array to Spreadsheet String.vi", "String Length.vi", "Concatenate Strings.vi"),
        ("string", "path", "spreadsheet", "format"),
    ),
    CategoryRule(
        "array",
        ("Build Array.vi", "Replace Array Elements.vi", "Separate Array Values.vi"),
        ("array", "matrix"),
    ),
    CategoryRule(
        "boolean",
        ("Boolean Functions.vi",),
        ("boolean", "logic", "and", "or", "not"),
    ),
    CategoryRule(
        "comparison",
        ("Comparison Functions.vi",),
        ("comparison", "equal", "greater", "less"),
    ),
    CategoryRule(
        "cluster",
        ("Array to Cluster.vi", "Get XY Cluster.vi", "Bundle Unbundle.vi"),
        ("cluster", "bundle", "unbundle"),
    ),
    CategoryRule(
        "collections",
        ("Map Collection - Word Counting.vi", "Set Collection - Word Counting.vi"),
        ("collections", "map", "set"),
    ),
    CategoryRule(
        "control_flow",
        ("Case Structure - Selector Data Types.vi", "VI Scripting with Structures - For Loop.vi", "While Loop.vi"),
        ("for loop", "while loop", "case structure", "sequence structure", "structures"),
    ),
    CategoryRule(
        "state",
        ("Running Average with Shift Registers.vi", "Shift Register Delay.vi"),
        ("shift register", "feedback node", "running average"),
    ),
    CategoryRule(
        "file_io_waveform",
        ("Waveform - Get Time Array.vi", "Waveform - Create.vi", "Read Write File.vi"),
        ("file io", "file i-o", "waveform", "read file", "write file"),
    ),
    CategoryRule(
        "application_control_scripting",
        ("Using the VI Activation Event for VI Scripting.vi",),
        ("application control", "vi scripting", "property node", "invoke node"),
    ),
    CategoryRule(
        "unsupported_dynamic",
        (),
        ("event structure", "dynamic", "express", "xnode", "channel"),
    ),
)
_PREFERRED_CATEGORY = {
    name.casefold(): rule.name
    for rule in CATEGORY_RULES
    for name in rule.preferred_names
}


def _score(path: Path, root: Path, rule: CategoryRule) -> tuple[int, str]:
    relative = path.relative_to(root).as_posix()
    lowered = relative.casefold()
    preferred = {name.casefold(): index for index, name in enumerate(rule.preferred_names)}
    filename = path.name.casefold()
    if filename in preferred:
        index = preferred[filename]
        return 10000 - index, f"preferred filename: {rule.preferred_names[index]}"
    if filename in _PREFERRED_CATEGORY and _PREFERRED_CATEGORY[filename] != rule.name:
        return 0, ""
    matches = [keyword for keyword in rule.keywords if keyword.casefold() in lowered]
    if not matches:
        return 0, ""
    score = 1000 + 100 * len(matches) - len(path.relative_to(root).parts)
    return score, "keywords: " + ", ".join(matches)


def build_manifest(
    examples_root: Path,
    *,
    max_per_category: int = 3,
) -> dict:
    root = examples_root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"NI examples directory does not exist: {root}")
    all_vis = sorted(
        (path.resolve() for path in root.rglob("*.vi") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix().casefold(),
    )
    selected_paths: set[Path] = set()
    selected: list[dict] = []
    categories: dict[str, dict] = {}
    for rule in CATEGORY_RULES:
        ranked = []
        for path in all_vis:
            if path in selected_paths:
                continue
            score, reason = _score(path, root, rule)
            if score:
                ranked.append((score, path, reason))
        ranked.sort(
            key=lambda item: (
                -item[0],
                item[1].relative_to(root).as_posix().casefold(),
            )
        )
        chosen = ranked[:max_per_category]
        categories[rule.name] = {
            "candidate_count": len(ranked),
            "selected_count": len(chosen),
        }
        for score, path, reason in chosen:
            selected_paths.add(path)
            selected.append(
                {
                    "category": rule.name,
                    "path": str(path),
                    "relative_path": path.relative_to(root).as_posix(),
                    "name": path.name,
                    "selection_score": score,
                    "selection_reason": reason,
                    "preflight": "pending_com",
                }
            )
    return {
        "manifest_version": 1,
        "examples_root": str(root),
        "discovered_vi_count": len(all_vis),
        "selected_vi_count": len(selected),
        "max_per_category": max_per_category,
        "categories": categories,
        "selected": selected,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a machine-local NI examples manifest for LVGraph validation"
    )
    parser.add_argument("--examples-root", type=Path, default=DEFAULT_EXAMPLES_ROOT)
    parser.add_argument("--max-per-category", type=int, default=3)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "output" / "lvgraph_validation" / "ni_examples_manifest.json",
    )
    args = parser.parse_args()
    if args.max_per_category < 1:
        parser.error("--max-per-category must be at least 1")
    manifest = build_manifest(
        args.examples_root,
        max_per_category=args.max_per_category,
    )
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(output)
    print(
        f"discovered={manifest['discovered_vi_count']} "
        f"selected={manifest['selected_vi_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
