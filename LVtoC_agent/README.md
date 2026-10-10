# LVtoC_agent

开发、测试和临时验证文件的保留规则见 [AGENTS.md](AGENTS.md)。一次性验证文件完成后
必须删除；正式回归测试与正式入口脚本继续作为项目资产维护。

LabVIEW VI → Python/C 自动转换框架（基于 NI vi_advisor）。

## 当前累计状态（2026-10-10）

Python 包版本仍为 **0.3.0**，最低要求 Python **>=3.8**。本次按用户确认的“全部项目改动”
收口累计源码、正式回归、文档和已存在的包内前端资源；Git 提交/推送不等于发行包发布。

- 工作台主链为 ComposerController/RunRuntime → API/WorkbenchService →
  RunApplicationService（首次接受与配置冻结）→ ExecutionEngine → 唯一 AgentRuntime；
  desktop_client 仅兼容 facade，模型与聊天配置不能提升 VI 权限。
- COM 为 attach-only、每 client 固定 STA；进程观察不证明 COM→PID，生产强停不可用。
  typed 接口/数据流与 Python/C 后端支持明确子集，C 生产契约仍可能 `not_verified`。
- 本次 Python3.10.8-64 全正式测试 **2061 passed / 1 skipped / 4 warnings，87.75s**；
  用 `--capture=sys` 保留所有断言。Python3.8.0-64 的15个受影响模块 **1096 passed / 1 warning**，
  不是3.8全量。前端 typecheck/lint、15文件 **190项** SPA 测试及隔离构建通过。
- OpenAPI/TypeScript 隔离生成与当前契约字节一致；隔离构建与已存在 `webassets` 的
  **279文件集合和字节完全一致**。本次未覆盖资产、重建安装包或验收 installed 入口。
- 新 delivery 仅完成第一批独立契约/默认拒绝判定，**未接任何生产公开出口**；
  后续可信源绑定、完整账本、阶段调度/缓存、runner/证据、发布/取消 CAS 和 C 资格仍待实施。
- 三个已修改 StarSim VI 仅核对字节身份，语义/作者未确认；许可证激活材料与两个含机器绑定
  标识的 mock 改动保留本地、不纳入提交。根 loop 文档只作停用历史归档。

实际失败、命令、排除范围及未验证边界见[项目更新文档](docs/项目更新文档.md)和
[开发交接](docs/项目架构文档/前后端工作台开发交接.md)。以下日期批次保留其当时事实，
“未提交/未同步”等不是当前累计工作树的总状态。

### 历史快照：D6 离线发布验收（2026-09-26）

当时 Python 包版本 **0.3.0**，D6 单链收口与**离线发布验收已通过**（当时未提交、未发布）。
旧 Web 链已删除，官方 npm 源更新 lock 并安装；本轮 contracts 两次生成字节一致且 check
通过，typecheck/lint/build 通过，Vitest 8 文件 43 用例全过。Python 3.10.8-32 依赖已就绪：
定向 59 passed，全量 1309 passed / 2 skipped / 4 warnings（两个 skip 为缺 MSVC x64）。
获明确目录授权后，`web/dist-spa/` 已同步到包内 `webassets`，279 文件只读检查一致，重复
同步的字节/文件集合/mtime 不变。资产脚本 `--check` 退出码为一致 0、差异 1、缺构建 2。
wheel/sdist 及从 sdist 重建 wheel 均通过资产逐字节检查；仓库外独立 32 位 venv 安装及
无 Node PATH 的导入、资产定位、CLI 检查通过。验收归档位于
`output/D6-release-20260926-004804/final/`（不是已发布的发行版；包内 README 为构建时快照）。
Python 3.8.0-64 资产回归 26 passed（0.34 秒），无 FastAPI 环境的 CLI `--help` 正常。
真实 LVAgent APPDATA 迁移、COM/远端模型端到端与真实 VI 行为等价仍未验证。
当前进度和实际验证见[开发交接](docs/项目架构文档/前后端工作台开发交接.md)。

2026-09-27 后续修复：SPA 冷启动 401 与生产隐藏 Tk runtime 已修正（详见下文桌面启动与
开发交接 §7.14）。上述 D6 包与测试数字是历史验收快照，不包含这次 Python 修复；本批没有
重建前端或重新打包，最新测试与未验证边界见项目更新记录。

2026-09-30 Agent 交互增量（源码、构建与包内静态资源已更新）：
- 输入区支持模型与推理强度切换，共用设置中心的全局聊天配置，下一次运行生效，不修改正在运行的请求。
- 自动拉取已保存服务的模型列表，设置页可手动刷新；拉取失败明确显示内置目录，自定义模型入口保留，未知模型能力不保证。
- 移除动作配置，通过自然语言表达解析/转换；文件附件的已验证路径进入模型消息，不取消路径授权或写入审批。
- 会话右键/省略号菜单支持重命名、删除及键盘导航；修复历史正文显示原始 JSON 和流式回复重复问题。
- 原生文件/文件夹选择器绑定前台窗口 owner；真实 Windows 焦点体验和真实模型调用尚未验收。
已获本批目录覆盖/清理授权并同步 `lv_trans/workbench/webassets/`，清理72个旧文件，279个资源一致性校验通过；重启源码桌面入口并刷新页面即可加载新 UI。既有安装包未重新打包。
准确测试与剩余事项见[项目更新文档](docs/项目更新文档.md)。未提交、未推送本批修改。

### 2026-10-01 U1–U5 工作台升级（离线与已列浏览器路径通过，完整门禁未退出）

本增量保留 React/Vite SPA + FastAPI loopback + SQLite + Windows DPAPI，不引入 Electron。

- **U1 环境入口**：自动化默认目标为64位，`run_lv_agent.bat` 按项目 `.venv`、Windows Python launcher、PATH Python 的顺序选择位数匹配且桌面依赖完整的解释器，不自动跨位数回退。Advisor 默认工具父目录为 `C:\Program Files\National Instruments\LabVIEW 2020\examples\VIRobotics\AI Agent\tools`；优先级为显式 `ViAdvisorClient(tools_root=...)` → `LV_TOOLS_ROOT` → NI默认目录，没有仓库工具目录回退。显式32位须同时设置 `LV_TRANS_LABVIEW_BITNESS=32`、使用32位解释器，并另设实际32位工具父目录 `LV_TOOLS_ROOT`；仅改位数不自动切换工具目录。可重入审计运行/构建共享该位数规则，独立审计GUI仍使用Tk，不属于无Tk工作台链。
- **U2 运行与输入**：应用级 RunRuntime 在认证ready后接管订阅，按ready/snapshot与sequence恢复，最多4条SSE订阅，其他活动运行通过快照刷新；终态先确认历史消息接管再释放尾部。每会话ComposerController管理内存编辑版本、500ms草稿CAS与提交快照，切换会话/设置不取消所属提交；未知接受状态通过幂等键GET核对，不透明重发可能已消费的附件grant。会话列表批量返回活动run/待审批状态，消息先取latest并向before分页，提交响应带真实落库的 `user_message`。
- **U3 布局与离开保护**：WorkspaceShell管理三栏、窄屏互斥Drawer与统一ModalLayer焦点；阅读列最大800px，代码颜色遵循显式主题。设置有未保存聊天配置时，离开须确认。工作区视图可卸载，运行/输入状态由页面外controller持有，不再依赖 `hidden` 保留整页DOM。
- **U4 可信工件**：真实WorkbenchToolRegistry执行结果经显式字段适配器登记工件，再在terminal前发布只含工件ID/版本的事件；不从模型文本或回调任意路径发现文件。工件DTO不含绝对路径，预览/reveal仍逐次重验。历史 `selectedRunId` 只改变检查目标，不改变当前活动run的发送/停止对象。
- **收尾行为**：WorkspaceShell持续挂载活动发现observer，不因侧栏收起、Drawer关闭或设置页而停止发现；列表GET前捕获身份/代际基线，回包后检查signal，不恢复盲目发现effect。run读取中央拒绝已删除/不可见会话；auth locked清理bearer、Query、controller、tails与滚动状态。设置dirty/busy阻断新建/删除；焦点过滤CSS隐藏与disabled fieldset；迟到首屏历史不覆盖用户已选择的阅读位置。
- **报告限制**：首期未实现结构化摘要；当前仅安全Markdown/JSON/原文阅读及独立事实提示，不把文件生成、语法、编译、执行或行为验证混成一个成功结论。
- **最后token修正**：系统/显式暗色danger文本改`#0e1116`，浅色仍白；修正后frontend重跑139项通过，正式正文/按钮普通与hover对比度回归不等于全页面contrast审计。完整列举浏览器旅程仍是token修正前快照；修正后Edge实际ConfirmDialog启用删除按钮normal/鼠标hover背景变化已验证：light5.4384/6.6220、explicit dark及system dark5.1255/6.0746，均≥4.5，errors0，未点击删除/无DELETE。仅该按钮computed style定向检查，不是全页审计；再次临时清理完成。浏览器实际只变更推理强度，fake服务只有一个模型；模型控件显示/共用设置已覆盖，不宣称模型切换实测。
- **U5 已完成范围**：最终Python 3.10-64 **1579 passed / 1 skipped / 4 warnings，60.16s，exit 0**；frontend **14文件/139 tests，7.16s**，typecheck/lint及隔离Vite build通过（2248 modules/511ms，保留>500kB lazy chunk警告）。契约重复生成字节相同。隔离Edge headless/CDP、fake HTTP浏览器路径通过，六个1440×900至400×400视口无页面横溢、输入区底部在视口内；已覆盖审批/取消、历史与工件、Drawer焦点、设置dirty/CAS、配置与主题。200%仅等效CSS视口/deviceScale模拟；大数据输入/CDP/双RAF采样不是纯输入延迟或性能保证。**完整loading/error/truncated视觉矩阵、全键盘旅程、原生200%缩放、实体中文IME/触控硬件及实机/发行门禁仍未完成**。命令、证据和范围见[项目更新文档](docs/项目更新文档.md)。包内 `webassets` 未同步本批，既有安装包与审计exe未重建；历史资产证据不覆盖新UI。未调用真实APPDATA/COM/远端模型，资产覆盖/发布须单独授权。

## 2026-10-09：交付门禁实施进度（第一批，尚未接入生产出口）

已新增独立 [delivery 契约](lv_trans/delivery/contracts.py)和
[确定性资格判定](lv_trans/delivery/gate.py)：严格 schema 1、不可变纯值、完整文件清单身份、
源/依赖/策略/目标/测试证据绑定；缺少任何必需 host 检查或有效证据均阻断。
解析请求为 `not_requested`，取消为 `canceled`；`allowed` 不是发布令牌。
序列化对象、自称 host 的字典及旧 `succeeded`/`golden_passed` 不构成可信证明。

两个新增正式测试模块加旧工件回归，Python 3.10.8 和 3.8.0 均 **210 passed、exit 0**。
这是框架契约/判定验证，不是生成产物的函数行为、VM 隔离或真实 VI 等价验证。
Single/Batch/Topology、桌面/CLI、SDK 与工件出口仍走旧链；本批没有强制其先测试再公开代码。
源绑定采集、完整操作账本、阶段调度、可信 runner/证据服务、唯一发布/取消 CAS 和全出口迁移
仍待后续批次。设计及实际记录见
[最终设计](docs/项目架构文档/代码生成与测试交付门禁设计.md)和
[项目更新文档](docs/项目更新文档.md)。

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

- 单 VI 旧链生成代码：`<out>/vi_modules/`；`--target c` 另生成 `<out>/c/` 文件对，仍以 Python 为验证载体；尚未经新交付门禁。
- CLI 目录旧链批量生成代码：`<out>/python/` 或 `<out>/c/`；文件存在不代表测试合格交付。
- JSON 报告：`<out>/reports/`（按入口生成逐项记录、批量报告、指标等）。
- 中间产物：提取缓存位于 `<out>/.lv_trans/pseudo/`；单 VI IR 位于 `<out>/ir/`，批量 IR/semantic 等位于 `<out>/.lv_trans/`。
- COM 批量可靠性框架：[docs/COM批量非阻塞与VI错误处理优化方案.md](docs/COM批量非阻塞与VI错误处理优化方案.md)（Phase 0 规整 → Preflight → Session Guard）

## 目录说明

| 路径 | 说明 |
|------|------|
| `lv_trans/` | Python 转换框架（按功能分子包；`workbench/` 为 D5 起的桌面工作台后端与 launcher） |
| `web/` | 唯一 React/Vite 工作台 SPA（`src/`）；构建输出 `dist-spa/`，发布时需另同步至 `lv_trans/workbench/webassets/`；见 [Web README](web/README.md) |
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
界面（预构建 SPA 随包分发，运行不需要 Node）；文件/文件夹选择使用 pywin32 Windows
原生对话框，launcher owner thread 独立管理 picker STA，不再依赖 Tk。聊天默认使用 GLM /
`glm-5.3`。本架构**不引入 Electron**：从左侧栏底部固定的“设置”入口进入一级设置中心，
侧栏折叠后底部图标仍可用；设置页分为外观、聊天模型、Agent 与技能、转换配置状态，不再使用右上角设置弹窗。
进入设置可卸载工作区视图；应用级RunRuntime与每会话ComposerController继续持有运行/输入状态，不依赖整页DOM保活。详情栏暂不显示，未保存设置离开需确认。
聊天配置保存在当前用户应用数据目录的 SQLite 中，不读取项目 `config/ai_config.json`、
`LV_TRANS_AI_*` 或旧桌面 `settings.json`，也不自动迁移后者的跨代设置/密钥。
后端 catalog 提供 GLM、GPT、DeepSeek 及模型能力；首次读取即返回完整有效默认值。
保存聊天配置后下一次 run 生效，不修改正在运行的快照。localhost、私网转发地址和 GLM Coding Plan
路径继续支持；任意公网自定义 host 在保存时明确拒绝，不再静默改写为内置端点。
API Key 使用 Windows DPAPI，按 canonical provider + endpoint origin 隔离，只写不读；应先保存服务配置，
再替换或清除该身份的密钥。界面密钥请求携带 `expected_revision`，防止陈旧页面误写切换后的服务。
旧 `workbench-chat-secret.bin` **保留不删除**，一次性导入使用 pending/complete 绑定标记防止换服务后重复导入；
清除使用空密钥墓碑防止复活。这是实现规则，不代表已迁移真实用户档案。
转换配置状态页只读展示来源名称、是否设置及能力，不提供尚未接入 AiConfig 的保存动作。
2026-09-28设置中心历史最终离线验证：Python 1430 passed / 3 skipped / 4 warnings（46.26s），
前端 57 passed，typecheck/lint/build 通过，契约已重新生成，最终资产检查 279 文件一致。
上方 D6 发行归档不覆盖本次改动；未重新打包，不代表真实 COM/模型或用户迁移已验证。
首次启动发现旧版 `%APPDATA%/LVAgent/conversations.json` 会话档时，
会先备份再一次性导入新数据库（导入失败不影响原档，修复后重试）。

三个入口统一汇入 `lv_trans.workbench.launcher:main`：安装命令 `lv-agent-desktop`、源码
wrapper `scripts/run_desktop_agent.py`、调用该 wrapper 的 BAT（默认64位，按目标位数选择依赖完整的解释器；显式32见上方U1）。
冷启动先匿名 GET 包内实际存在且通过路径校验的首页/index/favicon/og/assets，再读取 fragment
nonce 做一次性 exchange，随后所有受保护 API 使用仅驻留 JS 内存的 bearer；静态例外不绕过
Host/loopback/Origin/body/path 和安全响应头。浏览器关闭不停止后端；当前 SPA 没有退出按钮，
可在启动终端 Ctrl+C 或通过带认证的 `/api/v1/lifecycle/shutdown` 退出，本批未增加 Web 退出 UI。

注意：桌面调用转换工具后，`SingleVIPipeline` 内部的可选 AI 生成/审查仍读取转换侧
`AiConfig`，不会自动继承聊天设置。两套配置的来源与当前参数透传限制见
[当前项目代码说明](docs/项目架构文档/当前项目代码说明.md)。

### 完整 Agent 架构升级（源码完成，浏览器/发布门禁未退出）

当前源码通过 `RunApplicationService` 首次接受并冻结 chat/agent/会话策略，再由
`ExecutionEngine` 调用唯一 `AgentRuntime`；旧 `desktop_client.CompatibleChatClient`
只保留兼容 facade。单次转换侧模型接口共用 ProviderTransport，但不形成第二个 Agent 循环。

输入卡拆分正文、附件/技能 chips、模型/技能/模式入口与独立发送/停止区；可搜索模型弹层
支持 effort/Thinking，技能按本轮手动选择，VI 权限使用独立对话框。Manual/Edit/Plan/Auto
是 Agent 行为，ASK/AUTO/FULL 是 VI 访问策略，两者不能互相授权。Plan 允许授权只读工具，
禁止转换；Manual 的转换仍需逐次批准，其他模式也不能越过明确 Python/C 目标和资源门禁。

“Agent 与技能”有独立 CAS 修订：补充提示最多 8192 字符，轮次/工具/上下文字符默认
24/128/96000，可配置范围分别 1–24、1–128、16000–120000，并与阶段/实际模型上限求最小值。
五个内置版本化技能仅提供指南与工具能力收窄，不执行脚本、不扫描个人目录、不授予路径。
配置保存只影响下一次接受的 run；同一请求 ID 重试沿用首次接受配置，不能重放已消费 grant。

本轮构建仅写入忽略的 `output/agent-architecture-20261001/`，未同步生产 webassets，
因此源码界面更新不表示桌面生产界面已上线。离线/浏览器最终结果与未执行门禁见
[项目更新文档](docs/项目更新文档.md)，不沿用 U1–U5 或 D6 历史数字作本轮验收。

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
- Think 默认启用；设置中心提供模型能力约束下的 Thinking 开关与 reasoning effort，
  不提供旧 Tk 的“显示 Think”选项。工具轮之间仍在内部保留 reasoning。
- 模型输出 Tokens 与保存字符上限沿用 ModelSettings 默认值；Agent 设置另外控制整体上下文字符预算。
  ContextEngine 统一计算序列化消息、工具 schema 与输出预留；接受时/实际模型 cap 与 agent cap
  求最小值。核心、当前请求和待覆盖页面不可静默截断，旧轮/工具调用与结果成组省略，
  同 key 显式工具记忆保留最新版本；最低安全请求装不下时明确上下文预算失败。
  字符预算不是供应商 token 或费用。长度续写与耗尽后的有界终态总结属于独立受限 allowance，
  agent 轮次配置不是绝对 HTTP 请求次数；预算耗尽不会标成成功。默认引用路径不重复整份源码，用户明确要求时除外。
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
- COM 采用严格只附着模式：请先自行打开唯一且位数/安装路径匹配的 LabVIEW 实例。
  绑定只执行 `GetActiveObject → QueryInterface(IID_IDispatch) → dynamic.Dispatch(已有接口)`，
  不使用字符串 Dispatch 激活新实例；没有 ROT active object 时报告 `COM_ATTACH_UNAVAILABLE`。
  每个客户端由专用 STA 固定持有同一个 Application reference，连接、提取和只读探测共用它。
- 绑定失败、COM 超时或执行中取消使会话失效，后续调用立即拒绝，不重试、换绑或自动重启。
  清除请求失败记录不会恢复该客户端。期限仅限制调用方等待，不保证已经阻塞的 COM 已终止；
  关闭会话有界等待原 STA，不创建替代线程或按进程名强杀 LabVIEW。
- 进程清单仅用于检测实例歧义/变化，不是可信的 COM→PID 映射。因此当前客户端不启动全局
  弹窗自动关闭守卫，也不自动重启或提供进程强停；其他实例的窗口不会被按标题汇总关闭。
  Advisor 前面板仅通过本次所属 STA 中的确切工具 VI reference 关闭；提取不运行/保存目标 VI。
- “停止”主动调用当前 client.cancel，关闭 request-scoped SSE、子客户端并释放审批等待；
  LabVIEW 取消仍是协作式，不保证硬中断阻塞 COM，也不自动升级强停。
  当前生产能力 `force_cancel=false`，强制停止按钮禁用并说明原因。独立 challenge 的身份、TTL、
  单次消费协议保留，但只有注入安全强停能力的实现才可使用，确认/FULL 权限不能补造实例身份。
- 由于32/64位LabVIEW共用 `LabVIEW.Application` 名称，`run_lv_agent.bat` 只选择与目标位数匹配、已安装 `pythoncom`、`win32com.client`、`fastapi` 和 `uvicorn` 的解释器，默认64位；优先项目 `.venv`，不跨位数回退。没有可用环境时给出匹配解释器安装指引；launcher另检查HTTP依赖。显式32位需 `LV_TRANS_LABVIEW_BITNESS=32`、32位Python与实际32位 `LV_TOOLS_ROOT` 三者一致；配置门禁不替代真实COM注册验收。

## 详细文档

### 开发与文档维护

- [项目更新文档](docs/项目更新文档.md) — 每批文档修改登记修改人、修改时间、修改内容与验证结果；提交准备时优先阅读。
- [项目准则](AGENTS.md)与 [Claude Code 入口](CLAUDE.md) — 阅读或修改源码前先读架构文档；修改代码后同步架构文档并登记。
- [架构工作流 Skill](../.claude/skills/project-architecture-workflow/SKILL.md)与[提交准备 Skill](../.claude/skills/prepare-project-commit/SKILL.md) — 分别对应 `/project-architecture-workflow`、`/prepare-project-commit`。

以上为项目规范与 Skills，尚未启用自动检查 Hook。Skills 是否已被当前会话发现应以客户端列表为准；新会话请从 `LVtoC_agent` 应用目录启动。

### 当前代码导读（2026-09-05 核对）

- [当前项目代码流程](docs/项目架构文档/当前项目代码流程.md) — 实际入口、桌面交互、提取、单 VI/批量转换、数据产物与失败分支。
- [当前项目代码说明](docs/项目架构文档/当前项目代码说明.md) — 目录和核心文件职责、配置、运行与测试方法、实现边界和维护导航。

### 前后端工作台重写设计（2026-09-21）

- [开发设计](docs/项目架构文档/前后端工作台开发设计.md) — React/Vite + Python/FastAPI 目标架构、SQLite 迁移、授权/API/SSE、UI、依赖清单与验收矩阵。
- [开发交接](docs/项目架构文档/前后端工作台开发交接.md) — 已完成/待开发/未验证、当前入口、测试、提交范围与后续开发顺序。

**新工作台 D1–D5 已实现并成为生产桌面入口（2026-09-24 历史基线）**：`lv-agent-desktop` 启动 workbench launcher（本地服务 + 浏览器 SPA），旧 Tk 聊天编排已删除。2026-09-25 D6 已移除旧 Next/Worker/D1 链及重复 `.spa` 配置，只保留标准 Vite/TypeScript SPA；历史 D4/D5 验证数字不代表本轮发布已验收。各阶段实施及 D6 最终离线验收结果见开发交接 §7.13；历史安装/资产阻塞已解除。

以下文档保留架构设计与历史演进背景；涉及当前实现时，请结合上述代码导读及源码核对。

- [docs/架构-v3-Planner.md](docs/架构-v3-Planner.md) — v3 拍板：IR 优先、CALL+Resolver、CFG、Dependency First  
- [docs/转换框架说明.md](docs/转换框架说明.md) — 批量编排、COM、Quality Pipeline 工程细节
