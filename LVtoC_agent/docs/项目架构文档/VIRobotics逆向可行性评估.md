# VI 解析器替代可行性评估

适用：lv-trans 0.3.0，2026-11-07 当前工作树。状态：proposed（含离线提取样本验证）。评估依据包括项目源码、NI 官方文档、开源项目一手说明及下文 lvkit 实测。2026-10-18 的安装包观察见[解析与激活逆向](VIRobotics解析与激活逆向.md)。

## 结论与替代范围

**IOExpansion 主 VI 和同批 34 个子 VI 已从保存图 IR 发射 Python。** 同源 35 个样本完成 Advisor 和只读投影的 IR 对照。34 个子 VI 中，11 个有直接的完整 I32 实机差分，29 个进入主 VI 的四组测试。两套嵌套簇 Variant 下，四组主 VI 的 452 个 I32 字与 LabVIEW 一致，真实打包 HLS 两槽和 SFP 至 DI 的边界均匹配。生产继续使用 Advisor，生产转换后端、C、工程内存和未覆盖分支待验。

“获取所有 VI 数据”应收敛为明确的支持合同：取得目标分析或转换所需的结构和语义，并列出不可读、未知与不支持项。不能仅凭对象遍历成功或 JSON 合格宣称获得全部数据、完整程序含义或行为等价。

| 路线 | 可替代范围 | 可行性与限制 | 建议 |
|---|---|---|---|
| A：自研 Scripting 导出器 + Python 渲染/映射 | Advisor 的对象遍历、结构输出、伪代码生成 | 高频节点可分阶段实现；依赖 LabVIEW，仍有加载/依赖/COM 风险 | 对照和补缺候选 |
| B：Python 直接访问全部 Scripting 对象 | 希望去掉自研辅助 VI | 已有 ActiveX 调用可运行 VI，不证明完整 GObject API 均向 Python 暴露；本轮未做安装版类型库核验 | 不作为实施前提 |
| C：以 lvkit 离线解析 .vi | 保存 VI 的图提取、连接板对齐和已验收子集生成 | 156 份启用框图，35 份同源 Advisor 对照。带非空 I32 Variant 和真实 HLS 的两套夹具共四组 452 字一致，13 个子 VI 的 39 组输出一致 | 只读消费通过，主 VI 与同批 34 个子 VI 已隔离发射 Python。29 个子 VI 经主链进入，生产后端、运行时工程上下文和剩余分支待验 |
| D：复用现有 Advisor | 保持当前能力、提供比较材料 | 已有生产链；其文本可能有信息损失，不能当唯一正确答案 | 迁移期保留 |

## 当前项目的实际边界

当前桌面读取主链为：

```text
DesktopToolRegistry → ComExtractionBroker / BrokeredAdvisorClient
                   → LvTransAgent.extract
                   → ViAdvisorClient（所属 STA）
                   → get_subvi_info.vi + get_labview_vi_content.vi
                   → subvi_info + pseudo_code
```

[LvTransAgent](../../lv_trans/bridge/agent.py) 依次读取接口与正文；[COM 客户端](../../lv_trans/bridge/client.py) 对内容工具使用同步 Run(False)，返回后检查空闲再读输出。运行的是提取工具，不是目标业务 VI。[工具配置](../../lv_trans/bridge/config.py) 默认仍定位安装目录中的 Advisor。

| 现有资产 | 已实现 | 尚不能据此声称 |
|---|---|---|
| [ExtractionProvider](../../lv_trans/extraction/provider.py)、[数据模型](../../lv_trans/extraction/models.py) | 请求、图/伪代码结果及诊断封装 | 桌面已通过此接口切换提取后端 |
| [LVGraphExtractionProvider](../../lv_trans/extraction/lvgraph_provider.py) | 调用注入的 result_reader，解析/严格校验 JSON | 已有真实 Scripting 图生产者或生产装配 |
| [图校验](../../lv_trans/extraction/validation.py)、[JSON Schema](../../lv_trans/extraction/schemas/vi_graph_v0_1.schema.json) | 23 个必需顶层字段、对象 ID、引用类别、owner、连线端点及错误合同校验 | schema 通过等于完整语义；旧评估的“19 个顶层字段”与当前源码不符 |
| [比较器](../../lv_trans/extraction/compare.py)、[比较脚本](../../scripts/compare_lvgraph_advisor.py) | 接口、控件、子 VI、操作等共同事实比较，显式呈现部分信息损失 | 图同构、所有连线一致或行为等价 |
| [回退与双源组件](../../lv_trans/extraction/fallback_provider.py) | 通用选择策略与尝试记录 | 可直接复用到当前会话失效场景；需复核身份、取消、超时和阻塞诊断 |
| [SDK VI 文件](../../lv_trans/lvgraph_sdk/Get_VI_Graph_JSON.vi) | 仓库有该文件 | 此文件可在当前 x64 环境运行并产生上述 schema；本轮未实测 |
| [Provider 测试](../../tests/test_extraction_providers.py) | 静态图与模拟客户端的合同验证 | 真实 VI 提取成功 |
| [公共 IR 阶段](../../lv_trans/pipeline/ir_stage.py)、[伪代码解析器](../../lv_trans/parser/pseudocode_parser.py) | 当前继续从伪代码构建 AST/语义/IR | 已存在 LVGraph 到生产 IR 的完整接线 |

另外，LVGraph provider 当前对结果路径不符仅添加 warning；进入生产前应对齐已有精确目标路径合同，不能接受另一份 VI 的内容。capabilities 当前仅验证值为布尔，仍需定义各能力承诺及可核验的完整性条件。

## 官方 API 能力与部署边界

NI 官方说明 VI Scripting 可程序化检查、生成和编辑代码；对象关系文档列出 VI:Block Diagram、Diagram:All Objects[]/Nodes[]/Wires[]、结构 Frames/Diagrams、隧道内外端子和移位寄存器等访问路径。这为独立实现对象采集提供依据，无须先复刻第三方内部处理器。[VI Scripting](https://www.ni.com/en/support/downloads/tools-network/download.labview-vi-scripting.html)、[VI 与常见对象结构](https://www.ni.com/docs/en-US/bundle/labview/page/anatomy-of-a-vi-and-common-vi-objects.html)。

Python 已能经 ActiveX 调用工具 VI；NI 的 ActiveX 文档只证明外部应用能访问暴露的应用、VI 和控件接口，不能推导全部内部 Scripting 类均可直接调用。建议将遍历留在一个源码可维护的辅助 VI 内，一次返回纯数据，Python 承担校验、规范化、渲染及语义映射。若以后要去掉辅助 VI，先对目标安装版逐项验证所需接口，而非假设 COM 与内部 VI Server API 相同。[NI ActiveX 说明](https://www.ni.com/docs/ar-SD/bundle/labview/page/using-activex-with-labview.html)。

部署仍以 LabVIEW 开发环境为前提。例如节点 Style 属性明确不支持 Run-Time Engine，NI 也说明部分 Scripting 属性/方法在构建的 EXE 中会报 1043。因此仅打包辅助程序加 Runtime 不能视为已解决部署问题。[Style 属性](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/properties-and-methods/vi-server/generic/gobject/node/style.html)、[NI Error 1043](https://knowledge.ni.com/KnowledgeArticleDetails?id=kA00Z000001DdYqSAK&l=en-US)。

ExportVIStrings 只导出名称、说明、标签和部分默认数据等文本，并非完整程序图导出接口；截图也不能替代端子、类型及连线证据。[NI VI Strings:Export](https://www.ni.com/docs/lo-LA/bundle/labview-api-ref/page/properties-and-methods/vi-server/vi/exportvistrings.html)。上述为当前公开文档能力证据；LabVIEW 2020 的具体属性可用性仍需 PoC 逐项核验。

## 自研 Scripting 导出方案（未实现）

```mermaid
flowchart LR
    Host[现有授权与请求服务] --> Broker[现有 COM Broker 与所属 STA]
    Broker --> Export[自研只读 Scripting 导出 VI]
    Export --> Graph[版本化 LVGraph JSON]
    Graph --> Validate[身份与完整性校验]
    Validate --> Text[Python 分析文本与兼容伪代码]
    Text --> Existing[现有分析和转换消费者]
    Validate --> Adapter[后续图到 AST / IR 适配]
    Adapter --> Generate[现有 Python / C 生成与验证]
```

1. **采集层**：在选定工程应用上下文打开目标引用，读接口、对象、端子、连线、数据类型和各层结构，按类别做有界读取并统一释放引用。不执行目标、不保存源 VI。返回数据与分项诊断，输出写入复用现有受管输出端口。
2. **事实层**：以对象 ID 关联节点、端子及分叉连接；标签只作展示。ID 在单次图中唯一，跨提取比较另做规范化，不假定 UID 跨编辑/版本稳定。记录目标路径、生产者/版本、读取范围、能力与缺失原因；磁盘哈希不证明内存同版。
3. **消费层**：初期输出确定性的兼容伪代码和接口文本，使现有分析入口可继续使用；JSON 保留为主事实。随后增加显式 LVGraph→AST/IR 适配。两步均需验证，不应把结果包装成已有接口就宣称转换完成。
4. **调度层**：复用单 STA、精确身份、工程上下文、预算、取消、资源释放、失败账本和存储租约。不新建绕过 broker 的 COM 路径。双源比较只在会话健康且预算足够时串行执行；会话失效不得继续调用另一工具。
5. **替换范围**：先覆盖内容和接口提取；再清点目录列举、示例查找等仍依赖 Advisor 的入口。仅替换 get_labview_vi_content 不能宣称整个产品已去除第三方工具依赖。

### 首版必须保留的语义

| 类别 | 最小信息与验证重点 |
|---|---|
| 接口与类型 | 连接板索引、方向、必需/可选输入、默认值；整数宽度/符号、浮点、字符串字节、数组维度、簇字段、typedef 来源及强制转换 |
| 对象与连线 | 类别/操作、所属 diagram、端子索引/方向/类型、一个源到多个目标的连接；重复标签及未接线状态 |
| Case / For / While | 所有帧而非仅当前帧；分支值/默认分支、N/i/停止条件、隧道索引/条件模式、未接线默认值、移位寄存器配对与初值 |
| Sequence 与状态 | 帧顺序、跨帧传值；反馈节点、局部/全局、持久状态与副作用，不能仅做节点拓扑排序 |
| SubVI | 解析后的实际路径/库上下文、连接板映射、实例选择；区分静态调用、动态调用和未解析依赖 |
| 不支持项 | 保留对象及位置/归属、具体缺失字段与诊断；不得跳过后仍声称完整提取或可安全转换 |

首版建议支持数值/布尔/字符串常量与控件、基础运算、常用数组/簇、静态 SubVI、Case/For/While/Sequence。事件、队列/通知、动态派发、Express/XNode、外部 DLL、硬件/RT/FPGA 及特殊数值类型按实际项目频率扩展。可以读取其元数据并报告未知，完整 C 语义应单独验收。

密码保护、移除框图、缺依赖、版本无法加载与运行中不可读属性分别报告。缺失的源码信息不能通过替换解析工具自动补齐；能读取结构也不意味着能在目标语言重建硬件或运行时行为。

### 对当前稳定性的预期

自研工具可以控制参数/错误合同、逐对象诊断、输出格式、能力声明及迭代范围，并减少不必要的重复遍历和截图工作。但这只是设计预期，尚无时延/可靠性实测。加载目标或依赖、工程上下文、保存提示及阻塞 COM 仍可能发生；外层取消后仍须等实际 owner 释放，不能承诺替换工具就消除 Error 74、模态窗口或超时。

## 离线 .vi 解析的可用基础

[pylabview 项目](https://github.com/mefistotelis/pylabview/blob/master/README.md) 提供 RSRC 与 XML 的提取/重建流程，并说明部分格式不能保证字节往返一致，不能自动恢复编译时已移除的框图。可以作为容器与格式研究基础，不能把 XML 导出等同于完整语义图。

[lvrsrc 项目](https://github.com/CWBudde/lvrsrc) 提供 Go 实现的容器解析、已知资源解码和结构化导出；其[官方演示](https://cwbudde.github.io/lvrsrc/) 明确将框图显示定位为近似结构视图，未实现完整连线路径、端子位置与逐对象字段解码。本轮只阅读一手材料，未安装运行，也未验证本项目样本兼容性。

若未来确需无 LabVIEW 部署，先限定一个版本及未加密、保留框图的受支持源集合，测试资源/类型/节点/端子/连线的恢复率，并用 Scripting 输出和人工标注对照。往返字节一致只能验证容器保存能力，不能证明理解全部语义。跨版本、动态调用、库/typedef 解析及缺失源码仍是独立工作，首轮探索不承诺生产替换日期。

### lvkit 真实样本验证

[lvkit 的提取器](https://github.com/pragmatest-dev/lvkit/blob/main/src/lvkit/extractor.py) 调用 pylabview 将 VI 解包为 XML，[框图解析器](https://github.com/pragmatest-dev/lvkit/blob/main/src/lvkit/parser/vi.py) 再恢复节点、连线、类型和结构。使用独立 Python 3.10.11 x64 环境，安装 lvkit 0.8.12 与 pylabview 0.1.2。通过 `describe --format json --verbose --load-mode none --no-auto-vilib` 获取网表，同时用 `parse_vi()` 检查底层端点和磁盘链接。样本包含 IOExpansion 主 VI、4 个实际子 VI 和 2 个真实仓库夹具，保存版本均为 LabVIEW 20.0.0。

| 检查项 | 实测结果 |
|---|---|
| 读取与失败诊断 | 7 个真实 VI 均输出 JSON，单项进程用时 0.964–5.006 秒。占位文件 AddTwo.vi 退出码 1，诊断为无法读取 RSRC 头。样本 SHA256 前后相同 |
| 连线与类型 | 共 209 对源端到目标端的连接，端点均能在各自解析结果中定位。667 个端子中 652 个有类型记录，15 个缺失。主 VI 读出 29 个节点、86 对端点，320 个端子中 315 个有类型 |
| 主 VI 接口和调用路径 | 当前磁盘哈希匹配历史 Advisor 回执。5 个连接板端子的规范化名称与顺序一致，接口为 4 输入、1 输出。解析节点记录的 14 条唯一子 VI 路径与 Advisor 清单逐条匹配 |
| 控制结构 | 主 VI 的 For Loop UID 7866、3 个普通输入隧道及 1 个自动索引输入与历史伪代码对应，网表保留移位寄存器的初值来源和循环回写。Get_vi_UI_String.vi 读出 False/True Case 帧，缺少同源独立对照 |
| 降级与依赖预算 | 部分样本有 VICD/VITS 资源警告和未识别的控件标签，主 VI 有 23 条标签降级诊断。主 VI 的 `minimal` 模式在 35 秒预算内无结果，应将磁盘调用路径恢复与加载子 VI 接口分别验收 |

主项目兼容 Python 3.8，[lvkit 要求 3.10 及以上](https://github.com/pragmatest-dev/lvkit/blob/main/pyproject.toml)，候选接线应将其隔离于主进程。单轮耗时包含启动开销，没有同条件的 COM 对照，端点检查仅覆盖已提取连接的内部一致性。行为等价需另用独立预期和运行测试验证。

### IOExpansion 主图映射和逐个限时读取

在独立 Python 3.10 进程中调用固定版本 lvkit 的 `describe --load-mode none --no-auto-vilib`，结合单文件解析得到的 UID 映射到 LVGraph 0.1.0。主图使用 XML 中带实际类的对象定义确认框图归属，将 lvkit 展开的分叉端点按物理信号 UID 合并。保留 5 个连接板端子、320 个框图端子、60 条信号的全部 86 对端点、1 个 For Loop、1 个帧、5 个隧道（含计数端子）、1 个移位寄存器和 18 个调用点。JSON Schema、仓库严格校验器及隔离调用的现有 provider 均通过，另在 Python 3.8 中重新消费工件。

| 检查项 | 实测结果 |
|---|---|
| 主图类型缺失 | UID 13560、13566、8080、8083、8131 的 `type_id` 为 null，逐项写入 `LVKIT_TERMINAL_TYPE_MISSING`，类型完整能力为 false |
| 子 VI 路径门控 | 主图 18 个调用点归并为 14 条唯一路径，与同磁盘哈希的历史 Advisor 清单精确相符。本轮只读取这一层 |
| 正常限时读取 | 14 个子 VI 均在单项 12 秒预算内读完，单项 1.243–8.955 秒。94 个连接板端子均有类型记录。9 个子 VI 的框图内部共 96 个端子缺类型，按 VI、端子和所有者 UID 记录 |
| 超时受控试验 | 对真实子 VI 使用冷缓存和刻意收紧的 1 秒预算。在 `describe` 已开始后以 `LVKIT_SUBVI_TIMEOUT` 结束，丢弃未完成输出并回收 worker。以正常预算复读同一源成功 |

工件为 `output/lvkit-lvgraph-20261106/ioexpansion-main.lvgraph.json` 和 `receipt.json`。子 VI 接口和诊断单独记录，主图的依赖接口能力保持 false。样本 SHA256 前后一致。现有证据覆盖结构映射与诊断分支，下一步可验证授权内更深依赖的总预算、其他结构类型和图到 IR 的可转换条件。

### IOExpansion 子 VI 逻辑覆盖检查

使用同版 lvkit，以 `none` 模式逐文件读取 14 个直接子 VI 和其静态调用记录指向的 34 个第二层 VI。直接子 VI 的 SHA256 与上轮一致，所有读入源的哈希前后一致。

| 层次 | 已读取 | 局部框图证据 | 类型与调用边界 |
|---|---:|---|---|
| 直接子 VI | 14 | 271 个原始节点、655 对端点，网表保留 22 个 For Loop、3 个 Case、2 个禁用结构 | 96 个端子缺类型，51 个静态调用点均定位到本轮读取的第二层文件 |
| 第二层 VI | 34 | 1294 个原始节点、2953 对端点，网表保留 52 个 For Loop、17 个 Case、7 个禁用结构 | 256 个端子缺类型，另记录 139 个静态调用点供后续核对 |

两层的已提取连线均可在各自端子表定位。网表结构 UID 与同次 lvkit 原始解析记录一致，属于内部覆盖检查。历史 Advisor 的两个子 VI 实机回执只提供读取结果与文本长度，缺少按子 VI 哈希绑定的完整伪代码，无法对所有节点与分支做双源校验。

- SFP 到 Encoder 映射 VI 没有记录到静态子调用。网表保留 5 个循环、一个布尔 Case、数组搜索和字符串匹配。lvkit 生成的 Python 保留 5 个循环且通过语法编译，未执行验证。
- 传感器输入映射读出两个布尔 Case 的选择器和帧、循环移位寄存器，以及数组输出和 `Flatten To JSON` 数据来源。第二层映射搜索 VI 读出 74 帧 Case，包含明确的 Default 帧。
- BCC 包装 VI 读出调用初始化头、BCC 初始化及数组拼接。第二层 BCC 初始化 VI 读出循环和回写，还调用更深的保存函数。`generate --load-mode none` 在 `ZynqIP_init_head.vi` 报端子映射缺失并退出 1，生成的 `.error.py` 为诊断文件。14 个直接子 VI 中有 13 个在 `unresolved --load-mode none` 报端子映射缺口。该检查受单文件模式和 lvkit 在部分缺口处停止处理的限制。
- 默认磁盘路径解释将 16 个盘符调用记录拼接在调用者 VI 路径下面。原始 `PTH0/TpVal=0` 保留了盘符及完整路径，按该记录恢复的 5 个文件均存在并成功读取。3 个 `<vilib>` 调用引用 2 个文件，在显式 LabVIEW 2020 库根下精确读取。此实验按原路径解析并按路径去重。

两层验证表明局部框图和已观察到的控制结构可恢复，已定位的静态调用目标可读取。逐项数据见 `output/ioexpansion-child-logic-20261106/receipt.json`。

### IOExpansion 递归调用和连接板对齐

从主 VI 递归展开已保存的精确调用路径。以 lvkit 0.8.12、pylabview 0.1.2 和 `none` 模式读取了 154 个独立 VI 文件（含主 VI）及 3 个 LLB 成员。最深到第 7 层。4 个进程槽位，每个 VI 限时 15 秒，递归扫描总预算 210 秒、最多 220 个独立文件及 16 层。递归扫描耗时约 85 秒，可定位的队列已清空，无超时或预算截断。保留了 447 个调用点和 7861 对局部连线端点。第二层的 139 个调用点中，138 个读到了目标，另一个指向尚未验证的 `6020Trans_x64.lvlibp` 成员。更深处还有一个仅存 GUID 文件名的引用，无法绑定到唯一文件。3 个 LLB 成员按归档哈希及精确成员名核验。

从调用节点的原始 `dco/paramIdx` 取连接板槽号，与目标 VI 的唯一同号槽、前面板端子及输入输出方向对齐。以调用点为单位保留两侧局部线端。在 1605 个已接线的调用端子中，1376 个有显式槽号且两侧有相应连线，其中 1371 个两侧类型结构一致，5 个类型无法作结构比较。结构比较覆盖基本类型、数组维数和簇的有序成员类型。另有 83 个槽 0 候选，依据是同一调用节点其余槽号与保存顺序一致，且解析索引、目标槽和方向吻合。候选不计入显式结果。27 个多态调用保留保存的目标或变体线索，尚未确认实际端子绑定。缺索引、缺局部类型的端子和未绑定目标分别记录。

从主 VI 的 `Use BCC Check` 沿本地线 2946、调用槽 6 进入 `IOExpansion_Tran_2040_IPTrans_46_BCC_Check.vi`，再沿本地线 264、调用槽 10 到 `Mapping_Trans_BCC_Check_Init.vi` 的同名输入。两次边界的类型均为一维布尔数组。该证据支持沿静态调用点跨层追踪已保存的有类型连线。运行时选择、节点行为、完整业务逻辑与 Advisor 的逐项一致性仍未验收。

初次并行读取中，同目录的部分独立文件落入 lvkit 的同一个缓存槽，7 个源哈希未变的 VI 出现连线或调用差异。复验按源文件规范路径分别隔离缓存，7 个样本用独立冷缓存复读后全部一致。上文统计来自隔离缓存复验。`output/ioexpansion-dataflow-20261106/` 保留数据流 `dataflow.json`、逐项未确认清单 `unconfirmed.json` 和验证回执 `receipt.json`。

### IOExpansion 同源 Advisor 差分

以递归实验的 157 个逻辑 VI 为固定样本，使用同版 lvkit 逐文件隔离缓存重新读取，157 个均成功，局部连线端点与前次同哈希结果一致。通过现行 Advisor 入口串行读取，按精确路径及磁盘 SHA256 对照。取得 20 个可对照的接口与框图正文，另有 2 个 VI 返回接口及循环诊断文本。2 个 UI Item VI 触发模态保护，第二次阻塞持续存在，另有 130 个独立 VI 未派发。3 个 LLB 成员不满足现行 Advisor 独立文件路径门槛。磁盘哈希核对覆盖 154 个 VI 和 2 个归档，Advisor 内存修订未获独立同版证明。

| 项目 | 已核实 | 缺失与补齐 |
|---|---|---|
| 连接板端子 | 对照的接口中有 141 个端子按唯一标签和方向对齐。Advisor 的列表提供紧凑顺序，物理槽号由离线侧给出 | lvkit 投影漏出 3 个 `IP Key` 标签，按同槽控件 UID 从 FPHb 的 partID 16 恢复。一个 `Encoder Info` 声明只能从 Advisor 文本前缀取标签、方向和维数 |
| 类型 | 有 889 个可精确比较的基本类型或维数项一致。簇按成员名核对，普通数值默认值只作类型族线索 | 20 个配对框图中 lvkit 有 236 个端子缺类型。136 个有唯一的同线类型线索，100 个无可用线索，尚未恢复独立端子类型。Advisor 的 `IP_Source_Config_Source` 接口示例未声明离线类型中有记录的 `Encoder_Config` 成员 |
| 连线 | 20 个配对框图有 2599 对 lvkit 局部连线端点。81 条 Advisor 显式接线、112 条可按方向核验的赋值及 30 条输出隧道参数，共对回 223 对端点 | 其余连线未在本轮采用的 Advisor 表达中取得同粒度证据。循环 `.End` 可按停止条件端子映射，已核对实际接线 |
| 控制结构 | 50 个结构按 UID 和种类一致，27 个移位寄存器按 DCO UID 对齐，12 个 Case 的帧数与选择器端子一致 | lvkit 的 Case 模型未上浮 96 个帧 UID，按结构 UID 和保存顺序从 BDHb 恢复，逐一对上 Advisor。lvkit 另保留 Advisor 正文未独立声明的 6 个禁用结构，并区分 Advisor 同写为 `index=True` 的 16 个拼接输出隧道 |

`Mapping_Trans_Generate_Mapping_IP_Search_Source.vi` 的 Case UID 193 有 74 个帧，补取后的帧 UID 和 Advisor 一一对应，默认帧也一致。该补取在实验中完成，适合并入候选离线提取层。236 个缺类型端子的比较受 Advisor 内部端子类型表达和连线强制转换限制。详细差异、Advisor 原始结果和验证回执位于 `output/ioexpansion-advisor-diff-20261106/`。

### 续读后的成功样本覆盖

用户处理窗口后，Advisor 串行续读了 19 个样本，新增 15 个取得接口与实际框图正文的 VI。一个返回循环诊断，一个接口调用超时，另两个遇到模态保护，其中一个仅取得接口。停止进一步派发。按本轮范围，仅将已成功取得两份正文并与磁盘源哈希一致的 35 个 VI 纳入覆盖统计，含原 20 个对照样本。

- **端子和类型**。lvkit 可读取全部 35 个，197 个连接板端子按标签和方向对齐，含 3 个从 FPHb 补回的标签。Zpulse 与 Channel Index 两个 VI 的 Advisor 文本分别对同名输入和输出使用同一个变量名，按两条独立声明的方向消歧，离线侧槽位均存在。904 项可精确比较的基本类型或数组维数一致。框图有 289 个 lvkit 局部端子缺类型，173 个有同线类型线索，116 个未取得线索。
- **连线**。全部 121 条 Advisor 显式接线均能定位到同方向的原图端点。另核验 160 条赋值和 41 条隧道输出，共覆盖 322 对端点。35 个离线框图共有 2952 对局部端点，其余边没有取得 Advisor 同粒度对照，不能据此确认完整框图等价。
- **结构**。Advisor 声明的 68 个可识别结构均按 UID 和种类对齐，含 20 个 Case 的选择器与帧数核对。36 个移位寄存器按 DCO UID 对齐。115 个 Case 帧 UID 由原始 BDHb 补回，其中新增样本贡献 19 个。lvkit 保留 6 个 Advisor 未独立声明的禁用结构，并将 17 个在 Advisor 文本中写作 `index=True` 的拼接隧道区分出来。

新增的 `Mapping_Trans_BCC_Check_Init.vi` 对齐了 4 个接口端子和 For Loop UID 162，16 对局部连线中 6 对能从 Advisor 文本独立定位。合并差分及基线增量见 `output/ioexpansion-advisor-diff-resume-20261106/`。本轮验证覆盖静态结构提取；完整端子类型、Advisor 内存同版及运行行为仍待证明。

### 成功样本的局部端子类型补取

以同一批 35 个成功样本及其磁盘哈希复验。逐项核对先前缺类型的 289 个端子 UID，分布于其中 23 个 VI，全部位于结构内部。每个端子通过 BDHb 的 `dco uid` 找到唯一 DCO，DCO 的 `termList` 又引用该端子。用保存的 DTHP 索引切片及 VCTP 表独立回查，289 个 DCO 的 TypeID 均可解码。缺类型端子未直接命中连接板槽或已确认的跨 VI 调用端子，2453 条原始信号记录无直接 `typeDesc`。

| 结论 | 数量 | 证据 |
|---|---:|---|
| 确认保存类型 | 271 | 以互相引用的端子与 DCO 为主证。覆盖 96 个循环计数相关端子、72 个移位寄存器端子、63 个禁用结构隧道、33 个直通隧道及 7 个条件端子。其中 116 个在上轮没有同线类型线索 |
| 仅推定 | 17 | 拼接输出隧道的外侧数组描述与内侧线的已知来源类型一致。保存的 DCO 没有独立内侧描述符，保留为候选 |
| 冲突未确认 | 1 | `Mapping_Trans_Generate_Mapping_IP_Search_Source.vi` 的禁用帧端子 UID 24795 回指的共享 DCO 声明为簇，但帧内连线另一端为一维簇数组，保留两种证据 |

有已知外侧端子的 238 个 DCO 均与外侧已解析类型一致。另有 78 对两侧已知类型的索引隧道显示类型或维数差异，用于验证不可跨所有隧道沿用外侧描述符。在独立的内存覆盖验证中只补入 271 项，保留原有 7210 个已读类型，仍有 18 个端子未赋确认类型。逐项结果位于 `output/ioexpansion-terminal-types-20261106/`，区分保存声明、候选和冲突，不据此验收运行行为。

### 禁用结构的逻辑范围

离线逻辑视图按原始 BDHb 保存的 `activeDiag` 选帧，只采纳启用帧的节点、连线、调用与隧道类型。未启用帧的上述信息只留作备注。嵌套在未启用帧内的节点和连线也按备注处理。条件禁用结构使用本次文件保存的选帧，未重新求值其他构建条件。

35 个成功样本中，`Mapping_Trans_Generate_Mapping_IP_Search_Source.vi` 含全部 6 个禁用结构。启用帧的 32 个内外隧道端子类型结构一致，50 项相邻连线端点类型对照一致，16 个隧道两侧均有线。55 对端点、18 个节点及 3 个调用点归入禁用帧备注，原始 1754 对端点完整分区。

结构 UID 24272 的启用帧通过连线 26655 从端子 25270 到隧道内端子 24798，再经共享 DCO 24790 到外端子 24806、连线 26974 与端子 27121，两侧类型均为同一个簇结构。UID 24795 的原簇与簇数组差异只留作禁用帧备注。原 289 个类型缺口中 32 个只在备注范围，逻辑范围剩余 240 个已确认与 17 个推定，未观察到同类类型冲突。证据位于 `output/ioexpansion-enabled-frames-20261106/`。

### 完整逻辑的生成复核

以相同磁盘哈希的 35 个已对照 VI 为目标，使用 lvkit 0.8.12 的原生 Python 生成 API，关闭未解析占位。按源路径隔离缓存，停用与生成无关的索引写入。完整加载使用显式工程、StarSim FPGA 和 LabVIEW 2020 vi.lib 根。前轮验证的补取证据仍单独保存，本轮未注入生成器。

| 读取方式 | 结果 |
|---|---|
| 单文件 `none` | 14 个通过入口生成与语法检查，21 个入口生成失败 |
| 完整依赖 `full` | 20 个通过生成与语法检查且本轮未报依赖缺口，1 个入口通过但依赖模块生成失败，13 个入口生成失败。主 VI 批次限时 30 秒、单独复跑 120 秒均未完成 |

完整加载的 13 个入口错误中，端子映射 3 个、原语实现 6 个、库调用解析 3 个、类型解析 1 个。部分失败样本的已知直接目标全部加载，仍存在调用参数映射缺口。可复核的原语例子包括 `Cluster To Array`、`To Fixed-Point` 和 `Fixed-Point to Integer Cast`。BCC 包装 VI 可生成入口，但 BCC 初始化依赖的 `ZynqIP_Trans_saveto_I32Data.vi` 无可用解析。

映射搜索 VI 的完整加载生成 74 个 Case 分支，选择值和默认分支与保存图一致，13 个 For Loop 与启用帧逻辑视图一致。角度归一化与字符串数组去重各自对照 Advisor 可见逻辑，在 15 组合成输入上与独立参考一致。本轮只执行这两个纯 Python 结果。35 个 VI 的已知逻辑范围仍有 6 个多态调用点和 17 个推定类型，主 VI 的整图生成及整套行为等价尚未验收。逐项证据位于 `output/ioexpansion-logic-coverage-20261106/`。

### 原语映射和多态实例绑定

lvkit 0.8.12 的项目级 `.lvkit/primitives.json` 可覆盖内置映射。为 `Cluster To Array`（ID 1169）加入仅面向同类型、按位置表示的簇的临时 `list(in_1)` 模板，AO Mapping VI 的生成越过该原语，下一处缺口是 ZynqIP 多态调用。该试验验证映射可注入，尚未验收一般簇或 AO 运行行为。labview-mcp 的 AIXML 清单和原语目录提供节点及端子证据。定点原语的位宽、整数位数、符号、舍入、溢出和位表示需按具体转换分别验证。[labview-mcp 节点清单](https://github.com/Zuehlke/labview-mcp/blob/cf51f6c220b26c92d1080f9b65f91c6b3e0fe2f9/docs/aixml-node-gaps.tsv) · [NI 定点转换说明](https://knowledge.ni.com/KnowledgeArticleDetails?id=kA03q000000x4XbCAI&l=en-US)

`ZynqIP_Trans_saveto_I32Data.vi` 的多态包装读出 9 个实例和 8 个选择器文本。BCC 初始化调用点 UID 1167 的界面文字为 `Save I32`，保存的实例路径指向 `ZynqIP_Trans_saveto_I32Data_CaseInput.vi`。按原始 `paramIdx` 对齐槽 3、7、8、9、10 的方向和类型后，实例独立生成通过。仅在该调用点用保存实例适配 0.8.12，含 BCC 入口在内的 11 个模块均通过语法检查，实例模块的相对导入和函数符号一致。未运行 BCC 或目标 VI。

仓库提交 `c2d6b523` 的图 API 也返回精确的 `variant_key`，其原生生成器在同一调用点留下 `unmapped_vilib` 和 `NotImplementedError`。自由生成技能描述由 agent 根据图数据选择分派实现。实测 0.8.12 和该仓库提交的 CLI 均未注册技能示例里的 `export`，该提交的 `describe --format json` 没有输出 `poly_info`，本次从图 API 核对了实例表与选定路径。证据位于 `output/ioexpansion-polymorphic-20261106/receipt.json`。[lvkit 自由生成技能](https://github.com/pragmatest-dev/lvkit/blob/c2d6b523d2cfd9ebad796d4bc406295b680a1645/.claude/skills/lvkit-codegen-freeform/SKILL.md)

### AO Mapping 组合复跑

在 lvkit 0.8.12 与 pylabview 0.1.2 的隔离环境中，复读 AO Mapping 入口及 5 个可达物理 VI，核对 5 个保存调用点。多态调用 UID 4888 的包装为 `ZynqIP_Trans_saveto_I32Data.vi`，保存路径指向 `C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi`，选择器文字为 `Save I32 Array`。按连接板索引核对 4 个已接线槽。槽 3 为一维 I32 数组输出，槽 7 为 Boolean 输入，槽 9 为一维 I32 数组输入，槽 10 为 I32 输入。生成的调用导入与实际实例函数一致。

AO 的 `Cluster To Array`（UID 5146，原语 ID 1169）保存的簇字段依次为 `index`、`Scale`、`offset`、`uplimit`、`lowlimit`，均为 I32，输出为一维 I32 数组。对这一位置簇注入 `list(in_1)`。仅绑定实例时严格生成仍报 1169，仅映射原语的前轮试验停在多态包装，合并后严格生成越过两者，停在 `Flatten To JSON`（UID 2316，原语 ID 24201）。

`Flatten To JSON` 的唯一接线输出接到前面板 `JSON string` 指示器。它没有接入连接板，错误输出也未接线。保留该节点的宽松诊断产物有 17 个语法通过的模块，入口仍有一处运行时异常。仅省略该节点的输出切片有 17 个通过语法检查的模块，入口可导入，生成结果中的 `json_string` 为空。

| 已复现的行为缺口 | 证据 |
|---|---|
| `Type Cast` 缺少 SGL 到 I32 的位重解释 | 四组单通道合成输入都在 `NumFloat32` 处抛出 `NotImplementedError`。随后仅在诊断进程中临时补上该转换以追踪下游。 |
| `Join Numbers` 按低位值的有效位数左移 | 同源 Advisor 伪代码显示两个输入均为 U16。高位 1、低位 2 应得到 65538，生成的实例实参为 6。两组错误、两组对照符合该错误模式。[NI Join Numbers](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/functions/join-numbers.html) |
| `Build Array` 被生成成逐元素加法 | 同源 Advisor 在实例和 AO 累加处均显示 `viarray.build_array`。生成代码调用会用 `zip` 配对的 `_lv.add`。实例有 5 个输入字且累加数组为空时返回空数组，非空试例返回嵌套数组，接口要求一维 I32 数组。补上诊断转换后四组 AO 输出都只剩末尾标记 `2147483647`。[NI Build Array 拼接模式](https://knowledge.ni.com/KnowledgeArticleDetails?id=kA00Z0000019MORSA2&l=en-US) |

两项适配可恢复这处多态调用和同类型簇转数组节点的生成。AO 连接板输出的行为仍有上述缺口。本节只核对生成缺口和合成输入行为。下一节记录相同四组输入的 LabVIEW 实际输出及隔离生成差分。证据保留在 `output/ioexpansion-ao-mapping-20261106/`。六个源 VI 哈希未变，本轮未运行 LabVIEW 参考目标，生产 Advisor 路径保持原状。

### AO Mapping 与 LabVIEW 的 I32 输出对照

在 LabVIEW 2020 x64（20.0.1f1）中，以 ActiveX 打开精确源路径并核验空闲状态。逐组写入并回读上轮的四组单通道输入，确认字段顺序和值，再直接运行原始 VI 读取连接板的 `I32 Array Out`。每组为 18 个 I32。校准和预处理关闭，原始输入数组及校准数组均为空，`IP ID` 为 3。复核 AO、5 个物理依赖及多态包装的磁盘哈希。

| 隔离生成方式 | 完整数组一致 | 结果 |
|---|---:|---|
| 上轮输出切片基线 | 0/4 | 四组均抛出 `NumFloat32` 位重解释异常。 |
| 三条原语规则 | 0/4 | SGL 到 I32 按字节重解释，两个 U16 固定按 16 位拼接，I32 Build Array 依保存端子次序展开一维数组并追加标量。四组的字值及顺序在诊断展平后均一致，实际返回仍含五个三元子数组。 |
| 三条规则与拼接隧道修正 | 4/4 | `ZynqIP_Trans_save_I32_array.vi` 的 For Loop 628、输出隧道 1086 保存 `TunnelType=02`。lvkit 图已解析为 `CONCATENATING`，原生成仍用 `append`。按保存模式改为 `extend` 后，四组均为一维 18 字 I32，72 字逐项一致。17 个模块通过语法检查。[NI 循环输出拼接模式](https://www.ni.com/docs/es-PE/bundle/labview/page/automatically-concatenating-arrays-leaving-loops.html) |

`Flatten To JSON`（24201）单独跟踪。保留该节点并带全部四项规则严格生成，入口仍报原语待实现。通过行为对照的是连接板 I32 输出切片，生成的 JSON 指示器仍为空。零通道、多通道、校准、预处理、非空累加数组及 IOExpansion 主 VI 未纳入这四组对照。生产仍使用 Advisor。逐字差分与 LabVIEW 独立参考数组位于 `output/ioexpansion-ao-i32-parity-20261106/`。

### AO Mapping 扩展分支差分

复用上轮三条原语、循环拼接隧道、保存多态实例和同类型簇映射。lvkit 0.8.12 生成 17 个通过语法检查的模块，AO 入口与多态实例的生成文件哈希和上轮一致。用 LabVIEW 2020 x64（20.0.1f1）运行精确路径的原始 VI，经 ActiveX 逐组写入并回读实际输入。15 组包括 1 组上轮回归和 14 组新增用例，合计 409 个 I32 参考字。

| 用例 | 完整数组一致 | 实测范围 |
|---|---:|---|
| 上轮回归 | 1/1 | 18 字参考输出复现。 |
| 零通道、无映射、常规多通道 | 6/6 | 零通道含空映射和已有映射，另测已配置但无映射、三通道、补默认通道和按配置截断。 |
| 非空输入数组 | 2/2 | 零通道和双通道均保留 `[123, -456, 789]`，接着写入 IP ID 和相应输出。 |
| 预处理和校准 | 4/4 | 仅预处理、仅校准且系数齐全、仅校准且系数少一组、预处理与校准同时开启。 |
| 数值边界 | 0/2 | 两组长度及顺序相同，各差一个字。 |

- 小数上限用例的第 29 字对应第二通道 `uplimit`。AO 上限转换节点 4834 保存 SGL 输入和 U16 输出。该点输入为 `34405.875`，LabVIEW 舍入到 `34406`，生成代码 `int(value) & 65535` 截断为 `34405`。[NI 数值舍入规则](https://knowledge.ni.com/KnowledgeArticleDetails?id=kA00Z000000P82kSAC&l=en-US)
- 全宽选择器用例的第 5 字对应第一通道 `index`。两个 U16 均为 `65535` 时，Join Numbers 的 U32 输出位模式是 `0xFFFFFFFF`。LabVIEW 最终一维 I32 中为 `-1`，生成代码保留了 `4294967295`。保存连线确认 Join Numbers 到 Bundle 的端子均为 U32，下游 Cluster To Array 为一维 I32。本轮扩展差分已确认生成路径缺少 I32 转换。下节记录沿保存类型定位的具体转换端子和修复复跑。

15 组均返回等长数组，13 组完全一致，409 个位置中 407 个数值相同。本轮只测并定位新增缺口。保留 `Flatten To JSON`（24201）的严格生成仍在该原语处报错。原 LabVIEW 15 组均读到非空 JSON 指示值，长度单列，未加入 I32 对照。IOExpansion 主 VI 和更广的输入范围未验收，生产仍用 Advisor。逐字记录和独立参考输出位于 `output/ioexpansion-ao-branch-parity-20261106/`。

### AO Mapping 数值转换修复复跑

直接沿原 VI 的 BDHb 端子及 DCO 引用读取保存类型，通过 DTHP 索引切片和 VCTP 完整描述符逐跳核对。Join Numbers 的输出 3028 和 Bundle 的输入 1964 均为 U32，Bundle 输出和第一层 For Loop 输出隧道仍保留 U32 首字段。连线 2741 从外端 1866 接入 Replace Array Subset 节点 2442 的替换数据端 2450，簇的首字段在此处由 U32 变为 I32。替换结果及后续 Cluster To Array 输入的五个簇字段均为 I32。隔离生成规则在端子 2450 上将首字段的 32 位位模式转成有符号 I32，Join Numbers 输出继续按 U32 生成。[NI 强制转换端子说明](https://www.ni.com/docs/en-US/bundle/labview/page/coercion-dots.html)

SGL 到 U16 只适配 AO 上下限的两个原语 1144 实例（4574、4834）。先按保存的单精度解释输入，再舍入到最近整数，正中值取偶数，对有限结果按 U16 范围限幅。选择器和索引的整数到 U16 规则沿用原实现。非有限输入未测。[NI 数值转换说明](https://download.ni.com/support/manuals/321526a.pdf)

用上轮冻结的 15 组输入，在原始 LabVIEW 2020 x64 上重新回读确认并执行。15 组参考数组与上一轮一致。隔离生成四种对照，每种输出切片都生成 17 个通过语法检查的模块，除 AO 入口以外的生成模块哈希一致。

| 隔离生成方式 | 完整 I32 输出一致 | 差异字数 |
|---|---:|---:|
| 上轮规则基线 | 13/15 | 2 |
| 仅补 SGL 到 U16 舍入 | 14/15 | 1 |
| 仅补替换数据端 I32 转换 | 14/15 | 1 |
| 两项合并 | 15/15 | 0 |

合并后，第二通道上限变为 `34406`，全宽索引变为 `-1`，409 个 I32 逐字一致。此前通过的 13 组输出与上一轮生成值逐字相同。原始 AO、5 个物理依赖和多态包装的磁盘哈希一致。保留 `Flatten To JSON` 的严格生成仍报 24201，JSON 指示器单独记录。本轮验收限于冻结的 15 组 AO 连接板输入，IOExpansion 主 VI 未纳入，生产仍使用 Advisor。类型证据、逐字回归及实测参考保留在 `output/ioexpansion-ao-numeric-parity-20261106/`。

### IOExpansion 主 VI 的启用逻辑闭包和生成

以 `IOExpansion_Tran_2040_Trans_Main.vi` 为根按保存调用关系遍历，静态图导出 156 份框图、2757 个节点、7483 对连线端点和 426 个启用调用点。主 VI 的 5 个连接板端子、86 对连线、1 个 For Loop 和 18 个直接调用可读，主入口生成保留了全部 18 个直接调用。全范围的 23 个禁用结构按保存选帧筛选，17 个非启用调用只入备注，2 个仅经非启用帧可达的 VI 不进入逻辑闭包。静态输出仍有 364 个已接线端点的类型为空。

- 23 个启用多态调用按保存实例路径及接线槽对齐，核对包装成员资格。按实际符号所在模块修复 9 个生成文件的导入。6 个缺名连接板端子用保存槽位产生稳定的 Python 符号，原始缺名状态保留。相同源哈希的 Advisor 记录中，35 个有有效框图的样本与静态普通调用名称及次数相同，另有 3 个记录实际是错误文本。该对照只证明调用清单，控制结构和数据值需要各自验证。
- `Array_Merge.vi` 的 GUID 调用从原调用者的 VINS 目录和 LVIN 载荷取回真实 VI 实例。两个已接线槽为一维字符串数组。按保存的集合、反馈和条件输出隧道生成去重循环，5 组合成输入通过。三个 LLB 成员按原成员哈希重新解析并纳入图。传感器 VI 两个部分 Bundle 更新保留未接线的现有字段。[NI Bundle 接线规则](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/functions/bundle.html)
- `UI_Item_Update_FPGA_Model_Detail_Item.vi` 的启用调用点 `2604` 指向 `6020Trans_x64.lvlibp` 内的 `HLS_LCCore_MeterIdx_PreProcess.vi`。此前 LabVIEW 2020 x64 的 ActiveX 已确认成员路径和 VI 状态。离线复核从 PE 的 RCDATA 解出 64 个完整 LEIF 压缩流，逐个校验长度字段。由导出路径和目录将目标定位到资源清单的槽位 `1`，该槽位有 `CONP` 接口和 `VICD` 编译数据，缺少 `BDHb` 等已识别的框图资源。同包的 `Hls_trans_SPEsub_buildi32_4idx.vi` 在槽位 `69` 的清单和实际载荷中都有 `BDHb`。本次隔离分析跳过目标正文，回执保留调用点与三个接线端子作为外部边界。未执行 VI 或反编译编译代码，也未确定打包选项。证据见 `output/ioexpansion-packed-member-20261107/receipt.json`。

全图第一次冷跑 175 秒超时，缓存复用及隔离适配后最终 134.157 秒完成生成。259 个 Python 模块通过语法检查，包括类型和包装等模块。打包成员的直接调用者有 1 个硬错误，生成包仍缺对应导入。生成结果保留 16 个非 JSON 的显式运行诊断，包括定点、字符串解析、Flatten To String、Replace Substring 及额外多态解析缺口。6 处 Flatten To JSON 单独记录，仅 AO 这一处已验证只关联前面板指示器。用主包的实际依赖执行重新生成的 AO 连接板切片，原冻结 15 组与 LabVIEW 的 409 字参考仍一致。

当前可替代部分静态框图采集，尚未达到 Advisor 全量替换条件。主 VI 未执行，未验证整条 I32 输出的行为等价。生产仍使用 Advisor。验证保留在 `output/ioexpansion-main-logic-20261106/`，包含启用逻辑图、生成诊断和主入口代码预览。

### IOExpansion 启用逻辑补齐与 Advisor 对照

按固定版本重新读取同一批保存源，核对 VI、LLB 成员、嵌入 VI 和打包容器哈希。复核 23 个禁用结构，5 个省略 `activeDiag` 的结构按保存格式选择索引 0，恢复 5 个调用和 97 对局部连线端点。12 个非启用调用只留备注。启用范围含 156 份框图、2789 个节点、7580 对局部连线端点及 431 个调用点。Conditional Disable 只采用保存选帧，编译条件变更后的分支需另行核验。

- 对照 35 份精确路径和磁盘哈希一致的 Advisor 正文。配对 197 个连接板端子、904 项显式类型或维数、322 对启用接线、68 个结构、163 个帧和 36 个移位寄存器。其余 2575 对样本连线在当前 Advisor 表达中没有可直接匹配的端点。34 个 VI 的普通调用计数一致。`Mapping_Trans_Generate_Mapping_IP_Search_Source.vi` 的启用帧 `26333` 有 `33762` 和 `33877` 两个保存调用，Advisor 正文未列出。121 份框图缺少合格的双源正文。
- 364 个已接线缺型端子中，288 个通过 BDHb 的端子或共享 DCO 绑定到保存类型描述。其余推定项单列，生成时只注入确认类型。两处 LLB 前面板线端从原始 `fPTerm` 及其 DCO 引用补录。另从 9 个 CTL 前面板读取 Ring 成员和稀疏值。`Resolver_AO` 与当前控件的 `Resolver_AO|Hardware_AI` 均保存为值 4，按调用者保存标签补齐引用。
- 隔离生成 156 个 VI 模块通过 Python 语法检查，主模块可导入并保留全部 18 个直接调用。HLS 调用点 `2604` 经显式外部接口传入槽 11、接回槽 1 和 3。未配置外部实现时明确报错。多态按保存路径和接线槽绑定，两处原有 `By Name` 缺口均生成实际实例调用，另纳入修正选帧后出现的一处调用。补齐启用帧的未接线默认隧道、部分 Bundle、拼接隧道、部分字符串及定点规则。错误簇处理按生成器的异常模型保留，未对 8 个 `Clear Errors.vi` 调用逐项实测。[NI 数值字符串转换](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/functions/fract-exp-string-to-number.html) · [NI 定点转换](https://knowledge.ni.com/KnowledgeArticleDetails?id=kA03q000000x4XbCAI&l=en-US)
- 显式生成诊断和静态未定义全局符号均为零。本阶段的候选保留了 2 个 SFP 定点节点的舍入和溢出诊断，后续实测见下一节。6 处 Flatten To JSON 单列，67 个端子类型仅推定、9 个未确认。冻结 AO 连接板 I32 回归 15 组 409 字逐字一致，六处 JSON 输出在静态图均只连到连接板之外的本地端子。AO 回归用隔离回调分离 JSON 指示值。外部 HLS 仅核对回调形状，字符串、定点和 By Name 运行探针使用合成输入。主 VI 完整行为未验收，生产继续使用 Advisor。生成审计和回执位于 `output/ioexpansion-enabled-repair-20261107/`。

### IOExpansion SFP Analog Mapping 定点实机差分

在独占的 LabVIEW 2020 x64（20.0.1f1）ActiveX 会话运行保存的 SFP Analog Mapping VI。逐项回读连接板输入，另以相同切片执行前处理 VI 并读取 SGL 输出。依据保存的 Type Cast 与打包连线从完整 I32 Array Out 解码节点 `776`（Scale，有符号 `<32,4>`）与 `783`（Offset，有符号 `<32,16>`）的各 51 个 I32 字。五个闭包 VI 的磁盘哈希一致。

- 十组覆盖零通道、精确刻度、正负中点与相邻值、正负边界和溢出、DBL 转 SGL、中段切片、非空前缀及未映射通道。两节点均按 SGL 输入量化到最近刻度，中点取偶数，溢出时饱和到 I32 上下界。旧候选仅零通道通过，其余在定点规则或后续 Type Cast 处报错。
- 更新隔离候选的前处理 SGL 舍入，并在两个节点的 Type Cast 输出直接生成有符号 I32 位字。10 组完整 I32 数组共 510 字逐字一致。冻结 AO 回归 15 组共 409 字一致。候选所有 Python 文件通过语法检查，主模块可导入。HLS 保留外部接口。
- LabVIEW 的 10 组 JSON 指示值单独记录长度和哈希，Python 的 I32 对照使用隔离回调。该轮覆盖有限 SGL、SFP 选择器 0 和空 AI 校准输入。选择器 2 和非空 AI 校准见下一节。NaN、无穷和主 VI 完整行为尚未验收。生产使用 Advisor。实测参考和逐字差分位于 `output/ioexpansion-sfp-fxp-parity-20261107/`。[NI 定点转换函数](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/functions/to-fixed-point.html)

### IOExpansion SFP 选择器 2 与 AI 校准

在独占 LabVIEW 2020 x64 会话执行原始 SFP VI，逐项回读连接板和非空 AI 校准簇，并另跑前处理 VI。10 组样本包括全选择器 2、0 和 2 混用、校准索引重排及重复、定点中点和溢出、切片和非空 I32 前缀，以及越界和空表。40 个已映射通道包含 24 个有效校准、11 个选择器 0 直通和 5 个校准默认值，前处理的 80 个 SGL 值按位一致。

旧候选 8 组通过。其余两组的差异来自 `IP_I32_Trans_AI_Scale_and_Offset_Update.vi` 的 `Index Array` 节点 `406`。LabVIEW 在空表、负索引和超出长度时返回两个字段为 0.0 的 DBL 簇。旧生成使用 `None`，选择器 2 读取簇字段时报错。修正按保存元素类型生成 `(0.0, 0.0)`，沿用原校准公式和前处理量化。[NI Index Array 默认值](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/functions/index-array.html)

新候选 10 组完整 I32 Array Out 共 411 字逐字一致。冻结的 SFP 定点 10 组 510 字和 AO 15 组 409 字复跑均一致。仅调整隔离候选中的校准子 VI 模块。HLS 外部接口按字节复核，10 组 LabVIEW JSON 指示值的长度与哈希单独记录。验收范围是有限数值及选择器 0、2，主 VI 完整行为尚未验收。生产继续使用 Advisor。实测参考和差分位于 `output/ioexpansion-sfp-calibration-parity-20261107/`。

### IOExpansion 协议 I32 差分与首次替换判定

使用 lvkit 0.8.12、pylabview 0.1.2 和独占 LabVIEW 2020 x64（20.0.1f1）会话。按保存连接板清点 156 份启用框图，14 个入口有 `I32 Array Out` 或 `I32 raw data out` 协议输出，包括主 VI。其余 142 个 VI 不适用此项协议差分，其中 6 个有其他 I32 数组输出。Diagram Disable Structure 的未启用帧只留备注。

- 13 个子 VI 的 39 组实测覆盖可适用的零通道、多通道及非空 I32 前缀，共 787 字。旧候选 37 组匹配。Sensors 的 `Join Numbers` 到 I32 簇接线保留位模式，并按三个 I32 字段生成越界索引默认簇。修补后 39 组均逐字一致。AO 和两批 SFP 的 35 组冻结参考共 1330 字复跑一致。
- `Mapping_Trans_Encoder_Init.vi` 的两个非空 Encoder Info 定点簇用例遇到 ActiveX/RPC 失败。三组已通过的 Encoder 用例使用空 Encoder Info，覆盖零通道、多通道及非空 I32 前缀。定点簇有效载荷仍缺实机对照。
- LabVIEW 主 VI 在两组合成工程输入上分别返回 53 和 173 个完整 I32 字。主 VI 无外接 I32 前缀端子。候选先在 `Common_Generate_IP_Other_Source.vi` 缺少未接线的 `targetAbility` 保存默认值，后遇 I32 算术位移生成浮点数。将 lvkit 读出的 UID 5530 默认值与 LabVIEW 回读核对，并补 I32 位移及 AO 设置的 DBL 簇索引默认值后，两组均推进至 `check_encoder_mapping`。该处的 `Constant.vi` 返回字符串，调用方需要读取簇的 `target` 字段，两组均未生成可比较数组。[NI Scale By Power Of 2](https://www.ni.com/docs/en-US/bundle/labview-api-ref/page/functions/scale-by-power-of-2.html)
- HLS 保留外部接口，两组候选执行均未到达该接口。6 处 Flatten To JSON 单列，I32 对照中的回调不验证 JSON 文本行为。此前 35 份同源 Advisor 正文配对了 322 对启用接线和 68 个结构。余下 121 份框图缺少合格双源正文，另有 67 个局部端子类型仅推定、9 个未确认。
- 该阶段替换判定为不通过。接口清点、实机参考和修补前差分保存在 `output/ioexpansion-all-i32-parity-20261107/`。主 VI 后续修补和复跑见下一节。

### IOExpansion 主 VI 完整数组复跑

在隔离候选中重新解码 `Constant.vi` 的节点 `617` 和类型描述 `116`，用 13 个保存字段生成具名簇。随后按保存的连接板顺序、端子类型与实机默认值修补簇传递、未接线默认、越界索引、多输出 Index Array 和逐元素数值转换。14 个 UI Bundle By Name 节点的 39 个写入按保存字段路径落到各自分组。更新 40 个候选模块。

- 用 LabVIEW 2020 x64（20.0.1f1）重新执行两个已冻结输入，逐槽回读一致，输出与此前参考一致。零通道 53 字，多通道 173 字，候选两组均全数组逐字匹配。13 个协议 I32 输出子 VI 的 39 组 787 字及 AO/SFP 的 35 组 1330 字冻结参考无回归。包内 167 个 Python 文件通过语法检查，主模块可导入。
- 两组候选各执行一次真实的 `6020Trans_x64.lvlibp` 外部 HLS 成员。调用时验证候选槽 11 的 `System Info` 与 LabVIEW 原生值逐字段相同，两组均为同一默认输入。槽 1 的 `Ameter idx` 和槽 3 的 `Vmeter idx` 都为空。候选不配置外部实现时仍报告调用点 `2604`。非空 HLS 的后续实测见下一节。
- Flatten To JSON 分开采集。每组读取原主 VI 返回后 5 个子 VI 的本地 JSON 指示值长度和哈希。候选每组记录 8 次回调的输入长度并返回空文本，数组差分不包含 JSON 字符串等价。Encoder 非空定点簇仍缺 LabVIEW 参考。
- 本次证据覆盖保存启用逻辑上的两个合成工程输入。生产替换还需验证现有消费者的输出合同、工程与内存上下文、失败诊断、其他输入及跨版本范围。完整数组、HLS 和 JSON 回执位于 `output/ioexpansion-main-i32-parity-20261107/`。

### IOExpansion 非空 HLS 索引实机差分

保存接线表明主 VI 只向 `UI_Item_Generate_All_Item.vi` 传入 `Project Data` 和 `target Info`。后者的未接线槽 8 `TA_Analyzed_Data` 经 `Trans_SyS.vi` 到打包 HLS 的槽 11。夹具在隔离镜像中只修改 UI 子 VI 的 `TM80` 和 `DFDS`，对应类型表索引 185。主 VI、框图、编译块和真实打包 HLS 均保留原字节。LabVIEW 回读确认镜像调用路径和 TA 默认值。候选在同一调用边界注入相同数据。

- 两个夹具含非空 `Matrix II`。清空 `S` 的夹具中，槽 1 `Ameter idx` 为 `[[0,0],[0,1],[0,2]]`，槽 3 `Vmeter idx` 为 `[[0,0],[0,1]]`。保留 `S` 并调整 `Systems.Number` 的夹具中，槽 1 相同，槽 3 为 `[[1,0]]`。分别比对原主 VI 调用后的值、原生连接板直接返回值和候选执行真实 HLS 后的值。在该矩阵夹具的单字段探查中，清空 `Matrix II` 后两槽均为空。
- 两个夹具分别以原零通道和多通道输入运行，共四组 452 字逐字一致。这四组完整数组也分别等于对应的旧默认 TA 参考，因此 I32 等价与 HLS 索引等价分别取证。
- 隔离候选仅修补 `Trans_SyS.vi` 模块。非空 `Systems` 元素保留具名簇和位置字段顺序，空序列化 Variant 按原生回读生成空值。包内 167 个 Python 文件通过语法检查。13 个子 VI 的 39 组 787 字及 AO/SFP 的 35 组 1330 字冻结参考通过复跑。非空序列化 Variant 的后续实测见下一节。
- Flatten To JSON 单列本地指示值长度和哈希，候选仅记录回调输入。生产继续使用 Advisor。两个可重放的 UI 夹具、完整数组及 JSON 回执位于 `output/ioexpansion-hls-nonempty-20261107/`。

### IOExpansion 非空序列化 Variant 实机差分

在 LabVIEW 2020 x64（20.0.1f1）用同源 `Sys_TopoInfo_Trans.vi` 原生生成两套夹具。序列化 VI 与主 VI 所调用 UI 子 VI 的隔离副本只替换 `TM80` 和 `DFDS`。从 LabVIEW 的二维 U8 SAFEARRAY 按维读取 `CBridges`，并把原生结果通过连接板直接传给原始 `Trans_SyS.vi`，读取 Automation 类型和值。框图、编译块和实际打包 HLS 保持原字节。[NI Variant 扁平数据格式](https://knowledge.ni.com/KnowledgeArticleDetails?id=kA03q000000YGQrCAO&l=en-US)

- 两个夹具分别让 `Systems[0].Variant` 携带 I32 和一维 I32 数组。`CBridges` 各有两行，交叉放置标量和数组，覆盖 I32 最小值、最大值、负数、零和 58 字节的短行填充。候选与原生解包的 6 个 Variant 的类型和值一致，完整 `System Info` 逐字段一致。
- 旧候选在非空载荷触发 `LVVariant` 未实现。隔离候选给 `Trans_SyS` 接入有界解包，保留保存描述符和剩余字节。当时的验收范围为版本 `0x20008000`、无属性的原生 I32 和一维 I32 数组。嵌套簇验收见下一节。对截断、其他版本、其他描述符、二维数组和非零属性有明确诊断。
- 两个夹具各测零通道与多通道。原主 VI 回读、显式连接板调用与候选调用真实打包 HLS 三方一致。槽 1 都为 `[[0,0],[0,1],[0,2]]`，槽 3 分别为 `[[0,0],[0,1]]` 和 `[[1,0]]`。四组完整 I32 数组共 452 字逐字一致，分别等于对应的旧默认 TA 参考，HLS 索引独立验收。
- 39 组子 VI 和 35 组 AO/SFP 冻结参考无回归，前轮四组无 Variant 载荷的主 VI 另用已记录的 HLS 输入及返回回归。168 个候选 Python 文件通过语法检查。Flatten To JSON 单列，生产继续使用 Advisor。可重放 VI、原生序列化字节和差分位于 `output/ioexpansion-variant-20261107/`。

### IOExpansion 嵌套拓扑簇 Variant 实机差分

从同源 `Sys_TopoInfo_Trans.vi` 保存的 VCTP 复用类型 99 的 `System Info` 子簇和类型 147 的电流计簇。两套夹具交换簇在 `Systems[0].Variant` 与 `CBridges` 中的位置，另一行保留 I32 标量。原生序列化和主 VI 的 UI 子 VI 只在隔离副本的 `TM80` 与 `DFDS` 注入夹具。五个原 VI 和打包 HLS 哈希均一致。

- `System Info` 簇保留 `FirstIndex`、`Index 2`、`Is info`、`Info`、`Init`、`Number`、`Variant` 七个字段。`Info` 是 `Switch_Info_Collection` 簇数组，元素含 I32[]、I16[]、I32[] 和 U8。覆盖两行不同长度的子数组、空数组、I16 极值和非空 U8 字节字段。电流计簇的两行覆盖 I16、U8 和 Boolean，原生返回含 True 和 False。
- 旧候选在簇描述符 `0x50` 处报未实现。隔离候选仅更新 `candidate/variant_support.py`，沿原生描述符索引恢复具名字段、typedef、簇及嵌套一维数组，保留描述符和 CBridges 行填充。用原生 Trans_SyS 的 Automation 类型和值核对 6 个载荷，以 VCTP 核对字段名和顺序。独立解包和主 VI 传到 HLS 的完整 System Info 均一致。
- 使用真实 `6020Trans_x64.lvlibp`。主 VI 回读、HLS 显式连接板调用及候选外部调用三方一致。该轮候选回调先逐字段比对计算出的输入，再复用 LabVIEW 保留的原生输入运行打包 HLS。直接封装候选载荷的验证见下一节。槽 1 两套均为 `[[0,0],[0,1],[0,2]]`，槽 3 随外层拓扑选择器分别为 `[[0,0],[0,1]]` 和 `[[1,0]]`。每套零通道和多通道分别输出 53 和 173 字，四组共 452 字逐字一致。数组也等于各自未注入簇型载荷的旧参考，解包和 HLS 输入另作独立核对。
- 39 组子 VI、35 组 AO/SFP、前两轮共 8 组主 VI 冻结参考以及 6 个旧标量和数组载荷通过回归。2 组子 VI 缺原生参考。168 个候选 Python 文件通过语法检查，8 个异常用例验证了截断、越界、循环引用及不支持格式。
- 验收限于合成外层拓扑和 LabVIEW 2020 无属性样本。带属性的 Variant、其他描述符和版本、非空 Encoder 定点簇及生产消费合同仍待验。Flatten To JSON 独立记录，生产仍使用 Advisor。两套 VI 夹具和机器可读回执位于 `output/ioexpansion-cluster-variant-20261107/`。

### IOExpansion 候选 Automation 参数直接调用打包 HLS

沿用上轮两套 LabVIEW 夹具及冻结参考。隔离候选只新增 `candidate/hls_automation.py`。以调用槽保存类型和候选 NativeVariant 描述符为依据，重建完整 System Info 的 Automation VARIANT 与 SAFEARRAY。独立比较新载荷与原生回读的类型标记、数组维度、边界、嵌套字段位置和值，浮点按位比对。候选生成的载荷直接绑定 `VI.Call` 的 System Info 端子。原生回读用作独立参考。

- 零通道和多通道各测两套。槽 1 均为 `[[0,0],[0,1],[0,2]]`，槽 3 分别为 `[[0,0],[0,1]]` 和 `[[1,0]]`。四组完整 I32 数组共 452 字与原主 VI 逐字一致，LabVIEW 实测参考也与上轮一致。
- 两个交叉对照在同一打包 VI 引用上先传另一套候选载荷，再传本套载荷。槽 3 随入参切换，槽 1 一致。由此验证 HLS 读取了直接传入的载荷。
- 5 项适配器边界读回覆盖两个非方阵、空二维数组、内含零字符的 BSTR 和空 Variant。5 项拒绝验证覆盖不规则矩阵、三维数组、I16 越界、非 Boolean 值和缺少原生 Variant 描述符。169 个候选 Python 文件通过语法检查，新增模块以外的包内成员逐字节一致。五个源 VI 和打包容器哈希一致。
- 验证范围为 Windows x64、当前 pywin32 COM 绑定与 LabVIEW 2020 的两套样本。Automation 簇按位置传值，字段标签和 typedef 标识保留在候选描述符中。Flatten To JSON 独立记录，生产仍使用 Advisor。Automation 参数与 HLS 差分回执位于 `output/ioexpansion-hls-automation-20261107/`，原生夹具复用上轮包。

### IOExpansion Advisor 提取与消费合同实测

按既有同源对照锁定 35 个成功样本，同一磁盘路径和哈希分别通过 `LvTransAgent.extract` 的真实 LabVIEW 2020 Advisor 和固定版本 lvkit 重新读取。离线候选使用同哈希的保存帧与端子证据，沿原始前面板堆补回 3 个 typedef 控件，修正 15 个 PTH0 绝对链接，复核 2879 对启用接线。其输出为现有 `ConversionResult` 兼容字段和带完整保存证据的旁路材料。

- 对已合格连接板样式投影 197 个端子。修正样式 4833、4834 的 4 个原型槽位顺序，以及数字和标点的旧式端子别名。Advisor 可解析的 32 份原型，名称、方向和顺序全部对应，双方已识别的同名顶层类型无冲突。候选对重复端子名按物理槽区分。Advisor 原文中的一份 NUL 字符和两份重名原型各造成一次下游解析失败。
- 将两条链的结果分别注入独立 broker，运行未修改的 `inspect_vi`、`read_vi_section`、`inspect_vi_batch`、递归协调器和 SubVI 解析器。实际工具响应通过 schema 检查，主 VI 正文分页重组一致。两条链均提取 35 份，候选 35 份、Advisor 32 份通过下游解析。批量仍各有 3 份和 6 份标记降级。桌面默认树保留 32 个 VI 的提取上限，另用较大上限对照两条链。
- 主 VI 的 14 个直接子 VI 路径及解析接口一致。展开树 Advisor 33 个节点、43 条边，候选 36 个节点、48 条边，共享 40 条边。部分差异来自 Advisor 枚举的多态候选与保存链接确定的启用实例，另有 Advisor 原型解析失败使分支停止。样本外节点仅保留路径或跳过状态。
- 对缺失路径和自建损坏 VI 的实测分别核对 `VI_NOT_FOUND`、`LV_STATE_PROBE_FAILED` 及终止和会话健康标记。旧真实 COM 超时与阻塞回执回放时，后续读取正确短路为 `LV_SESSION_UNHEALTHY`。离线适配保留自身阶段和来源，单列 `need_pic` 不支持、源哈希变化和读取前取消。
- 只读投影的主 VI AST 为 108 个操作，Advisor 正文为 435 个。保存图节点、接线和结构证据仍可查阅。该轮只验证只读消费，主 VI 的保存图 IR 转换见下一节。生产转换、内存中的工程版本及离线 worker 期限仍待验。Flatten To JSON 独立记录，生产继续使用 Advisor。隔离包和回执位于 `output/ioexpansion-advisor-contract-20261107/`。

### IOExpansion 主 VI 保存图 IR 与 Python 实机差分

复用上轮 35 个同源样本的 Advisor 原文与 lvkit 保存图，逐一重建正式 `IrModule`，比对原语、调用、接线和结构记录。Advisor 正文的正式数据流状态为 32 份不支持、2 份未验证，另 1 份因 NUL 未构建。只读投影的 35 份均无法用正式数据流降级。主 VI 在给双方提供同一组 35 份声明签名后仍报不支持，签名范围按样本限定。

- 主 VI 从保存图直接构造可往返序列化的隔离 IR。18 个调用均按输出端子 UID 与 Advisor 对齐，对应 14 个目标。86 对保存接线全部用于发射，其中 66 对可由同源 Advisor 的调用槽、端子别名和运算表达式直接核对。剩余 20 对依据保存图。复用上轮已验证的子 VI Python 模块。
- 补入 5 个按名拆簇、2 个按位置拆簇、2 个 Index Array 的缺省索引和簇默认值，以及 I32 Multiply。15 个保存常量逐项核对。14 个一致，`Sys Info.dt` 的保存 SGL 为约 `1e-7`，Advisor 正文打印为 `0.000000`。隔离 IR 按保存字节解码。
- For Loop 按保存自动索引隧道和迭代计数运行，三个普通输入隧道透传。I32 移位寄存器从 Encoder 输出初始化，SFP 每轮写回，末轮输出接到 DI。候选四轮 IP ID 为 48、49、50、51。多通道起始索引为 0、2、4、6。LabVIEW 末轮 SFP 的输入、输出及 DI 的输入逐字一致。另以候选空自动索引控制验证零迭代传递初值。
- 两套夹具各复跑零通道和多通道，真实打包 HLS 槽 1、槽 3 一致，四组 I32 数组共 452 字逐字一致。39 组子 VI、35 组 AO/SFP 冻结参考和 185 项定向 pytest 通过，另有 2 组子 VI 缺原生参考。170 个候选 Python 模块通过语法检查。
- 本轮重新发射主 VI 的 Python 入口。当轮其余 34 个样本完成双源 IR 差分。子 VI 保存图发射见下一节，生产转换后端和 C 仍待验收。Flatten To JSON 的实机观察单列，候选回调仍返回空字符串。候选与回执位于 `output/ioexpansion-conversion-ir-20261107/`。

### IOExpansion 子 VI 保存图 IR 与 Mapping 主链复跑

同一批 34 个子 VI 加 SFP Analog Mapping 和 CaseInput 编码两个闭包依赖，按保存路径复读并绑定调用。隔离适配前，34 个样本中 25 个可发射，8 个报告缺口，1 个报错。补齐后 36 个模块均生成并编译，优化后的 Python AST 往返生成与候选包逐文件一致。34 个样本的启用图包含 1182 个节点和 2811 对连线，17 个端子的保存类型仍为空。静态核对了 74 处发射调用的参数名。

- AO 和 Sensors 的 Join Numbers 按槽 2 为高字、槽 1 为低字发射。Sensors 的越界 Index Array 采用保存的簇默认值。SFP 校准进入定点转换前按保存类型收窄为 SGL。主链另按连接板槽恢复无标签参数名，补齐 CPU IO 和 Mapping Search 的簇字段表示、Machine Mapping 多输出 Index Array 的连续行语义。
- Mapping Search 两处结构省略 activeDiag，对照保存堆和新读图确认第 0 帧启用。修正旧证据后补回 4 个节点、18 对连线及 2 个调用。其余非启用帧单列备注，并核对对应节点与调用未进入发射。
- LabVIEW 2020 x64 重跑 39 组连接板输入，787 个完整 I32 字逐字一致。其中 34 个样本内的 11 个 VI 占 33 组、672 字，两个补充依赖占 6 组、115 字。AO/SFP 另有 35 组冻结边界用例通过。历史两组非空 Encoder 失败输入保留失败诊断。
- 两套嵌套簇 Variant 各跑零通道与多通道，共四组、452 字全部一致。四组均将候选生成的 System Info 传给真实打包 HLS，槽 1、槽 3 的数组与 LabVIEW 一致。SFP 循环最后一轮和 DI 输入边界也一致。29 个子 VI 在主链进入，其中 11 个另有直接 I32 实测。其余 5 个完成发射和编译，本轮用例未进入。
- 证据、候选包和逐字比较保留在 `output/ioexpansion-subvi-ir-20261107/`。Flatten To JSON 单独保留 LabVIEW 指示器摘要，候选回调返回空字符串。实测支持该范围的离线 Python 转换可行性，生产 Advisor 替换仍待生产后端、非 I32 输出及更广分支覆盖验证。

### 交接与生产替换边界

| 验收项 | 已有证据 | 尚缺证据 |
|---|---|---|
| 保存图和调用树 | 156 份启用框图的静态闭包。35 个同源样本用于 Advisor 对照，主 VI 直接子 VI 路径一致；覆盖连接板、调用槽和 Diagram Disable 启用帧 | 同源范围外的动态或未绑定调用，深层调用树差异，未确认类型，以及未保存的工程内存状态 |
| 现有消费端 | 样本内验证了正文、分页、只读 IR、诊断及停派语义。候选输出可供现有只读消费者使用 | 生产提取/转换装配、真实离线 worker 的时限与取消、更多输入的失败行为及图像合同 |
| Python 与 I32 行为 | 主 VI 和同批 34 个子 VI 从保存图发射，另发射两个闭包依赖。LabVIEW 子 VI 实测 39 组、787 字，AO/SFP 冻结回归 35 组，主 VI 四组 452 字。主链进入 29 个样本子 VI | 其余 5 个子 VI 的行为、未触发分支、非 I32 输出、两组失败的非空 Encoder 输入，以及 C 生成、编译与等价 |
| Variant 与 HLS | LabVIEW 2020 的标量、数组、嵌套簇和两套拓扑有实测。四组主 VI 通过真实打包 HLS 的槽 1、槽 3 检查 | 更广的拓扑、Variant 描述符、属性和版本。当前打包 HLS 作为外部调用。Flatten To JSON 单列，候选只用占位回调 |

本机保留最新发射包、用于对照的主 VI 基线包、独立的只读消费候选、IR、逐字差分和原生夹具。9 个已被替代的 Python 中间包已清理，原路径、SHA256、包清单和对应回执登记在 `output/remote-handoff-20261108/superseded-candidates.json`。这些生成物和实测材料位于 Git 忽略目录。仓库以源码、长期测试、正式入包 Web 资产和文档交接。生产 Advisor 链继续运行，打包 HLS 和未保存工程状态仍按原各自边界处理。

## PoC、成本与验收

以下为工程估算，不是实测或交期承诺。假设一位熟悉 LabVIEW Scripting 与 Python 的工程师、固定 LabVIEW 2020 x64、拥有可查看框图的真实样本，并只支持上述首版范围；各阶段投入为增量，完整复杂项目覆盖不包含在内。

| 阶段 | 估算投入 | 交付与决策点 |
|---|---|---|
| P0：真实采集 PoC | 5–10 人日 | 5–8 个可人工核对 VI，输出接口、节点/端子/连线及至少一种嵌套结构；验证必要 API、源不保存和实际释放 |
| P1：首版子集与兼容消费者 | 15–30 人日 | 20–30 个真实小样本覆盖首版类别与失败边界；JSON、兼容文本、生产装配及长期回归；决定是否扩大范围 |
| P2：代表性工程与稳定性 | 20–40 人日 | 分批对照真实项目，核对身份/递归/缓存/取消/阻塞/输出生命周期，并记录性能及缺失率 |
| lvkit 离线路线 | IOExpansion 已做递归与连接板对齐，35 份 Advisor 正文取得差分，13 个 I32 输出子 VI 与主 VI 的多类 Variant 夹具通过实机对照，候选嵌套簇通过 Automation 直接调用打包 HLS | 只读消费合同已跑通样本，主 VI 和 34 个子 VI 已从保存图 IR 发射 Python。29 个子 VI 经主链进入，生产后端及运行时工程合同待验 |

P0 不追求生成可运行 C。先证明数据可以完整取得，再验证分析文本和转换；不要在数据源不完整时用模型猜测掩盖缺失。

验收应分开记录：

- **真实采集**：样本确为可打开的 VI，不能把命名为 .vi 的占位文件或静态 JSON 当实测；记录版本、工程上下文、读取模式及源身份。
- **结构完整性**：支持样本的对象/连接板/端子/分叉/帧/隧道全部对应人工标注与独立 Scripting 观察；规范化处理 ID、排序、路径，不逐字符比较伪代码。
- **语义覆盖**：逐类列出已实现与不支持项。遇未知节点、缺端点或缺类型不得静默生成完整转换结果。
- **来源与失败**：同名不同目录、加载失败、缺依赖、未保存内存修改、取消、超时、弹窗、迟到结果和 owner 释放分别验收；路径不符阻断，原件哈希不变不冒充内存快照证明。
- **输出质量**：Advisor 只作对照来源之一；人工预期及节点专门样本用于发现双方共同遗漏。现有比较脚本仅提供部分事实比对。
- **转换与性能**：分析可用、代码生成、编译成功、运行成功与行为等价分别记录；纯确定性样本另做输入输出及数值边界验证。时延/失败率在同版本、同工程与冷/热状态下比较，不提前宣称收益。

## 本轮验证状态

已完成 IOExpansion 保存启用图的离线读取、连接板槽跨 VI 对齐、35 份同源 Advisor 结构差分及 13 个协议 I32 输出子 VI 的样本级行为对照。主 VI 的两套嵌套簇 Variant 夹具覆盖四组合成输入，共 452 个 I32 字逐字一致。Trans_SyS 解包和候选 Automation 参数的类型和值均已核对，真实 HLS 槽 1、槽 3 通过直接调用及交叉对照。此前两套标量和数组 Variant 夹具也通过实机差分。只读消费合同已在 35 个同源样本上复跑。同批正式 IR 已审计。主 VI 与 34 个子 VI 已完成保存图 IR 到 Python 的隔离发射，主链四组及可直测的子 VI 完整 I32 输出逐字一致。非 I32 输出、尚未进入的分支、生产转换后端、内存同版及 C 编译和行为等价仍待验证。首轮机器可读回执位于 `output/lvkit-poc-20261106/receipt.json`。文档与验证记录见[项目更新文档](../项目更新文档.md)，实施待办见[现状计划](架构优化阶段总结与剩余工作.md)。
