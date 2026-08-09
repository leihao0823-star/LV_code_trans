"""Model-agnostic chat client and local persistence for the desktop app."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional

from .agents.aggregation import aggregate_batch_reports
from .ai.client import AiConfig
from .desktop.action_policy import AgentMode, mode_instruction
from .desktop_tools import (
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)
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
桌面宿主提供 inspect_vi、convert_vi、inspect_vi_folder 和 convert_vi_folder 本地工具。用户给出本地 .vi 路径后，
回答 VI 内部逻辑前必须先调用 inspect_vi。
若上下文中已有“LV Agent 本地工具记忆”，它是桌面宿主保存的真实工具结果；除非用户明确要求重新解析
或说明文件已修改，否则必须复用该记忆，不得为同一 VI 重复调用 inspect_vi。
“解析、读取、检查、解释、说明 VI”只表示读取和分析，严禁据此生成 Python 或 C 代码。
只有用户在当前一轮同时明确要求“转换/生成/导出代码”并明确指定 Python 或 C 时，才可调用 convert_vi。
用户只说“转换”但未指定语言时，应询问目标语言，严禁默认选择 Python 或 C。
文件名、路径中的 Convert/Python/C 以及历史消息中的转换要求，都不构成当前一轮的转换授权。
用户通过桌面端选择多个 VI 或 VI 文件夹时，本地工具逐个处理，模型一次只分析一个 VI。
工具结果是本地事实，应明确区分成功、降级和错误状态。不要声称无法访问已经由工具授权的路径，
也不要假装读取或运行用户没有明确提供的 VI。生成源码已写入本地产物时，引用文件路径并总结，
不要在对话中重复输出整份源码或整段伪代码。
使用清晰、紧凑的中文；代码放在带语言标记的 Markdown 代码块中。"""

TOOL_SYSTEM_INSTRUCTION = """你运行在 LV Agent 桌面宿主中。
宿主会自动读取用户明确给出的本地 VI，并可能提供“本地工具结果”。
这些结果来自实际 LabVIEW 提取/转换框架，不是用户的描述；请直接据此回答。
上下文中的“LV Agent 本地工具记忆”同样来自真实工具且已持久化；文件未修改时直接复用，
不要再次调用 inspect_vi。用户明确要求转换时，宿主可以直接执行 convert_vi，无需先重复读取。
需要进一步执行时使用对应的单 VI 或文件夹批量工具，禁止编造工具结果或要求用户手工描述已成功读取的 VI。
严格按用户当前一轮的意图行动：“解析、读取、检查、解释、说明”只能检查 VI，不能转换。
仅当当前一轮明确要求转换并明确指定 Python 或 C 时才允许使用转换工具；未指定目标语言时先询问，不能自行选择。
不得把文件名、路径文本或历史轮次中的转换要求当作当前转换授权。
多 VI 结果必须逐个简洁说明；引用本地产物路径，不复述完整源码或伪代码。"""

_OUTPUT_TRUNCATED = "\n\n[输出已达到桌面端长度上限，剩余内容已停止生成。]"
_CONTEXT_TRUNCATED = "\n...[中间内容已按上下文预算省略]...\n"
_MEMORY_HEADER = "对话记忆摘要（桌面端自动压缩，原始长文本和代码未重复发送）："
_TOOL_MEMORY_HEADER = "LV Agent 本地工具记忆（桌面端自动保存，请勿重复执行同一读取）："
_MAX_TOOL_ARGUMENT_CHARS = 100000


class _RequestCanceled(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelProviderPreset:
    """Built-in endpoint and model defaults for a supported provider."""

    name: str
    base_url: str
    default_model: str


MODEL_PROVIDER_PRESETS: Dict[str, ModelProviderPreset] = {
    "GLM": ModelProviderPreset(
        name="GLM",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        default_model="glm-5.2",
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
    same_provider = normalize_model_provider(
        settings.provider,
        settings.base_url,
    ) == preset.name
    api_key = settings.api_key if same_provider else ""
    if not api_key:
        try:
            api_key = get_secret_store().get_api_key(
                preset.name,
                preset.base_url,
            )
        except Exception:
            api_key = ""
    settings.provider = preset.name
    settings.base_url = preset.base_url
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
    model: str = "glm-5.2"
    api_key: str = ""
    timeout_seconds: int = 300
    temperature: float = 0.2
    max_output_tokens: int = 4096
    max_output_chars: int = 60000
    max_input_chars: int = 48000
    thinking_enabled: bool = True
    show_thinking: bool = False
    agent_mode: str = AgentMode.AUTO.value
    reasoning_effort: str = EffortLevel.OFF.value
    system_prompt: str = DEFAULT_SYSTEM_PROMPT

    @classmethod
    def load(cls) -> "ModelSettings":
        """Load project/env defaults, then non-secret desktop preferences."""
        config = AiConfig.load()
        preset = model_provider_preset(config.provider_hint, config.base_url)
        settings = cls(
            provider=preset.name,
            base_url=preset.base_url,
            model=config.model or preset.default_model,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
        )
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
                settings.base_url = stored_preset.base_url
                for key in (
                    "model",
                    "timeout_seconds",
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
        data["base_url"] = preset.base_url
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
    """Extract a complete assistant message, including native tool calls."""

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
    compact_limit = max(1200, int(max_chars) - 320)
    content = (
        "{}\n"
        "工具：{}\n"
        "路径：{}\n"
        "目标：{}\n"
        "状态：{}\n"
        "压缩结果：{}"
    ).format(
        _TOOL_MEMORY_HEADER,
        name,
        local_path or "（无路径）",
        target or "读取/分析",
        state,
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


def _resolved_followup_vi_paths(
    latest_content: str,
    conversation_paths: List[str],
) -> List[str]:
    """Resolve a basename/pronoun follow-up to one unambiguous historic VI."""

    explicit = extract_vi_paths(latest_content)
    if explicit:
        return explicit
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
                else 1
                if role == "tool"
                else 2
                if role == "assistant"
                else 3
                if role == "user" and index != last_index
                else 4
                if role == "system"
                else 5
            )
            candidates.append((priority, -len(content), index))
        if not candidates:
            break
        _, _, index = min(candidates)
        current = str(messages[index]["content"])
        reduction = total - budget + 120
        new_limit = max(220, len(current) - reduction)
        if new_limit >= len(current):
            break
        messages[index]["content"] = _trim_middle(current, new_limit)
    return messages


def compact_messages(
    messages: Iterable[Dict[str, object]],
    max_chars: int,
) -> List[Dict[str, object]]:
    """Build bounded prompt memory while retaining recent complete tool turns."""

    budget = max(4000, int(max_chars))
    source = [dict(message) for message in messages]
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

    def _is_glm(self) -> bool:
        return (
            self.settings.provider.strip().upper() == "GLM"
            or "bigmodel.cn" in self.settings.base_url.lower()
        )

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
        payload: Dict[str, object] = {
            "model": self.settings.model,
            "messages": provider_messages,
            "temperature": self.settings.temperature,
            "stream": stream,
            "max_tokens": max(
                256,
                int(max_tokens or self.settings.max_output_tokens),
            ),
        }
        effort = EffortLevel.parse(self.settings.reasoning_effort)
        if self.settings.thinking_enabled:
            adapter = get_provider_adapter(self.settings.provider)
            adapter.apply_effort_mapping(
                payload,
                effort,
                self.settings.model,
            )
        else:
            payload.pop("reasoning_effort", None)
        if self._is_glm():
            payload["thinking"] = {
                "type": "enabled" if self.settings.thinking_enabled else "disabled"
            }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            if stream and self._is_glm():
                payload["tool_stream"] = True
        return payload

    def _request(self, payload: Dict[str, object], accept: str) -> urllib.request.Request:
        if not self.settings.api_key:
            raise RuntimeError("请先在模型设置中填写 API Key")
        return urllib.request.Request(
            normalize_chat_endpoint(self.settings.base_url),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": accept,
                "Authorization": "Bearer " + self.settings.api_key,
            },
            method="POST",
        )

    @staticmethod
    def _provider_error(exc: urllib.error.HTTPError) -> RuntimeError:
        detail = exc.read().decode("utf-8", errors="replace")[:800]
        return RuntimeError("模型服务返回 HTTP {}：{}".format(exc.code, detail))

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
            yield (
                "\n\n[回答已自动续写一次；剩余超长细节不再展开。"
                "转换源码请以本地产物文件为准。]"
            )

    def _continue_after_length(
        self,
        work: List[Dict[str, object]],
        assistant: Dict[str, object],
        stop_event: threading.Event,
        on_reasoning: Optional[Callable[[str], None]],
    ) -> Iterator[str]:
        """Continue once, asking the model to finish compactly without repetition."""

        if assistant.get("finish_reason") != "length" or stop_event.is_set():
            return assistant
        previous = dict(assistant)
        previous.pop("finish_reason", None)
        previous.pop("truncated", None)
        work.append(previous)
        work.append(
            {
                "role": "user",
                "content": (
                    "从刚才中断处继续，只补充尚未完成的结论。不要重复已有内容，"
                    "不要展开完整源码或伪代码；控制在 800 个中文字符以内。"
                ),
            }
        )
        yield "\n\n"
        return (
            yield from self._stream_turn(
                work,
                stop_event,
                tools=None,
                on_reasoning=on_reasoning,
                output_char_limit=min(
                    6000,
                    int(self.settings.max_output_chars),
                ),
                max_tokens=min(
                    1200,
                    int(self.settings.max_output_tokens),
                ),
                mark_length=False,
            )
        )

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
    ) -> Iterator[str]:
        """Stream one assistant turn and return its assembled message."""

        payload = self._chat_payload(
            messages,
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
            with self._open_response(request, stop_event) as response:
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
                            visible += _OUTPUT_TRUNCATED
                            assistant["content"] = visible
                            assistant["truncated"] = True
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
                    if reasoning and reasoning_chars < char_limit:
                        remaining_reasoning = char_limit - reasoning_chars
                        reasoning_piece = reasoning[:remaining_reasoning]
                        reasoning_parts.append(reasoning_piece)
                        reasoning_chars += len(reasoning_piece)
                        if on_reasoning is not None and reasoning_piece:
                            on_reasoning(reasoning_piece)

                    text = _text_content(delta.get("content"))
                    if text and content_chars >= char_limit:
                        truncated = True
                    if text and content_chars < char_limit:
                        remaining = char_limit - content_chars
                        visible = text[:remaining]
                        if visible:
                            content_parts.append(visible)
                            content_chars += len(visible)
                            yield visible
                        if len(text) > remaining:
                            truncated = True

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

                    if truncated:
                        break
        except urllib.error.HTTPError as exc:
            raise self._provider_error(exc) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError("无法连接模型服务：{}".format(exc.reason)) from exc
        except TimeoutError as exc:
            raise RuntimeError("模型请求超时") from exc
        finally:
            with self._response_lock:
                self._active_response = None

        if truncated:
            content_parts.append(_OUTPUT_TRUNCATED)
            yield _OUTPUT_TRUNCATED
        elif mark_length and finish_reason in {"length", "model_context_window_exceeded"}:
            marker = (
                "\n\n[模型因达到输出长度限制而停止。]"
                if finish_reason == "length"
                else "\n\n[模型报告上下文窗口已超限；桌面端已停止本轮。]"
            )
            content_parts.append(marker)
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
        work.insert(0, {"role": "system", "content": TOOL_SYSTEM_INSTRUCTION})
        registry_mode = getattr(tool_registry, "agent_mode", AgentMode.AUTO)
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
        conversation_paths: List[str] = []
        conversation_folders: List[str] = []
        for message in reversed(user_messages):
            content = str(message.get("content", ""))
            for path in extract_vi_paths(content):
                if path not in conversation_paths:
                    conversation_paths.append(path)
            for folder in extract_vi_folder_paths(content):
                if folder not in conversation_folders:
                    conversation_folders.append(folder)

        batch_reports: List[Dict[str, Any]] = []
        local_action_completed = False
        if latest_user is not None:
            latest_content = str(latest_user.get("content", ""))
            paths = _resolved_followup_vi_paths(
                latest_content,
                conversation_paths,
            )
            folders = extract_vi_folder_paths(latest_content)
            target = (
                authorized_target
                if callable(target_reader)
                else fallback_conversion_target(latest_content)
            )
            local_results: List[str] = []
            local_result_label = "本地 VI 检查"
            if len(paths) > 1 or (paths and folders):
                path_results: List[Dict[str, Any]] = []
                tool_name = "convert_vi_batch" if target else "inspect_vi_batch"
                local_tool = "convert_vi" if target else "inspect_vi"
                for path in paths:
                    if stop_event.is_set():
                        return
                    arguments: Dict[str, Any] = {"vi_path": path}
                    if target:
                        arguments = {"vi_path": path, "target": target}
                    self._notify_tool(on_tool, "start", local_tool, arguments)
                    result = self._execute_tool(
                        tool_registry,
                        local_tool,
                        arguments,
                    )
                    self._notify_tool(on_tool, "done", local_tool, result)
                    path_results.append(result)
                batch_reports.append(
                    self._make_direct_batch_report(
                        tool_name,
                        path_results,
                        target,
                    )
                )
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
                    available_tools = []
                else:
                    local_tool = "inspect_vi"
                    arguments = {"vi_path": vi_path}
                if local_tool:
                    self._notify_tool(on_tool, "start", local_tool, arguments)
                    result = self._execute_tool(
                        tool_registry,
                        local_tool,
                        arguments,
                    )
                    self._notify_tool(on_tool, "done", local_tool, result)
                    local_results.append(tool_result_text(result))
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
                    report = self._execute_tool(
                        tool_registry,
                        "convert_vi_folder",
                        arguments,
                    )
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
                    report = self._execute_tool(
                        tool_registry,
                        "inspect_vi_folder",
                        arguments,
                    )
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

        for _round in range(6):
            if stop_event.is_set():
                return
            try:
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
                        result = self._execute_tool(
                            tool_registry,
                            "convert_vi",
                            arguments,
                        )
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
                        result = self._execute_tool(
                            tool_registry,
                            "convert_vi_folder",
                            arguments,
                        )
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
            if not calls:
                assistant = yield from self._continue_after_length(
                    work,
                    assistant,
                    stop_event,
                    on_reasoning,
                )
                try:
                    calls = tool_calls_from_message(assistant)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError(
                        "模型续写返回了无效的工具参数：{}".format(exc)
                    ) from exc
            if not calls:
                if assistant.get("finish_reason") == "length":
                    yield (
                        "\n\n[回答已自动续写一次；剩余超长细节不再展开。"
                        "转换源码请以本地产物文件为准。]"
                    )
                return

            work.append(assistant)
            for call in calls:
                if stop_event.is_set():
                    return
                self._notify_tool(on_tool, "start", call.name, call.arguments)
                result = self._execute_tool(tool_registry, call.name, call.arguments)
                self._notify_tool(on_tool, "done", call.name, result)
                work.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": tool_result_text(result),
                    }
                )
        raise RuntimeError("模型连续调用工具次数过多，已安全停止")

    @staticmethod
    def _make_direct_batch_report(
        tool_name: str,
        values: List[Dict[str, Any]],
        target: Optional[str],
    ) -> Dict[str, Any]:
        results = []
        for value in values:
            if tool_name == "inspect_vi_batch":
                results.append(
                    {
                        "vi_path": value.get("vi_path", ""),
                        "ok": bool(value.get("ok")),
                        "degraded": bool(value.get("degraded")),
                        "pseudo_preview": _trim_middle(
                            str(value.get("pseudo_code", "")),
                            1600,
                        ),
                        "pseudo_chars": len(str(value.get("pseudo_code", ""))),
                        "errors": list(value.get("errors", [])),
                        "error_codes": list(value.get("error_codes", [])),
                        "labview_dialogs_auto_closed": value.get(
                            "labview_dialogs_auto_closed",
                            0,
                        ),
                        "labview_dialog_notices": list(
                            value.get("labview_dialog_notices", [])
                        ),
                    }
                )
            else:
                validation = value.get("validation", {})
                results.append(
                    {
                        "vi_path": value.get("vi_path", ""),
                        "ok": bool(value.get("ok")),
                        "degraded": bool(value.get("degraded")),
                        "target": value.get("target", target),
                        "ast_ops": value.get("ast_ops", 0),
                        "source_file": value.get("source_file", ""),
                        "output_dir": value.get("output_dir", ""),
                        "syntax_ok": validation.get("syntax_ok"),
                        "result_ok": validation.get("result_ok"),
                        "lowering_status": validation.get("lowering_status"),
                        "errors": list(value.get("errors", [])),
                        "warnings": list(value.get("warnings", [])),
                        "labview_dialogs_auto_closed": value.get(
                            "labview_dialogs_auto_closed",
                            0,
                        ),
                        "labview_dialog_notices": list(
                            value.get("labview_dialog_notices", [])
                        ),
                    }
                )
        return {
            "tool": tool_name,
            "target": target,
            "total_files": len(results),
            "processed_files": len(results),
            "results": results,
            "labview_dialogs_auto_closed": sum(
                int(item.get("labview_dialogs_auto_closed", 0) or 0)
                for item in results
            ),
        }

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
        """Send one compact aggregate to the main model instead of one call per VI."""

        aggregate = aggregate_batch_reports(reports)
        if aggregate.total == 0:
            yield "\n没有可提交给模型的批量结果。\n"
            return
        context_limit = max(3000, int(self.settings.max_input_chars) - 5000)
        aggregate_text = aggregate.model_text(max_chars=context_limit)
        prompt = (
            "用户原始请求：\n{}\n\n"
            "桌面宿主已让独立任务处理每个 VI，并将完整数据保存在本地产物中。"
            "请只基于下面的结构化汇总统一分析：逐项区分成功、降级、失败，说明关键逻辑和产物路径；"
            "优先说明失败/降级项；禁止输出完整源码、完整伪代码或重复原始请求。\n\n{}"
        ).format(
            _trim_middle(user_request, 1800),
            aggregate_text,
        )
        last_assistant = yield from self._stream_turn(
            [
                {"role": "system", "content": TOOL_SYSTEM_INSTRUCTION},
                {"role": "user", "content": prompt},
            ],
            stop_event,
            tools=None,
            on_reasoning=on_reasoning,
            output_char_limit=max(1000, int(self.settings.max_output_chars)),
            max_tokens=int(self.settings.max_output_tokens),
            mark_length=False,
        )
        if last_assistant.get("finish_reason") == "length":
            yield "\n[批量说明已达到长度上限；完整结果请查看本地报告。]\n"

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


def load_conversations() -> List[Dict[str, object]]:
    root = app_data_dir()
    primary = root / "conversations.json"
    recovery = root / "conversations.recovery.json"

    # A recovery file is only written when the background writer could not be
    # joined during shutdown.  It must remain authoritative even when an older
    # in-flight primary write finishes afterward and receives a newer mtime.
    try:
        value = json.loads(recovery.read_text(encoding="utf-8"))
        if isinstance(value, list):
            try:
                recovery.replace(primary)
            except OSError:
                pass
            return value
    except (OSError, ValueError, TypeError):
        pass

    try:
        value = json.loads(primary.read_text(encoding="utf-8"))
        if isinstance(value, list):
            return value
    except (OSError, ValueError, TypeError):
        pass
    return []


def _save_conversation_file(
    conversations: List[Dict[str, object]],
    filename: str,
) -> None:
    path = app_data_dir() / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(conversations, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def save_conversations(conversations: List[Dict[str, object]]) -> None:
    _save_conversation_file(conversations, "conversations.json")


def save_conversation_recovery(
    conversations: List[Dict[str, object]],
) -> None:
    """Write a separate shutdown snapshot without racing the live writer temp."""

    _save_conversation_file(conversations, "conversations.recovery.json")
