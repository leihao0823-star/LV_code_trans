/**
 * 会话记录（§9.2）：完成历史（Query）与活跃尾部（runs store）分离；
 * 粘底滚动 + 上滚时的“有新内容”提示；推理过程可折叠；工具生命周期；
 * 内联审批卡；终态/错误活动。aria-live 只播报 phase/审批/终态（§9.4）。
 */

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ChevronDown,
  CheckCircle2,
  FileText,
  Loader2,
  XCircle,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../../transport/client";
import type { ApprovalSnapshotDto, MessageRecordDto } from "../../contracts/api";
import { useRunsStore, type RunTail, type ToolEntry } from "../../stores/runs";
import { ApprovalCard } from "../approvals/ApprovalCard";
import { MarkdownMessage } from "./MarkdownMessage";
import type { JSX } from "react";

const PIN_THRESHOLD_PX = 80;

interface TranscriptProps {
  conversationId: string;
  activeRequestId: string | null;
}

export function Transcript({
  conversationId,
  activeRequestId,
}: TranscriptProps): JSX.Element {
  const queryClient = useQueryClient();
  const tail = useRunsStore((state) =>
    activeRequestId === null ? undefined : state.tails[activeRequestId],
  );

  const messages = useQuery({
    queryKey: ["messages", conversationId],
    queryFn: async ({ signal }) => {
      const collected: MessageRecordDto[] = [];
      let after = 0;
      for (;;) {
        const page = await api.listMessages(
          conversationId,
          { after_ordinal: after, limit: 200 },
          signal,
        );
        collected.push(...page.items);
        if (page.next_after_ordinal === null) {
          break;
        }
        after = page.next_after_ordinal;
      }
      return collected;
    },
  });

  // run 终态后刷新完成历史（用户消息由服务端落库）
  const terminal = tail?.projection.terminal === true;
  useEffect(() => {
    if (terminal) {
      void queryClient.invalidateQueries({ queryKey: ["messages", conversationId] });
    }
  }, [terminal, conversationId, queryClient]);

  const approvals = useQuery({
    queryKey: ["approvals", activeRequestId],
    enabled: activeRequestId !== null && tail?.projection.pending_approval != null,
    refetchInterval: 2000,
    queryFn: ({ signal }) => {
      if (activeRequestId === null) {
        return { items: [] as ApprovalSnapshotDto[] };
      }
      return api.listApprovals(conversationId, activeRequestId, signal);
    },
  });

  const containerRef = useRef<HTMLDivElement | null>(null);
  const [pinned, setPinned] = useState(true);

  const contentSignature = String(
    messages.data?.map((m) => m.ordinal).join(",") ?? "",
  ).concat(
    "|",
    tail?.projection.text.length.toString() ?? "0",
    "|",
    tail?.projection.tools.length.toString() ?? "0",
    "|",
    tail?.projection.terminal ? "t" : "f",
  );

  // “有新内容”由已读签名差值派生：粘附时在渲染期追平（React 官方的
  // props/state 调整模式），不在 effect 里同步 setState。
  const [seenSignature, setSeenSignature] = useState(contentSignature);
  if (pinned && seenSignature !== contentSignature) {
    setSeenSignature(contentSignature);
  }
  const unseen = seenSignature !== contentSignature;

  const onScroll = useCallback(() => {
    const el = containerRef.current;
    if (el === null) {
      return;
    }
    const atBottom =
      el.scrollHeight - el.scrollTop - el.clientHeight < PIN_THRESHOLD_PX;
    setPinned(atBottom);
  }, []);

  const prevSignatureRef = useRef(contentSignature);
  useEffect(() => {
    const grew = contentSignature.length >= prevSignatureRef.current.length;
    prevSignatureRef.current = contentSignature;
    if (!grew || !pinned) {
      return;
    }
    const el = containerRef.current;
    if (el !== null) {
      el.scrollTop = el.scrollHeight;
    }
  }, [contentSignature, pinned]);

  const liveMessage = useLiveAnnouncement(tail);

  return (
    <div className="wb-transcript-viewport">
      <div
        ref={containerRef}
        className="wb-transcript"
        onScroll={onScroll}
        tabIndex={0}
        aria-label="会话记录"
      >
        {messages.data?.map((message) => (
          <HistoryMessage key={message.id} message={message} />
        ))}
        {tail !== undefined && <ActiveTail tail={tail} approvals={approvals.data?.items ?? []} />}
        {messages.data?.length === 0 && tail === undefined && (
          <p className="wb-transcript-empty">开始新对话，或从下方输入第一条消息。</p>
        )}
      </div>
      {unseen && (
        <button
          type="button"
          className="wb-new-content-pill"
          onClick={() => {
            setSeenSignature(contentSignature);
            setPinned(true);
            const el = containerRef.current;
            if (el !== null) {
              el.scrollTop = el.scrollHeight;
            }
          }}
        >
          <ChevronDown size={14} aria-hidden />
          有新内容
        </button>
      )}
      <p className="wb-visually-hidden" role="status" aria-live="polite">
        {liveMessage}
      </p>
    </div>
  );
}

function HistoryMessage({ message }: { message: MessageRecordDto }): JSX.Element {
  const isUser = message.role === "user";
  return (
    <article className="wb-message" data-role={message.role} data-kind={message.kind}>
      <header className="wb-message-role">{isUser ? "你" : "助手"}</header>
      <div className="wb-message-body">
        <MarkdownMessage
          text={typeof message.payload["text"] === "string"
            ? (message.payload["text"] as string)
            : JSON.stringify(message.payload)}
        />
      </div>
    </article>
  );
}

function ActiveTail({
  tail,
  approvals,
}: {
  tail: RunTail;
  approvals: ApprovalSnapshotDto[];
}): JSX.Element {
  const { projection } = tail;
  const pending =
    projection.pending_approval !== null
      ? approvals.find((a) => a.approval_id === projection.pending_approval)
      : undefined;

  return (
    <section className="wb-active-run" aria-label="进行中的回复">
      {projection.reasoning !== "" && (
        <details className="wb-reasoning">
          <summary>思考过程</summary>
          <div className="wb-reasoning-body">{projection.reasoning}</div>
        </details>
      )}
      {projection.tools.map((tool) => (
        <ToolRow key={tool.tool_call_id} tool={tool} />
      ))}
      {pending !== undefined && <ApprovalCard approval={pending} />}
      {projection.text !== "" && (
        <article className="wb-message" data-role="assistant" data-active="true">
          <header className="wb-message-role">助手</header>
          <div className="wb-message-body">
            <MarkdownMessage text={projection.text} />
          </div>
        </article>
      )}
      <RunStatusRow tail={tail} />
      {projection.artifact_ids.length > 0 && (
        <p className="wb-artifact-note">
          <FileText size={14} aria-hidden />
          本轮产出 {projection.artifact_ids.length} 个工件，见右侧工件面板
        </p>
      )}
    </section>
  );
}

function ToolRow({ tool }: { tool: ToolEntry }): JSX.Element {
  const icon =
    tool.status === "completed" ? (
      <CheckCircle2 size={14} aria-hidden />
    ) : tool.status === "failed" ? (
      <XCircle size={14} aria-hidden />
    ) : (
      <Loader2 size={14} aria-hidden className="wb-spin" />
    );
  return (
    <div className="wb-tool-row" data-status={tool.status}>
      {icon}
      <code>{tool.tool_name}</code>
      <span className="wb-hint">
        {tool.status === "progress"
          ? (tool.phase ?? "进行中")
          : statusLabel(tool.status)}
      </span>
      {tool.status === "failed" && tool.error !== undefined && (
        <span className="wb-error-text">{tool.error}</span>
      )}
    </div>
  );
}

function statusLabel(status: ToolEntry["status"]): string {
  switch (status) {
    case "started":
      return "已开始";
    case "progress":
      return "进行中";
    case "completed":
      return "完成";
    case "failed":
      return "失败";
  }
}

function RunStatusRow({ tail }: { tail: RunTail }): JSX.Element | null {
  const { projection } = tail;
  if (projection.terminal) {
    if (projection.status === "failed" || projection.status === "interrupted") {
      return (
        <p className="wb-run-terminal" data-status={projection.status} role="alert">
          <AlertTriangle size={14} aria-hidden />
          {projection.status === "failed" ? "运行失败" : "运行被中断"}
          {projection.error !== "" ? `：${projection.error}` : ""}
        </p>
      );
    }
    if (projection.status === "canceled") {
      return (
        <p className="wb-run-terminal" data-status={projection.status}>
          已取消
        </p>
      );
    }
    return null;
  }
  const awaiting = projection.status === "awaiting_approval";
  return (
    <p className="wb-run-status" data-status={projection.status}>
      <span className="wb-spinner" aria-hidden />
      {awaiting ? "等待审批" : (projection.phase || phaseLabel(projection.status))}
      {projection.cancel_requested ? "（正在取消…）" : ""}
    </p>
  );
}

function phaseLabel(status: string): string {
  switch (status) {
    case "preparing":
      return "准备中";
    case "queued":
      return "排队中";
    case "running":
      return "正在回复";
    case "canceling":
      return "正在取消";
    default:
      return status;
  }
}

/** aria-live 只播报 phase/审批/终态，不播报增量文本（§9.4）。纯派生值。 */
function useLiveAnnouncement(tail: RunTail | undefined): string {
  return useMemo(() => {
    if (tail === undefined) {
      return "";
    }
    const { projection } = tail;
    if (projection.terminal) {
      return projection.status === "completed"
        ? "回复完成"
        : `运行结束：${projection.status}`;
    }
    if (projection.pending_approval !== null) {
      return "等待审批决定";
    }
    if (projection.phase !== "") {
      return `阶段：${projection.phase}`;
    }
    return "";
  }, [tail]);
}
