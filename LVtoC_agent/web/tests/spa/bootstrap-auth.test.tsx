/**
 * bootstrap 认证流（§6.2/§9.1）：fragment nonce 一次性交换；
 * bearer 只在 JS 内存——不进 localStorage、不渲染进 DOM、不留在地址栏。
 *
 * 注意：session store 与 bearer 是模块级内存态；无 nonce 的用例必须最先
 * 运行（此后 bearer 已被成功用例填充），其余用例经 beforeEach 重置回
 * boot 并重新置入 nonce fragment。
 */

import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { App } from "../../src/app/App";
import { bearerInMemory, useSessionStore } from "../../src/stores/session";
import { TOKEN } from "./msw";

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

  it("token 不渲染进 DOM", async () => {
    window.location.hash = "#bootstrap=".concat(NONCE);
    render(<App />);
    await waitFor(() => {
      expect(screen.getByText("会话一")).toBeInTheDocument();
    });
    expect(document.body.textContent ?? "").not.toContain(TOKEN);
  });
});
