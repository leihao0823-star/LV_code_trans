/**
 * vitest 全局 setup（jsdom 环境，globals=false：一切显式 import）。
 * - RTL 自动 cleanup（globals 关闭时不会自动注册）；
 * - matchMedia/scroll polyfill（jsdom 缺失）；
 * - MSW 服务器生命周期与请求间 reset。
 */

import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterAll, afterEach, beforeAll } from "vitest";
import { server } from "./msw";
import { composerController } from "../../src/features/composer/ComposerController";
import { useUiStore } from "../../src/stores/ui";

afterEach(() => {
  cleanup();
  composerController.reset();
  useUiStore.setState({ settingsDirty: false, settingsBusy: false, pendingNavigation: null, selectedRunId: null, transcriptViews: {} });
  window.innerWidth = 1280;
});

beforeAll(() => {
  server.listen({ onUnhandledRequest: "error" });
  installSignalBridge();
});

afterEach(() => {
  server.resetHandlers();
});

afterAll(() => {
  server.close();
});

// -- jsdom polyfills -----------------------------------------------------------------

if (typeof window.matchMedia !== "function") {
  window.matchMedia = (query: string): MediaQueryList =>
    ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }) as MediaQueryList;
}

// lib.dom 已声明 Element.scrollTo，但 jsdom 未实现：按运行时探测补齐。
const elementProto = Element.prototype as Element & { scrollTo?: () => void };
if (typeof elementProto.scrollTo !== "function") {
  elementProto.scrollTo = () => undefined;
}

// -- AbortSignal 域桥接 ----------------------------------------------------------------
// vitest jsdom 把 globalThis.AbortController 换成 jsdom 实现，而 MSW 拦截器/
// Node undici fetch 都按 Node 域 brand-check signal → TanStack Query queryFn
// 携带的 signal 会直接抛 "Expected signal to be an instance of AbortSignal"。
// 因此在 server.listen() 之后包一层全局 fetch（此时全局 fetch 已是 MSW 拦截器）：
// 预中止 → AbortError；否则剥离 signal 放行。测试不依赖传输层真实中断——取消
// 语义由 runs store / useRunStream 层的单元测试覆盖。生产代码不经过本文件。
function installSignalBridge(): void {
  const intercepted = globalThis.fetch.bind(globalThis);
  globalThis.fetch = (
    input: RequestInfo | URL,
    init?: RequestInit,
  ): Promise<Response> => {
    const { signal, ...rest } = init ?? {};
    if (signal === undefined || signal === null) {
      return intercepted(input, init);
    }
    if (signal.aborted) {
      return Promise.reject(new DOMException("Aborted", "AbortError"));
    }
    return intercepted(input, rest as RequestInit);
  };
}
