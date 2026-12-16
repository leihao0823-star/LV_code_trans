import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { API, server } from "./msw";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App } from "../../src/app/App";
import { SettingsRoute } from "../../src/app/SettingsRoute";
import { RunRuntime } from "../../src/app/runtime/RunRuntime";
import type { ComponentProps, ComponentType } from "react";
import { WorkspaceShell } from "../../src/app/WorkspaceShell";
import { initialProjection, useRunsStore } from "../../src/stores/runs";
import { useSessionStore } from "../../src/stores/session";
import { useUiStore } from "../../src/stores/ui";
import { openRunStream } from "../../src/transport/sse";

const routeLoader = vi.hoisted(() => ({
  load: undefined as (() => Promise<{ SettingsPage: ComponentType }>) | undefined,
}));
vi.mock("../../src/app/SettingsRoute", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../src/app/SettingsRoute")>();
  return {
    ...original,
    SettingsRoute: (props: ComponentProps<typeof original.SettingsRoute>) =>
      <original.SettingsRoute {...props} loadPage={props.loadPage ?? routeLoader.load} />,
  };
});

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
  window.localStorage.removeItem("lv-agent-workspace-projects-v1");
  routeLoader.load = undefined;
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
  it("窄屏会话菜单 Escape 只关闭顶层菜单并恢复侧栏操作焦点", async () => {
    window.innerWidth = 400;
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "展开侧栏" }));
    const action = screen.getByRole("button", { name: "会话操作 会话一" });
    action.focus();
    fireEvent.click(action);
    expect(screen.getByRole("menuitem", { name: "重命名" })).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "会话导航" })).toBeInTheDocument();
    expect(action).toHaveFocus();
    fireEvent.keyDown(action, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "会话导航" })).not.toBeInTheDocument();
  });

  it("清空侧栏搜索恢复会话列表和输入焦点，不改变当前会话", async () => {
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "搜索会话" }));
    const search = screen.getByRole("searchbox", { name: "筛选已加载会话" });
    fireEvent.change(search, { target: { value: "不存在的会话" } });
    expect(screen.queryByRole("button", { name: "会话一" })).not.toBeInTheDocument();
    expect(screen.getByText("已加载会话中没有匹配结果。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "清空会话筛选" }));
    expect(search).toHaveValue("");
    expect(search).toHaveFocus();
    expect(screen.getByRole("button", { name: "会话一" })).toHaveAttribute("aria-current", "true");
    expect(screen.queryByRole("button", { name: "清空会话筛选" })).not.toBeInTheDocument();
    expect(useUiStore.getState().selectedConversationId).toBe("conv-1");
  });

  it("选择文件夹默认填入名称，创建项目不创建会话，项目新对话输入框也不预填附件", async () => {
    const implicitCreate = vi.fn();
    const createChat = vi.fn();
    let projects: { id: string; name: string; folder: string; conversation_ids: string[] }[] = [];
    server.use(
      http.get(`${API}/projects`, () => HttpResponse.json({ items: projects })),
      http.post(`${API}/conversations`, () => { implicitCreate(); return HttpResponse.json({}, { status: 500 }); }),
      http.post(`${API}/projects/folders`, () => HttpResponse.json({ selection_id: "selected-folder", display_name: "MotorControl", source_path: "C:/workspace/MotorControl" })),
      http.post(`${API}/projects`, async ({ request }) => {
        expect(await request.json()).toEqual({ name: "MotorControl", selection_id: "selected-folder" });
        projects = [{ id: "project-1", name: "MotorControl", folder: "MotorControl", conversation_ids: [] }];
        return HttpResponse.json(projects[0], { status: 201 });
      }),
      http.post(`${API}/projects/project-1/conversations`, () => {
        createChat(); projects = [{ ...projects[0]!, conversation_ids: ["conv-project"] }];
        return HttpResponse.json({ conversation: { id: "conv-project", title: "新对话", created_at: "2026-11-03", updated_at: "2026-11-03", revision: 1, deleted: false } }, { status: 201 });
      }),
      http.get(`${API}/conversations/conv-project`, () => HttpResponse.json({ id: "conv-project", title: "新对话", created_at: "2026-11-03", updated_at: "2026-11-03", revision: 1, deleted: false, draft_text: "", agent_mode: "auto", vi_permission_mode: "ask" })),
    );
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "创建项目" }));
    const dialog = screen.getByRole("dialog", { name: "创建项目" });
    fireEvent.click(within(dialog).getByRole("button", { name: "添加" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "项目名称" })).toHaveValue("MotorControl"));
    expect(implicitCreate).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "创建项目" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "创建项目" })).not.toBeInTheDocument());
    expect(useUiStore.getState().selectedConversationId).toBeNull();
    expect(createChat).not.toHaveBeenCalled();
    expect(implicitCreate).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "在MotorControl中新建对话" }));
    await waitFor(() => expect(useUiStore.getState().selectedConversationId).toBe("conv-project"));
    expect(createChat).toHaveBeenCalledTimes(1);
    expect(screen.getAllByText("MotorControl")).toHaveLength(1);
  });

  it("手动项目名不被文件夹名覆盖，取消选择只释放选择票据", async () => {
    const implicitCreate = vi.fn();
    const discard = vi.fn();
    server.use(
      http.post(`${API}/conversations`, () => { implicitCreate(); return HttpResponse.json({}, { status: 500 }); }),
      http.post(`${API}/projects/folders`, () => HttpResponse.json({ selection_id: "selected-folder", display_name: "Arrays", source_path: "C:/workspace/Arrays" })),
      http.delete(`${API}/projects/folders/selected-folder`, () => { discard(); return HttpResponse.json({ discarded: true }); }),
    );
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "创建项目" }));
    const dialog = screen.getByRole("dialog", { name: "创建项目" });
    fireEvent.change(screen.getByRole("textbox", { name: "项目名称" }), { target: { value: "我的项目" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "添加" }));
    await waitFor(() => expect(within(dialog).getByText("C:/workspace/Arrays")).toBeInTheDocument());
    expect(screen.getByRole("textbox", { name: "项目名称" })).toHaveValue("我的项目");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "创建项目" })).not.toBeInTheDocument());
    expect(discard).toHaveBeenCalledTimes(1);
    expect(implicitCreate).not.toHaveBeenCalled();
    expect(useUiStore.getState().selectedConversationId).toBe("conv-1");
  });

  it("编辑项目能区分同名目录，取消保留原目录，保存后保留当前对话", async () => {
    let name = "Demo";
    const discard = vi.fn();
    server.use(
      http.get(`${API}/projects`, () => HttpResponse.json({ items: [{ id: "p", name, folder: "Demo", conversation_ids: ["conv-1"] }] })),
      http.get(`${API}/projects/p`, () => HttpResponse.json({ id: "p", name, source_path: "C:/old/Demo", revision: 1 })),
      http.post(`${API}/projects/folders`, () => HttpResponse.json({ selection_id: "picked", display_name: "Demo", source_path: "D:/new/Demo" })),
      http.delete(`${API}/projects/folders/picked`, () => { discard(); return HttpResponse.json({ discarded: true }); }),
      http.patch(`${API}/projects/p`, async ({ request }) => {
        expect(await request.json()).toEqual({ name: "Updated", selection_id: "picked", expected_revision: 1 });
        name = "Updated"; return HttpResponse.json({ id: "p", name, source_path: "D:/new/Demo", revision: 2 });
      }),
    );
    await renderWorkbench();
    for (const action of ["取消", "保存项目"]) {
      fireEvent.click(await screen.findByRole("button", { name: "编辑项目 Demo" }));
      const dialog = await screen.findByRole("dialog", { name: "编辑项目" });
      expect(within(dialog).getByText("C:/old/Demo")).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "更换目录" }));
      expect(await within(dialog).findByText("D:/new/Demo")).toBeInTheDocument();
      fireEvent.change(within(dialog).getByRole("textbox", { name: "项目名称" }), { target: { value: "Updated" } });
      fireEvent.click(within(dialog).getByRole("button", { name: action }));
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "编辑项目" })).not.toBeInTheDocument());
    }
    expect(discard).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("button", { name: "Updated" })).toBeInTheDocument();
    expect(useUiStore.getState().selectedConversationId).toBe("conv-1");
  });

  it("空项目从服务端恢复，不依赖本地缓存或会话标题", async () => {
    server.use(http.get(`${API}/projects`, () => HttpResponse.json({ items: [{ id: "project-empty", name: "空项目", folder: "Arrays", conversation_ids: [] }] })));
    await renderWorkbench();
    expect(await screen.findByRole("button", { name: "空项目" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "在空项目中新建对话" })).toBeEnabled();
  });

  it("新端口没有本地缓存时仍从会话列表恢复项目分组", async () => {
    server.use(http.get(`${API}/conversations`, () => HttpResponse.json({ items: [{
      id: "conv-project", title: "项目 · 电机项目", created_at: "2026-09-24T08:00:00+00:00",
      updated_at: "2026-09-24T08:00:00+00:00", revision: 0, deleted: false,
    }], next_cursor: null })));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = render(<QueryClientProvider client={client}><WorkspaceShell /></QueryClientProvider>);
    await waitFor(() => expect(container.querySelector(".wb-sidebar-project-name")).toHaveTextContent("电机项目"));
    expect(window.localStorage.getItem("lv-agent-workspace-projects-v1")).toBeNull();
  });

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
    expect(await screen.findByRole("heading", { name: "设置中心" })).toBeInTheDocument();
    expect(client.getQueryCache().find({ queryKey: ["conversations"] })?.isActive()).toBe(true);
    unmount(); client.clear();
  });

  it("footer 进入设置，会话选择与新建回到 workspace", async () => {
    const { container } = await renderWorkbench();
    const footer = screen.getByRole("navigation", { name: "全局导航" });
    const settings = within(footer).getByRole("button", { name: "设置" });
    fireEvent.click(settings);
    expect(await screen.findByRole("heading", { name: "设置中心" })).toBeInTheDocument();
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
    expect(await screen.findByRole("heading", { name: "设置中心" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "设置" })).toBeInTheDocument();
  });
});

function settingsLoad() {
  let resolve!: (module: { SettingsPage: ComponentType }) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<{ SettingsPage: ComponentType }>((yes, no) => { resolve = yes; reject = no; });
  return { load: vi.fn(() => promise), resolve, reject };
}

describe("设置代码的按需加载边界", () => {
  it("等待时显示可访问状态，成功后才挂载页面", async () => {
    const pending = settingsLoad();
    const Page = vi.fn(() => <h1>已加载设置页面</h1>);
    render(<SettingsRoute loadPage={pending.load} />);
    expect(screen.getByRole("status")).toHaveTextContent("正在加载设置");
    expect(screen.getByRole("button", { name: "返回工作区" })).toBeEnabled();
    expect(Page).not.toHaveBeenCalled();
    expect(pending.load).toHaveBeenCalledTimes(1);
    await act(async () => { pending.resolve({ SettingsPage: Page }); });
    expect(screen.getByRole("heading", { name: "已加载设置页面" })).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("拒绝局部显示固定错误，可返回且不自动重试或输出异常内容", async () => {
    useUiStore.setState({ page: "settings" });
    const pending = settingsLoad();
    render(<SettingsRoute loadPage={pending.load} />);
    await act(async () => { pending.reject(new Error("private diagnostic must not render")); });
    expect(screen.getByRole("alert")).toHaveTextContent("设置页面加载失败");
    expect(screen.queryByText(/private diagnostic/)).not.toBeInTheDocument();
    expect(pending.load).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "返回工作区" }));
    expect(useUiStore.getState().page).toBe("workspace");
    expect(pending.load).toHaveBeenCalledTimes(1);
  });

  it("显式重试只再加载一次，连续失败仍可离开", async () => {
    const first = settingsLoad(); const second = settingsLoad();
    const load = vi.fn().mockImplementationOnce(first.load).mockImplementationOnce(second.load);
    render(<SettingsRoute loadPage={load} />);
    await act(async () => { first.reject(new Error("first")); });
    fireEvent.click(screen.getByRole("button", { name: "重试加载设置" }));
    expect(screen.getByRole("status")).toHaveTextContent("正在加载设置");
    expect(load).toHaveBeenCalledTimes(2);
    await act(async () => { second.reject(new Error("cached module failure")); });
    expect(screen.getByRole("alert")).toHaveTextContent("设置页面加载失败");
    expect(screen.getByRole("button", { name: "返回工作区" })).toBeEnabled();
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("显式重试成功才挂载新页面，不重复调用组件函数作为state updater", async () => {
    const first = settingsLoad(); const second = settingsLoad();
    const load = vi.fn().mockImplementationOnce(first.load).mockImplementationOnce(second.load);
    const Page = vi.fn(() => <h1>重试后的设置</h1>);
    render(<SettingsRoute loadPage={load} />);
    await act(async () => { first.reject(new Error("offline")); });
    fireEvent.click(screen.getByRole("button", { name: "重试加载设置" }));
    expect(Page).not.toHaveBeenCalled();
    await act(async () => { second.resolve({ SettingsPage: Page }); });
    expect(screen.getByRole("heading", { name: "重试后的设置" })).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each(["resolve", "reject"] as const)("离开重入丢弃旧attempt的迟到%s", async (outcome) => {
    const old = settingsLoad(); const current = settingsLoad();
    const OldPage = vi.fn(() => <h1>旧页面不应出现</h1>);
    const CurrentPage = () => <h1>当前设置页面</h1>;
    const view = render(<SettingsRoute key="old" loadPage={old.load} />);
    view.rerender(<SettingsRoute key="current" loadPage={current.load} />);
    await act(async () => {
      if (outcome === "resolve") old.resolve({ SettingsPage: OldPage });
      else old.reject(new Error("retired failure"));
    });
    expect(screen.getByRole("status")).toHaveTextContent("正在加载设置");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(OldPage).not.toHaveBeenCalled();
    await act(async () => { current.resolve({ SettingsPage: CurrentPage }); });
    expect(screen.getByRole("heading", { name: "当前设置页面" })).toBeInTheDocument();
    expect(OldPage).not.toHaveBeenCalled();
  });

  it("等待和失败不终止应用级运行订阅，投影仍可推进", async () => {
    const pending = settingsLoad();
    useSessionStore.setState({ phase: "ready" });
    useUiStore.setState({ page: "settings" });
    useRunsStore.getState().beginTail("conv-1", "run-loading-settings", {
      ...initialProjection(), status: "running", text: "进入设置前",
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(<QueryClientProvider client={client}><RunRuntime /><SettingsRoute loadPage={pending.load} /></QueryClientProvider>);
    await waitFor(() => expect(openRunStream).toHaveBeenCalledTimes(1));
    const signal = vi.mocked(openRunStream).mock.calls[0]![0].signal;
    expect(signal?.aborted).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent("正在加载设置");
    await act(async () => { pending.reject(new Error("chunk failed")); });
    expect(screen.getByRole("alert")).toHaveTextContent("设置页面加载失败");
    act(() => useRunsStore.getState().replaceProjection("run-loading-settings", {
      ...initialProjection(), status: "running", text: "故障期间的新文本",
    }));
    expect(useRunsStore.getState().tails["run-loading-settings"]?.projection.text).toBe("故障期间的新文本");
    expect(signal?.aborted).toBe(false);
    expect(openRunStream).toHaveBeenCalledTimes(1);
    view.unmount(); client.clear();
  });

  it.each(["resolve", "reject"] as const)("认证锁定卸载未完成加载并丢弃迟到%s", async (outcome) => {
    const pending = settingsLoad();
    const Page = vi.fn(() => <h1>锁定后不得出现的设置</h1>);
    routeLoader.load = pending.load;
    await renderWorkbench();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    expect(screen.getByRole("status")).toHaveTextContent("正在加载设置");
    expect(pending.load).toHaveBeenCalledTimes(1);
    act(() => useSessionStore.getState().lock("测试认证失效"));
    await act(async () => {
      if (outcome === "resolve") pending.resolve({ SettingsPage: Page });
      else pending.reject(new Error("late locked failure"));
    });
    expect(useSessionStore.getState().phase).toBe("locked");
    expect(Page).not.toHaveBeenCalled();
    expect(screen.queryByRole("heading", { name: "设置中心" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "返回工作区" })).not.toBeInTheDocument();
    expect(screen.queryByText("工作台出现异常")).not.toBeInTheDocument();
  });
});

it("首页模板仅填入新对话草稿，保留原有草稿", async () => {
  useUiStore.setState({ selectedConversationId: null });
  server.use(
    http.get(API + "/conversations/conv-new", () => HttpResponse.json({
      id: "conv-new", title: "新对话", created_at: "2026-12-12", updated_at: "2026-12-12",
      revision: 0, deleted: false, draft_text: "", agent_mode: "auto", vi_permission_mode: "ask",
    })),
    http.get(API + "/conversations/conv-new/messages", () => HttpResponse.json({
      items: [], next_before_ordinal: null,
    })),
  );
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: /逐帧追踪/ }));
  const input = await screen.findByRole("textbox", { name: "消息输入" });
  await waitFor(() => expect(input).toHaveValue("逐帧说明读哪些输入、做哪些转换、最后写到哪里"));
  expect(screen.queryByRole("group", { name: "任务模板" })).not.toBeInTheDocument();
  expect(useRunsStore.getState().activeByConversation["conv-new"]).toBeUndefined();
  fireEvent.change(input, { target: { value: "" } });
  fireEvent.click(await screen.findByRole("button", { name: /分析 VI 逻辑/ }));
  expect(input).toHaveValue("分析这个 VI 的逻辑");
});
