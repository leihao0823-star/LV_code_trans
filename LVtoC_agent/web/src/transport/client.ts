/**
 * 端点客户端（设计 §7.2 全路由）。
 *
 * 每个方法与 lv_trans/workbench/api/routes/*.py 的路径、方法、请求/响应
 * 字段一一对应；这里不做业务校验，只搬运 wire。路径分段一律
 * encodeURIComponent——会话/run id 由服务端生成，但仍不假设无特殊字符。
 */

import type {
  AgentSettingsUpdateRequest,
  AgentSettingsSnapshotDto,
  SkillsResponse,
  ApprovalDecisionRequest,
  ApprovalDecisionResponse,
  ApprovalsListResponse,
  ArtifactDto,
  ArtifactPreviewDto,
  ArtifactRevealResponse,
  ArtifactsListResponse,
  CapabilitiesResponse,
  ChatSettingsUpdateRequest,
  SettingsScope,
  ConversationCreateRequest,
  ConversationDeleteResponse,
  ConversationDetailDto,
  ConversationListResponse,
  ConversationRenameRequest,
  DraftUpdateRequest,
  DraftUpdateResponse,
  ExchangeRequest,
  ExchangeResponse,
  ForceCancelRequest,
  ForceCancelResponseBody,
  ForceChallengeResponse,
  GrantRedeemRequest,
  GrantRedeemResult,
  MessagesResponse,
  PickerRequest,
  PickerResult,
  PolicyUpdateRequest,
  PolicyUpdateResponse,
  RunCancelResponse,
  RunCreateRequest,
  RunDetailDto,
  RunSubmissionDto,
  SecretWriteRequest,
  SettingsSnapshotDto,
  SettingsUpdateRequest,
  ShutdownRequest,
  ShutdownResponse,
} from "../contracts/api";
import { isAgentSettings } from "../contracts/api";
import { request } from "./http";

const enc = encodeURIComponent;

export const api = {
  // -- session ----------------------------------------------------------------

  exchange(payload: ExchangeRequest, signal?: AbortSignal): Promise<ExchangeResponse> {
    return request<ExchangeResponse>("/session/exchange", {
      method: "POST",
      body: payload,
      skipAuth: true,
      signal,
    });
  },

  capabilities(signal?: AbortSignal): Promise<CapabilitiesResponse> {
    return request<CapabilitiesResponse>("/capabilities", { signal });
  },

  // -- conversations ------------------------------------------------------------

  listConversations(
    query: { limit?: number; cursor?: string | null } = {},
    signal?: AbortSignal,
  ): Promise<ConversationListResponse> {
    const params = new URLSearchParams();
    if (query.limit !== undefined) {
      params.set("limit", String(query.limit));
    }
    if (query.cursor) {
      params.set("cursor", query.cursor);
    }
    const suffix = params.size === 0 ? "" : "?".concat(params.toString());
    return request<ConversationListResponse>("/conversations".concat(suffix), { signal });
  },

  createConversation(
    payload: ConversationCreateRequest,
    signal?: AbortSignal,
  ): Promise<ConversationDetailDto> {
    return request<ConversationDetailDto>("/conversations", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  getConversation(id: string, signal?: AbortSignal): Promise<ConversationDetailDto> {
    return request<ConversationDetailDto>(
      "/conversations/".concat(enc(id)),
      { signal },
    );
  },

  renameConversation(
    id: string,
    payload: ConversationRenameRequest,
    signal?: AbortSignal,
  ): Promise<ConversationDetailDto> {
    return request<ConversationDetailDto>("/conversations/".concat(enc(id)), {
      method: "PATCH",
      body: payload,
      signal,
    });
  },

  deleteConversation(
    id: string,
    expectedRevision: number,
    signal?: AbortSignal,
  ): Promise<ConversationDeleteResponse> {
    return request<ConversationDeleteResponse>(
      "/conversations/".concat(enc(id), "?expected_revision=", String(expectedRevision)),
      { method: "DELETE", signal },
    );
  },

  listMessages(
    conversationId: string,
    query: { after_ordinal?: number; before_ordinal?: number; latest?: boolean; limit?: number } = {},
    signal?: AbortSignal,
  ): Promise<MessagesResponse> {
    const params = new URLSearchParams();
    if (query.latest) params.set("latest", "true");
    if (query.before_ordinal !== undefined) params.set("before_ordinal", String(query.before_ordinal));
    if (query.after_ordinal !== undefined) {
      params.set("after_ordinal", String(query.after_ordinal));
    }
    if (query.limit !== undefined) {
      params.set("limit", String(query.limit));
    }
    const suffix = params.size === 0 ? "" : "?".concat(params.toString());
    return request<MessagesResponse>(
      "/conversations/".concat(enc(conversationId), "/messages", suffix),
      { signal },
    );
  },

  updateDraft(
    conversationId: string,
    payload: DraftUpdateRequest,
    signal?: AbortSignal,
  ): Promise<DraftUpdateResponse> {
    return request<DraftUpdateResponse>(
      "/conversations/".concat(enc(conversationId), "/draft"),
      { method: "PATCH", body: payload, signal },
    );
  },

  updatePolicy(
    conversationId: string,
    payload: PolicyUpdateRequest,
    signal?: AbortSignal,
  ): Promise<PolicyUpdateResponse> {
    return request<PolicyUpdateResponse>(
      "/conversations/".concat(enc(conversationId), "/policy"),
      { method: "PATCH", body: payload, signal },
    );
  },

  // -- pickers / grants ----------------------------------------------------------

  requestPicker(
    payload: PickerRequest,
    signal?: AbortSignal,
  ): Promise<PickerResult> {
    return request<PickerResult>("/pickers", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  redeemGrant(
    grantId: string,
    payload: GrantRedeemRequest,
    signal?: AbortSignal,
  ): Promise<GrantRedeemResult> {
    return request<GrantRedeemResult>(
      "/grants/".concat(enc(grantId), "/redeem"),
      { method: "POST", body: payload, signal },
    );
  },

  // -- runs ------------------------------------------------------------------------

  createRun(
    conversationId: string,
    payload: RunCreateRequest,
    signal?: AbortSignal,
  ): Promise<RunSubmissionDto> {
    return request<RunSubmissionDto>(
      "/conversations/".concat(enc(conversationId), "/runs"),
      { method: "POST", body: payload, signal },
    );
  },

  findRunByIdempotency(
    conversationId: string,
    key: string,
    signal?: AbortSignal,
  ): Promise<RunSubmissionDto | null> {
    return request<RunSubmissionDto | null>(
      "/conversations/".concat(enc(conversationId), "/runs/by-idempotency-key?idempotency_key=", enc(key)),
      { signal },
    );
  },

  getRun(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<RunDetailDto> {
    return request<RunDetailDto>(
      "/conversations/".concat(enc(conversationId), "/runs/", enc(requestId)),
      { signal },
    );
  },

  cancelRun(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<RunCancelResponse> {
    return request<RunCancelResponse>(
      "/conversations/".concat(
        enc(conversationId),
        "/runs/",
        enc(requestId),
        "/cancel",
      ),
      { method: "POST", signal },
    );
  },

  forceChallenge(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<ForceChallengeResponse> {
    return request<ForceChallengeResponse>(
      "/conversations/".concat(
        enc(conversationId),
        "/runs/",
        enc(requestId),
        "/force-challenge",
      ),
      { method: "POST", signal },
    );
  },

  forceCancel(
    conversationId: string,
    requestId: string,
    payload: ForceCancelRequest,
    signal?: AbortSignal,
  ): Promise<ForceCancelResponseBody> {
    return request<ForceCancelResponseBody>(
      "/conversations/".concat(
        enc(conversationId),
        "/runs/",
        enc(requestId),
        "/force-cancel",
      ),
      { method: "POST", body: payload, signal },
    );
  },

  // -- approvals ---------------------------------------------------------------------

  listApprovals(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<ApprovalsListResponse> {
    return request<ApprovalsListResponse>(
      "/conversations/".concat(
        enc(conversationId),
        "/runs/",
        enc(requestId),
        "/approvals",
      ),
      { signal },
    );
  },

  decideApproval(
    approvalId: string,
    payload: ApprovalDecisionRequest,
    signal?: AbortSignal,
  ): Promise<ApprovalDecisionResponse> {
    return request<ApprovalDecisionResponse>(
      "/approvals/".concat(enc(approvalId), "/decision"),
      { method: "POST", body: payload, signal },
    );
  },

  // -- artifacts -----------------------------------------------------------------------

  listArtifacts(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<ArtifactsListResponse> {
    return request<ArtifactsListResponse>(
      "/conversations/".concat(
        enc(conversationId),
        "/runs/",
        enc(requestId),
        "/artifacts",
      ),
      { signal },
    );
  },

  getArtifact(
    artifactId: string,
    query: { conversation_id: string; request_id: string },
    signal?: AbortSignal,
  ): Promise<ArtifactDto> {
    return request<ArtifactDto>(
      "/artifacts/".concat(
        enc(artifactId),
        "?conversation_id=",
        enc(query.conversation_id),
        "&request_id=",
        enc(query.request_id),
      ),
      { signal },
    );
  },

  previewArtifact(
    artifactId: string,
    query: { conversation_id: string; request_id: string },
    signal?: AbortSignal,
  ): Promise<ArtifactPreviewDto> {
    return request<ArtifactPreviewDto>(
      "/artifacts/".concat(
        enc(artifactId),
        "/preview?conversation_id=",
        enc(query.conversation_id),
        "&request_id=",
        enc(query.request_id),
      ),
      { signal },
    );
  },

  revealArtifact(
    artifactId: string,
    query: { conversation_id: string; request_id: string },
    signal?: AbortSignal,
  ): Promise<ArtifactRevealResponse> {
    return request<ArtifactRevealResponse>(
      "/artifacts/".concat(
        enc(artifactId),
        "/reveal?conversation_id=",
        enc(query.conversation_id),
        "&request_id=",
        enc(query.request_id),
      ),
      { method: "POST", signal },
    );
  },

  listSkills(signal?: AbortSignal): Promise<SkillsResponse> {
    return request<SkillsResponse>("/agent/skills", { signal });
  },

  async getAgentSettings(signal?: AbortSignal): Promise<AgentSettingsSnapshotDto> {
    const snapshot = await request<SettingsSnapshotDto>("/settings/agent", { signal });
    if (!isAgentSettings(snapshot)) throw new Error("Agent 配置响应格式不符");
    return snapshot;
  },

  async updateAgentSettings(payload: AgentSettingsUpdateRequest): Promise<AgentSettingsSnapshotDto> {
    const snapshot = await request<SettingsSnapshotDto>("/settings/agent", { method: "PATCH", body: payload });
    if (!isAgentSettings(snapshot)) throw new Error("Agent 配置响应格式不符");
    return snapshot;
  },

  // -- settings ---------------------------------------------------------------------------

  discoverModels(revision: number, signal?: AbortSignal): Promise<{
    models: NonNullable<SettingsSnapshotDto["catalog"]>["models"];
    source: "remote" | "catalog"; notice: string; revision: number;
  }> {
    return request("/settings/chat/models?expected_revision=".concat(String(revision)), { signal });
  },

  getSettings(scope: SettingsScope, signal?: AbortSignal): Promise<SettingsSnapshotDto> {
    return request<SettingsSnapshotDto>(
      "/settings/".concat(enc(scope)),
      { signal },
    );
  },

  updateSettings(
    scope: SettingsScope,
    payload: SettingsUpdateRequest | ChatSettingsUpdateRequest,
    signal?: AbortSignal,
  ): Promise<SettingsSnapshotDto> {
    return request<SettingsSnapshotDto>("/settings/".concat(enc(scope)), {
      method: "PATCH",
      body: payload,
      signal,
    });
  },

  setSettingsSecret(
    scope: SettingsScope,
    payload: SecretWriteRequest,
    signal?: AbortSignal,
  ): Promise<void> {
    return request<void>("/settings/".concat(enc(scope), "/secret"), {
      method: "PUT",
      body: payload,
      signal,
    });
  },

  clearSettingsSecret(scope: SettingsScope, signal?: AbortSignal, expectedRevision?: number): Promise<void> {
    const suffix = expectedRevision === undefined ? "" : "?expected_revision=".concat(String(expectedRevision));
    return request<void>("/settings/".concat(enc(scope), "/secret", suffix), {
      method: "DELETE",
      signal,
    });
  },

  // -- lifecycle -----------------------------------------------------------------------------

  shutdown(
    payload: ShutdownRequest,
    signal?: AbortSignal,
  ): Promise<ShutdownResponse> {
    return request<ShutdownResponse>("/lifecycle/shutdown", {
      method: "POST",
      body: payload,
      signal,
    });
  },
};
