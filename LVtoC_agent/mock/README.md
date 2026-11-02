# VIRobotics mock 辅助

本目录的脚本用于在**没有 LabVIEW 交互、没有产品许可**的开发机上复现
VIRobotics 可由证据确认的可观察契约。它们不是生产入口，也不进入
`lv_trans` 调用链。

## 边界（必须保持）

- 只读写调用方指定的文件，默认落在已被忽略的 `output/` 下。
- 不读写 `HKCU\Software\vi_obo_a`，不生成永久许可令牌，不模拟激活服务器。
- 不执行 `wmic`、不采集本机硬件标识，不内置任何真实机器码。
- 不授权、不解锁 VI2Python / GenAI / EasyOffice；产品仍按自身许可运行。
- 不改变 `vi.lib` / `project` 下任何安装文件。

历史说明：`mock.py`、`mock_lock.py`、`mock_new.py` 是早期本地脚本，
按项目记录含机器绑定标识，保留本地、不纳入提交、测试不读取。

## 模块

| 文件 | 作用 | 输入 |
|---|---|---|
| `virobotics_license_state.py` | 隔离的许可状态机（No license / Invalid / Permanent local / Permanent network / N 天） | JSON 状态文件 |
| `mock_vi2python.py` | VI2Python 伪代码输出契约的最小渲染器 | `DiagramSpec` 或 JSON 描述 |
| `mock_computer_id.py` | 机器码过滤/归一/拼接规则 | 调用方给出的命令输出文本 |

### 许可状态

```bash
python -m mock.virobotics_license_state --set vi_advisor --state evaluation --days 30
python -m mock.virobotics_license_state --show vi_advisor
python -m mock.virobotics_license_state --clear vi_advisor
```

状态只影响该 JSON 文件；`get_license_state` / `checkLicense2` 的实际结果
不会因此改变。

### VI2Python 伪代码

```bash
python -m mock.mock_vi2python --out output/mock/vi2python_demo.py
```

输出形态与 `VI2Python_oneVI.vi` 观察到的脚手架一致：

```python
# -*- coding: utf-8 -*-
from viscriptpy import *
VI=vi.VI("Mock.vi")
main_diagram=VI.diagram
    CaseStructure_1=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])
    # frame False
        diagram_CaseStructure_1_0=main_diagram.diagrams[0]
        Property_1=diagram_CaseStructure_1_0.addPropertyNode(property="Value")
    ...
VI.save()
```

分发表中尚未实现生成器的类（如 `GrowableFunction`）会渲染为
`# UNSUPPORTED <Class>` 并计入报告的 `unsupported`，退出码为 1；
不会静默丢弃或伪装成成功。

### 机器码拼接

```bash
python -m mock.mock_computer_id --demo
```

只演示占位值过滤与分隔符归一，输出为合成样本。

## 与真实实现的关系

证据取自本仓库对 `ailic_yiku.dll` 与 VI2Python VI 的分析：

- `get_serial_number`：6 个来源、占位值集合、分隔符归一；
- `checkLicense2`：`MD5(key + "_" + serial + "_permanent_license")`；本目录
  **不实现**令牌生成；
- `get_license_state.vi`：状态文案；
- `listdiagramobjects.vi`：59 个类名分发表；
- `VI2Python_oneVI.vi`：文件头/尾脚手架。

真实 VI2Python 依赖 LabVIEW VI Server 读取对象图；本目录的模型是输出侧
替身，不能替代真实 VI 解析，也不证明真实 VI 行为等价。
