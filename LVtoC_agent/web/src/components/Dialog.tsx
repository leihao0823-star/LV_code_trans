/**
 * 对话框（§9.4）：焦点圈闭 + 关闭时焦点还原 + Escape 关闭 +
 * aria-modal/labelledBy。不做 portal 也能满足圈闭：对话框渲染在应用
 * 根内、覆盖层拦截其余交互，Tab 在面板内循环。
 */

import {
  useCallback,
  useEffect,
  useId,
  useRef,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import type { JSX } from "react";

interface DialogProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  width?: number;
}

// 圈闭序列排除标题栏关闭按钮（.wb-dialog-close）：初始焦点与 Tab 循环都以
// 内容控件优先（§9.4）；关闭仍可用 Escape / 覆盖层点击 / Tab 到达按钮本体。
const FOCUSABLE =
  'a[href], button:not([disabled]):not(.wb-dialog-close), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function Dialog({
  open,
  title,
  onClose,
  children,
  footer,
  width = 480,
}: DialogProps): JSX.Element | null {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const titleId = useId();

  useEffect(() => {
    if (!open) {
      return;
    }
    restoreRef.current = document.activeElement as HTMLElement | null;
    const panel = panelRef.current;
    const first = panel?.querySelector<HTMLElement>(FOCUSABLE) ?? null;
    (first ?? panel)?.focus();
    return () => {
      // 关闭还原触发元素焦点（§9.4）
      restoreRef.current?.focus?.();
    };
  }, [open]);

  const onKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onClose();
        return;
      }
      if (event.key !== "Tab") {
        return;
      }
      const panel = panelRef.current;
      if (panel === null) {
        return;
      }
      const nodes = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE));
      if (nodes.length === 0) {
        event.preventDefault();
        panel.focus();
        return;
      }
      const first = nodes[0];
      const last = nodes[nodes.length - 1];
      if (first === undefined || last === undefined) {
        // noUncheckedIndexedAccess：长度已判非零，这里只是类型层兜底。
        event.preventDefault();
        panel.focus();
        return;
      }
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    },
    [onClose],
  );

  if (!open) {
    return null;
  }

  return (
    <div
      className="wb-dialog-overlay"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="wb-dialog"
        style={{ maxWidth: width }}
        tabIndex={-1}
        onKeyDown={onKeyDown}
      >
        <header className="wb-dialog-header">
          <h2 id={titleId} className="wb-dialog-title">
            {title}
          </h2>
          <button
            type="button"
            className="wb-dialog-close"
            aria-label="关闭"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <div className="wb-dialog-body">{children}</div>
        {footer !== undefined && (
          <footer className="wb-dialog-footer">{footer}</footer>
        )}
      </div>
    </div>
  );
}
