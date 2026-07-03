# LabVIEW 转 Python 完整实现指南（终版）

# 第一部分：总体架构

## 1.1 五层管线

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                              五层管线架构                                        │
│                                                                                 │
│  Layer 1: Project Scanner                                                       │
│  │  递归扫描所有.vi → 正则提取子VI路径 → 构建DependencyGraph → 拓扑排序           │
│  │  执行方式: 自动                                                                │
│  │  AI参与: 无                                                                   │
│  ↓                                                                              │
│  Layer 2: Parser                                                                │
│  │  get_labview_vi_content → 正则解析伪代码 → VI_AST                             │
│  │  执行方式: 自动                                                                │
│  │  AI参与: 无                                                                   │
│  ↓                                                                              │
│  Layer 3: Semantic Analyzer                                                     │
│  │  连线板验证 → 变量语义追踪 → 枚举补全 → 领域标注 → 生成EnrichedVI_AST          │
│  │  执行方式: 自动 + AI参与                                                       │
│  │  AI参与: 歧义消解 + 语义命名 + 领域理解                                        │
│  ↓                                                                              │
│  Layer 4: IR Builder                                                            │
│  │  EnrichedVI_AST → 类型推断 → 语义Lowering → Typed IR                         │
│  │  执行方式: 自动                                                                │
│  │  AI参与: 无                                                                   │
│  ↓                                                                              │
│  Layer 5: Code Generator                                                        │
│  │  Typed IR → Python / C++ / Rust / FPGA                                       │
│  │  执行方式: 自动（模板化）                                                       │
│  │  AI参与: 无                                                                   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

## 1.2 数据流

```
VI文件 → get_labview_vi_content → 伪代码(viscriptpy字符串)
  → Parser → VI_AST
  → Semantic Analyzer → EnrichedVI_AST + ValidationReport
  → IR Builder → IRFunction (Typed IR)
  → Code Generator → .py / .cpp / .rs 文件
```

## 1.3 分阶段路线

```
阶段1: 单VI正确转换 → 跑通Layer 2~5，验证每个步骤
阶段2: 批量转换+SDK → 加入Layer 1 + SDK库，规模化复用
```


# 第二部分：数据结构定义

## 2.1 类型系统

```python
from enum import Enum
from dataclasses import dataclass, field
from typing import Any, List, Optional, Dict, Tuple

class IRTypeKind(Enum):
    """IR类型枚举"""
    I32 = "I32"
    I64 = "I64"
    U16 = "U16"
    F64 = "F64"          # LabVIEW double
    BOOL = "BOOL"
    STRING = "STRING"
    PATH = "PATH"
    ERROR = "ERROR"      # error cluster
    ARRAY = "ARRAY"
    CLUSTER = "CLUSTER"
    ENUM = "ENUM"        # ring
    VOID = "VOID"
    ANY = "ANY"

@dataclass
class IRType:
    """IR类型"""
    kind: IRTypeKind
    element_type: Optional['IRType'] = None       # ARRAY的元素类型
    fields: Optional[Dict[str, 'IRType']] = None  # CLUSTER的字段 {字段名: 类型}
    enum_variants: Optional[Dict[str, int]] = None # ENUM的变体 {变体名: 值}
    dim: int = 1                                   # 数组维度

    @staticmethod
    def from_dtype_str(dtype_str: str) -> 'IRType':
        """从伪代码dtype字符串推断类型"""
        mapping = {
            "I32": IRType(IRTypeKind.I32),
            "I64": IRType(IRTypeKind.I64),
            "U16": IRType(IRTypeKind.U16),
            "double": IRType(IRTypeKind.F64),
            "bool": IRType(IRTypeKind.BOOL),
            "str": IRType(IRTypeKind.STRING),
        }
        return mapping.get(dtype_str, IRType(IRTypeKind.ANY))

    def is_numeric(self) -> bool:
        return self.kind in (IRTypeKind.I32, IRTypeKind.I64, IRTypeKind.U16, IRTypeKind.F64)

    def is_integer(self) -> bool:
        return self.kind in (IRTypeKind.I32, IRTypeKind.I64, IRTypeKind.U16)

    def promote(self, other: 'IRType') -> 'IRType':
        """类型提升"""
        if self.kind == IRTypeKind.F64 or other.kind == IRTypeKind.F64:
            return IRType(IRTypeKind.F64)
        if self.kind == IRTypeKind.I64 or other.kind == IRTypeKind.I64:
            return IRType(IRTypeKind.I64)
        return IRType(IRTypeKind.I32)

    def to_python(self) -> str:
        """转为Python类型名"""
        m = {
            IRTypeKind.I32: "int", IRTypeKind.I64: "int", IRTypeKind.U16: "int",
            IRTypeKind.F64: "float", IRTypeKind.BOOL: "bool",
            IRTypeKind.STRING: "str", IRTypeKind.PATH: "str",
            IRTypeKind.ERROR: "Optional[Exception]",
            IRTypeKind.VOID: "None", IRTypeKind.ANY: "Any",
        }
        if self.kind == IRTypeKind.ARRAY:
            elem = self.element_type.to_python() if self.element_type else "Any"
            return f"List[{elem}]"
        if self.kind == IRTypeKind.CLUSTER:
            return "Dict"  # 简化，实际引用具体dataclass名
        if self.kind == IRTypeKind.ENUM:
            return "int"
        return m.get(self.kind, "Any")

    def to_cpp(self) -> str:
        """转为C++类型名"""
        m = {
            IRTypeKind.I32: "int32_t", IRTypeKind.I64: "int64_t", IRTypeKind.U16: "uint16_t",
            IRTypeKind.F64: "double", IRTypeKind.BOOL: "bool",
            IRTypeKind.STRING: "std::string", IRTypeKind.PATH: "std::filesystem::path",
            IRTypeKind.ERROR: "ErrorCluster", IRTypeKind.ANY: "auto",
        }
        if self.kind == IRTypeKind.ARRAY:
            elem = self.element_type.to_cpp() if self.element_type else "auto"
            return f"std::vector<{elem}>"
        return m.get(self.kind, "auto")

    def to_rust(self) -> str:
        """转为Rust类型名"""
        m = {
            IRTypeKind.I32: "i32", IRTypeKind.I64: "i64", IRTypeKind.U16: "u16",
            IRTypeKind.F64: "f64", IRTypeKind.BOOL: "bool",
            IRTypeKind.STRING: "String", IRTypeKind.PATH: "PathBuf",
            IRTypeKind.ERROR: "Option<Error>", IRTypeKind.ANY: "()",
        }
        if self.kind == IRTypeKind.ARRAY:
            elem = self.element_type.to_rust() if self.element_type else "()"
            return f"Vec<{elem}>"
        return m.get(self.kind, "()")
```

## 2.2 AST节点定义（Layer 2输出）

```python
class OpKind(Enum):
    """AST操作类型"""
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

@dataclass
class ControlNode:
    """前面板控件"""
    label: str
    control_type: str          # "Numeric", "String", "Array", "Cluster", "Ring", "ErrorCluster"
    is_indicator: bool         # False=输入控件, True=输出指示器
    data_type: IRType
    default_value: Any = None
    children: List['ControlNode'] = field(default_factory=list)
    var_name: str = ""         # 伪代码中的变量名，如 ctl_Model

@dataclass
class OpNode:
    """程序框图操作节点"""
    op_kind: OpKind
    result_vars: List[str]     # 输出变量名
    inputs: List[str]          # 输入变量名/值
    attrs: Dict[str, Any] = field(default_factory=dict)

    # 子VI调用
    subvi_path: Optional[str] = None
    polymorphic_selection: Optional[int] = None

    # 控制流
    body_ops: Optional[List['OpNode']] = None
    case_branches: Optional[Dict[str, List['OpNode']]] = None

@dataclass
class VI_AST:
    """VI的抽象语法树（Layer 2输出）"""
    vi_path: str
    vi_name: str
    input_controls: List[ControlNode] = field(default_factory=list)
    output_controls: List[ControlNode] = field(default_factory=list)
    operations: List[OpNode] = field(default_factory=list)
    subvi_dependencies: List[str] = field(default_factory=list)
    connector_pane_order: List[str] = field(default_factory=list)
    raw_pseudocode: str = ""
```

## 2.3 子VI签名（Layer 3输入）

```python
@dataclass
class ParamSignature:
    """子VI参数签名"""
    name: str                  # 参数变量名
    label: str                 # 控件标签名
    type: IRType               # 参数类型
    default_value: Any         # 默认值
    is_indicator: bool         # True=输出, False=输入

@dataclass
class SubVISignature:
    """子VI完整签名（从get_subvi_info解析得到）"""
    path: str
    description: str
    params: List[ParamSignature]       # 按连线板顺序的输入参数
    returns: List[ParamSignature]      # 按连线板顺序的返回值
    enums: Dict[str, Dict[str, int]]  # {枚举标签: {变体名: 值}}
    clusters: Dict[str, Dict[str, IRType]]  # {Cluster标签: {字段名: 类型}}
```

## 2.4 增强AST（Layer 3输出）

```python
@dataclass
class ParamFix:
    """参数纠偏条目"""
    pseudocode_index: int      # 伪代码中的位置
    pseudocode_var: str        # 伪代码中的变量名
    connector_index: int       # 连线板中的位置
    connector_name: str        # 连线板中的参数名
    need_swap: bool            # 是否需要交换位置

@dataclass
class SubVIFix:
    """子VI纠偏结果"""
    subvi_path: str
    status: str                # "✅一致" / "⚠️偏差" / "❌错误" / "❓无法确认"
    param_fixes: Dict[int, ParamFix] = field(default_factory=dict)
    return_fixes: Dict[int, ParamFix] = field(default_factory=dict)
    issues: List[str] = field(default_factory=list)

@dataclass
class VariableSemantics:
    """变量语义"""
    ter_name: str              # 原始ter_XXXX名
    semantic_name: str         # 语义名
    type: IRType               # 验证后的类型
    source: str                # 赋值来源描述
    description: str           # 业务含义

@dataclass
class SemanticAnnotation:
    """领域语义标注"""
    domain: str = ""                          # 业务领域
    business_purpose: str = ""                # VI的整体业务目的
    op_annotations: Dict[str, str] = field(default_factory=dict)  # ter名→语义描述
    data_flow_semantics: Dict[str, str] = field(default_factory=dict)  # 数据流→语义

@dataclass
class ValidationReport:
    """验证报告"""
    vi_path: str
    subvi_checks: List[SubVIFix] = field(default_factory=list)
    type_conflicts: List[Dict] = field(default_factory=list)
    unresolved_variables: List[str] = field(default_factory=list)
    total_issues: int = 0
    critical_issues: int = 0
    warning_issues: int = 0

@dataclass
class EnrichedVI_AST:
    """增强的VI_AST（Layer 3输出，Layer 4输入）"""
    # 继承VI_AST的所有字段
    vi_path: str
    vi_name: str
    input_controls: List[ControlNode] = field(default_factory=list)
    output_controls: List[ControlNode] = field(default_factory=list)
    operations: List[OpNode] = field(default_factory=list)
    subvi_dependencies: List[str] = field(default_factory=list)
    connector_pane_order: List[str] = field(default_factory=list)
    raw_pseudocode: str = ""

    # Layer 3新增
    subvi_fixes: Dict[str, SubVIFix] = field(default_factory=dict)       # {subvi_path: Fix}
    variable_semantics: Dict[str, VariableSemantics] = field(default_factory=dict)  # {ter名: 语义}
    complete_enums: Dict[str, Dict[str, int]] = field(default_factory=dict)         # 完整枚举
    complete_clusters: Dict[str, Dict[str, IRType]] = field(default_factory=dict)   # 完整Cluster
    semantic_annotation: SemanticAnnotation = field(default_factory=SemanticAnnotation)
    validation_report: ValidationReport = field(default_factory=ValidationReport)
```

## 2.5 IR定义（Layer 4输出）

```python
class IROpKind(Enum):
    """IR操作类型"""
    CALL = "CALL"
    CALL_POLY = "CALL_POLY"
    UNBUNDLE = "UNBUNDLE"
    BUNDLE = "BUNDLE"
    INDEX = "INDEX"
    BUILD_ARRAY = "BUILD_ARRAY"
    REPLACE_SUBSET = "REPLACE_SUBSET"
    ARITH = "ARITH"
    COMPARE = "COMPARE"
    SELECT = "SELECT"
    CAST = "CAST"
    SCAN_VALUE = "SCAN_VALUE"
    MERGE_ERRORS = "MERGE_ERRORS"
    FOR_LOOP = "FOR_LOOP"
    CASE = "CASE"

@dataclass
class IRValue:
    """IR中的值"""
    name: str
    ty: IRType
    is_constant: bool = False
    constant_value: Any = None

@dataclass
class IROp:
    """IR操作"""
    op_kind: IROpKind
    results: List[IRValue] = field(default_factory=list)
    operands: List[IRValue] = field(default_factory=list)
    attrs: Dict[str, Any] = field(default_factory=dict)
    body: Optional[List['IROp']] = None                    # FOR_LOOP
    branches: Optional[Dict[str, List['IROp']]] = None     # CASE

@dataclass
class IRFunction:
    """IR函数（对应一个VI）"""
    name: str
    params: List[IRValue] = field(default_factory=list)
    returns: List[IRValue] = field(default_factory=list)
    body: List[IROp] = field(default_factory=list)
    subvi_signatures: Dict[str, 'IRFunction'] = field(default_factory=dict)

@dataclass
class IRModule:
    """IR模块（对应整个项目）"""
    name: str
    functions: Dict[str, IRFunction] = field(default_factory=dict)
    type_defs: Dict[str, IRType] = field(default_factory=dict)
```

## 2.6 依赖图（Layer 1输出）

```python
@dataclass
class VINode:
    """依赖图中的VI节点"""
    vi_path: str
    is_project_vi: bool     # True=需要转换, False=库VI
    callees: List[str]      # 调用的子VI路径
    callers: List[str]      # 被谁调用
    level: int = -1         # 拓扑层级

@dataclass
class DependencyGraph:
    """项目依赖图"""
    nodes: Dict[str, VINode] = field(default_factory=dict)  # vi_path → VINode
    project_vi_paths: List[str] = field(default_factory=list)
    library_vi_paths: List[str] = field(default_factory=list)
    levels: Dict[int, List[str]] = field(default_factory=dict)
    conversion_order: List[str] = field(default_factory=list)
```

## 2.7 SDK库（阶段2核心）

```python
@dataclass
class SDKLibrary:
    """SDK库：积累和复用已转换VI的资源"""
    subvi_signatures: Dict[str, SubVISignature] = field(default_factory=dict)
    enums: Dict[str, Dict[str, int]] = field(default_factory=dict)
    clusters: Dict[str, Dict[str, IRType]] = field(default_factory=dict)
    helper_functions: Dict[str, str] = field(default_factory=dict)  # {子VI路径: Python函数代码}
    converted_functions: Dict[str, IRFunction] = field(default_factory=dict)
    converted_python: Dict[str, str] = field(default_factory=dict)

    def get_subvi_signature(self, vi_path: str) -> Optional[SubVISignature]:
        if vi_path in self.subvi_signatures:
            return self.subvi_signatures[vi_path]
        if vi_path in self.converted_functions:
            return self._ir_to_signature(self.converted_functions[vi_path])
        return None

    def get_or_create_enum(self, label: str, ring_names: List[str], ring_values: List[int]) -> str:
        for enum_name, variants in self.enums.items():
            if list(variants.keys()) == ring_names and list(variants.values()) == ring_values:
                return enum_name
        enum_name = self._sanitize_name(label)
        self.enums[enum_name] = dict(zip(ring_names, ring_values))
        return enum_name

    def get_or_create_cluster(self, label: str, fields: Dict[str, IRType]) -> str:
        for cluster_name, existing in self.clusters.items():
            if self._fields_match(existing, fields):
                return cluster_name
        cluster_name = self._sanitize_name(label) + "Data"
        self.clusters[cluster_name] = fields
        return cluster_name

    def add_converted_vi(self, vi_path: str, ir_func: IRFunction, python_code: str):
        self.converted_functions[vi_path] = ir_func
        self.converted_python[vi_path] = python_code
        self.subvi_signatures[vi_path] = self._ir_to_signature(ir_func)

    def save(self, directory: str):
        import json
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "enums.json"), "w") as f:
            json.dump(self.enums, f, indent=2)
        with open(os.path.join(directory, "subvi_signatures.json"), "w") as f:
            json.dump({k: self._sig_to_dict(v) for k, v in self.subvi_signatures.items()}, f, indent=2)
        # ... 其他保存逻辑

    def load(self, directory: str):
        import json
        # 从磁盘加载各JSON文件
        # ...

    # 内部方法
    def _ir_to_signature(self, ir_func: IRFunction) -> SubVISignature:
        params = [ParamSignature(n=p.name, label=p.name, type=p.ty, default_value=None, is_indicator=False) for p in ir_func.params]
        returns = [ParamSignature(n=r.name, label=r.name, type=r.ty, default_value=None, is_indicator=True) for r in ir_func.returns]
        return SubVISignature(path=ir_func.name, description="", params=params, returns=returns)

    def _fields_match(self, a: Dict[str, IRType], b: Dict[str, IRType]) -> bool:
        if set(a.keys()) != set(b.keys()):
            return False
        return all(a[k].kind == b[k].kind for k in a if k in b)

    def _sanitize_name(self, name: str) -> str:
        return name.replace(" ", "").replace("(", "").replace(")", "").replace(":", "_").replace(".", "_")
```


# 第三部分：Layer 1 - Project Scanner

## 3.1 功能

```
输入: 项目根目录路径
输出: DependencyGraph

做什么:
  1. 递归扫描所有.vi文件
  2. 对每个VI获取伪代码，正则提取子VI路径
  3. 区分项目VI和库VI
  4. 构建依赖图
  5. 拓扑排序
```

## 3.2 详细实现

```python
import os
import re
from collections import deque

class ProjectScanner:
    """Layer 1: 项目扫描器"""

    def scan(self, root_dir: str, pseudocode_cache: Dict[str, str] = None) -> DependencyGraph:
        """
        扫描项目目录，构建依赖图

        参数:
            root_dir: 项目根目录
            pseudocode_cache: 可选的伪代码缓存（如果已有则复用）

        返回:
            DependencyGraph
        """
        graph = DependencyGraph()

        # Step 1: 递归扫描所有.vi文件
        vi_files = self._scan_vi_files(root_dir)
        graph.project_vi_paths = vi_files

        # Step 2: 提取每个VI的子VI依赖
        subvi_pattern = re.compile(r'r"([^"]+/.vi)"')

        for vi_path in vi_files:
            node = VINode(vi_path=vi_path, is_project_vi=True)
            pseudocode = pseudocode_cache.get(vi_path, "") if pseudocode_cache else ""

            if pseudocode:
                deps = subvi_pattern.findall(pseudocode)
                node.callees = list(set(deps))

            graph.nodes[vi_path] = node

        # Step 3: 区分项目VI和库VI
        vi_path_set = set(vi_files)
        all_callees = set()
        for node in graph.nodes.values():
            all_callees.update(node.callees)

        library_vis = [p for p in all_callees if p not in vi_path_set]
        graph.library_vi_paths = list(set(library_vis))

        # 标记库VI节点
        for lib_path in graph.library_vi_paths:
            if lib_path not in graph.nodes:
                graph.nodes[lib_path] = VINode(vi_path=lib_path, is_project_vi=False)

        # Step 4: 构建项目内依赖边
        for vi_path in vi_files:
            node = graph.nodes[vi_path]
            for callee in node.callees:
                if callee in graph.nodes:
                    callee_node = graph.nodes[callee]
                    if vi_path not in callee_node.callers:
                        callee_node.callers.append(vi_path)

        # Step 5: 拓扑排序（Kahn算法，只对项目VI）
        self._topological_sort(graph)

        return graph

    def _scan_vi_files(self, root_dir: str) -> List[str]:
        """递归扫描目录中的.vi文件"""
        vi_files = []
        for dirpath, dirnames, filenames in os.walk(root_dir):
            for f in filenames:
                if f.lower().endswith('.vi'):
                    vi_files.append(os.path.join(dirpath, f))
        return vi_files

    def _topological_sort(self, graph: DependencyGraph):
        """Kahn算法拓扑排序（只对项目VI）"""
        # 计算入度（只考虑项目VI间的依赖）
        in_degree = {path: 0 for path in graph.project_vi_paths}
        adj = {path: [] for path in graph.project_vi_paths}

        project_set = set(graph.project_vi_paths)
        for vi_path in graph.project_vi_paths:
            node = graph.nodes[vi_path]
            for callee in node.callees:
                if callee in project_set:
                    adj[callee].append(vi_path)
                    in_degree[vi_path] += 1

        # BFS
        queue = deque([p for p, d in in_degree.items() if d == 0])
        order = []
        level = 0

        while queue:
            level_size = len(queue)
            graph.levels[level] = []

            for _ in range(level_size):
                vi_path = queue.popleft()
                order.append(vi_path)
                graph.levels[level].append(vi_path)
                graph.nodes[vi_path].level = level

                for neighbor in adj[vi_path]:
                    in_degree[neighbor] -= 1
                    if in_degree[neighbor] == 0:
                        queue.append(neighbor)

            level += 1

        # 检查循环依赖
        if len(order) != len(graph.project_vi_paths):
            remaining = set(graph.project_vi_paths) - set(order)
            raise ValueError(f"检测到循环依赖，涉及的VI: {remaining}")

        graph.conversion_order = order
```


# 第四部分：Layer 2 - Parser

## 4.1 功能

```
输入: VI文件路径 + 伪代码字符串
输出: VI_AST

做什么:
  用正则解析伪代码，提取控件定义、操作序列、子VI依赖、连线板顺序
```

## 4.2 正则规则表

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                        Parser正则规则表                                          │
│                                                                                 │
│  匹配目标          │ 正则模式                                        │ 输出OpKind          │
│  ─────────────────┼───────────────────────────────────────────────────┼────────────────────  │
│  子VI调用          │ vibridge/.subvi/(r"([^"]+/.vi)"                   │ SUBVI_CALL          │
│  多态子VI调用       │ vibridge/.polymorphicSubVI/(r"([^"]+/.vi)"        │ POLYMORPHIC_SUBVI   │
│  按名解绑          │ vicluster/.NamedUnbundle/((/w+),/s*/[([^/]]*)/]   │ NAMED_UNBUNDLE      │
│  按名捆绑          │ vicluster/.NamedBundle/((/w+),/s*/{([^}]*)/}      │ NAMED_BUNDLE        │
│  按位捆绑          │ vicluster/.Bundle/((.+)/)                         │ BUNDLE              │
│  数组索引          │ viarray/.index_array/((.+)/)                      │ INDEX_ARRAY         │
│  构建数组          │ viarray/.build_array/((.+)/)                      │ BUILD_ARRAY         │
│  替换数组子集       │ viarray/.replace_array_subset/((.+)/)             │ REPLACE_SUBSET      │
│  初始化数组        │ viarray/.initialize_array/((.+)/)                 │ INIT_ARRAY          │
│  扫描值           │ vibridge/.func/("Scan Value",(.+)/)               │ SCAN_VALUE          │
│  合并错误          │ vibridge/.mergeErrors/((.+)/)                     │ MERGE_ERRORS        │
│  条件选择          │ vilogic/.Select/((.+)/)                           │ SELECT              │
│  类型转换          │ (/w+)/.astype/(['"](/w+)['"]/)                    │ TYPE_CAST           │
│  数值控件          │ panel/.addNumericControl/(.*label="([^"]*)".*dtype="(/w+)" │ 控件   │
│  字符串控件        │ panel/.addControl/(.*label="([^"]*)"              │ 控件                │
│  数组控件          │ .*/.addArray/(.*label="([^"]*)".*dtype="?(/w+)"?   │ 控件                │
│  枚举控件          │ .*/.addRing/(ringNames=/[([^/]]*)/].*ringValues=/[([^/]]*)/].*label="([^"]*)"  │ 控件  │
│  错误簇           │ panel/.addErrorCluster/(.*label="([^"]*)"          │ 控件                │
│  集群控件          │ .*/.addCluster/(.*label="([^"]*)"                 │ 控件                │
│  子VI路径提取       │ r"([^"]+/.vi)"                                    │ 依赖路径            │
│  连线板顺序        │ VI/.connectorPane/.connectControls/(/[([^/]]+)/]/) │ 连线板              │
└─────────────────────────────────────────────────────────────────────────────────┘
```

## 4.3 详细实现

```python
class PseudocodeParser:
    """Layer 2: 伪代码解析器"""

    def parse(self, vi_path: str, pseudocode: str) -> VI_AST:
        ast = VI_AST(
            vi_path=vi_path,
            vi_name=os.path.basename(vi_path),
            raw_pseudocode=pseudocode
        )

        self._parse_controls(ast, pseudocode)
        self._parse_operations(ast, pseudocode)
        self._parse_subvi_deps(ast, pseudocode)
        self._parse_connector_pane(ast, pseudocode)

        return ast

    # ────────────────────────────────────────────
    # 控件解析
    # ────────────────────────────────────────────

    def _parse_controls(self, ast: VI_AST, code: str):
        for line in code.split('/n'):
            line = line.strip()
            ctrl = self._try_parse_control(line)
            if ctrl:
                if ctrl.is_indicator:
                    ast.output_controls.append(ctrl)
                else:
                    ast.input_controls.append(ctrl)

    def _try_parse_control(self, line: str) -> Optional[ControlNode]:
        # addNumericControl
        m = re.search(r'(ctl_/w+)/s*=/s*.*addNumericControl/(data=([^,]*),.*label="([^"]*)".*dtype="(/w+)"', line)
        if m:
            var_name, default, label, dtype = m.groups()
            return ControlNode(
                label=label, control_type="Numeric",
                is_indicator='is_indicator=True' in line,
                data_type=IRType.from_dtype_str(dtype),
                default_value=float(default) if default else 0,
                var_name=var_name
            )

        # addControl (String/Path/Boolean)
        m = re.search(r'(ctl_/w+)/s*=/s*.*addControl/(data=([^,]*),.*label="([^"]*)"', line)
        if m:
            var_name, default, label = m.groups()
            if 'Path' in line:
                ty = IRType(IRTypeKind.PATH)
            elif 'Push Button' in line or 'Round LED' in line:
                ty = IRType(IRTypeKind.BOOL)
                default = (default == 'True')
            else:
                ty = IRType(IRTypeKind.STRING)
            return ControlNode(
                label=label, control_type="Control",
                is_indicator='is_indicator=True' in line,
                data_type=ty, default_value=default,
                var_name=var_name
            )

        # addArray
        m = re.search(r'(ctl_/w+)/s*=/s*.*addArray/(.*label="([^"]*)".*dtype="?(/w+)"?', line)
        if m:
            var_name, label, dtype = m.groups()
            elem_ty = IRType.from_dtype_str(dtype) if dtype and dtype not in ('{', '') else IRType(IRTypeKind.ANY)
            return ControlNode(
                label=label, control_type="Array",
                is_indicator='is_indicator=True' in line,
                data_type=IRType(IRTypeKind.ARRAY, element_type=elem_ty),
                default_value=[],
                var_name=var_name
            )

        # addRing
        m = re.search(r'(ctl_/w+)/s*=/s*.*addRing/(ringNames=/[([^/]]*)/].*ringValues=/[([^/]]*)/].*label="([^"]*)"', line)
        if m:
            var_name, names_str, values_str, label = m.groups()
            names = [n.strip().strip('"').strip("'") for n in names_str.split(',')]
            values = [int(v.strip()) for v in values_str.split(',')]
            return ControlNode(
                label=label, control_type="Ring",
                is_indicator='is_indicator=True' in line,
                data_type=IRType(IRTypeKind.ENUM, enum_variants=dict(zip(names, values))),
                var_name=var_name
            )

        # addErrorCluster
        m = re.search(r'(ctl_/w+)/s*=/s*.*addErrorCluster/(.*label="([^"]*)"', line)
        if m:
            var_name, label = m.groups()
            return ControlNode(
                label=label, control_type="ErrorCluster",
                is_indicator='is_indicator=True' in line,
                data_type=IRType(IRTypeKind.ERROR),
                var_name=var_name
            )

        # addCluster
        m = re.search(r'(ctl_/w+)/s*=/s*.*addCluster/(.*label="([^"]*)"', line)
        if m:
            var_name, label = m.groups()
            return ControlNode(
                label=label, control_type="Cluster",
                is_indicator='is_indicator=True' in line,
                data_type=IRType(IRTypeKind.CLUSTER, fields={}),
                var_name=var_name
            )

        return None

    # ────────────────────────────────────────────
    # 操作解析
    # ────────────────────────────────────────────

    def _parse_operations(self, ast: VI_AST, code: str):
        lines = code.split('/n')
        ops = self._parse_op_lines(lines, 0, len(lines))
        ast.operations = ops

    def _parse_op_lines(self, lines: List[str], start: int, end: int) -> List[OpNode]:
        ops = []
        i = start
        while i < end:
            line = lines[i].strip()
            if not line or line.startswith('#') or line.startswith('from ') or line.startswith('import '):
                i += 1; continue
            if 'panel.add' in line or any(kw in line for kw in ['VI=vi.VI', 'main_diagram=', 'panel=VI.panel']):
                i += 1; continue

            # ForLoop
            if 'addForLoop' in line:
                op, new_i = self._parse_for_loop(lines, i, end)
                ops.append(op); i = new_i; continue

            # CaseStructure
            if 'addCaseStructure' in line:
                op, new_i = self._parse_case(lines, i, end)
                ops.append(op); i = new_i; continue

            # 逐模式匹配
            for matcher in self._matchers():
                result = matcher(line)
                if result:
                    ops.append(result)
                    break

            i += 1
        return ops

    def _matchers(self) -> list:
        """返回匹配函数列表，按优先级排列"""
        return [
            self._match_subvi_call,
            self._match_polymorphic_subvi,
            self._match_named_unbundle,
            self._match_named_bundle,
            self._match_index_array,
            self._match_build_array,
            self._match_replace_subset,
            self._match_init_array,
            self._match_scan_value,
            self._match_merge_errors,
            self._match_select,
            self._match_type_cast,
            self._match_constant,
            self._match_comparison,
            self._match_arithmetic,
        ]

    def _match_subvi_call(self, line: str) -> Optional[OpNode]:
        m = re.match(r'([/w,/s]+)/s*=/s*vibridge/.subvi/(r"([^"]+/.vi)"', line)
        if not m: return None
        results = [v.strip() for v in m.group(1).split(',')]
        path = m.group(2)
        inputs = self._extract_remaining_args(line, path)
        return OpNode(op_kind=OpKind.SUBVI_CALL, result_vars=results, inputs=inputs, subvi_path=path)

    def _match_polymorphic_subvi(self, line: str) -> Optional[OpNode]:
        m = re.match(r'([/w,/s]+)/s*=/s*vibridge/.polymorphicSubVI/(r"([^"]+/.vi)"', line)
        if not m: return None
        results = [v.strip() for v in m.group(1).split(',')]
        path = m.group(2)
        sel_m = re.search(r'selection=(/d+)', line)
        selection = int(sel_m.group(1)) if sel_m else 0
        inputs = self._extract_remaining_args(line, path)
        return OpNode(op_kind=OpKind.POLYMORPHIC_SUBVI_CALL, result_vars=results,
                      inputs=inputs, subvi_path=path, polymorphic_selection=selection)

    def _match_named_unbundle(self, line: str) -> Optional[OpNode]:
        m = re.match(r'([/w,/s]+)/s*=/s*vicluster/.NamedUnbundle/((/w+),/s*/[([^/]]*)/]', line)
        if not m: return None
        results = [v.strip() for v in m.group(1).split(',')]
        source = m.group(2)
        fields = [f.strip().strip('"').strip("'") for f in m.group(3).split(',')]
        return OpNode(op_kind=OpKind.NAMED_UNBUNDLE, result_vars=results,
                      inputs=[source], attrs={"field_names": fields})

    def _match_named_bundle(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*vicluster/.NamedBundle/((/w+),/s*/{([^}]*)/}', line)
        if not m: return None
        result = m.group(1)
        source = m.group(2)
        fields_str = m.group(3)
        updates = {}
        for pair in fields_str.split(','):
            if ':' in pair:
                k, v = pair.split(':', 1)
                updates[k.strip().strip('"')] = v.strip()
        return OpNode(op_kind=OpKind.NAMED_BUNDLE, result_vars=[result],
                      inputs=[source] + list(updates.values()), attrs={"field_updates": updates})

    def _match_index_array(self, line: str) -> Optional[OpNode]:
        m = re.match(r'([/w,/s]+)/s*=/s*viarray/.index_array/((.+)/)', line)
        if not m: return None
        results = [v.strip() for v in m.group(1).split(',')]
        args = [a.strip() for a in m.group(2).split(',')]
        return OpNode(op_kind=OpKind.INDEX_ARRAY, result_vars=results,
                      inputs=args, attrs={"array_var": args[0], "indices": args[1:]})

    def _match_build_array(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*viarray/.build_array/((.+)/)', line)
        if not m: return None
        args = [a.strip() for a in m.group(2).split(',')]
        return OpNode(op_kind=OpKind.BUILD_ARRAY, result_vars=[m.group(1)], inputs=args)

    def _match_replace_subset(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*viarray/.replace_array_subset/((.+)/)', line)
        if not m: return None
        args = [a.strip() for a in m.group(2).split(',')]
        return OpNode(op_kind=OpKind.REPLACE_SUBSET, result_vars=[m.group(1)], inputs=args)

    def _match_init_array(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*viarray/.initialize_array/((.+)/)', line)
        if not m: return None
        args = [a.strip() for a in m.group(2).split(',')]
        return OpNode(op_kind=OpKind.INIT_ARRAY, result_vars=[m.group(1)], inputs=args)

    def _match_scan_value(self, line: str) -> Optional[OpNode]:
        if '"Scan Value"' not in line: return None
        m = re.match(r'([/w,/s]+)/s*=/s*vibridge/.func/("Scan Value",(.+)/)', line)
        if not m: return None
        results = [v.strip() for v in m.group(1).split(',')]
        args = [a.strip() for a in m.group(2).split(',')]
        return OpNode(op_kind=OpKind.SCAN_VALUE, result_vars=results, inputs=args)

    def _match_merge_errors(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*vibridge/.mergeErrors/((.+)/)', line)
        if not m: return None
        args = [a.strip() for a in m.group(2).split('+')]
        return OpNode(op_kind=OpKind.MERGE_ERRORS, result_vars=[m.group(1)], inputs=args)

    def _match_select(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*vilogic/.Select/((.+)/)', line)
        if not m: return None
        args = [a.strip() for a in m.group(2).split(',')]
        return OpNode(op_kind=OpKind.SELECT, result_vars=[m.group(1)], inputs=args,
                      attrs={"condition": args[0], "true_val": args[1] if len(args) > 1 else None,
                             "false_val": args[2] if len(args) > 2 else None})

    def _match_type_cast(self, line: str) -> Optional[OpNode]:
        m = re.search(r'(/w+)/s*=/s*(/w+)/.astype/([/'"](/w+)[/'"]/)', line)
        if not m: return None
        return OpNode(op_kind=OpKind.TYPE_CAST, result_vars=[m.group(1)],
                      inputs=[m.group(2)], attrs={"target_type": m.group(3)})

    def _match_constant(self, line: str) -> Optional[OpNode]:
        m = re.search(r'(Constant_/w+)/s*=/s*.*/.(Constant|NumericConstant|RingConstant)/((.+?)/)', line)
        if not m: return None
        return OpNode(op_kind=OpKind.CONSTANT, result_vars=[m.group(1)],
                      inputs=[], attrs={"value": m.group(3)})

    def _match_comparison(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*(.+?)(!=|==|>|<)(.+)', line)
        if not m: return None
        op_map = {"!=": "ne", "==": "eq", ">": "gt", "<": "lt"}
        return OpNode(op_kind=OpKind.COMPARISON, result_vars=[m.group(1)],
                      inputs=[m.group(2).strip(), m.group(4).strip()],
                      attrs={"operator": op_map.get(m.group(3), "eq")})

    def _match_arithmetic(self, line: str) -> Optional[OpNode]:
        m = re.match(r'(/w+)/s*=/s*(.+)', line)
        if not m: return None
        result = m.group(1)
        expr = m.group(2).strip()
        if result.startswith('ctl_') or result.startswith('Constant_'): return None
        if any(kw in expr for kw in ['vibridge', 'vicluster', 'viarray', 'vilogic', 'panel', 'vi.VI']): return None

        # 一元负号
        if expr.startswith('-') and len(expr) > 1 and not any(op in expr[1:] for op in ['+', '-', '*', '/']):
            return OpNode(op_kind=OpKind.ARITHMETIC, result_vars=[result],
                          inputs=[expr[1:]], attrs={"operator": "neg"})

        # 二元运算
        for op_str, op_name in [('+', 'add'), ('-', 'sub'), ('*', 'mul'), ('/', 'div')]:
            # 找最右侧的运算符（左结合）
            idx = expr.rfind(op_str)
            if idx > 0 and expr[idx-1] not in '+-*/' and idx < len(expr) - 1:
                left = expr[:idx].strip()
                right = expr[idx+1:].strip()
                if left and right:
                    return OpNode(op_kind=OpKind.ARITHMETIC, result_vars=[result],
                                  inputs=[left, right], attrs={"operator": op_name})
        return None

    # ────────────────────────────────────────────
    # 控制流解析
    # ────────────────────────────────────────────

    def _parse_for_loop(self, lines: List[str], start: int, end: int) -> Tuple[OpNode, int]:
        line = lines[start]
        n_m = re.search(r'N=(/w+)', line)
        n_value = n_m.group(1) if n_m else None

        # 查找循环体
        body_start = None
        body_end = end
        for i in range(start + 1, min(start + 30, end)):
            if 'with ForLoop_' in lines[i] and '.diagram' in lines[i]:
                body_start = i + 1
                base_indent = len(lines[i]) - len(lines[i].lstrip())
                for j in range(i + 1, end):
                    if lines[j].strip() and not lines[j].startswith(' ' * (base_indent + 1)):
                        body_end = j
                        break
                break

        body_ops = self._parse_op_lines(lines, body_start or start + 1, body_end) if body_start else []

        op = OpNode(op_kind=OpKind.FOR_LOOP, result_vars=[], inputs=[n_value] if n_value else [],
                     attrs={"n_value": n_value}, body_ops=body_ops)
        return op, body_end

    def _parse_case(self, lines: List[str], start: int, end: int) -> Tuple[OpNode, int]:
        line = lines[start]
        sel_m = re.search(r'selector=(/w+)', line)
        frames_m = re.search(r'FrameNames=/[([^/]]+)/]', line)
        selector = sel_m.group(1) if sel_m else ""
        frame_names = [f.strip().strip("'") for f in frames_m.group(1).split(',')] if frames_m else []

        branches = {}
        for idx, name in enumerate(frame_names):
            for i in range(start, end):
                if f'diagrams[{idx}]' in lines[i]:
                    branch_start = i + 1
                    branch_end = end
                    for j in range(i + 1, end):
                        if lines[j].strip().startswith('with CaseStructure_') or /
                           (lines[j].strip() and not lines[j].startswith('    ') and j > i + 1):
                            branch_end = j
                            break
                    branches[name] = self._parse_op_lines(lines, branch_start, branch_end)
                    break

        op = OpNode(op_kind=OpKind.CASE, result_vars=[], inputs=[selector],
                     attrs={"frame_names": frame_names}, case_branches=branches)
        return op, start + 1

    # ────────────────────────────────────────────
    # 辅助方法
    # ────────────────────────────────────────────

    def _extract_remaining_args(self, line: str, subvi_path: str) -> List[str]:
        after_path = re.sub(r'.*vibridge/./w+/(r"[^"]+/.vi"', '', line)
        after_path = after_path.strip().lstrip(',').rstrip(')')
        if not after_path: return []
        inputs = []
        for part in after_path.split(','):
            part = part.strip()
            if part and 'selection=' not in part and 'inputs=' not in part:
                inputs.append(part)
        return inputs

    def _parse_subvi_deps(self, ast: VI_AST, code: str):
        pattern = re.compile(r'r"([^"]+/.vi)"')
        ast.subvi_dependencies = list(set(pattern.findall(code)))

    def _parse_connector_pane(self, ast: VI_AST, code: str):
        m = re.search(r'VI/.connectorPane/.connectControls/(/[([^/]]+)/]/)', code)
        if m:
            ast.connector_pane_order = [c.strip() for c in m.group(1).split(',')]
```


# 第五部分：Layer 3 - Semantic Analyzer

## 5.1 功能

```
输入: VI_AST + subvi_info_cache（或SDK库）
输出: EnrichedVI_AST + ValidationReport

五个子步骤:
  3.1 子VI连线板验证 → 参数纠偏
  3.2 变量语义追踪 → ter_XXXX重命名
  3.3 枚举补全 → 完整枚举定义
  3.4 领域语义标注 → 业务含义
  3.5 生成增强AST
```

## 5.2 详细实现

```python
class SemanticAnalyzer:
    """Layer 3: 语义分析器"""

    def __init__(self, subvi_signatures: Dict[str, SubVISignature] = None, sdk: SDKLibrary = None):
        self.subvi_signatures = subvi_signatures or {}
        self.sdk = sdk

    def analyze(self, ast: VI_AST) -> EnrichedVI_AST:
        """执行完整的语义分析"""
        enriched = EnrichedVI_AST(
            vi_path=ast.vi_path, vi_name=ast.vi_name,
            input_controls=ast.input_controls, output_controls=ast.output_controls,
            operations=ast.operations, subvi_dependencies=ast.subvi_dependencies,
            connector_pane_order=ast.connector_pane_order, raw_pseudocode=ast.raw_pseudocode,
        )

        # Step 3.1
        enriched.subvi_fixes = self._verify_subvi_params(ast)
        # Step 3.2
        enriched.variable_semantics = self._trace_variable_semantics(ast, enriched.subvi_fixes)
        # Step 3.3
        enriched.complete_enums, enriched.complete_clusters = self._complete_types(ast)
        # Step 3.4 (AI参与)
        enriched.semantic_annotation = self._annotate_domain(ast)
        # Step 3.5
        enriched.validation_report = self._generate_report(enriched)

        return enriched

    # ────────────────────────────────────────────
    # Step 3.1: 子VI连线板验证
    # ────────────────────────────────────────────

    def _verify_subvi_params(self, ast: VI_AST) -> Dict[str, SubVIFix]:
        """
        对AST中每个子VI调用，比对其参数顺序与连线板是否一致。

        AI参与: 当伪代码变量名与连线板参数名不匹配时，AI判断是否为同一参数。
        """
        fixes = {}

        for op in ast.operations:
            if op.op_kind not in (OpKind.SUBVI_CALL, OpKind.POLYMORPHIC_SUBVI_CALL):
                continue
            if not op.subvi_path:
                continue

            # 获取连线板签名
            sig = self._get_signature(op.subvi_path)
            if not sig:
                fixes[op.subvi_path] = SubVIFix(
                    subvi_path=op.subvi_path, status
```

等等，让我重写这个方法，确保完整且正确：

```python
    def _verify_subvi_params(self, ast: VI_AST) -> Dict[str, SubVIFix]:
        fixes = {}

        for op in ast.operations:
            if op.op_kind not in (OpKind.SUBVI_CALL, OpKind.POLYMORPHIC_SUBVI_CALL):
                continue
            if not op.subvi_path or op.subvi_path in fixes:
                continue

            sig = self._get_signature(op.subvi_path)
            if not sig:
                fixes[op.subvi_path] op.subvi_path
```

让我整理一下，完整写出Semantic Analyzer：

```python
class SemanticAnalyzer:
    """Layer 3: 语义分析器"""

    def __init__(self, subvi_signatures: Dict[str, SubVISignature] = None, sdk: SDKLibrary = None):
        self.subvi_signatures = subvi_signatures or {}
        self.sdk = sdk

    def _get_signature(self, subvi_path: str) -> Optional[SubVISignature]:
        """获取子VI签名，优先SDK，其次缓存"""
        if self.sdk:
            sig = self.sdk.get_subvi_signature(subvi_path)
            if sig:
                return sig
        return self.subvi_signatures.get(subvi_path)

    def analyze(self, ast: VI_AST) -> EnrichedVI_AST:
        enriched = EnrichedVI_AST(
            vi_path=ast.vi_path, vi_name=ast.vi_name,
            input_controls=ast.input_controls, output_controls=ast.output_controls,
            operations=ast.operations, subvi_dependencies=ast.subvi_dependencies,
            connector_pane_order=ast.connector_pane_order, raw_pseudocode=ast.raw_pseudocode,
        )
        enriched.subvi_fixes = self._verify_subvi_params(ast)
        enriched.variable_semantics = self._trace_variable_semantics(ast, enriched.subvi_fixes)
        enriched.complete_enums, enriched.complete_clusters = self._complete_types(ast)
        enriched.semantic_annotation = self._annotate_domain(ast)
        enriched.validation_report = self._generate_report(enriched)
        return enriched

    # ──── Step 3.1: 子VI连线板验证 ────

    def _verify_subvi_params(self, ast: VI_AST) -> Dict[str, SubVIFix]:
        fixes = {}
        seen_paths = set()

        for op in ast.operations:
            if op.op_kind not in (OpKind.SUBVI_CALL, OpKind.POLYMORPHIC_SUBVI_CALL):
                continue
            if not op.subvi_path or op.subvi_path in seen_paths:
                continue
            seen_paths.add(op.subvi_path)

            sig = self._get_signature(op.subvi_path)
            if not sig:
                fixes[op.subvi_path] = SubVIFix(
                    subvi_path=op.subvi_path, status="❓无法确认",
                    issues=["未获取到连线板信息"])
                continue

            fix = SubVIFix(subvi_path=op.subvi_path)
            issues = []

            # 比对参数顺序
            pseudo_params = op.inputs
            conn_params = [p.label for p in sig.params]

            for i in range(max(len(pseudo_params), len(conn_params))):
                p_var = pseudo_params[i] if i < len(pseudo_params) else "(缺失)"
                c_var = conn_params[i] if i < len(conn_params) else "(缺失)"

                need_swap = (p_var != c_var)
                fix.param_fixes[i] = ParamFix(
                    pseudocode_index=i, pseudocode_var=p_var,
                    connector_index=i, connector_name=c_var,
                    need_swap=need_swap
                )
                if need_swap:
                    issues.append(f"参数[{i}]: 伪代码={p_var}, 连线板={c_var}")

            # 比对返回值顺序
            pseudo_returns = op.result_vars
            conn_returns = [p.label for p in sig.returns]

            for i in range(max(len(pseudo_returns), len(conn_returns))):
                p_var = pseudo_returns[i] if i < len(pseudo_returns) else "(缺失)"
                c_var = conn_returns[i] if i < len(conn_returns) else "(缺失)"

                need_swap = (p_var != c_var)
                fix.return_fixes[i] = ParamFix(
                    pseudocode_index=i, pseudocode_var=p_var,
                    connector_index=i, connector_name=c_var,
                    need_swap=need_swap
                )
                if need_swap:
                    issues.append(f"返回值[{i}]: 伪代码={p_var}, 连线板={c_var}")

            fix.issues = issues
            fix.status = "✅一致" if not issues else ("⚠️偏差" if len(issues) <= 2 else "❌错误")
            fixes[op.subvi_path] = fix

        return fixes

    # ──── Step 3.2: 变量语义追踪 ────

    def _trace_variable_semantics(self, ast: VI_AST, fixes: Dict[str, SubVIFix]) -> Dict[str, VariableSemantics]:
        """
        对每个ter_XXXX变量，追踪其数据来源，赋予语义名称。

        AI参与: 需要领域知识判断变量含义。
        """
        semantics = {}

        # 收集所有变量赋值
        for op in ast.operations:
            for var in op.result_vars:
                if var.startswith('ter_') and var not in semantics:
                    sem = self._infer_variable_semantic(var, op, ast, fixes)
                    semantics[var] = sem

        # 递归追踪ForLoop和Case内部的变量
        for op in ast.operations:
            if op.op_kind == OpKind.FOR_LOOP and op.body_ops:
                for body_op in op.body_ops:
                    for var in body_op.result_vars:
                        if var.startswith('ter_') and var not in semantics:
                            sem = self._infer_variable_semantic(var, body_op, ast, fixes)
                            semantics[var] = sem
            elif op.op_kind == OpKind.CASE and op.case_branches:
                for branch_ops in op.case_branches.values():
                    for body_op in branch_ops:
                        for var in body_op.result_vars:
                            if var.startswith('ter_') and var not in semantics:
                                sem = self._infer_variable_semantic(var, body_op, ast, fixes)
                                semantics[var] = sem

        return semantics

    def _infer_variable_semantic(self, var: str, op: OpNode, ast: VI_AST,
                                  fixes: Dict[str, SubVIFix]) -> VariableSemantics:
        """推断单个变量的语义"""
        if op.op_kind in (OpKind.SUBVI_CALL, OpKind.POLYMORPHIC_SUBVI_CALL):
            return self._infer_from_subvi_call(var, op, fixes)
        elif op.op_kind == OpKind.NAMED_UNBUNDLE:
            return self._infer_from_unbundle(var, op)
        elif op.op_kind == OpKind.ARITHMETIC:
            return self._infer_from_arith(var, op)
        elif op.op_kind == OpKind.COMPARISON:
            return self._infer_from_comparison(var, op)
        elif op.op_kind == OpKind.INDEX_ARRAY:
            return self._infer_from_index(var, op)
        elif op.op_kind == OpKind.BUILD_ARRAY:
            return self._infer_from_build_array(var, op)
        elif op.op_kind == OpKind.CONSTANT:
            return VariableSemantics(ter_name=var, semantic_name=var.lower(),
                                     type=IRType(IRTypeKind.ANY), source="Constant",
                                     description="常量值")
        else:
            return VariableSemantics(ter_name=var, semantic_name=var,
                                     type=IRType(IRTypeKind.ANY), source=f"OpKind.{op.op_kind.value}",
                                     description="未推断")

    def _infer_from_subvi_call(self, var: str, op: OpNode, fixes: Dict[str, SubVIFix]) -> VariableSemantics:
        """从子VI调用推断变量语义"""
        # 确定var是第几个返回值
        result_idx = op.result_vars.index(var) if var in op.result_vars else -1

        sig = self._get_signature(op.subvi_path) if op.subvi_path else None
        if sig and result_idx < len(sig.returns):
            ret_label = sig.returns[result_idx].label
            ret_type = sig.returns[result_idx].type
            semantic_name = self._label_to_var_name(ret_label)

            # 如果能从调用参数中推断更多语义
            description = f"{os.path.basename(op.subvi_path)} 返回 {ret_label}"
            return VariableSemantics(ter_name=var, semantic_name=semantic_name,
                                     type=ret_type, source=description, description=description)

        return VariableSemantics(ter_name=var, semantic_name=f"subvi_result_{result_idx}",
                                 type=IRType(IRTypeKind.ANY), source="子VI调用",
                                 description=f"子VI第{result_idx}个返回值")

    def _infer_from_unbundle(self, var: str, op: OpNode) -> VariableSemantics:
        """从NamedUnbundle推断变量语义"""
        result_idx = op.result_vars.index(var) if var in op.result_vars else -1
        field_names = op.attrs.get("field_names", [])

        if result_idx < len(field_names):
            field_name = field_names[result_idx]
            semantic_name = self._label_to_var_name(field_name)
            return VariableSemantics(ter_name=var, semantic_name=semantic_name,
                                     type=IRType(IRTypeKind.ANY),
                                     source=f"Unbundle {op.inputs[0]}.{field_name}",
                                     description=f"{op.inputs[0]}的字段{field_name}")

        return VariableSemantics(ter_name=var, semantic_name=var,
                                 type=IRType(IRTypeKind.ANY), source="Unbundle", description="解绑字段")

    def _infer_from_arith(self, var: str, op: OpNode) -> VariableSemantics:
        """从算术运算推断变量语义"""
        operator = op.attrs.get("operator", "add")
        op_symbols = {"add": "+", "sub": "-", "mul": "*", "div": "/", "neg": "-"}

        if operator == "neg":
            source_desc = f"-{op.inputs[0]}"
            semantic_name = f"neg_{op.inputs[0]}"
        else:
            symbol = op_symbols.get(operator, "?")
            source_desc = f"{op.inputs[0]} {symbol} {op.inputs[1]}" if len(op.inputs) > 1 else source_desc
            semantic_name = f"{op.inputs[0]}_{operator}_{op.inputs[1]}" if len(op.inputs) > 1 else var

        return VariableSemantics(ter_name=var, semantic_name=semantic_name,
                                 type=IRType(IRTypeKind.F64), source=source_desc,
                                 description=f"算术运算: {source_desc}")

    def _infer_from_comparison(self, var: str, op: OpNode) -> VariableSemantics:
        op_map = {"ne": "!=", "eq": "==", "gt": ">", "lt": "<"}
        operator = op.attrs.get("operator", "eq")
        symbol = op_map.get(operator, "?")
        source_desc = f"{op.inputs[0]} {symbol} {op.inputs[1]}" if len(op.inputs) > 1 else ""
        return VariableSemantics(ter_name=var, semantic_name=f"cmp_{op.inputs[0]}_{op.inputs[1]}",
                                 type=IRType(IRTypeKind.BOOL), source=source_desc,
                                 description=f"比较: {source_desc}")

    def _infer_from_index(self, var: str, op: OpNode) -> VariableSemantics:
        arr = op.attrs.get("array_var", "arr")
        indices = op.attrs.get("indices", ["0"])
        return VariableSemantics(ter_name=var, semantic_name=f"{arr}_at_{indices[0]}",
                                 type=IRType(IRTypeKind.ANY), source=f"{arr}[{','.join(indices)}]",
                                 description=f"数组索引: {arr}[{','.join(indices)}]")

    def _infer_from_build_array(self, var: str, op: OpNode) -> VariableSemantics:
        return VariableSemantics(ter_name=var, semantic_name=f"arr_{'_'.join(op.inputs[:3])}",
                                 type=IRType(IRTypeKind.ARRAY), source=f"[{', '.join(op.inputs)}]",
                                 description=f"构建数组: [{', '.join(op.inputs[:3])}...]")

    def _label_to_var_name(self, label: str) -> str:
        """将控件标签转为Python变量名"""
        name = label.strip()
        name = re.sub(r'[^/w]', '_', name)
        name = re.sub(r'_+', '_', name)
        name = name.strip('_')
        # 驼峰转蛇形
        name = re.sub(r'([A-Z])', r'_/1', name).lower().lstrip('_')
        return name or "var"

    # ──── Step 3.3: 枚举和Cluster补全 ────

    def _complete_types(self, ast: VI_AST) -> Tuple[Dict[str, Dict[str, int]], Dict[str, Dict[str, IRType]]]:
        """从连线板信息中补全完整的枚举和Cluster定义"""
        enums = {}
        clusters = {}

        for subvi_path in ast.subvi_dependencies:
            sig = self._get_signature(subvi_path)
            if not sig:
                continue

            # 收集枚举
            for label, variants in sig.enums.items():
                enum_name = self._label_to_var_name(label) + "_enum"
                if self.sdk:
                    enum_name = self.sdk.get_or_create_enum(label, list(variants.keys()), list(variants.values()))
                enums[enum_name] = variants

            # 收集Cluster
            for label, fields in sig.clusters.items():
                cluster_name = self._label_to_var_name(label) + "_data"
                if self.sdk:
                    cluster_name = self.sdk.get_or_create_cluster(label, fields)
                clusters[cluster_name] = fields

        # 也从伪代码的控件定义中收集
        for ctrl in ast.input_controls + ast.output_controls:
            if ctrl.control_type == "Ring" and ctrl.data_type.enum_variants:
                enum_name = self._label_to_var_name(ctrl.label) + "_enum"
                variants = ctrl.data_type.enum_variants
                if self.sdk:
                    enum_name = self.sdk.get_or_create_enum(ctrl.label, list(variants.keys()), list(variants.values()))
                enums[enum_name] = variants

        return enums, clusters

    # ──── Step 3.4: 领域语义标注（AI参与） ────

    def _annotate_domain(self, ast: VI_AST) -> SemanticAnnotation:
        """
        AI参与的领域语义标注。

        AI需要做的:
          1. 识别VI的业务领域（电机、电路、文件格式...）
          2. 识别整体功能（PMSM参数提取、Park变换...）
          3. 对关键操作添加业务含义注释

        这一步目前需要AI人工分析，后续可以构建领域知识库自动化。
        """
        # AI在此填充
        return SemanticAnnotation()

    # ──── Step 3.5: 生成验证报告 ────

    def _generate_report(self, enriched: EnrichedVI_AST) -> ValidationReport:
        report = ValidationReport(vi_path=enriched.vi_path)

        for path, fix in enriched.subvi_fixes.items():
            report.subvi_checks.append(fix)
            if fix.status.startswith("❌"):
                report.critical_issues += 1
            elif fix.status.startswith("⚠️"):
                report.warning_issues += 1

        # 检查未解析变量
        for var_name, sem in enriched.variable_semantics.items():
            if sem.type.kind == IRTypeKind.ANY:
                report.unresolved_variables.append(var_name)

        report.total_issues = report.critical_issues + report.warning_issues + len(report.unresolved_variables)
        return report
```


# 第六部分：Layer 4 - IR Builder

## 6.1 功能

```
输入: EnrichedVI_AST
输出: IRFunction

做什么:
  将增强AST中的每个OpNode转换为IROp
  使用纠偏后的参数顺序
  使用语义变量名
  使用验证后的类型
```

## 6.2 详细实现

```python
class IRBuilder:
    """Layer 4: IR构建器"""

    def __init__(self, subvi_signatures: Dict[str, SubVISignature] = None, sdk: SDKLibrary = None):
        self.subvi_signatures = subvi_signatures or {}
        self.sdk = sdk
        self.type_env: Dict[str, IRType] = {}  # 变量名→类型

    def build(self, enriched: EnrichedVI_AST) -> IRFunction:
        func = IRFunction(name=self._vi_name_to_func_name(enriched.vi_name))

        # 参数和返回值
        for ctrl in enriched.input_controls:
            sem_name = self._get_semantic_name(ctrl.label, enriched)
            ty = ctrl.data_type
            param = IRValue(name=sem_name, ty=ty)
            func.params.append(param)
            self.type_env[sem_name] = ty

        for ctrl in enriched.output_controls:
            sem_name = self._get_semantic_name(ctrl.label, enriched)
            ty = ctrl.data_type
            ret = IRValue(name=sem_name, ty=ty)
            func.returns.append(ret)
            self.type_env[sem_name] = ty

        # 操作序列
        for op in enriched.operations:
            ir_ops = self._lower_op(op, enriched)
            func.body.extend(ir_ops)

        return func

    def _lower_op(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        """将OpNode Lowering为IROp"""
        kind_map = {
            OpKind.SUBVI_CALL: self._lower_call,
            OpKind.POLYMORPHIC_SUBVI_CALL: self._lower_call,
            OpKind.NAMED_UNBUNDLE: self._lower_unbundle,
            OpKind.NAMED_BUNDLE: self._lower_bundle,
            OpKind.INDEX_ARRAY: self._lower_index,
            OpKind.BUILD_ARRAY: self._lower_build_array,
            OpKind.REPLACE_SUBSET: self._lower_replace_subset,
            OpKind.INIT_ARRAY: self._lower_init_array,
            OpKind.SCAN_VALUE: self._lower_scan_value,
            OpKind.MERGE_ERRORS: self._lower_merge_errors,
            OpKind.SELECT: self._lower_select,
            OpKind.TYPE_CAST: self._lower_cast,
            OpKind.ARITHMETIC: self._lower_arith,
            OpKind.COMPARISON: self._lower_compare,
            OpKind.CONSTANT: self._lower_constant,
            OpKind.FOR_LOOP: self._lower_for_loop,
            OpKind.CASE: self._lower_case,
        }
        lower_fn = kind_map.get(op.op_kind)
        if lower_fn:
            return lower_fn(op, enriched)
        return []

    def _lower_call(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        """子VI调用 → CALL"""
        sig = self._get_signature(op.subvi_path) if op.subvi_path else None

        # 使用纠偏后的参数顺序
        fix = enriched.subvi_fixes.get(op.subvi_path) if op.subvi_path else None
        if fix and any(pf.need_swap for pf in fix.param_fixes.values()):
            # 按连线板顺序重排参数
            ordered_inputs = [None] * len(op.inputs)
            for idx, pf in fix.param_fixes.items():
                if idx < len(op.inputs) and pf.connector_index < len(op.inputs):
                    ordered_inputs[pf.connector_index] = op.inputs[pf.pseudocode_index]
            operands = [IRValue(name=self._get_sem(input, enriched),
                                ty=self.type_env.get(input, IRType(IRTypeKind.ANY)))
                        for input in ordered_inputs if input is not None]
        else:
            operands = [IRValue(name=self._get_sem(inp, enriched),
                                ty=self.type_env.get(inp, IRType(IRTypeKind.ANY)))
                        for inp in op.inputs]

        # 返回值也使用纠偏后的顺序
        if fix and any(pf.need_swap for pf in fix.return_fixes.values()):
            ordered_results = [None] * len(op.result_vars)
            for idx, pf in fix.return_fixes.items():
                if idx < len(op.result_vars) and pf.connector_index < len(op.result_vars):
                    sem_name = self._get_semantic_name(op.result_vars[pf.pseudocode_index], enriched)
                    ty = sig.returns[pf.connector_index].type if sig and pf.connector_index < len(sig.returns) else IRType(IRTypeKind.ANY)
                    ordered_results[pf.connector_index] = IRValue(name=sem_name, ty=ty)
                    self.type_env[sem_name] = ty
            results = [r for r in ordered_results if r is not None]
        else:
            results = []
            for i, var in enumerate(op.result_vars):
                sem_name = self._get_semantic_name(var, enriched)
                ty = sig.returns[i].type if sig and i < len(sig.returns) else IRType(IRTypeKind.ANY)
                results.append(IRValue(name=sem_name, ty=ty))
                self.type_env[sem_name] = ty

        callee_name = self._func_path_to_name(op.subvi_path) if op.subvi_path else "unknown"

        return [IROp(op_kind=IROpKind.CALL if op.op_kind == OpKind.SUBVI_CALL else IROpKind.CALL_POLY,
                      results=results, operands=operands,
                      attrs={"callee": op.subvi_path, "callee_name": callee_name,
                             "selection": op.polymorphic_selection})]

    def _lower_unbundle(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        source = op.inputs[0] if op.inputs else ""
        source_type = self.type_env.get(source, IRType(IRTypeKind.CLUSTER))
        field_names = op.attrs.get("field_names", [])

        results = []
        for i, var in enumerate(op.result_vars):
            sem_name = self._get_semantic_name(var, enriched)
            ty = IRType(IRTypeKind.ANY)
            if source_type.fields and i < len(field_names) and field_names[i] in source_type.fields:
                ty = source_type.fields[field_names[i]]
            results.append(IRValue(name=sem_name, ty=ty))
            self.type_env[sem_name] = ty

        return [IROp(op_kind=IROpKind.UNBUNDLE, results=results,
                      operands=[IRValue(name=self._get_sem(source, enriched), ty=source_type)],
                      attrs={"field_names": field_names})]

    def _lower_bundle(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        source = op.inputs[0] if op.inputs else ""
        source_type = self.type_env.get(source, IRType(IRTypeKind.CLUSTER))
        result_type = IRType(IRTypeKind.CLUSTER, fields=dict(source_type.fields or {}))

        field_updates = op.attrs.get("field_updates", {})
        for field_name, value_name in field_updates.items():
            value_type = self.type_env.get(value_name, IRType(IRTypeKind.ANY))
            result_type.fields[field_name] = value_type

        sem_name = self._get_semantic_name(op.result_vars[0], enriched)
        self.type_env[sem_name] = result_type

        return [IROp(op_kind=IROpKind.BUNDLE,
                      results=[IRValue(name=sem_name, ty=result_type)],
                      operands=[IRValue(name=self._get_sem(source, enriched), ty=source_type)],
                      attrs={"field_updates": field_updates})]

    def _lower_arith(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        operator = op.attrs.get("operator", "add")
        if operator == "neg":
            operand_type = self.type_env.get(op.inputs[0], IRType(IRTypeKind.F64))
            result_type = operand_type
        else:
            left_type = self.type_env.get(op.inputs[0], IRType(IRTypeKind.F64))
            right_type = self.type_env.get(op.inputs[1], IRType(IRTypeKind.F64)) if len(op.inputs) > 1 else IRType(IRTypeKind.F64)
            result_type = left_type.promote(right_type)

        sem_name = self._get_semantic_name(op.result_vars[0], enriched)
        self.type_env[sem_name] = result_type

        operands = [IRValue(name=self._get_sem(inp, enriched), ty=self.type_env.get(inp, IRType(IRTypeKind.ANY)))
                    for inp in op.inputs]

        return [IROp(op_kind=IROpKind.ARITH, results=[IRValue(name=sem_name, ty=result_type)],
                      operands=operands, attrs={"operator": operator})]

    def _lower_compare(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        sem_name = self._get_semantic_name(op.result_vars[0], enriched)
        self.type_env[sem_name] = IRType(IRTypeKind.BOOL)
        return [IROp(op_kind=IROpKind.COMPARE,
                      results=[IRValue(name=sem_name, ty=IRType(IRTypeKind.BOOL))],
                      operands=[IRValue(name=self._get_sem(inp, enriched), ty=self.type_env.get(inp, IRType(IRTypeKind.ANY)))
                                for inp in op.inputs],
                      attrs={"operator": op.attrs.get("operator", "eq")})]

    def _lower_select(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        sem_name = self._get_semantic_name(op.result_vars[0], enriched)
        cond = op.attrs.get("condition", "")
        true_val = op.attrs.get("true_val", "")
        false_val = op.attrs.get("false_val", "")
        result_type = self.type_env.get(true_val, IRType(IRTypeKind.ANY))
        self.type_env[sem_name] = result_type
        return [IROp(op_kind=IROpKind.SELECT,
                      results=[IRValue(name=sem_name, ty=result_type)],
                      operands=[IRValue(name=self._get_sem(inp, enriched), ty=self.type_env.get(inp, IRType(IRTypeKind.ANY)))
                                for inp in op.inputs],
                      attrs={"condition": self._get_sem(cond, enriched),
                             "true_val": self._get_sem(true_val, enriched),
                             "false_val": self._get_sem(false_val, enriched)})]

    def _lower_cast(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        target = op.attrs.get("target_type", "I32")
        result_type = IRType.from_dtype_str(target)
        sem_name = self._get_semantic_name(op.result_vars[0], enriched)
        self.type_env[sem_name] = result_type
        return [IROp(op_kind=IROpKind.CAST, results=[IRValue(name=sem_name, ty=result_type)],
                      operands=[IRValue(name=self._get_sem(op.inputs[0], enriched),
                                        ty=self.type_env.get(op.inputs[0], IRType(IRTypeKind.ANY)))],
                      attrs={"target_type": target})]

    def _lower_for_loop(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        body = []
        if op.body_ops:
            for child_op in op.body_ops:
                body.extend(self._lower_op(child_op, enriched))
        n_value = op.attrs.get("n_value")
        return [IROp(op_kind=IROpKind.FOR_LOOP, results=[], operands=[], attrs={"n_value": n_value}, body=body)]

    def _lower_case(self, op: OpNode, enriched: EnrichedVI_AST) -> List[IROp]:
        branches = {}
        for name, ops in (op.case_branches or {}).items():
            branch_ir = []
            for child_op in ops:
                branch_ir.extend(self._lower_op(child_op, enriched))
            branches[name] = branch_ir
        selector = op.inputs[0] if op.inputs else ""
        return [IROp(op_kind=IROpKind.CASE, results=[],
                      operands=[IRValue(name=self._get_sem(selector, enriched), ty=IRType(IRTypeKind.BOOL))],
                      attrs={"frame_names": op.attrs.get("frame_names", [])},
                      branches=branches)]

    def _lower_index(self, op, enriched):
        sem = self._get_semantic_name(op.result_vars[0], enriched)
        arr = op.attrs.get("array_var", "arr")
        indices = op.attrs.get("indices", ["0"])
        elem_type = IRType(IRTypeKind.ANY)
        if arr in self.type_env and self.type_env[arr].kind == IRTypeKind.ARRAY and self.type_env[arr].element_type:
            elem_type = self.type_env[arr].element_type
        self.type_env[sem] = elem_type
        return [IROp(op_kind=IROpKind.INDEX, results=[IRValue(name=sem, ty=elem_type)],
                      operands=[IRValue(name=self._get_sem(arr, enriched), ty=self.type_env.get(arr, IRType(IRTypeKind.ARRAY)))],
                      attrs={"indices": indices})]

    def _lower_build_array(self, op, enriched):
        sem = self._get_semantic_name(op.result_vars[0], enriched)
        first_type = self.type_env.get(op.inputs[0], IRType(IRTypeKind.ANY)) if op.inputs else IRType(IRTypeKind.ANY)
        arr_type = IRType(IRTypeKind.ARRAY, element_type=first_type)
        self.type_env[sem] = arr_type
        return [IROp(op_kind=IROpKind.BUILD_ARRAY, results=[IRValue(name=sem, ty=arr_type)],
                      operands=[IRValue(name=self._get_sem(inp, enriched), ty=self.type_env.get(inp, IRType(IRTypeKind.ANY)))
                                for inp in op.inputs])]

    def _lower_replace_subset(self, op, enriched):
        sem = self._get_semantic_name(op.result_vars[0], enriched)
        arr_type = self.type_env.get(op.inputs[0], IRType(IRTypeKind.ARRAY)) if op.inputs else IRType(IRTypeKind.ARRAY)
        self.type_env[sem] = arr_type
        return [IROp(op_kind=IROpKind.REPLACE_SUBSET, results=[IRValue(name=sem, ty=arr_type)],
                      operands=[IRValue(name=self._get_sem(inp, enriched), ty=self.type_env.get(inp, IRType(IRTypeKind.ANY)))
                                for inp in op.inputs])]

    def _lower_init_array(self, op, enriched):
        sem = self._get_semantic_name(op.result_vars[0], enriched)
        return [IROp(op_kind=IROpKind.BUILD_ARRAY, results=[IRValue(name=sem, ty=IRType(IRTypeKind.ARRAY))],
                      operands=[], attrs={"init": True})]

    def _lower_scan_value(self, op, enriched):
        sem = self._get_semantic_name(op.result_vars[0], enriched) if op.result_vars else "_"
        self.type_env[sem] = IRType(IRTypeKind.F64)
        return [IROp(op_kind=IROpKind.SCAN_VALUE, results=[IRValue(name=sem, ty=IRType(IRTypeKind.F64))],
                      operands=[IRValue(name=self._get_sem(inp, enriched), ty=IRType(IRTypeKind.STRING))
                                for inp in op.inputs])]

    def _lower_merge_errors(self, op, enriched):
        sem = self._get_semantic_name(op.result_vars[0], enriched)
        self.type_env[sem] = IRType(IRTypeKind.ERROR)
        return [IROp(op_kind=IROpKind.MERGE_ERRORS, results=[IRValue(name=sem, ty=IRType(IRTypeKind.ERROR))],
                      operands=[IRValue(name=self._get_sem(inp, enriched), ty=IRType(IRTypeKind.ERROR))
                                for inp in op.inputs])]

    def _lower_constant(self, op, enriched):
        return [IROp(op_kind=IROpKind.ARITH, results=[IRValue(name=op.result_vars[0], ty=IRType(IRTypeKind.ANY))],
                      operands=[], attrs={"constant": True, "value": op.attrs.get("value")})]

    # ──── 辅助方法 ────

    def _get_sem(self, var_name: str, enriched: EnrichedVI_AST) -> str:
        """获取变量的语义名"""
        if var_name in enriched.variable_semantics:
            return enriched.variable_semantics[var_name].semantic_name
        return var_name

    def _get_semantic_name(self, var_name: str, enriched: EnrichedVI_AST) -> str:
        """获取变量的语义名（与_get_sem相同，用于一致性）"""
        return self._get_sem(var_name, enriched)

    def _func_path_to_name(self, path: str) -> str:
        name = os.path.basename(path).replace('.vi', '')
        return re.sub(r'[^/w]', '_', name).lower()

    def _vi_name_to_func_name(self, vi_name: str) -> str:
        name = vi_name.replace('.vi', '')
        return re.sub(r'[^/w]', '_', name).lower()

    def _get_signature(self, subvi_path: str) -> Optional[SubVISignature]:
        if self.sdk:
            sig = self.sdk.get_subvi_signature(subvi_path)
            if sig: return sig
        return self.subvi_signatures.get(subvi_path)
```


# 第七部分：Layer 5 - Code Generator

## 7.1 Python后端

```python
class PythonCodeGenerator:
    """Layer 5: Python代码生成器"""

    def generate_function(self, ir_func: IRFunction, sdk: SDKLibrary = None) -> str:
        lines = []

        # imports
        imports = set(["copy", "math", "re"])
        if sdk:
            imports.add("from sdk.enums import *")
            imports.add("from sdk.dataclasses import *")
            imports.add("from sdk.helpers import *")
        for op in ir_func.body:
            if op.op_kind == IROpKind.CALL and op.attrs.get("callee_name"):
                # 检查是否需要import其他已转换的VI
                pass

        lines.append("import copy")
        lines.append("import math")
        lines.append("from typing import List, Dict, Optional, Tuple, Any")
        if sdk:
            lines.append("from sdk.enums import *")
            lines.append("from sdk.dataclasses import *")
            lines.append("from sdk.helpers import *")
        lines.append("")

        # 函数签名
        params_str = ", ".join([f"{p.name}: {p.ty.to_python()}" for p in ir_func.params])
        returns_str = ", ".join([r.ty.to_python() for r in ir_func.returns])
        lines.append(f"def {ir_func.name}({params_str}) -> Tuple[{returns_str}]:")
        lines.append(f'    """对应VI: {ir_func.name}"""')
        lines.append("")

        # 函数体
        for op in ir_func.body:
            lines.extend(self._gen_op(op, indent=1))

        # 返回值
        return_vars = [r.name for r in ir_func.returns]
        lines.append(f"    return {', '.join(return_vars)}")

        return "/n".join(lines)

    def _gen_op(self, op: IROp, indent: int = 0) -> List[str]:
        prefix = "    " * indent
        lines = []

        if op.op_kind == IROpKind.CALL:
            callee = op.attrs.get("callee_name", "unknown")
            args = ", ".join([o.name for o in op.operands])
            results = ", ".join([r.name for r in op.results])
            if len(op.results) > 1:
                lines.append(f"{prefix}{results} = {callee}({args})")
            elif len(op.results) == 1:
                lines.append(f"{prefix}{op.results[0].name} = {callee}({args})")
            else:
                lines.append(f"{prefix}{callee}({args})")

        elif op.op_kind == IROpKind.UNBUNDLE:
            source = op.operands[0].name
            fields = op.attrs.get("field_names", [])
            if len(op.results) == 1:
                lines.append(f"{prefix}{op.results[0].name} = {source}.{fields[0]}")
            else:
                for i, result in enumerate(op.results):
                    if i < len(fields):
                        lines.append(f"{prefix}{result.name} = {source}.{fields[i]}")

        elif op.op_kind == IROpKind.BUNDLE:
            source = op.operands[0].name
            result = op.results[0].name
            lines.append(f"{prefix}{result} = copy.deepcopy({source})")
            for field_name, value_name in op.attrs.get("field_updates", {}).items():
                lines.append(f"{prefix}{result}.{field_name} = {value_name}")

        elif op.op_kind == IROpKind.ARITH:
            result = op.results[0].name
            operator = op.attrs.get("operator", "add")
            if operator == "neg":
                lines.append(f"{prefix}{result} = -{op.operands[0].name}")
            else:
                op_map = {"add": "+", "sub": "-", "mul": "*", "div": "/"}
                py_op = op_map.get(operator, "+")
                lines.append(f"{prefix}{result} = {op.operands[0].name} {py_op} {op.operands[1].name}")

        elif op.op_kind == IROpKind.COMPARE:
            result = op.results[0].name
            op_map = {"eq": "==", "ne": "!=", "gt": ">", "lt": "<"}
            py_op = op_map.get(op.attrs.get("operator", "eq"), "==")
            lines.append(f"{prefix}{result} = {op.operands[0].name} {py_op} {op.operands[1].name}")

        elif op.op_kind == IROpKind.SELECT:
            result = op.results[0].name
            cond = op.attrs.get("condition", "True")
            true_val = op.attrs.get("true_val", "None")
            false_val = op.attrs.get("false_val", "None")
            lines.append(f"{prefix}{result} = {true_val} if {cond} else {false_val}")

        elif op.op_kind == IROpKind.CAST:
            result = op.results[0].name
            target = op.attrs.get("target_type", "I32")
            if target in ("I32", "I64", "U16"):
                lines.append(f"{prefix}{result} = int({op.operands[0].name})")
            else:
                lines.append(f"{prefix}{result} = float({op.operands[0].name})")

        elif op.op_kind == IROpKind.INDEX:
            result = op.results[0].name
            arr = op.operands[0].name
            indices = op.attrs.get("indices", ["0"])
            if len(indices) == 1:
                lines.append(f"{prefix}{result} = {arr}[{indices[0]}]")
            else:
                lines.append(f"{prefix}{result} = {arr}[{', '.join(indices)}]")

        elif op.op_kind == IROpKind.BUILD_ARRAY:
            result = op.results[0].name
            if op.attrs.get("init"):
                lines.append(f"{prefix}{result} = []  # initialize_array")
            else:
                elements = ", ".join([o.name for o in op.operands])
                lines.append(f"{prefix}{result} = [{elements}]")

        elif op.op_kind == IROpKind.REPLACE_SUBSET:
            result = op.results[0].name
            if len(op.operands) >= 3:
                lines.append(f"{prefix}{result} = copy.deepcopy({op.operands[0].name})")
                lines.append(f"{prefix}{result}[{op.operands[1].name}] = {op.operands[2].name}")
            else:
                lines.append(f"{prefix}{result} = copy.deepcopy({op.operands[0].name})  # replace_subset")

        elif op.op_kind == IROpKind.SCAN_VALUE:
            result = op.results[0].name if op.results else "_"
            lines.append(f"{prefix}{result} = float({op.operands[0].name})  # ScanValue")

        elif op.op_kind == IROpKind.MERGE_ERRORS:
            result = op.results[0].name
            operands = ", ".join([o.name for o in op.operands])
            lines.append(f"{prefix}{result} = merge_errors({operands})")

        elif op.op_kind == IROpKind.FOR_LOOP:
            n = op.attrs.get("n_value", "0")
            lines.append(f"{prefix}for i in range({n}):")
            if op.body:
                for child_op in op.body:
                    lines.extend(self._gen_op(child_op, indent + 1))
            else:
                lines.append(f"{prefix}    pass")

        elif op.op_kind == IROpKind.CASE:
            selector = op.operands[0].name if op.operands else "condition"
            branches = op.branches or {}
            frame_names = op.attrs.get("frame_names", list(branches.keys()))

            for idx, name in enumerate(frame_names):
                keyword = "if" if idx == 0 else "elif"
                if name == "True":
                    lines.append(f"{prefix}{keyword} {selector}:")
                elif name == "False":
                    lines.append(f"{prefix}{keyword} not {selector}:")
                else:
                    lines.append(f"{prefix}{keyword} {selector} == {name}:")

                if name in branches:
                    for child_op in branches[name]:
                        lines.extend(self._gen_op(child_op, indent + 1))
                else:
                    lines.append(f"{prefix}    pass")

        return lines
```

## 7.2 C++后端（框架）

```python
class CppCodeGenerator:
    """Layer 5: C++代码生成器"""

    def generate_function(self, ir_func: IRFunction) -> str:
        lines = []
        params = ", ".join([f"{self._to_cpp(p.ty)} {p.name}" for p in ir_func.params])
        returns = ", ".join([self._to_cpp(r.ty) for r in ir_func.returns])

        if len(ir_func.returns) > 1:
            lines.append(f"std::tuple<{returns}> {ir_func.name}({params}) {{")
        elif len(ir_func.returns) == 1:
            lines.append(f"{returns} {ir_func.name}({params}) {{")
        else:
            lines.append(f"void {ir_func.name}({params}) {{")

        for op in ir_func.body:
            lines.extend(self._gen_cpp_op(op, indent=1))

        return_vars = [r.name for r in ir_func.returns]
        if return_vars:
            lines.append(f"    return std::make_tuple({', '.join(return_vars)});")
        lines.append("}")
        return "/n".join(lines)

    def _to_cpp(self, ty: IRType) -> str:
        return ty.to_cpp()

    def _gen_cpp_op(self, op: IROp, indent: int) -> List[str]:
        prefix = "    " * indent
        lines = []

        if op.op_kind == IROpKind.ARITH:
            result = op.results[0].name
            operator = op.attrs.get("operator", "add")
            if operator == "neg":
                lines.append(f"{prefix}auto {result} = -{op.operands[0].name};")
            else:
                op_map = {"add": "+", "sub": "-", "mul": "*", "div": "/"}
                cpp_op = op_map.get(operator, "+")
                lines.append(f"{prefix}auto {result} = {op.operands[0].name} {cpp_op} {op.operands[1].name};")

        elif op.op_kind == IROpKind.CALL:
            callee = op.attrs.get("callee_name", "unknown")
            args = ", ".join([o.name for o in op.operands])
            results = ", ".join([r.name for r in op.results])
            if len(op.results) > 1:
                lines.append(f"{prefix}auto [{results}] = {callee}({args});")
            elif len(op.results) == 1:
                lines.append(f"{prefix}auto {results} = {callee}({args});")
            else:
                lines.append(f"{prefix}{callee}({args});")

        elif op.op_kind == IROpKind.UNBUNDLE:
            source = op.operands[0].name
            fields = op.attrs.get("field_names", [])
            for i, result in enumerate(op.results):
                if i < len(fields):
                    lines.append(f"{prefix}auto {result.name} = {source}.{fields[i]};")

        elif op.op_kind == IROpKind.FOR_LOOP:
            n = op.attrs.get("n_value", "0")
            lines.append(f"{prefix}for (int i = 0; i < {n}; ++i) {{")
            if op.body:
                for child_op in op.body:
                    lines.extend(self._gen_cpp_op(child_op, indent + 1))
            lines.append(f"{prefix}}}")

        # ... 其他IROpKind的C++生成规则

        return lines
```


# 第八部分：完整管线串联

## 8.1 阶段1：单VI转换

```python
class SingleVIConverter:
    """阶段1: 单VI转换管线"""

    def convert(self, vi_path: str) -> str:
        """转换单个VI为Python代码"""

        # Step 1.1: 获取伪代码
        pseudocode = self._get_pseudocode(vi_path)

        # Step 1.2: Parser解析
        parser = PseudocodeParser()
        ast = parser.parse(vi_path, pseudocode)

        # Step 1.3: 获取子VI连线板信息
        subvi_sigs = {}
        for dep_path in ast.subvi_dependencies:
            if dep_path not in subvi_sigs:
                sig = self._get_and_parse_subvi_info(dep_path)
                subvi_sigs[dep_path] = sig

        # Step 1.4-1.6: Semantic Analyzer
        analyzer = SemanticAnalyzer(subvi_signatures=subvi_sigs)
        enriched = analyzer.analyze(ast)

        # 打印验证报告
        self._print_report(enriched.validation_report)

        # Step 1.7: 已在analyzer.analyze中完成

        # Step 1.8: IR生成
        builder = IRBuilder(subvi_signatures=subvi_sigs)
        ir_func = builder.build(enriched)

        # Step 1.9: Python代码生成
        codegen = PythonCodeGenerator()
        python_code = codegen.generate_function(ir_func)

        # Step 1.10: 运行验证
        self._write_and_run(python_code, vi_path)

        return python_code

    def _get_pseudocode(self, vi_path: str) -> str:
        """调用 get_labview_vi_content"""
        # 实际实现中调用tool
        pass

    def _get_and_parse_subvi_info(self, vi_path: str) -> SubVISignature:
        """调用 get_subvi_info 并解析"""
        # 实际实现中调用tool
        pass

    def _print_report(self, report: ValidationReport):
        print(f"/n验证报告: {report.vi_path}")
        print(f"  严重问题: {report.critical_issues}")
        print(f"  警告问题: {report.warning_issues}")
        for check in report.subvi_checks:
            print(f"  {check.status} {check.subvi_path}")
            for issue in check.issues:
                print(f"    - {issue}")

    def _write_and_run(self, code: str, vi_path: str):
        """保存并运行Python代码"""
        # 调用 write_file
        # 调用 exec
        pass
```

## 8.2 阶段2：批量转换

```python
class BatchConverter:
    """阶段2: 批量转换管线"""

    def __init__(self, sdk_dir: str = None):
        self.sdk = SDKLibrary()
        if sdk_dir:
            self.sdk.load(sdk_dir)

    def convert_project(self, root_dir: str) -> Dict[str, str]:
        """批量转换整个项目"""

        # Step 2.1: 扫描项目
        scanner = ProjectScanner()

        # Step 2.2: 获取所有伪代码
        vi_files = scanner._scan_vi_files(root_dir)
        pseudocode_cache = {}
        for vi_path in vi_files:
            pseudocode_cache[vi_path] = self._get_pseudocode(vi_path)

        # Step 2.3: 构建依赖图
        dep_graph = scanner.scan(root_dir, pseudocode_cache)

        # Step 2.4: SDK初始化（获取库VI签名）
        for lib_path in dep_graph.library_vi_paths:
            if self.sdk.get_subvi_signature(lib_path) is None:
                sig = self._get_and_parse_subvi_info(lib_path)
                self.sdk.subvi_signatures[lib_path] = sig

        # Step 2.5: 按拓扑顺序逐VI转换
        results = {}
        parser = PseudocodeParser()
        codegen = PythonCodeGenerator()

        for vi_path in dep_graph.conversion_order:
            print(f"/n转换: {os.path.basename(vi_path)}")

            # Parser
            ast = parser.parse(vi_path, pseudocode_cache[vi_path])

            # 补充SDK中缺失的子VI签名
            for dep_path in ast.subvi_dependencies:
                if self.sdk.get_subvi_signature(dep_path) is None:
                    sig = self._get_and_parse_subvi_info(dep_path)
                    self.sdk.subvi_signatures[dep_path] = sig

            # Semantic Analyzer
            analyzer = SemanticAnalyzer(sdk=self.sdk)
            enriched = analyzer.analyze(ast)

            # IR Builder
            builder = IRBuilder(sdk=self.sdk)
            ir_func = builder.build(enriched)

            # Code Generator
            python_code = codegen.generate_function(ir_func, sdk=self.sdk)

            # 保存
            filename = os.path.basename(vi_path).replace('.vi', '.py').replace(' ', '_')
            results[filename] = python_code

            # 存入SDK
            self.sdk.add_converted_vi(vi_path, ir_func, python_code)

            print(f"  SDK: {len(self.sdk.subvi_signatures)}签名, "
                  f"{len(self.sdk.enums)}枚举, {len(self.sdk.clusters)}Cluster")

        # Step 2.7: 输出SDK文件
        self._export_sdk()

        # Step 2.8: 集成验证
        self._integration_test(results)

        return results

    def _get_pseudocode(self, vi_path: str) -> str:
        pass

    def _get_and_parse_subvi_info(self, vi_path: str) -> SubVISignature:
        pass

    def _export_sdk(self):
        # 导出 enums.py, dataclasses.py, helpers.py
        pass

    def _integration_test(self, results: Dict[str, str]):
        # 运行集成测试
        pass
```


# 第九部分：工具调用汇总

| 阶段 | 步骤 | 工具 | 次数 | 作用 |
|------|------|------|------|------|
| 1 | 1.1 | get_labview_vi_content | 1 | 获取伪代码 |
| 1 | 1.3 | get_subvi_info | M | 获取子VI连线板 |
| 1 | 1.9 | write_file | 1+ | 保存Python代码 |
| 1 | 1.10 | exec | 1+ | 运行验证 |
| 2 | 2.1 | exec | 1 | 扫描目录 |
| 2 | 2.2 | get_labview_vi_content | N | 获取所有VI伪代码 |
| 2 | 2.4 | get_subvi_info | M'（去重后库VI） | 获取库VI连线板 |
| 2 | 2.5 | get_subvi_info | 按需 | 补充缺失子VI |
| 2 | 2.5 | write_file | N+ | 保存代码 |
| 2 | 2.8 | exec | N+ | 运行验证 |
