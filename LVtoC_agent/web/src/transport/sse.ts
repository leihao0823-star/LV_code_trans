/**
 * fetch-SSE 传输（设计 §7.3/§7.4）。
 *
 * 协议事实（与 lv_trans/workbench/sse.py encode() 一致，必须逐字对齐）：
 * - 行尾 CRLF；帧以空行（CRLF CRLF）结束；
 * - `event: run.ready|run.event|run.complete|stream.closed`；
 * - `id: <request_id>:<sequence>`（sequence 是 durable 游标）；
 * - `data: {...}` 恒为单行紧凑 JSON（文本内换行已被 JSON 转义）；
 * - 心跳是 `: keep-alive` 注释行，不构成帧；
 * - chunk 边界可能落在任意字节：解析器不得假设一帧在一个 chunk 内。
 *
 * 重连：closed 帧/网络错误/EOF（未收到 complete）时以最后应用的 sequence
 * 为 cursor 重连（?after= 查询参数）。没有收到 complete 不能宣称成功
 * （§7.4 末段）。
 */

import { isEventEnvelope, isSequence, type SseFrame } from "../contracts/events";
import { ApiError } from "./http";
import { currentToken } from "./http";

export interface SseStreamOptions {
  conversationId: string;
  requestId: string;
  /** 初始 cursor（重连时为最后应用的 sequence；初次为 null）。 */
  cursor: number | null;
  /** Return the actual applied sequence; the wire watermark alone never advances cursor. */
  onFrame: (frame: SseFrame) => number | void;
  signal: AbortSignal;
  /** 测试注入：自定义 fetch。 */
  fetchImpl?: typeof fetch;
}

/** 从字节流增量解析 SSE 帧；独立导出以便 parser 单测。 */
export class SseParser {
  private buffer = "";

  push(chunk: string): SseFrame[] {
    this.buffer += chunk;
    const frames: SseFrame[] = [];
    let boundary = this.buffer.indexOf("\r\n\r\n");
    while (boundary !== -1) {
      const block = this.buffer.slice(0, boundary);
      this.buffer = this.buffer.slice(boundary + 4);
      const frame = parseBlock(block);
      if (frame !== null) {
        frames.push(frame);
      }
      boundary = this.buffer.indexOf("\r\n\r\n");
    }
    return frames;
  }

  /** 流结束后残余块：解析不了就丢弃，由上层按游标重连。 */
  finish(): SseFrame[] {
    if (this.buffer.trim() === "") {
      this.buffer = "";
      return [];
    }
    const frame = parseBlock(this.buffer);
    this.buffer = "";
    return frame === null ? [] : [frame];
  }
}

function parseBlock(block: string): SseFrame | null {
  let data = "";
  let id: string | undefined;
  for (const line of block.split("\r\n")) {
    if (line === "" || line.startsWith(":")) {
      continue; // 注释/心跳；kind 在 data 内，id 行提供 ready 的 run 身份
    }
    if (line.startsWith("id:")) id = line.slice(3).trimStart();
    if (line.startsWith("data:")) {
      data += line.slice("data:".length).trimStart();
    }
  }
  if (data === "") {
    return null;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(data) as unknown;
  } catch {
    return null; // 损坏帧：上层按游标重连，不假装连续
  }
  if (typeof parsed !== "object" || parsed === null) {
    return null;
  }
  const body = parsed as Record<string, unknown>;
  const kind = body["kind"];
  const watermark = body["watermark"];
  if (typeof kind !== "string" || !isSequence(watermark)) return null;
  if (id !== undefined && sequenceFromId(id) !== watermark) return null;
  const requestId = id === undefined ? undefined : id.slice(0, id.lastIndexOf(":"));
  if (kind === "event") {
    const event = body["event"];
    if (!isEventEnvelope(event) || event.sequence !== watermark ||
        (requestId !== undefined && event.request_id !== requestId)) return null;
    return { kind: "event", watermark, requestId, event };
  }
  if (kind === "ready") {
    const snapshot = body["snapshot"];
    if (typeof snapshot !== "object" || snapshot === null || Array.isArray(snapshot)) return null;
    return { kind: "ready", watermark, requestId, snapshot: snapshot as Record<string, unknown> };
  }
  if (kind === "complete" || kind === "closed") {
    return { kind, watermark, requestId };
  }
  return null;
}

/** id 行 `<request_id>:<sequence>` → sequence；不合法返回 null。 */
export function sequenceFromId(id: string): number | null {
  const index = id.lastIndexOf(":");
  if (index === -1) {
    return null;
  }
  const tail = id.slice(index + 1);
  if (!/^\d+$/.test(tail)) {
    return null;
  }
  const sequence = Number(tail);
  return isSequence(sequence) ? sequence : null;
}

export type StreamOutcome = "complete" | "closed" | "aborted" | "eof";

export interface SseStreamHandle {
  /** 已应用的最后 durable sequence（重连 cursor）。 */
  lastSequence: () => number | null;
  done: () => boolean;
  wait: () => Promise<StreamOutcome>;
}

export async function openRunStream(
  options: SseStreamOptions,
): Promise<SseStreamHandle> {
  const { conversationId, requestId, cursor, onFrame, signal } = options;
  let lastSequence = cursor;
  let outcome: StreamOutcome = "eof";

  const applyFrame = (frame: SseFrame): void => {
    if (signal.aborted) { outcome = "aborted"; return; }
    const applied = onFrame(frame);
    if (isSequence(applied)) lastSequence = Math.max(lastSequence ?? 0, applied);
    if (frame.kind === "complete" || frame.kind === "closed") {
      outcome = frame.kind;
    }
  };

  const headers: Record<string, string> = {
    Origin: window.location.origin,
    Accept: "text/event-stream",
  };
  const token = currentToken();
  if (token !== null) {
    headers["Authorization"] = "Bearer ".concat(token);
  }
  const doFetch = options.fetchImpl ?? fetch;
  const url =
    "/api/v1/conversations/".concat(
      encodeURIComponent(conversationId),
      "/runs/",
      encodeURIComponent(requestId),
      "/events",
    ) + (cursor === null ? "" : "?after=".concat(String(cursor)));
  const stopped = (): SseStreamHandle => ({
    lastSequence: () => lastSequence, done: () => false, wait: async () => "aborted",
  });
  if (signal.aborted) return stopped();
  let response: Response;
  try {
    response = await doFetch(url, { method: "GET", headers, signal, cache: "no-store" });
  } catch {
    if (signal.aborted) return stopped();
    throw new ApiError(0, { code: "network_error", message: "无法连接本地服务", retryable: true, request_id: requestId });
  }
  if (signal.aborted) { await response.body?.cancel().catch(() => undefined); return stopped(); }
  if (!response.ok) {
    await response.body?.cancel().catch(() => undefined);
    // Never copy an upstream body (or credentials) into a connection error.
    const code = response.status === 401 || response.status === 403 ? "auth_failed" :
      response.status === 429 ? "stream_limit" : response.status === 410 ? "cursor_invalid" :
      response.status === 404 ? "run_not_found" : "stream_http_error";
    throw new SseHttpError(response.status, code, retryDelay(response.headers.get("Retry-After")));
  }
  if (response.body === null) throw new SseHttpError(response.status, "stream_empty", null);

  const parser = new SseParser();
  const reader = (response.body as ReadableStream<Uint8Array>).getReader();
  const decoder = new TextDecoder("utf-8");
  const abortReader = () => {
    outcome = "aborted";
    void reader.cancel().catch(() => undefined);
  };
  signal.addEventListener("abort", abortReader, { once: true });
  const pump = (async (): Promise<void> => {
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) {
          break;
        }
        for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
          applyFrame(frame);
          if (outcome !== "eof") {
            await reader.cancel().catch(() => undefined);
            return;
          }
        }
      }
      if (!signal.aborted) {
        for (const frame of parser.push(decoder.decode())) applyFrame(frame);
        for (const frame of parser.finish()) applyFrame(frame);
      }
    } catch (error) {
      if (signal.aborted || (error instanceof DOMException && error.name === "AbortError")) {
        outcome = "aborted";
        return;
      }
      // 网络中断：outcome 保持 eof，由上层按游标重连。
    } finally {
      signal.removeEventListener("abort", abortReader);
      reader.releaseLock();
    }
  })();

  return {
    lastSequence: () => lastSequence,
    done: () => outcome === "complete" || outcome === "closed",
    wait: async () => {
      await pump;
      return outcome;
    },
  };
}

export class SseHttpError extends ApiError {
  readonly retryAfterMs: number | null;
  constructor(status: number, code: string, retryAfterMs: number | null) {
    super(status, { code, message: "运行连接暂不可用", retryable: status === 429 || status >= 500 || status === 0, request_id: null });
    this.retryAfterMs = retryAfterMs;
  }
}

function retryDelay(value: string | null): number | null {
  if (value === null) return null;
  const seconds = Number(value);
  const ms = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(value) - Date.now();
  return Number.isFinite(ms) ? Math.max(250, Math.min(30000, ms)) : null;
}

/** Application-owned reconnect driver lives in app/runtime/RunRuntime.tsx. */
