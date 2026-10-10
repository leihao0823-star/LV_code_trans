/**
 * 右栏宽度分隔条（§9.4）：role="separator" + 方向键调节 +
 * aria-valuenow/min/max；指针拖拽与键盘两种途径共用 setWidth。
 */

import { useCallback, type KeyboardEvent } from "react";
import type { JSX } from "react";

interface PaneSeparatorProps {
  width: number;
  min: number;
  max: number;
  setWidth: (width: number) => void;
  /** 指针拖拽起点（键盘路径走 setWidth）。 */
  onResizeStart?: (clientX: number) => void;
  label: string;
}

const STEP = 16;

export function PaneSeparator({
  width,
  min,
  max,
  setWidth,
  onResizeStart,
  label,
}: PaneSeparatorProps): JSX.Element {
  const onKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      let delta = 0;
      if (event.key === "ArrowLeft") {
        delta = -STEP;
      } else if (event.key === "ArrowRight") {
        delta = STEP;
      } else if (event.key === "Home") {
        event.preventDefault();
        setWidth(min);
        return;
      } else if (event.key === "End") {
        event.preventDefault();
        setWidth(max);
        return;
      } else {
        return;
      }
      event.preventDefault();
      setWidth(Math.min(max, Math.max(min, width + delta)));
    },
    [width, min, max, setWidth],
  );

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuenow={Math.round(width)}
      aria-valuemin={min}
      aria-valuemax={max}
      tabIndex={0}
      className="wb-pane-separator"
      onKeyDown={onKeyDown}
      onPointerDown={(event) => {
        event.currentTarget.setPointerCapture?.(event.pointerId);
        onResizeStart?.(event.clientX);
      }}
    />
  );
}
