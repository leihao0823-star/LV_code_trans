# C 后端 Case/Loop 结构降低设计（M4 阶段2）

状态：**大部分已实施**（2026-07-11），依据 `scripts/c_coverage_report.py` 对 77 个真实 IR 的统计。

| 步骤 | 状态 | 实现位置 |
|------|------|---------|
| 步骤1 结构树重建 | ✅ 完成 | `lv_trans/ir/structure_pass.py`（fold_structures，缺indent安全跳过） |
| 步骤2 隧道降级 | ✅ 子集完成 | `c_gen._lower_tunnels`：append→循环数组写/Case标量写；tis读→提升变量+TODO |
| 步骤2 接线解析 | ⛔ 阻塞 | 隧道输入的connectTo语料随 output/ 清空丢失，待批量转换重建语料 |
| 步骤3 C 发射 | ✅ 完成 | `c_gen._emit_structure_c`：for/if-else/else-if链；字符串帧整块注释 |
| 输出接线（增补） | ✅ 完成 | `ter_X.connectTo(ctl_Y.t)` → `*param = ter_X;`（端子归一化匹配） |
| 验收量化 | ⛔ 阻塞 | 语料丢失，coverage 脚本待重建 output/ 后复测 |

## 现状与量化依据

当前 C 后端可翻译覆盖率 78.6%（剔除结构标记口径）。剩余兜底的主体：

| 归因 | 行数 | 说明 |
|------|------|------|
| tunnel_ref | 1688 | 其中 `Tunnel.append(v)` ~816、`x = Tunnel.tis[k]` 为主 |
| diagram_structure | 1114 | `with CaseStructure_N.diagrams[k]`、`addForLoop(...)` 等结构标记 |
| vicluster | 638 | 匿名 Bundle/Unbundle 与嵌套形式（Named 系列已映射） |
| unresolved_subvi | 456 | 依赖 SDK 签名解析，非 C 后端问题 |
| viarray | 390 | array_size/subset 等在裸 C 无安全等价物 |

tunnel_ref 与 diagram_structure 合计 ~62%，且相互依附：隧道只存在于结构边界，
**脱离结构降低单独翻译隧道会产出语义错误的 C**（已验证不做猜测性实现）。

## 伪代码中的结构形态（语料实测）

```python
ForLoop_1 = main_diagram.addForLoop(N=None, Label="For Loop", size=(w,h), position=(x,y))
with ForLoop_1.diagram as diagram_2:
    ter_A = Tunnel_100.tis[1]        # 入口隧道读（循环不变量或自动索引）
    ...
    Tunnel_200.append(ter_B)          # 出口隧道写（indexing → 数组输出）

CaseStructure_3 = diagram_2.addCaseStructure(selector=ter_S, FrameNames=[False,True])
with CaseStructure_3.diagrams[0] as diagram_4:   # False 分支
    ...
with CaseStructure_3.diagrams[1] as diagram_5:   # True 分支
    ...
```

## 降低方案（分三步落地）

### 步骤1：结构树重建（IR 层，语言无关）
`_parse_body` 已保留 indent；新增 pass 将扁平 body 按
`addForLoop/addCaseStructure` 声明 + `with X as diagram_N:` 配对折叠为带 children 的
FOR/CASE 节点：
- FOR 节点 attrs: `{loop_id, count_expr(N=), tunnels_in: {tid: expr}, tunnels_out: [tid]}`
- CASE 节点 attrs: `{selector, frames: [name...]}`，children 按 diagrams[k] 分组
- 声明行与 with 行折叠后消失（不再进 codegen）

### 步骤2：隧道语义解析
- `Tunnel_X.tis[k]`（结构内读）→ 结构外对应 wire 的变量名；建 tunnel_id → 源表达式映射
  （声明行的 connectTo/入参推导；缺失时该结构整体降级为注释块并记 lowering report）
- `Tunnel_X.append(v)`：
  - 循环体内（indexing tunnel）→ C 侧 `out_X[i] = v;`（需数组长度=迭代次数 N）
  - case 分支内（同一 tunnel 各分支各 append 一次）→ 分支内 `out_X = v;`（标量语义）

### 步骤3：C 发射
- FOR → `for (int i = 0; i < N; i++) { ... }`，出口隧道先声明 `double out_X[N];`
- CASE FrameNames=[False,True] → `if (!(sel)) {...} else {...}`；
  多帧/字符串帧 → `switch`/`if-else if` 链
- 无法解析隧道的结构：整块保持注释 + lowering report 记录（延续"不静默生成错误C"原则）

## 验收口径

- `scripts/c_coverage_report.py` 的 translatable coverage ≥ 90%（tunnel_ref + diagram_structure 归零或转为结构化输出）
- `tests/test_c_gen_real_ir.py` 保持零残留；新增含 ForLoop/Case 的真实 IR fixture
- 回归：python 路径行为不变（结构树 pass 只挂 C 路径，或对 python 透明）

## 明确不做

- viarray.array_size 等指针上无安全等价物的 API（保持可见注释）
- 猜测性 shift register 状态发射（语料无真实样本）
