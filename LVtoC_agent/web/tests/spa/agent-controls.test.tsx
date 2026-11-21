import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ModeControls } from "../../src/features/composer/ModeControls";
import { useUiStore } from "../../src/stores/ui";
import { composerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { MarkdownMessage } from "../../src/features/transcript/MarkdownMessage";
import { api } from "../../src/transport/client";
import { ApiError } from "../../src/transport/http";
import type { ConversationDetailDto, ChatConnectionsDto, ConnectionSelectRequest } from "../../src/contracts/api";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { ModelControls } from "../../src/features/composer/ModelControls";
import { Composer } from "../../src/features/composer/Composer";
import { Sidebar } from "../../src/features/sidebar/Sidebar";
import { ActiveTail, ToolRow, Transcript } from "../../src/features/transcript/Transcript";
import { initialProjection, useRunsStore } from "../../src/stores/runs";
import { API, connectionsSnapshot, server, settingsHandlers } from "./msw";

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

it("keeps one-click model selection alongside the reasoning controls without discovery", async () => {
  const discovery = vi.spyOn(api, "discoverConnection");
  const client = mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
  await waitFor(() => expect(client.getQueryData<ChatConnectionsDto>(["chat-connections"])?.active_model).toBe("a-basic"));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.queryByRole("slider")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "保存模型选择" })).not.toBeInTheDocument();
  expect(discovery).not.toHaveBeenCalled();
});

it("groups saved configurations and selects a model from another endpoint", async () => {
  const select = vi.spyOn(api, "selectConnection");
  const client = mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByRole("radiogroup", { name: "Other Gateway 模型" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("radio", { name: /B Chat/ }));
  await waitFor(() => expect(client.getQueryData<ChatConnectionsDto>(["chat-connections"])?.active_connection_id).toBe("connection-b"));
  expect(select).toHaveBeenCalledWith({ id: "connection-b", model: "b-chat", expected_revision: 0, expected_chat_revision: 0 });
});

it("shows an arbitrary saved model ID without replacing it with a built-in model", async () => {
  const data = connectionsSnapshot(); data.active_model = "third-party-model";
  data.items[0]!.models = [{ ...data.items[0]!.models[0]!, wire_id: "third-party-model", display_name: "Company Assistant", capabilities_known: false }];
  server.use(http.get(`${API}/settings/chat/connections`, () => HttpResponse.json(data)));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  await screen.findByText("Company Assistant");
  fireEvent.click(screen.getByRole("button", { name: "选择对话模型" }));
  expect(screen.getByRole("radio", { name: /Company Assistant/ })).toHaveAttribute("aria-checked", "true");
  expect(screen.getByText("third-party-model")).toBeInTheDocument();
});

it("autosaves slider changes with both revisions and keeps the saved choice on reopening", async () => {
  const select = vi.spyOn(api, "selectConnection");
  const client = mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  const slider = await screen.findByRole("slider", { name: "模型推理程度" });
  expect(screen.getByLabelText("已保存推理程度：高")).toHaveTextContent("高");
  expect(slider).toHaveAttribute("max", "1");
  expect(slider).toHaveAttribute("aria-valuetext", "高");
  fireEvent.change(slider, { target: { value: "0" } });
  expect(slider).toHaveAttribute("aria-valuetext", "低");
  expect(screen.getByLabelText("保存中推理程度：低")).toHaveTextContent("低");
  expect(screen.queryByRole("button", { name: "应用推理设置" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "还原" })).not.toBeInTheDocument();
  await waitFor(() => expect(select).toHaveBeenCalledWith({ id: "connection-a", model: "a-reasoner",
    reasoning_effort: "low", thinking_enabled: true, expected_revision: 0, expected_chat_revision: 0 }));
  await screen.findByText("推理设置已自动保存，下一轮生效。");
  expect(client.getQueryData<ChatConnectionsDto>(["chat-connections"])?.items[0]?.reasoning_effort).toBe("low");
  expect(screen.getByLabelText("已保存推理程度：低")).toHaveTextContent("低");
  fireEvent.keyDown(document, { key: "Escape" });
  fireEvent.click(screen.getByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByRole("slider", { name: "模型推理程度" })).toHaveAttribute("aria-valuetext", "低");
});

it("starts at low and uses Thinking alone to switch reasoning off and on", async () => {
  const select = vi.spyOn(api, "selectConnection");
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(screen.queryByRole("button", { name: "关闭" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "低" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "启用 Thinking" }));
  expect(screen.getByRole("checkbox", { name: "启用 Thinking" })).not.toBeChecked();
  await screen.findByLabelText("已保存推理程度：关闭");
  expect(select).toHaveBeenNthCalledWith(1, { id: "connection-a", model: "a-reasoner", reasoning_effort: "high",
    thinking_enabled: false, expected_revision: 0, expected_chat_revision: 0 });
  fireEvent.click(screen.getByRole("checkbox", { name: "启用 Thinking" }));
  await screen.findByLabelText("已保存推理程度：高");
  expect(select).toHaveBeenNthCalledWith(2, { id: "connection-a", model: "a-reasoner", reasoning_effort: "high",
    thinking_enabled: true, expected_revision: 1, expected_chat_revision: 1 });
});

it("enabling a legacy off configuration selects the lowest supported effort", async () => {
  const data = connectionsSnapshot(); data.items[0]!.reasoning_effort = "off"; data.items[0]!.thinking_enabled = false;
  server.use(http.get(`${API}/settings/chat/connections`, () => HttpResponse.json(data)));
  const select = vi.spyOn(api, "selectConnection");
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByRole("slider")).toHaveAttribute("aria-valuetext", "低");
  expect(select).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("checkbox", { name: "启用 Thinking" }));
  await screen.findByLabelText("已保存推理程度：低");
  expect(select).toHaveBeenCalledWith({ id: "connection-a", model: "a-reasoner", reasoning_effort: "low",
    thinking_enabled: true, expected_revision: 0, expected_chat_revision: 0 });
});

it("autosaves max consistently when the saved reasoning is off and preserves it on close", async () => {
  const data = connectionsSnapshot(); data.items[0]!.reasoning_effort = "off"; data.items[0]!.thinking_enabled = false;
  data.items[0]!.models = data.items[0]!.models.map((option, index) => index === 0
    ? { ...option, supported_efforts: ["off", "low", "medium", "high", "xhigh", "max"] } : option);
  server.use(http.get(`${API}/settings/chat/connections`, () => HttpResponse.json(data)));
  const select = vi.spyOn(api, "selectConnection").mockImplementation(async (body) => ({ ...data, revision: 1, chat_revision: 1,
    items: data.items.map((item) => item.id === body.id ? { ...item, reasoning_effort: body.reasoning_effort!, thinking_enabled: body.thinking_enabled! } : item) }));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  await screen.findByLabelText("已保存推理程度：关闭");
  fireEvent.click(screen.getByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("button", { name: "最高" }));
  expect(screen.getByRole("slider")).toHaveAttribute("aria-valuetext", "最高");
  expect(screen.getByLabelText("保存中推理程度：最高")).toHaveTextContent("最高");
  expect(document.querySelector(".wb-model-choice-effort")).toHaveTextContent("最高");
  await screen.findByLabelText("已保存推理程度：最高");
  expect(select).toHaveBeenCalledWith({ id: "connection-a", model: "a-reasoner", reasoning_effort: "max",
    thinking_enabled: true, expected_revision: 0, expected_chat_revision: 0 });
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.getByLabelText("已保存推理程度：最高")).toHaveTextContent("最高");
});

it("shows actual VI permission next to Agent Auto and inherits project authority", async () => {
  mount(<ModeControls conversation={{ ...conversation, project_id: "project-1", vi_permission_mode: "auto" }} busy={false} onBusy={() => undefined} />);
  expect(screen.getByRole("button", { name: "Agent 模式" })).toHaveTextContent("AutoVI AUTO");
  fireEvent.click(screen.getByRole("button", { name: "Agent 模式" }));
  expect(screen.getByRole("button", { name: "项目 访问权限 · AUTO" })).toBeDisabled();
  expect(screen.getByText(/VI 权限和源目录继承所属项目/)).toBeInTheDocument();
});

it("does not invent reasoning controls for a known unsupported model", async () => {
  const data = connectionsSnapshot(); data.active_model = "a-basic";
  server.use(http.get(`${API}/settings/chat/connections`, () => HttpResponse.json(data)));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  await screen.findByText("此模型没有可调节的推理程度。");
  expect(screen.queryByRole("slider")).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: "启用 Thinking" })).not.toBeInTheDocument();
});

it.each([409, 500])("a failed reasoning change (%s) drops queued writes and requires refresh", async (status) => {
  let reject!: (error: Error) => void;
  const select = vi.spyOn(api, "selectConnection").mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail; }));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("button", { name: "低" }));
  await waitFor(() => expect(select).toHaveBeenCalledTimes(1));
  fireEvent.click(screen.getByRole("button", { name: "高" }));
  await act(async () => { reject(new ApiError(status, { code: status === 409 ? "stale_revision" : "internal",
    message: "changed", retryable: false, request_id: null })); });
  await screen.findByRole("alert");
  expect(select).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("slider")).toBeDisabled();
  expect(screen.getByLabelText("已保存推理程度：高")).toHaveTextContent("高");
  fireEvent.click(screen.getByRole("button", { name: "刷新模型配置" }));
  await waitFor(() => expect(screen.getByRole("slider")).toBeEnabled());
  expect(select).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "低" }));
  await screen.findByLabelText("已保存推理程度：低");
  expect(select).toHaveBeenCalledTimes(2);
});

it("serializes rapid slider changes using acknowledged revisions and finishes after closing", async () => {
  const snapshot = connectionsSnapshot();
  const releases: Array<(data: ChatConnectionsDto) => void> = [];
  const select = vi.spyOn(api, "selectConnection").mockImplementation(() => new Promise((resolve) => { releases.push(resolve); }));
  const busy = vi.fn();
  mount(<ModelControls busy={false} onBusy={busy} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  const slider = await screen.findByRole("slider");
  fireEvent.change(slider, { target: { value: "0" } });
  await waitFor(() => expect(select).toHaveBeenCalledTimes(1));
  expect(slider).toBeEnabled();
  fireEvent.change(slider, { target: { value: "1" } });
  fireEvent.change(slider, { target: { value: "0" } });
  fireEvent.change(slider, { target: { value: "1" } });
  expect(screen.getByLabelText("保存中推理程度：高")).toHaveTextContent("高");
  expect(select).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("radio", { name: /A Basic/ })).toBeDisabled();
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.getByRole("button", { name: "选择对话模型" })).toBeDisabled();
  await act(async () => { releases[0]!({ ...snapshot, revision: 1, chat_revision: 1,
    items: snapshot.items.map((item) => item.id === "connection-a" ? { ...item, reasoning_effort: "low" } : item) }); });
  await waitFor(() => expect(select).toHaveBeenCalledTimes(2));
  expect(select).toHaveBeenNthCalledWith(2, { id: "connection-a", model: "a-reasoner", reasoning_effort: "high",
    thinking_enabled: true, expected_revision: 1, expected_chat_revision: 1 });
  expect(busy).toHaveBeenLastCalledWith(true);
  await act(async () => { releases[1]!({ ...snapshot, revision: 2, chat_revision: 2 }); });
  await waitFor(() => expect(busy).toHaveBeenLastCalledWith(false));
  fireEvent.click(screen.getByRole("button", { name: "选择对话模型" }));
  expect(screen.getByRole("slider")).toHaveAttribute("aria-valuetext", "高");
  expect(select).toHaveBeenCalledTimes(2);
});

it("attachment mismatch offers native selection while preserving the draft and existing attachment", async () => {
  const create = vi.spyOn(api, "createRun").mockRejectedValue(new ApiError(409, {
    code: "attachment_path_mismatch", message: "正文目标不在所选文件夹中", retryable: false, request_id: null,
  }));
  const picker = vi.spyOn(api, "requestPicker").mockResolvedValue({ grant_id: "correct-target", kind: "file", display_name: "demo.vi" });
  mount(<Composer conversation={conversation} busy={false} activeRequestId={null} cancelRequested={false} onRevision={() => undefined} />);
  act(() => composerController.addAttachment(conversation.id, { grant_id: "old-folder", kind: "folder", display_name: "Desktop copy" }));
  fireEvent.change(screen.getByRole("textbox", { name: "消息输入" }), { target: { value: "D:\\source\\demo.vi，解析这个VI" } });
  fireEvent.click(screen.getByRole("button", { name: "发送" }));
  fireEvent.click(await screen.findByRole("button", { name: "选择目标 VI" }));
  await waitFor(() => expect(picker).toHaveBeenCalledWith({ conversation_id: conversation.id, kind: "file", purpose: "composer-attachment" }));
  expect(screen.getByRole("textbox", { name: "消息输入" })).toHaveValue("D:\\source\\demo.vi，解析这个VI");
  expect(useComposerStore.getState().entries[conversation.id]?.attachments.map((chip) => chip.grant_id)).toEqual(["old-folder", "correct-target"]);
  expect(create).toHaveBeenCalledTimes(1);
});

it("active runs disable model changes while keeping the next-turn scope visible", async () => {
  const select = vi.spyOn(api, "selectConnection");
  mount(<ModelControls busy onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  expect(await screen.findByRole("radio", { name: /A Basic/ })).toBeDisabled();
  expect(screen.getByRole("slider", { name: "模型推理程度" })).toBeDisabled();
  expect(screen.getByText("所有会话 · 下一轮生效")).toBeInTheDocument();
  expect(select).not.toHaveBeenCalled();
});

it("409 keeps the saved model until explicit refresh and another user selection", async () => {
  const data = connectionsSnapshot(); const writes: ConnectionSelectRequest[] = [];
  server.use(http.get(`${API}/settings/chat/connections`, () => HttpResponse.json(data)),
    http.post(`${API}/settings/chat/connections/select`, async ({ request }) => {
      writes.push(await request.json() as ConnectionSelectRequest);
      if (writes.length === 1) { data.revision = 1; data.chat_revision = 1; return HttpResponse.json({ error: { code: "stale_revision", message: "changed", retryable: false } }, { status: 409 }); }
      return HttpResponse.json({ ...data, revision: 2, chat_revision: 2, active_model: "a-basic" });
    }));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
  await screen.findByText(/模型配置已变更/);
  expect(screen.getByRole("radio", { name: /A Reasoner/ })).toHaveAttribute("aria-checked", "true");
  expect(writes).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "刷新模型配置" }));
  await waitFor(() => expect(screen.getByRole("radio", { name: /A Basic/ })).toBeEnabled());
  fireEvent.click(screen.getByRole("radio", { name: /A Basic/ }));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1]).toMatchObject({ expected_revision: 1, expected_chat_revision: 1 });
});

it("closing the picker keeps its save owner busy until the server accepts", async () => {
  let release!: (value: ChatConnectionsDto) => void;
  vi.spyOn(api, "selectConnection").mockReturnValue(new Promise((resolve) => { release = resolve; }));
  const busy = vi.fn(); const client = mount(<ModelControls busy={false} onBusy={busy} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(await screen.findByRole("radio", { name: /A Basic/ }));
  await waitFor(() => expect(busy).toHaveBeenLastCalledWith(true));
  expect(screen.getByRole("button", { name: "管理模型配置" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "关闭选择模型" }));
  expect(screen.getByRole("button", { name: "选择对话模型" })).toBeDisabled();
  await act(async () => { release({ ...connectionsSnapshot(), active_model: "a-basic", revision: 1, chat_revision: 1 }); });
  await waitFor(() => expect(busy).toHaveBeenLastCalledWith(false));
  expect(client.getQueryData<ChatConnectionsDto>(["chat-connections"])?.active_model).toBe("a-basic");
});

it("connection-list failures offer an explicit retry", async () => {
  let failed = true;
  server.use(http.get(`${API}/settings/chat/connections`, () => failed ? new HttpResponse(null, { status: 503 }) : HttpResponse.json(connectionsSnapshot())));
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  await screen.findByText("模型配置加载失败"); failed = false;
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  expect(await screen.findByRole("radio", { name: /A Reasoner/ })).toHaveAttribute("aria-checked", "true");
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
  fireEvent.click(screen.getByRole("button", { name: "选择模型" }));
  await screen.findByRole("radio", { name: /A Reasoner/ });
  expect(screen.queryByRole("dialog", { name: "快捷操作" })).not.toBeInTheDocument();
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(input).toHaveValue("保留我的输入");
  expect(policy).not.toHaveBeenCalled();
});

it("model configuration navigation needs no extra model draft or save step", async () => {
  useUiStore.getState().setPage("workspace");
  mount(<ModelControls busy={false} onBusy={() => undefined} />);
  fireEvent.click(await screen.findByRole("button", { name: "选择对话模型" }));
  fireEvent.click(screen.getByRole("button", { name: "管理模型配置" }));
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

it("composer omits manual skill selection and its quick action", () => {
  const client = mount(<Composer conversation={conversation} busy={false} activeRequestId={null} cancelRequested={false} onRevision={() => undefined} />);
  expect(screen.queryByRole("button", { name: "操作与技能" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "选择本轮技能" })).not.toBeInTheDocument();
  expect(client.getQueryState(["skills"])?.fetchStatus).toBe("idle");
  fireEvent.click(screen.getByRole("button", { name: "快捷操作" }));
  expect(screen.queryByRole("button", { name: "选择本轮技能" })).not.toBeInTheDocument();
});

it("a legacy selected skill remains visible and removable without a picker", async () => {
  composerController.hydrate(conversation); composerController.setSkills("conv-1", ["vi-inspection"]);
  mount(<Composer conversation={conversation} busy={false} activeRequestId={null} cancelRequested={false} onRevision={() => undefined} />);
  const remove = await screen.findByRole("button", { name: "移除技能 VI 检查" });
  expect(screen.queryByRole("button", { name: "操作与技能" })).not.toBeInTheDocument();
  fireEvent.click(remove);
  expect(useComposerStore.getState().entries["conv-1"]?.skillIds).toEqual([]);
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
    return HttpResponse.json({ id: "conv-1", title: "测量流程", revision: 4, created_at: "", updated_at: "" });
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

it("shows child VI reading, analysis, and streamed text before completion", () => {
  const runs = useRunsStore.getState();
  const requestId = "staged-run";
  runs.beginTail("conv-1", requestId, { ...initialProjection(), status: "running", phase: "planning" });
  const client = new QueryClient({ defaultOptions: { queries: { enabled: false } } });
  const { container } = render(<QueryClientProvider client={client}>
    <Transcript conversationId="conv-1" activeRequestId={requestId} />
  </QueryClientProvider>);
  expect(container.querySelector(".wb-run-status")).toHaveTextContent("正在准备本轮请求…");

  act(() => {
    const state = useRunsStore.getState().tails[requestId]!.projection;
    runs.replaceProjection(requestId, { ...state, last_sequence: 1, progress: ["已读取 Main.vi 的框图。"], tools: [
      { tool_call_id: "read", tool_name: "inspect_vi", status: "progress", phase: "read_subvi" },
    ] });
  });
  expect(screen.getByRole("list", { name: "阶段性结果" })).toHaveTextContent("已读取 Main.vi 的框图。");
  expect(container.querySelector(".wb-tool-row")).toHaveTextContent("正在读取子 VI…");
  expect(container.querySelector(".wb-run-status")).toBeNull();

  act(() => {
    const state = useRunsStore.getState().tails[requestId]!.projection;
    runs.replaceProjection(requestId, { ...state, last_sequence: 2, phase: "analyzing", tools: [
      { tool_call_id: "read", tool_name: "inspect_vi", status: "completed", ok: true },
    ] });
  });
  expect(container.querySelector(".wb-run-status")).toHaveTextContent("正在分析已读取的材料…");

  act(() => {
    const state = useRunsStore.getState().tails[requestId]!.projection;
    runs.replaceProjection(requestId, { ...state, last_sequence: 3, phase: "responding", text: "主 VI 已完成读取。" });
  });
  expect(screen.getByText("主 VI 已完成读取。")).toBeInTheDocument();
  expect(container.querySelector(".wb-run-status")).toHaveTextContent("正在输出回复…");
});

it("collapses only confirmed successful activity, never failures/degraded/unknown verification", () => {
  useRunsStore.getState().beginTail("conv-1", "r", { ...initialProjection(), terminal: true, status: "failed", error: "终态失败", tools: [
    { tool_call_id: "ok", tool_name: "inspect_vi", status: "completed", ok: true },
    { tool_call_id: "bad", tool_name: "inspect_vi_folder", status: "completed", ok: false },
    { tool_call_id: "unknown", tool_name: "read_vi_section", status: "completed" },
    { tool_call_id: "failed", tool_name: "inspect_vi_batch", status: "failed", error: "调用失败" },
  ] });
  const { container } = render(<ActiveTail tail={useRunsStore.getState().tails["r"]!} approvals={[]} />);
  const folded = container.querySelector("details.wb-completed-activity");
  expect(folded).not.toHaveAttribute("open"); expect(folded).toHaveTextContent("已完成活动 · 1");
  expect(screen.getByText("VI 解析").closest("details")).toBe(folded);
  expect(screen.getByText("文件夹 VI 解析").closest("details")).toBeNull();
  expect(screen.getByText("VI 内容读取").closest("details")).toBeNull();
  expect(screen.getByText("调用失败").closest("details")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("终态失败");
});

it("keeps the operation trail readable after the run ends during a read", () => {
  useRunsStore.getState().beginTail("conv-1", "trace", { ...initialProjection(), status: "interrupted", terminal: true,
    progress: ["开始解析 · Motor.vi", "已取得框图 · Motor.vi", "未取得框图 · Motor · Sensor.vi",
      "已读取 Motor.vi 第 101–115 个字符，共 115 个字符"],
    tools: [{ tool_call_id: "read", tool_name: "read_vi_section", status: "started" }] });
  const { container } = render(<ActiveTail tail={useRunsStore.getState().tails["trace"]!} approvals={[]} />);
  expect(screen.getByRole("list", { name: "阶段性结果" })).toHaveTextContent("101–115");
  fireEvent.click(screen.getByText("此前操作 · 3"));
  const trail = screen.getByRole("list", { name: "此前操作" });
  expect(Array.from(trail.children, (row) => row.textContent)).toEqual([
    "待读取 · Motor.vi", "读取 · Motor.vi", "未正常读取 · Motor · Sensor.vi",
  ]);
  expect(container.querySelector(".wb-spin")).toBeNull();
  expect(screen.getByText("本轮已结束，未收到操作结果")).toBeInTheDocument();
});

it("shows the latest conversion count with earlier milestones collapsed", () => {
  const progress = ["正在读取 35 个根 VI 及其依赖。", "已整理调用树，156/156 个 VI 获得 IR。", "代码处理进度 40/156 个 VI。"];
  useRunsStore.getState().beginTail("conv-1", "progress-run", { ...initialProjection(), status: "running", progress, tools: [
    { tool_call_id: "batch", tool_name: "convert_vi_batch", status: "progress", phase: "graph_emit" },
  ] });
  render(<ActiveTail tail={useRunsStore.getState().tails["progress-run"]!} approvals={[]} />);
  expect(screen.getByRole("list", { name: "阶段性结果" })).toHaveTextContent("代码处理进度 40/156 个 VI。");
  const earlier = screen.getByText("此前操作 · 2").closest("details");
  expect(earlier).not.toHaveAttribute("open");
  expect(earlier).toHaveTextContent("156/156 个 VI 获得 IR");
  expect(screen.getByText("正在生成并检查代码…")).toBeInTheDocument();
});

it.each([
  ["inspect_vi", "正在解析 VI…"], ["inspect_vi_folder", "正在解析文件夹中的 VI…"],
  ["inspect_vi_batch", "正在批量解析 VI…"], ["read_vi_section", "正在读取 VI 内容…"],
  ["convert_vi", "正在转换 VI…"], ["convert_vi_folder", "正在转换文件夹中的 VI…"],
  ["convert_vi_batch", "正在批量转换 VI…"], ["future_internal_tool", "正在处理…"],
])("uses user-facing activity for %s without exposing protocol names", (name, label) => {
  const { container, rerender } = render(<ToolRow tool={{ tool_call_id: "t", tool_name: name, status: "started" }} />);
  expect(screen.getByText(label)).toBeInTheDocument();
  expect(container).not.toHaveTextContent(name);
  rerender(<ToolRow tool={{ tool_call_id: "t", tool_name: name, status: "progress", phase: "extract" }} />);
  expect(container).toHaveTextContent("正在读取 VI 内容…");
  expect(container).not.toHaveTextContent("extract");
  rerender(<ToolRow tool={{ tool_call_id: "t", tool_name: name, status: "failed", error: "路径未授权" }} />);
  expect(screen.getByText("失败")).toBeInTheDocument();
  expect(screen.getByText("路径未授权")).toBeInTheDocument();
});

it("distinguishes an ended conversion with evidence pending from failure and cancellation", () => {
  const tool = { tool_call_id: "c-batch", tool_name: "convert_vi_batch", status: "completed", ok: false } as const;
  const { rerender } = render(<ToolRow tool={{ ...tool, phase: "degraded" }} />);
  expect(screen.getByText("已结束 · 结果或验证待确认").closest(".wb-tool-row")).toHaveAttribute("data-status", "degraded");
  expect(screen.queryByText("未完整完成 / 未验证")).not.toBeInTheDocument();
  rerender(<ToolRow tool={{ ...tool, phase: "canceled" }} />);
  expect(screen.getByText("已取消")).toBeInTheDocument();
});

it("renders persisted content instead of JSON and deduplicates the active reply", async () => {
  server.use(http.get(`${API}/conversations/conv-1/messages`, () => HttpResponse.json({
    items: [
      { id: "u", conversation_id: "conv-1", payload_version: 1, ordinal: 1, request_id: "r", role: "user", kind: "message", payload: { content: "解析这个vi", role: "user" } },
      { id: "a", conversation_id: "conv-1", payload_version: 1, ordinal: 2, request_id: "r", role: "assistant", kind: "message", payload: { content: "已解析文件", status: "completed" } },
      { id: "m", conversation_id: "conv-1", payload_version: 1, ordinal: 3, request_id: "r", role: "system", kind: "tool_memory", payload: { content: "内部工具记忆" } },
    ], next_after_ordinal: null,
  })));
  useRunsStore.getState().beginTail("conv-1", "r", { ...initialProjection(), text: "已解析文件", terminal: true, status: "completed" });
  mount(<Transcript conversationId="conv-1" activeRequestId="r" />);
  expect(await screen.findByText("解析这个vi")).toBeInTheDocument();
  expect(screen.getAllByText("已解析文件")).toHaveLength(1);
  expect(screen.queryByText(/"content"/)).not.toBeInTheDocument();
  expect(screen.queryByText("内部工具记忆")).not.toBeInTheDocument();
});
