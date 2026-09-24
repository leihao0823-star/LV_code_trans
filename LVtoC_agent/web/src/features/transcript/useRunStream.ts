/**
 * run 订阅驱动（设计 §7.4）：把 openRunStream 与 runs store 接起来。
 *
 * - 初次连接 cursor=null：服务端先发 ready+重放，前端靠 sequence 守护
 *   去重（§7.4 规则 2），无需精确初值；
 * - 断线/服务端 closed/EOF 未 complete → 以最后应用 sequence 重连；
 * - sequence 跳号（gap）→ 中断当前连接，GET /runs 权威快照整体替换
 *   投影（绝不续接陈旧尾部），再从快照 high_water 续订；
 * - run 终态或组件卸载时停止；没有 run.terminal 不宣称成功。
 */

import { useEffect } from "react";
import { api } from "../../transport/client";
import { openRunStream } from "../../transport/sse";
import { useRunsStore, type RunProjection } from "../../stores/runs";

const RECONNECT_DELAYS = [250, 1000, 4000];

export function useRunStream(
  conversationId: string | null,
  requestId: string | null,
): void {
  useEffect(() => {
    if (conversationId === null || requestId === null) {
      return;
    }
    const outer = new AbortController();
    void drive(conversationId, requestId, outer.signal);
    return () => {
      outer.abort();
    };
  }, [conversationId, requestId]);
}

async function drive(
  conversationId: string,
  requestId: string,
  outerSignal: AbortSignal,
): Promise<void> {
  const store = useRunsStore.getState;
  let cursor: number | null = null;
  for (let attempt = 0; ; attempt = Math.min(attempt + 1, RECONNECT_DELAYS.length - 1)) {
    if (outerSignal.aborted) {
      return;
    }
    const conn = new AbortController();
    const abortConn = () => conn.abort();
    outerSignal.addEventListener("abort", abortConn);
    let gap = false;

    const handle = await openRunStream({
      conversationId,
      requestId,
      cursor,
      signal: conn.signal,
      onFrame: (frame) => {
        if (frame.kind === "ready") {
          store().markStream(requestId, "live");
          return;
        }
        if (frame.kind === "event") {
          const result = store().ingest(requestId, frame.event);
          if (result === "gap") {
            gap = true;
            abortConn(); // 停止应用；等权威快照替换
          }
          return;
        }
        if (frame.kind === "complete") {
          store().markStream(requestId, "done");
        }
        // closed：服务端关闭订阅（队列满/limiter），走重连
      },
    });
    const outcome = await handle.wait();
    outerSignal.removeEventListener("abort", abortConn);

    if (outerSignal.aborted) {
      return;
    }
    if (outcome === "complete") {
      return; // run 终态：订阅自然结束
    }
    if (gap) {
      // 权威快照替换（§7.4 规则 6）
      try {
        const detail = await api.getRun(conversationId, requestId);
        store().replaceProjection(
          requestId,
          detail.projection as unknown as RunProjection,
        );
        cursor = detail.high_water;
        store().markStream(requestId, "live");
        attempt = -1; // 快照替换后立即重试连接
        continue;
      } catch {
        store().markStream(requestId, "reconnecting");
        // GET 失败：退避后重试整轮
      }
    } else {
      cursor = handle.lastSequence();
      store().markStream(requestId, "reconnecting");
    }
    if (await sleepAbortable(RECONNECT_DELAYS[attempt] ?? 4000, outerSignal)) {
      return;
    }
  }
}

function sleepAbortable(
  ms: number,
  signal: AbortSignal,
): Promise<boolean> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(finish, ms);
    function finish(): void {
      signal.removeEventListener("abort", finish);
      window.clearTimeout(timer);
      resolve(signal.aborted);
    }
    signal.addEventListener("abort", finish);
  });
}
