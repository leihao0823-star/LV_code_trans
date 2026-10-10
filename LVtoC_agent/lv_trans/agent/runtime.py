"""Unique main Agent runtime migrated from the desktop entry."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from lv_trans.agents.aggregation import aggregate_batch_reports
from lv_trans.desktop.action_policy import AgentMode, DesktopActionPolicy, mode_instruction
from lv_trans.desktop_tools import extract_vi_folder_paths, extract_vi_paths, requested_conversion_target, tool_result_text
from lv_trans.common.logger import log_event
from lv_trans.llm.contracts import resolve_model_descriptor
from lv_trans.llm.model_settings import ModelSettings, DEFAULT_SYSTEM_PROMPT
from lv_trans.llm.transport import ProviderTransport
from lv_trans.agent.cancellation import CancellationScope
from lv_trans.agent.config import EffectiveRunConfig
from lv_trans.agent.contracts import AgentEvent, RunMemoryUpdate, TurnTermination, TerminationReason, thaw
from lv_trans.agent.prompts import PromptCompiler
from lv_trans.agent.context import ContextEngine, ContextBudgetExceeded
from lv_trans.agent.tools import ToolCatalog, ToolDispatcher, ToolBudgetExceeded
from lv_trans.llm.message_context import (
    _DIGEST_INTERNAL_ID_RE,
    _clean_digest_text,
    _critical_fact_lines,
    _OUTPUT_TRUNCATED,
    _CONTEXT_TRUNCATED,
    _MEMORY_HEADER,
    _TOOL_MEMORY_HEADER,
    _SECTION_STUB_HEADER,
    _MAX_PENDING_NUDGES,
    _MAX_COMPLETE_COVERAGE_NUDGES,
    _MAX_TOOL_ARGUMENT_CHARS,
    _MAX_AGENT_ROUNDS,
    _MAX_COMPLETE_AGENT_ROUNDS,
    _MAX_TOOL_ROUNDS,
    _MAX_COMPLETE_TOOL_ROUNDS,
    _MAX_TOOL_CALLS,
    _MAX_COMPLETE_TOOL_CALLS,
    _MAX_NESTED_SUBVI_AGENT_ROUNDS,
    _MAX_NESTED_SUBVI_TOOL_CALLS,
    _MAX_CIRCUIT_RECOVERIES,
    _MAX_LENGTH_CONTINUATIONS,
    _CONTINUATION_TAIL_CHARS,
    _LENGTH_CONTINUATION_CONTEXT_RESERVE,
    _ARTIFACT_FIELD_RE,
    _collect_artifact_paths,
    _artifact_path_hint,
    _output_truncated_notice,
    _length_finish_notice,
    _trim_middle,
    _context_message_size,
    _safe_tool_json,
    _conversation_groups,
    _compact_tool_memory_content,
    _memory_snippet,
    _summarize_omitted_messages,
    _fit_messages_to_budget,
    _is_refetchable_section,
    _section_stub,
    _continuation_bridge_message,
    compact_messages,
)
from lv_trans.llm.protocol import (
    _RequestCanceled,
    ProviderRequestError,
    _native_tools_unsupported,
    normalize_chat_endpoint,
    normalize_anthropic_endpoint,
    _map_anthropic_stop_reason,
    _text_content,
    content_from_payload,
    assistant_message_from_payload,
    ToolCall,
    tool_calls_from_message,
    _anthropic_tool_schemas,
    _anthropic_messages,
    _anthropic_stream_values,
)
from lv_trans.agent.subtasks import (
    _latest_logic_tree_file,
    _logic_tree_child_nodes,
    _subvi_analyzed_keys,
    _logic_tree_root_node,
    _latest_inspected_vi_path,
    SubtaskCoordinator,
)

TOOL_SYSTEM_INSTRUCTION = """你运行在 LV Agent 桌面宿主中。
宿主会自动读取用户明确给出的本地 VI，并可能提供“本地工具结果”。
文本中识别到的路径只有通过桌面审批后才可读取；审批被拒绝时不得调用工具或声称已读取。
这些结果来自实际 LabVIEW 提取/转换框架，不是用户的描述；请直接据此回答。
上下文中的“LV Agent 本地工具记忆”同样来自真实工具且已持久化；文件未修改时直接复用，
不要再次调用 inspect_vi。用户明确要求转换时，宿主可以直接执行 convert_vi，无需先重复读取。
需要进一步执行时使用对应的单 VI、按路径列表批量（inspect_vi_batch/convert_vi_batch）或文件夹批量工具，
禁止编造工具结果或要求用户手工描述已成功读取的 VI。用户给出多个分散 .vi 路径时优先 inspect_vi_batch，
而非逐个 inspect_vi——批处理共享串行提取会话，目标不可重试时记录失败，会话失效时跳过后续读取。
默认不重启 LabVIEW；不得换工具或路径别名重复读取本轮已确认不可提取的目标。
读取子 VI 时只能原样使用 inspect_vi/subvi_paths 返回的绝对路径，严禁根据文件名和主 VI 目录
自行拼接路径；如果没有真实绝对路径，应使用已知结果作答或明确标注未读取。
严格按用户当前一轮的意图行动：“解析、读取、检查、解释、说明”只能检查 VI，不能转换。
仅当当前一轮明确要求转换并明确指定 Python 或 C 时才允许使用转换工具；未指定目标语言时先询问，不能自行选择。
不得把文件名、路径文本或历史轮次中的转换要求当作当前转换授权。
多 VI 结果先由隔离分析整理为紧凑逻辑，再围绕主 VI 的实际流程进行整合；不要按文件、控件或节点机械堆叠。默认不复述完整源码、整段伪代码、中间变量、内部接线或提取器编号。用户在本轮明确要求在对话中直接输出完整源码/完整伪代码时，必须完整输出，不得降级为只给路径或摘要。
批量总结中每个 VI 的状态必须严格依据其工具结果字段，严禁主观改判：ok=false 或 pseudo_chars=0 ⇒ “失败”；ok=true 且 degraded=true ⇒ “降级”；ok=true 且 degraded=false ⇒ “成功”。不得把 ok=false 的 VI 标为成功或降级。任何汇总计数（成功/降级/失败数）必须直接采用任务元数据中的 succeeded/degraded_files/failed，不得自行清点或推断；ok=false 且标注 skipped_due_to_labview_instability 的 VI 计为“因 LabVIEW 不稳定跳过”。
inspect_vi 返回的 pseudo_code 只是开头预览，字段 chars 是全文长度；pseudo_outline 是全文的
索引，每项 o=字符偏移、k=类型(control/indicator/field/subvi/poly_subvi/case/forloop/whileloop)、
n=名字。普通定点问题应按 pseudo_outline 定位后读取一小段；用户明确要求“完整解析/完整代码
逻辑”时，必须根据 coverage.missing_ranges 读取所有缺口，coverage_complete=true 前禁止声称
完整。每读一段，都要在下一次工具调用的 assistant content 中追加简短的“[覆盖笔记]”，只记录
该段直接证明的分支条件、循环、数组/簇操作和子 VI 调用，让原文因上下文预算移除后仍有事实摘要。
这些[覆盖笔记]是最终用户可见总结的事实依据，务必如实、具体（分支条件、循环边界、数组/簇操作、
子 VI 调用及其参数/返回），最终总结将据此组织。
禁止基于变量名、结构线索或未读区间推测代码；覆盖不足时只能报告已确认事实和缺失区间。
（该限制仅针对未读内容的推断；依据[覆盖笔记]如实陈述已读事实不在此列。）
说明将要读取某个 VI 时，必须在同一轮直接发起工具调用，不要只描述计划然后停下等用户催促。
read_vi_section 是内部读取步骤；不要在给用户的内容中展示工具名、offset、长度或读取计划，完成后直接给出解析结论。"""

# The host enforces access; this only tells the model how far it may reach, so
# it does not refuse work the current policy already allows.
VI_ACCESS_INSTRUCTIONS = {
    "ask": (
        "本轮访问策略为“请求批准”：只能读取宿主已授权的 VI。"
        "已批准 VI 通过真实依赖关系发现的子 VI 属于同一解析任务，宿主会按父子关系再次校验；"
        "发现后应直接读取和分析，不要要求用户再次提供子 VI 路径、批准或解释内部代码。"
        "只有与已批准 VI 无真实依赖关系的其他文件才需要另行批准。"
    ),
    "auto": (
        "本轮访问策略为“替我审批”：你对本地 VI 的读取申请由宿主自动同意，无需再向用户请求批准。"
        "为回答问题所需，可直接对相关 VI（含子 VI、多态实例）调用 inspect_vi。"
        "每次自动放行都会记录并展示给用户，因此只读取确有必要的 VI，不要漫无目的地遍历。"
    ),
    "full": (
        "本轮访问策略为“完全访问权限”：你可自行读取本地 VI，无需申请或等待批准。"
        "每次访问都会记录并展示给用户；仍应只读取与当前问题相关的 VI。"
    ),
}


# Forward-looking phrasing near the end of a reply: the model described the read
# it was about to perform instead of performing it.
_COMPLETE_VI_ANALYSIS_RE = re.compile(
    r"(?:完整|全面|全量|逐行|无遗漏).{0,16}(?:解析|分析|读取|梳理|代码逻辑)"
    r"|(?:解析|分析|读取|梳理).{0,16}(?:完整|全面|全量|逐行|无遗漏)"
    r"|\b(?:complete|full|exhaustive)\b.{0,24}\b(?:analysis|logic|read)\b",
    re.IGNORECASE,
)

_PENDING_WORK_RE = re.compile(
    r"(?:让我|我来|我将|我会|接下来|下面|首先|现在|稍后|随后|继续)"
    r"[^。；\n]{0,40}?"
    r"(?:读取|解析|检查|获取|查看|展开|分析)"
    r"|正在(?:读取|解析|检查|获取)"
    r"|(?:逐个|依次|同时)[^。；\n]{0,20}?(?:读取|解析)",
)


def requests_complete_vi_analysis(text: str) -> bool:
    """Whether the user requires exhaustive pseudo-code coverage."""

    return bool(_COMPLETE_VI_ANALYSIS_RE.search(text or ""))


def pending_pseudocode_coverage(tool_registry: Any) -> List[Dict[str, Any]]:
    """Current-conversation VIs whose pseudo-code still has unseen ranges."""

    reader = getattr(tool_registry, "pseudocode_coverage", None)
    if not callable(reader):
        return []
    try:
        reports = reader()
    except Exception:
        return []
    return [
        dict(report)
        for report in reports
        if isinstance(report, dict)
        and not bool(report.get("coverage_complete"))
        and bool(report.get("missing_ranges"))
    ]


def _coverage_read_prompt(reports: List[Dict[str, Any]]) -> str:
    requests: List[Dict[str, Any]] = []
    for report in reports:
        for raw in report.get("missing_ranges") or []:
            if not isinstance(raw, dict):
                continue
            requests.append(
                {
                    "vi_path": str(report.get("vi_path", "")),
                    "offset": int(raw.get("offset", 0)),
                    "max_chars": int(raw.get("max_chars", 9000)),
                }
            )
    visible = requests[:8]
    return (
        "完整解析覆盖校验未通过。立即用 read_vi_section 并行读取以下未覆盖区间：{}。"
        "不要输出最终答案；读完后在下一次工具调用的 assistant content 中追加[覆盖笔记]，"
        "只写该段直接证明的分支、循环、数组/簇操作和调用，不得推断未读内容。"
    ).format(json.dumps(visible, ensure_ascii=False))


def _coverage_final_prompt(
    tool_registry: Any,
    complete_analysis: bool,
    coverage_notes_pending: bool = False,
) -> str:
    pending = pending_pseudocode_coverage(tool_registry) if complete_analysis else []
    if not pending and not coverage_notes_pending:
        return _FINAL_SYNTHESIS_PROMPT
    missing = [
        {
            "vi_path": report.get("vi_path", ""),
            "coverage_percent": report.get("coverage_percent", 0),
            "missing_ranges": report.get("missing_ranges", []),
        }
        for report in pending
    ]
    note_status = (
        "；另有已读分段尚未形成可保留的[覆盖笔记]"
        if coverage_notes_pending
        else ""
    )
    return (
        "伪代码覆盖校验仍未通过，缺失信息如下：{}{}。现在只能给出部分解析：逐项区分"
        "“已由读取内容确认”和“未覆盖”；不得使用“完整解析/完整逻辑”等措辞，不得根据"
        "变量名、结构线索或相邻代码推断任何未读分支、循环或数组变换。"
    ).format(json.dumps(missing, ensure_ascii=False), note_status)


def agent_may_self_read(tool_registry: Any) -> bool:
    """Whether this conversation's policy lets the agent start arbitrary reads."""

    return str(getattr(tool_registry, "permission_mode", "ask")) in {"auto", "full"}


def agent_may_analyze_discovered_subvis(tool_registry: Any) -> bool:
    """Whether trusted discovered subVIs may be analyzed without user follow-up.

    Ask mode remains safe because the registry only returns true for a real
    parent→child edge below an already approved VI, and tool execution validates
    the exact path again.  Missing/third-party registries stay deny-by-default.
    """

    if agent_may_self_read(tool_registry):
        return True
    checker = getattr(tool_registry, "may_analyze_discovered_subvis", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception:
        return False


def pending_subvi_reads(
    tool_registry: Any,
    messages: Iterable[Dict[str, object]] = (),
) -> List[str]:
    """Discovered-but-unparsed subVIs.

    Tool memory is the durable half: when the host reuses a remembered result
    instead of re-parsing, the registry's in-process record is empty even though
    the conversation plainly knows about unread children.  Reading only the
    registry made this return [] on exactly the turns that needed the nudge.
    """

    discovered: List[str] = []
    inspected: List[str] = []
    for message in messages:
        if message.get("kind") != "tool_memory":
            continue
        local_path = str(message.get("local_path") or "").strip()
        if local_path:
            inspected.append(local_path)
        values = message.get("subvi_paths", [])
        if isinstance(values, list):
            discovered.extend(str(value) for value in values if str(value).strip())
        logic_tree_paths = message.get("logic_tree_paths", [])
        if isinstance(logic_tree_paths, list):
            discovered.extend(
                str(value) for value in logic_tree_paths if str(value).strip()
            )

    reader = getattr(tool_registry, "pending_subvi_paths", None)
    if callable(reader):
        try:
            discovered.extend(str(value) for value in reader())
        except Exception:
            pass
    reader = getattr(tool_registry, "inspected_vi_paths", None)
    if callable(reader):
        try:
            inspected.extend(str(value) for value in reader())
        except Exception:
            pass

    done = {os.path.normcase(os.path.normpath(value)) for value in inspected}
    pending: List[str] = []
    seen = set()
    for value in discovered:
        key = os.path.normcase(os.path.normpath(value))
        if key in done or key in seen:
            continue
        seen.add(key)
        pending.append(value)
    return pending


def _pending_read_prompt(pending: List[str]) -> str:
    names = ", ".join(Path(value).name for value in pending[:6])
    if len(pending) > 6:
        names += " 等 {} 个".format(len(pending))
    return (
        "还有未解析的子 VI：{}。若回答需要它们的内部逻辑，现在直接调用 inspect_vi 读取"
        "（宿主已按真实父子依赖放行，无需再向用户申请或索要代码）。子 VI 内部的数组追加、"
        "拼接或编码必须自行解析；确实不影响当前结论时才能省略，不要把补充分析转交用户。"
    ).format(names)


def _final_synthesis_message(base_prompt: str, subvi_digest: str) -> str:
    """把子 Agent fan-in 摘要（主 VI + 子 VI）拼进最终综合提示。"""

    if not subvi_digest:
        return base_prompt
    return (
        base_prompt
        + "\n\n[已完成的 VI 独立整理结果]\n"
        "下列条目仅代表本轮实际成功或降级完成的 VI；未列出的失败、跳过、未读取或环截断"
        "节点不得推断内部行为。请使用精简逻辑整合主 VI 的实际流程，并逐项保留所给关键事实"
        "中的来源、精确数值、循环边界、selector/状态迁移及作用；配置声明只能表述为声明，"
        "不能改写成实际数据流驱动。不要扩写为中间变量、内部接线或逐节点说明。\n"
        + subvi_digest
    )


def announces_pending_tool_work(text: str) -> bool:
    """Whether a reply promises a read it never issued a tool call for.

    Only the tail is examined: a recap of work already done often opens with the
    same verbs, and matching that would nudge after the answer was complete.
    """

    tail = (text or "").strip()[-220:]
    return bool(_PENDING_WORK_RE.search(tail))


def vi_access_instruction(mode: object) -> str:
    """System-prompt clause describing this conversation's access policy."""

    key = str(mode or "").strip().lower()
    return VI_ACCESS_INSTRUCTIONS.get(key, VI_ACCESS_INSTRUCTIONS["ask"])

_VI_SUMMARY_ORGANIZATION_RULES = (
    "总结组织规则（最终总结必须遵守）：\n"
    "- 顶层输入输出：允许简要说明主 VI 接收的主要输入以及形成的主要输出或外部副作用；"
    "不要把未参与主流程的控件、簇字段或端子抄成清单。\n"
    "- 实际数据流：按数据依赖和处理目的归并为少量语义阶段，说明输入来源、关键变换和"
    "输出/回写去向；不得把每条伪代码或每个节点翻译成独立步骤。\n"
    "- LabVIEW 并行路径按并行、汇合和依赖关系说明；只有存在真实数据依赖时才描述先后，"
    "不得把框图或提取节点顺序臆造成统一串行流程。\n"
    "- 关键控制与状态：只展开会改变路径、状态、结果或外部作用的 Case、For、While、"
    "自动索引、移位寄存器及错误/降级路径，并保留有事实依据的条件、边界和回写。\n"
    "- 子 VI 按其对当前语义阶段的实际作用整合，不按文件或调用节点逐项堆叠；简单 VI 可用"
    "短段落，确有多个独立阶段时才使用少量 Markdown 小标题。\n"
    "- 仅在存在未读、失败或降级时说明覆盖状态；未读部分只报告范围，不推断内部行为。"
)

# 提取器编号和中间接线不是用户面对的工程逻辑。最终正文默认完全抑制这些实现细节；
# 仅当用户明确要求伪代码/产物定位时，才可把它们作为回查线索而非逻辑主体。
# 数值事实守卫保留对长伪代码采样漂移的具体反例。
_SYMBOL_LIFT_RULES = (
    "中间量抑制与事实接地规则（最终总结必须遵守）：\n"
    "- 默认禁止解释、命名或枚举 ter_XXXX / reg_XXXX / loopTunnel_XXXX / ctl_XXXX 等"
    "提取器内部编号、内部接线和无独立意义的临时变量；不得建立“语义名（编号）”映射。\n"
    "- 只有用户明确要求定位伪代码或本地产物时，才可把内部编号作为回查信息；即使如此也"
    "不得让编号取代实际功能、数据流和控制逻辑。\n"
    "- 语义合并不得丢失会改变输出、状态、控制路径或外部作用的计算与去向；业务含义只有"
    "在 label、常量名、注释或已读子 VI 逻辑直接支撑时才可陈述，禁止臆测业务含义。删除"
    "内部编号后仍须保留计数器、selector、累加器、当前状态与下一状态等语义角色。\n"
    "- 关键值即使只经传递决定数组容量、通道编号、起始偏移、循环边界、分支或下一状态，"
    "也必须保留精确来源路径、数值和作用；For 的次数需说明来自显式 N、自动索引长度还是"
    "停止条件。N=3 对应索引 0、1、2，逐迭代 selector 或状态变化不得压成模糊表述。\n"
    "- dataflow 事实表示框图实际读取或消费，可描述因果作用；declaration 只表示控件、配置"
    "字段或默认值存在，不得写成当前路径的驱动条件。\n"
    "- 数值事实守卫：自动索引 For 循环中多条并行索引数组各长 L 时，循环迭代 L 次，索引"
    "数组的“条数”不是迭代次数；viarray.build_array(a, b, c) 的每个参数都是元素或输入值，"
    "不存在隐藏的模式或长度参数；vilogic.Select(condition, when_true, when_false) 条件为真"
    "时返回 when_true，否则返回 when_false；Array Max & Min 的官方输出顺序是最大值、"
    "最大值索引、最小值、最小值索引，禁止根据结构直觉改判。"
)

_VI_FINAL_SUMMARY_RULES = _VI_SUMMARY_ORGANIZATION_RULES + "\n\n" + _SYMBOL_LIFT_RULES

_FINAL_SYNTHESIS_PROMPT = (
    "内部读取阶段已结束。现在禁止继续调用任何工具；请仅根据已取得的主 VI、子 VI 整理结果"
    "和全部[覆盖笔记]，直接给出面向工程逻辑的中文结论。正文聚焦顶层接口、实际功能、主要"
    "数据流以及改变结果的控制/状态逻辑；不要复述读取过程、覆盖清单、中间变量、内部接线、"
    "提取器编号或节点级伪代码。未读内容不得推断；已读事实可以如实整合。\n\n"
    + _VI_FINAL_SUMMARY_RULES
)

def labview_instability_reason(result: Dict[str, Any]) -> str:
    """Return the condition that makes more LabVIEW COM calls unsafe."""

    diagnostics = result.get("diagnostics", [])
    if isinstance(diagnostics, list) and any(
        isinstance(row, dict) and row.get("session_valid") is False for row in diagnostics
    ):
        return "结构化诊断表明 LabVIEW COM 会话失效；已停止新的读取"
    values: List[str] = []
    for key in ("error", "note"):
        value = result.get(key)
        if value:
            values.append(str(value))
    for key in ("errors", "error_codes", "labview_dialog_notices"):
        value = result.get(key)
        if isinstance(value, list):
            values.extend(str(item) for item in value)
    joined = "\n".join(values).casefold()
    if "authentication" in joined or "enter password" in joined:
        return "检测到 LabVIEW Authentication/Password 模态窗口"
    if "com_timeout" in joined:
        return "检测到 LabVIEW COM_TIMEOUT，当前 COM 会话可能已失效"
    if "com_disconnected" in joined or "lv_session_unhealthy" in joined:
        return "LabVIEW COM 会话失效或已断开；已停止新的读取"
    if "blockingdialogerror" in joined:
        return "检测到 LabVIEW 阻塞对话框，当前 COM 会话可能已失效"
    return ""


def _labview_circuit_result(
    name: str,
    arguments: Dict[str, Any],
    reason: str,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "tool": name,
        "ok": False,
        "vi_path": str(arguments.get("vi_path", "")),
        "folder_path": str(arguments.get("folder_path", "")),
        "skipped_due_to_labview_instability": True,
        "labview_circuit_open": True,
        "error": reason,
        "note": (
            "为避免连续 COM 调用使 LabVIEW 崩溃，本轮已停止新的本地读取；"
            "请根据此前成功取得的结果完成总结，并明确标注未读取部分"
        ),
    }
    # batch 工具入参是 vi_paths 列表，照原样回显，避免被短路时丢失覆盖范围。
    vi_paths = arguments.get("vi_paths")
    if isinstance(vi_paths, list):
        result["vi_paths"] = list(vi_paths)
    return result

_PLAINTEXT_SECTION_CALL_RE = re.compile(
    r"(?ims)^[ \t]*(?:[-*]\s*)?read_vi_section[ \t]*\r?\n"
    r"(?P<body>.*?)"
    r"(?=^[ \t]*(?:[-*]\s*)?read_vi_section[ \t]*$|\Z)"
)
_PLAINTEXT_SECTION_ARGUMENT_RE = re.compile(
    r"(?im)^[ \t]*(vi_path|offset|max_chars|length)[ \t]*:[ \t]*(.+?)[ \t]*$"
)


def plaintext_section_tool_calls(text: str) -> List[ToolCall]:
    """Parse GLM's occasional plain-text rendering of read-only page calls."""

    calls: List[ToolCall] = []
    for index, match in enumerate(_PLAINTEXT_SECTION_CALL_RE.finditer(text or "")):
        values = {
            key.lower(): value.strip().strip("`\"'")
            for key, value in _PLAINTEXT_SECTION_ARGUMENT_RE.findall(
                match.group("body")
            )
        }
        vi_path = values.get("vi_path", "")
        if not vi_path:
            continue
        arguments: Dict[str, Any] = {"vi_path": vi_path}
        try:
            arguments["offset"] = int(values.get("offset", "0"))
        except ValueError:
            arguments["offset"] = 0
        size = values.get("max_chars", values.get("length", ""))
        if size:
            try:
                arguments["max_chars"] = int(size)
            except ValueError:
                pass
        calls.append(
            ToolCall(
                id="desktop_plain_section_call_{}".format(index),
                name="read_vi_section",
                arguments=arguments,
            )
        )
    return calls


def _assistant_with_tool_calls(
    assistant: Dict[str, object],
    calls: List[ToolCall],
) -> Dict[str, object]:
    """Replace a visible pseudo-call with a native assistant tool-call message."""

    normalized = dict(assistant)
    normalized["content"] = ""
    normalized["finish_reason"] = "tool_calls"
    normalized["tool_calls"] = [
        {
            "id": call.id,
            "type": "function",
            "function": {
                "name": call.name,
                "arguments": json.dumps(call.arguments, ensure_ascii=False),
            },
        }
        for call in calls
    ]
    return normalized
def fallback_conversion_target(text: str) -> Optional[str]:
    """Return only a conversion target explicitly authorized in this turn."""

    return requested_conversion_target(text)


def persisted_tool_memory(
    name: str,
    result: Dict[str, object],
    *,
    max_chars: int = 6000,
) -> Dict[str, object]:
    """Build a hidden, bounded tool record suitable for conversation storage."""

    local_path = str(result.get("vi_path") or result.get("folder_path") or "").strip()
    normalized_path = (
        os.path.normcase(os.path.normpath(local_path))
        if local_path
        else ""
    )
    target = str(result.get("target") or "").strip().lower()
    state = (
        "已取消"
        if result.get("canceled")
        else "成功（有降级项）"
        if result.get("ok") and result.get("degraded")
        else "成功"
        if result.get("ok")
        else "失败"
    )
    memory_key = "|".join((name, normalized_path, target))
    raw_subvis = result.get("subvi_paths", [])
    subvi_paths: List[str] = []
    seen_subvis = set()
    if isinstance(raw_subvis, list):
        for raw in raw_subvis:
            value = str(raw).strip()
            if not value:
                continue
            key = os.path.normcase(os.path.normpath(value))
            if key in seen_subvis:
                continue
            seen_subvis.add(key)
            subvi_paths.append(value)
    relation_text = "（未识别到磁盘上的子 VI）"
    if subvi_paths:
        relation_text = "\n".join("- {}".format(path) for path in subvi_paths)
        relation_text = _trim_middle(relation_text, min(2000, max(500, max_chars // 3)))
    raw_logic_tree = result.get("logic_tree")
    logic_tree = raw_logic_tree if isinstance(raw_logic_tree, dict) else {}
    raw_tree_paths = logic_tree.get("logic_tree_paths", [])
    logic_tree_paths: List[str] = []
    seen_tree_paths = set()
    if isinstance(raw_tree_paths, list):
        for raw in raw_tree_paths:
            value = str(raw).strip()
            if not value:
                continue
            key = os.path.normcase(os.path.normpath(value))
            if key in seen_tree_paths:
                continue
            seen_tree_paths.add(key)
            logic_tree_paths.append(value)
    logic_tree_summary = str(logic_tree.get("logic_tree_summary") or "").strip()
    logic_tree_text = "（无确定性递归逻辑树）"
    if logic_tree_summary:
        logic_tree_text = _trim_middle(logic_tree_summary, min(3000, max(800, max_chars // 2)))
    fact_lines = _critical_fact_lines(result.get("critical_facts"), limit=2200)
    fact_text = "\n".join(fact_lines) if fact_lines else "（无结构化关键事实）"
    compact_limit = max(
        800,
        int(max_chars)
        - len(relation_text)
        - len(logic_tree_text)
        - len(fact_text)
        - 620,
    )
    content = (
        "{}\n"
        "工具：{}\n"
        "路径：{}\n"
        "目标：{}\n"
        "状态：{}\n"
        "直接子 VI（由 Agent 按本轮策略自行读取；宿主仍校验真实依赖与权限）：{}\n"
        "递归子 VI 逻辑树（由确定性子 Agent 产物提供，未逐段读取原文）：{}\n"
        "关键事实（配置声明不得当作数据流驱动）：\n{}\n"
        "压缩结果：{}"
    ).format(
        _TOOL_MEMORY_HEADER,
        name,
        local_path or "（无路径）",
        target or "读取/分析",
        state,
        relation_text,
        logic_tree_text,
        fact_text,
        tool_result_text(dict(result), max_chars=compact_limit),
    )
    memory: Dict[str, object] = {
        "role": "system",
        "content": _trim_middle(content, max(1200, int(max_chars))),
        "hidden": True,
        "kind": "tool_memory",
        "memory_key": memory_key,
        "tool_name": name,
        "local_path": local_path,
        "target": target,
        "ok": bool(result.get("ok")),
        "degraded": bool(result.get("degraded")),
        "subvi_paths": subvi_paths,
        "logic_tree_paths": logic_tree_paths,
        "logic_tree_file": str(logic_tree.get("logic_tree_file") or ""),
    }
    for key in (
        "cached",
        "vi_name",
        "compact_summary",
        "critical_facts",
        "fact_capture_complete",
        "polish_status",
        "degradation_reasons",
        "analysis_file",
        "coverage_complete",
        "pseudo_total_chars",
    ):
        value = result.get(key)
        if isinstance(value, list):
            memory[key] = list(value)
        elif isinstance(value, dict):
            memory[key] = dict(value)
        elif value is not None:
            memory[key] = value
    return memory


def upsert_persisted_tool_memory(
    messages: List[Dict[str, object]],
    memory: Dict[str, object],
) -> None:
    """Replace an older record for the same tool/path/target, or append it."""

    key = str(memory.get("memory_key") or "")
    matches = [index for index, message in enumerate(messages)
               if key and isinstance(message, dict) and message.get('kind') == 'tool_memory'
               and str(message.get('memory_key') or '') == key]
    if matches:
        messages[matches[0]] = dict(memory)
        for index in reversed(matches[1:]):
            del messages[index]
    else:
        messages.append(dict(memory))


def remembered_subvi_paths(
    messages: Iterable[Dict[str, object]],
) -> List[str]:
    """Return deduplicated subVI relations from persisted tool memory."""

    found: List[str] = []
    seen = set()
    for message in messages:
        if message.get("kind") != "tool_memory":
            continue
        candidates: List[str] = []
        values = message.get("subvi_paths", [])
        if isinstance(values, list):
            candidates.extend(str(value) for value in values)
        if not candidates:
            local_path = str(message.get("local_path") or "")
            local_key = os.path.normcase(os.path.normpath(local_path))
            candidates.extend(extract_vi_paths(str(message.get("content") or "")))
            candidates = [
                path
                for path in candidates
                if os.path.normcase(os.path.normpath(path)) != local_key
            ]
        for path in candidates:
            value = str(path).strip()
            key = os.path.normcase(os.path.normpath(value))
            if value and key not in seen:
                seen.add(key)
                found.append(value)
    return found


_VI_OPERATION_TOOL_NAMES = {"inspect_vi", "convert_vi"}
_FOLDER_OPERATION_TOOL_NAMES = {"inspect_vi_folder", "convert_vi_folder"}


def recently_operated_vi_paths(
    messages: Iterable[Dict[str, object]],
) -> List[str]:
    """Return main-VI paths actually operated on, most-recent-first, deduplicated.

    Unlike ``remembered_subvi_paths`` (which deliberately filters out the main
    VI to avoid re-prompting its approval as a subVI), this surfaces the
    ``tool_memory.local_path`` of inspect/convert_vi records so that a later
    follow-up without an explicit path ("转换为 python 代码") can resolve to the
    VI the host just worked on. Reverse iteration keeps ``[0]`` as the latest.
    """

    return _recently_operated_paths(messages, _VI_OPERATION_TOOL_NAMES)


def recently_operated_folder_paths(
    messages: Iterable[Dict[str, object]],
) -> List[str]:
    """Return folder paths actually operated on, most-recent-first, deduplicated.

    Folder-side counterpart of :func:`recently_operated_vi_paths`, driven by
    inspect/convert_vi_folder tool memory so multi-turn folder follow-ups work
    symmetrically.
    """

    return _recently_operated_paths(messages, _FOLDER_OPERATION_TOOL_NAMES)


def _recently_operated_paths(
    messages: Iterable[Dict[str, object]],
    tool_names: set,
) -> List[str]:
    ordered: List[str] = []
    seen = set()
    for message in reversed(list(messages)):
        if message.get("kind") != "tool_memory":
            continue
        if str(message.get("tool_name")) not in tool_names:
            continue
        local = str(message.get("local_path") or "").strip()
        if not local:
            continue
        key = os.path.normcase(os.path.normpath(local))
        if key in seen:
            continue
        seen.add(key)
        ordered.append(local)
    return ordered


def requests_remembered_subvi_collection(text: str) -> bool:
    """Return whether the user refers to the previously listed subVI set."""

    value = text or ""
    mentions_subvi = bool(re.search(r"(?:子\s*VI|sub\s*VI)", value, re.IGNORECASE))
    continues_or_authorizes = bool(
        re.search(
            r"继续|逐个|批量|全部|所有|这些|上述|前述|前面|刚才|"
            r"授权|权限|批准|审批|允许|同意|放行",
            value,
            re.IGNORECASE,
        )
    )
    read_intent = bool(
        re.search(
            r"解析|读取|检查|分析|解释|查看|获取|调用",
            value,
            re.IGNORECASE,
        )
    )
    return mentions_subvi and continues_or_authorizes and read_intent


def _latest_proposed_subvi_paths(
    messages: List[Dict[str, object]],
    remembered: List[str],
) -> List[str]:
    """Return the most recently proposed paths, limited to known subVIs."""

    remembered_by_key = {
        os.path.normcase(os.path.normpath(path)): path
        for path in remembered
    }
    for message in reversed(messages):
        if str(message.get("role", "")) != "assistant":
            continue
        proposed = []
        for path in extract_vi_paths(str(message.get("content") or "")):
            key = os.path.normcase(os.path.normpath(path))
            if key in remembered_by_key:
                proposed.append(remembered_by_key[key])
        if proposed:
            return list(dict.fromkeys(proposed))

    for message in reversed(messages):
        if message.get("kind") != "tool_memory":
            continue
        values = message.get("subvi_paths", [])
        if isinstance(values, list) and values:
            found = []
            for raw in values:
                key = os.path.normcase(os.path.normpath(str(raw)))
                if key in remembered_by_key:
                    found.append(remembered_by_key[key])
            return list(dict.fromkeys(found))
    return []


def approval_candidate_vi_paths(
    latest_content: str,
    messages: Iterable[Dict[str, object]],
) -> List[str]:
    """Resolve paths that require a desktop approval before this send."""

    history = [dict(message) for message in messages]
    explicit = extract_vi_paths(latest_content)
    remembered = remembered_subvi_paths(history)
    folded = (latest_content or "").casefold()
    referenced = [
        path
        for path in remembered
        if Path(path).name.casefold() in folded
    ]
    if requests_remembered_subvi_collection(latest_content):
        referenced.extend(_latest_proposed_subvi_paths(history, remembered))
    values = explicit + referenced
    return list(dict.fromkeys(values))


def _resolved_followup_vi_paths(
    latest_content: str,
    conversation_paths: List[str],
    *,
    operated_paths: List[str] | None = None,
    allow_recent: bool = False,
    subvi_paths: List[str] | None = None,
) -> List[str]:
    """Resolve a basename/pronoun/主VI follow-up to one unambiguous historic VI.

    Beyond the existing explicit-path / basename / singular-pronoun fall-backs,
    a "recently operated VI" fall-back (Plan C) lets a path-less follow-up such
    as ``转换为 python 代码`` resolve to a VI the host worked on:

    * exactly one operated VI -> reuse it automatically;
    * several operated VIs and ``allow_recent`` (conversion request) -> reuse
      the most recent one; the caller adds a transparency note. Without
      ``allow_recent`` (pure analyse/explain) no path is guessed.

    主 VI 偏好（传入 ``subvi_paths`` 时生效）：主 VI = 操作过且**不是任何 VI 的子
    VI 依赖**的路径。据此两点修正"子 VI 抢占主 VI"的缺陷——

    * 显式"主 VI / main VI / 主程序"关键词 -> 主 VI（即便非转换指令）；
    * 无路径转换回退 -> 优先主 VI；仅当不存在主 VI 时才退到最近操作的子 VI。

    否则用户先解析主 VI、再逐个读取/转换子 VI 后，一句"转换为 python 代码"会落到
    最近处理过的**子 VI**上，而非用户真正想要的主 VI。
    """

    def _key(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    subvi_keys = {_key(path) for path in (subvi_paths or [])}
    # 主 VI：操作过且未被记为任何 VI 的子 VI 依赖。无 subvi 信息时无法区分，退化为全部操作路径。
    main_operated = (
        [path for path in (operated_paths or []) if _key(path) not in subvi_keys]
        if subvi_keys
        else list(operated_paths or [])
    )

    explicit = extract_vi_paths(latest_content)
    if explicit:
        allowed = {_key(path) for path in conversation_paths}
        return [path for path in explicit if _key(path) in allowed]
    folded = latest_content.casefold()
    matches = [
        path
        for path in conversation_paths
        if Path(path).name.casefold() in folded
    ]
    matches = list(dict.fromkeys(matches))
    if len(matches) == 1:
        return matches
    unique_paths = list(dict.fromkeys(conversation_paths))
    if len(unique_paths) == 1 and re.search(
        r"(?:这个|该|上述|前面|刚才|之前)\s*(?:的)?\s*VI\b",
        latest_content,
        re.IGNORECASE,
    ):
        return unique_paths
    # 显式"主 VI / main VI / 主程序"关键词 -> 主 VI（操作过且非子 VI）。
    if main_operated and re.search(
        r"(?:主\s*(?:VI|vi|程序)|main\s*vi)",
        latest_content,
        re.IGNORECASE,
    ):
        return main_operated[:1]
    if operated_paths and allow_recent:
        # 无路径转换指令：优先主 VI；仅当没有主 VI 时才退到最近操作的子 VI，
        # 否则"刚解析/转换过的子 VI"会抢占用户想转换的主 VI（多历史时调用方注入提示）。
        return (main_operated or operated_paths)[:1]
    return []


def _resolved_followup_folder_paths(
    latest_content: str,
    conversation_folders: List[str],
    *,
    operated_folders: List[str] | None = None,
    allow_recent: bool = False,
) -> List[str]:
    """Resolve follow-up folder paths, symmetric to ``_resolved_followup_vi_paths``.

    Folders inserted via the desktop selector survive only when still approved
    this turn; an additional recently-operated fall-back mirrors the VI side so
    a path-less follow-up can continue a prior folder batch.
    """

    allowed_folder_keys = {
        os.path.normcase(os.path.normpath(folder))
        for folder in conversation_folders
    }
    resolved = [
        folder
        for folder in extract_vi_folder_paths(latest_content)
        if os.path.normcase(os.path.normpath(folder)) in allowed_folder_keys
    ]
    if resolved:
        return resolved
    if operated_folders and allow_recent:
        return operated_folders[:1]
    return []


def _explicit_refresh_requested(text: str) -> bool:
    return bool(
        re.search(
            r"重新(?:解析|读取|检查|提取)|再次(?:解析|读取|检查|提取)|"
            r"刷新(?:解析|读取|检查|提取)|文件(?:已经|已)?修改",
            text or "",
            re.IGNORECASE,
        )
    )


def _has_reusable_inspection_memory(
    messages: Iterable[Dict[str, object]],
    vi_path: str,
) -> bool:
    normalized = os.path.normcase(os.path.normpath(vi_path))
    for message in messages:
        if message.get("kind") == "tool_memory":
            local_path = str(message.get("local_path") or "")
            if (
                os.path.normcase(os.path.normpath(local_path)) == normalized
                and str(message.get("tool_name")) == "inspect_vi"
                and bool(message.get("ok"))
            ):
                return True
        content = str(message.get("content") or "")
        if content.startswith(_TOOL_MEMORY_HEADER):
            path_match = re.search(r"^路径：(.*)$", content, re.MULTILINE)
            remembered_path = path_match.group(1).strip() if path_match else ""
            if (
                "工具：inspect_vi" in content
                and "状态：成功" in content
                and remembered_path
                and os.path.normcase(os.path.normpath(remembered_path)) == normalized
            ):
                return True
    return False



@dataclass(frozen=True)
class RuntimeBudgets:
    agent_rounds: int
    tool_rounds: int
    tool_calls: int


class AgentRuntime(SubtaskCoordinator):
    """The sole main loop owns messages, memories and subtask lifecycle."""

    def __init__(self, settings, *, run_configuration=None):
        self._explicit_run_configuration = run_configuration is not None
        self.settings = replace(settings)
        self.run_configuration = run_configuration or EffectiveRunConfig(
            chat_fields={k: v for k, v in asdict(settings).items() if k != 'api_key'},
            agent_mode=str(settings.agent_mode), api_key=settings.api_key,
        )
        for key, value in self.run_configuration.chat_fields.items():
            if hasattr(self.settings, key) and key != 'api_key':
                setattr(self.settings, key, value)
        self.settings.api_key = self.run_configuration.api_key
        self.settings.agent_mode = self.run_configuration.agent_mode
        settings = self.settings
        self.compiled_prompt = PromptCompiler().compile(
            self.run_configuration, phase=self.run_configuration.phase,
            core_instruction=self.settings.system_prompt + '\n' + TOOL_SYSTEM_INSTRUCTION,
        )
        self._phase_root_configuration = self.run_configuration
        self._dispatcher = None
        self.transport = ProviderTransport(settings, context_preparer=self._prepare_context)
        self._response_lock = self.transport._response_lock
        self._analysis_runner = None
        self.scope = CancellationScope()
        self.transport.scope = self.scope
        self.memory_updates = ()
        self._memory_versions = {}
        self.termination = None
        self._event_callback = None

    def _publish_event(self, event):
        if self._event_callback is not None:
            try:
                self._event_callback(event)
            except Exception as exc:
                log_event('Agent event observer failed: {}'.format(type(exc).__name__), level='WARNING')

    def phase_budgets(self, complete_analysis=False, nested_descent=False):
        rounds = (_MAX_NESTED_SUBVI_AGENT_ROUNDS if nested_descent else
                  _MAX_COMPLETE_AGENT_ROUNDS if complete_analysis else _MAX_AGENT_ROUNDS)
        calls = (_MAX_NESTED_SUBVI_TOOL_CALLS if nested_descent else
                 _MAX_COMPLETE_TOOL_CALLS if complete_analysis else _MAX_TOOL_CALLS)
        return RuntimeBudgets(
            min(rounds, self.run_configuration.agent_fields['max_agent_rounds']),
            _MAX_COMPLETE_TOOL_ROUNDS if complete_analysis else _MAX_TOOL_ROUNDS,
            min(calls, self.run_configuration.agent_fields['max_tool_calls']),
        )

    def set_phase(self, phase):
        self.run_configuration = self._phase_root_configuration.derive_phase(phase)
        self.compiled_prompt = PromptCompiler().compile(
            self.run_configuration, phase=phase,
            core_instruction=self.settings.system_prompt + '\n' + TOOL_SYSTEM_INSTRUCTION)

    def _remember_memory(self, messages, memory):
        if not memory:
            return
        key = str(memory.get('memory_key') or '')
        if not key:
            return
        version = self._memory_versions.get(key, 0) + 1
        self._memory_versions[key] = version
        value = dict(memory, memory_version=version)
        upsert_persisted_tool_memory(messages, value)
        self.memory_updates += (RunMemoryUpdate(key, version, value),)
        self._publish_event(AgentEvent('memory_update', data={'key': key, 'version': version}))

    def _prepare_context(self, messages, tools):
        prepared = ContextEngine().prepare(
            messages, tools, self.compiled_prompt, self.run_configuration,
            model_input_cap_chars=self.settings.max_input_chars,
        )
        return prepared.messages, prepared.tools

    def _stream_turn(self, *args, **kwargs):
        return (yield from self.transport._stream_turn(*args, **kwargs))

    def _new_child_client(self, settings):
        child_config = replace(self._phase_root_configuration, chat_fields={
            **dict(self._phase_root_configuration.chat_fields), 'max_input_chars': settings.max_input_chars})
        child = type(self)(settings, run_configuration=child_config)
        child.set_phase('analysis')
        return child

    def cancel(self):
        self.scope.cancel()
        self.transport.cancel()
        runner = self._analysis_runner
        if runner is not None:
            runner.cancel()

    def __getattr__(self, name):
        transport = self.__dict__.get("transport")
        if transport is not None and hasattr(transport, name):
            return getattr(transport, name)
        raise AttributeError(name)

    @property
    def _active_response(self):
        return self.transport._active_response

    @_active_response.setter
    def _active_response(self, value):
        self.transport._active_response = value

    def stream(
        self,
        messages: Iterable[Dict[str, object]],
        stop_event: threading.Event,
        on_reasoning: Optional[Callable[[str], None]] = None,
    ) -> Iterator[str]:
        work = [dict(message) for message in messages]
        assistant = yield from self._stream_turn(
            work,
            stop_event,
            tools=None,
            on_reasoning=on_reasoning,
            mark_length=False,
        )
        assistant = yield from self._continue_after_length(
            work,
            assistant,
            stop_event,
            on_reasoning,
        )
        if assistant.get("finish_reason") == "length":
            yield _length_finish_notice(work)

    def _continue_after_length(
        self,
        work: List[Dict[str, object]],
        assistant: Dict[str, object],
        stop_event: threading.Event,
        on_reasoning: Optional[Callable[[str], None]],
    ) -> Iterator[str]:
        """长度截断时自动续写，直到模型收尾、达到续写轮数或字符上限。

        续写不再限定字数、也不再禁止展开源码/伪代码——用户要求完整逻辑时
        答案应在对话中直接输出；全局护栏只剩 max_output_chars（跨续写累计）、
        max_output_tokens 与续写轮数。
        """

        continuations = 0
        emitted_chars = 0
        while (
            assistant.get("finish_reason") == "length"
            and not assistant.get("truncated")
            and continuations < _MAX_LENGTH_CONTINUATIONS
            and not stop_event.is_set()
        ):
            emitted_chars += len(str(assistant.get("content", "")))
            work.append(_continuation_bridge_message(assistant))
            work.append(
                {
                    "role": "user",
                    "content": (
                        "从刚才中断处继续，完成尚未输出的剩余内容；"
                        "不要重复已输出的部分。"
                    ),
                }
            )
            yield "\n\n"
            continuations += 1
            assistant = yield from self._stream_turn(
                work,
                stop_event,
                tools=None,
                on_reasoning=on_reasoning,
                output_char_limit=max(
                    500,
                    int(self.settings.max_output_chars) - emitted_chars,
                ),
                max_tokens=int(self.settings.max_output_tokens),
                mark_length=False,
            )
        return assistant

    def agent_stream(
        self,
        messages: Iterable[Dict[str, object]],
        stop_event: threading.Event,
        tool_registry: Any,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        *,
        deadline: Optional[float] = None,
        on_event: Optional[Callable[[AgentEvent], None]] = None,
    ) -> Iterator[str]:
        """Stream an Agent run and append one final modal-dialog notice."""

        messages = [dict(message) for message in messages]
        if not self._explicit_run_configuration:
            raw = getattr(tool_registry, 'agent_mode', self.run_configuration.agent_mode)
            mode = raw.value if isinstance(raw, AgentMode) else raw
            self.run_configuration = replace(self.run_configuration, agent_mode=mode)
            self.compiled_prompt = PromptCompiler().compile(
                self.run_configuration, phase=self.run_configuration.phase,
                core_instruction=self.settings.system_prompt + '\n' + TOOL_SYSTEM_INSTRUCTION)
        self.memory_updates = ()
        self._memory_versions = {}
        for message in messages:
            key = str(message.get('memory_key') or '')
            if key:
                version = message.get('memory_version', message.get('version', 1))
                self._memory_versions[key] = max(self._memory_versions.get(key, 0), int(version))
        self.termination = None
        self._event_callback = on_event
        if deadline is None:
            latest = next((str(item.get('content') or '') for item in reversed(messages)
                           if item.get('role') == 'user'), '')
            complete = requests_complete_vi_analysis(latest)
            nested = complete and not _latest_logic_tree_file(messages) and agent_may_analyze_discovered_subvis(tool_registry)
            hard_rounds = self.phase_budgets(complete, nested).agent_rounds
            deadline = time.monotonic() + max(1.0, float(self.settings.timeout_seconds)) * (hard_rounds + _MAX_LENGTH_CONTINUATIONS)
        self.scope = CancellationScope(stop_event, deadline=deadline)
        self.transport.scope = self.scope
        self.scope.register(self.transport.cancel)
        self.scope.register(lambda: getattr(tool_registry, 'cancel_current', lambda: None)())
        checkpoint = 0
        checkpoint_reader = getattr(tool_registry, "dialog_checkpoint", None)
        if callable(checkpoint_reader):
            try:
                checkpoint = int(checkpoint_reader())
            except Exception:
                checkpoint = 0
        pending_error: Optional[Exception] = None
        try:
            for piece in self._run_turns(
                messages, stop_event, tool_registry, on_tool=on_tool, on_reasoning=on_reasoning,
            ):
                event = AgentEvent('text', text=piece)
                self._publish_event(event)
                yield event.text
        except GeneratorExit:
            self.termination = TurnTermination(TerminationReason.CANCELLED)
            self.scope.cancel()
            raise
        except Exception as exc:
            pending_error = exc
            reason = (TerminationReason.CONTEXT_BUDGET if isinstance(exc, ContextBudgetExceeded)
                      else TerminationReason.TOOL_BUDGET if isinstance(exc, ToolBudgetExceeded)
                      else TerminationReason.CANCELLED if stop_event.is_set()
                      else TerminationReason.FAILED)
            self.termination = TurnTermination(reason, str(exc))
        finally:
            if self.termination is None:
                self.termination = TurnTermination(
                    TerminationReason.CANCELLED if stop_event.is_set() else TerminationReason.COMPLETED)
            if self.scope.deadline_expired:
                self.termination = TurnTermination(TerminationReason.DEADLINE)
            elif stop_event.is_set():
                self.termination = TurnTermination(TerminationReason.CANCELLED)
            self.scope.close()
            self._publish_event(AgentEvent('termination', data={'reason': self.termination.reason.value}))
        notice_reader = getattr(tool_registry, "dialog_notices_since", None)
        if callable(notice_reader):
            try:
                notices = list(notice_reader(checkpoint))
            except Exception:
                notices = []
            if notices:
                unique = list(dict.fromkeys(str(value) for value in notices))
                yield (
                    "\n\n> 本次任务已自动关闭 {} 个 LabVIEW 阻塞窗口"
                    "（{}），无需手动处理。\n"
                ).format(len(notices), "；".join(unique[:5]))
        if pending_error is not None:
            raise pending_error

    def _run_turns(
        self,
        messages: Iterable[Dict[str, object]],
        stop_event: threading.Event,
        tool_registry: Any,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
    ) -> Iterator[str]:
        """Run local tools and stream model output, including streamed tool calls."""

        work = [dict(message) for message in messages]
        latest_request_text = next(
            (
                str(message.get("content", ""))
                for message in reversed(work)
                if message.get("role") == "user"
            ),
            "",
        )
        complete_analysis_requested = requests_complete_vi_analysis(
            latest_request_text
        )
        complete_coverage_enforced = (
            complete_analysis_requested
            and callable(getattr(tool_registry, "pseudocode_coverage", None))
        )
        turn_dialog_checkpoint = 0
        checkpoint_reader = getattr(tool_registry, "dialog_checkpoint", None)
        if callable(checkpoint_reader):
            try:
                turn_dialog_checkpoint = int(checkpoint_reader())
            except Exception:
                turn_dialog_checkpoint = 0
        labview_circuit_reason_value = ""
        circuit_recovery_attempts = 0
        terminal_failure_seen = False

        def terminal_targets_exhausted() -> bool:
            remaining = getattr(tool_registry, "has_extractable_targets", None)
            return bool(
                terminal_failure_seen
                and callable(remaining)
                and not remaining()
                and not pending_pseudocode_coverage(tool_registry)
            )

        def coverage_notes_pending() -> bool:
            return any(
                bool(message.get("coverage_note_pending"))
                for message in work
            )

        def remember_tool_result(name: str, result: Dict[str, Any]) -> None:
            """Keep a compact result in this run before the host persists it."""

            self._remember_memory(work, persisted_tool_memory(name, result))

        def execute_turn_tool(
            name: str,
            arguments: Dict[str, Any],
        ) -> Dict[str, Any]:
            """Stop this turn before another COM call after instability.

            Registry/client 默认禁止进程恢复；VI 权限与模型不能授予重启。
            仅显式启用两级恢复策略且健康探测成功时清断路器，次数仍封顶
            ``_MAX_CIRCUIT_RECOVERIES``。会话失效不能靠新请求或清缓存解除。
            """

            nonlocal labview_circuit_reason_value
            nonlocal circuit_recovery_attempts
            nonlocal terminal_failure_seen
            if not labview_circuit_reason_value:
                notice_reader = getattr(tool_registry, "dialog_notices_since", None)
                if callable(notice_reader):
                    try:
                        notices = list(notice_reader(turn_dialog_checkpoint))
                    except Exception:
                        notices = []
                    labview_circuit_reason_value = labview_instability_reason(
                        {"labview_dialog_notices": notices}
                    )
                    if labview_circuit_reason_value:
                        log_event(
                            "LabVIEW tool circuit opened: {}".format(
                                labview_circuit_reason_value
                            ),
                            level="WARNING",
                        )
            if labview_circuit_reason_value:
                # 会话已不稳：先尝试恢复（重启 + 探活），成功则放行本次调用而非短路。
                if circuit_recovery_attempts < _MAX_CIRCUIT_RECOVERIES:
                    circuit_recovery_attempts += 1
                    recovered = False
                    recovery_fn = getattr(
                        tool_registry, "attempt_session_recovery", None
                    )
                    if callable(recovery_fn):
                        try:
                            recovered = bool(recovery_fn())
                        except Exception as exc:  # noqa: BLE001
                            log_event(
                                "circuit recovery call failed: {}: {}".format(
                                    type(exc).__name__, exc
                                ),
                                level="WARNING",
                            )
                    if recovered:
                        log_event(
                            "LabVIEW tool circuit recovered after restart; resuming",
                        )
                        labview_circuit_reason_value = ""
                    else:
                        labview_circuit_reason_value = (
                            labview_circuit_reason_value or "会话恢复失败"
                        )
                if labview_circuit_reason_value:
                    log_event(
                        "tool skip {} {} -> {}".format(
                            name,
                            arguments.get("vi_path")
                            or arguments.get("folder_path")
                            or arguments.get("vi_paths")
                            or "",
                            labview_circuit_reason_value,
                        ),
                        level="WARNING",
                    )
                    return _labview_circuit_result(
                        name,
                        arguments,
                        labview_circuit_reason_value,
                    )

            result = self._execute_tool(tool_registry, name, arguments)
            terminal_failure_seen = terminal_failure_seen or bool(result.get("terminal_failure"))
            detected = labview_instability_reason(result)
            if detected:
                labview_circuit_reason_value = detected
                log_event(
                    "LabVIEW tool circuit opened after {}: {}".format(name, detected),
                    level="WARNING",
                )
            return result

        if self._explicit_run_configuration:
            if hasattr(tool_registry, 'action_policy'):
                tool_registry.action_policy = DesktopActionPolicy(self.run_configuration.agent_mode)
            approvals = getattr(tool_registry, 'set_user_approved_paths', None)
            if callable(approvals):
                approvals(self.run_configuration.approved_paths, self.run_configuration.approved_folders)
            permission = getattr(tool_registry, 'set_permission_mode', None)
            if callable(permission):
                permission(self.run_configuration.vi_permission_mode)
        tool_registry.authorize_from_messages(work)
        schema_reader = getattr(tool_registry, "available_schemas", None)
        available_tools = (
            schema_reader()
            if callable(schema_reader)
            else tool_registry.schemas()
        )
        target_reader = getattr(
            tool_registry,
            "effective_conversion_target",
            None,
        )
        authorized_target = (
            target_reader()
            if callable(target_reader)
            else None
        )
        if hasattr(tool_registry, "set_stop_event"):
            tool_registry.set_stop_event(stop_event)
        if hasattr(tool_registry, "set_progress_callback"):
            tool_registry.set_progress_callback(on_tool)
        raw_registry_mode = getattr(tool_registry, "agent_mode", AgentMode.AUTO)
        registry_mode = (
            raw_registry_mode
            if isinstance(raw_registry_mode, AgentMode)
            else AgentMode.parse(raw_registry_mode)
        )
        registry_mode = AgentMode(self.run_configuration.agent_mode)
        # Skills only narrow the registry's actual capabilities. PLAN retains reads.
        initial_nested = bool(complete_analysis_requested and not _latest_logic_tree_file(work)
                              and agent_may_analyze_discovered_subvis(tool_registry))
        run_budgets = self.phase_budgets(complete_analysis_requested, initial_nested)
        current_target = requested_conversion_target(latest_request_text)
        if callable(target_reader):
            current_target = authorized_target
        available_tools = ToolCatalog.select(
            available_tools, mode=registry_mode.value,
            allowed_tools=self.compiled_prompt.allowed_tools, target=current_target)
        self._dispatcher = ToolDispatcher(
            tool_registry, mode=registry_mode, target=current_target,
            allowed_tools=self.compiled_prompt.allowed_tools,
            max_calls=run_budgets.tool_calls,
            stop_event=stop_event,
        )
        work.insert(
            0,
            {
                "role": "system",
                "content": "{}\n{}\n{}".format(
                    TOOL_SYSTEM_INSTRUCTION,
                    vi_access_instruction(
                        getattr(tool_registry, "permission_mode", "ask")
                    ),
                    (
                        "本轮是完整解析：coverage_complete=true 前不得输出完整逻辑；"
                        "必须读取全部 missing_ranges，并为每段保留[覆盖笔记]。"
                        if complete_coverage_enforced
                        else "本轮不是强制全量覆盖，可按问题定点读取。"
                    ),
                ),
            },
        )
        work.insert(
            1,
            {
                "role": "system",
                "content": mode_instruction(registry_mode),
            },
        )

        user_messages = [message for message in work if message.get("role") == "user"]
        latest_user = next(
            (message for message in reversed(work) if message.get("role") == "user"),
            None,
        )
        path_reader = getattr(tool_registry, "authorized_vi_paths", None)
        folder_reader = getattr(tool_registry, "authorized_vi_folders", None)
        conversation_paths: List[str] = (
            list(path_reader()) if callable(path_reader) else []
        )
        conversation_folders: List[str] = (
            list(folder_reader()) if callable(folder_reader) else []
        )
        if not callable(path_reader) or not callable(folder_reader):
            for message in reversed(user_messages):
                content = str(message.get("content", ""))
                if not callable(path_reader):
                    for path in extract_vi_paths(content):
                        if path not in conversation_paths:
                            conversation_paths.append(path)
                if not callable(folder_reader):
                    for folder in extract_vi_folder_paths(content):
                        if folder not in conversation_folders:
                            conversation_folders.append(folder)

        batch_reports: List[Dict[str, Any]] = []
        local_action_completed = False
        if latest_user is not None:
            latest_content = str(latest_user.get("content", ""))
            target = (
                authorized_target
                if callable(target_reader) and authorized_target
                else fallback_conversion_target(latest_content)
            )
            # Plan C：本轮是转换指令时，允许 follow-up 回退到"最近操作过的路径"，
            # 让无路径的"转换为 python 代码"能命中上一轮处理过的 VI/文件夹。
            allow_recent = bool(target)
            operated_vi = recently_operated_vi_paths(work)
            operated_folder = recently_operated_folder_paths(work)
            remembered_subvis = remembered_subvi_paths(work)
            paths = _resolved_followup_vi_paths(
                latest_content,
                conversation_paths,
                operated_paths=operated_vi,
                allow_recent=allow_recent,
                subvi_paths=remembered_subvis,
            )
            folders = _resolved_followup_folder_paths(
                latest_content,
                conversation_folders,
                operated_folders=operated_folder,
                allow_recent=allow_recent,
            )
            # 多历史 + 转换指令下自动复用了最近一个，需给用户一个透明提示，
            # 避免它在不知情下转错了对象。单历史复用足够确定，不加提示。
            recent_vi_note_needed = (
                allow_recent
                and paths
                and len(operated_vi) > 1
            )
            recent_folder_note_needed = (
                allow_recent
                and folders
                and len(operated_folder) > 1
            )
            # 多历史 + 转换指令下自动复用了最近一个 VI/文件夹：在执行前给一条
            # 透明说明，让用户知道这次操作落在哪个对象上，避免静默转错。单历史
            # 复用足够确定，无需提示（recent_*_note_needed 已据此为 False）。
            if recent_vi_note_needed or recent_folder_note_needed:
                notes = []
                if recent_vi_note_needed:
                    # 区分主 VI / 子 VI：解析器已优先主 VI，此处如实标注，避免用户误以为
                    # 又落到了最近处理过的子 VI 上。
                    resolved_key = os.path.normcase(os.path.normpath(paths[0]))
                    is_main = resolved_key not in {
                        os.path.normcase(os.path.normpath(p))
                        for p in remembered_subvis
                    }
                    label = "主 VI" if is_main else "最近处理的子 VI"
                    notes.append(
                        "已对{} {} 执行转换".format(label, Path(paths[0]).name)
                    )
                if recent_folder_note_needed:
                    notes.append(
                        "已对最近处理的文件夹 {} 执行转换".format(
                            Path(folders[0]).name
                        )
                    )
                latest_user["content"] = (
                    str(latest_user.get("content", ""))
                    + "\n\n[桌面宿主：本轮未指明对象，"
                    + "；".join(notes)
                    + "。如需转换其他对象，请指明文件名或“第 N 个 VI”。]"
                )
            local_results: List[str] = []
            local_result_label = "本地 VI 检查"
            if len(paths) > 1 or (paths and folders):
                # 多 VI 走一次服务端批处理，共享串行会话及终局失败事实，不默认重启。
                # 会话失效时后续项如实跳过。文件夹由下方
                # 独立的 folder 循环处理；此处只把路径列表合成一次 batch 调用。
                if paths:
                    batch_tool = "convert_vi_batch" if target else "inspect_vi_batch"
                    batch_arguments: Dict[str, Any] = {"vi_paths": list(paths)}
                    if target:
                        batch_arguments["target"] = target
                    self._notify_tool(on_tool, "start", batch_tool, batch_arguments)
                    batch_report = execute_turn_tool(batch_tool, batch_arguments)
                    self._notify_tool(on_tool, "done", batch_tool, batch_report)
                    batch_reports.append(batch_report)
            elif paths:
                vi_path = paths[0]
                if target:
                    local_tool = "convert_vi"
                    arguments = {"vi_path": vi_path, "target": target}
                    local_result_label = "本地 VI 转换"
                elif (
                    _has_reusable_inspection_memory(work, vi_path)
                    and not _explicit_refresh_requested(latest_content)
                ):
                    local_tool = ""
                    arguments = {}
                    latest_user["content"] = (
                        latest_content
                        + "\n\n[桌面宿主已复用本对话中保存的该 VI 真实解析结果，"
                        "无需再次调用 inspect_vi。]"
                    )
                    available_tools = [
                        schema
                        for schema in available_tools
                        if str(
                            schema.get("function", {}).get("name", "")
                        ) == "read_vi_section"
                    ]
                else:
                    local_tool = "inspect_vi"
                    arguments = {"vi_path": vi_path}
                if local_tool:
                    self._notify_tool(on_tool, "start", local_tool, arguments)
                    result = execute_turn_tool(local_tool, arguments)
                    self._notify_tool(on_tool, "done", local_tool, result)
                    remember_tool_result(local_tool, result)
                    local_results.append(tool_result_text(result))
                    if local_tool != "inspect_vi":
                        available_tools = []
                    local_action_completed = True

            for folder in folders:
                if stop_event.is_set():
                    return
                if target:
                    arguments = {
                        "folder_path": folder,
                        "target": target,
                        "recursive": True,
                    }
                    self._notify_tool(
                        on_tool,
                        "start",
                        "convert_vi_folder",
                        arguments,
                    )
                    report = execute_turn_tool("convert_vi_folder", arguments)
                    self._notify_tool(
                        on_tool,
                        "done",
                        "convert_vi_folder",
                        report,
                    )
                else:
                    arguments = {
                        "folder_path": folder,
                        "recursive": True,
                    }
                    self._notify_tool(
                        on_tool,
                        "start",
                        "inspect_vi_folder",
                        arguments,
                    )
                    report = execute_turn_tool("inspect_vi_folder", arguments)
                    self._notify_tool(
                        on_tool,
                        "done",
                        "inspect_vi_folder",
                        report,
                    )
                batch_reports.append(report)

            if batch_reports:
                yield from self._stream_batch_reports(
                    batch_reports,
                    latest_content,
                    stop_event,
                    on_reasoning,
                )
                return

            if local_results:
                latest_user["content"] = (
                    str(latest_user.get("content", ""))
                    + "\n\n[LV Agent 桌面宿主已自动执行{}，以下是工具结果：]\n".format(
                        local_result_label
                    )
                    + "\n".join(local_results)
                )
            if labview_circuit_reason_value:
                available_tools = []
                latest_user["content"] = (
                    str(latest_user.get("content", ""))
                    + "\n\n[桌面宿主检测到 LabVIEW 会话不稳定，已停止本轮后续 COM 调用。"
                    "请基于已成功取得的内容作答，并明确标注未读取部分。]"
                )

        if terminal_targets_exhausted():
            self.termination = TurnTermination(
                TerminationReason.FAILED,
                "VI 状态不可提取；基于已有诊断收尾",
            )
            work.append({
                "role": "user",
                "content": "本轮可读取目标已因明确状态诊断失败；不要再次调用工具。"
                           "请仅依据已有诊断解释失败、区分目标状态与工具/会话状态，"
                           "不猜测具体缺失节点，并建议在 LabVIEW 检查错误列表后重新发起。",
            })
            yield from self.stream(work, stop_event, on_reasoning=on_reasoning)
            return

        # Fan-out：每个子 VI 一个隔离子 Agent 完整读取，摘要注入最终综合。
        # ask 模式仅允许已批准父 VI 的真实子节点；宿主仍逐路径校验。
        subvi_digest = self._run_subvi_analysis_phase(
            tool_registry,
            work,
            stop_event,
            on_tool,
            complete_analysis_requested=complete_analysis_requested,
            execute_turn_tool=execute_turn_tool,
        )

        nudges_used = 0
        executed_any_tool = False
        tool_rounds = 0
        tool_calls_executed = 0
        has_logic_tree = any(
            message.get("kind") == "tool_memory"
            and bool(message.get("logic_tree_paths"))
            for message in work
            if isinstance(message, dict)
        )
        nested_descent = bool(
            complete_analysis_requested
            and not has_logic_tree
            and agent_may_analyze_discovered_subvis(tool_registry)
        )
        budgets = self.phase_budgets(complete_analysis_requested, nested_descent)
        agent_round_limit, tool_round_limit, tool_call_limit = (
            budgets.agent_rounds, budgets.tool_rounds, budgets.tool_calls)
        self._dispatcher.max_calls = tool_call_limit
        nudge_limit = (
            _MAX_COMPLETE_COVERAGE_NUDGES
            if complete_analysis_requested
            else _MAX_PENDING_NUDGES
        )
        tool_request_results: Dict[tuple[str, str], Dict[str, Any]] = {}
        for _round in range(agent_round_limit):
            if stop_event.is_set():
                return
            try:
                defer_content = bool(
                    local_action_completed
                    or executed_any_tool
                    or bool(subvi_digest)
                    or (
                        available_tools
                        and (
                            pending_subvi_reads(tool_registry, work)
                            or (
                                complete_analysis_requested
                                and pending_pseudocode_coverage(tool_registry)
                            )
                        )
                    )
                )
                if defer_content:
                    turn = self._stream_turn(
                        work,
                        stop_event,
                        tools=available_tools,
                        on_reasoning=on_reasoning,
                        mark_length=False,
                        emit_content=False,
                    )
                    while True:
                        try:
                            next(turn)
                        except StopIteration as completed:
                            assistant = completed.value
                            break
                else:
                    assistant = yield from self._stream_turn(
                        work,
                        stop_event,
                        tools=available_tools,
                        on_reasoning=on_reasoning,
                        mark_length=False,
                    )
                if stop_event.is_set():
                    return
            except ProviderRequestError as exc:
                if not _native_tools_unsupported(exc, available_tools):
                    raise
                yield (
                    "[模型端点明确不支持原生工具调用；正在以无工具模式重试。"
                    "本地提取/确定性解析不等于模型分析，以下说明仍需模型生成。]\n\n"
                )
                if local_action_completed:
                    if subvi_digest:
                        work.append(
                            {
                                "role": "user",
                                "content": _final_synthesis_message(
                                    _FINAL_SYNTHESIS_PROMPT,
                                    subvi_digest,
                                ),
                            }
                        )
                    yield from self.stream(
                        work,
                        stop_event,
                        on_reasoning=on_reasoning,
                    )
                    return
                # Some compatible providers accept Chat Completions but reject
                # native tool schemas. Automatic VI inspection still grounds
                # the normal streaming response in real local data.
                target = (
                    authorized_target
                    if callable(target_reader)
                    else fallback_conversion_target(
                        str(latest_user.get("content", ""))
                        if latest_user
                        else ""
                    )
                )
                if target and conversation_paths and latest_user is not None:
                    conversion_results = []
                    for path in conversation_paths[:4]:
                        if stop_event.is_set():
                            return
                        arguments = {
                            "vi_path": path,
                            "target": target,
                        }
                        self._notify_tool(on_tool, "start", "convert_vi", arguments)
                        result = execute_turn_tool("convert_vi", arguments)
                        self._notify_tool(on_tool, "done", "convert_vi", result)
                        conversion_results.append(tool_result_text(result))
                    latest_user["content"] = (
                        str(latest_user.get("content", ""))
                        + "\n\n[LV Agent 桌面宿主已执行兼容转换，以下是本地工具结果：]\n"
                        + "\n".join(conversion_results)
                    )
                if target and conversation_folders and latest_user is not None:
                    folder_results = []
                    for folder in conversation_folders:
                        if stop_event.is_set():
                            return
                        arguments = {
                            "folder_path": folder,
                            "target": target,
                            "recursive": True,
                        }
                        self._notify_tool(
                            on_tool,
                            "start",
                            "convert_vi_folder",
                            arguments,
                        )
                        result = execute_turn_tool("convert_vi_folder", arguments)
                        self._notify_tool(
                            on_tool,
                            "done",
                            "convert_vi_folder",
                            result,
                        )
                        folder_results.append(tool_result_text(result))
                    latest_user["content"] = (
                        str(latest_user.get("content", ""))
                        + "\n\n[LV Agent 桌面宿主已执行文件夹批量转换，以下是工具结果：]\n"
                        + "\n".join(folder_results)
                    )
                if subvi_digest:
                    work.append(
                        {
                            "role": "user",
                            "content": _final_synthesis_message(
                                _FINAL_SYNTHESIS_PROMPT,
                                subvi_digest,
                            ),
                        }
                    )
                yield from self.stream(
                    work,
                    stop_event,
                    on_reasoning=on_reasoning,
                )
                return

            try:
                calls = tool_calls_from_message(assistant)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("模型返回了无效的工具参数：{}".format(exc)) from exc
            section_tool_available = any(
                str(schema.get("function", {}).get("name", ""))
                == "read_vi_section"
                for schema in available_tools
            )
            if not calls and section_tool_available:
                calls = plaintext_section_tool_calls(
                    str(assistant.get("content", ""))
                )
                if calls:
                    assistant = _assistant_with_tool_calls(assistant, calls)
            if calls and not available_tools:
                work.append(
                    {
                        "role": "user",
                        "content": _final_synthesis_message(
                            _coverage_final_prompt(
                                tool_registry,
                                complete_analysis_requested,
                                coverage_notes_pending(),
                            ),
                            subvi_digest,
                        ),
                    }
                )
                yield from self.stream(
                    work,
                    stop_event,
                    on_reasoning=on_reasoning,
                )
                return
            pending_note_messages = [
                message
                for message in work
                if bool(message.get("coverage_note_pending"))
            ]
            assistant_has_coverage_note = (
                "[覆盖笔记]" in str(assistant.get("content", ""))
            )
            coverage_note_accepted = bool(
                complete_coverage_enforced
                and pending_note_messages
                and assistant_has_coverage_note
            )
            if coverage_note_accepted:
                for message in pending_note_messages:
                    message["coverage_note_pending"] = False
            elif (
                complete_coverage_enforced
                and pending_note_messages
                and nudges_used < nudge_limit
                and available_tools
            ):
                nudges_used += 1
                work.append(
                    {
                        "role": "user",
                        "content": (
                            "刚读取的原文分段尚无覆盖笔记。先在 assistant content 中以"
                            "[覆盖笔记]开头，逐段记录原文直接证明的分支条件、循环、数组/簇"
                            "操作和调用；禁止推断。若仍需读取，可在同一响应中重新发起工具调用。"
                        ),
                    }
                )
                continue

            if not calls:
                # Internal read plans are never shown. Nudge the model in the
                # same turn; only a completed answer is released to the UI.
                pending = pending_subvi_reads(tool_registry, work)
                coverage_pending = (
                    pending_pseudocode_coverage(tool_registry)
                    if complete_analysis_requested
                    else []
                )
                coverage_required = bool(coverage_pending) or coverage_notes_pending()
                structural = bool(pending) and agent_may_analyze_discovered_subvis(tool_registry)
                announced = announces_pending_tool_work(
                    str(assistant.get("content", ""))
                )
                if (
                    nudges_used < nudge_limit
                    and available_tools
                    and (coverage_required or structural or announced)
                ):
                    nudges_used += 1
                    work.append(assistant)
                    work.append(
                        {
                            "role": "user",
                            "content": (
                                (
                                    "已读分段缺少[覆盖笔记]。先基于当前仍保留的原文补写笔记，"
                                    "禁止推断；完成后再继续读取或总结。"
                                )
                                if coverage_notes_pending()
                                else _coverage_read_prompt(coverage_pending)
                                if coverage_required
                                else _pending_read_prompt(pending)
                                if structural
                                else (
                                    "继续：立即通过原生 tool_calls 完成内部读取；"
                                    "不要在 content 中输出工具名、参数、offset 或读取计划。"
                                )
                            ),
                        }
                    )
                    continue
                if coverage_note_accepted and not coverage_pending:
                    work.append(assistant)
                    work.append(
                        {
                            "role": "user",
                            "content": _final_synthesis_message(
                                "覆盖笔记已保存。\n\n" + _FINAL_SYNTHESIS_PROMPT,
                                subvi_digest,
                            ),
                        }
                    )
                    yield from self.stream(
                        work,
                        stop_event,
                        on_reasoning=on_reasoning,
                    )
                    return
                if coverage_required:
                    work.append(assistant)
                    work.append(
                        {
                            "role": "user",
                            "content": _final_synthesis_message(
                                _coverage_final_prompt(
                                    tool_registry,
                                    complete_analysis_requested,
                                    coverage_notes_pending(),
                                ),
                                subvi_digest,
                            ),
                        }
                    )
                    yield from self.stream(
                        work,
                        stop_event,
                        on_reasoning=on_reasoning,
                    )
                    return
                if subvi_digest:
                    work.append(assistant)
                    work.append(
                        {
                            "role": "user",
                            "content": _final_synthesis_message(
                                _FINAL_SYNTHESIS_PROMPT,
                                subvi_digest,
                            ),
                        }
                    )
                    yield from self.stream(
                        work,
                        stop_event,
                        on_reasoning=on_reasoning,
                    )
                    return
                content = str(assistant.get("content", ""))
                if content and defer_content:
                    yield content
                assistant = yield from self._continue_after_length(
                    work,
                    assistant,
                    stop_event,
                    on_reasoning,
                )
                if assistant.get("finish_reason") == "length":
                    yield _length_finish_notice(work)
                return

            work.append(assistant)
            tool_rounds += 1
            budget_reached = False
            subvi_inputs_changed = False
            for call in calls:
                if stop_event.is_set():
                    return
                request_key = (
                    call.name,
                    json.dumps(
                        call.arguments,
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
                cached_result = tool_request_results.get(request_key)
                if cached_result is not None:
                    result = dict(cached_result)
                    result["reused_in_current_turn"] = True
                elif tool_calls_executed >= tool_call_limit:
                    budget_reached = True
                    result = {
                        "tool": call.name,
                        "ok": True,
                        "skipped_due_to_budget": True,
                        "vi_path": str(call.arguments.get("vi_path", "")),
                        "note": "内部读取预算已达到上限，请基于已有结果完成总结",
                    }
                    vi_paths = call.arguments.get("vi_paths")
                    if isinstance(vi_paths, list):
                        result["vi_paths"] = list(vi_paths)
                elif call.name not in {schema['function']['name'] for schema in available_tools}:
                    result = {'tool': call.name, 'ok': False, 'error': 'Tool not exposed in this phase'}
                else:
                    self._notify_tool(on_tool, "start", call.name, call.arguments)
                    result = execute_turn_tool(call.name, call.arguments)
                    tool_calls_executed += 1
                    tool_request_results[request_key] = dict(result)
                    self._notify_tool(on_tool, "done", call.name, result)
                if labview_circuit_reason_value:
                    budget_reached = True
                executed_any_tool = True
                tool_message: Dict[str, object] = {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": tool_result_text(result),
                }
                if (
                    complete_coverage_enforced
                    and call.name == "read_vi_section"
                    and bool(result.get("ok", True))
                    and bool(result.get("section_text"))
                ):
                    tool_message["coverage_note_pending"] = True
                work.append(tool_message)
                remember_tool_result(call.name, result)
                if (
                    call.name in {"inspect_vi", "inspect_vi_batch", "inspect_vi_folder"}
                    and bool(result.get("ok"))
                ):
                    subvi_inputs_changed = True
            if subvi_inputs_changed and complete_analysis_requested:
                # 首次 inspect 主 VI 后，递归树/子 VI 伪代码才进入 registry 与
                # tool_memory；同轮立即执行隔离分析，避免把子 VI 逻辑留到下一次请求。
                refreshed_digest = self._run_subvi_analysis_phase(
                    tool_registry,
                    work,
                    stop_event,
                    on_tool,
                    complete_analysis_requested=True,
                    execute_turn_tool=execute_turn_tool,
                )
                if refreshed_digest:
                    subvi_digest = refreshed_digest
            exhausted = terminal_targets_exhausted()
            if (
                tool_rounds >= tool_round_limit
                or tool_calls_executed >= tool_call_limit
                or budget_reached
                or bool(labview_circuit_reason_value)
                or exhausted
            ):
                self.termination = TurnTermination(
                    TerminationReason.FAILED if exhausted else TerminationReason.TOOL_BUDGET,
                    "VI 状态不可提取；基于已有诊断收尾" if exhausted else "",
                )
                available_tools = []
                work.append(
                    {
                        "role": "user",
                        "content": _final_synthesis_message(
                            _coverage_final_prompt(
                                tool_registry,
                                complete_analysis_requested,
                                coverage_notes_pending(),
                            ),
                            subvi_digest,
                        ),
                    }
                )

        if self.termination is None:
            self.termination = TurnTermination(TerminationReason.ROUND_BUDGET)
        work.append(
            {
                "role": "user",
                "content": _final_synthesis_message(
                    _coverage_final_prompt(
                        tool_registry,
                        complete_analysis_requested,
                        coverage_notes_pending(),
                    ),
                    subvi_digest,
                ),
            }
        )
        yield from self.stream(
            work,
            stop_event,
            on_reasoning=on_reasoning,
        )
        return

    @staticmethod
    def _full_batch_results(report: Dict[str, Any]) -> List[Dict[str, Any]]:
        results = report.get("results")
        values = list(results) if isinstance(results, list) else []
        report_file = str(report.get("report_file", ""))
        if report_file and report.get("omitted_from_response"):
            try:
                saved = json.loads(Path(report_file).read_text(encoding="utf-8"))
                saved_results = saved.get("results")
                if isinstance(saved_results, list):
                    values = saved_results
            except (OSError, ValueError, TypeError):
                pass
        return [value for value in values if isinstance(value, dict)]

    def _stream_batch_reports(
        self,
        reports: List[Dict[str, Any]],
        user_request: str,
        stop_event: threading.Event,
        on_reasoning: Optional[Callable[[str], None]],
    ) -> Iterator[str]:
        """Send each VI result to the model in an independent bounded turn."""

        aggregate = aggregate_batch_reports(reports)
        if aggregate.total == 0:
            yield "\n没有可提交给模型的批量结果。\n"
            return

        jobs: List[tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
        for report in reports:
            if not isinstance(report, dict):
                continue
            raw_items = report.get("results")
            items = (
                [item for item in raw_items if isinstance(item, dict)]
                if isinstance(raw_items, list)
                else []
            )
            if items:
                jobs.extend((report, [item]) for item in items)
            else:
                jobs.append((report, []))
        total_limit = max(1000, int(self.settings.max_output_chars))
        # 每 VI 输出受全局字符预算和每轮 token 预算共同约束；简单 VI 不强制写长。
        per_vi_limit = max(1200, total_limit // max(1, len(jobs)))
        emitted = 0
        batch_artifact_paths: List[str] = []
        batch_path_keys = set()
        model_attempts = 0
        # Batch polling has no historical ordinary-loop 8-round cap; preserve
        # its per-VI scheduling while honoring the configured absolute ceiling.
        model_round_limit = self.run_configuration.agent_fields['max_agent_rounds']
        for index, (report, items) in enumerate(jobs, start=1):
            if stop_event.is_set() or emitted >= total_limit:
                break
            if model_attempts >= model_round_limit:
                self.termination = TurnTermination(TerminationReason.ROUND_BUDGET)
                yield '\n批量模型轮次预算耗尽；剩余 VI 未完成模型说明。\n'
                return
            vi_name = ""
            if items:
                vi_name = Path(str(items[0].get("vi_path", ""))).name
            heading = "\n\n### VI {}/{}{}\n".format(
                index,
                len(jobs),
                " · " + vi_name if vi_name else "",
            )
            emitted += len(heading)
            yield heading
            # 汇总本轮已知落盘路径，供批尾总量截断提示引用。
            for artifact_value in [
                str(report.get("report_file", "")).strip(),
                *(str(item.get("record_file", "")).strip() for item in items),
            ]:
                if not artifact_value:
                    continue
                key = os.path.normcase(os.path.normpath(artifact_value))
                if key not in batch_path_keys:
                    batch_path_keys.add(key)
                    batch_artifact_paths.append(artifact_value)
            metadata = {
                key: value
                for key, value in report.items()
                if key not in {"results"}
                and not str(key).startswith("labview_dialog")
            }
            model_items = [
                {
                    key: value
                    for key, value in item.items()
                    if not str(key).startswith("labview_dialog")
                }
                for item in items
            ]
            # 批量轮询没有 read_vi_section：把 record_file 里的完整伪代码内联进
            # 提示词，模型才有依据一次性讲全代码逻辑，而不是宣称“继续读取”。
            item_payload = model_items[0] if model_items else {}
            full_pseudo = ""
            record_path = str(item_payload.get("record_file", "")).strip()
            if record_path and item_payload.get("ok"):
                full_pseudo = self._read_record_pseudo(record_path)
            items_budget = max(3000, self.settings.max_input_chars - 5000)
            pseudo_header = (
                "\n\n当前 VI 完整伪代码（来自 record_file；超过输入预算时中段省略，"
                "省略部分依据伪代码大纲与上下文说明即可，不要再宣称需要继续读取）：\n"
            )
            if full_pseudo:
                # 预览与全文二选一，避免提示词重复占预算。
                item_payload["pseudo_preview"] = "（完整伪代码已附于提示词末尾）"
                items_budget = 2500
            prompt = (
                "用户原始请求：\n{}\n\n"
                "这是第 {}/{} 个 VI 的独立轮询。只处理当前一个 VI；"
                "本轮没有任何工具，也无法继续读取文件——下方提供的完整伪代码就是全部依据，"
                "代码逻辑说明是本轮的最终交付物，必须在这一次回答中直接、完整地写出。"
                "成功/降级/失败状态也要在对话中讲清；禁止以“继续读取/稍后核对/接下来将”"
                "之类承诺收尾，文字必须保持为可直接交付的工程逻辑说明，"
                "不得以“见产物路径/详见伪代码”代替或提前收束。"
                "本地产物文件路径（record_file/report_file 等）附在说明末尾。"
                "完整生成源码以本地文件为准、不逐字粘贴"
                "（用户本轮明确要求在对话中输出全文时除外）；不要重复用户请求。\n\n"
                "状态判定必须严格依据下方“当前 VI 结果”字段，不得改判：ok=false 或 pseudo_chars=0 ⇒ 失败"
                "（含 skipped_due_to_labview_instability ⇒ 因 LabVIEW 不稳定跳过）；ok=true 且 degraded=true ⇒ 降级；"
                "ok=true 且 degraded=false ⇒ 成功。若输出任何汇总计数，必须直接采用“任务元数据”里的 "
                "succeeded/degraded_files/failed，禁止自行清点。\n"
                "失败性质必须按 transient/error_codes 区分：transient=true 或 error_codes 含 "
                "COM_TIMEOUT/SKIPPED_LABVIEW_UNSTABLE ⇒「LabVIEW 会话超时/不稳定，尚不能确认 VI 本身状态；"
                "请检查 LabVIEW 状态和错误列表后重新发起」，不得声称 VI 文件本身没问题，也不得猜成损坏；"
                "LV_BROKEN ⇒ 已确认 ExecState=eBad，但不能推造具体缺失节点；LV_BUSY ⇒ 运行/占用中；"
                "LV_STATE_UNKNOWN/LV_STATE_PROBE_FAILED ⇒ 状态未知或检查失败，不能当作 idle。error_codes 含 "
                "VI_NOT_FOUND/VI_NOT_AUTHORIZED ⇒「文件不存在/路径错误/未授权」（永久性，非超时）。\n\n"
                "任务元数据：\n{}\n\n"
                "当前 VI 结果：\n{}"
            ).format(
                user_request,
                index,
                len(jobs),
                json.dumps(metadata, ensure_ascii=False, default=str),
                _trim_middle(
                    json.dumps(model_items, ensure_ascii=False, default=str),
                    items_budget,
                ),
            )
            # 指令部分统一附加总结组织、符号命名与事实接地规则；伪代码全文在规则之后内联，
            # 模型先看到语义组织与命名约束，再看到编号密集的原文。
            prompt += "\n\n" + _VI_FINAL_SUMMARY_RULES
            if full_pseudo:
                # 伪代码预算按真实序列化开销动态预留：_chat_payload 还会前置
                # settings.system_prompt 与 TOOL_SYSTEM_INSTRUCTION，固定 -8000
                # 没算这笔账，导致整轮真实体量超出预期、再次触发上下文压缩。
                # 续写轮的预留见 _LENGTH_CONTINUATION_CONTEXT_RESERVE：衔接消息
                # 压缩后每轮只追加约 tail+提示的量级，依据提示词才能整轮保留。
                overhead = len(
                    json.dumps(
                        [
                            {
                                "role": "system",
                                "content": self.settings.system_prompt,
                            },
                            {
                                "role": "system",
                                "content": TOOL_SYSTEM_INSTRUCTION,
                            },
                            {"role": "user", "content": prompt + pseudo_header},
                        ],
                        ensure_ascii=False,
                        default=str,
                    )
                )
                pseudo_budget = max(
                    3000,
                    self.settings.max_input_chars
                    - overhead
                    - _LENGTH_CONTINUATION_CONTEXT_RESERVE,
                )
                prompt += pseudo_header + _trim_middle(
                    full_pseudo,
                    pseudo_budget,
                )
            # 代码逻辑要直接输出到对话：单轮触顶即自动续写，直到写完或预算耗尽。
            turn_messages: List[Dict[str, object]] = [
                {"role": "system", "content": TOOL_SYSTEM_INSTRUCTION},
                {"role": "user", "content": prompt},
            ]
            turn_budget = min(per_vi_limit, total_limit - emitted)
            last_assistant: Dict[str, object] = {}
            for _round in range(_MAX_LENGTH_CONTINUATIONS + 1):
                if turn_budget <= 0 or stop_event.is_set() or emitted >= total_limit:
                    break
                if model_attempts >= model_round_limit:
                    self.termination = TurnTermination(TerminationReason.ROUND_BUDGET)
                    yield '\n批量模型轮次预算耗尽；当前 VI 说明未完成。\n'
                    return
                model_attempts += 1
                turn = self._stream_turn(
                    turn_messages,
                    stop_event,
                    tools=None,
                    on_reasoning=on_reasoning,
                    output_char_limit=turn_budget,
                    # 每轮输出上限完全跟随设置：开思考（尤其 xhigh）时思考 token
                    # 与正文共用该额度，固定 3000 会把正文压到千余 token，长 VI
                    # 的详尽逻辑说明每轮触顶、续写轮耗尽后只能截断。
                    max_tokens=int(self.settings.max_output_tokens),
                    mark_length=False,
                )
                while True:
                    try:
                        chunk = next(turn)
                    except StopIteration as exc:
                        if isinstance(exc.value, dict):
                            last_assistant = exc.value
                        break
                    emitted += len(chunk)
                    turn_budget -= len(chunk)
                    yield chunk
                    if emitted >= total_limit:
                        break
                if (
                    last_assistant.get("finish_reason") != "length"
                    or last_assistant.get("truncated")
                ):
                    break
                turn_messages.append(_continuation_bridge_message(last_assistant))
                turn_messages.append(
                    {
                        "role": "user",
                        "content": (
                            "用户原始请求：\n{}\n\n"
                            "从刚才中断处继续，完成尚未输出的剩余代码逻辑；"
                            "不要重复已输出的部分。"
                        ).format(user_request),
                    }
                )
            # 截断提示必须带真实落盘路径：模型可能在被截断前没来得及写出路径。
            if (
                last_assistant.get("finish_reason") == "length"
                or last_assistant.get("truncated")
            ):
                vi_artifact_paths: List[str] = []
                if items:
                    record_file = str(items[0].get("record_file", "")).strip()
                    if record_file:
                        vi_artifact_paths.append(record_file)
                report_file = str(report.get("report_file", "")).strip()
                if report_file:
                    vi_artifact_paths.append(report_file)
                if vi_artifact_paths:
                    notice = (
                        "\n[当前 VI 的模型说明因长度上限被截断；"
                        "完整伪代码与结果见本地文件：{}]\n"
                    ).format("；".join(vi_artifact_paths))
                else:
                    notice = "\n[当前 VI 的模型说明因长度上限被截断。]\n"
                emitted += len(notice)
                yield notice
        if emitted >= total_limit:
            if batch_artifact_paths:
                yield (
                    "\n\n[输出已达到桌面端长度上限，剩余内容已停止生成。"
                    "完整结果见本地文件：{}。]"
                ).format("；".join(batch_artifact_paths[:4]))
            else:
                yield _OUTPUT_TRUNCATED

    @staticmethod
    def _read_record_payload(record_path: str) -> Dict[str, Any]:
        """Read one persisted extraction record without invoking LabVIEW."""

        try:
            with open(record_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _read_record_pseudo(record_path: str) -> str:
        """Read complete pseudo-code from one persisted extraction record."""

        payload = AgentRuntime._read_record_payload(record_path)
        pseudo = payload.get("pseudo_code")
        return pseudo.strip() if isinstance(pseudo, str) else ""

    def _execute_tool(
        self,
        tool_registry: Any,
        name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            if self._dispatcher is None or self._dispatcher.registry is not tool_registry:
                raise RuntimeError('Tool dispatcher not bound to this run')
            value = self._dispatcher.execute(name, arguments)
            return value if isinstance(value, dict) else {"ok": True, "result": value}
        except (ToolBudgetExceeded, InterruptedError):
            raise
        except Exception as exc:  # Tool errors are returned to the model for recovery.
            return {
                "tool": name,
                "ok": False,
                "error": "{}: {}".format(type(exc).__name__, exc),
            }

    def _notify_tool(
        self,
        callback: Optional[Callable[[str, str, Dict[str, Any]], None]],
        phase: str,
        name: str,
        value: Dict[str, Any],
    ) -> None:
        event = AgentEvent('tool', data={'phase': phase, 'name': name, 'value': value})
        self._publish_event(event)
        if callback is None:
            return
        try:
            callback(str(event.data['phase']), str(event.data['name']), thaw(event.data['value']))
        except Exception:
            pass
