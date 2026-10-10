import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { API, server } from "./msw";
import { MessageActions } from "../../src/features/transcript/MessageActions";
import { Transcript } from "../../src/features/transcript/Transcript";
import { composerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { useRunsStore } from "../../src/stores/runs";

const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
afterEach(() => {
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
});

function clipboard(writeText: typeof navigator.clipboard.writeText): void {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
}

describe("message copy and structured quotes", () => {
  it("copies complete raw Markdown and reports success", async () => {
    const write = vi.fn().mockResolvedValue(undefined);
    clipboard(write);
    render(<MessageActions text={"**正文**\n```c\nreturn 1;\n```"} />);
    fireEvent.click(screen.getByRole("button", { name: "复制消息" }));
    await screen.findByText("已复制");
    expect(write).toHaveBeenCalledWith("**正文**\n```c\nreturn 1;\n```");
    expect(screen.queryByRole("button", { name: "引用消息" })).toBeNull();
  });
  it("reports clipboard rejection without claiming success", async () => {
    clipboard(vi.fn().mockRejectedValue(new Error("denied")));
    render(<MessageActions text="正文" />);
    fireEvent.click(screen.getByRole("button", { name: "复制消息" }));
    await screen.findByText("复制失败，请手动选择");
    expect(screen.queryByText("已复制")).toBeNull();
  });
  it("handles an unavailable clipboard", async () => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    render(<MessageActions text="正文" />);
    fireEvent.click(screen.getByRole("button", { name: "复制消息" }));
    await screen.findByText("复制不可用，请手动选择");
  });
  it("does not attach a late success acknowledgement to a newer streaming snapshot", async () => {
    let resolve!: () => void;
    clipboard(vi.fn(() => new Promise<void>((done) => { resolve = done; })));
    const view = render(<MessageActions text="first" />);
    fireEvent.click(screen.getByRole("button", { name: "复制消息" }));
    view.rerender(<MessageActions text="second" />);
    resolve();
    await waitFor(() => expect(screen.queryByText("已复制")).toBeNull());
  });
  it("quotes only stable historical dialogue while keeping original input and activity", async () => {
    composerController.hydrate({ id: "conv-1", title: "会话", created_at: "", updated_at: "", deleted: false,
      revision: 3, draft_text: "当前输入", agent_mode: "auto", vi_permission_mode: "ask", has_pending_approval: false });
    server.use(http.get(`${API}/conversations/:id/messages`, () => HttpResponse.json({ items: [
      { id: "stable", conversation_id: "conv-1", request_id: "old", ordinal: 1, role: "assistant", kind: "message",
        payload_version: 1, payload: { content: "历史解释" } },
      { id: "memory", conversation_id: "conv-1", request_id: "old", ordinal: 2, role: "system", kind: "tool_memory",
        payload_version: 1, payload: { content: "隐藏记忆" } },
    ], next_before_ordinal: null })));
    useRunsStore.getState().beginTail("conv-1", "active");
    useRunsStore.getState().ingest("active", { schema_version: 1, type: "assistant.delta", conversation_id: "conv-1",
      request_id: "active", sequence: 1, timestamp: "", payload: { text: "流式快照" } });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = render(<QueryClientProvider client={client}><Transcript conversationId="conv-1" activeRequestId="active" /></QueryClientProvider>);
    await screen.findByText("历史解释");
    const history = container.querySelector<HTMLElement>(".wb-message:not([data-active])")!;
    const active = container.querySelector<HTMLElement>(".wb-message[data-active]")!;
    fireEvent.click(within(history).getByRole("button", { name: "引用消息" }));
    expect(useComposerStore.getState().entries["conv-1"]?.quote?.source_message_id).toBe("stable");
    expect(useComposerStore.getState().entries["conv-1"]?.text).toBe("当前输入");
    expect(within(active).queryByRole("button", { name: "引用消息" })).toBeNull();
    expect(within(active).getByRole("button", { name: "复制消息" })).toBeInTheDocument();
    expect(screen.queryByText("隐藏记忆")).toBeNull();
    expect(useRunsStore.getState().activeByConversation["conv-1"]).toBe("active");
  });
});
