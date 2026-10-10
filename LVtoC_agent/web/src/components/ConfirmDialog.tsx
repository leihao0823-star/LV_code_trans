/** 二次确认对话框：破坏性操作（删除会话、强停 run）统一走这里。 */

import { useState } from "react";
import { Button } from "./Button";
import { Dialog } from "./Dialog";
import type { JSX } from "react";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  body: string;
  confirmLabel: string;
  cancelLabel?: string;
  acknowledgementLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({
  open,
  title,
  body,
  confirmLabel,
  cancelLabel = "取消",
  acknowledgementLabel = "我已了解此操作不可撤销",
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps): JSX.Element | null {
  const [acknowledged, setAcknowledged] = useState(false);
  // 每次打开重新确认：渲染期对照上一次 open（props 调整模式，
  // 避免 effect 内同步 setState 触发级联渲染）。
  const [wasOpen, setWasOpen] = useState(open);
  if (open !== wasOpen) {
    setWasOpen(open);
    if (open) {
      setAcknowledged(false);
    }
  }
  return (
    <Dialog
      open={open}
      title={title}
      onClose={onCancel}
      width={440}
      footer={
        <>
          <Button variant="ghost" onClick={onCancel} disabled={busy}>
            {cancelLabel}
          </Button>
          <Button
            variant={danger ? "danger" : "primary"}
            onClick={onConfirm}
            busy={busy}
            disabled={danger && !acknowledged}
          >
            {confirmLabel}
          </Button>
        </>
      }
    >
      <p className="wb-confirm-body">{body}</p>
      {danger && (
        <label className="wb-confirm-ack">
          <input
            type="checkbox"
            checked={acknowledged}
            onChange={(event) => {
              setAcknowledged(event.target.checked);
            }}
          />
          {acknowledgementLabel}
        </label>
      )}
    </Dialog>
  );
}
