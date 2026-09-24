/**
 * MSW handlers：§12 UI 行验证用的 fake 后端。
 * 响应体与 src/contracts/api.ts 的形状一致（由 sse-wire fixture 覆盖
 * 事件流字节级对齐）。
 */

import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";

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

export const handlers = [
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
