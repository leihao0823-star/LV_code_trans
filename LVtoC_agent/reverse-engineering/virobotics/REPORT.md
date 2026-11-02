# VIRobotics 逆向分析报告（LabVIEW 2020）

目标：`C:\Program Files\National Instruments\LabVIEW 2020\vi.lib\VIRobotics`
重点：VI2Python 的 VI 代码解析机制、License Manager 的激活机制。

分析日期：2026-10-18。所有结论区分 **观察** / **推断** / **未决**。

> **脱敏说明**：本文件由分析工作目录的同名报告复制而来，已移除本机机器码、
> 永久许可令牌值和未识别产品子键。保留的 `MD5("vi_advisor")` /
> `MD5("genai")` 是公开产品名的摘要，可从产品名直接复算。完整未脱敏原件只
> 保留在分析工作目录，不进入仓库。

---

## 0. 结论摘要

1. **REA 不支持 LabVIEW `.vi` 格式**：`rea inspect-artifact` 返回
   `target_unavailable / unsupported binary format`。REA 6.5.0 已安装并注册到
   Claude Code（重启客户端后 MCP 工具可用），但本目标的解析需要自建 LabVIEW
   RSRC/zlib 解包器。
2. `.vi` 是 LabVIEW RSRC 容器；抽查的 VIRobotics VI（VI2Python 与 License
   Manager 两套）**均启用密码保护**，LabVIEW 拒绝导出字符串/框图
   （`Hex 0x410 VI is password protected`）。
   但资源数据只是 **zlib 压缩、没有加密**，因此可静态解出框图堆与字符串。
3. **VI2Python 的解析不读取 VI 文件格式**，它运行在 LabVIEW 内，使用
   **VI Server / VI Scripting** 遍历目标 VI 的 `Diagram.AllObjs[]`、`Wires[]`、
   `Terms[]`、`Terminal.UID`、`ConPane` 等属性；按对象类名分发到 50+ 个
   `VI2Python_<Class>.vi` 处理器；再把结果拼成带缩进的“代码数组”，最终生成
   基于 `viscriptpy` 的 Python 脚本（`VI=vi.VI(...)`、`main_diagram.addXxx(...)`、
   `VI.save()`），同时生成 `def` / `global` / `import numpy as np` / `struct.pack`
   等 Python 片段。
4. **VI2Python 受同一套许可系统约束**：产品名 `vi_advisor`
   （`VI2Python/productInfo.txt`），无许可时报
   `VIRobotics's toolkit "vi_advisor" has no license!`；`VI2Python.vi` 另有
   `Illegal user!` 分支。
5. **激活核心是 `project\VIRobotics License Manager\ailic_yiku.dll`**（C++/x64，
   24 个导出）。机器码由 6 类硬件/系统标识拼成；本地永久许可为 HKCU 注册表里的
   MD5 令牌；网络激活通过 HTTP（`116.198.207.45:8080/aivision/license/...`）。
6. **本地校验公式已用运行时验证确认**：
   - 子键 = `MD5(产品名)`
   - 值 `lic` = `MD5(key + "_" + 机器码 + "_permanent_license")`
   - `checkLicense2(产品名, key)` 比较注册表值与上式。
   本机 6 个产品键的 `lic` 完全相同，因为使用了同一个 key 字符串 `vi_advisor`。

---

## 1. 方法与环境

| 步骤 | 工具 | 结果 |
|---|---|---|
| REA 安装 | `npx -y rea-agents@6.5.0 setup --client claude_code --yes` | 注册到 `%USERPROFILE%\.claude.json`，skill 更新到 v42 |
| REA 诊断 | `rea doctor` | Node 正常；无 Ghidra/IDA/Hopper 原生引擎 |
| VI 制品识别 | `rea inspect-artifact get_computer_ID.vi` | 明确不支持（`unsupported binary format`） |
| RSRC 解析 | `tools/rsrc_tool.py` / `tools/vi_unpack.py` | 定位资源表、`VCTP` 块、8 段 zlib 流 |
| 密码状态 | LabVIEW 2020 COM (`GetVIReference` + `ExportVIStrings`) | 4 个样本均 `VI is password protected` |
| 原生代码 | LLVM `llvm-objdump`（本机 `C:\Program Files\LLVM\bin`） | 反汇编 24 个导出中的关键函数 |
| 运行验证 | `ctypes` 调用 `get_serial_number` / `checkLicense` / `checkLicense2` | 验证机器码与令牌公式 |

REA 的 MCP 注册已写入，但当前会话不会热加载；本次改用 REA CLI + 本地解析。

---

## 2. 组件结构

```text
vi.lib\VIRobotics\
├─ VI2Python\          222 个 VI（解析/生成器）
├─ License Manager\    5 个公开 VI（activate_local/network, get_computer_ID/state）
├─ GenAI\              LLM/图像生成（产品名 genai）
└─ EasyOffice\         Word/向量库等

project\VIRobotics License Manager\
├─ VIRobotics License Manager.vi   激活 UI
├─ ailic_yiku.dll                  x64 许可核心（另有 x86 版本）
├─ ailic_yiku.zip                  仅含 DLL
└─ _sub\
   ├─ activate_temp.vi
   ├─ get_network_License_state.vi
   └─ reg_one.vi
```

`ailic_yiku.dll` 导出（RVA）：
`get_serial_number 0x4140`、`checkLicense 0x5360`、`checkLicenseFileUsed 0x5420`、
`checkLicense2 0x5520`、`activate_temp 0x4ca0`、`activate_network 0x57c0`、
`activate_opencv 0x5710`、`activate_per 0x6a70`、`activate_tcp 0x6ce0`、
`apply_evaluation 0x7360`、`apply_local_evalue 0x6880`、`checkLicense2_evalue 0x6f00`、
`get_License_state 0x7720`、`get_License_state_all 0x79e0`、
`get_evalue_type 0x6580`、`set_evalue_type 0x6750`、
`get_license_state_local_evalue 0x6fc0`、`delete_local_License 0x6ca0`、
`update_last_used_time 0x7a40`、`md5test 0x5130`、
`getCpuName 0x5b60`、`getCpuCoreCount 0x5c80`、`getCpuMaxFrequency 0x5cc0`、
`getCurrentTime 0x6430`。

导入：`WINHTTP.dll`（网络）、`ADVAPI32.dll`（注册表）、`KERNEL32.dll`
（`CreateProcessW` 执行 wmic）、`MSVCP140.dll`（std::regex/string）。
即 **C++ 原生 DLL，无 .NET/Go/Rust 痕迹**。

---

## 3. VI2Python：VI 代码解析

### 3.1 入口与调用链（观察：子VI 名称与字符串）

```text
VI2Python.vi                    输入 VI Path，输出 Python Code Folder
└─ VI2Python_Initial.vi         初始化：OS/解释器版本/输出目录/全局代码
   └─ VI2Python_oneVI.vi        单个 VI
      └─ VI2Python_oneDiagram.vi 单个框图（递归到子框图）
         ├─ listdiagramobjects.vi  枚举 AllObjs[]，按类名分发
         ├─ listdiagramterms.vi    枚举端子/连线
         ├─ <各 VI2Python_Xxx.vi>  对象专用处理器
         ├─ Sort codes.vi          按 UID/缩进排序
         └─ FG_Diagram Head/End    拼接框图代码块
   └─ VI2Python_generateScriptPY.vi  生成 def/global/import
   └─ FG_Global Code / FG_includefiles / FG_mainvi / FG_IDandName
   └─ CodeArray to Code.vi       拼成最终文本
```

### 3.2 解析机制：VI Server（VI Scripting），不是文件解析

从解压后的框图堆中提取到的属性/方法名：

- `Diagram.AllObjs[]`、`Wires[]`、`Terms[]`
- `OwningVI`、`DiagD`、`Diagram.UID`、`Terminal.UID`
- `Terminal.Wire.Terms[]`、`Terminal.IsSource`
- `Ctrls[]`、`ConPane`、`Frames[]`、`Tunnels[]`、`Registers`
- `RightShiftRegister`、`InnerTerminal`、`OuterTerminal`、`EndTerminal`
- `ControlTerminal`、`ParameterTerminal`、`Terminal`
- `Exec.IsReentrant`、`Exec.ReentrancyType`、`Execution:Is Reentrant`
- `Label.Text`、`Caption`、`Data Type`

因此：
- 工具必须在 LabVIEW 进程中运行；
- 目标 VI 的框图必须可被 VI Scripting 访问（**密码保护/移除框图的 VI 无法解析**）；
- 它拿到的是运行时的对象图，不依赖 `.vi` 二进制布局，因此跨 LabVIEW 版本
  兼容性取决于 VI Server 属性而非文件格式。

### 3.3 对象分发

`listdiagramobjects.vi` 内含 59 个类名，映射到 54 个处理器 VI（同名规则
`VI2Python_<Class>.vi`）。类名（观察）：

```text
AbstractDynamicDispatch, ArrayConstant, ArrayToCluster, BooleanConstant,
BuildArray, Bundler, CallLibrary, CaseStructure, ClassSpecifierConstant,
ClusterConstant, ColorBoxConstant, ComboBoxConstant, Comparison,
CompoundArithmetic, Constant, Constructor, ControlReferenceConstant,
ControlTerminal, DAQChannelNameConstant, DAQmxNameConstant,
DigitalNumericConstant, DynamicDispatchSubVI, EnumConstant, EventStructure,
ExpressionNode, False, FixedConstant, FlatSequence, FlattenString,
FlattenUnflattenString, ForLoop, FormatScanString, Formula, Function,
GenClassTagRefConstant, GrowableFunction, InRangeAndCoerce, IndexArray,
Invoke, Local, NamedBundler, NamedUnbundler, PathConstant,
PolymorphicSubVI, Property, ReadWriteFile, RingConstant, ScriptNode,
Sequence, StaticVIReference, StringConstant, SubVI, Terminal, TypeCast,
TypedRefNumConstant, Unbundler, VISAResourceNameConstant, WhileLoop
```

处理器通常以 VI 引用（Call By Reference）方式调用：堆中出现
`specific class reference`、`fuction reference`、`Refnum` 等字段。

### 3.4 结构体的处理

- **Case Structure**：读取 `Frames[]`，逐帧递归 `ChildDiagram`，生成
  `addCaseStructure(...)` 与 `diagram_<UID>` 名称；处理选择器、帧名、
  case 隧道（`caseframetunnels`）。
- **For/While Loop**：读取 `LpCount`（计数器）、`LpEndRef`（条件）、
  `Tunnels[]`、移位寄存器；生成 `addForLoop` / `addWhileLoop`、
  `np.array`、`for i in range(...)`、`while ...`。
- **事件结构**：`EventStruct`、`addEventStructure`、
  `addControlEvent` / `addMultiControlEvents`、超时端子。
- **平铺序列/序列**：`addFlatSequence`、`LeftSideInnerTunnels[]`、
  `RightSideInnerTunnels[]`、`OuterTunnels[]`。
- **多线程**：ForLoop 处理器可生成 `import thread`、`import Queue`、
  `thread.start_new_thread(...)`（观察：字符串常量与代码片段）。

### 3.5 类型、常量与数据

- 常量：`BooleanNumericConstant`、`DigitalNumericConstant`、`StringConstant`、
  `PathConstant`、`ArrayConstant`、`ClusterConstant`、`EnumConstant`、
  `RingConstant`、`FixedConstant`、`IONameConstant`、`TypedRefNumConstant`。
- 变体/簇：`VariantToCode.vi`、`Variant_data to numpy data.vi`、
  `ClusterElementNames.vi`、`Cluster_name_position.vi`。
- 二进制布局：`TypeString to StructPackCode.vi` → `struct.pack(...)`；
  `TypeString to StructUnPackCode.vi` → `struct.unpack(...)`；
  支持字节序（big-endian/native/little-endian）与数组/字符串长度前缀。
- 数组/矩阵：`np.array`、`np.matrix`、`np.concatenate`、`np.transpose`、
  `np.insert`、`np.fill_diagonal`。
- 网络：`import socket` + `struct`（IP/UDP/TCP 处理器）。

### 3.6 子VI 与外部调用

- `VI2Python_SubVI.vi` / `PolymorphicSubVI.vi`：
  读取 `ConPane`、输入/输出端子、`Exec.IsReentrant`、`ReentrancyType`、
  clone 名称；生成 import 与函数调用。
- `VI2Python_CallLibrary.vi`（Call Library Function Node）：
  生成 `victypes.CDLL("<dll>")`、`<fn>.code = '''...'''`、
  `<fn>.params["..."]["input|output"]`、`dllPath_in/out`。
- `VI2Python_ScriptNode.vi`：处理 `import` 代码 / 脚本节点。
- `VI2Python_get_subvi_path_import.vi`：`from viscriptpy import vibridge`。
- `subvi_analysis_Standard VI.vi`：`panel,diagram=VI.panel,VI.diagram`，
  对子 VI 做同样的面板/框图分析。

### 3.7 生成结果（观察：字符串模板）

文件头：

```python
# -*- coding: utf-8 -*-
from viscriptpy import *
VI=vi.VI("<vi path>")
main_diagram=VI.diagram
    ...
VI.save()
```

框图对象生成 `main_diagram.addCaseStructure(...)`、
`addForLoop(...)`、`addWhileLoop(...)`、`addFlatSequence(...)`、
`addEventStructure(...)`、`addPropertyNode(...)`、`addInput(...)`、
`addOutput(...)`、`addShiftRegister(...)`、`.movetoDiagram(...)`、
`VI.connectorPane.connectControls([...])`。

前面板生成 `.addControl(data=...)`、`.addArray(...)`、`.addCluster(...)`、
`.addEnum(enumNames=...)`、`.addRing(ringNames=...)`、
`.addWaveformChart/Graph`、`.addXYGraph`、`.addTab(pageNames=...)`、
`.addListbox`、`.addMulticolumnListbox`、`.addIntensityGraph`、
`.addPicture`、`.addErrorCluster` 等；控制风格覆盖 classic/modern/system/NXG。

算法部分生成 `def ...:`、`global ...`、`import numpy as np`、
`struct.pack/unpack` 等（Python 2/3 可切换：`FG_python version.vi`）。

> **推断**：输出不是“可直接运行的 VI 等价程序”，而是给 `viscriptpy`
> 使用的 VI 描述/重建脚本，同时保留算法级 Python 片段。`VIScripting`
> 运行库（`viscriptpy`）未随安装包提供，磁盘上未找到。

### 3.8 许可门禁

- `VI2Python_oneVI.vi`、`subvi_analysis_Main.vi` 中出现：
  `vi_advisor`、`get_license_state.vi`、
  `VIRobotics's toolkit "vi_advisor" has no license!`、
  `Permanently local version`、`Community version`。
- `VI2Python.vi` 另有 `Illegal user!`。
- 产品名来自 `vi.lib\VIRobotics\VI2Python\productInfo.txt`（内容 `vi_advisor`）。

### 3.9 限制与未决

- 只能解析 **框图可访问** 的 VI；抽查的 VIRobotics VI 均密码保护，
  LabVIEW 拒绝 VI Scripting 读取（观察）。
- 对象覆盖为 54 个处理器；未列出的类走通用/undefined 分支
  （`VI2Python_undefined_Function.vi` 存在）。
- 未逐条反编译每个处理器的框图逻辑；处理器内部细节（如缩进规则、
  UID 命名冲突处理）属于推断。
- `viscriptpy` 未随包分发，无法验证生成脚本的实际执行。

---

## 4. License Manager：激活机制

### 4.1 VI 层调用链（观察：解压字符串/子VI 名）

```text
VIRobotics License Manager.vi (UI)
├─ get_computer_ID.vi      → ailic_yiku.dll:get_serial_number
├─ checkLicense2           → 本地永久许可校验
├─ activate_local.vi       → get_serial_number → activate_per      （离线/许可文件）
├─ activate_network.vi     → activate_temp.vi → activate_temp / activate_network （联网）
├─ get_license_state.vi    → checkLicense2 + get_network_License_state.vi
└─ get_network_License_state.vi → ailic_yiku.dll:get_License_state_all
```

UI 字段/文本：`Product Name`、`License Key`、`License File`、`Computer ID`、
`License State`、`Activate`、`Deactivate`、`Invilad License`、`Permanent`、
`days left.`、`No License`、`Offline Permanent Version`、
`Activate Failed!`、`Activate Success!`、`Are you sure to deactivate the local license?`。

`get_license_state.vi` 状态映射（观察）：
`No license` / `Invalid License` / `Permanently local version` /
`Permanently network version` / `N days left.`。

### 4.2 机器码：`get_serial_number`（观察 + 运行验证）

采集来源（字面量观察）：

| 来源 | 方式 |
|---|---|
| BaseBoard SerialNumber | `wmic BaseBoard get SerialNumber` |
| BIOS SerialNumber | `wmic bios get SerialNumber` |
| 磁盘 SerialNumber | `wmic diskdrive get SerialNumber` |
| 主板/产品 UUID | `wmic csproduct get UUID` |
| Windows ProductId | `HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProductId` |
| SQM MachineId | `HKLM\SOFTWARE\Microsoft\SQMClient\MachineId` |

过滤占位值：`Defaultstring`、`Default string`、`Standard`、
`FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF`、`NotApplicable`。
用正则 `SerialNumber(.+)`、`UUID(.+)` 提取；把 `-` 等分隔符统一为 `_`；
有效项用 `_` 连接。本机运行结果（**已脱敏**）：

```text
<csproduct UUID>_<Windows ProductId>
```

即：本机只有 UUID 与 ProductId 通过校验，其余项被占位值过滤。

### 4.3 本地永久许可：注册表令牌（已运行验证）

**注册表位置**（`HKCU`）：

```text
HKCU\Software\vi_obo_a\<MD5(产品名)>
    lic            REG_SZ   <令牌>
    _evalue_type   ...      （评估/离线路径使用）
    _applytime     ...
    _lastusetime   ...
    _evalue_license ...
    evalue         ...
```

**永久令牌公式**（`checkLicense2` / 内部写令牌函数）：

```text
subkey   = "Software\vi_obo_a\" + MD5(product)
token    = MD5(key + "_" + serial + "_permanent_license")
checkLicense2(product, key) == (RegRead(HKCU, subkey, "lic") == token)
```

`checkLicense(product)` 是单参数版本，等价于 `key = product`。

**运行验证（本机）**：

| 调用 | 结果 |
|---|---|
| `checkLicense("vi_advisor")` | `True` |
| `checkLicense("genai")` | `False` |
| `checkLicense("bogus_product")` | `False` |
| `checkLicense2("vi_advisor","vi_advisor")` | `True` |
| `checkLicense2("vi_advisor","wrongkey")` | `False` |
| `checkLicense2("genai","genai")` | `False` |
| `checkLicense2("genai","vi_advisor")` | `True` |

注册表观察（已脱敏）：

```text
MD5("vi_advisor") = 29a4d08bcb0199a61292d1d811ded9e3
MD5("genai")      = 462e57ace988589970d17584c6377cee
另有 4 个未识别的产品名
所有 6 项的 lic 值相同（本机令牌值不记录）
```

该令牌恰好等于 `MD5("vi_advisor_" + serial + "_permanent_license")`，
说明这 6 个产品在激活时使用了同一个授权字符串 `vi_advisor`。
（这是本机安装事实，不代表通用规则；公式中的 `key` 由调用方传入。）

### 4.4 离线激活（`activate_per`）

签名（推断自调用约定）：`bool activate_per(product, key, arg3)`。

流程（观察）：

1. 拒绝 `product == "onnx_gpu"` 或 `arg3 == "52BFE6E9_5CCA_4DAA_A3CE_2F29FD735269"`。
2. `get_evalue_type(product, key) > 1` 时拒绝。
3. 写评估/离线字段（`RegCreateKeyExA` + `RegSetValueExA`）：
   - `_evalue_type` = 由 `key` 与 `"_evalue_type"` 组合后做摘要（公式未确认）
   - `_applytime`
   - `_lastusetime`
   - `_evalue_license`
   - `evalue`
4. 返回成功。

`delete_local_License(product)` = `RegDeleteKeyA(HKCU, "Software\vi_obo_a\" + MD5(product))`。

### 4.5 网络激活与状态查询（观察：URL/参数/解析字段）

服务器（**明文 HTTP**）：

```text
http://116.198.207.45:8080/aivision/license/activatetemp
http://116.198.207.45:8080/aivision/license/activateper
http://116.198.207.45:8080/aivision/license/rigister
http://116.198.207.45:8080/aivision/license/getProductLicenseState2
```

参数/返回字段：

- `activatetemp`：`?computer=<机器码>&key=<key>&id=<id>&product=<产品>`；
  解析返回中的 `days`、`result`。
- `activateper`：承载 `licensekey` / `licenseid` / `product(wholename)` / `days`
  （来自 `activate_network.vi` 的端子名）；成功后写永久 `lic` 令牌。
- `rigister`：`?computer=<机器码>&product=<产品>&expired=<...>`。
- `getProductLicenseState2`：`?computer=<机器码>&product=<产品>`；
  解析 `licenseState`、`validityData`。
- User-Agent：`WinHTTP Example/1.0`（默认值）。
- 另有 `reg_one.vi` 用 LabVIEW 的 `GET.vi` 复刻了 `rigister` 请求。

### 4.6 安全观察

- 本地校验完全在客户端：注册表里是 `MD5(key + serial + 固定后缀)`，
  没有签名/私钥验证；`md5test` 为 DLL 自带实现。
- 通信为 **明文 HTTP**，无 TLS，参数直接拼在 URL 查询串中。
- 密码保护只阻止 LabVIEW 读取框图，数据仍是 zlib 压缩而非加密。
- 本文只做机制分析，**不包含绕过/伪造许可的实现**。

---

## 5. 证据索引（随本目录携带）

| 文件 | 内容 |
|---|---|
| `tools/rsrc_tool.py` | RSRC 资源表解析/提取 |
| `tools/vi_unpack.py` | zlib 流扫描/解压 |
| `extracted/<VI>/stream_*.bin` | 4 个许可 VI 各解出的 8 段数据 |
| `extracted/vi2python_all.json` | 222 个 VI2Python VI 的全部字符串 |
| `extracted/license_all.json` | 8 个许可相关 VI 的字符串与调用名 |
| `extracted_dll/dll_strings.json` | DLL 全部 ASCII/UTF-16 字符串 |
| `asm/*.asm` | `get_serial_number`、`checkLicense2`、`activate_per/temp`、`get_License_state` 反汇编 |

已复制内容经扫描确认**不含**本机机器码、许可令牌或产品子键原文。

关键地址（image base `0x180000000`）：
`get_serial_number 0x4140`、`checkLicense 0x5360`、`checkLicense2 0x5520`、
`activate_per 0x6a70`、`activate_temp 0x4ca0`、`activate_network 0x57c0`、
`get_License_state 0x7720`、`md5test 0x5130`。
字符串 VA → 文件偏移：`.rdata` 满足 `file = 0x16000 + (VA - 0x180017000)`。

---

## 6. 未决问题

1. 4 个未识别的产品名（注册表子键无法反推 MD5 原像）。
2. `viscriptpy` 未随安装包分发，生成脚本的实际语义未能运行验证。
3. 未逐条反编译 54 个对象处理器；结构/分发层面的结论来自名称、属性引用与
   代码片段观察。
4. `get_License_state_all` 与 `apply_evaluation` / `apply_local_evalue` 的完整
   状态码映射未逐一展开（已确认网络查询与本地 `checkLicense2` 两条主线）。
5. 若要指令级还原全部逻辑，需安装 Ghidra/IDA 并让 REA 的原生 provider 工作；
   本次环境只有 LLVM objdump。
