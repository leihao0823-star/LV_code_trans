/**
 * MSW handlers：§12 UI 行验证用的 fake 后端。
 * 响应体与 src/contracts/api.ts 的形状一致（由 sse-wire fixture 覆盖
 * 事件流字节级对齐）。
 */

import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { initialProjection } from "../../src/stores/runs";
import type { AgentSettingsSnapshotDto, ChatSettingsFields, ChatSettingsSnapshotDto, ChatConnectionsDto, ConnectionDraftRequest, ConnectionSaveRequest, ConnectionSelectRequest, SkillsResponse, SettingsCatalogDto, SettingsSnapshotDto, SettingsUpdateRequest } from "../../src/contracts/api";

export const API = "/api/v1";

export const TOKEN = "test-bearer-token-do-not-leak";

export function envelope(
  sequence: number,
  type: string,
  payload: Record<string, unknown>,
): Record<string, unknown> {
  return {
    schema_version: 1,
    type,
    conversation_id: "conv-1",
    request_id: "run-1",
    sequence,
    timestamp: "2026-09-24T08:00:00+00:00",
    payload,
  };
}

export function sseFrame(body: Record<string, unknown>): string {
  return "data: ".concat(JSON.stringify(body), "\r\n\r\n");
}

// Synthetic catalog intentionally differs from production: UI must consume the
// server directory, not duplicate provider/model presets in TypeScript.
export const SETTINGS_CATALOG: SettingsCatalogDto = {
  providers: [
    { name: "GLM", base_url: "https://a.example/v1", default_model: "a-reasoner", protocols: ["openai", "anthropic"] },
    { name: "GPT", base_url: "https://b.example/v1", default_model: "b-chat", protocols: ["openai"] },
  ],
  models: [
    { display_name: "A Reasoner", wire_id: "a-reasoner", provider: "GLM", supported_efforts: ["low", "high"], supports_thinking: true, supports_tools: true, capabilities_known: true },
    { display_name: "A Basic", wire_id: "a-basic", provider: "GLM", supported_efforts: [], supports_thinking: false, supports_tools: true, capabilities_known: true },
    { display_name: "B Chat", wire_id: "b-chat", provider: "GPT", supported_efforts: ["off"], supports_thinking: false, supports_tools: true, capabilities_known: true },
  ],
  protocols: ["openai", "anthropic"], reasoning_efforts: ["off", "low", "medium", "high", "xhigh", "max"],
};

export function chatSnapshot(): ChatSettingsSnapshotDto {
  return { scope: "chat", revision: 0, fields: { provider: "GLM", model: "a-reasoner", base_url: "https://a.example/v1", protocol: "openai", reasoning_effort: "high", thinking_enabled: true },
    catalog: SETTINGS_CATALOG, capabilities: { secret_write: true }, provenance: [{ field: "model", source: "default", name: "", set: true }], has_secret: false };
}

export const SKILLS: SkillsResponse = { skills: [
  { id: "vi-inspection", title: "VI 检查", description: "读取已授权 VI 的结构与接口。", version: "1", digest: "inspection-v1", phases: ["main"], allowed_tools: ["inspect_vi", "read_vi_section"], fragment_budget: 2000 },
  { id: "analysis-plan", title: "分析规划", description: "制定只读分析步骤。", version: "1", digest: "plan-v1", phases: ["main"], allowed_tools: ["inspect_vi"], fragment_budget: 2000 },
  { id: "python-conversion", title: "Python 转换", description: "要求本轮明确 Python 目标。", version: "1", digest: "python-v1", phases: ["main"], allowed_tools: ["convert_vi"], fragment_budget: 2000 },
  { id: "c-conversion", title: "C 转换", description: "要求本轮明确 C 目标；生成不等于编译或行为等价。", version: "1", digest: "c-v1", phases: ["main"], allowed_tools: ["convert_vi"], fragment_budget: 2000 },
  { id: "result-review", title: "结果核查", description: "区分生成、语法与行为验证。", version: "1", digest: "review-v1", phases: ["main"], allowed_tools: [], fragment_budget: 2000 },
] };
export function agentSnapshot(): AgentSettingsSnapshotDto {
  return { scope: "agent", revision: 0, fields: { supplemental_prompt: "", enabled_skill_ids: SKILLS.skills.map((skill) => skill.id), max_agent_rounds: 24, max_tool_calls: 128, context_budget_chars: 96000 },
    catalog: null, capabilities: { secret_write: false }, provenance: [], has_secret: false };
}

export function connectionsSnapshot(): ChatConnectionsDto {
  return { revision: 0, chat_revision: 0, active_connection_id: "connection-a", active_model: "a-reasoner", secret_write: true,
    items: [
      { id: "connection-a", name: "GLM", base_url: "https://a.example/v1", protocol: "openai", reasoning_effort: "high", thinking_enabled: true, has_secret: false, models: SETTINGS_CATALOG.models.filter((m) => m.provider === "GLM") },
      { id: "connection-b", name: "Other Gateway", base_url: "https://b.example/v1", protocol: "openai", reasoning_effort: "off", thinking_enabled: false, has_secret: true, models: SETTINGS_CATALOG.models.filter((m) => m.provider === "GPT") },
    ] };
}

export function settingsHandlers(): ReturnType<typeof http.get>[] {
  let chat = chatSnapshot();
  let connections = connectionsSnapshot();
  let agent = agentSnapshot();
  const profiles: Partial<Record<ChatSettingsFields["provider"], ChatSettingsFields>> = {};
  const identities = new Set<string>();
  const identity = (): string => `${String(chat.fields["provider"])}:${new URL(String(chat.fields["base_url"])).origin}`;
  const current = (): SettingsSnapshotDto => ({ ...chat, provider_profiles: { ...profiles, [chat.fields.provider]: chat.fields }, has_secret: identities.has(identity()) });
  const conflict = (): Response => HttpResponse.json({ error: { code: "stale_revision", message: "设置已被修改", retryable: false, request_id: null } }, { status: 409 });
  return [
    http.get(`${API}/settings/chat/connections`, () => HttpResponse.json(connections)),
    http.post(`${API}/settings/chat/connections/discover`, async ({ request }) => {
      const body = await request.json() as ConnectionDraftRequest;
      if (body.expected_revision !== connections.revision || body.expected_chat_revision !== connections.chat_revision) return conflict();
      return HttpResponse.json({ models: SETTINGS_CATALOG.models, source: "remote", notice: "", revision: connections.revision });
    }),
    http.post(`${API}/settings/chat/connections`, async ({ request }) => {
      const body = await request.json() as ConnectionSaveRequest;
      if (body.expected_revision !== connections.revision || body.expected_chat_revision !== connections.chat_revision) return conflict();
      const previous = connections.items.find((item) => item.id === body.id);
      const item = { id: body.id ?? `new-${connections.revision}`, name: body.name, base_url: body.base_url, protocol: body.protocol,
        reasoning_effort: body.reasoning_effort ?? "off", thinking_enabled: body.thinking_enabled ?? false,
        has_secret: !body.clear_secret && (Boolean(body.secret) || previous?.has_secret === true),
        models: body.models.map((model) => ({ ...model, provider: "Custom" as const, supported_efforts: [], supports_thinking: false, supports_tools: false, capabilities_known: false })) };
      connections = { ...connections, revision: connections.revision + 1,
        items: previous ? connections.items.map((current) => current.id === item.id ? item : current) : [...connections.items, item] };
      return HttpResponse.json(connections);
    }),
    http.post(`${API}/settings/chat/connections/select`, async ({ request }) => {
      const body = await request.json() as ConnectionSelectRequest;
      if (body.expected_revision !== connections.revision || body.expected_chat_revision !== connections.chat_revision) return conflict();
      const item = connections.items.find((connection) => connection.id === body.id)!;
      const parameters = { reasoning_effort: body.reasoning_effort ?? item.reasoning_effort,
        thinking_enabled: body.thinking_enabled ?? item.thinking_enabled };
      chat = { ...chat, revision: chat.revision + 1, fields: { ...chat.fields, ...parameters, model: body.model, base_url: item.base_url, protocol: item.protocol } };
      connections = { ...connections, revision: connections.revision + 1, chat_revision: chat.revision,
        active_connection_id: body.id, active_model: body.model,
        items: connections.items.map((current) => current.id === body.id ? { ...current, ...parameters } : current) };
      return HttpResponse.json(connections);
    }),
    http.delete(`${API}/settings/chat/connections/:id`, ({ params }) => {
      connections = { ...connections, revision: connections.revision + 1, items: connections.items.filter((item) => item.id !== params.id) };
      return HttpResponse.json(connections);
    }),
    http.get(`${API}/settings/chat`, () => HttpResponse.json(current())),
    http.get(`${API}/agent/skills`, () => HttpResponse.json(SKILLS)),
    http.get(`${API}/settings/agent`, () => HttpResponse.json(agent)),
    http.patch(`${API}/settings/agent`, async ({ request }) => {
      const body = await request.json() as SettingsUpdateRequest;
      if (body.expected_revision !== agent.revision) return conflict();
      agent = { ...agent, revision: agent.revision + 1, fields: { ...agent.fields, ...body.fields } as AgentSettingsSnapshotDto["fields"] };
      return HttpResponse.json(agent);
    }),
    http.get(`${API}/settings/chat/models`, () => HttpResponse.json({
      models: SETTINGS_CATALOG.models.filter((m) => m.provider === chat.fields["provider"]),
      source: "remote", notice: "", revision: chat.revision,
    })),
    http.get(`${API}/settings/conversion`, () => HttpResponse.json({ scope: "conversion", revision: 0, fields: {}, catalog: null, capabilities: { secret_write: false }, provenance: [{ field: "model", source: "env", name: "LV_TRANS_AI_MODEL", set: true }], has_secret: false } satisfies SettingsSnapshotDto)),
    http.patch(`${API}/settings/chat`, async ({ request }) => {
      const body = await request.json() as SettingsUpdateRequest;
      if (body.expected_revision !== chat.revision) return conflict();
      profiles[chat.fields.provider] = { ...chat.fields };
      chat = { ...chat, revision: chat.revision + 1, fields: { ...chat.fields, ...body.fields } as ChatSettingsSnapshotDto["fields"] };
      return HttpResponse.json(current());
    }),
    http.put(`${API}/settings/chat/secret`, async ({ request }) => {
      const body = await request.json() as { expected_revision?: number };
      if (body.expected_revision !== chat.revision) return conflict();
      identities.add(identity());
      return new HttpResponse(null, { status: 204 });
    }),
    http.delete(`${API}/settings/chat/secret`, ({ request }) => {
      if (Number(new URL(request.url).searchParams.get("expected_revision")) !== chat.revision) return conflict();
      identities.delete(identity());
      return new HttpResponse(null, { status: 204 });
    }),
  ];
}

export const handlers = [
  http.get(`${API}/projects`, () => HttpResponse.json({ items: [] })),
  ...settingsHandlers(),
  http.post("".concat(API, "/session/exchange"), async () =>
    HttpResponse.json({
      token: TOKEN,
      launch_session: "sess-1",
      api_schema_version: 1,
      db_schema_version: 1,
      event_schema_version: 1,
    }),
  ),

  http.get("".concat(API, "/capabilities"), () =>
    HttpResponse.json({
      api_schema_version: 1,
      db_schema_version: 1,
      event_schema_version: 1,
      features: {
        pickers: true,
        grants: true,
        approvals: true,
        artifacts_preview: true,
        force_cancel: true,
        chat_secret_write: false,
        conversion_secret_write: false,
      },
    }),
  ),

  http.get("".concat(API, "/conversations"), () =>
    HttpResponse.json({
      items: [
        {
          id: "conv-1",
          title: "会话一",
          created_at: "2026-09-24T08:00:00+00:00",
          updated_at: "2026-09-24T08:00:00+00:00",
          revision: 3,
          deleted: false,
        },
      ],
      next_cursor: null,
    }),
  ),

  http.post("".concat(API, "/conversations"), () =>
    HttpResponse.json(
      {
        id: "conv-new",
        title: "新对话",
        created_at: "2026-09-24T08:00:00+00:00",
        updated_at: "2026-09-24T08:00:00+00:00",
        revision: 0,
        deleted: false,
        draft_text: "",
        agent_mode: "auto",
        vi_permission_mode: "ask",
      },
      { status: 201 },
    ),
  ),

  http.get("".concat(API, "/conversations/:id"), () =>
    HttpResponse.json({
      id: "conv-1",
      title: "会话一",
      created_at: "2026-09-24T08:00:00+00:00",
      updated_at: "2026-09-24T08:00:00+00:00",
      revision: 3,
      deleted: false,
      draft_text: "",
      agent_mode: "auto",
      vi_permission_mode: "ask",
    }),
  ),

  http.get("".concat(API, "/conversations/:id/messages"), () =>
    HttpResponse.json({
      items: [
        {
          id: "msg-1",
          conversation_id: "conv-1",
          ordinal: 1,
          request_id: "run-0",
          role: "user",
          kind: "text",
          payload_version: 1,
          payload: { text: "你好" },
        },
        {
          id: "msg-2",
          conversation_id: "conv-1",
          ordinal: 2,
          request_id: "run-0",
          role: "assistant",
          kind: "text",
          payload_version: 1,
          payload: { text: "你好，有什么可以帮你？" },
        },
      ],
      next_after_ordinal: null,
    }),
  ),

  http.patch("".concat(API, "/conversations/:id/draft"), () =>
    HttpResponse.json({ revision: 4, saved: true }),
  ),

  http.post("".concat(API, "/conversations/:id/runs"), async ({ request }) => {
    const body = await request.json() as { idempotency_key?: string };
    return HttpResponse.json(
      {
        request_id: "run-1",
        conversation_id: "conv-1",
        status: "preparing",
        phase: "",
        idempotency_key: body.idempotency_key ?? "",
        request_digest: "digest",
        config_summary: {},
        last_sequence: 1,
        projection: { ...initialProjection(), last_sequence: 1 },
        created_at: "2026-09-24T08:00:00+00:00",
        updated_at: "2026-09-24T08:00:00+00:00",
        terminal_at: null,
      },
      { status: 201 },
    );
  }),
];

export const server = setupServer(...handlers,
  http.get(`${API}/conversations/:id/runs/:requestId/stage-selections`, ({ params }) => HttpResponse.json({
    conversation_id: params.id, request_id: params.requestId, items: [], wait_seconds: 60,
  })),
  http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, ({ params }) => HttpResponse.json({
    conversation_id: params.id, request_id: params.requestId, availability: "unavailable", observed_at: "", run_status: "unknown",
    dependency_basis: "unavailable", units: [], total_units: 0, units_truncated: false,
  })),
);
