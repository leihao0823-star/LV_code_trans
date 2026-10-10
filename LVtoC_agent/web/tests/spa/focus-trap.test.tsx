/**
 * 对话框焦点管理（§9.4）：Tab 圈闭、Shift+Tab 回绕、Escape 关闭、
 * 关闭后焦点还原到触发元素。
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { useRef, useState } from "react";
import { Popover, SelectionItem } from "../../src/components/Popover";
import { describe, expect, it, vi } from "vitest";
import { Dialog } from "../../src/components/Dialog";
import type { JSX } from "react";

function Harness(): JSX.Element {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button type="button" id="trigger" onClick={() => { setOpen(true); }}>
        打开
      </button>
      <Dialog open={open} title="测试对话框" onClose={() => { setOpen(false); }} footer={<button type="button" id="ok">确定</button>}>
        <button type="button" id="inner-1">第一项</button>
        <button type="button" id="inner-2">第二项</button>
      </Dialog>
    </div>
  );
}

function PopupHarness(): JSX.Element {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState("一");
  return <><button ref={anchor} onClick={() => setOpen(true)}>选项触发</button>
    <Popover open={open} anchor={anchor} title="搜索选项" onClose={() => setOpen(false)}>
      <label>搜索<input type="search" /></label>
      <div role="radiogroup" aria-label="目录">{["一", "二"].map((title) => <SelectionItem key={title} title={title} selected={selected === title} onSelect={() => setSelected(title)} />)}</div>
    </Popover></>;
}

describe("Popover 可达选择", () => {
  it("focuses search, traps Tab, marks background inert, restores anchor on Escape", () => {
    const { container } = render(<PopupHarness />);
    const trigger = screen.getByRole("button", { name: "选项触发" });
    trigger.focus(); fireEvent.click(trigger);
    expect(screen.getByRole("searchbox", { name: "搜索" })).toHaveFocus();
    expect(container).toHaveAttribute("inert");
    const last = screen.getByRole("radio", { name: "二" }); last.focus();
    fireEvent.keyDown(last, { key: "Tab" });
    expect(screen.getByRole("button", { name: "关闭搜索选项" })).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus(); expect(container).not.toHaveAttribute("inert");
  });
  it("radio arrow/Home/End keys focus and select without a pointer", () => {
    render(<PopupHarness />); fireEvent.click(screen.getByText("选项触发"));
    const first = screen.getByRole("radio", { name: "一" }); first.focus();
    fireEvent.keyDown(first, { key: "ArrowDown" });
    expect(screen.getByRole("radio", { name: "二" })).toHaveFocus();
    expect(screen.getByRole("radio", { name: "二" })).toHaveAttribute("aria-checked", "true");
    fireEvent.keyDown(document.activeElement!, { key: "Home" });
    expect(first).toHaveAttribute("aria-checked", "true");
  });
  it("flips upward near the lower edge and clamps width/left to the viewport", () => {
    const originalWidth = window.innerWidth; const originalHeight = window.innerHeight;
    window.innerWidth = 1280; window.innerHeight = 800;
    try {
      render(<PopupHarness />);
      const trigger = screen.getByRole("button", { name: "选项触发" });
      const bounds = vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue({ left: 1200, right: 1270, top: 650, bottom: 680, width: 70, height: 30, x: 1200, y: 650, toJSON: () => ({}) });
      fireEvent.click(trigger);
      const dialog = screen.getByRole("dialog", { name: "搜索选项" });
      Object.defineProperty(dialog, "scrollHeight", { configurable: true, value: 600 });
      fireEvent(window, new Event("resize"));
      expect(dialog.style.left).toBe("904px"); expect(dialog.style.top).toBe("42px");
      expect(dialog.style.maxHeight).toBe("626px"); expect(dialog.parentElement).not.toHaveClass("wb-popover-fallback");
      bounds.mockRestore();
    } finally { window.innerWidth = originalWidth; window.innerHeight = originalHeight; }
  });
  it.each([[400, 800], [1000, 400]])("uses internal-scrolling dialog fallback at %ix%i", (width, height) => {
    const originalWidth = window.innerWidth; const originalHeight = window.innerHeight;
    Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: width });
    Object.defineProperty(window, "innerHeight", { configurable: true, writable: true, value: height });
    try {
      render(<PopupHarness />); fireEvent.click(screen.getByText("选项触发"));
      const dialog = screen.getByRole("dialog", { name: "搜索选项" });
      expect(dialog.parentElement).toHaveClass("wb-popover-fallback");
      expect(dialog.querySelector(".wb-popover-body")).not.toBeNull();
      expect(screen.getByRole("searchbox")).toHaveFocus();
    } finally {
      Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: originalWidth });
      Object.defineProperty(window, "innerHeight", { configurable: true, writable: true, value: originalHeight });
    }
  });
});

describe("Dialog 焦点圈闭", () => {
  it("打开后焦点进入面板第一个可聚焦元素", () => {
    render(<Harness />);
    const trigger = screen.getByText("打开");
    fireEvent.click(trigger);
    expect(document.activeElement?.id).toBe("inner-1");
  });

  it("完整 Tab 圈闭包含可达关闭按钮：footer Tab 回绕到关闭按钮", () => {
    render(<Harness />);
    fireEvent.click(screen.getByText("打开"));
    const dialog = screen.getByRole("dialog", { name: "测试对话框" });
    const controls = Array.from(dialog.querySelectorAll<HTMLButtonElement>("button"));
    expect(controls.map((node) => node.getAttribute("aria-label") ?? node.textContent)).toEqual(["关闭", "第一项", "第二项", "确定"]);
    for (const control of controls) {
      expect(control.tabIndex).toBe(0);
      expect(control).toBeEnabled();
    }
    const last = screen.getByText("确定");
    last.focus();
    fireEvent.keyDown(last, { key: "Tab" });
    expect(screen.getByRole("button", { name: "关闭" })).toHaveFocus();
  });

  it("关闭按钮上 Shift+Tab 回绕到 footer，初始焦点仍优先正文", () => {
    render(<Harness />);
    fireEvent.click(screen.getByText("打开"));
    expect(screen.getByText("第一项")).toHaveFocus();
    const first = screen.getByRole("button", { name: "关闭" });
    first.focus();
    fireEvent.keyDown(first, { key: "Tab", shiftKey: true });
    expect(document.activeElement?.id).toBe("ok");
  });

  it("Escape 关闭并把焦点还原给触发元素", () => {
    render(<Harness />);
    const trigger = screen.getByText("打开");
    // jsdom 的 click 不隐式聚焦，真实用户先聚焦再点击：
    trigger.focus();
    fireEvent.click(trigger);
    const first = screen.getByText("第一项");
    fireEvent.keyDown(first, { key: "Escape" });
    expect(screen.queryByText("第一项")).toBeNull();
    expect(document.activeElement?.id).toBe("trigger");
  });

  it("隐藏控件和禁用 fieldset 不进入初始焦点或 Tab 圈闭", () => {
    render(<Dialog open title="可见焦点" onClose={() => undefined} footer={<button>末项</button>}>
      <div style={{ display: "none" }}><button>隐藏项</button></div>
      <button style={{ visibility: "hidden" }}>不可见项</button>
      <input type="hidden" tabIndex={0} />
      <fieldset disabled><button>禁用项</button></fieldset>
      <button>可用项</button>
    </Dialog>);
    expect(screen.getByRole("button", { name: "可用项" })).toHaveFocus();
    screen.getByRole("button", { name: "关闭" }).focus();
    fireEvent.keyDown(document.activeElement!, { key: "Tab", shiftKey: true });
    expect(screen.getByRole("button", { name: "末项" })).toHaveFocus();
  });

  it("嵌套对话框仅最上层处理 Escape，逐层恢复焦点与背景", () => {
    function Nested(): JSX.Element {
      const [open, setOpen] = useState(false);
      return <Dialog open title="外层" onClose={() => undefined}>
        <button onClick={() => setOpen(true)}>打开内层</button>
        <Dialog open={open} title="内层" onClose={() => setOpen(false)}><button>内层内容</button></Dialog>
      </Dialog>;
    }
    const { container } = render(<Nested />);
    const trigger = screen.getByRole("button", { name: "打开内层" });
    trigger.focus();
    fireEvent.click(trigger);
    expect(container).toHaveAttribute("inert");
    expect(screen.getByRole("button", { name: "内层内容" })).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "内层" })).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    expect(screen.getByRole("dialog", { name: "外层" }).closest("[inert]")).toBeNull();
    expect(container).toHaveAttribute("inert");
  });

  it("onClose 在面板内交互触发时同样生效", () => {
    const onClose = vi.fn();
    render(
      <Dialog open title="关闭测试" onClose={onClose}>
        内容
      </Dialog>,
    );
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
