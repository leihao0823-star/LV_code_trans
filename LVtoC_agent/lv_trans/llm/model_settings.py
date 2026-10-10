"""Chat settings and presets without a desktop-client dependency."""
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

import ipaddress
from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop_secrets import protect_secret, unprotect_secret
from lv_trans.llm.contracts import EffortLevel, ProviderType, resolve_model_descriptor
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


def apply_known_model(settings: "ModelSettings", model_name: str, *, secret_store=None) -> "ModelSettings":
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
    if not api_key and secret_store is not None:
        try:
            api_key = secret_store.get_api_key(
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
    def load(cls, *, directory=None, secret_store=None) -> "ModelSettings":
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
        path = (Path(directory) if directory is not None else app_data_dir()) / "settings.json"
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
                store = secret_store if secret_store is not None else get_secret_store()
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

    def save_local(self, *, directory=None, secret_store=None) -> Path:
        """Persist preferences and a current-user DPAPI-encrypted API key."""

        path = (Path(directory) if directory is not None else app_data_dir()) / "settings.json"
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
                store = secret_store if secret_store is not None else get_secret_store()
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
