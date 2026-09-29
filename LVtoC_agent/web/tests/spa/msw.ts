/**
 * MSW handlers：§12 UI 行验证用的 fake 后端。
 * 响应体与 src/contracts/api.ts 的形状一致（由 sse-wire fixture 覆盖
 * 事件流字节级对齐）。
 */

import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import type { SettingsCatalogDto, SettingsSnapshotDto, SettingsUpdateRequest } from "../../src/contracts/api";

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
    { display_name: "A Reasoner", wire_id: "a-reasoner", provider: "GLM", supported_efforts: ["low", "high"], supports_thinking: true, supports_tools: true },
    { display_name: "A Basic", wire_id: "a-basic", provider: "GLM", supported_efforts: [], supports_thinking: false, supports_tools: true },
    { display_name: "B Chat", wire_id: "b-chat", provider: "GPT", supported_efforts: ["off"], supports_thinking: false, supports_tools: true },
  ],
  protocols: ["openai", "anthropic"], reasoning_efforts: ["off", "low", "medium", "high", "xhigh"],
};

export function chatSnapshot(): SettingsSnapshotDto {
  return { scope: "chat", revision: 0, fields: { provider: "GLM", model: "a-reasoner", base_url: "https://a.example/v1", protocol: "openai", reasoning_effort: "high", thinking_enabled: true },
    catalog: SETTINGS_CATALOG, capabilities: { secret_write: true }, provenance: [{ field: "model", source: "default", name: "", set: true }], has_secret: false };
}

export function settingsHandlers(): ReturnType<typeof http.get>[] {
  let chat = chatSnapshot();
  const identities = new Set<string>();
  const identity = (): string => `${String(chat.fields["provider"])}:${new URL(String(chat.fields["base_url"])).origin}`;
  const current = (): SettingsSnapshotDto => ({ ...chat, has_secret: identities.has(identity()) });
  const conflict = (): Response => HttpResponse.json({ error: { code: "stale_revision", message: "设置已被修改", retryable: false, request_id: null } }, { status: 409 });
  return [
    http.get(`${API}/settings/chat`, () => HttpResponse.json(current())),
    http.get(`${API}/settings/conversion`, () => HttpResponse.json({ scope: "conversion", revision: 0, fields: {}, catalog: null, capabilities: { secret_write: false }, provenance: [{ field: "model", source: "env", name: "LV_TRANS_AI_MODEL", set: true }], has_secret: false } satisfies SettingsSnapshotDto)),
    http.patch(`${API}/settings/chat`, async ({ request }) => {
      const body = await request.json() as SettingsUpdateRequest;
      if (body.expected_revision !== chat.revision) return conflict();
      chat = { ...chat, revision: chat.revision + 1, fields: { ...chat.fields, ...body.fields } as SettingsSnapshotDto["fields"] };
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

  http.post("".concat(API, "/conversations/:id/runs"), () =>
    HttpResponse.json(
      {
        request_id: "run-1",
        conversation_id: "conv-1",
        status: "preparing",
        phase: "",
        idempotency_key: null,
        request_digest: "digest",
        config_summary: {},
        last_sequence: 1,
        projection: {},
        created_at: "2026-09-24T08:00:00+00:00",
        updated_at: "2026-09-24T08:00:00+00:00",
        terminal_at: null,
      },
      { status: 201 },
    ),
  ),
];

export const server = setupServer(...handlers);
