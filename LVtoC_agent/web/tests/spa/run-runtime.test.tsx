import { QueryClient } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MessageRecordDto, RunDetailDto } from "../../src/contracts/api";
import type { SseFrame } from "../../src/contracts/events";
import { RunRuntimeController, historyContainsTail, sleepAbortable } from "../../src/app/runtime/RunRuntime";
import { useRunStream } from "../../src/features/transcript/useRunStream";
import { initialProjection, useRunsStore, type RunProjection } from "../../src/stores/runs";
import { useSessionStore } from "../../src/stores/session";
import { useUiStore } from "../../src/stores/ui";
import { SseHttpError, type SseStreamOptions, type StreamOutcome } from "../../src/transport/sse";

function detail(conversationId: string, requestId: string, projection: RunProjection): RunDetailDto {
  return { conversation_id: conversationId, request_id: requestId, projection: { ...projection },
    high_water: projection.last_sequence, last_sequence: projection.last_sequence,
    status: projection.status, phase: projection.phase, idempotency_key: "test-key", request_digest: "",
    config_summary: {}, created_at: "", updated_at: "", terminal_at: projection.terminal ? "now" : null };
}
function message(conversationId = "c1", requestId = "r1", text = "final"): MessageRecordDto {
  return { id: "m1", conversation_id: conversationId, request_id: requestId, ordinal: 2,
    role: "assistant", kind: "text", payload_version: 1, payload: { content: text } };
}
function ready(requestId: string, projection: RunProjection): SseFrame {
  return { kind: "ready", requestId, snapshot: { ...projection }, watermark: projection.last_sequence };
}
function delta(requestId: string, conversationId: string, sequence: number, text: string): SseFrame {
  return { kind: "event", requestId, watermark: sequence, event: {
    schema_version: 1, request_id: requestId, conversation_id: conversationId, sequence,
    timestamp: "now", type: "assistant.delta", payload: { text },
  } };
}
async function flush(): Promise<void> { await vi.advanceTimersByTimeAsync(0); }

let runtime: RunRuntimeController | undefined;
let queryClient: QueryClient;
let connections: SseStreamOptions[];
let getRun: ReturnType<typeof vi.fn<(...args: [string, string, AbortSignal?]) => Promise<RunDetailDto>>>;
let listMessages: ReturnType<typeof vi.fn<typeof import("../../src/transport/client").api.listMessages>>;

function setup(openStream?: typeof import("../../src/transport/sse").openRunStream): RunRuntimeController {
  runtime = new RunRuntimeController(queryClient, {
    getRun, listMessages, pollMs: 5000, hiddenPollMs: 30000,
    openStream: openStream ?? (async (options) => {
      connections.push(options);
      let finish: (value: StreamOutcome) => void = () => undefined;
      const outcome = new Promise<StreamOutcome>((resolve) => { finish = resolve; });
      const abort = () => finish("aborted");
      options.signal.addEventListener("abort", abort, { once: true });
      if (options.signal.aborted) abort();
      return { lastSequence: () => options.cursor, done: () => false,
        wait: async () => {
          const result = await outcome;
          options.signal.removeEventListener("abort", abort);
          return result;
        } };
    }),
  });
  runtime.start();
  return runtime;
}

beforeEach(() => {
  vi.useFakeTimers();
  useRunsStore.setState({ tails: {}, activeByConversation: {} });
  useUiStore.setState({ selectedConversationId: "c1" });
  useSessionStore.setState({ phase: "ready", lockReason: null });
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  connections = [];
  getRun = vi.fn(async (conversationId: string, requestId: string) => {
    const projection = useRunsStore.getState().tails[requestId]?.projection ?? initialProjection();
    return detail(conversationId, requestId, projection);
  });
  listMessages = vi.fn(async () => ({ items: [] as MessageRecordDto[], next_after_ordinal: null }));
});
afterEach(async () => {
  runtime?.stop();
  runtime = undefined;
  await flush();
  queryClient.clear();
  vi.useRealTimers();
});

describe("application run ownership", () => {
  it("view mount/navigation/unmount do not stop or duplicate active runs", async () => {
    setup();
    const hook = renderHook(({ conversationId, requestId }) => useRunStream(conversationId, requestId), {
      initialProps: { conversationId: "c1", requestId: "r1" },
    });
    await flush();
    const first = connections[0];
    expect(first).toBeDefined();
    first?.onFrame(ready("r1", { ...initialProjection(), text: "kept", last_sequence: 5 }));
    hook.rerender({ conversationId: "c2", requestId: "r2" });
    await flush();
    hook.unmount();
    await flush();
    expect(first?.signal.aborted).toBe(false);
    expect(connections.filter((connection) => connection.requestId === "r1")).toHaveLength(1);
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("kept");
  });

  it("ready snapshot at H plus events above H projects without duplication", async () => {
    useRunsStore.getState().beginTail("c1", "r1");
    setup();
    await flush();
    const connection = connections[0];
    expect(connection?.onFrame(ready("r1", { ...initialProjection(), text: "snapshot", last_sequence: 5 }))).toBe(5);
    expect(connection?.onFrame(delta("r1", "c1", 5, "duplicate"))).toBe(5);
    expect(connection?.onFrame(delta("r1", "c1", 6, "+live"))).toBe(6);
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("snapshot+live");
  });

  it("ready + complete terminal with no events confirms history and keeps output", async () => {
    listMessages.mockResolvedValue({ items: [message()], next_after_ordinal: null });
    useRunsStore.getState().beginTail("c1", "r1");
    setup();
    await flush();
    connections[0]?.onFrame(ready("r1", { ...initialProjection(), terminal: true, status: "completed", text: "final", last_sequence: 8 }));
    connections[0]?.onFrame({ kind: "complete", requestId: "r1", watermark: 8 });
    await flush();
    const tail = useRunsStore.getState().tails["r1"];
    expect(tail?.projection).toMatchObject({ terminal: true, status: "completed", text: "final", last_sequence: 8 });
    expect(tail?.historyConfirmed).toBe(true);
    expect(listMessages).toHaveBeenCalledWith("c1", { latest: true, limit: 200 }, expect.any(AbortSignal));
  });

  it("complete does not manufacture business terminal; repair resumes from applied snapshot", async () => {
    getRun.mockResolvedValue(detail("c1", "r1", { ...initialProjection(), text: "recovered", last_sequence: 4 }));
    useRunsStore.getState().beginTail("c1", "r1");
    setup();
    await flush();
    connections[0]?.onFrame(ready("r1", { ...initialProjection(), last_sequence: 1 }));
    connections[0]?.onFrame({ kind: "complete", requestId: "r1", watermark: 1 });
    await vi.advanceTimersByTimeAsync(250);
    expect(useRunsStore.getState().tails["r1"]?.projection.terminal).toBe(false);
    expect(connections[1]?.cursor).toBe(4);
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("recovered");
  });

  it("old ready cannot rewind current text or the reconnection cursor", async () => {
    useRunsStore.getState().beginTail("c1", "r1", { ...initialProjection(), text: "new", last_sequence: 5 });
    setup();
    await flush();
    expect(connections[0]?.cursor).toBe(5);
    expect(connections[0]?.onFrame(ready("r1", { ...initialProjection(), text: "old", last_sequence: 3 }))).toBe(5);
    connections[0]?.onFrame(delta("r1", "c1", 6, "+live"));
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("new+live");
  });

  it("foreign frame identity is rejected before snapshot application", async () => {
    useRunsStore.getState().beginTail("c1", "r1");
    setup();
    await flush();
    connections[0]?.onFrame(ready("other", { ...initialProjection(), text: "foreign", last_sequence: 5 }));
    expect(connections[0]?.signal.aborted).toBe(true);
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("");
  });

  it("gap recovery GET has AbortSignal; late response after deletion cannot resurrect or drift", async () => {
    let resolve: (value: RunDetailDto) => void = () => undefined;
    getRun.mockImplementation(() => new Promise((done) => { resolve = done; }));
    useRunsStore.getState().beginTail("c1", "r1", { ...initialProjection(), text: "kept", last_sequence: 5 });
    setup();
    await flush();
    connections[0]?.onFrame(ready("r1", { ...initialProjection(), text: "kept", last_sequence: 5 }));
    connections[0]?.onFrame(delta("r1", "c1", 9, "gap"));
    await vi.advanceTimersByTimeAsync(250);
    const signal = getRun.mock.calls[0]?.[2];
    expect(signal).toBeInstanceOf(AbortSignal);
    useRunsStore.getState().dropConversation("c1");
    await flush();
    expect(signal?.aborted).toBe(true);
    resolve(detail("c1", "r1", { ...initialProjection(), text: "late", last_sequence: 9 }));
    await flush();
    expect(useRunsStore.getState().tails["r1"]).toBeUndefined();
  });

  it("foreign GET snapshot never overwrites local identity", async () => {
    getRun.mockResolvedValue(detail("other", "r1", { ...initialProjection(), text: "foreign", last_sequence: 9 }));
    useRunsStore.getState().beginTail("c1", "r1", { ...initialProjection(), text: "kept", last_sequence: 5 });
    setup(async () => { throw new SseHttpError(410, "cursor_invalid", null); });
    await vi.advanceTimersByTimeAsync(250);
    expect(getRun).toHaveBeenCalled();
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("kept");
    expect(useRunsStore.getState().tails["r1"]?.projection.last_sequence).toBe(5);
  });

  it("max four streams, foreground/pending priority and overflow GET polling; no duplicate owner on promotion", async () => {
    useUiStore.setState({ selectedConversationId: "c6" });
    for (let index = 1; index <= 6; index += 1) {
      useRunsStore.getState().beginTail(`c${index}`, `r${index}`, { ...initialProjection(), last_sequence: 1,
        pending_approval: index === 5 ? "approval" : null });
    }
    setup();
    await flush();
    expect(connections).toHaveLength(4);
    expect(connections.map((connection) => connection.requestId)).toEqual(expect.arrayContaining(["r5", "r6"]));
    expect(getRun).toHaveBeenCalledTimes(2);
    useUiStore.setState({ selectedConversationId: "c4" });
    await flush();
    const active = connections.filter((connection) => !connection.signal.aborted);
    expect(active).toHaveLength(4);
    expect(active.map((connection) => connection.requestId)).toContain("r4");
    expect(new Set(active.map((connection) => connection.requestId)).size).toBe(4);
    const count = getRun.mock.calls.length;
    await vi.advanceTimersByTimeAsync(5000);
    expect(getRun.mock.calls.length).toBeGreaterThan(count);
  });

  it("overflow polling is throttled while the document is hidden", async () => {
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    try {
      for (let index = 1; index <= 5; index += 1) {
        useRunsStore.getState().beginTail(`c${index}`, `r${index}`, { ...initialProjection(), last_sequence: 1 });
      }
      setup();
      await flush();
      expect(getRun).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(5000);
      expect(getRun).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(25000);
      expect(getRun).toHaveBeenCalledTimes(2);
    } finally { hidden.mockRestore(); }
  });

  it("aborting before stream fetch resolves prevents late ready mutation and reconnect", async () => {
    let resolve: (handle: Awaited<ReturnType<typeof import("../../src/transport/sse").openRunStream>>) => void = () => undefined;
    useRunsStore.getState().beginTail("c1", "r1");
    const owner = setup((options) => {
      connections.push(options);
      return new Promise((done) => { resolve = done; });
    });
    await flush();
    owner.stop();
    expect(connections[0]?.signal.aborted).toBe(true);
    connections[0]?.onFrame(ready("r1", { ...initialProjection(), text: "late", last_sequence: 5 }));
    resolve({ lastSequence: () => 5, done: () => false, wait: async () => "eof" });
    await vi.advanceTimersByTimeAsync(20000);
    expect(connections).toHaveLength(1);
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("");
  });

  it("stop/restart waits for aborting owner to settle instead of duplicating it", async () => {
    let release: () => void = () => undefined;
    useRunsStore.getState().beginTail("c1", "r1");
    const owner = setup(async (options) => {
      connections.push(options);
      const waiting = new Promise<StreamOutcome>((resolve) => { release = () => resolve("aborted"); });
      return { lastSequence: () => null, done: () => false, wait: () => waiting };
    });
    await flush();
    owner.stop();
    owner.start();
    await flush();
    expect(connections).toHaveLength(1);
    release();
    await flush();
    expect(connections).toHaveLength(2);
    release();
    owner.stop();
  });

  it("EOF/closed reconnect use actual applied cursor, not the transport's reported cursor", async () => {
    const open = vi.fn(async (options: SseStreamOptions) => {
      connections.push(options);
      options.onFrame(ready("r1", { ...initialProjection(), last_sequence: 1 }));
      if (connections.length === 1) options.onFrame(delta("r1", "c1", 2, "kept"));
      else options.onFrame({ kind: "closed", requestId: "r1", watermark: 999 });
      return { lastSequence: () => 999, done: () => false, wait: async () => "eof" as const };
    });
    useRunsStore.getState().beginTail("c1", "r1");
    setup(open);
    await vi.advanceTimersByTimeAsync(20000);
    expect(connections).toHaveLength(5);
    expect(connections.slice(1).every((connection) => connection.cursor === 2)).toBe(true);
    expect(useRunsStore.getState().tails["r1"]?.projection).toMatchObject({ text: "kept", terminal: false, last_sequence: 2 });
    expect(useRunsStore.getState().tails["r1"]?.stream).toBe("error");
  });

  it("cursor invalidation fetches authoritative snapshot then resumes from its applied sequence", async () => {
    getRun.mockResolvedValue(detail("c1", "r1", { ...initialProjection(), text: "snapshot", last_sequence: 7 }));
    const open = vi.fn(async (options: SseStreamOptions) => {
      connections.push(options);
      if (connections.length === 1) throw new SseHttpError(410, "cursor_invalid", null);
      return { lastSequence: () => null, done: () => false, wait: async () => "eof" as const };
    });
    useRunsStore.getState().beginTail("c1", "r1");
    setup(open);
    await vi.advanceTimersByTimeAsync(250);
    expect(connections[1]?.cursor).toBe(7);
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("snapshot");
  });

  it("artifact same-ID revisions and approval events invalidate shared query keys", async () => {
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    useRunsStore.getState().beginTail("c1", "r1");
    setup();
    await flush();
    connections[0]?.onFrame(ready("r1", { ...initialProjection(), last_sequence: 1 }));
    invalidate.mockClear();
    for (let revision = 1; revision <= 2; revision += 1) {
      connections[0]?.onFrame({ kind: "event", requestId: "r1", watermark: revision + 1, event: {
        schema_version: 1, request_id: "r1", conversation_id: "c1", timestamp: "now", sequence: revision + 1,
        type: "artifact.updated", payload: { artifact_id: "same", revision },
      } });
    }
    expect(invalidate.mock.calls.filter(([filter]) => filter?.queryKey?.[0] === "artifacts")).toHaveLength(2);
    expect(invalidate.mock.calls.filter(([filter]) => filter?.queryKey?.[0] === "artifact-preview")).toHaveLength(2);
    connections[0]?.onFrame({ kind: "event", requestId: "r1", watermark: 4, event: {
      schema_version: 1, request_id: "r1", conversation_id: "c1", timestamp: "now", sequence: 4,
      type: "approval.requested", payload: { approval_id: "a1", kind: "tool", tool_name: "write" },
    } });
    connections[0]?.onFrame({ kind: "event", requestId: "r1", watermark: 5, event: {
      schema_version: 1, request_id: "r1", conversation_id: "c1", timestamp: "now", sequence: 5,
      type: "approval.resolved", payload: { approval_id: "a1", decision: "approved" },
    } });
    expect(invalidate.mock.calls.filter(([filter]) => filter?.queryKey?.[0] === "approvals")).toHaveLength(2);
  });

  it("ready/GET watermark advances invalidate missed artifact/approval queries", async () => {
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    getRun.mockResolvedValue(detail("c1", "r1", { ...initialProjection(), last_sequence: 7 }));
    useRunsStore.getState().beginTail("c1", "r1");
    setup();
    await flush();
    connections[0]?.onFrame(ready("r1", { ...initialProjection(), last_sequence: 3 }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["artifacts", "r1"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["artifact-preview"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["approvals", "r1"] });
    invalidate.mockClear();
    connections[0]?.onFrame(delta("r1", "c1", 9, "gap"));
    await vi.advanceTimersByTimeAsync(250);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["artifacts", "r1"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["approvals", "r1"] });
  });

  it("network rejects have bounded retries and explicit retry restarts", async () => {
    const open = vi.fn(async () => { throw new TypeError("offline"); });
    useRunsStore.getState().beginTail("c1", "r1");
    setup(open);
    await vi.advanceTimersByTimeAsync(20000);
    expect(open).toHaveBeenCalledTimes(5);
    expect(useRunsStore.getState().tails["r1"]?.stream).toBe("error");
    useRunsStore.getState().markStream("r1", "connecting");
    await flush();
    expect(open).toHaveBeenCalledTimes(6);
  });

  it("429 honors Retry-After but still exhausts finite retry budget", async () => {
    const open = vi.fn(async () => { throw new SseHttpError(429, "stream_limit", 500); });
    useRunsStore.getState().beginTail("c1", "r1");
    setup(open);
    await vi.advanceTimersByTimeAsync(499);
    expect(open).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2500);
    expect(open).toHaveBeenCalledTimes(5);
    expect(useRunsStore.getState().tails["r1"]?.stream).toBe("error");
  });

  it("auth locks app and stops retries; run-not-found is distinct fatal state", async () => {
    const open = vi.fn(async () => { throw new SseHttpError(401, "auth_failed", null); });
    useRunsStore.getState().beginTail("c1", "r1");
    setup(open);
    await vi.advanceTimersByTimeAsync(20000);
    expect(open).toHaveBeenCalledTimes(1);
    expect(useSessionStore.getState().phase).toBe("locked");
    runtime?.stop();
    useSessionStore.setState({ phase: "ready" });
    useRunsStore.getState().markStream("r1", "connecting");
    const missing = vi.fn(async () => { throw new SseHttpError(404, "run_not_found", null); });
    setup(missing);
    await vi.advanceTimersByTimeAsync(20000);
    expect(missing).toHaveBeenCalledTimes(1);
    expect(useRunsStore.getState().tails["r1"]?.connectionError).toBe("运行已不可用");
    expect(useSessionStore.getState().phase).toBe("ready");
  });

  it("history failure retains terminal output, not success confirmation", async () => {
    listMessages.mockRejectedValue(new TypeError("offline"));
    useRunsStore.getState().beginTail("c1", "r1", { ...initialProjection(), text: "final", terminal: true,
      status: "failed", error: "business failure", last_sequence: 8 });
    setup();
    await vi.advanceTimersByTimeAsync(20000);
    expect(listMessages).toHaveBeenCalledTimes(5);
    const tail = useRunsStore.getState().tails["r1"];
    expect(tail?.historyConfirmed).not.toBe(true);
    expect(tail?.projection).toMatchObject({ text: "final", terminal: true, error: "business failure" });
    expect(tail?.stream).toBe("error");
  });

  it("terminal handoff is independent of InfiniteData cache shape", async () => {
    queryClient.setQueryData(["messages", "c1"], { pages: [{ items: [], next_after_ordinal: null }], pageParams: [null] });
    listMessages.mockResolvedValue({ items: [message()], next_after_ordinal: null });
    useRunsStore.getState().beginTail("c1", "r1", { ...initialProjection(), text: "final", terminal: true,
      status: "completed", last_sequence: 8 });
    setup();
    await flush();
    expect(useRunsStore.getState().tails["r1"]?.historyConfirmed).toBe(true);
    expect(queryClient.getQueryData(["messages", "c1"])).toMatchObject({ pages: expect.any(Array) });
  });

  it("bounded terminal cache evicts only history-confirmed inactive output", async () => {
    for (let index = 1; index <= 34; index += 1) {
      useRunsStore.getState().beginTail(`c${index}`, `r${index}`, { ...initialProjection(), terminal: true,
        status: "completed", text: "final", last_sequence: 8 });
      useRunsStore.getState().confirmHistory(`r${index}`);
    }
    setup();
    await flush();
    expect(useRunsStore.getState().tails["r1"]?.projection.text).toBe("final"); // foreground retained
    expect(Object.keys(useRunsStore.getState().tails)).toHaveLength(33);
    expect(useRunsStore.getState().tails["r2"]).toBeUndefined();
  });
});

describe("history/abort helpers", () => {
  it("requires exact same conversation/request/content, not merely an assistant row", () => {
    useRunsStore.getState().beginTail("c1", "r1", { ...initialProjection(), terminal: true,
      status: "completed", text: "final", last_sequence: 8 });
    const tail = useRunsStore.getState().tails["r1"];
    if (tail === undefined) throw new Error("missing fixture");
    expect(historyContainsTail([message("c2")], tail)).toBe(false);
    expect(historyContainsTail([message("c1", "r2")], tail)).toBe(false);
    expect(historyContainsTail([message("c1", "r1", "partial")], tail)).toBe(false);
    expect(historyContainsTail([message()], tail)).toBe(true);
  });

  it("already-aborted sleeps do not leave timers behind", async () => {
    const controller = new AbortController();
    controller.abort();
    expect(await sleepAbortable(5000, controller.signal)).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });
});
