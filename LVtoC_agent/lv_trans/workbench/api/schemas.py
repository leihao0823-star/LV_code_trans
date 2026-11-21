"""Wire DTO（设计 §7.1：严格 schema，未知字段拒绝）。

只使用 pydantic v1/v2 都支持的最小特性集（字段声明 + ``class Config:
extra = "forbid"``），pin 组合在获准安装时验证（设计 §10.1）。领域模型
（models.py）不依赖 pydantic——本文件是唯一的 wire 边界。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Literal, Union

from pydantic import BaseModel, Field, StrictBool, StrictStr, SecretStr, conint, constr

from ..models import DB_SCHEMA_VERSION, EVENT_SCHEMA_VERSION


class _Strict(BaseModel):
    # extra="forbid" 在 pydantic v1/v2 通用；不可变（v2 frozen / v1
    # allow_mutation）键名不通用且 DTO 是单请求解析产物，这里不声明。
    class Config:
        extra = "forbid"


class StageSelectionRequest(_Strict):
    ticket: constr(strict=True, min_length=1, max_length=128)
    idempotency_key: constr(strict=True, min_length=1, max_length=128)


class StageSelectionResponse(_Strict):
    ticket: str
    stage: Literal['semantic', 'codegen', 'review']
    recipe: str
    status: Literal['waiting', 'queued', 'executing', 'recovered', 'rejected', 'expired', 'cancelled', 'unavailable']
    can_submit: bool
    reason: str
    effects_applied: bool
    published: Literal[False]


class StageChoicesResponse(_Strict):
    conversation_id: str
    request_id: str
    items: List[StageSelectionResponse]
    wait_seconds: float


# -- session / capabilities ------------------------------------------------------


class ExchangeRequest(_Strict):
    nonce: str = Field(min_length=16, max_length=256)


class ExchangeResponse(_Strict):
    token: str
    launch_session: str
    api_schema_version: int = 1
    db_schema_version: int = DB_SCHEMA_VERSION
    event_schema_version: int = EVENT_SCHEMA_VERSION


class CapabilitiesResponse(_Strict):
    api_schema_version: int = 1
    db_schema_version: int = DB_SCHEMA_VERSION
    event_schema_version: int = EVENT_SCHEMA_VERSION
    features: Dict[str, bool]


# -- conversations ----------------------------------------------------------------


class ConversationCreateRequest(_Strict):
    title: str = Field(default="新对话", max_length=200)


class ConversationRenameRequest(_Strict):
    title: str = Field(max_length=200)
    expected_revision: int = Field(ge=0)


class ActiveRunSummaryResponse(_Strict):
    request_id: str
    status: str
    phase: str
    last_sequence: int


class ConversationSummaryResponse(_Strict):
    id: str
    title: str
    created_at: str
    updated_at: str
    revision: int
    deleted: bool = False
    active_run: Optional[ActiveRunSummaryResponse] = None
    has_pending_approval: bool = False


class QuotedMessageResponse(_Strict):
    source_message_id: str
    role: Literal["user", "assistant"]
    content: str
    truncated: bool


class ConversationDetailResponse(ConversationSummaryResponse):
    project_id: Optional[str] = None
    draft_quote: Optional[QuotedMessageResponse] = None
    draft_text: str
    agent_mode: Literal["auto", "plan", "edit", "manual"]
    vi_permission_mode: Literal["ask", "auto", "full"]


class ConversationListResponse(_Strict):
    items: List[ConversationSummaryResponse]
    next_cursor: Optional[str] = None


class MessageResponse(_Strict):
    id: str
    conversation_id: str
    ordinal: int
    request_id: str
    role: str
    kind: str
    payload_version: int
    # Versioned legacy messages/tool_memory have deliberately extensible bodies.
    payload: Dict[str, Any]


class MessageListResponse(_Strict):
    items: List[MessageResponse]
    next_after_ordinal: Optional[int] = None
    next_before_ordinal: Optional[int] = None


class DraftUpdateRequest(_Strict):
    quote_message_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=128)
    text: str = Field(default="", max_length=512 * 1024)
    expected_revision: int = Field(ge=0)


class PolicyUpdateRequest(_Strict):
    agent_mode: Optional[Literal["auto", "plan", "edit", "manual"]] = None
    vi_permission_mode: Optional[Literal["ask", "auto", "full"]] = None
    expected_revision: int = Field(ge=0)


# -- pickers / grants ---------------------------------------------------------------


class PickerRequestModel(_Strict):
    # kind 取值（file/folder）由路由层语义校验，保持 v1/v2 最小特性集。
    kind: str = Field(min_length=1, max_length=16)
    purpose: str = Field(min_length=1, max_length=64)
    conversation_id: str = Field(min_length=1)


class GrantRedeemRequest(_Strict):
    # redeem 是单次消费：必须携带签发时绑定的会话与用途，锁下重验。
    conversation_id: str = Field(min_length=1)
    purpose: str = Field(min_length=1, max_length=64)


class ProjectFolderResponse(_Strict):
    selection_id: str
    display_name: str
    source_path: str


class ProjectCreateRequest(_Strict):
    name: str = Field(min_length=1, max_length=200)
    selection_id: str = Field(min_length=1, max_length=128)


class ProjectUpdateRequest(_Strict):
    name: str = Field(min_length=1, max_length=200)
    selection_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    expected_revision: int = Field(ge=1)


class ProjectDetailResponse(_Strict):
    id: str
    name: str
    source_path: str
    revision: int


class ProjectResponse(_Strict):
    id: str
    name: str
    folder: str
    conversation_ids: List[str]


class ProjectListResponse(_Strict):
    items: List[ProjectResponse]


class ProjectConversationResponse(_Strict):
    conversation: ConversationSummaryResponse


# -- runs ---------------------------------------------------------------------------


class RunCreateRequest(_Strict):
    quote_message_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=1024 * 1024)
    action: Optional[str] = None
    target: Optional[str] = None
    attachment_grant_ids: List[str] = Field(default_factory=list)
    skill_ids: List[str] = Field(default_factory=list)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)


class RunToolResponse(_Strict):
    tool_call_id: str
    tool_name: str
    status: str
    phase: Optional[str] = None
    ok: Optional[bool] = None
    error: Optional[str] = None


class RunProjectionResponse(_Strict):
    status: str = "preparing"
    phase: str = ""
    error: str = ""
    text: str = ""
    reasoning: str = ""
    progress: List[str] = Field(default_factory=list)
    tools: List[RunToolResponse] = Field(default_factory=list)
    pending_approval: Optional[str] = None
    attachments: List[str] = Field(default_factory=list)
    artifact_ids: List[str] = Field(default_factory=list)
    cancel_requested: bool = False
    force_cancel_requested: bool = False
    terminal: bool = False
    last_sequence: int = 0


class RunRecordResponse(_Strict):
    request_id: str
    conversation_id: str
    status: str
    phase: str
    idempotency_key: str
    request_digest: str
    config_summary: Dict[str, Any]
    last_sequence: int
    projection: RunProjectionResponse
    created_at: str
    updated_at: str
    terminal_at: Optional[str] = None


class RunSubmissionResponse(RunRecordResponse):
    # Older/incomplete accepted runs can lack a persisted user row. Never fake
    # that row from submitted text, config, or authorization state.
    user_message: Optional[MessageResponse] = None


class RunResponse(RunRecordResponse):
    high_water: int


class ForceCancelRequest(_Strict):
    challenge_id: str = Field(min_length=1)
    confirmed: bool = False


# -- artifacts ------------------------------------------------------------------------


class ArtifactResponse(_Strict):
    artifact_id: str
    request_id: str
    target: str
    kind: str
    display_name: str
    revision: int
    updated_at: str
    storage_state: Literal['legacy', 'active', 'cache', 'retained', 'orphan', 'expired']


class StoragePolicyFields(_Strict):
    cache_max_bytes: conint(strict=True, ge=1, le=2 ** 50)
    cache_max_files: conint(strict=True, ge=1, le=2 ** 50)
    cache_max_units: conint(strict=True, ge=1, le=2 ** 50)
    cache_ttl_seconds: conint(strict=True, ge=1, le=2 ** 50)
    workspace_max_bytes: conint(strict=True, ge=1, le=2 ** 50)
    workspace_max_files: conint(strict=True, ge=1, le=2 ** 50)
    active_max_bytes: conint(strict=True, ge=1, le=2 ** 50)
    active_max_units: conint(strict=True, ge=1, le=2 ** 50)
    orphan_grace_seconds: conint(strict=True, ge=1, le=2 ** 50)
    sweep_max_units: conint(strict=True, ge=1, le=2 ** 50)
    sweep_max_seconds: conint(strict=True, ge=1, le=2 ** 50)
    sweep_max_files: conint(strict=True, ge=1, le=2 ** 50)


class StoragePolicyRequest(_Strict):
    expected_revision: conint(strict=True, ge=1)
    policy: StoragePolicyFields


class StorageGroupResponse(_Strict):
    units: int
    bytes: int
    files: int


class StorageSnapshotResponse(_Strict):
    revision: int
    policy: StoragePolicyFields
    groups: Dict[Literal['active', 'cache', 'retained', 'orphan', 'deleting'], StorageGroupResponse]
    cleanup_failed: bool


class StorageCleanupResponse(_Strict):
    freed_bytes: int
    freed_files: int
    removed_units: int
    skipped_units: int
    failed_units: int
    pending: bool


class ArtifactListResponse(_Strict):
    items: List[ArtifactResponse]


class DiagnosticNodeResponse(_Strict):
    id: str
    label: str
    root: bool
    requires: List[str]


class DiagnosticUnitResponse(_Strict):
    id: str
    label: str
    target: Literal['python', 'c']
    status: Literal['pending', 'published', 'blocked', 'export_failed']
    reasons: List[str]
    reasons_truncated: bool
    nodes: List[DiagnosticNodeResponse]
    total_nodes: int
    total_edges: int
    dependencies_truncated: bool


class DependencyFrontierResponse(_Strict):
    node_id: str
    label: str
    reason: str


class RuntimeDependencyResponse(_Strict):
    basis: Literal['observed_execution_plan']
    origin: Literal['declared', 'legacy_dependency', 'legacy_guide']
    verification: Literal['unverified']
    observation_count: int
    nodes: List[DiagnosticNodeResponse]
    total_nodes: int
    total_edges: int
    dependencies_truncated: bool
    frontier: List[DependencyFrontierResponse]
    total_frontier: int
    frontier_truncated: bool
    cyclic: bool


class AssessmentHistoryResponse(_Strict):
    basis: Literal['persisted_assessment']
    current_qualification: Literal[False]
    revision: int
    target: Literal['python', 'c']
    label: str
    status: Literal['allowed', 'blocked', 'failed', 'canceled', 'not_requested']
    reasons: List[str]
    reasons_truncated: bool


class ProducerStageResponse(_Strict):
    stage: Literal['extract', 'semantic', 'codegen', 'optimize', 'review', 'golden']
    status: Literal['success', 'failed', 'degraded', 'cancelled', 'not_implemented']
    attempts: int


class ProducerCheckResponse(_Strict):
    kind: Literal['syntax', 'execute', 'compile', 'equivalence']
    state: Literal['passed', 'failed', 'not_run', 'not_implemented']


class ProducerTargetResponse(_Strict):
    target: Literal['python', 'c']
    status: Literal['success', 'failed', 'degraded', 'cancelled', 'not_implemented', 'unknown']
    checks: List[ProducerCheckResponse]


class RuntimeConversionResponse(_Strict):
    basis: Literal['observed_producer']
    current_qualification: Literal[False]
    label: str
    source_kind: Literal['single', 'list', 'directory']
    source_count: int
    scope_cancelled: bool
    targets: List[ProducerTargetResponse]
    stages: List[ProducerStageResponse]
    total_stages: int
    stages_truncated: bool


class RunDiagnosticsResponse(_Strict):
    conversation_id: str
    request_id: str
    availability: Literal['available', 'unavailable']
    observed_at: str
    run_status: str
    dependency_basis: Literal['declared_bundle_manifest', 'unavailable']
    units: List[DiagnosticUnitResponse]
    total_units: int
    units_truncated: bool
    runtime_dependency: Optional[RuntimeDependencyResponse] = None
    runtime_conversion: Optional[RuntimeConversionResponse] = None
    assessment_history: List[AssessmentHistoryResponse] = Field(default_factory=list)
    total_assessments: int = 0
    assessment_history_truncated: bool = False
    history_source: Literal['current_owner', 'externally_pinned_snapshot', 'unavailable'] = 'unavailable'


class ArtifactPreviewResponse(_Strict):
    artifact_id: str
    display_name: str
    text: str
    truncated: bool
    size_bytes: int
    revision: int


# -- approvals ------------------------------------------------------------------------


class ApprovalDecisionRequest(_Strict):
    # decision 取值（approved/denied）由路由层映射枚举并拒绝其余值。
    conversation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    decision: str = Field(min_length=1, max_length=16)


# -- settings ---------------------------------------------------------------------------


class SettingsUpdateRequest(_Strict):
    expected_revision: int = Field(ge=0)
    fields: Dict[str, Any]


class AgentSettingsPatch(_Strict):
    supplemental_prompt: Optional[constr(strict=True, max_length=8192)] = None
    enabled_skill_ids: Optional[List[StrictStr]] = None
    max_agent_rounds: Optional[conint(strict=True, ge=1, le=24)] = None
    max_tool_calls: Optional[conint(strict=True, ge=1, le=128)] = None
    context_budget_chars: Optional[conint(strict=True, ge=16000, le=120000)] = None


class AgentSettingsUpdateRequest(_Strict):
    expected_revision: int = Field(ge=0)
    fields: AgentSettingsPatch


class SecretWriteRequest(_Strict):
    value: str = Field(min_length=1, max_length=8192)
    expected_revision: int = Field(ge=0)


SettingsScope = Literal["chat", "agent", "conversion"]
ChatProvider = Literal["GLM", "GPT", "DeepSeek", "Custom"]
ChatProtocol = Literal["openai", "anthropic"]
ReasoningEffort = Literal["off", "low", "medium", "high", "xhigh", "max"]


class ChatFields(_Strict):
    provider: ChatProvider
    model: str
    base_url: str
    protocol: ChatProtocol
    reasoning_effort: ReasoningEffort
    thinking_enabled: bool


class AgentFields(_Strict):
    supplemental_prompt: str
    enabled_skill_ids: List[str]
    max_agent_rounds: int
    max_tool_calls: int
    context_budget_chars: int


class SkillMetadataResponse(_Strict):
    id: str
    title: str
    description: str
    version: str
    digest: str
    allowed_tools: List[str]
    phases: List[str]
    fragment_budget: int


class SkillCatalogResponse(_Strict):
    skills: List[SkillMetadataResponse]


class ConversionFields(_Strict):
    provider: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    protocol: Optional[str] = None


class SettingsProvenance(_Strict):
    field: str
    source: Literal["default", "db", "env"]
    name: str
    set: bool


class SettingsCapabilities(_Strict):
    secret_write: bool


class ProviderOption(_Strict):
    name: ChatProvider
    base_url: str
    default_model: str
    protocols: List[ChatProtocol]


class ModelOption(_Strict):
    display_name: str
    wire_id: str
    provider: ChatProvider
    supported_efforts: List[ReasoningEffort]
    supports_thinking: bool
    supports_tools: bool
    capabilities_known: bool = True


class ModelDiscoveryResponse(_Strict):
    models: List[ModelOption]
    source: Literal["remote", "catalog"]
    notice: str
    revision: int


class SettingsCatalog(_Strict):
    providers: List[ProviderOption]
    models: List[ModelOption]
    protocols: List[ChatProtocol]
    reasoning_efforts: List[ReasoningEffort]


class SettingsSnapshotResponse(_Strict):
    scope: SettingsScope
    revision: int
    fields: Union[ChatFields, AgentFields, ConversionFields]
    catalog: Optional[SettingsCatalog]
    capabilities: SettingsCapabilities
    provenance: List[SettingsProvenance]
    has_secret: bool
    provider_profiles: Optional[Dict[ChatProvider, ChatFields]] = None


class ConnectionModel(_Strict):
    wire_id: constr(strict=True, min_length=1, max_length=256)
    display_name: constr(strict=True, min_length=1, max_length=200)


class ConnectionRevision(_Strict):
    expected_revision: conint(strict=True, ge=0)
    expected_chat_revision: conint(strict=True, ge=0)


class ConnectionDraftRequest(ConnectionRevision):
    id: Optional[constr(strict=True, min_length=1, max_length=128)] = None
    base_url: constr(strict=True, min_length=1, max_length=2048)
    protocol: ChatProtocol
    secret: Optional[SecretStr] = Field(default=None, repr=False)
    clear_secret: bool = False


class ConnectionSaveRequest(ConnectionDraftRequest):
    name: constr(strict=True, min_length=1, max_length=80)
    models: List[ConnectionModel] = Field(min_items=1, max_items=200)
    reasoning_effort: ReasoningEffort = "off"
    thinking_enabled: bool = False


class ConnectionSelectRequest(ConnectionRevision):
    id: constr(strict=True, min_length=1, max_length=128)
    model: constr(strict=True, min_length=1, max_length=256)
    reasoning_effort: Optional[ReasoningEffort] = None
    thinking_enabled: Optional[StrictBool] = None


class ChatConnectionResponse(_Strict):
    id: str
    name: str
    base_url: str
    protocol: ChatProtocol
    reasoning_effort: ReasoningEffort
    thinking_enabled: bool
    models: List[ModelOption]
    has_secret: bool


class ChatConnectionsResponse(_Strict):
    revision: int
    chat_revision: int
    active_connection_id: str
    active_model: str
    secret_write: bool
    items: List[ChatConnectionResponse]


# -- lifecycle -----------------------------------------------------------------------------


class ShutdownRequest(_Strict):
    wait_timeout_seconds: float = Field(default=10.0, ge=0.0, le=120.0)


# -- 通用错误 DTO（§7.1）---------------------------------------------------------------------


class ErrorBody(_Strict):
    code: str
    message: str
    retryable: bool = False
    request_id: Optional[str] = None


class ErrorResponse(_Strict):
    error: ErrorBody
