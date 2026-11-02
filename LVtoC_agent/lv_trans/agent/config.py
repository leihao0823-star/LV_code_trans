"""First-acceptance configuration; no settings reads during agent execution."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from .contracts import freeze, thaw
from ..contracts.model import CredentialLease, FrozenModelProfile, credential_identity
from ..llm.defaults import MODEL_EXECUTION_FIELDS
from .skills import BUILTIN_SKILL_IDS, PHASES, ResolvedSkill

PROMPT_CONTRACT_VERSION = "2"
TOOL_CONTRACT_VERSION = "1"
AGENT_DEFAULTS = {
    "supplemental_prompt": "",
    "enabled_skill_ids": list(BUILTIN_SKILL_IDS),
    # Absolute configured ceilings intersect the original phase-specific caps:
    # normal 8/32, full analysis 16/64, nested SubVI 24/128.
    "max_agent_rounds": 24,
    "max_tool_calls": 128,
    "context_budget_chars": 96000,
}
_AGENT_RANGES = {"max_agent_rounds": (1, 24), "max_tool_calls": (1, 128),
                 "context_budget_chars": (16000, 120000)}


def canonical_agent_fields(patch: Mapping[str, Any], current: Mapping[str, Any] = None) -> Dict[str, Any]:
    if not isinstance(patch, Mapping) or set(patch) - set(AGENT_DEFAULTS):
        raise ValueError("Unknown agent setting")
    result = {key: thaw(freeze(value)) for key, value in AGENT_DEFAULTS.items()}
    if current is not None:
        if not isinstance(current, Mapping) or set(current) - set(AGENT_DEFAULTS):
            raise ValueError("Unknown agent setting")
        result.update(thaw(current))
    result.update(thaw(patch))
    text = result["supplemental_prompt"]
    if not isinstance(text, str) or len(text) > 8192 or "\x00" in text:
        raise ValueError("Supplemental prompt must be at most 8192 characters")
    enabled = result["enabled_skill_ids"]
    if not isinstance(enabled, (list, tuple)) or any(not isinstance(item, str) for item in enabled):
        raise ValueError("enabled_skill_ids must be an array of skill identifiers")
    if len(set(enabled)) != len(enabled) or set(enabled) - set(BUILTIN_SKILL_IDS):
        raise ValueError("Unknown or duplicate enabled skill")
    result["enabled_skill_ids"] = list(enabled)
    for key, (lower, upper) in _AGENT_RANGES.items():
        value = result[key]
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError("{} must be an integer in {}..{}".format(key, lower, upper))
    return result


@dataclass(frozen=True)
class EffectiveRunConfig:
    chat_fields: Mapping[str, Any] = field(default_factory=dict, repr=False)
    agent_fields: Mapping[str, Any] = field(default_factory=dict, repr=False)
    agent_mode: str = "auto"
    vi_permission_mode: str = "ask"
    approved_paths: Tuple[str, ...] = field(default_factory=tuple, repr=False)
    approved_folders: Tuple[str, ...] = field(default_factory=tuple, repr=False)
    skills: Tuple[ResolvedSkill, ...] = field(default_factory=tuple, repr=False)
    chat_revision: int = 0
    agent_revision: int = 0
    policy_revision: int = 0
    phase: str = "main"
    api_key: str = field(default="", repr=False, compare=False)
    model_profile: Optional[FrozenModelProfile] = field(default=None, init=False, repr=False)
    credential_lease: Optional[CredentialLease] = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.agent_mode not in ("manual", "edit", "plan", "auto"):
            raise ValueError("Unknown agent mode")
        if self.vi_permission_mode not in ("ask", "auto", "full"):
            raise ValueError("Unknown VI permission mode")
        if self.phase not in PHASES:
            raise ValueError("Unknown agent phase")
        for revision in (self.chat_revision, self.agent_revision, self.policy_revision):
            if type(revision) is not int or revision < 0:
                raise ValueError("Configuration revisions must be nonnegative integers")
        for paths in (self.approved_paths, self.approved_folders):
            if isinstance(paths, str) or any(not isinstance(path, str) or not path for path in paths):
                raise ValueError("Approved resources must be sequences of nonempty paths")
        if not isinstance(self.api_key, str):
            raise ValueError("Credential binding must be a string")
        credential_fields = {"apikey", "secret", "token", "authorization", "password", "credential", "bearer"}
        normalized_keys = {str(key).lower().replace("_", "").replace("-", "") for key in self.chat_fields}
        if normalized_keys & credential_fields:
            raise ValueError("Credentials must use the execution-only binding")
        object.__setattr__(self, "chat_fields", freeze(self.chat_fields))
        object.__setattr__(self, "agent_fields", freeze(canonical_agent_fields(self.agent_fields)))
        object.__setattr__(self, "approved_paths", tuple(self.approved_paths))
        object.__setattr__(self, "approved_folders", tuple(self.approved_folders))
        object.__setattr__(self, "skills", tuple(self.skills))
        enabled = self.agent_fields["enabled_skill_ids"]
        ids = set()
        for skill in self.skills:
            if not isinstance(skill, ResolvedSkill) or skill.id not in enabled or skill.id in ids:
                raise ValueError("Invalid frozen skill selection")
            if self.phase not in skill.phases:
                raise ValueError("Skill does not apply to run phase")
            ids.add(skill.id)

    @property
    def digest(self) -> str:
        # The public digest is a fingerprint, not a serialized execution snapshot.
        # Credentials remain only in the captured object and never enter provenance.
        material = {"chat": thaw(self.chat_fields), "agent": thaw(self.agent_fields),
                    "mode": self.agent_mode, "vi_mode": self.vi_permission_mode,
                    "paths": self.approved_paths, "folders": self.approved_folders,
                    "skills": [(skill.id, skill.version, skill.digest) for skill in self.skills],
                    "revisions": [self.chat_revision, self.agent_revision, self.policy_revision],
                    "phase": self.phase, "prompt": PROMPT_CONTRACT_VERSION,
                    "tools": TOOL_CONTRACT_VERSION,
                    "model_profile": self.model_profile.to_dict() if self.model_profile is not None else None}
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def summary(self) -> Dict[str, Any]:
        summary = {key: self.chat_fields[key] for key in
                   ("provider", "model", "reasoning_effort", "thinking_enabled") if key in self.chat_fields}
        summary.update({"agent_mode": self.agent_mode, "vi_permission_mode": self.vi_permission_mode,
                        "chat_revision": self.chat_revision, "agent_revision": self.agent_revision,
                        "policy_revision": self.policy_revision, "effective_config_digest": self.digest,
                        "prompt_version": PROMPT_CONTRACT_VERSION, "tool_contract_version": TOOL_CONTRACT_VERSION,
                        "phase": self.phase, "skill_count": len(self.skills),
                        "skill_versions": [{"id": item.id, "version": item.version, "digest": item.digest}
                                           for item in self.skills]})
        return summary

    def derive_phase(self, phase: str) -> "EffectiveRunConfig":
        if phase not in PHASES:
            raise ValueError("Unknown agent phase")
        derived = replace(self, phase=phase, skills=tuple(skill for skill in self.skills if phase in skill.phases))
        # A phase-only child shares the captured credential lifetime and values.
        object.__setattr__(derived, "model_profile", self.model_profile)
        object.__setattr__(derived, "credential_lease", self.credential_lease)
        return derived


@dataclass(frozen=True)
class _CapturedRunConfig(EffectiveRunConfig):
    """Internal canonical capture; public legacy input stays unparsed."""

    def __post_init__(self) -> None:
        super().__post_init__()
        required = {"provider", "model", "base_url", "protocol", "reasoning_effort",
                    "thinking_enabled"} | set(MODEL_EXECUTION_FIELDS)
        if not required.issubset(self.chat_fields):
            raise ValueError("Incomplete captured model fields")
        profile = FrozenModelProfile.from_chat_fields(self.chat_fields, self.agent_mode)
        lease = CredentialLease(self.api_key, domain="chat", provider=profile.provider,
                                service_identity=credential_identity(profile.provider, profile.base_url))
        object.__setattr__(self, "model_profile", profile)
        object.__setattr__(self, "credential_lease", lease)
