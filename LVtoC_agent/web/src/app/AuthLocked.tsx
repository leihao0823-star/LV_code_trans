/**
 * 认证锁定视图（§6.2/§9.1）：没有有效 bootstrap 凭证时展示。
 * 不自动重试交换（nonce 一次性）；引导用户回到桌面应用重新打开。
 */

import { LockKeyhole } from "lucide-react";
import { useSessionStore } from "../stores/session";
import type { JSX } from "react";

export function AuthLocked(): JSX.Element {
  const reason = useSessionStore((state) => state.lockReason);
  return (
    <div className="wb-locked">
      <div className="wb-locked-card" role="alert">
        <LockKeyhole size={26} aria-hidden />
        <h1>无法进入工作台</h1>
        <p>{reason ?? "启动凭证校验未通过。"}</p>
        <p className="wb-hint">
          工作台只能通过桌面应用启动的专用链接访问；请关闭本页并从桌面应用重新打开。
        </p>
      </div>
    </div>
  );
}
