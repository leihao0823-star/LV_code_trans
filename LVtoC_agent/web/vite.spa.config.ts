// 新工作台 SPA 的 Vite 配置（设计 §9.1/§10.3，D4）。
//
// 与旧 Next/vinext 链的 vite.config.ts 并存：旧链文件与依赖本阶段不删除
// （设计 §10.2），D6 验收后才合并。构建产物进 dist-spa/（已加入 .gitignore），
// D5 由 launcher 打包进 Python package-data。
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const apiTarget = process.env.LV_AGENT_API ?? "http://127.0.0.1:8312";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "dist-spa",
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    port: 5183,
    strictPort: false,
    proxy: {
      // 开发模式下 API 走本地 Python 服务；生产由 static.py 直接服务 SPA。
      "/api": { target: apiTarget, changeOrigin: false },
    },
  },
  // vitest 配置（npm test 由本文件驱动）。
  test: {
    environment: "jsdom",
    include: ["tests/spa/**/*.test.{ts,tsx}"],
    setupFiles: ["tests/spa/setup.ts"],
    css: false,
  },
});
