import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SettingsPage } from "../../src/features/settings/SettingsPage";
import type { ChatConnectionsDto, StorageSnapshotDto } from "../../src/contracts/api";
import { useUiStore } from "../../src/stores/ui";
import { api } from "../../src/transport/client";
import { API, connectionsSnapshot, SETTINGS_CATALOG, server, settingsHandlers } from "./msw";

function mount(cached?: ChatConnectionsDto): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } } });
  if (cached) client.setQueryData(["chat-connections"], cached);
  render(<QueryClientProvider client={client}><SettingsPage /></QueryClientProvider>);
  return client;
}
const change = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
async function addDraft(name = "My vendor", key = "synthetic-private-key") {
  click("添加配置"); change("配置名称", name); change("服务地址", "https://custom.example/v1"); change("API Key", key);
  await screen.findByRole("checkbox", { name: /A Reasoner/ });
}

beforeEach(() => {
  server.use(...settingsHandlers());
  useUiStore.setState({ page: "settings", selectedConversationId: "conv-1", settingsDirty: false, settingsBusy: false, pendingNavigation: null });
});
afterEach(() => vi.restoreAllMocks());

function storageSnapshot(): StorageSnapshotDto {
  return { revision: 1, policy: { cache_max_bytes: 536870912, cache_max_files: 2000, cache_max_units: 256,
    cache_ttl_seconds: 604800, workspace_max_bytes: 268435456, workspace_max_files: 4000,
    active_max_bytes: 1073741824, active_max_units: 64, orphan_grace_seconds: 86400, sweep_max_units: 64, sweep_max_seconds: 2, sweep_max_files: 256 },
    groups: Object.fromEntries(["active", "cache", "retained", "orphan", "deleting"].map((key) => [key, { units: 1, bytes: 1024, files: 2 }])),
    cleanup_failed: false };
}

it("edits storage policy with revision and reports real cleanup without deleting history", async () => {
  let snapshot = storageSnapshot(); let requested = false;
  server.use(http.get(`${API}/storage`, () => { requested = true; return HttpResponse.json(snapshot); }),
    http.patch(`${API}/storage/policy`, async ({ request }) => {
      const payload = await request.json() as { policy: StorageSnapshotDto["policy"]; expected_revision: number };
      expect(payload.expected_revision).toBe(1); expect(payload.policy.cache_max_files).toBe(3000);
      snapshot = { ...snapshot, revision: 2, policy: payload.policy }; return HttpResponse.json(snapshot);
    }), http.post(`${API}/storage/cleanup`, () => HttpResponse.json({ freed_bytes: 1048576, freed_files: 8,
      removed_units: 2, skipped_units: 1, failed_units: 0, pending: true })));
  mount(); await screen.findByRole("button", { name: "添加配置" });
  expect(requested).toBe(false); click("存储与缓存");
  await screen.findByLabelText("缓存文件数上限"); change("缓存文件数上限", "3000");
  expect(useUiStore.getState().settingsDirty).toBe(true);
  expect(screen.getByRole("button", { name: "清理解析缓存" })).toBeDisabled();
  click("保存存储配置"); await screen.findByText("存储配置已保存，空闲时按新配置自动回收。");
  expect(useUiStore.getState().settingsDirty).toBe(false); click("清理解析缓存");
  await screen.findByText(/已释放 1.00 MiB，8 个文件/);
  expect(screen.getByText(/剩余回收将在任务空闲后继续/)).toBeInTheDocument();
  expect(screen.getByText(/聊天记录、密钥、历史产物与已保留结果/)).toBeInTheDocument();
});

it("keeps storage edits on conflict and requires an explicit discard", async () => {
  const snapshot = storageSnapshot(); let changed = false;
  server.use(http.get(`${API}/storage`, () => HttpResponse.json({ ...snapshot, revision: changed ? 2 : 1 })),
    http.patch(`${API}/storage/policy`, () => { changed = true; return HttpResponse.json(
      { error: { code: "stale_revision", message: "存储配置已改变", retryable: false, request_id: null } }, { status: 409 }); }));
  mount(); click("存储与缓存"); await screen.findByLabelText("缓存文件数上限");
  change("缓存文件数上限", "3000"); click("保存存储配置");
  await screen.findByText("配置已在其他位置更新，请放弃本地修改后重新编辑。");
  expect(screen.getByLabelText("缓存文件数上限")).toHaveValue(3000);
  expect(screen.getByRole("button", { name: "保存存储配置" })).toBeDisabled();
  click("放弃修改"); expect(screen.getByLabelText("缓存文件数上限")).toHaveValue(2000);
});

it("shows independent configurations and unrestricted add fields with compact navigation", async () => {
  mount(); await screen.findByRole("button", { name: "添加配置" });
  expect(screen.getByRole("region", { name: "GLM 配置" })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Other Gateway 配置" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Agent 与技能" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "转换配置状态" })).not.toBeInTheDocument();
  click("添加配置");
  expect(screen.getByLabelText("配置名称").tagName).toBe("INPUT");
  expect(screen.queryByLabelText("服务商")).not.toBeInTheDocument();
  expect(screen.getByLabelText("API Key")).toHaveAttribute("type", "password");
});

it("warm cache opens existing fields and keeps reasoning options in settings only", async () => {
  mount(connectionsSnapshot());
  fireEvent.click(within(screen.getByRole("region", { name: "GLM 配置" })).getByRole("button", { name: "编辑配置" }));
  expect(screen.getByLabelText("配置名称")).toHaveValue("GLM");
  expect(screen.getByLabelText("服务地址")).toHaveValue("https://a.example/v1");
  expect(screen.getByLabelText("接口协议")).toHaveValue("openai");
  expect(screen.getByLabelText("默认推理强度")).toHaveValue("high");
  expect(screen.getByLabelText("启用 Thinking")).toBeChecked();
  expect(screen.getByLabelText("API Key")).toHaveValue("");
});

it("shares theme and density with the workspace and keeps the selected model tied to the active connection", async () => {
  const snapshot = connectionsSnapshot();
  mount(snapshot);
  const activeModel = snapshot.items.find((item) => item.id === snapshot.active_connection_id)?.models
    .find((model) => model.wire_id === snapshot.active_model);
  expect(activeModel).toBeDefined();
  expect(screen.getByText("当前聊天模型").closest("section")).toHaveTextContent(activeModel!.display_name);
  click("外观");
  fireEvent.click(screen.getByRole("radio", { name: "深色" }));
  fireEvent.click(screen.getByRole("radio", { name: "紧凑" }));
  expect(useUiStore.getState()).toMatchObject({ theme: "dark", density: "compact" });
  click("模型与连接"); click("外观");
  expect(screen.getByRole("radio", { name: "深色" })).toBeChecked();
  expect(screen.getByRole("radio", { name: "紧凑" })).toBeChecked();
});

it("automatically discovers, requires explicit checks and saves only selected models", async () => {
  const save = vi.spyOn(api, "saveConnection"); const client = mount();
  await screen.findByRole("button", { name: "添加配置" }); await addDraft();
  expect(screen.getByRole("button", { name: "保存配置" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: /A Basic/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: /B Chat/ })); click("保存配置");
  await screen.findByText(/配置已保存；/);
  expect(save.mock.calls[0]![0]).toMatchObject({ name: "My vendor", base_url: "https://custom.example/v1", secret: "synthetic-private-key", expected_revision: 0, expected_chat_revision: 0 });
  expect(save.mock.calls[0]![0].models.map((model) => model.wire_id)).toEqual(["a-basic", "b-chat"]);
  expect(client.getQueryData<ChatConnectionsDto>(["chat-connections"])?.active_model).toBe("a-reasoner");
  expect(within(screen.getByRole("region", { name: "My vendor 配置" })).queryByText("A Reasoner")).not.toBeInTheDocument();
});

it("supports separate named accounts on the same URL without changing the original key state", async () => {
  mount(); await screen.findByRole("button", { name: "添加配置" });
  click("添加配置"); change("配置名称", "Same endpoint second account"); change("服务地址", "https://a.example/v1"); change("API Key", "second-account-key");
  fireEvent.click(await screen.findByRole("checkbox", { name: /A Reasoner/ })); click("保存配置");
  await screen.findByText(/配置已保存；/);
  expect(within(screen.getByRole("region", { name: "GLM 配置" })).getByText(/未保存 API Key/)).toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Same endpoint second account 配置" })).getByText(/API Key 已保存/)).toBeInTheDocument();
});

it("keeps credentials out of query/mutation caches and browser preferences", async () => {
  const client = mount(); await screen.findByRole("button", { name: "添加配置" }); await addDraft();
  fireEvent.click(screen.getByRole("checkbox", { name: /A Reasoner/ })); click("保存配置"); await screen.findByText(/配置已保存；/);
  expect(screen.queryByLabelText("API Key")).not.toBeInTheDocument();
  const stored = JSON.stringify(client.getQueryCache().getAll().map((query) => query.state)) + JSON.stringify(client.getMutationCache().getAll()) + JSON.stringify(localStorage);
  expect(stored).not.toContain("synthetic-private-key");
});

it("nonsecret draft guards navigation while hiding a section clears the password", async () => {
  mount(); await screen.findByRole("button", { name: "添加配置" }); click("添加配置");
  change("配置名称", "Keep draft"); change("API Key", "discard-on-hide"); click("返回工作区");
  expect(useUiStore.getState().pendingNavigation).toEqual({ page: "workspace" });
  act(() => useUiStore.getState().dismissNavigation()); click("外观");
  await waitFor(() => expect(screen.getByLabelText("API Key")).toHaveValue(""));
  click("模型与连接"); expect(screen.getByLabelText("配置名称")).toHaveValue("Keep draft");
});

it("background refetch preserves local edits and stale revisions cannot save", async () => {
  const client = mount(); await screen.findByRole("button", { name: "添加配置" });
  fireEvent.click(within(screen.getByRole("region", { name: "GLM 配置" })).getByRole("button", { name: "编辑配置" }));
  change("配置名称", "Local draft");
  server.use(http.get(`${API}/settings/chat/connections`, () => HttpResponse.json({ ...connectionsSnapshot(), revision: 2 })));
  await act(async () => { await client.invalidateQueries({ queryKey: ["chat-connections"] }); });
  expect(screen.getByLabelText("配置名称")).toHaveValue("Local draft");
  expect(screen.getByRole("button", { name: "保存配置" })).toBeDisabled();
  expect(await screen.findByRole("alert")).toHaveTextContent(/配置已变更/);
});

it("409 uses a safe error, preserves the draft and never echoes credential text", async () => {
  server.use(http.post(`${API}/settings/chat/connections`, () => HttpResponse.json({ error: { code: "stale_revision", message: "synthetic-private-key", retryable: false } }, { status: 409 })));
  mount(); await screen.findByRole("button", { name: "添加配置" }); await addDraft();
  fireEvent.click(screen.getByRole("checkbox", { name: /A Reasoner/ })); click("保存配置");
  expect(await screen.findByRole("alert")).toHaveTextContent(/未覆盖其他修改/);
  expect(screen.queryByText("synthetic-private-key")).not.toBeInTheDocument();
  expect(screen.getByLabelText("配置名称")).toHaveValue("My vendor");
});

it("save ownership blocks section changes, cancellation and leaving until acceptance", async () => {
  let release!: (value: ChatConnectionsDto) => void;
  vi.spyOn(api, "saveConnection").mockReturnValue(new Promise((resolve) => { release = resolve; }));
  mount(); await screen.findByRole("button", { name: "添加配置" }); await addDraft();
  fireEvent.click(screen.getByRole("checkbox", { name: /A Reasoner/ })); click("保存配置");
  expect(screen.getByRole("button", { name: "外观" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "返回工作区" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "取消" })).toBeDisabled();
  await act(async () => { release({ ...connectionsSnapshot(), revision: 1 }); });
  await screen.findByText(/配置已保存；/); expect(screen.getByRole("button", { name: "外观" })).toBeEnabled();
});

it("discovery failure permits manual IDs without claiming remote success", async () => {
  server.use(http.post(`${API}/settings/chat/connections/discover`, () => HttpResponse.json({ models: [], source: "catalog", revision: 0, notice: "认证失败，请检查密钥。" })));
  const save = vi.spyOn(api, "saveConnection"); mount(); await screen.findByRole("button", { name: "添加配置" });
  click("添加配置"); change("配置名称", "Manual endpoint"); change("服务地址", "https://manual.example/v1");
  await screen.findByText(/认证失败/); expect(screen.queryByText(/已获取/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("手动添加模型 ID")); change("模型 ID", "exact-custom-wire"); click("添加模型"); click("保存配置");
  await screen.findByText(/配置已保存；/);
  expect(save.mock.calls[0]![0].models).toEqual([{ wire_id: "exact-custom-wire", display_name: "exact-custom-wire" }]);
});

it("late discovery responses cannot replace results for a changed address", async () => {
  let release!: (value: Awaited<ReturnType<typeof api.discoverConnection>>) => void;
  const discovery = vi.spyOn(api, "discoverConnection").mockImplementation((payload) => payload.base_url.includes("old.example") ? new Promise((resolve) => { release = resolve; }) : Promise.resolve({ models: [SETTINGS_CATALOG.models[2]!], source: "remote", notice: "", revision: 0 }));
  mount(); await screen.findByRole("button", { name: "添加配置" }); click("添加配置");
  change("配置名称", "Race"); change("服务地址", "https://old.example/v1"); change("API Key", "old-draft-key");
  await waitFor(() => expect(discovery).toHaveBeenCalledTimes(1));
  change("服务地址", "https://new.example/v1"); expect(screen.getByLabelText("API Key")).toHaveValue("");
  await screen.findByRole("checkbox", { name: /B Chat/ });
  await act(async () => { release({ models: [SETTINGS_CATALOG.models[0]!], source: "remote", notice: "", revision: 0 }); });
  expect(screen.queryByRole("checkbox", { name: /A Reasoner/ })).not.toBeInTheDocument();
  expect(discovery.mock.calls.at(-1)![0]).not.toHaveProperty("secret");
});

it("active configuration cannot be deleted; another configuration can be removed", async () => {
  mount(); await screen.findByRole("button", { name: "添加配置" });
  fireEvent.click(within(screen.getByRole("region", { name: "GLM 配置" })).getByRole("button", { name: "编辑配置" }));
  expect(screen.getByRole("button", { name: "删除配置" })).toBeDisabled(); click("取消");
  fireEvent.click(within(screen.getByRole("region", { name: "Other Gateway 配置" })).getByRole("button", { name: "编辑配置" }));
  click("删除配置"); await screen.findByText(/配置已保存；/);
  expect(screen.queryByRole("region", { name: "Other Gateway 配置" })).not.toBeInTheDocument();
});
