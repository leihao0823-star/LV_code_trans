# VIRobotics VI 解析与激活逻辑逆向说明

适用：lv-trans 0.3.0，2026-10-18 工作树。状态：proposed（逆向分析记录，不是产品实现，也不是等价性资格）。
配套可视化：[VIRobotics解析与激活逆向.md](VIRobotics解析与激活逆向.md)。
可行性评估：[VIRobotics逆向可行性评估.md](VIRobotics逆向可行性评估.md)。

本文只记录**可复核的观测**、**由观测支持的推断**和**仍未确定的部分**；不包含
任何绕过许可的实现，也不包含真实机器绑定标识。

## 0. 结论摘要

- `.vi` 是 LabVIEW RSRC 容器，内容由多段 zlib 流组成；VIRobotics 的 VI 全部
  启用密码保护，LabVIEW 拒绝导出框图与字符串，但数据只是压缩、没有加密。
- **VI2Python 不解析 `.vi` 文件**。它在 LabVIEW 内通过 VI Server / VI Scripting
  读取 `Diagram.AllObjs[]` 等运行时属性，按 59 个类名分发到 54 个处理器，
  生成 `viscriptpy` 风格伪代码。
- **激活核心是 `ailic_yiku.dll`**（C++/x64，24 个导出）。机器码由 6 类
  硬件/系统标识拼接；永久许可保存在 HKCU 注册表，令牌是客户端 MD5；
  网络激活走明文 HTTP。
- 两条线通过**产品名**连接：VI2Python 的许可产品名是 `vi_advisor`
  （`VI2Python/productInfo.txt`），GenAI 是 `genai`。

## 1. 组件地图

```text
LabVIEW 2020/vi.lib/VIRobotics/
├─ VI2Python/            222 个 VI：VI → Python 伪代码
├─ License Manager/      5 个公开 VI：激活与状态
├─ GenAI/                LLM / 图像生成（产品名 genai）
└─ EasyOffice/           Word / 向量库等

LabVIEW 2020/project/VIRobotics License Manager/
├─ VIRobotics License Manager.vi   激活 UI
├─ ailic_yiku.dll                  x64 许可核心（x86 目录另有 32 位版本）
├─ ailic_yiku.zip                  仅含 DLL
└─ _sub/
   ├─ activate_temp.vi
   ├─ get_network_License_state.vi
   └─ reg_one.vi
```

`ailic_yiku.dll` 的导出（RVA，image base `0x180000000`）：

| 类别 | 导出 |
|---|---|
| 机器码 | `get_serial_number 0x4140` |
| 校验 | `checkLicense 0x5360`、`checkLicense2 0x5520`、`checkLicenseFileUsed 0x5420`、`md5test 0x5130` |
| 激活 | `activate_temp 0x4ca0`、`activate_network 0x57c0`、`activate_per 0x6a70`、`activate_opencv 0x5710`、`activate_tcp 0x6ce0`、`apply_evaluation 0x7360`、`apply_local_evalue 0x6880` |
| 状态 | `get_License_state 0x7720`、`get_License_state_all 0x79e0`、`get_evalue_type 0x6580`、`set_evalue_type 0x6750`、`get_license_state_local_evalue 0x6fc0` |
| 维护 | `delete_local_License 0x6ca0`、`update_last_used_time 0x7a40`、`getCurrentTime 0x6430` |
| 硬件 | `getCpuName 0x5b60`、`getCpuCoreCount 0x5c80`、`getCpuMaxFrequency 0x5cc0` |

导入依赖：`WINHTTP.dll`（网络）、`ADVAPI32.dll`（注册表）、`KERNEL32.dll`
（`CreateProcessW` 执行 `wmic`）、`MSVCP140.dll`（`std::string` / `std::regex`）。

## 2. `.vi` 文件结构

### 2.1 RSRC 容器

前 32 字节：

```text
0x00  "RSRC\r\n"
0x06  u16 版本（=3）
0x08  4 字节文件类型（LVIN = VI；LMNU = 菜单；LVCC = 控件等）
0x0C  4 字节创建者（LBVW）
0x10  u32 信息块偏移
0x14  u32 信息块大小
0x18  u32 数据区偏移（=32）
0x1C  u32 数据区大小
```

信息块结构：

```text
0x00  32 字节子头（偏移/大小与文件头一致）
0x34  u32 资源数量 N
0x38  N × 12 字节表项：{ 4 字节类型, u32 资源 ID, u32 数据区偏移 }
```

资源大小由**下一项的偏移**（最后一项用数据区大小）推算。典型类型：

| 类型 | 含义（按名称与内容判断） |
|---|---|
| `LVSR` `RTSG` `CCST` `LIvi` `CONP` `TM80` `DFDS` `LIds` `VICD` `vers` | VI 元信息、版本、连接板等描述符 |
| `SCSR` `DLDR` `FPTD` `CPMp` `BFAL` `NUID` `SUID` `BNID` `GCPR` `BDPW` | UI/临时/权限相关描述符 |
| `ICON` `icl8` `CPC2` | 图标 |
| `LIfp` `FPEx` `FPHb` `FPSE` | 前面板相关 |
| `LIbd` `BDEx` `BDHb` `BDSE` | 框图相关 |
| `VITS` `DTHP` `MUID` `HIST` | 类型/历史等 |
| `VCTP` | **主体数据块**（通常占文件的绝大部分） |

观察：小资源在数据区多为 20 字节的“哈希 + 标记”描述符，真正的正文集中在
`VCTP`；直接按表项边界读取小资源会把相邻数据误当成资源内容。

### 2.2 VCTP 内的 zlib 流

`VCTP` 起始处并非压缩数据，而是若干描述符；随后是多段 `78 9c` zlib 流。
实测每个 VI 有 6–10 段，按内容可识别为：

| 内容 | 可观察特征 |
|---|---|
| 前面板/结构元信息 | 小的二进制结构，含控件名 |
| 类型与连接板信息 | 端子名、方向、类型串 |
| `wx64` 编译代码段 | 以 `wx64` / `CODE` / `cpcv.` 标记开头 |
| 前面板堆 | `"Pane`、控件描述、帮助文本 |
| 框图堆 | 子 VI 调用名、路径、`UID`、`Terminal` 等 |

流索引与含义**不是固定契约**，跨 VI、跨版本会变化；应按内容识别，而不是按
序号硬编码。

### 2.3 密码保护的边界

- LabVIEW COM `GetVIReference` 可以打开 VI，但 `ExportVIStrings` 返回
  `Hex 0x410 VI is password protected`；VI Scripting 同样被拒绝。
- 密码保护**不阻止**读取文件字节，也不阻止 zlib 解压。
- 因此：能恢复字符串、常量、子 VI 名称与部分堆结构；**不能**从安装目录直接
  得到“权威对象图”或可反编译的源码。

## 3. VI2Python：VI 代码解析链

### 3.1 入口与调用链

```text
VI2Python.vi                     输入 VI Path，输出 Python Code Folder
└─ VI2Python_Initial.vi          初始化：OS、解释器版本、输出目录、全局代码
   └─ VI2Python_oneVI.vi         单个 VI
      └─ VI2Python_oneDiagram.vi 单个框图（递归到子框图）
         ├─ listdiagramobjects.vi   枚举 AllObjs[]，按类名分发
         ├─ listdiagramterms.vi     枚举端子/连线
         ├─ VI2Python_<Class>.vi    对象专用处理器
         ├─ Sort codes.vi           按 UID / 缩进排序
         └─ FG_Diagram Head/End     拼接框图代码块
   └─ VI2Python_generateScriptPY.vi  生成 def / global / import
   └─ FG_Global Code / FG_includefiles / FG_mainvi / FG_IDandName
   └─ CodeArray to Code.vi       拼成最终文本
```

### 3.2 读取方式：VI Server，而不是文件解析

从解压后的框图堆中可观察到的属性/方法名：

| 属性 | 用途 |
|---|---|
| `Diagram.AllObjs[]` | 框图对象全集 |
| `Diagram.UID` / `OwningVI` | 对象归属 |
| `Wires[]` / `Wire.Terms[]` | 连线与端子 |
| `Terms[]` / `Terminal.UID` / `Terminal.IsSource` | 端子与方向 |
| `Frames[]` / `InnerTerminal` / `OuterTerminal` / `EndTerminal` | 结构帧与隧道 |
| `Tunnels[]` / `Registers` / `RightShiftRegister` | 循环隧道与移位寄存器 |
| `Ctrls[]` / `ConPane` | 前面板控件与连接板 |
| `Exec.IsReentrant` / `Exec.ReentrancyType` | 重入模式 |
| `Label.Text` / `Caption` / `Data Type` | 名称与类型 |

结论：工具必须在 LabVIEW 进程内运行；目标 VI 的框图必须可被 VI Scripting
访问。密码保护或移除了框图的 VI 无法解析。

### 3.3 类名分发表

`listdiagramobjects.vi` 内含 59 个类名，映射到 54 个处理器 VI（命名规则
`VI2Python_<Class>.vi`）：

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

处理器通常以 VI 引用（Call By Reference）方式调用；堆中出现
`specific class reference`、`fuction reference`、`Refnum` 等字段。

### 3.4 结构与节点规则（由处理器字符串观察）

| 对象 | 关键读取 | 生成片段 |
|---|---|---|
| Case Structure | `Frames[]`、选择器、`caseframetunnels` | `addCaseStructure(selector=..., FrameNames=[...])`、`diagram_<UID>.diagrams[N]` |
| For Loop | `LpCount`、`LpEndRef`、`Tunnels[]`、移位寄存器 | `addForLoop(...)`、`for i in range(...)`、`np.array` |
| While Loop | 条件端子、`LpEndRef`、隧道 | `addWhileLoop(...)`、`while ...` |
| Flat Sequence | `LeftSideInnerTunnels[]`、`RightSideInnerTunnels[]`、`OuterTunnels[]` | `addFlatSequence(...)` |
| Event Structure | `EventStruct`、超时端子、事件帧 | `addEventStructure(...)`、`addControlEvent(...)` |
| 多线程 | ForLoop 的 `FG_MutiThread` 分支 | `import thread`、`import Queue`、`thread.start_new_thread(...)` |
| Property / Invoke | 属性/方法节点引用 | `addPropertyNode(...)`、`addInput(...)`、`addOutput(...)` |
| SubVI | `ConPane`、输入输出端子、`Exec.ReentrancyType`、clone 名称 | import 与调用；`connectControls([...])` |
| Call Library | 原型、`LibPath`、输入输出端子 | `victypes.CDLL("...")`、`.code = '''...'''`、`.params[...]` |
| Build/Index/Bundle | 数组与簇端子 | `np.array`、`np.concatenate`、`np.transpose` |

### 3.5 类型与数据

- 常量：布尔/数字/字符串/路径/数组/簇/枚举/环/固定常量/IO 名称/带类型引用。
- 变体：`VariantToCode.vi`、`Variant_data to numpy data.vi`、
  `ClusterElementNames.vi`、`Cluster_name_position.vi`。
- 二进制布局：`TypeString to StructPackCode.vi` → `struct.pack(...)`；
  `TypeString to StructUnPackCode.vi` → `struct.unpack(...)`；
  支持大端/本机/小端与数组/字符串长度前缀。
- 数组/矩阵：`np.array`、`np.matrix`、`np.concatenate`、`np.transpose`、
  `np.insert`、`np.fill_diagonal`。
- 网络：`import socket` + `struct`（IP/UDP/TCP 处理器）。

### 3.6 生成物结构

文件头/尾（`VI2Python_oneVI.vi` 观察）：

```python
# -*- coding: utf-8 -*-
from viscriptpy import *
VI=vi.VI("<vi path>")
main_diagram=VI.diagram
    # 结构、节点、连线……
VI.save()
```

中间按缩进层级输出 `add*` 调用；子框图用 `diagram_<UID>.diagrams[N]` 切换。
`viscriptpy` 运行库**未随安装包分发**，因此生成脚本的实际执行语义未验证。

### 3.7 许可门禁

- `VI2Python_oneVI.vi`、`subvi_analysis_Main.vi` 调用 `get_license_state.vi`，
  产品名 `vi_advisor`。
- 无许可文案：`VIRobotics's toolkit "vi_advisor" has no license!`；
  `VI2Python.vi` 另有 `Illegal user!` 分支。
- 许可判定与本文第 4 节是同一套本地/网络机制。

## 4. 激活与许可链

### 4.1 VI 层调用链

```text
VIRobotics License Manager.vi（UI：Product Name / License Key / License File /
                              Computer ID / License State / Activate / Deactivate）
├─ get_computer_ID.vi        → ailic_yiku.dll:get_serial_number
├─ checkLicense2             → 本地永久许可校验
├─ activate_local.vi         → get_serial_number → activate_per
├─ activate_network.vi       → activate_temp.vi → activate_temp / activate_network
├─ get_license_state.vi      → checkLicense2 + get_network_License_state.vi
└─ get_network_License_state.vi → get_License_state_all
```

界面文案（观察）：`Invilad License`、`Permanent`、`days left.`、`No License`、
`Offline Permanent Version`、`Activate Failed!`、`Activate Success!`、
`Are you sure to deactivate the local license?`。

### 4.2 机器码

`get_serial_number` 依次采集：

| 来源 | 方式 |
|---|---|
| 主板序列号 | `wmic BaseBoard get SerialNumber` |
| BIOS 序列号 | `wmic bios get SerialNumber` |
| 磁盘序列号 | `wmic diskdrive get SerialNumber` |
| 产品 UUID | `wmic csproduct get UUID` |
| Windows ProductId | `HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProductId` |
| SQM MachineId | `HKLM\SOFTWARE\Microsoft\SQMClient\MachineId` |

处理规则：

1. 用 `SerialNumber(.+)` / `UUID(.+)` 提取；
2. 丢弃占位值：`Default string`、`Defaultstring`、`Standard`、
   `FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF`、`NotApplicable`；
3. 把 `-`、`/`、`\`、`.` 统一替换为 `_`；
4. 有效项按顺序用 `_` 连接。

本机实测只保留了两项（UUID 与 ProductId）；具体值按项目规则脱敏，不写入文档。
结构形如：

```text
<UUID>_<ProductId>
```

另有 `wmic cpu get MaxClockSpeed` / `MaxClockSpeed([0-9]+)`，用于 CPU 频率，
不属于机器码主链。

### 4.3 本地永久许可

注册表位置：

```text
HKCU\Software\vi_obo_a\<MD5(产品名)>
    lic              REG_SZ   永久许可令牌
    _evalue_type     ...      评估/离线路径
    _applytime       ...
    _lastusetime     ...
    _evalue_license  ...
    evalue           ...
```

令牌公式（`checkLicense2` 反汇编 + 运行时验证）：

```text
subkey = "Software\vi_obo_a\" + MD5(product)
token  = MD5(key + "_" + serial + "_permanent_license")
checkLicense2(product, key) = (RegRead(HKCU, subkey, "lic") == token)
checkLicense(product)        = checkLicense2(product, product)
```

注意：公式使用调用方传入的 `key`，`product` 只决定子键。运行时验证结果：

| 调用 | 结果 |
|---|---|
| `checkLicense("vi_advisor")` | True |
| `checkLicense("genai")` | False |
| `checkLicense("bogus_product")` | False |
| `checkLicense2("vi_advisor","vi_advisor")` | True |
| `checkLicense2("vi_advisor","wrongkey")` | False |
| `checkLicense2("genai","vi_advisor")` | True |

本机观察到的产品子键：`MD5("vi_advisor") = 29a4d08b…`、`MD5("genai") = 462e57ac…`，
另有 4 个未识别产品名；它们共用同一个 `lic` 值，说明激活时使用了同一个 key。

### 4.4 离线评估（`activate_per`）

签名（由调用约定推断）：`bool activate_per(product, key, arg3)`。

1. 拒绝 `product == "onnx_gpu"` 或 `arg3 == "52BFE6E9_…"`；
2. `get_evalue_type(product, key) > 1` 时拒绝；
3. 写评估字段：`_evalue_type`、`_applytime`、`_lastusetime`、
   `_evalue_license`、`evalue`（字段名有证据，公式未确认）；
4. 返回成功。

`delete_local_License(product)` = 删除 `HKCU\Software\vi_obo_a\<MD5(product)>`。

### 4.5 网络激活与状态

明文 HTTP，主机与路径（DLL 字面量）：

```text
http://116.198.207.45:8080/aivision/license/activatetemp
http://116.198.207.45:8080/aivision/license/activateper
http://116.198.207.45:8080/aivision/license/rigister      ← DLL 中即为该拼写
http://116.198.207.45:8080/aivision/license/getProductLicenseState2
```

| 端点 | 查询参数 | 解析字段 |
|---|---|---|
| `activatetemp` | `computer`、`key`、`id`、`product` | `days`、`result` |
| `activateper` | `licensekey`、`licenseid`、`product(wholename)`、`days` | 成功后写永久 `lic` |
| `rigister` | `computer`、`product`、`expired` | `result` |
| `getProductLicenseState2` | `computer`、`product` | `licenseState`、`validityData` |

User-Agent 为 `WinHTTP Example/1.0`。`_sub/reg_one.vi` 用 LabVIEW 的 `GET.vi`
复刻了 `rigister` 请求。

### 4.6 状态语义

`get_license_state.vi` 输出（观察）：

| 状态 | 含义 |
|---|---|
| `No license` | 未找到许可 |
| `Invalid License` | 有记录但校验失败 |
| `Permanently local version` | 本地永久 |
| `Permanently network version` | 网络永久 |
| `N days left.` | 临时授权剩余天数 |

### 4.7 安全观察（不含利用）

- 本地校验完全在客户端完成：令牌是 `MD5(key + serial + 固定后缀)`，
  没有签名或私钥验证。
- 激活通信为明文 HTTP，参数拼在 URL 查询串中。
- 密码保护只阻止 LabVIEW 读取框图，不改变文件可解压这一事实。
- 本文不提供、也不建议实现任何许可绕过；项目内的 mock 只做隔离状态存储，
  不生成令牌、不写真实注册表。

## 5. 证据与复现

| 产物 | 说明 |
|---|---|
| `rsrc_tool.py` / `vi_unpack.py`（分析工作目录） | RSRC 解析与 zlib 流提取 |
| `extracted/vi2python_all.json` | 222 个 VI2Python VI 的全部字符串 |
| `extracted/license_all.json` | 8 个许可相关 VI 的字符串与调用名 |
| `asm/*.asm` | `get_serial_number`、`checkLicense2`、`activate_per/temp`、`get_License_state` 反汇编 |
| `mock/mock_vi2python.py` | 输出契约替身，生成的伪代码可被项目 `PseudocodeParser` 消费 |
| `mock/virobotics_license_state.py` | 隔离许可状态存储（不接触真实注册表） |

复现边界：`vi.lib` 与 `project` 下的安装文件只读，不修改、不重打包。

## 6. 未知与限制

1. 4 个未识别的产品名（MD5 不可逆）。
2. `viscriptpy` 未随包分发，生成脚本未实际执行。
3. 54 个处理器的逐类规则只做到“名称 + 属性引用 + 字符串片段”级，
   未逐条反编译；跨版本差异未验证。
4. 框图堆的完整二进制解码未实现；本仓库只做到 zlib 层与字符串级恢复。
5. `get_License_state_all`、`apply_evaluation`、`apply_local_evalue` 的完整
   状态码映射未逐一展开。
6. 评估字段的令牌公式未确认，因此 mock 不实现。

## 7. 与项目现有能力的关系

- 消费端已有 [LVGraph schema](../../lv_trans/extraction/validation.py) 与
  [provider](../../lv_trans/extraction/lvgraph_provider.py)。
- [Advisor 链](../../lv_trans/bridge/client.py) 使用 `get_subvi_info` →
  `get_labview_vi_content`；后者返回的是**给 LLM 的伪代码 + 可选截图**，
  不是结构化对象图。
- [PseudocodeParser](../../lv_trans/parser/pseudocode_parser.py) 已能消费
  本文描述的伪代码形态。
- 路线与成本见 [可行性评估](VIRobotics逆向可行性评估.md)。
