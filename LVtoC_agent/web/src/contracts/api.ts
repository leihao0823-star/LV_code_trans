/**
 * API wire 契约。具体会话、消息、提交与详情 DTO 派生自生成的 OpenAPI；
 * 未建模的窄响应保留显式字段，不凭 UI 推测增加服务端字段。
 * 契约再生成的确定性须比较当前工作树字节，而非把 HEAD 差异当作漂移。
 */

import type { components } from "./schema";

export type StoragePolicyDto = components["schemas"]["StoragePolicyFields"];
export type StorageSnapshotDto = components["schemas"]["StorageSnapshotResponse"];
export type StorageCleanupDto = components["schemas"]["StorageCleanupResponse"];

export const API_BASE = "/api/v1";

export type StageChoiceDto = components["schemas"]["StageSelectionResponse"];
export type StageChoicesDto = components["schemas"]["StageChoicesResponse"];

export interface ExchangeRequest {
  nonce: string;
}

export interface ExchangeResponse {
  token: string;
  launch_session: string;
  api_schema_version: number;
  db_schema_version: number;
  event_schema_version: number;
}

export interface CapabilitiesResponse {
  api_schema_version: number;
  db_schema_version: number;
  event_schema_version: number;
  features: Record<string, boolean>;
}

export type ActiveRunDto = components["schemas"]["ActiveRunSummaryResponse"];
export type ConversationSummaryDto = components["schemas"]["ConversationSummaryResponse"];
export type ConversationDetailDto = components["schemas"]["ConversationDetailResponse"];
export type AgentMode = ConversationDetailDto["agent_mode"];
export type ViPermissionMode = ConversationDetailDto["vi_permission_mode"];
export type ConversationListResponse = components["schemas"]["ConversationListResponse"];

export interface ConversationCreateRequest {
  title?: string;
}

export interface ConversationRenameRequest {
  title: string;
  expected_revision: number;
}

export type MessageQuoteDto = components["schemas"]["QuotedMessageResponse"];
export type DraftUpdateRequest = components["schemas"]["DraftUpdateRequest"];

export type PolicyUpdateRequest = components["schemas"]["PolicyUpdateRequest"];

export type MessageRecordDto = components["schemas"]["MessageResponse"];
export type MessagesResponse = components["schemas"]["MessageListResponse"];
export type RunProjectionDto = components["schemas"]["RunProjectionResponse"];
export type RunRecordDto = Omit<components["schemas"]["RunSubmissionResponse"], "user_message">;
export type RunSubmissionDto = components["schemas"]["RunSubmissionResponse"];
export type RunDetailDto = components["schemas"]["RunResponse"];

export type RunCreateRequest = components["schemas"]["RunCreateRequest"];

export interface ForceChallengeResponse {
  challenge_id: string;
  issued_at: string;
  impact: string;
}

export interface ForceCancelRequest {
  challenge_id: string;
  confirmed: boolean;
}

export interface ApprovalSnapshotDto {
  approval_id: string;
  conversation_id: string;
  request_id: string;
  kind: string;
  tool_name: string;
  summary: Record<string, unknown>;
  created_at: string;
  state: string;
}

export interface ApprovalDecisionRequest {
  conversation_id: string;
  request_id: string;
  decision: "approved" | "denied";
}

export interface PickerRequest {
  kind: "file" | "folder";
  purpose: string;
  conversation_id: string;
}

export interface PickerResult {
  grant_id: string;
  kind: string;
  display_name: string;
}

export type WorkspaceProjectDto = components["schemas"]["ProjectResponse"];
export type ProjectFolderDto = components["schemas"]["ProjectFolderResponse"];
export type ProjectConversationDto = components["schemas"]["ProjectConversationResponse"];
export type ProjectDetailDto = components["schemas"]["ProjectDetailResponse"];

export interface GrantRedeemRequest {
  conversation_id: string;
  purpose: string;
}

export interface GrantRedeemResult {
  grant_id: string;
  kind: string;
  display_name: string;
  canonical_path: string;
}

export type ArtifactDto = components["schemas"]["ArtifactResponse"];
export type RunDiagnosticsDto = components["schemas"]["RunDiagnosticsResponse"];
export type ArtifactPreviewDto = components["schemas"]["ArtifactPreviewResponse"];

export type ChatSettingsFields = components["schemas"]["ChatFields"];
export type SettingsScope = components["schemas"]["SettingsSnapshotResponse"]["scope"];
export type SettingsProtocol = ChatSettingsFields["protocol"];
export type SettingsEffort = ChatSettingsFields["reasoning_effort"];
export type SettingsCatalogDto = components["schemas"]["SettingsCatalog"];

export type SettingsSnapshotDto = components["schemas"]["SettingsSnapshotResponse"];
export type ChatSettingsSnapshotDto = SettingsSnapshotDto & { scope: "chat"; fields: ChatSettingsFields };
export function isChatSettings(snapshot: SettingsSnapshotDto): snapshot is ChatSettingsSnapshotDto {
  return snapshot.scope === "chat" && "provider" in snapshot.fields && "model" in snapshot.fields && "thinking_enabled" in snapshot.fields;
}
export function isAgentSettings(snapshot: SettingsSnapshotDto): snapshot is AgentSettingsSnapshotDto {
  const fields = snapshot.fields;
  return snapshot.scope === "agent" && "supplemental_prompt" in fields && typeof fields.supplemental_prompt === "string" &&
    Array.isArray(fields.enabled_skill_ids) && fields.enabled_skill_ids.every((id) => typeof id === "string") &&
    typeof fields.max_agent_rounds === "number" && Number.isInteger(fields.max_agent_rounds) &&
    typeof fields.max_tool_calls === "number" && Number.isInteger(fields.max_tool_calls) &&
    typeof fields.context_budget_chars === "number" && Number.isInteger(fields.context_budget_chars);
}
export type SettingsUpdateRequest = components["schemas"]["SettingsUpdateRequest"];
export type ChatConnectionDto = components["schemas"]["ChatConnectionResponse"];
export type ChatConnectionsDto = components["schemas"]["ChatConnectionsResponse"];
export type ConnectionDraftRequest = components["schemas"]["ConnectionDraftRequest"];
export type ConnectionSaveRequest = components["schemas"]["ConnectionSaveRequest"];
export type ConnectionSelectRequest = components["schemas"]["ConnectionSelectRequest"];

export interface ChatSettingsUpdateRequest {
  expected_revision: number;
  fields: ChatSettingsFields;
}

export type SecretWriteRequest = components["schemas"]["SecretWriteRequest"];

export interface ShutdownRequest {
  wait_timeout_seconds?: number;
}

export interface ShutdownResponse {
  shutdown: boolean;
  canceled: string[];
  stuck: string[];
}

/** 统一错误体（设计 §7.1）：所有非 2xx 都是这个形状。 */
export interface ErrorBody {
  code: string;
  message: string;
  retryable: boolean;
  request_id: string | null;
}

export interface ErrorResponse {
  error: ErrorBody;
}

// -- 小响应体（与 routes/*.py 的返回字面量逐一对应） ----------------------------------

export interface DraftUpdateResponse {
  revision: number;
  saved: boolean;
}

export interface PolicyUpdateResponse {
  revision: number;
  vi_permission_mode: ViPermissionMode;
  agent_mode: AgentMode;
}

export type SkillMetadataDto = components["schemas"]["SkillMetadataResponse"];
export type SkillsResponse = components["schemas"]["SkillCatalogResponse"];
export type AgentSettingsFields = components["schemas"]["AgentFields"];
export type AgentSettingsUpdateRequest = components["schemas"]["AgentSettingsUpdateRequest"];
export type AgentSettingsSnapshotDto = SettingsSnapshotDto & { scope: "agent"; fields: AgentSettingsFields };

export interface ConversationDeleteResponse {
  deleted: boolean;
}

export interface RunCancelResponse {
  status: string;
}

export interface ForceCancelResponseBody {
  accepted: boolean;
}

export interface ApprovalDecisionResponse {
  approval_id: string;
  state: string;
}

export interface ApprovalsListResponse {
  items: ApprovalSnapshotDto[];
}

export type ArtifactsListResponse = components["schemas"]["ArtifactListResponse"];

export interface ArtifactRevealResponse {
  revealed: boolean;
  artifact_id: string;
}
