"""Model-agnostic chat client and local persistence for the desktop app."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
)

from .agents.aggregation import aggregate_batch_reports
from .desktop.action_policy import AgentMode, mode_instruction
from .desktop_tools import (
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)
from .common.logger import log_event
from .desktop_secrets import protect_secret, unprotect_secret
from lv_trans.llm.contracts import (
    EffortLevel,
    ProviderType,
    resolve_model_descriptor,
)
from lv_trans.llm.providers import get_provider_adapter
from lv_trans.llm.secrets import get_secret_store


DEFAULT_SYSTEM_PROMPT = """你是 LV Agent，一个面向 LabVIEW 工程师的 VI 分析与转换助手。
你帮助用户理解 VI 数据流；仅在用户明确要求时，才把 VI 迁移为 Python 或 C。
回答时优先保持 LabVIEW 的类型、执行顺序、循环、移位寄存器、状态机和错误线语义。
当用户要求“整理/解析代码逻辑”时，回答必须是面向过程的详尽说明——按顺序的执行流程、关键数据流、
每个 Case/For/While 的控制结构、各子 VI 的角色——而不是控件/簇字段清单或“详见伪代码”式的概述。
桌面宿主提供 inspect_vi、convert_vi、inspect_vi_folder、convert_vi_folder，以及按路径列表批量处理的
inspect_vi_batch、convert_vi_batch 本地工具。用户给出本地 .vi 路径后，
桌面端会先请求本地文件访问审批；只有用户批准后才能调用工具。回答 VI 内部逻辑前必须先调用 inspect_vi。
若上下文中已有“LV Agent 本地工具记忆”，它是桌面宿主保存的真实工具结果；除非用户明确要求重新解析
或说明文件已修改，否则必须复用该记忆，不得为同一 VI 重复调用 inspect_vi。
“解析、读取、检查、解释、说明 VI”只表示读取和分析，严禁据此生成 Python 或 C 代码。
只有用户在当前一轮同时明确要求“转换/生成/导出代码”并明确指定 Python 或 C 时，才可调用 convert_vi。
用户只说“转换”但未指定语言时，应询问目标语言，严禁默认选择 Python 或 C。
文件名、路径中的 Convert/Python/C 以及历史消息中的转换要求，都不构成当前一轮的转换授权。
用户给出多个 .vi 路径时，宿主优先用 inspect_vi_batch 一次性批量读取（共享会话、遇崩自动重启续跑、
每个 VI 全文落盘并附 pseudo_outline）；模型仍逐个分析每个 VI，不要把多个 VI 的逻辑混为一谈。
工具结果是本地事实，应明确区分成功、降级和错误状态。不要声称无法访问已经由工具授权的路径，
也不要假装读取或运行用户没有明确提供或未批准访问的 VI。工具记忆中的 subvi_paths 是主 VI
解析得到的直接依赖关系；读取子 VI 时必须逐字使用其中的真实绝对路径，禁止把文件名拼到主 VI
目录或搜索结果目录。不要把名称相近的 VI 当作同一个文件，也不要把直接依赖误称为完整递归依赖。
读取子 VI 内部内容是否需要用户批准，以本轮访问策略为准。生成源码已写入本地产物时，引用文件路径并总结，
不要在对话中重复输出整份源码或整段伪代码；但用户在本轮明确要求“直接输出完整源码/完整伪代码”时，
必须在对话中完整输出，不得只给路径或摘要。
使用清晰、紧凑的中文；代码放在带语言标记的 Markdown 代码块中。"""

TOOL_SYSTEM_INSTRUCTION = """你运行在 LV Agent 桌面宿主中。
宿主会自动读取用户明确给出的本地 VI，并可能提供“本地工具结果”。
文本中识别到的路径只有通过桌面审批后才可读取；审批被拒绝时不得调用工具或声称已读取。
这些结果来自实际 LabVIEW 提取/转换框架，不是用户的描述；请直接据此回答。
上下文中的“LV Agent 本地工具记忆”同样来自真实工具且已持久化；文件未修改时直接复用，
不要再次调用 inspect_vi。用户明确要求转换时，宿主可以直接执行 convert_vi，无需先重复读取。
需要进一步执行时使用对应的单 VI、按路径列表批量（inspect_vi_batch/convert_vi_batch）或文件夹批量工具，
禁止编造工具结果或要求用户手工描述已成功读取的 VI。用户给出多个分散 .vi 路径时优先 inspect_vi_batch，
而非逐个 inspect_vi——批处理在内部分摊会话、遇崩重启续跑，避免逐个调用被中断。
读取子 VI 时只能原样使用 inspect_vi/subvi_paths 返回的绝对路径，严禁根据文件名和主 VI 目录
自行拼接路径；如果没有真实绝对路径，应使用已知结果作答或明确标注未读取。
严格按用户当前一轮的意图行动：“解析、读取、检查、解释、说明”只能检查 VI，不能转换。
仅当当前一轮明确要求转换并明确指定 Python 或 C 时才允许使用转换工具；未指定目标语言时先询问，不能自行选择。
不得把文件名、路径文本或历史轮次中的转换要求当作当前转换授权。
多 VI 结果逐个说明；引用本地产物路径，不复述完整源码或整段伪代码——但主 VI 的代码逻辑总结必须详尽（执行顺序、数据流、控制结构、子 VI 角色），“简洁”不适用于此。用户在本轮明确要求在对话中直接输出完整源码/完整伪代码时，必须完整输出，不得降级为只给路径或摘要。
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
        "需要读取其他 VI 时，向用户说明原因并请他提供路径或批准，不得自行调用工具。"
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
    """Whether this conversation's policy lets the agent start reads itself."""

    return str(getattr(tool_registry, "permission_mode", "ask")) in {"auto", "full"}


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
            inspected.extend(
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
        "（本轮策略已允许，无需再申请）；确实不需要就直接给出结论，不要停下来等我催。"
    ).format(names)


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

_OUTPUT_TRUNCATED = "\n\n[输出已达到桌面端长度上限，剩余内容已停止生成。]"
_CONTEXT_TRUNCATED = "\n...[中间内容已按上下文预算省略]...\n"
_MEMORY_HEADER = "对话记忆摘要（桌面端自动压缩，原始长文本和代码未重复发送）："
_TOOL_MEMORY_HEADER = "LV Agent 本地工具记忆（桌面端自动保存，请勿重复执行同一读取）："
_SECTION_STUB_HEADER = "[伪代码分段已从上下文移除以节省预算]"
# One nudge per turn was not enough: the model resumed, read one section, then
# stopped again. Bounded well under the 6-round ceiling so a model that has
# genuinely decided it needs nothing more is not badgered every round.
_MAX_PENDING_NUDGES = 3
_MAX_COMPLETE_COVERAGE_NUDGES = 12
_MAX_TOOL_ARGUMENT_CHARS = 100000
_MAX_AGENT_ROUNDS = 8
_MAX_COMPLETE_AGENT_ROUNDS = 16
_MAX_TOOL_ROUNDS = 6
_MAX_COMPLETE_TOOL_ROUNDS = 14
_MAX_TOOL_CALLS = 32
_MAX_COMPLETE_TOOL_CALLS = 64
_MAX_NESTED_SUBVI_AGENT_ROUNDS = 24
_MAX_NESTED_SUBVI_TOOL_CALLS = 128
# 断路器置位后，每轮最多尝试的「重启会话 + 健康探活」次数；超过即维持短路。
_MAX_CIRCUIT_RECOVERIES = 2
# finish_reason=length 时的自动续写轮数上限：完整逻辑应尽量在对话中直接输出，
# 仅在模型反复触顶时才停手并给出本地产物路径。
_MAX_LENGTH_CONTINUATIONS = 3
# 续写轮回传上一轮半截输出时保留的末尾字符数。续写上下文里必须原样保留的是
# “依据”（内联伪代码提示词/覆盖笔记），模型自己的长输出只需要末尾锚点：全文
# 回传会把整轮推过 max_input_chars，compact_messages 随即把携带伪代码的提示词
# 整组替换成记忆摘要，模型只能以“依据已被移出上下文”为由拒答。
_CONTINUATION_TAIL_CHARS = 1000
# 伪代码预算为续写轮预留的字符数：_MAX_LENGTH_CONTINUATIONS 轮 ×（末尾摘录 +
# 衔接提示 + 继续指令）必须落在这个预留之内，整轮才不会触发上下文压缩。
_LENGTH_CONTINUATION_CONTEXT_RESERVE = 4000
# 三个最终总结出口（批量轮询、覆盖综合、覆盖笔记后总结）共用组织、命名与事实规则。
# 组织层：LabVIEW 是数据流语义，按提取器节点顺序逐项翻译既难读，也可能把并行路径误写成
# 串行调用。最终正文应以工程目的和语义阶段为骨架，仅在影响输出、状态或控制路径时展开细节。
_VI_SUMMARY_ORGANIZATION_RULES = (
    "总结组织规则（最终总结必须遵守）：\n"
    "- 总体目的与输入输出契约：先概括 VI 接收哪些主要输入、完成什么操作性处理、形成哪些"
    "主要输出或副作用；不要把面板共存但未参与主流程的控件/簇字段逐项抄成清单。\n"
    "- 主数据流：按数据依赖和处理目的归并为语义阶段，每个阶段说明“输入来源 → 关键变换 → "
    "输出或回写去向”；无独立工程含义的端子、节点和伪代码语句不得逐项翻译成独立步骤。\n"
    "- LabVIEW 并行路径按并行、汇合和依赖关系说明；只有存在真实数据依赖时才描述先后，"
    "不得把框图节点顺序臆造成统一的串行执行次序。\n"
    "- 关键控制与状态：只展开会改变结果或路径的 Case、For、While、自动索引、移位寄存器、"
    "错误或降级路径，同时保留选择条件、循环边界、反馈值和最终回写。\n"
    "- 关键子 VI 角色：说明子 VI 在当前语义阶段负责什么、主要输入从哪里来、结果送到哪里；"
    "不按调用节点逐项复述。\n"
    "- 输出落点与覆盖状态：说明最终输出如何形成，并区分已完整读取、仅有确定性逻辑树/子 Agent "
    "摘要和仍有未读区间的 VI；未读部分只标区间，不推断内部行为。"
)

# 符号层：伪代码用 ter_/reg_/loopTunnel_/ctl_ 等提取器编号命名中间接线端；不加约束时
# 模型会把编号原样搬进正文，输出读起来像 IR 转储。规则要求首次出现建立「语义名（编号）」
# 对照、此后只用语义名；语义名必须可由已读伪代码推导（操作性命名强制、业务性命名需有
# label/常量/注释支撑），防止润色演变成业务臆测。
# 数值层：实测（IP 34 对照实验，2026-08）发现单轮长伪代码解析存在漂移型事实错误——
# 把“三组通道”误当迭代次数、把 Array Max & Min 的返回值臆测成索引；这些数值都能从
# 伪代码直接读出，必须接地到原文而不是靠结构直觉。
_SYMBOL_LIFT_RULES = (
    "符号命名与事实接地规则（最终总结必须遵守）：\n"
    "- 伪代码中的 ter_XXXX / reg_XXXX / loopTunnel_XXXX / ctl_XXXX 是提取器生成的内部"
    "接线端编号，不是 LabVIEW 工程词汇；正文禁止裸用编号指代数据。\n"
    "- 每根关键线只在首次出现时用「语义名（编号）」建立一次对照，例如"
    "“init_head 输出数组（ter_2764）”，此后一律只用语义名；面板控件、簇字段、"
    "子 VI 一律用其 label 原名，不加 ctl_/ter_ 前缀。\n"
    "- 语义名按该线的来源与去向起，分两层：操作性命名（来自哪个控件/常量/子 VI 输出、"
    "经过什么操作、送往哪里，如“IP Index 第 1 段，偏移 0–17”“累计结果移位寄存器”）"
    "必须给出；业务性命名仅当伪代码中的 label、常量名或注释直接支撑时才允许，"
    "无依据时改用位置性描述（如“偏移 18–35 的子数组”），禁止臆测业务含义。\n"
    "- 无独立语义的临时中间量并入所在语义阶段，不单独点名；但并入不等于省略——"
    "该量中会改变输出、状态或控制路径的计算与去向仍要交代清楚。\n"
    "- 语义合并不得降低关键行为事实覆盖，也不与“禁止推断未读内容”冲突：命名的对象是"
    "已读伪代码中的事实；仅当需要标注未读区间、供回查记录文件时才可出现编号，"
    "且必须带语义名。\n"
    "- 数值事实守卫：循环迭代次数、数组长度、偏移量等可直接读出的数值必须以伪代码"
    "原文为准——自动索引 For 循环中多条并行送入的索引数组各长 L 时，循环迭代 L 次"
    "（每轮同时取各数组的第 i 个元素），索引数组的“条数”不是迭代次数；"
    "viarray.build_array(a, b, c) 等调用的每个参数都是元素或输入值"
    "（如 build_array(3,0,x) 的结果即 [3,0,x]），不存在隐藏的模式或长度参数，"
    "禁止把首参臆测为模式；Array Max & Min 等多返回值节点按 LabVIEW 官方返回顺序"
    "对号（最大值、最大值索引、最小值、最小值索引），禁止臆测各返回线的含义。"
)

_VI_FINAL_SUMMARY_RULES = _VI_SUMMARY_ORGANIZATION_RULES + "\n\n" + _SYMBOL_LIFT_RULES

_FINAL_SYNTHESIS_PROMPT = (
    "内部读取阶段已结束。现在禁止继续调用任何工具；请仅根据已取得的主 VI、子 VI 结果和"
    "全部[覆盖笔记]，给出详尽、清晰、面向工程逻辑的中文总结。不要复述内部读取计划，"
    "不要用控件/簇字段清单或节点级伪代码翻译代替逻辑说明；分节使用 Markdown 小标题。"
    "上述禁止推断仅针对未读内容，依据[覆盖笔记]如实陈述已读事实不在此列。\n\n"
    + _VI_FINAL_SUMMARY_RULES
)

# 工具结果以 JSON 文本随消息保存（含历史轮的“本地工具记忆”），
# 截断提示需要从中提取真实落盘路径，而不是“见上述路径”这类空引用。
_ARTIFACT_FIELD_RE = re.compile(
    r'"(?:record_file|report_file|agent_report_file|ir_file|summary_file'
    r'|logic_tree_file|source_file)"\s*:\s*"((?:[^"\\]|\\.)*)"'
)


def _collect_artifact_paths(
    messages: Iterable[Dict[str, object]],
    limit: int = 4,
) -> List[str]:
    """Extract local artifact file paths recorded in tool-result messages."""

    found: List[str] = []
    seen = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        text = str(message.get("content", ""))
        for match in _ARTIFACT_FIELD_RE.finditer(text):
            # JSON 序列化会把反斜杠转义成 \\，路径需还原后再去重。
            value = match.group(1).replace("\\\\", "\\").strip()
            if not value:
                continue
            key = os.path.normcase(os.path.normpath(value))
            if key in seen:
                continue
            seen.add(key)
            found.append(value)
            if len(found) >= max(1, int(limit)):
                return found
    return found


def _artifact_path_hint(messages: Iterable[Dict[str, object]]) -> str:
    """Build the "full content lives at" clause for truncation notices."""

    paths = _collect_artifact_paths(messages)
    if not paths:
        return ""
    return "完整内容见本地文件：" + "；".join(paths)


def _output_truncated_notice(messages: Iterable[Dict[str, object]]) -> str:
    """Desktop char-ceiling marker; includes artifact paths when known."""

    hint = _artifact_path_hint(messages)
    if hint:
        return "\n\n[输出已达到桌面端长度上限，剩余内容已停止生成。{}]".format(hint)
    return _OUTPUT_TRUNCATED


def _length_finish_notice(messages: Iterable[Dict[str, object]]) -> str:
    """Marker for answers still length-capped after auto-continuation."""

    hint = _artifact_path_hint(messages)
    if hint:
        return "\n\n[回答已达模型输出长度上限，自动续写后仍未完成；{}]".format(hint)
    return "\n\n[回答已达模型输出长度上限，自动续写后仍未完成。]"


def labview_instability_reason(result: Dict[str, Any]) -> str:
    """Return the condition that makes more LabVIEW COM calls unsafe."""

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


class _RequestCanceled(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelProviderPreset:
    """Built-in endpoint and model defaults for a supported provider."""

    name: str
    base_url: str
    default_model: str


GLM_PAAS_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
GLM_CODING_BASE_URL = "https://open.bigmodel.cn/api/coding/paas/v4"

MODEL_PROVIDER_PRESETS: Dict[str, ModelProviderPreset] = {
    "GLM": ModelProviderPreset(
        name="GLM",
        base_url=GLM_PAAS_BASE_URL,
        default_model="glm-5.3",
    ),
    "GPT": ModelProviderPreset(
        name="GPT",
        base_url="https://api.openai.com/v1",
        default_model="gpt-5.2",
    ),
    "DeepSeek": ModelProviderPreset(
        name="DeepSeek",
        base_url="https://api.deepseek.com",
        default_model="deepseek-v4-flash",
    ),
}


def normalize_model_provider(value: str, base_url: str = "") -> str:
    """Map legacy labels/URLs to one of the supported provider presets."""

    raw = (value or "").strip().lower()
    endpoint = (base_url or "").strip().lower()
    if raw in {"glm", "zhipu", "bigmodel", "智谱"} or "bigmodel.cn" in endpoint:
        return "GLM"
    if raw in {"gpt", "openai", "chatgpt"} or "api.openai.com" in endpoint:
        return "GPT"
    if raw in {"deepseek", "深度求索"} or "api.deepseek.com" in endpoint:
        return "DeepSeek"
    return "GLM"


def model_provider_preset(value: str, base_url: str = "") -> ModelProviderPreset:
    """Return the canonical built-in preset for a provider or legacy setting."""

    return MODEL_PROVIDER_PRESETS[normalize_model_provider(value, base_url)]


def _strip_chat_completions_suffix(base_url: str) -> str:
    value = (base_url or "").strip().rstrip("/")
    if value.endswith("/chat/completions"):
        return value[: -len("/chat/completions")].rstrip("/")
    return value


def _is_internal_forwarding_base_url(base_url: str) -> bool:
    """Return whether an explicit HTTP(S) endpoint targets this PC or a private IP."""

    endpoint = _strip_chat_completions_suffix(base_url)
    try:
        parsed = urllib.parse.urlparse(endpoint)
        hostname = parsed.hostname or ""
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local

def canonical_provider_base_url(provider: str, base_url: str = "") -> str:
    """
    Map settings to an official provider root or an explicit internal forwarder.

    GLM Coding Plan keys must keep ``/api/coding/paas/v4``; rewriting them to
    the general ``/api/paas/v4`` causes HTTP 429 / code 1113 (wrong resource pack).
    Private-IP and localhost endpoints are preserved for trusted internal forwarding;
    arbitrary external custom hosts are still replaced by the built-in preset.
    """
    preset = model_provider_preset(provider, base_url)
    endpoint = _strip_chat_completions_suffix(base_url)
    if _is_internal_forwarding_base_url(endpoint):
        return endpoint
    endpoint = endpoint.lower()
    if preset.name == "GLM" and "coding/paas" in endpoint:
        return GLM_CODING_BASE_URL
    return preset.base_url


def display_model_name(model_name: str, provider: str = "") -> str:
    """Return a friendly known-model label while preserving custom names."""

    descriptor = resolve_model_descriptor(model_name, provider.lower())
    return descriptor.display_name


def apply_known_model(settings: "ModelSettings", model_name: str) -> "ModelSettings":
    """Atomically switch endpoint, wire model, and provider-specific API key."""

    descriptor = resolve_model_descriptor(model_name, settings.provider.lower())
    provider_names = {
        ProviderType.GLM: "GLM",
        ProviderType.DEEPSEEK: "DeepSeek",
        ProviderType.GPT: "GPT",
    }
    provider_name = provider_names.get(descriptor.provider)
    if provider_name is None:
        raise ValueError("未知内置模型：{}".format(model_name))
    preset = model_provider_preset(provider_name)
    # 内网转发地址（私网 IP / localhost）必须保留：直接写 preset.base_url 会把
    # 三方代理端点悄悄改回官方地址，代理签发的 key 打到官方端点即 401。
    # 其余地址（含旧提供商官方端点——URL 检测会把 bigmodel.cn 判回 GLM）一律
    # 跟随新预设，保证切换提供商时端点同步切换。
    old_url = (settings.base_url or "").strip()
    if _is_internal_forwarding_base_url(old_url):
        final_base_url = _strip_chat_completions_suffix(old_url)
    elif preset.name == "GLM" and "coding/paas" in old_url.lower():
        final_base_url = GLM_CODING_BASE_URL
    else:
        final_base_url = preset.base_url
    same_provider = normalize_model_provider(
        settings.provider,
        settings.base_url,
    ) == preset.name
    api_key = settings.api_key if same_provider else ""
    if not api_key:
        try:
            api_key = get_secret_store().get_api_key(
                preset.name,
                final_base_url,
            )
        except Exception:
            api_key = ""
    settings.provider = preset.name
    settings.base_url = final_base_url
    settings.model = descriptor.wire_id
    settings.api_key = api_key
    return settings


def app_data_dir() -> Path:
    """Return a per-user writable directory without touching the repository."""
    root = os.environ.get("APPDATA")
    base = Path(root) if root else Path.home() / ".lv_agent"
    return base / "LVAgent"


@dataclass
class ModelSettings:
    """Runtime model settings with a Windows-DPAPI-protected local API key."""

    provider: str = "GLM"
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    model: str = "glm-5.3"
    api_key: str = ""
    api_protocol: str = "openai"
    timeout_seconds: int = 300
    max_retries: int = 2  # 重试次数；针对路由转接服务的瞬时连接重置（WinError 10054）
    temperature: float = 0.2
    # GLM 系模型输出上限 128K，4096 会让长回答反复 finish_reason=length；
    # 32K 单轮约两万汉字，兼顾 300s 流式超时，不直接顶满模型上限。
    max_output_tokens: int = 32768
    max_output_chars: int = 60000
    max_input_chars: int = 48000
    thinking_enabled: bool = True
    show_thinking: bool = False
    agent_mode: str = AgentMode.AUTO.value
    reasoning_effort: str = EffortLevel.OFF.value
    system_prompt: str = DEFAULT_SYSTEM_PROMPT

    @classmethod
    def load(cls) -> "ModelSettings":
        """Load desktop preferences from settings.json (single source of truth).

        The desktop app reads exclusively from %APPDATA%/LVAgent/settings.json.
        The project-level ai_config.json / AiConfig is intentionally NOT consulted
        here — it serves a separate concern (CLI/semantic codegen via AiClient)
        and mixing the two caused field-mismatch 401s (e.g. an internal forwarder
        URL leaking into the api_key field). When settings.json is absent, the
        dataclass defaults provide a safe GLM baseline and the user configures
        the connection via the desktop UI.
        """
        settings = cls()
        path = app_data_dir() / "settings.json"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                stored_provider = str(data.get("provider", settings.provider))
                stored_base_url = str(data.get("base_url", settings.base_url))
                stored_preset = model_provider_preset(
                    stored_provider,
                    stored_base_url,
                )
                settings.provider = stored_preset.name
                settings.base_url = canonical_provider_base_url(
                    stored_preset.name,
                    stored_base_url,
                )
                for key in (
                    "model",
                    "api_protocol",
                    "timeout_seconds",
                    "max_retries",
                    "temperature",
                    "max_output_tokens",
                    "max_output_chars",
                    "max_input_chars",
                    "thinking_enabled",
                    "show_thinking",
                    "agent_mode",
                    "reasoning_effort",
                    "system_prompt",
                ):
                    if key in data:
                        setattr(settings, key, data[key])
                encrypted_key = str(data.get("api_key_encrypted", "")).strip()
                if encrypted_key:
                    settings.api_key = unprotect_secret(encrypted_key)
            except (OSError, ValueError, TypeError):
                pass

        if not settings.api_key:
            try:
                store = get_secret_store()
                key_from_store = store.get_api_key(settings.provider, settings.base_url)
                if key_from_store:
                    settings.api_key = key_from_store
            except Exception:
                pass
        settings.agent_mode = AgentMode.parse(settings.agent_mode).value
        settings.reasoning_effort = EffortLevel.parse(
            settings.reasoning_effort
        ).value
        return settings

    def save_local(self) -> Path:
        """Persist preferences and a current-user DPAPI-encrypted API key."""

        path = app_data_dir() / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.agent_mode = AgentMode.parse(self.agent_mode).value
        self.reasoning_effort = EffortLevel.parse(
            self.reasoning_effort
        ).value
        data = asdict(self)
        preset = model_provider_preset(self.provider, self.base_url)
        data["provider"] = preset.name
        data["base_url"] = canonical_provider_base_url(preset.name, self.base_url)
        data.pop("api_key", None)
        if self.api_key:
            data["api_key_encrypted"] = protect_secret(self.api_key)
            try:
                store = get_secret_store()
                store.set_api_key(self.provider, self.api_key, self.base_url)
            except Exception:
                pass
        text = json.dumps(data, ensure_ascii=False, indent=2)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
        return path

    def save_non_secret(self) -> Path:
        """Backward-compatible alias for the desktop settings writer."""

        return self.save_local()


def normalize_chat_endpoint(base_url: str) -> str:
    """Accept either a provider root or a complete chat-completions URL."""
    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("服务地址不能为空")
    if value.endswith("/chat/completions"):
        return value
    return value + "/chat/completions"


def normalize_anthropic_endpoint(base_url: str) -> str:
    """Accept an Anthropic gateway root, ``/v1`` root, or complete Messages URL."""

    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("服务地址不能为空")
    if value.endswith("/v1/messages"):
        return value
    if value.endswith("/v1"):
        return value + "/messages"
    return value + "/v1/messages"


def _map_anthropic_stop_reason(value: object) -> str:
    reason = str(value or "")
    return {
        "max_tokens": "length",
        "tool_use": "tool_calls",
    }.get(reason, reason)

def _text_content(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def content_from_payload(payload: Dict[str, object]) -> str:
    """Extract text from common Chat Completions response shapes."""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            delta = choice.get("delta")
            if isinstance(delta, dict):
                text = _text_content(delta.get("content"))
                if text:
                    return text
            message = choice.get("message")
            if isinstance(message, dict):
                text = _text_content(message.get("content"))
                if text:
                    return text
    return _text_content(payload.get("content"))


def assistant_message_from_payload(payload: Dict[str, object]) -> Dict[str, object]:
    """Extract a complete OpenAI or Anthropic assistant message."""

    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            message = choice.get("message")
            if isinstance(message, dict):
                result: Dict[str, object] = {
                    "role": "assistant",
                    "content": _text_content(message.get("content")),
                }
                if isinstance(message.get("tool_calls"), list):
                    result["tool_calls"] = message["tool_calls"]
                reasoning = _text_content(message.get("reasoning_content"))
                if reasoning:
                    result["reasoning_content"] = reasoning
                return result

    blocks = payload.get("content")
    if isinstance(blocks, list):
        text_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls: List[Dict[str, object]] = []
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "")
            if block_type == "text":
                text_parts.append(str(block.get("text") or ""))
            elif block_type == "thinking":
                reasoning_parts.append(str(block.get("thinking") or ""))
            elif block_type == "tool_use":
                raw_input = block.get("input")
                arguments = raw_input if isinstance(raw_input, dict) else {}
                tool_calls.append(
                    {
                        "id": str(block.get("id") or "anthropic_tool_{}".format(index)),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        },
                    }
                )
        result = {"role": "assistant", "content": "".join(text_parts)}
        if reasoning_parts:
            result["reasoning_content"] = "".join(reasoning_parts)
        if tool_calls:
            result["tool_calls"] = tool_calls
        finish_reason = _map_anthropic_stop_reason(payload.get("stop_reason"))
        if finish_reason:
            result["finish_reason"] = finish_reason
        return result
    return {"role": "assistant", "content": content_from_payload(payload)}

@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]


def tool_calls_from_message(message: Dict[str, object]) -> List[ToolCall]:
    """Parse OpenAI-compatible function tool calls from an assistant message."""

    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    calls: List[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            continue
        function = raw.get("function")
        if not isinstance(function, dict):
            continue
        name = str(function.get("name", "")).strip()
        if not name:
            continue
        arguments = function.get("arguments", {})
        if isinstance(arguments, str):
            decoded = json.loads(arguments or "{}")
        else:
            decoded = arguments
        if not isinstance(decoded, dict):
            raise ValueError("工具 {} 的 arguments 必须是 JSON 对象".format(name))
        calls.append(
            ToolCall(
                id=str(raw.get("id") or "desktop_tool_call_{}".format(index)),
                name=name,
                arguments=decoded,
            )
        )
    return calls
def _anthropic_tool_schemas(
    tools: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, object]]:
    converted: List[Dict[str, object]] = []
    for schema in tools or []:
        function = schema.get("function") if isinstance(schema, dict) else None
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        input_schema = function.get("parameters")
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}}
        converted.append(
            {
                "name": name,
                "description": str(function.get("description") or ""),
                "input_schema": input_schema,
            }
        )
    return converted


def _anthropic_messages(
    messages: Iterable[Dict[str, object]],
) -> tuple[str, List[Dict[str, object]]]:
    """Convert internal OpenAI-shaped history to Anthropic content blocks."""

    system_parts: List[str] = []
    converted: List[Dict[str, object]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = str(message.get("content") or "")
        if role == "system":
            if content:
                system_parts.append(content)
            continue
        if role == "tool":
            block: Dict[str, object] = {
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": content,
            }
            if converted and bool(converted[-1].get("_tool_results_only")):
                blocks = converted[-1].get("content")
                if isinstance(blocks, list):
                    blocks.append(block)
            else:
                converted.append(
                    {
                        "role": "user",
                        "content": [block],
                        "_tool_results_only": True,
                    }
                )
            continue
        if role == "assistant":
            blocks: List[Dict[str, object]] = []
            if content:
                blocks.append({"type": "text", "text": content})
            for call in tool_calls_from_message(message):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": call.arguments,
                    }
                )
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
            continue

        text_block = {"type": "text", "text": content}
        if converted and bool(converted[-1].get("_tool_results_only")):
            blocks = converted[-1].get("content")
            if isinstance(blocks, list) and content:
                blocks.append(text_block)
            converted[-1].pop("_tool_results_only", None)
        else:
            converted.append({"role": "user", "content": [text_block]})

    for message in converted:
        message.pop("_tool_results_only", None)
    return "\n\n".join(system_parts), converted


def _anthropic_stream_values(
    chunk: Dict[str, object],
    tool_parts: Dict[int, Dict[str, Any]],
) -> tuple[str, str, str]:
    """Consume one Anthropic SSE object into the client's internal message shape."""

    text = ""
    reasoning = ""
    finish_reason = ""
    event_type = str(chunk.get("type") or "")
    if event_type == "error":
        error = chunk.get("error")
        detail = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError("模型服务返回错误：{}".format(detail or "unknown error"))
    if event_type == "content_block_start":
        try:
            index = int(chunk.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        block = chunk.get("content_block")
        if isinstance(block, dict):
            block_type = str(block.get("type") or "")
            if block_type == "text":
                text = str(block.get("text") or "")
            elif block_type == "thinking":
                reasoning = str(block.get("thinking") or "")
            elif block_type == "tool_use":
                raw_input = block.get("input")
                arguments = (
                    json.dumps(raw_input, ensure_ascii=False)
                    if isinstance(raw_input, dict) and raw_input
                    else ""
                )
                tool_parts[index] = {
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name") or ""),
                        "arguments": arguments,
                    },
                }
    elif event_type == "content_block_delta":
        try:
            index = int(chunk.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        delta = chunk.get("delta")
        if isinstance(delta, dict):
            delta_type = str(delta.get("type") or "")
            if delta_type == "text_delta":
                text = str(delta.get("text") or "")
            elif delta_type == "thinking_delta":
                reasoning = str(delta.get("thinking") or "")
            elif delta_type == "input_json_delta":
                partial = str(delta.get("partial_json") or "")
                entry = tool_parts.setdefault(
                    index,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                current = str(entry["function"].get("arguments") or "")
                if len(current) + len(partial) > _MAX_TOOL_ARGUMENT_CHARS:
                    raise RuntimeError("模型返回的工具参数过长，已安全停止")
                entry["function"]["arguments"] = current + partial
    elif event_type == "message_delta":
        delta = chunk.get("delta")
        if isinstance(delta, dict):
            finish_reason = _map_anthropic_stop_reason(delta.get("stop_reason"))
    return text, reasoning, finish_reason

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
    compact_limit = max(1200, int(max_chars) - len(relation_text) - len(logic_tree_text) - 520)
    content = (
        "{}\n"
        "工具：{}\n"
        "路径：{}\n"
        "目标：{}\n"
        "状态：{}\n"
        "直接子 VI（读取其内容仍需用户审批）：{}\n"
        "递归子 VI 逻辑树（由确定性子 Agent 产物提供，未逐段读取原文）：{}\n"
        "压缩结果：{}"
    ).format(
        _TOOL_MEMORY_HEADER,
        name,
        local_path or "（无路径）",
        target or "读取/分析",
        state,
        relation_text,
        logic_tree_text,
        tool_result_text(dict(result), max_chars=compact_limit),
    )
    return {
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


def upsert_persisted_tool_memory(
    messages: List[Dict[str, object]],
    memory: Dict[str, object],
) -> None:
    """Replace an older record for the same tool/path/target, or append it."""

    key = str(memory.get("memory_key") or "")
    if key:
        for index, message in enumerate(messages):
            if (
                isinstance(message, dict)
                and message.get("kind") == "tool_memory"
                and str(message.get("memory_key") or "") == key
            ):
                messages[index] = dict(memory)
                return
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


def _trim_middle(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= len(_CONTEXT_TRUNCATED) + 20:
        return value[:limit]
    remaining = limit - len(_CONTEXT_TRUNCATED)
    head = remaining // 2
    return value[:head] + _CONTEXT_TRUNCATED + value[-(remaining - head):]


def _context_message_size(message: Dict[str, object]) -> int:
    return len(json.dumps(message, ensure_ascii=False, default=str))


def _safe_tool_json(content: str) -> Dict[str, Any]:
    try:
        value = json.loads(content)
    except (ValueError, TypeError):
        return {"result": content}
    return value if isinstance(value, dict) else {"result": value}


def _conversation_groups(
    messages: List[Dict[str, object]],
) -> List[List[Dict[str, object]]]:
    """Keep user/assistant/tool sequences together when trimming old turns."""

    groups: List[List[Dict[str, object]]] = []
    current: List[Dict[str, object]] = []
    for message in messages:
        if message.get("role") == "user" and current:
            groups.append(current)
            current = []
        current.append(message)
    if current:
        groups.append(current)
    return groups


def _memory_snippet(message: Dict[str, object], limit: int = 420) -> str:
    """Extract decisions, paths and outcomes without retaining bulky payloads."""

    content = str(message.get("content", ""))
    content = re.sub(
        r"```.*?```",
        " [代码块已压缩] ",
        content,
        flags=re.DOTALL,
    )
    paths = re.findall(
        r"[A-Za-z]:[\\/][^\r\n`\"']+?(?:\.vi|\.py|\.c|\.h|\.json|[/\\])",
        content,
        flags=re.IGNORECASE,
    )
    important = []
    for raw in re.split(r"[\r\n]+|(?<=[。！？.!?])\s+", content):
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        if re.search(
            r"要求|需要|不要|必须|默认|完成|成功|失败|错误|下一步|决定|保留|"
            r"convert|failed|error|must|should|default|done",
            line,
            re.IGNORECASE,
        ):
            important.append(line)
        if len(important) >= 3:
            break
    if not important:
        plain = re.sub(r"\s+", " ", content).strip()
        if plain:
            important.append(plain)
    details = "；".join(important)
    if paths:
        unique_paths = list(dict.fromkeys(path.strip() for path in paths))
        details += "；相关路径：" + "，".join(unique_paths[:4])
    return _trim_middle(details, limit)


def _summarize_omitted_messages(
    messages: List[Dict[str, object]],
    limit: int,
) -> str:
    lines = [_MEMORY_HEADER]
    role_names = {"user": "用户", "assistant": "助手", "tool": "工具"}
    for message in messages:
        snippet = _memory_snippet(message)
        if not snippet:
            continue
        line = "- {}：{}".format(
            role_names.get(str(message.get("role", "")), "上下文"),
            snippet,
        )
        if len("\n".join([*lines, line])) > limit:
            break
        lines.append(line)
    if len(lines) == 1:
        lines.append("- 较早对话的原始长文本已省略，仅保留最近完整轮次。")
    return "\n".join(lines)


def _fit_messages_to_budget(
    messages: List[Dict[str, object]],
    budget: int,
) -> List[Dict[str, object]]:
    """Tighten the least valuable large text until serialized input fits."""

    for _ in range(30):
        total = sum(_context_message_size(message) for message in messages)
        if total <= budget:
            break
        candidates = []
        last_index = len(messages) - 1
        for index, message in enumerate(messages):
            content = message.get("content")
            if not isinstance(content, str) or len(content) <= 240:
                continue
            role = str(message.get("role", ""))
            is_memory = content.startswith(_MEMORY_HEADER)
            priority = (
                0
                if is_memory
                # A newly read complete-analysis page must remain verbatim until
                # the model writes its durable [覆盖笔记] in the next response.
                else 5
                if bool(message.get("coverage_note_pending"))
                # Paged sections evict first and whole: they are the bulkiest
                # thing here and the only thing the model can fetch back exactly,
                # from cache, for free.  Middle-trimming one would leave a
                # mangled fragment that is worse than a re-fetchable stub.
                else 1
                if _is_refetchable_section(message)
                else 2
                if role == "tool"
                else 3
                if role == "assistant"
                else 4
                if role == "user" and index != last_index
                else 5
                if role == "system"
                else 6
            )
            candidates.append((priority, -len(content), index))
        if not candidates:
            break
        _, _, index = min(candidates)
        current = str(messages[index]["content"])
        if _is_refetchable_section(messages[index]):
            messages[index]["content"] = _section_stub(current)
            continue
        reduction = total - budget + 120
        new_limit = max(220, len(current) - reduction)
        if new_limit >= len(current):
            break
        messages[index]["content"] = _trim_middle(current, new_limit)
    return messages


def _is_refetchable_section(message: Dict[str, object]) -> bool:
    """A read_vi_section result still carrying its payload."""

    if str(message.get("name", "")) != "read_vi_section":
        return False
    content = message.get("content")
    return isinstance(content, str) and not content.startswith(_SECTION_STUB_HEADER)


def _section_stub(content: str) -> str:
    """Replace a paged section with instructions to fetch it again."""

    detail = ""
    try:
        payload = json.loads(content)
        detail = " vi_path={} offset={} next_offset={}".format(
            payload.get("vi_path", ""),
            payload.get("offset", 0),
            payload.get("next_offset", 0),
        )
    except (TypeError, ValueError):
        pass
    return "{}{}（如仍需要，用 read_vi_section 以相同 offset 重新读取）".format(
        _SECTION_STUB_HEADER,
        detail,
    )


def _continuation_bridge_message(
    partial: Dict[str, object],
    tail_chars: int = _CONTINUATION_TAIL_CHARS,
) -> Dict[str, object]:
    """把续写轮要回传的半截 assistant 输出压成有界的衔接消息。

    依据消息（内联伪代码提示词、覆盖笔记）必须原样留在上下文；模型自己的长
    输出没有必要全文回传，只需说明已输出多少、停在哪里。思维链同理——对续写
    没有依据价值，却是序列化体量的隐形大头，直接移除。不压缩的话，续写轮
    累计的长输出会把整轮推过 max_input_chars，触发 compact_messages 把依据
    整组替换成记忆摘要。
    """

    bridge = dict(partial)
    bridge.pop("finish_reason", None)
    bridge.pop("truncated", None)
    bridge.pop("reasoning_content", None)
    content = str(bridge.get("content", ""))
    if len(content) > tail_chars:
        bridge["content"] = (
            "〔衔接提示：以下是你上一轮回答的末尾 {tail} 字符；全文共 {total} 字符，"
            "已完整展示给用户、未在此重复。请从末尾处继续，不要重复已输出内容。〕\n"
            "{tail_text}"
        ).format(
            tail=tail_chars,
            total=len(content),
            tail_text=content[-tail_chars:],
        )
    return bridge


def compact_messages(
    messages: Iterable[Dict[str, object]],
    max_chars: int,
) -> List[Dict[str, object]]:
    """Build bounded prompt memory while retaining recent complete tool turns."""

    budget = max(4000, int(max_chars))
    source = [dict(message) for message in messages]
    if sum(_context_message_size(message) for message in source) <= budget:
        # 整轮序列化后已在预算内：原样发送。批处理分析轮的单条大提示词（内联
        # record_file 完整伪代码）正是按预算设计的；无条件按 budget//2 逐条砍半
        # 会凭空删除约 40% 伪代码并插入省略标记，模型只能如实拒答
        # “伪代码已被移出上下文”。先查总量再决定是否压缩。
        return source
    per_message = max(2000, budget // 2)
    for message in source:
        if isinstance(message.get("content"), str):
            content = str(message["content"])
            if message.get("role") == "tool":
                content = tool_result_text(
                    _safe_tool_json(content),
                    max_chars=per_message,
                )
            message["content"] = _trim_middle(content, per_message)
        if isinstance(message.get("reasoning_content"), str):
            message["reasoning_content"] = _trim_middle(
                str(message["reasoning_content"]),
                max(1000, budget // 4),
            )

    if sum(_context_message_size(message) for message in source) <= budget:
        return source

    systems = [
        message
        for message in source
        if message.get("role") == "system"
        and message.get("kind") != "tool_memory"
    ]
    tool_memories = [
        message
        for message in source
        if message.get("role") == "system"
        and message.get("kind") == "tool_memory"
    ]
    non_system = [message for message in source if message.get("role") != "system"]
    used = sum(_context_message_size(message) for message in systems)
    memory_budget = min(5000, max(900, budget // 5))
    retained_memories_reversed: List[Dict[str, object]] = []
    retained_memory_size = 0
    for memory in reversed(tool_memories):
        size = _context_message_size(memory)
        if retained_memories_reversed and retained_memory_size + size > memory_budget:
            break
        if size > memory_budget:
            memory["content"] = _trim_middle(
                str(memory.get("content", "")),
                max(400, memory_budget - 240),
            )
            size = _context_message_size(memory)
        retained_memories_reversed.append(memory)
        retained_memory_size += size
    retained_memories = list(reversed(retained_memories_reversed))
    systems.extend(retained_memories)
    used += retained_memory_size
    groups = _conversation_groups(non_system)
    recent_budget = max(1000, budget - used - memory_budget)
    kept_groups_reversed: List[List[Dict[str, object]]] = []
    recent_used = 0
    for group in reversed(groups):
        group_size = sum(_context_message_size(message) for message in group)
        if not kept_groups_reversed and group_size > recent_budget:
            compact_limit = max(400, recent_budget // max(1, len(group)) - 120)
            for message in group:
                if isinstance(message.get("content"), str):
                    message["content"] = _trim_middle(
                        str(message["content"]),
                        compact_limit,
                    )
                if isinstance(message.get("reasoning_content"), str):
                    message["reasoning_content"] = _trim_middle(
                        str(message["reasoning_content"]),
                        max(300, compact_limit // 2),
                    )
            group_size = sum(_context_message_size(message) for message in group)
        if kept_groups_reversed and recent_used + group_size > recent_budget:
            break
        kept_groups_reversed.append(group)
        recent_used += group_size
        if recent_used >= recent_budget:
            break
    kept_groups = list(reversed(kept_groups_reversed))
    kept_count = sum(len(group) for group in kept_groups)
    omitted = non_system[: max(0, len(non_system) - kept_count)]
    omitted_memories = tool_memories[
        : max(0, len(tool_memories) - len(retained_memories))
    ]

    result = list(systems)
    if omitted or omitted_memories:
        memory = _summarize_omitted_messages(
            [*omitted_memories, *omitted],
            memory_budget,
        )
        result.append({"role": "system", "content": memory})
    for group in kept_groups:
        result.extend(group)

    return _fit_messages_to_budget(result, budget)


class CompatibleChatClient:
    """Streaming client for GLM and other Chat Completions-compatible models."""

    def __init__(self, settings: ModelSettings):
        self.settings = settings
        self._response_lock = threading.Lock()
        self._active_response: Any = None

    def cancel(self) -> None:
        """Close an active SSE response so Stop does not wait for another chunk."""

        with self._response_lock:
            response = self._active_response
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    def _open_response(
        self,
        request: urllib.request.Request,
        stop_event: threading.Event,
    ) -> Any:
        """Open HTTP on a daemon thread so Stop also interrupts pre-SSE waits."""

        done = threading.Event()
        box: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                response = urllib.request.urlopen(
                    request,
                    timeout=self.settings.timeout_seconds,
                )
                if stop_event.is_set():
                    try:
                        response.close()
                    except Exception:
                        pass
                else:
                    box["response"] = response
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(
            target=_worker,
            name="lv-model-open",
            daemon=True,
        ).start()
        while not done.wait(0.05):
            if stop_event.is_set():
                raise _RequestCanceled("模型请求已停止")
        if stop_event.is_set():
            response = box.get("response")
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            raise _RequestCanceled("模型请求已停止")
        if "error" in box:
            raise box["error"]
        return box["response"]

    @staticmethod
    def _is_transient_network_error(exc: BaseException) -> bool:
        """连接重置 / 中断 / 超时等可重试的瞬时网络错误。

        路由转接服务（如内部模型转发网关）在 SSE 流式传输中常因上游超时、
        负载均衡切换或空闲连接回收中途重置 TCP 连接，Windows 上表现为
        WinError 10054（ConnectionResetError）或 10053（ConnectionAbortedError）。
        这类错误具有瞬时性，重试通常可恢复。
        """

        # 用户主动停止不计入可重试错误（由 _RequestCanceled 单独处理）
        if isinstance(exc, _RequestCanceled):
            return False
        if isinstance(
            exc,
            (
                ConnectionResetError,
                ConnectionAbortedError,
                ConnectionError,
                TimeoutError,
            ),
        ):
            return True
        # urllib 把网络层错误包成 URLError；区分原因
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            # HTTPError 是 URLError 子类，但属业务错误（4xx/5xx），不在此重试
            if isinstance(reason, urllib.error.HTTPError):
                return False
            if isinstance(reason, (ConnectionResetError, ConnectionAbortedError,
                                   ConnectionError, TimeoutError)):
                return True
            text = str(reason).lower()
            if any(token in text for token in (
                "10054", "10053", "connection reset", "connection aborted",
                "timed out", "timeout", "broken pipe",
            )):
                return True
        return False

    def _open_response_with_retry(
        self,
        request: urllib.request.Request,
        stop_event: threading.Event,
    ) -> Any:
        """带指数退避的连接建立重试，专门应对路由转接服务的瞬时连接重置。

        仅重试连接打开阶段（尚未读取任何 SSE 内容）；连接成功打开后
        返回 response，交由调用方读取流。重试次数受 ``max_retries`` 控制。
        """

        max_attempts = max(1, int(self.settings.max_retries) + 1)
        last_exc: Optional[BaseException] = None
        for attempt in range(1, max_attempts + 1):
            if stop_event.is_set():
                raise _RequestCanceled("模型请求已停止")
            try:
                return self._open_response(request, stop_event)
            except _RequestCanceled:
                raise
            except BaseException as exc:  # noqa: BLE001 — 网络层异常类型多样
                last_exc = exc
                if not self._is_transient_network_error(exc):
                    raise
                if attempt >= max_attempts:
                    break
                backoff = min(8.0, 0.5 * (2 ** (attempt - 1)))
                log_event(
                    "model_retry attempt={} backoff={:.1f}s error={}".format(
                        attempt, backoff, type(exc).__name__
                    )
                )
                # 分段等待以便 stop_event 能及时中断
                deadline = time.monotonic() + backoff
                while time.monotonic() < deadline:
                    if stop_event.is_set():
                        raise _RequestCanceled("模型请求已停止")
                    time.sleep(0.05)
        # 重试用尽，抛出可重试错误的最终形式
        assert last_exc is not None
        raise last_exc

    def _uses_anthropic(self) -> bool:
        return self.settings.api_protocol.strip().lower() == "anthropic"
    def _is_glm(self) -> bool:
        # 按模型名反推 provider：模型是请求的真实身份，比切模型时可能滞后的
        # provider 字段可靠；而 base_url 字符串判据在转发别名/端点共用时会失准，
        # 因此去掉 URL 判据。仅当模型未知（CUSTOM）时才回退到 provider 字段，
        # 已知模型（GPT/DeepSeek/GLM）一律以 descriptor 为准，避免 provider 字段
        # 滞后把非 GLM 流量误判成 GLM。
        descriptor = resolve_model_descriptor(self.settings.model, self.settings.provider)
        if descriptor.provider == ProviderType.CUSTOM:
            return self.settings.provider.strip().upper() == "GLM"
        return descriptor.provider == ProviderType.GLM

    def _chat_payload(
        self,
        messages: Iterable[Dict[str, object]],
        *,
        stream: bool,
        tools: Optional[List[Dict[str, Any]]] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, object]:
        prepared = compact_messages(
            [
                {"role": "system", "content": self.settings.system_prompt},
                *list(messages),
            ],
            self.settings.max_input_chars,
        )
        token_limit = max(256, int(max_tokens or self.settings.max_output_tokens))
        # 归一化到 provider 真正认识的 wire_id：显示名（如 deepseek-v4-flash）
        # 与官方 API 的 wire_id（deepseek-chat）未必相同，未知/自定义模型会 fallback 到原值。
        wire_model = resolve_model_descriptor(
            self.settings.model, self.settings.provider
        ).wire_id
        if self._uses_anthropic():
            system, provider_messages = _anthropic_messages(prepared)
            payload: Dict[str, object] = {
                "model": wire_model,
                "messages": provider_messages,
                "temperature": self.settings.temperature,
                "stream": stream,
                "max_tokens": token_limit,
            }
            if system:
                payload["system"] = system
            converted_tools = _anthropic_tool_schemas(tools)
            if converted_tools:
                payload["tools"] = converted_tools
                payload["tool_choice"] = {"type": "auto"}
            return payload

        provider_messages: List[Dict[str, object]] = []
        for message in prepared:
            provider_message: Dict[str, object] = {
                "role": str(message.get("role") or "user"),
                "content": str(message.get("content") or ""),
            }
            for key in ("name", "tool_call_id", "tool_calls", "reasoning_content"):
                if key in message:
                    provider_message[key] = message[key]
            provider_messages.append(provider_message)
        payload = {
            "model": wire_model,
            "messages": provider_messages,
            "temperature": self.settings.temperature,
            "stream": stream,
            "max_tokens": token_limit,
        }
        effort = EffortLevel.parse(self.settings.reasoning_effort)
        if self.settings.thinking_enabled:
            # 同样按模型名反推 provider 选 adapter：provider 字段在切模型时可能滞后，
            # 用滞后字段会把 GPT/DeepSeek 流量导向 GLM 适配器并误注入 thinking。
            descriptor = resolve_model_descriptor(
                self.settings.model, self.settings.provider
            )
            adapter = get_provider_adapter(
                descriptor.provider.value
                if descriptor.provider != ProviderType.CUSTOM
                else self.settings.provider
            )
            adapter.apply_effort_mapping(
                payload,
                effort,
                self.settings.model,
            )
        else:
            payload.pop("reasoning_effort", None)
        if self._is_glm():
            if self.settings.thinking_enabled:
                # thinking 已开：保留 adapter 按 effort 分档写入的 budget_tokens，
                # 仅在 adapter 未注入（如 effort=OFF 跳过映射）时兜底为 enabled。
                payload.setdefault("thinking", {"type": "enabled"})
            else:
                # 显式 disabled 路径：覆盖任何 adapter 写入的 thinking，确保关思考。
                payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            if stream and self._is_glm():
                payload["tool_stream"] = True
        return payload

    def _request(self, payload: Dict[str, object], accept: str) -> urllib.request.Request:
        if not self.settings.api_key:
            raise RuntimeError("请先在模型设置中填写 API Key")
        headers = {
            "Content-Type": "application/json",
            "Accept": accept,
            "Authorization": "Bearer " + self.settings.api_key,
        }
        endpoint = normalize_chat_endpoint(self.settings.base_url)
        if self._uses_anthropic():
            endpoint = normalize_anthropic_endpoint(self.settings.base_url)
            headers["anthropic-version"] = "2023-06-01"
        return urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )

    def _provider_error(self, exc: urllib.error.HTTPError) -> RuntimeError:
        detail = exc.read().decode("utf-8", errors="replace")[:800]
        message = "模型服务返回 HTTP {}：{}".format(exc.code, detail)
        # 404 通常是端点路径错误：转发/代理服务多遵循 /v1/chat/completions 约定，
        # 若 base_url 漏写 /v1，会打到不存在的 /chat/completions。给出针对性提示。
        if exc.code == 404:
            base = self.settings.base_url.strip().rstrip("/")
            hint = (
                "；代理/转发服务通常要求地址含 /v1 版本前缀，"
                "例如 http://host:port/v1"
            )
            if "/v1" not in base:
                message += hint
            else:
                message += "；请确认服务地址与路径是否正确"
        return RuntimeError(message)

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

    def _stream_turn(
        self,
        messages: Iterable[Dict[str, object]],
        stop_event: threading.Event,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        output_char_limit: Optional[int] = None,
        max_tokens: Optional[int] = None,
        mark_length: bool = True,
        emit_content: bool = True,
    ) -> Iterator[str]:
        """Stream one assistant turn and return its assembled message."""

        # Materialize once: the payload builder consumes the iterable, and the
        # truncation notice below needs to re-scan it for artifact paths.
        message_list = list(messages)
        payload = self._chat_payload(
            message_list,
            stream=True,
            tools=tools,
            max_tokens=max_tokens,
        )
        request = self._request(payload, "text/event-stream, application/json")
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_parts: Dict[int, Dict[str, Any]] = {}
        finish_reason = ""
        content_chars = 0
        reasoning_chars = 0
        minimum_limit = 500 if output_char_limit is not None else 1000
        char_limit = max(
            minimum_limit,
            int(output_char_limit or self.settings.max_output_chars),
        )
        truncated = False
        try:
            with self._open_response_with_retry(request, stop_event) as response:
                with self._response_lock:
                    self._active_response = response
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/event-stream" not in content_type:
                    body = json.loads(response.read().decode("utf-8"))
                    assistant = assistant_message_from_payload(body)
                    reasoning = str(assistant.get("reasoning_content", ""))
                    if reasoning and on_reasoning is not None:
                        on_reasoning(_trim_middle(reasoning, char_limit))
                    text = str(assistant.get("content", ""))
                    if text:
                        visible = text[:char_limit]
                        if len(text) > char_limit:
                            visible += _output_truncated_notice(message_list)
                            assistant["content"] = visible
                            assistant["truncated"] = True
                        if emit_content:
                            yield visible
                    return assistant

                for raw_line in response:
                    if stop_event.is_set():
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except (ValueError, TypeError):
                        continue
                    text = ""
                    reasoning = ""
                    if self._uses_anthropic():
                        text, reasoning, anthropic_finish = _anthropic_stream_values(
                            chunk,
                            tool_parts,
                        )
                        if anthropic_finish:
                            finish_reason = anthropic_finish
                    else:
                        choices = chunk.get("choices") if isinstance(chunk, dict) else None
                        if not isinstance(choices, list) or not choices:
                            continue
                        choice = choices[0]
                        if not isinstance(choice, dict):
                            continue
                        if choice.get("finish_reason"):
                            finish_reason = str(choice["finish_reason"])
                        delta = choice.get("delta")
                        if not isinstance(delta, dict):
                            continue
                        reasoning = _text_content(delta.get("reasoning_content"))
                        text = _text_content(delta.get("content"))
                        raw_calls = delta.get("tool_calls")
                        if isinstance(raw_calls, list):
                            for position, raw_call in enumerate(raw_calls):
                                if not isinstance(raw_call, dict):
                                    continue
                                index = int(raw_call.get("index", position))
                                entry = tool_parts.setdefault(
                                    index,
                                    {
                                        "id": "",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""},
                                    },
                                )
                                if raw_call.get("id"):
                                    entry["id"] = str(raw_call["id"])
                                if raw_call.get("type"):
                                    entry["type"] = str(raw_call["type"])
                                function = raw_call.get("function")
                                if isinstance(function, dict):
                                    name = str(function.get("name") or "")
                                    if name:
                                        current_name = str(entry["function"]["name"])
                                        if not current_name:
                                            entry["function"]["name"] = name
                                        elif name != current_name and not current_name.endswith(name):
                                            entry["function"]["name"] = current_name + name
                                    arguments = str(function.get("arguments") or "")
                                    if arguments:
                                        current = str(entry["function"]["arguments"])
                                        if len(current) + len(arguments) > _MAX_TOOL_ARGUMENT_CHARS:
                                            raise RuntimeError("模型返回的工具参数过长，已安全停止")
                                        entry["function"]["arguments"] = current + arguments

                    if reasoning and reasoning_chars < char_limit:
                        remaining_reasoning = char_limit - reasoning_chars
                        reasoning_piece = reasoning[:remaining_reasoning]
                        reasoning_parts.append(reasoning_piece)
                        reasoning_chars += len(reasoning_piece)
                        if on_reasoning is not None and reasoning_piece:
                            on_reasoning(reasoning_piece)

                    if text and content_chars >= char_limit:
                        truncated = True
                    if text and content_chars < char_limit:
                        remaining = char_limit - content_chars
                        visible = text[:remaining]
                        if visible:
                            content_parts.append(visible)
                            content_chars += len(visible)
                            if emit_content:
                                yield visible
                        if len(text) > remaining:
                            truncated = True

                    if truncated:
                        break
        except urllib.error.HTTPError as exc:
            raise self._provider_error(exc) from exc
        except (_RequestCanceled,):
            raise
        except BaseException as exc:  # noqa: BLE001 — 网络层异常类型多样
            if not self._is_transient_network_error(exc):
                if isinstance(exc, urllib.error.URLError):
                    raise RuntimeError(
                        "无法连接模型服务：{}".format(exc.reason)
                    ) from exc
                if isinstance(exc, TimeoutError):
                    raise RuntimeError("模型请求超时") from exc
                raise
            # 瞬时网络错误（WinError 10054 等）：
            # 连接建立阶段的重试已在 _open_response_with_retry 耗尽，
            # 走到这里说明是 SSE 流读取中途断开。若已收到部分内容，
            # 保留已有输出并降级提示，避免整轮失败丢失已生成结果；
            # 否则向上抛出，由调用方报告错误。
            received = bool(content_parts) or bool(reasoning_parts)
            if not received:
                raise RuntimeError(
                    "内部模型转发服务重置了连接（WinError 10054），"
                    "已重试 {} 次仍失败".format(int(self.settings.max_retries))
                ) from exc
            log_event(
                "model_stream_interrupted error={} content_chars={} recovered=True".format(
                    type(exc).__name__, content_chars
                )
            )
            interrupted_marker = "\n\n[连接被转发服务中断，已保留上方已生成内容。]"
            content_parts.append(interrupted_marker)
            if emit_content:
                yield interrupted_marker
            finish_reason = "connection_interrupted"
        finally:
            with self._response_lock:
                self._active_response = None

        if truncated:
            truncated_notice = _output_truncated_notice(message_list)
            content_parts.append(truncated_notice)
            if emit_content:
                yield truncated_notice
        elif mark_length and finish_reason in {"length", "model_context_window_exceeded"}:
            marker = (
                "\n\n[模型因达到输出长度限制而停止。]"
                if finish_reason == "length"
                else "\n\n[模型报告上下文窗口已超限；桌面端已停止本轮。]"
            )
            content_parts.append(marker)
            if emit_content:
                yield marker
        assistant: Dict[str, object] = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        if reasoning_parts:
            assistant["reasoning_content"] = "".join(reasoning_parts)
        if tool_parts:
            calls = []
            for index in sorted(tool_parts):
                entry = tool_parts[index]
                if not entry.get("id"):
                    entry["id"] = "desktop_stream_call_{}".format(index)
                calls.append(entry)
            assistant["tool_calls"] = calls
        if finish_reason:
            assistant["finish_reason"] = finish_reason
        if truncated:
            assistant["truncated"] = True
        return assistant

    def agent_stream(
        self,
        messages: Iterable[Dict[str, object]],
        stop_event: threading.Event,
        tool_registry: Any,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
    ) -> Iterator[str]:
        """Stream an Agent run and append one final modal-dialog notice."""

        checkpoint = 0
        checkpoint_reader = getattr(tool_registry, "dialog_checkpoint", None)
        if callable(checkpoint_reader):
            try:
                checkpoint = int(checkpoint_reader())
            except Exception:
                checkpoint = 0
        pending_error: Optional[Exception] = None
        try:
            yield from self._agent_stream_impl(
                messages,
                stop_event,
                tool_registry,
                on_tool=on_tool,
                on_reasoning=on_reasoning,
            )
        except Exception as exc:
            pending_error = exc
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

    def _agent_stream_impl(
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

        def coverage_notes_pending() -> bool:
            return any(
                bool(message.get("coverage_note_pending"))
                for message in work
            )

        def remember_tool_result(name: str, result: Dict[str, Any]) -> None:
            """Keep a compact result in this run before the host persists it."""

            upsert_persisted_tool_memory(
                work,
                persisted_tool_memory(name, result),
            )

        def execute_turn_tool(
            name: str,
            arguments: Dict[str, Any],
        ) -> Dict[str, Any]:
            """Stop this turn before another COM call after instability.

            断路器置位后非粘性：短路下一次调用前先尝试一次「重启会话 + 健康探活」，
            成功则清空断路器放行（次数封顶 ``_MAX_CIRCUIT_RECOVERIES``），避免单点
            COM 超时锁死整轮。
            """

            nonlocal labview_circuit_reason_value
            nonlocal circuit_recovery_attempts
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
            detected = labview_instability_reason(result)
            if detected:
                labview_circuit_reason_value = detected
                log_event(
                    "LabVIEW tool circuit opened after {}: {}".format(name, detected),
                    level="WARNING",
                )
            return result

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
        if registry_mode == AgentMode.PLAN:
            available_tools = []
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
                # 多 VI 走一次服务端批处理（共享热会话 + 遇崩重启续跑），不再逐个
                # inspect_vi 经 execute_turn_tool 被粘性断路器逐个拦截。文件夹由下方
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
            and agent_may_self_read(tool_registry)
        )
        agent_round_limit = (
            _MAX_NESTED_SUBVI_AGENT_ROUNDS
            if nested_descent
            else _MAX_COMPLETE_AGENT_ROUNDS
            if complete_analysis_requested
            else _MAX_AGENT_ROUNDS
        )
        tool_round_limit = (
            _MAX_COMPLETE_TOOL_ROUNDS
            if complete_analysis_requested
            else _MAX_TOOL_ROUNDS
        )
        tool_call_limit = (
            _MAX_NESTED_SUBVI_TOOL_CALLS
            if nested_descent
            else _MAX_COMPLETE_TOOL_CALLS
            if complete_analysis_requested
            else _MAX_TOOL_CALLS
        )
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
            except RuntimeError as exc:
                if "HTTP 400" not in str(exc) and "HTTP 422" not in str(exc):
                    raise
                if local_action_completed:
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
                        "content": _coverage_final_prompt(
                            tool_registry,
                            complete_analysis_requested,
                            coverage_notes_pending(),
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
                structural = bool(pending) and agent_may_self_read(tool_registry)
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
                            "content": "覆盖笔记已保存。\n\n" + _FINAL_SYNTHESIS_PROMPT,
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
                            "content": _coverage_final_prompt(
                                tool_registry,
                                complete_analysis_requested,
                                coverage_notes_pending(),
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
                tool_rounds >= tool_round_limit
                or tool_calls_executed >= tool_call_limit
                or budget_reached
                or bool(labview_circuit_reason_value)
            ):
                available_tools = []
                work.append(
                    {
                        "role": "user",
                        "content": _coverage_final_prompt(
                            tool_registry,
                            complete_analysis_requested,
                            coverage_notes_pending(),
                        ),
                    }
                )

        work.append(
            {
                "role": "user",
                "content": _coverage_final_prompt(
                    tool_registry,
                    complete_analysis_requested,
                    coverage_notes_pending(),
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
        # 每 VI 预算不再封顶 5000 字符：主 VI 逻辑总结必须详尽，真正的护栏是
        # max_output_chars 总量与每轮 max_tokens。
        per_vi_limit = max(1200, total_limit // max(1, len(jobs)))
        emitted = 0
        batch_artifact_paths: List[str] = []
        batch_path_keys = set()
        short_request = _trim_middle(user_request, 1800)
        for index, (report, items) in enumerate(jobs, start=1):
            if stop_event.is_set() or emitted >= total_limit:
                break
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
                "COM_TIMEOUT/SKIPPED_LABVIEW_UNSTABLE ⇒「LabVIEW 会话超时/不稳定，VI 文件本身没问题，"
                "应在新会话重试」，如实这样表述，不得说成文件不存在或损坏；error_codes 含 "
                "VI_NOT_FOUND/VI_NOT_AUTHORIZED ⇒「文件不存在/路径错误/未授权」（永久性，非超时）。\n\n"
                "任务元数据：\n{}\n\n"
                "当前 VI 结果：\n{}"
            ).format(
                short_request,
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
                            "从刚才中断处继续，完成尚未输出的剩余代码逻辑；"
                            "不要重复已输出的部分。"
                        ),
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
    def _read_record_pseudo(record_path: str) -> str:
        """读单 VI 提取记录里的完整伪代码；读不到就回退空串（继续用预览）。"""

        try:
            with open(record_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            return ""
        if not isinstance(payload, dict):
            return ""
        pseudo = payload.get("pseudo_code")
        return pseudo.strip() if isinstance(pseudo, str) else ""

    @staticmethod
    def _execute_tool(
        tool_registry: Any,
        name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            value = tool_registry.execute(name, arguments)
            return value if isinstance(value, dict) else {"ok": True, "result": value}
        except Exception as exc:  # Tool errors are returned to the model for recovery.
            return {
                "tool": name,
                "ok": False,
                "error": "{}: {}".format(type(exc).__name__, exc),
            }

    @staticmethod
    def _notify_tool(
        callback: Optional[Callable[[str, str, Dict[str, Any]], None]],
        phase: str,
        name: str,
        value: Dict[str, Any],
    ) -> None:
        if callback is None:
            return
        try:
            callback(phase, name, value)
        except Exception:
            pass


# ---- 会话档案读写（防清档） ----
# 曾出现“启动时读档失败被当成没有历史 → 新建空对话立即落盘，覆盖旧档”的整档丢失。
# 读写两侧都加保护：
# 读侧：主档在磁盘上却读不出来时，先回退 conversations.backup.json；没有备份则把
#       坏档隔离为 conversations.corrupt-<时间戳>.json，绝不把“读失败”当“没有历史”。
# 写侧：覆盖主档前，把磁盘上的最近好档轮转到 conversations.backup.json；若磁盘内容
#       不是本进程认识的版本（另一实例或外部修改），先按 id/updated_at 合并外来对话
#       再落盘，并把外来原件留证为 conversations.foreign.json。
_CONVERSATION_FILE_LOCK = threading.Lock()
_PRIMARY_IDENTITY: Dict[str, Tuple[int, int]] = {}
_PRIMARY_FILENAME = "conversations.json"


def _file_identity(path: Path) -> Optional[Tuple[int, int]]:
    """Identity of an on-disk file as (mtime_ns, size); None when absent."""

    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _remember_primary_identity(path: Path) -> None:
    """Record the identity of the archive this process last saw on disk."""

    with _CONVERSATION_FILE_LOCK:
        identity = _file_identity(path)
        if identity is not None:
            _PRIMARY_IDENTITY[str(path)] = identity


def _read_conversation_archive(path: Path) -> Optional[List[Dict[str, object]]]:
    """Parse a conversation archive; None when missing/unreadable/not a list."""

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, list) else None


def _copy_file(source: Path, target: Path) -> bool:
    """Best-effort atomic byte copy; failure never blocks the caller."""

    try:
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(source.read_bytes())
        temporary.replace(target)
    except OSError:
        return False
    return True


def _quarantine_corrupt_archive(path: Path) -> None:
    """Move an unparseable archive aside instead of letting it be overwritten."""

    stamp = time.strftime("%Y%m%d_%H%M%S")
    try:
        path.replace(path.with_name(
            "{}.corrupt-{}.json".format(path.stem, stamp)
        ))
    except OSError:
        return
    log_event(
        "会话档案 {} 无法解析，已隔离待人工恢复".format(path.name),
        level="WARNING",
    )


def _merge_foreign_conversations(
    conversations: List[Dict[str, object]],
    foreign: List[Dict[str, object]],
) -> List[Dict[str, object]]:
    """Union two archives by conversation id, keeping the newer updated_at."""

    def updated_at(value: object) -> float:
        try:
            return float(value or 0.0)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    merged: Dict[str, Dict[str, object]] = {}
    for item in conversations:
        if isinstance(item, dict) and item.get("id"):
            merged[str(item["id"])] = item
    for item in foreign:
        if not (isinstance(item, dict) and item.get("id")):
            continue
        key = str(item["id"])
        existing = merged.get(key)
        if existing is None or updated_at(item.get("updated_at")) > updated_at(
            existing.get("updated_at")
        ):
            merged[key] = item
    result = list(merged.values())
    result.sort(key=lambda item: updated_at(item.get("updated_at")), reverse=True)
    return result


def _protect_primary_before_write(
    conversations: List[Dict[str, object]],
    path: Path,
) -> None:
    """Guard the on-disk primary archive right before overwriting it.

    正常单实例流程（磁盘内容仍是本进程上次写入/启动读到的版本）只轮转备份；
    检测到外来写入时合并外来对话并留证，避免陈旧实例把新对话整档清掉。
    """

    identity = _file_identity(path)
    if identity is None:
        return  # 磁盘上尚无主档，首次写入无需保护
    with _CONVERSATION_FILE_LOCK:
        known = _PRIMARY_IDENTITY.get(str(path))
    if known == identity:
        _copy_file(path, path.with_name("conversations.backup.json"))
        return
    foreign = _read_conversation_archive(path)
    if foreign is None:
        _quarantine_corrupt_archive(path)
        return
    _copy_file(path, path.with_name("conversations.foreign.json"))
    _copy_file(path, path.with_name("conversations.backup.json"))
    conversations[:] = _merge_foreign_conversations(conversations, foreign)


def load_conversations() -> List[Dict[str, object]]:
    root = app_data_dir()
    primary = root / _PRIMARY_FILENAME
    recovery = root / "conversations.recovery.json"
    backup = root / "conversations.backup.json"

    # A recovery file is only written when the background writer could not be
    # joined during shutdown.  It must remain authoritative even when an older
    # in-flight primary write finishes afterward and receives a newer mtime.
    value = _read_conversation_archive(recovery)
    if value is not None:
        try:
            recovery.replace(primary)
        except OSError:
            pass
        _remember_primary_identity(primary)
        _copy_file(primary, backup)
        return value

    value = _read_conversation_archive(primary)
    if value is not None:
        _remember_primary_identity(primary)
        # 读档成功即轮转一份最近好档：此后主档无论被何种原因破坏，都有备份可回退。
        _copy_file(primary, backup)
        return value
    if primary.exists():
        # 主档在磁盘上却读不出来（损坏或被占用）：绝不当作“没有历史”返回空——
        # 那会让随后的首次落盘把旧档覆盖掉。先回退最近好备份，没有备份则隔离坏档。
        value = _read_conversation_archive(backup)
        if value is not None:
            log_event(
                "conversations.json 无法读取，已从 conversations.backup.json 恢复",
                level="WARNING",
            )
            _quarantine_corrupt_archive(primary)
            return value
        _quarantine_corrupt_archive(primary)
    return []


def _save_conversation_file(
    conversations: List[Dict[str, object]],
    filename: str,
) -> None:
    path = app_data_dir() / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name == _PRIMARY_FILENAME:
        _protect_primary_before_write(conversations, path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(conversations, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
    if path.name == _PRIMARY_FILENAME:
        _remember_primary_identity(path)


def save_conversations(conversations: List[Dict[str, object]]) -> None:
    _save_conversation_file(conversations, "conversations.json")


def save_conversation_recovery(
    conversations: List[Dict[str, object]],
) -> None:
    """Write a separate shutdown snapshot without racing the live writer temp."""

    _save_conversation_file(conversations, "conversations.recovery.json")
