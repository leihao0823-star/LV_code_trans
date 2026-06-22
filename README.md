# LV_code_trans

LabVIEW 工程向 Python/C 迁移的工作区。

## 目录

| 目录 | 说明 |
|------|------|
| [LVtoC_agent/](LVtoC_agent/) | **转换框架** — CLI、批量调度、IR、代码生成 |
| [Source_code/](Source_code/) | LabVIEW 源工程（`.vi`） |
| [tools/vi_advisor/](tools/vi_advisor/) | vi_advisor 工具 VI + JSON（COM 默认优先用此目录） |
| [tools/basic_tools/](tools/basic_tools/) | 通用辅助工具 |
| [.cursor/skills/](.cursor/skills/) | Cursor Agent Skill |

## 使用

**方式 A — 进入框架目录（推荐）：**

```powershell
cd LVtoC_agent
pip install -r requirements.txt
python -m lv_trans "..\Source_code\StarSimFPGA\Trans" --folder --config config\conversion.json --output output\run1 --resume
```

**方式 B — 在仓库根目录用脚本：**

```powershell
pip install -r LVtoC_agent\requirements.txt
.\run_lv_trans.ps1 "Source_code\StarSimFPGA\Trans" --folder --config config\conversion.json --output output\run1 --resume
```

**方式 C — 可编辑安装后任意目录运行：**

```powershell
cd LVtoC_agent
pip install -e .
python -m lv_trans <vi或文件夹> --folder --config config\conversion.json
# 或: lv-trans <vi或文件夹> --folder ...
```

> `lv_trans` 包在 `LVtoC_agent/` 下；在仓库根目录直接 `python -m lv_trans` 会报 `No module named lv_trans`。

架构与路线图：[LVtoC_agent/docs/转换框架说明.md](LVtoC_agent/docs/转换框架说明.md)（v2.5 Code Quality Pipeline）
