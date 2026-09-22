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
from dataclasses import asdict, dataclass, replace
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
from .desktop_subvi_analysis import (
    ChildAnalysisSummary,
    SubVIAnalysisJob,
    SubVIAnalysisRunner,
)
from lv_trans.llm.contracts import (
    EffortLevel,
    ProviderType,
    resolve_model_descriptor,
)
from lv_trans.llm.providers import get_provider_adapter
from lv_trans.llm.secrets import get_secret_store


DEFAULT_SYSTEM_PROMPT = """你是 LV Agent，一个面向 LabVIEW 工程师的 VI 分析与转换助手。
你帮助用户理解 VI 数据流；仅在用户明确要求时，才把 VI 迁移为 Python 或 C。
回答时优先保持 LabVIEW 的类型、数据依赖、并行执行、循环、移位寄存器、状态机和错误线语义。
当用户要求“整理/解析代码逻辑”时，围绕产生顶层输出或外部副作用的主要数据流，以及会改变路径、状态或
结果的控制逻辑作答；允许说明顶层输入/输出接口，但不要解释中间变量、内部接线或提取器生成的编号。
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
解析得到的直接依赖关系；已获宿主授权的子 VI 必须由 Agent 自行读取、独立分析并向上汇总，不能
要求用户补交子 VI 代码或解释其内部数组追加、拼接、编码逻辑。读取时必须逐字使用真实绝对路径，
禁止把文件名拼到主 VI 目录或搜索结果目录。不要把名称相近的 VI 当作同一个文件，也不要把直接
依赖误称为完整递归依赖。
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


_DIGEST_INTERNAL_ID_RE = re.compile(
    r"\b(?:ter|reg|loopTunnel|ctl)_[A-Za-z0-9_]+\b"
)


def _clean_digest_text(value: object, limit: int = 480) -> str:
    """Bound model-visible facts and remove extractor-generated identifiers."""

    text = _DIGEST_INTERNAL_ID_RE.sub("", str(value or ""))
    text = re.sub(r"[ \t]{2,}", " ", text).strip(" \t,，;；:：()（）")
    return text[:limit]


def _critical_fact_lines(raw_facts: object, limit: int = 2400) -> List[str]:
    """Render complete critical facts, preserving provenance within a budget."""

    if not isinstance(raw_facts, list):
        return []
    lines: List[str] = []
    used = 0
    for raw in raw_facts[:16]:
        if not isinstance(raw, dict):
            continue
        evidence = str(raw.get("evidence") or "").strip().lower()
        if evidence not in {"dataflow", "declaration"}:
            continue
        statement = _clean_digest_text(raw.get("statement"))
        if not statement:
            continue
        source = _clean_digest_text(raw.get("source")) or "未单独命名"
        effect = _clean_digest_text(raw.get("effect")) or "见事实描述"
        evidence_label = "框图数据流" if evidence == "dataflow" else "配置声明"
        line = "  - [{}] {}；来源：{}；作用：{}".format(
            evidence_label,
            statement,
            source,
            effect,
        )
        addition = len(line) + (1 if lines else 0)
        if used + addition > limit:
            break
        lines.append(line)
        used += addition
    return lines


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


def _latest_logic_tree_file(messages: Iterable[Dict[str, object]]) -> str:
    """最近一次确定性递归逻辑树的 JSON 产物路径（无树返回空串）。"""

    for message in reversed(list(messages)):
        if not isinstance(message, dict) or message.get("kind") != "tool_memory":
            continue
        tree_file = str(message.get("logic_tree_file") or "").strip()
        if tree_file:
            return tree_file
    return ""


def _logic_tree_child_nodes(tree_file: str) -> List[Dict[str, Any]]:
    """树 JSON 里 depth>0 且解析成功的子节点（主 VI 仍由主上下文自己读）。"""

    try:
        data = json.loads(Path(tree_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    nodes = data.get("nodes_by_path") if isinstance(data, dict) else None
    if not isinstance(nodes, dict):
        return []
    children: List[Dict[str, Any]] = []
    for node in nodes.values():
        if not isinstance(node, dict):
            continue
        path = str(node.get("vi_path") or "").strip()
        try:
            depth = int(node.get("depth") or 0)
        except (TypeError, ValueError):
            depth = 0
        if not path or depth <= 0:
            continue
        if str(node.get("status") or "") not in {"succeeded", "degraded"}:
            continue
        children.append(node)
    return children


def _subvi_analyzed_keys(messages: Iterable[Dict[str, object]]) -> set:
    """已由子 Agent 独立分析过的路径键（其 tool_memory.local_path）。"""

    keys = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("kind") != "tool_memory":
            continue
        if str(message.get("tool_name") or "") != "subvi_agent_analysis":
            continue
        local_path = str(message.get("local_path") or "").strip()
        if local_path:
            keys.add(os.path.normcase(os.path.normpath(local_path)))
    return keys


def _logic_tree_root_node(tree_file: str) -> Dict[str, Any]:
    """树 JSON 里 depth==0 的根节点（主 VI）；无树/无根返回空 dict。"""

    try:
        data = json.loads(Path(tree_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    nodes = data.get("nodes_by_path") if isinstance(data, dict) else None
    if not isinstance(nodes, dict):
        return {}
    for node in nodes.values():
        if not isinstance(node, dict):
            continue
        try:
            depth = int(node.get("depth") or 0)
        except (TypeError, ValueError):
            depth = 0
        if depth == 0 and str(node.get("status") or "") in {
            "succeeded",
            "degraded",
        }:
            return node
    return {}


def _latest_inspected_vi_path(messages: Iterable[Dict[str, object]]) -> str:
    """最近一次读取过（tool_memory.local_path）的 VI：无树时的主 VI 候选。"""

    for message in reversed(list(messages)):
        if not isinstance(message, dict) or message.get("kind") != "tool_memory":
            continue
        if str(message.get("tool_name") or "") == "subvi_agent_analysis":
            # 子分析记忆的 local_path 可能是任意子 VI，不能当主 VI 候选。
            continue
        local_path = str(message.get("local_path") or "").strip()
        if local_path.lower().endswith(".vi"):
            return local_path
    return ""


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


class ProviderRequestError(RuntimeError):
    """Keep provider HTTP failures distinct from local tool/runtime errors."""

    def __init__(self, status_code: int, detail: str, *, message: str = ""):
        self.status_code = status_code
        self.detail = detail[:800]
        super().__init__(message or "模型服务返回 HTTP {}：{}".format(status_code, self.detail))


def _native_tools_unsupported(error: BaseException, tools: Any) -> bool:
    if not tools or not isinstance(error, ProviderRequestError):
        return False
    if error.status_code not in (400, 422):
        return False
    detail = error.detail.lower()
    # Malformed schemas/messages and invalid models are not a capability fallback.
    if re.search(r"schema|context|invalid.model|model.not.found|invalid.message|quota|api.key", detail):
        return False
    return bool(
        re.search(r"\btools?\b|tool_choice|function.?calling", detail)
        and re.search(r"not support|unsupported|not available|unknown (?:parameter|field)|unrecognized", detail)
    )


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


def _compact_tool_memory_content(
    message: Dict[str, object],
    limit: int,
) -> str:
    """Rebuild oversized tool memory around facts instead of middle-trimming it."""

    chunks = [_TOOL_MEMORY_HEADER]
    path = _clean_digest_text(message.get("local_path"), limit=600)
    if path:
        chunks.append("路径：" + path)
    fact_lines = _critical_fact_lines(
        message.get("critical_facts"),
        limit=max(0, limit - sum(len(chunk) for chunk in chunks) - 60),
    )
    if fact_lines:
        chunks.append("关键事实：\n" + "\n".join(fact_lines))
    summary_limit = max(0, limit - sum(len(chunk) for chunk in chunks) - 20)
    summary = _clean_digest_text(
        message.get("compact_summary"),
        limit=min(1200, summary_limit),
    )
    if summary:
        chunks.append("精简逻辑：" + summary)
    kept: List[str] = []
    used = 0
    for chunk in chunks:
        addition = len(chunk) + (1 if kept else 0)
        if used + addition > limit:
            continue
        kept.append(chunk)
        used += addition
    return "\n".join(kept)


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
    path_text = ""
    if paths:
        unique_paths = list(dict.fromkeys(path.strip() for path in paths))
        path_text = "相关路径：" + "，".join(unique_paths[:4])
    fact_lines = _critical_fact_lines(message.get("critical_facts"), limit=max(0, limit - 30))
    chunks: List[str] = []
    if fact_lines:
        chunks.append("关键事实：" + "；".join(line.strip(" -") for line in fact_lines))
    if details:
        chunks.append(details)
    if path_text:
        chunks.append(path_text)
    kept: List[str] = []
    used = 0
    for chunk in chunks:
        addition = len(chunk) + (1 if kept else 0)
        if used + addition > limit:
            continue
        kept.append(chunk)
        used += addition
    if kept:
        return "；".join(kept)
    return _trim_middle(details or path_text, limit)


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
        if messages[index].get("kind") == "tool_memory":
            messages[index]["content"] = _compact_tool_memory_content(
                messages[index],
                new_limit,
            )
        else:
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
            if message.get("kind") == "tool_memory" and len(content) > per_message:
                message["content"] = _compact_tool_memory_content(
                    message,
                    per_message,
                )
            else:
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
            memory["content"] = _compact_tool_memory_content(
                memory,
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
        self._analysis_runner: SubVIAnalysisRunner | None = None

    def cancel(self) -> None:
        """Close an active SSE response so Stop does not wait for another chunk."""

        with self._response_lock:
            response = self._active_response
            runner = self._analysis_runner
        if runner is not None:
            runner.cancel()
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
        # 旧 DeepSeek 别名迁移到当前 V4 wire_id；未知/自定义模型保留原值。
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
            if resolve_model_descriptor(self.settings.model, self.settings.provider).provider == ProviderType.DEEPSEEK:
                payload["thinking"] = {"type": "disabled"}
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

    def _provider_error(self, exc: urllib.error.HTTPError) -> ProviderRequestError:
        detail = exc.read(4096).decode("utf-8", errors="replace")[:800]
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
        return ProviderRequestError(exc.code, detail, message=message)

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
        descriptor = resolve_model_descriptor(self.settings.model, self.settings.provider)
        adapter = get_provider_adapter(
            descriptor.provider.value if descriptor.provider != ProviderType.CUSTOM else self.settings.provider
        )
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
                        content_delta, reasoning_delta, raw_calls = adapter.parse_sse_delta(delta)
                        reasoning = _text_content(reasoning_delta)
                        text = _text_content(content_delta)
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

    def _subvi_analysis_materials(
        self,
        tool_registry: Any,
        vi_path: str,
    ) -> tuple[str, str, List[str]]:
        """Return cached pseudo-code, interface text, and a label-only outline."""

        path = Path(vi_path)
        key = os.path.normcase(os.path.normpath(vi_path))
        pseudo = ""
        subvi_info = ""
        outline: List[str] = []

        tree_pseudo = getattr(tool_registry, "_logic_tree_pseudo_by_path", None)
        if isinstance(tree_pseudo, dict):
            pseudo = str(tree_pseudo.get(key) or "")

        cache_key = None
        cache_key_reader = getattr(tool_registry, "_inspection_cache_key", None)
        if callable(cache_key_reader):
            try:
                cache_key = cache_key_reader(path)
            except (OSError, TypeError, ValueError):
                cache_key = None
        if cache_key is not None:
            info_cache = getattr(tool_registry, "_subvi_info_cache", None)
            if isinstance(info_cache, dict):
                subvi_info = str(info_cache.get(cache_key) or "")
            inspect_cache = getattr(tool_registry, "_inspect_cache", None)
            if isinstance(inspect_cache, dict):
                payload = inspect_cache.get(cache_key)
                if isinstance(payload, dict):
                    outline = self._normalized_pseudo_outline(
                        payload.get("pseudo_outline")
                    )
                    if not subvi_info:
                        subvi_info = str(payload.get("subvi_info") or "")

        if not pseudo.strip():
            reader = getattr(tool_registry, "_full_pseudo_for", None)
            if callable(reader):
                try:
                    pseudo = str(reader(path) or "")
                except Exception:  # noqa: BLE001 - cache miss falls through
                    pseudo = ""

        records = getattr(tool_registry, "_logic_tree_record_by_path", None)
        if isinstance(records, dict):
            record_file = str(records.get(key) or "")
            if record_file:
                record = self._read_record_payload(record_file)
                if not pseudo.strip():
                    pseudo = str(record.get("pseudo_code") or "")
                if not subvi_info:
                    subvi_info = str(record.get("subvi_info") or "")
                if not outline:
                    outline = self._normalized_pseudo_outline(
                        record.get("pseudo_outline")
                    )
        return pseudo, subvi_info, outline

    def _subvi_pseudo_text(self, tool_registry: Any, vi_path: str) -> str:
        """Backward-compatible pseudo-code accessor for existing callers."""

        return self._subvi_analysis_materials(tool_registry, vi_path)[0]

    @staticmethod
    def _normalized_pseudo_outline(raw_outline: Any) -> List[str]:
        """Drop offsets and extractor IDs from a model-facing pseudo-code outline."""

        if not isinstance(raw_outline, list):
            return []
        values: List[str] = []
        for item in raw_outline:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("k") or item.get("kind") or "").strip()
            name = str(item.get("n") or item.get("name") or "").strip()
            name = re.sub(
                r"\b(?:ter|reg|loopTunnel|ctl)_[A-Za-z0-9_]+\b",
                "",
                name,
            ).strip(" -:：()（）")
            if kind and name:
                line = "- {}：{}".format(kind, name)
            elif kind:
                line = "- {}".format(kind)
            elif name:
                line = "- {}".format(name)
            else:
                continue
            if line not in values:
                values.append(line)
            if len(values) >= 40:
                break
        return values

    @staticmethod
    def _offer_subvi_job(
        jobs: List[SubVIAnalysisJob],
        vi_path: str,
        pseudo: str,
        *,
        subvi_info: str = "",
        outline: Optional[List[str]] = None,
        vi_name: str = "",
        depth: int = 1,
        child_paths: Optional[List[str]] = None,
        child_summaries: Optional[List[ChildAnalysisSummary]] = None,
    ) -> bool:
        """Queue one complete job; leaf-first runner owns cache resolution."""

        if not str(pseudo).strip():
            return False
        jobs.append(
            SubVIAnalysisJob(
                vi_path=vi_path,
                pseudo_code=str(pseudo),
                subvi_info=str(subvi_info or ""),
                outline=list(outline or []),
                vi_name=vi_name,
                depth=depth,
                child_paths=list(child_paths or []),
                child_summaries=list(child_summaries or []),
            )
        )
        return True

    def _collect_subvi_analysis_jobs(
        self,
        tool_registry: Any,
        work: List[Dict[str, object]],
        stop_event: threading.Event,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]],
        execute_turn_tool: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    ) -> List[SubVIAnalysisJob]:
        """Collect complete VI jobs; the runner resolves caches leaf-first."""

        jobs: List[SubVIAnalysisJob] = []

        tree_file = _latest_logic_tree_file(work)
        extract_paths: List[str] = []
        # 冷缓存节点在批量提取后仍要还原树里的深度/直接子节点/接口，
        # 否则中间父节点会被当成无子叶子，摘要传播链在重启后断裂。
        extract_nodes: Dict[str, Dict[str, Any]] = {}
        tree_children = _logic_tree_child_nodes(tree_file) if tree_file else []
        if tree_children:
            for node in tree_children:
                vi_path = str(node["vi_path"])
                pseudo, subvi_info, outline = self._subvi_analysis_materials(
                    tool_registry,
                    vi_path,
                )
                if not pseudo.strip():
                    extract_paths.append(vi_path)
                    extract_nodes[vi_path] = node
                    continue
                try:
                    depth = int(node.get("depth") or 1)
                except (TypeError, ValueError):
                    depth = 1
                if not subvi_info and isinstance(node.get("interface"), dict):
                    subvi_info = json.dumps(
                        node["interface"],
                        ensure_ascii=False,
                        default=str,
                    )
                self._offer_subvi_job(
                    jobs,
                    vi_path,
                    pseudo,
                    subvi_info=subvi_info,
                    outline=outline,
                    vi_name=str(node.get("vi_name") or ""),
                    depth=depth,
                    child_paths=[
                        str(item).strip()
                        for item in node.get("resolved_children") or []
                        if str(item).strip()
                    ],
                )
        elif not stop_event.is_set():
            # Case A：无树或树无可用子节点 → pending 子 VI 先批量提取，
            # 走断路器/重启逻辑；提取失败的留给 nudge 兜底。
            extract_paths.extend(pending_subvi_reads(tool_registry, work))

        # 主 VI 材料先解析：冷根节点并入同一批量提取，而不是被静默跳过，
        # 否则最终综合只剩子 VI 清单、缺少主 VI 自身的流程与输出装配。
        root = _logic_tree_root_node(tree_file) if tree_file else {}
        if root:
            main_path = str(root.get("vi_path") or "")
            main_name = str(root.get("vi_name") or "")
        else:
            main_path = (
                _latest_inspected_vi_path(work) if not tree_children else ""
            )
            main_name = ""
        main_pseudo = ""
        main_subvi_info = ""
        main_outline: List[str] = []
        if main_path:
            (
                main_pseudo,
                main_subvi_info,
                main_outline,
            ) = self._subvi_analysis_materials(tool_registry, main_path)
            if not main_subvi_info and isinstance(root.get("interface"), dict):
                main_subvi_info = json.dumps(
                    root["interface"],
                    ensure_ascii=False,
                    default=str,
                )
            if (
                not main_pseudo.strip()
                and tree_children
                and main_path not in extract_nodes
            ):
                extract_paths.append(main_path)
                extract_nodes[main_path] = root

        if extract_paths and not stop_event.is_set():
            self._notify_tool(
                on_tool, "start", "inspect_vi_batch", {"vi_paths": extract_paths}
            )
            report = execute_turn_tool(
                "inspect_vi_batch", {"vi_paths": extract_paths}
            )
            self._notify_tool(on_tool, "done", "inspect_vi_batch", report)
            # 批量结果可能按响应上限截断，完整清单存放在 report_file。
            for summary in self._full_batch_results(report):
                if not isinstance(summary, dict) or not summary.get("ok"):
                    continue
                vi_path = str(summary.get("vi_path") or "").strip()
                if not vi_path:
                    continue
                node = extract_nodes.get(vi_path) or {}
                pseudo, subvi_info, outline = self._subvi_analysis_materials(
                    tool_registry,
                    vi_path,
                )
                if not pseudo.strip():
                    record_file = str(summary.get("record_file") or "")
                    record = (
                        self._read_record_payload(record_file)
                        if record_file
                        else {}
                    )
                    pseudo = str(record.get("pseudo_code") or "")
                    subvi_info = subvi_info or str(
                        record.get("subvi_info") or summary.get("subvi_info") or ""
                    )
                    outline = outline or self._normalized_pseudo_outline(
                        record.get("pseudo_outline")
                        or summary.get("pseudo_outline")
                    )
                subvi_info = subvi_info or str(summary.get("subvi_info") or "")
                outline = outline or self._normalized_pseudo_outline(
                    summary.get("pseudo_outline")
                )
                if not subvi_info and isinstance(node.get("interface"), dict):
                    subvi_info = json.dumps(
                        node["interface"],
                        ensure_ascii=False,
                        default=str,
                    )
                if not pseudo.strip():
                    continue
                if root and vi_path == main_path:
                    # 冷根节点提取成功：仍按 depth=0 携带全部直接子节点。
                    self._offer_subvi_job(
                        jobs,
                        vi_path,
                        pseudo,
                        subvi_info=subvi_info,
                        outline=outline,
                        vi_name=main_name,
                        depth=0,
                        child_paths=[
                            str(item).strip()
                            for item in root.get("resolved_children") or []
                            if str(item).strip()
                        ],
                    )
                    continue
                try:
                    depth = int(node.get("depth") or 1)
                except (TypeError, ValueError):
                    depth = 1
                self._offer_subvi_job(
                    jobs,
                    vi_path,
                    pseudo,
                    subvi_info=subvi_info,
                    outline=outline,
                    vi_name=str(node.get("vi_name") or ""),
                    depth=depth,
                    child_paths=[
                        str(item).strip()
                        for item in node.get("resolved_children") or []
                        if str(item).strip()
                    ],
                )

        # 主 VI：同样交给隔离子 Agent 完整读取（depth=0 → 叶子优先排序下
        # 最后执行，携带全部子节点精简摘要），主 agent 只消费摘要做总体分析。
        # 冷根节点已在上面随批量提取入队，这里只处理材料已可用的暖根。
        if main_path and main_pseudo.strip():
            main_children = (
                [
                    str(item).strip()
                    for item in root.get("resolved_children") or []
                    if str(item).strip()
                ]
                if root
                else [job.vi_path for job in jobs]
            )
            self._offer_subvi_job(
                jobs,
                main_path,
                main_pseudo,
                subvi_info=main_subvi_info,
                outline=main_outline,
                vi_name=main_name,
                depth=0,
                child_paths=main_children,
            )
        return jobs

    def _run_subvi_analysis_phase(
        self,
        tool_registry: Any,
        work: List[Dict[str, object]],
        stop_event: threading.Event,
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]],
        *,
        complete_analysis_requested: bool,
        execute_turn_tool: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    ) -> str:
        """Fan-out：每个 VI（主 VI + 子 VI）一个隔离子 Agent 完整读取并摘要。

        主 agent 只消费 fan-in 摘要做总体分析——主上下文不再分页长伪代码
        （分页笔记会被会话压缩丢弃）。门控：auto/full + 完整解析请求 +
        有可分析对象；ask 模式直接返回，维持现有「提示用户」行为。
        失败/取消 VI 不标记已读，留给 nudge 兜底。
        返回有界 digest（空串表示本阶段未产出）。
        """

        if stop_event.is_set() or not complete_analysis_requested:
            return ""
        restore = getattr(tool_registry, "restore_logic_tree", None)
        tree_file = _latest_logic_tree_file(work)
        if tree_file and callable(restore):
            restore(tree_file)
        if not agent_may_analyze_discovered_subvis(tool_registry):
            return ""
        try:
            jobs = self._collect_subvi_analysis_jobs(
                tool_registry, work, stop_event, on_tool, execute_turn_tool
            )
        except Exception as exc:  # noqa: BLE001 - fan-out 失败不阻断主流程
            log_event(
                "subvi analysis collection failed: {}: {}".format(
                    type(exc).__name__, exc
                ),
                level="WARNING",
            )
            return ""

        digest_entries: List[tuple[int, str, str]] = []
        if jobs:
            def on_progress(stage: str, payload: Dict[str, Any]) -> None:
                if stage == "page":
                    self._notify_tool(
                        on_tool,
                        "progress",
                        "subvi_agent_analysis",
                        {
                            "vi_path": payload.get("vi_path", ""),
                            "vi_name": payload.get("vi_name", ""),
                            "current": payload.get("current", 1),
                            "total": payload.get("total", 1),
                        },
                    )

            snapshot = replace(self.settings)
            descriptor = resolve_model_descriptor(snapshot.model, snapshot.provider)
            runner = SubVIAnalysisRunner(
                self,
                getattr(tool_registry, "output_root", "output/desktop_agent"),
                on_progress=on_progress,
                client_factory=lambda: CompatibleChatClient(replace(snapshot)),
                provenance={
                    "provider": descriptor.provider.value,
                    "wire_model": descriptor.wire_id,
                    "protocol": snapshot.api_protocol,
                    "effort": snapshot.reasoning_effort,
                    "thinking": snapshot.thinking_enabled,
                },
            )
            with self._response_lock:
                self._analysis_runner = runner
            self._notify_tool(
                on_tool,
                "start",
                "subvi_agent_analysis",
                {
                    "vi_paths": [job.vi_path for job in jobs],
                    "vi_names": [job.vi_name for job in jobs],
                    "total": len(jobs),
                },
            )
            try:
                outcomes = runner.analyze_many(jobs, stop_event=stop_event)
            except Exception as exc:  # noqa: BLE001 - 已完成的 VI 仍可 fan-in
                log_event(
                    "subvi analysis phase failed: {}: {}".format(
                        type(exc).__name__, exc
                    ),
                    level="WARNING",
                )
                outcomes = []
            finally:
                with self._response_lock:
                    self._analysis_runner = None
            for outcome in outcomes:
                entry = self._subvi_digest_entry(outcome)
                if entry:
                    try:
                        depth = int(outcome.job.depth)
                    except (TypeError, ValueError, AttributeError):
                        depth = 1
                    name = outcome.job.vi_name or Path(outcome.job.vi_path).stem
                    digest_entries.append((depth, name, entry))
                self._fan_in_subvi_analysis(
                    tool_registry,
                    work,
                    on_tool,
                    outcome,
                    quiet=bool(getattr(outcome, "cached", False)),
                )

        if not digest_entries:
            return ""
        limit = max(
            3000, int(getattr(self.settings, "max_input_chars", 48000)) // 4
        )
        return self._budget_subvi_digest_entries(digest_entries, limit)

    @staticmethod
    def _budget_subvi_digest_entries(
        entries: List[tuple[int, str, str]],
        limit: int,
    ) -> str:
        """Keep prioritized VI entries whole and name any omitted entries."""

        ordered = sorted(entries, key=lambda item: (item[0], item[1].lower()))
        kept: List[str] = []
        omitted: List[str] = []
        used = 0
        for _depth, name, entry in ordered:
            addition = len(entry) + (2 if kept else 0)
            if used + addition <= limit:
                kept.append(entry)
                used += addition
            else:
                omitted.append(name)
        if omitted:
            prefix = "- 因上下文预算省略的 VI 条目："
            while True:
                available = max(0, limit - used - (2 if kept else 0) - len(prefix))
                visible: List[str] = []
                names_used = 0
                for name in omitted:
                    addition = len(name) + (1 if visible else 0)
                    if names_used + addition > available:
                        break
                    visible.append(name)
                    names_used += addition
                hidden_count = len(omitted) - len(visible)
                suffix = "等 {} 个".format(len(omitted)) if hidden_count else ""
                name_text = "、".join(visible)
                if suffix:
                    name_text = (name_text + "，" if name_text else "") + suffix
                note = prefix + name_text
                addition = len(note) + (2 if kept else 0)
                if name_text and used + addition <= limit:
                    kept.append(note)
                    break
                if not kept:
                    break
                removed = kept.pop()
                used -= len(removed) + (2 if kept else 0)
                removed_name = next(
                    (
                        name
                        for _depth, name, entry in ordered
                        if entry == removed
                    ),
                    "其他 VI",
                )
                omitted.insert(0, removed_name)
        return "\n\n".join(kept)

    @staticmethod
    def _subvi_digest_entry(outcome: Any) -> str:
        """Render parent-safe compact logic plus provenance-preserving facts."""

        if outcome.status not in {"succeeded", "degraded"}:
            return ""
        fact_lines = _critical_fact_lines(
            getattr(outcome, "critical_facts", []),
            limit=2200,
        )
        if not str(outcome.compact_summary or "").strip() and not fact_lines:
            return ""
        name = outcome.job.vi_name or Path(outcome.job.vi_path).stem
        try:
            depth = int(outcome.job.depth)
        except (TypeError, ValueError, AttributeError):
            depth = 1
        role = "主 VI" if depth == 0 else "子 VI"
        status_note = ""
        reasons = getattr(outcome, "degradation_reasons", []) or []
        if outcome.status == "degraded":
            detail = "；".join(
                _clean_digest_text(item, limit=240)
                for item in reasons[:2]
                if str(item).strip()
            )
            status_note = "，降级{}".format("：" + detail if detail else "")
        elif not bool(getattr(outcome, "coverage_complete", True)):
            status_note = "，覆盖不完整"
        if not bool(getattr(outcome, "fact_capture_complete", False)):
            status_note += "，关键事实捕获不完整"
        entry = "- {}（{}{}）".format(name, role, status_note)
        facts_text = ""
        if fact_lines:
            facts_text = "\n  关键事实：\n" + "\n".join(fact_lines)
        body_limit = max(0, 3000 - len(entry) - len(facts_text) - 2)
        body = _clean_digest_text(outcome.compact_summary, limit=min(2000, body_limit))
        if body:
            entry += "：" + body
        entry += facts_text
        return entry

    def _fan_in_subvi_analysis(
        self,
        tool_registry: Any,
        work: List[Dict[str, object]],
        on_tool: Optional[Callable[[str, str, Dict[str, Any]], None]],
        outcome: Any,
        *,
        quiet: bool = False,
    ) -> None:
        """成功 VI：清 pending/覆盖门 + 双通道记忆（registry + work/tool_memory）。

        ``quiet=True`` 用于产物缓存命中：只做标记与记忆，不重复发 UI 事件。
        """

        succeeded = outcome.status in {"succeeded", "degraded"}
        recorder = getattr(tool_registry, "record_analysis_status", None)
        if callable(recorder):
            recorder(Path(outcome.job.vi_path), outcome.status)
        payload: Dict[str, Any] = {
            "tool": "subvi_agent_analysis",
            "vi_name": outcome.job.vi_name,
            "canceled": outcome.status == "canceled",
        }
        if succeeded:
            payload.update(
                {
                    "vi_path": outcome.job.vi_path,
                    "ok": True,
                    "degraded": outcome.status == "degraded",
                    "cached": bool(getattr(outcome, "cached", False)),
                    "pseudo_total_chars": int(outcome.total_chars),
                    "coverage_complete": bool(outcome.coverage_complete),
                    "analysis_file": outcome.artifact_path,
                    "compact_summary": outcome.compact_summary,
                    "critical_facts": [
                        dict(item)
                        for item in getattr(outcome, "critical_facts", []) or []
                        if isinstance(item, dict)
                    ][:16],
                    "fact_capture_complete": bool(
                        getattr(outcome, "fact_capture_complete", False)
                    ),
                    "polish_status": str(
                        getattr(outcome, "polish_status", "not_run")
                    ),
                    "degradation_reasons": list(
                        getattr(outcome, "degradation_reasons", []) or []
                    )[:8],
                }
            )
        else:
            # 失败/取消不带 vi_path：done 事件会把它落成 tool_memory.local_path
            # 而被视作已读，切断 nudge 兜底——失败的子 VI 必须保持 pending。
            payload.update(
                {
                    "ok": False,
                    "error": str(outcome.error or "子 VI 独立分析未完成"),
                }
            )
        if not quiet:
            self._notify_tool(on_tool, "done", "subvi_agent_analysis", payload)
        if not succeeded:
            return
        marker = getattr(tool_registry, "mark_subvi_analyzed", None)
        if callable(marker):
            try:
                marker(Path(outcome.job.vi_path), int(outcome.total_chars))
            except Exception:  # noqa: BLE001 - 标记失败不影响摘要注入
                pass
        memory_payload = dict(payload)
        memory_payload.pop("analysis_file", None)
        memory = persisted_tool_memory("subvi_agent_analysis", memory_payload)
        if outcome.artifact_path:
            memory["analysis_file"] = outcome.artifact_path
        upsert_persisted_tool_memory(work, memory)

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

        payload = CompatibleChatClient._read_record_payload(record_path)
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
