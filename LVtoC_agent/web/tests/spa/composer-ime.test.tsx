/**
 * 输入区 IME 与发送语义（§9.3）：组合中的 Enter 不发送；
 * compositionEnd 后 Enter 发送；Shift+Enter 换行不发送。
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import { Composer } from "../../src/features/composer/Composer";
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
  draft_text: "",
  vi_permission_mode: "ask",
};

function renderComposer(): HTMLTextAreaElement {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <Composer
        conversation={CONVERSATION}
        activeRequestId={null}
        busy={false}
        cancelRequested={false}
        onRevision={() => undefined}
      />
    </QueryClientProvider>,
  );
  return screen.getByLabelText("消息输入") as HTMLTextAreaElement;
}

describe("Composer IME/Enter 语义", () => {
  beforeEach(() => {
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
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
