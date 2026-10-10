/**
 * SseParser 对真实 Python 编码器的字节级对齐（§7.3/§12 共享夹具）。
 * 夹具由 scripts/generate_sse_fixture.py 用 lv_trans.workbench.sse 生成。
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";
import {
  SseParser,
  sequenceFromId,
  openRunStream,
  SseHttpError,
} from "../../src/transport/sse";
import type { SseFrame } from "../../src/contracts/events";

const FIXTURE = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "fixtures", "sse-wire.bin"),
  "utf-8",
);

/** 以任意 chunk 边界切分喂入：解析器不得假设一帧在一个 chunk 内。 */
function parseInChunks(text: string, sizes: number[]): SseFrame[] {
  const parser = new SseParser();
  const frames: SseFrame[] = [];
  let index = 0;
  let step = 0;
  while (index < text.length) {
    const size = sizes[step % sizes.length] ?? 1;
    frames.push(...parser.push(text.slice(index, index + size)));
    index += size;
    step += 1;
  }
  frames.push(...parser.finish());
  return frames;
}

function kinds(frames: SseFrame[]): string[] {
  return frames.map((frame) => frame.kind);
}

describe("SseParser × 真实编码器夹具", () => {
  it("整段喂入：ready → 2×event → complete，心跳被跳过", () => {
    const frames = parseInChunks(FIXTURE, [FIXTURE.length]);
    expect(kinds(frames)).toEqual(["ready", "event", "event", "complete"]);
  });

  it("7 字节一 chunk：任意边界切分不丢帧不碎帧", () => {
    const frames = parseInChunks(FIXTURE, [7]);
    expect(kinds(frames)).toEqual(["ready", "event", "event", "complete"]);
  });

  it("13/3/29 混合尺寸 chunk：同样完整", () => {
    const frames = parseInChunks(FIXTURE, [13, 3, 29]);
    expect(kinds(frames)).toEqual(["ready", "event", "event", "complete"]);
  });

  it("assistant.delta 中文与转义换行逐字保留", () => {
    const frames = parseInChunks(FIXTURE, [11]);
    const delta = frames.find(
      (frame) => frame.kind === "event" && frame.event.type === "assistant.delta",
    );
    expect(delta).toBeDefined();
    if (delta?.kind === "event") {
      expect(delta.event.payload).toEqual({
        text: "第一行\n第二行：包含反斜杠 \\ 与引号 \"",
      });
      expect(delta.event.sequence).toBe(2);
      expect(delta.event.conversation_id).toBe("conv-fixture");
    }
  });

  it("tool.started payload 与 sequence 完整", () => {
    const frames = parseInChunks(FIXTURE, [5]);
    const started = frames.find(
      (frame) => frame.kind === "event" && frame.event.type === "tool.started",
    );
    if (started?.kind === "event") {
      expect(started.event.payload).toEqual({
        tool_call_id: "call-1",
        tool_name: "read_vi",
      });
      expect(started.event.sequence).toBe(3);
    } else {
      expect.unreachable("tool.started 帧缺失");
    }
  });

  it("ready 帧带空 snapshot；complete watermark 正确", () => {
    const frames = parseInChunks(FIXTURE, [FIXTURE.length]);
    const ready = frames[0];
    const complete = frames[frames.length - 1];
    if (ready?.kind !== "ready" || complete?.kind !== "complete") {
      expect.unreachable("帧序错误");
      return;
    }
    expect(ready.watermark).toBe(1);
    expect(ready.snapshot).toEqual({});
    expect(complete.watermark).toBe(3);
  });
});

describe("SseParser 损坏输入", () => {
  it("data JSON 损坏：整帧丢弃，不抛异常", () => {
    const parser = new SseParser();
    const frames = parser.push(
      'event: run.event\r\nid: r:9\r\ndata: {"kind":"event","watermark":9,"event":\r\n\r\n',
    );
    expect(frames).toEqual([]);
  });

  it("注释/心跳块不产生帧", () => {
    const parser = new SseParser();
    expect(parser.push(": keep-alive\r\n\r\n")).toEqual([]);
  });

  it("未知 kind 的帧被拒绝", () => {
    const parser = new SseParser();
    const frames = parser.push(
      'data: {"kind":"mystery","watermark":1}\r\n\r\n',
    );
    expect(frames).toEqual([]);
  });

  it("finish 只回收非空残余", () => {
    const parser = new SseParser();
    parser.push("data: ");
    expect(parser.finish()).toEqual([]);
  });
});

describe("transport errors and actual applied cursor", () => {
  const options = () => ({ conversationId: "conv-fixture", requestId: "req-fixture", cursor: 1,
    signal: new AbortController().signal, onFrame: () => undefined });

  it("does not advance cursor merely because frames were received", async () => {
    const handle = await openRunStream({ ...options(), fetchImpl: vi.fn(async () => new Response(FIXTURE)) });
    await handle.wait();
    expect(handle.lastSequence()).toBe(1);
  });

  it("accepts only explicit applied sequence from consumer", async () => {
    const handle = await openRunStream({ ...options(), fetchImpl: vi.fn(async () => new Response(FIXTURE)),
      onFrame: (frame) => frame.kind === "event" && frame.event.sequence === 2 ? 2 : undefined });
    await handle.wait();
    expect(handle.lastSequence()).toBe(2);
  });

  it("pre-abort skips fetch; fetch abort resolves aborted rather than rejecting", async () => {
    const controller = new AbortController();
    const fetchImpl = vi.fn(async () => new Response(""));
    controller.abort();
    expect(await (await openRunStream({ ...options(), signal: controller.signal, fetchImpl })).wait()).toBe("aborted");
    expect(fetchImpl).not.toHaveBeenCalled();
    const during = new AbortController();
    const aborted = vi.fn(async () => { during.abort(); throw new DOMException("aborted", "AbortError"); });
    expect(await (await openRunStream({ ...options(), signal: during.signal, fetchImpl: aborted })).wait()).toBe("aborted");
  });

  it("pending reader cancels on abort and no late frame applies", async () => {
    const controller = new AbortController();
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({ cancel });
    const onFrame = vi.fn();
    const handle = await openRunStream({ ...options(), signal: controller.signal, onFrame,
      fetchImpl: vi.fn(async () => new Response(body)) });
    controller.abort();
    expect(await handle.wait()).toBe("aborted");
    expect(cancel).toHaveBeenCalledOnce();
    expect(onFrame).not.toHaveBeenCalled();
  });

  it("classifies 429/auth/cursor/404 without leaking upstream body", async () => {
    for (const [status, code] of [[429, "stream_limit"], [401, "auth_failed"], [410, "cursor_invalid"], [404, "run_not_found"]] as const) {
      const error = await openRunStream({ ...options(), fetchImpl: vi.fn(async () => new Response("sensitive-upstream-body", {
        status, headers: { "Retry-After": "9999999" },
      })) }).catch((error: unknown) => error);
      expect(error).toBeInstanceOf(SseHttpError);
      expect(error).toMatchObject({ status, code, retryAfterMs: 30000 });
      expect(String(error)).not.toContain("sensitive-upstream-body");
    }
  });

  it("network fetch reject is classified instead of unhandled", async () => {
    await expect(openRunStream({ ...options(), fetchImpl: vi.fn(async () => { throw new TypeError("offline"); }) }))
      .rejects.toMatchObject({ status: 0, code: "network_error" });
  });

  it("validates id identity/watermark and rejects unsafe sequence/payload", () => {
    const parser = new SseParser();
    expect(parser.push('id: req:2\r\ndata: {"kind":"complete","watermark":3}\r\n\r\n')).toEqual([]);
    expect(parser.push('data: {"kind":"ready","watermark":1.5,"snapshot":{}}\r\n\r\n')).toEqual([]);
    expect(parser.push('data: {"kind":"ready","watermark":0,"snapshot":null}\r\n\r\n')).toEqual([]);
    expect(sequenceFromId("req:9007199254740992")).toBeNull();
  });
});

describe("sequenceFromId", () => {
  it("解析 <request_id>:<sequence>", () => {
    expect(sequenceFromId("req-fixture:42")).toBe(42);
    expect(sequenceFromId("with:colons:in:id:7")).toBe(7);
  });

  it("拒绝非数字尾部与缺冒号", () => {
    expect(sequenceFromId("req:abc")).toBeNull();
    expect(sequenceFromId("req-fixture")).toBeNull();
    expect(sequenceFromId("")).toBeNull();
  });
});
