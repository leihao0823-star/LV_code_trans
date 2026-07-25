# LVtoC_agent

LabVIEW VI → Python/C 自动转换框架（基于 NI vi_advisor）。

## 快速开始

```bash
cd LVtoC_agent
pip install -r requirements.txt
# 可选：pip install -e .   # 安装后可在任意目录 python -m lv_trans 或 lv-trans

# 复制转换配置（目标语言 python | c）
copy config\conversion.json.example config\conversion.json

# 单 VI 提取（只提取伪代码存档；须在 LVtoC_agent 目录下执行，或 pip install -e .）
python -m lv_trans path/to/file.vi --output output

# 单 VI 完整转换（M1 管线：伪代码 → IR → Python；--target c 附带 c/<fn>.h/.c）
python -m lv_trans path/to/file.vi --convert --target c --output output
# 等价脚本入口（可加 --exec 运行验证）
python scripts/run_single_vi_pipeline.py path/to/file.vi --exec --emit-c

# 实验脚本（compare_dfig_ai_semantic.py 已自动加入 PYTHONPATH）
python scripts/compare_dfig_ai_semantic.py

# 批量转换（读取 config/conversion.json，CLI 可覆盖；--target python|c 在此路径生效）
python -m lv_trans path/to/vi_folder --folder --config config/conversion.json --resume

# 跨项目共享 SDK（M3）：运行前加载、结束回灌，冲突自动改名并重写引用
python scripts/run_batch_pipeline.py path/to/vi_folder --shared-sdk D:\sdk_store

# C 后端覆盖率报告（M4；扫描 output/**/ir/*.json）
python scripts/c_coverage_report.py
```

- 交付代码：`output/<run>/python/` 或 `c/`
- JSON 报告：`output/<run>/reports/`（`conversion_records.json`、`batch_report.json`、`metrics.json` 等）
- 中间产物：`output/<run>/.lv_trans/`（pseudo / ir / semantic）
- COM 批量可靠性框架：[docs/COM批量非阻塞与VI错误处理优化方案.md](docs/COM批量非阻塞与VI错误处理优化方案.md)（Phase 0 规整 → Preflight → Session Guard）

## 目录说明

| 路径 | 说明 |
|------|------|
| `lv_trans/` | Python 转换框架（按功能分子包） |
| `config/` | AI 等运行时配置 |
| `docs/` | 架构与路线图文档 |
| `examples/` | 参考代码样例 |
| `tests/` | 单元测试 |
| `output/` | 转换产物（默认输出目录） |

## AI 配置（可选）

**智谱 GLM-4.7：**

```bash
copy config\ai_config.glm.example.json config\ai_config.json
# 填入 api_key（勿提交到 git）
```

或使用环境变量（推荐，避免密钥落盘）：

```bash
set LV_TRANS_AI_API_KEY=your_key
set LV_TRANS_AI_BASE_URL=https://open.bigmodel.cn/api/paas/v4
set LV_TRANS_AI_MODEL=glm-4.7
```

**OpenAI 兼容：**

```bash
copy config\ai_config.json.example config\ai_config.json
```

## 桌面 Agent（GLM / 通用大模型）

Windows 下可直接双击 `run_lv_agent.bat`，或在项目目录运行：

```bash
python scripts/run_desktop_agent.py
```

安装项目后也可使用：

```bash
lv-agent-desktop
```

桌面端默认使用 GLM，并会读取现有的 `config/ai_config.json` 或
`LV_TRANS_AI_*` 环境变量。也可以在“模型设置”中填写任意兼容
Chat Completions 协议的服务地址和模型名。API Key 只保留在当前进程，
不会写入桌面端设置文件；对话记录保存在当前 Windows 用户的应用数据目录。

## 详细文档

- [docs/架构-v3-Planner.md](docs/架构-v3-Planner.md) — v3 拍板：IR 优先、CALL+Resolver、CFG、Dependency First  
- [docs/转换框架说明.md](docs/转换框架说明.md) — 批量编排、COM、Quality Pipeline 工程细节
