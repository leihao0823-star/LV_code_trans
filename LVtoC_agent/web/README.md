# LV Agent 工作台 SPA

本目录是生产桌面工作台的 React / TypeScript / Vite 前端，调用本地 Python 工作台的 `/api/v1` HTTP API 和 fetch-SSE。旧 Next/vinext、Cloudflare Worker、Drizzle/D1 和 `/api/chat` 链路已移除；不再提供 hosted 模型转发服务。

## 环境与检查

前端开发与构建需要 Node.js >=22.13.0 和 npm。以下命令在 `LVtoC_agent/web/` 执行：

```powershell
npm ci --registry=https://registry.npmjs.org/
npm run typecheck
npm run lint
npm test
npm run build
```

- `package-lock.json` 是依赖锁定基线；依赖声明改变时正常执行 `npm install` 更新它，不删除 lock 以触发全面升级。
- `vite.config.ts` 是唯一 Vite / Vitest 配置，`tsconfig.json` 保持 strict TypeScript 检查。
- `npm test` 运行 `tests/spa/` 中的 Vitest、Testing Library 与 MSW 测试；这些是离线协议/UI 回归，不代表真实 LabVIEW、模型端到端或迁移验收。
- 构建输出为 `dist-spa/`，不直接写入 Python 包内资产。
- `.gitattributes` 将源 `index.html` 固定为 LF，避免 Windows 换行经 Vite 保留后造成入口产物混合换行；不要手改包内 HTML 来绕过构建/同步一致性检查。

## 生产运行与资产交付

生产入口是 Python 的 `lv-agent-desktop`（或应用根的桌面启动脚本），不是 `npm run dev`。launcher 启动回环 HTTP 服务并打开带一次性 bootstrap nonce 的浏览器地址；前端交换 nonce 后仅在 JavaScript 内存中保存 bearer。会话与运行记录由 Python 工作台持久化，浏览器不保存 API 密钥。

发布时，在 `LVtoC_agent/` 应用根执行：

```powershell
py -3.10-32 -B scripts/sync_workbench_assets.py
py -3.10-32 -B scripts/sync_workbench_assets.py --check
```

普通同步将 `web/dist-spa/` 复制到 `lv_trans/workbench/webassets/` 并清理陈旧资产；`--check` 只读比较文件集合和字节，退出码 0 表示一致、1 表示差异、2 表示缺少构建入口。应先完成构建再同步和打包。生产 launcher 使用入包静态资产，运行时无需 Node。本目录的构建成功不等于已经完成同步或发布验收。

## 独立前端开发

```powershell
npm run dev
# 可选：将代理指向明确的本地开发后端
$env:LV_AGENT_API = 'http://127.0.0.1:8312'
npm run dev
```

Vite 默认端口为 5183，占用时可选择其他端口；`/api` 默认代理到 `http://127.0.0.1:8312`。此命令不会启动 Python、生成 bootstrap nonce 或完成认证。开发代理保留 Host/Origin，不绕过后端的 Host、Origin 和一次性 bootstrap 检查；直接打开 Vite 页面不保证能连接生产 launcher 的随机端口服务。需要完整工作台时使用生产入口与已同步资产，不为开发放宽安全检查。

聊天与转换设置由工作台设置界面及后端各自 scope 管理；转换侧配置不等同于聊天配置。前端不再使用旧 `.env.example` 或浏览器 `sessionStorage` 模型密钥方案。

## 目录与契约

- `index.html` / `src/main.tsx`：SPA 入口。
- `src/app/`、`src/features/`、`src/components/`：应用装配、会话/输入/审批/产物/设置等 UI。
- `src/transport/`：typed HTTP、统一错误与 fetch-SSE 解析/重连。
- `src/stores/`：认证内存态、run 投影及非敏感界面偏好。
- `src/contracts/`：wire 契约与生成的 `schema.d.ts`。
- `src/styles/`：工作台样式；`public/`：保留的公共静态资源。
- `tests/spa/`：前端回归与共享 SSE wire 夹具。

`npm run contracts:generate` 调用 Python 3.10-32 的 schema exporter，再由 openapi-typescript 生成类型，需要后端依赖已安装。`npm run contracts:check` 重新生成并检查 `schema.d.ts` 与 Git 基线的差异；不要手工编辑生成类型以掩盖契约不一致。
