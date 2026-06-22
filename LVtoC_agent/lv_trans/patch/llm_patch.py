"""LLM Patch mode — surgical fixes instead of whole-file rewrite."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class PatchKind(str, Enum):
    REPLACE_NODE = "replace_node"
    REPLACE_FUNCTION = "replace_function"
    INSERT_STATE = "insert_state"
    ADD_IMPORT = "add_import"


@dataclass
class CodePatch:
    kind: PatchKind
    target: str
    content: str
    reason: str = ""


@dataclass
class PatchPlan:
    vi_path: str
    patches: list[CodePatch] = field(default_factory=list)


def apply_patches(source: str, plan: PatchPlan) -> str:
    """Apply patch plan to generated source (minimal diff)."""
    result = source
    for patch in plan.patches:
        if patch.kind == PatchKind.REPLACE_FUNCTION and patch.target in result:
            # placeholder: full function replace via marker
            result = result.replace(patch.target, patch.content)
        elif patch.kind == PatchKind.INSERT_STATE:
            result += f"\n# state insert: {patch.content}\n"
    return result
