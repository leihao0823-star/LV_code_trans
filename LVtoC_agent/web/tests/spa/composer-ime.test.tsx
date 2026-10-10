/**
 * 输入区 IME 与发送语义（§9.3）：组合中的 Enter 不发送；
 * compositionEnd 后 Enter 发送；Shift+Enter 换行不发送。
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ComponentProps } from "react";
import { api } from "../../src/transport/client";
import { Composer } from "../../src/features/composer/Composer";
import { composerController, useComposerStore } from "../../src/features/composer/ComposerController";
import type { ConversationDetailDto } from "../../src/contracts/api";
import { useRunsStore } from "../../src/stores/runs";
import { server } from "./msw";
import { http, HttpResponse } from "msw";

const CONVERSATION: ConversationDetailDto = {
  id: "conv-1",
  title: "会话一",
  created_at: "2026-09-24T08:00:00+00:00",
  updated_at: "2026-09-24T08:00:00+00:00",
  revision: 3,
  deleted: false,
  active_run: null,
  has_pending_approval: false,
  draft_text: "",
  agent_mode: "auto",
  vi_permission_mode: "ask",
};

function renderHarness(overrides: Partial<ComponentProps<typeof Composer>> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (props: Partial<ComponentProps<typeof Composer>>) => <QueryClientProvider client={client}>
    <Composer conversation={CONVERSATION} activeRequestId={null} busy={false} cancelRequested={false}
      onRevision={() => undefined} {...props} />
  </QueryClientProvider>;
  const rendered = render(view(overrides));
  return { ...rendered, rerenderComposer: (props: Partial<ComponentProps<typeof Composer>>) => rendered.rerender(view(props)) };
}
function renderComposer(): HTMLTextAreaElement {
  renderHarness();
  return screen.getByLabelText("消息输入") as HTMLTextAreaElement;
}

afterEach(() => {
  composerController.reset();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("Composer IME/Enter 语义", () => {
  beforeEach(() => {
    composerController.reset();
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
  });

  it("quote preview restores without stealing focus and removal keeps typed input", () => {
    const quote = { source_message_id: "saved", role: "assistant" as const, content: "历史引用", truncated: false };
    renderHarness({ conversation: { ...CONVERSATION, draft_text: "已有输入", draft_quote: quote } });
    const input = screen.getByLabelText("消息输入");
    expect(screen.getByText("历史引用")).toBeInTheDocument();
    expect(input).not.toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "移除引用" }));
    expect(input).toHaveFocus();
    expect(input).toHaveValue("已有输入");
    expect(useComposerStore.getState().entries["conv-1"]?.quote).toBeNull();
    act(() => composerController.setQuote("conv-1", { ...quote, source_message_id: "next" }));
    expect(input).toHaveFocus();
    expect(input).toHaveValue("已有输入");
  });

  it("组合中的 Enter 不发送（无 createRun 请求）", () => {
    let created = 0;
    server.use(
      http.post("*/conversations/:id/runs", () => {
        created += 1;
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "你好" } });
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(created).toBe(0);
    expect(input.value).toBe("你好");
  });

  it("compositionEnd 后 Enter 发送", async () => {
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "转换这个 VI" } });
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.compositionEnd(input, { target: { value: "转换这个 VI" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => {
      expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("run-1");
    });
  });

  it("文件附件随自然语言发送，不再提供动作配置", async () => {
    let submitted: Record<string, unknown> | undefined;
    server.use(
      http.post("*/pickers", () => HttpResponse.json({ grant_id: "selected-vi", kind: "file", display_name: "测量.vi" })),
      http.post("*/conversations/:id/runs", async ({ request }) => {
        submitted = await request.json() as Record<string, unknown>;
        return HttpResponse.json({ request_id: "run-1" }, { status: 201 });
      }),
    );
    const input = renderComposer();
    expect(screen.queryByLabelText("动作")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "添加附件" }));
    fireEvent.click(screen.getByRole("button", { name: "添加文件附件" }));
    await screen.findByText("测量.vi");
    fireEvent.change(input, { target: { value: "解析这个vi" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(submitted?.["attachment_grant_ids"]).toEqual(["selected-vi"]));
    expect(submitted?.["message"]).toBe("解析这个vi");
    expect(submitted).not.toHaveProperty("action");
    expect(submitted).not.toHaveProperty("target");
  });

  it("saving global model blocks send/Enter after popup closure until the server accepts", async () => {
    let release!: (value: Awaited<ReturnType<typeof api.updateSettings>>) => void;
    const saving = new Promise<Awaited<ReturnType<typeof api.updateSettings>>>((resolve) => { release = resolve; });
    const update = vi.spyOn(api, "updateSettings").mockReturnValue(saving);
    const create = vi.spyOn(api, "createRun");
    const input = renderComposer(); fireEvent.change(input, { target: { value: "下一轮" } });
    fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
    fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
    fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
    fireEvent.click(screen.getByRole("button", { name: "关闭聊天模型与推理" }));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
    fireEvent.keyDown(input, { key: "Enter" }); expect(create).not.toHaveBeenCalled();
    const latest = await api.getSettings("chat");
    await act(async () => { release(latest); });
    await waitFor(() => expect(screen.getByRole("button", { name: "发送" })).toBeEnabled());
    fireEvent.keyDown(input, { key: "Enter" }); await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  });

  it("textarea grows to cap, precedes toolbar, and remains editable while running", () => {
    renderHarness({ busy: true, activeRequestId: "run-1" });
    const input = screen.getByLabelText("消息输入") as HTMLTextAreaElement;
    Object.defineProperty(input, "scrollHeight", { configurable: true, value: 400 });
    fireEvent.change(input, { target: { value: "下一条消息\n".repeat(20) } });
    expect(input.value).toContain("下一条消息");
    expect(input).not.toBeDisabled();
    expect(input).not.toHaveAttribute("aria-disabled", "true");
    expect(input.style.height).toBe("240px");
    expect(input.style.overflowY).toBe("auto");
    expect(input.compareDocumentPosition(screen.getByRole("button", { name: "取消" })) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
  });

  it("textarea recomputes its real CSS max height on viewport resize while stop controls remain reachable", async () => {
    renderHarness({ busy: true, activeRequestId: "run-1", cancelRequested: true });
    const input = screen.getByLabelText("消息输入") as HTMLTextAreaElement;
    Object.defineProperty(input, "scrollHeight", { configurable: true, value: 400 });
    input.style.maxHeight = "100px"; input.style.minHeight = "32px";
    fireEvent(window, new Event("resize"));
    expect(input.style.height).toBe("100px"); expect(input.style.overflowY).toBe("auto");
    input.style.maxHeight = "180px";
    fireEvent(window, new Event("resize"));
    expect(input.style.height).toBe("180px");
    await waitFor(() => expect(screen.getByRole("button", { name: "强制停止" })).toBeEnabled());
    expect(input.compareDocumentPosition(screen.getByRole("button", { name: "取消" })) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
  });

  it("normal cancel never escalates automatically to force cancellation", async () => {
    const cancel = vi.spyOn(api, "cancelRun").mockResolvedValue({ status: "canceling" });
    const force = vi.spyOn(api, "forceCancel").mockResolvedValue({ accepted: true });
    const challenge = vi.spyOn(api, "forceChallenge");
    renderHarness({ busy: true, activeRequestId: "run-1" });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith("conv-1", "run-1"));
    expect(challenge).not.toHaveBeenCalled();
    expect(force).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "强制停止" })).toBeDisabled();
  });

  it("late force challenge is rejected after switching run identity", async () => {
    let resolve!: (response: { challenge_id: string; issued_at: string; impact: string[] }) => void;
    vi.spyOn(api, "forceChallenge").mockImplementation(() => new Promise((done) => { resolve = done; }));
    const force = vi.spyOn(api, "forceCancel").mockResolvedValue({ accepted: true });
    const rendered = renderHarness({ busy: true, activeRequestId: "run-1", cancelRequested: true });
    await waitFor(() => expect(screen.getByRole("button", { name: "强制停止" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "强制停止" }));
    rendered.rerenderComposer({ busy: true, activeRequestId: "run-2", cancelRequested: true });
    await act(async () => { resolve({ challenge_id: "old", issued_at: new Date().toISOString(), impact: ["旧工作"] }); });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    rendered.rerenderComposer({ busy: true, activeRequestId: "run-1", cancelRequested: true });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(force).not.toHaveBeenCalled();
  });

  it("force challenge expires locally without persisting or consuming it", async () => {
    const force = vi.spyOn(api, "forceCancel").mockResolvedValue({ accepted: true });
    vi.spyOn(api, "forceChallenge").mockResolvedValue({ challenge_id: "short-lived", issued_at: new Date().toISOString(), impact: ["工作"] });
    renderHarness({ busy: true, activeRequestId: "run-1", cancelRequested: true });
    await waitFor(() => expect(screen.getByRole("button", { name: "强制停止" })).toBeEnabled());
    vi.useFakeTimers();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "强制停止" })); });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_001); });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(force).not.toHaveBeenCalled();
  });

  it.each(["pending", "false", "error"] as const)("%s force capability disables challenge but keeps ordinary cancel", async (state) => {
    const challenge = vi.spyOn(api, "forceChallenge");
    const force = vi.spyOn(api, "forceCancel");
    const cancel = vi.spyOn(api, "cancelRun").mockResolvedValue({ status: "canceling" });
    const data = await api.capabilities();
    const capability = vi.spyOn(api, "capabilities");
    if (state === "pending") capability.mockImplementation(() => new Promise(() => undefined));
    else if (state === "error") capability.mockRejectedValue(new Error("capability unavailable"));
    else capability.mockResolvedValue({ ...data, features: { ...data.features, force_cancel: false } });
    renderHarness({ busy: true, activeRequestId: "run-1", cancelRequested: true });
    if (state === "pending") expect(screen.getByText("正在确认安全强停能力…")).toBeInTheDocument();
    else await screen.findByText(state === "error" ? "无法确认安全强停能力；请使用普通取消。" : "当前客户端不支持安全进程强停；请使用普通取消。");
    expect(screen.getByRole("button", { name: "强制停止" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "强制停止" }));
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith("conv-1", "run-1"));
    expect(challenge).not.toHaveBeenCalled();
    expect(force).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("Shift+Enter 不发送（交给换行默认行为）", () => {
    let created = 0;
    server.use(
      http.post("*/conversations/:id/runs", () => {
        created += 1;
        return HttpResponse.json({}, { status: 201 });
      }),
    );
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "两行" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(created).toBe(0);
  });
});
