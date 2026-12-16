/**
 * 记录区滚动行为（§9.3）：粘底时新内容自动跟随；上滚后出现
 * “有新内容”提示；点击提示回到底部并恢复粘附。
 * jsdom 无布局：scrollHeight/clientHeight 用 defineProperty 模拟。
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import { ApprovalCard } from "../../src/features/approvals/ApprovalCard";
import { ReplyBody } from "../../src/features/transcript/ReplyBody";
import { Transcript } from "../../src/features/transcript/Transcript";
import { useRunsStore } from "../../src/stores/runs";
import { useUiStore } from "../../src/stores/ui";
import { composerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { http, HttpResponse } from "msw";
import { API, server } from "./msw";
import type { AnyEventEnvelope } from "../../src/contracts/events";

function makeClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function envelope(sequence: number, text: string): AnyEventEnvelope {
  return {
    schema_version: 1,
    type: "assistant.delta",
    conversation_id: "conv-1",
    request_id: "run-1",
    sequence,
    timestamp: "2026-09-24T08:00:00+00:00",
    payload: { text },
  };
}

function setScrollMetrics(el: HTMLElement, top: number, height = 1000, client = 400): void {
  Object.defineProperty(el, "scrollTop", { value: top, configurable: true, writable: true });
  Object.defineProperty(el, "scrollHeight", { value: height, configurable: true });
  Object.defineProperty(el, "clientHeight", { value: client, configurable: true });
}

describe("Transcript 滚动与“有新内容”", () => {
  beforeEach(() => {
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    useRunsStore.getState().beginTail("conv-1", "run-1");
    useRunsStore.getState().ingest("run-1", envelope(1, "第一段"));
  });

  it("粘底时新事件自动跟随，不出现提示", async () => {
    const { container } = render(
      <QueryClientProvider client={makeClient()}>
        <Transcript conversationId="conv-1" activeRequestId="run-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("第一段");
    const scroller = container.querySelector<HTMLElement>(".wb-transcript");
    if (scroller === null) {
      expect.unreachable("缺少滚动容器");
      return;
    }
    setScrollMetrics(scroller, 600); // 距底 0：粘附
    fireEvent.scroll(scroller);
    useRunsStore.getState().ingest("run-1", envelope(2, "第二段"));
    // 尾部文本是累积的（同一 markdown 段落“第一段第二段”）：用子串匹配。
    await screen.findByText(/第二段/);
    expect(container.querySelector(".wb-new-content-pill")).toBeNull();
    expect(scroller.scrollTop).toBe(1000); // 被推到底
  });

  it("上滚后新事件不自动滚动，出现提示；点击回底", async () => {
    const { container } = render(
      <QueryClientProvider client={makeClient()}>
        <Transcript conversationId="conv-1" activeRequestId="run-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("第一段");
    const scroller = container.querySelector<HTMLElement>(".wb-transcript");
    if (scroller === null) {
      expect.unreachable("缺少滚动容器");
      return;
    }
    setScrollMetrics(scroller, 0); // 1000-0-400=600 > 80：上滚
    fireEvent.scroll(scroller);
    useRunsStore.getState().ingest("run-1", envelope(2, "新到内容"));
    await waitFor(() => {
      expect(container.querySelector(".wb-new-content-pill")).not.toBeNull();
    });
    expect(scroller.scrollTop).toBe(0); // 未被拉动
    fireEvent.click(screen.getByRole("button", { name: /有新内容/ }));
    await waitFor(() => {
      expect(container.querySelector(".wb-new-content-pill")).toBeNull();
    });
    expect(scroller.scrollTop).toBe(1000);
  });

  it("卸载与返回恢复上滚位置，不被流式内容拉到底部", async () => {
    const client = makeClient();
    const mount = () => render(<QueryClientProvider client={client}><Transcript conversationId="conv-1" activeRequestId="run-1" /></QueryClientProvider>);
    const first = mount();
    await screen.findByText("你好");
    const scroller = first.container.querySelector<HTMLElement>(".wb-transcript")!;
    setScrollMetrics(scroller, 123);
    fireEvent.scroll(scroller);
    first.unmount();
    const second = mount();
    const restored = second.container.querySelector<HTMLElement>(".wb-transcript")!;
    expect(restored.scrollTop).toBe(123);
    useRunsStore.getState().ingest("run-1", envelope(2, "返回后继续"));
    await screen.findByText(/返回后继续/);
    expect(restored.scrollTop).toBe(123);
    expect(useUiStore.getState().transcriptViews["conv-1"]).toEqual({ top: 123, pinned: false });
  });

  it("latest 首页与 exclusive before 更早页去重升序，加载时保持锚点", async () => {
    const cursors: string[] = [];
    let release!: () => void;
    const earlier = new Promise<void>((resolve) => { release = resolve; });
    const row = (ordinal: number) => ({ id: `page-${ordinal}`, conversation_id: "conv-1", request_id: "past", ordinal, role: "user", kind: "text", payload_version: 1, payload: { content: `分页消息 ${ordinal}` } });
    server.use(http.get(`${API}/conversations/:id/messages`, async ({ request }) => {
      const query = new URL(request.url).searchParams;
      cursors.push(query.toString());
      if (query.has("before_ordinal")) { await earlier; return HttpResponse.json({ items: [row(1), row(2)], next_before_ordinal: null }); }
      return HttpResponse.json({ items: [row(2), row(3)], next_before_ordinal: 2 });
    }));
    const { container } = render(<QueryClientProvider client={makeClient()}><Transcript conversationId="conv-1" activeRequestId={null} /></QueryClientProvider>);
    await screen.findByText("分页消息 3");
    expect(cursors[0]).toContain("latest=true");
    const scroller = container.querySelector<HTMLElement>(".wb-transcript")!;
    setScrollMetrics(scroller, 40, 1000);
    fireEvent.scroll(scroller);
    fireEvent.click(screen.getByRole("button", { name: "加载更早消息" }));
    await waitFor(() => expect(cursors[1]).toContain("before_ordinal=2"));
    Object.defineProperty(scroller, "scrollHeight", { value: 1600, configurable: true });
    release();
    await screen.findByText("分页消息 1");
    expect(scroller.scrollTop).toBe(640);
    expect(screen.getAllByText("分页消息 2")).toHaveLength(1);
    expect([...container.querySelectorAll(".wb-message-body p")].map((el) => el.textContent)).toEqual(["分页消息 1", "分页消息 2", "分页消息 3"]);
  });

  it("服务端提交回显按消息 ID 去重，历史轮次选择不改变活动目标", async () => {
    composerController.hydrate({ id: "conv-1", title: "会话", created_at: "", updated_at: "", deleted: false, revision: 3, draft_text: "", agent_mode: "auto", vi_permission_mode: "ask", active_run: null, has_pending_approval: false });
    useComposerStore.setState((state) => ({ entries: { ...state.entries, "conv-1": { ...state.entries["conv-1"]!, submission: {
      key: "echo", message: "你好", attachments: [], skillIds: [], skillVersion: 0, status: "accepted", error: "", requestId: "run-0",
      userMessage: { id: "msg-1", conversation_id: "conv-1", ordinal: 1, request_id: "run-0", role: "user", kind: "text", payload_version: 1, payload: { text: "你好" } },
    } } } }));
    render(<QueryClientProvider client={makeClient()}><Transcript conversationId="conv-1" activeRequestId="run-1" /></QueryClientProvider>);
    await screen.findByText("你好，有什么可以帮你？");
    expect(screen.getAllByText("你好", { exact: true })).toHaveLength(1);
    fireEvent.click(screen.getAllByRole("button", { name: "查看本轮" })[0]!);
    expect(useUiStore.getState().selectedRunId).toBe("run-0");
    expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("run-1");
  });

  it("完成后历史消息与活跃尾部同时可见", async () => {
    const { container } = render(
      <QueryClientProvider client={makeClient()}>
        <Transcript conversationId="conv-1" activeRequestId="run-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("你好");
    await screen.findByText("第一段");
    expect(container.querySelector(".wb-active-run")).not.toBeNull();
  });
});

describe("长回复阅读", () => {
  it("超多短行也限制首尾预览", () => {
    const { container } = render(<ReplyBody text={Array.from({ length: 120 }, (_, i) => "行" + i).join("\n")} />);
    expect(container).toHaveTextContent("行119");
    expect(container).not.toHaveTextContent("行66");
    expect(screen.getByRole("button", { name: /展开完整回复/ })).toHaveAttribute("aria-expanded", "false");
  });

  it("首尾预览不解析截断的 Markdown，展开后显示中段和最新结尾", () => {
    const text = "开始" + "开头".repeat(700) + "\n\n**关键分支**\n\n" + "结尾".repeat(1300);
    const { rerender, container } = render(<ReplyBody text={text} streaming />);
    expect(container.querySelector(".wb-markdown")).toBeNull();
    expect(screen.queryByText("关键分支")).toBeNull();
    expect(screen.getByText(/开始/)).toBeInTheDocument();
    rerender(<ReplyBody text={text + "最新结论"} />);
    expect(screen.getByText(/最新结论/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /展开完整回复/ }));
    expect(screen.getByText("关键分支").tagName).toBe("STRONG");
    fireEvent.click(screen.getByRole("button", { name: /收起长回复/ }));
    expect(screen.queryByText("关键分支")).toBeNull();
  });
});

it("审批提交期间同时禁用两个决定，避免在等待响应时误点相反操作", async () => {
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => { release = resolve; });
  server.use(http.post(API + "/approvals/approval-test/decision", async () => {
    await waiting;
    return HttpResponse.json({}, { status: 409 });
  }));
  render(<QueryClientProvider client={makeClient()}><ApprovalCard approval={{
    approval_id: "approval-test", conversation_id: "conv-1", request_id: "run-1",
    tool_name: "inspect_vi", kind: "read", summary: { target: "sample.vi" },
    state: "pending", created_at: "2026-12-12",
  }} /></QueryClientProvider>);
  const approve = screen.getByRole("button", { name: "允许" });
  const deny = screen.getByRole("button", { name: "拒绝" });
  fireEvent.click(approve);
  try {
    await waitFor(() => expect(approve).toBeDisabled());
    expect(deny).toBeDisabled();
  } finally {
    release();
  }
  expect(await screen.findByRole("alert")).toHaveTextContent("决策提交失败");
  expect(deny).toBeEnabled();
});
