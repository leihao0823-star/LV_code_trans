# LabVIEW 转 Python 实现指南（分阶段）

## 总体路线

```
阶段1：实现单个VI的真实正确转换
  目标：跑通完整管线，产出一份可运行、可验证的Python代码
  产出：Parser + SemanticAnalyzer + IRBuilder + PythonCodeGen + 验证流程
       ↓
阶段2：实现多个VI批量正确转换，积累SDK库
  目标：从1个扩展到N个，子VI签名/枚举/数据类/辅助函数全部复用
  产出：ProjectScanner + DependencyGraph + SDK库 + 批量管线
```

---

# 阶段1：实现单个VI的真实正确转换

## 阶段1目标

```
输入: 一个VI文件路径
输出: 一个可运行的.py文件
要求: 
  - 代码逻辑与原始VI一致
  - 参数顺序经过连线板验证
  - 变量有语义名称（不是ter_XXXX）
  - 类型推断经过验证
  - 运行结果正确
```

## 阶段1完整步骤

### 步骤1.1：获取伪代码

```
工具: get_labview_vi_content
参数: vi_path, need_pic=True

输出: viscriptpy伪代码字符串

做什么:
  调用工具，获取伪代码，保存到变量中

截图保存到:
  C:/Users/{user}/Desktop/my_project/vi_pics/{VI名}/diagram.png
```

### 步骤1.2：Parser解析伪代码为AST

```
工具: 无（自动执行Parser代码）
输入: 步骤1.1的伪代码字符串
输出: VI_AST对象

做什么:
  用正则解析伪代码，提取三类信息:

  A. 前面板控件
     正则匹配: panel.addNumericControl / addControl / addArray / addRing / addCluster / addErrorCluster
     提取: label, dtype, is_indicator, default_value
     对于Ring: 提取 ringNames, ringValues
     对于Cluster: 标记为待展开（子控件需要从后续行中收集）
     对于Array: 提取 dim, dtype

  B. 程序框图操作
     正则匹配:
       vibridge.subvi(r"path/XXX.vi", ...)        → SUBVI_CALL
       vibridge.polymorphicSubVI(r"path/XXX.vi", ...) → POLYMORPHIC_SUBVI_CALL
       vicluster.NamedUnbundle(obj, [fields])      → NAMED_UNBUNDLE
       vicluster.NamedBundle(obj, {fields})        → NAMED_BUNDLE
       vicluster.Bundle(val1, val2)                → BUNDLE
       viarray.index_array(arr, idx1, idx2)        → INDEX_ARRAY
       viarray.build_array(val1, val2)             → BUILD_ARRAY
       viarray.replace_array_subset(arr, idx, val) → REPLACE_SUBSET
       viarray.initialize_array(val, (size))       → INIT_ARRAY
       vibridge.func("Scan Value", ...)            → SCAN_VALUE
       vibridge.mergeErrors(...)                   → MERGE_ERRORS
       vilogic.Select(cond, a, b)                  → SELECT
       .astype('I32')                              → TYPE_CAST
       ter_A = ter_B + ter_C                       → ARITHMETIC
       ter_A = ter_B > ter_C                       → COMPARISON
       Constant_XXX = ... .Constant(...)           → CONSTANT
       addForLoop(...) + with ... diagram          → FOR_LOOP（递归解析循环体）
       addCaseStructure(...) + with ... diagrams   → CASE（递归解析各分支）

  C. 子VI依赖路径
     正则匹配: r"([^"]+/.vi)"
     去重后存入 AST.subvi_dependencies

  D. 连线板顺序
     正则匹配: VI.connectorPane.connectControls([...])
     提取控件引用顺序
```

#### 步骤1.2的产出数据结构

```python
@dataclass
class VI_AST:
    vi_path: str
    vi_name: str
    
    # 前面板
    input_controls: List[ControlNode]    # is_indicator=False
    output_controls: List[ControlNode]   # is_indicator=True
    
    # 程序框图
    operations: List[OpNode]             # 按伪代码出现顺序
    
    # 依赖
    subvi_dependencies: List[str]        # 子VI路径（去重）
    
    # 连线板
    connector_pane_order: List[str]      # 控件引用顺序

@dataclass
class ControlNode:
    label: str
    control_type: str      # "Numeric", "String", "Array", "Cluster", "Ring", "ErrorCluster"
    is_indicator: bool
    data_type: IRType
    default_value: Any
    children: List[ControlNode]   # Cluster的子控件

@dataclass
class OpNode:
    op_kind: OpKind         # SUBVI_CALL, NAMED_UNBUNDLE, ARITHMETIC, FOR_LOOP, ...
    result_vars: List[str]  # 输出变量名
    inputs: List[str]       # 输入变量名/值
    attrs: Dict[str, Any]   # 额外属性
    
    # 子VI调用特有
    subvi_path: Optional[str]
    polymorphic_selection: Optional[int]
    
    # 控制流特有
    body_ops: Optional[List[OpNode]]              # FOR_LOOP循环体
    case_branches: Optional[Dict[str, List[OpNode]]]  # CASE各分支

class OpKind(Enum):
    SUBVI_CALL = "SUBVI_CALL"
    POLYMORPHIC_SUBVI_CALL = "POLYMORPHIC_SUBVI_CALL"
    NAMED_UNBUNDLE = "NAMED_UNBUNDLE"
    NAMED_BUNDLE = "NAMED_BUNDLE"
    BUNDLE = "BUNDLE"
    INDEX_ARRAY = "INDEX_ARRAY"
    BUILD_ARRAY = "BUILD_ARRAY"
    REPLACE_SUBSET = "REPLACE_SUBSET"
    INIT_ARRAY = "INIT_ARRAY"
    SCAN_VALUE = "SCAN_VALUE"
    MERGE_ERRORS = "MERGE_ERRORS"
    SELECT = "SELECT"
    TYPE_CAST = "TYPE_CAST"
    ARITHMETIC = "ARITHMETIC"
    COMPARISON = "COMPARISON"
    CONSTANT = "CONSTANT"
    FOR_LOOP = "FOR_LOOP"
    CASE = "CASE"
```

### 步骤1.3：获取所有子VI的连线板信息

```
工具: get_subvi_info（对每个唯一子VI路径调用一次）
输入: AST.subvi_dependencies中的每个路径
输出: 每个子VI的函数原型 + 控件类型 + 枚举值

做什么:
  1. 从AST.subvi_dependencies提取唯一路径列表
  2. 对每个路径调用 get_subvi_info(vi_path, need_pic=False)
  3. 解析返回文本，提取:

     a. Function Prototype行
        示例: NameValueArray_out,DBL,index_of_element,error_out=vibridge.subvi(r".../StarSim_File_GetDBL.vi",NameValueArray,Name,error_in__no_error_)
        提取: 
          参数列表: [NameValueArray, Name, error_in__no_error_]
          返回值列表: [NameValueArray_out, DBL, index_of_element, error_out]

     b. 控件类型信息（从Call Example中）
        示例: ctl_DBL=panel.addNumericControl(data=0.0,...,label="DBL",dtype="double")
        提取: 参数名→类型的映射

     c. Ring枚举值（从Call Example中）
        示例: ctl_type=panel.addRing(ringNames=["voltage source",...],ringValues=[0,1,...])
        提取: 完整枚举名→值映射

     d. Cluster内部结构（从Call Example中）
        示例: ctl_circuit_element=panel.addCluster(...), _.panel.addRing(label="type",...)
        提取: Cluster字段名和类型

  4. 存入 subvi_info_cache:
     {
       "D://...//StarSim_File_GetDBL.vi": SubVISignature(
         path="...",
         params=[ParamSignature(name="NameValueArray", type=CLUSTER, ...), ...],
         returns=[ParamSignature(name="DBL", type=F64), ...],
       ),
       ...
     }
```

#### 步骤1.3的产出数据结构

```python
@dataclass
class ParamSignature:
    """子VI参数签名"""
    name: str
    label: str               # 控件标签名
    type: IRType
    default_value: Any
    is_indicator: bool

@dataclass 
class SubVISignature:
    """子VI完整签名"""
    path: str
    description: str
    params: List[ParamSignature]       # 按连线板顺序
    returns: List[ParamSignature]      # 按连线板顺序
    
    # 提取的枚举定义（如果参数中有Ring）
    enums: Dict[str, Dict[str, int]]  # {枚举标签: {变体名: 值}}
    
    # 提取的Cluster定义（如果参数中有Cluster）
    clusters: Dict[str, Dict[str, IRType]]  # {Cluster标签: {字段名: 类型}}
```

### 步骤1.4：连线板验证 + 参数纠偏

```
工具: 无（AI比对）
输入: AST中的子VI调用节点 + subvi_info_cache
输出: 参数纠偏映射表 + 验证报告

做什么:
  对AST中每个SUBVI_CALL / POLYMORPHIC_SUBVI_CALL节点:

  1. 从节点中提取:
     - subvi_path
     - 伪代码中的参数列表: op.inputs
     - 伪代码中的返回值列表: op.result_vars

  2. 从subvi_info_cache中获取:
     - 连线板参数列表: signature.params
     - 连线板返回值列表: signature.returns

  3. 逐位置比对:
     伪代码 inputs[0]  ←→  连线板 params[0]
     伪代码 inputs[1]  ←→  连线板 params[1]
     ...
     伪代码 result_vars[0]  ←→  连线板 returns[0]
     伪代码 result_vars[1]  ←→  连线板 returns[1]
     ...

  4. 生成纠偏映射:
     {
       "subvi_path": "D://...//StarSim_Trans_ComponentsBundel.vi",
       "param_fixes": {
         0: {"pseudocode_var": "type", "connector_name": "component_name", "need_swap": True},
         1: {"pseudocode_var": "From", "connector_name": "Current_Edge_Index", "need_swap": True},
         ...
       },
       "return_fixes": {
         0: {"pseudocode_var": "circuit_element", "connector_name": "Next_Edge_index", "need_swap": True},
         1: {"pseudocode_var": "Next_Edge_index", "connector_name": "circuit_element", "need_swap": True},
       }
     }

  5. AI歧义消解:
     当伪代码变量名与连线板参数名不匹配时:
     - 名称相似（如 "error_in" vs "error in (no error)"）→ AI确认是同一参数
     - 名称完全不同 → AI分析上下文判断对应关系
     - AI无法判断 → 标记为 "需人工确认"，不自动纠偏

  6. 生成验证报告:
     每个子VI一个条目:
     ✅ 参数顺序一致
     ⚠️ 参数名不同但语义相同（已自动映射）
     ❌ 参数顺序不一致（已生成纠偏映射）
     ❓ 无法确认（需人工介入）
```

### 步骤1.5：变量语义追踪 + 命名

```
工具: 无（AI推断）
输入: AST的操作序列 + subvi_info_cache + 纠偏映射
输出: 变量语义映射表（ter_XXXX → 语义名+类型）

做什么:
  对AST中每个 ter_XXXX 变量:

  A. 找到首次赋值位置
     遍历所有OpNode，找到 result_vars 中包含该变量名的操作

  B. 根据赋值来源推断语义:

     来源1: 子VI调用的返回值
       ter_324A = subvi("GetDBL.vi", model_data, "MachineIndex", error_in).returns[1]
       → 查连线板: returns[1].label = "DBL"
       → 查调用时参数: inputs[1] = "MachineIndex"
       → AI推断: 这是MachineIndex对应的DBL值
       → 语义名: machine_index, 类型: F64

     来源2: NamedUnbundle的返回值
       ter_2176 = NamedUnbundle(MachineCluster, ["MachineType", "NumOfVal", ...]).results[0]
       → 字段名: "MachineType"
       → 语义名: machine_type, 类型: 从MachineCluster的字段类型推断

     来源3: 算术运算
       ter_1EAD = ter_1A5F - ter_1A6D
       → 递归追踪 ter_1A5F = val_Lq, ter_1A6D = val_Rs
       → 规则命名: lq_minus_rs 或 AI推断: ld_minus_lq（如果追踪到的是Ld和Lq）

     来源4: ForLoop输出
       ter_046C = ForLoop输出数组
       → 追踪循环体: 每次迭代从model_tags中提取参数值
       → AI推断: model_tags是PMSM参数标签 → 输出数组是[Ld, Lq, Rs, ...]
       → 后续 ter_1A5F = index_array(ter_046C, 1) → val_Lq

     来源5: 常量
       Constant_ter_19AC = Constant(default_machine_info)
       → 语义名: default_machine_info

  C. 生成变量语义映射:
     {
       "ter_324A": {"semantic_name": "machine_index", "type": "F64", "source": "GetDBL.vi returns[1]", "description": "从Model中获取的MachineIndex"},
       "ter_2176": {"semantic_name": "machine_type", "type": "U16", "source": "NamedUnbundle MachineCluster[0]", "description": "电机类型枚举值"},
       "ter_1A5F": {"semantic_name": "val_Lq", "type": "F64", "source": "ForLoop output[1]", "description": "q轴电感"},
       "ter_1EAD": {"semantic_name": "ld_minus_lq", "type": "F64", "source": "val_Ld - val_Lq", "description": "d轴与q轴电感差值"},
       ...
     }

  D. AI在此步骤的核心判断:
     - 子VI返回值的语义: 需要结合参数值和领域知识推断
     - ForLoop迭代结果的语义: 需要理解model_tags的业务含义
     - 运算结果的业务命名: 需要领域知识（如 omega=PolePairs×2π）
```

### 步骤1.6：枚举和Cluster补全

```
工具: 无（基于步骤1.3的缓存数据）
输入: subvi_info_cache中的枚举和Cluster定义
输出: 完整的枚举定义 + Cluster定义

做什么:

  A. 枚举补全
     从subvi_info_cache中收集所有Ring控件的枚举定义
     去重合并（相同ringNames的视为同一枚举）
     生成Python枚举类:

     class ComponentTypeEnum:
         VOLTAGE_SOURCE = 0
         TRANSFORMER_LEG = 1
         CAPACITOR = 2
         RESISTOR = 5
         ...
         AMMETER = 100    # ← 伪代码中可能只用到21，连线板显示实际是100

  B. Cluster补全
     从subvi_info_cache中收集所有Cluster控件的字段定义
     从伪代码中也收集Cluster定义（连线板可能不完整）
     合并两者（以连线板为准，伪代码补充）
     生成Python dataclass:

     @dataclass
     class CircuitElement:
         type: int = 0           # Ring枚举
         edge_index: int = 0
         from_node: int = 0
         to_node: int = 0
         tree_edge: bool = False
         values: List[float] = field(default_factory=list)
         component_name: str = ""
```

### 步骤1.7：生成增强AST

```
工具: 无
输入: VI_AST + 纠偏映射 + 变量语义映射 + 枚举/Cluster定义
输出: EnrichedVI_AST

做什么:
  将步骤1.4-1.6的所有结果合并到AST中:

  1. 修正子VI调用的参数顺序（使用纠偏映射）
  2. 替换ter_XXXX为语义名（使用变量语义映射）
  3. 修正类型推断（使用连线板验证后的正确类型）
  4. 添加完整枚举和Cluster定义
  5. 附加验证报告
```

### 步骤1.8：IR生成

```
工具: 无（自动执行）
输入: EnrichedVI_AST
输出: IRFunction

做什么:
  将增强AST中的每个OpNode转换为IROp:

  OpKind.SUBVI_CALL → IROpKind.CALL
    - 参数顺序使用纠偏后的正确顺序
    - 参数类型使用连线板的正确类型
    - 函数名使用语义名

  OpKind.NAMED_UNBUNDLE → IROpKind.UNBUNDLE
    - 字段名和类型从Cluster定义中获取

  OpKind.ARITHMETIC → IROpKind.ARITH
    - 操作数使用语义名
    - 结果类型通过类型提升规则推断

  OpKind.FOR_LOOP → IROpKind.FOR_LOOP
    - 递归转换循环体

  OpKind.CASE → IROpKind.CASE
    - 递归转换各分支

  ... 每个OpKind对应一个IROpKind

  生成IRFunction:
    name = VI的语义名
    params = 从input_controls推导（使用语义名和正确类型）
    returns = 从output_controls推导（使用语义名和正确类型）
    body = 转换后的IROp列表
```

### 步骤1.9：Python代码生成

```
工具: write_file
输入: IRFunction + 枚举定义 + Cluster定义
输出: .py文件

做什么:
  1. 生成文件头（文档字符串、import）
  2. 生成枚举类（从步骤1.6）
  3. 生成dataclass（从步骤1.6）
  4. 生成辅助函数（对应子VI，从步骤1.3的签名推导）
  5. 生成主函数（从IRFunction推导）
  6. 生成测试代码（if __name__ == "__main__"）

  代码生成规则（每个IROpKind对应一段Python模板）:

  IROpKind.CALL:
    {results} = {callee_name}({args})

  IROpKind.UNBUNDLE:
    {result} = {source}.{field_name}

  IROpKind.BUNDLE:
    {result} = copy.deepcopy({source})
    {result}.{field} = {value}

  IROpKind.ARITH:
    {result} = {left} {op} {right}

  IROpKind.FOR_LOOP:
    for i in range({n}):
        {body}

  IROpKind.CASE:
    if {selector}:
        {true_branch}
    else:
        {false_branch}

  ... 每个IROpKind一个模板
```

### 步骤1.10：运行验证

```
工具: exec
输入: 生成的.py文件
输出: 运行结果

做什么:
  1. 运行: python -X utf8 {filename}.py
  2. 检查是否有运行时错误
  3. 如果有错误:
     a. 分析错误信息
     b. 定位问题来源（是Parser错误？语义追踪错误？代码生成错误？）
     c. 回到对应步骤修复
     d. 重新生成代码并运行
  4. 循环直到运行通过
```

### 步骤1.11：结果验证

```
工具: 无（AI判断）
输入: 运行通过的输出
输出: 验证结论

做什么:
  1. 检查输出是否合理（如MachineInfo的Para数组长度是否正确）
  2. 对比伪代码的预期行为
  3. 检查关键计算值（如DQ变换的结果是否合理）
  4. 如果发现问题，回到对应步骤修复

  验证清单:
    □ 输出控件数量与VI前面板一致
    □ 子VI调用参数顺序与连线板一致
    □ 枚举值完整且正确
    □ Cluster字段完整且类型正确
    □ 关键计算结果合理
    □ 无运行时错误
```

## 阶段1的工具调用汇总

| 步骤 | 工具 | 次数 | 作用 |
|------|------|------|------|
| 1.1 | get_labview_vi_content | 1 | 获取伪代码 |
| 1.3 | get_subvi_info | M（子VI数） | 获取连线板信息 |
| 1.9 | write_file | 1+ | 保存Python代码 |
| 1.10 | exec | 1+ | 运行验证 |

## 阶段1的AI参与点

| 步骤 | AI做什么 | 不可自动化的原因 |
|------|---------|----------------|
| 1.4 | 子VI参数歧义消解 | 变量名不匹配时需AI判断是否为同一参数 |
| 1.5 | 变量语义命名 | ter_XXXX需结合领域知识推断业务含义 |
| 1.5 | ForLoop迭代结果语义 | 需理解model_tags的业务含义 |
| 1.5 | 运算结果命名 | 如omega=PolePairs×2π需领域知识 |
| 1.11 | 结果合理性判断 | 需要领域知识判断输出是否正确 |

---
---

# 阶段2：实现多个VI批量正确转换，积累SDK库

## 阶段2目标

```
输入: 一个项目目录（包含N个VI文件）
输出: N个可运行的.py文件 + 一个SDK库（枚举、数据类、辅助函数）
要求:
  - 按拓扑顺序转换，被依赖的先转换
  - 子VI签名、枚举、数据类、辅助函数全部复用，不重复定义
  - SDK库持续积累，后续项目可直接引用
```

## 阶段2的前提

```
阶段1已完成，以下组件可用:
  ✅ Parser: 能将伪代码解析为VI_AST
  ✅ SemanticAnalyzer: 能验证+纠偏+语义追踪
  ✅ IRBuilder: 能将增强AST转为Typed IR
  ✅ PythonCodeGen: 能从IR生成Python代码
  ✅ 验证流程: 能运行并检查结果
```

## 阶段2新增组件

```
阶段2新增3个组件:

  1. ProjectScanner: 扫描项目目录，构建依赖图
  2. SDKLibrary: 积累和复用已转换的VI资源
  3. BatchPipeline: 串联所有组件，批量执行
```

## 阶段2完整步骤

### 步骤2.1：扫描项目目录

```
工具: exec（执行Python脚本扫描目录）
输入: 项目根目录路径
输出: 所有.vi文件路径列表

做什么:
  递归扫描目录，收集所有.vi文件路径

  扫描脚本:
    import os
    vi_files = []
    for dirpath, dirnames, filenames in os.walk(root_dir):
        for f in filenames:
            if f.endswith('.vi'):
                vi_files.append(os.path.join(dirpath, f))
    
  输出示例:
    [
      "D://project//StarSim//Trans//PMSMMachineProcess.vi",
      "D://project//StarSim//Trans//BLDCMachineProcess.vi",
      "D://project//StarSim//Trans//MachineDispatcher.vi",
      "D://project//StarSim//Circuit//CircuitSolver.vi",
      "D://project//StarSim//FileFormat//GetDBL.vi",
      "D://project//StarSim//Utility//StringToNum.vi",
      ... (共3000个)
    ]
```

### 步骤2.2：获取所有VI的伪代码

```
工具: get_labview_vi_content（对每个VI调用）
输入: 步骤2.1的VI路径列表
输出: {vi_path: pseudocode} 的映射

做什么:
  对每个VI调用 get_labview_vi_content(vi_path, need_pic=False)
  
  ⚠️ 可并行调用: 一次function_calls中传入多个

  存储:
    pseudocode_cache = {
      "D://project//StarSim//Trans//PMSMMachineProcess.vi": "伪代码...",
      "D://project//StarSim//Trans//BLDCMachineProcess.vi": "伪代码...",
      ...
    }
```

### 步骤2.3：提取所有子VI依赖，构建依赖图

```
工具: 无（自动执行）
输入: pseudocode_cache
输出: DependencyGraph

做什么:

  A. 对每个VI的伪代码，正则提取子VI路径:
     pattern = r'r"([^"]+/.vi)"'
     
     生成原始依赖:
       raw_deps = {
         "PMSMMachineProcess.vi": ["GetDBL.vi", "GetElement.vi", "ComponentsBundel.vi", ...],
         "BLDCMachineProcess.vi": ["GetDBL.vi", "GetElement.vi", "ComponentsBundel.vi", ...],
         "MachineDispatcher.vi": ["PMSMMachineProcess.vi", "BLDCMachineProcess.vi", ...],
         ...
       }

  B. 分类:
     project_vis = 在步骤2.1的VI列表中的 → 需要转换
     library_vis = 不在列表中的 → 只需获取连线板信息
     
     示例:
       project_vis = ["PMSMMachineProcess.vi", "BLDCMachineProcess.vi", "MachineDispatcher.vi", ...]
       library_vis = ["StarSim_File_GetDBL.vi", "StarSim_File_GetElement.vi", ...]  (不在项目目录中)

  C. 构建项目内依赖图（只考虑project_vis之间的依赖）:
     
     MachineDispatcher.vi → PMSMMachineProcess.vi
     MachineDispatcher.vi → BLDCMachineProcess.vi
     
     PMSMMachineProcess.vi → (无项目内依赖)
     BLDCMachineProcess.vi → (无项目内依赖)

  D. 拓扑排序:
     Level 0: [PMSMMachineProcess.vi, BLDCMachineProcess.vi, CircuitSolver.vi, ...]
     Level 1: [MachineDispatcher.vi]
     
     转换顺序: Level 0 → Level 1 → ...
```

#### 步骤2.3的产出数据结构

```python
@dataclass
class DependencyGraph:
    """项目依赖图"""
    
    # 所有VI节点
    nodes: Dict[str, VINode]       # vi_path → VINode
    
    # 分类
    project_vi_paths: List[str]    # 需要转换的VI
    library_vi_paths: List[str]    # 库VI（只需连线板信息）
    
    # 拓扑排序结果
    levels: Dict[int, List[str]]   # level → [vi_paths]
    conversion_order: List[str]    # 按转换顺序排列的VI路径列表

@dataclass
class VINode:
    vi_path: str
    is_project_vi: bool
    callees: List[str]      # 调用的子VI路径（全部）
    callers: List[str]      # 被谁调用
    level: int              # 拓扑层级
```

### 步骤2.4：SDK库初始化

```
工具: 无
输入: DependencyGraph.library_vi_paths
输出: SDKLibrary（初始状态，包含库VI的签名信息）

做什么:

  A. 对所有库VI获取连线板信息:
     对 library_vi_paths 去重后，逐个调用 get_subvi_info
     
     ⚠️ 可并行调用

  B. 解析连线板信息，生成SubVISignature（复用阶段1步骤1.3的逻辑）

  C. 存入SDK库:
     
     sdk = SDKLibrary()
     
     # 子VI签名
     sdk.subvi_signatures = {
       "GetDBL.vi": SubVISignature(...),
       "GetElement.vi": SubVISignature(...),
       ...
     }
     
     # 从签名中提取枚举定义
     sdk.enums = {
       "ComponentTypeEnum": {"VOLTAGE_SOURCE": 0, "CAPACITOR": 2, ...},
       "PostfixEnum": {"A": 0, "B": 1, ...},
       ...
     }
     
     # 从签名中提取Cluster定义
     sdk.clusters = {
       "CircuitElement": {"type": INT, "edge_index": INT, ...},
       "MachineInfoData": {"Type": INT, "Para": ARRAY(F64), ...},
       ...
     }
     
     # 从签名中生成辅助函数
     sdk.helper_functions = {
       "GetDBL.vi": "def get_dbl_from_model(...): ...",
       "GetElement.vi": "def get_element_from_model(...): ...",
       ...
     }
```

#### SDKLibrary数据结构

```python
@dataclass
class SDKLibrary:
    """SDK库：积累和复用已转换VI的资源"""
    
    # 子VI签名（连线板信息）
    subvi_signatures: Dict[str, SubVISignature] = field(default_factory=dict)
    
    # 枚举定义（全局唯一）
    enums: Dict[str, Dict[str, int]] = field(default_factory=dict)
    # key: 枚举类名, value: {变体名: 值}
    
    # Cluster定义（全局唯一）
    clusters: Dict[str, Dict[str, IRType]] = field(default_factory=dict)
    # key: Cluster类名, value: {字段名: 类型}
    
    # 辅助函数（库VI的Python实现）
    helper_functions: Dict[str, str] = field(default_factory=dict)
    # key: 子VI路径, value: Python函数代码
    
    # 已转换VI的IR（项目VI转换后存入）
    converted_functions: Dict[str, IRFunction] = field(default_factory=dict)
    # key: VI路径, value: IRFunction
    
    # 已转换VI的Python函数（项目VI转换后存入）
    converted_python: Dict[str, str] = field(default_factory=dict)
    # key: VI路径, value: Python函数代码
    
    # ---- SDK操作方法 ----
    
    def get_subvi_signature(self, vi_path: str) -> Optional[SubVISignature]:
        """获取子VI签名，优先从缓存查找"""
        # 1. 查 subvi_signatures（库VI）
        if vi_path in self.subvi_signatures:
            return self.subvi_signatures[vi_path]
        # 2. 查 converted_functions（已转换的项目VI）
        if vi_path in self.converted_functions:
            func = self.converted_functions[vi_path]
            # 从IRFunction生成SubVISignature
            return self._ir_func_to_signature(func)
        return None
    
    def get_or_create_enum(self, label: str, ring_names: List[str], ring_values: List[int]) -> str:
        """获取或创建枚举，避免重复定义"""
        # 检查是否已存在相同枚举
        for enum_name, variants in self.enums.items():
            if list(variants.keys()) == ring_names and list(variants.values()) == ring_values:
                return enum_name  # 已存在，返回名称
        
        # 不存在，创建新枚举
        enum_name = label.replace(" ", "").replace("(", "").replace(")", "")
        self.enums[enum_name] = dict(zip(ring_names, ring_values))
        return enum_name
    
    def get_or_create_cluster(self, label: str, fields: Dict[str, IRType]) -> str:
        """获取或创建Cluster定义，避免重复定义"""
        # 检查是否已存在字段结构相同的Cluster
        for cluster_name, existing_fields in self.clusters.items():
            if self._fields_match(existing_fields, fields):
                return cluster_name  # 已存在，返回名称
        
        # 不存在，创建新Cluster
        cluster_name = label.replace(" ", "") + "Data"
        self.clusters[cluster_name] = fields
        return cluster_name
    
    def add_converted_vi(self, vi_path: str, ir_func: IRFunction, python_code: str):
        """将已转换的VI加入SDK库"""
        self.converted_functions[vi_path] = ir_func
        self.converted_python[vi_path] = python_code
        
        # 同时将此VI的签名加入subvi_signatures
        # 这样后续VI调用此VI时，可以获取其连线板信息
        sig = self._ir_func_to_signature(ir_func)
        self.subvi_signatures[vi_path] = sig
    
    def _ir_func_to_signature(self, ir_func: IRFunction) -> SubVISignature:
        """从IRFunction生成SubVISignature"""
        params = [
            ParamSignature(name=p.name, label=p.name, type=p.ty, default_value=None, is_indicator=False)
            for p in ir_func.params
        ]
        returns = [
            ParamSignature(name=r.name, label=r.name, type=r.ty, default_value=None, is_indicator=True)
            for r in ir_func.returns
        ]
        return SubVISignature(
            path=ir_func.name,
            description="",
            params=params,
            returns=returns
        )
    
    def _fields_match(self, a: Dict[str, IRType], b: Dict[str, IRType]) -> bool:
        """判断两个Cluster的字段结构是否相同"""
        if set(a.keys()) != set(b.keys()):
            return False
        for key in a:
            if a[key].kind != b[key].kind:
                return False
        return True
    
    def export_enums_py(self) -> str:
        """导出枚举定义为Python代码"""
        lines = []
        for enum_name, variants in self.enums.items():
            lines.append(f"class {enum_name}:")
            for variant_name, value in variants.items():
                safe_name = variant_name.upper().replace(" ", "_").replace("(", "").replace(")", "").replace(":", "_")
                lines.append(f"    {safe_name} = {value}")
            lines.append("")
        return "/n".join(lines)
    
    def export_clusters_py(self) -> str:
        """导出Cluster定义为Python dataclass代码"""
        lines = ["from dataclasses import dataclass, field", "from typing import List, Dict, Optional, Any", ""]
        for cluster_name, fields in self.clusters.items():
            lines.append(f"@dataclass")
            lines.append(f"class {cluster_name}:")
            if not fields:
                lines.append("    pass")
            else:
                for field_name, field_type in fields.items():
                    py_type = self._ir_type_to_python(field_type)
                    default = self._default_for_type(field_type)
                    safe_name = field_name.replace(" ", "_").replace("(", "").replace(")", "")
                    lines.append(f"    {safe_name}: {py_type} = {default}")
            lines.append("")
        return "/n".join(lines)
    
    def export_helpers_py(self) -> str:
        """导出辅助函数为Python代码"""
        lines = []
        for vi_path, code in self.helper_functions.items():
            lines.append(f"# 对应子VI: {vi_path}")
            lines.append(code)
            lines.append("")
        return "/n".join(lines)
```

### 步骤2.5：按拓扑顺序逐VI转换

```
工具: 阶段1的全部步骤
输入: conversion_order + SDKLibrary
输出: 每个VI的Python代码 + 更新后的SDKLibrary

做什么:
  按拓扑排序结果，从Level 0开始，逐层转换:

  for level in sorted(dep_graph.levels.keys()):
      for vi_path in dep_graph.levels[level]:
          
          # ---- 复用阶段1的步骤 ----
          
          # 1.2 Parser（自动，结果已在步骤2.2中获取伪代码）
          ast = Parser.parse(vi_path, pseudocode_cache[vi_path])
          
          # 1.3 获取子VI连线板信息 → 从SDK库查找，不存在才调用get_subvi_info
          for subvi_path in ast.subvi_dependencies:
              if sdk.get_subvi_signature(subvi_path) is None:
                  # SDK中没有，调用get_subvi_info获取
                  subvi_sig = get_and_parse_subvi_info(subvi_path)
                  sdk.subvi_signatures[subvi_path] = subvi_sig
          
          # 1.4 连线板验证 + 参数纠偏
          fixes = SemanticAnalyzer.verify_params(ast, sdk)
          
          # 1.5 变量语义追踪 + 命名
          var_semantics = SemanticAnalyzer.trace_variables(ast, sdk)
          
          # 1.6 枚举和Cluster补全 → 优先从SDK库复用
          for ctrl in ast.input_controls + ast.output_controls:
              if ctrl.control_type == "Ring":
                  enum_name = sdk.get_or_create_enum(ctrl.label, ctrl.ring_names, ctrl.ring_values)
                  ctrl.attrs["enum_name"] = enum_name  # 标记使用的枚举名
              elif ctrl.control_type == "Cluster":
                  cluster_name = sdk.get_or_create_cluster(ctrl.label, ctrl.fields)
                  ctrl.attrs["cluster_name"] = cluster_name  # 标记使用的Cluster名
          
          # 1.7 生成增强AST
          enriched_ast = SemanticAnalyzer.enrich(ast, fixes, var_semantics)
          
          # 1.8 IR生成
          ir_func = IRBuilder.build(enriched_ast, sdk)
          
          # 1.9 Python代码生成
          python_code = PythonCodeGen.generate(ir_func, sdk)
          
          # 1.10 运行验证
          run_and_verify(python_code)
          
          # ---- 阶段2新增: 将转换结果存入SDK库 ----
          
          sdk.add_converted_vi(vi_path, ir_func, python_code)
          
          print(f"✅ 转换完成: {vi_path}")
          print(f"   SDK库当前状态: {len(sdk.subvi_signatures)}个签名, {len(sdk.enums)}个枚举, {len(sdk.clusters)}个Cluster")
```

### 步骤2.6：SDK库的关键复用逻辑

```
SDK库的核心价值: 转换过一次的资源，后续VI直接复用，不再重复分析。

复用场景1: 子VI签名
  ─────────────────────────────────────
  PMSMMachineProcess.vi 调用了 GetDBL.vi
  → 阶段1: 调用 get_subvi_info 获取签名，AI理解语义
  
  BLDCMachineProcess.vi 也调用了 GetDBL.vi
  → 阶段2: 直接从 sdk.subvi_signatures 获取，0次AI调用
  
  后续2998个VI如果也调用GetDBL.vi
  → 全部从SDK获取，0次额外AI调用
  
  节省: 1次AI理解 → 复用2999次

复用场景2: 枚举定义
  ─────────────────────────────────────
  PMSMMachineProcess.vi 定义了 ComponentTypeEnum
  → 存入 sdk.enums
  
  BLDCMachineProcess.vi 也需要 ComponentTypeEnum
  → sdk.get_or_create_enum() 发现已存在，直接返回枚举名
  → 生成的Python代码中 import 同一个枚举，不重复定义
  
  节省: 1次枚举定义 → 复用N次

复用场景3: Cluster定义
  ─────────────────────────────────────
  多个VI共享 MachineInfoData, CircuitElement 等Cluster
  → 第一个VI转换时创建，存入 sdk.clusters
  → 后续VI直接复用，不重复定义
  
  节省: 1次Cluster定义 → 复用N次

复用场景4: 辅助函数
  ─────────────────────────────────────
  多个VI都调用 GetDBL.vi → 生成 get_dbl_from_model() 函数
  → 第一个需要该函数的VI转换时，函数存入 sdk.helper_functions
  → 后续VI直接 import，不重复实现
  
  节省: 1次函数实现 → 复用N次

复用场景5: 已转换VI的函数签名
  ─────────────────────────────────────
  MachineDispatcher.vi 调用 PMSMMachineProcess.vi
  → PMSMMachineProcess 先转换完成，存入 sdk.converted_functions
  → MachineDispatcher 转换时，从SDK获取 PMSMMachineProcess 的签名
  → 无需再次调用 get_subvi_info 或 AI分析
  
  节省: 保证callee已存在，参数顺序正确

复用场景6: AI语义理解的复用
  ─────────────────────────────────────
  AI理解 PMSMMachineProcess 的语义模板:
    "从Model中提取PMSM参数 → 查找ABC相索引 → 创建ammeter → DQ变换 → 构建MachineInfo"
  
  BLDCMachineProcess 结构几乎相同（只是参数名不同）:
    → 复用PMSM的语义模板
    → AI只需微调差异部分（如BLDC没有Lq参数）
  
  节省: 1次AI深度理解 → 同类VI复用
```

### 步骤2.7：输出文件组织

```
output/
├── sdk/                           # SDK库（所有VI共享）
│   ├── __init__.py
│   ├── enums.py                   # 所有枚举定义（sdk.export_enums_py()）
│   ├── dataclasses.py             # 所有Cluster定义（sdk.export_clusters_py()）
│   └── helpers.py                 # 所有辅助函数（sdk.export_helpers_py()）
│
├── vi_modules/                    # 各VI的Python实现
│   ├── pmsm_machine_process.py    # PMSMMachineProcess.vi
│   ├── bldc_machine_process.py    # BLDCMachineProcess.vi
│   ├── machine_dispatcher.py      # MachineDispatcher.vi
│   └── ...
│
├── ir/                            # IR中间表示（可选，用于调试和C++/Rust后端）
│   ├── pmsm_machine_process.json
│   ├── bldc_machine_process.json
│   └── ...
│
└── tests/                         # 测试
    ├── test_pmsm.py
    ├── test_bldc.py
    ├── test_integration.py
    └── ...
```

每个VI模块文件的模板:

```python
"""
LabVIEW VI: PMSMMachineProcess.vi 的 Python 等效实现
"""

from sdk.enums import MachineTypeEnum, ComponentTypeEnum, PostfixEnum
from sdk.dataclasses import NameValue, CircuitElement, MachineInfoData, ...
from sdk.helpers import get_dbl_from_model, get_element_from_model, ...

# 如果调用了其他已转换的VI:
# from vi_modules.bldc_machine_process import bldc_machine_process

import copy
import math

def pmsm_machine_process(dt, machine_cluster, information, process_info, model_data, system_info, error_in=None):
    """对应VI: PMSMMachineProcess.vi"""
    # ... IR生成的代码
    pass

if __name__ == "__main__":
    # 测试代码
    pass
```

### 步骤2.8：集成验证

```
工具: exec + write_file
输入: 所有生成的.py文件
输出: 集成测试结果

做什么:

  A. 单元测试: 对每个VI模块运行测试
     python -X utf8 vi_modules/pmsm_machine_process.py
     python -X utf8 vi_modules/bldc_machine_process.py
     ...

  B. 集成测试: 测试VI间的调用关系
     编写 test_integration.py:
       from vi_modules.machine_dispatcher import machine_dispatcher
       from vi_modules.pmsm_machine_process import pmsm_machine_process
       
       def test_dispatcher_calls_pmsm():
           # 准备测试数据
           result = machine_dispatcher(...)
           # 验证内部是否正确调用了pmsm_machine_process
           ...

  C. SDK一致性测试:
     - 验证所有枚举定义唯一
     - 验证所有Cluster定义一致
     - 验证辅助函数签名与子VI连线板一致
```

## 阶段2的工具调用汇总

| 步骤 | 工具 | 次数 | 作用 |
|------|------|------|------|
| 2.1 | exec | 1 | 扫描目录 |
| 2.2 | get_labview_vi_content | N | 获取所有VI伪代码 |
| 2.4 | get_subvi_info | M（去重后库VI数） | 获取库VI连线板信息 |
| 2.5 | get_subvi_info | 按需（SDK未缓存的） | 补充获取子VI信息 |
| 2.5 | write_file | N+ | 保存Python代码 |
| 2.8 | exec | N+ | 运行验证 |

## 阶段2的AI参与点

| 步骤 | AI做什么 | 复用情况 |
|------|---------|---------|
| 2.5 参数纠偏 | 子VI参数歧义消解 | 同一子VI只需AI判断1次，后续复用 |
| 2.5 变量语义 | ter_XXXX语义命名 | 同类VI复用语义模板 |
| 2.5 领域语义 | 业务逻辑理解 | 同领域VI复用领域知识 |
| 2.8 结果验证 | 合理性判断 | 同类VI判断模式可复用 |

## 阶段2的AI调用次数估算

```
假设: 3000个VI，50个唯一库子VI，30种VI类型，5个领域

  库VI签名获取+理解: 50次（一次性）
  子VI参数歧义消解: ~15次（约30%需要AI判断）
  变量语义命名: ~30次（每种VI类型1次）
  领域语义标注: ~5次（每个领域1次）
  结果验证: ~30次（每种VI类型验证1个样本）

  总计: ~130次AI调用（vs 阶段1方式的3000×5=15000次）
  复用系数: 15000/130 ≈ 115x
```


---

# SDK库的持续迭代

## 迭代流程

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                          SDK库持续迭代流程                                       │
│                                                                                 │
│  第1次项目转换:                                                                  │
│    SDK初始为空 → 转换过程中逐步积累                                                │
│    → 产出: 50个库VI签名 + 10个枚举 + 15个Cluster + 50个辅助函数                    │
│    → 保存SDK到磁盘                                                                │
│          ↓                                                                      │
│  第2次项目转换:                                                                   │
│    加载上次SDK → 大部分库VI签名已有，只需补充新的                                    │
│    → 产出: 新增5个库VI签名 + 2个枚举 + 3个Cluster + 5个辅助函数                     │
│    → 合并到SDK                                                                    │
│          ↓                                                                      │
│  第N次项目转换:                                                                   │
│    SDK已积累大量资源 → 绝大多数子VI/枚举/Cluster可直接复用                           │
│    → 产出: 几乎不需要新的get_subvi_info调用                                        │
│    → AI参与次数趋近于0（仅遇到新类型的VI时需要）                                     │
│                                                                                 │
└─────────────────────────────────────────────────────────────────────────────────┘
```

## SDK持久化

```python
# 保存SDK到磁盘
sdk.save("sdk_cache/")

# sdk_cache/ 目录结构:
#   subvi_signatures.json    # 所有子VI签名
#   enums.json               # 所有枚举定义
#   clusters.json            # 所有Cluster定义
#   helper_functions.py      # 所有辅助函数代码
#   converted_functions/     # 已转换VI的IR（JSON）
#     PMSMMachineProcess.json
#     BLDCMachineProcess.json
#     ...

# 加载SDK
sdk = SDKLibrary.load("sdk_cache/")
```

## SDK冲突处理

```
当新项目中的定义与SDK已有定义冲突时:

  枚举冲突:
    SDK中: ComponentTypeEnum = {VOLTAGE_SOURCE: 0, RESISTOR: 5, ...}
    新VI中: ComponentTypeEnum = {VOLTAGE_SOURCE: 0, RESISTOR: 5, MOSFET: 12, ...}
    
    处理: 合并（新VI的枚举是SDK的超集）→ 更新SDK中的定义
    策略: 取并集，新值追加到末尾

  Cluster冲突:
    SDK中: MachineInfoData = {Type: I32, Para: ARRAY(F64), ...}
    新VI中: MachineInfoData = {Type: I32, Para: ARRAY(F64), NewField: F64}
    
    处理: 如果新VI是SDK的超集 → 更新SDK
          如果字段有差异无法合并 → 创建新名称 MachineInfoDataV2
    
  辅助函数冲突:
    SDK中: get_dbl_from_model() 的实现
    新VI中: 对同一子VI生成不同的Python实现
    
    处理: 保留SDK版本，除非新版本通过更严格的验证
    策略: 先进先出 + 验证覆盖
```


---

# 两个阶段的对比

```
┌────────────────────┬─────────────────────────┬─────────────────────────┐
│                    │ 阶段1: 单VI转换           │ 阶段2: 批量转换+SDK      │
├────────────────────┼─────────────────────────┼─────────────────────────┤
│ 输入               │ 1个VI路径                │ 项目目录（N个VI）        │
│ 输出               │ 1个.py文件               │ N个.py文件 + SDK库       │
│ 依赖图             │ 不需要                   │ 必须有（拓扑排序）        │
│ 子VI信息获取       │ 每个都调get_subvi_info   │ SDK缓存优先，缺失才调用   │
│ 枚举/Cluster定义   │ 当前VI文件内定义          │ SDK全局定义，复用         │
│ 辅助函数           │ 当前VI文件内定义          │ SDK全局定义，复用         │
│ AI参与             │ 较多（每个子VI都要理解）   │ 较少（复用SDK中的理解）   │
│ 验证               │ 单VI运行测试             │ 单元测试 + 集成测试       │
│ 可复用性           │ 无                       │ SDK持续积累              │
│ 核心价值           │ 跑通管线                  │ 规模化+复用              │
└────────────────────┴─────────────────────────┴─────────────────────────┘
```
