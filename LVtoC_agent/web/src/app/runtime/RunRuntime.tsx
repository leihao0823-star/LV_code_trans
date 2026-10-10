/** Application-owned run subscriptions, recovery and terminal-history handoff. */
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import type { MessageRecordDto } from "../../contracts/api";
import { useRunsStore, type RunTail } from "../../stores/runs";
import { useSessionStore } from "../../stores/session";
import { useUiStore } from "../../stores/ui";
import { api } from "../../transport/client";
import { ApiError } from "../../transport/http";
import { openRunStream, SseHttpError } from "../../transport/sse";

const RETRY_DELAYS = [250, 1000, 4000, 10000];
export const MAX_RUN_STREAMS = 4;
const TERMINAL_CACHE_LIMIT = 32;
type OwnerMode = "stream" | "poll" | "history";
interface Owner {
  tail: RunTail;
  mode: OwnerMode;
  controller: AbortController;
}

export interface RunRuntimeDependencies {
  getRun: typeof api.getRun;
  listMessages: typeof api.listMessages;
  openStream: typeof openRunStream;
  pollMs: number;
  hiddenPollMs: number;
}
const defaults: RunRuntimeDependencies = {
  getRun: (...args) => api.getRun(...args),
  listMessages: (...args) => api.listMessages(...args),
  openStream: openRunStream,
  pollMs: 5000,
  hiddenPollMs: 30000,
};

const runtimes = new WeakMap<QueryClient, RunRuntimeController>();

/** No UI and no credentials: mount once inside the authenticated Query provider. */
export function RunRuntime(): null {
  const queryClient = useQueryClient();
  const phase = useSessionStore((state) => state.phase);
  useEffect(() => {
    if (phase !== "ready") return;
    let runtime = runtimes.get(queryClient);
    if (runtime === undefined) {
      runtime = new RunRuntimeController(queryClient);
      runtimes.set(queryClient, runtime);
    }
    runtime.start();
    return () => runtime.stop();
  }, [phase, queryClient]);
  return null;
}

/** Exported to exercise lifecycle/identity with fake transports, without a real backend. */
export class RunRuntimeController {
  private readonly owners = new Map<string, Owner>();
  private readonly dependencies: RunRuntimeDependencies;
  private subscriptions: (() => void)[] = [];
  private running = false;
  private queued = false;

  constructor(private readonly queryClient: QueryClient, dependencies: Partial<RunRuntimeDependencies> = {}) {
    this.dependencies = { ...defaults, ...dependencies };
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    this.subscriptions = [
      useRunsStore.subscribe(() => this.schedule()),
      useUiStore.subscribe(() => this.schedule()),
      useSessionStore.subscribe((state) => { if (state.phase === "locked") this.stop(); }),
    ];
    document.addEventListener("visibilitychange", this.schedule);
    window.addEventListener("pagehide", this.onPageHide);
    this.schedule();
  }

  stop(): void {
    this.running = false;
    for (const unsubscribe of this.subscriptions) unsubscribe();
    this.subscriptions = [];
    document.removeEventListener("visibilitychange", this.schedule);
    window.removeEventListener("pagehide", this.onPageHide);
    for (const owner of this.owners.values()) owner.controller.abort();
    // Keep owners until their promises settle: an abort cannot create a duplicate owner.
  }

  private onPageHide = (): void => { this.stop(); };
  private schedule = (): void => {
    if (!this.running || this.queued) return;
    this.queued = true;
    queueMicrotask(() => {
      this.queued = false;
      if (this.running) this.reconcile();
    });
  };

  private reconcile(): void {
    const tails = Object.values(useRunsStore.getState().tails);
    const foreground = useUiStore.getState().selectedConversationId;
    const active = tails.filter((tail) => !tail.projection.terminal && tail.stream !== "error");
    const priority = (tail: RunTail): number =>
      (tail.conversationId === foreground ? 2 : 0) + (tail.projection.pending_approval !== null ? 1 : 0);
    active.sort((left, right) => priority(right) - priority(left));
    const streams = new Set(active.slice(0, MAX_RUN_STREAMS).map((tail) => tail.requestId));
    const wanted = new Map<string, OwnerMode>();
    for (const tail of active) wanted.set(tail.requestId, streams.has(tail.requestId) ? "stream" : "poll");
    for (const tail of tails) {
      if (tail.projection.terminal && !tail.historyConfirmed && tail.stream !== "error") wanted.set(tail.requestId, "history");
    }
    for (const [requestId, owner] of this.owners) {
      const tail = useRunsStore.getState().tails[requestId];
      if (wanted.get(requestId) !== owner.mode || tail?.generation !== owner.tail.generation ||
          tail?.conversationId !== owner.tail.conversationId) owner.controller.abort();
    }
    // Aborting stream owners count toward the cap until reader cancellation settles.
    let streamCount = [...this.owners.values()].filter((owner) => owner.mode === "stream").length;
    for (const tail of tails) {
      const mode = wanted.get(tail.requestId);
      if (mode === undefined || this.owners.has(tail.requestId)) continue;
      if (mode === "stream" && streamCount >= MAX_RUN_STREAMS) continue;
      if (mode === "stream") streamCount += 1;
      const owner: Owner = { tail, mode, controller: new AbortController() };
      this.owners.set(tail.requestId, owner);
      void this.work(owner).catch(() => {
        if (this.current(owner)) this.mark(owner, "error", "运行连接失败，请重试");
      }).finally(() => {
        if (this.owners.get(tail.requestId) === owner) this.owners.delete(tail.requestId);
        this.schedule();
      });
    }
    // Never evict unconfirmed output, or the conversation currently on screen.
    const confirmed = tails.filter((tail) => tail.projection.terminal && tail.historyConfirmed &&
      tail.conversationId !== foreground && !this.owners.has(tail.requestId));
    for (const tail of confirmed.slice(0, Math.max(0, confirmed.length - TERMINAL_CACHE_LIMIT))) {
      useRunsStore.getState().dropTail(tail.requestId);
    }
  }

  private current(owner: Owner): boolean {
    const tail = useRunsStore.getState().tails[owner.tail.requestId];
    return this.running && !owner.controller.signal.aborted &&
      tail?.generation === owner.tail.generation && tail?.conversationId === owner.tail.conversationId;
  }

  private mark(owner: Owner, state: RunTail["stream"], error?: string): void {
    if (this.current(owner)) useRunsStore.getState().markStream(owner.tail.requestId, state, error);
  }

  private async work(owner: Owner): Promise<void> {
    if (owner.mode === "stream") return this.stream(owner);
    if (owner.mode === "history") return this.history(owner);
    let failures = 0;
    while (this.current(owner)) {
      try {
        if (!await this.snapshot(owner)) return;
        failures = 0;
        this.mark(owner, "reconnecting", "后台运行通过快照刷新");
      } catch (error) {
        if (!this.current(owner) || this.fatal(owner, error)) return;
        if (failures >= RETRY_DELAYS.length) {
          this.mark(owner, "error", "后台运行刷新失败，请重试");
          return;
        }
        if (await sleepAbortable(RETRY_DELAYS[failures++] ?? 10000, owner.controller.signal)) return;
        continue;
      }
      if (useRunsStore.getState().tails[owner.tail.requestId]?.projection.terminal) return;
      const delay = document.hidden ? this.dependencies.hiddenPollMs : this.dependencies.pollMs;
      if (await sleepAbortable(delay, owner.controller.signal)) return;
    }
  }

  private fatal(owner: Owner, error: unknown): boolean {
    if (!(error instanceof ApiError)) return false;
    if (error.status === 401 || error.status === 403) {
      this.mark(owner, "error", "认证失效，请从桌面重新打开工作台");
      useSessionStore.getState().lock("认证失效，请从桌面重新打开工作台");
      this.stop();
      return true;
    }
    if (error.status === 404 || (error.status >= 400 && error.status < 500 && error.status !== 410 && error.status !== 429)) {
      this.mark(owner, "error", error.status === 404 ? "运行已不可用" : "运行连接被拒绝");
      return true;
    }
    return false;
  }

  private async snapshot(owner: Owner): Promise<boolean> {
    const { conversationId, requestId } = owner.tail;
    const detail = await this.dependencies.getRun(conversationId, requestId, owner.controller.signal);
    if (!this.current(owner)) return false;
    if (detail.conversation_id !== conversationId || detail.request_id !== requestId || detail.last_sequence !== detail.high_water) {
      throw new Error("Run snapshot identity mismatch");
    }
    const before = useRunsStore.getState().tails[requestId]?.projection.last_sequence;
    const result = useRunsStore.getState().applySnapshot(conversationId, requestId, detail.projection, detail.high_water);
    if (result === "invalid" || result === "foreign") throw new Error("Invalid run snapshot");
    if (result === "applied" && before !== detail.high_water) this.invalidateRunQueries(owner);
    return true;
  }

  private invalidateRunQueries(owner: Owner, kind?: "artifact" | "approval"): void {
    if (!this.current(owner)) return;
    if (kind !== "approval") {
      void this.queryClient.invalidateQueries({ queryKey: ["artifacts", owner.tail.requestId] });
      // Covers both old and context-bound preview keys, including same-ID revisions.
      void this.queryClient.invalidateQueries({ queryKey: ["artifact-preview"] });
    }
    if (kind !== "artifact") void this.queryClient.invalidateQueries({ queryKey: ["approvals", owner.tail.requestId] });
  }

  private async stream(owner: Owner): Promise<void> {
    const { conversationId, requestId } = owner.tail;
    let freshSnapshot = false;
    let failures = 0;
    while (this.current(owner)) {
      const tail = useRunsStore.getState().tails[requestId];
      if (tail?.projection.terminal) return;
      this.mark(owner, failures === 0 ? "connecting" : "reconnecting");
      let retryAfter: number | null = null;
      const connection = new AbortController();
      const abortConnection = () => connection.abort();
      owner.controller.signal.addEventListener("abort", abortConnection, { once: true });
      let invalid = false;
      let completed = false;
      let ready = false;
      try {
        if (freshSnapshot) {
          if (!await this.snapshot(owner)) return;
          freshSnapshot = false;
          if (useRunsStore.getState().tails[requestId]?.projection.terminal) return;
        }
        const appliedCursor = useRunsStore.getState().tails[requestId]?.projection.last_sequence ?? 0;
        const handle = await this.dependencies.openStream({
          conversationId, requestId, cursor: appliedCursor === 0 ? null : appliedCursor,
          signal: connection.signal,
          onFrame: (frame) => {
            if (!this.current(owner) || connection.signal.aborted) return;
            const store = useRunsStore.getState();
            if (frame.requestId !== requestId) { invalid = true; abortConnection(); return; }
            if (frame.kind === "ready") {
              const before = store.tails[requestId]?.projection.last_sequence;
              const result = store.applySnapshot(conversationId, requestId, frame.snapshot, frame.watermark);
              if (result === "invalid" || result === "foreign") { invalid = true; abortConnection(); }
              else {
                if (result === "applied" && before !== frame.watermark) this.invalidateRunQueries(owner);
                ready = true;
                this.mark(owner, "live");
              }
            } else if (!ready) {
              invalid = true;
              abortConnection();
            } else if (frame.kind === "event") {
              const result = store.ingest(requestId, frame.event);
              if (result === "gap" || result === "foreign") { invalid = true; abortConnection(); }
              if (result === "applied") {
                if (frame.event.type === "artifact.updated" || frame.event.type === "artifact.report_available") this.invalidateRunQueries(owner, "artifact");
                if (frame.event.type === "approval.requested" || frame.event.type === "approval.resolved") this.invalidateRunQueries(owner, "approval");
              }
            } else if (frame.kind === "complete") {
              const current = useRunsStore.getState().tails[requestId];
              completed = current?.projection.terminal === true && current.projection.last_sequence === frame.watermark;
              if (!completed) { invalid = true; abortConnection(); }
            }
            return useRunsStore.getState().tails[requestId]?.projection.last_sequence;
          },
        });
        await handle.wait();
        if (!this.current(owner)) return;
        if (completed) { this.mark(owner, "done"); return; }
        freshSnapshot = invalid;
      } catch (error) {
        if (!this.current(owner) || this.fatal(owner, error)) return;
        if (error instanceof ApiError && error.status === 410) freshSnapshot = true;
        if (error instanceof SseHttpError) retryAfter = error.retryAfterMs;
      } finally {
        owner.controller.signal.removeEventListener("abort", abortConnection);
        connection.abort();
      }
      if (!this.current(owner)) return;
      if (failures >= RETRY_DELAYS.length) {
        this.mark(owner, "error", "运行连接中断，已停止自动重试");
        return;
      }
      this.mark(owner, "reconnecting", "运行连接中断，正在重连");
      if (await sleepAbortable(retryAfter ?? RETRY_DELAYS[failures++] ?? 10000, owner.controller.signal)) return;
      // A Retry-After still consumes retry budget.
      if (retryAfter !== null) failures += 1;
    }
  }

  private async history(owner: Owner): Promise<void> {
    const { conversationId, requestId } = owner.tail;
    this.mark(owner, "done");
    for (let attempt = 0; attempt <= RETRY_DELAYS.length && this.current(owner); attempt += 1) {
      try {
        await this.queryClient.invalidateQueries({ queryKey: ["messages", conversationId] }, { throwOnError: true });
        if (!this.current(owner)) return;
        // Independent of whether the view cache is an array or InfiniteData.
        const page = await this.dependencies.listMessages(conversationId, { latest: true, limit: 200 }, owner.controller.signal);
        if (!this.current(owner)) return;
        const tail = useRunsStore.getState().tails[requestId];
        if (tail !== undefined && historyContainsTail(page.items, tail)) {
          useRunsStore.getState().confirmHistory(requestId);
          void this.queryClient.invalidateQueries({ queryKey: ["conversation", conversationId] });
          void this.queryClient.invalidateQueries({ queryKey: ["conversations"] });
          return;
        }
      } catch (error) {
        if (!this.current(owner) || this.fatal(owner, error)) return;
      }
      if (attempt < RETRY_DELAYS.length && await sleepAbortable(RETRY_DELAYS[attempt] ?? 10000, owner.controller.signal)) return;
    }
    this.mark(owner, "error", "历史尚未接管回复，保留本轮输出；请重试刷新");
  }
}

export function historyContainsTail(messages: MessageRecordDto[], tail: RunTail): boolean {
  if (!tail.projection.terminal) return false;
  if (tail.projection.text === "") return true;
  return messages.some((message) => message.conversation_id === tail.conversationId &&
    message.request_id === tail.requestId && message.role === "assistant" && message.kind !== "tool_memory" &&
    (message.payload["content"] ?? message.payload["text"]) === tail.projection.text);
}

export function sleepAbortable(ms: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(true);
  return new Promise((resolve) => {
    const finish = () => {
      signal.removeEventListener("abort", finish);
      window.clearTimeout(timer);
      resolve(signal.aborted);
    };
    const timer = window.setTimeout(finish, ms);
    signal.addEventListener("abort", finish, { once: true });
    if (signal.aborted) finish();
  });
}
