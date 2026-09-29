// 工作台 SPA 配置；dist-spa 由同步脚本打包进 Python package-data。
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
      // 开发代理不绕过后端 Host/Origin/bootstrap 安全检查。
      "/api": { target: apiTarget, changeOrigin: false },
    },
  },
  test: {
    environment: "jsdom",
    include: ["tests/spa/**/*.test.{ts,tsx}"],
    setupFiles: ["tests/spa/setup.ts"],
    css: false,
  },
});
