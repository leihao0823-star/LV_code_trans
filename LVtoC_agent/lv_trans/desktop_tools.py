"""Safe local LabVIEW tools exposed to the desktop Agent."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from .agent.intent import (
    _QUOTED_VI_PATH_RE, _BARE_VI_PATH_RE, _QUOTED_VI_FOLDER_RE,
    _MAX_MODEL_TOOL_TEXT, _VERBATIM_MODEL_KEYS, extract_vi_paths,
    extract_vi_folder_paths, requested_conversion_target, _trim_text,
    _compact_model_value, tool_result_text,
    analysis_reset_requested, inspection_refresh_requested, project_analysis_history,
    recursive_vi_analysis_enabled,
)
from .agents import AgentCoordinator, RecursiveParseCoordinator, RecursiveParseRequest
from .agent.ports import CallableToolExecutor, ToolExecutor, ToolExecutorProvider
from .agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME, WRITE_TOOL_NAMES
from .application.desktop_conversion import (
    DesktopSingleConversionPorts, DesktopSingleConversionUseCase,
    DesktopPathPorts, DesktopPathRun, DesktopRecursiveRecovery,
    DesktopClientPorts, DesktopClientCall,
    DesktopInspectionSteps, DesktopInspectionUseCase,
    DesktopFolderConversionSteps, DesktopFolderConversionUseCase,
    DesktopBatchConversionSteps, DesktopBatchConversionUseCase,
    DesktopClosureConversionSteps, DesktopClosureConversionUseCase,
)
from .application.ports import ResourceOwnerProvider, ExecutionContextConsumer, ConversionApplicationConsumer
from .application.context import ExecutionContext, ResourceLedger
from .composition.conversion import compose_conversion, tracked_owner_call
from .contracts.conversion import PolicyRef
from .desktop.action_policy import (
    ActionDecision,
    AgentMode,
    DesktopActionPolicy,
    ToolApprovalRequest,
)
from .agents.contracts import AgentTaskContext, ArtifactRef, SubVIParseRequest
from .bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from .bridge.failure_ledger import RequestFailureLedger
from .batch.freshness import SourceIdentity, make_extraction_record, validate_extraction_record
from .common.exceptions import ExtractError, ExtractErrorCode
from .common.logger import log_event
from .common.polymorphic import instance_paths
from .concurrency import BrokeredAdvisorClient, ComExtractionBroker
from .output_layout import logic_tree_dir
from .graph.dependency import dependency_layers, flatten_layers
from .graph.discovery import ViIndex
from .parser.pseudocode_parser import PseudocodeParser
from .pipeline.single_vi import SingleVIPipeline
from .pipeline.subvi_cache import register_subvi_from_info
from .sdk import SDKLibrary
from .types.naming import bounded_path_component, normalize_key, normalize_filename


# VI 权限模式常量（D5 起为本权威来源；旧 Tk desktop_app 已删除）。
VI_PERMISSION_ASK = "ask"
VI_PERMISSION_AUTO = "auto"
VI_PERMISSION_FULL = "full"
VI_PERMISSION_LABELS = {
    VI_PERMISSION_ASK: "请求批准",
    VI_PERMISSION_AUTO: "替我审批",
    VI_PERMISSION_FULL: "完全访问权限",
}
# Modes where the agent may reach a VI the user never named.
_AGENT_INITIATED_MODES = frozenset({VI_PERMISSION_AUTO, VI_PERMISSION_FULL})

_POLY_WRAPPER_RE = re.compile(
    r"""vibridge\.polymorphicSubVI\(\s*r?["']([^"']+\.vi)["']""",
    re.IGNORECASE,
)
_MAX_TOOL_TEXT = 60000
# 批量逐 VI 轮询不开放工具（无法 read_vi_section 翻页），伪代码预览必须足够长，
# 模型才能把完整代码逻辑直接写进对话；总长仍受输入字符预算约束。
_BATCH_PSEUDO_PREVIEW_CHARS = 12000
_MAX_BATCH_SUMMARIES = 100
_MAX_SECTION_CHARS = 9000
_DEFAULT_SECTION_CHARS = 6000
_MODEL_PSEUDO_PREVIEW_CHARS = 2400
# Fields that must survive _compact_model_value untouched.


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


# 与 desktop_client.labview_instability_reason 同关键词；就地判定以避免 desktop_tools
# 反向依赖 desktop_client（会循环导入）。用于批量循环内“一个 VI 中毒即停止后续开火”。
_LABVIEW_INSTABILITY_KEYWORDS = (
    "com_timeout",
    "timed out",
    "blockingdialogerror",
    "authentication",
    "enter password",
    "com_disconnected",
    "lv_session_unhealthy",
)


def _labview_instability_in_result(result: Dict[str, Any]) -> bool:
    """单个 VI 结果是否表明 LabVIEW 会话已不稳定（COM 超时 / 阻塞对话框 / 密码框）。"""

    if not isinstance(result, dict):
        return False
    if any(isinstance(row, dict) and row.get("session_valid") is False
           for row in result.get("diagnostics", []) or []):
        return True
    parts: List[str] = []
    for key in ("error_codes", "errors"):
        value = result.get(key)
        if isinstance(value, list):
            parts.append(" ".join(str(v) for v in value))
        elif value:
            parts.append(str(value))
    for key in ("note", "error"):
        if result.get(key):
            parts.append(str(result.get(key)))
    haystack = " ".join(parts).casefold()
    return any(keyword in haystack for keyword in _LABVIEW_INSTABILITY_KEYWORDS)


def _terminal_extract_failure(result: Dict[str, Any]) -> bool:
    return bool(result.get("terminal_failure") or any(
        isinstance(row, dict) and (row.get("retryable") is False or row.get("session_valid") is False)
        for row in result.get("diagnostics", []) or []
    ))


def _session_skipped_diagnostics(vi_path: Path) -> List[Dict[str, Any]]:
    return [ExtractError(
        ExtractErrorCode.LV_SESSION_UNHEALTHY,
        "前序调用使会话失效；该 VI 未执行提取",
        str(vi_path),
        details={"stage": "session_gate", "classification": "session_unhealthy"},
    ).to_dict()]


def _batch_max_restarts(default: int = 3) -> int:
    """Explicitly permitted recovery budget, never an authorization to restart.

    Registry and client policies default to False. Structured terminal failures
    stop before recovery; zero also disables the legacy batch recovery budget.
    """

    raw = os.environ.get("LV_TRANS_BATCH_MAX_RESTARTS", str(default)).strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _polymorphic_wrappers(pseudo_code: str) -> List[str]:
    """Polymorphic VI paths named by ``polymorphicSubVI`` calls in pseudo-code."""

    found: List[str] = []
    seen = set()
    for match in _POLY_WRAPPER_RE.finditer(pseudo_code or ""):
        raw = match.group(1).strip()
        key = os.path.normcase(os.path.normpath(raw))
        if key not in seen:
            seen.add(key)
            found.append(raw)
    return found


def discover_existing_subvi_paths(vi_path: Path, pseudo_code: str) -> List[str]:
    """Return real subVI files referenced by extracted pseudo-code."""

    raw_paths: List[str] = []
    try:
        raw_paths.extend(
            PseudocodeParser().parse(vi_path, pseudo_code).subvi_dependencies
        )
    except Exception:
        pass
    raw_paths.extend(extract_vi_paths(pseudo_code))
    # A polymorphic wrapper is the only path the pseudo-code can name — its
    # instances appear in no diagram anywhere.  Register every instance, not
    # just the selected one: the user typically wants to inspect them by name,
    # and a path absent here can never become an approval candidate later.
    for wrapper in _polymorphic_wrappers(pseudo_code):
        raw_paths.extend(instance_paths(wrapper))

    found: List[str] = []
    seen = set()
    for raw in raw_paths:
        candidate = Path(str(raw).strip().strip("'\""))
        candidates = [candidate]
        if not candidate.is_absolute():
            candidates = [
                vi_path.parent / candidate,
                vi_path.parent / candidate.name,
            ]
        resolved = next(
            (item.resolve() for item in candidates if item.is_file()),
            None,
        )
        if resolved is None or resolved.suffix.lower() != ".vi":
            continue
        key = _path_key(resolved)
        if key == _path_key(vi_path) or key in seen:
            continue
        seen.add(key)
        found.append(str(resolved))
    return found


@dataclass
class _DesktopInspectionWork:
    """Live state of one host use case; no durable plan or authority."""
    stamp: Any
    batch_dir: Any
    records_dir: Any
    vi_paths: Any
    progress_tool: Any
    folder: Any = None
    recursive: Any = None
    vi_path_values: Any = None
    pre_failed: Any = None
    summaries: Any = None
    succeeded: Any = None
    degraded: Any = None
    failed: Any = None
    labview_unstable: Any = None
    parse_results: Any = None
    aggregate: Any = None
    parse_report_path: Any = None
    parse_failed: Any = None


@dataclass
class _DesktopFolderWork:
    """Live state of one host use case; no durable plan or authority."""
    folder: Any
    normalized_target: Any
    recursive: Any
    stamp: Any
    batch_dir: Any
    records_dir: Any
    vi_paths: Any
    extraction_summaries: Any = None
    payload_by_path: Any = None
    record_by_path: Any = None
    extraction_unstable: Any = None
    extraction_restarts: Any = None
    parse_results: Any = None
    aggregate: Any = None
    parse_report_path: Any = None
    parse_by_path: Any = None
    shared_sdk: Any = None
    terminal_by_path: Any = None
    generation_paths: Any = None
    generation_unstable: Any = None


@dataclass
class _DesktopBatchWork:
    """Live state of one host use case; no durable plan or authority."""
    normalized_target: Any
    stamp: Any
    batch_dir: Any
    valid_paths: Any
    pre_failed: Any
    vi_path_values: Any
    results: Any = None
    succeeded: Any = None
    degraded: Any = None
    failed: Any = None
    labview_unstable: Any = None


@dataclass
class _DesktopClosureWork:
    """Live state of one host use case; no durable plan or authority."""
    vi_path: Any
    target: Any
    output_dir: Any
    agent: Any
    result: Any = None
    tree_info: Any = None
    tree_file: Any = None
    tree: Any = None
    nodes: Any = None
    edges: Any = None
    prepared: Any = None
    terminal: Any = None
    paths: Any = None
    ordered: Any = None
    unstable: Any = None


class DesktopToolRegistry(ToolExecutorProvider, ResourceOwnerProvider, ExecutionContextConsumer):
    """Tool registry with user-path authorization and deterministic execution."""

    def __init__(
        self,
        output_root: Path | None = None,
        *,
        com_broker: ComExtractionBroker | None = None,
        agent_mode: AgentMode | str = AgentMode.AUTO,
        approval_callback: Optional[Callable[[ToolApprovalRequest], bool]] = None,
        allow_process_restart: bool = False,
        publication_service=None,
    ) -> None:
        if publication_service is not None:
            from .delivery.publication import PublicationService
            if type(publication_service) is not PublicationService:
                raise TypeError('Expected a concrete publication service')
            output_root = publication_service.stage_directory('desktop', 'root')
        self._publication_service = publication_service
        project_root = Path(__file__).resolve().parents[1]
        self.output_root = (output_root or project_root / "output" / "desktop_agent").resolve()
        self._com_broker = com_broker or ComExtractionBroker()
        self._owns_com_broker = com_broker is None
        self._execution_context = None
        self._owns_execution_context = False
        self._execution_local = threading.local()
        self._legacy_owner_resources = ResourceLedger()
        self._conversion_capture_lock = threading.Lock()
        self._conversion_capture = None
        self._allowed_vi_paths = set()
        self._allowed_vi_folders = set()
        self._approved_vi_paths = set()
        self._approved_vi_folders = set()
        self._user_approvals_configured = False
        self._authorized_vi_path_values: List[str] = []
        self._authorized_vi_folder_values: List[str] = []
        self._request_folder_targets: Dict[str, List[Path]] = {}
        self._recursive_analysis_enabled = True
        self._allowed_conversion_target: str | None = None
        self._permission_mode = VI_PERMISSION_ASK
        self._auto_granted_log: List[str] = []
        self._path_resolution_log: List[str] = []
        self.action_policy = DesktopActionPolicy(agent_mode)
        self._approval_callback = approval_callback
        self.allow_process_restart = bool(allow_process_restart)
        self._failure_ledger = RequestFailureLedger()
        self._inspect_cache: Dict[tuple, Dict[str, Any]] = {}
        self._pseudo_source_cache: Dict[tuple, str] = {}
        self._subvi_info_cache: Dict[tuple, str] = {}
        # 逻辑树遍历提取的子 VI 全文伪代码 / 提取记录（_path_key → …）：
        # 子 Agent 分析的无 COM 伪代码来源；记录文件供跨会话兜底读取。
        self._logic_tree_pseudo_by_path: Dict[str, str] = {}
        self._logic_tree_record_by_path: Dict[str, str] = {}
        self._logic_tree_file_by_path: Dict[str, str] = {}
        self._pseudo_total_chars: Dict[tuple, int] = {}
        self._pseudo_coverage: Dict[tuple, List[tuple[int, int]]] = {}
        self._inspected_paths: List[str] = []
        self._inspected_source_identities: Dict[str, SourceIdentity] = {}
        self._conversation_inspected_paths: List[str] = []
        self._discovered_subvi_paths: List[str] = []
        self._explicit_vi_path_keys: Set[str] = set()
        # 已审批主 VI(_path_key) → 其经真实 inspect 得到的子 VI(_path_key 集合)。
        # 仅在 _record_inspection / authorize_from_messages 从真实 subvi_paths 填充；
        # 授权时据此对"已审批主 VI 的子 VI"免二次审批。无父→子归属，故单独建表。
        self._main_to_subvis: Dict[str, Set[str]] = {}
        self._stop_event = None
        self._progress_callback = None
        self._active_client = None
        self._active_client_context = None
        self._active_client_lock = threading.Lock()
        # 共享 SDK：跨 _convert_vi 复用已转换 VI 的签名，避免对同一子 VI 重复 COM
        # 拉取连接板。会话内内存共享 + 落盘持久（带 .vi mtime 失效），仅复用签名
        # （不回灌 converted_functions/python，避免陈旧源码）。
        self._sdk = SDKLibrary()
        self._sdk_cache_dir = self.output_root / "sdk_cache"
        self._sig_mtimes: Dict[str, float] = {}
        if publication_service is None:
            self._load_sdk_cache()
        else:
            self._sdk = publication_service.private_sdk(self._sdk)
            self.bind_execution_context(publication_service.context)

    @staticmethod
    def schemas() -> List[Dict[str, Any]]:
        from lv_trans.agent.tools import ToolCatalog
        return ToolCatalog.schemas()

    def available_schemas(self) -> List[Dict[str, Any]]:
        """Only VI-reading operations are model-callable; conversion stays internal."""
        return [schema for schema in self.schemas()
                if schema["function"]["name"] not in WRITE_TOOL_NAMES]

    def set_user_approved_paths(
        self,
        vi_paths: Iterable[str],
        vi_folders: Iterable[str] = (),
    ) -> None:
        """Set the current conversation's explicit local-access approvals."""

        self._user_approvals_configured = True
        self._approved_vi_paths = {
            _path_key(Path(raw))
            for raw in vi_paths
            if str(raw).strip()
        }
        self._approved_vi_folders = {
            _path_key(Path(raw))
            for raw in vi_folders
            if str(raw).strip()
        }

    def authorize_from_messages(self, messages: Iterable[Dict[str, object]]) -> None:
        """Allow only paths both present in context and explicitly approved."""

        messages = project_analysis_history(list(messages))
        latest = next((str(item.get("content", "")) for item in reversed(messages)
                       if item.get("role") == "user"), "")
        self._recursive_analysis_enabled = recursive_vi_analysis_enabled(latest)
        self._explicit_vi_path_keys.clear()
        if inspection_refresh_requested(latest):
            self._clear_analysis_cache()
        elif any(item.get("role") == "user" and analysis_reset_requested(
                str(item.get("content", ""))) for item in messages):
            # Shared on-disk signatures remain available to other conversations.
            self._sdk.subvi_signatures.clear()
            self._sig_mtimes.clear()
        # Called once on entry to a new turn, not for each tool invocation.
        self._failure_ledger.clear()
        self._request_folder_targets.clear()
        allowed = set()
        allowed_folders = set()
        allowed_values: List[str] = []
        allowed_folder_values: List[str] = []
        remembered_subvis: List[str] = []
        remembered_inspected: List[str] = []
        main_to_subvis: Dict[str, Set[str]] = {}
        latest_user_content = ""
        for message in messages:
            content = str(message.get("content", ""))
            role = str(message.get("role", ""))
            candidate_paths: List[str] = []
            candidate_folders: List[str] = []
            if role == "user":
                latest_user_content = content
                candidate_paths.extend(extract_vi_paths(content))
                self._explicit_vi_path_keys.update(_path_key(Path(raw)) for raw in candidate_paths)
                candidate_folders.extend(extract_vi_folder_paths(content))
            if message.get("kind") == "tool_memory":
                local_path = str(message.get("local_path") or "").strip()
                if local_path:
                    remembered_inspected.append(str(Path(local_path).resolve()))
                raw_subvis = message.get("subvi_paths", [])
                if isinstance(raw_subvis, list):
                    values = [str(raw) for raw in raw_subvis]
                    candidate_paths.extend(values)
                    remembered_subvis.extend(values)
                    if local_path:
                        try:
                            pk = _path_key(Path(local_path))
                            main_to_subvis.setdefault(pk, set()).update(
                                _path_key(Path(v)) for v in values
                            )
                        except Exception:
                            pass
            for raw in candidate_paths:
                key = _path_key(Path(raw))
                implicitly_approved = (
                    role == "user" and not self._user_approvals_configured
                )
                if (
                    key in self._approved_vi_paths or implicitly_approved or
                    (role == "user" and self._approved_folder_contains(Path(raw)))
                ) and key not in allowed:
                    allowed.add(key)
                    allowed_values.append(str(Path(raw).resolve()))
            for raw in candidate_folders:
                key = _path_key(Path(raw))
                implicitly_approved = (
                    role == "user" and not self._user_approvals_configured
                )
                if (
                    key in self._approved_vi_folders or implicitly_approved
                ) and key not in allowed_folders:
                    allowed_folders.add(key)
                    allowed_folder_values.append(str(Path(raw).resolve()))
        self._allowed_vi_paths = allowed
        self._allowed_vi_folders = allowed_folders
        self._authorized_vi_path_values = allowed_values
        self._authorized_vi_folder_values = allowed_folder_values
        self._conversation_inspected_paths = list(dict.fromkeys(remembered_inspected))
        # Persisted tool memory is the durable form of the discovery index.
        # Rebuild it for this conversation so names learned in another task
        # cannot influence alias repair here. Existence and permission are
        # still enforced later by _validated_vi_path.
        self._discovered_subvi_paths = []
        for raw in remembered_subvis:
            text = str(Path(raw).resolve())
            if text not in self._discovered_subvi_paths:
                self._discovered_subvi_paths.append(text)
        # 同源重建 父→子 映射，避免跨任务残留影响本对话的子 VI 免审批判定。
        self._main_to_subvis = main_to_subvis
        self._allowed_conversion_target = requested_conversion_target(
            latest_user_content
        )

    def _clear_analysis_cache(self) -> None:
        """Invalidate request-owned values, preserving grants and delivery files."""
        for cache in (self._inspect_cache, self._pseudo_source_cache, self._subvi_info_cache,
                      self._logic_tree_pseudo_by_path, self._logic_tree_record_by_path,
                      self._logic_tree_file_by_path, self._pseudo_total_chars,
                      self._pseudo_coverage, self._inspected_source_identities,
                      self._main_to_subvis, self._sig_mtimes):
            cache.clear()
        for values in (self._inspected_paths, self._conversation_inspected_paths,
                       self._discovered_subvi_paths):
            values.clear()
        self._sdk.subvi_signatures.clear()
        self._failure_ledger.clear()

    def _contains_analysis_path(self, path: Path) -> bool:
        try:
            return os.path.commonpath([str(self.output_root), str(path.resolve())]) == str(self.output_root)
        except ValueError:
            return False

    def _analysis_history_path(self, path: Path) -> Path:
        return path

    def _write_output_text(self, path: Path, text: str, *, encoding: str = "utf-8") -> int:
        return path.write_text(text, encoding=encoding)

    def restore_logic_tree(self, raw_path: str) -> bool:
        """Restore verified extraction records reachable from an explicitly approved root."""
        contained = self._contains_analysis_path

        try:
            tree_path = self._analysis_history_path(Path(raw_path)).resolve()
            if not contained(tree_path):
                return False
            tree = json.loads(tree_path.read_text(encoding="utf-8"))
            if tree.get("schema_version") != 2:
                return False
            root = Path(tree["root_path"]).resolve()
            if _path_key(root) not in self._approved_vi_paths:
                return False
            nodes = {_path_key(Path(n["vi_path"])): n for n in tree["nodes_by_path"].values()}
            edges = tree.get("edges", {})
            index = ViIndex(root=root.parent)
            index.by_path = {str(Path(n["vi_path"])).lower(): Path(n["vi_path"]) for n in nodes.values()}
            queue = [root]
            visited = set()
            restored = False
            while queue and len(visited) < 32:
                path = queue.pop(0)
                key = _path_key(path)
                if key in visited:
                    continue
                visited.add(key)
                node = nodes.get(key, {})
                fingerprint = node.get("source_fingerprint", {})
                ref = node.get("extraction_record") or {}
                try:
                    stat = path.stat()
                    if fingerprint.get("mtime_ns") != stat.st_mtime_ns or fingerprint.get("size") != stat.st_size:
                        continue
                    record_path = self._analysis_history_path(Path(ref["path"])).resolve()
                    if not contained(record_path):
                        continue
                    data = record_path.read_bytes()
                    if hashlib.sha256(data).hexdigest() != ref.get("sha256"):
                        continue
                    record = json.loads(data.decode("utf-8"))
                    if not validate_extraction_record(record, path).eligible:
                        continue
                    identity = SourceIdentity(**record["source_identity"])
                    revision = (identity.path_key, identity.mtime_ns, identity.size, identity.sha256)
                    pseudo = str(record.get("pseudo_code") or "")
                    subvi_info = str(record.get("subvi_info") or "")
                    if (
                        not record.get("ok") or not pseudo
                        or _path_key(Path(record["vi_path"])) != key
                        or hashlib.sha256(pseudo.encode("utf-8")).hexdigest() != fingerprint.get("pseudo_sha256")
                        or hashlib.sha256(subvi_info.encode("utf-8")).hexdigest() != fingerprint.get("subvi_sha256")
                    ):
                        continue
                    self._validated_vi_path(str(path))
                    ast = PseudocodeParser().parse(path, pseudo)
                    actual = RecursiveParseCoordinator._resolve_callees(
                        subvi_info, index, path, dependencies=list(ast.subvi_dependencies),
                    )
                    actual_keys = {_path_key(p) for p in actual}
                    children = [Path(p) for p in edges.get(str(path).lower(), []) if _path_key(Path(p)) in actual_keys]
                    payload = self._register_tree_extraction(path, SimpleNamespace(
                        pseudo_code=pseudo, subvi_info=subvi_info, errors=[], error_codes=[],
                    ), revision=revision)
                    if payload is None:
                        continue
                    self._main_to_subvis.setdefault(key, set()).update(_path_key(p) for p in children)
                    self._logic_tree_record_by_path[key] = str(record_path)
                    self._logic_tree_file_by_path[key] = str(tree_path)
                    for child in children:
                        if str(child) not in self._discovered_subvi_paths:
                            self._discovered_subvi_paths.append(str(child))
                    queue.extend(children)
                    restored = True
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            return restored
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def record_analysis_status(self, vi_path: Path, status: str) -> None:
        """Persist the model phase separately from local parse and conversion states."""
        key = _path_key(vi_path)
        raw = self._logic_tree_file_by_path.get(key)
        if not raw or status not in {"succeeded", "degraded", "failed", "canceled", "skipped"}:
            return
        try:
            path = Path(raw)
            tree = json.loads(path.read_text(encoding="utf-8"))
            node = next(n for n in tree["nodes_by_path"].values() if _path_key(Path(n["vi_path"])) == key)
            stat = vi_path.stat()
            fingerprint = node.get("source_fingerprint", {})
            if fingerprint.get("mtime_ns") != stat.st_mtime_ns or fingerprint.get("size") != stat.st_size:
                return
            node["analysis_status"] = status
            self._write_output_text(path, json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            return

    def authorized_vi_paths(self) -> List[str]:
        """Return context paths that passed explicit approval."""

        return list(self._authorized_vi_path_values)

    def authorized_vi_folders(self) -> List[str]:
        """Return context folders that passed explicit approval."""

        return list(self._authorized_vi_folder_values)

    @property
    def agent_mode(self) -> AgentMode:
        return self.action_policy.mode

    def effective_conversion_target(self) -> str | None:
        return self.action_policy.effective_conversion_target(
            self._allowed_conversion_target
        )

    def _approve_action(
        self,
        name: str,
        arguments: Dict[str, Any],
    ) -> None:
        definition = TOOL_DEFINITIONS_BY_NAME.get(name)
        decision = (definition.action_decision(self.action_policy) if definition is not None
                    else self.action_policy.decision_for(name))
        if decision == ActionDecision.ALLOW:
            return
        if decision == ActionDecision.DENY:
            if name in self.action_policy.WRITE_TOOLS:
                raise PermissionError(
                    "当前 Agent 模式禁止执行转换写入操作"
                )
            raise PermissionError("当前 Agent 模式禁止执行工具：{}".format(name))
        if not callable(self._approval_callback):
            raise PermissionError("转换操作需要用户确认")
        request = ToolApprovalRequest.create(
            name,
            arguments,
            str(self.output_root),
        )
        if not self._approval_callback(request):
            raise PermissionError("用户未批准转换操作")

    def set_stop_event(self, stop_event: object) -> None:
        previous = None
        with self._conversion_capture_lock:
            if self._owns_execution_context and self._stop_event is not stop_event:
                previous = self._execution_context
                self._execution_context = None
                self._owns_execution_context = False
                self._conversion_capture = None
            self._stop_event = stop_event
            with self._active_client_lock:
                client = (self._active_client if self._active_client_context is self._execution_context else None)
        if previous is not None:
            previous.cancel()
        if client is not None:
            setter = getattr(client, "set_cancel_event", None)
            if callable(setter):
                setter(stop_event)

    def close(self) -> None:
        if self._owns_com_broker:
            self._com_broker.close(wait=True, cancel_pending=True)

    def resource_owner(self):
        if not isinstance(self._com_broker, ComExtractionBroker):
            return None
        # The facade identifies the same physical broker, but freezes this
        # request's cancellation event before a queued COM call has started.
        # A bare broker has no request-scoped cancellation callback.
        _, event = self._capture_execution()
        owner = BrokeredAdvisorClient(self._com_broker)
        owner.set_cancel_event(event)
        return owner

    def requires_resource(self, name):
        # A poisoned extraction session only replays its terminal failure facts;
        # those authorized results remain available while its real owner is pending.
        return self._failure_ledger.session_healthy or self.allow_process_restart

    def owner_resources(self):
        return (self._com_broker.owner_resources if isinstance(self._com_broker, ComExtractionBroker)
                else self._legacy_owner_resources)

    def bind_execution_context(self, context):
        service = self._publication_service
        if service is not None and not service.uses_context(context):
            raise ValueError('Publication context belongs to another task')
        if (getattr(self, '_wb_execution', None) is not None and self._execution_context is not None
                and self._execution_context is not context):
            raise RuntimeError('Registry already bound to another accepted task')
        with self._conversion_capture_lock:
            self._execution_context = context
            self._owns_execution_context = False
            if self._conversion_capture is not None and self._conversion_capture[0] is not context:
                self._conversion_capture = None

    def _task_conversion_application(self):
        context = self._task_execution_context()
        context.scope.epoch()
        with self._conversion_capture_lock:
            context.scope.epoch()
            create = self._conversion_capture is None or self._conversion_capture[0] is not context
            if create:
                self._conversion_capture = (context, Future())
            future = self._conversion_capture[1]
        if create:
            # Loader/factory work is outside task, resource and capture locks.
            try:
                snapshot = context.snapshot if context is not None else None
                policy = PolicyRef('accepted-workbench' if getattr(self, '_wb_execution', None) is not None
                                   else 'legacy-desktop',
                                   context.ledger.request_id if context is not None else 'desktop-legacy',
                                   snapshot.policy_revision if snapshot is not None else None)
                future.set_result(compose_conversion(context=context, use_ai=None, policy_ref=policy,
                    publication_service=self._publication_service))
            except BaseException as exc:
                future.set_exception(exc)
        return future.result()

    def _activate_client(self, client: object) -> None:
        with self._conversion_capture_lock:
            context, event = getattr(self._execution_local, 'frame', None) or (self._execution_context, self._stop_event)
            with self._active_client_lock:
                self._active_client = client
                self._active_client_context = context
        setter = getattr(client, "set_cancel_event", None)
        if callable(setter):
            setter(event)

    def _release_client(self, client: object) -> None:
        with self._active_client_lock:
            if self._active_client is client:
                self._active_client = None
                self._active_client_context = None

    def cancel_current(self, *, force: bool = False) -> bool:
        """Interrupt the current VI; optionally terminate a blocked LabVIEW."""

        # Freeze one task generation before calling events or physical owners.
        with self._conversion_capture_lock:
            event = self._stop_event
            context = self._execution_context
            with self._active_client_lock:
                client = (self._active_client if self._active_client_context is context else None)
        try:
            if event is not None:
                event.set()
        except Exception:
            pass
        if context is not None:
            context.cancel()
        if client is None:
            return False
        cancel = getattr(client, "force_cancel" if force else "request_cancel", None)
        if callable(cancel):
            if client is self._com_broker:
                return bool(cancel(event))
            cancel()
        return True

    def set_progress_callback(self, callback: object) -> None:
        self._progress_callback = callback

    def attempt_session_recovery(self) -> bool:
        """Only explicitly opted-in registry AND client policies permit recovery.

        Reuse the active client or the shared broker facade; never create a new
        direct COM owner here. Default workbench policy returns False without
        process actions. Clear request failures only after verified recovery.
        """

        if not self.allow_process_restart:
            return False
        with self._active_client_lock:
            active = self._active_client
        owns = active is None
        client = active if active is not None else BrokeredAdvisorClient(self._com_broker)
        if not getattr(client, "allow_process_restart", False):
            return False
        try:
            client.restart_labview("circuit-breaker recovery")
            if not client.session_valid:
                return False
            try:
                client.connect()  # 轻量探活：读 LabVIEW Version
                self._failure_ledger.clear()
                return True
            except Exception as exc:  # noqa: BLE001
                log_event(
                    "session recovery probe failed: {}: {}".format(
                        type(exc).__name__, exc
                    ),
                    level="WARNING",
                )
                return False
        except Exception as exc:  # noqa: BLE001 - 恢复失败不应让调用方崩溃
            log_event(
                "session recovery failed: {}: {}".format(type(exc).__name__, exc),
                level="ERROR",
            )
            return False
        finally:
            if owns:
                client.close()

    def _progress(
        self,
        tool: str,
        current: int,
        total: int,
        vi_path: Path,
        *,
        stage: str = "run",
        status: str = "running",
    ) -> None:
        if not callable(self._progress_callback):
            return
        try:
            self._progress_callback(
                "progress",
                tool,
                {
                    "vi_path": str(vi_path),
                    "current": current,
                    "total": total,
                    "stage": stage,
                    "status": status,
                },
            )
        except Exception:
            pass

    def tool_executor(self) -> ToolExecutor:
        # Keep virtual dispatch so Workbench retains its trusted result adapter.
        return CallableToolExecutor(lambda name, arguments: self._execute_authorized(name, arguments))

    def execute(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Compatibility facade over the same fail-closed gate as AgentRuntime."""
        from lv_trans.agent.tools import ToolDispatcher
        context, stop_event = self._capture_execution()
        dispatcher = ToolDispatcher(
            self, mode=self.agent_mode, target=self.effective_conversion_target(),
            stop_event=stop_event,
            execution_context=context,
        )
        try:
            with self._execution_frame(context, stop_event):
                return dispatcher.execute(name, arguments)
        except Exception as exc:
            if not dispatcher.adapter_entered:
                # Adapter failures already have paired begin/fail records.
                # Rejected dispatches must retain the same diagnostic contract.
                log_event('tool begin {} at dispatch gate'.format(name))
                log_event('tool fail  {} at dispatch gate: {}'.format(name, type(exc).__name__), level='ERROR')
            raise

    def _capture_execution(self):
        frame = getattr(self._execution_local, 'frame', None)
        if frame is not None:
            self._cancel_stopped_legacy_context(*frame)
            return frame
        with self._conversion_capture_lock:
            if self._execution_context is None:
                self._execution_context = ExecutionContext(owner_resources=self.owner_resources())
                self._owns_execution_context = True
            frame = (self._execution_context, self._stop_event)
        self._cancel_stopped_legacy_context(*frame)
        return frame

    @contextmanager
    def _execution_frame(self, context, stop_event):
        previous = getattr(self._execution_local, 'frame', None)
        self._execution_local.frame = (context, stop_event)
        try:
            yield
        finally:
            self._execution_local.frame = previous

    def _task_execution_context(self):
        return self._capture_execution()[0]

    def _cancel_stopped_legacy_context(self, context, event):
        if event is not None and event.is_set():
            context.cancel()

    def _execute_authorized(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        context, stop_event = self._capture_execution()
        if context is not None:
            def invoke():
                with self._execution_frame(context, stop_event):
                    def execute():
                        value = self._execute_authorized_legacy(name, arguments)
                        self._cancel_stopped_legacy_context(context, stop_event)
                        return value
                    service = self._publication_service
                    if service is not None:
                        from .agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME
                        definition = TOOL_DEFINITIONS_BY_NAME.get(name)
                        if definition is not None and definition.artifact_role == 'convert':
                            with service.tool_attempt(name) as attempt:
                                value = execute()
                                paths = list(arguments.get('vi_paths') or ())
                                if arguments.get('vi_path'):
                                    paths.append(arguments['vi_path'])
                                if arguments.get('folder_path'):
                                    folder = Path(arguments['folder_path']).resolve()
                                    paths.extend(plan.producer_path for plan in service.plans
                                                 if folder in Path(plan.producer_path).resolve().parents)
                                paths.extend(service.tool_attempt_paths(attempt))
                                result = service.public_result(name,
                                    target=arguments.get('target') or self._allowed_conversion_target,
                                    producer_paths=paths or None, attempt=attempt)
                                if (type(value) is not dict or value.get('ok') is False
                                        or value.get('canceled') or value.get('errors')):
                                    service.reject_tool_attempt(attempt)
                                    result.update(ok=False, generated_source='', c_sources={},
                                                  errors=['conversion_failed'])
                                return result
                    return execute()
            from .agent.tools import ToolCatalog
            if ToolCatalog.uses_com(name) is True and self.requires_resource(name):
                return tracked_owner_call(context, self.resource_owner(),
                                          invoke)
            epoch = context.scope.epoch()
            result = invoke()
            if not context.scope.accepts(epoch):
                raise InterruptedError('Late tool result rejected')
            return result
        return self._execute_authorized_legacy(name, arguments)

    def _tracked_extractor(self, extractor, owner):
        context, event = self._capture_execution()
        def extract(task):
            self._cancel_stopped_legacy_context(context, event)
            return tracked_owner_call(context, owner, lambda: extractor(task))
        return extract

    def _execute_authorized_legacy(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Trusted adapter hook; retains path, dependency, approval and COM ownership."""
        target_desc = str(
            arguments.get("vi_path") or arguments.get("folder_path") or ""
        )
        # Paired begin/end lines: a hang leaves a begin with no end, naming the
        # exact tool and path that stalled.
        log_event("tool begin {} {}".format(name, target_desc))
        started = time.monotonic()
        try:
            result = self._execute_inner(name, arguments)
        except BaseException as exc:
            log_event(
                "tool fail  {} {} after {:.1f}s -> {}: {}".format(
                    name, target_desc, time.monotonic() - started,
                    type(exc).__name__, exc,
                ),
                level="ERROR",
            )
            raise
        log_event(
            "tool end   {} {} in {:.1f}s".format(
                name, target_desc, time.monotonic() - started
            )
        )
        return result

    def _execute_inner(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        from lv_trans.agent.tools import ToolCatalog
        arguments = ToolCatalog.validate(name, arguments)
        dialog_cursor = self._dialog_checkpoint()
        grant_cursor = self.auto_grant_checkpoint()
        resolution_cursor = self.path_resolution_checkpoint()
        definition = TOOL_DEFINITIONS_BY_NAME.get(name)
        if definition is None:
            raise ValueError("未知桌面工具：{}".format(name))
        if definition.path_kind == "section":
            result = getattr(self, definition.handler_key)(
                self._validated_vi_path(arguments.get("vi_path")),
                arguments.get("offset"),
                arguments.get("max_chars"),
            )
            result = self._attach_dialog_summary(result, dialog_cursor)
            result = self._attach_auto_grant_summary(result, grant_cursor)
            return self._attach_path_resolution_summary(result, resolution_cursor)

        requested_target: str | None = None
        if name in self.action_policy.WRITE_TOOLS:
            if self._allowed_conversion_target is None:
                raise PermissionError(
                    "用户本轮只授权了解析/说明 VI；未明确指定 Python 或 C，禁止自动转换"
                )
            requested_target = str(
                arguments.get("target") or self._allowed_conversion_target
            ).lower()
            if requested_target != self._allowed_conversion_target:
                raise PermissionError(
                    "用户明确指定的转换目标是 {}，禁止改为 {}".format(
                        self._allowed_conversion_target,
                        requested_target,
                    )
                )
        if definition.path_kind == "batch":
            raw_paths = arguments.get("vi_paths") or []
            if not isinstance(raw_paths, list) or not raw_paths:
                raise ValueError("vi_paths 必须是非空 .vi 路径列表")
            path_values = [str(item) for item in raw_paths]
            authorized_arguments: Dict[str, Any] = {"vi_paths": path_values}
            if requested_target:
                authorized_arguments["target"] = requested_target
            self._approve_action(name, authorized_arguments)
            if not definition.writes_code:
                result = getattr(self, definition.handler_key)(path_values)
            else:
                result = getattr(self, definition.handler_key)(path_values, requested_target)
        elif definition.path_kind == "folder":
            folder = self._validated_vi_folder(arguments.get("folder_path"))
            recursive = bool(arguments.get("recursive", True))
            authorized_arguments: Dict[str, Any] = {
                "folder_path": str(folder),
                "recursive": recursive,
            }
            if requested_target:
                authorized_arguments["target"] = requested_target
            self._approve_action(name, authorized_arguments)
            if not definition.writes_code:
                result = getattr(self, definition.handler_key)(folder, recursive)
            else:
                result = getattr(self, definition.handler_key)(
                    folder,
                    str(requested_target),
                    recursive,
                )
        else:
            vi_path = self._validated_vi_path(arguments.get("vi_path"))
            authorized_arguments = {"vi_path": str(vi_path)}
            if requested_target:
                authorized_arguments["target"] = requested_target
                authorized_arguments["include_dependencies"] = True
            self._approve_action(name, authorized_arguments)
            if not definition.writes_code:
                result = getattr(self, definition.handler_key)(vi_path)
            else:
                result = getattr(self, definition.handler_key)(vi_path, str(requested_target))
        children = result.get("results") or result.get("dependency_results") or []
        if any(_terminal_extract_failure(item) for item in children if isinstance(item, dict)):
            result["terminal_failure"] = True
        result = self._attach_dialog_summary(result, dialog_cursor)
        result = self._attach_auto_grant_summary(result, grant_cursor)
        return self._attach_path_resolution_summary(result, resolution_cursor)

    @staticmethod
    def _dialog_guard() -> object:
        try:
            from .bridge.client import ViAdvisorClient

            return getattr(ViAdvisorClient, "_dialog_guard", None)
        except Exception:
            return None

    @classmethod
    def _dialog_checkpoint(cls) -> int:
        guard = cls._dialog_guard()
        values = getattr(guard, "handled_log", []) if guard is not None else []
        return len(values) if isinstance(values, list) else 0

    def dialog_checkpoint(self) -> int:
        return self._dialog_checkpoint()

    @classmethod
    def dialog_notices_since(cls, checkpoint: int) -> List[str]:
        guard = cls._dialog_guard()
        if guard is None:
            return []
        try:
            return list(guard.handled_since(checkpoint))
        except Exception:
            values = getattr(guard, "handled_log", [])
            return list(values[checkpoint:]) if isinstance(values, list) else []

    def _attach_auto_grant_summary(
        self,
        result: Dict[str, Any],
        checkpoint: int,
    ) -> Dict[str, Any]:
        """Surface agent-initiated reads — elevated modes are silent otherwise."""

        grants = self.auto_grants_since(checkpoint)
        if not grants:
            return result
        result["vi_paths_auto_granted"] = len(grants)
        result["vi_access_notices"] = [
            "已按当前权限策略自动放行 VI 读取：{}".format(grant) for grant in grants
        ]
        return result

    def _attach_path_resolution_summary(
        self,
        result: Dict[str, Any],
        checkpoint: int,
    ) -> Dict[str, Any]:
        resolutions = self.path_resolutions_since(checkpoint)
        if not resolutions:
            return result
        result["vi_paths_resolved_from_subvi_memory"] = len(resolutions)
        result["vi_path_resolution_notices"] = [
            "已纠正模型提供的错误 VI 路径：{}".format(value)
            for value in resolutions
        ]
        return result

    @classmethod
    def _attach_dialog_summary(
        cls,
        result: Dict[str, Any],
        checkpoint: int,
    ) -> Dict[str, Any]:
        notices = cls.dialog_notices_since(checkpoint)
        if not notices:
            return result
        result["labview_dialogs_auto_closed"] = len(notices)
        result["labview_dialog_notices"] = [
            "已自动关闭 LabVIEW 模态窗口：{}".format(notice)
            for notice in notices
        ]
        return result

    def set_permission_mode(self, mode: object) -> None:
        """Set the conversation's access policy for agent-initiated reads."""

        value = str(mode or "").strip().lower()
        self._permission_mode = (
            value if value in _AGENT_INITIATED_MODES or value == VI_PERMISSION_ASK
            else VI_PERMISSION_ASK
        )

    @property
    def permission_mode(self) -> str:
        return self._permission_mode

    def may_analyze_discovered_subvis(self) -> bool:
        """Whether trusted discovered subVIs may be read without another prompt.

        Elevated modes allow agent-initiated reads generally.  In ask mode this
        remains narrowly scoped to a real parent→child edge whose parent has
        already been approved; ``_validated_vi_path`` rechecks the exact path
        before every tool execution.
        """

        if self._permission_mode in _AGENT_INITIATED_MODES:
            return True
        return any(
            parent_key in self._approved_vi_paths and bool(children)
            for parent_key, children in self._main_to_subvis.items()
        )

    def auto_grant_checkpoint(self) -> int:
        return len(self._auto_granted_log)

    def auto_grants_since(self, checkpoint: int) -> List[str]:
        """Reads this agent took on its own, for end-of-turn reporting."""

        return list(self._auto_granted_log[max(0, int(checkpoint)):])

    def path_resolution_checkpoint(self) -> int:
        return len(self._path_resolution_log)

    def path_resolutions_since(self, checkpoint: int) -> List[str]:
        """Incorrect aliases recovered from the exact discovered subVI paths."""

        return list(self._path_resolution_log[max(0, int(checkpoint)):])

    def _grant_agent_initiated(self, path: Path) -> bool:
        """Approve a path the agent asked for itself, under an elevated mode.

        替我审批 means the request is auto-granted rather than absent, and 完全
        访问权限 skips the request entirely; both are silent to the user, so both
        must leave a record.  请求批准 grants nothing here.
        """

        if self._permission_mode not in _AGENT_INITIATED_MODES:
            return False
        key = _path_key(path)
        self._allowed_vi_paths.add(key)
        self._approved_vi_paths.add(key)
        value = str(path)
        if value not in self._authorized_vi_path_values:
            self._authorized_vi_path_values.append(value)
        entry = "{}（{}，代理自行发起）".format(
            value,
            VI_PERMISSION_LABELS.get(self._permission_mode, self._permission_mode),
        )
        self._auto_granted_log.append(entry)
        log_event("DesktopTools auto-granted VI read: {}".format(entry))
        return True

    def _grant_approved_main_subvi(self, path: Path) -> bool:
        """授权"已审批主 VI 的真实子 VI"，免去逐个子 VI 二次审批。

        仅凭 _main_to_subvis（由 _record_inspection / authorize_from_messages 从真实
        inspect 的 subvi_paths 填充）判定：path 必须是某个父 VI 的子 VI，且该父 VI 已在
        _approved_vi_paths 中。命中即加入 _allowed/_approved 并记 _auto_granted_log，
        复用既有透明摘要机制。这是 ASK 模式下的增量授权；AUTO/FULL 已由
        _grant_agent_initiated 全量授权。无父→子归属或父未审批 → 返回 False。
        """

        key = _path_key(path)
        for parent_key, children in self._main_to_subvis.items():
            if key in children and parent_key in self._approved_vi_paths:
                self._allowed_vi_paths.add(key)
                self._approved_vi_paths.add(key)
                value = str(path)
                if value not in self._authorized_vi_path_values:
                    self._authorized_vi_path_values.append(value)
                entry = "{}（已审批主 VI 的子 VI，自动授权）".format(value)
                self._auto_granted_log.append(entry)
                log_event(
                    "DesktopTools auto-granted subVI of approved main: {}".format(entry)
                )
                return True
        return False

    def _resolve_discovered_vi_alias(self, requested: Path) -> Path | None:
        """Recover a fabricated path only when its VI basename is unique.

        Models occasionally retain the dependency name but join it to the main
        VI's directory. The host already knows the real absolute paths returned
        by LabVIEW, so a unique basename is deterministic. Multiple real files
        with the same name remain an error rather than an unsafe guess.
        """

        matches: List[Path] = []
        seen = set()
        requested_name = requested.name.casefold()
        known_values = [
            *self._discovered_subvi_paths,
            *self._authorized_vi_path_values,
        ]
        for raw in known_values:
            candidate = Path(raw).resolve()
            if candidate.name.casefold() != requested_name or not candidate.is_file():
                continue
            key = _path_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            matches.append(candidate)
        if not matches:
            return None
        if len(matches) > 1:
            raise FileNotFoundError(
                "VI 路径不存在，且已发现多个同名子 VI，禁止自动猜测：{}；候选：{}".format(
                    requested,
                    "；".join(str(path) for path in matches),
                )
            )
        resolved = matches[0]
        entry = "{} -> {}（按已发现 subvi_paths 唯一匹配）".format(
            requested,
            resolved,
        )
        self._path_resolution_log.append(entry)
        log_event("DesktopTools resolved subVI alias: {}".format(entry))
        return resolved

    def _approved_folder_contains(self, path: Path) -> bool:
        key = _path_key(path)
        for folder in self._approved_vi_folders:
            try:
                if os.path.commonpath([key, folder]) == folder:
                    return True
            except ValueError:
                continue
        return False

    def _validated_vi_path(self, raw: object) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise ValueError("vi_path 不能为空")
        path = Path(value).resolve()
        if path.suffix.lower() != ".vi":
            raise ValueError("桌面工具只接受 .vi 文件")
        if not path.is_file():
            recovered = (None if _path_key(path) in self._explicit_vi_path_keys
                         else self._resolve_discovered_vi_alias(path))
            if recovered is None:
                # Check existence before granting: never record a read that cannot
                # happen, and never let a typo widen the approved set.
                raise FileNotFoundError("VI 文件不存在：{}".format(path))
            path = recovered
        if _path_key(path) not in self._allowed_vi_paths:
            if not self._approved_folder_contains(path) and not self._grant_approved_main_subvi(path):
                if not self._grant_agent_initiated(path):
                    raise PermissionError(
                        "目标 VI 未获当前会话授权：{}。请通过附件选择该 VI 或其所在源文件夹；"
                        "消息中的路径与所选附件必须对应。清除记忆不会更改路径授权。".format(path)
                    )
        return path

    def _validated_vi_folder(self, raw: object) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise ValueError("folder_path 不能为空")
        path = Path(value).resolve()
        if _path_key(path) not in self._allowed_vi_folders:
            raise PermissionError(
                "VI 文件夹未获用户审批，或未通过文件夹选择器提供"
            )
        if not path.is_dir():
            raise FileNotFoundError("VI 文件夹不存在：{}".format(path))
        return path

    def _folder_vi_paths(self, folder: Path, recursive: bool) -> List[Path]:
        iterator = folder.rglob("*") if recursive else folder.iterdir()
        paths = sorted(
            (
                path.resolve()
                for path in iterator
                if path.is_file() and path.suffix.lower() == ".vi"
            ),
            key=lambda path: os.path.normcase(str(path)),
        )
        self._request_folder_targets[_path_key(folder)] = paths
        return paths

    def _stopped(self) -> bool:
        frame = getattr(self._execution_local, 'frame', None)
        event = frame[1] if frame is not None else self._stop_event
        return bool(event is not None and getattr(event, 'is_set', lambda: False)())

    def inspected_vi_paths(self) -> List[str]:
        """VIs already parsed in this session (inspect cache is the record)."""

        return list(self._inspected_paths)

    @staticmethod
    def _inspection_cache_key(vi_path: Path) -> tuple:
        identity = SourceIdentity.capture(vi_path)
        return (
            identity.path_key,
            identity.mtime_ns,
            identity.size,
            identity.sha256,
        )

    def _require_inspection_revision(self, vi_path: Path, revision: tuple) -> None:
        if self._inspection_cache_key(vi_path) != revision:
            raise OSError("source_changed_during_extraction")

    @staticmethod
    def _source_identity_for_revision(revision: tuple) -> SourceIdentity:
        return SourceIdentity(revision[0], revision[2], revision[1], revision[3])

    def _record_pseudocode_coverage(
        self,
        vi_path: Path,
        total: int,
        start: int,
        end: int,
        *,
        revision: tuple | None = None,
    ) -> None:
        if revision is None:
            revision = self._inspection_cache_key(vi_path)
        else:
            self._require_inspection_revision(vi_path, revision)
        total = max(0, int(total))
        start = max(0, min(total, int(start)))
        end = max(start, min(total, int(end)))
        self._pseudo_total_chars[revision] = total
        intervals = list(self._pseudo_coverage.get(revision, []))
        if end > start:
            intervals.append((start, end))
        merged: List[tuple[int, int]] = []
        for left, right in sorted(intervals):
            if not merged or left > merged[-1][1]:
                merged.append((left, right))
            else:
                previous_left, previous_right = merged[-1]
                merged[-1] = (previous_left, max(previous_right, right))
        self._pseudo_coverage[revision] = merged
        value = str(vi_path)
        if value not in self._conversation_inspected_paths:
            self._conversation_inspected_paths.append(value)

    def _pseudocode_coverage_report(self, vi_path: Path) -> Dict[str, Any] | None:
        revision = self._inspection_cache_key(vi_path)
        if revision not in self._pseudo_total_chars:
            return None
        total = self._pseudo_total_chars[revision]
        intervals = self._pseudo_coverage.get(revision, [])
        covered = sum(right - left for left, right in intervals)
        missing: List[Dict[str, int]] = []
        cursor = 0
        for left, right in intervals:
            if cursor < left:
                for offset in range(cursor, left, _MAX_SECTION_CHARS):
                    missing.append(
                        {
                            "offset": offset,
                            "max_chars": min(_MAX_SECTION_CHARS, left - offset),
                        }
                    )
            cursor = max(cursor, right)
        if cursor < total:
            for offset in range(cursor, total, _MAX_SECTION_CHARS):
                missing.append(
                    {
                        "offset": offset,
                        "max_chars": min(_MAX_SECTION_CHARS, total - offset),
                    }
                )
        return {
            "vi_path": str(vi_path),
            "total_chars": total,
            "covered_chars": covered,
            "coverage_percent": round(100.0 * covered / total, 1) if total else 100.0,
            "coverage_complete": not missing,
            "missing_ranges": missing,
        }

    def pseudocode_coverage(self) -> List[Dict[str, Any]]:
        """Coverage ledger for VIs involved in the current conversation."""

        reports: List[Dict[str, Any]] = []
        for raw in self._conversation_inspected_paths:
            path = Path(raw)
            if not path.is_file():
                continue
            report = self._pseudocode_coverage_report(path)
            if report is not None:
                reports.append(report)
        return reports

    def _currently_inspected_paths(self) -> Set[str]:
        """Only successful reads of the current source identity count as done."""
        done = set()
        for raw in self._inspected_paths:
            key = _path_key(Path(raw))
            identity = self._inspected_source_identities.get(key)
            if identity is None:
                continue
            try:
                if SourceIdentity.capture(raw) == identity:
                    done.add(key)
            except OSError:
                continue
        return done

    def pending_subvi_paths(self) -> List[str]:
        """Discovered subVIs that have not been parsed yet.

        A structural signal for "there is still reading to do" — unlike guessing
        from the wording of a reply, this cannot drift with model phrasing.
        """

        done = self._currently_inspected_paths()
        done.update(_path_key(Path(value)) for value in self._failure_ledger.failed_paths())
        if not self._failure_ledger.session_healthy:
            return []
        return [
            value
            for value in self._discovered_subvi_paths
            if _path_key(Path(value)) not in done
        ]

    def has_extractable_targets(self) -> bool:
        """Whether this request still has an authorized target not already read/failed."""
        if not self._failure_ledger.session_healthy:
            return False
        failed = {_path_key(Path(value)) for value in self._failure_ledger.failed_paths()}
        done = self._currently_inspected_paths()
        targets = self._authorized_vi_path_values + self._discovered_subvi_paths
        for folder in self._authorized_vi_folder_values:
            selected = self._request_folder_targets.get(_path_key(Path(folder)))
            if selected is None:
                return True  # This request has not enumerated this authorized scope.
            targets.extend(str(path) for path in selected)
        return any(_path_key(Path(value)) not in failed | done for value in targets)

    def mark_subvi_analyzed(
        self, vi_path: Path, total_chars: int | None, *, revision: tuple | None = None,
    ) -> None:
        """子 Agent 完成分析后清 pending。传入原文长度时登记原文覆盖。

        与 ``_record_inspection`` 的差别：不追加 ``subvi_paths`` 发现（独立分析
        产物已含依赖摘要），但仍把路径计入已读，使 ``_pending_read_prompt`` 不再
        催主上下文逐页读取该子 VI——完整结论由 fan-in 摘要提供。
        """

        # A verified logic view completes analysis without reading raw JSON offsets.
        if total_chars is not None:
            total_chars = int(total_chars)
            if total_chars <= 0:
                return
        try:
            if revision is None:
                revision = self._inspection_cache_key(vi_path)
            if total_chars is None:
                self._require_inspection_revision(vi_path, revision)
            else:
                self._record_pseudocode_coverage(vi_path, total_chars, 0, total_chars, revision=revision)
            self._inspected_source_identities[_path_key(vi_path)] = self._source_identity_for_revision(revision)
            value = str(vi_path)
            if value not in self._inspected_paths:
                self._inspected_paths.append(value)
        except OSError:
            # 旧分析不为已变化或不可读的新源授予完成/覆盖资格。
            return

    def _inspection_for_section(self, vi_path: Path, revision: tuple) -> Dict[str, Any]:
        return self._inspect_vi(vi_path)

    def _read_vi_section(
        self,
        vi_path: Path,
        offset: object,
        max_chars: object,
    ) -> Dict[str, Any]:
        """Return a bounded slice of a VI's pseudo-code, for paging past the preview."""

        def _as_int(value: object, default: int) -> int:
            try:
                return int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return default

        start = max(0, _as_int(offset, 0))
        window = _as_int(max_chars, _DEFAULT_SECTION_CHARS)
        window = max(500, min(_MAX_SECTION_CHARS, window))

        revision = self._inspection_cache_key(vi_path)
        payload = self._inspection_for_section(vi_path, revision)
        if not payload.get("ok"):
            return {**payload, "tool": "read_vi_section", "section_text": "",
                    "total_chars": 0, "offset": start, "next_offset": 0, "eof": True}
        session_diagnostics = [row for row in payload.get("diagnostics", []) or []
                               if isinstance(row, dict) and row.get("session_valid") is False]
        degraded = {"degraded": True,
                    "errors": list(payload.get("errors", [])),
                    "error_codes": list(payload.get("error_codes", [])),
                    "diagnostics": session_diagnostics} if session_diagnostics else {}
        self._require_inspection_revision(vi_path, revision)
        pseudo = self._pseudo_source_cache.get(
            revision,
            str(payload.get("pseudo_code") or ""),
        )
        total = len(pseudo)
        self._record_pseudocode_coverage(vi_path, total, 0, 0, revision=revision)
        if start >= total:
            return {
                "tool": "read_vi_section",
                "ok": bool(payload.get('ok')),
                "vi_path": str(vi_path),
                "total_chars": total,
                "offset": start,
                "section_text": "",
                "next_offset": total,
                "eof": True,
                "note": "offset 已越过伪代码末尾",
                **degraded,
            }
        chunk = pseudo[start:start + window]
        next_offset = start + len(chunk)
        self._record_pseudocode_coverage(vi_path, total, start, next_offset, revision=revision)
        coverage = self._pseudocode_coverage_report(vi_path) or {}
        self._require_inspection_revision(vi_path, revision)
        return {
            "tool": "read_vi_section",
            "ok": bool(payload.get('ok')),
            "vi_path": str(vi_path),
            "total_chars": total,
            "offset": start,
            "returned_chars": len(chunk),
            "section_text": chunk,
            "next_offset": next_offset,
            "eof": next_offset >= total,
            "coverage": coverage,
            **degraded,
        }

    def _record_inspection(
        self, vi_path: Path, payload: Dict[str, Any], *, revision: tuple | None = None,
    ) -> None:
        """Track what has been parsed and what it revealed, for pending_subvi_paths."""

        if revision is None:
            revision = self._inspection_cache_key(vi_path)
        self._require_inspection_revision(vi_path, revision)
        value = str(vi_path)
        if value not in self._inspected_paths:
            self._inspected_paths.append(value)
        if value not in self._conversation_inspected_paths:
            self._conversation_inspected_paths.append(value)
        total = payload.get("pseudo_total_chars")
        if total is None:
            total = len(str(payload.get("pseudo_code") or ""))
        self._record_pseudocode_coverage(
            vi_path,
            int(total),
            0,
            min(int(total), _MODEL_PSEUDO_PREVIEW_CHARS),
            revision=revision,
        )
        if payload.get("ok", bool(total)) and total:
            self._inspected_source_identities[_path_key(vi_path)] = self._source_identity_for_revision(revision)
        for raw in payload.get("subvi_paths") or []:
            text = str(raw)
            if text not in self._discovered_subvi_paths:
                self._discovered_subvi_paths.append(text)
        # 记录 父 VI → 子 VI（仅真实解析得到），供"已审批主 VI 的子 VI"免二次审批。
        parent_key = _path_key(vi_path)
        child_keys = self._main_to_subvis.setdefault(parent_key, set())
        for raw in payload.get("subvi_paths") or []:
            try:
                child_keys.add(_path_key(Path(str(raw))))
            except Exception:
                continue

    def _should_build_logic_tree(self, vi_path: Path) -> bool:
        """Return whether this inspected VI is an authorized recursion root.

        Ask mode may recurse only below the exact VI the user already approved.
        Descendants are resolved from the extracted call graph, so this does not
        grant arbitrary sibling files or guessed paths.
        """

        path_key = _path_key(vi_path)
        if self._permission_mode == VI_PERMISSION_ASK:
            if path_key not in self._approved_vi_paths:
                return False
        elif self._permission_mode not in _AGENT_INITIATED_MODES:
            return False
        child_keys = {
            child_key
            for children in self._main_to_subvis.values()
            for child_key in children
        }
        return path_key not in child_keys

    def _build_logic_tree(
        self,
        vi_path: Path,
        result: Any,
        agent: LvTransAgent,
        *,
        revision: tuple,
        authorized_root: bool = False,
        progress_tool: str = "inspect_vi",
    ) -> Dict[str, Any] | None:
        """Parse reachable children through bounded local subagents when allowed."""

        if not result.pseudo_code or (not authorized_root and not self._should_build_logic_tree(vi_path)):
            return None
        self._require_inspection_revision(vi_path, revision)
        if progress_tool == "inspect_vi":
            self._progress(progress_tool, len(result.pseudo_code), 0, vi_path, stage="root_read")
        self._progress(progress_tool, 0, 0, vi_path, stage="recursive")

        max_restarts = _batch_max_restarts()
        recovery = DesktopRecursiveRecovery(max_restarts)
        run_id = "desktop-logic-{}".format(time.time_ns())
        records_dir = logic_tree_dir(self.output_root) / run_id / "extract"
        record_index = 1
        records_dir.mkdir(parents=True, exist_ok=True)
        root_payload = self._register_tree_extraction(vi_path, result, revision=revision)
        if root_payload is None:
            raise OSError("source_changed_during_extraction")
        if root_payload is not None:
            self._logic_tree_record_by_path[_path_key(vi_path)] = str(
                self._write_extract_record(records_dir, 0, vi_path, root_payload, revision=revision)
            )

        def extract_child(path: Path):
            """Extract one child; terminal failures cannot trigger session recovery."""

            nonlocal record_index
            child_revision = self._inspection_cache_key(path)
            cached = self._cached_extraction(path)
            if cached is not None:
                artifact = SimpleNamespace(pseudo_code=cached[0], subvi_info=cached[1], errors=[], error_codes=[])
                payload = self._register_tree_extraction(path, artifact, revision=child_revision)
                if payload is None:
                    raise OSError("source_changed_during_extraction")
                if payload is not None:
                    self._logic_tree_record_by_path[_path_key(path)] = str(
                        self._write_extract_record(records_dir, record_index, path, payload, revision=child_revision)
                    )
                    record_index += 1
                self._require_inspection_revision(path, child_revision)
                return artifact
            def attempt():
                try:
                    self._progress(progress_tool, 0, 0, path, stage="read_subvi")
                    artifact = self._failure_ledger.extract(
                        ConversionTask(
                            vi_path=path,
                            target=TargetLanguage.PYTHON,
                            output_dir=self.output_root,
                            need_pic=False,
                        ),
                        self._tracked_extractor(agent.extract, getattr(agent, 'client', None)),
                    )
                    probe = {
                        "error_codes": list(
                            getattr(artifact, "error_codes", []) or []
                        ),
                        "errors": list(getattr(artifact, "errors", []) or []),
                        "diagnostics": list(getattr(artifact, "diagnostics", []) or []),
                    }
                except Exception as exc:  # noqa: BLE001 - preserve recursive traversal
                    artifact = None
                    probe = {
                        "error_codes": [],
                        "errors": ["{}: {}".format(type(exc).__name__, exc)],
                    }
                return artifact, probe

            artifact = recovery.extract(
                attempt=attempt,
                unstable=lambda probe: _labview_instability_in_result(probe),
                terminal=lambda probe: _terminal_extract_failure(probe),
                restart_reason=lambda probe: "recursive extract instability: {}".format(
                    ",".join(probe["error_codes"]) or "COM_TIMEOUT"),
                restart=lambda reason: self._restart_shared_agent(agent, reason),
            )

            payload = self._register_tree_extraction(path, artifact, revision=child_revision)
            if getattr(artifact, "pseudo_code", "") and payload is None:
                raise OSError("source_changed_during_extraction")
            if payload is not None:
                try:
                    records_dir.mkdir(parents=True, exist_ok=True)
                    record_path = self._write_extract_record(
                        records_dir, record_index, path, payload, revision=child_revision
                    )
                except OSError as exc:
                    log_event(
                        "logic tree extract record failed for {}: {}".format(
                            path, exc
                        ),
                        level="WARNING",
                    )
                else:
                    self._logic_tree_record_by_path[_path_key(path)] = str(
                        record_path
                    )
                record_index += 1
            if getattr(artifact, "pseudo_code", ""):
                self._require_inspection_revision(path, child_revision)
            return artifact

        try:
            tree = RecursiveParseCoordinator(self.output_root).parse_recursively(
                RecursiveParseRequest(
                    main_vi_path=str(vi_path),
                    project_root=vi_path.parent,
                    run_id=run_id,
                    pseudo_by_path={str(vi_path): result.pseudo_code},
                    subvi_by_path={str(vi_path): result.subvi_info},
                    extract_fn=extract_child,
                    execution_mode="auto",
                    record_by_path=self._logic_tree_record_by_path,
                ),
                stop_event=self._capture_execution()[1],
                on_progress=lambda current, total, node: self._progress(
                    progress_tool, current, total, Path(node.vi_path), stage="parse_tree"),
            )
        except Exception as exc:
            log_event(
                "recursive VI logic parse failed for {}: {}: {}".format(
                    vi_path,
                    type(exc).__name__,
                    exc,
                ),
                level="WARNING",
            )
            return None
        self._require_inspection_revision(vi_path, revision)
        for node in tree.nodes_by_path.values():
            self._logic_tree_file_by_path[_path_key(Path(node.vi_path))] = tree.artifact_path
        for parent, children in tree.edges.items():
            self._main_to_subvis.setdefault(_path_key(Path(parent)), set()).update(
                _path_key(Path(child)) for child in children
            )
        blocker = next((row for node in tree.nodes_by_path.values()
                        for row in getattr(node, "extraction_diagnostics", ())
                        if isinstance(row, dict) and row.get("code") == ExtractErrorCode.LV_BLOCKING_DIALOG.value), None)
        if progress_tool == "inspect_vi":
            if blocker and blocker.get("vi_path"):
                self._progress(progress_tool, 0, 0, Path(blocker["vi_path"]), stage="tree_blocked")
            self._progress(progress_tool, tree.succeeded + tree.degraded, tree.total,
                           vi_path, stage="tree_ready")
        return {
            "logic_tree_file": tree.artifact_path,
            "logic_tree_summary": tree.compact_text(),
            "logic_tree_paths": [
                node.vi_path
                for node in tree.nodes_by_path.values()
                if _path_key(Path(node.vi_path)) != _path_key(vi_path)
            ],
            "logic_tree_stats": {
                "total": tree.total,
                "succeeded": tree.succeeded,
                "degraded": tree.degraded,
                "failed": tree.failed,
                "skipped": tree.skipped,
                "truncated_reason": tree.truncated_reason,
            },
            **({"blocking_dialog": blocker} if blocker else {}),
        }

    def _register_tree_extraction(
        self,
        vi_path: Path,
        artifact: Any,
        *,
        revision: tuple,
    ) -> Dict[str, Any] | None:
        """登记逻辑树子节点提取物：后续读取零 COM，子 Agent 由此取伪代码。

        树遍历拿到的子 VI 伪代码此前用后即弃，再读同一路径会重新进 COM。这里按
        ``_inspect_vi`` 成功缓存同形登记；但刻意不调 ``_record_inspection`` ——
        不把子 VI 记成"已读"（pending / 覆盖语义留给真实读取决定）。失败返回
        None，不污染缓存。
        """

        pseudo = str(getattr(artifact, "pseudo_code", "") or "")
        if not pseudo:
            return None
        try:
            self._require_inspection_revision(vi_path, revision)
        except OSError:
            return None
        subvi_info = str(getattr(artifact, "subvi_info", "") or "")
        errors = list(getattr(artifact, "errors", []) or [])
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "degraded": bool(errors),
            "subvi_paths": discover_existing_subvi_paths(vi_path, pseudo),
            "pseudo_outline": build_pseudocode_outline(pseudo),
            "pseudo_total_chars": len(pseudo),
            "pseudo_code": _trim_text(pseudo),
            "subvi_info": _trim_text(subvi_info),
            # 子节点不再单独建树——递归树由根一次建成，节点统一在其中持有。
            "logic_tree": {},
            "errors": errors,
            "error_codes": list(getattr(artifact, "error_codes", []) or []),
            "canceled": False,
        }
        try:
            self._require_inspection_revision(vi_path, revision)
        except OSError:
            return None
        # setdefault：主上下文若已真实 inspect 过同一文件，保留原条目
        # （同源内容，真实读取语义优先）。
        self._inspect_cache.setdefault(revision, payload)
        self._pseudo_source_cache.setdefault(revision, pseudo)
        self._subvi_info_cache.setdefault(revision, subvi_info)
        self._logic_tree_pseudo_by_path[_path_key(vi_path)] = pseudo
        return payload

    def _inspect_vi(
        self,
        vi_path: Path,
        agent: LvTransAgent | None = None,
    ) -> Dict[str, Any]:
        cache_key = self._inspection_cache_key(vi_path)
        cached = self._inspect_cache.get(cache_key)
        # This cache remains success-only. RequestFailureLedger owns nonretryable
        # failures and is reset for a new request or explicit session generation.
        expand_tree = self._recursive_analysis_enabled and self._should_build_logic_tree(vi_path)
        if cached is not None and cached.get("ok") and (not expand_tree or cached.get("logic_tree")):
            self._record_inspection(vi_path, cached, revision=cache_key)
            self._require_inspection_revision(vi_path, cache_key)
            return dict(cached)
        if cached is not None and not cached.get("ok"):
            # 清掉陈旧失败缓存（含本次修复前残留的同 key 失败），确保下面重新提取。
            self._inspect_cache.pop(cache_key, None)

        # Both single-VI and batch reads use the shared broker. The facade's close
        # does not reset a poisoned session or terminate the LabVIEW process.
        owns_agent = agent is None
        active_agent = agent or LvTransAgent(BrokeredAdvisorClient(self._com_broker))
        def inspect():
            source = self._cached_extraction(vi_path) if cached and cached.get("ok") else None
            if source is not None:
                result = SimpleNamespace(
                    pseudo_code=source[0], subvi_info=source[1],
                    errors=list(cached.get("errors", [])),
                    error_codes=list(cached.get("error_codes", [])),
                    diagnostics=list(cached.get("diagnostics", [])),
                )
            else:
                self._progress("inspect_vi", 1, 1, vi_path, stage="extract")
                result = self._failure_ledger.extract(
                    ConversionTask(
                        vi_path=vi_path,
                        target=TargetLanguage.PYTHON,
                        output_dir=self.output_root,
                        need_pic=False,
                    ),
                    self._tracked_extractor(active_agent.extract, active_agent.client),
                )
            if result.pseudo_code:
                self._require_inspection_revision(vi_path, cache_key)
                if not expand_tree:
                    self._progress("inspect_vi", len(result.pseudo_code), 0, vi_path, stage="root_read")
            logic_tree = (self._build_logic_tree(vi_path, result, active_agent, revision=cache_key)
                          if expand_tree else None)
            return result, logic_tree

        result, logic_tree = DesktopClientCall(DesktopClientPorts(
            activate=lambda: self._activate_client(active_agent.client),
            release=lambda: self._release_client(active_agent.client),
            close_owned=lambda: active_agent.client.close(),
        )).run(inspect, owns_client=owns_agent)
        tree_stats = (logic_tree or {}).get("logic_tree_stats", {})
        blocker = (logic_tree or {}).get("blocking_dialog")
        incomplete_tree = any(tree_stats.get(key) for key in (
            "degraded", "failed", "skipped", "truncated_reason",
        ))
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": bool(result.pseudo_code),
            "degraded": bool(result.pseudo_code and (result.errors or incomplete_tree)),
            "subvi_paths": discover_existing_subvi_paths(
                vi_path,
                result.pseudo_code,
            ),
            # Ahead of the previews: tool_result_text truncates from the end, and
            # a lost preview is re-readable via the outline while a lost outline
            # leaves the model back to blind paging.
            "pseudo_outline": build_pseudocode_outline(result.pseudo_code),
            "pseudo_total_chars": len(result.pseudo_code),
            "pseudo_code": _trim_text(result.pseudo_code),
            "subvi_info": _trim_text(result.subvi_info),
            "logic_tree": logic_tree or {},
            "errors": list(result.errors) + ([blocker["message"]] if blocker else []),
            "error_codes": list(result.error_codes) + ([blocker["code"]] if blocker else []),
            "diagnostics": list(getattr(result, "diagnostics", []) or []) + ([blocker] if blocker else []),
            "terminal_failure": bool(not result.pseudo_code and _terminal_extract_failure(
                {"diagnostics": getattr(result, "diagnostics", [])})),
            "canceled": self._stopped(),
        }
        # Success caches stay separate; terminal failures live only in this request's ledger.
        self._record_inspection(vi_path, payload, revision=cache_key)
        if result.pseudo_code:
            self._require_inspection_revision(vi_path, cache_key)
            self._inspect_cache[cache_key] = dict(payload)
            self._pseudo_source_cache[cache_key] = result.pseudo_code
            self._subvi_info_cache[cache_key] = result.subvi_info
        return payload

    def _extract_vi_payload(
        self,
        vi_path: Path,
        *,
        trim_source: bool,
    ) -> Dict[str, Any]:
        _, event = self._capture_execution()
        revision = self._inspection_cache_key(vi_path)
        def extract():
            result = self._failure_ledger.extract(
                ConversionTask(
                    vi_path=vi_path,
                    target=TargetLanguage.PYTHON,
                    output_dir=self.output_root,
                    need_pic=False,
                ),
                self._tracked_extractor(
                    lambda task: self._com_broker.extract(task, cancel_event=event), self._com_broker),
            )
            return result

        result = DesktopClientCall(DesktopClientPorts(
            activate=lambda: self._activate_client(self._com_broker),
            release=lambda: self._release_client(self._com_broker),
            close_owned=lambda: None,
        )).run(extract, owns_client=False)
        if result.pseudo_code:
            self._require_inspection_revision(vi_path, revision)
        return {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": bool(result.pseudo_code),
            "degraded": bool(result.pseudo_code and result.errors),
            "subvi_info": (
                _trim_text(result.subvi_info)
                if trim_source
                else result.subvi_info
            ),
            "pseudo_code": (
                _trim_text(result.pseudo_code)
                if trim_source
                else result.pseudo_code
            ),
            "errors": list(result.errors),
            "error_codes": list(result.error_codes),
            "diagnostics": list(getattr(result, "diagnostics", []) or []),
            "terminal_failure": bool(not result.pseudo_code and _terminal_extract_failure(
                {"diagnostics": getattr(result, "diagnostics", [])})),
            "canceled": self._stopped(),
        }

    def _full_pseudo_for(self, vi_path: Path) -> str:
        """inspect 缓存里的全文伪代码；缓存未命中或失败时返回空串。"""

        try:
            cache_key = self._inspection_cache_key(vi_path)
        except OSError:
            return ""
        return self._pseudo_source_cache.get(cache_key, "")

    def _write_extract_record(
        self,
        records_dir: Path,
        index: int,
        vi_path: Path,
        result: Dict[str, Any],
        *,
        revision: tuple | None = None,
    ) -> Path:
        """落盘单 VI 提取记录；成功时写全文（权威记录），失败时如实写错误。"""

        record = dict(result)
        if result.get("ok"):
            if revision is None:
                raise OSError("Extraction record requires its original source identity")
            self._require_inspection_revision(vi_path, revision)
        full = self._pseudo_source_cache.get(revision, "")
        if full:
            # 用缓存全文覆盖 payload 里的 _trim_text 截断版，超大 VI 也不再丢尾部。
            record["pseudo_code"] = full
        if revision in self._subvi_info_cache:
            record["subvi_info"] = self._subvi_info_cache[revision]
        if result.get("ok"):
            record.update(make_extraction_record(
                vi_path, str(record.get("pseudo_code") or ""), str(record.get("subvi_info") or ""),
                source_identity=self._source_identity_for_revision(revision),
            ))
            self._require_inspection_revision(vi_path, revision)
        safe_stem = (
            re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_") or "vi"
        )
        record_path = records_dir / "{:05d}_{}.json".format(
            index + 1, bounded_path_component(safe_stem, hash_source=str(vi_path)),
        )
        self._write_output_text(record_path,
            json.dumps(record, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return record_path

    def _restart_shared_agent(self, agent: LvTransAgent, reason: str) -> bool:
        """Restart a shared LabVIEW session and verify that it reconnects."""

        if not self.allow_process_restart or not getattr(agent.client, "allow_process_restart", False):
            return False
        try:
            agent.client.restart_labview(reason)
            session_valid = getattr(agent.client, "session_valid", None)
            connect = getattr(agent.client, "connect", None)
            healthy = bool(session_valid) if session_valid is not None else bool(connect()) if callable(connect) else True
            if healthy:
                self._failure_ledger.clear()
            return healthy
        except Exception as exc:  # noqa: BLE001 - restart failure must not crash the batch
            log_event(
                "batch restart failed: {}: {}".format(type(exc).__name__, exc),
                level="ERROR",
            )
            return False

    def _inspect_vi_paths(
        self,
        vi_paths: List[Path],
        agent: LvTransAgent,
        *,
        records_dir: Path,
        progress_tool: str = "inspect_vi_batch",
        progress_stage: str = "extract",
    ) -> tuple[List[Dict[str, Any]], int, int, int, bool]:
        """Inspect through the shared broker, preserving per-VI records/diagnostics.

        A broken target fails once while healthy siblings may continue. An invalid
        session stops new COM reads and marks remaining targets skipped; timeout
        does not prove whether a VI is healthy. Recovery additionally requires
        explicit registry/client policy and never retries a structured terminal
        failure. Return (summaries, succeeded, degraded, failed, labview_unstable).
        """
        summaries: List[Dict[str, Any]] = []
        succeeded = degraded = failed = 0
        max_restarts = _batch_max_restarts()
        revisions = {}

        def attempt(vi_path):
            revisions[_path_key(vi_path)] = self._inspection_cache_key(vi_path)
            result = self._inspect_vi(vi_path, agent=agent)
            return result

        def failure(vi_path, exc):
            result = {
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": False,
                "degraded": False,
                "errors": ["{}: {}".format(type(exc).__name__, exc)],
                "error_codes": [],
                "subvi_info": "",
                "pseudo_code": "",
            }
            return result

        def settle(index, vi_path, result):
            nonlocal succeeded, degraded, failed
            record_path = self._write_extract_record(
                records_dir, index, vi_path, result, revision=revisions.get(_path_key(vi_path))
            )
            transient = (not result.get("ok")) and _labview_instability_in_result(result)
            if result.get("ok"):
                succeeded += 1
                if result.get("degraded"):
                    degraded += 1
            else:
                failed += 1
            summaries.append(
                {
                    "vi_path": str(vi_path),
                    "ok": bool(result.get("ok")),
                    "degraded": bool(result.get("degraded")),
                    "pseudo_chars": len(
                        self._full_pseudo_for(vi_path)
                        or str(result.get("pseudo_code", ""))
                    ),
                    "subvi_info_chars": len(str(result.get("subvi_info", ""))),
                    "pseudo_preview": _trim_text(
                        str(result.get("pseudo_code", "")),
                        limit=_BATCH_PSEUDO_PREVIEW_CHARS,
                    ),
                    "pseudo_outline": list(result.get("pseudo_outline", [])),
                    "errors": list(result.get("errors", [])),
                    "error_codes": list(result.get("error_codes", [])),
                    "diagnostics": list(result.get("diagnostics", [])),
                    "terminal_failure": _terminal_extract_failure(result),
                    "transient": transient,
                    "record_file": str(record_path),
                }
            )

        def skip(vi_path):
            nonlocal failed
            summaries.append(
                {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "pseudo_chars": 0,
                    "subvi_info_chars": 0,
                    "pseudo_preview": "",
                    "pseudo_outline": [],
                    "errors": [
                        "skipped: LabVIEW 会话不稳定（前序 VI COM 超时/阻塞），本次不能继续读取"
                    ],
                    "error_codes": ["SKIPPED_LABVIEW_UNSTABLE"],
                    "diagnostics": _session_skipped_diagnostics(vi_path),
                    "terminal_failure": True,
                    "transient": True,
                    "record_file": "",
                    "skipped_due_to_labview_instability": True,
                }
            )
            failed += 1

        state = DesktopPathRun(DesktopPathPorts(
            stopped=lambda: self._stopped(),
            progress=lambda current, total, path: self._progress(progress_tool, current, total, path, stage=progress_stage),
            attempt=attempt,
            failure=failure,
            unstable=lambda value: _labview_instability_in_result(value),
            terminal=lambda value: _terminal_extract_failure(value),
            restart=lambda reason: self._restart_shared_agent(agent, reason),
            restart_reason=lambda value: "batch inspect instability: {}".format(
                ",".join(value.get("error_codes", [])) or "COM_TIMEOUT"),
            settle=settle,
            skip=skip,
        )).run(vi_paths, max_restarts=max_restarts)
        return summaries, succeeded, degraded, failed, state.unstable

    def _parse_extract_records(
        self,
        summaries: List[Dict[str, Any]],
        *,
        batch_dir: Path,
        run_id: str,
        progress_tool: str,
    ) -> tuple[List[Any], Any, Path]:
        """Parse all successful extraction artifacts before publication."""

        parse_requests: List[SubVIParseRequest] = []
        for index, summary in enumerate(summaries):
            record_file = str(summary.get("record_file") or "")
            if not summary.get("ok") or not record_file:
                continue
            vi_path = Path(str(summary["vi_path"]))
            safe_stem = (
                re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_")
                or "vi"
            )
            parse_requests.append(
                SubVIParseRequest(
                    context=AgentTaskContext(
                        run_id=run_id,
                        task_id="{:05d}-{}".format(index + 1, safe_stem),
                        output_root=str(batch_dir / "agents"),
                        execution_mode="auto",
                    ),
                    vi_path=str(vi_path),
                    extraction_artifact=ArtifactRef.from_path(
                        Path(record_file),
                        schema="lv-trans.desktop.extract",
                    ),
                )
            )

        coordinator = AgentCoordinator(batch_dir / "agents")
        # The desktop LabVIEW host runs under Windows with Tk/COM threads already
        # live; spawning a process pool afterwards can trigger a native 0x80000003
        # during interpreter GC. WorkerPoolConfig keeps "auto" mode synchronous on
        # Windows for exactly this reason, so the desktop path never pools.
        parse_results, aggregate = coordinator.parse_subvis(
            parse_requests,
            stop_event=self._capture_execution()[1],
            execution_mode="auto",
            on_progress=lambda current, total, value: self._progress(
                progress_tool,
                current,
                total,
                Path(value.vi_path),
                stage="parse",
                status=value.status.value,
            ),
        )
        parse_report_path = batch_dir / "agent_parse_report.json"
        self._write_output_text(parse_report_path,
            json.dumps(
                {
                    "aggregate": aggregate.to_dict(),
                    "results": [value.to_dict() for value in parse_results],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        return parse_results, aggregate, parse_report_path

    def _extract_desktop_inspections(self, work):
        agent = LvTransAgent(BrokeredAdvisorClient(self._com_broker))
        def extract():
            kwargs = dict(records_dir=work.records_dir, progress_tool=work.progress_tool)
            if work.progress_tool == "inspect_vi_folder":
                kwargs["progress_stage"] = "extract"
            summaries, succeeded, degraded, failed, unstable = self._inspect_vi_paths(
                work.vi_paths, agent, **kwargs,
            )
            return summaries, succeeded, degraded, failed, unstable
        values = DesktopClientCall(DesktopClientPorts(
            activate=lambda: self._activate_client(agent.client),
            release=lambda: self._release_client(agent.client),
            close_owned=lambda: agent.client.close(),
        )).run(extract)
        work.summaries, work.succeeded, work.degraded, work.failed, work.labview_unstable = values
        if work.pre_failed is not None:
            work.summaries = work.pre_failed + work.summaries
            work.failed += len(work.pre_failed)

    def _parse_desktop_inspections(self, work):
        summaries = work.summaries
        batch_dir = work.batch_dir
        stamp = work.stamp
        progress_tool = work.progress_tool
        parse_results, aggregate, parse_report_path = self._parse_extract_records(
            summaries,
            batch_dir=batch_dir,
            run_id=stamp,
            progress_tool=progress_tool,
        )
        parse_by_path = {
            _path_key(Path(value.vi_path)): value for value in parse_results
        }
        for summary in summaries:
            parsed = parse_by_path.get(_path_key(Path(summary["vi_path"])))
            if parsed is None:
                continue
            summary["agent_parse"] = {
                "status": parsed.status.value,
                "ast_ops": parsed.ast_operations,
                "dependencies": list(parsed.dependencies),
                "ir_hash": parsed.ir_hash,
                "ir_file": parsed.ir_artifact.path if parsed.ir_artifact else "",
                "summary_file": (
                    parsed.summary_artifact.path if parsed.summary_artifact else ""
                ),
                "diagnostics": [
                    diagnostic.message for diagnostic in parsed.diagnostics[:3]
                ],
            }
            if parsed.status.value != "succeeded":
                summary["degraded"] = bool(summary.get("ok"))

        degraded = sum(
            1 for value in summaries if value.get("ok") and value.get("degraded")
        )
        parse_failed = sum(
            1
            for value in parse_results
            if value.status.value not in {"succeeded", "canceled"}
        )

        work.parse_results = parse_results
        work.aggregate = aggregate
        work.parse_report_path = parse_report_path
        work.degraded = degraded
        work.parse_failed = parse_failed

    def _report_desktop_inspections(self, work):
        progress_tool = work.progress_tool
        folder = work.folder
        recursive = work.recursive
        summaries = work.summaries
        succeeded = work.succeeded
        degraded = work.degraded
        failed = work.failed
        labview_unstable = work.labview_unstable
        parse_results = work.parse_results
        aggregate = work.aggregate
        parse_report_path = work.parse_report_path
        parse_failed = work.parse_failed
        batch_dir = work.batch_dir
        vi_paths = work.vi_paths
        scope = {"folder_path": str(folder), "recursive": recursive} if progress_tool == "inspect_vi_folder" else {}
        report = {
            "tool": progress_tool,
            **scope,
            "ok": failed == 0 and parse_failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0 or parse_failed > 0,
            "canceled": self._stopped() or (progress_tool == "inspect_vi_folder" and aggregate.canceled > 0),
            "total_files": len(work.vi_path_values) if progress_tool == "inspect_vi_batch" else len(vi_paths),
            "processed_files": len(summaries),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "parse_failed": parse_failed,
            "parallelism": aggregate.usage.get("parallelism", {}),
            "agent_report_file": str(parse_report_path),
            "results": summaries,
            "batch_dir": str(batch_dir),
            "labview_circuit_open": labview_unstable,
        }
        if labview_unstable:
            cause = self._failure_ledger.session_failure
            cause_code = (cause or {}).get("code")
            report["error_codes"] = ([cause_code] if cause_code else next((
                row["error_codes"] for row in summaries
                if row.get("transient") and not row.get("skipped_due_to_labview_instability")
                and row.get("error_codes")
            ), [ExtractErrorCode.LV_SESSION_UNHEALTHY.value]))
            report["errors"] = [
                "LabVIEW 会话不稳定：批量提前中止，剩余 VI 已跳过"
            ]
            if cause:
                report["diagnostics"] = [cause]
                if cause.get("message"):
                    report["errors"].append(cause["message"])
        report_path = batch_dir / "batch_inspect_report.json"
        self._write_output_text(report_path,
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        report["report_file"] = str(report_path)
        if len(summaries) > _MAX_BATCH_SUMMARIES:
            report["results"] = summaries[:_MAX_BATCH_SUMMARIES]
            report["omitted_from_response"] = len(summaries) - _MAX_BATCH_SUMMARIES
        return report

    def _extract_desktop_folder(self, work):
        vi_paths = work.vi_paths
        records_dir = work.records_dir
        (
            extraction_summaries,
            payload_by_path,
            record_by_path,
            extraction_unstable,
            extraction_restarts,
        ) = self._preextract_conversion_paths(
            vi_paths,
            records_dir=records_dir,
            progress_tool="convert_vi_folder",
        )

        work.extraction_summaries = extraction_summaries
        work.payload_by_path = payload_by_path
        work.record_by_path = record_by_path
        work.extraction_unstable = extraction_unstable
        work.extraction_restarts = extraction_restarts

    def _parse_desktop_folder(self, work):
        extraction_summaries = work.extraction_summaries
        batch_dir = work.batch_dir
        stamp = work.stamp
        parse_results, aggregate, parse_report_path = self._parse_extract_records(
            extraction_summaries,
            batch_dir=batch_dir,
            run_id=stamp,
            progress_tool="convert_vi_folder",
        )
        parse_by_path = {
            _path_key(Path(value.vi_path)): value for value in parse_results
        }

        work.parse_results = parse_results
        work.aggregate = aggregate
        work.parse_report_path = parse_report_path
        work.parse_by_path = parse_by_path

    def _plan_desktop_folder(self, work):
        payload_by_path = work.payload_by_path
        extraction_summaries = work.extraction_summaries
        parse_by_path = work.parse_by_path
        folder = work.folder
        vi_paths = work.vi_paths
        shared_sdk = self._sdk
        for path_key, payload in payload_by_path.items():
            if not payload.get("ok"):
                continue
            register_subvi_from_info(
                shared_sdk,
                str(Path(str(payload.get("vi_path") or path_key))),
                str(payload.get("subvi_info", "")),
            )

        terminal_by_path: Dict[str, Dict[str, Any]] = {}
        generation_paths: List[Path] = []
        for summary in extraction_summaries:
            vi_path = Path(str(summary["vi_path"]))
            path_key = _path_key(vi_path)
            parsed = parse_by_path.get(path_key)
            parse_status = parsed.status.value if parsed is not None else "skipped"
            if not summary.get("ok"):
                terminal_by_path[path_key] = {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "record_file": str(summary.get("record_file", "")),
                    "parse_status": parse_status,
                    "errors": list(summary.get("errors", [])),
                    "error_codes": list(summary.get("error_codes", [])),
                    "diagnostics": list(summary.get("diagnostics", [])),
                    "terminal_failure": _terminal_extract_failure(summary),
                    "warnings": [],
                    "transient": bool(summary.get("transient")),
                }
            elif parsed is None or parsed.status.value != "succeeded":
                terminal_by_path[path_key] = {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "record_file": str(summary.get("record_file", "")),
                    "parse_status": parse_status,
                    "errors": [
                        diagnostic.message
                        for diagnostic in (parsed.diagnostics if parsed else [])[:3]
                    ]
                    or ["pure-Python parse did not complete"],
                    "error_codes": [],
                    "warnings": [],
                    "transient": False,
                }
            else:
                generation_paths.append(vi_path)

        folder_index = ViIndex(root=folder)
        folder_index.by_path = {str(path).lower(): path for path in vi_paths}
        folder_index.by_name_key = {normalize_key(path.stem): path for path in vi_paths}
        folder_edges = {
            str(path).lower(): [str(child) for child in RecursiveParseCoordinator._resolve_callees(
                str(payload_by_path.get(_path_key(path), {}).get("subvi_info", "")),
                folder_index, path,
                dependencies=list(getattr(parse_by_path.get(_path_key(path)), "dependencies", [])),
            )]
            for path in generation_paths
        }
        generation_paths = flatten_layers(dependency_layers(generation_paths, folder_edges))

        work.shared_sdk = shared_sdk
        work.terminal_by_path = terminal_by_path
        work.generation_paths = generation_paths

    def _generate_desktop_folder(self, work):
        generation_paths = work.generation_paths
        extraction_restarts = work.extraction_restarts
        normalized_target = work.normalized_target
        payload_by_path = work.payload_by_path
        shared_sdk = work.shared_sdk
        parse_by_path = work.parse_by_path
        record_by_path = work.record_by_path
        batch_dir = work.batch_dir
        terminal_by_path = work.terminal_by_path
        generation_unstable = False
        if generation_paths:
            broker_client = BrokeredAdvisorClient(self._com_broker)
            agent = LvTransAgent(broker_client)
            remaining_restarts = max(
                0,
                _batch_max_restarts() - extraction_restarts,
            )
            def generate():
                generated, _succeeded, _degraded, _failed, generation_unstable = (
                    self._convert_vi_paths(
                        generation_paths,
                        agent,
                        normalized_target,
                        progress_tool="convert_vi_folder",
                        progress_stage="generate",
                        prepared_payloads=payload_by_path,
                        shared_sdk=shared_sdk,
                        parse_by_path=parse_by_path,
                        record_by_path=record_by_path,
                        restart_limit=remaining_restarts,
                        output_dir=batch_dir,
                    )
                )
                return generated, _succeeded, _degraded, _failed, generation_unstable

            generated, _succeeded, _degraded, _failed, generation_unstable = DesktopClientCall(DesktopClientPorts(
                activate=lambda: self._activate_client(broker_client),
                release=lambda: self._release_client(broker_client),
                close_owned=lambda: broker_client.close(),
            )).run(generate)
            for summary in generated:
                terminal_by_path[_path_key(Path(summary["vi_path"]))] = summary

        work.generation_unstable = generation_unstable

    def _report_desktop_folder(self, work):
        terminal_by_path = work.terminal_by_path
        vi_paths = work.vi_paths
        parse_results = work.parse_results
        extraction_unstable = work.extraction_unstable
        generation_unstable = work.generation_unstable
        folder = work.folder
        normalized_target = work.normalized_target
        recursive = work.recursive
        aggregate = work.aggregate
        parse_report_path = work.parse_report_path
        batch_dir = work.batch_dir
        results = [
            terminal_by_path[_path_key(vi_path)]
            for vi_path in vi_paths
            if _path_key(vi_path) in terminal_by_path
        ]
        succeeded = sum(1 for value in results if value.get("ok"))
        degraded = sum(
            1 for value in results if value.get("ok") and value.get("degraded")
        )
        failed = sum(1 for value in results if not value.get("ok"))
        parse_failed = sum(
            1
            for value in parse_results
            if value.status.value not in {"succeeded", "canceled"}
        )
        labview_unstable = extraction_unstable or generation_unstable
        report = {
            "tool": "convert_vi_folder",
            "folder_path": str(folder),
            "target": normalized_target,
            "recursive": recursive,
            "ok": failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0,
            "canceled": self._stopped() or aggregate.canceled > 0,
            "total_files": len(vi_paths),
            "processed_files": len(results),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "parse_failed": parse_failed,
            "parallelism": aggregate.usage.get("parallelism", {}),
            "agent_report_file": str(parse_report_path),
            "results": results,
            "batch_dir": str(batch_dir),
            "labview_circuit_open": labview_unstable,
        }
        if labview_unstable:
            report["error_codes"] = ["COM_TIMEOUT"]
            report["errors"] = [
                "LabVIEW 会话不稳定：批量提前中止，剩余 VI 已跳过"
            ]
        report_path = batch_dir / "batch_conversion_report.json"
        self._write_output_text(report_path,
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        report["report_file"] = str(report_path)
        if len(results) > _MAX_BATCH_SUMMARIES:
            report["results"] = results[:_MAX_BATCH_SUMMARIES]
            report["omitted_from_response"] = len(results) - _MAX_BATCH_SUMMARIES
        return report


    def _generate_desktop_batch(self, work):
        valid_paths = work.valid_paths
        normalized_target = work.normalized_target
        pre_failed = work.pre_failed
        agent = LvTransAgent(BrokeredAdvisorClient(self._com_broker))
        def generate():
            results, succeeded, degraded, failed, labview_unstable = (
                self._convert_vi_paths(
                    valid_paths,
                    agent,
                    normalized_target,
                    progress_tool="convert_vi_batch",
                )
            )
            return results, succeeded, degraded, failed, labview_unstable

        results, succeeded, degraded, failed, labview_unstable = DesktopClientCall(DesktopClientPorts(
            activate=lambda: self._activate_client(agent.client),
            release=lambda: self._release_client(agent.client),
            close_owned=lambda: agent.client.close(),
        )).run(generate)
        results = pre_failed + results
        failed += len(pre_failed)

        work.results = results
        work.succeeded = succeeded
        work.degraded = degraded
        work.failed = failed
        work.labview_unstable = labview_unstable

    def _report_desktop_batch(self, work):
        normalized_target = work.normalized_target
        results = work.results
        succeeded = work.succeeded
        degraded = work.degraded
        failed = work.failed
        labview_unstable = work.labview_unstable
        vi_path_values = work.vi_path_values
        batch_dir = work.batch_dir
        report = {
            "tool": "convert_vi_batch",
            "target": normalized_target,
            "ok": failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0,
            "canceled": self._stopped(),
            "total_files": len(vi_path_values),
            "processed_files": len(results),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "results": results,
            "batch_dir": str(batch_dir),
            "labview_circuit_open": labview_unstable,
        }
        if labview_unstable:
            report["error_codes"] = ["COM_TIMEOUT"]
            report["errors"] = [
                "LabVIEW 会话不稳定：批量提前中止，剩余 VI 已跳过"
            ]
        report_path = batch_dir / "batch_conversion_report.json"
        self._write_output_text(report_path,
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        report["report_file"] = str(report_path)
        if len(results) > _MAX_BATCH_SUMMARIES:
            report["results"] = results[:_MAX_BATCH_SUMMARIES]
            report["omitted_from_response"] = len(results) - _MAX_BATCH_SUMMARIES
        return report


    def _extract_desktop_closure(self, work):
        vi_path = work.vi_path
        target = work.target
        output_dir = work.output_dir
        agent = work.agent
        revision = self._inspection_cache_key(vi_path)
        cached = self._cached_extraction(vi_path)
        root = (
            SimpleNamespace(pseudo_code=cached[0], subvi_info=cached[1], errors=[], error_codes=[])
            if cached is not None else self._failure_ledger.extract(ConversionTask(
                vi_path=vi_path, target=TargetLanguage.PYTHON, output_dir=output_dir,
            ), self._tracked_extractor(agent.extract, getattr(agent, 'client', None)))
        )
        if root.pseudo_code:
            self._require_inspection_revision(vi_path, revision)
        tree_info = self._build_logic_tree(vi_path, root, agent, revision=revision,
                                           authorized_root=True, progress_tool="convert_vi")
        if not tree_info:
            work.result = {"tool": "convert_vi", "vi_path": str(vi_path), "target": target,
                    "ok": False, "degraded": False, "output_dir": str(output_dir),
                    "errors": list(getattr(root, "errors", [])) or ["递归提取/解析未完成，未生成代码"],
                    "error_codes": list(getattr(root, "error_codes", []) or []),
                    "diagnostics": list(getattr(root, "diagnostics", []) or []),
                    "terminal_failure": not bool(root.pseudo_code),
                    "canceled": self._stopped()}
            return False
        work.tree_info = tree_info
        return True

    def _plan_desktop_closure(self, work):
        tree_info = work.tree_info
        vi_path = work.vi_path
        target = work.target
        tree_file = Path(tree_info["logic_tree_file"])
        tree = json.loads(tree_file.read_text(encoding="utf-8"))
        nodes = tree["nodes_by_path"]
        edges = tree.get("edges", {})
        prepared: Dict[str, Dict[str, Any]] = {}
        terminal: Dict[str, Dict[str, Any]] = {}
        paths: List[Path] = []
        # Grant through real direct edges in breadth order, not a flat path list.
        for node in sorted(nodes.values(), key=lambda n: (n.get("depth", 0), n["vi_path"])):
            path = Path(node["vi_path"])
            key = _path_key(path)
            paths.append(path)
            if node.get("extraction_status") != "succeeded" or node.get("parse_status") not in {"succeeded", "degraded"}:
                diagnostics = list(node.get("extraction_diagnostics") or [])
                terminal[key] = {"vi_path": str(path), "ok": False, "degraded": False,
                                 "errors": node.get("diagnostics") or [node.get("skipped_reason") or "解析未完成"],
                                 "diagnostics": diagnostics,
                                 "error_codes": list(dict.fromkeys(
                                     row["code"] for row in diagnostics
                                     if isinstance(row, dict) and row.get("code")
                                 )),
                                 "terminal_failure": _terminal_extract_failure({"diagnostics": diagnostics})}
                continue
            try:
                self._validated_vi_path(str(path))
                extract = self._cached_extraction(path)
                fingerprint = node.get("source_fingerprint", {})
                stat = path.stat()
                if (
                    extract is None
                    or fingerprint.get("mtime_ns") != stat.st_mtime_ns
                    or fingerprint.get("size") != stat.st_size
                    or fingerprint.get("pseudo_sha256") != hashlib.sha256(extract[0].encode("utf-8")).hexdigest()
                    or fingerprint.get("subvi_sha256") != hashlib.sha256(extract[1].encode("utf-8")).hexdigest()
                ):
                    raise ValueError("VI 在计划创建后发生变化，必须重新提取")
                prepared[key] = {"vi_path": str(path), "ok": True, "pseudo_code": extract[0], "subvi_info": extract[1]}
                register_subvi_from_info(self._sdk, str(path), extract[1])
            except (OSError, ValueError) as exc:
                terminal[key] = {"vi_path": str(path), "ok": False, "degraded": False, "errors": [str(exc)]}
        self._approve_action("convert_vi", {"vi_path": str(vi_path), "target": target,
                             "include_dependencies": True, "vi_paths": [str(p) for p in paths]})
        ordered = flatten_layers(dependency_layers(paths, edges))
        identities: Dict[str, List[Path]] = {}
        for path in paths:
            for identity in ("module:" + normalize_filename(path.name), "symbol:" + normalize_key(path.stem)):
                identities.setdefault(identity, []).append(path)
        for matches in identities.values():
            if len(matches) < 2:
                continue
            message = "依赖名称冲突，不能安全生成共享模块: " + ", ".join(str(p) for p in matches)
            for path in matches:
                key = _path_key(path)
                prepared.pop(key, None)
                terminal[key] = {"vi_path": str(path), "ok": False, "degraded": False, "errors": [message]}
        # A prior conversion is not evidence for this run's dependency revision.
        for path in paths:
            self._sdk.converted_functions.pop(str(path).lower(), None)
            self._sdk.converted_python.pop(str(path).lower(), None)

        work.tree_file = tree_file
        work.tree = tree
        work.nodes = nodes
        work.edges = edges
        work.prepared = prepared
        work.terminal = terminal
        work.paths = paths
        work.ordered = ordered

    def _generate_desktop_closure(self, work):
        ordered = work.ordered
        prepared = work.prepared
        agent = work.agent
        target = work.target
        output_dir = work.output_dir
        terminal = work.terminal
        generated, _, _, _, unstable = self._convert_vi_paths(
            [p for p in ordered if _path_key(p) in prepared], agent, target,
            prepared_payloads=prepared, shared_sdk=self._sdk,
            record_by_path=self._logic_tree_record_by_path, output_dir=output_dir,
        )
        terminal.update({_path_key(Path(item["vi_path"])): item for item in generated})
        for path in ordered:
            key = _path_key(path)
            terminal.setdefault(key, {"vi_path": str(path), "ok": False, "degraded": False,
                                     "errors": ["用户停止，未生成代码"], "canceled": True})

        work.unstable = unstable

    def _report_desktop_closure(self, work):
        paths = work.paths
        ordered = work.ordered
        terminal = work.terminal
        edges = work.edges
        nodes = work.nodes
        target = work.target
        vi_path = work.vi_path
        tree_file = work.tree_file
        tree = work.tree
        output_dir = work.output_dir
        tree_info = work.tree_info
        unstable = work.unstable
        for _ in range(len(paths)):
            changed = False
            for path in ordered:
                item = terminal[_path_key(path)]
                bad = [p for p in edges.get(str(path).lower(), [])
                       if not terminal.get(_path_key(Path(p)), {}).get("ok")
                       or terminal.get(_path_key(Path(p)), {}).get("degraded")]
                if bad and item.get("ok") and not item.get("degraded"):
                    item["degraded"] = True
                    item.setdefault("warnings", []).append("依赖未完整转换: " + ", ".join(bad))
                    changed = True
            if not changed:
                break
        results = [terminal[_path_key(path)] for path in ordered]
        for node in nodes.values():
            item = terminal[_path_key(Path(node["vi_path"]))]
            node.setdefault("conversion_status", {})[target] = (
                "canceled" if item.get("canceled") else "failed" if not item.get("ok")
                else "degraded" if item.get("degraded") else "succeeded"
            )
        root_result = dict(terminal.get(_path_key(vi_path), {}))
        source_file = root_result.get("source_file", "")
        generated_source = ""
        reviewed = root_result.get("requested_artifact", {}).get("code_review") in ("passed", "degraded")
        if target == "python" and reviewed and source_file:
            try:
                generated_source = Path(source_file).read_text(encoding="utf-8")[:_MAX_TOOL_TEXT]
            except (OSError, UnicodeError) as exc:
                root_result["ok"] = False
                root_result.setdefault("errors", []).append("生成源码不可读取: {}".format(exc))
                terminal[_path_key(vi_path)].update(root_result)
                for node in nodes.values():
                    if _path_key(Path(node["vi_path"])) == _path_key(vi_path):
                        node["conversion_status"][target] = "failed"
        self._write_output_text(tree_file, json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
        failed = sum(not item.get("ok") for item in results)
        degraded = sum(bool(item.get("degraded")) for item in results)
        root_result.update(
            tool="convert_vi", vi_path=str(vi_path), target=target,
            ok=bool(root_result.get("ok")) and not failed and not self._stopped(),
            degraded=bool(degraded or tree.get("truncated_reason")),
            output_dir=str(output_dir), include_dependencies=True,
            dependency_total=max(0, len(results) - 1), dependency_results=results,
            succeeded=len(results) - failed, failed=failed,
            logic_tree=tree_info, canceled=self._stopped(), labview_unstable=unstable,
            material_source="local_advisor_and_deterministic_parser",
            generated_source=generated_source,
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        report = output_dir / "dependency_conversion.json"
        root_result["report_file"] = str(report)
        self._write_output_text(report, json.dumps(root_result, ensure_ascii=False, indent=2), encoding="utf-8")
        return root_result



    def _inspect_vi_folder(self, folder: Path, recursive: bool) -> Dict[str, Any]:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir = self.output_root / bounded_path_component("folder_{}_{}".format(
            re.sub(r"[^A-Za-z0-9_-]+", "_", folder.name).strip("_") or "vi",
            stamp,
        ))
        records_dir = batch_dir / "extract"
        records_dir.mkdir(parents=True, exist_ok=True)
        vi_paths = self._folder_vi_paths(folder, recursive)
        work = _DesktopInspectionWork(stamp, batch_dir, records_dir, vi_paths, "inspect_vi_folder",
                                      folder=folder, recursive=recursive)
        return DesktopInspectionUseCase(DesktopInspectionSteps(
            self._extract_desktop_inspections, self._parse_desktop_inspections,
            self._report_desktop_inspections,
        )).run(work)

    def _inspect_vi_batch(self, vi_path_values: List[str]) -> Dict[str, Any]:
        """对用户给出的多个 VI 路径做一次服务端批量解析。

        共享 broker 会话、终局失败不重试、每个 VI 全文落盘 + 大纲进摘要；鉴权/存在性
        失败的项如实记为失败并跳过 COM，不阻断其余 VI。这是「解析这些分散 VI」应走的路径，
        避免逐个 inspect_vi 被逐轮断路器逐个拦截。
        """

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir = self.output_root / "batch_{}".format(stamp)
        records_dir = batch_dir / "extract"
        records_dir.mkdir(parents=True, exist_ok=True)
        valid_paths, pre_failed = self._validate_batch_paths(vi_path_values)
        work = _DesktopInspectionWork(stamp, batch_dir, records_dir, valid_paths, "inspect_vi_batch",
                                      vi_path_values=vi_path_values, pre_failed=pre_failed)
        return DesktopInspectionUseCase(DesktopInspectionSteps(
            self._extract_desktop_inspections, self._parse_desktop_inspections,
            self._report_desktop_inspections,
        )).run(work)

    @staticmethod
    def _failed_path_summary(raw: str, exc: BaseException) -> Dict[str, Any]:
        """鉴权/存在性失败项的统一摘要（不进 COM 循环）。

        带 ``error_codes`` 以便会话性超时（COM_TIMEOUT，transient）可与之区分：
        文件不存在/未授权属于永久性（transient=False），不应被误判为「LabVIEW 超时」。
        """

        if isinstance(exc, FileNotFoundError):
            error_codes = ["VI_NOT_FOUND"]
        elif isinstance(exc, PermissionError):
            error_codes = ["VI_NOT_AUTHORIZED"]
        else:
            error_codes = []
        return {
            "vi_path": str(raw),
            "ok": False,
            "degraded": False,
            "errors": ["{}: {}".format(type(exc).__name__, exc)],
            "error_codes": error_codes,
            "transient": False,
        }

    def _validate_batch_paths(
        self,
        vi_path_values: List[str],
    ) -> tuple[List[Path], List[Dict[str, Any]]]:
        """逐路径鉴权；返回 (合法路径, 预检失败摘要)。失败项不阻断其余。"""

        valid: List[Path] = []
        failed: List[Dict[str, Any]] = []
        for raw in vi_path_values:
            try:
                valid.append(self._validated_vi_path(raw))
            except Exception as exc:  # noqa: BLE001 - 单个坏路径不影响整批
                failed.append(self._failed_path_summary(raw, exc))
        return valid, failed

    # ---- 共享 SDK 签名缓存：会话内共享 + 落盘持久 + mtime 失效（仅复用签名）----

    @staticmethod
    def _norm_vi_path(path: str) -> str:
        try:
            return str(Path(path).resolve()).lower()
        except Exception:
            return os.path.normcase(os.path.normpath(str(path)))

    def _sig_file_path(self, key: str) -> str | None:
        """Map a subvi_signatures key to a real on-disk .vi path (else None)."""
        candidates = [key]
        sig = self._sdk.subvi_signatures.get(key)
        if sig is not None:
            candidates.append(str(getattr(sig, "path", "") or ""))
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                try:
                    return str(Path(candidate).resolve())
                except Exception:
                    return candidate
        return None

    def _drop_sdk_entries_for(self, path: str) -> None:
        """Remove all SDK entries (signatures + converted IR/code) for one .vi path."""
        target = self._norm_vi_path(path)
        if not target:
            return
        for store in (
            self._sdk.subvi_signatures,
            self._sdk.converted_functions,
            self._sdk.converted_python,
        ):
            for key in list(store.keys()):
                if self._norm_vi_path(str(key)) == target:
                    del store[key]

    def _invalidate_stale_signatures(self) -> None:
        """Drop cached signatures whose source .vi mtime advanced since last snapshot.

        在每次转换前调用：.vi 被编辑过 → 其签名/IR 陈旧 → 删除，强制 ensure_subvi_signatures
        重新经 COM 拉取。文件不可访问或无 mtime 记录则保留（缺失路径另有处理）。
        """
        for key in list(self._sdk.subvi_signatures.keys()):
            sig_path = self._sig_file_path(key)
            if not sig_path:
                continue
            recorded = self._sig_mtimes.get(self._norm_vi_path(sig_path))
            if recorded is None:
                continue
            try:
                current = os.path.getmtime(sig_path)
            except OSError:
                continue
            if current > recorded + 1e-6:
                self._drop_sdk_entries_for(sig_path)

    def _snapshot_signature_mtimes(self) -> None:
        """Record current .vi mtimes for all cached signatures (staleness baseline)."""
        for key in list(self._sdk.subvi_signatures.keys()):
            sig_path = self._sig_file_path(key)
            if not sig_path:
                continue
            try:
                self._sig_mtimes[self._norm_vi_path(sig_path)] = os.path.getmtime(sig_path)
            except OSError:
                continue

    def _load_sdk_cache(self) -> None:
        """Load persisted signatures (signatures-only) + mtimes; tolerate corruption."""
        sig_file = self._sdk_cache_dir / "subvi_signatures.json"
        if not sig_file.is_file():
            return
        try:
            loaded = SDKLibrary.load(self._sdk_cache_dir)
        except Exception:
            return  # 损坏缓存 → 从空开始，不阻塞转换
        # 仅复用签名：不回灌 converted_functions/python，避免上轮会话的陈旧源码混入。
        self._sdk.subvi_signatures.update(loaded.subvi_signatures)
        mtime_file = self._sdk_cache_dir / "sig_mtimes.json"
        if mtime_file.is_file():
            try:
                data = json.loads(mtime_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._sig_mtimes = {str(k): float(v) for k, v in data.items()}
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

    def _save_sdk_cache(self) -> None:
        """Persist signatures + mtimes; never let a write failure block conversion."""
        try:
            self._sdk_cache_dir.mkdir(parents=True, exist_ok=True)
            self._write_output_text(self._sdk_cache_dir / "subvi_signatures.json",
                json.dumps(
                    {k: asdict(v) for k, v in self._sdk.subvi_signatures.items()},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            self._write_output_text(self._sdk_cache_dir / "sig_mtimes.json",
                json.dumps(self._sig_mtimes, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _cached_extraction(self, vi_path: Path) -> tuple[str, str] | None:
        """Return ``(pseudo, subvi_info)`` from a fresh inspect cache, else None.

        inspect 与 convert 的提取走的是同一个 advisor COM 调用；若本会话已 inspect 过
        该 VI 且磁盘内容未变（cache key 含稳定读取的 hash、mtime_ns 和 size），
        直接复用其伪代码/子VI信息，跳过 pipeline 的重复 COM 提取。仅复用成功且未取消的
        inspect 结果；失败/取消/缺伪代码则返回 None，让 pipeline 自行提取。
        """
        try:
            cache_key = self._inspection_cache_key(vi_path)
        except OSError:
            return None
        payload = self._inspect_cache.get(cache_key)
        if not payload or not payload.get("ok") or payload.get("canceled"):
            return None
        pseudo = self._pseudo_source_cache.get(cache_key)
        if not pseudo:
            return None
        return pseudo, self._subvi_info_cache.get(cache_key, "")

    def _convert_dependency_closure(self, vi_path: Path, target: str) -> Dict[str, Any]:
        """Extract one authorized closure, then generate callees before callers."""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        output_dir = self.output_root / ("recursive_" + stamp)
        broker_client = BrokeredAdvisorClient(self._com_broker)
        agent = LvTransAgent(broker_client)
        work = _DesktopClosureWork(vi_path, target, output_dir, agent)
        use_case = DesktopClosureConversionUseCase(DesktopClosureConversionSteps(
            self._extract_desktop_closure, self._plan_desktop_closure,
            self._generate_desktop_closure, self._report_desktop_closure,
        ))
        return DesktopClientCall(DesktopClientPorts(
            activate=lambda: self._activate_client(broker_client),
            release=lambda: self._release_client(broker_client),
            close_owned=lambda: broker_client.close(),
        )).run(lambda: use_case.run(work))

    def _convert_vi(
        self,
        vi_path: Path,
        target: str,
        agent: LvTransAgent | None = None,
        *,
        pseudo: str | None = None,
        subvi_info: str | None = None,
        sdk: SDKLibrary | None = None,
        output_dir: Path | None = None,
        extraction_record: Path | None = None,
    ) -> Dict[str, Any]:
        normalized_target = target.strip().lower()
        if normalized_target not in {"python", "c"}:
            raise ValueError("target 必须是 python 或 c")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_") or "vi"
        output_dir = output_dir or self.output_root / bounded_path_component("{}_{}".format(
            bounded_path_component(safe_stem, 40, hash_source=str(vi_path)), stamp,
        ))
        if pseudo is None:
            failure = self._failure_ledger.lookup(ConversionTask(vi_path))
            if failure is not None:
                return {"tool": "convert_vi", "vi_path": str(vi_path), "target": normalized_target,
                        "ok": False, "degraded": False, "terminal_failure": True,
                        "errors": list(failure.errors), "error_codes": list(failure.error_codes),
                        "diagnostics": list(failure.diagnostics), "canceled": self._stopped()}
        if pseudo is None and extraction_record is None:
            revision = self._inspection_cache_key(vi_path)
            cached = self._cached_extraction(vi_path)
            if cached is not None:
                records_dir = output_dir / "extract"
                records_dir.mkdir(parents=True, exist_ok=True)
                extraction_record = self._write_extract_record(
                    records_dir, 0, vi_path,
                    {"ok": True, "vi_path": str(vi_path), "pseudo_code": cached[0], "subvi_info": cached[1]},
                    revision=revision,
                )
        # Keep pipeline freshness/record handling, but share first-attempt failures
        # with inspect/section/recursive tools instead of only looking them up.
        owns_agent = agent is None
        active_agent = agent or LvTransAgent(BrokeredAdvisorClient(self._com_broker))
        use_case = DesktopSingleConversionUseCase(DesktopSingleConversionPorts(
            extract=lambda task: self._failure_ledger.extract(
                task, self._tracked_extractor(active_agent.extract, active_agent.client)),
            create_pipeline=lambda extract: self._single_conversion_pipeline(
                active_agent, extract, output_dir, sdk),
            invalidate_signatures=lambda: self._invalidate_stale_signatures(),
            # The actual cache consumer passes a bound record to Single's existing
            # freshness check; an unbound pair must not become caller-supplied pseudo.
            cached_extraction=lambda path: self._cached_extraction(path) if pseudo is not None else None,
            activate=lambda: self._activate_client(active_agent.client),
            release=lambda: self._release_client(active_agent.client),
            close_owned=lambda: active_agent.client.close(),
            snapshot_signatures=lambda: self._snapshot_signature_mtimes(),
            save_sdk=lambda: self._save_sdk_cache(),
        ))
        completed = use_case.run(
            vi_path, pseudo=pseudo, subvi_info=subvi_info,
            emit_c=normalized_target == "c", owns_agent=owns_agent,
            extraction_record=extraction_record,
        )
        result, extraction_result = completed.value, completed.extraction_result
        if self._publication_service is not None:
            return self._publication_service.public_result(
                'convert_vi', target=normalized_target, producer_paths=(vi_path,))


        if extraction_result is not None and not extraction_result.pseudo_code:
            diagnostics = list(getattr(extraction_result, "diagnostics", []) or [])
            return {
                "tool": "convert_vi", "vi_path": str(vi_path), "target": normalized_target,
                "ok": False, "degraded": False,
                "terminal_failure": _terminal_extract_failure({"diagnostics": diagnostics}),
                "errors": list(extraction_result.errors),
                "error_codes": list(extraction_result.error_codes),
                "diagnostics": diagnostics, "output_dir": str(output_dir),
                "canceled": self._stopped(),
            }

        generated_source = ""
        if result.source_file:
            source_path = Path(result.source_file)
            if source_path.is_file():
                generated_source = _trim_text(source_path.read_text(encoding="utf-8"))

        c_sources: Dict[str, str] = {}
        for raw in result.validation.get("c_files", []) or []:
            path = Path(str(raw))
            if path.is_file():
                c_sources[str(path)] = _trim_text(path.read_text(encoding="utf-8"))

        from .artifacts import artifact_accepted, reduce_artifact

        requested = reduce_artifact(
            normalized_target, result.validation.get("artifacts", {}).get(normalized_target, {}),
        )
        result.validation.setdefault("artifacts", {})[normalized_target] = requested
        errors = list(result.errors)
        warnings = list(result.warnings)
        review_status = requested.get("code_review")
        if review_status not in ("passed", "degraded"):
            errors.append("requested {} code review not passed: {}".format(
                normalized_target, review_status or "not_verified"))
            generated_source = ""
            c_sources = {}
        elif normalized_target == "c":
            generated_source = ""
        lowering_status = str(requested.get("lowering", "UNKNOWN")).upper()
        target_status = requested["status"]
        if not artifact_accepted(target_status, "dev"):
            errors.append("requested {} artifact failed: {}".format(
                normalized_target, ", ".join(requested["reasons"]),
            ))
        # Producer errors affect this operation, not another target's proof.
        if normalized_target == "c" and target_status in {"degraded", "not_verified"}:
            warnings.append("C artifact is not fully verified; inspect its contract/lowering/compile states")
        syntax_state = requested.get("syntax", "not_run")
        return {
            "tool": "convert_vi",
            "vi_path": str(vi_path),
            "target": normalized_target,
            "requested_artifact": requested,
            "requested_target_status": target_status,
            "syntax_ok": None if syntax_state == "not_run" else syntax_state == "passed",
            "lowering_status": lowering_status,
            "ok": not errors,
            "degraded": bool(warnings or result.validation.get("degraded")
                             or target_status in {"degraded", "not_verified"}),
            "steps": list(result.steps),
            "ast_ops": result.ast_ops,
            "subvi_dependencies": list(result.subvi_deps),
            "source_file": result.source_file,
            "generated_source": generated_source,
            "c_sources": c_sources,
            "validation": result.validation,
            "errors": errors,
            "warnings": warnings,
            "output_dir": str(output_dir),
            "canceled": self._stopped(),
        }

    def _single_conversion_pipeline(self, active_agent, extract, output_dir, sdk):
        application = self._task_conversion_application()
        pipeline = SingleVIPipeline(
            output_dir=output_dir,
            sdk=sdk or self._sdk,
            agent=SimpleNamespace(client=active_agent.client, extract=extract),
            use_ai=None,            # 跟随 ai_config.json（而非强制关闭）
            use_llm_codegen=True,   # AI 启用时优先用 LLM 生成可读代码
            ai_runtime=application.model_runtime,
        )
        if isinstance(pipeline, ConversionApplicationConsumer):
            pipeline.bind_conversion_application(application.child())
        return pipeline

    def _convert_vi_paths(
        self,
        vi_paths: List[Path],
        agent: LvTransAgent,
        target: str,
        *,
        progress_tool: str = "convert_vi_batch",
        progress_stage: str = "generate",
        prepared_payloads: Optional[Dict[str, Dict[str, Any]]] = None,
        shared_sdk: SDKLibrary | None = None,
        parse_by_path: Optional[Dict[str, Any]] = None,
        record_by_path: Optional[Dict[str, str]] = None,
        restart_limit: int | None = None,
        output_dir: Path | None = None,
    ) -> tuple[List[Dict[str, Any]], int, int, int, bool]:
        """Convert through the shared broker with the same terminal-failure gate.

        Preserve diagnostics in summaries. Broken targets do not prevent healthy
        siblings; poisoned sessions prevent new COM reads. Recovery is opt-in,
        bounded, and cannot override structured terminal extraction failures.
        Return (results, succeeded, degraded, failed, labview_unstable).
        """
        results: List[Dict[str, Any]] = []
        succeeded = degraded = failed = 0
        max_restarts = (
            _batch_max_restarts()
            if restart_limit is None
            else max(0, int(restart_limit))
        )

        def attempt(vi_path):
            path_key = _path_key(vi_path)
            convert_kwargs: Dict[str, Any] = {}
            if prepared_payloads is not None:
                prepared = prepared_payloads.get(path_key, {})
                convert_kwargs.update(
                    pseudo=str(prepared.get("pseudo_code", "")),
                    subvi_info=str(prepared.get("subvi_info", "")),
                )
                if record_by_path is not None and record_by_path.get(path_key):
                    convert_kwargs["extraction_record"] = Path(record_by_path[path_key])
            if shared_sdk is not None:
                convert_kwargs["sdk"] = shared_sdk
            if output_dir is not None:
                convert_kwargs["output_dir"] = output_dir
            value = self._convert_vi(
                vi_path,
                target,
                agent=agent,
                **convert_kwargs,
            )
            validation = value.get("validation", {})
            summary = {
                "vi_path": str(vi_path),
                "ok": bool(value.get("ok")),
                "degraded": bool(value.get("degraded")),
                "ast_ops": value.get("ast_ops", 0),
                "source_file": value.get("source_file", ""),
                "c_sources": value.get("c_sources", {}),
                "validation": validation,
                "steps": value.get("steps", []),
                "output_dir": value.get("output_dir", ""),
                "target": target,
                "requested_artifact": value.get("requested_artifact", {}),
                "requested_target_status": value.get("requested_target_status", "not_verified"),
                "syntax_ok": value.get("syntax_ok", validation.get("syntax_ok") if target == "python" else None),
                "result_ok": validation.get("result_ok") if target == "python" else None,
                "lowering_status": value.get("lowering_status", validation.get("lowering_status") if target == "python" else "NOT_VERIFIED"),
                "errors": list(value.get("errors", [])),
                "error_codes": list(value.get("error_codes", [])),
                "diagnostics": list(value.get("diagnostics", [])),
                "terminal_failure": _terminal_extract_failure(value),
                "warnings": list(value.get("warnings", [])),
            }
            if record_by_path is not None:
                summary["record_file"] = record_by_path.get(path_key, "")
            parsed = (
                parse_by_path.get(path_key)
                if parse_by_path is not None
                else None
            )
            if parsed is not None:
                summary.update(
                    parse_status=parsed.status.value,
                    ir_hash=parsed.ir_hash,
                    ir_file=(
                        parsed.ir_artifact.path
                        if parsed.ir_artifact
                        else ""
                    ),
                )
            return summary

        def failure(vi_path, exc):
            summary = {
                "vi_path": str(vi_path),
                "ok": False,
                "degraded": False,
                "errors": ["{}: {}".format(type(exc).__name__, exc)],
            }
            return summary

        def settle(index, vi_path, summary):
            nonlocal succeeded, degraded, failed
            transient = (not summary.get("ok")) and _labview_instability_in_result(summary)
            if summary.get("ok"):
                succeeded += 1
                if summary.get("degraded"):
                    degraded += 1
            else:
                failed += 1
            summary["transient"] = transient
            results.append(summary)

        def skip(vi_path):
            nonlocal failed
            results.append(
                {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "errors": [
                        "skipped: LabVIEW 会话不稳定（前序 VI COM 超时/阻塞），本次不能继续读取"
                    ],
                    "error_codes": ["SKIPPED_LABVIEW_UNSTABLE"],
                    "diagnostics": _session_skipped_diagnostics(vi_path),
                    "terminal_failure": True,
                    "transient": True,
                    "skipped_due_to_labview_instability": True,
                }
            )
            failed += 1

        state = DesktopPathRun(DesktopPathPorts(
            stopped=lambda: self._stopped(),
            progress=lambda current, total, path: self._progress(progress_tool, current, total, path, stage=progress_stage),
            attempt=attempt,
            failure=failure,
            unstable=lambda value: _labview_instability_in_result(value),
            terminal=lambda value: _terminal_extract_failure(value),
            restart=lambda reason: self._restart_shared_agent(agent, reason),
            restart_reason=lambda value: "batch convert instability: {}".format(
                ",".join(value.get("error_codes", [])) or "COM_TIMEOUT"),
            settle=settle,
            skip=skip,
        )).run(vi_paths, max_restarts=max_restarts)
        return results, succeeded, degraded, failed, state.unstable

    def _preextract_conversion_paths(
        self,
        vi_paths: List[Path],
        *,
        records_dir: Path,
        progress_tool: str,
    ) -> tuple[
        List[Dict[str, Any]],
        Dict[str, Dict[str, Any]],
        Dict[str, str],
        bool,
        int,
    ]:
        """Extract every folder VI before parsing or publishing generated code."""
        summaries: List[Dict[str, Any]] = []
        payload_by_path: Dict[str, Dict[str, Any]] = {}
        record_by_path: Dict[str, str] = {}
        max_restarts = _batch_max_restarts()
        broker_agent = LvTransAgent(BrokeredAdvisorClient(self._com_broker))
        revisions = {}

        def attempt(vi_path):
            revision = self._inspection_cache_key(vi_path)
            revisions[_path_key(vi_path)] = revision
            payload = self._extract_vi_payload(
                vi_path,
                trim_source=False,
            )
            if payload.get("ok"):
                self._require_inspection_revision(vi_path, revision)
            return payload

        def failure(vi_path, exc):
            payload = {
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": False,
                "degraded": False,
                "subvi_info": "",
                "pseudo_code": "",
                "errors": ["{}: {}".format(type(exc).__name__, exc)],
                "error_codes": [],
            }
            return payload

        def settle(index, vi_path, payload):
            if payload.get("ok"):
                revision = revisions[_path_key(vi_path)]
                self._require_inspection_revision(vi_path, revision)
                payload = dict(payload)
                payload.update(make_extraction_record(
                    vi_path, str(payload.get("pseudo_code") or ""), str(payload.get("subvi_info") or ""),
                    source_identity=self._source_identity_for_revision(revision),
                ))
            safe_stem = (
                re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_")
                or "vi"
            )
            record_path = records_dir / "{:05d}_{}.json".format(
                index + 1,
                safe_stem,
            )
            self._write_output_text(record_path,
                json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            path_key = _path_key(vi_path)
            payload_by_path[path_key] = payload
            record_by_path[path_key] = str(record_path)
            summaries.append(
                {
                    "vi_path": str(vi_path),
                    "ok": bool(payload.get("ok")),
                    "degraded": bool(payload.get("degraded")),
                    "pseudo_chars": len(str(payload.get("pseudo_code", ""))),
                    "subvi_info_chars": len(str(payload.get("subvi_info", ""))),
                    "pseudo_preview": _trim_text(
                        str(payload.get("pseudo_code", "")),
                        limit=_BATCH_PSEUDO_PREVIEW_CHARS,
                    ),
                    "errors": list(payload.get("errors", [])),
                    "error_codes": list(payload.get("error_codes", [])),
                    "diagnostics": list(payload.get("diagnostics", [])),
                    "terminal_failure": _terminal_extract_failure(payload),
                    "transient": (
                        not payload.get("ok")
                        and _labview_instability_in_result(payload)
                    ),
                    "record_file": str(record_path),
                }
            )

        def skip(vi_path):
            summaries.append(
                {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "pseudo_chars": 0,
                    "subvi_info_chars": 0,
                    "pseudo_preview": "",
                    "errors": [
                        "skipped: LabVIEW 会话不稳定（前序 VI COM 超时/阻塞），本次不能继续读取"
                    ],
                    "error_codes": ["SKIPPED_LABVIEW_UNSTABLE"],
                    "diagnostics": _session_skipped_diagnostics(vi_path),
                    "terminal_failure": True,
                    "transient": True,
                    "record_file": "",
                    "skipped_due_to_labview_instability": True,
                }
            )

        state = DesktopPathRun(DesktopPathPorts(
            stopped=lambda: self._stopped(),
            progress=lambda current, total, path: self._progress(progress_tool, current, total, path, stage="extract"),
            attempt=attempt,
            failure=failure,
            unstable=lambda value: _labview_instability_in_result(value),
            terminal=lambda value: _terminal_extract_failure(value),
            restart=lambda reason: self._restart_shared_agent(broker_agent, reason),
            restart_reason=lambda value: "folder preextract instability: {}".format(
                ",".join(value.get("error_codes", [])) or "COM_TIMEOUT"),
            settle=settle,
            skip=skip,
        )).run(vi_paths, max_restarts=max_restarts)
        return summaries, payload_by_path, record_by_path, state.unstable, state.restarts_used

    def _convert_vi_folder(
        self,
        folder: Path,
        target: str,
        recursive: bool,
    ) -> Dict[str, Any]:
        normalized_target = target.strip().lower()
        if normalized_target not in {"python", "c"}:
            raise ValueError("target 必须是 python 或 c")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir = self.output_root / bounded_path_component("folder_conversion_{}_{}".format(
            re.sub(r"[^A-Za-z0-9_-]+", "_", folder.name).strip("_") or "vi",
            stamp,
        ))
        records_dir = batch_dir / "extract"
        records_dir.mkdir(parents=True, exist_ok=True)
        vi_paths = self._folder_vi_paths(folder, recursive)
        work = _DesktopFolderWork(folder, normalized_target, recursive, stamp, batch_dir, records_dir, vi_paths)
        return DesktopFolderConversionUseCase(DesktopFolderConversionSteps(
            self._extract_desktop_folder, self._parse_desktop_folder, self._plan_desktop_folder,
            self._generate_desktop_folder, self._report_desktop_folder,
        )).run(work)

    def _convert_vi_batch(
        self,
        vi_path_values: List[str],
        target: str,
    ) -> Dict[str, Any]:
        """对用户给出的多个 VI 路径做一次服务端批量转换（语义同 _inspect_vi_batch）。"""

        normalized_target = target.strip().lower()
        if normalized_target not in {"python", "c"}:
            raise ValueError("target 必须是 python 或 c")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir = self.output_root / "batch_conversion_{}".format(stamp)
        batch_dir.mkdir(parents=True, exist_ok=True)
        valid_paths, pre_failed = self._validate_batch_paths(vi_path_values)
        work = _DesktopBatchWork(normalized_target, stamp, batch_dir, valid_paths, pre_failed, vi_path_values)
        return DesktopBatchConversionUseCase(DesktopBatchConversionSteps(
            self._generate_desktop_batch, self._report_desktop_batch,
        )).run(work)


_OUTLINE_CONTROL_RE = re.compile(
    r"^(?P<var>ctl_\w+)\s*=\s*panel\.add(?P<api>\w+)\(.*?"
    r"is_indicator\s*=\s*(?P<ind>True|False).*?label\s*=\s*\"(?P<label>[^\"]*)\"",
)
# ctl_HW_AO_Mapping=ctl_Mapping_Info.panel.addCluster(...): a nested *container*.
# Seeking here is what answers "what fields does this cluster have", so it ranks
# with the top-level controls, not with the leaf fields that follow it.
_OUTLINE_NESTED_RE = re.compile(
    r"^(?P<var>ctl_\w+)\s*=\s*(?P<parent>ctl_\w+)\.panel\.add(?P<api>\w+)\(.*?"
    r"label\s*=\s*\"(?P<label>[^\"]*)\"",
)
_OUTLINE_FIELD_RE = re.compile(
    r"^_\s*=\s*(?P<parent>ctl_\w+)\.panel\.add\w+\(.*?label\s*=\s*\"(?P<label>[^\"]*)\"",
)
_OUTLINE_SUBVI_RE = re.compile(
    r"vibridge\.(?P<kind>polymorphicSubVI|subvi)\(\s*(?:BASE_PATH\s*\+\s*)?r?[\"']"
    r"(?P<path>[^\"']+)[\"']",
    re.I,
)
_OUTLINE_STRUCT_RE = re.compile(r"add(?P<kind>CaseStructure|ForLoop|WhileLoop)\(")
_MAX_OUTLINE_ENTRIES = 80


def build_pseudocode_outline(pseudo_code: str) -> List[Dict[str, Any]]:
    """Character offsets of the landmarks worth jumping to.

    Paging blindly from 0 wastes rounds and re-reads the same prefix.  With an
    index the model seeks straight to the cluster or branch it was asked about,
    which is usually one bounded read instead of a full scan.

    Entries are ``{"o": offset, "k": kind, "n": name}`` — short keys because this
    ships inside every inspect_vi result.
    """

    entries: List[Dict[str, Any]] = []
    offset = 0
    for line in (pseudo_code or "").splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            entry = _outline_entry(stripped)
            if entry is not None:
                entry["o"] = offset
                entries.append(entry)
        offset += len(line)

    if len(entries) <= _MAX_OUTLINE_ENTRIES:
        return entries
    # Over budget: leaf fields are the most numerous and the least useful to seek
    # to, because jumping to their containing cluster lands just above them.
    # Containers and call sites are kept whole so nothing becomes unreachable.
    ranked = [item for item in entries if item["k"] != "field"]
    room = _MAX_OUTLINE_ENTRIES - len(ranked)
    if room > 0:
        fields = [item for item in entries if item["k"] == "field"]
        # Even sampling, so kept fields span the whole file rather than its head.
        stride = max(1, len(fields) // room)
        ranked.extend(fields[::stride][:room])
        ranked.sort(key=lambda item: item["o"])
    return ranked[:_MAX_OUTLINE_ENTRIES]


def _outline_entry(line: str) -> Dict[str, Any] | None:
    match = _OUTLINE_CONTROL_RE.match(line)
    if match:
        return {
            "k": "indicator" if match.group("ind") == "True" else "control",
            "n": match.group("label") or match.group("var"),
        }
    match = _OUTLINE_NESTED_RE.match(line)
    if match:
        return {"k": "cluster", "n": match.group("label") or match.group("var")}
    match = _OUTLINE_FIELD_RE.match(line)
    if match:
        return {"k": "field", "n": match.group("label")}
    match = _OUTLINE_SUBVI_RE.search(line)
    if match:
        return {
            "k": "poly_subvi" if match.group("kind").lower() != "subvi" else "subvi",
            "n": Path(match.group("path")).name,
        }
    match = _OUTLINE_STRUCT_RE.search(line)
    if match:
        return {"k": match.group("kind").lower(), "n": ""}
    return None
