# LVtoC_agent

开发、测试和临时验证文件的保留规则见 [AGENTS.md](AGENTS.md)。一次性验证文件完成后
必须删除；正式回归测试与正式入口脚本继续作为项目资产维护。

LabVIEW VI → Python/C 自动转换框架（基于 NI vi_advisor）。

## 快速开始

```bash
cd LVtoC_agent
pip install -r requirements.txt
# 可选：pip install -e .   # 安装后可在任意目录 python -m lv_trans 或 lv-trans

# 复制转换配置（目标语言 python | c）
copy config\conversion.json.example config\conversion.json

# 单 VI 提取（只提取伪代码存档；须在 LVtoC_agent 目录下执行，或 pip install -e .）
python -m lv_trans path/to/file.vi --output output

# 单 VI 完整转换（M1 管线：伪代码 → IR → Python；--target c 附带 c/<fn>.h/.c）
python -m lv_trans path/to/file.vi --convert --target c --output output
# 等价脚本入口（可加 --exec 运行验证）
python scripts/run_single_vi_pipeline.py path/to/file.vi --exec --emit-c

# 实验脚本（compare_dfig_ai_semantic.py 已自动加入 PYTHONPATH）
python scripts/compare_dfig_ai_semantic.py

# 批量转换（读取 config/conversion.json，CLI 可覆盖；--target python|c 在此路径生效）
python -m lv_trans path/to/vi_folder --folder --config config/conversion.json --resume

# 跨项目共享 SDK（M3）：运行前加载、结束回灌，冲突自动改名并重写引用
python scripts/run_batch_pipeline.py path/to/vi_folder --shared-sdk D:\sdk_store

# C 后端覆盖率报告（M4；扫描 output/**/ir/*.json）
python scripts/c_coverage_report.py
```

以下 `<out>` 为指定的输出根（默认 `output/`，CLI 不统一自动创建 `<run>` 子层）：

- 单 VI 交付代码：`<out>/vi_modules/`；`--target c` 另生成 `<out>/c/` 文件对，仍以 Python 为验证载体。
- CLI 目录批量交付代码：`<out>/python/` 或 `<out>/c/`。
- JSON 报告：`<out>/reports/`（按入口生成逐项记录、批量报告、指标等）。
- 中间产物：提取缓存位于 `<out>/.lv_trans/pseudo/`；单 VI IR 位于 `<out>/ir/`，批量 IR/semantic 等位于 `<out>/.lv_trans/`。
- COM 批量可靠性框架：[docs/COM批量非阻塞与VI错误处理优化方案.md](docs/COM批量非阻塞与VI错误处理优化方案.md)（Phase 0 规整 → Preflight → Session Guard）

## 目录说明

| 路径 | 说明 |
|------|------|
| `lv_trans/` | Python 转换框架（按功能分子包；`workbench/` 为 D5 起的桌面工作台后端与 launcher） |
| `web/` | 前端工程：工作台 SPA（`src/`，构建产物入包 `lv_trans/workbench/webassets/`）与旧 Next 聊天链并存 |
| `config/` | AI 等运行时配置 |
| `docs/` | 架构与路线图文档 |
| `examples/` | 参考代码样例 |
| `tests/` | 单元测试 |
| `output/` | 转换产物（默认输出目录） |

## AI 配置（可选）

**智谱 GLM-4.7：**

```bash
copy config\ai_config.glm.example.json config\ai_config.json
# 填入 api_key（勿提交到 git）
```

复制上述配置模板后，可使用环境变量覆盖敏感字段（推荐，避免密钥落盘）。当前无配置文件的
普通兼容协议 fallback 不完整读取 BASE_URL/MODEL，不能把仅设置环境变量视为等价配置：

```bash
set LV_TRANS_AI_API_KEY=your_key
set LV_TRANS_AI_BASE_URL=https://open.bigmodel.cn/api/paas/v4
set LV_TRANS_AI_MODEL=glm-4.7
```

**OpenAI 兼容：**

```bash
copy config\ai_config.json.example config\ai_config.json
```

## 桌面 Agent（GLM / 通用大模型）

Windows 下可直接双击 `run_lv_agent.bat`，或在项目目录运行：

```bash
python scripts/run_desktop_agent.py
```

安装项目后也可使用：

```bash
lv-agent-desktop
```

桌面工作台为前后端架构：launcher 在后台启动只监听 `127.0.0.1` 的本地服务并自动打开浏览器
界面（预构建 SPA 随包分发，运行不需要 Node）；Tk 只保留一个隐藏窗口用于系统文件/文件夹
选择对话框。聊天默认使用 GLM / `glm-5.3`，设置在界面“设置”面板配置并保存在当前用户应用
数据目录的工作台数据库中，不读取项目 `config/ai_config.json` 或 `LV_TRANS_AI_*` 环境变量。
模型设置内置 GLM、GPT、DeepSeek 三个提供商预设，并允许填写内网转发服务地址：localhost、
私网 IP 等地址会保留，GLM Coding Plan 专用路径也会保留；其他外部自定义主机仍会归一化到
内置提供商端点。API Key 使用 Windows DPAPI 按当前登录用户加密保存，界面不回显已保存的
明文，只能替换或清除。首次启动发现旧版 `%APPDATA%/LVAgent/conversations.json` 会话档时，
会先备份再一次性导入新数据库（导入失败不影响原档，修复后重试）。

注意：桌面调用转换工具后，`SingleVIPipeline` 内部的可选 AI 生成/审查仍读取转换侧
`AiConfig`，不会自动继承聊天设置。两套配置的来源与当前参数透传限制见
[当前项目代码说明](docs/项目架构文档/当前项目代码说明.md)。

桌面 Agent 已接入本地工具闭环：

- 直接在消息中给出 `.vi` 绝对路径，或通过附件选择器添加 VI / 选择文件夹完成授权后，
  桌面宿主会先实际调用 `inspect_vi` 提取连线板信息和框图伪代码，再把结果交给模型回答。
- 选择文件夹即授权该目录：递归发现其中全部 `.vi`，自动执行批量提取并保存逐 VI 记录和
  汇总报告；明确要求转换时可调用 `convert_vi_folder` 批量生成 Python/C。批量执行可随时
  取消，在当前 VI 完成后停止。
- 多 VI 不再设置批次大小：本地工具逐个处理，模型严格按“一次一个 VI”独立轮询，
  不累计前序 VI 的伪代码或源码。代码逻辑说明就是交付物：批量轮询不开放工具，
  会把该 VI `record_file` 里的完整伪代码按输入预算内联进本轮提示词（超预算保头保尾），
  并要求模型在没有工具、无法继续读取的前提下一次性讲清总体目的、语义阶段、
  关键控制与状态，禁止逐节点翻译和“继续读取/稍后核对”式收尾；本地产物路径附在末尾，
  单轮触顶自动续写直到写完，仅反复触顶时才提示路径。完整生成源码默认以文件为准，
  用户明确要求在对话中输出全文时不再降级为摘要。
- 模型请求使用真正的 SSE 流式输出，包含增量 `content`、`reasoning_content` 和
  `tool_calls` 参数拼接；工具调用后的最终回答也保持流式。
- Think 默认启用但隐藏具体内容，只显示“模型正在思考”活动状态；可在设置中选择
  显示 Think。工具轮之间仍在内部保留 reasoning，保证交错思考连续。
- 设置面板可配置最大输出 Tokens、输入字符预算和回答保存字符上限。超预算历史会压缩成
  路径、用户约束、决定和执行结果组成的记忆摘要，并保留最近完整对话/工具轮；模型因长度
  停止时桌面端会自动续写（最多 3 轮、续写不限定字数）直至完成，仍触顶时在截断提示中
  给出真实本地产物路径。默认引用路径不重复整份源码，用户明确要求时除外。
- 每个会话可单独保存 VI 访问策略：“请求批准”模式下每次读取新 VI 都要你确认；自动审批
  策略对你是静默的，因此每次放行都会写入日志并随工具结果展示。各策略都只放行真实存在
  的 `.vi` 文件，文件夹批量工具仍必须经文件夹选择器授权。
- 桌面端日志写在 `output/desktop_agent/logs/lv_agent_<日期>.log`，每次工具调用都有成对的
  begin/end 行。若出现卡死，日志中“有 begin 无 end”的那一行即指明卡在哪个工具、哪个 VI。
- `inspect_vi` 只把伪代码开头预览交给模型；伪代码较长时模型用 `read_vi_section` 按
  `offset` 续读，读取簇字段、后半段分支等预览之外的内容（复用解析缓存，翻页不重跑 LabVIEW）。
- “解析、读取、检查、解释、说明 VI”只执行真实提取和分析，不会生成代码。只有当前消息
  同时明确要求转换并指定 Python 或 C 时，才向模型开放对应的转换工具；只说“转换”时
  Agent 会先询问目标语言，不会自行选择。
- 要求“转换为 Python/C”时，支持由模型调用 `convert_vi` 执行本地转换流水线；
  转换侧 AI 配置启用时，内部可进行模型生成/审查。产物写入 `output/desktop_agent/`，
  回答会包含验证状态和产物路径。
- 模型只能访问用户明确提供或在当前对话中已授权的 `.vi` 路径，不能借工具浏览任意本地文件。
- 对不接受原生 tool-calling 参数的兼容模型，桌面宿主仍会自动完成 VI 读取；当消息
  明确要求转换并指定目标语言时，也会在本地执行全部已提供 VI 的转换，再以普通
  Chat Completions 流式回答。
- LabVIEW 的 Authentication、Password、Error、Warning 及已识别空标题错误窗口由后台
  守卫自动关闭；检测到窗口后，同一 COM 执行线程会立即 `Abort` 当前 VI2Python 工具 VI，
  并关闭已打开的 advisor 前面板，不再等待 COM 超时。任务期间不要求人工操作，只在最终
  回答末尾汇总自动关闭数量。
- “停止”会同时中断当前 LabVIEW 执行和模型 SSE 流；LabVIEW 在同一 COM 线程内执行
  `Abort`，模型尚在连接、未返回首个 SSE 数据时也可取消。普通取消不会自动升级强停；
  确需强制结束无响应的 LabVIEW 时，界面会先弹出独立的强停确认，确认后才执行强制关闭。
- LabVIEW 首次连接阶段出现 RPC、`ClassFactory` 或重启后的 `Version` 暂不可用时，
  会自动重启一次，并在当前调用线程有界等待 COM 注册真正稳定后重试；启动竞态不会再
  直接记为当前 VI 解析失败。
- 由于 32/64 位 LabVIEW 的 `LabVIEW.Application` 注册名相同，`run_lv_agent.bat` 只会选择
  已安装 `pythoncom`、`win32com` 和 `uvicorn` 的 **32 位 Python**，从而稳定连接 32 位
  LabVIEW。若没有可用环境，启动时会显示当前解释器和准确安装命令；桌面 Web 依赖
  （fastapi/uvicorn）缺失时 launcher 也会给出对应安装指引。确需使用 64 位 LabVIEW 时，
  可设置 `LV_TRANS_LABVIEW_BITNESS=64` 并用 64 位 Python 启动。

## 详细文档

### 开发与文档维护

- [项目更新文档](docs/项目更新文档.md) — 每批文档修改登记修改人、修改时间、修改内容与验证结果；提交准备时优先阅读。
- [项目准则](AGENTS.md)与 [Claude Code 入口](CLAUDE.md) — 阅读或修改源码前先读架构文档；修改代码后同步架构文档并登记。
- [架构工作流 Skill](.claude/skills/project-architecture-workflow/SKILL.md)与[提交准备 Skill](.claude/skills/prepare-project-commit/SKILL.md) — 分别对应 `/project-architecture-workflow`、`/prepare-project-commit`。

以上为项目规范与 Skills，尚未启用自动检查 Hook。Skills 是否已被当前会话发现应以客户端列表为准；新会话请从 `LVtoC_agent` 应用目录启动。

### 当前代码导读（2026-09-05 核对）

- [当前项目代码流程](docs/项目架构文档/当前项目代码流程.md) — 实际入口、桌面交互、提取、单 VI/批量转换、数据产物与失败分支。
- [当前项目代码说明](docs/项目架构文档/当前项目代码说明.md) — 目录和核心文件职责、配置、运行与测试方法、实现边界和维护导航。

### 前后端工作台重写设计（2026-09-21）

- [开发设计](docs/项目架构文档/前后端工作台开发设计.md) — React/Vite + Python/FastAPI 目标架构、SQLite 迁移、授权/API/SSE、UI、依赖清单与验收矩阵。
- [开发交接](docs/项目架构文档/前后端工作台开发交接.md) — 已完成/待开发/未验证、当前入口、测试、提交范围与后续开发顺序。

**新工作台 D1–D5 已实现并成为生产桌面入口（2026-09-24）**：`lv-agent-desktop` 启动 workbench launcher（本地服务 + 浏览器 SPA），旧 Tk 聊天编排已删除；Web 侧旧 Next 聊天链仍并存，待 D6 收口时移除。各阶段实施与验证状态见开发交接 §7。

以下文档保留架构设计与历史演进背景；涉及当前实现时，请结合上述代码导读及源码核对。

- [docs/架构-v3-Planner.md](docs/架构-v3-Planner.md) — v3 拍板：IR 优先、CALL+Resolver、CFG、Dependency First  
- [docs/转换框架说明.md](docs/转换框架说明.md) — 批量编排、COM、Quality Pipeline 工程细节
