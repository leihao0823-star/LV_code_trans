# LabVIEW VI 代码转换工具 —— 落地实施指南（整合版）

**Version:** v1.0（整合）
**整合来源：**

| 源文档 | 在本指南中的位置 |
|--------|----------------|
| 《VI代码转换架构.md》 | 第1章 系统架构、第6章 SDK演进、第9章 路线图 |
| 《VI转Python_完整实现指南_终版.md》 | 第1章 五层管线、第3章 数据结构（代码级实现以终版为准） |
| 《VI转Python_分阶段实现指南.md》 | 第4章 阶段1流程、第5章 阶段2流程 |
| 《工具调用详细说明.md》 | 第2章 工具层规范、第7章 验证与错误修复 |
| 《AI工具调用完整指导文档.md》 | 第2章 工具Schema、第8章 AI决策与交互 |

本指南是**唯一的执行入口文档**：读完本指南即可按步骤落地；需要具体某层的完整源代码实现时，跳转《终版》对应部分（第三~八部分含 Parser / Semantic / IRBuilder / CodeGen 全部代码）。

---

# 1. 系统总体架构

## 1.1 项目目标

将 LabVIEW 工程（含大量 VI、SubVI、Cluster、枚举、工程库）自动转换为目标语言代码。当前落地目标是 **LabVIEW → Python**，架构上通过统一 IR 支持未来扩展到 C / C++ / Rust / C# 等，无需重写前端。

解决的核心痛点：

* 人工重写效率低、不可维护
* 子VI被重复理解、重复实现
* 转换知识无法跨项目积累
* 转换器与目标语言强绑定，难扩展

## 1.2 五条设计原则

1. **AI 驱动理解，不驱动生成**：AI 负责语义理解（参数纠偏、类型推导、变量命名、API映射、结果验证），最终代码由确定性的 Backend 从 IR 模板化生成。AI 不直接写最终代码。
2. **SDK 复用**：所有理解过的 VI 沉淀进 SDK（签名/枚举/Cluster/辅助函数/已转换IR），同一子VI只理解一次。
3. **Backend 解耦**：前端统一产出语言无关的 IR；新增目标语言只新增 Backend，不改 Parser / Semantic。
4. **工程可验证**：结构→类型→参数→运行→AI 五级验证闭环。
5. **可持续演进**：SDK 越丰富，AI 参与越少，质量越稳定。

## 1.3 五层管线（架构与实现的统一视图）

架构说明书中的模块（Tool / Parser / Semantic / SDK / IR / Backend / Validation）与终版实现中的 Layer 1~5 对应如下：

```
LabVIEW Project
      │
      ▼
┌──────────────────────────────────────────────────────────────┐
│ Tool Layer（工具信息层，不属于五层，为各层提供原始数据）        │
│   get_labview_vi_content / get_subvi_info / write_file        │
│   exec / create_folder                                        │
└──────────────────────────────────────────────────────────────┘
      │
      ▼
Layer 1: Project Scanner        （自动，无AI）
   递归扫描.vi → 正则提取子VI路径 → DependencyGraph → 拓扑排序
      │
      ▼
Layer 2: Parser                 （自动，无AI）
   get_labview_vi_content → 正则解析 viscriptpy 伪代码 → VI_AST
      │
      ▼
Layer 3: Semantic Analyzer      （自动 + AI）
   连线板验证/参数纠偏 → 变量语义追踪 → 枚举/Cluster补全
   → 领域标注 → EnrichedVI_AST + ValidationReport
   ↕ 与 StarSim SDK Repository 双向交互（查签名/存签名）
      │
      ▼
Layer 4: IR Builder             （自动，无AI）
   EnrichedVI_AST → 类型推断 → 语义Lowering → Typed IR (IRFunction)
      │
      ▼
Layer 5: Code Generator         （自动，模板化，无AI）
   IR → Python 后端（当前） / C++ / Rust / … 后端（未来）
      │
      ▼
Generated Source Code → Validation（运行验证 + AI结果验证）→ SDK 更新
```

**数据流一句话：**
`VI文件 → 伪代码字符串 → VI_AST → EnrichedVI_AST → IRFunction → .py 文件 → 验证 → SDK`

## 1.4 分阶段落地路线

```
阶段1：单VI正确转换      —— 跑通 Layer 2~5，验证每个步骤（第4章）
阶段2：批量转换 + SDK    —— 加入 Layer 1 与 SDKLibrary，规模化复用（第5章）
阶段3（远期）：多Backend —— 基于同一份 IR 输出 C/C++/Rust（第9章）
```

---

# 2. 工具层规范（Tool Layer）

Tool Layer 只负责取数与执行，**不负责理解**。管线共使用 5 个核心工具 + 2 个辅助工具。

## 2.1 工具总览

| 工具名 | 所属层 | 调用次数 | 作用 | 可否并行 |
|--------|--------|---------|------|---------|
| `get_labview_vi_content` | Layer 2 | N（VI总数） | 获取VI程序框图伪代码（viscriptpy）+ 可选截图 | ✅ |
| `get_subvi_info` | Layer 3 | M（唯一子VI数） | 获取子VI连线板信息（原型/控件类型/枚举/Cluster/描述） | ✅ |
| `write_file` | Layer 5 | K（输出文件数） | 保存生成代码 | ❌ 顺序执行 |
| `exec` | Layer 1 + 5 | 按需 | 执行CMD（扫描目录、运行验证） | ❌ |
| `create_folder` | 全局 | 按需 | 创建输出目录 | ❌ |
| `get_file_text` | 辅助 | 低频 | 读文件内容（调试/对照） | — |
| `get_vis_of_a_folder` | 辅助 | 低频 | 列出单个文件夹下VI（不递归） | ✅ |

## 2.2 get_labview_vi_content

**Schema：** `{ vi_path: string(必填), need_pic: boolean(默认false) }`

**调用时机：** 阶段1步骤1.1（单VI，`need_pic=true`）；阶段2步骤2.2（批量，`need_pic=false`，快约3倍）。

**返回值格式（关键片段）：**

```python
from viscriptpy import *
VI=vi.VI("StarSim FPGA Trans_PMSMMachineProcess.vi")
panel=VI.panel
ctl_Model=panel.addCluster(data={},classType=0,...,is_indicator=False,label="Model")
...
ter_324D,ter_324A,ter_3247,ter_3244=vibridge.subvi(r"D:/.../StarSim_File_GetDBL.vi",NameValueArray,Name,error_in__no_error_)
...
VI.connectorPane.connectControls([ctl_dt,ctl_error_in__no_error_,...])
VI.save()
#diagram image path: C:/Users/{user}/Desktop/my_project/vi_pics/{VI名}/diagram.png
#image size: 1524x358
```

**返回值处理四步：**

1. 去掉末尾两行截图信息（`#diagram image path` / `#image size` 开头行），得到伪代码主体
2. 传入 Parser：`ast = PseudocodeParser().parse(vi_path, pseudocode)`
3. 正则提取子VI路径（同时供 Layer 1 建依赖图）：`re.compile(r'r"([^"]+\.vi)"')`
4. `need_pic=True` 时保留截图路径，供人工对照验证 Parser 结果

## 2.3 get_subvi_info

**Schema：** `{ vi_path: string(必填), need_pic: boolean(默认false) }`

**调用时机：**

* 阶段1步骤1.3：对当前VI的每个**去重后**子VI路径调用（可并行）
* 阶段2步骤2.4：批量获取所有库VI签名（可并行）
* 阶段2步骤2.5：转换过程中发现 SDK 缺失的子VI，按需补充

**去重是硬规则：** 调用前先查缓存/SDK，`if vi_path not in cache` 才调用。

**返回值包含四段：** `#Description#`（功能描述）、`#Function Prototype#`（精确原型行）、`#Call Example#`（完整调用示例，含全部控件定义）、`#pics#`（可选截图）。

**解析目标 —— 从返回文本提取 5 类信息：**

| 提取项 | 来源 | 方法 |
|--------|------|------|
| A. 功能描述 | Description 段 | 正则 |
| B. 参数/返回值列表 | Function Prototype 行 | 按 `=` 与 `vibridge.subvi(...)` 拆分 |
| C. 每个参数的类型 | Call Example 中的 `addControl/addNumericControl/...` 行 | 复用 Parser 的控件解析 `_try_parse_control` |
| D. Ring枚举完整定义 | Call Example 中的 `addRing(ringNames=[...],ringValues=[...])` | 正则 |
| E. Cluster字段结构 | Call Example 中的 `addCluster` 及其子控件行 | 正则 + 层级收集 |

解析结果构造为 `SubVISignature`（见 §3.3），完整解析函数 `parse_subvi_info()` 见《工具调用详细说明》§3.5。

## 2.4 write_file

**Schema：** `{ name_or_relative_path: string(必填，相对 my_project 目录), content: string(必填，UTF-8) }`

**调用时机：** 步骤1.9 保存单VI代码；步骤2.5 保存每个VI代码；步骤2.7 导出SDK四件套（`sdk/__init__.py`、`sdk/enums.py`、`sdk/dataclasses.py`、`sdk/helpers.py`）；修复阶段重写；步骤2.8 保存测试文件。

**规则：**

* 子目录用 `/` 分隔，如 `vi_modules/pmsm_machine_process.py`
* 写入前若目录不存在，先 `create_folder`
* **不可并行**，按顺序写
* 文件名规范化（VI名可能含空格/括号/点号）：

```python
def normalize_filename(vi_name):
    name = vi_name.replace('.vi', '').replace(' ', '_').replace('(', '').replace(')', '')
    name = re.sub(r'[^\w]', '_', name)
    return name.lower() + '.py'
```

## 2.5 exec

**Schema：** `{ cmd: string(必填), working_directory: string(必填) }`

**三大场景：**

| 场景 | cmd | working_directory |
|------|-----|-------------------|
| 运行验证 | `python -X utf8 {filename}.py` | 项目输出目录 |
| 递归扫描目录 | `python -c "import os; [print(os.path.join(dp,f)) for dp,dn,fn in os.walk(r'{root}') for f in fn if f.endswith('.vi')]"` | 项目输出目录 |
| 集成测试 | `python -X utf8 tests/test_integration.py` | 项目输出目录 |

**硬性规定：**

* **必须加 `-X utf8`**：Windows 终端默认 GBK，中文输出会 `UnicodeEncodeError`
* `working_directory` 必须包含被运行文件；若代码 `import sdk`，sdk 目录须在工作目录下且有 `__init__.py`
* 疑似死循环的代码可加超时：`timeout 30 python -X utf8 xxx.py`
* 扫描目录优先用 exec 递归脚本；`get_vis_of_a_folder` 不支持递归，仅适合已知的单层目录

**结果判读：** 退出码为 0 且含预期打印 → 成功；输出含 `Traceback` / `Error` / `Exception` → 进入修复循环（见第7章）。

## 2.6 并行调用规则

**可并行的唯一前提：调用之间无数据依赖、执行相互独立。**

| 可并行 | 不可并行 |
|--------|---------|
| 多个 `get_subvi_info`（子VI互相独立） | `write_file`（写文件需顺序） |
| 批量 `get_labview_vi_content`（建议每批 10 个） | `exec`（依赖前面写入结果） |
| 多个 `get_vis_of_a_folder` | 有依赖顺序的任何调用 |

性能收益：5 个子VI串行约 10 秒，并行约 2 秒。

---

# 3. 核心数据结构

以下为各层之间的数据契约（完整可运行实现见《终版》第二部分）。

## 3.1 类型系统 IRType

```python
class IRTypeKind(Enum):
    I32; I64; U16; F64        # F64 = LabVIEW double
    BOOL; STRING; PATH
    ERROR                     # error cluster
    ARRAY; CLUSTER; ENUM      # ENUM = Ring控件
    VOID; ANY

@dataclass
class IRType:
    kind: IRTypeKind
    element_type: Optional['IRType'] = None        # ARRAY 元素类型
    fields: Optional[Dict[str, 'IRType']] = None   # CLUSTER 字段
    enum_variants: Optional[Dict[str, int]] = None # ENUM 变体
    dim: int = 1
```

关键方法：`from_dtype_str()`（伪代码 dtype → IRType）、`promote()`（算术类型提升：任一方为F64→F64，否则I64→I64，否则I32）、`to_python() / to_cpp() / to_rust()`（多后端类型映射，这正是 Backend 解耦的落点）。

## 3.2 VI_AST（Layer 2 输出）

```python
@dataclass
class VI_AST:
    vi_path: str
    vi_name: str
    input_controls: List[ControlNode]     # 前面板，is_indicator=False
    output_controls: List[ControlNode]    # 前面板，is_indicator=True
    operations: List[OpNode]              # 程序框图操作，按伪代码顺序
    subvi_dependencies: List[str]         # 子VI路径（去重）
    connector_pane_order: List[str]       # 连线板控件顺序
```

`OpNode` 携带 `op_kind / result_vars / inputs / attrs`，控制流节点递归持有 `body_ops`（FOR_LOOP）与 `case_branches`（CASE）。

**OpKind 与伪代码模式的对应（Parser 正则规则表核心）：**

| 伪代码模式 | OpKind |
|-----------|--------|
| `vibridge.subvi(r"path.vi", ...)` | SUBVI_CALL |
| `vibridge.polymorphicSubVI(...)` | POLYMORPHIC_SUBVI_CALL |
| `vicluster.NamedUnbundle / NamedBundle / Bundle` | NAMED_UNBUNDLE / NAMED_BUNDLE / BUNDLE |
| `viarray.index_array / build_array / replace_array_subset / initialize_array` | INDEX_ARRAY / BUILD_ARRAY / REPLACE_SUBSET / INIT_ARRAY |
| `vibridge.func("Scan Value", ...)` | SCAN_VALUE |
| `vibridge.mergeErrors(...)` | MERGE_ERRORS |
| `vilogic.Select(cond, a, b)` | SELECT |
| `.astype('I32')` | TYPE_CAST |
| `ter_A = ter_B + ter_C` / `ter_A = ter_B > ter_C` | ARITHMETIC / COMPARISON |
| `Constant_XXX = ....Constant(...)` | CONSTANT |
| `addForLoop(...) + with ... diagram` | FOR_LOOP（递归解析循环体） |
| `addCaseStructure(...) + with ... diagrams` | CASE（递归解析各分支） |

## 3.3 SubVISignature（Layer 3 输入）

```python
@dataclass
class ParamSignature:
    name: str; label: str; type: IRType
    default_value: Any; is_indicator: bool

@dataclass
class SubVISignature:
    path: str
    description: str
    params: List[ParamSignature]      # 按连线板顺序
    returns: List[ParamSignature]     # 按连线板顺序
    enums: Dict[str, Dict[str, int]]         # 从Ring参数提取
    clusters: Dict[str, Dict[str, IRType]]   # 从Cluster参数提取
```

## 3.4 IR（Layer 4 输出，Backend 唯一依赖）

```python
class IROpKind(Enum):
    CALL; CALL_POLY; UNBUNDLE; BUNDLE; INDEX; BUILD_ARRAY; REPLACE_SUBSET
    ARITH; COMPARE; SELECT; CAST; SCAN_VALUE; MERGE_ERRORS; FOR_LOOP; CASE

@dataclass
class IRFunction:      # 对应一个VI
    name: str
    params: List[IRValue]
    returns: List[IRValue]
    body: List[IROp]

@dataclass
class IRModule:        # 对应整个项目
    name: str
    functions: Dict[str, IRFunction]
    type_defs: Dict[str, IRType]
```

IR 只描述 Function / Variable / Type / Call / Loop / Branch / Expression，**不含任何目标语言概念**。

## 3.5 DependencyGraph（Layer 1 输出）

```python
@dataclass
class DependencyGraph:
    nodes: Dict[str, VINode]        # vi_path → VINode(callees/callers/level)
    project_vi_paths: List[str]     # 需要转换的VI
    library_vi_paths: List[str]     # 库VI（只需连线板信息）
    levels: Dict[int, List[str]]    # 拓扑层级
    conversion_order: List[str]     # 转换顺序（被依赖者在前）
```

## 3.6 SDKLibrary（阶段2核心，见第6章演进机制）

```python
@dataclass
class SDKLibrary:
    subvi_signatures: Dict[str, SubVISignature]   # 库VI + 已转换VI的签名
    enums: Dict[str, Dict[str, int]]              # 全局唯一枚举
    clusters: Dict[str, Dict[str, IRType]]        # 全局唯一Cluster
    helper_functions: Dict[str, str]              # 库VI的Python实现
    converted_functions: Dict[str, IRFunction]    # 已转换VI的IR
    converted_python: Dict[str, str]              # 已转换VI的Python代码
```

四个关键方法：

* `get_subvi_signature(path)`：先查库VI签名，再查已转换VI（IR 自动转签名），命中即免除工具调用与AI理解
* `get_or_create_enum(label, names, values)`：ringNames+ringValues 完全一致视为同一枚举，返回已有名
* `get_or_create_cluster(label, fields)`：字段名集合与各字段类型 kind 一致视为同一Cluster
* `add_converted_vi(path, ir, code)`：转换完成即入库，并同步生成签名供上层VI调用

---

# 4. 阶段1：单VI转换（11步）

**目标：** 输入一个VI路径，输出一个可运行的 `.py` 文件。要求：逻辑与原VI一致、参数顺序经连线板验证、变量有语义名（非 `ter_XXXX`）、类型经验证、运行结果正确。

## 4.1 步骤总表

| 步骤 | 名称 | 工具 | AI参与 | 输出 |
|------|------|------|--------|------|
| 1.1 | 获取伪代码 | get_labview_vi_content(need_pic=True) | — | 伪代码字符串 + 截图 |
| 1.2 | Parser解析 | 无（自动） | — | VI_AST |
| 1.3 | 获取子VI连线板 | get_subvi_info × M（并行） | — | subvi_info_cache |
| 1.4 | 连线板验证+参数纠偏 | 无 | ✅ 歧义消解 | 纠偏映射 + 验证报告 |
| 1.5 | 变量语义追踪+命名 | 无 | ✅ 语义推断 | 变量语义映射表 |
| 1.6 | 枚举/Cluster补全 | 无 | — | 完整枚举 + dataclass定义 |
| 1.7 | 生成增强AST | 无 | — | EnrichedVI_AST |
| 1.8 | IR生成 | 无 | — | IRFunction |
| 1.9 | Python代码生成+保存 | write_file | — | .py 文件 |
| 1.10 | 运行验证 | exec | — | 运行结果（失败→修复循环） |
| 1.11 | 结果验证 | 无 | ✅ 合理性判断 | 验证结论 |

## 4.2 关键步骤要点

**步骤1.4 连线板验证 + 参数纠偏（本管线正确性的核心保障）**

对每个 SUBVI_CALL 节点，把伪代码中的参数/返回值列表与 `SubVISignature` 中连线板真实顺序**逐位置比对**，生成纠偏映射（`param_fixes` / `return_fixes`，标记 `need_swap`）。

AI歧义消解规则：

* 名称相似（`error_in` vs `error in (no error)`）→ AI 确认为同一参数
* 名称完全不同 → AI 结合上下文判断对应关系
* AI 无法判断 → 标记 **"需人工确认"，不自动纠偏**

验证报告四种状态：✅顺序一致 / ⚠️名称不同语义相同（已映射）/ ❌顺序不一致（已生成纠偏）/ ❓无法确认（人工介入）。

**步骤1.5 变量语义追踪（消灭 ter_XXXX）**

对每个 `ter_XXXX` 找首次赋值位置，按 5 类来源推断语义：

1. **子VI返回值**：查连线板 `returns[i].label` + 调用参数值 → 如 `ter_324A` = GetDBL 对 "MachineIndex" 的取值 → `machine_index: F64`
2. **NamedUnbundle**：直接用字段名 → `machine_type`
3. **算术运算**：递归追踪操作数语义 → `ld_minus_lq`
4. **ForLoop输出**：AI 理解循环体业务含义（如从 model_tags 提取 [Ld, Lq, Rs, ...]）
5. **常量**：用常量名

AI 在此步依赖领域知识（如 `omega = PolePairs × 2π`），是不可纯自动化的核心环节。

**步骤1.6 枚举/Cluster补全**

枚举以连线板为准补全（伪代码可能只出现部分变体，如伪代码用到 21，连线板显示 AMMETER 实际是 100）；Cluster 合并连线板与伪代码两个来源，**以连线板为准、伪代码补充**。

**步骤1.9 代码生成模板（每个 IROpKind 一个 Python 模板）**

```
CALL      → {results} = {callee_name}({args})
UNBUNDLE  → {result} = {source}.{field_name}
BUNDLE    → {result} = copy.deepcopy({source}); {result}.{field} = {value}
ARITH     → {result} = {left} {op} {right}
FOR_LOOP  → for i in range({n}): {body}
CASE      → if {selector}: {true_branch} else: {false_branch}
```

生成文件结构：文件头 → 枚举类 → dataclass → 辅助函数（对应子VI）→ 主函数 → `if __name__ == "__main__"` 测试代码。

**步骤1.10-1.11 双重验证**

运行验证循环：`exec 运行 → 有错 → 定位错误来源（Parser? 语义? 生成?）→ 回到对应步骤修复 → 重写重跑`，直到通过。之后 AI 做结果合理性验证，清单：

```
□ 输出控件数量与VI前面板一致
□ 子VI调用参数顺序与连线板一致
□ 枚举值完整且正确
□ Cluster字段完整且类型正确
□ 关键计算结果合理（如DQ变换结果、Para数组长度）
□ 无运行时错误
```

## 4.3 阶段1工具调用计数（假设10个子VI）

```
get_labview_vi_content: 1次
get_subvi_info:         10次（并行）
write_file:             1-4次（含修复重写）
exec:                   1-4次（含修复重跑）
总计:                   13-19次
```

---

# 5. 阶段2：批量转换 + SDK积累（8步）

**目标：** 输入项目目录（N个VI），输出 N 个可运行 `.py` + 一个 SDK 库。要求：按拓扑顺序转换（被依赖先转换）；签名/枚举/dataclass/辅助函数全部复用不重复定义；SDK 持续积累供后续项目引用。

**前提：** 阶段1的 Parser / SemanticAnalyzer / IRBuilder / PythonCodeGen / 验证流程已可用。
**新增组件：** ProjectScanner（Layer 1）、SDKLibrary、BatchPipeline。

## 5.1 步骤总表

| 步骤 | 名称 | 工具 | 要点 |
|------|------|------|------|
| 2.1 | 扫描项目目录 | exec（递归脚本） | 得到全部 .vi 路径 |
| 2.2 | 批量获取伪代码 | get_labview_vi_content × N | need_pic=false，分批并行（每批10个） |
| 2.3 | 构建依赖图 | 无 | 提取依赖→分类项目VI/库VI→拓扑排序 |
| 2.4 | SDK初始化 | get_subvi_info × M'（并行去重） | 库VI签名全部入SDK |
| 2.5 | 按拓扑顺序逐VI转换 | 复用阶段1步骤 + 按需 get_subvi_info | 转换完成即 add_converted_vi 入SDK |
| 2.6 | SDK复用（贯穿2.5） | 无 | 见 §5.3 六大复用场景 |
| 2.7 | 输出文件组织 | create_folder + write_file | 导出 SDK 四件套 + 各VI模块 |
| 2.8 | 集成验证 | write_file + exec | 单元测试 + 集成测试 + SDK一致性测试 |

## 5.2 依赖图与拓扑排序（步骤2.3）

1. 对每个伪代码正则提取子VI路径 → 原始依赖表
2. **分类**：路径在步骤2.1扫描列表中 → `project_vis`（需转换）；不在 → `library_vis`（只需签名）
3. 只用 project_vis 之间的依赖建图，拓扑排序分层：

```
Level 0: [PMSMMachineProcess.vi, BLDCMachineProcess.vi, ...]   ← 无项目内依赖
Level 1: [MachineDispatcher.vi]                                 ← 依赖 Level 0
转换顺序: Level 0 → Level 1 → ...（同层级VI可并行转换）
```

## 5.3 逐VI转换循环（步骤2.5，核心伪代码）

```python
for level in sorted(dep_graph.levels.keys()):
    for vi_path in dep_graph.levels[level]:
        ast = Parser.parse(vi_path, pseudocode_cache[vi_path])          # 1.2

        for dep in ast.subvi_dependencies:                              # 1.3 → SDK优先
            if sdk.get_subvi_signature(dep) is None:
                sdk.subvi_signatures[dep] = get_and_parse_subvi_info(dep)

        fixes = SemanticAnalyzer.verify_params(ast, sdk)                # 1.4
        var_semantics = SemanticAnalyzer.trace_variables(ast, sdk)      # 1.5

        for ctrl in ast.input_controls + ast.output_controls:           # 1.6 → SDK复用
            if ctrl.control_type == "Ring":
                ctrl.attrs["enum_name"] = sdk.get_or_create_enum(...)
            elif ctrl.control_type == "Cluster":
                ctrl.attrs["cluster_name"] = sdk.get_or_create_cluster(...)

        enriched = SemanticAnalyzer.enrich(ast, fixes, var_semantics)   # 1.7
        ir_func  = IRBuilder.build(enriched, sdk)                        # 1.8
        code     = PythonCodeGen.generate(ir_func, sdk)                  # 1.9
        run_and_verify(code)                                             # 1.10

        sdk.add_converted_vi(vi_path, ir_func, code)                     # 阶段2新增：入库
```

## 5.4 SDK 六大复用场景（收益来源）

| # | 复用对象 | 机制 | 收益 |
|---|---------|------|------|
| 1 | 子VI签名 | 第1次 get_subvi_info + AI理解，后续从 `sdk.subvi_signatures` 直取 | 1次理解 → 复用N次，0次额外AI调用 |
| 2 | 枚举定义 | `get_or_create_enum` 判重，生成代码统一 import | 1次定义 → 复用N次 |
| 3 | Cluster定义 | `get_or_create_cluster` 判重 | 同上 |
| 4 | 辅助函数 | 库VI的Python实现存 `helper_functions`，后续直接 import | 1次实现 → 复用N次 |
| 5 | 已转换VI签名 | 上层VI（如 Dispatcher）调用下层VI时从 `converted_functions` 取签名 | 免工具调用，保证callee已存在且参数正确 |
| 6 | AI语义模板 | 同类VI（如 PMSM vs BLDC 结构几乎相同）复用理解模板，AI只微调差异 | 1次深度理解 → 同类复用 |

## 5.5 输出目录组织（步骤2.7）

```
output/
├── sdk/                          # SDK库（所有VI共享）
│   ├── __init__.py
│   ├── enums.py                  # sdk.export_enums_py()
│   ├── dataclasses.py            # sdk.export_clusters_py()
│   └── helpers.py                # sdk.export_helpers_py()
├── vi_modules/                   # 各VI的Python实现
│   ├── pmsm_machine_process.py
│   ├── bldc_machine_process.py
│   └── machine_dispatcher.py
├── ir/                           # IR中间表示（可选，供调试与C++/Rust后端）
│   └── pmsm_machine_process.json
└── tests/
    ├── test_pmsm.py
    └── test_integration.py
```

VI模块文件模板：

```python
"""LabVIEW VI: PMSMMachineProcess.vi 的 Python 等效实现"""
from sdk.enums import MachineTypeEnum, ComponentTypeEnum
from sdk.dataclasses import NameValue, CircuitElement, MachineInfoData
from sdk.helpers import get_dbl_from_model, get_element_from_model
# 调用其他已转换VI时: from vi_modules.xxx import xxx
import copy, math

def pmsm_machine_process(dt, machine_cluster, information, process_info,
                          model_data, system_info, error_in=None):
    """对应VI: PMSMMachineProcess.vi"""
    ...

if __name__ == "__main__":
    ...  # 测试代码
```

## 5.6 集成验证（步骤2.8）

* **单元测试**：逐模块 `python -X utf8 vi_modules/xxx.py`
* **集成测试**：验证VI间调用关系（如 dispatcher 正确调用 pmsm_machine_process）
* **SDK一致性测试**：枚举定义唯一、Cluster定义一致、辅助函数签名与连线板一致

## 5.7 阶段2工具调用与AI调用估算（3000 VI / 50库VI / 30种VI类型）

```
工具调用:
  get_labview_vi_content: 3000次（分批并行）
  get_subvi_info:         60-70次（去重+SDK缓存；对比无缓存的30000次，减少99.8%）
  write_file:             3005+次    exec: 3003+次    create_folder: 3次

AI调用:
  库VI理解 50 + 参数歧义消解 ~15 + 变量语义命名 ~30（每种VI类型1次）
  + 领域标注 ~5 + 结果验证 ~30 ≈ 130次
  （对比逐VI全量理解 3000×5=15000次，复用系数 ≈ 115x）
```

---

# 6. SDK 持续演进机制

## 6.1 跨项目迭代流程

```
第1次项目转换: SDK为空 → 转换中积累（50签名+10枚举+15Cluster+50辅助函数）→ 存盘
第2次项目转换: 加载SDK → 只补新增（+5签名+2枚举...）→ 合并回SDK
第N次项目转换: 绝大多数资源直接复用 → get_subvi_info 与 AI参与趋近于0
```

SDK 越完善 → AI 工作量越少 → 代码质量越稳定。这是整个系统的复利来源。

## 6.2 持久化格式

```
sdk_cache/
├── subvi_signatures.json     # 所有子VI签名
├── enums.json                # 所有枚举定义
├── clusters.json             # 所有Cluster定义
├── helper_functions.py       # 所有辅助函数代码
└── converted_functions/      # 已转换VI的IR（JSON，每VI一个文件）
```

`sdk.save("sdk_cache/")` / `sdk = SDKLibrary.load("sdk_cache/")`。

## 6.3 冲突处理策略

| 冲突类型 | 判定 | 处理 |
|---------|------|------|
| 枚举 | 新定义是SDK超集（新增变体） | 取并集，新值追加到末尾，更新SDK |
| Cluster | 新定义是超集 | 更新SDK |
| Cluster | 字段有实质差异无法合并 | 创建新名称（如 `MachineInfoDataV2`） |
| 辅助函数 | 同一子VI两种实现 | 保留SDK版本（先进先出），除非新版本通过更严格验证 |

---

# 7. 验证闭环与错误修复

## 7.1 五级验证

```
结构验证 → 类型验证 → 参数验证 → 运行验证 → AI结果验证
```

前三级在步骤1.4-1.8中静态完成，运行验证靠 exec，AI验证做业务合理性判断。任何一级失败都回到**对应产生问题的步骤**修复，而非只改最终代码。

## 7.2 常见运行错误速查表

| 错误 | 原因 | 修复 |
|------|------|------|
| `TypeError: Parameters to generic types must be types` | dataclass字段名与类型名冲突 | 字段名加后缀 → 回1.9重写 |
| `TypeError: __init__() got an unexpected keyword argument` | 参数名错误 | 核对dataclass定义修正 → 回1.9 |
| `ModuleNotFoundError: No module named 'sdk'` | import路径不对 | 补 `__init__.py` / 调整sys.path或import |
| `UnicodeEncodeError: 'gbk' codec can't encode` | Windows GBK终端 | 始终 `python -X utf8` |
| `ImportError: cannot import name 'xxx'` | 被依赖模块无该函数 | 确认函数名一致 → 回1.9 |
| `IndexError: list index out of range` | 数组越界 | 加边界检查 → 回1.9 |
| 运行超时 | 死循环/死锁 | `timeout 30 python -X utf8 ...` 并排查循环边界 |

## 7.3 工具级问题

| 工具 | 问题 | 处理 |
|------|------|------|
| get_labview_vi_content | 返回空/报错 | 检查路径与文件是否存在 |
| get_labview_vi_content | 伪代码缺操作（如事件结构分支遗漏） | **人工对照截图补全**（need_pic=True 的价值所在） |
| get_subvi_info | 原型行为空 | 该子VI无标准连线板（纯显示VI），跳过不生成签名 |
| get_subvi_info | 控件名含空格/括号 | 解析时名称规范化（空格→`_`，去括号） |
| write_file | 路径含特殊字符 | 用 §2.4 的 normalize_filename |

## 7.4 错误分类与重试策略

| 错误类型 | 策略 | 重试上限 |
|---------|------|---------|
| 网络超时 | 自动重试 | 3次 |
| 文件不存在 | 跳过并记录 | 0 |
| 语法/运行时错误 | 自动修复+重试 | 3次 |
| 逻辑错误 | 人工介入 | — |

自动修复按错误关键字分派（字段冲突→重命名；参数名错误→按定义修正；import错误→修路径），无法匹配的返回 None 交人工。批量场景下单VI修复超限则记入 `failed_vis` 并继续下一个，最终产出失败清单（errors.txt）。

---

# 8. AI 决策与人机交互

## 8.1 AI 的定位（再次强调）

AI **不直接生成最终代码**，只参与：Parser之后的语义分析 → SDK补全 → 变量命名 → API映射 → 验证 → 修正。Backend 只依赖 IR，不依赖 AI。

## 8.2 意图识别三层次

1. **直接指令匹配**："获取这个VI的代码" → `get_labview_vi_content`
2. **上下文推理**："转换这个VI项目" → 隐含需要 [get_labview_vi_content, get_subvi_info, write_file, exec] 全套
3. **管线阶段匹配**：按当前所处步骤自动选工具（触发矩阵：出现VI路径→取内容；提到子VI/依赖→取签名；保存/写入→write_file；运行/验证→exec；扫描/所有VI→exec递归脚本）

## 8.3 上下文状态管理

会话中维护的关键状态：`work_dir`、`pipeline_stage`（idle / single_vi / batch_convert）、当前VI状态（路径/伪代码/子VI列表/生成代码）、`subvi_cache`、`sdk`、批量状态（vi_list / converted_vis / failed_vis）、`dependency_graph`。工具返回结果驱动状态机流转（完整决策伪代码见《AI工具调用完整指导文档》§8.1）。

## 8.4 用户命令速查

**直接操作：** "获取 D:/x.vi 的代码"、"分析子VI ..."、"把结果保存到 output.py"、"运行 test.py"、"创建 vi_modules 文件夹"、"列出这个目录的所有VI"

**流程控制：** "开始批量转换"、"暂停转换"、"跳过当前VI"、"重新验证所有代码"、"导出SDK"

**查询调试：** "显示当前转换进度"、"列出所有已转换的VI"、"SDK中有这个子VI吗"、"为什么转换失败"、"显示依赖图"

**修正重试：** "修复这个错误"、"重新生成这个VI的代码"、"手动指定修复"（用户提供代码）

**进度汇报约定：** 批量转换每处理10个VI汇报一次（`进度: 80/150 (53%) - 成功: 75, 失败: 5`），结束输出总报告（转换数/成功率/失败清单/SDK导出位置）。

---

# 9. 工程落地路线图

## 9.1 工程目录（代码仓库层面）

```
LabVIEW-Code-Translator/
├── docs/            # Architecture.md / Design.md / API.md（本指南属于此处）
├── tools/           # Parser / Semantic / SDK / Backend / Validation 各模块源码
├── sdk/             # functions / enums / clusters / types / templates（积累的SDK）
├── backend/         # python / c / cpp / rust / ...
├── output/          # 各项目转换产物（§5.5结构）
└── tests/
```

## 9.2 里程碑

| 里程碑 | 内容 | 完成标准 |
|--------|------|---------|
| **M1 单VI打通** | 实现 Layer 2~5 + 阶段1的11步 | 选1个典型VI（如PMSMMachineProcess），生成的.py运行通过且AI验证合理，13-19次工具调用内完成 |
| **M2 批量转换** | 加入 Layer 1 + SDKLibrary + BatchPipeline | 一个中等项目（~150 VI）成功率 ≥95%，get_subvi_info 调用数 ≈ 唯一库VI数 |
| **M3 SDK跨项目** | SDK save/load + 冲突处理 | 第2个项目转换时新增签名数明显下降，AI调用次数下降一个数量级 |
| **M4 多Backend** | 基于同一IR实现C++/Rust生成器 | 不修改 Layer 1~4 的前提下新增语言产出可编译代码 |

## 9.3 落地检查清单

**开始前：**
```
□ 工具环境可用（5个工具能正常调用，LabVIEW环境可解析目标VI）
□ 工作目录约定（my_project 路径确定，Windows下始终 python -X utf8）
□ 选定阶段1的样板VI（子VI数适中，含Loop/Case/Cluster/Ring等典型结构）
```

**每个VI转换后：**
```
□ 参数顺序经连线板验证（验证报告无 ❓ 未确认项，或已人工确认）
□ 无 ter_XXXX 残留在生成代码中
□ 枚举以连线板为准补全
□ exec 运行通过 + AI合理性验证通过
□ 已 add_converted_vi 入SDK（阶段2）
```

**批量项目完成后：**
```
□ 集成测试通过（含跨VI调用）
□ SDK一致性测试通过（枚举唯一/Cluster一致/辅助函数签名匹配）
□ SDK已持久化到 sdk_cache/
□ 失败VI有清单和错误原因记录
```

---

# 10. 附录

## 10.1 工具 Schema（JSON）

```json
{"name":"get_labview_vi_content","description":"查看VI的程序框图代码（转成python伪代码）",
 "parameters":{"vi_path":"string(必填)","need_pic":"boolean(默认false)"}}

{"name":"get_subvi_info","description":"获取子VI连线板的输入输出控件信息",
 "parameters":{"vi_path":"string(必填)","need_pic":"boolean(默认false)"}}

{"name":"write_file","description":"把内容写到文件并保存(UTF-8)",
 "parameters":{"content":"string(必填)","name_or_relative_path":"string(必填,含扩展名,多层目录用/隔开)"}}

{"name":"exec","description":"在某路径下执行cmd命令",
 "parameters":{"cmd":"string(必填)","working_directory":"string(必填)"}}

{"name":"create_folder","description":"在主目录中创建文件夹",
 "parameters":{"name_or_relative_path":"string(必填)"}}
```

## 10.2 原文档间差异与勘误（整合时已修正）

1. **转义符问题**：《分阶段指南》中 `export_enums_py` 等方法使用了 `"/n".join(lines)`，以及多处正则写作 `/s` `/w` `r"([^"]+/.vi)"` —— 这是文档转码产生的正斜杠伪影，**实现时应为 `"\n"`、`\s`、`\w`、`r'r"([^"]+\.vi)"'`**。本指南代码段已按正确写法给出。
2. **步骤编号口径**：《AI工具调用完整指导文档》§7.1 将"1.7-1.8"标为代码生成，与《分阶段指南》（1.7=增强AST，1.8=IR，1.9=代码生成）不一致。**以《分阶段指南》的11步编号为准**，本指南统一采用该口径。
3. **create_folder 的路径分隔符**：其Schema描述写"多层目录用反斜杠隔开"，而 write_file 写"用斜杠隔开"。落地时建议统一实测确认，本指南按 write_file 的正斜杠口径示例。
4. **扫描方案**：`get_vis_of_a_folder` 不递归，批量场景一律优先 exec + Python 递归脚本。
5. **IR文件导出**：`ir/` 目录在《分阶段指南》标为可选，但对 M4 多Backend 是必要输入，建议阶段2起就默认导出。

## 10.3 两阶段对比速查

| | 阶段1: 单VI | 阶段2: 批量+SDK |
|---|---|---|
| 输入 | 1个VI路径 | 项目目录（N个VI） |
| 输出 | 1个.py | N个.py + SDK库 |
| 依赖图 | 不需要 | 必须（拓扑排序） |
| 子VI信息 | 每个都调get_subvi_info | SDK缓存优先，缺失才调用 |
| 枚举/Cluster/辅助函数 | 当前文件内定义 | SDK全局定义复用 |
| AI参与 | 较多（每子VI都理解） | 较少（复用SDK理解） |
| 验证 | 单VI运行测试 | 单元 + 集成 + SDK一致性 |
| 核心价值 | 跑通管线 | 规模化 + 复用 |
