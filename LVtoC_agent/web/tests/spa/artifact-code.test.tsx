import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ArtifactsPanel } from "../../src/features/artifacts/ArtifactsPanel";
import { DeliveryReportSummary } from "../../src/features/artifacts/DeliveryReportSummary";
import { responses } from "../../src/contracts/responses";
import { RunDiagnosticsPanel } from "../../src/features/artifacts/RunDiagnosticsPanel";
import { CodeBlock } from "../../src/features/transcript/CodeBlock";
import { useUiStore } from "../../src/stores/ui";
import type { ArtifactDto } from "../../src/contracts/api";
import { API, server } from "./msw";

const highlight = vi.hoisted(() => vi.fn((code: string, options: { theme: string }) =>
  `<pre data-theme="${options.theme}"><code>${code}</code></pre>`));
const createHighlighter = vi.hoisted(() => vi.fn(async () => ({ codeToHtml: highlight })));
vi.mock("shiki/core", () => ({ createHighlighterCore: createHighlighter }));
vi.mock("shiki/engine/oniguruma", () => ({ createOnigurumaEngine: vi.fn() }));

const item = (requestId: string, revision = 1): ArtifactDto => ({ artifact_id: `art-${requestId}`, request_id: requestId,
  display_name: `${requestId}.py`, target: "python", kind: "source", revision, updated_at: "2026-10-01T08:00:00+08:00", storage_state: "legacy" });
const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");

it("retains and releases managed results with the actual conversation and run", async () => {
  let state: "cache" | "retained" = "cache";
  const current = () => ({ ...item("run-a"), storage_state: state });
  server.use(http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [current()] })),
    http.post(`${API}/artifacts/art-run-a/retain`, ({ request }) => {
      expect(new URL(request.url).searchParams.get("conversation_id")).toBe("conv-a");
      expect(new URL(request.url).searchParams.get("request_id")).toBe("run-a");
      state = "retained"; return HttpResponse.json(current());
    }), http.post(`${API}/artifacts/art-run-a/release`, () => { state = "cache"; return HttpResponse.json(current()); }));
  render(<QueryClientProvider client={client()}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[]} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "保留本轮结果" }));
  fireEvent.click(await screen.findByRole("button", { name: "取消本轮保留" }));
  expect(await screen.findByRole("button", { name: "保留本轮结果" })).toBeEnabled();
});

it("shows expired managed material without starting a preview or opening its directory", async () => {
  let reads = 0;
  server.use(http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [{ ...item("run-a"), storage_state: "expired" }] })),
    http.get(`${API}/artifacts/:artifactId/preview`, () => { reads += 1; return HttpResponse.json({}); }));
  render(<QueryClientProvider client={client()}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[]} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: /run-a.py.*已过期/ }));
  expect(screen.getByRole("button", { name: "打开 run-a.py 所在目录" })).toBeDisabled();
  expect(reads).toBe(0);
});
afterEach(() => {
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
});

function clipboard(writeText: typeof navigator.clipboard.writeText): void {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
}

describe("工件上下文与代码显示", () => {
  const observedDiagnostic = () => ({ conversation_id: "conv-a", request_id: "run-a", availability: "available",
    observed_at: "2026-10-29T01:00:00Z", run_status: "blocked", dependency_basis: "declared_bundle_manifest",
    units: [], total_units: 0, units_truncated: false,
    runtime_dependency: { basis: "observed_execution_plan", origin: "legacy_dependency", verification: "unverified", observation_count: 2,
      nodes: [{ id: "b".repeat(64), label: "Observed.vi", root: true, requires: [] }], total_nodes: 1, total_edges: 0,
      dependencies_truncated: false, cyclic: false, frontier: [{ node_id: "b".repeat(64), label: "Missing.vi", reason: "unresolved_dependency" }],
      total_frontier: 1, frontier_truncated: false },
    assessment_history: [{ basis: "persisted_assessment", current_qualification: false, revision: 9, target: "python", label: "Observed.vi",
      status: "allowed", reasons: [], reasons_truncated: false }], total_assessments: 1, assessment_history_truncated: false });

  it("运行计划与历史资格分开呈现，缺材料提示不自动执行", async () => {
    let reads = 0;
    server.use(http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, () => { reads += 1; return HttpResponse.json(observedDiagnostic()); }));
    render(<QueryClientProvider client={client()}><RunDiagnosticsPanel conversationId="conv-a" requestId="run-a" /></QueryClientProvider>);
    const plan = await screen.findByRole("region", { name: "运行中观察到的依赖计划" });
    expect(plan).toHaveTextContent("来源：批量解析结果汇总；未验证源同一性或依赖完整性");
    expect(plan).toHaveTextContent("Missing.vi：补充未解析子 VI 的明确路径或依赖材料");
    expect(screen.getByText(/以下来自已持久化评估/)).toHaveTextContent("不代表已经发布或当前仍有资格");
    expect(screen.getByText(/当时允许/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /重试|运行|执行/ })).not.toBeInTheDocument();
    expect(reads).toBe(1);
  });

  it("生产器阶段和目标检查分开展示，不能把生成成功升级为行为或发布资格", async () => {
    const value = { ...observedDiagnostic(), runtime_conversion: { basis: "observed_producer", current_qualification: false,
      label: "Observed.vi", source_kind: "single", source_count: 1, scope_cancelled: true,
      stages: [{ stage: "codegen", status: "success", attempts: 1 }], total_stages: 1, stages_truncated: false,
      targets: [{ target: "python", status: "degraded", checks: [{ kind: "syntax", state: "passed" },
        { kind: "compile", state: "not_run" }, { kind: "execute", state: "not_run" }, { kind: "equivalence", state: "not_run" }] },
      { target: "c", status: "unknown", checks: [] }] } };
    expect(() => responses.diagnostics.decode(value)).not.toThrow();
    server.use(http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, () => HttpResponse.json(value)));
    render(<QueryClientProvider client={client()}><RunDiagnosticsPanel conversationId="conv-a" requestId="run-a" /></QueryClientProvider>);
    const panel = await screen.findByRole("region", { name: "阶段与目标检查观察" });
    expect(panel).toHaveTextContent("生成：返回成功");
    expect(panel).toHaveTextContent("静态检查：生产器记录通过");
    expect(panel).toHaveTextContent("编译：未执行");
    expect(panel).toHaveTextContent("行为比较：未执行");
    expect(panel).toHaveTextContent("C：无结果记录");
    expect(panel).toHaveTextContent("原作用域已取消");
    expect(panel).toHaveTextContent("不代表当前发布资格");
  });

  it.each(["qualification", "unavailable", "duplicate", "truncation", "unknown_checks"])("生产器观察拒绝错误合同 %s", (mutation) => {
    const production = { basis: "observed_producer", current_qualification: false, label: "x", source_kind: "single", source_count: 1,
      scope_cancelled: false, stages: [], total_stages: 0, stages_truncated: false,
      targets: [{ target: "python", status: "success", checks: [{ kind: "syntax", state: "passed" }] }] };
    const value = { ...observedDiagnostic(), runtime_conversion: production };
    if (mutation === "qualification") production.current_qualification = true;
    if (mutation === "unavailable") value.availability = "unavailable";
    if (mutation === "duplicate") production.targets.push(production.targets[0]!);
    if (mutation === "truncation") production.total_stages = 1;
    if (mutation === "unknown_checks") production.targets[0]!.status = "unknown";
    expect(() => responses.diagnostics.decode(value)).toThrow("Invalid response contract");
  });

  it("生产器标签使用与后端相同的 Unicode 字符上限", () => {
    const production = { basis: "observed_producer", current_qualification: false, label: "😀".repeat(80), source_kind: "single", source_count: 1,
      scope_cancelled: false, stages: [], total_stages: 0, stages_truncated: false,
      targets: [{ target: "python", status: "unknown", checks: [] }] };
    expect(() => responses.diagnostics.decode({ ...observedDiagnostic(), runtime_conversion: production })).not.toThrow();
    production.label += "x";
    expect(() => responses.diagnostics.decode({ ...observedDiagnostic(), runtime_conversion: production })).toThrow();
  });

  it("外部绑定历史在当前资格不可用时单独展示，不能提升为当前成功", async () => {
    const value = { ...observedDiagnostic(), availability: "unavailable", dependency_basis: "unavailable",
      observed_at: "", run_status: "unknown", runtime_dependency: null, history_source: "externally_pinned_snapshot" };
    expect(() => responses.diagnostics.decode(value)).not.toThrow();
    expect(() => responses.diagnostics.decode({ ...value, history_source: "unavailable" })).toThrow();
    expect(() => responses.diagnostics.decode({ ...value, availability: "available", dependency_basis: "declared_bundle_manifest" })).toThrow();
    server.use(http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, () => HttpResponse.json(value)));
    render(<QueryClientProvider client={client()}><RunDiagnosticsPanel conversationId="conv-a" requestId="run-a" /></QueryClientProvider>);
    await screen.findByText("当前没有可读取的可信运行诊断。");
    expect(screen.getByText(/来源：外部固定摘要绑定的历史快照/)).toHaveTextContent("当前资格不可用");
    expect(screen.getByText(/当时允许/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /重试|运行|执行/ })).not.toBeInTheDocument();
  });

  it.each(["verified", "current", "count", "missing_node", "unavailable", "combined_limit"])("诊断新字段 %s 不能冒充完整或当前资格", (failure) => {
    const value = observedDiagnostic();
    if (failure === "verified") value.runtime_dependency.verification = "verified";
    if (failure === "current") value.assessment_history[0]!.current_qualification = true;
    if (failure === "count") value.runtime_dependency.total_nodes = 2;
    if (failure === "missing_node") value.runtime_dependency.frontier[0]!.node_id = "c".repeat(64);
    if (failure === "combined_limit") {
      const withUnits = { ...value, total_units: 1, units: [{ id: "a".repeat(64), label: "Declared.vi", target: "python", status: "pending",
        reasons: [], reasons_truncated: false, nodes: Array.from({ length: 200 }, (_, index) => ({ id: index.toString(16).padStart(64, "0"),
          label: String(index), root: false, requires: [] })), total_nodes: 200, total_edges: 0, dependencies_truncated: false }] };
      expect(() => responses.diagnostics.decode(withUnits)).toThrow("Invalid response contract");
      return;
    }
    if (failure === "unavailable") { value.availability = "unavailable"; value.dependency_basis = "unavailable"; }
    expect(() => responses.diagnostics.decode(value)).toThrow("Invalid response contract");
  });

  it("切回刚访问的运行也重新核验，不沿用全局新鲜缓存中的成功", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 } } });
    let available = true;
    let reads = 0;
    server.use(http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, ({ params }) => {
      reads += 1;
      const visible = available && params.requestId === "run-a";
      return HttpResponse.json({ conversation_id: params.id, request_id: params.requestId,
        availability: visible ? "available" : "unavailable", observed_at: visible ? "2026-10-29T00:00:00Z" : "", run_status: "unknown",
        dependency_basis: visible ? "declared_bundle_manifest" : "unavailable", units: visible ? [{
          id: "a".repeat(64), label: "PreviouslyPublished.vi", target: "python", status: "published", reasons: [], reasons_truncated: false,
          nodes: [], total_nodes: 0, total_edges: 0, dependencies_truncated: false,
        }] : [], total_units: visible ? 1 : 0, units_truncated: false });
    }));
    const view = (id: string) => <QueryClientProvider client={queryClient}><RunDiagnosticsPanel conversationId="conv-a" requestId={id} /></QueryClientProvider>;
    const { rerender } = render(view("run-a"));
    await screen.findByText("PreviouslyPublished.vi");
    rerender(view("run-b"));
    await screen.findByText("当前没有可读取的可信运行诊断。");
    available = false;
    rerender(view("run-a"));
    await waitFor(() => expect(reads).toBe(3));
    await screen.findByText("当前没有可读取的可信运行诊断。");
    expect(screen.queryByText("PreviouslyPublished.vi")).not.toBeInTheDocument();
  });

  it("无工件时显示可信实时阻断与声明依赖；刷新不可用后不沿用旧状态", async () => {
    const queryClient = client();
    let available = true;
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [] })),
      http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, () => HttpResponse.json(available ? {
        conversation_id: "conv-a", request_id: "run-a", availability: "available", observed_at: "2026-10-29T00:00:00Z",
        run_status: "blocked", dependency_basis: "declared_bundle_manifest", total_units: 1, units_truncated: false,
        units: [{ id: "a".repeat(64), label: "Root.vi", target: "python", status: "blocked", reasons: ["runner_unavailable"],
          reasons_truncated: false, total_nodes: 2, total_edges: 1, dependencies_truncated: false,
          nodes: [{ id: "b".repeat(64), label: "main", root: true, requires: ["c".repeat(64)] },
            { id: "c".repeat(64), label: "leaf", root: false, requires: [] }] }],
      } : { conversation_id: "conv-a", request_id: "run-a", availability: "unavailable", observed_at: "", run_status: "unknown",
        dependency_basis: "unavailable", units: [], total_units: 0, units_truncated: false })),
    );
    render(<QueryClientProvider client={queryClient}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[]} /></QueryClientProvider>);
    await screen.findByText("Root.vi");
    expect(screen.getByRole("region", { name: "运行诊断" })).toHaveTextContent("main → leaf");
    expect(screen.getByRole("region", { name: "运行诊断" })).toHaveTextContent("尚未证明真实 VI 依赖已完整验证");
    available = false;
    await act(async () => { await queryClient.invalidateQueries({ queryKey: ["run-diagnostics", "conv-a", "run-a"] }); });
    await screen.findByText("当前没有可读取的可信运行诊断。");
    expect(screen.queryByText("Root.vi")).not.toBeInTheDocument();
  });

  it("诊断响应不属于当前会话时拒绝展示", async () => {
    server.use(http.get(API + "/conversations/conv-a/runs/run-a/artifacts", () => HttpResponse.json({ items: [] })));
    server.use(http.get(`${API}/conversations/:id/runs/:requestId/diagnostics`, () => HttpResponse.json({
      conversation_id: "foreign", request_id: "run-a", availability: "unavailable", observed_at: "", run_status: "unknown",
      dependency_basis: "unavailable", units: [], total_units: 0, units_truncated: false,
    })));
    render(<QueryClientProvider client={client()}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[]} /></QueryClientProvider>);
    await screen.findByText(/运行诊断读取失败/);
  });

  it.each([null, ["published"], { toString: null }])("非字符串交付状态 %j 安全退回原文", (status) => {
    const report = { schema: "published-delivery-report-v1", status: "completed", delivery_status: status,
      units: [], artifact_ids: [] };
    const view = render(<DeliveryReportSummary text={JSON.stringify(report)} truncated={false} />);
    expect(view.container).toBeEmptyDOMElement();
    const unitReport = { ...report, delivery_status: "blocked", units: [{ status, target: "python", component_id: "a",
      reasons: [], publication_ref: "", artifact_ids: [] }] };
    view.rerender(<DeliveryReportSummary text={JSON.stringify(unitReport)} truncated={false} />);
    expect(view.container).toBeEmptyDOMElement();
  });

  it("原型键阻断原因仅显示文本；显示预算不改变整体部分交付状态", () => {
    const unit = { status: "blocked", target: "c", component_id: "a", reasons: ["__proto__", "constructor"],
      publication_ref: "", artifact_ids: [] };
    const published = { status: "published", target: "python", component_id: "first", reasons: [], publication_ref: "p", artifact_ids: ["x"] };
    const report = { schema: "published-delivery-report-v1", status: "completed", delivery_status: "partial",
      units: [published, ...Array.from({ length: 50 }, (_, index) => ({ ...unit, component_id: String(index) }))], artifact_ids: ["x"] };
    render(<DeliveryReportSummary text={JSON.stringify(report)} truncated={false} />);
    expect(screen.getByRole("region", { name: "交付摘要" })).toHaveTextContent("部分交付");
    expect(screen.getByText(/其余 1 个组件/)).toBeInTheDocument();
    expect(screen.getAllByText(/需检查报告中的阻断原因（__proto__）/)).toHaveLength(49);
  });

  it.each(["partial", "blocked", "published"])("交付报告 %s 显示组件与目标，不从完成状态推断阶段通过", async (delivery) => {
    const units = [{ status: delivery === "blocked" ? "blocked" : "published", target: "python", component_id: "component-a",
      reasons: delivery === "blocked" ? ["runner_unavailable"] : [], publication_ref: delivery === "blocked" ? "" : "pub-a",
      artifact_ids: delivery === "blocked" ? [] : ["code-a"] }];
    if (delivery === "partial") units.push({ status: "blocked", target: "c", component_id: "component-b",
      reasons: ["abi_unproven"], publication_ref: "", artifact_ids: [] });
    const report = { schema: "published-delivery-report-v1", status: "completed", delivery_status: delivery,
      units, artifact_ids: delivery === "blocked" ? [] : ["code-a"] };
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [{ ...item("run-a"), kind: "report", display_name: "delivery.json" }] })),
      http.get(`${API}/artifacts/:id/preview`, () => HttpResponse.json({ artifact_id: "art-run-a", display_name: "delivery.json",
        text: JSON.stringify(report), revision: 1, size_bytes: 500, truncated: false })),
    );
    render(<QueryClientProvider client={client()}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[]} /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: /delivery.json python/ }));
    const summary = await screen.findByRole("region", { name: "交付摘要" });
    expect(summary).toHaveTextContent(delivery === "partial" ? "部分交付" : delivery === "blocked" ? "交付受阻" : "报告记录已交付");
    expect(summary).toHaveTextContent("component-a");
    expect(summary).toHaveTextContent("未单独记录");
    expect(summary).not.toHaveTextContent("验证通过");
    if (delivery === "partial") expect(summary).toHaveTextContent("补齐目标 ABI 资格");
    if (delivery === "blocked") expect(summary).toHaveTextContent("配置已取得资格的隔离执行环境");
    expect(screen.getByText("查看报告原文")).toBeInTheDocument();
  });

  it.each(["truncated", "unknown", "inconsistent", "malformed"])("交付报告 %s 不生成成功摘要", async (failure) => {
    const report = { schema: "published-delivery-report-v1", status: "completed", delivery_status: "published",
      units: [{ status: failure === "unknown" ? "future_success" : "blocked", target: "python", component_id: "component-a",
        reasons: ["runner_unavailable"], publication_ref: "", artifact_ids: [] }], artifact_ids: [] };
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [{ ...item("run-a"), kind: "report", display_name: "delivery.json" }] })),
      http.get(`${API}/artifacts/:id/preview`, () => HttpResponse.json({ artifact_id: "art-run-a", display_name: "delivery.json",
        text: failure === "malformed" ? "{bad" : JSON.stringify(report), revision: 1, size_bytes: 500, truncated: failure === "truncated" })),
    );
    render(<QueryClientProvider client={client()}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[]} /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: /delivery.json python/ }));
    await screen.findByText(/500 字节/);
    expect(screen.queryByRole("region", { name: "交付摘要" })).not.toBeInTheDocument();
  });

  it("同 ID 修订更新重新读取预览，不复用旧修订内容", async () => {
    const queryClient = client();
    let revision = 1;
    const reads: number[] = [];
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [item("run-a", revision)] })),
      http.get(`${API}/artifacts/:id/preview`, () => {
        reads.push(revision);
        return HttpResponse.json({ artifact_id: "art-run-a", display_name: "run-a.py", text: `revision_${revision}`,
          revision, size_bytes: 10, truncated: false });
      }),
    );
    render(<QueryClientProvider client={queryClient}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={["art-run-a"]} /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: /run-a.py python/ }));
    await screen.findByText("revision_1");
    revision = 2;
    await act(async () => { await queryClient.invalidateQueries({ queryKey: ["artifacts", "run-a"] }); });
    await screen.findByText("revision_2");
    expect(screen.queryByText("revision_1")).not.toBeInTheDocument();
    expect(reads).toEqual([1, 2]);
  });

  it("迟到的前一轮预览不能进入另一轮选择", async () => {
    const queryClient = client();
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, ({ params }) => HttpResponse.json({ items: [item(String(params.requestId))] })),
      http.get(`${API}/artifacts/:id/preview`, async ({ params, request }) => {
        const old = params.id === "art-run-a";
        if (old) await pending;
        const identity = new URL(request.url).searchParams;
        expect(identity.get("conversation_id")).toBe(old ? "conv-a" : "conv-b");
        expect(identity.get("request_id")).toBe(old ? "run-a" : "run-b");
        return HttpResponse.json({ artifact_id: params.id, display_name: old ? "run-a.py" : "run-b.py", text: old ? "old_preview" : "current_preview",
          revision: 1, size_bytes: 10, truncated: !old });
      }),
    );
    const view = (id: string) => <QueryClientProvider client={queryClient}><ArtifactsPanel conversationId={`conv-${id}`} requestId={`run-${id}`} artifactIds={[`art-run-${id}`]} /></QueryClientProvider>;
    const { rerender } = render(view("a"));
    fireEvent.click(await screen.findByRole("button", { name: /run-a.py python/ }));
    await screen.findByText("读取并核验预览…");
    rerender(view("b"));
    fireEvent.click(await screen.findByRole("button", { name: /run-b.py python/ }));
    await screen.findByText("current_preview");
    await act(async () => { release(); await pending; });
    expect(screen.queryByText("old_preview")).not.toBeInTheDocument();
    expect(screen.getByText(/内容过长已截断/)).toBeInTheDocument();
  });

  it("显式主题与代码替换同步，异步高亮不能展示旧代码", async () => {
    useUiStore.setState({ theme: "light" });
    const { container, rerender } = render(<CodeBlock code="old_code" language="python" />);
    await waitFor(() => expect(container.querySelector("pre")).toHaveAttribute("data-theme", "github-light"));
    act(() => useUiStore.setState({ theme: "dark" }));
    await waitFor(() => expect(container.querySelector("pre")).toHaveAttribute("data-theme", "github-dark"));
    rerender(<CodeBlock code="new_code" language="c" />);
    expect(screen.queryByText("old_code")).not.toBeInTheDocument();
    expect(screen.getByText("new_code")).toBeInTheDocument();
    await waitFor(() => expect(highlight).toHaveBeenLastCalledWith("new_code", { lang: "c", theme: "github-dark" }));
    expect(container.querySelector("pre pre")).toBeNull();
    useUiStore.setState({ theme: "system" });
  });

  it("复制完整原始代码，代码更新后再次复制新快照", async () => {
    const code = "def result():\n    return 1\n";
    const next = "def result():\n    return 2\n";
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    const view = render(<CodeBlock code={code} language="python" />);
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("已复制"));
    view.rerender(<CodeBlock code={next} language="python" />);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("已复制"));
    expect(write.mock.calls).toEqual([[code], [next]]);
  });

  it("多个代码块共享一次初始化", async () => {
    const { container } = render(<><CodeBlock code="shared_one" language="python" />
      <CodeBlock code="shared_two" language="json" /></>);
    await waitFor(() => expect(container.querySelectorAll("[data-theme]")).toHaveLength(2));
    expect(createHighlighter).toHaveBeenCalledTimes(1);
  });

  it.each(["characters", "lines"])("long code %s bypasses highlighting without losing copy text", async (limit) => {
    const code = limit === "characters" ? "x".repeat(100_001) : "x\n".repeat(2_000);
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    const { container, rerender } = render(<CodeBlock code="warmup" language="python" />);
    await waitFor(() => expect(highlight).toHaveBeenCalledWith("warmup", expect.anything()));
    highlight.mockClear();
    rerender(<CodeBlock code={code} language="python" />);
    await act(async () => { await Promise.resolve(); });
    expect(highlight).not.toHaveBeenCalled();
    expect(container.querySelector(".wb-code-plain")?.textContent).toBe(code);
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(write).toHaveBeenCalledWith(code));
    rerender(<CodeBlock code="short_again" language="python" />);
    await waitFor(() => expect(highlight).toHaveBeenCalledWith("short_again", expect.anything()));
    expect(container.querySelector(".wb-code-plain")).toBeNull();
  });

  it.each(["characters", "lines"])("highlight limit %s is inclusive and late initialization cannot process oversized replacement", async (limit) => {
    vi.resetModules();
    let release!: (value: { codeToHtml: typeof highlight }) => void;
    createHighlighter.mockReturnValueOnce(new Promise((resolve) => { release = resolve; }));
    const { CodeBlock: FreshCodeBlock } = await import("../../src/features/transcript/CodeBlock");
    const code = limit === "characters" ? "x".repeat(100_000) : "x\n".repeat(1_999) + "x";
    const view = render(<FreshCodeBlock code={code} language="python" />);
    await waitFor(() => expect(release).toBeDefined());
    view.rerender(<FreshCodeBlock code={code + (limit === "characters" ? "x" : "\nx")} language="python" />);
    highlight.mockClear();
    await act(async () => {
      release({ codeToHtml: highlight });
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(highlight).not.toHaveBeenCalled();
    view.rerender(<FreshCodeBlock code={code} language="python" />);
    await waitFor(() => expect(highlight).toHaveBeenCalledWith(code, expect.anything()));
  });

  it.each(["async", "sync"])("剪贴板 %s 失败明确提示，不伪装成功", async (failure) => {
    const write = failure === "async" ? vi.fn().mockRejectedValue(new Error("denied"))
      : vi.fn(() => { throw new Error("denied"); });
    clipboard(write);
    render(<CodeBlock code="current_code" language="python" />);
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("复制失败，请手动选择"));
    expect(screen.queryByText("已复制")).not.toBeInTheDocument();
    expect(write.mock.calls).toEqual([["current_code"]]);
  });

  it("clipboard 对象存在但缺少 writeText 时明确提示不可用", () => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {} });
    render(<CodeBlock code="current_code" language="python" />);
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    expect(screen.getByRole("status")).toHaveTextContent("复制不可用，请手动选择");
  });

  it("代码替换后不沿用旧快照的复制成功状态", async () => {
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    const view = render(<CodeBlock code="old_code" language="python" />);
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("已复制"));
    view.rerender(<CodeBlock code="new_code" language="python" />);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(write.mock.calls).toEqual([["old_code"]]);
  });

  it.each(["success", "failure"])("旧复制 %s 迟到时不将反馈附到新的流式代码", async (outcome) => {
    let resolve!: () => void;
    let reject!: (error: Error) => void;
    const pending = new Promise<void>((done, fail) => { resolve = done; reject = fail; });
    const write = vi.fn(() => pending);
    clipboard(write);
    const view = render(<CodeBlock code="old_code" language="python" />);
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    view.rerender(<CodeBlock code="new_code" language="python" />);
    await act(async () => {
      if (outcome === "success") resolve();
      else reject(new Error("denied"));
      await Promise.resolve();
    });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(write.mock.calls).toEqual([["old_code"]]);
  });

  it("高亮失败保留纯文本，复制不可用给出可读状态", async () => {
    highlight.mockImplementationOnce(() => { throw new Error("unsupported language"); });
    const { container } = render(<CodeBlock code="plain_fallback" language="unsupported" />);
    await waitFor(() => expect(highlight).toHaveBeenCalledWith("plain_fallback", expect.anything()));
    expect(container.querySelector(".wb-code-plain")).toHaveTextContent("plain_fallback");
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    expect(screen.getByRole("status")).toHaveTextContent("复制不可用，请手动选择");
  });

  it("初始化失败缓存纯文本结果，不因重渲染反复初始化", async () => {
    vi.resetModules();
    const calls = createHighlighter.mock.calls.length;
    createHighlighter.mockRejectedValueOnce(new Error("initialization failed"));
    const { CodeBlock: FreshCodeBlock } = await import("../../src/features/transcript/CodeBlock");
    const { container, rerender } = render(<FreshCodeBlock code="first" language="python" />);
    await waitFor(() => expect(createHighlighter).toHaveBeenCalledTimes(calls + 1));
    await act(async () => { await Promise.resolve(); });
    rerender(<FreshCodeBlock code="next" language="json" />);
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector(".wb-code-plain")?.textContent).toBe("next");
    expect(createHighlighter).toHaveBeenCalledTimes(calls + 1);
  });

  it("初始化迟到仅渲染最新代码，卸载组件不调用高亮", async () => {
    vi.resetModules();
    let release!: (value: { codeToHtml: typeof highlight }) => void;
    createHighlighter.mockReturnValueOnce(new Promise((resolve) => { release = resolve; }));
    const { CodeBlock: FreshCodeBlock } = await import("../../src/features/transcript/CodeBlock");
    const calls = createHighlighter.mock.calls.length;
    const old = render(<FreshCodeBlock code="unmounted" language="python" />);
    const current = render(<FreshCodeBlock code="stale" language="python" />);
    await waitFor(() => expect(createHighlighter).toHaveBeenCalledTimes(calls + 1));
    old.unmount();
    current.rerender(<FreshCodeBlock code="latest" language="json" />);
    highlight.mockClear();
    await act(async () => { release({ codeToHtml: highlight }); });
    expect(highlight.mock.calls.map(([code]) => code)).toEqual(["latest"]);
    expect(current.container.querySelector("pre")?.textContent).toBe("latest");
  });

  it("语法模块加载失败保留原文，后续代码也不重新加载", async () => {
    vi.resetModules();
    const load = vi.fn(() => { throw new Error("grammar unavailable"); });
    vi.doMock("shiki/langs/python.mjs", load);
    try {
      const { CodeBlock: FreshCodeBlock } = await import("../../src/features/transcript/CodeBlock");
      const calls = createHighlighter.mock.calls.length;
      const { container, rerender } = render(<FreshCodeBlock code="<safe>& first" language="python" />);
      await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
      await act(async () => { await Promise.resolve(); });
      expect(container.querySelector(".wb-code-plain")?.textContent).toBe("<safe>& first");
      expect(container.querySelector("safe")).toBeNull();
      rerender(<FreshCodeBlock code="second" language="c" />);
      await act(async () => { await Promise.resolve(); });
      expect(container.querySelector(".wb-code-plain")?.textContent).toBe("second");
      expect(load).toHaveBeenCalledTimes(1);
      expect(createHighlighter).toHaveBeenCalledTimes(calls);
    } finally {
      vi.doUnmock("shiki/langs/python.mjs");
    }
  });

  it("工件复制重新核验，撤销后拒绝复用旧预览", async () => {
    const queryClient = client();
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    const publishedId = "published-artifact:" + "a".repeat(64);
    let valid = true;
    let reads = 0;
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [{ ...item("run-a"), artifact_id: publishedId }] })),
      http.get(`${API}/artifacts/:id/preview`, () => {
        reads += 1;
        return valid ? HttpResponse.json({ artifact_id: publishedId, display_name: "run-a.py", text: "published_bytes",
          revision: 1, size_bytes: 15, truncated: false }) : HttpResponse.json({ error: { code: "artifact_changed", message: "withdrawn" } }, { status: 409 });
      }),
    );
    render(<QueryClientProvider client={queryClient}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[publishedId]} /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: /run-a.py python/ }));
    await screen.findByText("published_bytes");
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(write.mock.calls).toEqual([["published_bytes"]]));
    valid = false;
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await screen.findByText("核验或复制失败，请重试");
    expect(write.mock.calls).toEqual([["published_bytes"]]);
    expect(reads).toBe(3);
  });


  it("旧入口 Markdown 报告保留渲染与缓存复制", async () => {
    const queryClient = client();
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    let reads = 0;
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [{ ...item("run-a"), kind: "report", display_name: "report.md" }] })),
      http.get(`${API}/artifacts/:id/preview`, () => {
        reads += 1;
        return HttpResponse.json({ artifact_id: "art-run-a", display_name: "report.md",
          text: "# Report\n\n```python\nlegacy_code\n```", revision: 1, size_bytes: 40, truncated: false });
      }),
    );
    render(<QueryClientProvider client={queryClient}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={["art-run-a"]} /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: /report.md python/ }));
    await screen.findByRole("heading", { name: "Report" });
    fireEvent.click(screen.getAllByRole("button", { name: "复制代码" })[0]!);
    await waitFor(() => expect(write).toHaveBeenCalledWith("legacy_code\n"));
    expect(reads).toBe(1);
  });

  it("发布报告内代码块复制同样重验整个报告", async () => {
    const queryClient = client();
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    const publishedId = "published-artifact:" + "b".repeat(64);
    let valid = true;
    server.use(
      http.get(`${API}/conversations/:id/runs/:requestId/artifacts`, () => HttpResponse.json({ items: [{ ...item("run-a"), artifact_id: publishedId, kind: "report", display_name: "report.md" }] })),
      http.get(`${API}/artifacts/:id/preview`, () => valid ? HttpResponse.json({ artifact_id: publishedId, display_name: "report.md",
        text: "# Report\n\n```python\npublished_code\n```", revision: 1, size_bytes: 45, truncated: false })
        : HttpResponse.json({ error: { code: "artifact_changed", message: "withdrawn" } }, { status: 409 })),
    );
    render(<QueryClientProvider client={queryClient}><ArtifactsPanel conversationId="conv-a" requestId="run-a" artifactIds={[publishedId]} /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: /report.md python/ }));
    await screen.findByRole("heading", { name: "Report" });
    valid = false;
    fireEvent.click(screen.getAllByRole("button", { name: "复制代码" })[0]!);
    await screen.findByText("核验或复制失败，请重试");
    expect(write).not.toHaveBeenCalled();
  });

});
