# LLM 直接生成 Python 代码路径设计

> 状态：已实施（2026-08-04，全量 pytest 483 passed / 2 skipped；含 #4 降阶扫描 + #6 回退观测）
> 日期：2026-08-03

## 一、背景与问题

当前转换架构（`single_vi.py` 模块 docstring 作者自述）：

> 数据流：VI → 伪代码 → VI_AST → IR → vi_modules/*.py → 验证。
> **AI 只参与语义命名与结果校验；最终代码由 IR 模板生成。**

代码主体 **100% 来自本地规则 codegen**（`python_gen.py` 的 `_body_lines`，580 行逐节点模板发射）。桌面 agent 里 LLM 被完全关闭（`desktop_tools.py:1187` 的 `use_ai=False`），连变量命名增强都不做。

这导致生成的代码可读性差，典型问题（以 `Trans_AO_Start_Index.vi` 实际输出为例）：

| 问题 | 示例 | 根因 |
|---|---|---|
| 机械中间名 | `tmp_0138`、`Tunnel_666_outputs` | codegen 用伪代码偏移量当名字，无单赋值折叠 |
| 冗余括号 | `(first_ao_board_index)-tmp_053d` | `_rewrite` 不做表达式化简 |
| 纯别名死代码 | `tmp_0138 = (io_board_setting_size)` | 死代码消除不彻底 |
| 结构冗余 | 三层 Case 嵌套 + `Tunnel_175_outputs.append(6)` | 无法做"Case→查表 dict"的语义级重构 |

规则 codegen 能做单赋值折叠/括号消除（边际改善），但**语义级重构（Case→查表、起有意义的变量名）只有 LLM 能做到**。

## 二、设计目标

新增一条"LLM 读 IR 直接生成 Python"的转换路径，与现有"本地规则 codegen"并存。让 agent 在 AI 启用时默认用 LLM 生成可读代码，规则 codegen 退为 fallback。

## 三、已确认的关键决策

| 决策点 | 选择 | 理由 |
|---|---|---|
| **触发方式** | LLM 默认（AI 启用时），规则兜底 | 用户无感获得高质量代码 |
| **失败校验** | 语法编译 + 规则清单双校验，任一不过回退规则 | 保真代理指标廉价且有效 |
| **LLM 上下文** | IR JSON + 原始伪代码 `pseudo_source` + 语义绑定 `semantic_bindings` | LLM 既有结构化 IR 又有原始语义，质量最好 |

## 四、架构设计：漏斗式接入

接入点 = `generate_from_ir`（`codegen/__init__.py:23`），它是**唯一同时被单 VI 路径（`single_vi.py:173`）和批量路径（`orchestrator.py:441`）调用的漏斗**。改一处即覆盖两条路径。

```
generate_from_ir(module, subvis, target, *, use_llm=False, ai_client=None)
  ├─ optimize(module)
  ├─ 若 target==PYTHON 且 use_llm 且 ai_client.enabled：
  │     └─ llm_generate_python(optimized, subvis, ai_client)   ← 新路径
  │          ├─ 构造上下文（IR JSON + pseudo_source + semantic_bindings + subvi 签名）
  │          ├─ ai_client.chat_json(SYSTEM, user, max_tokens=8192)
  │          ├─ 取 source → validate_python_source（语法编译）
  │          │            → validate_conversion_result（规则清单：无 ter_* / 无假 stub / 无 None[）
  │          ├─ 双校验通过 → 返回 (source, None, report, clean_lowering)
  │          └─ 任一失败 → 回退下方规则路径
  └─ get_generator(target).generate(optimized, subvis)          ← 既有规则路径（兜底/默认）
```

### 为什么选 `generate_from_ir` 而非别的接入点

| 候选接入点 | 覆盖单 VI | 覆盖批量 | 为何不选 |
|---|---|---|---|
| **`generate_from_ir`**（选定） | ✅ | ✅ | — |
| `single_vi.py` 步骤 1.9 | ✅ | ❌ | 漏掉 orchestrator 批量路径 |
| 新 `TargetLanguage` 枚举值 | 需配合 | 需配合 | 枚举语义是"语言"不是"策略"，污染 |
| 新 `LlmPythonGenerator` 子类 | 需配合 | 需配合 | 生成器无参构造，注入 ai_client 不自然 |

## 五、改动清单

### 改动 1：新增 `lv_trans/ai/codegen_adapter.py`（核心模块，约 80 行）

模仿 `semantic_adapter.py` 的工厂闭包范式。

**Prompt（三段式，模仿 `result_validate.py`）**：
```
You convert a LabVIEW VI IR into ONE idiomatic, self-contained Python function.
Return JSON only: {"source": "...", "confidence": 0.0-1.0, "notes": ""}
Rules:
- Keep the exact connector-pane signature: function name + params from the input terminals.
- Return exactly the output terminals as a tuple, in connector-pane order; match numeric/array types.
- Rename ter_*/Tunnel_*/tmp_* wires to meaningful snake_case names using semantic_bindings.
- Fold nested Case structures and tunnel lists into clean Python (dict lookups, simple arithmetic).
- Only call subVIs listed in "subvi_signatures"; do not invent function or module names.
- Never emit `raise NotImplementedError`, `pass`, or any placeholder stub — if a construct is
  unclear, produce your best faithful lowering and record the uncertainty in "notes".
- Output a complete function with a docstring and any required imports.
```

**核心函数**（返回 3 元组 `(source, meta, lowering)`；失败返回 `None` 并把原因写入可选 `trace`）：
```python
def llm_generate_python(module, subvis, ai_client, *, trace=None) \
        -> tuple[str, dict, LoweringReport] | None:
    """Return (source, meta, lowering) on success; None on any failure (caller falls back)."""
    # 每个失败分支调 _fail(reason) 写入 trace["reason"]（disabled/chat_error/
    # non_dict/empty_source/syntax/rule），供 generate_from_ir 观测命中率（#6）。
    if not ai_client.enabled:
        return _fail(trace, "disabled")
    context = {
        **module_to_dict(module),
        "pseudo_source": (module.pseudo_source or "")[:6000],
        "semantic_bindings": _bindings_for_llm(module),
        "subvi_signatures": _subvi_signatures(subvis),
    }
    user = json.dumps(context, ensure_ascii=False)
    try:
        data = ai_client.chat_json(_SYSTEM, user, max_tokens=8192)
    except Exception:
        return _fail(trace, "chat_error")
    source = str(data.get("source", "")).strip()
    if not source:
        return _fail(trace, "empty_source")
    if not validate_python_source(source, label=module.vi_name).get("syntax_ok"):
        return _fail(trace, "syntax")
    if not validate_conversion_result(source=source, vi_name=module.vi_name).get("result_ok"):
        return _fail(trace, "rule")
    meta = {"confidence": data.get("confidence"), "source": "llm",
            "notes": str(data.get("notes", ""))[:1000]}
    lowering = _scan_llm_lowering(source=source, vi_name=module.vi_name, vi_path=module.vi_path)  # #4
    return source, meta, lowering
```

**辅助函数**：
- `_bindings_for_llm(module)` — 从 `module.semantic_bindings` 提取 `{id, semantic_name, description}` 列表
- `_subvi_signatures(subvis)` — 从 `ConvertedVI` 列表提取 `[{function_name, signature}]`（注：`ConvertedVI` 无结构化 params/returns 字段，只有 `signature` 字符串，原样透传让 LLM 按既有签名约定调用）
- `_scan_llm_lowering(*, source, vi_name, vi_path)` — **#4**：扫描 LLM 产出中的降阶标记（`raise NotImplementedError` / `return NotImplemented` / `# TODO|FIXME|placeholder|not implemented` 注释），构造 `LoweringReport`（无标记→SUCCESS，有标记→DEGRADED）。补词法门禁 `no_honest_stub`（仅匹配 `'UNLOWERED:'`）的盲区；抓不到"看似正确实则语义错误"的产出。

### 改动 2：扩展 `generate_from_ir`（`codegen/__init__.py`）

新增两个 keyword 参数，**默认行为不变（零回归）**：

```python
def generate_from_ir(
    module, subvis, target,
    *,
    use_llm: bool = False,      # 新增
    ai_client=None,             # 新增
) -> tuple[str, str | None, dict | None, LoweringReport | None]:
    optimized = optimize(module)
    llm_trace: dict = {}        # #6：记录 LLM 回退原因
    if use_llm and target == TargetLanguage.PYTHON and ai_client is not None \
            and getattr(ai_client, "enabled", False):
        from ..ai.codegen_adapter import llm_generate_python
        result = llm_generate_python(optimized, subvis, ai_client, trace=llm_trace)
        if result is not None:
            source, meta, lowering = result      # lowering 由 #4 扫描得出
            report = {"lowering_status": lowering.status,
                      "llm": {"outcome": "used", "meta": meta}}
            return source, None, report, lowering
    # 规则路径（兜底/默认）—— 既有逻辑完全不变
    gen = get_generator(target)
    first, second = gen.generate(optimized, subvis)
    report = getattr(gen, "last_quality_report", None)
    lowering = getattr(gen, "last_lowering_report", None)
    if llm_trace.get("reason"):   # #6：回退可观测
        report = {**(report or {}), "llm": {"outcome": "fallback", "reason": llm_trace["reason"]}}
    ...
```

`single_vi.py` 末尾把 `report["llm"]`（outcome/reason/meta）与全量未降阶条目透出到 `result.validation["llm_codegen"]` / `["unlowered"]`，供单 VI 报告与批量统计消费。

### 改动 3：`SingleVIPipeline` 透传 LLM 参数（`pipeline/single_vi.py`）

- `__init__` 已有 `self._ai_client`（line 77），新增 `self._use_llm_codegen` 标志
- 步骤 1.9（line 173）调用改为传 `use_llm` / `ai_client`
- 后续 `validate_conversion_result` / `try_auto_fix` 重试循环**无需改动**（source 已写入，复用既有管线）

### 改动 4：`BatchOrchestrator` 对称透传（`batch/orchestrator.py:441`）

同样加 `use_llm` / `ai_client`（orchestrator 已有 `self.ai_client`，line 162）

### 改动 5：`AiClient.chat` 支持 max_tokens 覆盖（`ai/client.py`）

当前 anthropic 分支硬编码 `max_tokens=4096`（line 142），整文件 Python 可能不够。
**注意：payload 在 `chat()` 里构造，`chat_json()` 只是转发——必须改 `chat()` 的签名与两个分支，
只改 `chat_json` 会被静默忽略。** OpenAI 分支原本不带 `max_tokens`，仅在传入时补上：

```python
def chat(self, system, user, *, max_tokens=None) -> str:
    ...
    "max_tokens": max_tokens or 4096,        # anthropic
    ...
    if max_tokens: payload["max_tokens"] = max_tokens   # openai（原本无此字段）

def chat_json(self, system, user, *, max_tokens=None) -> dict:
    text = self.chat(system, user, max_tokens=max_tokens)
```

`max_tokens=None` 时维持各 provider 默认；`codegen_adapter` 调用时传 `max_tokens=8192`。

### 改动 6：桌面工具开关（`desktop_tools.py:1187`）

当前 `_convert_vi` 硬编码 `use_ai=False`，改为跟随配置：

```python
pipeline = SingleVIPipeline(
    output_dir=output_dir,
    sdk=SDKLibrary(),
    use_ai=None,                 # 跟随 ai_config.json（而非强制关闭）
    use_llm_codegen=True,        # AI 启用时优先用 LLM 生成
)
```

未配 API key → `ai_client.enabled=False` → `llm_generate_python` 返回 None → 自动走规则 codegen。

## 六、安全边界

1. **LLM 从不直接回写 source 文件**：`llm_generate_python` 只返回字符串，由 `single_vi.py:176` 既有 `out_path.write_text` 写入（与规则路径同一个写入点）。
2. **任何 LLM 失败都不致命**：网络/超时/JSON 错/语法不过/词法规则清单不过 → 返回 None → 回退规则 codegen，VI 转换照常完成。回退发生在**源码落盘前**的门禁阶段（词法级）；通过门禁后，单 VI 管线下游带真实 `subvi_checks` 的完整 `validate_conversion_result` 若仍失败，按既有降级流程处理（记 error/warning），**不再回退规则 codegen**——这是有意的：门禁是廉价词法过滤，非语义保证。
3. **`chat_json` 失败已内置容错**（返回 `{}`），codegen_adapter 再加 `try/except` 双保险。
4. **C 路径不受影响**：LLM 分支仅在 `target==PYTHON` 时触发。
5. **默认零回归**：`use_llm=False`（默认）时行为与现状完全一致。
6. **LLM 降阶可探测**（#4）：通过门禁后 `_scan_llm_lowering` 扫描 LLM 产出中的 stub/占位标记，如实填 `LoweringReport`（DEGRADED）并经 `single_vi` 透出到 `validation["unlowered"]`。补词法门禁的盲区——但**抓不到"看似正确实则语义错误"**的产出，后者需运行期/差分验证。
7. **回退全程可观测**（#6）：每次 LLM 尝试的结局经 `trace["reason"]` → `report["llm"]`（`outcome=used|fallback` + `reason`）→ `validation["llm_codegen"]` 透出，单 VI 报告与批量 quality_report 均可统计命中率，截断/语法失败不再静默。

## 七、验证计划

1. **单元测试** `tests/test_llm_codegen_adapter.py`（mock ai_client，不依赖真实 API）：
   - `ai_client.enabled=False` → 返回 None（走规则）
   - `chat_json` 抛异常 → 返回 None（回退）
   - `chat_json` 返回空 source / 非字典 → 返回 None
   - 返回的 source 语法不过 → 返回 None
   - 返回的 source 规则清单不过（含 `ter_*` / `None[`）→ 返回 None
   - 返回干净 source → 返回 (source, meta, lowering)，`lowering.status==SUCCESS`，`max_tokens==8192`
   - **#4**：source 含 `raise NotImplementedError`（无 `UNLOWERED:`）或 `# TODO` 注释 → 通过门禁但 `lowering.status==DEGRADED`
   - **#6**：各失败分支把 `disabled/syntax/rule/empty_source/chat_error` 写入 `trace["reason"]`
2. **集成测试** `tests/test_generate_from_ir_llm.py`：
   - `use_llm=True` + mock client 返回好代码 → 走 LLM 路径，`report["llm"]["outcome"]=="used"`
   - **#4**：mock client 返回 stub → `report["lowering_status"]=="DEGRADED"` 且 `lowering.has_unlowered`
   - `use_llm=True` + mock client 返回坏代码 → 回退规则路径，**#6**：`report["llm"]["outcome"]=="fallback"` + `reason`
   - `use_llm=False`（默认）→ 走规则路径（零回归），report 不带 `llm` 键
   - `target==C` + `use_llm=True` → 仍走规则（C 不走 LLM），report 不带 `llm` 键
3. **手动验证**：配 API key，转 `Trans_AO_Start_Index.vi`，确认输出可读（无 `tmp_*`/`Tunnel_*`）
4. 运行全量 `python -B -m pytest -q`（实测 483 passed / 2 skipped，2 skipped 为环境项 MSVC/Tk）

## 八、影响范围

- **新增**：`lv_trans/ai/codegen_adapter.py`（1 个模块，约 80 行）
- **修改**：`codegen/__init__.py`、`pipeline/single_vi.py`、`batch/orchestrator.py`、`ai/client.py`、`desktop_tools.py`
- **测试**：新增 2 个测试文件
- **风险**：低。`use_llm=False`（默认）时行为与现状完全一致；LLM 路径全程有 fallback

## 九、关键文件索引

| 文件 | 角色 | 关键行号 |
|---|---|---|
| `lv_trans/codegen/__init__.py` | 漏斗接入点 | `generate_from_ir` line 23 |
| `lv_trans/codegen/python_gen.py` | 规则 codegen（兜底） | `_body_lines` line 360 |
| `lv_trans/ai/client.py` | AI 客户端，`chat_json` | line 189（max_tokens 硬编码 line 142） |
| `lv_trans/ai/semantic_adapter.py` | Prompt 范式参照 | `_SYSTEM` line 13 |
| `lv_trans/ai/result_validate.py` | Fallback 范式参照 | line 26 |
| `lv_trans/pipeline/single_vi.py` | 单 VI 路径接入 | 步骤 1.9 line 173 |
| `lv_trans/batch/orchestrator.py` | 批量路径接入 | line 441 |
| `lv_trans/pipeline/validate.py` | 校验函数 | `validate_python_source` line 27、`validate_conversion_result` line 96 |
| `lv_trans/ir/serialize.py` | IR 序列化 | `module_to_dict` line 10 |
| `lv_trans/lowering/report.py` | 干净 report 构造 | `LoweringReport` line 24 |
| `lv_trans/desktop_tools.py` | 桌面开关 | `_convert_vi` line 1176（`use_ai=False` line 1187） |
