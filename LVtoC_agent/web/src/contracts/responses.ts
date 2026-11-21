/** HTTP v1 response decoders. Extra fields are additive; known fields never coerce. */
import type * as Api from "./api";
import { isSequence, isTerminalRunStatus } from "./events";

type Check = (value: unknown) => boolean;
export interface ResponseDecoder<T> {
  readonly empty?: boolean;
  decode: (value: unknown) => T;
}
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const string: Check = (value) => typeof value === "string";
const boolean: Check = (value) => typeof value === "boolean";
const positive: Check = (value) => isSequence(value) && value > 0;
const literal = (...values: unknown[]): Check => (value) => values.includes(value);
const optional = (check: Check): Check => (value) => value === undefined || check(value);
const nullable = (check: Check): Check => (value) => value === null || check(value);
const array = (check: Check): Check => (value) => Array.isArray(value) && value.every(check);
const dictionary = (check: Check): Check => (value) => record(value) && Object.values(value).every(check);
const shape = (fields: Record<string, Check>): Check => (value) => record(value) &&
  Object.entries(fields).every(([key, check]) => check(value[key]));
const strings = array(string);
const storagePolicy = shape(Object.fromEntries([
  "cache_max_bytes", "cache_max_files", "cache_max_units", "cache_ttl_seconds", "workspace_max_bytes",
  "workspace_max_files", "active_max_bytes", "active_max_units", "orphan_grace_seconds", "sweep_max_units", "sweep_max_seconds", "sweep_max_files",
].map((key) => [key, positive])));
const storageGroup = shape({ units: isSequence, bytes: isSequence, files: isSequence });
const storageGroups = shape(Object.fromEntries(["active", "cache", "retained", "orphan", "deleting"].map((key) => [key, storageGroup])));
const stageChoiceShape = shape({ ticket: string, stage: literal("semantic", "codegen", "review"), recipe: string,
  status: literal("waiting", "queued", "executing", "recovered", "rejected", "expired", "cancelled", "unavailable"),
  can_submit: boolean, reason: string, effects_applied: boolean, published: literal(false) });
const stageChoice: Check = (value) => stageChoiceShape(value) && record(value) &&
  value.can_submit === (value.status === "waiting");
const stageChoices: Check = (value) => shape({ conversation_id: string, request_id: string,
  items: array(stageChoice), wait_seconds: (seconds) => typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0 })(value) &&
  record(value) && Array.isArray(value.items) && value.items.length <= 32 &&
  new Set(value.items.map((item: Api.StageChoiceDto) => item.ticket)).size === value.items.length;
const maybeString = optional(nullable(string));
const mode = literal("auto", "plan", "edit", "manual");
const permission = literal("ask", "auto", "full");
const status = literal("preparing", "queued", "running", "awaiting_approval", "canceling", "canceled", "completed", "failed", "interrupted");
const protocol = literal("openai", "anthropic");
const effort = literal("off", "low", "medium", "high", "xhigh", "max");
const provider = literal("GLM", "GPT", "DeepSeek", "Custom");

function decoder<T>(check: Check, normalize: (value: unknown) => unknown = (value) => value): ResponseDecoder<T> {
  return { decode(value) {
    if (!check(value)) throw new Error("Invalid response contract");
    return normalize(value) as T;
  } };
}

/** Bind response identity to the request, after structural validation. */
export function matching<T>(base: ResponseDecoder<T>, check: (value: T) => boolean): ResponseDecoder<T> {
  return { decode(value) {
    const result = base.decode(value);
    if (!check(result)) throw new Error("Mismatched response identity");
    return result;
  } };
}

const versions = { api_schema_version: literal(1), event_schema_version: literal(1), db_schema_version: positive };
const activeRun = shape({ request_id: string, status, phase: string, last_sequence: isSequence });
const summaryFields = { id: string, title: string, created_at: string, updated_at: string,
  revision: isSequence, deleted: optional(boolean), active_run: optional(nullable(activeRun)), has_pending_approval: optional(boolean) };
const summary = shape(summaryFields);
const quote = shape({ source_message_id: string, role: literal("user", "assistant"), content: string, truncated: boolean });
const detail = shape({ ...summaryFields, project_id: optional(nullable(string)), draft_text: string, draft_quote: optional(nullable(quote)), agent_mode: mode, vi_permission_mode: permission });
// Message bodies and config_summary are versioned, deliberately open legacy dictionaries.
const message = shape({ id: string, conversation_id: string, ordinal: isSequence, request_id: string,
  role: string, kind: string, payload_version: positive, payload: record });
const toolFields = { tool_call_id: string, tool_name: string, status: literal("started", "progress", "completed", "failed"),
  phase: maybeString, ok: optional(nullable(boolean)), error: maybeString };
const tool = shape(toolFields);
const projectionFields = { status, phase: string, error: string, text: string, reasoning: string,
  progress: optional(strings),
  tools: array(tool), pending_approval: nullable(string), attachments: strings, artifact_ids: strings,
  cancel_requested: boolean, force_cancel_requested: boolean, terminal: boolean, last_sequence: isSequence };
const projectionShape = shape(projectionFields);
const projection: Check = (value) => record(value) && projectionShape(value) &&
  value["terminal"] === isTerminalRunStatus(String(value["status"]));
const runShape = shape({ request_id: string, conversation_id: string, status, phase: string,
  idempotency_key: string, request_digest: string, config_summary: record, last_sequence: isSequence,
  projection: record, created_at: string, updated_at: string, terminal_at: maybeString });
const run: Check = (value) => {
  if (!record(value) || !runShape(value)) return false;
  const state = value["projection"];
  if (!record(state)) return false;
  if (value["last_sequence"] === 0 && Object.keys(state).length === 0) return !isTerminalRunStatus(String(value["status"]));
  // Run status/phase can advance independently of projection between durable events.
  return projection(state) && state["last_sequence"] === value["last_sequence"];
};
const submission: Check = (value) => {
  if (!record(value) || !run(value) || !optional(nullable(message))(value["user_message"])) return false;
  const user = value["user_message"];
  return user == null || (record(user) && user["conversation_id"] === value["conversation_id"] &&
    user["request_id"] === value["request_id"] && user["role"] === "user");
};
const artifact = shape({ artifact_id: string, request_id: string, target: string, kind: string,
  display_name: string, revision: isSequence, updated_at: string,
  storage_state: optional(literal("legacy", "active", "cache", "retained", "orphan", "expired")) });
const preview = shape({ artifact_id: string, display_name: string, text: string, truncated: boolean,
  size_bytes: isSequence, revision: isSequence });
const diagnosticId: Check = (value) => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
const diagnosticNode = shape({ id: diagnosticId, label: string, root: boolean, requires: array(diagnosticId) });
const diagnosticUnit = shape({ id: diagnosticId, label: string, target: literal("python", "c"),
  status: literal("pending", "published", "blocked", "export_failed"), reasons: strings, reasons_truncated: boolean,
  nodes: array(diagnosticNode), total_nodes: isSequence, total_edges: isSequence, dependencies_truncated: boolean });
const runtimeDependency = shape({ basis: literal("observed_execution_plan"), origin: literal("declared", "legacy_dependency", "legacy_guide"),
  verification: literal("unverified"), observation_count: positive, nodes: array(diagnosticNode), total_nodes: isSequence,
  total_edges: isSequence, dependencies_truncated: boolean, cyclic: boolean,
  frontier: array(shape({ node_id: diagnosticId, label: string, reason: string })), total_frontier: isSequence, frontier_truncated: boolean });
const assessmentHistory = shape({ basis: literal("persisted_assessment"), current_qualification: (value) => value === false,
  revision: isSequence, target: literal("python", "c"), label: string,
  status: literal("allowed", "blocked", "failed", "canceled", "not_requested"), reasons: strings, reasons_truncated: boolean });
const producerStatus = literal("success", "failed", "degraded", "cancelled", "not_implemented");
const runtimeConversion = shape({ basis: literal("observed_producer"), current_qualification: (value) => value === false,
  label: string, source_kind: literal("single", "list", "directory"), source_count: positive, scope_cancelled: boolean,
  targets: array(shape({ target: literal("python", "c"), status: literal("success", "failed", "degraded", "cancelled", "not_implemented", "unknown"),
    checks: array(shape({ kind: literal("syntax", "execute", "compile", "equivalence"), state: literal("passed", "failed", "not_run", "not_implemented") })) })),
  stages: array(shape({ stage: literal("extract", "semantic", "codegen", "optimize", "review", "golden"), status: producerStatus, attempts: isSequence })),
  total_stages: isSequence, stages_truncated: boolean });
const diagnosticsShape = shape({ conversation_id: string, request_id: string,
  availability: literal("available", "unavailable"), observed_at: string, run_status: string,
  dependency_basis: literal("declared_bundle_manifest", "unavailable"), units: array(diagnosticUnit),
  total_units: isSequence, units_truncated: boolean, runtime_dependency: optional(nullable(runtimeDependency)),
  runtime_conversion: optional(nullable(runtimeConversion)),
  assessment_history: optional(array(assessmentHistory)), total_assessments: optional(isSequence),
  assessment_history_truncated: optional(boolean),
  history_source: optional(literal("current_owner", "externally_pinned_snapshot", "unavailable")) });
const diagnostics: Check = (value) => {
  if (!diagnosticsShape(value)) return false;
  const data = value as Api.RunDiagnosticsDto;
  const production = data.runtime_conversion;
  if (production && (production.label.length > 160 || [...production.label].length > 80 || production.targets.length < 1 || production.targets.length > 2 ||
      new Set(production.targets.map((target) => target.target)).size !== production.targets.length ||
      (production.source_kind !== "list" && production.source_count !== 1) ||
      production.stages.length > 32 || production.stages.length > production.total_stages ||
      production.stages_truncated !== (production.stages.length < production.total_stages) ||
      production.targets.some((target) => target.checks.length > 4 ||
        new Set(target.checks.map((check) => check.kind)).size !== target.checks.length ||
        (target.status === "unknown" && target.checks.length !== 0)))) return false;
  const history = data.assessment_history ?? [];
  const historyTotal = data.total_assessments ?? 0;
  if (history.length > 25 || history.length > historyTotal || (data.assessment_history_truncated ?? false) !== (history.length < historyTotal) ||
      history.some((item, index) => item.reasons.length > 20 || (item.status === "allowed" && item.reasons.length !== 0) ||
        (index > 0 && item.revision > history[index - 1]!.revision))) return false;
  const observed = data.runtime_dependency;
  if (observed) {
    const count = observed.nodes.reduce((total, node) => total + node.requires.length, 0);
    if (observed.nodes.length > 200 || count > 400 || observed.nodes.length > observed.total_nodes || count > observed.total_edges ||
        new Set(observed.nodes.map((node) => node.id)).size !== observed.nodes.length ||
        observed.dependencies_truncated !== (observed.nodes.length < observed.total_nodes || count < observed.total_edges) ||
        observed.frontier.length > 20 || observed.frontier.length > observed.total_frontier ||
        observed.frontier_truncated !== (observed.frontier.length < observed.total_frontier)) return false;
    if (!observed.dependencies_truncated && (observed.nodes.some((node) => node.requires.some((id) => !observed.nodes.some((item) => item.id === id))) ||
        observed.frontier.some((issue) => !observed.nodes.some((node) => node.id === issue.node_id)))) return false;
  }
  if (data.availability === "unavailable") return data.units.length === 0 && data.total_units === 0 &&
    data.dependency_basis === "unavailable" && !data.units_truncated && !observed && !production &&
    (data.history_source === "externally_pinned_snapshot" || (!historyTotal && data.history_source !== "current_owner"));
  if (data.history_source === "externally_pinned_snapshot") return false;
  if (data.dependency_basis !== "declared_bundle_manifest" || !data.observed_at || data.units.length > 25 ||
      data.units.length > data.total_units || data.units_truncated !== (data.units.length < data.total_units) ||
      new Set(data.units.map((unit) => unit.id)).size !== data.units.length) return false;
  let nodes = 0, edges = 0;
  for (const unit of data.units) {
    nodes += unit.nodes.length;
    const count = unit.nodes.reduce((total, node) => total + node.requires.length, 0);
    edges += count;
    if (unit.nodes.length > unit.total_nodes || count > unit.total_edges || unit.reasons.length > 20 ||
        new Set(unit.nodes.map((node) => node.id)).size !== unit.nodes.length ||
        unit.dependencies_truncated !== (unit.nodes.length < unit.total_nodes || count < unit.total_edges)) return false;
    if (!unit.dependencies_truncated && unit.nodes.some((node) => node.requires.some((id) => !unit.nodes.some((item) => item.id === id)))) return false;
  }
  nodes += observed?.nodes.length ?? 0;
  edges += observed?.nodes.reduce((total, node) => total + node.requires.length, 0) ?? 0;
  return nodes <= 200 && edges <= 400;
};
const approval = shape({ approval_id: string, conversation_id: string, request_id: string, kind: string,
  tool_name: string, summary: record, created_at: string, state: string });
const pickerFields = { grant_id: string, kind: literal("file", "folder"), display_name: string };
const model = shape({ display_name: string, wire_id: string, provider, supported_efforts: array(effort),
  supports_thinking: boolean, supports_tools: boolean, capabilities_known: optional(boolean) });
const catalog = shape({ providers: array(shape({ name: provider, base_url: string, default_model: string, protocols: array(protocol) })),
  models: array(model), protocols: array(protocol), reasoning_efforts: array(effort) });
const chatFields = shape({ provider, model: string, base_url: string, protocol, reasoning_effort: effort, thinking_enabled: boolean });
const agentFields = shape({ supplemental_prompt: string, enabled_skill_ids: strings, max_agent_rounds: positive,
  max_tool_calls: positive, context_budget_chars: positive });
const conversionFields = shape({ provider: maybeString, model: maybeString, base_url: maybeString, protocol: maybeString });
const settingsShape = shape({ scope: literal("chat", "agent", "conversion"), revision: isSequence, fields: record,
  provider_profiles: optional(nullable(dictionary(chatFields))),
  catalog: nullable(catalog), capabilities: shape({ secret_write: boolean }),
  provenance: array(shape({ field: string, source: literal("default", "db", "env"), name: string, set: boolean })), has_secret: boolean });
const settings: Check = (value) => record(value) && settingsShape(value) &&
  (value["scope"] === "chat" ? chatFields(value["fields"]) :
    value["scope"] === "agent" ? agentFields(value["fields"]) : conversionFields(value["fields"]));

// Only documented wire defaults are supplied; malformed supplied fields still fail.
function normalizeSummary(value: unknown): unknown {
  const data = value as Record<string, unknown>;
  return { ...data, deleted: data["deleted"] ?? false, has_pending_approval: data["has_pending_approval"] ?? false };
}
function normalizeModel(value: unknown): unknown {
  const data = value as Record<string, unknown>;
  return { ...data, capabilities_known: data["capabilities_known"] ?? true };
}
function normalizeItems(value: unknown, normalize: (item: unknown) => unknown): unknown {
  const data = value as { items: unknown[] };
  return { ...data, items: data.items.map(normalize) };
}
function normalizeSettings(value: unknown): unknown {
  const data = value as Api.SettingsSnapshotDto;
  return { ...data, catalog: data.catalog === null ? null : { ...data.catalog, models: data.catalog.models.map(normalizeModel) } };
}
function normalizeRun(value: unknown): unknown {
  if (value === null) return null;
  const data = value as Record<string, unknown>;
  const state = data["projection"] as Record<string, unknown>;
  if (Object.keys(state).length === 0) return data;
  // HTTP permits additive fields. The existing reducer owns a closed projection.
  const projected = Object.fromEntries(Object.keys(projectionFields)
    .filter((key) => state[key] !== undefined).map((key) => [key, state[key]]));
  projected["tools"] = (state["tools"] as Record<string, unknown>[]).map((item) =>
    Object.fromEntries(Object.keys(toolFields).filter((key) => item[key] != null).map((key) => [key, item[key]])));
  return { ...data, projection: projected };
}

export const responses = {
  storage: decoder<Api.StorageSnapshotDto>(shape({ revision: positive, policy: storagePolicy, groups: storageGroups, cleanup_failed: boolean })),
  storageCleanup: decoder<Api.StorageCleanupDto>(shape({ freed_bytes: isSequence, freed_files: isSequence,
    removed_units: isSequence, skipped_units: isSequence, failed_units: isSequence, pending: boolean })),
  connections: decoder<Api.ChatConnectionsDto>(shape({ revision: isSequence, chat_revision: isSequence,
    active_connection_id: string, active_model: string, secret_write: boolean,
    items: array(shape({ id: string, name: string, base_url: string, protocol,
      reasoning_effort: effort, thinking_enabled: boolean, has_secret: boolean, models: array(model) })) })),
  projects: decoder<{ items: Api.WorkspaceProjectDto[] }>(shape({ items: array(shape({ id: string, name: string, folder: string, conversation_ids: strings })) })),
  project: decoder<Api.WorkspaceProjectDto>(shape({ id: string, name: string, folder: string, conversation_ids: strings })),
  projectFolder: decoder<Api.ProjectFolderDto>(shape({ selection_id: string, display_name: string, source_path: string })),
  projectConversation: decoder<Api.ProjectConversationDto>(shape({ conversation: summary })),
  projectDetail: decoder<Api.ProjectDetailDto>(shape({ id: string, name: string, source_path: string, revision: positive })),
  discarded: decoder<{ discarded: boolean }>(shape({ discarded: boolean })),
  exchange: decoder<Api.ExchangeResponse>(shape({ ...versions, token: string, launch_session: string })),
  capabilities: decoder<Api.CapabilitiesResponse>(shape({ ...versions, features: dictionary(boolean) })),
  conversation: decoder<Api.ConversationDetailDto>(detail, normalizeSummary),
  summary: decoder<Api.ConversationSummaryDto>(summary, normalizeSummary),
  conversations: decoder<Api.ConversationListResponse>(shape({ items: array(summary), next_cursor: maybeString }), (value) => normalizeItems(value, normalizeSummary)),
  messages: decoder<Api.MessagesResponse>(shape({ items: array(message), next_after_ordinal: optional(nullable(isSequence)), next_before_ordinal: optional(nullable(isSequence)) })),
  draft: decoder<Api.DraftUpdateResponse>(shape({ revision: isSequence, saved: boolean })),
  policy: decoder<Api.PolicyUpdateResponse>(shape({ revision: isSequence, agent_mode: mode, vi_permission_mode: permission })),
  picker: decoder<Api.PickerResult>(shape(pickerFields)),
  grant: decoder<Api.GrantRedeemResult>(shape({ ...pickerFields, canonical_path: string })),
  submission: decoder<Api.RunSubmissionDto>(submission, normalizeRun),
  lookup: decoder<Api.RunSubmissionDto | null>(nullable(submission), normalizeRun),
  run: decoder<Api.RunDetailDto>((value) => record(value) && run(value) && isSequence(value["high_water"]) && value["high_water"] === value["last_sequence"], normalizeRun),
  cancel: decoder<Api.RunCancelResponse>(shape({ status: literal("already_terminal", "canceled", "canceling") })),
  challenge: decoder<Api.ForceChallengeResponse>(shape({ challenge_id: string, issued_at: string, impact: string })),
  forceCancel: decoder<Api.ForceCancelResponseBody>(shape({ accepted: boolean })),
  approvals: decoder<Api.ApprovalsListResponse>(shape({ items: array(approval) })),
  decision: decoder<Api.ApprovalDecisionResponse>(shape({ approval_id: string, state: string })),
  artifacts: decoder<Api.ArtifactsListResponse>(shape({ items: array(artifact) })),
  diagnostics: decoder<Api.RunDiagnosticsDto>(diagnostics),
  stageChoices: decoder<Api.StageChoicesDto>(stageChoices),
  stageChoice: decoder<Api.StageChoiceDto>(stageChoice),
  artifact: decoder<Api.ArtifactDto>(artifact),
  preview: decoder<Api.ArtifactPreviewDto>(preview),
  reveal: decoder<Api.ArtifactRevealResponse>(shape({ revealed: boolean, artifact_id: string })),
  skills: decoder<Api.SkillsResponse>(shape({ skills: array(shape({ id: string, title: string, description: string, version: string,
    digest: string, allowed_tools: strings, phases: strings, fragment_budget: isSequence })) })),
  settings: decoder<Api.SettingsSnapshotDto>(settings, normalizeSettings),
  models: decoder<{ models: NonNullable<Api.SettingsSnapshotDto["catalog"]>["models"]; source: "remote" | "catalog"; notice: string; revision: number }>(
    shape({ models: array(model), source: literal("remote", "catalog"), notice: string, revision: isSequence }), (value) => {
      const data = value as { models: unknown[] };
      return { ...data, models: data.models.map(normalizeModel) };
    }),
  deleted: decoder<Api.ConversationDeleteResponse>(shape({ deleted: boolean })),
  shutdown: decoder<Api.ShutdownResponse>(shape({ shutdown: boolean, canceled: strings, stuck: strings })),
  empty: { ...decoder<void>((value) => value === undefined), empty: true },
};

export function decodeError(value: unknown): Api.ErrorBody {
  if (!record(value) || !shape({ code: string, message: string, retryable: boolean, request_id: maybeString })(value["error"])) {
    throw new Error("Invalid error response");
  }
  const error = value["error"] as Api.ErrorBody;
  return { code: error.code, message: error.message, retryable: error.retryable, request_id: error.request_id ?? null };
}
