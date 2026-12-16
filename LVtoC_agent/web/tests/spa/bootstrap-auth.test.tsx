/**
 * bootstrap 认证流（§6.2/§9.1）：fragment nonce 一次性交换；
 * bearer 只在 JS 内存——不进 localStorage、不渲染进 DOM、不留在地址栏。
 *
 * 注意：session store 与 bearer 是模块级内存态；无 nonce 的用例必须最先
 * 运行（此后 bearer 已被成功用例填充），其余用例经 beforeEach 重置回
 * boot 并重新置入 nonce fragment。
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { App } from "../../src/app/App";
import { bearerInMemory, useSessionStore } from "../../src/stores/session";
import { TOKEN } from "./msw";
import { composerController, useComposerStore } from "../../src/features/composer/ComposerController";
import { useRunsStore } from "../../src/stores/runs";
import { useUiStore } from "../../src/stores/ui";

const NONCE = "nonce-0123456789abcdef";

describe("bootstrap 认证流", () => {
  beforeEach(() => {
    window.localStorage.clear();
    useSessionStore.setState({ phase: "boot", launchSession: null, lockReason: null });
  });

  afterEach(() => {
    window.location.hash = "";
    window.localStorage.clear();
  });

  it("没有 nonce：auth-locked，不持有 token（必须最先运行）", async () => {
    window.location.hash = "";
    const { container } = render(<App />);
    await waitFor(() => {
      expect(container.querySelector(".wb-locked")).toBeInTheDocument();
    });
    expect(bearerInMemory()).toBeNull();
  });

  it("启动凭证缺失时也沿用设备的主题与密度", async () => {
    const { theme, density } = useUiStore.getState();
    useUiStore.setState({ theme: "dark", density: "compact" });
    try {
      render(<App />);
      await screen.findByRole("heading", { name: "无法进入工作台" });
      expect(document.documentElement.dataset).toMatchObject({ theme: "dark", density: "compact" });
    } finally {
      act(() => { useUiStore.setState({ theme, density }); });
    }
  });

  it("nonce 交换成功：进入工作台，地址栏 fragment 被清除", async () => {
    window.location.hash = "#bootstrap=".concat(NONCE);
    render(<App />);
    await waitFor(() => {
      expect(screen.getByText("会话一")).toBeInTheDocument();
    });
    expect(window.location.hash).toBe("");
    expect(bearerInMemory()).toBe(TOKEN);
  });

  it("token 不出现在 localStorage 任何键值", async () => {
    window.location.hash = "#bootstrap=".concat(NONCE);
    render(<App />);
    await waitFor(() => {
      expect(screen.getByText("会话一")).toBeInTheDocument();
    });
    for (let index = 0; index < window.localStorage.length; index += 1) {
      const key = window.localStorage.key(index);
      const value = key === null ? "" : window.localStorage.getItem(key) ?? "";
      expect(key).not.toContain(TOKEN);
      expect(value).not.toContain(TOKEN);
    }
  });

  it("认证失效清除 bearer、运行、临时附件草稿和阅读位置", async () => {
    window.location.hash = "#bootstrap=".concat(NONCE);
    render(<App />);
    await screen.findByText("会话一");
    act(() => {
      composerController.hydrate({ id: "auth-draft", title: "临时", deleted: false, revision: 0, created_at: "", updated_at: "", draft_text: "不应残留", agent_mode: "auto", vi_permission_mode: "ask", has_pending_approval: false });
      useRunsStore.getState().beginTail("auth-draft", "auth-run");
      useUiStore.getState().rememberTranscript("auth-draft", 42, false);
      useSessionStore.getState().lock("凭证已失效");
    });
    await screen.findByText("凭证已失效");
    expect(bearerInMemory()).toBeNull();
    expect(useRunsStore.getState().tails).toEqual({});
    expect(useComposerStore.getState().entries).toEqual({});
    expect(useUiStore.getState().transcriptViews).toEqual({});
    expect(screen.queryByText("会话一")).not.toBeInTheDocument();
  });

  it("token 不渲染进 DOM", async () => {
    window.location.hash = "#bootstrap=".concat(NONCE);
    render(<App />);
    await waitFor(() => {
      expect(screen.getByText("会话一")).toBeInTheDocument();
    });
    expect(document.body.textContent ?? "").not.toContain(TOKEN);
  });
});
