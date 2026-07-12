# AI助手工具调用完整指导文档

## 文档版本历史
| 版本 | 日期 | 修改人 | 修改说明 |
|------|------|--------|----------|
| V1.0 | 2025-01-22 | AI Assistant | 初始版本，完整描述工具调用机制 |
| V1.1 | 2026-07-11 | AI Assistant | 修正正则/命令转义错误；补齐附录缺失的3个工具Schema；统一目录分隔符说明；补充工作流步骤2.6；错误分类增加空结果与COM会话失效两类 |

---

## 目录
1. [概述](#1-概述)
2. [工具调用机制](#2-工具调用机制)
3. [工具识别与选择逻辑](#3-工具识别与选择逻辑)
4. [参数构造规则](#4-参数构造规则)
5. [多轮调用策略](#5-多轮调用策略)
6. [用户交互命令指南](#6-用户交互命令指南)
7. [典型工作流程](#7-典型工作流程)
8. [内部决策逻辑](#8-内部决策逻辑)
9. [优化与最佳实践](#9-优化与最佳实践)
10. [附录：工具Schema定义](#10-附录工具schema定义)

---

## 1. 概述

### 1.1 目的
本文档详细描述了AI助手在VI转Python项目中如何识别、选择和调用底层工具的完整机制，帮助用户理解AI的工作原理，并有效指导AI完成任务。

### 1.2 核心概念
AI助手采用**函数调用（Function Calling）**机制，这是一种标准化的工具使用方式：
- AI能够理解工具的**Schema**（接口定义）
- AI根据用户输入**自主决策**调用哪些工具
- AI处理工具返回结果，**决定下一步动作**
- 支持多轮交互和并行调用

### 1.3 可用工具清单

| 工具名称 | 功能描述 | 主要参数 | 调用频率 |
|---------|---------|---------|---------|
| `get_labview_vi_content` | 获取VI程序框图伪代码 | `vi_path`, `need_pic` | 高 |
| `get_subvi_info` | 获取子VI连线板信息 | `vi_path`, `need_pic` | 中 |
| `write_file` | 写入文件 | `name_or_relative_path`, `content` | 高 |
| `exec` | 执行CMD命令 | `cmd`, `working_directory` | 高 |
| `create_folder` | 创建文件夹 | `name_or_relative_path` | 低 |
| `get_file_text` | 读取文件内容 | `filename` | 低 |
| `get_vis_of_a_folder` | 列出文件夹下VI | `folder` | 中 |
| `get_labview_example_folder` | 获取LabVIEW范例目录根路径 | （无参数） | 低 |

---

## 2. 工具调用机制

### 2.1 调用流程图

```
用户输入
    ↓
[需求分析]
    ├─ 识别用户意图
    ├─ 提取关键参数
    └─ 匹配管线阶段
    ↓
[工具选择]
    ├─ 从可用工具列表中选择
    └─ 判断是否需要并行
    ↓
[参数构造]
    ├─ 从输入中提取
    ├─ 从上下文获取
    └─ 设置默认值
    ↓
[工具执行]
    ↓
[结果处理]
    ├─ 解析返回数据
    ├─ 更新上下文状态
    └─ 检查错误/异常
    ↓
[下一步决策]
    ├─ 继续调用下一个工具
    ├─ 返回结果给用户
    ├─ 进入错误修复循环
    └─ 等待用户指令
```

### 2.2 调用模式

#### 2.2.1 单轮调用
适用于独立任务，无需依赖前序结果。
```xml
<!-- 示例：读取文件 -->
<invoke name="get_file_text">
  <parameter name="filename">C:/Users/xxx/config.txt</parameter>
</invoke>
```

#### 2.2.2 链式多轮调用
适用于任务存在明确依赖关系的场景。
```
第1轮：get_labview_vi_content
   ↓ 返回伪代码
第2轮：解析伪代码 → 提取子VI路径
   ↓
第3轮：get_subvi_info (多个)
   ↓ 返回子VI签名
第4轮：write_file (生成代码)
```

#### 2.2.3 循环调用
适用于批量处理或错误修复场景。
```
for each VI in project:
    调用工具集处理VI
    if 验证失败:
        修复 → 重试
```

---

## 3. 工具识别与选择逻辑

### 3.1 意图识别层次

AI通过三个层次识别用户的真实意图：

#### 层次1：直接指令匹配
```
用户输入: "获取这个VI的代码"
匹配关键词: "获取", "VI", "代码"
选定工具: get_labview_vi_content
```

#### 层次2：上下文推理
```
用户输入: "转换这个VI项目"
隐含需求:
  1. 需要VI代码 → get_labview_vi_content
  2. 需要依赖信息 → get_subvi_info
  3. 需要保存结果 → write_file
  4. 需要验证正确性 → exec
选定工具集: [get_labview_vi_content, get_subvi_info, write_file, exec]
```

#### 层次3：管线阶段匹配
根据《工具调用详细说明.md》中定义的管线，AI自动匹配阶段：

| 阶段 | 步骤 | 工具选择 |
|------|------|---------|
| 阶段1 | 步骤1.1 | `get_labview_vi_content` |
| 阶段1 | 步骤1.3 | `get_subvi_info` (并行) |
| 阶段1 | 步骤1.9 | `write_file` |
| 阶段1 | 步骤1.10 | `exec` |
| 阶段2 | 步骤2.1 | `exec` (扫描) |
| 阶段2 | 步骤2.2 | `get_labview_vi_content` (批量) |
| 阶段2 | 步骤2.4 | `get_subvi_info` (批量) |

### 3.2 触发条件矩阵

| 触发条件 | 优先选择 | 备选方案 |
|---------|---------|---------|
| 出现VI路径 | `get_labview_vi_content` | - |
| 提到"子VI"或"依赖" | `get_subvi_info` | - |
| 提到"保存"、"写入" | `write_file` | - |
| 提到"运行"、"执行"、"验证" | `exec` | - |
| 提到"创建文件夹"或目录不存在 | `create_folder` | - |
| 提到"扫描"、"所有VI" | `exec` (递归脚本) | `get_vis_of_a_folder` |
| 错误出现 | 修复代码 → `write_file` + `exec` | - |

---

## 4. 参数构造规则

### 4.1 get_labview_vi_content

**Schema:**
```json
{
  "vi_path": "string (required)",
  "need_pic": "boolean (optional, default: false)"
}
```

**参数构造逻辑:**

| 参数来源 | 示例 | 说明 |
|---------|------|------|
| 用户输入 | `vi_path = "D:/project/MyVI.vi"` | 直接从用户话语中提取 |
| 上下文列表 | `vi_path = vi_list[0]` | 从扫描结果中取第一个 |
| 常量 | `need_pic = false` | 批量转换时通常不截图 |
| 用户指定 | `need_pic = true` | 用户明确要求"截图" |

**示例调用:**
```xml
<invoke name="get_labview_vi_content">
  <parameter name="vi_path">D:/project/StarSim/Main.vi</parameter>
  <parameter name="need_pic">true</parameter>
</invoke>
```

### 4.2 get_subvi_info

**Schema:**
```json
{
  "vi_path": "string (required)",
  "need_pic": "boolean (optional, default: false)"
}
```

**参数构造逻辑:**
1. **vi_path**: 从前一步 `get_labview_vi_content` 的返回值中提取
   ```python
   pattern = re.compile(r'r"([^"]+\.vi)"')
   subvi_paths = pattern.findall(pseudocode)
   ```
2. **need_pic**: 批量调用时设为 `false` 以节省时间

**并行调用示例:**
```xml
<!-- 三个子VI无依赖，可同时调用 -->
<invoke name="get_subvi_info">
  <parameter name="vi_path">D:/lib/GetDBL.vi</parameter>
  <parameter name="need_pic">false</parameter>
</invoke>
<invoke name="get_subvi_info">
  <parameter name="vi_path">D:/lib/Format.vi</parameter>
  <parameter name="need_pic">false</parameter>
</invoke>
<invoke name="get_subvi_info">
  <parameter name="vi_path">D:/lib/Bundle.vi</parameter>
  <parameter name="need_pic">false</parameter>
</invoke>
```

### 4.3 write_file

**Schema:**
```json
{
  "name_or_relative_path": "string (required)",
  "content": "string (required)"
}
```

**参数构造逻辑:**

| 参数 | 构造规则 | 示例 |
|-----|---------|------|
| `name_or_relative_path` | 从VI文件名转换 | `"PMSMMachineProcess.vi"` → `"pmsm_machine_process.py"` |
| | 目录结构规范化 | `"vi_modules/pmsm_machine_process.py"` |
| `content` | 代码生成器输出 | 伪代码转换后的完整Python代码 |

**文件名规范化代码:**
```python
def normalize_filename(vi_name):
    # 去掉扩展名
    name = vi_name.replace('.vi', '')
    # 替换特殊字符
    name = name.replace(' ', '_')
    name = name.replace('(', '')
    name = name.replace(')', '')
    # 加上.py扩展名
    return name.lower() + '.py'
```

### 4.4 exec

**Schema:**
```json
{
  "cmd": "string (required)",
  "working_directory": "string (required)"
}
```

**参数构造逻辑:**

| 场景 | cmd 构造 | working_directory 构造 |
|-----|---------|----------------------|
| 运行验证 | `"python -X utf8 {filename}.py"` | `"C:/Users/{user}/Desktop/my_project"` |
| 扫描目录 | `"python -c \"import os; [print(os.path.join(dp,f)) for dp,dn,fn in os.walk(r'{root_dir}') for f in fn if f.endswith('.vi')]\""` | 项目根目录 |
| 集成测试 | `"python -X utf8 tests/test_integration.py"` | 项目根目录 |

**重要说明:**
- 必须添加 `-X utf8` 参数，否则Windows终端GBK编码会导致报错
- `working_directory` 必须指向包含被调用文件的目录

### 4.5 create_folder

**Schema:**
```json
{
  "name_or_relative_path": "string (required)"
}
```

**参数构造逻辑:**
在调用 `write_file` 之前，检查目标目录是否存在，不存在则创建。

**常见目录:**
```python
directories = ["vi_modules", "sdk", "tests", "ir"]
for dir in directories:
    create_folder(name_or_relative_path=dir)
```

---

## 5. 多轮调用策略

### 5.1 多轮调用的必要性

| 原因 | 说明 | 示例 |
|-----|------|------|
| 数据依赖 | 后续调用需要前次返回结果 | 子VI路径来自VI伪代码 |
| 动态决策 | 根据结果决定是否继续 | 运行失败→修复→重试 |
| 批量处理 | 大量任务需分批 | 3000个VI分批转换 |
| 条件分支 | 不同结果走不同流程 | 成功→下一个VI，失败→修复 |

### 5.2 链式调用模式

```
场景：单VI完整转换

第1轮: 获取VI内容
  → get_labview_vi_content(vi_path="MyVI.vi")
  ↓ 返回: 伪代码字符串 + 子VI路径列表

第2轮: 批量获取子VI信息
  → get_subvi_info("lib1.vi")
  → get_subvi_info("lib2.vi")  # 并行
  → get_subvi_info("lib3.vi")
  ↓ 返回: 3个子VI的签名

第3轮: 保存生成的Python代码
  → write_file(filename="MyVI.py", content=generated_code)
  ↓ 返回: 保存成功

第4轮: 运行验证
  → exec(cmd="python -X utf8 MyVI.py")
  ↓ 返回: 运行输出

第5轮: (如果失败)
  → 分析错误 → 修复代码
  → write_file(修复后的代码)
  → exec(重新运行)
```

### 5.3 条件分支模式

```
场景：错误修复循环

第N轮: exec 运行代码
  ↓ 返回: "TypeError: got an unexpected keyword argument"

判断: has_error(result) == True

第N+1轮: 
  AI决策: 进入修复流程
  1. 分析错误类型
  2. 生成修复后的代码
  3. write_file(修复后的代码)
  4. exec(重新运行)

判断: 运行成功
  → 退出循环，继续下一个任务
```

### 5.4 循环处理模式

```
场景：批量转换3000个VI

初始化:
  vi_list = scan_directory(root_dir)
  success_count = 0
  fail_count = 0

循环:
  for i, vi_path in enumerate(vi_list):
    1. get_labview_vi_content(vi_path)
    2. 解析 → 生成代码
    3. write_file(...)
    4. exec(...) 验证
    
    if 验证成功:
      success_count += 1
    else:
      修复 → 重试
      if 仍失败:
        fail_count += 1
        记录错误
    
    if (i+1) % 10 == 0:
      # 每处理10个汇报进度
      report_progress(i+1, len(vi_list))

总结:
  输出转换报告
```

### 5.5 并行优化策略

**并行调用的条件:**
1. 工具调用之间**没有数据依赖**
2. 工具的**执行是独立的**

**典型并行场景:**

| 场景 | 并行工具 | 说明 |
|-----|---------|------|
| 获取多个子VI信息 | `get_subvi_info` × N | 子VI之间无依赖 |
| 扫描多个子目录 | `get_vis_of_a_folder` × N | 各目录独立 |

**并行调用示例:**
```xml
<!-- 同时获取5个子VI信息 -->
<invoke name="get_subvi_info"><parameter name="vi_path">lib1.vi</parameter></invoke>
<invoke name="get_subvi_info"><parameter name="vi_path">lib2.vi</parameter></invoke>
<invoke name="get_subvi_info"><parameter name="vi_path">lib3.vi</parameter></invoke>
<invoke name="get_subvi_info"><parameter name="vi_path">lib4.vi</parameter></invoke>
<invoke name="get_subvi_info"><parameter name="vi_path">lib5.vi</parameter></invoke>
```

**性能对比:**
```
串行调用: 5个子VI × 2秒 = 10秒
并行调用: max(2秒) = 2秒
性能提升: 5倍
```

---

## 6. 用户交互命令指南

### 6.1 命令分类

#### 6.1.1 直接操作命令

| 命令示例 | 触发的工具 | 参数来源 | 说明 |
|---------|-----------|---------|------|
| "获取 D:/x.vi 的代码" | `get_labview_vi_content` | vi_path=提取的路径 | 单VI转换起点 |
| "分析子VI D:/lib/Utils.vi" | `get_subvi_info` | vi_path=提取的路径 | 独立分析子VI |
| "把结果保存到 output.py" | `write_file` | filename=提取的文件名 | 保存当前代码 |
| "运行 test.py" | `exec` | filename=提取的文件名 | 执行Python验证 |
| "创建 vi_modules 文件夹" | `create_folder` | path=提取的目录名 | 准备输出环境 |
| "列出这个目录的所有VI" | `exec` 或 `get_vis_of_a_folder` | folder=提取的路径 | 查看项目结构 |

#### 6.1.2 流程控制命令

| 命令示例 | 触发的动作 | 工具序列 | 说明 |
|---------|-----------|---------|------|
| "开始批量转换" | 启动批量转换管线 | 扫描 → 获取VI → 转换 → 保存 | 完整批量流程 |
| "暂停转换" | 暂停当前循环 | - | 用户中断处理 |
| "跳过当前VI" | 跳过当前项 | 继续下一个VI | 错误VI无法修复时 |
| "重新验证所有代码" | 批量重新执行 | exec × N | 代码更新后验证 |
| "导出SDK" | 生成SDK文件 | create_folder + write_file × 4 | 生成枚举/数据类 |

#### 6.1.3 查询和调试命令

| 命令示例 | 触发的动作 | 说明 |
|---------|-----------|------|
| "显示当前转换进度" | 汇报统计数据 | 已转换/总数/成功率 |
| "列出所有已转换的VI" | 遍历上下文 | 输出成功列表 |
| "SDK中有这个子VI吗" | 查询SDK缓存 | 检查签名是否存在 |
| "为什么转换失败" | 分析错误日志 | 输出错误原因 |
| "显示依赖图" | 可视化依赖关系 | 输出拓扑结构 |

#### 6.1.4 修正和重试命令

| 命令示例 | 触发的动作 | 工具序列 | 说明 |
|---------|-----------|---------|------|
| "修复这个错误" | 进入修复循环 | write_file + exec | 自动修复+验证 |
| "重新生成这个VI的代码" | 重新转换 | write_file + exec | 使用新策略 |
| "手动指定修复" | 应用用户方案 | write_file + exec | 用户提供代码 |

### 6.2 典型交互对话流

#### 对话1：单VI转换

```
用户: "帮我转换这个VI: D:/project/MyVI.vi"

AI: ✓ 正在获取VI代码...
    [调用 get_labview_vi_content]
    
    ⚠ 发现3个子VI依赖，正在获取签名...
    [调用 get_subvi_info × 3]
    
    ✓ 正在生成Python代码...
    [调用 write_file]
    
    ✓ 正在运行验证...
    [调用 exec]
    
    ⚠ 运行错误: TypeError...
    
AI: 发现错误：dataclass字段名冲突。正在修复...
    [调用 write_file]
    [调用 exec]
    
    ✓ 运行成功！代码已保存到 MyVI.py
    
AI: "转换完成！生成的代码: [代码片段]"
```

#### 对话2：批量转换

```
用户: "批量转换 D:/StarSim 项目"

AI: [调用 exec 扫描目录]
    ✓ 发现 150 个VI文件
    
AI: 正在构建依赖图...
    [调用 get_labview_vi_content × 150]
    
AI: 正在获取库VI签名...
    [调用 get_subvi_info × 50]
    
AI: 开始逐个转换VI (预计15分钟)...

[每处理10个VI汇报一次]
进度: 80/150 (53%) - 成功: 75, 失败: 5

[转换完成后]
AI: ✓ 批量转换完成！
    - 转换: 150 个VI
    - 成功: 145 个 (96.7%)
    - 失败: 5 个 (详见 errors.txt)
    - SDK已导出到 sdk/ 目录
    
AI: [调用 create_folder + write_file × 4]
    [调用 exec 集成测试]
    
    ✓ 集成测试通过！
```

#### 对话3：错误修复交互

```
AI: ⚠ 第23个VI转换失败
    错误: TypeError: got an unexpected keyword argument 'cluster'
    
用户: "显示原始代码和生成的代码"

AI: [调用 get_labview_vi_content]
    [调用 get_file_text]
    
    === 原始代码 ===
    [伪代码片段]
    
    === 生成代码 ===
    [Python代码片段]
    
    问题分析: dataclass字段名与类型名冲突
    
用户: "修复它"

AI: [分析并修复]
    [调用 write_file]
    [调用 exec]
    
    ✓ 修复成功！验证通过
```

---

## 7. 典型工作流程

### 7.1 工作流1：单VI转换（阶段1）

```
┌─────────────────────────────────────────────────────────────┐
│ 输入: VI路径                                                │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.1: 获取VI伪代码                                       │
│ 工具: get_labview_vi_content(vi_path, need_pic=True)       │
│ 输出: 伪代码字符串 + 截图                                   │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.2: 解析伪代码                                         │
│ 动作: PseudocodeParser().parse()                            │
│ 输出: VI_AST                                                │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.3: 获取子VI签名                                       │
│ 工具: get_subvi_info(path) × N (并行)                       │
│ 输出: SubVISignature列表                                    │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.4-1.6: 语义分析与IR构建                               │
│ 动作: SemanticAnalyzer + IRBuilder                          │
│ 输出: IRFunction                                            │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.7-1.8: 代码生成                                       │
│ 动作: PythonCodeGenerator().generate()                     │
│ 输出: Python代码字符串                                      │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.9: 保存文件                                           │
│ 工具: write_file(filename, content)                         │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.10: 运行验证                                          │
│ 工具: exec(cmd="python -X utf8 xxx.py")                    │
│ 失败 → 修复 → 重写 → 重新验证                               │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤1.11: 人工审核                                          │
│ 动作: AI判断结果是否合理                                    │
└─────────────────────────────────────────────────────────────┘
```

### 7.2 工作流2：批量转换（阶段2）

```
┌─────────────────────────────────────────────────────────────┐
│ 输入: 项目根目录                                            │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.1: 扫描目录                                           │
│ 工具: exec(扫描脚本)                                        │
│ 输出: 所有VI路径列表 (3000个)                               │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.2: 批量获取VI伪代码                                   │
│ 工具: get_labview_vi_content × 3000 (分批并行)              │
│ 输出: 伪代码字典                                             │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.3: 构建依赖图                                         │
│ 动作: ProjectScanner().scan()                               │
│ 输出: DependencyGraph (转换顺序 + 库VI列表)                 │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.4: 初始化SDK                                          │
│ 工具: get_subvi_info × 50 (获取库VI签名)                    │
│ 动作: sdk.subvi_signatures = ...                            │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.5: 逐个转换 (循环)                                    │
│ for vi_path in conversion_order:                            │
│   1. 解析VI (已有伪代码)                                     │
│   2. 补充子VI签名 (按需调用get_subvi_info)                  │
│   3. 语义分析 → IR构建                                      │
│   4. 代码生成                                               │
│   5. write_file                                              │
│   6. exec 验证 → 失败则修复                                 │
│   7. 存入SDK                                                │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.6: SDK复用检查（每个VI转换前）                        │
│ 动作: sdk.get_subvi_signature(path) 命中则跳过工具调用      │
│ 说明: 已转换VI直接 import 复用，枚举/Cluster去重合并        │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.7: 导出SDK                                            │
│ 工具: create_folder × 3                                     │
│ 工具: write_file × 4 (sdk/__init__.py, enums.py, etc.)      │
└─────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────┐
│ 步骤2.8: 集成测试                                           │
│ 工具: write_file(test_integration.py)                       │
│ 工具: exec(运行测试)                                        │
└─────────────────────────────────────────────────────────────┘
```

---

## 8. 内部决策逻辑

### 8.1 核心伪代码

```python
def decide_tool_calls(user_input: str, context: dict) -> List[ToolCall]:
    """
    决策函数：根据用户输入和上下文，决定调用哪些工具
    """
    
    # 1. 解析用户意图
    intent = parse_intent(user_input)
    
    tool_calls = []
    
    # 2. 根据意图选择工具
    if intent.action == "get_vi_content":
        vi_path = extract_vi_path(user_input, context)
        tool_calls.append(ToolCall(
            name="get_labview_vi_content",
            parameters={"vi_path": vi_path, "need_pic": True}
        ))
    
    elif intent.action == "convert_single_vi":
        vi_path = extract_vi_path(user_input, context)
        # 单VI转换管线第一步：获取VI内容
        tool_calls.append(ToolCall(
            name="get_labview_vi_content",
            parameters={"vi_path": vi_path, "need_pic": True}
        ))
    
    elif intent.action == "convert_project":
        root_dir = extract_root_dir(user_input, context)
        # 批量转换第一步：扫描目录
        tool_calls.append(ToolCall(
            name="exec",
            parameters={
                "cmd": f'python -c "import os; [print(os.path.join(dp,f)) for dp,dn,fn in os.walk(r\'{root_dir}\') for f in fn if f.endswith(\'.vi\')]"',
                "working_directory": context.work_dir
            }
        ))
    
    elif intent.action == "run_code":
        filename = extract_filename(user_input, context)
        tool_calls.append(ToolCall(
            name="exec",
            parameters={
                "cmd": f"python -X utf8 {filename}",
                "working_directory": context.work_dir
            }
        ))
    
    return tool_calls


def process_tool_results(
    tool_calls: List[ToolCall], 
    results: List[ToolResult], 
    context: dict
) -> List[ToolCall]:
    """
    处理工具返回结果，决定下一步动作
    """
    
    next_tool_calls = []
    
    for tool_call, result in zip(tool_calls, results):
        
        # 处理 get_labview_vi_content 结果
        if tool_call.name == "get_labview_vi_content":
            # 提取伪代码
            pseudocode = extract_pseudocode(result)
            # 解析子VI路径
            subvi_paths = extract_subvi_paths(result)
            
            # 保存到上下文
            context.current_pseudocode = pseudocode
            context.current_subvi_paths = subvi_paths
            
            # 如果有子VI依赖，触发下一步：获取子VI信息
            if subvi_paths and context.pipeline_stage == "single_vi":
                # 过滤已缓存的子VI
                new_subvis = [p for p in subvi_paths if p not in context.subvi_cache]
                
                if new_subvis:
                    # 并行调用多个 get_subvi_info
                    for path in new_subvis:
                        next_tool_calls.append(ToolCall(
                            name="get_subvi_info",
                            parameters={"vi_path": path, "need_pic": False}
                        ))
        
        # 处理 get_subvi_info 结果
        elif tool_call.name == "get_subvi_info":
            # 解析子VI签名
            signature = parse_subvi_info(result)
            context.subvi_cache[signature.path] = signature
            
            # 检查是否所有子VI都收集完毕
            if all_deps_collected(context):
                # 生成Python代码
                python_code = generate_python_code(context)
                context.generated_code = python_code
                
                # 触发保存文件
                next_tool_calls.append(ToolCall(
                    name="write_file",
                    parameters={
                        "name_or_relative_path": context.current_filename,
                        "content": python_code
                    }
                ))
        
        # 处理 exec 结果（运行验证）
        elif tool_call.name == "exec" and context.pipeline_stage in ["single_vi", "batch_convert"]:
            # 检查运行结果
            if has_error(result):
                # 进入错误修复流程
                fixed_code = fix_error(result, context.generated_code)
                context.generated_code = fixed_code
                
                # 重新保存
                next_tool_calls.append(ToolCall(
                    name="write_file",
                    parameters={
                        "name_or_relative_path": context.current_filename,
                        "content": fixed_code
                    }
                ))
                # 重新运行
                next_tool_calls.append(ToolCall(
                    name="exec",
                    parameters={
                        "cmd": f"python -X utf8 {context.current_filename}",
                        "working_directory": context.work_dir
                    }
                ))
            else:
                # 验证成功
                context.converted_vis.append(context.current_vi)
                
                # 如果是批量转换，继续下一个VI
                if context.pipeline_stage == "batch_convert":
                    if has_more_vis(context):
                        next_vi = get_next_vi(context)
                        next_tool_calls.append(ToolCall(
                            name="get_labview_vi_content",
                            parameters={"vi_path": next_vi, "need_pic": False}
                        ))
    
    return next_tool_calls
```

### 8.2 上下文状态管理

```python
class Context:
    """
    上下文管理：保存对话中的所有状态
    """
    
    # 工作目录
    work_dir: str = "C:/Users/{user}/Desktop/my_project"
    
    # 管线阶段
    pipeline_stage: str  # "idle", "single_vi", "batch_convert"
    
    # 单VI转换状态
    current_vi_path: str = ""
    current_pseudocode: str = ""
    current_subvi_paths: List[str] = []
    current_filename: str = ""
    generated_code: str = ""
    
    # 子VI缓存
    subvi_cache: Dict[str, SubVISignature] = {}
    
    # SDK
    sdk: SDK = SDK()
    
    # 批量转换状态
    vi_list: List[str] = []
    converted_vis: List[str] = []
    failed_vis: Dict[str, str] = {}
    
    # 依赖图
    dependency_graph: DependencyGraph = None
```

---

## 9. 优化与最佳实践

### 9.1 并行调用优化

**原则：** 只有无依赖的工具调用才能并行

**优化点：**
1. 子VI信息获取：`get_subvi_info` 可并行调用多个
2. VI伪代码获取：批量获取时可分批并行（如每批10个）
3. SDK初始化：获取库VI签名时可并行

**示例：分批并行获取VI代码**
```python
def batch_get_vi_codes(vi_list: List[str], batch_size=10):
    """分批并行获取VI代码，避免单次调用过多"""
    results = []
    for i in range(0, len(vi_list), batch_size):
        batch = vi_list[i:i+batch_size]
        # 并行调用当前批次
        batch_results = parallel_call([
            ToolCall("get_labview_vi_content", {"vi_path": vi, "need_pic": False})
            for vi in batch
        ])
        results.extend(batch_results)
    return results
```

### 9.2 缓存策略

**缓存层级：**

| 缓存层 | 内容 | 命中率 | 说明 |
|-------|------|--------|------|
| VI伪代码缓存 | vi_path → pseudocode | 高 | 同一个VI只解析一次 |
| 子VI签名缓存 | vi_path → SubVISignature | 很高 | 同一个子VI只获取一次 |
| SDK缓存 | sdk.subvi_signatures | 很高 | 跨项目复用 |
| 共享SDK存档 | 磁盘目录（批量转换 `--shared-sdk`） | 很高 | 运行前加载、结束回灌；第2个项目起签名/代码直接命中，冲突自动改名并重写引用 |

**优化效果：**
```
无缓存: 3000个VI × 平均10个子VI = 30000次 get_subvi_info 调用
有缓存: 3000个VI × 50个唯一库VI = 50次 get_subvi_info 调用
减少: 99.83%
```

### 9.3 错误处理与重试

**错误分类处理:**

| 错误类型 | 处理策略 | 重试次数 |
|---------|---------|---------|
| 网络超时 | 自动重试 | 3次 |
| 文件不存在 | 跳过并记录 | 0次 |
| 工具返回空结果 | 重试1次；仍为空则跳过并记录（VI可能不可执行/损坏） | 1次 |
| COM会话失效/LabVIEW未响应 | 重连LabVIEW会话（Session Guard），恢复后从断点续传 | 2次 |
| 语法错误 | 自动修复+重试 | 3次 |
| 运行时错误 | 修复+重试 | 3次 |
| 逻辑错误 | 人工介入 | - |

> 空结果与COM会话失效是批量转换中实际最高频的两类故障，处理机制详见
> 《COM批量非阻塞与VI错误处理优化方案.md》（Phase 0 规整 → Preflight → Session Guard），
> 对应实现为 `lv_trans/bridge/client.py`（空结果抛 `ViAdvisorError`）与
> `lv_trans/bridge/session_manager.py`（会话守护）。

**自动修复逻辑:**
```python
def auto_fix_error(error_msg: str, code: str) -> str:
    """根据错误信息自动修复代码"""
    
    if "field name 'xxx' conflicts" in error_msg:
        # 字段名冲突
        return fix_field_conflict(code)
    
    elif "unexpected keyword argument" in error_msg:
        # 参数名错误
        return fix_argument_name(code, error_msg)
    
    elif "ModuleNotFoundError" in error_msg:
        # 模块导入错误
        return fix_import(code)
    
    else:
        # 无法自动修复
        return None
```

### 9.4 性能优化技巧

1. **减少截图生成**
   ```python
   # 批量转换时不需要截图
   get_labview_vi_content(vi_path=..., need_pic=False)  # 比need_pic=True快3倍
   ```

2. **递归扫描优化**
   ```python
   # 使用Python脚本递归扫描，避免多次调用 get_vis_of_a_folder
   cmd = 'python -c "import os; [print(os.path.join(dp,f)) for dp,dn,fn in os.walk(r\'D:/project\') for f in fn if f.endswith(\'.vi\')]"'
   ```

3. **批量写入优化**
   ```python
   # 先创建所有目录，再写入文件
   create_folder("vi_modules")
   create_folder("sdk")
   create_folder("tests")
   # 再批量write_file
   ```

---

## 10. 附录：工具Schema定义

### 10.1 get_labview_vi_content

```json
{
  "name": "get_labview_vi_content",
  "description": "查看电脑中任意一个VI的程序框图代码（输出的是程序框图转成的python伪代码）",
  "parameters": {
    "type": "object",
    "properties": {
      "vi_path": {
        "type": "string",
        "description": "该vi的完整路径"
      },
      "need_pic": {
        "type": "boolean",
        "description": "是否要截取程序框图并保存，默认False"
      }
    },
    "required": ["vi_path"]
  }
}
```

### 10.2 get_subvi_info

```json
{
  "name": "get_subvi_info",
  "description": "获取某子VI如何调用的信息（连线板的输入输出控件，不包括前面板和程序框图详细信息）",
  "parameters": {
    "type": "object",
    "properties": {
      "vi_path": {
        "type": "string",
        "description": "子VI的路径"
      },
      "need_pic": {
        "type": "boolean",
        "description": "是否要保存VI的连线板和控件的接线端图片。默认为False"
      }
    },
    "required": ["vi_path"]
  }
}
```

### 10.3 write_file

```json
{
  "name": "write_file",
  "description": "把内容写到一个文件里并保存",
  "parameters": {
    "type": "object",
    "properties": {
      "content": {
        "type": "string",
        "description": "具体要写入的内容。输入的所有字符串都必须是utf-8编码"
      },
      "name_or_relative_path": {
        "type": "string",
        "description": "保存的相对路径，需要有扩展名。如有多层目录，需要用斜杠隔开"
      }
    },
    "required": ["content", "name_or_relative_path"]
  }
}
```

### 10.4 exec

```json
{
  "name": "exec",
  "description": "在某个路径下执行cmd命令",
  "parameters": {
    "type": "object",
    "properties": {
      "cmd": {
        "type": "string",
        "description": "执行的命令"
      },
      "working_directory": {
        "type": "string",
        "description": "执行cmd的文件夹路径"
      }
    },
    "required": ["cmd", "working_directory"]
  }
}
```

### 10.5 get_file_text

```json
{
  "name": "get_file_text",
  "description": "读取一个文本文件的完整内容",
  "parameters": {
    "type": "object",
    "properties": {
      "filename": {
        "type": "string",
        "description": "文件的完整路径或相对于主目录的路径"
      }
    },
    "required": ["filename"]
  }
}
```

### 10.6 get_vis_of_a_folder

```json
{
  "name": "get_vis_of_a_folder",
  "description": "列出某个文件夹下的所有VI文件和子文件夹（非递归；递归扫描请用exec跑Python脚本）",
  "parameters": {
    "type": "object",
    "properties": {
      "folder": {
        "type": "string",
        "description": "文件夹的完整路径"
      }
    },
    "required": ["folder"]
  }
}
```

### 10.7 get_labview_example_folder

```json
{
  "name": "get_labview_example_folder",
  "description": "返回LabVIEW范例查找器（Example Finder）的根目录路径，无输入参数",
  "parameters": {
    "type": "object",
    "properties": {},
    "required": []
  }
}
```

### 10.8 create_folder

```json
{
  "name": "create_folder",
  "description": "在主目录中创建文件夹",
  "parameters": {
    "type": "object",
    "properties": {
      "name_or_relative_path": {
        "type": "string",
        "description": "文件夹相对于主目录的路径。可以是多层目录，多层目录用斜杠（/）隔开，与 write_file 一致"
      }
    },
    "required": ["name_or_relative_path"]
  }
}
```

---

## 文档结束

**快速参考:**
- 获取VI代码 → `get_labview_vi_content`
- 获取子VI信息 → `get_subvi_info`
- 保存文件 → `write_file`
- 运行验证 → `exec`
- 创建目录 → `create_folder`

**常用命令:**
- "转换这个VI: [path]"
- "批量转换: [root_dir]"
- "运行 [filename]"
- "修复错误"

**多轮调用模式:**
- 链式：VI → 子VI → 代码 → 验证
- 循环：批量处理每个VI
- 条件：失败 → 修复 → 重试

**性能优化:**
- 并行调用：子VI信息获取
- 缓存：SDK签名缓存
- 分批：批量VI获取