import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../../src/transport/client";
import { ApiError, setTokenSource } from "../../src/transport/http";
import { initialProjection, useRunsStore } from "../../src/stores/runs";
import { ComposerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { chatSnapshot, agentSnapshot, SKILLS, SETTINGS_CATALOG } from "./msw";

afterEach(() => { vi.unstubAllGlobals(); setTokenSource(() => null); });

const summary = { id: "a", title: "A", created_at: "", updated_at: "", revision: 1, deleted: false, has_pending_approval: false };
const detail = { ...summary, draft_text: "", agent_mode: "auto" as const, vi_permission_mode: "ask" as const };
const message = { id: "m", conversation_id: "a", request_id: "r", ordinal: 1, role: "user", kind: "text", payload_version: 1, payload: { content: "hello", legacy: { anything: [null, 1] } } };
const submission = () => ({ request_id: "r", conversation_id: "a", status: "preparing", phase: "", idempotency_key: "k",
  request_digest: "digest", config_summary: { extensible: true }, last_sequence: 1,
  projection: { ...initialProjection(), last_sequence: 1 }, created_at: "", updated_at: "", user_message: message });
const artifact = { artifact_id: "f", request_id: "r", target: "python", kind: "source", display_name: "source", revision: 0, updated_at: "" };
const picker = { grant_id: "g", kind: "file", display_name: "example.vi" };
const json = (value: unknown, status = 200): Response => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
const mock = (value: unknown, status = 200) => {
  const fetcher = vi.fn().mockImplementation(async () => json(value, status));
  vi.stubGlobal("fetch", fetcher);
  return fetcher;
};
const cases: [string, () => Promise<unknown>, unknown][] = [
  ["exchange", () => api.exchange({ nonce: "fake" }), { token: "fake", launch_session: "s", api_schema_version: 1, event_schema_version: 1, db_schema_version: 2 }],
  ["capabilities", () => api.capabilities(), { api_schema_version: 1, event_schema_version: 1, db_schema_version: 1, features: { future: false } }],
  ["conversation list", () => api.listConversations(), { items: [summary], next_cursor: null }],
  ["create summary", () => api.createConversation({}), summary],
  ["rename summary", () => api.renameConversation("a", { title: "A", expected_revision: 1 }), summary],
  ["detail", () => api.getConversation("a"), detail],
  ["delete", () => api.deleteConversation("a", 1), { deleted: true }],
  ["messages", () => api.listMessages("a"), { items: [message], next_before_ordinal: null }],
  ["draft", () => api.updateDraft("a", { text: "", expected_revision: 1 }), { saved: true, revision: 2 }],
  ["policy", () => api.updatePolicy("a", { expected_revision: 1 }), { revision: 2, agent_mode: "plan", vi_permission_mode: "ask" }],
  ["picker", () => api.requestPicker({ kind: "file", conversation_id: "a", purpose: "composer-attachment" }), picker],
  ["grant", () => api.redeemGrant("g", { conversation_id: "a", purpose: "composer-attachment" }), { ...picker, canonical_path: "C:/example.vi" }],
  ["submission", () => api.createRun("a", { message: "hello", idempotency_key: "k" }), submission()],
  ["lookup", () => api.findRunByIdempotency("a", "k"), submission()],
  ["run", () => api.getRun("a", "r"), { ...submission(), high_water: 1 }],
  ["cancel", () => api.cancelRun("a", "r"), { status: "canceling" }],
  ["force challenge", () => api.forceChallenge("a", "r"), { challenge_id: "c", issued_at: "", impact: "fake" }],
  ["force cancel", () => api.forceCancel("a", "r", { challenge_id: "c", confirmed: true }), { accepted: false }],
  ["approvals", () => api.listApprovals("a", "r"), { items: [{ approval_id: "p", conversation_id: "a", request_id: "r", kind: "read", tool_name: "inspect_vi", summary: {}, created_at: "", state: "pending" }] }],
  ["decision", () => api.decideApproval("p", { conversation_id: "a", request_id: "r", decision: "denied" }), { approval_id: "p", state: "denied" }],
  ["artifacts", () => api.listArtifacts("a", "r"), { items: [artifact] }],
  ["artifact", () => api.getArtifact("f", { conversation_id: "a", request_id: "r" }), artifact],
  ["preview", () => api.previewArtifact("f", { conversation_id: "a", request_id: "r" }), { artifact_id: "f", display_name: "source", text: "", truncated: false, size_bytes: 0, revision: 0 }],
  ["reveal", () => api.revealArtifact("f", { conversation_id: "a", request_id: "r" }), { artifact_id: "f", revealed: true }],
  ["skills", () => api.listSkills(), SKILLS],
  ["chat", () => api.getSettings("chat"), chatSnapshot()],
  ["agent", () => api.getAgentSettings(), agentSnapshot()],
  ["update agent", () => api.updateAgentSettings({ expected_revision: 0, fields: {} }), agentSnapshot()],
  ["conversion", () => api.getSettings("conversion"), { ...chatSnapshot(), scope: "conversion", fields: {}, catalog: null }],
  ["update settings", () => api.updateSettings("chat", { expected_revision: 0, fields: {} }), chatSnapshot()],
  ["discovery", () => api.discoverModels(1), { revision: 1, models: SETTINGS_CATALOG.models, source: "catalog", notice: "" }],
  ["shutdown", () => api.shutdown({}), { shutdown: false, canceled: [], stuck: ["r"] }],
];

describe("HTTP response boundary", () => {
  it.each(["{", "", "null", "[]", '{"features":{}}',
    '{"api_schema_version":2,"event_schema_version":1,"db_schema_version":2,"features":{}}',
    '{"api_schema_version":1,"event_schema_version":1,"db_schema_version":2,"features":{"force_cancel":"false"}}',
  ])("rejects malformed or incompatible capabilities: %s", async (body) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body, { headers: { "Content-Type": "application/json" } })));
    await expect(api.capabilities()).rejects.toMatchObject({ code: "protocol_error", retryable: false, status: 200 });
  });

  it("does not treat an unexpected 204 as a run lookup result", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
    await expect(api.findRunByIdempotency("a", "key")).rejects.toMatchObject({ code: "protocol_error", status: 204 });
  });

  it.each(["already_terminal", "canceled", "canceling"])("accepts the separate cancel response domain: %s", async (status) => {
    mock({ status });
    await expect(api.cancelRun("a", "r")).resolves.toEqual({ status });
  });

  it("rejects a run state that is not a cancel response", async () => {
    mock({ status: "queued" });
    await expect(api.cancelRun("a", "r")).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("rejects obsolete guessed challenge and shutdown shapes", async () => {
    mock({ challenge_id: "c", issued_at: "", impact: ["fake"] });
    await expect(api.forceChallenge("a", "r")).rejects.toMatchObject({ code: "protocol_error" });
    mock({ shutdown: true, canceled: 0, stuck: 1 });
    await expect(api.shutdown({})).rejects.toMatchObject({ code: "protocol_error" });
    mock({ shutdown: true, canceled: [], stuck: [123] });
    await expect(api.shutdown({})).rejects.toMatchObject({ code: "protocol_error" });
  });

  it.each(cases)("accepts the real %s shape and additive fields", async (_name, call, value) => {
    const extended = { ...value as object, future_metadata: { note: "additive" } };
    mock(extended);
    await expect(call()).resolves.toEqual(extended);
  });

  it.each(cases)("rejects invalid %s responses without retry", async (_name, call) => {
    const fetcher = mock({});
    await expect(call()).rejects.toMatchObject({ code: "protocol_error", retryable: false });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each([0, -1, 1.1, Number.MAX_SAFE_INTEGER + 1, "2"])("rejects invalid DB information %s", async (version) => {
    mock({ api_schema_version: 1, event_schema_version: 1, db_schema_version: version, features: {} });
    await expect(api.capabilities()).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("rejects an unsupported event schema before saving a bearer", async () => {
    mock({ token: "private-token", launch_session: "s", api_schema_version: 1, event_schema_version: 2, db_schema_version: 2 });
    await expect(api.exchange({ nonce: "fake" })).rejects.toMatchObject({ code: "protocol_error", body: { request_id: null } });
  });

  it.each([
    { last_sequence: -1 }, { last_sequence: 1.1 }, { last_sequence: Number.MAX_SAFE_INTEGER + 1 },
    { high_water: 2 }, { projection: {} }, { projection: { ...initialProjection(), last_sequence: 2 } },
    { projection: { ...initialProjection(), last_sequence: 1, terminal: true } },
    { projection: { ...initialProjection(), last_sequence: 1, tools: [{ tool_call_id: "t", tool_name: "read", status: "completed", ok: "true" }] } },
    { request_id: "other" }, { conversation_id: "other" }, { status: "unknown" },
  ])("rejects malformed or foreign run snapshots: %j", async (change) => {
    mock({ ...submission(), high_water: 1, ...change });
    await expect(api.getRun("a", "r")).rejects.toMatchObject({ code: "protocol_error" });
  });

  it.each([undefined, null, ""])("accepts a server-generated idempotency key when input is %s", async (key) => {
    mock({ ...submission(), idempotency_key: "server-generated" }, 201);
    await expect(api.createRun("a", { message: "hello", idempotency_key: key })).resolves.toMatchObject({ idempotency_key: "server-generated" });
  });

  it("keeps null lookup distinct from an empty response", async () => {
    mock(null);
    await expect(api.findRunByIdempotency("a", "k")).resolves.toBeNull();
    await expect(api.createRun("a", { message: "hello" })).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("allows pre-event empty projection and absent historical user_message", async () => {
    const legacy: Partial<ReturnType<typeof submission>> = submission();
    delete legacy.user_message;
    mock({ ...legacy, last_sequence: 0, projection: {} });
    await expect(api.findRunByIdempotency("a", "k")).resolves.toMatchObject({ projection: {} });
    mock({ ...submission(), user_message: null });
    await expect(api.findRunByIdempotency("a", "k")).resolves.toMatchObject({ user_message: null });
  });

  it.each([{ idempotency_key: "other" }, { conversation_id: "other" }, { user_message: { ...message, request_id: "other" } }])("rejects a foreign acceptance: %j", async (change) => {
    mock({ ...submission(), ...change }, 201);
    await expect(api.createRun("a", { message: "hello", idempotency_key: "k" })).rejects.toMatchObject({ code: "protocol_error", status: 201 });
    await expect(api.findRunByIdempotency("a", "k")).rejects.toMatchObject({ code: "protocol_error" });
  });

  it.each([
    [() => api.listMessages("a"), { items: [{ ...message, ordinal: "1" }] }],
    [() => api.listMessages("a"), { items: [message], next_before_ordinal: -1 }],
    [() => api.listMessages("a"), { items: [message, { ...message, conversation_id: "b" }] }],
    [() => api.getSettings("agent"), chatSnapshot()],
    [() => api.getSettings("chat"), { ...chatSnapshot(), fields: { ...chatSnapshot().fields, thinking_enabled: "false" } }],
    [() => api.getAgentSettings(), { ...agentSnapshot(), fields: { ...agentSnapshot().fields, max_tool_calls: 0 } }],
    [() => api.getSettings("chat"), { ...chatSnapshot(), catalog: { ...SETTINGS_CATALOG, models: [{}] } }],
    [() => api.getArtifact("f", { conversation_id: "a", request_id: "r" }), { ...artifact, request_id: "b" }],
    [() => api.previewArtifact("f", { conversation_id: "a", request_id: "r" }), { artifact_id: "f", display_name: "", text: "", truncated: "false", size_bytes: 0, revision: 0 }],
  ] as [() => Promise<unknown>, unknown][])("rejects invalid nested fields and scope", async (call, body) => {
    mock(body);
    await expect(call()).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("only permits 204 for explicit void endpoints", async () => {
    vi.stubGlobal("fetch", vi.fn().mockImplementation(async () => new Response(null, { status: 204 })));
    await expect(api.setSettingsSecret("chat", { value: "fake", expected_revision: 0 })).resolves.toBeUndefined();
    await expect(api.clearSettingsSecret("chat", undefined, 0)).resolves.toBeUndefined();
    mock({});
    await expect(api.clearSettingsSecret("chat", undefined, 0)).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("preserves valid HTTP errors while hiding invalid error bodies", async () => {
    const body = { code: "stale_revision", message: "conflict", retryable: false, request_id: "r" };
    mock({ error: { ...body, details: "private-extra" } }, 409);
    await expect(api.capabilities()).rejects.toEqual(new ApiError(409, body));
    mock({ error: { ...body, retryable: "false", message: "private-token" } }, 500);
    const error: unknown = await api.capabilities().catch((value: unknown) => value);
    expect(error).toMatchObject({ code: "protocol_error", status: 500, retryable: false });
    expect(JSON.stringify(error)).not.toContain("private-token");
  });

  it("rejects an HTML success response", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("<html>private</html>", { headers: { "Content-Type": "text/html" } })));
    await expect(api.capabilities()).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("preserves aborts and classifies body-read failures without retry", async () => {
    const abort = new DOMException("stopped", "AbortError");
    const fetcher = vi.fn().mockRejectedValueOnce(abort).mockRejectedValueOnce(new Error("private"));
    const interrupted = json({});
    vi.spyOn(interrupted, "text").mockRejectedValueOnce(abort).mockRejectedValueOnce(new Error("private"));
    fetcher.mockResolvedValue(interrupted);
    vi.stubGlobal("fetch", fetcher);
    await expect(api.capabilities()).rejects.toBe(abort);
    await expect(api.capabilities()).rejects.toMatchObject({ code: "network_error", status: 0 });
    await expect(api.capabilities()).rejects.toBe(abort);
    await expect(api.capabilities()).rejects.toMatchObject({ code: "protocol_error", status: 200 });
    expect(fetcher).toHaveBeenCalledTimes(4);
  });

  it("preserves bearer/header/encoding and sends each request once", async () => {
    setTokenSource(() => "memory-only");
    const fetcher = mock({ ...detail, id: "a /?" });
    await api.getConversation("a /?");
    expect(fetcher).toHaveBeenCalledWith("/api/v1/conversations/a%20%2F%3F", expect.objectContaining({ headers: { Origin: window.location.origin, Authorization: "Bearer memory-only" }, cache: "no-store" }));
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("applies only documented omitted defaults and rejects supplied null/wrong types", async () => {
    mock({ id: "a", title: "A", created_at: "", updated_at: "", revision: 1 });
    await expect(api.createConversation({})).resolves.toMatchObject({ deleted: false, has_pending_approval: false });
    const catalog = structuredClone(SETTINGS_CATALOG);
    const first = catalog.models[0]!;
    const { capabilities_known, ...withoutDefault } = first;
    expect(capabilities_known).toBe(true);
    mock({ ...chatSnapshot(), catalog: { ...catalog, models: [withoutDefault] } });
    await expect(api.getSettings("chat")).resolves.toMatchObject({ catalog: { models: [{ capabilities_known: true }] } });
    mock({ ...summary, deleted: null });
    await expect(api.createConversation({})).rejects.toMatchObject({ code: "protocol_error" });
    mock({ ...summary, has_pending_approval: "false" });
    await expect(api.createConversation({})).rejects.toMatchObject({ code: "protocol_error" });
  });

  it("projects compatible HTTP snapshot extensions and nullable tool fields for the existing store", async () => {
    const payload = { ...submission(), high_water: 1, projection: { ...initialProjection(), last_sequence: 1,
      future: { unknown: true }, tools: [{ tool_call_id: "t", tool_name: "read", status: "started", phase: null, ok: null, error: null, future: true }] } };
    mock(payload);
    const result = await api.getRun("a", "r");
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    useRunsStore.getState().beginTail("a", "r");
    expect(useRunsStore.getState().applySnapshot("a", "r", result.projection, result.high_water)).toBe("applied");
    expect(useRunsStore.getState().tails["r"]?.projection.tools).toEqual([{ tool_call_id: "t", tool_name: "read", status: "started" }]);
    expect(payload.projection.tools[0]?.phase).toBeNull();
    expect(payload.projection.future).toEqual({ unknown: true });
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
  });
});

describe("protocol failures after a grant-bearing POST", () => {
  it("does not apply a late reconciliation after controller reset", async () => {
    const controller = new ComposerController(api);
    controller.reset();
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    controller.hydrate(detail);
    controller.edit("a", "hello");
    let key = "";
    let resolveLookup!: (response: Response) => void;
    let lookupStarted!: () => void;
    const started = new Promise<void>((resolve) => { lookupStarted = resolve; });
    const fetcher = vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method === "POST") {
        key = (JSON.parse(String(init.body)) as { idempotency_key: string }).idempotency_key;
        return json({}, 201);
      }
      lookupStarted();
      return new Promise<Response>((resolve) => { resolveLookup = resolve; });
    });
    vi.stubGlobal("fetch", fetcher);
    const accepted = vi.fn();
    const pending = controller.submit("a", accepted);
    await started;
    controller.reset();
    resolveLookup(json({ ...submission(), idempotency_key: key }));
    await pending;
    expect(accepted).not.toHaveBeenCalled();
    expect(useComposerStore.getState().entries).toEqual({});
    expect(useRunsStore.getState().tails).toEqual({});
    expect(fetcher.mock.calls.map(([, init]) => init.method)).toEqual(["POST", "GET"]);
  });

  it.each(["accepted", "null", "malformed"])("reconciles %s by GET without replaying the POST", async (outcome) => {
    const controller = new ComposerController(api);
    controller.reset();
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    controller.hydrate(detail);
    controller.edit("a", "hello");
    let key = "";
    const fetcher = vi.fn(async (url: string, init: RequestInit) => {
      if (init.method === "POST") {
        const body = JSON.parse(String(init.body)) as { idempotency_key: string; attachment_grant_ids: string[] };
        key = body.idempotency_key;
        expect(body.attachment_grant_ids).toEqual(["g"]);
        return new Response("broken", { status: 201, headers: { "Content-Type": "application/json" } });
      }
      if (init.method === "PATCH") return json({ revision: 2, saved: true });
      expect(url).toContain("/runs/by-idempotency-key?idempotency_key=");
      return json(outcome === "accepted" ? { ...submission(), idempotency_key: key } : outcome === "null" ? null : {});
    });
    vi.stubGlobal("fetch", fetcher);
    const current = useComposerStore.getState().entries["a"]!;
    useComposerStore.setState({ entries: { a: { ...current, attachments: [picker] } } });
    const onAccepted = vi.fn();
    try {
      await controller.submit("a", onAccepted);
      const entry = useComposerStore.getState().entries["a"]!;
      expect(entry.submission?.status).toBe(outcome === "accepted" ? "accepted" : "uncertain");
      expect(entry.text).toBe(outcome === "accepted" ? "" : "hello");
      expect(entry.attachments).toEqual(outcome === "accepted" ? [] : [picker]);
      expect(onAccepted).toHaveBeenCalledTimes(outcome === "accepted" ? 1 : 0);
      if (outcome !== "accepted") await controller.submit("a", onAccepted);
      expect(fetcher.mock.calls.filter(([, init]) => init.method === "POST")).toHaveLength(1);
      expect(fetcher.mock.calls.filter(([, init]) => init.method === "GET")).toHaveLength(1);
    } finally { await controller.flush("a"); controller.reset(); }
  });
});
