import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { delay, http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { SettingsPage } from "../../src/features/settings/SettingsPage";
import type { SettingsSnapshotDto, SettingsUpdateRequest } from "../../src/contracts/api";
import { useUiStore } from "../../src/stores/ui";
import { API, chatSnapshot, server, settingsHandlers } from "./msw";

function mount(cached?: SettingsSnapshotDto): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } } });
  if (cached !== undefined) client.setQueryData(["settings", "chat"], cached);
  render(<QueryClientProvider client={client}><SettingsPage /></QueryClientProvider>);
  return client;
}
const change = (label: string, value: string): void => { fireEvent.change(screen.getByLabelText(label), { target: { value } }); };
const click = (name: string): void => { fireEvent.click(screen.getByRole("button", { name })); };

beforeEach(() => {
  server.use(...settingsHandlers());
  useUiStore.setState({ page: "settings", selectedConversationId: "conv-1" });
});

describe("精简设置导航", () => {
  it("只显示外观与模型连接，保留聊天配置编辑入口", async () => {
    mount(); await screen.findByLabelText("服务商");
    expect(screen.getByRole("button", { name: "外观" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "模型与连接" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Agent 与技能" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "转换配置状态" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("推理强度")).toHaveValue("high");
  });

  it("聊天草稿仍拦截离开设置", async () => {
    mount(); await screen.findByLabelText("服务商");
    change("推理强度", "low"); click("返回工作区");
    expect(useUiStore.getState().pendingNavigation).toEqual({ page: "workspace" });
    act(() => useUiStore.getState().dismissNavigation());
    expect(screen.getByLabelText("推理强度")).toHaveValue("low");
  });
});

describe("一级设置中心", () => {
  it("冷载入与已有缓存首次挂载均初始化完整的受控表单", async () => {
    mount(chatSnapshot());
    expect(screen.getByLabelText("服务商")).toHaveValue("GLM");
    expect(screen.getByLabelText("模型")).toHaveValue("a-reasoner");
    expect(screen.getByLabelText("协议")).toHaveValue("openai");
    expect(screen.getByLabelText("推理强度")).toHaveValue("high");
    expect(screen.getByLabelText("启用 Thinking")).toBeChecked();
    fireEvent.click(screen.getByText(/API 密钥 ·/));
    expect(screen.getByLabelText("新 API 密钥")).toHaveAttribute("type", "password");
    expect(screen.getByRole("button", { name: "保存聊天配置" })).toBeDisabled();
  });

  it("从服务器目录切换服务商，联动模型、地址、协议和能力", async () => {
    mount();
    await screen.findByLabelText("服务商");
    fireEvent.click(screen.getByText(/API 密钥 ·/));
    change("服务商", "GPT");
    expect(screen.getByLabelText("模型")).toHaveValue("b-chat");
    expect(screen.getByLabelText("服务地址（Base URL）")).toHaveValue("https://b.example/v1");
    expect(screen.getByLabelText("启用 Thinking")).not.toBeChecked();
    expect(screen.getByLabelText("启用 Thinking")).toBeDisabled();
    expect(screen.getByLabelText("新 API 密钥")).toBeDisabled();
    click("保存聊天配置");
    await screen.findByText(/聊天配置已保存/);
    expect(screen.getByLabelText("新 API 密钥")).toBeEnabled();
  });

  it("自定义模型与布尔、协议和effort使用正确wire类型并接纳canonical响应", async () => {
    let submitted: SettingsUpdateRequest | undefined;
    server.use(http.patch(`${API}/settings/chat`, async ({ request }) => {
      submitted = await request.json() as SettingsUpdateRequest;
      return HttpResponse.json({ ...chatSnapshot(), revision: 1, fields: { ...submitted.fields, model: "canonical-custom" } });
    }));
    mount(); await screen.findByLabelText("模型");
    change("模型", "__custom__"); change("自定义模型 ID", "my-custom");
    change("协议", "anthropic"); change("推理强度", "low");
    fireEvent.click(screen.getByLabelText("启用 Thinking"));
    click("保存聊天配置");
    await screen.findByText(/聊天配置已保存/);
    expect(submitted).toMatchObject({ expected_revision: 0, fields: { model: "my-custom", protocol: "anthropic", reasoning_effort: "low", thinking_enabled: false } });
    expect(screen.getByLabelText("自定义模型 ID")).toHaveValue("canonical-custom");
  });

  it("后台refetch不覆盖dirty草稿，409显式刷新后重新应用保留草稿", async () => {
    const client = mount(); await screen.findByLabelText("服务商");
    change("服务地址（Base URL）", "http://localhost:8123/v1");
    server.use(http.patch(`${API}/settings/chat`, () => HttpResponse.json({ error: { code: "stale_revision", message: "版本冲突", retryable: false, request_id: null } }, { status: 409 })));
    click("保存聊天配置"); await screen.findByText(/本地草稿已保留/);
    const latest = { ...chatSnapshot(), revision: 2 };
    server.use(http.get(`${API}/settings/chat`, () => HttpResponse.json(latest)));
    await act(async () => { await client.invalidateQueries({ queryKey: ["settings", "chat"] }); });
    expect(screen.getByLabelText("服务地址（Base URL）")).toHaveValue("http://localhost:8123/v1");
    expect(screen.getByRole("button", { name: "重新应用草稿" })).toBeDisabled();
    click("刷新最新配置");
    await waitFor(() => expect(screen.getByRole("button", { name: "重新应用草稿" })).toBeEnabled());
    click("重新应用草稿");
    let revision = -1;
    server.use(http.patch(`${API}/settings/chat`, async ({ request }) => {
      const body = await request.json() as SettingsUpdateRequest; revision = body.expected_revision;
      return HttpResponse.json({ ...latest, revision: 3, fields: body.fields });
    }));
    click("保存聊天配置"); await screen.findByText(/聊天配置已保存/);
    expect(revision).toBe(2);
  });

  it("密钥隔离、CAS、清空输入，且不进入query/mutation缓存或localStorage", async () => {
    const client = mount(); await screen.findByLabelText("服务商"); fireEvent.click(screen.getByText(/API 密钥 ·/));
    change("新 API 密钥", "only-in-password-field"); click("保存密钥");
    await screen.findByText("密钥已保存");
    expect(screen.getByLabelText("新 API 密钥")).toHaveValue("");
    await screen.findByText(/当前服务已配置密钥/);
    expect(JSON.stringify(client.getQueryCache().getAll().map((item) => item.state))).not.toContain("only-in-password-field");
    expect(JSON.stringify(client.getMutationCache().getAll().map((item) => item.state))).not.toContain("only-in-password-field");
    expect(JSON.stringify(window.localStorage)).not.toContain("only-in-password-field");
    change("服务商", "GPT");
    expect(screen.getByRole("button", { name: "保存密钥" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "清除密钥" })).toBeDisabled();
    click("保存聊天配置"); await screen.findByText(/聊天配置已保存/);
    expect(screen.getByText(/当前服务未配置密钥/)).toBeInTheDocument();
    change("服务商", "GLM"); click("保存聊天配置"); await screen.findByText(/聊天配置已保存/);
    expect(screen.getByText(/当前服务已配置密钥/)).toBeInTheDocument();
    click("清除密钥"); await screen.findByText("密钥已清除");
    await screen.findByText(/当前服务未配置密钥/);
  });

  it("secret请求携带已保存CAS，期间不能切范围，409不泄漏密码", async () => {
    let revision: number | undefined;
    server.use(http.put(`${API}/settings/chat/secret`, async ({ request }) => {
      const body = await request.json() as { expected_revision: number };
      revision = body.expected_revision;
      await delay(80);
      return HttpResponse.json({ error: { code: "stale_revision", message: "do-not-render-secret", retryable: false, request_id: null } }, { status: 409 });
    }));
    const client = mount(); await screen.findByLabelText("服务商"); fireEvent.click(screen.getByText(/API 密钥 ·/));
    change("新 API 密钥", "do-not-render-secret"); click("保存密钥");
    expect(screen.getByRole("button", { name: "外观" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "返回工作区" })).toBeDisabled();
    await screen.findByText(/服务配置已变更，密钥未写入/);
    expect(revision).toBe(0);
    expect(screen.getByLabelText("新 API 密钥")).toHaveValue("");
    expect(screen.queryByText("do-not-render-secret")).not.toBeInTheDocument();
    expect(client.getMutationCache().getAll()).toHaveLength(0);
  });

  it("切section保留非敏感草稿但清除密码", async () => {
    mount(); await screen.findByLabelText("服务商");
    fireEvent.click(screen.getByText(/API 密钥 ·/));
    change("新 API 密钥", "unsaved-sensitive");
    change("推理强度", "low");
    click("外观");
    expect(screen.getByLabelText("主题")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "保存聊天配置" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "保存密钥" })).not.toBeInTheDocument();
    click("模型与连接");
    expect(screen.getByLabelText("推理强度")).toHaveValue("low");
    expect(screen.getByLabelText("新 API 密钥")).toHaveValue("");
    click("外观"); change("主题", "dark");
    expect(useUiStore.getState().theme).toBe("dark");
    click("返回工作区");
    expect(useUiStore.getState().page).toBe("settings");
    expect(useUiStore.getState().pendingNavigation).toEqual({ page: "workspace" });
    act(() => useUiStore.getState().dismissNavigation());
    expect(screen.getByLabelText("主题")).toHaveValue("dark");
    click("模型与连接");
    expect(screen.getByLabelText("推理强度")).toHaveValue("low");
    click("返回工作区");
    act(() => useUiStore.getState().confirmNavigation());
    expect(useUiStore.getState().page).toBe("workspace");
    expect(useUiStore.getState().selectedConversationId).toBe("conv-1");
  });

  it("保存期间禁止切section或返回，提交范围固定chat", async () => {
    server.use(http.patch(`${API}/settings/chat`, async ({ request }) => {
      await delay(80);
      const body = await request.json() as SettingsUpdateRequest;
      return HttpResponse.json({ ...chatSnapshot(), revision: 1, fields: body.fields });
    }));
    mount(); await screen.findByLabelText("推理强度"); change("推理强度", "low"); click("保存聊天配置");
    expect(screen.getByRole("button", { name: "外观" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "返回工作区" })).toBeDisabled();
    await screen.findByText(/聊天配置已保存/);
    click("外观"); expect(screen.getByLabelText("主题")).toBeInTheDocument();
    expect(screen.queryByText(/聊天配置已保存/)).not.toBeVisible();
  });
});
