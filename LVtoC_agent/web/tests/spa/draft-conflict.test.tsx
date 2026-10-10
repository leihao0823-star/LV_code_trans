/**
 * 草稿防抖保存与 409 冲突（§9.3）：输入防抖 PATCH；stale_revision 时
 * 保留本地文本并提示冲突，不清空不覆盖。
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Composer } from "../../src/features/composer/Composer";
import { composerController } from "../../src/features/composer/ComposerController";
import type { ConversationDetailDto } from "../../src/contracts/api";
import { useRunsStore } from "../../src/stores/runs";
import { api } from "../../src/transport/client";
import { ApiError } from "../../src/transport/http";
import { server } from "./msw";

const CONVERSATION: ConversationDetailDto = {
  id: "conv-1",
  title: "会话一",
  created_at: "2026-09-24T08:00:00+00:00",
  updated_at: "2026-09-24T08:00:00+00:00",
  revision: 3,
  deleted: false,
  active_run: null,
  has_pending_approval: false,
  draft_text: "",
  agent_mode: "auto",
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
    composerController.reset();
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    vi.useFakeTimers();
  });

  afterEach(() => {
    composerController.reset();
    vi.restoreAllMocks();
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

  it("刷新后保留本地输入，只有明确重新应用才 PATCH 最新 revision", async () => {
    const save = vi.spyOn(api, "updateDraft").mockRejectedValueOnce(new ApiError(409,
      { code: "stale_revision", message: "changed", retryable: false, request_id: null }))
      .mockResolvedValue({ revision: 10, saved: true });
    vi.spyOn(api, "getConversation").mockResolvedValue({ ...CONVERSATION, revision: 9, draft_text: "远端内容" });
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "本地内容" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    fireEvent.change(input, { target: { value: "继续编辑的本地内容" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(save).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "重新应用本地草稿" })).not.toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "刷新远端草稿" })); });
    expect(input.value).toBe("继续编辑的本地内容");
    expect(screen.getByText("远端草稿：远端内容")).toBeInTheDocument();
    expect(save).toHaveBeenCalledTimes(1);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "重新应用本地草稿" })); });
    expect(save).toHaveBeenLastCalledWith("conv-1", { text: "继续编辑的本地内容", expected_revision: 9 });
    expect(input.value).toBe("继续编辑的本地内容");
  });

  it("放弃本地草稿采用已刷新的远端内容，不发送覆盖 PATCH", async () => {
    const save = vi.spyOn(api, "updateDraft").mockRejectedValue(new ApiError(409,
      { code: "stale_revision", message: "changed", retryable: false, request_id: null }));
    vi.spyOn(api, "getConversation").mockResolvedValue({ ...CONVERSATION, revision: 9, draft_text: "远端内容" });
    const input = renderComposer();
    fireEvent.change(input, { target: { value: "本地内容" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "刷新远端草稿" })); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "放弃本地草稿" })); });
    expect(input.value).toBe("远端内容");
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(save).toHaveBeenCalledTimes(1);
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
