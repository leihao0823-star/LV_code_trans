"""LLM 代码补丁：对生成结果做有界替换（非全量重写）。"""

from .llm_patch import CodePatch, PatchKind, apply_patches

__all__ = ["CodePatch", "PatchKind", "apply_patches"]
