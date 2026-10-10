import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ArtifactsPanel } from "../../src/features/artifacts/ArtifactsPanel";
import { CodeBlock } from "../../src/features/transcript/CodeBlock";
import { useUiStore } from "../../src/stores/ui";
import type { ArtifactDto } from "../../src/contracts/api";
import { API, server } from "./msw";

const highlight = vi.hoisted(() => vi.fn((code: string, options: { theme: string }) =>
  `<pre data-theme="${options.theme}"><code>${code}</code></pre>`));
vi.mock("shiki", () => ({ createHighlighter: async () => ({ codeToHtml: highlight }) }));

const item = (requestId: string, revision = 1): ArtifactDto => ({ artifact_id: `art-${requestId}`, request_id: requestId,
  display_name: `${requestId}.py`, target: "python", kind: "source", revision, updated_at: "2026-10-01T08:00:00+08:00" });
const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
afterEach(() => {
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
});

function clipboard(writeText: typeof navigator.clipboard.writeText): void {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
}

describe("工件上下文与代码显示", () => {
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
});
