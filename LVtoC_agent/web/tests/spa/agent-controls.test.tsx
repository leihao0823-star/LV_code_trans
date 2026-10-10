import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ModeControls } from "../../src/features/composer/ModeControls";
import { useUiStore } from "../../src/stores/ui";
import { SkillControls } from "../../src/features/composer/SkillControls";
import { composerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { MarkdownMessage } from "../../src/features/transcript/MarkdownMessage";
import { api } from "../../src/transport/client";
import { ApiError } from "../../src/transport/http";
import type { ConversationDetailDto, SettingsUpdateRequest } from "../../src/contracts/api";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { ModelControls } from "../../src/features/composer/ModelControls";
import { Composer } from "../../src/features/composer/Composer";
import { Sidebar } from "../../src/features/sidebar/Sidebar";
import { ActiveTail, Transcript } from "../../src/features/transcript/Transcript";
import { initialProjection, useRunsStore } from "../../src/stores/runs";
import { API, agentSnapshot, chatSnapshot, server, settingsHandlers } from "./msw";

const conversation: ConversationDetailDto = { id: "conv-1", title: "会话一", created_at: "", updated_at: "", revision: 3,
  deleted: false, draft_text: "", agent_mode: "auto", vi_permission_mode: "ask", active_run: null, has_pending_approval: false };
afterEach(() => { composerController.reset(); vi.restoreAllMocks(); });

function mount(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
  return client;
}

beforeEach(() => {
  server.use(...settingsHandlers());
  useRunsStore.setState({ tails: {}, activeByConversation: {} });
});

it("loads remote models automatically and saves effort/model through CAS", async () => {
  const client = mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  const effort = await screen.findByLabelText("对话推理强度");
  fireEvent.change(effort, { target: { value: "0" } });
  expect(effort).toHaveValue("0");
  expect(effort).toHaveAttribute("aria-valuetext", "low");
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() => expect(client.getQueryData<{ fields: { reasoning_effort: string } }>(["settings", "chat"])?.fields.reasoning_effort).toBe("low"));
  const model = await screen.findByRole("radio", { name: /A Basic/ });
  fireEvent.click(model);
  expect(screen.getByRole("radio", { name: /A Basic/ })).toHaveAttribute("aria-checked", "true");
  expect(effort).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() => expect(client.getQueryData<{ fields: { model: string } }>(["settings", "chat"])?.fields.model).toBe("a-basic"));
  const data = client.getQueryData<{ fields: Record<string, unknown> }>(["settings", "chat"]);
  expect(data?.fields["reasoning_effort"]).toBe("off");
  expect(data?.fields["thinking_enabled"]).toBe(false);
});

it("retains catalog and displays discovery failure without inventing success", async () => {
  server.use(http.get(`${API}/settings/chat/models`, () => new HttpResponse(null, { status: 503 })));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByText("模型拉取不可用，显示内置目录。")).toBeInTheDocument();
  expect(screen.getByRole("radio", { name: /A Reasoner/ })).toHaveAttribute("aria-checked", "true");
});

it("search preserves the current/custom model and reports unknown capability", async () => {
  server.use(http.get(`${API}/settings/chat`, () => HttpResponse.json({ ...chatSnapshot(), fields: { ...chatSnapshot().fields, model: "custom-wire" } })));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.change(await screen.findByRole("searchbox", { name: "搜索模型" }), { target: { value: "not-found" } });
  expect(screen.getByRole("radio", { name: /custom-wire/ })).toHaveAttribute("aria-checked", "true");
  expect(screen.queryByRole("radio", { name: /A Basic/ })).not.toBeInTheDocument();
  expect(screen.getByText(/模型能力未知；/)).toBeInTheDocument();
});

it("empty service model lists preserve saved model and cannot claim known capability", async () => {
  server.use(http.get(`${API}/settings/chat/models`, () => HttpResponse.json({ models: [], source: "remote", revision: 0, notice: "" })));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByText("服务模型列表为空，保留已保存模型。")).toBeInTheDocument();
  expect(screen.getByRole("radio", { name: /a-reasoner/ })).toHaveAttribute("aria-checked", "true");
  expect(screen.getByText(/模型能力未知；/)).toBeInTheDocument();
});

it("active runs freeze model and policy edits but still expose their scope explanation", async () => {
  composerController.hydrate(conversation);
  mount(<><ModelControls busy onBusy={() => undefined} /><ModeControls conversation={conversation} busy onBusy={() => undefined} /></>);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByRole("radio", { name: /A Basic/ })).toBeDisabled();
  expect(screen.getByLabelText("对话推理强度")).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "关闭聊天模型与推理" }));
  fireEvent.click(screen.getByRole("button", { name: "Agent 模式" }));
  expect(screen.getByRole("radio", { name: /Plan/ })).toBeDisabled();
  expect(screen.getByRole("button", { name: /VI 访问权限 · ASK/ })).toBeDisabled();
});

it("model 409 preserves selection through explicit refresh/reapply using fresh CAS", async () => {
  let latest = chatSnapshot(); const writes: SettingsUpdateRequest[] = [];
  server.use(http.get(`${API}/settings/chat`, () => HttpResponse.json(latest)), http.patch(`${API}/settings/chat`, async ({ request }) => {
    const body = await request.json() as SettingsUpdateRequest; writes.push(body);
    if (writes.length === 1) { latest = { ...latest, revision: 4 }; return HttpResponse.json({ error: { code: "stale_revision", message: "冲突", retryable: false, request_id: null } }, { status: 409 }); }
    return HttpResponse.json({ ...latest, revision: 5, fields: { ...latest.fields, ...body.fields } });
  }));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await screen.findByText(/配置已变更，本地选择已保留/);
  expect(screen.getByRole("radio", { name: /A Basic/ })).toHaveAttribute("aria-checked", "true");
  expect(screen.getByRole("button", { name: "重新应用模型选择" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "刷新模型配置" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "重新应用模型选择" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "重新应用模型选择" }));
  expect(writes).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1]).toMatchObject({ expected_revision: 4, fields: { model: "a-basic", reasoning_effort: "off" } });
});

it("closing model popup does not cancel its save or release busy before acceptance", async () => {
  let release!: () => void; const gate = new Promise<void>((resolve) => { release = resolve; });
  server.use(http.patch(`${API}/settings/chat`, async ({ request }) => { const body = await request.json() as SettingsUpdateRequest; await gate;
    return HttpResponse.json({ ...chatSnapshot(), revision: 1, fields: { ...chatSnapshot().fields, ...body.fields } }); }));
  const busy = vi.fn(); const client = mount(<ModelControls busy={false} onBusy={busy} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() => expect(busy).toHaveBeenLastCalledWith(true));
  fireEvent.click(screen.getByRole("button", { name: "关闭聊天模型与推理" }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "选择对话模型" })).toBeDisabled();
  expect(busy).toHaveBeenLastCalledWith(true);
  release(); await waitFor(() => expect(busy).toHaveBeenLastCalledWith(false));
  expect(client.getQueryData<{ fields: { model: string } }>(["settings", "chat"])?.fields.model).toBe("a-basic");
});

it("combined model and effort entry retains the draft and global CAS owner", async () => {
  const client = mount(<ModelControls busy={false} onBusy={() => undefined} />);
  expect(screen.queryByRole("button", { name: "选择推理强度" })).not.toBeInTheDocument();
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.change(await screen.findByLabelText("对话推理强度"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "关闭聊天模型与推理" }));
  expect(screen.getByLabelText("模型选择尚未保存")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "选择对话模型" }));
  expect(screen.getByLabelText("对话推理强度")).toHaveAttribute("aria-valuetext", "low");
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() => expect(client.getQueryData<{ fields: { reasoning_effort: string } }>(["settings", "chat"])?.fields.reasoning_effort).toBe("low"));
});

it("five slider positions persist max and update the combined summary after save", async () => {
  server.use(http.get(`${API}/settings/chat/models`, () => HttpResponse.json({ models: [], source: "remote", revision: 0, notice: "" })));
  const update = vi.spyOn(api, "updateSettings");
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  await screen.findByText("服务模型列表为空，保留已保存模型。");
  const slider = screen.getByRole("slider", { name: "对话推理强度" });
  expect(slider).toHaveAttribute("min", "0"); expect(slider).toHaveAttribute("max", "4"); expect(slider).toHaveAttribute("step", "1");
  ["low", "medium", "high", "xhigh", "max"].forEach((value, index) => {
    fireEvent.change(slider, { target: { value: String(index) } });
    expect(slider).toHaveAttribute("aria-valuetext", value);
  });
  expect(update).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("chat", { expected_revision: 0, fields: { model: "a-reasoner", reasoning_effort: "max", thinking_enabled: true } }));
  fireEvent.click(screen.getByRole("button", { name: "关闭聊天模型与推理" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "选择对话模型" })).toHaveTextContent("· max"));
});

it("legacy off is preserved until a level is explicitly selected; unsupported levels cannot save", async () => {
  server.use(http.get(`${API}/settings/chat`, () => HttpResponse.json({ ...chatSnapshot(), fields: { ...chatSnapshot().fields, reasoning_effort: "off" } })));
  const update = vi.spyOn(api, "updateSettings");
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  const slider = await screen.findByRole("slider", { name: "对话推理强度" });
  await screen.findByRole("radio", { name: /A Basic/ });
  expect(slider).toHaveAttribute("aria-valuetext", "关闭");
  expect(screen.getByRole("button", { name: "保存模型选择" })).toBeDisabled();
  expect(update).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "推理强度 low" }));
  expect(slider).toHaveAttribute("aria-valuetext", "low");
  fireEvent.change(slider, { target: { value: "4" } });
  expect(screen.getByRole("alert")).toHaveTextContent("当前模型不支持 max");
  expect(screen.getByRole("button", { name: "保存模型选择" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "推理强度 high" }));
  expect(screen.getByRole("button", { name: "保存模型选择" })).toBeEnabled();
});

it("grouped quick actions open the existing controls without changing draft or VI policy", async () => {
  const policy = vi.spyOn(api, "updatePolicy");
  mount(<Composer conversation={conversation} busy={false} activeRequestId={null} cancelRequested={false} onRevision={() => undefined} />);
  const input = screen.getByRole("textbox", { name: "消息输入" });
  fireEvent.change(input, { target: { value: "保留我的输入" } });
  expect(screen.queryByRole("button", { name: "VI 权限" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "发送" })).toHaveClass("wb-composer-submit");
  fireEvent.click(screen.getByRole("button", { name: "快捷操作" }));
  fireEvent.change(screen.getByRole("searchbox", { name: "搜索操作" }), { target: { value: "模型" } });
  expect(screen.queryByRole("button", { name: "执行模式" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "模型与推理强度" }));
  await screen.findByRole("slider", { name: "对话推理强度" });
  expect(screen.queryByRole("dialog", { name: "快捷操作" })).not.toBeInTheDocument();
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(input).toHaveValue("保留我的输入");
  expect(policy).not.toHaveBeenCalled();
});

it("settings navigation cannot silently discard the unsaved model draft", async () => {
  useUiStore.getState().setPage("workspace");
  const update = vi.spyOn(api, "updateSettings");
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
  expect(screen.getByRole("button", { name: "打开模型设置中心" })).toBeDisabled();
  expect(screen.getByText(/先保存或放弃本地选择/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "打开模型设置中心" }));
  expect(useUiStore.getState().page).toBe("workspace");
  expect(screen.getByRole("radio", { name: /A Basic/ })).toHaveAttribute("aria-checked", "true");
  fireEvent.click(screen.getByRole("button", { name: "放弃未保存模型选择" }));
  expect(screen.getByRole("button", { name: "打开模型设置中心" })).toBeEnabled();
  expect(update).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "打开模型设置中心" }));
  expect(useUiStore.getState().page).toBe("settings");
  useUiStore.getState().setPage("workspace");
});

it("VI permissions have one entry inside modes and wait for shared CAS save", async () => {
  composerController.hydrate(conversation);
  const update = vi.spyOn(api, "updatePolicy").mockResolvedValue({ revision: 4, agent_mode: "auto", vi_permission_mode: "auto" });
  vi.spyOn(api, "getConversation").mockResolvedValue({ ...conversation, revision: 4, vi_permission_mode: "auto" });
  mount(<ModeControls conversation={conversation} busy={false} onBusy={() => undefined} />);
  expect(screen.queryByRole("button", { name: "VI 权限" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Agent 模式" }));
  fireEvent.click(screen.getByRole("button", { name: /VI 访问权限 · ASK/ }));
  fireEvent.click(screen.getByRole("radio", { name: /AUTO ·/ }));
  expect(update).not.toHaveBeenCalled();
  expect(screen.queryByRole("dialog", { name: "VI 访问权限" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /VI 访问权限 · AUTO/ })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "保存会话模式" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("conv-1", { expected_revision: 3, agent_mode: "auto", vi_permission_mode: "auto" }));
});

it("skills use searchable real metadata, start empty, and stay in conversation memory", async () => {
  composerController.hydrate(conversation);
  mount(<SkillControls conversationId="conv-1" />);
  fireEvent.click(screen.getByRole("button", { name: "操作与技能" }));
  const skill = await screen.findByRole("checkbox", { name: /VI 检查/ });
  await waitFor(() => expect(skill).toBeEnabled());
  expect(skill).toHaveAttribute("aria-checked", "false");
  expect(skill).toHaveTextContent("inspect_vi"); expect(skill).toHaveTextContent("main");
  fireEvent.click(skill); fireEvent.click(screen.getByRole("checkbox", { name: /分析规划/ }));
  expect(useComposerStore.getState().entries["conv-1"]?.skillIds).toEqual(["vi-inspection", "analysis-plan"]);
  fireEvent.change(screen.getByRole("searchbox", { name: "搜索技能" }), { target: { value: "C 转换" } });
  expect(screen.queryByRole("checkbox", { name: /VI 检查/ })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: /C 转换/ })).toHaveTextContent("生成不等于编译");
});

it("globally disabled selected skills stay explicit and removable rather than silently altering POST", async () => {
  composerController.hydrate(conversation); composerController.setSkills("conv-1", ["vi-inspection"]);
  server.use(http.get(`${API}/settings/agent`, () => HttpResponse.json({ ...agentSnapshot(), fields: { ...agentSnapshot().fields, enabled_skill_ids: ["result-review"] } })));
  mount(<SkillControls conversationId="conv-1" />);
  fireEvent.click(screen.getByRole("button", { name: "操作与技能" }));
  await screen.findByText(/否则后端会拒绝本轮提交/);
  expect(useComposerStore.getState().entries["conv-1"]?.skillIds).toEqual(["vi-inspection"]);
  const selected = screen.getByRole("checkbox", { name: /VI 检查/ });
  expect(selected).toBeEnabled(); expect(selected).toHaveAttribute("aria-checked", "true");
  expect(screen.getByRole("checkbox", { name: /分析规划/ })).toBeDisabled();
  fireEvent.click(selected);
  expect(useComposerStore.getState().entries["conv-1"]?.skillIds).toEqual([]);
  expect(selected).toBeDisabled();
});

it("policy draft survives a shared draft revision race and explicit 409 refresh/reapply", async () => {
  composerController.hydrate(conversation);
  const latest = { ...conversation, draft_text: "remote", revision: 6, agent_mode: "edit" as const };
  const writes: unknown[] = [];
  const update = vi.spyOn(api, "updatePolicy").mockImplementation(async (_id, body) => {
    writes.push(body);
    if (writes.length === 1) throw new ApiError(409, { code: "stale_revision", message: "竞争", retryable: false, request_id: null });
    return { revision: 7, agent_mode: "plan", vi_permission_mode: "ask" };
  });
  vi.spyOn(api, "getConversation").mockResolvedValue(latest);
  mount(<ModeControls conversation={conversation} busy={false} onBusy={() => undefined} />);
  fireEvent.click(screen.getByRole("button", { name: "Agent 模式" }));
  fireEvent.click(screen.getByRole("radio", { name: /Plan/ }));
  act(() => composerController.hydrate({ ...conversation, revision: 4 }));
  expect(screen.getByRole("button", { name: "保存会话模式" })).toBeDisabled();
  expect(update).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "刷新会话策略" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "重新应用模式选择" })).toBeEnabled());
  expect(screen.getByRole("radio", { name: /Plan/ })).toHaveAttribute("aria-checked", "true");
  fireEvent.click(screen.getByRole("button", { name: "重新应用模式选择" }));
  fireEvent.click(screen.getByRole("button", { name: "保存会话模式" }));
  await screen.findByText(/模式保存失败/);
  expect(writes[0]).toEqual({ expected_revision: 6, agent_mode: "plan", vi_permission_mode: "ask" });
  expect(useComposerStore.getState().entries["conv-1"]?.baseline).toEqual({ text: "remote", quote: null, revision: 6 });
  expect(screen.getByRole("radio", { name: /Plan/ })).toHaveAttribute("aria-checked", "true");
});

it("policy-only acceptance never manufactures a draft baseline while authoritative GET is pending", async () => {
  composerController.hydrate(conversation);
  let release!: (value: ConversationDetailDto) => void;
  const get = new Promise<ConversationDetailDto>((resolve) => { release = resolve; });
  const update = vi.spyOn(api, "updatePolicy").mockResolvedValue({ revision: 4, agent_mode: "plan", vi_permission_mode: "ask" });
  vi.spyOn(api, "getConversation").mockReturnValue(get);
  const busy = vi.fn(); const client = mount(<ModeControls conversation={conversation} busy={false} onBusy={busy} />);
  client.setQueryData(["conversation", "conv-1"], conversation);
  fireEvent.click(screen.getByRole("button", { name: "Agent 模式" }));
  fireEvent.click(screen.getByRole("radio", { name: /Plan/ }));
  fireEvent.click(screen.getByRole("button", { name: "保存会话模式" }));
  await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
  expect(busy).toHaveBeenLastCalledWith(true);
  expect(client.getQueryData<ConversationDetailDto>(["conversation", "conv-1"])?.revision).toBe(3);
  expect(useComposerStore.getState().entries["conv-1"]?.baseline.revision).toBe(3);
  act(() => composerController.edit("conv-1", "保留本地"));
  await act(async () => { release({ ...conversation, revision: 4, agent_mode: "plan", draft_text: "并发远端" }); });
  await waitFor(() => expect(busy).toHaveBeenLastCalledWith(false));
  expect(useComposerStore.getState().entries["conv-1"]?.text).toBe("保留本地");
  expect(useComposerStore.getState().entries["conv-1"]?.conflict).toBe(true);
  expect(useComposerStore.getState().entries["conv-1"]?.baseline).toEqual({ text: "", quote: null, revision: 3 });
});

it("FULL uses separate dangerous confirmation and only saves after explicit policy apply", async () => {
  composerController.hydrate(conversation);
  const update = vi.spyOn(api, "updatePolicy").mockResolvedValue({ revision: 4, agent_mode: "auto", vi_permission_mode: "full" });
  vi.spyOn(api, "getConversation").mockResolvedValue({ ...conversation, revision: 4, vi_permission_mode: "full" });
  const client = mount(<ModeControls conversation={conversation} busy={false} onBusy={() => undefined} />);
  fireEvent.click(screen.getByRole("button", { name: "Agent 模式" }));
  fireEvent.click(screen.getByRole("button", { name: /VI 访问权限 · ASK/ }));
  fireEvent.click(screen.getByRole("radio", { name: /FULL ·/ }));
  expect(screen.getByRole("dialog", { name: "信任当前 VI 授权范围" })).toBeInTheDocument();
  expect(update).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "确认选择 FULL" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: "我理解 FULL 将减少当前授权范围内的访问询问" }));
  fireEvent.click(screen.getByRole("button", { name: "确认选择 FULL" }));
  expect(update).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "保存会话模式" }));
  await waitFor(() => expect(client.getQueryData<ConversationDetailDto>(["conversation", "conv-1"])?.revision).toBe(4));
  expect(update).toHaveBeenCalledWith("conv-1", { expected_revision: 3, agent_mode: "auto", vi_permission_mode: "full" });
});

it("language-less fences use text CodeBlock while inline code and URL sanitization remain safe", () => {
  const { container } = render(<MarkdownMessage text={'段落 `inline`\n\n```\nplain <script>\n```\n\n[unsafe](javascript:alert(1)) [safe](https://example.com)'} />);
  expect(screen.getByRole("button", { name: "复制代码" })).toBeInTheDocument();
  expect(container.querySelector(".wb-code-header")).toHaveTextContent("text");
  expect(container.querySelector(".wb-code-block")).toHaveTextContent("plain <script>");
  expect(container.querySelector(".wb-inline-code")).toHaveTextContent("inline");
  expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
  expect(screen.getByRole("link", { name: "safe" })).toHaveAttribute("rel", "noopener noreferrer nofollow");
});

it("right click opens keyboard menu and renames with current revision", async () => {
  let submitted: unknown;
  server.use(http.patch(`${API}/conversations/conv-1`, async ({ request }) => {
    submitted = await request.json();
    return HttpResponse.json({ id: "conv-1", title: "测量流程", revision: 4 });
  }));
  mount(<Sidebar />);
  fireEvent.contextMenu(await screen.findByRole("button", { name: "会话一" }), { clientX: 80, clientY: 120 });
  const menu = screen.getByRole("menu", { name: "会话操作" });
  expect(screen.getByRole("menuitem", { name: "重命名" })).toHaveFocus();
  fireEvent.keyDown(menu, { key: "ArrowDown" });
  expect(screen.getByRole("menuitem", { name: "删除会话" })).toHaveFocus();
  fireEvent.click(screen.getByRole("menuitem", { name: "重命名" }));
  fireEvent.change(screen.getByLabelText("会话名称"), { target: { value: "测量流程" } });
  fireEvent.click(screen.getByRole("button", { name: "保存名称" }));
  await waitFor(() => expect(submitted).toEqual({ title: "测量流程", expected_revision: 3 }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "重命名会话" })).not.toBeInTheDocument());
});

it("Shift F10 opens context menu and Escape closes it", async () => {
  mount(<Sidebar />);
  const item = await screen.findByRole("button", { name: "会话一" });
  item.focus();
  fireEvent.keyDown(item, { key: "F10", shiftKey: true });
  fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
  expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  expect(item).toHaveFocus();
});

it("collapses only confirmed successful activity, never failures/degraded/unknown verification", () => {
  useRunsStore.getState().beginTail("conv-1", "r", { ...initialProjection(), terminal: true, status: "failed", error: "终态失败", tools: [
    { tool_call_id: "ok", tool_name: "成功工具", status: "completed", ok: true },
    { tool_call_id: "bad", tool_name: "退化工具", status: "completed", ok: false },
    { tool_call_id: "unknown", tool_name: "待核查工具", status: "completed" },
    { tool_call_id: "failed", tool_name: "失败工具", status: "failed", error: "调用失败" },
  ] });
  const { container } = render(<ActiveTail tail={useRunsStore.getState().tails["r"]!} approvals={[]} />);
  const folded = container.querySelector("details.wb-completed-activity");
  expect(folded).not.toHaveAttribute("open"); expect(folded).toHaveTextContent("已完成活动 · 1");
  expect(screen.getByText("成功工具").closest("details")).toBe(folded);
  expect(screen.getByText("退化工具").closest("details")).toBeNull();
  expect(screen.getByText("待核查工具").closest("details")).toBeNull();
  expect(screen.getByText("调用失败").closest("details")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("终态失败");
});

it("renders persisted content instead of JSON and deduplicates the active reply", async () => {
  server.use(http.get(`${API}/conversations/conv-1/messages`, () => HttpResponse.json({
    items: [
      { id: "u", ordinal: 1, request_id: "r", role: "user", kind: "message", payload: { content: "解析这个vi", role: "user" } },
      { id: "a", ordinal: 2, request_id: "r", role: "assistant", kind: "message", payload: { content: "已解析文件", status: "completed" } },
      { id: "m", ordinal: 3, request_id: "r", role: "system", kind: "tool_memory", payload: { content: "内部工具记忆" } },
    ], next_after_ordinal: null,
  })));
  useRunsStore.getState().beginTail("conv-1", "r", { ...initialProjection(), text: "已解析文件", terminal: true, status: "completed" });
  mount(<Transcript conversationId="conv-1" activeRequestId="r" />);
  expect(await screen.findByText("解析这个vi")).toBeInTheDocument();
  expect(screen.getAllByText("已解析文件")).toHaveLength(1);
  expect(screen.queryByText(/"content"/)).not.toBeInTheDocument();
  expect(screen.queryByText("内部工具记忆")).not.toBeInTheDocument();
});
