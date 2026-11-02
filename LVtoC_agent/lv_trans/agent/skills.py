"""Versioned, packaged skills: text resources, not executable plugins."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .tool_definitions import TOOL_DEFINITIONS

SKILL_CATALOG_VERSION = "1"
_SKILL_TOOL_DEFINITIONS = tuple(sorted(TOOL_DEFINITIONS, key=lambda item: item.skill_order))
READ_TOOLS = tuple(item.name for item in _SKILL_TOOL_DEFINITIONS if not item.writes_code)
WRITE_TOOLS = tuple(item.name for item in _SKILL_TOOL_DEFINITIONS if item.writes_code)
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS
PHASES = ("main", "inspection", "analysis", "synthesis", "refinement", "conversion", "review")
MAX_SELECTED_SKILLS = 5


class SkillError(ValueError):
    """Invalid selection or unavailable packaged resource; never grants access."""


@dataclass(frozen=True)
class ResolvedSkill:
    id: str
    title: str
    description: str
    version: str
    digest: str
    phases: Tuple[str, ...]
    allowed_tools: Tuple[str, ...]
    content: str = field(repr=False)
    fragment_budget: int = 2400

    def __post_init__(self) -> None:
        object.__setattr__(self, "phases", tuple(self.phases))
        object.__setattr__(self, "allowed_tools", tuple(self.allowed_tools))
        if not self.content.strip() or len(self.content) > self.fragment_budget:
            raise SkillError("Skill exceeds its declared fragment budget")
        if set(self.allowed_tools) - set(ALL_TOOLS):
            raise SkillError("Skill references an unknown tool")
        if set(self.phases) - set(PHASES):
            raise SkillError("Skill references an unknown phase")

    def metadata(self) -> Dict[str, Any]:
        return {"id": self.id, "title": self.title, "description": self.description,
                "version": self.version, "digest": self.digest,
                "phases": list(self.phases), "allowed_tools": list(self.allowed_tools),
                "fragment_budget": self.fragment_budget}


@dataclass(frozen=True)
class _SkillSpec:
    id: str
    title: str
    description: str
    phases: Tuple[str, ...]
    allowed_tools: Tuple[str, ...]
    version: str = "1.0.0"
    fragment_budget: int = 2400


_SPECS = (
    _SkillSpec("vi-inspection", "VI 检查", "根据实际提取结果检查结构、依赖和覆盖范围；不执行转换。",
               ("main", "inspection", "analysis"), READ_TOOLS),
    _SkillSpec("analysis-plan", "分析规划", "建立有证据的解析或转换计划，明确缺失信息与验证步骤。",
               ("main", "analysis", "synthesis"), READ_TOOLS),
    _SkillSpec("python-conversion", "Python 转换", "遵循本轮明确的 Python 转换意图，生成后核对结构与限制。",
               ("main", "conversion", "refinement"), ALL_TOOLS),
    _SkillSpec("c-conversion", "C 转换", "遵循本轮明确的 C 转换意图，区分生成、编译和行为验证。",
               ("main", "conversion", "refinement"), ALL_TOOLS),
    _SkillSpec("result-review", "结果核查", "核对实际产物与提取证据，不把生成成功解释为行为等价。",
               ("main", "review", "synthesis", "refinement"), READ_TOOLS),
)
BUILTIN_SKILL_IDS = tuple(spec.id for spec in _SPECS)


class SkillRegistry:
    """Only resolves this catalog. No directory scanning, downloads or eval."""

    def __init__(self) -> None:
        self._specs = {spec.id: spec for spec in _SPECS}

    def _load(self, skill_id: str) -> ResolvedSkill:
        spec = self._specs[skill_id]
        try:
            # open_text is available in Python 3.8 and works in wheel/frozen bundles.
            with resources.open_text("lv_trans.agent.resources", skill_id + ".txt", encoding="utf-8") as stream:
                content = stream.read()
        except (OSError, ImportError, UnicodeError) as error:
            raise SkillError("Skill resource unavailable: " + skill_id) from error
        if not content.strip() or len(content) > spec.fragment_budget:
            raise SkillError("Skill resource exceeds its declared budget: " + skill_id)
        material = {"id": spec.id, "version": spec.version, "content": content,
                    "phases": spec.phases, "allowed_tools": spec.allowed_tools,
                    "fragment_budget": spec.fragment_budget}
        digest = hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return ResolvedSkill(id=spec.id, title=spec.title, description=spec.description,
                             version=spec.version, digest=digest, phases=spec.phases,
                             allowed_tools=spec.allowed_tools, content=content,
                             fragment_budget=spec.fragment_budget)

    def catalog(self) -> List[Dict[str, Any]]:
        return [self._load(spec.id).metadata() for spec in _SPECS]

    def resolve(self, skill_ids: Sequence[str], enabled_ids: Optional[Sequence[str]] = None,
                phase: str = "main") -> Tuple[ResolvedSkill, ...]:
        if isinstance(skill_ids, str) or not isinstance(skill_ids, (list, tuple)):
            raise SkillError("Skill selection must be an array")
        if len(skill_ids) > MAX_SELECTED_SKILLS:
            raise SkillError("Too many skills selected")
        if phase not in PHASES:
            raise SkillError("Unknown agent phase")
        if enabled_ids is not None and (isinstance(enabled_ids, str) or
                not isinstance(enabled_ids, (list, tuple)) or
                any(not isinstance(item, str) for item in enabled_ids)):
            raise SkillError("Enabled skills must be an array")
        enabled = set(BUILTIN_SKILL_IDS if enabled_ids is None else enabled_ids)
        if enabled - set(BUILTIN_SKILL_IDS):
            raise SkillError("Unknown enabled skill")
        selected = set()
        result = []
        for skill_id in skill_ids:
            if not isinstance(skill_id, str) or skill_id not in self._specs:
                raise SkillError("Unknown skill")
            if skill_id in selected:
                raise SkillError("Duplicate skill: " + skill_id)
            selected.add(skill_id)
            if skill_id not in enabled:
                raise SkillError("Disabled skill: " + skill_id)
            skill = self._load(skill_id)
            if phase not in skill.phases:
                raise SkillError("Skill is not applicable to phase: " + skill_id)
            result.append(skill)
        return tuple(result)
