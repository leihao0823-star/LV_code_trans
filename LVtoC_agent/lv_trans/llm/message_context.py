"""Bounded messages and continuation utilities for compatibility."""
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

from lv_trans.desktop_tools import tool_result_text

_DIGEST_INTERNAL_ID_RE = re.compile(
    r"\b(?:ter|reg|loopTunnel|ctl)_[A-Za-z0-9_]+\b"
)


_DIGEST_INTERNAL_ID_RE = re.compile(r"(?:(?:Node|Term|Terminal|Wire|Structure|Diagram|Event|Tunnel|ShiftReg)_\d+|(?:ter|reg|node|wire|diag|str)_\w+)")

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
