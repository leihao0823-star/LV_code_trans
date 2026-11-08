/** Page-independent draft/submission owner. Only in-memory state; grants are never persisted. */
import { create } from "zustand";
import type { ConversationDetailDto, MessageQuoteDto, MessageRecordDto, PickerResult, RunSubmissionDto } from "../../contracts/api";
import { api } from "../../transport/client";
import { ApiError } from "../../transport/http";
import { errorMessage } from "../../transport/errors";
import { useRunsStore, type RunProjection } from "../../stores/runs";

export interface ComposerSubmission {
  key: string;
  message: string;
  quote?: MessageQuoteDto | null;
  attachments: PickerResult[];
  skillIds: string[];
  skillVersion: number;
  status: "submitting" | "uncertain" | "failed" | "accepted";
  error: string;
  attachmentMismatch?: boolean;
  userMessage: MessageRecordDto | null;
  requestId: string | null;
}
export interface ComposerEntry {
  text: string;
  quote: MessageQuoteDto | null;
  quoteFocusRequest: number;
  editVersion: number;
  baseline: { text: string; revision: number; quote?: MessageQuoteDto | null };
  conflict: boolean;
  remote: ConversationDetailDto | null;
  saving: boolean;
  saveError: string;
  attachments: PickerResult[];
  skillIds: string[];
  skillVersion: number;
  picking: "file" | "folder" | null;
  pickerError: string;
  submission: ComposerSubmission | null;
  cancellations: Record<string, ComposerCancellation>;
}
export interface ComposerCancellation {
  token: symbol;
  status: "submitting" | "accepted" | "uncertain" | "failed" | "resolved";
  message: string;
  requestMessage?: string;
  checking: boolean;
}
export function cancellationFeedback(attempt: ComposerCancellation, projection?: RunProjection): ComposerCancellation {
  if (projection?.terminal) {
    const labels: Record<string, string> = { canceled: "运行已取消。", completed: "运行已完成。", failed: "运行已失败。", interrupted: "运行已中断。" };
    return { ...attempt, status: "resolved", message: labels[projection.status] ?? "运行已结束。" };
  }
  if (projection?.cancel_requested || projection?.status === "canceling") return { ...attempt, status: "accepted", message: "取消已请求，正在等待生效。" };
  return attempt;
}
export const useComposerStore = create<{ entries: Record<string, ComposerEntry> }>(() => ({ entries: {} }));
type Client = Pick<typeof api, "updateDraft" | "getConversation" | "createRun" | "findRunByIdempotency" | "requestPicker" | "cancelRun" | "getRun">;
interface Runtime {
  timer?: ReturnType<typeof setTimeout>;
  saving?: Promise<void>;
  flushAgain: boolean;
  mounts: Set<symbol>;
  refreshing: number;
  reconcile?: Promise<void>;
  onAccepted?: (run: RunSubmissionDto) => void;
  submittedVersion?: number;
}

const quoteId = (quote: MessageQuoteDto | null | undefined): string | null => quote?.source_message_id ?? null;
const draftMatches = (entry: ComposerEntry, other: { text: string; quote?: MessageQuoteDto | null }): boolean =>
  entry.text === other.text && quoteId(entry.quote) === quoteId(other.quote);

export class ComposerController {
  private runtimes = new Map<string, Runtime>();
  constructor(private client: Client = api) {}
  private runtime(id: string): Runtime {
    let runtime = this.runtimes.get(id);
    if (!runtime) {
      runtime = { flushAgain: false, mounts: new Set(), refreshing: 0 };
      this.runtimes.set(id, runtime);
    }
    return runtime;
  }
  private entry(id: string): ComposerEntry { return useComposerStore.getState().entries[id]!; }
  private patch(id: string, fields: Partial<ComposerEntry>): void {
    useComposerStore.setState((state) => ({ entries: { ...state.entries, [id]: { ...state.entries[id]!, ...fields } } }));
  }
  hydrate(conversation: ConversationDetailDto): void {
    const current = useComposerStore.getState().entries[conversation.id];
    const quote = conversation.draft_quote ?? null;
    const baseline = { text: conversation.draft_text, quote, revision: conversation.revision };
    if (!current) {
      this.patch(conversation.id, { text: conversation.draft_text, quote, quoteFocusRequest: 0, editVersion: 0,
        baseline, conflict: false, remote: null, saving: false, saveError: "", attachments: [], skillIds: [],
        skillVersion: 0, picking: null, pickerError: "", submission: null, cancellations: {} });
    } else if (!current.saving && !current.conflict && conversation.revision > current.baseline.revision) {
      if (conversation.draft_text === current.baseline.text && quoteId(quote) === quoteId(current.baseline.quote)) {
        this.patch(conversation.id, { baseline: { ...current.baseline, revision: conversation.revision } });
      } else if (draftMatches(current, current.baseline)) {
        this.patch(conversation.id, { text: conversation.draft_text, quote, editVersion: current.editVersion + 1, baseline });
      } else {
        this.patch(conversation.id, { conflict: true, remote: null });
      }
    }
  }
  mount(id: string): symbol {
    const token = Symbol(id);
    this.runtime(id).mounts.add(token);
    return token;
  }
  leave(id: string, token: symbol): void {
    const runtime = this.runtimes.get(id);
    if (!runtime?.mounts.has(token)) return;
    runtime.mounts.delete(token);
    void this.flush(id); // Capture <500ms edits; do not cancel an owner PATCH/POST.
  }
  edit(id: string, text: string): void {
    const entry = this.entry(id);
    if (text === entry.text) return;
    this.patch(id, { text, editVersion: entry.editVersion + 1, saveError: "" });
    this.schedule(id);
  }
  setQuote(id: string, quote: MessageQuoteDto | null): void {
    const entry = useComposerStore.getState().entries[id];
    if (!entry) return;
    this.patch(id, { quote: quote ? { ...quote } : null, editVersion: entry.editVersion + 1,
      quoteFocusRequest: entry.quoteFocusRequest + 1, saveError: "" });
    this.schedule(id);
  }
  private schedule(id: string): void {
    const runtime = this.runtime(id);
    clearTimeout(runtime.timer);
    runtime.timer = setTimeout(() => { void this.flush(id); }, 500);
  }
  flush(id: string): Promise<void> {
    if (!useComposerStore.getState().entries[id]) return Promise.resolve();
    const runtime = this.runtime(id);
    clearTimeout(runtime.timer);
    if (runtime.saving) {
      runtime.flushAgain = true;
      return runtime.saving;
    }
    const entry = this.entry(id);
    if (entry.conflict || draftMatches(entry, entry.baseline)) return Promise.resolve();
    const text = entry.text;
    const quote = entry.quote;
    const quoteFields = quote || entry.baseline.quote ? { quote_message_id: quoteId(quote) } : {};
    const revision = entry.baseline.revision;
    runtime.flushAgain = false;
    this.patch(id, { saving: true, saveError: "" });
    runtime.saving = this.client.updateDraft(id, { text, ...quoteFields, expected_revision: revision })
      .then((response) => {
        if (this.runtimes.get(id) !== runtime) return;
        this.patch(id, { baseline: { text, quote, revision: response.revision } });
      }).catch((error: unknown) => {
        if (this.runtimes.get(id) !== runtime) return;
        if (error instanceof ApiError && error.status === 409) {
          this.patch(id, { conflict: true, remote: null });
        } else {
          this.patch(id, { saveError: errorMessage(error) });
        }
      }).finally(() => {
        if (this.runtimes.get(id) !== runtime) return;
        runtime.saving = undefined;
        this.patch(id, { saving: false });
        const latest = this.entry(id);
        if (!latest.conflict && !latest.saveError && !draftMatches(latest, latest.baseline)) {
          if (runtime.flushAgain || runtime.mounts.size === 0) void this.flush(id);
          else this.schedule(id);
        }
      });
    return runtime.saving;
  }
  async refreshConflict(id: string): Promise<void> {
    const runtime = this.runtime(id);
    const epoch = ++runtime.refreshing;
    try {
      const remote = await this.client.getConversation(id);
      if (this.runtimes.get(id) === runtime && epoch === runtime.refreshing && remote.id === id && this.entry(id).conflict) {
        this.patch(id, { remote, saveError: "" });
      }
    } catch (error) {
      if (this.runtimes.get(id) === runtime && epoch === runtime.refreshing) this.patch(id, { saveError: errorMessage(error) });
    }
  }
  resolveConflict(id: string, decision: "reapply" | "discard"): void {
    const entry = this.entry(id);
    if (!entry.conflict || !entry.remote) return;
    const remote = entry.remote;
    this.patch(id, { text: decision === "discard" ? remote.draft_text : entry.text,
      quote: decision === "discard" ? remote.draft_quote ?? null : entry.quote,
      editVersion: entry.editVersion + 1, baseline: { text: remote.draft_text, quote: remote.draft_quote ?? null, revision: remote.revision },
      remote: null, conflict: false, saveError: "" });
    if (decision === "reapply") void this.flush(id);
  }
  setSkills(id: string, skillIds: string[]): void {
    const entry = this.entry(id);
    const unique = [...new Set(skillIds)];
    if (unique.join("\u0000") === entry.skillIds.join("\u0000")) return;
    this.patch(id, { skillIds: unique, skillVersion: entry.skillVersion + 1 });
  }
  removeAttachment(id: string, grantId: string): void {
    this.patch(id, { attachments: this.entry(id).attachments.filter((chip) => chip.grant_id !== grantId) });
  }
  addAttachment(id: string, result: PickerResult): void {
    const entry = this.entry(id);
    if (!entry.attachments.some((chip) => chip.grant_id === result.grant_id)) {
      this.patch(id, { attachments: [...entry.attachments, result] });
    }
  }
  async pick(id: string, token: symbol, kind: "file" | "folder"): Promise<void> {
    const runtime = this.runtime(id);
    if (this.entry(id).picking) return;
    this.patch(id, { picking: kind, pickerError: "" });
    try {
      const result = await this.client.requestPicker({ conversation_id: id, kind, purpose: "composer-attachment" });
      if (runtime.mounts.has(token)) {
        this.patch(id, { attachments: [...this.entry(id).attachments, result] });
      }
    } catch (error) {
      if (runtime.mounts.has(token)) this.patch(id, { pickerError: errorMessage(error) });
    } finally {
      if (this.runtimes.get(id) === runtime) this.patch(id, { picking: null });
    }
  }
  async submit(id: string, onAccepted: (run: RunSubmissionDto) => void): Promise<void> {
    const entry = this.entry(id);
    const pending = entry.submission?.status;
    const runId = useRunsStore.getState().activeByConversation[id];
    const tail = runId ? useRunsStore.getState().tails[runId] : undefined;
    if (!entry.text.trim() || entry.picking || pending === "submitting" || pending === "uncertain" ||
        (tail && !tail.projection.terminal)) return;
    const runtime = this.runtime(id);
    runtime.onAccepted = onAccepted;
    runtime.submittedVersion = entry.editVersion;
    const submission: ComposerSubmission = { key: crypto.randomUUID(), message: entry.text.trim(), quote: entry.quote ? { ...entry.quote } : null,
      attachments: [...entry.attachments], skillIds: [...entry.skillIds], skillVersion: entry.skillVersion,
      status: "submitting", error: "", userMessage: null, requestId: null };
    this.patch(id, { submission });
    try {
      const run = await this.client.createRun(id, { message: submission.message,
        ...(submission.quote ? { quote_message_id: submission.quote.source_message_id } : {}),
        attachment_grant_ids: submission.attachments.map((chip) => chip.grant_id), skill_ids: [...submission.skillIds], idempotency_key: submission.key });
      if (this.runtimes.get(id) === runtime) this.accept(id, submission.key, run);
    } catch (error) {
      if (this.runtimes.get(id) !== runtime || this.entry(id).submission?.key !== submission.key) return;
      const uncertain = !(error instanceof ApiError) || error.code === "protocol_error" || error.status === 0 || error.status >= 500;
      const attachmentMismatch = error instanceof ApiError && error.code === "attachment_path_mismatch";
      this.patch(id, { submission: { ...submission, status: uncertain ? "uncertain" : "failed", error: errorMessage(error),
        ...(attachmentMismatch ? { attachmentMismatch: true } : {}) } });
      if (uncertain) await this.reconcile(id);
      else if (!attachmentMismatch) { // Other failures may have consumed grants: require fresh selection.
        const sent = new Set(submission.attachments.map((chip) => chip.grant_id));
        this.patch(id, { attachments: this.entry(id).attachments.filter((chip) => !sent.has(chip.grant_id)) });
      }
    }
  }
  private accept(id: string, key: string, run: RunSubmissionDto): void {
    const entry = this.entry(id);
    if (entry.submission?.key !== key || (run.conversation_id && run.conversation_id !== id)) return;
    const runtime = this.runtime(id);
    const sent = new Set(entry.submission.attachments.map((chip) => chip.grant_id));
    this.patch(id, { text: entry.editVersion === runtime.submittedVersion ? "" : entry.text,
      quote: entry.editVersion === runtime.submittedVersion ? null : entry.quote,
      editVersion: entry.editVersion + 1,
      skillIds: entry.skillVersion === entry.submission.skillVersion ? [] : entry.skillIds,
      skillVersion: entry.skillVersion + 1,
      attachments: entry.attachments.filter((chip) => !sent.has(chip.grant_id)),
      submission: { ...entry.submission, status: "accepted", error: "", requestId: run.request_id, userMessage: run.user_message ?? null } });
    useRunsStore.getState().beginTail(id, run.request_id);
    runtime.onAccepted?.(run);
    runtime.onAccepted = undefined;
    // Goes through the same serialized CAS path, including explicit 409 resolution.
    void this.flush(id);
  }
  reconcile(id: string): Promise<void> {
    const runtime = this.runtime(id);
    if (runtime.reconcile) return runtime.reconcile;
    const submission = this.entry(id).submission;
    if (submission?.status !== "uncertain") return Promise.resolve();
    runtime.reconcile = this.client.findRunByIdempotency(id, submission.key).then((run) => {
      if (run && this.runtimes.get(id) === runtime) this.accept(id, submission.key, run);
      // Null is not proof of rejection: never replay a grant-bearing POST.
    }).catch((error: unknown) => {
      if (this.runtimes.get(id) !== runtime) return;
      const current = this.entry(id).submission;
      if (current?.key === submission.key && current.status === "uncertain") {
        this.patch(id, { submission: { ...current, error: errorMessage(error) } });
      }
    }).finally(() => { runtime.reconcile = undefined; });
    return runtime.reconcile;
  }
  private cancellationTail(id: string, requestId: string) {
    const tail = useRunsStore.getState().tails[requestId];
    return tail?.conversationId === id ? tail : undefined;
  }
  /** One cancel POST per run in this memory lifetime; page leave never permits a replay. */
  async requestCancel(id: string, requestId: string): Promise<void> {
    if (this.entry(id).cancellations[requestId]) return;
    const runtime = this.runtime(id);
    const token = Symbol();
    const generation = this.cancellationTail(id, requestId)?.generation;
    const current = (): boolean => this.runtimes.get(id) === runtime &&
      this.entry(id)?.cancellations[requestId]?.token === token;
    this.patchCancellation(id, requestId, { token, status: "submitting", message: "正在发送取消请求…", checking: false });
    try {
      const response = await this.client.cancelRun(id, requestId);
      if (!current()) return;
      if (this.cancellationTail(id, requestId)?.generation !== generation) {
        this.patchCancellation(id, requestId, { status: "uncertain", message: "取消结果尚未确认；运行连接已更新，请检查状态。" });
        return;
      }
      this.patchCancellation(id, requestId, { status: response.status === "already_terminal" ? "uncertain" : "accepted",
        message: response.status === "already_terminal" ? "运行已结束，正在核实最终状态。" : "取消请求已接受，正在等待取消生效。",
        requestMessage: response.status === "already_terminal" ? "运行已结束，正在核实最终状态。" : "取消请求已接受，正在等待取消生效。" });
    } catch (error) {
      if (!current()) return;
      if (this.cancellationTail(id, requestId)?.generation !== generation) {
        this.patchCancellation(id, requestId, { status: "uncertain", message: "取消结果尚未确认；运行连接已更新，请检查状态。" });
        return;
      }
      const uncertain = !(error instanceof ApiError) || error.code === "protocol_error" || error.status === 0 || error.status >= 500;
      this.patchCancellation(id, requestId, { status: uncertain ? "uncertain" : "failed",
        message: uncertain ? `取消结果尚未确认：${errorMessage(error)}` : `取消请求失败：${errorMessage(error)}`,
        requestMessage: uncertain ? `取消结果尚未确认：${errorMessage(error)}` : `取消请求失败：${errorMessage(error)}` });
    }
    if (current() && this.cancellationTail(id, requestId)?.generation === generation) {
      await this.checkCancellation(id, requestId);
    }
  }
  private patchCancellation(id: string, requestId: string, fields: Partial<ComposerCancellation>): void {
    this.patch(id, { cancellations: { ...this.entry(id).cancellations,
      [requestId]: { ...this.entry(id).cancellations[requestId]!, ...fields } } });
  }
  async checkCancellation(id: string, requestId: string): Promise<void> {
    const attempt = this.entry(id)?.cancellations[requestId];
    if (!attempt || attempt.status === "submitting" || attempt.checking) return;
    const runtime = this.runtime(id);
    const generation = this.cancellationTail(id, requestId)?.generation;
    const current = (): boolean => this.runtimes.get(id) === runtime &&
      this.entry(id)?.cancellations[requestId]?.token === attempt.token;
    this.patchCancellation(id, requestId, { checking: true });
    try {
      const detail = await this.client.getRun(id, requestId);
      if (!current() || this.cancellationTail(id, requestId)?.generation !== generation) return;
      if (detail.conversation_id !== id || detail.request_id !== requestId || detail.last_sequence !== detail.high_water) {
        throw new Error("运行状态响应身份不匹配");
      }
      const store = useRunsStore.getState();
      const result = store.applySnapshot(id, requestId, detail.projection, detail.high_water);
      if (result === "invalid" || result === "foreign") throw new Error("无法核实运行快照");
      // Read the accepted store projection: a newer SSE terminal beats a late GET.
      const projection = this.cancellationTail(id, requestId)!.projection;
      if (projection.terminal || projection.cancel_requested || projection.status === "canceling") {
        this.patchCancellation(id, requestId, cancellationFeedback(attempt, projection));
      } else {
        this.patchCancellation(id, requestId, { message: `${attempt.requestMessage ?? attempt.message} 当前快照尚未确认取消生效；可继续检查状态。` });
      }
    } catch (error) {
      if (current() && this.cancellationTail(id, requestId)?.generation === generation) {
        const projection = this.cancellationTail(id, requestId)?.projection;
        this.patchCancellation(id, requestId, projection?.terminal || projection?.cancel_requested || projection?.status === "canceling"
          ? cancellationFeedback(attempt, projection)
          : { message: `${attempt.requestMessage ?? attempt.message} 状态查询失败：${errorMessage(error)}` });
      }
    } finally {
      // Retire this attempt's query even after a tail replacement. A different token/run
      // owns its own flag; synchronous checking prevents a second query for this token.
      if (current()) this.patchCancellation(id, requestId, { checking: false });
    }
  }
  /** Successful deletion invalidates outstanding work, unlike ordinary page leave. */
  dropConversation(id: string): void {
    const runtime = this.runtimes.get(id);
    if (runtime) {
      clearTimeout(runtime.timer);
      runtime.mounts.clear();
      runtime.onAccepted = undefined;
      this.runtimes.delete(id);
    }
    useComposerStore.setState((state) => {
      const entries = { ...state.entries };
      delete entries[id];
      return { entries };
    });
  }
  /** Test/session teardown only; never used on page unmount. */
  reset(): void {
    for (const runtime of this.runtimes.values()) {
      clearTimeout(runtime.timer);
      runtime.mounts.clear();
      runtime.onAccepted = undefined;
    }
    this.runtimes.clear();
    useComposerStore.setState({ entries: {} });
  }
}
export const composerController = new ComposerController();
