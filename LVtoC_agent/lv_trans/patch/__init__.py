"""LLM code patches with hash and change-budget enforcement."""

from .llm_patch import (
    CodePatch,
    PatchApplyError,
    PatchKind,
    PatchPlan,
    apply_patches,
)

__all__ = [
    "CodePatch",
    "PatchApplyError",
    "PatchKind",
    "PatchPlan",
    "apply_patches",
]
