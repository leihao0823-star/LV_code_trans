import { useEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import type { JSX } from "react";

const layers: HTMLElement[] = [];
const savedInert = new Map<HTMLElement, boolean>();
const FOCUSABLE = 'a[href],button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])';

function updateInert(): void {
  const top = layers[layers.length - 1];
  for (const child of Array.from(document.body.children)) {
    if (!(child instanceof HTMLElement)) continue;
    if (!savedInert.has(child)) savedInert.set(child, child.hasAttribute("inert"));
    if (top === undefined) {
      if (savedInert.get(child)) child.setAttribute("inert", "");
      else child.removeAttribute("inert");
    } else if (child === top) child.removeAttribute("inert");
    else child.setAttribute("inert", "");
  }
  if (top === undefined) savedInert.clear();
}

export function ModalLayer({ children, onClose, className = "wb-dialog-overlay" }: {
  children: ReactNode; onClose: () => void; className?: string;
}): JSX.Element {
  const ref = useRef<HTMLDivElement>(null);
  const closeRef = useRef(onClose);
  useEffect(() => { closeRef.current = onClose; }, [onClose]);
  useEffect(() => {
    const layer = ref.current;
    if (layer === null) return;
    const restore = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    layers.push(layer); updateInert();
    const nodes = () => Array.from(layer.querySelectorAll<HTMLElement>(FOCUSABLE))
      .filter((node) => {
        if (node.closest("[hidden],[inert]") !== null || node.matches(':disabled,input[type="hidden"]')) return false;
        for (let ancestor: HTMLElement | null = node; ancestor !== null; ancestor = ancestor.parentElement) {
          const style = window.getComputedStyle(ancestor);
          if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") return false;
          if (ancestor === layer) break;
        }
        return true;
      });
    const first = nodes().find((node) => !node.classList.contains("wb-dialog-close"));
    (first ?? nodes()[0] ?? layer).focus();
    const onKey = (event: KeyboardEvent) => {
      if (layers[layers.length - 1] !== layer) return;
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeRef.current(); }
      if (event.key !== "Tab") return;
      const items = nodes();
      const firstItem = items[0]; const last = items[items.length - 1];
      if (firstItem === undefined || last === undefined) { event.preventDefault(); layer.focus(); return; }
      if (!layer.contains(document.activeElement) || (event.shiftKey && document.activeElement === firstItem)) {
        event.preventDefault(); (event.shiftKey ? last : firstItem).focus();
      } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); firstItem.focus(); }
    };
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("keydown", onKey, true);
      const index = layers.indexOf(layer); if (index >= 0) layers.splice(index, 1);
      updateInert();
      if (restore?.isConnected && restore.closest("[inert]") === null) restore.focus();
    };
  }, []);
  return createPortal(<div ref={ref} className={className} tabIndex={-1}
    onMouseDown={(event) => { if (event.currentTarget === event.target && layers[layers.length - 1] === ref.current) onClose(); }}>
    {children}
  </div>, document.body);
}
