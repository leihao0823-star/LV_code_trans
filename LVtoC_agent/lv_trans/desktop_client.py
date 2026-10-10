"""Desktop compatibility API and legacy archive persistence."""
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

from lv_trans.common.logger import log_event
from lv_trans.desktop_secrets import protect_secret, unprotect_secret
from lv_trans.llm.secrets import get_secret_store
from lv_trans.llm.model_settings import (
    DEFAULT_SYSTEM_PROMPT,
    ModelProviderPreset,
    GLM_PAAS_BASE_URL,
    GLM_CODING_BASE_URL,
    MODEL_PROVIDER_PRESETS,
    normalize_model_provider,
    model_provider_preset,
    _strip_chat_completions_suffix,
    _is_internal_forwarding_base_url,
    canonical_provider_base_url,
    display_model_name,
    app_data_dir,
    ModelSettings as _CoreModelSettings,
    apply_known_model as _core_apply_known_model,
)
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
from lv_trans.agent.runtime import (
    TOOL_SYSTEM_INSTRUCTION,
    VI_ACCESS_INSTRUCTIONS,
    _COMPLETE_VI_ANALYSIS_RE,
    _PENDING_WORK_RE,
    requests_complete_vi_analysis,
    pending_pseudocode_coverage,
    _coverage_read_prompt,
    _coverage_final_prompt,
    agent_may_self_read,
    agent_may_analyze_discovered_subvis,
    pending_subvi_reads,
    _pending_read_prompt,
    _final_synthesis_message,
    announces_pending_tool_work,
    vi_access_instruction,
    _VI_SUMMARY_ORGANIZATION_RULES,
    _SYMBOL_LIFT_RULES,
    _VI_FINAL_SUMMARY_RULES,
    _FINAL_SYNTHESIS_PROMPT,
    labview_instability_reason,
    _labview_circuit_result,
    _PLAINTEXT_SECTION_CALL_RE,
    _PLAINTEXT_SECTION_ARGUMENT_RE,
    plaintext_section_tool_calls,
    _assistant_with_tool_calls,
    fallback_conversion_target,
    persisted_tool_memory,
    upsert_persisted_tool_memory,
    remembered_subvi_paths,
    _VI_OPERATION_TOOL_NAMES,
    _FOLDER_OPERATION_TOOL_NAMES,
    recently_operated_vi_paths,
    recently_operated_folder_paths,
    _recently_operated_paths,
    requests_remembered_subvi_collection,
    _latest_proposed_subvi_paths,
    approval_candidate_vi_paths,
    _resolved_followup_vi_paths,
    _resolved_followup_folder_paths,
    _explicit_refresh_requested,
    _has_reusable_inspection_memory,
    AgentRuntime,
)


from lv_trans.agent.subtasks import _latest_inspected_vi_path


class ModelSettings(_CoreModelSettings):
    """Legacy patchable persistence boundary; the settings model lives in llm."""

    @classmethod
    def load(cls, *, directory=None, secret_store=None):
        return super().load(directory=directory if directory is not None else app_data_dir(),
                            secret_store=secret_store if secret_store is not None else get_secret_store())

    def save_local(self, *, directory=None, secret_store=None):
        return super().save_local(directory=directory if directory is not None else app_data_dir(),
                                 secret_store=secret_store if secret_store is not None else get_secret_store())


def apply_known_model(settings, model_name, *, secret_store=None):
    return _core_apply_known_model(settings, model_name,
                                  secret_store=secret_store if secret_store is not None else get_secret_store())


class CompatibleChatClient(AgentRuntime):
    """Legacy API; execution lives in AgentRuntime and ProviderTransport."""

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
