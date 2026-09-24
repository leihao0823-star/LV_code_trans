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

import type { AnyEventEnvelope, SseFrame } from "../contracts/events";
import { currentToken } from "./http";

export interface SseStreamOptions {
  conversationId: string;
  requestId: string;
  /** 初始 cursor（重连时为最后应用的 sequence；初次为 null）。 */
  cursor: number | null;
  onFrame: (frame: SseFrame) => void;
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
  for (const line of block.split("\r\n")) {
    if (line === "" || line.startsWith(":")) {
      continue; // 注释/心跳行；event/id 行无需读出（kind 在 data 内）
    }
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
  if (typeof kind !== "string" || typeof watermark !== "number") {
    return null;
  }
  if (kind === "event") {
    const event = body["event"];
    if (typeof event !== "object" || event === null) {
      return null;
    }
    return {
      kind: "event",
      watermark,
      event: event as AnyEventEnvelope,
    };
  }
  if (kind === "ready") {
    const snapshot = body["snapshot"];
    return {
      kind: "ready",
      watermark,
      snapshot:
        typeof snapshot === "object" && snapshot !== null
          ? (snapshot as Record<string, unknown>)
          : {},
    };
  }
  if (kind === "complete" || kind === "closed") {
    return { kind, watermark };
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
  return Number.parseInt(tail, 10);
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
    if (frame.kind === "event") {
      lastSequence = Math.max(lastSequence ?? 0, frame.event.sequence);
    }
    onFrame(frame);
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
  const response = await doFetch(url, {
    method: "GET",
    headers,
    signal,
    cache: "no-store",
  });
  if (!response.ok || response.body === null) {
    return {
      lastSequence: () => lastSequence,
      done: () => false,
      wait: async () => "eof",
    };
  }

  const parser = new SseParser();
  const reader = (response.body as ReadableStream<Uint8Array>).getReader();
  const decoder = new TextDecoder("utf-8");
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
      for (const frame of parser.finish()) {
        applyFrame(frame);
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") {
        outcome = "aborted";
        return;
      }
      // 网络中断：outcome 保持 eof，由上层按游标重连。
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

/** 带重连/快照替换的订阅驱动见 features/transcript/useRunStream.ts。 */
