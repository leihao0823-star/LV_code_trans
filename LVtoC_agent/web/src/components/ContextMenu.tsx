import { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import type { JSX } from "react";
import "../styles/context-menu.css";

export interface MenuPosition { x: number; y: number }

export function ContextMenu({ position, onClose, onRename, onDelete }: {
  position: MenuPosition; onClose: () => void; onRename: () => void; onDelete: () => void;
}): JSX.Element {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    ref.current?.querySelector<HTMLButtonElement>("button")?.focus();
    return () => previous?.focus();
  }, []);
  return createPortal(<div className="wb-menu-backdrop" onMouseDown={(event) => {
    if (event.target === event.currentTarget) onClose();
  }} onContextMenu={(event) => { event.preventDefault(); onClose(); }}>
    <div role="menu" aria-label="会话操作" className="wb-context-menu" ref={ref}
      style={{ left: Math.max(16, Math.min(position.x, window.innerWidth - 196)), top: Math.max(16, Math.min(position.y, window.innerHeight - 120)) }}
      onKeyDown={(event) => {
        if (event.key === "Escape" || event.key === "Tab") {
          event.preventDefault(); onClose(); return;
        }
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const items = Array.from(ref.current?.querySelectorAll<HTMLButtonElement>("button") ?? []);
        const current = items.indexOf(document.activeElement as HTMLButtonElement);
        const index = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 :
          (current + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
        items[index]?.focus();
      }}>
      <button type="button" role="menuitem" onClick={onRename}>重命名</button>
      <button type="button" role="menuitem" onClick={onDelete}>删除会话</button>
    </div>
  </div>, document.body);
}
