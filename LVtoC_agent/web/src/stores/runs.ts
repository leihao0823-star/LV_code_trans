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
  isEventEnvelope,
  isSequence,
  isTerminalRunStatus,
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
  progress?: string[];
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
  /** Connection failure is separate from the business projection/error. */
  connectionError?: string;
  historyConfirmed?: boolean;
  /** In-memory registration generation; never a durable event cursor. */
  generation?: number;
}

export function initialProjection(): RunProjection {
  return {
    status: "preparing",
    phase: "",
    error: "",
    text: "",
    reasoning: "",
    progress: [],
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
  applySnapshot: (conversationId: string, requestId: string, snapshot: unknown, watermark: number) => SnapshotResult;
  confirmHistory: (requestId: string) => void;
  dropConversation: (conversationId: string) => void;
  ingest: (requestId: string, envelope: AnyEventEnvelope) => IngestResult;
  markStream: (requestId: string, stream: StreamState, error?: string) => void;
  dropTail: (requestId: string) => void;
  setActive: (conversationId: string, requestId: string) => void;
}

let registrationGeneration = 0;

export const useRunsStore = create<RunsStore>((set) => ({
  tails: {},
  activeByConversation: {},
  beginTail: (conversationId, requestId, base) =>
    set((state) => {
      const existing = state.tails[requestId];
      // Discovery/view remount must not reset an already-applied tail or change identity.
      if (existing !== undefined) return state;
      return {
        activeByConversation: { ...state.activeByConversation, [conversationId]: requestId },
        tails: {
          ...state.tails,
          [requestId]: {
            conversationId,
            requestId,
            projection: readProjection(base, base?.last_sequence ?? 0) ?? initialProjection(),
            stream: "connecting",
            gap: false,
            generation: ++registrationGeneration,
          },
        },
      };
    }),
  replaceProjection: (requestId, projection) =>
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined || readProjection(projection, projection.last_sequence) === null ||
          projection.last_sequence < tail.projection.last_sequence ||
          (tail.projection.terminal && !projection.terminal)) return state;
      return {
        tails: {
          ...state.tails,
          [requestId]: { ...tail, projection, gap: false },
        },
      };
    }),
  applySnapshot: (conversationId, requestId, snapshot, watermark) => {
    let result: SnapshotResult = "invalid";
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined || tail.conversationId !== conversationId) {
        result = "foreign";
        return state;
      }
      const projection = readProjection(snapshot, watermark);
      if (projection === null) return state;
      if (watermark < tail.projection.last_sequence ||
          (tail.projection.terminal && !projection.terminal)) {
        result = "stale";
        return state;
      }
      if (watermark === tail.projection.last_sequence && watermark !== 0) {
        // Equal watermark cannot rewrite data already applied from durable events.
        result = projectionsEqual(projection, tail.projection) ? "duplicate" : "invalid";
        return result === "duplicate" && tail.gap
          ? { tails: { ...state.tails, [requestId]: { ...tail, gap: false } } }
          : state;
      }
      result = "applied";
      return { tails: { ...state.tails, [requestId]: { ...tail, projection, gap: false } } };
    });
    return result;
  },
  confirmHistory: (requestId) => set((state) => {
    const tail = state.tails[requestId];
    if (tail === undefined || !tail.projection.terminal || tail.historyConfirmed) return state;
    return { tails: { ...state.tails, [requestId]: { ...tail, historyConfirmed: true } } };
  }),
  dropConversation: (conversationId) => set((state) => {
    const tails = Object.fromEntries(Object.entries(state.tails).filter(([, tail]) => tail.conversationId !== conversationId));
    const activeByConversation = { ...state.activeByConversation };
    delete activeByConversation[conversationId];
    return { tails, activeByConversation };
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
        !isEventEnvelope(envelope) ||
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
      if (tail.projection.terminal) {
        result = "foreign";
        return state;
      }
      if (tail.gap || envelope.sequence > tail.projection.last_sequence + 1) {
        result = "gap"; // 跳号：停止应用，等快照替换
        return { tails: { ...state.tails, [requestId]: { ...tail, gap: true } } };
      }
      const projection = applyProjectionEvent(tail.projection, envelope);
      // gap 必须先由权威快照修复，再接续连续事件。
      return {
        tails: {
          ...state.tails,
          [requestId]: { ...tail, projection, gap: false },
        },
      };
    });
    return result;
  },
  markStream: (requestId, stream, connectionError) =>
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined) {
        return state;
      }
      if (tail.stream === stream && tail.connectionError === connectionError) return state;
      return { tails: { ...state.tails, [requestId]: { ...tail, stream, connectionError } } };
    }),
  dropTail: (requestId) =>
    set((state) => {
      const tail = state.tails[requestId];
      if (tail === undefined || !tail.projection.terminal || !tail.historyConfirmed) return state;
      const next = { ...state.tails };
      delete next[requestId];
      const activeByConversation = { ...state.activeByConversation };
      for (const [conversationId, active] of Object.entries(activeByConversation)) {
        if (active === requestId) delete activeByConversation[conversationId];
      }
      return { tails: next, activeByConversation };
    }),
  setActive: (conversationId, requestId) =>
    set((state) => ({
      activeByConversation: {
        ...state.activeByConversation,
        [conversationId]: requestId,
      },
    })),
}));

/** Capture before a discovery GET: a late response cannot replace a newer submission. */
export function captureRunDiscovery(): (conversationId: string, requestId: string) => void {
  const baseline = useRunsStore.getState();
  return (conversationId, requestId) => {
    const state = useRunsStore.getState();
    const previous = baseline.activeByConversation[conversationId];
    const current = state.activeByConversation[conversationId];
    if (current !== previous || (current !== undefined &&
        state.tails[current]?.generation !== baseline.tails[current]?.generation)) return;
    const active = current === undefined ? undefined : state.tails[current];
    if (active && !active.projection.terminal && current !== requestId) return;
    const existing = state.tails[requestId];
    if (existing && existing.conversationId !== conversationId) return;
    state.beginTail(conversationId, requestId);
    state.setActive(conversationId, requestId);
  };
}

export type SnapshotResult = "applied" | "duplicate" | "stale" | "invalid" | "foreign";

/** Snapshots are Python reducer state, not RunRecord DTOs. Empty is legal only at cursor 0. */
export function readProjection(value: unknown, watermark: number): RunProjection | null {
  if (!isSequence(watermark) || typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const data = value as Record<string, unknown>;
  if (watermark === 0 && Object.keys(data).length === 0) return initialProjection();
  if (!Object.keys(data).every((key) => Object.hasOwn(initialProjection(), key)) ||
      data["last_sequence"] !== watermark ||
      !["status", "phase", "error", "text", "reasoning"].every((key) => typeof data[key] === "string") ||
      !["cancel_requested", "force_cancel_requested", "terminal"].every((key) => typeof data[key] === "boolean") ||
      (data["pending_approval"] !== null && typeof data["pending_approval"] !== "string") ||
      !["attachments", "artifact_ids"].every((key) => Array.isArray(data[key]) && (data[key] as unknown[]).every((item) => typeof item === "string")) ||
      !Array.isArray(data["tools"]) ||
      (data["progress"] !== undefined && (!Array.isArray(data["progress"]) ||
        !data["progress"].every((item) => typeof item === "string"))) ||
      data["terminal"] !== isTerminalRunStatus(String(data["status"]))) return null;
  for (const item of data["tools"] as unknown[]) {
    if (typeof item !== "object" || item === null) return null;
    const tool = item as Record<string, unknown>;
    if (!Object.keys(tool).every((key) => ["tool_call_id", "tool_name", "status", "phase", "ok", "error"].includes(key)) ||
        typeof tool["tool_call_id"] !== "string" || typeof tool["tool_name"] !== "string" ||
        !["started", "progress", "completed", "failed"].includes(String(tool["status"])) ||
        (tool["phase"] !== undefined && typeof tool["phase"] !== "string") ||
        (tool["error"] !== undefined && typeof tool["error"] !== "string") ||
        (tool["ok"] !== undefined && typeof tool["ok"] !== "boolean")) return null;
  }
  const projection = data as unknown as RunProjection;
  return { ...projection, progress: [...(projection.progress ?? [])],
    tools: projection.tools.map((tool) => ({ ...tool })),
    attachments: [...projection.attachments], artifact_ids: [...projection.artifact_ids] };
}

function projectionsEqual(left: RunProjection, right: RunProjection): boolean {
  // JSON field order is not a protocol fact.
  return Object.keys(initialProjection()).every((key) => {
    const field = key as keyof RunProjection;
    if (field === "tools") return left.tools.length === right.tools.length && left.tools.every((tool, index) => {
      const other = right.tools[index];
      return other !== undefined && Object.entries(tool).every(([name, value]) => other[name as keyof ToolEntry] === value) &&
        Object.entries(other).every(([name, value]) => tool[name as keyof ToolEntry] === value);
    });
    return JSON.stringify(left[field]) === JSON.stringify(right[field]);
  });
}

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
    case "assistant.progress":
      state.progress = [...(state.progress ?? []), envelope.payload.text];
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
