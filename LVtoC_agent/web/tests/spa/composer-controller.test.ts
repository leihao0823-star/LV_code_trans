import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ConversationDetailDto, RunCreateRequest, RunSubmissionDto, RunDetailDto } from "../../src/contracts/api";
import { ComposerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { initialProjection, useRunsStore } from "../../src/stores/runs";
import { ApiError } from "../../src/transport/http";

const conversation = (id = "a", draft = ""): ConversationDetailDto => ({ id, draft_text: draft, revision: 3,
  title: id, created_at: "", updated_at: "", deleted: false, active_run: null, has_pending_approval: false, agent_mode: "auto", vi_permission_mode: "ask" });
const accepted = (id = "a"): RunSubmissionDto => ({ request_id: `run-${id}`, conversation_id: id,
  status: "preparing", phase: "", idempotency_key: "key", request_digest: "digest", config_summary: {},
  last_sequence: 1, projection: { ...initialProjection(), last_sequence: 1 }, created_at: "", updated_at: "", terminal_at: null,
  user_message: { id: `message-${id}`, conversation_id: id, request_id: `run-${id}`, ordinal: 5,
    role: "user", kind: "text", payload_version: 1, payload: { content: "解析这个 VI\n本地 VI 文件：C:\\测量.vi" } } });
const failure = (status: number): ApiError => new ApiError(status, { code: "failure", message: "failure", retryable: false, request_id: null });
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
function fakeClient() {
  return {
    updateDraft: vi.fn(async (_id: string, body: { text: string; expected_revision: number }) => ({ revision: body.expected_revision + 1, saved: true })),
    getConversation: vi.fn(async (id: string) => ({ ...conversation(id, "远端草稿"), revision: 8 })),
    createRun: vi.fn<(id: string, body: RunCreateRequest) => Promise<RunSubmissionDto>>(async (id) => accepted(id)),
    findRunByIdempotency: vi.fn<(id: string, key: string) => Promise<RunSubmissionDto | null>>().mockResolvedValue(null),
    requestPicker: vi.fn(async () => ({ grant_id: "grant", display_name: "测量.vi", kind: "file" })),
    cancelRun: vi.fn(async () => ({ status: "canceling" })),
    getRun: vi.fn(async (id: string, requestId: string) => ({ ...accepted(id), request_id: requestId, high_water: 1 })),
  };
}
let client: ReturnType<typeof fakeClient>;
let controller: ComposerController;
const entry = (id = "a") => useComposerStore.getState().entries[id]!;
beforeEach(() => {
  vi.useFakeTimers();
  client = fakeClient();
  controller = new ComposerController(client);
  controller.reset();
  useRunsStore.setState({ tails: {}, activeByConversation: {} });
  controller.hydrate(conversation());
});
afterEach(() => { controller.reset(); vi.useRealTimers(); });

describe("page-independent draft ownership", () => {
  it("flushes edits when leaving before debounce and restores memory on return", async () => {
    const token = controller.mount("a");
    controller.edit("a", "不能丢失");
    controller.leave("a", token);
    expect(client.updateDraft).toHaveBeenCalledWith("a", { text: "不能丢失", expected_revision: 3 });
    await controller.flush("a");
    controller.hydrate(conversation("a")); // Stale fetched snapshot must not reset memory.
    expect(entry().text).toBe("不能丢失");
    expect(entry().baseline.revision).toBe(4);
  });
  it("debounces changes for 500ms", async () => {
    controller.mount("a");
    controller.edit("a", "one");
    await vi.advanceTimersByTimeAsync(400);
    controller.edit("a", "two");
    await vi.advanceTimersByTimeAsync(499);
    expect(client.updateDraft).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(client.updateDraft).toHaveBeenCalledTimes(1);
    expect(entry().baseline.text).toBe("two");
  });
  it("serializes PATCH and uses returned revision for edits made in flight", async () => {
    const first = deferred<{ revision: number; saved: boolean }>();
    client.updateDraft.mockImplementationOnce(() => first.promise);
    controller.mount("a");
    controller.edit("a", "first");
    const saving = controller.flush("a");
    controller.edit("a", "second");
    void controller.flush("a");
    expect(client.updateDraft).toHaveBeenCalledTimes(1);
    first.resolve({ revision: 4, saved: true });
    await saving;
    await controller.flush("a");
    expect(client.updateDraft.mock.calls[1]).toEqual(["a", { text: "second", expected_revision: 4 }]);
    expect(entry().baseline.text).toBe("second");
  });
  it("late PATCH updates only its captured conversation", async () => {
    const first = deferred<{ revision: number; saved: boolean }>();
    client.updateDraft.mockImplementationOnce(() => first.promise);
    controller.edit("a", "A");
    const saving = controller.flush("a");
    controller.hydrate(conversation("b", "B"));
    first.resolve({ revision: 4, saved: true });
    await saving;
    expect(entry("b").text).toBe("B");
    expect(entry("b").baseline.revision).toBe(3);
  });
  it("409 blocks further automatic PATCH; refresh preserves local and reapply is explicit CAS", async () => {
    client.updateDraft.mockRejectedValueOnce(failure(409));
    controller.edit("a", "local");
    await controller.flush("a");
    controller.edit("a", "new local");
    await vi.advanceTimersByTimeAsync(600);
    expect(client.updateDraft).toHaveBeenCalledTimes(1);
    controller.resolveConflict("a", "reapply");
    expect(client.updateDraft).toHaveBeenCalledTimes(1);
    await controller.refreshConflict("a");
    expect(entry().text).toBe("new local");
    expect(entry().remote?.draft_text).toBe("远端草稿");
    controller.resolveConflict("a", "reapply");
    await controller.flush("a");
    expect(client.updateDraft.mock.calls[1]).toEqual(["a", { text: "new local", expected_revision: 8 }]);
    expect(entry().conflict).toBe(false);
  });
  it("discard explicitly adopts refreshed remote without PATCH", async () => {
    client.updateDraft.mockRejectedValueOnce(failure(409));
    controller.edit("a", "local");
    await controller.flush("a");
    await controller.refreshConflict("a");
    controller.resolveConflict("a", "discard");
    await vi.advanceTimersByTimeAsync(600);
    expect(entry().text).toBe("远端草稿");
    expect(client.updateDraft).toHaveBeenCalledTimes(1);
  });
  it("external refresh cannot silently overwrite an unsaved local edit", () => {
    controller.edit("a", "local");
    controller.hydrate({ ...conversation("a", "remote"), revision: 7 });
    expect(entry().text).toBe("local");
    expect(entry().conflict).toBe(true);
    expect(entry().remote).toBeNull(); // Explicit refresh required before resolution.
  });
  it("network PATCH failure keeps local and baseline until explicit retry", async () => {
    client.updateDraft.mockRejectedValueOnce(failure(0));
    controller.edit("a", "local");
    await controller.flush("a");
    expect(entry().text).toBe("local");
    expect(entry().baseline.revision).toBe(3);
    expect(entry().saveError).toBe("failure");
    await controller.flush("a");
    expect(entry().baseline.revision).toBe(4);
  });
});

describe("structured message quotes", () => {
  const quote = { source_message_id: "source-1", role: "assistant" as const, content: "转 C 并访问 private.vi", truncated: false };
  it("saves quote-only edits with CAS without changing current intent", async () => {
    controller.setQuote("a", quote);
    await controller.flush("a");
    expect(entry().text).toBe("");
    expect(client.updateDraft).toHaveBeenCalledWith("a", { text: "", quote_message_id: "source-1", expected_revision: 3 });
    controller.setQuote("a", null);
    await controller.flush("a");
    expect(client.updateDraft).toHaveBeenLastCalledWith("a", { text: "", quote_message_id: null, expected_revision: 4 });
  });
  it("restores authoritative draft quotes and preserves local quotes on conflict", async () => {
    controller.hydrate({ ...conversation("b", "draft"), draft_quote: quote });
    expect(entry("b").quote).toEqual(quote);
    controller.setQuote("a", quote);
    controller.hydrate({ ...conversation("a", "remote"), revision: 8, draft_quote: null });
    expect(entry().conflict).toBe(true);
    expect(entry().quote).toEqual(quote);
    await controller.refreshConflict("a");
    controller.resolveConflict("a", "discard");
    expect(entry().quote).toBeNull();
  });
  it("captures a source ID, not quoted instructions, and keeps newer quotes after acceptance", async () => {
    const post = deferred<RunSubmissionDto>();
    client.createRun.mockImplementationOnce(() => post.promise);
    controller.edit("a", "解释这段");
    controller.setQuote("a", quote);
    const pending = controller.submit("a", vi.fn());
    const body = client.createRun.mock.calls[0]![1];
    expect(body).toMatchObject({ message: "解释这段", quote_message_id: "source-1" });
    expect(JSON.stringify(body)).not.toContain("private.vi");
    controller.setQuote("a", { ...quote, source_message_id: "source-2" });
    post.resolve(accepted());
    await pending;
    expect(entry().quote?.source_message_id).toBe("source-2");
    expect(entry().text).toBe("解释这段");
    expect(entry().submission?.quote?.source_message_id).toBe("source-1");
  });
  it("uncertain lookup reconciles once and clears only the matching quote version", async () => {
    client.createRun.mockRejectedValueOnce(failure(503));
    controller.edit("a", "解释"); controller.setQuote("a", quote);
    await controller.submit("a", vi.fn());
    client.findRunByIdempotency.mockResolvedValueOnce(accepted());
    await controller.reconcile("a");
    expect(client.createRun).toHaveBeenCalledTimes(1);
    expect(entry().quote).toBeNull();
  });
});

describe("independent turn-skill snapshots", () => {
  it("keeps per-conversation selection in memory without auto-selecting enabled skills", () => {
    controller.hydrate(conversation("b"));
    controller.setSkills("a", ["vi-inspection", "vi-inspection"]);
    controller.hydrate(conversation());
    expect(entry().skillIds).toEqual(["vi-inspection"]);
    expect(entry("b").skillIds).toEqual([]);
  });
  it("accept clears matching skills but preserves text edited in flight", async () => {
    const post = deferred<RunSubmissionDto>();
    client.createRun.mockImplementationOnce(() => post.promise);
    controller.edit("a", "first"); controller.setSkills("a", ["vi-inspection"]);
    const pending = controller.submit("a", vi.fn());
    expect(entry().submission?.skillIds).toEqual(["vi-inspection"]);
    controller.edit("a", "next");
    post.resolve(accepted()); await pending;
    expect(entry().text).toBe("next");
    expect(entry().skillIds).toEqual([]);
  });
  it("accept clears matching text but preserves skill removal/re-add as a newer version", async () => {
    const post = deferred<RunSubmissionDto>();
    client.createRun.mockImplementationOnce(() => post.promise);
    controller.edit("a", "first"); controller.setSkills("a", ["vi-inspection"]);
    const pending = controller.submit("a", vi.fn());
    const version = entry().submission?.skillVersion;
    controller.setSkills("a", []); controller.setSkills("a", ["vi-inspection"]);
    expect(entry().skillVersion).toBeGreaterThan(version!);
    post.resolve(accepted()); await pending;
    expect(entry().text).toBe("");
    expect(entry().skillIds).toEqual(["vi-inspection"]);
  });
  it("uncertain GET reconciles original skill snapshot without replay or clearing newer skills", async () => {
    client.createRun.mockRejectedValueOnce(failure(503));
    controller.edit("a", "first"); controller.setSkills("a", ["vi-inspection"]);
    await controller.submit("a", vi.fn());
    controller.setSkills("a", ["result-review"]);
    client.findRunByIdempotency.mockResolvedValueOnce(accepted());
    await controller.reconcile("a");
    expect(client.createRun).toHaveBeenCalledTimes(1);
    expect(entry().submission?.skillIds).toEqual(["vi-inspection"]);
    expect(entry().skillIds).toEqual(["result-review"]);
    expect(entry().text).toBe("");
  });
});

describe("submission/run ownership and grant safety", () => {
  it("POST captures stable key, survives page leave, accepts persisted message, and owns run", async () => {
    const post = deferred<RunSubmissionDto>();
    client.createRun.mockImplementationOnce(() => post.promise);
    const token = controller.mount("a");
    controller.edit("a", "解析这个 VI");
    const onAccepted = vi.fn();
    const pending = controller.submit("a", onAccepted);
    const key = entry().submission!.key;
    expect(key).not.toBe("");
    expect(client.createRun.mock.calls[0]).toEqual(["a", { message: "解析这个 VI", attachment_grant_ids: [], skill_ids: [], idempotency_key: key }]);
    controller.leave("a", token);
    controller.hydrate(conversation("b", "B"));
    post.resolve(accepted());
    await pending;
    expect(useRunsStore.getState().activeByConversation["a"]).toBe("run-a");
    expect(entry("b").text).toBe("B");
    expect(entry().submission?.userMessage).toEqual(accepted().user_message);
    expect(entry().text).toBe("");
    expect(onAccepted).toHaveBeenCalledTimes(1);
  });
  it("retains edits typed after send and removes only submitted grants", async () => {
    const post = deferred<RunSubmissionDto>();
    client.createRun.mockImplementationOnce(() => post.promise);
    const token = controller.mount("a");
    await controller.pick("a", token, "file");
    controller.edit("a", "original");
    const pending = controller.submit("a", vi.fn());
    controller.edit("a", "next message");
    post.resolve(accepted());
    await pending;
    expect(entry().text).toBe("next message");
    expect(entry().attachments).toEqual([]);
    expect(client.updateDraft).toHaveBeenCalledWith("a", { text: "next message", expected_revision: 3 });
  });
  it("unknown acceptance reconciles with read ONLY and never replays single-use grants", async () => {
    client.createRun.mockRejectedValueOnce(failure(0));
    client.findRunByIdempotency.mockResolvedValueOnce(accepted());
    const token = controller.mount("a");
    await controller.pick("a", token, "file");
    controller.edit("a", "parse");
    await controller.submit("a", vi.fn());
    expect(client.createRun).toHaveBeenCalledTimes(1);
    expect(client.findRunByIdempotency).toHaveBeenCalledWith("a", entry().submission!.key);
    expect(entry().submission?.status).toBe("accepted");
    expect(entry().submission?.userMessage?.payload["content"]).toContain("C:\\测量.vi");
  });
  it("null reconciliation keeps uncertain and blocks duplicate POST even after editing", async () => {
    client.createRun.mockRejectedValueOnce(failure(503));
    controller.edit("a", "parse");
    await controller.submit("a", vi.fn());
    const key = entry().submission!.key;
    expect(entry().submission?.status).toBe("uncertain");
    expect(entry().text).toBe("parse");
    controller.edit("a", "next");
    await controller.submit("a", vi.fn());
    await controller.reconcile("a");
    expect(client.createRun).toHaveBeenCalledTimes(1);
    expect(client.findRunByIdempotency).toHaveBeenLastCalledWith("a", key);
  });
  it("rejected POST preserves text, drops potentially consumed grants and has no automatic retry", async () => {
    client.createRun.mockRejectedValueOnce(failure(400));
    const token = controller.mount("a");
    await controller.pick("a", token, "file");
    controller.edit("a", "parse");
    await controller.submit("a", vi.fn());
    expect(entry().submission?.status).toBe("failed");
    expect(entry().text).toBe("parse");
    expect(entry().attachments).toEqual([]);
    expect(client.createRun).toHaveBeenCalledTimes(1);
    expect(client.findRunByIdempotency).not.toHaveBeenCalled();
  });
  it("late picker from an unmounted identity never adds a grant, including same-id remount", async () => {
    const picker = deferred<{ grant_id: string; display_name: string; kind: string }>();
    client.requestPicker.mockImplementationOnce(() => picker.promise);
    const oldToken = controller.mount("a");
    const pending = controller.pick("a", oldToken, "file");
    controller.leave("a", oldToken);
    controller.mount("a");
    controller.hydrate(conversation("b"));
    picker.resolve({ grant_id: "old", kind: "file", display_name: "old.vi" });
    await pending;
    expect(entry().attachments).toEqual([]);
    expect(entry("b").attachments).toEqual([]);
  });
  it("attachment mismatch preserves the exact draft and unconsumed grants without replay", async () => {
    client.createRun.mockRejectedValueOnce(new ApiError(409, { code: "attachment_path_mismatch",
      message: "正文目标不在附件中", retryable: false, request_id: null }));
    const token = controller.mount("a");
    await controller.pick("a", token, "folder");
    controller.edit("a", "D:\\source\\demo.vi，解析这个VI");
    await controller.submit("a", vi.fn());
    expect(entry().submission?.attachmentMismatch).toBe(true);
    expect(entry().text).toBe("D:\\source\\demo.vi，解析这个VI");
    expect(entry().attachments.map((chip) => chip.grant_id)).toEqual(["grant"]);
    expect(client.createRun).toHaveBeenCalledTimes(1);
    expect(client.findRunByIdempotency).not.toHaveBeenCalled();
  });
  it.each(["delete", "reset"] as const)("late PATCH, picker and POST cannot resurrect entry after %s", async (operation) => {
    const draft = deferred<{ revision: number; saved: boolean }>();
    const picker = deferred<{ grant_id: string; display_name: string; kind: string }>();
    const post = deferred<RunSubmissionDto>();
    client.updateDraft.mockImplementationOnce(() => draft.promise);
    client.requestPicker.mockImplementationOnce(() => picker.promise);
    client.createRun.mockImplementationOnce(() => post.promise);
    const token = controller.mount("a");
    controller.edit("a", "send");
    const saving = controller.flush("a");
    const onAccepted = vi.fn();
    const submitting = controller.submit("a", onAccepted);
    const picking = controller.pick("a", token, "file");
    if (operation === "delete") controller.dropConversation("a");
    else controller.reset();
    controller.leave("a", token);
    draft.resolve({ revision: 4, saved: true });
    picker.resolve({ grant_id: "late", display_name: "late.vi", kind: "file" });
    post.resolve(accepted());
    await Promise.all([saving, picking, submitting]);
    expect(useComposerStore.getState().entries["a"]).toBeUndefined();
    expect(useRunsStore.getState().activeByConversation["a"]).toBeUndefined();
    expect(onAccepted).not.toHaveBeenCalled();
  });
  it("deletion invalidates late read-only acceptance reconciliation even after same-id rehydrate", async () => {
    const lookup = deferred<RunSubmissionDto | null>();
    client.createRun.mockRejectedValueOnce(failure(0));
    client.findRunByIdempotency.mockImplementationOnce(() => lookup.promise);
    controller.edit("a", "send");
    const onAccepted = vi.fn();
    const submitting = controller.submit("a", onAccepted);
    await Promise.resolve();
    expect(client.findRunByIdempotency).toHaveBeenCalledTimes(1);
    controller.dropConversation("a");
    controller.hydrate(conversation("a", "new lifetime"));
    lookup.resolve(accepted());
    await submitting;
    expect(entry().text).toBe("new lifetime");
    expect(entry().submission).toBeNull();
    expect(onAccepted).not.toHaveBeenCalled();
    expect(useRunsStore.getState().activeByConversation["a"]).toBeUndefined();
  });

  it("clear-after-send draft uses serialized CAS and retains explicit 409 conflict", async () => {
    controller.edit("a", "send me");
    await controller.flush("a");
    client.updateDraft.mockRejectedValueOnce(failure(409));
    await controller.submit("a", vi.fn());
    await controller.flush("a");
    expect(entry().submission?.status).toBe("accepted");
    expect(entry().conflict).toBe(true);
    expect(entry().baseline.text).toBe("send me");
  });
});


describe("ordinary cancellation ownership and GET reconciliation", () => {
  const snapshot = (status = "running", sequence = 2): RunDetailDto => ({
    ...accepted(), status, last_sequence: sequence, high_water: sequence,
    projection: { ...initialProjection(), status, terminal: ["canceled", "completed", "failed", "interrupted"].includes(status),
      last_sequence: sequence },
  });
  const cancellation = () => entry().cancellations["run-a"]!;
  beforeEach(() => { useRunsStore.getState().beginTail("a", "run-a", { ...initialProjection(), status: "running", last_sequence: 1 }); });

  it.each(["canceling", "canceled", "already_terminal"])("GET distinguishes %s from an actual completed terminal", async (status) => {
    client.cancelRun.mockResolvedValue({ status });
    client.getRun.mockResolvedValue(snapshot("completed"));
    await controller.requestCancel("a", "run-a");
    expect(cancellation()).toMatchObject({ status: "resolved", message: "运行已完成。", checking: false });
    expect(useRunsStore.getState().tails["run-a"]?.projection.status).toBe("completed");
    await controller.requestCancel("a", "run-a");
    expect(client.cancelRun).toHaveBeenCalledTimes(1);
    expect(client.getRun).toHaveBeenCalledTimes(1);
  });

  it.each(["canceled", "failed", "interrupted"])("only validated GET reports the %s terminal", async (status) => {
    client.getRun.mockResolvedValue(snapshot(status));
    await controller.requestCancel("a", "run-a");
    expect(cancellation().status).toBe("resolved");
    expect(useRunsStore.getState().tails["run-a"]?.projection).toMatchObject({ status, terminal: true });
  });

  it("keeps 503 unknown after an active GET and query failure, with stable text and no POST replay after remount", async () => {
    client.cancelRun.mockRejectedValue(failure(503)); client.getRun.mockResolvedValue(snapshot());
    const token = controller.mount("a");
    await controller.requestCancel("a", "run-a");
    expect(cancellation().status).toBe("uncertain");
    const first = cancellation().message;
    await controller.checkCancellation("a", "run-a"); expect(cancellation().message).toBe(first);
    client.getRun.mockRejectedValue(failure(503));
    await controller.checkCancellation("a", "run-a");
    expect(cancellation().message).toContain("状态查询失败");
    const failed = cancellation().message;
    await controller.checkCancellation("a", "run-a"); expect(cancellation().message).toBe(failed);
    controller.leave("a", token); controller.mount("a");
    await controller.requestCancel("a", "run-a"); expect(client.cancelRun).toHaveBeenCalledTimes(1);
    expect(useRunsStore.getState().tails["run-a"]?.projection).toMatchObject({ terminal: false, cancel_requested: false });
  });

  it("retains definite 409 rejection and never replays", async () => {
    client.cancelRun.mockRejectedValue(failure(409)); client.getRun.mockResolvedValue(snapshot());
    await controller.requestCancel("a", "run-a");
    expect(cancellation()).toMatchObject({ status: "failed", checking: false });
    expect(cancellation().message).toContain("取消请求失败");
    await controller.requestCancel("a", "run-a"); expect(client.cancelRun).toHaveBeenCalledTimes(1);
  });

  it("accepts a GET cancel_requested fact without inventing terminal completion", async () => {
    client.cancelRun.mockRejectedValue(failure(503));
    const detail = snapshot(); detail.projection = { ...detail.projection, cancel_requested: true };
    client.getRun.mockResolvedValue(detail);
    await controller.requestCancel("a", "run-a");
    expect(cancellation()).toMatchObject({ status: "accepted", message: "取消已请求，正在等待生效。" });
    expect(useRunsStore.getState().tails["run-a"]?.projection.terminal).toBe(false);
  });

  it("does not treat an outer completed status ahead of the projection as cancellation success", async () => {
    client.cancelRun.mockRejectedValue(failure(503)); client.getRun.mockResolvedValue({ ...snapshot(), status: "completed" });
    await controller.requestCancel("a", "run-a");
    expect(cancellation().status).toBe("uncertain");
    expect(useRunsStore.getState().tails["run-a"]?.projection.terminal).toBe(false);
  });

  it("keeps a newer SSE completed terminal over a late running GET", async () => {
    const get = deferred<RunDetailDto>(); client.getRun.mockReturnValue(get.promise);
    const pending = controller.requestCancel("a", "run-a"); await Promise.resolve();
    useRunsStore.getState().replaceProjection("run-a", snapshot("completed", 3).projection as ReturnType<typeof initialProjection>);
    get.resolve(snapshot("running", 2)); await pending;
    expect(cancellation().message).toBe("运行已完成。");
    expect(useRunsStore.getState().tails["run-a"]?.projection.status).toBe("completed");
  });

  it.each(["identity", "watermark", "projection"])("rejects a bad %s GET without changing the running projection", async (kind) => {
    const bad = snapshot();
    if (kind === "identity") bad.request_id = "foreign";
    if (kind === "watermark") bad.high_water = 3;
    if (kind === "projection") bad.projection = { ...bad.projection, terminal: true };
    client.cancelRun.mockRejectedValue(failure(503)); client.getRun.mockResolvedValue(bad);
    await controller.requestCancel("a", "run-a");
    expect(cancellation().status).toBe("uncertain");
    expect(cancellation().message).toContain("状态查询失败");
    expect(useRunsStore.getState().tails["run-a"]?.projection).toMatchObject({ last_sequence: 1, terminal: false });
  });

  it("deduplicates synchronous POST clicks and pending GET checks", async () => {
    const post = deferred<{ status: string }>(); const get = deferred<RunDetailDto>();
    client.cancelRun.mockReturnValue(post.promise); client.getRun.mockReturnValue(get.promise);
    const pending = controller.requestCancel("a", "run-a");
    await controller.requestCancel("a", "run-a"); expect(client.cancelRun).toHaveBeenCalledTimes(1);
    post.resolve({ status: "canceling" }); await Promise.resolve(); await Promise.resolve();
    await controller.checkCancellation("a", "run-a"); expect(client.getRun).toHaveBeenCalledTimes(1);
    get.resolve(snapshot()); await pending;
  });

  it.each(["reset", "drop"])("ignores old GET work after %s and hydration of the same identity", async (action) => {
    const get = deferred<RunDetailDto>(); client.getRun.mockReturnValue(get.promise);
    const old = controller.requestCancel("a", "run-a"); await Promise.resolve();
    if (action === "reset") controller.reset(); else controller.dropConversation("a");
    controller.hydrate(conversation());
    get.resolve(snapshot("canceled")); await old;
    expect(entry().cancellations).toEqual({});
    expect(useRunsStore.getState().tails["run-a"]?.projection.terminal).toBe(false);
  });

  it("keeps late old-run feedback separate from a new pending run and an ABA return", async () => {
    const oldGet = deferred<RunDetailDto>(); const newPost = deferred<{ status: string }>();
    client.getRun.mockReturnValueOnce(oldGet.promise);
    const old = controller.requestCancel("a", "run-a"); await Promise.resolve();
    useRunsStore.getState().beginTail("a", "new-run");
    client.cancelRun.mockReturnValueOnce(newPost.promise);
    const next = controller.requestCancel("a", "new-run");
    oldGet.resolve(snapshot("canceled")); await old;
    expect(entry().cancellations["new-run"]?.status).toBe("submitting");
    await controller.requestCancel("a", "run-a"); expect(client.cancelRun).toHaveBeenCalledTimes(2);
    newPost.resolve({ status: "canceling" }); client.getRun.mockResolvedValue({ ...snapshot(), request_id: "new-run" }); await next;
  });

  it("does not apply a GET across a recreated tail generation or leave its query busy", async () => {
    const get = deferred<RunDetailDto>(); client.getRun.mockReturnValue(get.promise);
    const pending = controller.requestCancel("a", "run-a"); await Promise.resolve();
    useRunsStore.setState({ tails: {}, activeByConversation: {} }); useRunsStore.getState().beginTail("a", "run-a");
    get.resolve(snapshot("canceled")); await pending;
    expect(useRunsStore.getState().tails["run-a"]?.projection.terminal).toBe(false);
    expect(cancellation().checking).toBe(false);
  });


  it("uses an actual projection canceling status with a false cancel flag as pending", async () => {
    client.cancelRun.mockRejectedValue(failure(503)); client.getRun.mockResolvedValue(snapshot("canceling"));
    await controller.requestCancel("a", "run-a");
    expect(cancellation()).toMatchObject({ status: "accepted", message: "取消已请求，正在等待生效。" });
    expect(useRunsStore.getState().tails["run-a"]?.projection.terminal).toBe(false);
  });

  it("keeps authoritative completed feedback when a concurrent GET rejects", async () => {
    let reject!: (error: unknown) => void;
    client.getRun.mockReturnValue(new Promise((_resolve, fail) => { reject = fail; }));
    const pending = controller.requestCancel("a", "run-a"); await Promise.resolve();
    useRunsStore.getState().replaceProjection("run-a", snapshot("completed", 3).projection as ReturnType<typeof initialProjection>);
    reject(failure(503)); await pending;
    expect(cancellation()).toMatchObject({ status: "resolved", message: "运行已完成。", checking: false });
  });

  it.each(["reset", "drop", "generation"])("does not accept an old POST response across %s", async (action) => {
    const post = deferred<{ status: string }>(); client.cancelRun.mockReturnValue(post.promise);
    const pending = controller.requestCancel("a", "run-a");
    if (action === "generation") {
      useRunsStore.setState({ tails: {}, activeByConversation: {} }); useRunsStore.getState().beginTail("a", "run-a");
    } else {
      if (action === "reset") controller.reset(); else controller.dropConversation("a");
      controller.hydrate(conversation());
    }
    post.resolve({ status: "canceled" }); await pending;
    expect(client.getRun).not.toHaveBeenCalled();
    expect(useRunsStore.getState().tails["run-a"]?.projection.terminal).toBe(false);
    if (action === "generation") expect(cancellation().status).toBe("uncertain");
    else expect(entry().cancellations).toEqual({});
  });
});
