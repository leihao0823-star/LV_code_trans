/**
 * 端点客户端（设计 §7.2 全路由）。
 *
 * 每个方法与 lv_trans/workbench/api/routes/*.py 的路径、方法、请求/响应
 * 字段一一对应；响应先解码并绑定请求身份，业务授权仍归后端。路径分段一律
 * encodeURIComponent——会话/run id 由服务端生成，但仍不假设无特殊字符。
 */

import type {
  AgentSettingsUpdateRequest,
  ChatConnectionsDto,
  ConnectionDraftRequest,
  ConnectionSaveRequest,
  ConnectionSelectRequest,
  AgentSettingsSnapshotDto,
  SkillsResponse,
  ApprovalDecisionRequest,
  ApprovalDecisionResponse,
  ApprovalsListResponse,
  ArtifactDto,
  RunDiagnosticsDto,
  StageChoiceDto,
  StageChoicesDto,
  ArtifactPreviewDto,
  ArtifactRevealResponse,
  ArtifactsListResponse,
  CapabilitiesResponse,
  ChatSettingsUpdateRequest,
  SettingsScope,
  ConversationCreateRequest,
  ConversationSummaryDto,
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
  WorkspaceProjectDto,
  ProjectFolderDto,
  ProjectDetailDto,
  ProjectConversationDto,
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
import { matching, responses } from "../contracts/responses";

const enc = encodeURIComponent;

export const api = {
  getStorage(signal?: AbortSignal) {
    return request("/storage", responses.storage, { signal });
  },
  updateStorage(policy: import("../contracts/api").StoragePolicyDto, expectedRevision: number) {
    return request("/storage/policy", responses.storage,
      { method: "PATCH", body: { policy, expected_revision: expectedRevision } });
  },
  cleanStorage() {
    return request("/storage/cleanup", responses.storageCleanup, { method: "POST" });
  },
  retainArtifact(artifactId: string, context: { conversation_id: string; request_id: string }) {
    return request(`/artifacts/${enc(artifactId)}/retain?${new URLSearchParams(context)}`,
      responses.artifact, { method: "POST" });
  },
  releaseArtifact(artifactId: string, context: { conversation_id: string; request_id: string }) {
    return request(`/artifacts/${enc(artifactId)}/release?${new URLSearchParams(context)}`,
      responses.artifact, { method: "POST" });
  },
  getConnections(signal?: AbortSignal): Promise<ChatConnectionsDto> {
    return request("/settings/chat/connections", responses.connections, { signal });
  },
  discoverConnection(payload: ConnectionDraftRequest, signal?: AbortSignal) {
    return request("/settings/chat/connections/discover", responses.models, { method: "POST", body: payload, signal });
  },
  saveConnection(payload: ConnectionSaveRequest): Promise<ChatConnectionsDto> {
    return request("/settings/chat/connections", responses.connections, { method: "POST", body: payload });
  },
  selectConnection(payload: ConnectionSelectRequest): Promise<ChatConnectionsDto> {
    return request("/settings/chat/connections/select", responses.connections, { method: "POST", body: payload });
  },
  deleteConnection(id: string, revision: number, chatRevision: number): Promise<ChatConnectionsDto> {
    return request(`/settings/chat/connections/${enc(id)}?expected_revision=${revision}&expected_chat_revision=${chatRevision}`,
      responses.connections, { method: "DELETE" });
  },
  listProjects(signal?: AbortSignal): Promise<{ items: WorkspaceProjectDto[] }> {
    return request("/projects", responses.projects, { signal });
  },
  selectProjectFolder(): Promise<ProjectFolderDto> {
    return request("/projects/folders", responses.projectFolder, { method: "POST" });
  },
  discardProjectFolder(id: string): Promise<{ discarded: boolean }> {
    return request(`/projects/folders/${enc(id)}`, responses.discarded, { method: "DELETE" });
  },
  createProject(payload: { name: string; selection_id: string }): Promise<WorkspaceProjectDto> {
    return request("/projects", responses.project, { method: "POST", body: payload });
  },
  projectDetail(id: string): Promise<ProjectDetailDto> {
    return request(`/projects/${enc(id)}`, responses.projectDetail);
  },
  editProject(id: string, payload: { name: string; selection_id?: string; expected_revision: number }): Promise<ProjectDetailDto> {
    return request(`/projects/${enc(id)}`, responses.projectDetail, { method: "PATCH", body: payload });
  },
  createProjectConversation(id: string): Promise<ProjectConversationDto> {
    return request(`/projects/${enc(id)}/conversations`, responses.projectConversation, { method: "POST" });
  },
  // -- session ----------------------------------------------------------------

  exchange(payload: ExchangeRequest, signal?: AbortSignal): Promise<ExchangeResponse> {
    return request<ExchangeResponse>("/session/exchange", responses.exchange, {
      method: "POST",
      body: payload,
      skipAuth: true,
      signal,
    });
  },

  capabilities(signal?: AbortSignal): Promise<CapabilitiesResponse> {
    return request<CapabilitiesResponse>("/capabilities", responses.capabilities, { signal });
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
    return request<ConversationListResponse>("/conversations".concat(suffix), responses.conversations, { signal });
  },

  createConversation(
    payload: ConversationCreateRequest,
    signal?: AbortSignal,
  ): Promise<ConversationSummaryDto> {
    return request<ConversationSummaryDto>("/conversations", responses.summary, {
      method: "POST",
      body: payload,
      signal,
    });
  },

  getConversation(id: string, signal?: AbortSignal): Promise<ConversationDetailDto> {
    return request<ConversationDetailDto>(
      "/conversations/".concat(enc(id)), matching(responses.conversation, (value) => value.id === id),
      { signal },
    );
  },

  renameConversation(
    id: string,
    payload: ConversationRenameRequest,
    signal?: AbortSignal,
  ): Promise<ConversationSummaryDto> {
    return request<ConversationSummaryDto>("/conversations/".concat(enc(id)), matching(responses.summary, (value) => value.id === id), {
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
      "/conversations/".concat(enc(id), "?expected_revision=", String(expectedRevision)), responses.deleted,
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
      "/conversations/".concat(enc(conversationId), "/messages", suffix), matching(responses.messages, (value) => value.items.every((item) => item.conversation_id === conversationId)),
      { signal },
    );
  },

  updateDraft(
    conversationId: string,
    payload: DraftUpdateRequest,
    signal?: AbortSignal,
  ): Promise<DraftUpdateResponse> {
    return request<DraftUpdateResponse>(
      "/conversations/".concat(enc(conversationId), "/draft"), responses.draft,
      { method: "PATCH", body: payload, signal },
    );
  },

  updatePolicy(
    conversationId: string,
    payload: PolicyUpdateRequest,
    signal?: AbortSignal,
  ): Promise<PolicyUpdateResponse> {
    return request<PolicyUpdateResponse>(
      "/conversations/".concat(enc(conversationId), "/policy"), responses.policy,
      { method: "PATCH", body: payload, signal },
    );
  },

  // -- pickers / grants ----------------------------------------------------------

  requestPicker(
    payload: PickerRequest,
    signal?: AbortSignal,
  ): Promise<PickerResult> {
    return request<PickerResult>("/pickers", responses.picker, {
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
      "/grants/".concat(enc(grantId), "/redeem"), matching(responses.grant, (value) => value.grant_id === grantId),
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
      "/conversations/".concat(enc(conversationId), "/runs"), matching(responses.submission, (value) => value.conversation_id === conversationId && (payload.idempotency_key ? value.idempotency_key === payload.idempotency_key : value.idempotency_key.length > 0)),
      { method: "POST", body: payload, signal },
    );
  },

  findRunByIdempotency(
    conversationId: string,
    key: string,
    signal?: AbortSignal,
  ): Promise<RunSubmissionDto | null> {
    return request<RunSubmissionDto | null>(
      "/conversations/".concat(enc(conversationId), "/runs/by-idempotency-key?idempotency_key=", enc(key)), matching(responses.lookup, (value) => value === null || (value.conversation_id === conversationId && value.idempotency_key === key)),
      { signal },
    );
  },

  getRun(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<RunDetailDto> {
    return request<RunDetailDto>(
      "/conversations/".concat(enc(conversationId), "/runs/", enc(requestId)), matching(responses.run, (value) => value.conversation_id === conversationId && value.request_id === requestId),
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
      ), responses.cancel,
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
      ), responses.challenge,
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
      ), responses.forceCancel,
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
      ), matching(responses.approvals, (value) => value.items.every((item) => item.conversation_id === conversationId && item.request_id === requestId)),
      { signal },
    );
  },

  decideApproval(
    approvalId: string,
    payload: ApprovalDecisionRequest,
    signal?: AbortSignal,
  ): Promise<ApprovalDecisionResponse> {
    return request<ApprovalDecisionResponse>(
      "/approvals/".concat(enc(approvalId), "/decision"), matching(responses.decision, (value) => value.approval_id === approvalId),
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
      ), matching(responses.artifacts, (value) => value.items.every((item) => item.request_id === requestId)),
      { signal },
    );
  },

  getRunDiagnostics(
    conversationId: string,
    requestId: string,
    signal?: AbortSignal,
  ): Promise<RunDiagnosticsDto> {
    return request<RunDiagnosticsDto>(
      "/conversations/".concat(enc(conversationId), "/runs/", enc(requestId), "/diagnostics"),
      matching(responses.diagnostics, (value) => value.conversation_id === conversationId && value.request_id === requestId),
      { signal },
    );
  },

  getStageChoices(conversationId: string, requestId: string, signal?: AbortSignal): Promise<StageChoicesDto> {
    return request<StageChoicesDto>(
      "/conversations/".concat(enc(conversationId), "/runs/", enc(requestId), "/stage-selections"),
      matching(responses.stageChoices, (value) => value.conversation_id === conversationId && value.request_id === requestId),
      { signal },
    );
  },

  selectStage(conversationId: string, requestId: string, ticket: string, idempotencyKey: string): Promise<StageChoiceDto> {
    return request<StageChoiceDto>(
      "/conversations/".concat(enc(conversationId), "/runs/", enc(requestId), "/stage-selections"),
      matching(responses.stageChoice, (value) => value.ticket === ticket),
      { method: "POST", body: { ticket, idempotency_key: idempotencyKey } },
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
      ), matching(responses.artifact, (value) => value.artifact_id === artifactId && value.request_id === query.request_id),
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
      ), matching(responses.preview, (value) => value.artifact_id === artifactId),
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
      ), matching(responses.reveal, (value) => value.artifact_id === artifactId),
      { method: "POST", signal },
    );
  },

  listSkills(signal?: AbortSignal): Promise<SkillsResponse> {
    return request<SkillsResponse>("/agent/skills", responses.skills, { signal });
  },

  async getAgentSettings(signal?: AbortSignal): Promise<AgentSettingsSnapshotDto> {
    const snapshot = await request<SettingsSnapshotDto>("/settings/agent", matching(responses.settings, (value) => value.scope === "agent"), { signal });
    if (!isAgentSettings(snapshot)) throw new Error("Agent 配置响应格式不符");
    return snapshot;
  },

  async updateAgentSettings(payload: AgentSettingsUpdateRequest): Promise<AgentSettingsSnapshotDto> {
    const snapshot = await request<SettingsSnapshotDto>("/settings/agent", matching(responses.settings, (value) => value.scope === "agent"), { method: "PATCH", body: payload });
    if (!isAgentSettings(snapshot)) throw new Error("Agent 配置响应格式不符");
    return snapshot;
  },

  // -- settings ---------------------------------------------------------------------------

  discoverModels(revision: number, signal?: AbortSignal): Promise<{
    models: NonNullable<SettingsSnapshotDto["catalog"]>["models"];
    source: "remote" | "catalog"; notice: string; revision: number;
  }> {
    return request("/settings/chat/models?expected_revision=".concat(String(revision)), matching(responses.models, (value) => value.revision === revision), { signal });
  },

  getSettings(scope: SettingsScope, signal?: AbortSignal): Promise<SettingsSnapshotDto> {
    return request<SettingsSnapshotDto>(
      "/settings/".concat(enc(scope)), matching(responses.settings, (value) => value.scope === scope),
      { signal },
    );
  },

  updateSettings(
    scope: SettingsScope,
    payload: SettingsUpdateRequest | ChatSettingsUpdateRequest,
    signal?: AbortSignal,
  ): Promise<SettingsSnapshotDto> {
    return request<SettingsSnapshotDto>("/settings/".concat(enc(scope)), matching(responses.settings, (value) => value.scope === scope), {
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
    return request<void>("/settings/".concat(enc(scope), "/secret"), responses.empty, {
      method: "PUT",
      body: payload,
      signal,
    });
  },

  clearSettingsSecret(scope: SettingsScope, signal?: AbortSignal, expectedRevision?: number): Promise<void> {
    const suffix = expectedRevision === undefined ? "" : "?expected_revision=".concat(String(expectedRevision));
    return request<void>("/settings/".concat(enc(scope), "/secret", suffix), responses.empty, {
      method: "DELETE",
      signal,
    });
  },

  // -- lifecycle -----------------------------------------------------------------------------

  shutdown(
    payload: ShutdownRequest,
    signal?: AbortSignal,
  ): Promise<ShutdownResponse> {
    return request<ShutdownResponse>("/lifecycle/shutdown", responses.shutdown, {
      method: "POST",
      body: payload,
      signal,
    });
  },
};
