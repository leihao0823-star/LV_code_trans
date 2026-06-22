"""SCC detection result → conversion strategy (no module merging)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class SccStrategy(str, Enum):
    NONE = "none"  # acyclic single VI
    FORWARD_DECL = "forward_decl"  # mutual recursion → C forward declarations
    STATE_MACHINE = "state_machine"  # Init/Run/Stop cycle → state machine class
    ACTION_ENGINE = "action_engine"  # Action engine cycle → class + methods
    CLASS = "class"  # generic OO bundle


@dataclass
class ClassifiedScc:
    vi_paths: list[Path]
    group_id: str
    strategy: SccStrategy
    notes: str = ""


_STATE_MACHINE_STEMS = re.compile(r"\b(init|run|stop|error|idle|shutdown)\b", re.I)
_ACTION_STEMS = re.compile(r"\b(read|write|open|close|action)\b", re.I)


def classify_scc(vi_paths: list[Path], pseudo_by_stem: dict[str, str] | None = None) -> SccStrategy:
    """
    Classify a strongly connected component — detect only, do NOT merge modules.

    Each VI still emits its own file; strategy guides codegen (forward decl, class, etc.).
    """
    if len(vi_paths) <= 1:
        return SccStrategy.NONE

    stems = [p.stem.lower() for p in vi_paths]
    blob = " ".join(stems)
    if pseudo_by_stem:
        blob += " " + " ".join(pseudo_by_stem.get(p.stem, "") for p in vi_paths).lower()

    sm_hits = sum(1 for s in stems if _STATE_MACHINE_STEMS.search(s))
    if sm_hits >= 2 or ("init" in blob and "run" in blob):
        return SccStrategy.STATE_MACHINE

    ae_hits = sum(1 for s in stems if _ACTION_STEMS.search(s))
    if ae_hits >= 2 or "action" in blob:
        return SccStrategy.ACTION_ENGINE

    if len(vi_paths) == 2:
        return SccStrategy.FORWARD_DECL

    return SccStrategy.CLASS


def classify_scc_group(
    group_id: str,
    vi_paths: list[Path],
    pseudo_by_stem: dict[str, str] | None = None,
) -> ClassifiedScc:
    strategy = classify_scc(vi_paths, pseudo_by_stem)
    notes = {
        SccStrategy.FORWARD_DECL: "Emit forward declarations; keep one file per VI",
        SccStrategy.STATE_MACHINE: "Model as state machine class with transitions",
        SccStrategy.ACTION_ENGINE: "Model as action-engine class",
        SccStrategy.CLASS: "Group under namespace; separate files per VI",
        SccStrategy.NONE: "Acyclic",
    }[strategy]
    return ClassifiedScc(
        vi_paths=sorted(vi_paths, key=lambda p: p.name),
        group_id=group_id,
        strategy=strategy,
        notes=notes,
    )
