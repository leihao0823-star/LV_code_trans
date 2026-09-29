import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../../src/app/App";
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

  it("设置切换不卸载未保存输入，并恢复右栏偏好且不重复显示关闭入口", async () => {
    const { container } = await renderWorkbench();
    const input = screen.getByRole("textbox", { name: "消息输入" });
    fireEvent.change(input, { target: { value: "尚未到防抖保存时间的草稿" } });
    fireEvent.click(screen.getByRole("button", { name: "展开详情面板" }));
    expect(screen.getByRole("button", { name: "收起右栏" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "展开详情面板" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    expect(input).toBeInTheDocument();
    expect(input).not.toBeVisible();
    expect(container.querySelector(".wb-workspace")).toHaveAttribute("hidden");
    expect(screen.queryByRole("textbox", { name: "消息输入" })).not.toBeInTheDocument();
    expect(screen.queryByRole("complementary", { name: "详情面板" })).not.toBeInTheDocument();
    expect(useUiStore.getState().rightPaneOpen).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "返回工作区" }));
    expect(screen.getByRole("textbox", { name: "消息输入" })).toBe(input);
    expect(input).toHaveValue("尚未到防抖保存时间的草稿");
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

  it("窄屏点击设置后关闭 overlay，露出页面并保留 rail 入口", async () => {
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      matches: query === "(max-width: 880px)", media: query, onchange: null,
      addListener: () => undefined, removeListener: () => undefined,
      addEventListener: () => undefined, removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }));
    const { container } = await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    expect(container.querySelector(".wb-app")).toHaveAttribute("data-sidebar", "closed");
    expect(screen.getByRole("heading", { name: "设置中心" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "设置" })).toBeInTheDocument();
  });
});
