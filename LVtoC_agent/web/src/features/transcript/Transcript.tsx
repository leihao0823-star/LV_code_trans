/**
 * 会话记录（§9.2）：完成历史（Query）与活跃尾部（runs store）分离；
 * 粘底滚动 + 上滚时的“有新内容”提示；推理过程可折叠；工具生命周期；
 * 内联审批卡；终态/错误活动。aria-live 只播报 phase/审批/终态（§9.4）。
 */

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  AlertTriangle,
  ChevronDown,
  CheckCircle2,
  FileText,
  Loader2,
  XCircle,
} from "lucide-react";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useMessages } from "../../app/queries";
import { useUiStore } from "../../stores/ui";
import { composerController, useComposerStore } from "../composer/ComposerController";
import { MessageActions } from "./MessageActions";
import { MessageQuote, messageText, quoteFromMessage, readMessageQuote } from "./MessageQuote";
import { Button } from "../../components/Button";
import { activityLabel, activityPhase, runStatusLabel, progressNoteLabel } from "../../components/activityLabels";
import { api } from "../../transport/client";
import type { ApprovalSnapshotDto, MessageRecordDto } from "../../contracts/api";
import { useRunsStore, type RunTail, type ToolEntry } from "../../stores/runs";
import { ApprovalCard } from "../approvals/ApprovalCard";
import { ConversationStart } from "../../app/TaskStart";
import { ReplyBody } from "./ReplyBody";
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

  const messages = useMessages(conversationId);
  const submission = useComposerStore((state) => state.entries[conversationId]?.submission);
  const history = useMemo(() => {
    const byId = new Map<string, MessageRecordDto>();
    for (const page of messages.data?.pages ?? []) for (const message of page.items) byId.set(message.id, message);
    if (submission?.userMessage) byId.set(submission.userMessage.id, submission.userMessage);
    return [...byId.values()].sort((a, b) => a.ordinal - b.ordinal);
  }, [messages.data, submission]);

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
  const [savedView] = useState(() => useUiStore.getState().transcriptViews[conversationId]);
  const [pinned, setPinned] = useState(savedView?.pinned ?? true);
  const restoredView = useRef(false);
  useLayoutEffect(() => {
    if (restoredView.current || messages.isPending) return;
    const el = containerRef.current;
    if (el) {
      el.scrollTop = savedView && !savedView.pinned ? savedView.top : el.scrollHeight;
      restoredView.current = true;
    }
  }, [messages.isPending, savedView]);

  const historySignature = useMemo(() => history.map((m) => m.ordinal).join(","), [history]);
  const contentSignature = `${historySignature}|${activeRequestId ?? ""}|${tail?.projection.last_sequence ?? 0}`;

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
    // 用户已选择阅读位置时，迟到的首屏历史不得再执行初始定位。
    restoredView.current = true;
    const atBottom =
      el.scrollHeight - el.scrollTop - el.clientHeight < PIN_THRESHOLD_PX;
    setPinned(atBottom);
    useUiStore.getState().rememberTranscript(conversationId, el.scrollTop, atBottom);
  }, [conversationId]);

  const olderAnchor = useRef<{ height: number; top: number } | null>(null);
  useLayoutEffect(() => {
    if (messages.isFetchingNextPage) return;
    const el = containerRef.current;
    const anchor = olderAnchor.current;
    if (el && anchor) {
      el.scrollTop = anchor.top + el.scrollHeight - anchor.height;
      olderAnchor.current = null;
    }
  }, [messages.data, messages.isFetchingNextPage]);
  const loadOlder = () => {
    const el = containerRef.current;
    if (el) olderAnchor.current = { height: el.scrollHeight, top: el.scrollTop };
    setPinned(false);
    void messages.fetchNextPage();
  };
  useEffect(() => {
    if (!pinned) {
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
        {messages.isPending && <p role="status" className="wb-hint">加载最近消息…</p>}
        {messages.isError && <p role="alert">消息加载失败。<Button onClick={() => { void messages.refetch(); }}>重试</Button></p>}
        {messages.hasNextPage && <Button className="wb-load-older" busy={messages.isFetchingNextPage} onClick={loadOlder}>加载更早消息</Button>}
        {history.filter((message) =>
          message.kind !== "tool_memory" &&
          !(tail !== undefined && message.request_id === activeRequestId && message.role === "assistant" &&
            (tail.projection.text !== "" || (messageText(message) === "" && (tail.projection.progress?.length ?? 0) > 0))),
        ).map((message) => (
          <HistoryMessage key={message.id} message={message} conversationId={conversationId} />
        ))}
        {submission !== undefined && submission !== null && submission.status !== "accepted" && (
          <article className="wb-message" data-role="user" data-submission={submission.status}>
            <header className="wb-message-role">你 · {submission.status === "submitting" ? "发送中" : submission.status === "uncertain" ? "待核对" : "未发送"}</header>
            <div className="wb-message-body">
              {submission.quote && <MessageQuote quote={submission.quote} />}
              <p className="wb-submission-text">{submission.message}</p>
              {submission.attachments.map((item) => <span className="wb-chip" key={item.grant_id}>{item.display_name}</span>)}
            </div>
            <MessageActions text={submission.message} />
          </article>
        )}
        {tail !== undefined && <ActiveTail tail={tail} approvals={approvals.data?.items ?? []} />}
        {messages.isSuccess && history.length === 0 && tail === undefined && !submission && (
          <ConversationStart id={conversationId} />
        )}
      </div>
      {unseen && (
        <button
          type="button"
          className="wb-new-content-pill"
          onClick={() => {
            setSeenSignature(contentSignature);
            setPinned(true);
            useUiStore.getState().forgetTranscript(conversationId);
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

const HistoryMessage = memo(function HistoryMessage({ message, conversationId }: { message: MessageRecordDto; conversationId: string }): JSX.Element {
  const selectRun = useUiStore((state) => state.selectRun);
  const isUser = message.role === "user";
  const text = messageText(message);
  const sourceQuote = quoteFromMessage(message);
  const savedQuote = readMessageQuote(message.payload["quoted_message"]);
  const progress = message.payload["progress"];
  return (
    <article className="wb-message" data-role={message.role} data-kind={message.kind}>
      <header className="wb-message-role">{isUser ? "你" : <><Activity size={20} aria-hidden />LV Agent</>}
        {message.request_id && <button type="button" className="wb-run-link" onClick={() => selectRun(message.request_id)}>查看本轮</button>}
      </header>
      <div className="wb-message-body">
        {savedQuote && <MessageQuote quote={savedQuote} />}
        {!isUser && Array.isArray(progress) && <ProgressNotes notes={
          progress.filter((item): item is string => typeof item === "string")
        } />}
        {message.role === "assistant" ? <ReplyBody text={text} /> : <MarkdownMessage text={text} />}
      </div>
      {(message.role === "user" || message.role === "assistant") && <MessageActions text={text}
        onQuote={sourceQuote ? () => composerController.setQuote(conversationId, sourceQuote) : undefined} />}
    </article>
  );
});

function ProgressNotes({ notes }: { notes: string[] }): JSX.Element | null {
  if (notes.length === 0) return null;
  return (
    <div className="wb-progress-notes">
      <ol aria-label="阶段性结果"><li><FileText size={14} aria-hidden />{progressNoteLabel(notes[notes.length - 1]!)}</li></ol>
      {notes.length > 1 && <details>
        <summary>此前操作 · {notes.length - 1}</summary>
        <ol aria-label="此前操作">
          {notes.slice(0, -1).map((note, index) => <li key={index}><FileText size={14} aria-hidden />{progressNoteLabel(note)}</li>)}
        </ol>
      </details>}
    </div>
  );
}

export function ActiveTail({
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
      {tail.connectionError && <p className="wb-connection-notice" role="status">{tail.connectionError}
        {tail.stream === "error" && <Button onClick={() => useRunsStore.getState().markStream(tail.requestId, "connecting")}>重试连接 / 刷新历史</Button>}
      </p>}
      {projection.reasoning !== "" && (
        <details className="wb-reasoning">
          <summary>思考过程</summary>
          <div className="wb-reasoning-body">{projection.reasoning}</div>
        </details>
      )}
      <ProgressNotes notes={projection.progress ?? []} />
      {projection.tools.filter((tool) => tool.status !== "completed" || tool.ok !== true).map((tool) => <ToolRow key={tool.tool_call_id} tool={tool} ended={projection.terminal} />)}
      {projection.tools.some((tool) => tool.status === "completed" && tool.ok === true) && <details className="wb-completed-activity">
        <summary>已完成活动 · {projection.tools.filter((tool) => tool.status === "completed" && tool.ok === true).length}</summary>
        {projection.tools.filter((tool) => tool.status === "completed" && tool.ok === true).map((tool) => <ToolRow key={tool.tool_call_id} tool={tool} />)}
      </details>}
      {pending !== undefined && <ApprovalCard approval={pending} />}
      {projection.text !== "" && (
        <article className="wb-message" data-role="assistant" data-active="true">
          <header className="wb-message-role"><Activity size={20} aria-hidden />LV Agent</header>
          <div className="wb-message-body">
            <ReplyBody text={projection.text} streaming={!projection.terminal} />
          </div>
          <MessageActions text={projection.text} />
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

export function ToolRow({ tool, ended = false }: { tool: ToolEntry; ended?: boolean }): JSX.Element {
  const unfinished = ended && (tool.status === "started" || tool.status === "progress");
  const activity = unfinished ? undefined : currentToolActivity(tool);
  const incomplete = tool.status === "completed" && tool.ok !== true;
  const icon = incomplete || unfinished ? <AlertTriangle size={14} aria-hidden /> :
    tool.status === "completed" ? (
      <CheckCircle2 size={14} aria-hidden />
    ) : tool.status === "failed" ? (
      <XCircle size={14} aria-hidden />
    ) : (
      <Loader2 size={14} aria-hidden className="wb-spin" />
    );
  return (
    <div className="wb-tool-row" data-status={incomplete || unfinished ? "degraded" : tool.status}>
      {icon}
      <span>{activity ?? activityLabel(tool.tool_name)}</span>
      {activity === undefined && <span className="wb-hint">
        {unfinished ? "本轮已结束，未收到操作结果" : incomplete ? activityPhase(tool.phase === "canceled" ? "canceled" : "degraded") : statusLabel(tool.status)}
      </span>}
      {tool.status === "failed" && tool.error !== undefined && (
        <span className="wb-error-text">{tool.error}</span>
      )}
    </div>
  );
}

function currentToolActivity(tool: ToolEntry): string | undefined {
  if (tool.status === "progress" && tool.phase) return activityPhase(tool.phase);
  if (tool.status === "started" || tool.status === "progress") return activityLabel(tool.tool_name, true);
  return undefined;
}

function activeToolActivity(tail: RunTail): string | undefined {
  const { phase, tools } = tail.projection;
  for (let index = tools.length - 1; index >= 0; index -= 1) {
    const tool = tools[index];
    if (!tool || (tool.tool_name === "subvi_agent_analysis" && phase !== "analyze_subvi")) continue;
    const activity = currentToolActivity(tool);
    if (activity) return activity;
  }
  return undefined;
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
  if (!awaiting && projection.status !== "canceling" && !projection.cancel_requested && activeToolActivity(tail)) return null;
  return (
    <p className="wb-run-status" data-status={projection.status}>
      <span className="wb-spinner" aria-hidden />
      {awaiting ? "等待审批" : projection.status === "canceling" ? runStatusLabel(projection.status)
        : projection.text !== "" && projection.phase === "responding" ? "正在输出回复…"
        : projection.phase ? activityPhase(projection.phase) : runStatusLabel(projection.status)}
      {projection.cancel_requested ? "（正在取消…）" : ""}
    </p>
  );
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
    if (projection.cancel_requested || projection.status === "canceling") return "正在取消";
    const toolActivity = activeToolActivity(tail);
    if (toolActivity) return toolActivity;
    if (projection.phase !== "") {
      return activityPhase(projection.phase);
    }
    return "";
  }, [tail]);
}
