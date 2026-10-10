/**
 * run 投影 reducer（§7.4 前端职责）：顺序/重复/跳号/外来事件/终态。
 * 纯函数 + zustand store 双层验证。
 */

import { beforeEach, describe, expect, it } from "vitest";
import type { AnyEventEnvelope, RunEventType } from "../../src/contracts/events";
import {
  applyProjectionEvent,
  initialProjection,
  useRunsStore,
  readProjection,
  captureRunDiscovery,
} from "../../src/stores/runs";

function envelope(
  sequence: number,
  type: RunEventType,
  payload: Record<string, unknown>,
  overrides: Partial<AnyEventEnvelope> = {},
): AnyEventEnvelope {
  return {
    schema_version: 1,
    type,
    conversation_id: "conv-1",
    request_id: "run-1",
    sequence,
    timestamp: "2026-09-24T08:00:00+00:00",
    payload,
    ...overrides,
  } as AnyEventEnvelope;
}

describe("applyProjectionEvent（events.py 镜像）", () => {
  it("run.created 重置投影", () => {
    let projection = initialProjection();
    projection = applyProjectionEvent(
      projection,
      envelope(1, "run.created", { request_id: "run-1" }),
    );
    expect(projection.last_sequence).toBe(1);
    expect(projection.status).toBe("preparing");
  });

  it("文本/推理增量按序追加", () => {
    let projection = initialProjection();
    projection = applyProjectionEvent(
      projection,
      envelope(2, "assistant.delta", { text: "你好" }),
    );
    projection = applyProjectionEvent(
      projection,
      envelope(3, "assistant.delta", { text: "，世界" }),
    );
    projection = applyProjectionEvent(
      projection,
      envelope(4, "assistant.reasoning_delta", { text: "思考中" }),
    );
    expect(projection.text).toBe("你好，世界");
    expect(projection.reasoning).toBe("思考中");
  });

  it("工具生命周期按 tool_call_id 更新", () => {
    let projection = initialProjection();
    projection = applyProjectionEvent(
      projection,
      envelope(2, "tool.started", { tool_call_id: "t1", tool_name: "read_vi" }),
    );
    projection = applyProjectionEvent(
      projection,
      envelope(3, "tool.progress", { tool_call_id: "t1", phase: "parsing" }),
    );
    projection = applyProjectionEvent(
      projection,
      envelope(4, "tool.completed", { tool_call_id: "t1", ok: true }),
    );
    expect(projection.tools).toEqual([
      {
        tool_call_id: "t1",
        tool_name: "read_vi",
        status: "completed",
        phase: "parsing",
        ok: true,
      },
    ]);
  });

  it("审批请求/决议与工件去重", () => {
    let projection = initialProjection();
    projection = applyProjectionEvent(
      projection,
      envelope(2, "approval.requested", {
        approval_id: "a1",
        kind: "tool",
        tool_name: "write_file",
      }),
    );
    expect(projection.pending_approval).toBe("a1");
    projection = applyProjectionEvent(
      projection,
      envelope(3, "approval.resolved", { approval_id: "a1", decision: "approved" }),
    );
    expect(projection.pending_approval).toBeNull();
    projection = applyProjectionEvent(
      projection,
      envelope(4, "artifact.updated", { artifact_id: "art-1", revision: 1 }),
    );
    projection = applyProjectionEvent(
      projection,
      envelope(5, "artifact.updated", { artifact_id: "art-1", revision: 2 }),
    );
    expect(projection.artifact_ids).toEqual(["art-1"]);
  });

  it("run.terminal 置 terminal 并携带错误", () => {
    let projection = initialProjection();
    projection = applyProjectionEvent(
      projection,
      envelope(9, "run.terminal", { status: "failed", error: "模型连接失败" }),
    );
    expect(projection.terminal).toBe(true);
    expect(projection.status).toBe("failed");
    expect(projection.error).toBe("模型连接失败");
  });
});

describe("ready snapshots and identity", () => {
  beforeEach(() => {
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    useRunsStore.getState().beginTail("conv-1", "run-1");
  });

  it("applies nonempty ready at H, then only events above actual H", () => {
    const store = useRunsStore.getState();
    const projection = { ...initialProjection(), text: "snapshot", last_sequence: 5 };
    expect(store.applySnapshot("conv-1", "run-1", projection, 5)).toBe("applied");
    expect(store.ingest("run-1", envelope(5, "assistant.delta", { text: "duplicate" }))).toBe("duplicate");
    expect(store.ingest("run-1", envelope(6, "assistant.delta", { text: "+live" }))).toBe("applied");
    expect(useRunsStore.getState().tails["run-1"]?.projection.text).toBe("snapshot+live");
    expect(projection.text).toBe("snapshot");
  });

  it("cannot rewind or drift at the same sequence; registration is idempotent", () => {
    const store = useRunsStore.getState();
    store.applySnapshot("conv-1", "run-1", { ...initialProjection(), text: "new", last_sequence: 5 }, 5);
    const applied = useRunsStore.getState().tails["run-1"];
    store.beginTail("conv-1", "run-1");
    store.beginTail("foreign", "run-1");
    expect(useRunsStore.getState().tails["run-1"]).toBe(applied);
    expect(store.applySnapshot("conv-1", "run-1", { ...initialProjection(), text: "old", last_sequence: 4 }, 4)).toBe("stale");
    expect(store.applySnapshot("conv-1", "run-1", { ...initialProjection(), text: "drift", last_sequence: 5 }, 5)).toBe("invalid");
    expect(store.applySnapshot("conv-2", "run-1", { ...initialProjection(), last_sequence: 6 }, 6)).toBe("foreign");
    expect(useRunsStore.getState().tails["run-1"]?.projection.text).toBe("new");
  });

  it("late discovery cannot retarget a newly accepted run, including after terminal", () => {
    const discover = captureRunDiscovery();
    const store = useRunsStore.getState();
    store.beginTail("conv-1", "run-new");
    discover("conv-1", "run-old");
    expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("run-new");
    store.applySnapshot("conv-1", "run-new", { ...initialProjection(), status: "completed", terminal: true, last_sequence: 1 }, 1);
    discover("conv-1", "run-old");
    expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("run-new");
    expect(useRunsStore.getState().tails["run-old"]).toBeUndefined();
    captureRunDiscovery()("conv-1", "run-next");
    expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("run-next");
  });

  it("discovery checks generation when the same identity is removed and registered again", () => {
    const discover = captureRunDiscovery();
    useRunsStore.getState().dropConversation("conv-1");
    useRunsStore.getState().beginTail("conv-1", "run-1");
    discover("conv-1", "run-old");
    expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("run-1");
    expect(useRunsStore.getState().tails["run-old"]).toBeUndefined();
  });

  it("rejects invalid watermark/projection/nested fields", () => {
    for (const sequence of [-1, 1.5, NaN, Infinity, Number.MAX_SAFE_INTEGER + 1]) {
      expect(readProjection({ ...initialProjection(), last_sequence: sequence }, sequence)).toBeNull();
    }
    expect(readProjection({}, 1)).toBeNull();
    expect(readProjection({}, 0)).toEqual(initialProjection());
    expect(readProjection({ ...initialProjection(), last_sequence: 2 }, 3)).toBeNull();
    expect(readProjection({ ...initialProjection(), tools: [null], last_sequence: 1 }, 1)).toBeNull();
    expect(readProjection({ ...initialProjection(), text: 42, last_sequence: 1 }, 1)).toBeNull();
    expect(readProjection({ ...initialProjection(), status: "completed", last_sequence: 1 }, 1)).toBeNull();
    expect(readProjection({ ...initialProjection(), request_id: "foreign", last_sequence: 1 }, 1)).toBeNull();
  });

  it("terminal ready remains output until confirmed history; later events cannot reopen", () => {
    const store = useRunsStore.getState();
    store.applySnapshot("conv-1", "run-1", { ...initialProjection(), terminal: true, status: "canceled", text: "partial", last_sequence: 8 }, 8);
    expect(store.ingest("run-1", envelope(9, "assistant.delta", { text: "late" }))).toBe("foreign");
    expect(store.applySnapshot("conv-1", "run-1", { ...initialProjection(), last_sequence: 9 }, 9)).toBe("stale");
    expect(useRunsStore.getState().tails["run-1"]?.historyConfirmed).not.toBe(true);
    store.confirmHistory("run-1");
    expect(useRunsStore.getState().tails["run-1"]?.projection.text).toBe("partial");
    expect(useRunsStore.getState().tails["run-1"]?.historyConfirmed).toBe(true);
  });

  it("bad payload does not enter reducer or advance sequence", () => {
    const store = useRunsStore.getState();
    expect(store.ingest("run-1", envelope(1, "assistant.delta", { text: 1 }))).toBe("foreign");
    expect(store.ingest("run-1", envelope(1, "run.created", { request_id: "other" }))).toBe("foreign");
    expect(store.ingest("run-1", envelope(1, "toString" as RunEventType, {}))).toBe("foreign");
    expect(store.ingest("run-1", envelope(1, "assistant.delta", { text: "text", constructor: "invalid" }))).toBe("foreign");
    expect(useRunsStore.getState().tails["run-1"]?.projection.last_sequence).toBe(0);
  });

  it("gap pauses even a contiguous frame until snapshot repair", () => {
    const store = useRunsStore.getState();
    store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }));
    expect(store.ingest("run-1", envelope(3, "assistant.delta", { text: "gap" }))).toBe("gap");
    expect(store.ingest("run-1", envelope(2, "assistant.delta", { text: "late" }))).toBe("gap");
    const current = useRunsStore.getState().tails["run-1"]?.projection;
    expect(store.applySnapshot("conv-1", "run-1", current, 1)).toBe("duplicate");
    expect(store.ingest("run-1", envelope(2, "assistant.delta", { text: "late" }))).toBe("applied");
  });
});

describe("useRunsStore.ingest（守护规则）", () => {
  beforeEach(() => {
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    useRunsStore.getState().beginTail("conv-1", "run-1");
  });

  it("顺序事件全部应用", () => {
    const store = useRunsStore.getState();
    expect(store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }))).toBe("applied");
    expect(store.ingest("run-1", envelope(2, "run.status", { status: "running", phase: "parsing" }))).toBe("applied");
    expect(useRunsStore.getState().tails["run-1"]?.projection.status).toBe("running");
  });

  it("重复 sequence 忽略（重连重放安全网）", () => {
    const store = useRunsStore.getState();
    store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }));
    const result = store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }));
    expect(result).toBe("duplicate");
    expect(useRunsStore.getState().tails["run-1"]?.projection.last_sequence).toBe(1);
  });

  it("跳号：gap 标记且不应用，随后从 cursor 的连续事件恢复", () => {
    const store = useRunsStore.getState();
    store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }));
    expect(store.ingest("run-1", envelope(4, "run.status", { status: "running", phase: "" }))).toBe("gap");
    const tail = useRunsStore.getState().tails["run-1"];
    expect(tail?.gap).toBe(true);
    expect(tail?.projection.last_sequence).toBe(1); // 未应用跳号事件
    // 重连快照替换到 3，随后 replay 从 4 继续
    useRunsStore.getState().replaceProjection("run-1", { ...initialProjection(), last_sequence: 3 });
    expect(store.ingest("run-1", envelope(4, "run.status", { status: "running", phase: "" }))).toBe("applied");
    expect(useRunsStore.getState().tails["run-1"]?.gap).toBe(false);
  });

  it("schema_version / 会话 / run 不匹配 → foreign", () => {
    const store = useRunsStore.getState();
    expect(
      store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }, { schema_version: 2 })),
    ).toBe("foreign");
    expect(
      store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }, { conversation_id: "conv-2" })),
    ).toBe("foreign");
  });

  it("终态后仍在 store 中可读（完成历史由 Query 接管）", () => {
    const store = useRunsStore.getState();
    store.ingest("run-1", envelope(1, "run.created", { request_id: "run-1" }));
    store.ingest("run-1", envelope(2, "run.terminal", { status: "completed", error: "" }));
    const tail = useRunsStore.getState().tails["run-1"];
    expect(tail?.projection.terminal).toBe(true);
    expect(tail?.projection.status).toBe("completed");
  });
});
