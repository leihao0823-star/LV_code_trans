# LabVIEW → Python 转换器 v3：Planner / Lowering 架构

> 与 HIL v4.5 多机配置生成器同构：**一层只做一种转换；每种语义只有一个 Owner。**

本文档描述 v3 目标架构、与 v2.5 过渡实现的差距、以及迁移路线。  
当前代码仍运行在 **v2.5 过渡态**（字符串 → 字符串）；v3 以 **Planner + Lowering + Typed IR** 替代「PseudoScript → regex 补丁 → Generator 补 → Quality 修」。

---

## 0. 三条设计原则（拍板 · 置于最前）

### 原则一：Lowering 恢复语义，不恢复实现

SubVI、NamedUnbundle、Case、ForLoop、Cluster、Array 等，**先恢复为 Typed IR 节点**即可；  
**不要求** Phase 1 就生成最终可运行 Python。

```
✅ Call(name="StarSim_File_GetDBL", args=[...])   # IR 已成立
❌ 必须立刻 inline 成 50 行 Python 才算成功
```

### 原则二：IR 是唯一事实源（Single Source of Truth）

| 领域知识 | 归属 |
|----------|------|
| MatrixInverse、Cluster、SubVI、StateMachine | **Typed IR** |
| Python 打印 | **Generator**（无领域 if/else） |
| `ter_*` 可读性 | **Quality**（不修语义错误） |

Generator 不增加 DFIG/StarSim 判断；Quality 不修复 Lowering 漏项。

### 原则三：依赖问题与语义问题分离

**禁止**将「SubVI 未在 registry 找到」与「Lowering 语义失败」混为同一 Kind。

| 分类 | 含义 | 示例 | Batch 状态（dev） |
|------|------|------|-------------------|
| **Semantic Failure** | Lowering 无法恢复语义 | 未知 intrinsic、Parser 失败 | DEGRADED / FAIL |
| **Dependency Failure** | IR 已生成 Call，Resolver 未找到 callee | `Call(StarSim_File_GetDBL)` + `resolved=false` | **DEPENDENCY_MISSING**（规划）或 DEGRADED（子类） |
| **Codegen Failure** | IR 合法，打印失败 | emit  bug | FAILED |
| **Quality Failure** | 语义正确，可读性未达标 | 仅 lint/格式 | 警告，非 FAIL |

统计与 CI 门禁应 **分别计数**；不可用 `UnavailableRef` 条数衡量 Lowering 能力。

---

## 0.1 系统边界（正确定位）

**目标流水线（唯一合法路径）：**

```
LabVIEW VI
    ↓  Extract (COM / fixture)
PseudoScript (viscript 文本)
    ↓  S1 Parser（语法）
Viscript AST
    ↓  S2 Lowering（语义恢复）
Typed IR                          ← Single Source of Truth
    ↓  S3 Python Generator（傻打印 + Typed Stub）
Python 函数体（初稿）
    ↓  S4 Quality（仅可读性）
python/*.py
```

**禁止的过渡路径（v2.5 债务）：**

```
PseudoScript → 看到问题补 regex → Generator 再补 → Quality 再修
```

每层只干一件事；**不在 Generator / Quality 补 Lowering 的语义债**。

### 架构核心三句（v3 宪法）

1. **Parser 是唯一语法入口。**
2. **Lowering 是唯一语义入口**（AI `semantic.json` 也在这里生效）。
3. **Generator 可以输出 Stub，但绝不输出自己不理解的代码。**

补全 Quality 层后，完整五句话见 §9。

---
## 1. 问题陈述（v2.5 根因）

文档宣称「IR 优先」，实际主路径是：

```
pseudo (viscript 字符串)
  → build_ir()          # 行级 ASSIGN + source_line 留存
  → python_gen          # viscript.py 大量 regex
  → quality/pipeline    # 对已生成 Python 字符串再变换
  → .py
```

**同一种语义在三层同时被处理**（解析、领域知识、修复、可读性），导致：

- 修 DFIG：`viscript++` + `generator++` + `quality++`
- 修下一个 VI：重复三处补丁
- **维护成本随 VI 形态指数增长**

缺的不是更多 `_translate_*`，而是 **Planner / Lowering 中间语义层**。

---

## 2. 核心原则（写进 Code Review）

### 2.1 一层只做一种转换

| 阶段 | 输入 | 输出 | 职责 |
|------|------|------|------|
| **S1 Parser** | pseudo 文本 | **Viscript AST** | 只解析 LabVIEW/viscript 语法，**绝不生成 Python** |
| **S2 Lowering** | Viscript AST + **semantic** + interface | **Typed IR** (+ Intrinsic IR) | LabVIEW 特性 → 统一 IR；**领域知识 / Recipe / AI 模式识别在此** |
| **S3 CodeGen** | Typed IR | **Python 语句** | **只打印 IR**；可 emit **Typed Stub**，不知 DFIG / NamedBundle / panel |
| **S4 Quality** | Python 函数体 | 可读 Python | 仅 rename / inline / const fold / dead code |

### 2.2 每种语义只有一个 Owner

| 语义 | 唯一 Owner | 禁止在其他层修复 |
|------|------------|------------------|
| pseudo 文本解析 | **Parser** | Generator / Quality regex |
| NamedBundle / Unbundle / index_array / SubVI / panel | **Parser → AST 节点** | viscript 直出 `dfig_para[i]` |
| **Connector Pane / ctl→terminal** | **Lowering（Generic）** + `subvi_info` | Parser 语法树 / CodeGen |
| LabVIEW 控制流（Case / For / Shift Register） | **Lowering** | CodeGen 特判 |
| StarSim 领域（DFIG、矩阵求逆、Sn→RL） | **Lowering Rule → Intrinsic** | viscript / quality |
| **AI 领域模式 / Intrinsic 标签** | **Lowering**（读 `semantic.json`） | Quality 识别 DFIG/PLL |
| **变量可读性命名**（`ter_*` → `rotor_flux`） | **Quality** | Lowering 不修名字 |
| Python 语法打印 / Typed Stub | **CodeGen** | — |
| 无法降级的构造 | **Lowering** → `UnsupportedIntrinsic` | raw viscript 字符串 |

类比 HIL v4.5：**Planner 只处理 Path，不处理 Payload。**

### 2.3 Recipe 是 Lowering Rule，不是第二条 Pipeline

```
❌ 错误：Pseudo → Recipe 路径  vs  Pseudo → General 路径（两套体系）

✅ 正确：
Parser → Typed AST → Rule Engine → Generic IR → Intrinsic IR → CodeGen
                         ↑              ↑
                    semantic.json   Recipe = Rule
```

示例：模式 `Unbundle → MatrixInverse → Bundle` 降级为 `Intrinsic.DFIGConvert`，而不是独立 Recipe 编译器。

### 2.4 Unlowered：Degraded + Typed Stub（禁止假正确）

**拍板结论：采用工程级 Degraded，而非 Strict；也禁止 v2.5 式「字符串 fallback」。**

| 策略 | 行为 | 适用 |
|------|------|------|
| **Strict** | 任一 Unlowered → 该 VI / batch **失败** | CI、Release |
| **假 Degraded（v2.5，禁止）** | 输出 raw `vicluster`/`vibridge` 字符串 → Quality 硬修 | ❌ 已废弃 |
| **真 Degraded（v3）** | Unlowered → **Typed Stub** + 报表；batch 继续 | Dev 批量迁移 |

**一句话：允许不完整，不允许假装正确。**

#### Unlowered 在 IR 中的形态

Lowering 无法降级时，必须产出 **Typed** 节点，例如：

```python
UnsupportedIntrinsic(
    kind="MatrixInverse",
    source_line="...",
    subvi_path=r"...\\StarSim Matrix Inverse.vi",
)
```

**禁止**退化为 `ASSIGN + source_line` 或直接嵌入 viscript 文本。

#### CodeGen 对 Stub 的行为

Generator **只打印它理解的 IR**。对 `UnsupportedIntrinsic`：

```python
def _unsupported_matrix_inverse(*_args, **_kwargs):
    raise NotImplementedError("UNLOWERED: MatrixInverse")
```

或等价 helper 调用；**绝不**输出 `vibridge.subvi(...)` / `vicluster.NamedBundle(...)` 原文。

#### 运行模式（`--mode`）— 拍板

| 模式 | 允许状态 | Unlowered / 未 resolve 依赖 | 典型场景 |
|------|----------|----------------------------|----------|
| **dev** | `SUCCESS` · **`DEGRADED`** | 允许；输出 `NotImplementedError` stub，便于 **覆盖率分析** | StarSim 500 VI 批量迁移 |
| **ci** | **`SUCCESS` · `FAILED` 仅** | **禁止 DEGRADED**；任一 Primary Semantic Failure 或未 resolve Call → **FAIL** | PR / 回归 |
| **release** | 同 **ci** | 同 **ci** | 发布物 |

```
DEV:  SUCCESS | DEGRADED | FAILED(extract)
CI:   SUCCESS | FAILED    （无 DEGRADED）
```

Dev 与 CI **同一套 Typed IR**；差异仅在 Orchestrator 门禁，不在 Generator 行为。

#### Lowering 失败：Primary vs Secondary（拍板）

**Primary Lowering Failure**（统计与 CI 只计此类）：

| Kind | 含义 |
|------|------|
| `SemanticUnknown` | 无法映射到 IR 的 viscript 构造 |
| `ClusterOp` | NamedUnbundle / NamedBundle 等（过渡期 Kind 名） |
| `ControlFlowScaffold` | Case/For/Tunnel **尚未建 CFG**（Phase 2 前暂记，非优先攻坚） |

**Secondary Propagation**（**不计入** Lowering 能力 KPI）：

| Kind | 含义 |
|------|------|
| `UnavailableRef` | 上游 Primary 或 Dependency 失败后的 **引用断链** |

示例：仅 1 个 Primary `Call(unresolved)`，下游 100 行 `B=A` 只产生 propagation，**Primary 计数 = 1**。

> Phase 0.5 实现仍用 `UnavailableRef` 字符串；v3.1 报表拆 `primary[]` / `propagation[]`。

#### SubVI：Call IR + Resolver（拍板）

**SubVI 不是「Lowering 做不出来」，而是 IR 节点 + 依赖解析两阶段：**

```
vibridge.subvi("StarSim_File_GetDBL.vi", ...)
        ↓ Lowering（永远成功，只要语法可 parse）
IrNodeKind.CALL
    callee: "StarSim_File_GetDBL"
    args: [...]
    resolved: true | false      ← Resolver(registry / call graph)
        ↓
resolved=true  → Generator 打印 foo(args)
resolved=false → Dependency Failure（非 Semantic Failure）
```

新增工具 VI **不应**拉低「Lowering 成功率」——语义已在 IR；缺的是 **Dependency First** 批量（§6.2）。

#### Diagram 编辑器操作：IR 中不应存在 DiagramAPI（拍板）

`main_diagram.addCaseStructure`、`panel.addNumericControl` 等是 **LabVIEW 编辑器操作**，不是算法：

| 伪代码 | Lowering 行为 | IR |
|--------|---------------|-----|
| `panel.addNumericControl(...)` | **Drop** | — |
| `main_diagram.Constant(3.14)` | **Literal** | `CONST` |
| `addForLoop(N=3, ...)` | 暂挂 CFG 边（Phase 2） | `FOR_HEADER`（CFG 节点） |
| `addCaseStructure(...)` | 暂挂 CFG 边（Phase 2） | `CASE_HEADER` |

**目标：IR 里没有 `DiagramAPI` 这个概念**；Phase 0.5 的 `DiagramAPI` Kind 为 **过渡报表**，Phase 2 CFG 完成后并入控制流图。

#### 产物契约

```json
{
  "vi": "StarSim FPGA DFIG Parameter Convert for SGL Model.vi",
  "status": "DEGRADED",
  "unsupported": [
    {"kind": "MatrixInverse", "line": 42, "subvi": "...Matrix Inverse.vi"}
  ]
}
```

写入：`.lv_trans/quality/*.quality_report.json` 与/或 `.lv_trans/lowering/unsupported.json`。

### 2.5 semantic.json：Lowering 优先，Quality 只做命名

**拍板结论：`semantic.json` 的第一职责是辅助 Lowering，不是 Quality 命名。**

| 职责 | Owner | 示例 |
|------|-------|------|
| VI 领域模式 / Intrinsic 标签 | **Lowering** | `"intrinsic": "DFIGConvert"`, `"patterns": [...]` |
| 匹配置信度 → Rule 触发 | **Lowering** | AI：`MatrixInverse2x2 + Bundle`，confidence 0.95 |
| 写入 IR 元数据（algorithm、domain） | **Lowering** | `IrNode.algorithm = "DFIGConvert"` |
| 变量可读性 rename | **Quality** | `ter_0012` → `rotor_flux` |

**一句话：AI 应该帮助理解 VI 是什么，而不是主要帮助变量叫什么。**

Quality **不得**识别或修复：DFIG、Snfn、PLL、PWM、MatrixInverse、NamedBundle 等领域语义。

#### v3 目标 `semantic.json` 形态（示意）

```json
{
  "vi": "StarSim FPGA DFIG Parameter Convert for SGL Model",
  "intrinsic": "DFIGConvert",
  "patterns": ["Unbundle", "MatrixInverse2x2", "NamedBundle"],
  "confidence": 0.95,
  "inputs": ["DFIG_Para", "dt"],
  "outputs": ["DFIG_Converted_Para"],
  "bindings": [
    {"id": "ter_0012", "semantic_name": "rotor_flux", "confidence": 0.88}
  ]
}
```

- **Lowering** 消费：`intrinsic`、`patterns`、`confidence` → Rule Engine / Intrinsic IR  
- **Quality** 消费：`bindings`（且仅当 confidence ≥ 阈值）→ VariableNamer L3  

v2.5 现状（bindings 主要在 Quality）为 **过渡**；v3 迁移时逐步上移 pattern/intrinsic 字段。

---
## 3. 目标流水线

```
                    LabVIEW COM
                         │
                         ▼
                  pseudo (viscript)
                         │
              ┌──────────▼──────────┐
              │  S1 Parser          │
              │  viscript/parse.py  │
              └──────────┬──────────┘
                         │ Viscript AST
              ┌──────────▼──────────┐
              │  S2 Lowering        │
              │  lowering/          │
              │  · generic rules    │
              │  · intrinsic rules  │  ← StarSim / DFIG Recipe 在此
              │  · rule_engine.py   │
              └──────────┬──────────┘
                         │ Typed IR (+ Intrinsic nodes)
              ┌──────────▼──────────┐
              │  S3 CodeGen         │
              │  codegen/python/    │  ← 「傻」打印器
              └──────────┬──────────┘
                         │ Python body (初稿)
              ┌──────────▼──────────┐
              │  S4 Quality         │
              │  quality/           │  ← 仅可读性
              └──────────┬──────────┘
                         ▼
                    python/*.py
                    .lv_trans/quality/*.quality_report.json
                    .lv_trans/lowering/unsupported.json

         batch 汇总（dev）：Success / Degraded / Failed
         batch 门禁（ci|release）：Degraded 视为 Fail
```

---

## 4. 各层职责详述

### S1 Parser（LabVIEW 语义唯一入口）

**负责解析，不负责含义：**

```python
# AST 示例（不生成 Python）
Unbundle(cluster=Ref("dfig_para"), fields=["Sn", "Rs", ...])
MatrixInverse(subvi=Ref("StarSim Matrix Inverse.vi"), input=Ref("matrix_in"))
NamedBundle(base=Ref("ter_133F"), mapping={...})
IndexArray(array=Ref("ter_01F2"), indices=(None, None, ...))
SubVICall(path="...", inputs=[...], outputs=[...])
PanelScaffold(...)   # 标记为 scaffold，Lowering 直接丢弃
ConnectTo(source=..., terminal=...)
```

**绝不：**

- `dfig_para["Rs"]` 这种目标语言片段
- regex 替换 ctl → 参数名（留给 Lowering 用 interface 做）

**渐进策略：** Phase 1 可用「regex → Typed Lowering Node」包装现有逻辑，不必 Day 1 重写 lexer/parser。

### S2 Lowering（领域知识唯一承载层）

**Generic lowering — IR 原生节点（拍板，禁止 per-VI 补丁）：**

| 伪代码 / AST | Typed IR Kind | Generator 打印（示例） |
|--------------|---------------|------------------------|
| `ctl.Info.t` / NamedUnbundle | **`CLUSTER_GET`** | `ctl_info["t"]` 或 `ctl_info.t` |
| NamedBundle | **`CLUSTER_SET` / `CLUSTER_BUILD`** | `{**base, "k": v}` |
| `index_array` / 下标 | **`ARRAY_INDEX`** | `arr[i]` |
| 切片 | **`ARRAY_SLICE`** | `arr[i:j]` |
| `vibridge.subvi(...)` | **`CALL`** + `resolved` | `callee(args)` 或 Dependency stub |
| `panel.add*` / scaffold | **Drop** | — |
| `main_diagram.Constant(v)` | **`LITERAL`** | 常量折叠进 IR |
| Case / For / Tunnel | **CFG 节点**（Phase 2） | `if` / `for` / `while`（由 CFG 降出） |

**禁止：** 为 DFIG / Process / XXX 各写 `translate_named_unbundle_xxx()`；一律 **`CLUSTER_GET`**。

**Intrinsic lowering（Rule Engine，Phase 3）：**

| 匹配模式 | Intrinsic IR | 说明 |
|----------|--------------|------|
| 2×2 `MatrixInverse` + 固定 index 链 | `Intrinsic.MATRIX_INVERSE_2X2` | DFIG 等 |
| `Unbundle + … + Bundle`（DFIG SGL） | `Intrinsic.DFIG_SGL_CONVERT` | Recipe = Rule |
| `Sn, f, Vrms → R, L` | `Intrinsic.SNFN_TO_RL` | fromSnfnVtoRL |

**报告（Lowering Owner）— Primary only 示例：**

```json
{
  "vi": "StarSim FPGA Process Single L.vi",
  "status": "DEGRADED",
  "primary": [
    {"kind": "CALL", "callee": "StarSim_Model_Tag_Names", "resolved": false}
  ],
  "propagation_count": 42,
  "dependency_missing": ["StarSim_File_GetDBL", "StarSim_File_GetBlockNameType"]
}
```

- **dev**：`resolved=false` 或 Primary semantic gap → **DEGRADED** + stub  
- **ci / release**：Primary 非空或 `dependency_missing` 非空 → **FAIL**
### S3 CodeGen（只打印 IR + Typed Stub）

```python
# 输入 IR 节点 → 输出 Python（不知 LabVIEW）
Intrinsic.MATRIX_INVERSE_2X2(matrix_in)  →  inverse_matrix_2x2(matrix_in)
IrNodeKind.ASSIGN (BinOp)                →  a = b + c
UnsupportedIntrinsic("MatrixInverse")    →  raise NotImplementedError("UNLOWERED: ...")
```

**禁止知道：** DFIG、NamedBundle、vibridge、panel、StarSim 路径。  
**禁止输出：** 未出现在 IR 中的 viscript 原文（§2.4）。
### S4 Quality（只提升可读性）

**允许：** rename、inline_singleton、const fold（TWO_PI）、dead code、format list。

**禁止：**

- 修 Generator 漏翻的语法
- 修 Parser 漏解析的 Cluster
- `if "inverse_matrix" in expr: ...` 类补丁

若 Quality 需要领域知识才能工作，说明 **Lowering 未完成**。

---

## 5. 与 v2.5 过渡代码的对照（诚实映射）

| v3 层 | 目标模块 | v2.5 实际位置 | 问题 |
|-------|----------|---------------|------|
| Parser | `viscript/parse.py` | `codegen/viscript.py` regex | 解析与 lowering 混合 |
| Lowering | `lowering/` | `viscript._translate_*` + `ir/builder` 行文本 | IR 未承载语义 |
| Rule/Intrinsic | `lowering/rules/` | DFIG 逻辑散落在 viscript | 无 Rule Engine |
| CodeGen | `codegen/python/emit.py` | `python_gen._body_lines` + viscript | 兼职解析 |
| Quality | `quality/` | 同上 + 误伤 `inverse_matrix` | 越权修语义 |
| Unsupported / Degraded | `lowering/report.py` | 无；fallback `_emit_node` | 债务泄漏；v3 Typed Stub |

`ir/nodes.py` 已定义 `CLUSTER_UNBUNDLE`、`ARRAY_INDEX` 等 **Kind**；v3 需新增 **`UNSUPPORTED_INTRINSIC`**（或等价）Kind，由 Lowering 写入，禁止 `ASSIGN + source_line`。

---

## 5.1 横切关注点（Semantic / Interface / vi_mode）

| Concern | Owner | 说明 |
|---------|-------|------|
| `subvi_info` / Connector Pane | Extract + **Interface Parser** | 依赖图与 terminal 类型；**非** S1 Parser |
| ctl → 参数名 | **Lowering（Generic）** | 结合 interface，不在 viscript regex 里直出 Python |
| `semantic.json` intrinsic/patterns | **Lowering + Rule Engine** | AI 主战场：VI 像什么 Intrinsic |
| `semantic.json` bindings | **Quality（命名）** | 仅 rename，不参与语义修复 |
| `vi_mode`（function / state_machine） | **Lowering → IrModule.mode** | CodeGen 只读 metadata 选模板 |
| Batch 状态 | **Orchestrator** | `SUCCESS` / `DEGRADED` / `FAILED`；见 §2.4 |

---

## 6. 迁移路线（Phase 0–4 · 拍板修订）

> **最大调整：** 不先攻 DiagramControlFlow（表面 41%）；先 **合法 IR 节点 + 依赖图 + Top 工具 VI**，再 **CFG 控制流**，最后 **StateMachine**。

### 6.1 优先级（Lowering 攻坚顺序）

| 优先级 | 目标 | 原因 |
|--------|------|------|
| **P1** | **CALL IR + Resolver**、**CLUSTER_GET/SET**、消除 Primary semantic gap | Case 里仍是 SubVI/Unbundle；先让 **节点合法** |
| **P2** | **CFG**（BasicBlock / Edge / Merge / LoopBack）→ `if/for/while` | 不用 Case→if、ForLoop→for 逐条 regex |
| **P3** | **StateMachine**、ShiftRegister、Recipe、Semantic AI | 依赖 CFG 与 Call 图已稳定 |

**反例（不做）：** 先 regex 把 `CaseStructure` 改成 `if`，内部仍 `UNKNOWN()` — 无意义。

### 6.2 Dependency First 批量（80/20 · 拍板）

**原则：按 Call Graph  callee 频率转换，不按目录扫。**

StarSim Trans batch 统计（示例）：

| 次数 | Callee |
|------|--------|
| 17 | `StarSim_File_GetDBL.vi` |
| 13 | `StarSim_File_GetBlockNameType.vi` |
| 3 | `StarSim Model Tag Names.vi` |

流程：

```
1. 对目标 VI 集合建 Call Graph
2. 统计 callee frequency → Top 20 工具 VI
3. 先 batch 转换 Top 20（输出 registry 条目）
4. 再 batch 转换 Trans/ 等业务 VI
5. CALL.resolved 率自然上升（非 Lowering 逻辑变更）
```

详见 [转换框架说明.md](./转换框架说明.md) §「Dependency First」。

### 6.3 阶段交付

| 阶段 | 状态 | 目标 | 关键交付 |
|------|------|------|----------|
| **Phase 0** | ✅ | 止血 | 禁 raw viscript；Typed Stub；`--mode dev\|ci\|release`；Golden 骨架 |
| **Phase 0.5** | ✅ | 诚实 Degraded | 禁假 Python；Honest stub；**过渡** Kind 报表 |
| **Phase 1** | 🔶 | **合法 IR 节点** | `CALL`+`resolved`；`CLUSTER_GET/SET`；`ARRAY_INDEX`；Dependency Graph；**Top20 工具 VI** |
| **Phase 2** | 🔲 | **CFG + 控制流** | BasicBlock/Edge/Merge/LoopBack；Tunnel/ShiftRegister 入图；Generator 由 CFG 出 `if/for` |
| **Phase 3** | 🔲 | StateMachine + Recipe + Semantic AI | `vi_mode` 模板；Intrinsic 库；AI intrinsic/patterns |
| **Phase 4** | 🔲 | Generator 极简化 + Parser | `codegen/emit.py` 纯 IR 打印；`viscript/parse.py` lexer/parser |

**Phase 1 约束：** 禁止新增 `_translate_*` **直接产出 Python**（`viscript` 存量除外）；新语义进 **IR Kind** 或 `lowering/rules/`。

**Phase 2 控制流（CFG，拍板）：**

```
        Entry
          ↓
        Case ──┬──► Block A
               └──► Block B
          ↓ Merge
        ForLoop (LoopBack)
          ↓
        Exit
```

Tunnel / ShiftRegister / StateMachine **挂载在 CFG 边上**，而非 Phase 2 再推翻 regex 方案。

**渐进替换示意：**

```
v2.5:   pseudo line → regex → Python string → quality
Phase1: pseudo line → Lowering → Typed IR (CALL/CLUSTER_*) → emit → quality
Phase2: pseudo line → Parser → Lowering → IR + CFG → emit → quality
Phase4: pseudo line → Parser → AST → Lowering → IR + CFG → emit → quality
```

### 6.4 Phase 0.5 过渡说明（实现 vs 目标）

Phase 0.5 代码仍使用 `DiagramAPI` / `UnavailableRef` / `SubVICall` 字符串 Kind — **报表过渡**；  
v3.1 目标报表见 §2.4 Primary/Secondary、`CALL.resolved`。**文档以本节拍板为准。**

---

## 7. Golden 与 Owner 约束

Golden 分层（每层只验证本层 Owner 的输出）：

```
tests/golden/
  parse/       # pseudo 片段 → AST JSON
  lower/       # AST → IR JSON
  codegen/     # IR → Python 片段
  e2e/         # 完整 VI（现有 test_codegen_dfig_sgl.py）
```

**Code Review 检查项：**

1. 改动是否只触及该语义的 Owner 层？
2. Generator / Quality 是否新增 LabVIEW 关键字判断？→ reject
3. 是否新增 `_translate_*` 且无 lower/ golden？→ reject
4. 是否允许 `_emit_node(source_line)` 或输出 raw viscript？→ reject
5. Generator 是否在无 IR 节点时「猜测」Python？→ reject
6. Quality 是否新增 DFIG/PLL/Matrix 等领域判断？→ reject

---

## 8. Agent 闭环（v3）

```
Extract → Parser → Lowering (+ semantic + Rule Engine) → Typed IR
    → CodeGen (+ Typed Stub) → Quality → Golden
    → batch: SUCCESS | DEGRADED | FAILED（见 §2.4 --mode）
    → (失败) 仅 Parser/Lowering 或 IR Patch；禁止 Generator/Quality 越权
```

**Planner** = **Lowering + Rule Engine**（≠ v2.5 的 `build_ir()` 行文本包装）。

---

## 9. 一句话总结（README / PR 模板）

1. **Parser 是唯一语法入口。**
2. **Lowering 是唯一语义入口**（AI semantic 也在这里生效）；**恢复语义到 IR，不急于恢复实现。**
3. **IR 是唯一事实源**；Generator 只打印 IR；Quality 只提升可读性。
4. **SubVI = CALL IR + Resolver**；缺依赖 ≠ Lowering 失败。
5. **Dev：`SUCCESS | DEGRADED`；CI：`SUCCESS | FAILED`（无 DEGRADED）。**
6. **Dependency First**：先 Top callee 工具 VI，再业务 VI。
7. **统计 Primary Lowering 失败**；`UnavailableRef` 仅为 propagation。

---

## 10. 相关文档

- [转换框架说明.md](./转换框架说明.md) — 批量编排、COM、Quality Pipeline 工程细节
- [COM批量非阻塞与VI错误处理优化方案.md](./COM批量非阻塞与VI错误处理优化方案.md) — 可靠性（与 v3 正交）
