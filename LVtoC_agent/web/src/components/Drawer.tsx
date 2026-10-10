import { useId, type ReactNode } from "react";
import { ModalLayer } from "./ModalLayer";
import type { JSX } from "react";

export function Drawer({ side, title, onClose, children }: {
  side: "left" | "right"; title: string; onClose: () => void; children: ReactNode;
}): JSX.Element {
  const titleId = useId();
  return <ModalLayer onClose={onClose} className="wb-drawer-overlay">
    <section className="wb-drawer" data-side={side} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <h2 id={titleId} className="wb-visually-hidden">{title}</h2>
      {children}
    </section>
  </ModalLayer>;
}
