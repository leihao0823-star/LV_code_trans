# VI2Python 逆向实现可行性评估

适用：lv-trans 0.3.0，2026-10-18 工作树。状态：proposed（评估稿，不是实施承诺）。
证据来自本仓库对 LabVIEW 2020 安装目录 `vi.lib/VIRobotics` 的只读分析与
`mock/` 下的离线替身；未执行真实 VI 转换。

## 结论摘要

| 路线 | 做法 | 难度 | 可行性 | 等价性 |
|---|---|---|---|---|
| A | 复刻“VI Server 驱动”的解析器（在 LabVIEW 内读对象图） | 中 | 高 | 可对照真实输出 |
| B | 纯离线解析 `.vi` 文件格式（RSRC + zlib + 框图堆） | 高 | 有条件 | 难自证 |
| C | 复用现有 `vi_advisor` / `LVGraph SDK` 输出 | 低 | 高（需 LabVIEW） | 取决于工具 |

**建议**：先走 C（现有资产），要用离线方案时把 B 收敛为“结构级解析 + 差分验证”，
不建议直接以复刻 B 全量类型为目标。

## 一、事实基础

### 1.1 真实 VI2Python 的工作方式（已确认）

- 它是 LabVIEW 内的 VI 集合（222 个 `.vi`），不是独立程序。
- 解析依赖 VI Server / VI Scripting：读取 `Diagram.AllObjs[]`、`Wires[]`、
  `Terms[]`、`Terminal.UID`、`OwningVI`、`ConPane`、`Frames[]`、`Tunnels[]`
  等运行时属性；**不读取 `.vi` 文件布局**。
- 按类名分发：`listdiagramobjects.vi` 内 59 个类名 → 54 个
  `VI2Python_<Class>.vi` 处理器。
- 输出是 `viscriptpy` 风格伪代码：`VI=vi.VI(...)`、`main_diagram.addCaseStructure(...)`，
  并混有 `def` / `global` / `import numpy as np` / `struct.pack` 片段。
- 入口有许可门禁：产品名 `vi_advisor`；失败报
  `VIRobotics's toolkit "vi_advisor" has no license!`。

### 1.2 离线解析的已知障碍（已确认）

- `.vi` 是 RSRC 容器；VIRobotics 的 VI 全部**密码保护**，LabVIEW 拒绝
  `ExportVIStrings` / VI Scripting 读取（`Hex 0x410`）。
- 资源表之后的 `VCTP` 块内含多个 zlib 流，可解压（`rsrc_tool.py` /
  `vi_unpack.py` 已实现），解出前面板、框图堆与类型信息。
- 但框图堆是 LabVIEW 私有二进制堆（节点/连线/端子/类型编码），不是文档化格式；
  本仓库只做了 zlib 层与字符串级恢复，**没有**节点图解码器。
- `listdiagramobjects.vi` 的 59 个 ASCII 类名来自一个无法判型的资源段；
  在 LabVIEW 2020 中其余 `wx64` 代码段是加密/压缩后的机器码，不能直接
  反编译成等价源码，因此类名语义只能交叉验证到“字符串存在”这一层。

### 1.3 项目现有能力（已确认）

- [LVGraph schema](../../lv_trans/extraction/validation.py)：19 个必需顶层字段，
  含 `diagrams/nodes/terminals/wires/structures/frames/tunnels/shift_registers/subvis/types`。
- [LVGraph provider](../../lv_trans/extraction/lvgraph_provider.py)：只消费
  `Get VI Graph JSON.vi` 的输出，transport-neutral。
- [Advisor provider](../../lv_trans/extraction/advisor_provider.py) +
  [client](../../lv_trans/bridge/client.py)：`get_subvi_info` → `get_labview_vi_content`。
- [PseudocodeParser](../../lv_trans/parser/pseudocode_parser.py)：能消费
  `viscriptpy` 伪代码（Case/For/While/Sequence/控制与指示器/连接器）。
- `lv_trans/lvgraph_sdk/Get_VI_Graph_JSON.vi`：本体是 **i386** 代码段且无
  可读 JSON 键字符串，`Public_VIs` 为空；实际图 schema 由项目侧定义。

### 1.4 本次新增的离线替身（mock 侧）

`mock/mock_vi2python.py` 渲染的伪代码已能通过 `PseudocodeParser` 解析出
`CASE` / `FOR_LOOP` / `SCAFFOLD`，说明**输出契约侧**的逆向成本已被压低；
缺口集中在“如何得到对象图”和“每个类的生成规则”。

## 二、路线评估

### 路线 A：复刻 VI Server 解析器

- **做法**：在 LabVIEW 内（VI 或 COM）遍历 `AllObjs[]`、`Wires[]`，按类名建
  中间结构，再输出项目自有的图或伪代码。
- **难点**：
  - 54 个处理器的逐类规则（Case 帧/选择器/隧道、Loop 计数与移位寄存器、
    SubVI 连接板映射、CLFN 原型、Variant/簇展开）只能靠真实 VI 的输出反推。
  - 多态 VI、重入/克隆、Express VI、XControl 的边界（项目已有
    `PolymorphicViError` 先例）。
- **成本**：骨架 5–15 人日；每类处理器 0.5–2 人日，全量约 30–80 人日；
  要覆盖项目已有 schema 的 19 类实体，建议先做 10 个高频类（Case/Loop/
  Sequence/SubVI/常量/运算/Array/Cluster/Variant/Wire）。
- **可行性**：高。能用真实 VI 做 ground truth，可逐类验收。

### 路线 B：离线解析 `.vi`

- **做法**：RSRC → zlib → 框图堆 → 节点/连线/类型模型。
- **已可做**：容器定位、资源枚举、zlib 解压、字符串与常量恢复。
- **难点**：
  1. 框图堆是未文档化的类型化堆，节点记录、端子表、连线表、类型描述符都要
     逐字段猜解；
  2. 密码保护不阻止解压，但阻止用 LabVIEW 生成“同一 VI 的权威图”做差分；
  3. 跨 LabVIEW 版本（2017–2024）编码差异；
  4. 无权威 oracle 时，任何“看起来正确”的解码都无法自证等价。
- **成本**：单版本“结构级”可读（节点/连线/子VI 引用）约 3–6 人月；
  与真实转换等价需持续差分，不建议作为首版目标。
- **可行性**：有条件。若只要求**结构级**（不含类型/表达式语义），可作为
  LabVIEW 不可用时的降级源；若要求与真实 VI2Python 等价，成本会向“重写
  LabVIEW”方向增长。

### 路线 C：复用现有资产

- `get_labview_vi_content.vi` 返回的是**给 LLM 的伪代码 + 可选框图截图**，
  不是结构化对象图；`get_subvi_info.vi` 返回连接板信息与图片。
- 优点：无需逆向 VI2Python 本体；缺点：输出是文本/图片，需再做结构化，
  且依赖 LabVIEW 与许可。
- **成本**：接线 2–5 人日；结构化质量取决于伪代码稳定性。

## 三、风险与未知项

| 风险 | 影响 | 现有证据 |
|---|---|---|
| 54 个处理器规则未见源码 | 只能黑盒反推 | 仅类名/属性名/字符串片段 |
| VI 密码保护 | 不能直接读 VI2Python 本体 | `Hex 0x410` 实测 |
| `wx64` 代码段不可读 | 不能反编译生成逻辑 | 解压流实测 |
| `viscriptpy` 未随包分发 | 输出只能按观察到的形态定义 | 磁盘未找到 |
| 版本差异 | 2017/2019/2020 安装并存 | 本机存在多版本目录 |
| 许可门禁 | 真实工具需 `vi_advisor` 许可 | 入口字符串 + 注册表观察 |

## 四、建议实施顺序

1. **P0（1–2 周）**：用 `vi_advisor` 产出的伪代码建立 20–30 个真实 VI 的
   黄金集；用 `mock/mock_vi2python.py` 覆盖离线回归；把伪代码→图的结构化
   缺口列成清单。
2. **P1（3–6 周）**：路线 A，先实现 10 个高频类的解析与生成，逐类与黄金集
   差分；保持 `UNSUPPORTED` 诚实降级。
3. **P2（按需）**：若必须离线，先做路线 B 的“结构级”子集，
   用 P0 黄金集做差分，禁止在没有 oracle 的情况下宣称等价。

## 五、总体判断

- **复刻“解析 → 生成”流程本身是可行的**：项目的 parser、schema、provider
  已经提供了消费端；本次 mock 证明了输出契约可以离线复现。
- **难点不在流程，而在 54 个类的语义规则**：这部分只能靠真实 VI 的黑盒
  差分，无法从现有安装稳定推出。
- **纯离线解析 `.vi` 不是首版应选路线**：容器与 zlib 已通，但框图堆解码
  与等价性证明的成本远高于收益。
