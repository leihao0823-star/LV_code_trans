/**
 * 响应式与 reduced-motion 契约（§9.4）。jsdom 无布局引擎，无法断言
 * 实际像素；这里验证两件事：
 * 1. 样式源码契约：400px/880px 断点与 prefers-reduced-motion 覆盖存在
 *    （防止重构时静默丢失）；
 * 2. 渲染冒烟：400px 视口下应用结构完整，无横向溢出类（overflow 溢出
 *    由 overflow:hidden + min-width:0 的源码契约保证）。
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { App } from "../../src/app/App";
import { useSessionStore } from "../../src/stores/session";
import { useUiStore } from "../../src/stores/ui";

const STYLES = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src", "styles");

function readStyle(name: string): string {
  return readFileSync(join(STYLES, name), "utf-8");
}

describe("样式契约", () => {
  it("layout.css：880px 覆盖层断点与 480px 页边距断点存在", () => {
    const css = readStyle("layout.css");
    expect(css).toContain("@media (max-width: 880px)");
    expect(css).toContain("@media (max-width: 480px)");
    expect(css).toContain("min-width: 0"); // 防横溢的网格最小宽度
  });

  it("shell 使用窄 rail、显式小屏列与非覆盖 footer，hidden 不被 flex 覆盖", () => {
    const css = readStyle("layout.css");
    const features = readStyle("features.css");
    expect(css).toMatch(/\[data-sidebar="closed"\]\s*\{\s*--wb-sidebar-width: 52px/);
    expect(css).toContain("var(--wb-sidebar-width) minmax(0, 1fr)");
    expect(css).toMatch(/\.wb-workspace\[hidden\]\s*\{\s*display: none/);
    const narrow = css.split("@media (max-width: 880px)")[1] ?? "";
    expect(narrow).toMatch(/\.wb-settings-page\s*\{\s*grid-column: 1/);
    expect(narrow).toMatch(/\[data-sidebar="closed"\]\s*\{\s*grid-template-columns: 52px minmax\(0, 1fr\)/);
    expect(narrow).toMatch(/\[data-sidebar="closed"\] > \.wb-settings-page\s*\{\s*grid-column: 2/);
    expect(features).toMatch(/\.wb-sidebar-list\s*\{[^}]*min-height: 0/);
    expect(features).toMatch(/\.wb-sidebar-footer\s*\{[^}]*flex: none;[^}]*margin-top: auto/);
    expect(features).not.toContain(".wb-floating-actions");
    expect(features).toMatch(/\.wb-workspace-actions\s*\{[^}]*flex: none/);
  });

  it("base.css：prefers-reduced-motion 禁用非必要动画", () => {
    const css = readStyle("base.css");
    expect(css).toContain("@media (prefers-reduced-motion: reduce)");
    expect(css).toContain("animation-duration: 0.01ms");
  });

  it("tokens.css：深色主题令牌与系统偏好两种路径", () => {
    const css = readStyle("tokens.css");
    expect(css).toContain('root[data-theme="dark"]');
    expect(css).toContain("@media (prefers-color-scheme: dark)");
    expect(css).toContain(':root:not([data-theme="light"])');
  });
});

describe("400px 渲染冒烟", () => {
  it("窄视口下完整渲染三栏骨架", async () => {
    window.innerWidth = 400;
    window.location.hash = "#bootstrap=nonce-0123456789abcdef";
    useSessionStore.setState({ phase: "boot", launchSession: null, lockReason: null });
    useUiStore.setState({ page: "workspace", selectedConversationId: "conv-1" });
    const { container } = render(<App />);
    await waitFor(() => {
      expect(screen.getByText("会话一")).toBeInTheDocument();
    });
    const app = container.querySelector<HTMLElement>(".wb-app");
    expect(app).not.toBeNull();
    expect(app?.getAttribute("data-sidebar")).toBe("open");
    expect(container.querySelector(".wb-main")).not.toBeNull();
    window.location.hash = "";
    window.innerWidth = 1280;
  });
});
