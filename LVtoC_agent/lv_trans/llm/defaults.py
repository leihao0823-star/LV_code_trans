"""Non-secret defaults and pure provider helpers; never load user settings."""
from __future__ import annotations

import hashlib
import ipaddress
import urllib.parse
from dataclasses import dataclass
from types import MappingProxyType
from typing import Dict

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
用户给出多个 .vi 路径时，宿主优先用 inspect_vi_batch 一次性批量读取（共享已有会话、连接失效时停止并报告、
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
        default_model="deepseek-flash",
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


def is_loopback_model_url(base_url: str) -> bool:
    """Recognize explicit HTTP(S) model endpoints on this machine."""
    try:
        parsed = urllib.parse.urlparse(base_url)
        host = parsed.hostname or ""
        return parsed.scheme in {"http", "https"} and (
            host == "localhost" or ipaddress.ip_address(host).is_loopback)
    except ValueError:
        return False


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



MODEL_EXECUTION_FIELDS = (
    "timeout_seconds", "max_retries", "temperature", "max_output_tokens",
    "max_output_chars", "max_input_chars", "show_thinking", "system_prompt",
)
DEFAULT_MODEL_FIELDS = MappingProxyType({
    "provider": "GLM", "base_url": GLM_PAAS_BASE_URL, "model": "glm-5.3",
    "api_protocol": "openai", "timeout_seconds": 300, "max_retries": 2,
    "temperature": 0.2, "max_output_tokens": 32768, "max_output_chars": 60000,
    "max_input_chars": 48000, "thinking_enabled": True, "show_thinking": False,
    "agent_mode": "auto", "reasoning_effort": "off", "system_prompt": DEFAULT_SYSTEM_PROMPT,
})
DEFAULT_PROMPT_SHA256 = hashlib.sha256(DEFAULT_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
