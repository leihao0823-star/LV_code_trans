import { X } from "lucide-react";
import { useId, type ReactNode } from "react";
import { ModalLayer } from "./ModalLayer";
import type { JSX } from "react";

interface DialogProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  width?: number;
  className?: string;
}

export function Dialog({ open, title, onClose, children, footer, width = 480, className }: DialogProps): JSX.Element | null {
  const titleId = useId();
  if (!open) return null;
  return <ModalLayer onClose={onClose}>
    <div role="dialog" aria-modal="true" aria-labelledby={titleId} className={["wb-dialog", className].filter(Boolean).join(" ")} style={{ maxWidth: width }} tabIndex={-1}>
      <header className="wb-dialog-header">
        <h2 id={titleId} className="wb-dialog-title">{title}</h2>
        <button type="button" className="wb-dialog-close" aria-label="关闭" onClick={onClose}><X size={17} aria-hidden /></button>
      </header>
      <div className="wb-dialog-body">{children}</div>
      {footer !== undefined && <footer className="wb-dialog-footer">{footer}</footer>}
    </div>
  </ModalLayer>;
}
