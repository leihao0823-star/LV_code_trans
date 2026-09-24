/**
 * 草稿防抖保存与 409 冲突（§9.3）：输入防抖 PATCH；stale_revision 时
 * 保留本地文本并提示冲突，不清空不覆盖。
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Composer } from "../../src/features/composer/Composer";
import type { ConversationDetailDto } from "../../src/contracts/api";
import { useRunsStore } from "../../src/stores/runs";
import { server } from "./msw";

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

describe("草稿防抖与 409 冲突", () => {
  beforeEach(() => {
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("输入后 500ms 发送一次 PATCH 草稿", async () => {
    let saved = "";
    server.use(
      http.patch("*/conversations/:id/draft", async ({ request }) => {
        const body = (await request.json()) as { text: string };
        saved = body.text;
        return HttpResponse.json({ revision: 4, saved: true });
      }),
    );
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "稍后发送的草稿" } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(saved).toBe("稍后发送的草稿");
  });

  it("409 stale_revision：本地文本保留并提示冲突", async () => {
    server.use(
      http.patch("*/conversations/:id/draft", () =>
        HttpResponse.json(
          { error: { code: "stale_revision", message: "草稿已被修改", retryable: false, request_id: null } },
          { status: 409 },
        ),
      ),
    );
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "我正在输入的重要内容" } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(screen.getByText(/草稿已在其他窗口更新/)).toBeInTheDocument();
    expect(input.value).toBe("我正在输入的重要内容");
  });
});
