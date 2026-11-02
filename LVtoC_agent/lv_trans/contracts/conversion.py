"""Validated immutable copy of the eleven legacy conversion settings."""
from __future__ import annotations

import json

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional, Tuple

from .errors import ConversionBooleanError, ConversionConfigError
from .errors import (DomainDiagnostic, InternalContractError, require_choice,
                     require_count, require_mapping, require_text, require_tuple)
from .targets import TargetLanguage
from ..lowering.mode import ConversionMode
from .model import FrozenModelProfile


def _require_boolean(name: str, value: object) -> None:
    if type(value) is not bool:
        raise ConversionBooleanError(f"{name} must be a boolean")


def validate_conversion_options(value) -> None:
    for name in ("recursive", "force", "resume", "use_ai", "run_golden", "deps_first"):
        _require_boolean(name, getattr(value, name))
    for name, enum_type in (("target", TargetLanguage), ("mode", ConversionMode)):
        if not isinstance(getattr(value, name), enum_type):
            raise ConversionConfigError(f"{name} must be a {enum_type.__name__}")
    if (not isinstance(value.output_dir, Path)
            or not str(value.output_dir).strip() or "\x00" in str(value.output_dir)):
        raise ConversionConfigError("output_dir must be a Path without NUL or blank content")
    for name, minimum in (("max_retries", 1), ("top_callees", 0)):
        budget = getattr(value, name)
        if type(budget) is not int:
            raise ConversionConfigError(f"{name} must be an integer")
        if budget < minimum:
            raise ConversionConfigError(f"{name} must be at least {minimum}", code="out_of_range")



@dataclass(frozen=True)
class ConversionOptions:
    target: TargetLanguage = TargetLanguage.PYTHON
    output_dir: Path = Path("output")
    recursive: bool = True
    force: bool = False  # True 时忽略 registry，强制重转
    resume: bool = False  # 断点续跑：跳过 registry 中仍新鲜的条目
    max_retries: int = 3  # 批量总尝试次数，至少一次；不是额外重试次数
    use_ai: bool = True
    run_golden: bool = False
    mode: ConversionMode = ConversionMode.DEV
    deps_first: bool = False
    top_callees: int = 20  # 0 保留不选择优先依赖的语义

    def __post_init__(self) -> None:
        validate_conversion_options(self)

    @classmethod
    def from_configuration(cls, configuration) -> "ConversionOptions":
        return cls(**{item.name: getattr(configuration, item.name) for item in fields(cls)})

    def to_dict(self) -> dict:
        """Serialize the eleven settings without writing a configuration file."""
        return {
            "target": self.target.value,
            "output_dir": str(self.output_dir),
            "recursive": self.recursive,
            "force": self.force,
            "resume": self.resume,
            "max_retries": self.max_retries,
            "use_ai": self.use_ai,
            "run_golden": self.run_golden,
            "mode": self.mode.value,
            "deps_first": self.deps_first,
            "top_callees": self.top_callees,
        }


INTERNAL_SCHEMA = 'w2-internal-v1'
STAGES = ('extract', 'semantic', 'codegen', 'optimize', 'review', 'golden')
STATUSES = ('success', 'failed', 'degraded', 'cancelled', 'not_implemented')


def _hash(value):
    if value is not None and (type(value) is not str or len(value) != 64
                             or any(char not in '0123456789abcdef' for char in value)):
        raise InternalContractError('Invalid sha256')


def _list(value, parser):
    if type(value) is not list:
        raise InternalContractError('JSON sequence must be a list')
    return tuple(parser(item) for item in value)


def _target(value):
    if type(value) is not str or value not in ('python', 'c'):
        raise InternalContractError('Invalid target')
    return TargetLanguage(value)


def _options(value):
    require_mapping(value, tuple(item.name for item in fields(ConversionOptions)))
    values = dict(value)
    values['target'] = _target(values['target'])
    require_text(values['output_dir'], 'output_dir')
    values['output_dir'] = Path(values['output_dir'])
    require_choice(values['mode'], tuple(mode.value for mode in ConversionMode), 'mode')
    values['mode'] = ConversionMode(values['mode'])
    return ConversionOptions(**values)


@dataclass(frozen=True)
class SourceSelection:
    kind: str
    paths: Tuple[str, ...]

    def __post_init__(self):
        require_choice(self.kind, ('single', 'list', 'directory'), 'source kind')
        require_tuple(self.paths, str, 'paths', nonempty=True, unique=True)
        for path in self.paths:
            require_text(path, 'path')
        if self.kind != 'list' and len(self.paths) != 1:
            raise InternalContractError('Single/directory requires exactly one path')

    def to_dict(self):
        return {'kind': self.kind, 'paths': list(self.paths)}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('kind', 'paths'))
        return cls(value['kind'], _list(value['paths'], lambda item: item))


@dataclass(frozen=True)
class PolicyRef:
    kind: str
    identity: str
    revision: Optional[int]

    def __post_init__(self):
        require_choice(self.kind, ('accepted-workbench', 'legacy-desktop', 'legacy-cli'), 'policy kind')
        require_text(self.identity, 'policy identity')
        if self.revision is not None:
            require_count(self.revision, 'revision')

    def to_dict(self):
        return {'kind': self.kind, 'identity': self.identity, 'revision': self.revision}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('kind', 'identity', 'revision'))
        return cls(value['kind'], value['identity'], value['revision'])


@dataclass(frozen=True)
class ConversionRequest:
    schema: str
    request_id: str
    source: SourceSelection
    targets: Tuple[TargetLanguage, ...]
    options: ConversionOptions
    policy_ref: PolicyRef
    operation: str

    def __post_init__(self):
        require_choice(self.schema, (INTERNAL_SCHEMA,), 'schema')
        require_text(self.request_id, 'request_id')
        if type(self.source) is not SourceSelection or type(self.options) is not ConversionOptions:
            raise InternalContractError('Invalid conversion input objects')
        if type(self.policy_ref) is not PolicyRef:
            raise InternalContractError('Invalid policy reference')
        require_tuple(self.targets, TargetLanguage, 'targets', nonempty=True, unique=True)
        require_choice(self.operation, ('extract', 'generate', 'validate'), 'operation')

    def to_dict(self):
        return {'schema': self.schema, 'request_id': self.request_id,
                'source': self.source.to_dict(), 'targets': [target.value for target in self.targets],
                'options': self.options.to_dict(), 'policy_ref': self.policy_ref.to_dict(),
                'operation': self.operation}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('schema', 'request_id', 'source', 'targets', 'options', 'policy_ref', 'operation'))
        return cls(value['schema'], value['request_id'], SourceSelection.from_dict(value['source']),
                   _list(value['targets'], _target), _options(value['options']),
                   PolicyRef.from_dict(value['policy_ref']), value['operation'])


@dataclass(frozen=True)
class MaterialRef:
    state: str
    source_identity: str
    role: str
    sha256: Optional[str]

    def __post_init__(self):
        require_choice(self.state, ('pending', 'ready'), 'material state')
        require_text(self.source_identity, 'source identity')
        require_choice(self.role, ('pseudo', 'inspection', 'logic-tree'), 'material role')
        _hash(self.sha256)
        if (self.state == 'ready') != (self.sha256 is not None):
            raise InternalContractError('Material state and hash disagree')

    def to_dict(self):
        return {'state': self.state, 'source_identity': self.source_identity,
                'role': self.role, 'sha256': self.sha256}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('state', 'source_identity', 'role', 'sha256'))
        return cls(value['state'], value['source_identity'], value['role'], value['sha256'])


@dataclass(frozen=True)
class CandidateArtifactRef:
    path: str
    role: str
    target: TargetLanguage
    stage: str
    sha256: Optional[str]

    def __post_init__(self):
        require_text(self.path, 'candidate path')
        require_choice(self.role, ('candidate', 'diagnostic'), 'candidate role')
        if type(self.target) is not TargetLanguage:
            raise InternalContractError('Invalid candidate target')
        require_choice(self.stage, STAGES, 'stage')
        _hash(self.sha256)

    def to_dict(self):
        return {'path': self.path, 'role': self.role, 'target': self.target.value,
                'stage': self.stage, 'sha256': self.sha256}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('path', 'role', 'target', 'stage', 'sha256'))
        return cls(value['path'], value['role'], _target(value['target']), value['stage'], value['sha256'])


@dataclass(frozen=True)
class CheckObservation:
    kind: str
    state: str
    evidence_ref: Optional[str]

    def __post_init__(self):
        require_choice(self.kind, ('syntax', 'execute', 'compile', 'equivalence'), 'check kind')
        require_choice(self.state, ('passed', 'failed', 'not_run', 'not_implemented'), 'check state')
        if self.evidence_ref is not None:
            require_text(self.evidence_ref, 'evidence_ref')

    def to_dict(self):
        return {'kind': self.kind, 'state': self.state, 'evidence_ref': self.evidence_ref}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('kind', 'state', 'evidence_ref'))
        return cls(value['kind'], value['state'], value['evidence_ref'])


@dataclass(frozen=True)
class TargetResult:
    target: TargetLanguage
    status: str
    checks: Tuple[CheckObservation, ...]

    def __post_init__(self):
        if type(self.target) is not TargetLanguage:
            raise InternalContractError('Invalid result target')
        require_choice(self.status, STATUSES, 'status')
        require_tuple(self.checks, CheckObservation, 'checks')
        if len({check.kind for check in self.checks}) != len(self.checks):
            raise InternalContractError('Duplicate checks')

    def to_dict(self):
        return {'target': self.target.value, 'status': self.status,
                'checks': [check.to_dict() for check in self.checks]}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('target', 'status', 'checks'))
        return cls(_target(value['target']), value['status'], _list(value['checks'], CheckObservation.from_dict))


@dataclass(frozen=True)
class StageResult:
    stage: str
    status: str
    attempts: int
    diagnostics: Tuple[DomainDiagnostic, ...]
    candidates: Tuple[CandidateArtifactRef, ...]

    def __post_init__(self):
        require_choice(self.stage, STAGES, 'stage')
        require_choice(self.status, STATUSES, 'status')
        require_count(self.attempts, 'attempts')
        require_tuple(self.diagnostics, DomainDiagnostic, 'diagnostics')
        require_tuple(self.candidates, CandidateArtifactRef, 'candidates')
        if any(candidate.stage != self.stage for candidate in self.candidates):
            raise InternalContractError('Candidate stage mismatch')

    def to_dict(self):
        return {'stage': self.stage, 'status': self.status, 'attempts': self.attempts,
                'diagnostics': [item.to_dict() for item in self.diagnostics],
                'candidates': [item.to_dict() for item in self.candidates]}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('stage', 'status', 'attempts', 'diagnostics', 'candidates'))
        return cls(value['stage'], value['status'], value['attempts'],
                   _list(value['diagnostics'], DomainDiagnostic.from_dict),
                   _list(value['candidates'], CandidateArtifactRef.from_dict))


@dataclass(frozen=True)
class ConversionOutcome:
    schema: str
    request_id: str
    targets: Tuple[TargetResult, ...]
    stages: Tuple[StageResult, ...]
    diagnostics: Tuple[DomainDiagnostic, ...]
    candidates: Tuple[CandidateArtifactRef, ...]

    def __post_init__(self):
        require_choice(self.schema, (INTERNAL_SCHEMA,), 'schema')
        require_text(self.request_id, 'request_id')
        require_tuple(self.targets, TargetResult, 'targets', nonempty=True)
        if len({item.target for item in self.targets}) != len(self.targets):
            raise InternalContractError('Duplicate result targets')
        require_tuple(self.stages, StageResult, 'stages')
        require_tuple(self.diagnostics, DomainDiagnostic, 'diagnostics')
        require_tuple(self.candidates, CandidateArtifactRef, 'candidates')
        known = {item.target for item in self.targets}
        if (any(item.target not in known for item in self.candidates)
                or any(item.target not in known for stage in self.stages for item in stage.candidates)):
            raise InternalContractError('Candidate outside requested targets')

    def to_dict(self):
        return {'schema': self.schema, 'request_id': self.request_id,
                'targets': [item.to_dict() for item in self.targets],
                'stages': [item.to_dict() for item in self.stages],
                'diagnostics': [item.to_dict() for item in self.diagnostics],
                'candidates': [item.to_dict() for item in self.candidates]}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('schema', 'request_id', 'targets', 'stages', 'diagnostics', 'candidates'))
        return cls(value['schema'], value['request_id'], _list(value['targets'], TargetResult.from_dict),
                   _list(value['stages'], StageResult.from_dict),
                   _list(value['diagnostics'], DomainDiagnostic.from_dict),
                   _list(value['candidates'], CandidateArtifactRef.from_dict))


@dataclass(frozen=True)
class TaskSnapshot:
    request_id: str
    run_id: str
    generation: int
    configuration: Tuple[Tuple[str, str], ...] = field(repr=False)
    skill_hashes: Tuple[Tuple[str, str], ...]
    approved_paths: Tuple[str, ...] = field(repr=False)
    approved_folders: Tuple[str, ...] = field(repr=False)
    capabilities: Tuple[str, ...]
    policy_revision: int
    model_profile: Optional[FrozenModelProfile] = field(repr=False)
    budget_policy_identity: str

    def __post_init__(self):
        for name in ('request_id', 'run_id', 'budget_policy_identity'):
            require_text(getattr(self, name), name)
        require_count(self.generation, 'generation')
        require_count(self.policy_revision, 'policy_revision')
        allowed = ('chat', 'agent', 'agent_mode', 'vi_permission_mode', 'phase',
                   'chat_revision', 'agent_revision', 'effective_config_digest')
        if type(self.configuration) is not tuple or type(self.skill_hashes) is not tuple:
            raise InternalContractError('Snapshot values must be immutable')
        names = []
        for pair in self.configuration:
            if type(pair) is not tuple or len(pair) != 2:
                raise InternalContractError('Invalid snapshot configuration')
            require_choice(pair[0], allowed, 'configuration key')
            require_text(pair[1], 'configuration value')
            names.append(pair[0])
        if len(set(names)) != len(names):
            raise InternalContractError('Duplicate configuration key')
        if set(names) != set(allowed):
            raise InternalContractError('Snapshot configuration is incomplete')
        values = dict(self.configuration)
        def invalid_constant(value):
            raise InternalContractError('Nonfinite snapshot value')
        parsed = {key: json.loads(value, parse_constant=invalid_constant) for key, value in values.items()}
        chat_keys = set(FrozenModelProfile().to_dict()) | {'protocol'}
        agent_keys = {'supplemental_prompt', 'enabled_skill_ids', 'max_agent_rounds',
                      'max_tool_calls', 'context_budget_chars'}
        for key, keys in (('chat', chat_keys), ('agent', agent_keys)):
            if type(parsed[key]) is not dict or set(parsed[key]) - keys:
                raise InternalContractError('Invalid snapshot {}'.format(key))
        if 'protocol' in parsed['chat'] and 'api_protocol' in parsed['chat']:
            raise InternalContractError('Ambiguous protocol aliases')
        chat = FrozenModelProfile().to_dict()
        chat.update(parsed['chat'])
        if 'protocol' in chat:
            chat['api_protocol'] = chat.pop('protocol')
        FrozenModelProfile.from_dict(chat)
        agent = parsed['agent']
        for key in ('max_agent_rounds', 'max_tool_calls', 'context_budget_chars'):
            if key in agent:
                require_count(agent[key], key)
        if 'supplemental_prompt' in agent:
            prompt = agent['supplemental_prompt']
            if type(prompt) is not str or '\x00' in prompt:
                raise InternalContractError('Invalid supplemental prompt')
        if 'enabled_skill_ids' in agent:
            ids = agent['enabled_skill_ids']
            if type(ids) is not list or any(type(item) is not str or not item.strip() for item in ids):
                raise InternalContractError('Invalid enabled skills')
            if len(set(ids)) != len(ids):
                raise InternalContractError('Duplicate enabled skill')
        for key in ('chat_revision', 'agent_revision'):
            require_count(parsed[key], key)
        require_choice(parsed['agent_mode'], ('manual', 'edit', 'plan', 'auto'), 'agent_mode')
        require_choice(parsed['vi_permission_mode'], ('ask', 'auto', 'full'), 'vi_permission_mode')
        require_choice(parsed['phase'], ('main', 'analysis', 'synthesis', 'refinement'), 'phase')
        _hash(parsed['effective_config_digest'])
        if parsed['effective_config_digest'] is None:
            raise InternalContractError('Snapshot digest is required')
        skill_names = []
        for pair in self.skill_hashes:
            if type(pair) is not tuple or len(pair) != 2:
                raise InternalContractError('Invalid skill reference')
            require_text(pair[0], 'skill id')
            _hash(pair[1])
            if pair[1] is None:
                raise InternalContractError('Skill digest is required')
            skill_names.append(pair[0])
        if len(set(skill_names)) != len(skill_names):
            raise InternalContractError('Duplicate skill reference')
        for name in ('approved_paths', 'approved_folders', 'capabilities'):
            value = getattr(self, name)
            require_tuple(value, str, name, unique=True)
            for item in value:
                require_text(item, name)
        if self.model_profile is not None and type(self.model_profile) is not FrozenModelProfile:
            raise InternalContractError('Invalid snapshot profile')
        if self.model_profile is not None:
            FrozenModelProfile.from_dict(self.model_profile.to_dict())

    def to_dict(self):
        return {'request_id': self.request_id, 'run_id': self.run_id, 'generation': self.generation,
                'configuration': dict(self.configuration), 'skill_hashes': dict(self.skill_hashes),
                'approved_paths': list(self.approved_paths), 'approved_folders': list(self.approved_folders),
                'capabilities': list(self.capabilities), 'policy_revision': self.policy_revision,
                'model_profile': self.model_profile.to_dict() if self.model_profile is not None else None,
                'budget_policy_identity': self.budget_policy_identity}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, tuple(item.name for item in fields(cls)))
        if type(value['configuration']) is not dict or type(value['skill_hashes']) is not dict:
            raise InternalContractError('Snapshot configuration and skills require mappings')
        return cls(value['request_id'], value['run_id'], value['generation'],
                   tuple(value['configuration'].items()), tuple(value['skill_hashes'].items()),
                   _list(value['approved_paths'], lambda item: item),
                   _list(value['approved_folders'], lambda item: item),
                   _list(value['capabilities'], lambda item: item), value['policy_revision'],
                   FrozenModelProfile.from_dict(value['model_profile']) if value['model_profile'] is not None else None,
                   value['budget_policy_identity'])
