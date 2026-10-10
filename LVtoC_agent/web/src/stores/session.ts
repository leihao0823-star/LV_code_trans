/**
 * 会话 store（设计 §6.2、§9.1）。
 *
 * 启动流程：launcher 打开 `/#bootstrap=<nonce>`（fragment，永不出现在
 * query/请求行）→ 解析 → POST /session/exchange → bearer 只保存在本 store
 * 的内存闭包里，通过 http.setTokenSource 提供给传输层。成功后立刻用
 * history.replaceState 抹掉 fragment，nonce 不留在地址栏。
 *
 * 没有 nonce / 交换失败 → auth-locked（§9.1：锁定视图而非崩溃）。
 * token 与 nonce 不写 localStorage、不进日志、不渲染进 DOM。
 */

import { create } from "zustand";
import { api } from "../transport/client";
import { setTokenSource } from "../transport/http";

export type SessionPhase = "boot" | "ready" | "locked";

interface SessionStore {
  phase: SessionPhase;
  launchSession: string | null;
  /** 展示用错误文案（不含 token/nonce 值）。 */
  lockReason: string | null;
  bootstrap: () => Promise<void>;
  lock: (reason: string) => void;
}

let bearer: string | null = null;

/** 测试探针：确认 token 只在模块内存。 */
export function bearerInMemory(): string | null {
  return bearer;
}

function consumeBootstrapNonce(): string | null {
  const hash = window.location.hash;
  if (!hash.startsWith("#bootstrap=")) {
    return null;
  }
  const nonce = hash.slice("#bootstrap=".length);
  // 立即抹掉 fragment：nonce 一次性，且不应留在地址栏/历史。
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
  return nonce;
}

export const useSessionStore = create<SessionStore>((set) => ({
  phase: "boot",
  launchSession: null,
  lockReason: null,
  bootstrap: async () => {
    const nonce = consumeBootstrapNonce();
    if (nonce === null || nonce.length === 0) {
      set({
        phase: "locked",
        lockReason: "缺少启动凭证，请从桌面应用重新打开工作台",
      });
      return;
    }
    try {
      const response = await api.exchange({ nonce });
      bearer = response.token;
      setTokenSource(() => bearer);
      set({ phase: "ready", launchSession: response.launch_session, lockReason: null });
    } catch {
      // nonce 一次性：失败只能重开桌面入口，不自动重试交换。
      set({
        phase: "locked",
        lockReason: "启动凭证无效或已过期，请从桌面应用重新打开工作台",
      });
    }
  },
  lock: (reason) => {
    bearer = null;
    set({ phase: "locked", launchSession: null, lockReason: reason });
  },
}));
