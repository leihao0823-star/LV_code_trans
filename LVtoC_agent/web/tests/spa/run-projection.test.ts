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
