/**
 * 对话框焦点管理（§9.4）：Tab 圈闭、Shift+Tab 回绕、Escape 关闭、
 * 关闭后焦点还原到触发元素。
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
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

describe("Dialog 焦点圈闭", () => {
  it("打开后焦点进入面板第一个可聚焦元素", () => {
    render(<Harness />);
    const trigger = screen.getByText("打开");
    fireEvent.click(trigger);
    expect(document.activeElement?.id).toBe("inner-1");
  });

  it("最后一个元素（footer 确定）上 Tab 回绕到第一个内容控件", () => {
    render(<Harness />);
    fireEvent.click(screen.getByText("打开"));
    // 圈闭序列 = 内容控件 + footer 按钮：[第一项, 第二项, 确定]。
    const last = screen.getByText("确定");
    last.focus();
    fireEvent.keyDown(last, { key: "Tab" });
    expect(document.activeElement?.id).toBe("inner-1");
  });

  it("第一个内容控件上 Shift+Tab 回绕到最后一个（footer 确定）", () => {
    render(<Harness />);
    fireEvent.click(screen.getByText("打开"));
    const first = screen.getByText("第一项");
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
