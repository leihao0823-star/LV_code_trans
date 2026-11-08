/**
 * 事件与 SSE 帧契约（设计 §7.3/§7.4，对应 lv_trans/workbench/{events,sse}.py）。
 *
 * durable EventEnvelope 与 transport 帧（ready/event/complete/closed）分离：
 * 只有 event 帧携带 durable sequence；id 行格式 `<request_id>:<sequence>`；
 * 心跳是 `: keep-alive` 注释行；行尾 CRLF；data 恒为单行 JSON。
 */

export const EVENT_SCHEMA_VERSION = 1;

export type RunEventType =
  | "run.created"
  | "run.status"
  | "run.terminal"
  | "assistant.delta"
  | "assistant.progress"
  | "assistant.reasoning_delta"
  | "tool.started"
  | "tool.progress"
  | "tool.completed"
  | "tool.failed"
  | "approval.requested"
  | "approval.resolved"
  | "attachment.prepared"
  | "artifact.updated"
  | "artifact.report_available"
  | "run.cancel_requested"
  | "run.force_cancel_requested";

export type TerminalRunStatus =
  | "completed"
  | "failed"
  | "canceled"
  | "interrupted";

export function isTerminalRunStatus(status: string): status is TerminalRunStatus {
  return (
    status === "completed" ||
    status === "failed" ||
    status === "canceled" ||
    status === "interrupted"
  );
}

/** payload 按 type 白名单区分联合；未知键在服务端已被拒绝。 */
export interface EventPayloads {
  "run.created": { request_id: string };
  "run.status": { status: string; phase: string };
  "run.terminal": { status: string; error: string };
  "assistant.delta": { text: string };
  "assistant.progress": { text: string };
  "assistant.reasoning_delta": { text: string };
  "tool.started": { tool_call_id: string; tool_name: string };
  "tool.progress": { tool_call_id: string; phase: string };
  "tool.completed": { tool_call_id: string; ok: boolean };
  "tool.failed": { tool_call_id: string; error: string };
  "approval.requested": {
    approval_id: string;
    kind: string;
    tool_name: string;
  };
  "approval.resolved": { approval_id: string; decision: string };
  "attachment.prepared": { attachment_id: string; name: string };
  "artifact.updated": { artifact_id: string; revision: number };
  "artifact.report_available": { artifact_id: string };
  "run.cancel_requested": { request_id: string };
  "run.force_cancel_requested": { request_id: string };
}

export interface EventEnvelope<T extends RunEventType = RunEventType> {
  schema_version: number;
  type: T;
  conversation_id: string;
  request_id: string;
  sequence: number;
  timestamp: string;
  payload: EventPayloads[T];
}

/**
 * 判别联合：默认泛型 EventEnvelope 的 type/payload 不相关（switch 收窄失效），
 * 消费端（reducer/ingest）一律用本联合。
 */
export type AnyEventEnvelope = {
  [K in RunEventType]: EventEnvelope<K>;
}[RunEventType];

// -- SSE transport 帧 ----------------------------------------------------------------

export type StreamFrameKind = "ready" | "event" | "complete" | "closed";

export interface RunReadyFrame {
  /** Identity from the SSE id line; ready.snapshot itself has no run identity. */
  requestId?: string;
  kind: "ready";
  watermark: number;
  snapshot: Record<string, unknown>;
}

export interface RunEventFrame {
  requestId?: string;
  kind: "event";
  watermark: number;
  event: AnyEventEnvelope;
}

export interface RunCompleteFrame {
  requestId?: string;
  kind: "complete";
  watermark: number;
}

export interface StreamClosedFrame {
  requestId?: string;
  kind: "closed";
  watermark: number;
}

export type SseFrame =
  | RunReadyFrame
  | RunEventFrame
  | RunCompleteFrame
  | StreamClosedFrame;

/** Runtime wire validation before calling the pure reducer. */
export function isEventEnvelope(value: unknown): value is AnyEventEnvelope {
  if (typeof value !== "object" || value === null) return false;
  const event = value as Record<string, unknown>;
  if (event["schema_version"] !== EVENT_SCHEMA_VERSION ||
      typeof event["conversation_id"] !== "string" ||
      typeof event["request_id"] !== "string" ||
      typeof event["timestamp"] !== "string" ||
      !isSequence(event["sequence"]) || event["sequence"] === 0 ||
      typeof event["type"] !== "string") return false;
  const payload = event["payload"];
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) return false;
  const fields: Record<string, Record<string, string>> = {
    "run.created": { request_id: "string" },
    "run.status": { status: "string", phase: "string" },
    "run.terminal": { status: "string", error: "string" },
    "assistant.delta": { text: "string" },
    "assistant.progress": { text: "string" },
    "assistant.reasoning_delta": { text: "string" },
    "tool.started": { tool_call_id: "string", tool_name: "string" },
    "tool.progress": { tool_call_id: "string", phase: "string" },
    "tool.completed": { tool_call_id: "string", ok: "boolean" },
    "tool.failed": { tool_call_id: "string", error: "string" },
    "approval.requested": { approval_id: "string", kind: "string", tool_name: "string" },
    "approval.resolved": { approval_id: "string", decision: "string" },
    "attachment.prepared": { attachment_id: "string", name: "string" },
    "artifact.updated": { artifact_id: "string", revision: "number" },
    "artifact.report_available": { artifact_id: "string" },
    "run.cancel_requested": { request_id: "string" },
    "run.force_cancel_requested": { request_id: "string" },
  };
  if (!Object.hasOwn(fields, event["type"])) return false;
  const expected = fields[event["type"]];
  if (expected === undefined) return false;
  const body = payload as Record<string, unknown>;
  return Object.entries(expected).every(([key, type]) => typeof body[key] === type) &&
    Object.keys(body).every((key) => Object.hasOwn(expected, key)) &&
    (event["type"] !== "artifact.updated" || isSequence(body["revision"])) &&
    (!Object.hasOwn(expected, "request_id") || body["request_id"] === event["request_id"]) &&
    (event["type"] !== "run.terminal" || isTerminalRunStatus(String(body["status"])));
}

export function isSequence(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

export const SSE_EVENT_NAMES: Record<StreamFrameKind, string> = {
  ready: "run.ready",
  event: "run.event",
  complete: "run.complete",
  closed: "stream.closed",
};
