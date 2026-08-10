"""Hash-checked LLM patch plans for surgical generated-code fixes."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from enum import Enum


class PatchKind(str, Enum):
    REPLACE_NODE = "replace_node"
    REPLACE_FUNCTION = "replace_function"
    INSERT_STATE = "insert_state"
    ADD_IMPORT = "add_import"


class PatchApplyError(ValueError):
    """Raised when an LLM patch cannot be applied unambiguously and safely."""


@dataclass
class CodePatch:
    kind: PatchKind
    target: str
    content: str
    reason: str = ""

    def to_dict(self) -> dict:
        value = asdict(self)
        value["kind"] = self.kind.value
        return value


@dataclass
class PatchPlan:
    vi_path: str
    patches: list[CodePatch] = field(default_factory=list)
    baseline_sha256: str = ""
    max_changed_lines: int = 120

    def to_dict(self) -> dict:
        return {
            "vi_path": self.vi_path,
            "baseline_sha256": self.baseline_sha256,
            "max_changed_lines": self.max_changed_lines,
            "patches": [patch.to_dict() for patch in self.patches],
        }


def apply_patches(source: str, plan: PatchPlan) -> str:
    """Apply only unique, bounded patches against the declared baseline."""

    if plan.baseline_sha256:
        actual = hashlib.sha256(source.encode("utf-8")).hexdigest()
        if actual != plan.baseline_sha256:
            raise PatchApplyError("patch baseline hash does not match generated source")
    result = source
    for patch in plan.patches:
        if patch.kind in {PatchKind.REPLACE_FUNCTION, PatchKind.REPLACE_NODE}:
            _require_unique(result, patch.target)
            result = result.replace(patch.target, patch.content, 1)
        elif patch.kind == PatchKind.INSERT_STATE:
            _require_unique(result, patch.target)
            insertion = patch.target + ("\n" if not patch.target.endswith("\n") else "") + patch.content
            result = result.replace(patch.target, insertion, 1)
        elif patch.kind == PatchKind.ADD_IMPORT:
            result = _add_import(result, patch.content)
        else:  # Defensive for future enum extensions.
            raise PatchApplyError("unsupported patch kind: {}".format(patch.kind))
    changed = _changed_lines(source, result)
    if changed > max(0, int(plan.max_changed_lines)):
        raise PatchApplyError(
            "patch changes {} lines, exceeding limit {}".format(
                changed,
                plan.max_changed_lines,
            )
        )
    return result


def _require_unique(source: str, target: str) -> None:
    if not target:
        raise PatchApplyError("patch target cannot be empty")
    count = source.count(target)
    if count != 1:
        raise PatchApplyError("patch target must match exactly once; matched {} times".format(count))


def _add_import(source: str, content: str) -> str:
    line = content.strip()
    if not line.startswith(("import ", "from ")) or "\n" in line:
        raise PatchApplyError("add_import content must be one import statement")
    if line in source.splitlines():
        return source
    lines = source.splitlines(keepends=True)
    insert_at = 0
    if lines and lines[0].startswith("#!"):
        insert_at = 1
    while insert_at < len(lines) and lines[insert_at].startswith("from __future__ import "):
        insert_at += 1
    lines.insert(insert_at, line + "\n")
    return "".join(lines)


def _changed_lines(before: str, after: str) -> int:
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    common = min(len(before_lines), len(after_lines))
    changed = sum(1 for index in range(common) if before_lines[index] != after_lines[index])
    return changed + abs(len(before_lines) - len(after_lines))
