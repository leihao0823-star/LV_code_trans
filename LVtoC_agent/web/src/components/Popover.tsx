import { useId, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode, type RefObject, type JSX } from "react";
import { X, Check } from "lucide-react";
import { ModalLayer } from "./ModalLayer";

/** Anchored selection surface. Portal, inert, focus trap and stack belong to ModalLayer. */
export function Popover({ open, anchor, title, children, onClose, width = 360, className = "" }: {
  open: boolean; anchor: RefObject<HTMLElement | null>; title: string; children: ReactNode;
  onClose: () => void; width?: number; className?: string;
}): JSX.Element | null {
  const titleId = useId();
  const panel = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState<{ fallback: boolean; style: CSSProperties }>({ fallback: false, style: {} });
  useLayoutEffect(() => {
    if (!open) return;
    const place = () => {
      const viewport = window.visualViewport;
      const vw = viewport?.width ?? window.innerWidth; const vh = viewport?.height ?? window.innerHeight;
      const ox = viewport?.offsetLeft ?? 0; const oy = viewport?.offsetTop ?? 0;
      const fallback = vw <= 480 || vh <= 480;
      if (fallback) { setPosition({ fallback, style: {} }); return; }
      const rect = anchor.current?.getBoundingClientRect();
      if (!rect) { setPosition({ fallback: true, style: {} }); return; }
      const bottomSpace = oy + vh - rect.bottom - 24; const topSpace = rect.top - oy - 24;
      const measured = panel.current?.scrollHeight ?? 360;
      const below = bottomSpace >= Math.min(measured, 320) || bottomSpace >= topSpace;
      const maxHeight = Math.min(vh - 32, Math.max(120, below ? bottomSpace : topSpace));
      const height = Math.min(measured, maxHeight);
      const actualWidth = Math.min(width, vw - 32);
      setPosition({ fallback: false, style: { width: actualWidth, maxHeight,
        left: Math.max(ox + 16, Math.min(rect.left, ox + vw - actualWidth - 16)),
        top: Math.max(oy + 16, Math.min(below ? rect.bottom + 8 : rect.top - height - 8, oy + vh - height - 16)) } });
    };
    place();
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(place) : null;
    if (panel.current) observer?.observe(panel.current);
    window.addEventListener("resize", place); window.addEventListener("scroll", place, true);
    window.visualViewport?.addEventListener("resize", place); window.visualViewport?.addEventListener("scroll", place);
    return () => { observer?.disconnect(); window.removeEventListener("resize", place); window.removeEventListener("scroll", place, true);
      window.visualViewport?.removeEventListener("resize", place); window.visualViewport?.removeEventListener("scroll", place); };
  }, [open, anchor, width]);
  if (!open) return null;
  return <ModalLayer onClose={onClose} className={`wb-popover-layer${position.fallback ? " wb-popover-fallback" : ""}`}>
    <div ref={panel} className={`wb-popover ${className}`} role="dialog" aria-modal="true" aria-labelledby={titleId} style={position.style}>
      <header className="wb-popover-header"><h2 id={titleId}>{title}</h2>
        <button type="button" className="wb-dialog-close" aria-label={`关闭${title}`} onClick={onClose}><X size={16} aria-hidden /></button>
      </header>
      <div className="wb-popover-body">{children}</div>
    </div>
  </ModalLayer>;
}

/** Shared radio/checkbox presentation; native focusable buttons keep keyboard semantics explicit. */
export function SelectionItem({ title, description, icon, selected, disabled, multiple = false, onSelect }: {
  title: string; description?: ReactNode; icon?: ReactNode; selected: boolean; disabled?: boolean;
  multiple?: boolean; onSelect: () => void;
}): JSX.Element {
  return <button type="button" role={multiple ? "checkbox" : "radio"} aria-checked={selected} disabled={disabled}
    className="wb-selection-item" onClick={onSelect} onKeyDown={(event) => {
      if (multiple || !["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const group = event.currentTarget.closest('[role="radiogroup"]');
      if (!group) return;
      const items = Array.from(group.querySelectorAll<HTMLButtonElement>('[role="radio"]:not([disabled])'));
      const index = items.indexOf(event.currentTarget);
      const backwards = event.key === "ArrowUp" || event.key === "ArrowLeft";
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : (index + (backwards ? -1 : 1) + items.length) % items.length;
      event.preventDefault(); items[next]?.focus(); items[next]?.click();
    }}>
    {icon && <span className="wb-selection-icon">{icon}</span>}
    <span className="wb-selection-copy"><strong>{title}</strong>{description && <span>{description}</span>}</span>
    <span className="wb-selection-check" aria-hidden>{selected && <Check size={16} />}</span>
  </button>;
}
