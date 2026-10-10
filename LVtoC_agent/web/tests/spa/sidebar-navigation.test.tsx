import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { API, server } from "./msw";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App } from "../../src/app/App";
import { WorkspaceShell } from "../../src/app/WorkspaceShell";
import { initialProjection, useRunsStore } from "../../src/stores/runs";
import { useSessionStore } from "../../src/stores/session";
import { useUiStore } from "../../src/stores/ui";
import { openRunStream } from "../../src/transport/sse";

// Shell 回归隔离设置内部表单；真实 SettingsPage 的契约另由 settings-page 覆盖。
vi.mock("../../src/features/settings/SettingsPage", () => ({
  SettingsPage: () => (
    <section className="wb-main wb-settings-page">
      <h1>设置中心</h1>
      <button onClick={() => useUiStore.getState().setPage("workspace")}>返回工作区</button>
    </section>
  ),
}));
vi.mock("../../src/transport/sse", () => ({ openRunStream: vi.fn() }));

beforeEach(() => {
  window.location.hash = "#bootstrap=nonce-0123456789abcdef";
  useSessionStore.setState({ phase: "boot", launchSession: null, lockReason: null });
  useUiStore.setState({ page: "workspace", selectedConversationId: "conv-1", rightPaneOpen: false });
  useRunsStore.setState({ tails: {}, activeByConversation: {} });
  vi.mocked(openRunStream).mockImplementation(async ({ signal }) => ({
    wait: () => new Promise((resolve) => {
      signal?.addEventListener("abort", () => { resolve("aborted"); }, { once: true });
    }),
    lastSequence: () => 0,
    done: () => false,
  }));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.mocked(openRunStream).mockClear();
  window.location.hash = "";
});

async function renderWorkbench() {
  const result = render(<App />);
  await screen.findByRole("textbox", { name: "消息输入" });
  return result;
}

describe("一级页面与侧栏导航", () => {
  it("关闭的窄屏侧栏仍保留活动发现 observer，设置页也能发现后台运行", async () => {
    window.innerWidth = 400;
    useUiStore.setState({ selectedConversationId: null });
    let active = false;
    server.use(http.get(`${API}/conversations`, () => HttpResponse.json({ items: [{
      id: "conv-background", title: "后台会话", created_at: "2026-10-01T08:00:00+08:00",
      updated_at: "2026-10-01T08:00:00+08:00", revision: 0, deleted: false,
      active_run: active ? { request_id: "run-background", status: "running", phase: "reply", last_sequence: 1 } : null,
      has_pending_approval: false,
    }], next_cursor: null })));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { unmount } = render(<QueryClientProvider client={client}><WorkspaceShell /></QueryClientProvider>);
    await waitFor(() => expect(client.getQueryState(["conversations"])?.status).toBe("success"));
    expect(screen.queryByRole("dialog", { name: "会话导航" })).not.toBeInTheDocument();
    expect(client.getQueryCache().find({ queryKey: ["conversations"] })?.isActive()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    active = true;
    await act(async () => { await client.invalidateQueries({ queryKey: ["conversations"] }); });
    expect(useRunsStore.getState().activeByConversation["conv-background"]).toBe("run-background");
    expect(screen.getByRole("heading", { name: "设置中心" })).toBeInTheDocument();
    expect(client.getQueryCache().find({ queryKey: ["conversations"] })?.isActive()).toBe(true);
    unmount(); client.clear();
  });

  it("footer 进入设置，会话选择与新建回到 workspace", async () => {
    const { container } = await renderWorkbench();
    const footer = screen.getByRole("navigation", { name: "全局导航" });
    const settings = within(footer).getByRole("button", { name: "设置" });
    fireEvent.click(settings);
    expect(screen.getByRole("heading", { name: "设置中心" })).toBeInTheDocument();
    expect(settings).toHaveAttribute("aria-current", "page");
    expect(screen.queryByRole("button", { name: "打开设置" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "展开详情面板" })).not.toBeInTheDocument();
    expect(container.querySelector(".wb-floating-actions")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "会话一" }));
    expect(useUiStore.getState().page).toBe("workspace");
    expect(settings).not.toHaveAttribute("aria-current");
    fireEvent.click(settings);
    fireEvent.click(screen.getByRole("button", { name: "新对话" }));
    await waitFor(() => {
      expect(useUiStore.getState().selectedConversationId).toBe("conv-new");
      expect(useUiStore.getState().page).toBe("workspace");
    });
  });

  it("折叠为窄 rail 后底部设置仍有可访问名称并可键盘激活", async () => {
    const { container } = await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "收起侧栏" }));
    expect(container.querySelector(".wb-app")).toHaveAttribute("data-sidebar", "closed");
    const rail = screen.getByRole("complementary", { name: "侧栏导航" });
    const settings = within(rail).getByRole("button", { name: "设置" });
    settings.focus();
    expect(settings).toHaveFocus();
    // 原生 button 的 click 同时是浏览器 Enter/Space 默认激活动作。
    fireEvent.click(settings);
    expect(settings).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "展开侧栏" })).toBeInTheDocument();
  });

  it("设置切换卸载视图但保留未保存草稿和右栏偏好", async () => {
    const { container } = await renderWorkbench();
    const input = screen.getByRole("textbox", { name: "消息输入" });
    fireEvent.change(input, { target: { value: "尚未到防抖保存时间的草稿" } });
    fireEvent.click(screen.getByRole("button", { name: "展开详情面板" }));
    expect(screen.getByRole("button", { name: "收起右栏" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "展开详情面板" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    expect(input).not.toBeInTheDocument();
    expect(container.querySelector(".wb-workspace")).toBeNull();
    expect(screen.queryByRole("textbox", { name: "消息输入" })).not.toBeInTheDocument();
    expect(screen.queryByRole("complementary", { name: "详情面板" })).not.toBeInTheDocument();
    expect(useUiStore.getState().rightPaneOpen).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "返回工作区" }));
    const restored = await screen.findByRole("textbox", { name: "消息输入" });
    expect(restored).not.toBe(input);
    expect(restored).toHaveValue("尚未到防抖保存时间的草稿");
    expect(screen.getByRole("complementary", { name: "详情面板" })).toBeInTheDocument();
  });

  it("settings 期间活动 run 订阅不被取消，投影更新在返回后可见", async () => {
    await renderWorkbench();
    act(() => {
      useRunsStore.getState().beginTail("conv-1", "run-live", {
        ...initialProjection(), status: "running", text: "运行中的文本",
      });
    });
    await waitFor(() => { expect(openRunStream).toHaveBeenCalledTimes(1); });
    const signal = vi.mocked(openRunStream).mock.calls[0]?.[0].signal;
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    expect(signal?.aborted).toBe(false);
    act(() => {
      useRunsStore.getState().replaceProjection("run-live", {
        ...initialProjection(), status: "running", text: "设置期间继续收到的文本",
      });
    });
    fireEvent.click(screen.getByRole("button", { name: "返回工作区" }));
    expect(await screen.findByText("设置期间继续收到的文本")).toBeInTheDocument();
    expect(openRunStream).toHaveBeenCalledTimes(1);
    expect(useUiStore.getState().selectedConversationId).toBe("conv-1");
  });

  it("dirty 设置先确认离开，新建/删除不提前产生副作用", async () => {
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    act(() => useUiStore.getState().setSettingsGuard(true, false));
    expect(screen.getByRole("button", { name: "新对话" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "删除会话 会话一" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "会话一" }));
    const leaveDialog = screen.getByRole("dialog", { name: "离开未保存的设置？" });
    expect(leaveDialog).toBeInTheDocument();
    expect(leaveDialog).toHaveTextContent("设置有未保存修改");
    expect(leaveDialog).not.toHaveTextContent("聊天配置有未保存修改");
    expect(useUiStore.getState().page).toBe("settings");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(useUiStore.getState().page).toBe("settings");
    fireEvent.click(screen.getByRole("button", { name: "会话一" }));
    fireEvent.click(screen.getByRole("button", { name: "放弃修改并离开" }));
    await screen.findByRole("textbox", { name: "消息输入" });
    expect(useUiStore.getState().settingsDirty).toBe(false);
  });

  it("导航抽屉在放大后关闭，再缩小不会自行重新打开", async () => {
    window.innerWidth = 400;
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "展开侧栏" }));
    expect(screen.getByRole("dialog", { name: "会话导航" })).toBeInTheDocument();
    act(() => { window.innerWidth = 1440; window.dispatchEvent(new Event("resize")); });
    expect(screen.queryByRole("dialog", { name: "会话导航" })).not.toBeInTheDocument();
    act(() => { window.innerWidth = 400; window.dispatchEvent(new Event("resize")); });
    expect(screen.queryByRole("dialog", { name: "会话导航" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "展开侧栏" })).toBeInTheDocument();
  });

  it("窄屏点击设置后关闭 overlay，露出页面并保留 rail 入口", async () => {
    window.innerWidth = 400;
    const { container } = await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "展开侧栏" }));
    const drawer = screen.getByRole("dialog", { name: "会话导航" });
    expect(container).toHaveAttribute("inert");
    fireEvent.click(within(drawer).getByRole("button", { name: "设置" }));
    expect(screen.queryByRole("dialog", { name: "会话导航" })).not.toBeInTheDocument();
    expect(container).not.toHaveAttribute("inert");
    expect(container.querySelector(".wb-app")).toHaveAttribute("data-sidebar", "closed");
    expect(screen.getByRole("heading", { name: "设置中心" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "设置" })).toBeInTheDocument();
  });
});
