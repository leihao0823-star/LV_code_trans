/** Structural/accessibility gates only: jsdom cannot establish actual pixel layout. */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { App } from "../../src/app/App";
import { useSessionStore } from "../../src/stores/session";
import { useUiStore } from "../../src/stores/ui";

const STYLES = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src", "styles");
const readStyle = (name: string): string => readFileSync(join(STYLES, name), "utf-8");
const readFeatureStyles = (): string => [...readStyle("features.css").matchAll(/@import "\.\/(features\/[^\"]+\.css)";/g)]
  .map((match) => readStyle(match[1]!)).join("\n");

describe("样式契约", () => {
  it("明暗主题正文和主要/危险按钮的普通及 hover 文本对比度至少4.5:1", () => {
    const css = readStyle("tokens.css");
    const blocks = [css.match(/:root\s*\{([^}]+)\}/)?.[1],
      css.match(/:root:not\(\[data-theme="light"\]\)\s*\{([^}]+)\}/)?.[1],
      css.match(/:root\[data-theme="dark"\]\s*\{([^}]+)\}/)?.[1]];
    const luminance = (hex: string): number => {
      const channels = [1, 3, 5].map((offset) => parseInt(hex.slice(offset, offset + 2), 16) / 255)
        .map((value) => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4);
      return channels[0]! * 0.2126 + channels[1]! * 0.7152 + channels[2]! * 0.0722;
    };
    for (const block of blocks) {
      expect(block).toBeDefined();
      const tokens = Object.fromEntries([...block!.matchAll(/--([\w-]+):\s*(#[\da-f]{6})/gi)]
        .map((match) => [match[1]!, match[2]!]));
      const pairs: Array<[string, string]> = [
        ...["surface-app", "surface-panel", "surface-raised"].flatMap((surface): Array<[string, string]> =>
          [["text-primary", surface], ["text-secondary", surface]]),
        ["action-primary-text", "action-primary"], ["action-primary-text", "action-primary-hover"],
        ["action-danger-text", "action-danger"], ["action-danger-text", "action-danger-hover"],
      ];
      for (const [foreground, background] of pairs) {
        const values = [luminance(tokens[foreground]!), luminance(tokens[background]!)].sort((a, b) => a - b);
        expect((values[1]! + 0.05) / (values[0]! + 0.05), `${foreground} on ${background}`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("共享阅读列、页边距与低高度输入限制存在；模态抽屉代替 fixed 覆盖栏", () => {
    const layout = readStyle("layout.css");
    const features = readFeatureStyles();
    expect(layout).toContain("minmax(0, 1fr)");
    expect(layout).toContain("min-width: 0");
    expect(layout).toContain("@media (max-height: 600px)");
    expect(layout).toContain(".wb-drawer-overlay");
    expect(features).toContain("max-width: 800px");
    expect(features).toContain("calc(100% - 32px)");
    expect(layout).not.toMatch(/\.wb-sidebar\s*\{[^}]*position: fixed/);
  });
  it("导航 rail 保持52px，footer 不覆盖列表，旧 hidden 保活链已退出", () => {
    const css = readStyle("layout.css");
    const features = readFeatureStyles();
    expect(css).toMatch(/\[data-sidebar="closed"\]\s*\{\s*--wb-sidebar-width: 52px/);
    expect(css).toContain("var(--wb-sidebar-width) minmax(0, 1fr)");
    expect(features).toMatch(/\.wb-sidebar-list\s*\{[^}]*min-height: 0/);
    expect(features).toMatch(/\.wb-sidebar-footer\s*\{[^}]*flex: none;[^}]*margin-top: auto/);
    expect(features).not.toContain(".wb-floating-actions");
  });
  it("reduced-motion、显式与系统深色两条路径保留", () => {
    expect(readStyle("base.css")).toContain("@media (prefers-reduced-motion: reduce)");
    expect(readStyle("base.css")).toContain("animation-duration: 0.01ms");
    const css = readStyle("tokens.css");
    expect(css).toContain('root[data-theme="dark"]');
    expect(css).toContain("@media (prefers-color-scheme: dark)");
    expect(css).toContain(':root:not([data-theme="light"])');
  });
});

describe("400px 模态结构冒烟", () => {
  it("主栏与 rail 可达，显式展开导航/检查栏时背景 inert，关闭恢复", async () => {
    window.innerWidth = 400;
    window.location.hash = "#bootstrap=nonce-0123456789abcdef";
    useSessionStore.setState({ phase: "boot", launchSession: null, lockReason: null });
    useUiStore.setState({ page: "workspace", selectedConversationId: "conv-1", rightPaneOpen: false });
    const { container } = render(<App />);
    await screen.findByRole("textbox", { name: "消息输入" });
    expect(container.querySelector(".wb-app")).toHaveAttribute("data-sidebar", "closed");
    const trigger = screen.getByRole("button", { name: "展开侧栏" });
    trigger.focus(); fireEvent.click(trigger);
    const navigation = screen.getByRole("dialog", { name: "会话导航" });
    expect(container).toHaveAttribute("inert");
    expect(within(navigation).getByRole("button", { name: "新对话" })).toBeInTheDocument();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(container).not.toHaveAttribute("inert");
    expect(trigger).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "展开详情面板" }));
    const detail = screen.getByRole("dialog", { name: "检查工作区" });
    expect(container).toHaveAttribute("inert");
    expect(screen.queryByRole("dialog", { name: "会话导航" })).not.toBeInTheDocument();
    fireEvent.click(within(detail).getByRole("button", { name: "收起右栏" }));
    expect(container).not.toHaveAttribute("inert");
    expect(screen.getByRole("textbox", { name: "消息输入" })).toBeInTheDocument();
    window.location.hash = "";
  });
});
