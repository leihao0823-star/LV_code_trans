# LVtoC_agent

源码默认使用仓库内的保存图解析器。Workbench、CLI、Single、Batch 共用前端与共享 IR，支持 Python/C 生成。解析器直接运行在 Python >=3.8 宿主，通用依赖由项目安装。C 为原生 C11 值运行时，不通过 Python 执行。已验证的 IOExpansion 范围保留真实 HLS 外部调用，未知/不支持项明确诊断；生成、编译和行为资格分别报告。各入口复用请求内的子 VI 连接板投影。超时或取消后，目录等到解析线程实际退出再回收，详见[运行说明](docs/文档治理/运行与开发.md#lvkit-保存图到共享-ir-桥接)。业务验收范围及已知限制见现状计划。

如果已选主 VI 的调用接口引用了范围外的子 VI，解析会暂停并显示主 VI、所需依赖和本轮拟授权范围。核对后点击允许，工作台会继续当前解析。拒绝后可以在报告中查看受阻的依赖路径。

工作台在对话中用「待读取」标出已发起的 VI 检查，用「读取」标出已取得框图的 VI，用「未正常读取」标出未取得框图的 VI。操作明细还显示实际读取的字符区间，以及转换语言、代码处理计数和工件登记。点击「此前操作」可按顺序展开早先步骤。长 VI 的片段读取按模型剩余上下文分页，窗口不足时保留未读区间供后续读取。转换结束后，可在工件面板分别查看已登记文件和报告中的生成、编译及行为验证状态。

在对话中输入「按依赖顺序分析这个 VI，整理 Mapping 和 IP 生成逻辑」，可让工作台先分析共享子 VI，再逐层综合到主 VI。同一依赖只分析一次。大型保存图先折叠重复字段和子树，再按页读取。普通长伪代码按连续区间读取；父 VI 装不下全部子项笔记时，会分组合并。分析工件保留原始分页笔记；跳过、循环依赖和预算耗尽会在结果中标出。

Workbench 为 VI 读取使用独立的请求工作区，11 月 23 日的 x64 便携版已采用逐个节点读取的方式，每个 VI 从实际开始读取时单独计时。每个 VI 完成读取后释放该次生成的 XML 和附属文件。后续节点仍可使用已提取的 LLB 成员和连接板信息。同一依赖层内的转换可并行。重新运行时会校验源文件、依赖和目标语言后复用已有发射结果，转换工件仍按本轮授权登记。Python 和 C 默认使用接线证据生成局部变量名。需要模型辅助命名时，在本轮转换请求附加 `[AI 命名]`，详见[运行说明](docs/文档治理/运行与开发.md#workbench-并发缓存与命名)。

排队、解析、转换或实际资源仍占用时，Workbench 暂停物理回收，空闲后自动分批继续。设置页可查看分类占用、调整缓存容量、文件数和保留天数。可复用分析缓存默认保留 7 天，最多 512 MiB、2,000 个文件和 256 组。待回收分片的占用计入临时存储上限。已登记的转换交付物和明确保留的整轮结果长期保留，取消保留后适用缓存政策。旧会话、密钥和未接管产物继续保留。见[文件生命周期](docs/项目架构文档/架构优化阶段总结与剩余工作.md#用户目录文件生命周期)。

对话中发送“删除记忆，重新解析”会排除本会话旧解析材料、失效解析缓存并重新读取；单独“删除记忆”只处理解析记忆，不代替设置页的磁盘清理。历史消息和已保留结果继续保留，路径授权范围不变；解析缓存另按存储政策回收。路径未授权时可在申请中允许本轮读取，也可通过附件选择实际VI或源文件夹。验证及包信息见[项目更新文档](docs/项目更新文档.md)。

显式 Advisor 对照入口：解析重试更新：明确VI不再转为扫描附件整目录；首次读取失败直接显示诊断，“重新解析”沿用原目标。批量失败项不再逐个等待模型；旧COM调用释放后，新请求可重建连接。新加载的Advisor工具短暂未就绪时先有界检查加载状态；持续失败明确显示工具路径，不据工具的eBad判定目标VI损坏。目标VI自身的损坏、运行中或未知状态仍拒绝读取；验证及exe信息见[项目更新文档](docs/项目更新文档.md)。

对话分阶段显示主 VI 读取、子 VI 读取、调用树整理、材料分析和回复生成。继续解析时，复用已有结果也会显示相应阶段。已收到的回复正文会逐段显示，短暂没有后续内容时仍会更新。批量解析、内容读取和转换使用对应中文动作，失败与未验证结果仍单独显示。

显式 Advisor 对照入口：COM读取使用非交互加载，不弹出查找缺失依赖的窗口。Agent显式连接后保留LabVIEW应用，释放引用或关闭Agent不会让LabVIEW自动退出，也不自动保存或丢弃用户的VI编辑；不能确认归属的窗口不全局点击。COM成功结果在本次调用清理完成后才交给分析阶段。失败请求结束后仍按实际资源释放状态收尾，退出清理异常显示“退出未完成”，不再误报启动失败。

显式 Advisor 对照入口：目标 VI 属于已打开的唯一 LabVIEW 工程时，Advisor 优先在该工程的本机上下文中读取，减少全局上下文中卸载依赖时触发的保存提示。工具空闲后才写入参数。若已有保存提示、Error 74 或重置窗口仍阻塞解析，对话会给出正在解析的 VI 绝对路径，保留已读结果。已有保存窗中的编辑处理由用户在 LabVIEW 确认。

显式 Advisor 对照入口：续读主 VI 时，如果子 VI 的读取已被弹窗阻塞，对话仍会保留已读正文，同时显示最初受阻的 VI 路径。批量报告沿用原始失败码，后续跳过项与首次失败分别记录。

同一 Windows 用户更换 exe 后，侧栏继续从 `%APPDATA%/LVAgent/workbench.db` 读取项目和会话。启动时也会检查该目录中的旧版 `conversations.json` 并按迁移记录导入。全新用户目录启动时项目和会话列表为空。删除会话、清除解析记忆和清理磁盘缓存是不同的操作。

开发、测试和临时验证文件的保留规则见 [AGENTS.md](AGENTS.md)。一次性验证文件完成后
必须删除；正式回归测试与正式入口脚本继续作为项目资产维护。

LabVIEW 已保存 VI → 共享 IR → Python/C 转换框架（默认 lvkit，Advisor 仅显式旧对照）。

## 当前架构与维护入口

目标为本机64位一体化桌面应用，不要求VM或独立服务器。正式便携版由Electron窗口、包内Python后台和生产SPA组成；web开发入口仅调试。当前 x64 便携版已验证完整窗口启动、正式 Workbench API 提交、进度流和工件登记。同批 IOExpansion 的 Python/C 产物与冻结基线一致。完整功能矩阵见现状计划。Python>=3.8源码兼容、Single/Batch显式入口和默认存储v2保持；详情见[现状计划](docs/项目架构文档/架构优化阶段总结与剩余工作.md)。

从[现行状态和后续计划](docs/项目架构文档/架构优化阶段总结与剩余工作.md)、[代码流程](docs/项目架构文档/当前项目代码流程.md)及[模块说明](docs/项目架构文档/当前项目代码说明.md)接续；历史变更统一在[项目changelog](docs/项目更新文档.md#history)，原文与机器回执按[外部归档索引](docs/归档/本轮清理索引.json)查找。旧测试或旧包通过不自动覆盖当前字节。

大调用树的 VI 逻辑分析共用本轮模型调用额度。逐个分析预计会用完额度时，工作台合并多份框图材料，预留最终答复，并在答复末尾列出完整提交、仅提交节选和未提交的 VI 数。源码工作台和 x64 便携版解析 `<vilib>` 时，优先采用配置的 `vilib_root` 或明确指定的唯一 `vi.lib`。两者均未指定时自动读取 Windows 注册的 LabVIEW 安装目录。若无法定位库，或库中缺少被调用的 VI，可在弹出的目录选择框中输入或选择安装目录或 `vi.lib`，工作台会重试本轮读取一次。打包库外部接口还需要对应的 `external_calls` 连接板配置。

## 快速开始

在应用根为当前 Python 宿主安装 `requirements.txt`。如需自定义源根、vi.lib 或超时，复制配置示例并填入本机路径。

~~~powershell
pip install -r requirements.txt
Copy-Item config/saved_graph.example.json config/saved_graph.local.json
# 按需编辑 local.json 中源根和 vi.lib 路径
python -B -m lv_trans path/to/Main.vi --output output/run
python -B -m lv_trans path/to/Main.vi --convert --target python --output output/run
python -B -m lv_trans path/to/Main.vi --convert --target c --output output/run
python -B -m lv_trans path/to/folder --folder --target c --resume --output output/run
~~~

默认不运行 LabVIEW 解析工具，读取磁盘保存态。HLS 等外部调用只在执行生成代码时由调用者提供。提取输出共享 IR/调用树，转换包含启用依赖闭包；产物在指定输出根 .saved_graph/objects/<unit>/，以结果中的路径为准。配置错误退出 2、失败/跳过退出 1，降级/未验证不等于等价。图片、自动执行和旧 --deps-first 调度明确不支持默认链；--frontend advisor 可选旧对照，不自动回退。C ABI 与部署细节见[运行说明](docs/文档治理/运行与开发.md)。

在安装了 LabVIEW 2020 示例的 Windows 上，可用 `python -B scripts/run_ni_lvkit_validation.py --output output/ni-validation` 验证保存图到 Python 的整套样本。脚本保存逐 VI 回执和通过生成门禁的 Python 包。参数、可读性检查及行为验证口径见[NI 示例验证](docs/文档治理/运行与开发.md#ni-示例-python-验证)。

Python 保存图生成支持多维 Build Array 补齐、集合布尔运算、一维和二维数组转表格字符串及常用 Format Into String。生成包内置队列运行时。保存的类默认常量可从已授权的类文件恢复私有数据和继承层级。生成长行经过 AST 等价检查后换行。支持的类型、参数形状及依赖范围见[运行说明](docs/文档治理/运行与开发.md#lvkit-保存图到共享-ir-桥接)。

Python 和原生 C 均支持数值矩阵按列插入、二维转置及按维度取子数组。已在 NI 的四个 ARX 方程构建 VI、特殊实矩阵和样本数斜坡上做双目标实机对照，样本范围见[现状计划](docs/项目架构文档/架构优化阶段总结与剩余工作.md)。

Python 生成包可执行已识别签名的部分 NI 分析库调用，包括 Real FFT、DBL 余弦窗、有种子和继续状态的均匀白噪声，以及 `IIR_Filter` 的 IIR 和 FIR 布局。Polar To Complex 按保存的角度、幅值和目标类型生成。已识别的 `Gauss` 签名通过 NI 宿主执行。生成包也交付单按钮、双按钮和共享变量运行时。错误目录、帮助、原生面板、静态 VI 引用和网络共享变量可按调用上下文接入宿主。逐 VI 回执列出启用链路的宿主需求，未识别的外部库签名继续报告诊断。支持范围和调用示例见[运行说明](docs/文档治理/运行与开发.md#lvkit-保存图到共享-ir-桥接)。

## 目录说明

| 路径 | 说明 |
|------|------|
| `lv_trans/` | Python 转换框架（按功能分子包；`workbench/` 为 D5 起的桌面工作台后端与 launcher） |
| `web/` | React/Vite工作台源码与调试入口；生产构建资产同步至包内`webassets/`，随Electron应用分发；见[Web README](web/README.md) |
| `desktop/` | Electron正式桌面窗口与打包依赖；启动/关闭内置Python服务，不打开外部浏览器 |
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

2026-11-03自定义模型配置版：`dist/LVAgentDesktop-0.3.0-x64.exe`，125392978字节，SHA256 `f917c78dae835b94ebcadf670a001605a9b92975478dff5ec6d791e3268c5ec4`。已实现自由添加配置、自动拉取后勾选模型及对话单击切换，保留此前项目/标题修复。包内后台与真实SPA在隔离APPDATA、无界面Edge及本地模型目录下完成自动发现/勾选保存/切换/重启恢复，未使用用户Key或调用模型生成；Electron本体窗口和真实VI未测。完整Python6279通过、44失败、29跳过、3项GUI资格错误，47个失败/错误节点与上轮一致；前端41合同+461 SPA、typecheck/改动文件lint通过，完整发行门禁仍未通过。

重新打包可在应用根运行 `build_exe.bat`。它使用项目 `.venv-http-x64-20261031` 中已安装的64位Python与PyInstaller，调用 `scripts/build_electron_desktop.py` 完成前端构建、资产同步、后台打包及Electron便携包生成，最终输出到 `dist/`。默认中间目录为 `output/desktop-build-时间戳/`；可传 `--out` 指定新的绝对路径，或传 `--python` 指定已准备好的64位后台解释器。脚本不安装依赖；需预先按 `desktop/package-lock.json` 安装Node依赖，再执行 `node desktop/node_modules/electron/install.js` 准备Electron发行文件，并准备符合 `pyproject.toml` 的Python运行依赖及PyInstaller。构建回执只证明包内容核验，运行及业务验收另行记录。

当前 x64 便携包位于 `dist/LVAgentDesktop-0.3.0-x64.exe`，已包含大调用树的分组分析和库依赖诊断。退出旧工作台后双击新版。本机分析 2040 时，请先退出已打开的工作台，再双击 `dist/Open-2040-Workbench.cmd`。它以同目录的 `saved_graph.local.json` 启动现有程序，同时加载 vi.lib 映射和 HLS 调用合同。Git 忽略便携包，克隆后可按上述流程构建。包内 Electron 和 Python 后台均为 x64，启动壳为 x86。对已选择的单个 VI 明确要求转换为 Python 或 C 时，即使没有配置模型 API Key，工作台也会根据本地转换结果完成对话。工作台生成 C 后会核对保存的连接板，并在检测到 x64 MSVC 和 Windows SDK 时实际编译。2026-11-18 的修复包已在隔离用户目录验证窗口启动和正常退出。包哈希、完整测试结果与实机验收范围见[项目更新文档](docs/项目更新文档.md)。

便携 EXE 运行时在系统临时目录展开程序依赖。桌面用户数据统一位于 `%APPDATA%/LVAgent`，受管运行文件写入其 `runtime/objects/` 子目录。首次升级在同一磁盘卷迁入旧 Local 目录中的受管运行文件与清单，已有会话、模型设置、凭据和工件引用继续可用。迁移无法完成时沿用旧清单。显式数据目录使用其 `runtime/`，CLI 按传入的输出目录工作。设置页仅清理受管缓存。

单 VI 解析时，对话会陆续显示当前读取目标、已读取的框图和调用树结果。子 VI 因 LabVIEW 弹窗受阻时，阶段结果显示该子 VI 的完整路径。刷新或重新打开会话后，可继续查看本轮阶段结果。

源码调试可双击`run_lv_agent.bat`，或在项目目录运行：

```bash
python scripts/run_desktop_agent.py
```

当前已验证64位隔离环境可在项目根的 PowerShell 显式选择，再通过同一个日常 BAT 入口启动：

```powershell
$env:LV_AGENT_PYTHON = (Resolve-Path '.\.venv-http-x64-20261031\Scripts\python.exe').Path
$env:LV_TRANS_LABVIEW_BITNESS = '64'
.\run_lv_agent.bat --check-runtime
.\run_lv_agent.bat
```

`--check-runtime`只检查指定解释器自身位数及运行依赖导入，打印实际路径后退出，不启动应用。指定`LV_AGENT_PYTHON`后，路径、位数或依赖失败立即退出，不回退全局Python；普通启动沿同一指定路径调用桌面wrapper。该变量仅在当前终端生效，可改为其他已验证环境的python.exe，不把带日期目录硬编码进启动器。未指定时保留原自动选择；诊断通过不等于UI或真实VI业务已验收。

安装项目后也可使用：

```bash
lv-agent-desktop
```

正式版由Electron在独立窗口加载包内预构建界面，内置Python服务仅监听`127.0.0.1`；无需Node、Vite开发服务器或外部浏览器。窗口已去掉Electron默认顶层菜单。`run_lv_agent.bat`、源码wrapper和`lv-agent-desktop`保留为浏览器调试入口。文件/文件夹选择仍由pywin32原生对话框处理，Python主线程管理picker STA。聊天默认使用GLM / `glm-5.3`。侧栏顶部“工作区”右侧可展开会话搜索，“项目”右侧加号创建项目，“最近”右侧创建对话；底部“设置”进入设置中心。
创建项目时选择文件夹会默认填入文件夹名称，已手动填写的名称保留。点击项目行的“新对话”可创建会话，项目目录提供读取范围。只有从输入框选择的附件才会随消息发送。点击项目行的“编辑项目”可改名，或用“更换目录”重新选择源目录，保存后原有对话继续可用。项目资料保存在本机工作台数据库，空项目也能恢复；删除会话不会删除项目。会话发送首条用户消息后，默认“新对话”自动变为24字符短标题，手动名称保留。设置页的模型目录拉取会提示认证、权限、连接等具体原因；显式本机/私网转发地址直连，公网保留系统代理。
进入设置可卸载工作区视图；应用级RunRuntime与每会话ComposerController继续持有运行/输入状态，不依赖整页DOM保活。详情栏暂不显示，未保存设置离开需确认。
聊天配置保存在当前用户应用数据目录的 SQLite 中，不读取项目 `config/ai_config.json`、
`LV_TRANS_AI_*` 或旧桌面 `settings.json`，也不自动迁移后者的跨代设置/密钥。
后端 catalog 提供 GLM、GPT、DeepSeek 及模型能力；首次读取即返回完整有效默认值。
设置页可自由添加配置，同一家可添加不同地址/账号；填写地址和Key后自动获取模型，勾选需要的模型再保存，失败可重试或手工ID。自定义HTTP(S)兼容服务可以使用公网、本机或私网地址，URL不允许凭据、query或fragment；协议可选OpenAI/Anthropic兼容。原三家默认值、旧API和GLM Coding Plan兼容保留，既有配置及绑定Key可继续使用。
对话输入区“选择模型”按配置名显示已添加模型，点击即切换。推理滑杆、档位按钮和Thinking开关调整后立即自动保存，无需额外应用；滑杆、模型行及模型名旁同步显示最新选择。连续拖动按顺序保存，待存值只保留最后一次选择；关闭弹窗也会继续完成保存。保存中暂不能发送，失败或版本冲突时先刷新再重新选择，不自动重放。Thinking关闭显示“关闭”，启用但未指定档位显示“默认”，已知不支持显示“不适用”；未知能力有提示。保存成功后所有会话下一轮使用新值，运行中的配置快照保持冻结；配置页高级参数入口保留。DeepSeek当前ID为 `deepseek-flash`/`deepseek-v4-pro`。

输入栏同时显示Agent行为（如Auto）与实际VI策略（如VI AUTO或VI ASK），两者分别控制任务行为和读取授权。项目对话的VI策略与有效源目录继承项目，默认AUTO，不能在单个对话反向覆盖项目权限；Agent行为仍可单独选择。VI ASK 遇到需要补充的读取权限时展示审批卡。VI AUTO 和 VI FULL 在解析时按实际 VI 文件登记本轮只读访问，包括跨目录、跨盘的连接板依赖。不同磁盘同名副本不会自动替代正文目标；清记忆不改变权限。
API Key使用Windows DPAPI、只写不读；新配置按独立加密槽保存，同地址账号不共用Key，旧provider+origin凭据按原绑定兼容读取。地址/协议改变不沿用旧Key。集合/chat双revision拒绝陈旧写入；保存其他配置不切当前模型，未选模型不入对话，Key不进入SQLite、公开响应、浏览器存储或查询缓存。
旧 `workbench-chat-secret.bin` **保留不删除**，一次性导入使用 pending/complete 绑定标记防止换服务后重复导入；
清除使用空密钥墓碑防止复活。这是实现规则，不代表已迁移真实用户档案。
转换侧仍使用原有AiConfig来源；设置页面不提供转换配置操作。
2026-09-28设置中心历史最终离线验证：Python 1430 passed / 3 skipped / 4 warnings（46.26s），
前端 57 passed，typecheck/lint/build 通过，契约已重新生成，最终资产检查 279 文件一致。
上方 D6 发行归档不覆盖本次改动；未重新打包，不代表真实 COM/模型或用户迁移已验证。
首次启动发现旧版 `%APPDATA%/LVAgent/conversations.json` 会话档时，
会先备份再一次性导入新数据库（导入失败不影响原档，修复后重试）。

三个源码调试入口统一汇入`lv_trans.workbench.launcher:main`：安装命令`lv-agent-desktop`、源码wrapper`scripts/run_desktop_agent.py`及调用该wrapper的BAT。正式Electron包通过`scripts/run_electron_backend.py`启动同一个WorkbenchLauncher，向父进程报告一次性bootstrap地址；浏览器调试入口不作为本期exe验收对象。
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
只保留兼容 facade。桌面 facade 与 `llm.compatible_client` 共用 ProviderTransport；
转换侧 `ai.AiClient` 仍有独立 urllib 请求实现，尚未统一传输，也不形成第二个 Agent 循环。

输入卡拆分正文、附件、模型/模式入口与独立发送/停止区；模型弹层按已保存连接分组，
支持推理程度滑杆与Thinking，模型名旁显示当前档位。滑杆从“低”开始，不含“关闭”；关闭推理由Thinking开关控制，重新启用恢复上次档位（旧关闭配置启用时从最低支持档开始）。Thinking与“推理程度”字号均为12px，滑杆比原版降低4px；档位标记和保存提示固定占位，连续滑动不改变弹窗位置。输入卡不再提供手动技能选择按钮及快捷操作；旧会话中尚未发送的技能标签仍可显式移除。
VI 权限使用独立对话框。Manual/Edit/Plan/Auto
是 Agent 行为，ASK/AUTO/FULL 是 VI 访问策略，两者不能互相授权。Plan 允许授权只读工具，
禁止转换；Manual 的转换仍需逐次批准，其他模式也不能越过明确 Python/C 目标和资源门禁。

“Agent 与技能”有独立 CAS 修订：补充提示最多 8192 字符，轮次/工具/上下文字符默认
24/128/96000，可配置范围分别 1–24、1–128、16000–120000，并与阶段/实际模型上限求最小值。
五个内置版本化技能仅提供指南与工具能力收窄，不执行脚本、不扫描个人目录、不授予路径。
配置保存只影响下一次接受的 run；同一请求 ID 重试沿用首次接受配置，不能重放已消费 grant。

在输入框手动选择的聊天附件，在本次应用启动期间保持待发送有效，编辑消息超过 5 分钟也可发送。发送时重新校验路径并单次使用；重启后请重新选择附件，路径变化或已消费的附件仍需重新选择。

正文明确指定的VI优先于附件目录。如果正文指定的 D 盘 VI 位于所选 C 盘附件目录之外，VI AUTO 和 VI FULL 会按原路径自动读取。VI ASK 在目标尚未授权时显示所选目录、目标 VI 及申请范围。选择允许后在本轮只读解析原路径；选择拒绝后停止该次读取。附件显示仍如实记录所选目录，不代表读取目标。明确路径不存在时直接报告不存在，重解析也不按同名文件改读其他副本。

本轮前端生产资源已同步至 `lv_trans/workbench/webassets/`，并通过隔离数据下的本机HTTP接口验证。
当前运行中的旧便携窗口不会自动更新；新构建产物与未执行门禁见
[项目更新文档](docs/项目更新文档.md)，不沿用 U1–U5 或 D6 历史数字作本轮验收。

开发验证/打包中间文件在每轮完成且实际占用释放后及时清理；正式包保留dist，历史必要回执集中保留于output/verification-history并记录路径映射，不长期保留解包树、测试用户库或重复包。规则见项目AGENTS及架构工作流Skill。

桌面 Agent 已接入本地工具闭环：

- 直接在消息中给出 `.vi` 绝对路径，或通过附件选择器添加 VI / 选择文件夹完成授权后，
  桌面宿主会先实际调用 `inspect_vi` 提取连线板信息和框图伪代码，再把结果交给模型回答。
- 解析单个 VI 时，默认沿实际调用关系递归解析子 VI，并生成调用树。读取受当前授权和预算约束，
  跳过或失败的分支会在结果中标明。如需限定范围，可写“只解析主 VI”或“不要递归”。
- 选择文件夹即授权该目录：递归发现其中全部 `.vi`，自动执行批量提取并保存逐 VI 记录和
  汇总报告；明确要求转换时由宿主内部调用 `convert_vi_folder` 批量生成 Python/C。批量执行可随时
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
  同 key 显式工具记忆保留最新版本。批量解析与分页同轮时，为每个工具回复预留空间；大结果保留真实状态，原文按剩余预算读取，尚未执行的页面标明未读。单独提交的问题与必需规则仍受模型上限约束。
  字符预算不是供应商 token 或费用。长度续写与耗尽后的有界终态总结属于独立受限 allowance，
  agent 轮次配置不是绝对 HTTP 请求次数；预算耗尽不会标成成功。默认引用路径不重复整份源码，用户明确要求时除外。
- 每个会话可单独保存 VI 访问策略：“请求批准”模式下每次读取新 VI 都要你确认；自动审批
  策略对你是静默的，因此每次放行都会写入日志并随工具结果展示。各策略都只放行真实存在
  的 `.vi` 文件，文件夹批量工具仍必须经文件夹选择器授权。
- 桌面端的 VI 解析和转换报告写在 `%APPDATA%/LVAgent/runtime/objects/` 的对应运行单元。排查时可从会话的工件面板查看报告和所在目录。
- `inspect_vi` 提供已标注 saved-graph-ir-json 的逻辑视图预览；正文较长时模型用 `read_vi_section` 按
  `offset` 续读，读取簇字段、后半段分支等预览之外的内容（复用保存图缓存，翻页不重新解析）。
- “解析、读取、检查、解释、说明 VI”只执行真实提取和分析，不会生成代码。只有当前消息
  同时明确要求转换并指定 Python 或 C 时，桌面宿主才内部调用对应的转换工具；只说“转换”时
  Agent 会先询问目标语言，不会自行选择。
- 要求“转换为 Python/C”时，宿主依自然语言调用内置`convert_vi`；转换工具不作为模型可见工具。
  默认保存图转换使用确定性生成规则，模型负责解释和汇总。Python/C源及C头均经代码审查，审查未通过
  不返回源码或登记代码产物。桌面产物写入对应的受管运行单元，回答包含独立验证状态和路径。
- 模型只能访问用户明确提供或在当前对话中已授权的 `.vi` 路径，不能借工具浏览任意本地文件。
- 对不接受原生 tool-calling 参数的兼容模型，桌面宿主仍会自动完成 VI 读取；当消息
  明确要求转换并指定目标语言时，也会在本地执行全部已提供 VI 的转换，再以普通
  Chat Completions 流式回答。
- 以下 COM 条款仅用于显式 Advisor 对照入口。该入口客户端采用`installation_pinned_activation`：显式取得COM对象，核验其安装目录、版本和位数，
  后续调用复核同一对象；不因无关LabVIEW进程的身份读取失败而拒绝该对象。
  目标与工具引用的实际Path必须等于请求路径，否则停止，不读同名副本。
  单独构造`ViAdvisorClient()`仍为严格附着；原严格显式激活策略也保留唯一进程观察门禁，不作失败后回退。
  每个客户端由专用 STA 固定持有同一个 Application reference，连接、提取和只读探测共用它。
- 绑定失败、COM 超时或执行中取消使会话失效，后续调用立即拒绝，不重试、换绑或自动重启。
  清除请求失败记录不会恢复该客户端。期限仅限制调用方等待，不保证已经阻塞的 COM 已终止；
  关闭会话有界等待原 STA，不创建替代线程或按进程名强杀 LabVIEW。
- 框图内容解析采用已实测的同步COM调用，正常返回并确认工具结束后才读取结果；接口读取保留原调用方式。
  已卡在“Resetting VI”的旧LabVIEW实例需要先恢复，再使用新包重试；更新exe本身不能恢复已阻塞的实例。
- 严格策略的进程清单仅用于检测实例歧义/变化，不是可信的 COM→PID 映射；默认策略也不声称PID身份已验证。因此当前客户端不启动全局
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
- [项目准则](AGENTS.md)与 [Claude Code 入口](CLAUDE.md) — 阅读或修改源码前先读架构；每次项目变更按影响同步架构、流程图、用法、配置/API 等相关文档并登记，无正文变化说明核对范围与理由。
- [架构工作流 Skill](docs/文档治理/skills/project-architecture-workflow/SKILL.md)与[提交准备 Skill](docs/文档治理/skills/prepare-project-commit/SKILL.md) — 分别对应 `/project-architecture-workflow`、`/prepare-project-commit`。

以上为项目规范与 Skills，尚未启用自动检查 Hook。Skills 是否已被当前会话发现应以客户端列表为准；新会话请从 `LVtoC_agent` 应用目录启动。

### 当前架构导读

- [现状与后续计划](docs/项目架构文档/架构优化阶段总结与剩余工作.md) — 当前实现、未完成边界及 P1–P3 动作；退役的旧架构方案通过[恢复索引](docs/归档/本轮清理索引.json)定位，不作为当前实现说明。
- [当前项目代码流程](docs/项目架构文档/当前项目代码流程.md) — 实际入口、桌面交互、提取、单 VI/批量转换、数据产物与失败分支。
- [当前项目代码说明](docs/项目架构文档/当前项目代码说明.md) — 目录和核心文件职责、配置、运行与测试方法、实现边界和维护导航。

### 前后端工作台重写设计（2026-09-21）

- [开发设计](docs/项目架构文档/前后端工作台开发设计.md) — React/Vite + Python/FastAPI 目标架构、SQLite 迁移、授权/API/SSE、UI、依赖清单与验收矩阵。
- [开发交接](docs/项目更新文档.md#history) — 已完成/待开发/未验证、当前入口、测试、提交范围与后续开发顺序。

**新工作台 D1–D5 已实现并成为生产桌面入口（2026-09-24 历史基线）**：`lv-agent-desktop` 启动 workbench launcher（本地服务 + 浏览器 SPA），旧 Tk 聊天编排已删除。2026-09-25 D6 已移除旧 Next/Worker/D1 链及重复 `.spa` 配置，只保留标准 Vite/TypeScript SPA；历史 D4/D5 验证数字不代表本轮发布已验收。各阶段实施及 D6 最终离线验收结果见开发交接 §7.13；历史安装/资产阻塞已解除。

以下文档保留架构设计与历史演进背景；涉及当前实现时，请结合上述代码导读及源码核对。

- [docs/项目更新文档.md#history](docs/项目更新文档.md#history) — v3 拍板：IR 优先、CALL+Resolver、CFG、Dependency First
- [docs/项目更新文档.md#history](docs/项目更新文档.md#history) — 批量编排、COM、Quality Pipeline 工程细节

新建存储库单请求默认上限为 512 MiB / 8000 文件，以容纳保存图 XML、IR 和交付包；总活动上限仍为 1 GiB，旧已保存政策不自动覆盖，超额明确失败，可在既有存储设置调整。
