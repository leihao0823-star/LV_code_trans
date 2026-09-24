/**
 * 记录区滚动行为（§9.3）：粘底时新内容自动跟随；上滚后出现
 * “有新内容”提示；点击提示回到底部并恢复粘附。
 * jsdom 无布局：scrollHeight/clientHeight 用 defineProperty 模拟。
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import { Transcript } from "../../src/features/transcript/Transcript";
import { useRunsStore } from "../../src/stores/runs";
import type { AnyEventEnvelope } from "../../src/contracts/events";

function makeClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function envelope(sequence: number, text: string): AnyEventEnvelope {
  return {
    schema_version: 1,
    type: "assistant.delta",
    conversation_id: "conv-1",
    request_id: "run-1",
    sequence,
    timestamp: "2026-09-24T08:00:00+00:00",
    payload: { text },
  };
}

function setScrollMetrics(el: HTMLElement, top: number, height = 1000, client = 400): void {
  Object.defineProperty(el, "scrollTop", { value: top, configurable: true, writable: true });
  Object.defineProperty(el, "scrollHeight", { value: height, configurable: true });
  Object.defineProperty(el, "clientHeight", { value: client, configurable: true });
}

describe("Transcript 滚动与“有新内容”", () => {
  beforeEach(() => {
    useRunsStore.setState({ tails: {}, activeByConversation: {} });
    useRunsStore.getState().beginTail("conv-1", "run-1");
    useRunsStore.getState().ingest("run-1", envelope(1, "第一段"));
  });

  it("粘底时新事件自动跟随，不出现提示", async () => {
    const { container } = render(
      <QueryClientProvider client={makeClient()}>
        <Transcript conversationId="conv-1" activeRequestId="run-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("第一段");
    const scroller = container.querySelector<HTMLElement>(".wb-transcript");
    if (scroller === null) {
      expect.unreachable("缺少滚动容器");
      return;
    }
    setScrollMetrics(scroller, 600); // 距底 0：粘附
    fireEvent.scroll(scroller);
    useRunsStore.getState().ingest("run-1", envelope(2, "第二段"));
    // 尾部文本是累积的（同一 markdown 段落“第一段第二段”）：用子串匹配。
    await screen.findByText(/第二段/);
    expect(container.querySelector(".wb-new-content-pill")).toBeNull();
    expect(scroller.scrollTop).toBe(1000); // 被推到底
  });

  it("上滚后新事件不自动滚动，出现提示；点击回底", async () => {
    const { container } = render(
      <QueryClientProvider client={makeClient()}>
        <Transcript conversationId="conv-1" activeRequestId="run-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("第一段");
    const scroller = container.querySelector<HTMLElement>(".wb-transcript");
    if (scroller === null) {
      expect.unreachable("缺少滚动容器");
      return;
    }
    setScrollMetrics(scroller, 0); // 1000-0-400=600 > 80：上滚
    fireEvent.scroll(scroller);
    useRunsStore.getState().ingest("run-1", envelope(2, "新到内容"));
    await waitFor(() => {
      expect(container.querySelector(".wb-new-content-pill")).not.toBeNull();
    });
    expect(scroller.scrollTop).toBe(0); // 未被拉动
    fireEvent.click(screen.getByRole("button", { name: /有新内容/ }));
    await waitFor(() => {
      expect(container.querySelector(".wb-new-content-pill")).toBeNull();
    });
    expect(scroller.scrollTop).toBe(1000);
  });

  it("完成后历史消息与活跃尾部同时可见", async () => {
    const { container } = render(
      <QueryClientProvider client={makeClient()}>
        <Transcript conversationId="conv-1" activeRequestId="run-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("你好");
    await screen.findByText("第一段");
    expect(container.querySelector(".wb-active-run")).not.toBeNull();
  });
});
