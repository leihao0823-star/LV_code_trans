/**
 * API wire 契约（手写首版，设计 §7.1/§7.2、§10.3）。
 *
 * 字段与 lv_trans/workbench/api/{schemas,routes} 的 DTO 逐一对应。
 * 依赖安装后 `npm run contracts:generate` 用 openapi-typescript 从
 * Python 端导出的 OpenAPI 生成 src/contracts/schema.d.ts 并做
 * deterministic no-diff 检查（contracts:check）；在此之前以本手写文件
 * 为准，不得凭空添加后端不存在的字段。
 */

import type { components } from "./schema";

export const API_BASE = "/api/v1";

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

export interface ConversationSummaryDto {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  revision: number;
  deleted: boolean;
}

export interface ConversationDetailDto extends ConversationSummaryDto {
  draft_text: string;
  vi_permission_mode: string;
}

export interface ConversationListResponse {
  items: ConversationSummaryDto[];
  next_cursor: string | null;
}

export interface ConversationCreateRequest {
  title?: string;
}

export interface ConversationRenameRequest {
  title: string;
  expected_revision: number;
}

export interface DraftUpdateRequest {
  text: string;
  expected_revision: number;
}

export interface PolicyUpdateRequest {
  agent_mode?: string | null;
  vi_permission_mode?: string | null;
  conversion_target?: string | null;
  expected_revision: number;
}

export interface MessageRecordDto {
  id: string;
  conversation_id: string;
  ordinal: number;
  request_id: string;
  role: string;
  kind: string;
  payload_version: number;
  payload: Record<string, unknown>;
}

export interface MessagesResponse {
  items: MessageRecordDto[];
  next_after_ordinal: number | null;
}

export interface RunRecordDto {
  request_id: string;
  conversation_id: string;
  status: string;
  phase: string;
  idempotency_key: string | null;
  request_digest: string;
  config_summary: Record<string, unknown>;
  last_sequence: number;
  projection: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  terminal_at: string | null;
}

export interface RunDetailDto extends RunRecordDto {
  high_water: number;
}

export interface RunCreateRequest {
  message: string;
  action?: string | null;
  target?: string | null;
  attachment_grant_ids?: string[];
  idempotency_key?: string | null;
}

export interface ForceChallengeResponse {
  challenge_id: string;
  issued_at: string;
  impact: string[];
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

export interface ArtifactDto {
  artifact_id: string;
  request_id: string;
  target: string;
  kind: string;
  display_name: string;
  revision: number;
  updated_at: string;
}

export interface ArtifactPreviewDto {
  artifact_id: string;
  display_name: string;
  text: string;
  truncated: boolean;
  size_bytes: number;
  revision: number;
}

export type ChatSettingsFields = components["schemas"]["ChatFields"];
export type SettingsScope = components["schemas"]["SettingsSnapshotResponse"]["scope"];
export type SettingsProtocol = ChatSettingsFields["protocol"];
export type SettingsEffort = ChatSettingsFields["reasoning_effort"];
export type SettingsCatalogDto = components["schemas"]["SettingsCatalog"];

// Keep indexed field access for the retained legacy dialog while deriving the
// actual DTO (including catalog, capabilities and provenance) from OpenAPI.
export type SettingsSnapshotDto = components["schemas"]["SettingsSnapshotResponse"] & {
  fields: Record<string, string | number | boolean | null>;
};
export type SettingsUpdateRequest = components["schemas"]["SettingsUpdateRequest"];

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
  canceled: number;
  stuck: number;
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
  vi_permission_mode: string;
}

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

export interface ArtifactsListResponse {
  items: ArtifactDto[];
}

export interface ArtifactRevealResponse {
  revealed: boolean;
  artifact_id: string;
}
