# LV Agent 工作台 SPA

外观与密度由 App 在首屏布局前应用。WorkspaceHeader 统一首页、对话和设置的标题与操作。基础颜色、状态和密度见 styles/tokens.css，设置编辑器样式随设置路由按需加载。设置容器宽度不超过 820px 时分类切换到顶部，审批卡按自身宽度换行。

首页 TaskStart 和空会话 ConversationStart 共用三个任务模板。模板仅编辑草稿，不发起模型调用。ReplyBody 对超过 3200 个 UTF-16 单元或 80 行的助手内容显示纯文本首尾，展开后才解析完整 Markdown。消息复制仍使用原文，引用沿用原长度和权限限制。

本目录是生产桌面工作台的 React / TypeScript / Vite 前端，调用本地 Python 工作台的 `/api/v1` HTTP API 和 fetch-SSE。旧 Next/vinext、Cloudflare Worker、Drizzle/D1 和 `/api/chat` 链路已移除；不再提供 hosted 模型转发服务。

侧栏“编辑项目”从项目详情读取名称、源目录和 revision。保存时向项目端点提交 PATCH，更换目录需带原生选择票据。新建项目对话的返回值只含 conversation，输入框仅显示手动选择的附件。对话复用 assistant.progress 展示 VI 名、实际字符区间和转换进度，历史消息恢复同一份记录。

工作台与设置共用浅色、深色、跟随系统主题和密度偏好。Electron 通过预加载的主题接口恢复选项，源码浏览器通过本地存储读取偏好。侧栏顶部可新建独立对话或搜索历史，项目行可新建项目对话。检查工作区显示所选轮次的活动与工件。设置中的当前聊天模型、凭据状态和分类存储占用均来自后端快照。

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
- `npm test` 先运行Node契约工具回归，再运行 `tests/spa/` 中的 Vitest、Testing Library 与 MSW 测试；这些是离线协议/UI 回归，不代表真实 LabVIEW、模型端到端或迁移验收。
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

### 契约生成与只读检查

三个命令共用正式入口 `scripts/contracts.mjs`，使用已有后端依赖和本地 openapi-typescript；不会安装依赖或通过 npx 下载工具。Python 按 `--python`、`LV_TRANS_CONTRACT_PYTHON`、项目 `.venv` 的顺序选择；显式无效值直接失败，不回退。带目录分隔符的相对解释器路径按调用工作目录解析，裸名称按PATH查找；不接受带参数的命令串。默认不限32位，schema-only导出不连接LabVIEW。

```powershell
npm run contracts:check
# 可选：明确一个已装依赖的解释器路径（不是带参数的命令串）
npm run contracts:check -- --python "D:\Python Env\python.exe"
# 或 $env:LV_TRANS_CONTRACT_PYTHON = 'D:\Python Env\python.exe'
npm run contracts:generate
npm run contracts:openapi
# 隔离预览输出，不覆盖 web 基线；相对路径基于当前工作目录
npm run contracts:generate -- --out-dir ../output/contracts-preview
```

`check` 在独立系统临时目录生成，再逐字节比较工作树的 `openapi.workbench.json` 与 `src/contracts/schema.d.ts`；不依赖Git、不覆写基线，重复或失败检查保持基线内容/mtime。临时生成与清理仍有受控磁盘写入，不能称零副作用。退出码0表示一致，1表示缺文件/字节漂移，2表示配置、生成、路径类型或清理错误；应修复后端契约并明确运行generate，不要手改生成类型掩盖漂移。

`generate` 显式写两个文件；`openapi` 只写JSON。两者支持 `--out-dir` 指定输出根，内部相对路径固定；check拒绝该选项。生成不是跨文件原子事务，IO失败需核对两个文件后重试；不构成发布。未知/重复/缺值参数、基线目录或符号链接、无效解释器/缺依赖、空类型产物均拒绝。仅支持OpenAPI3.0/3.1、本地片段 `$ref`、inline discriminator及本地片段mapping值；拒绝discriminator/mapping对象自身的 `$ref`、字符串externalValue、远程/文件ref、应用根或web中的Redocly配置。这些限制在类型生成前检查，不自动加载用户配置。

`npm test` 先运行 `tests/contracts/*.test.mjs` 的Node文件/进程边界回归，再运行既有SPA回归；lint同时覆盖正式驱动及其测试。schema检查或SPA通过都不是实际浏览器、COM/模型或发行资格。

### HTTP运行时解码

`src/contracts/responses.ts`与`transport/client.ts`逐端点绑定运行时解码/请求身份，`request`没有未校验的默认路径。坏JSON、错型、未知API/event版本或非法sequence以固定`protocol_error`失败；204仅secret端点，幂等GET的JSON null仍不证明请求未接受。Composer协议失败保持接受未知并GET核对，禁止重发可能已消费grant的POST。

允许兼容附加字段；仅schema明确defaults补合法缺失，显式null/错型拒绝。HTTP run快照投影为现有store字段，nullable工具可选值转省略；SSE规则未改。后端Summary/Detail、取消三值域、challenge字符串及shutdown ID数组按真实契约消费，不能沿用旧假数据形状。新增/修改端点须同步生成契约、API类型、decoder和真实正例/坏输入回归；只读contracts:check不等于runtime decoder已覆盖新字段。

本组Node41/SPA314、lint/typecheck与只读check通过，完整记录见[实施报告](../docs/项目更新文档.md#history)。这是源码离线验证，未build/同步包内资产；性能、真实浏览器及发行资格未验收。
