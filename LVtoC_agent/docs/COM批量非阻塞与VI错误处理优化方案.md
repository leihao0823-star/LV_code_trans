# LabVIEW 批量转换可靠性框架

> **定位升级**：由「COM 调用超时处理方案」升级为 **LabVIEW 批量转换可靠性框架** — 在保持现有 orchestrator / extract.json / conversion_records 兼容的前提下，通过 **工程规整 → Preflight → Session Guard → 统一错误模型 → 可观测 Batch** 实现无人值守。

> **触发问题**：批量 `python -m lv_trans --folder` 长时间无输出；LabVIEW 弹出 **Error 1099**、**密码对话框** 等模态 UI，必须人工 Continue/Stop/Verify。

---

## 1. 现象与根因（简述）

| 现象 | 根因 |
|------|------|
| CLI 无输出 | Pass 1 同步 COM，首个 VI 被模态框挂死则整批阻塞；且无实时 flush 日志 |
| Error 1099 | SubVI 未加载；VI2Python 链弹模态错误 |
| 密码对话框 | VI2Python_SubVI 访问密码框图 |
| Abort 无效 | 模态对话框 / COM Apartment 阻塞时，**Abort 当前 VI 不一定恢复 Session 状态** |

**核心结论**：失败 VI 应跳过；但更关键是 **Session 失效后重建**，而非仅 Abort 当前调用。

---

## 2. 设计目标

| 目标 | 说明 |
|------|------|
| 无人值守 | 超时 / 1099 / 密码 → 自动 FAILED，继续下一 VI |
| Session 可恢复 | 超时或 COM 异常 → **关闭并重建 LabVIEW Session** |
| 可观测 | 实时进度 + ETA + Success/Failed 统计 |
| 前置发现 | Preflight 在 COM 提取前发现密码、断链、Mass Compile 问题 |
| 渐进增强 | 不改变 orchestrator Pass 语义；透明注入 Session / Error 层 |
| 可维护 | Phase 0 先规整模块边界，避免二次迁移 |

---

## 3. 推荐工作流

```
python -m lv_trans Trans --folder --preflight-only --output output/run1
        ↓
  reports/preflight_report.json（密码 / 断链 / 建议 Mass Compile）
        ↓
  在 LabVIEW 中修复
        ↓
python -m lv_trans Trans --folder --output output/run1 --resume
```

**Preflight 成为推荐第一步**，而非可选附录。

---

## 4. Phase 0 — 项目规整（P0，最先做）

> **原则**：先稳定目录与职责边界，再写 COM Guard / Session；避免逻辑堆在 `client.py` + `orchestrator.py` 后二次拆分。

### 4.1 目标包结构

```
lv_trans/
├── bridge/                    # LabVIEW COM 与提取
│   ├── client.py              # 薄客户端：调 Session + 工具 VI
│   ├── session_manager.py     # Session 生命周期（Acquire/Restart/Release）
│   ├── com_guard.py           # 单次 COM 调用：超时包装（委托 Session）
│   ├── extract_errors.py      # 错误码 → 统一 ExtractError
│   └── preflight.py           # 批量前扫描
├── batch/
│   ├── orchestrator.py        # 不变：Pass1/2/3 语义
│   ├── retry.py               # 按 error.retryable 决策
│   └── progress.py            # 实时日志 + ETA
├── common/                    # 跨层共享（新建）
│   ├── exceptions.py          # ExtractError 及子类
│   ├── logger.py              # 结构化日志，flush=True
│   └── timer.py               # 耗时 / ETA 计算
├── config/                    # conversion.json 等（已有）
├── output_layout.py           # code / reports / .lv_trans（已有）
└── ...
```

**不在 Phase 0 大动**：`semantic/`、`quality/`、`codegen/`、`ir/` — 仅 touch `bridge/`、`batch/`、`common/`。

### 4.2 迁移原则

| 现有 | Phase 0 动作 |
|------|--------------|
| `bridge/client.py` | 保留对外 API；COM 细节下沉 `session_manager` + `com_guard` |
| `bridge/agent.py` | 不变；通过 client 间接用 Session |
| `batch/orchestrator.py` | 注入 `progress` + 读 `ExtractError` 属性；Pass 逻辑不改 |
| `batch/retry.py` | 改为读 `error.retryable`，删除硬编码关键字列表为主路径 |

### 4.3 Phase 0 交付物

- [ ] `common/exceptions.py`、`common/logger.py`、`common/timer.py` 骨架
- [ ] `bridge/session_manager.py` 接口定义（可先 stub）
- [ ] `bridge/extract_errors.py` 错误枚举与映射表
- [ ] `batch/progress.py` 接口定义
- [ ] 文档与 `转换框架说明.md` 目录树同步

---

## 5. Phase 0.5 — Preflight（P0，紧接 Phase 0）

**提前原因**：密码、Mass Compile、SubVI 断链可在 **真正调用 get_labview_vi_content** 前发现，收益极高。

### 5.1 模块

`bridge/preflight.py` + CLI `--preflight-only`

### 5.2 检查项

| 检查 | 方法 | 输出 |
|------|------|------|
| 工具 VI 路径 | `tools/vi_advisor/` 存在性 | 阻塞级 |
| 断链 / 1099 风险 | 轻量 `get_subvi_info` 或 Silent Open + 短超时 | `likely_broken_links[]` |
| 密码 VI | **保守探测**（见 §7） | `password_protected[]` |
| 工程建议 | 启发式 + 1099 历史 | `recommend_mass_compile: true` |

### 5.3 报告

`output/<run>/reports/preflight_report.json`：

```json
{
  "total_vis": 46,
  "ready": 40,
  "password_protected": ["..."],
  "likely_broken_links": ["..."],
  "recommendations": ["Open lvproj → Mass Compile all"],
  "blocking_issues": []
}
```

### 5.4 与批量集成

```json
{
  "preflight_before_batch": true
}
```

为 `true` 时，正式 Pass 1 前先跑 Preflight；存在 `blocking_issues` 则退出并打印报告路径。

---

## 6. Phase 1 — Session Guard（P0，核心）

> **最大架构调整**：由「COM Guard = Timeout + Abort」升级为 **「Session Guard = Timeout + Session 重建」**。

### 6.1 为何 Abort 不够

LabVIEW COM 在以下情况 **Abort 当前 VI 无法保证 Session 健康**：

- Modal Error Dialog（1099 Continue/Stop）
- Password Authentication
- COM Apartment 阻塞
- 工具 VI 半开状态残留

因此策略调整为：

```
COM Call (Run False, worker thread)
        ↓
    Timeout / 异常 / session_valid=false
        ↓
  Session Invalid（标记）
        ↓
  SessionManager.restart()
    · Release COM / Quit Application（若需）
    · 重新 Dispatch LabVIEW.Application
    · Health Check
        ↓
  继续下一个 VI（当前 VI → FAILED）
```

**Session Restart 优先于 Abort Current VI。**

### 6.2 SessionManager

**模块**：`bridge/session_manager.py`

```python
class SessionManager:
    def acquire(self) -> LabViewSession: ...
    def health_check(self) -> bool: ...
    def restart(self, reason: str) -> LabViewSession: ...
    def release(self) -> None: ...
    @property
    def session_valid(self) -> bool: ...
```

| 职责 | 说明 |
|------|------|
| Connect | 首次 / 重建 `LabVIEW.Application` |
| Health Check | 轻量 COM 探活（如读 Version） |
| Restart | 超时、COM_DISCONNECTED、`session_valid=false` 时调用 |
| Release | 批量结束或异常退出 |

**com_guard.py** 仅负责：

- 子线程执行 `client._invoke_tool`
- 主线程 `wait(timeout)`
- 超时 → 通知 `SessionManager.restart()`，抛 `ComTimeoutError(session_valid=False)`

**不在** `client.py` / `orchestrator.py` 散落 Restart 逻辑。

### 6.3 未来扩展（Phase 5）

- 每 N 个 VI 主动 `restart()`（防状态污染）
- Session Pool（多 LabVIEW 实例，P2）
- Heartbeat 后台线程

---

## 7. 密码探测 — 保守策略

**不依赖** 单一 LV 版本的 `Password Protected` 属性（兼容性风险）。

推荐流程：

```
Silent Open（GetVIReference + 极短超时）
        ↓
  成功 → 继续 Preflight / Extract
  超时 → 视为 PASSWORD 或 BROKEN（统一 FAILED，不重试 Session）
  明确错误簇 → 映射 extract_errors
```

Preflight 与 Extract 共用同一探测函数，避免两套逻辑。

---

## 8. 统一错误模型（Phase 3 / 与 Phase 1 同步定义）

**模块**：`common/exceptions.py` + `bridge/extract_errors.py`

### 8.1 错误码（保留）

`LV_1099` | `LV_PASSWORD` | `LV_EMPTY_RESULT` | `COM_TIMEOUT` | `COM_DISCONNECTED`

### 8.2 统一属性

每个 `ExtractError` 携带：

| 属性 | 含义 | Batch 用途 |
|------|------|------------|
| `retryable` | 是否可重试当前 VI | `retry.py` |
| `recoverable` | 是否可能修复后重跑（Mass Compile 等） | 报告 / 人工 |
| `session_valid` | 当前 LabVIEW Session 是否仍可用 | 是否 `restart()` |

### 8.3 策略矩阵

| 错误 | retryable | session_valid | Batch 行为 |
|------|-----------|---------------|------------|
| `LV_1099` | ❌ | ✅ | FAILED，继续；建议 Mass Compile |
| `LV_PASSWORD` | ❌ | ✅ | FAILED，继续 |
| `LV_EMPTY_RESULT` | ✅ | ✅ | 重试 ≤ max_retries |
| `COM_TIMEOUT` | ❌ | ❌ | FAILED + **Session restart** |
| `COM_DISCONNECTED` | ✅ | ❌ | **Session restart** 后重试 1 次 |

Batch **不再** 针对每个错误码写 if/else，仅读属性：

```python
if not error.session_valid:
    session_manager.restart(error.code)
if error.retryable and attempt < max_retries:
    retry(...)
else:
    mark_failed(...)
```

### 8.4 extract.json 扩展（兼容）

```json
{
  "extraction_source": "failed",
  "errors": ["LV_1099: SubVI not loaded"],
  "error_codes": ["LV_1099"],
  "retryable": false,
  "recoverable": true,
  "session_valid": true
}
```

现有字段保留；新字段可选，旧消费者不受影响。

---

## 9. Phase 2 — Batch Progress 增强（P0）

**模块**：`batch/progress.py` + `common/timer.py`

### 9.1 单行进度

```
[12/46] EXTRACT  StarSim FPGA ... Para.vi  started
[12/46] EXTRACT  ... FAILED  LV_1099  12.3s
```

### 9.2 周期性汇总 + ETA

```
──────── Batch Progress ────────
Success:  8
Failed:   3
Skipped:  1
Elapsed:  5m20s
ETA:      ~13m
Current:  StarSim FPGA Trans Model.vi
────────────────────────────────
```

- 基于已完成 VI 平均耗时估算 ETA
- 所有 `print(..., flush=True)`，避免管道缓冲导致“假死”

### 9.3 与 orchestrator 集成

- Pass 1 / Pass 3 各维护 `ProgressTracker`
- 不改变 `BatchResult` 结构；汇总写入现有 `reports/batch_report.json`

---

## 10. NonInteractive vi_advisor 工具 VI（Phase 4，提升至 P1）

**源头治理**：若工具 VI 输出 **Error Cluster** 而非 **Modal Dialog**，Python 侧几乎无需特殊处理。

| 当前（P2） | 建议（P1） |
|------------|------------|
| 依赖 Python 超时 + Session restart | 并行改 `tools/vi_advisor/` 维护 NonInteractive 版 |

```
get_labview_vi_content.vi
    ↓ 错误走 result / error_out 端子
    ↓ 不弹出 One Button Dialog
Python 读 error_out → ExtractError(LV_1099)
```

与 Session Guard **互补**：NonInteractive 减少 Session 污染；Session Guard 兜底剩余模态框。

---

## 11. 配置扩展

`config/conversion.json.example`：

```json
{
  "com_timeout_seconds": 120,
  "session_restart_on_timeout": true,
  "session_restart_every_n_vis": 0,
  "preflight_before_batch": true,
  "progress_log": true,
  "progress_eta": true,
  "skip_password_protected": true,
  "stop_on_com_timeout": false
}
```

当前桥接层已落地的环境变量：

| 环境变量 | 默认值 | 说明 |
|---|---:|---|
| `LV_TRANS_AUTO_RESTART` | `1` | COM 超时/断连后自动重启 LabVIEW |
| `LV_TRANS_COM_RESTARTS` | `1` | 每次工具调用的进程重启次数，上限 3 |
| `LV_TRANS_RESTART_TIMEOUT` | `60` | 新进程 COM 就绪等待时间 |
| `LV_TRANS_RESTART_GUARD_DELAY` | `8` | 启动阶段暂停 DialogGuard 的时间 |
| `LV_TRANS_LABVIEW_EXE` | 自动发现 | 指定 LabVIEW.exe 完整路径 |
| `LV_TRANS_LABVIEW_IMAGE` | `LabVIEW.exe` | 允许自动终止的进程名 |
| `LV_TRANS_ISOLATED_COM` | `0` | LabVIEW 2020 默认 Main STA；设为 1 才启用临时项目 |

自动重启会强制终止当前 `LabVIEW.exe`，因此只应在允许无人值守恢复、且没有未保存交互式
编辑内容的环境中启用；需要保护人工会话时设置 `LV_TRANS_AUTO_RESTART=0`。

---

## 12. 实施路线图（修订）

| 阶段 | 内容 | 优先级 | 依赖 |
|------|------|--------|------|
| **Phase 0** | 项目规整：`bridge/`、`batch/`、`common/` 边界与骨架 | **P0** | — |
| **Phase 0.5** | Preflight + `--preflight-only` + 保守密码探测 | **P0** | Phase 0 |
| **Phase 1** | Session Guard：超时 + **Session restart** + SessionManager | **P0** | Phase 0 |
| **Phase 2** | 实时日志 + ETA + Retry 读 `retryable` | **P0** | Phase 0, 1 |
| **Phase 3** | 统一错误模型落地 extract.json / records | **P1** | Phase 1 |
| **Phase 4** | NonInteractive vi_advisor 工具 VI | **P1** | 可与 Phase 1 并行 |
| **Phase 5** | Session Pool / 每 N VI 定期 restart | **P2** | Phase 1 |

---

## 13. 现有架构兼容承诺

| 组件 | 策略 |
|------|------|
| `orchestrator` Pass1 continue | **不变** |
| `extract.json` / `conversion_records.json` | **扩展**字段，不破坏旧格式 |
| `retry.py` | 行为变更仅通过 `retryable` 属性，接口不变 |
| `bridge/agent.py` | 对外 `extract()` 签名不变 |
| `cli __main__.py` | 新增 `--preflight-only`，原参数兼容 |
| AI / quality / codegen | 无侵入；提取失败则不进入 |

新增能力通过 **SessionManager + ExtractError** 透明注入 `client` → `agent` → `orchestrator`。

---

## 14. 验收标准

1. **Phase 0**：新模块可 import，orchestrator 行为与改前一致  
2. **Preflight**：`--preflight-only` 生成报告，不调用 `get_labview_vi_content` 全量链  
3. **Session Guard**：模拟超时后 **Session restart**，下一 VI 无需人工点对话框  
4. **Progress**：首 VI 开始后 **≤5s** 有输出；显示 ETA  
5. **错误模型**：`COM_TIMEOUT` → `session_valid=false` → 自动 restart  
6. **整批**：46 VI 无人值守跑完；失败项可在 `reports/conversion_records.json` 追溯  

---

## 15. 运维建议（代码未全落地前）

1. LabVIEW 打开工程 → **Mass Compile All**  
2. 移除或解锁密码 SubVI  
3. 推荐流程：**Preflight → 修复 → `--resume` 正式转换**  
4. 调试时 `--no-ai` 缩短单 VI 时间  
5. 失败查：`.lv_trans/pseudo/<vi>.extract.json`  

---

## 16. 参考

- [转换框架说明.md](./转换框架说明.md) §4.0 vi_advisor COM  
- 代码：`lv_trans/bridge/client.py`、`batch/orchestrator.py`、`batch/retry.py`  
- Error 1099：LabVIEW Scripting — SubVI is not loaded  

---

## 附录 A：架构总览（修订）

```
┌─────────────────────────────────────────────────────────────┐
│ Phase 0.5  Preflight  →  reports/preflight_report.json     │
└────────────────────────────┬────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────┐
│ Phase 1    SessionManager + com_guard (timeout)              │
│            session_valid=false → restart → next VI           │
└────────────────────────────┬────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────┐
│ Phase 2    orchestrator + progress (ETA) + retry(retryable)│
└────────────────────────────┬────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────┐
│ Phase 4    NonInteractive vi_advisor（减少模态框）           │
└────────────────────────────┬────────────────────────────────┘
                             ▼
                    现有 IR → codegen → quality
```

## 附录 B：与 v1 方案差异摘要

| v1 | v2（本文） |
|----|------------|
| 直接写 COM Guard | **先 Phase 0 规整** |
| Timeout → Abort | Timeout → **Session restart** |
| Preflight P1 | **Preflight P0.5**，推荐工作流 |
| 错误码 + recoverable | **+ retryable + session_valid** |
| NonInteractive P2 | **提升至 P1** |
| session 逻辑分散 | **SessionManager 统一** |
| 进度单行 | **+ ETA + 汇总统计** |
