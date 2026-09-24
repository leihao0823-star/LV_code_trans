/**
 * run 投影 store（设计 §7.4 前端职责、§9.1 状态归属表）。
 *
 * reducer 是 lv_trans/workbench/events.py apply_event 的逐分支镜像：
 * 字段名、追加语义、pending_approval 单值都保持一致，服务端 GET /runs
 * 返回的 projection 与本地投影可直接互换。守护规则（§7.4）：
 * - 校验 schema_version / conversation_id / request_id；
 * - sequence 必须严格递增：重复 → 忽略；跳号 → 停止应用并要求重连；
 * - 重连以服务端快照整体替换，绝不把新事件续接到陈旧尾部；
 * - 没有 run.terminal 不能宣称成功。
 */

import { create } from "zustand";
import {
  EVENT_SCHEMA_VERSION,
  type AnyEventEnvelope,
} from "../contracts/events";

export interface ToolEntry {
  tool_call_id: string;
  tool_name: string;
  status: "started" | "progress" | "completed" | "failed";
  phase?: string;
  ok?: boolean;
  error?: string;
}

export interface RunProjection {
  status: string;
  phase: string;
  error: string;
  text: string;
  reasoning: string;
  tools: ToolEntry[];
  pending_approval: string | null;
  attachments: string[];
  artifact_ids: string[];
  cancel_requested: boolean;
  force_cancel_requested: boolean;
  terminal: boolean;
  last_sequence: number;
}

export type StreamState =
  | "connecting"
  | "live"
  | "reconnecting"
  | "done"
  | "error";

export interface RunTail {
  conversationId: string;
  requestId: string;
  projection: RunProjection;
  stream: StreamState;
  /** sequence 出现跳号：暂停应用，等重连快照替换。 */
  gap: boolean;
}

export function initialProjection(): RunProjection {
  return {
    status: "preparing",
    phase: "",
    error: "",
    text: "",
    reasoning: "",
    tools: [],
    pending_approval: null,
    attachments: [],
    artifact_ids: [],
    cancel_requested: false,
    force_cancel_requested: false,
    terminal: false,
    last_sequence: 0,
  };
}

export type IngestResult = "applied" | "duplicate" | "gap" | "foreign";

interface RunsStore {
  tails: Record<string, RunTail>;
  /** 每个会话的活跃 run（发送新消息时切换）。 */
  activeByConversation: Record<string, string>;
  beginTail: (conversationId: string, requestId: string, base?: RunProjection) => void;
  replaceProjection: (requestId: string, projection: RunProjection) => void;
  ingest: (requestId: string, envelope: AnyEventEnvelope) => IngestResult;
  markStream: (requestId: string, stream: StreamState) => void;
  dropTail: (requestId: string) => void;
  setActive: (conversationId: string, requestId: string) => void;
}

export const useRunsStore = create<RunsStore>((set) => ({
  tails: {},
  activeByConversation: {},
  beginTail: (conversationId, requestId, base) =>
    set((state) => ({
      activeByConversation: {
        ...state.activeByConversation,
        [conversationId]: requestId,
      },
      tails: {
        ...state.tails,
        [requestId]: {
          conversationId,
          requestId,
          projection: base ?? initialProjection(),
          stream: "connecting",
          gap: false,
        },
      },
    })),
  replaceProjection: (requestId, projection) =>
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined) {
        return state;
      }
      return {
        tails: {
          ...state.tails,
          [requestId]: { ...tail, projection, gap: false },
        },
      };
    }),
  ingest: (requestId, envelope) => {
    let result: IngestResult = "applied";
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined) {
        result = "foreign";
        return state;
      }
      if (
        envelope.schema_version !== EVENT_SCHEMA_VERSION ||
        envelope.conversation_id !== tail.conversationId ||
        envelope.request_id !== requestId
      ) {
        result = "foreign";
        return state;
      }
      if (envelope.sequence <= tail.projection.last_sequence) {
        result = "duplicate";
        return state; // 重连重放的安全网：重复不重放
      }
      if (envelope.sequence > tail.projection.last_sequence + 1) {
        result = "gap"; // 跳号：停止应用，等快照替换
        return { tails: { ...state.tails, [requestId]: { ...tail, gap: true } } };
      }
      const projection = applyProjectionEvent(tail.projection, envelope);
      // 连续事件被应用即视为恢复（gap 后从 cursor 重放的第一个事件也是连续的）
      return {
        tails: {
          ...state.tails,
          [requestId]: { ...tail, projection, gap: false },
        },
      };
    });
    return result;
  },
  markStream: (requestId, stream) =>
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined) {
        return state;
      }
      return { tails: { ...state.tails, [requestId]: { ...tail, stream } } };
    }),
  dropTail: (requestId) =>
    set((state) => {
      const next = { ...state.tails };
      delete next[requestId];
      return { tails: next };
    }),
  setActive: (conversationId, requestId) =>
    set((state) => ({
      activeByConversation: {
        ...state.activeByConversation,
        [conversationId]: requestId,
      },
    })),
}));

/** 纯 reducer：镜像 events.py apply_event；不修改入参。 */
export function applyProjectionEvent(
  projection: RunProjection,
  envelope: AnyEventEnvelope,
): RunProjection {
  let next = projection;
  if (envelope.type === "run.created") {
    next = initialProjection();
  }
  const state: RunProjection = { ...next };
  state.tools = state.tools.map((tool) => ({ ...tool }));
  state.attachments = [...state.attachments];
  state.artifact_ids = [...state.artifact_ids];
  state.last_sequence = envelope.sequence;
  switch (envelope.type) {
    case "run.status":
      state.status = envelope.payload.status;
      state.phase = envelope.payload.phase;
      break;
    case "run.terminal":
      state.status = envelope.payload.status;
      state.error = envelope.payload.error;
      state.terminal = true;
      break;
    case "assistant.delta":
      state.text = state.text + envelope.payload.text;
      break;
    case "assistant.reasoning_delta":
      state.reasoning = state.reasoning + envelope.payload.text;
      break;
    case "tool.started":
      state.tools = [
        ...state.tools,
        {
          tool_call_id: envelope.payload.tool_call_id,
          tool_name: envelope.payload.tool_name,
          status: "started",
        },
      ];
      break;
    case "tool.progress":
      for (const tool of state.tools) {
        if (tool.tool_call_id === envelope.payload.tool_call_id) {
          tool.status = "progress";
          tool.phase = envelope.payload.phase;
        }
      }
      break;
    case "tool.completed":
      for (const tool of state.tools) {
        if (tool.tool_call_id === envelope.payload.tool_call_id) {
          tool.status = "completed";
          tool.ok = envelope.payload.ok;
        }
      }
      break;
    case "tool.failed":
      for (const tool of state.tools) {
        if (tool.tool_call_id === envelope.payload.tool_call_id) {
          tool.status = "failed";
          tool.error = envelope.payload.error;
        }
      }
      break;
    case "approval.requested":
      state.pending_approval = envelope.payload.approval_id;
      break;
    case "approval.resolved":
      state.pending_approval = null;
      break;
    case "attachment.prepared":
      if (!state.attachments.includes(envelope.payload.attachment_id)) {
        state.attachments.push(envelope.payload.attachment_id);
      }
      break;
    case "artifact.updated":
    case "artifact.report_available":
      if (!state.artifact_ids.includes(envelope.payload.artifact_id)) {
        state.artifact_ids.push(envelope.payload.artifact_id);
      }
      break;
    case "run.cancel_requested":
      state.cancel_requested = true;
      break;
    case "run.force_cancel_requested":
      state.force_cancel_requested = true;
      break;
    case "run.created":
      break;
  }
  return state;
}
