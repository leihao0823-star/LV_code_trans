"""D5 生产接线：把既有桌面链适配进 workbench 的 DI 面（设计 §3 规则 4/§6.4）。

- 模型客户端：CompatibleChatClient + workbench chat 设置（非机密字段进
  DB，API key 只经 DPAPI 存本机数据目录，值不进 DB/诊断/日志）；
- 工具 registry：DesktopToolRegistry 子类，attach_context 下发会话
  授权策略并把审批桥接到 approval 服务（只迁职责不删门禁）；
- 取消钩子：绑定 COM broker 的精确 cancel_event（普通取消绝不强停）；
- secret store：settings 服务要求的 load/save/clear 适配器。

本模块不 import fastapi/uvicorn——workbench 核心包在未安装 fastapi 的
环境仍可导入；HTTP 与 Windows native picker 由 launcher 负责。
"""

from __future__ import annotations

import os
import json
import hashlib
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..agent.intent import extract_vi_folder_paths, extract_vi_paths
from ..desktop.action_policy import DesktopActionPolicy
from ..desktop_client import (
    CompatibleChatClient,
    ModelSettings,
)
from ..desktop_secrets import protect_secret, unprotect_secret
from ..desktop_tools import DesktopToolRegistry, VI_PERMISSION_ASK, _path_key
from .execution import CancelHooks, ToolExecutionContext
from .authorization import PathValidator
from .errors import WorkbenchError, WorkbenchErrorCode
from .model_settings import canonical_fields
from .tool_results import adapt_tool_result
from ..llm.defaults import MODEL_EXECUTION_FIELDS
from ..contracts.model import FrozenModelProfile, credential_identity
from ..agent.config import _CapturedRunConfig
from ..composition.agent import compose_agent

class DpapiSecretStore:
    """chat scope 凭据的 DPAPI 适配器；blob 只存工作台数据目录。

    测试注入临时目录；生产由 launcher 传入 %APPDATA% 下的数据目录。
    解密失败按“无凭据”处理（blob 损坏不阻塞启动），但绝不返回明文猜测。
    """

    def __init__(self, base_dir: Path) -> None:
        self._base = Path(base_dir)
        self._lock = threading.RLock()
        self._legacy_identity = None

    def _path(self, identity: str) -> Path:
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return self._base / "workbench-chat-{}.bin".format(digest)

    def migrate_legacy(self, identity: str) -> None:
        """Retain the original blob; persist its original binding before importing.

        Pending markers survive failures/restarts, so a later provider switch can
        never rebind the old credential. Completed markers prevent resurrection.
        """
        with self._lock:
            marker = self._base / "workbench-chat-secret-migration.json"
            legacy = self._base / "workbench-chat-secret.bin"
            if self._legacy_identity is None:
                self._legacy_identity = identity
            try:
                if marker.exists():
                    state = json.loads(marker.read_text(encoding="utf-8"))
                    if state["status"] == "complete":
                        return
                    bound = state["identity"]
                else:
                    if not legacy.exists():
                        return
                    bound = self._legacy_identity
                    self._write_marker(marker, {"identity": bound, "status": "pending"})
                # Never overwrite an existing scoped credential, including a
                # deliberately cleared/corrupt entry. The original remains intact.
                if not self._path(bound).exists():
                    value = unprotect_secret(legacy.read_text(encoding="utf-8"))
                    if not value:
                        return
                    self.save(bound, value)
                self._write_marker(marker, {"identity": bound, "status": "complete"})
            except Exception:
                # Failed migration is retried against the same pending identity.
                return

    def ensure_legacy_binding(self, identity: str) -> None:
        self.migrate_legacy(identity)
        if not (self._base / "workbench-chat-secret.bin").exists():
            return
        try:
            marker = self._base / "workbench-chat-secret-migration.json"
            state = json.loads(marker.read_text(encoding="utf-8"))
            if state["status"] not in ("pending", "complete") or not isinstance(state["identity"], str):
                raise ValueError("invalid migration marker")
        except Exception:
            from .errors import WorkbenchError, WorkbenchErrorCode
            raise WorkbenchError(WorkbenchErrorCode.internal,
                                 "无法保存旧凭据的服务绑定，请重试设置更新") from None

    @staticmethod
    def _write_marker(path: Path, state: Dict[str, str]) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        os.replace(str(temporary), str(path))

    def load(self, scope: str) -> Optional[str]:
        path = self._path(scope)
        try:
            encoded = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        try:
            # protect/unprotect 以 base64 文本往返（desktop_secrets 契约）。
            return unprotect_secret(encoded) or None
        except Exception:
            return None

    def save(self, scope: str, value: str) -> None:
        self._base.mkdir(parents=True, exist_ok=True)
        encoded = protect_secret(str(value))
        path = self._path(scope)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(encoded, encoding="utf-8")
        os.replace(str(temporary), str(path))

    def clear(self, scope: str) -> None:
        # A tombstone preserves files and prevents legacy re-import after clear.
        self.save(scope, "")


def build_model_settings(
    chat_fields: Dict[str, Any], api_key: str
) -> ModelSettings:
    """workbench chat 设置 → ModelSettings；不读旧 settings.json。"""

    fields = canonical_fields(chat_fields)
    settings = ModelSettings()
    settings.provider = fields["provider"]
    settings.base_url = fields["base_url"]
    settings.model = fields["model"]
    settings.api_protocol = fields["protocol"]
    settings.reasoning_effort = fields["reasoning_effort"]
    settings.thinking_enabled = fields["thinking_enabled"]
    settings.api_key = str(api_key or "")
    for field in MODEL_EXECUTION_FIELDS:
        if field in chat_fields:
            setattr(settings, field, chat_fields[field])
    return settings


class WorkbenchToolRegistry(DesktopToolRegistry):
    """按 run 构造的 registry：attach_context 时下发策略并桥接审批。"""

    def __init__(
        self,
        *,
        com_broker: Any,
        conversations: Any,
        output_root: Optional[Path] = None,
        publication_service=None,
        storage=None,
    ) -> None:
        self._wb_conversations = conversations
        self._wb_execution: Optional[ToolExecutionContext] = None
        self._wb_output_root = ""
        self._storage = storage
        self._storage_workspace = None
        self._storage_history_leases = {}
        self._storage_finished = False
        self._storage_retained = False
        self._storage_output_lock = threading.RLock()
        self._attached_folders = ()
        self._message_vi_paths = set()
        if storage is not None and publication_service is not None:
            raise ValueError("Publication storage requires its own authority-bound lifecycle")
        super().__init__(
            com_broker=com_broker,
            output_root=output_root,
            approval_callback=self._bridge_approval,
            publication_service=publication_service,
        )
        self._legacy_output_root = self.output_root

    def attach_context(self, execution: ToolExecutionContext) -> None:
        """引擎在 submit 内调用：策略随 run 冻结（§3 规则 3）。"""

        self._wb_execution = execution
        # Freeze the backend-owned policy root, never a result/argument path.
        self._wb_output_root = str(self.output_root.resolve())
        configuration = execution.run_configuration
        if configuration is None:
            from .errors import WorkbenchError, WorkbenchErrorCode
            raise WorkbenchError(WorkbenchErrorCode.internal, "运行配置快照缺失")
        self.set_permission_mode(configuration.vi_permission_mode)
        self.set_user_approved_paths(list(configuration.approved_paths),
                                     list(configuration.approved_folders))
        self.action_policy = DesktopActionPolicy(configuration.agent_mode)
        # 转换目标文件夹授权经 apply_grants_to_policy 已并入会话 approved
        # folders；语言目标（python/c）与旧链一致由消息文本推断。

    def runtime_output_root(self) -> Path:
        with self._storage_output_lock:
            if self._storage is not None:
                if self._storage_finished or self._wb_execution is None:
                    raise OSError("Request output scope is not active")
                if self._storage_workspace is None:
                    self._storage_workspace = self._storage.begin(self._wb_execution.context.request_id)
                    self.output_root = self._storage_workspace.path
                    self._sdk_cache_dir = self.output_root / "sdk_cache"
                    self._wb_output_root = str(self.output_root)
                if self.output_root != self._storage_workspace.path:
                    raise OSError("Request output root changed")
            return self.output_root

    def authorize_from_messages(self, messages):
        messages = list(messages)
        current = next((row.get("content") for row in reversed(messages) if row.get("role") == "user"), "")
        body, _, attachments = (current if isinstance(current, str) else "").partition("\n\n本轮选择的附件（路径数据）：")
        self._message_vi_paths = {_path_key(Path(raw)) for raw in extract_vi_paths(body)}
        self._attached_folders = tuple(Path(raw).resolve() for raw in extract_vi_folder_paths(attachments)
                                       if _path_key(Path(raw)) in self._approved_vi_folders)
        return super().authorize_from_messages(messages)

    def _request_path_access(self, raw: object, *, kind: str, target_vi=None, referring_vi=None) -> Path:
        validator = PathValidator()
        check = validator.check(str(raw or "").strip(), kind=kind)
        if not check.ok:
            raise FileNotFoundError("目标路径不存在或类型不匹配")
        path = Path(check.canonical)
        if kind == "file" and path.suffix.lower() != ".vi":
            raise ValueError("桌面工具只接受 .vi 文件")
        execution = self._wb_execution
        approver = getattr(execution, "request_approval", None)
        key = "vi_path" if kind == "file" else "folder_path"
        tool = "inspect_vi" if kind == "file" else "inspect_vi_folder"
        summary = {key: check.canonical, "access": "read", "scope": "本轮运行"}
        if target_vi is not None:
            target_check = validator.check(str(target_vi), kind="file")
            if not target_check.ok or Path(target_check.canonical).suffix.lower() != ".vi":
                raise FileNotFoundError("目标 VI 不存在或类型不匹配")
            target_path = Path(target_check.canonical)
            if target_path != path and (kind == "file" or path not in target_path.parents):
                raise PermissionError("申请范围与目标 VI 不匹配，请重新选择")
            if self.permission_mode != VI_PERMISSION_ASK:
                if execution is None or execution.is_cancelled():
                    raise PermissionError("请求已取消")
                if self._grant_agent_initiated(target_path):
                    return target_path
            if referring_vi is not None:
                summary.update({"提示": "解析主 VI 的调用接口需要读取范围外的依赖。是否允许本轮只读访问以下范围？",
                                "主 VI": str(referring_vi), "所需依赖": target_check.canonical,
                                "申请范围": check.canonical})
            else:
                summary.update({"提示": "正文指定的 VI 位于所选文件夹之外。是否允许本轮只读访问以下范围？",
                                "所选文件夹": "\n".join(map(str, self._attached_folders)),
                                "目标 VI": target_check.canonical, "申请范围": check.canonical})
        if (not callable(approver) or execution.is_cancelled()
                or not approver("path", tool, summary)):
            raise PermissionError("用户未批准目标路径访问：{}".format(path))
        current = validator.check(str(raw or "").strip(), kind=kind)
        if execution.is_cancelled() or not current.ok or current.fingerprint != check.fingerprint:
            raise PermissionError("审批后目标路径已变化或请求已取消")
        if target_vi is not None:
            verified = validator.check(str(target_vi), kind="file")
            if not verified.ok or verified.fingerprint != target_check.fingerprint:
                raise PermissionError("审批期间目标 VI 已变化")
        if kind == "file":
            self._allowed_vi_paths.add(_path_key(path))
            self._approved_vi_paths.add(_path_key(path))
            if str(path) not in self._authorized_vi_path_values:
                self._authorized_vi_path_values.append(str(path))
        else:
            self._allowed_vi_folders.add(_path_key(path))
            self._approved_vi_folders.add(_path_key(path))
            if str(path) not in self._authorized_vi_folder_values:
                self._authorized_vi_folder_values.append(str(path))
        return path

    def _validated_vi_path(self, raw: object) -> Path:
        path = Path(str(raw)).resolve()
        key = _path_key(path)
        if (self._attached_folders and key in self._message_vi_paths and
                key not in self._approved_vi_paths and not self._approved_folder_contains(path)):
            # Offer the matching project directory for a relocated project, otherwise the VI's directory.
            folder = path.parent
            for parent in path.parents:
                if parent.name and any(selected.name.casefold() == parent.name.casefold() and
                                       (selected / path.relative_to(parent)).is_file()
                                       for selected in self._attached_folders):
                    folder = parent
                    break
            if folder == folder.parent:
                return self._request_path_access(raw, kind="file", target_vi=raw)
            self._request_path_access(folder, kind="folder", target_vi=raw)
        try:
            return super()._validated_vi_path(raw)
        except PermissionError:
            return self._request_path_access(raw, kind="file")

    def _validated_vi_folder(self, raw: object) -> Path:
        try:
            return super()._validated_vi_folder(raw)
        except PermissionError:
            return self._request_path_access(raw, kind="folder")

    def _load_sdk_cache(self) -> None:
        if self._storage is not None:
            destination = self._sdk_cache_dir
            with self._storage.borrow_latest("sdk_cache/subvi_signatures.json") as cached:
                if cached is not None:
                    try:
                        self._sdk_cache_dir = cached.parent
                        super()._load_sdk_cache()
                    finally:
                        self._sdk_cache_dir = destination
                    return
        super()._load_sdk_cache()

    def _save_sdk_cache(self) -> None:
        try:
            self.runtime_output_root()
            super()._save_sdk_cache()
        except OSError:
            return  # Preserve the existing best-effort signature-cache contract.
        except WorkbenchError as error:
            if error.code is not WorkbenchErrorCode.storage_quota:
                raise

    def _execute_authorized(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        # Tool and subtask producers resolve the same single request-owned root.
        self.runtime_output_root()
        if self._storage_workspace is not None:
            self._storage_workspace.checkpoint()
        result = super()._execute_authorized(name, arguments)
        if self._storage_workspace is not None:
            self._storage_workspace.checkpoint()
        execution = self._wb_execution
        if execution is not None and callable(execution.publish_tool_result):
            if self._publication_service is not None:
                from ..agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME
                from .tool_results import TrustedToolResult, normalize_tool_status
                definition = TOOL_DEFINITIONS_BY_NAME.get(name)
                status = (self._publication_service.take_tool_status(name)
                          if definition is not None and definition.artifact_role == 'convert'
                          else normalize_tool_status(name, result))
                if definition is not None and definition.artifact_role == 'convert' and status != 'succeeded':
                    result = dict(result, ok=False, generated_source='', c_sources={},
                                  errors=['delivery_blocked'], delivery=self._publication_service.report())
                execution.publish_tool_result(TrustedToolResult(
                    name, self._wb_output_root, status, ()))
            else:
                execution.publish_tool_result(adapt_tool_result(
                    name, result, output_root=self._wb_output_root,
                    target=self._allowed_conversion_target or "",
                ))
        return result

    def _write_output_text(self, path: Path, text: str, *, encoding: str = "utf-8") -> int:
        if self._storage is not None:
            if self._storage_workspace is None or self._storage.unit_for_path(path) != self._storage_workspace.unit_id:
                raise OSError("当前输出路径不属于本轮受管目录")
            return self._storage_workspace.write_text(path, text, encoding=encoding)
        return super()._write_output_text(path, text, encoding=encoding)

    def retain_registered_artifact(self, record: Any) -> None:
        # Only the engine's successful registration receipt can turn generated
        # source into a retained deliverable. A declared missing file cannot.
        if (self._storage_workspace is not None and record.kind == "code"
                and record.request_id == self._wb_execution.context.request_id
                and record.manifest.get("storage_unit") == self._storage_workspace.unit_id):
            self._storage_retained = True

    def _analysis_history_path(self, path: Path) -> Path:
        return self._storage.resolve_history_path(path) if self._storage is not None else path

    def _contains_analysis_path(self, path: Path) -> bool:
        if super()._contains_analysis_path(path):
            return True
        if self._storage is None:
            return False
        unit_id = self._storage.unit_for_path(path)
        if unit_id is None:
            # The legacy shared root remains readable; it is never GC enrolled.
            try:
                path.resolve().relative_to(self._legacy_output_root)
                return True
            except ValueError:
                return False
        if unit_id not in self._storage_history_leases:
            lease = self._storage.lease(unit_id)
            try:
                lease.__enter__()
            except (WorkbenchError, OSError):
                return False
            self._storage_history_leases[unit_id] = lease
        return True

    def finish_storage(self) -> None:
        with self._storage_output_lock:
            if self._storage_finished:
                return
            self._storage_finished = True
        def released() -> bool:
            observation = self.owner_resources().observation()
            return observation.active == 0 and observation.pending == 0 and observation.unsupported == 0
        def release_history() -> None:
            for lease in self._storage_history_leases.values():
                lease.__exit__(None, None, None)
            self._storage_history_leases.clear()
        if self._storage_workspace is not None:
            self._storage.finish(self._storage_workspace.unit_id,
                retained=self._storage_retained, released=released, on_released=release_history)
        else:
            release_history()

    def record_analysis_status(self, vi_path: Path, status: str) -> None:
        if self._storage is not None:
            raw = self._logic_tree_file_by_path.get(_path_key(vi_path))
            if raw and (self._storage_workspace is None or self._storage.unit_for_path(Path(raw)) != self._storage_workspace.unit_id):
                # Historical material is immutable. This turn's model status is
                # still recorded in its run/events, not written over an old proof.
                return
        super().record_analysis_status(vi_path, status)

    def _bridge_approval(self, request: Any) -> bool:
        execution = self._wb_execution
        approver = (
            getattr(execution, "request_approval", None)
            if execution is not None
            else None
        )
        if not callable(approver):
            # 引擎尚未注入审批入口（不应发生）：按未批准拒绝，不放行。
            request.resolve(False)
            return False
        summary: Dict[str, Any] = {
            "tool_name": str(request.tool_name),
            "output_root": str(request.output_root),
        }
        arguments = (
            request.arguments if isinstance(request.arguments, dict) else {}
        )
        for key in ("vi_path", "vi_paths", "folder_path", "target"):
            if key in arguments:
                summary[key] = arguments[key]
        approved = bool(approver("action", str(request.tool_name), summary))
        request.resolve(approved)
        return approved


def make_registry_factory(
    *,
    com_broker: Any,
    conversations_reader: Callable[[], Any],
    output_root: Path,
    storage=None,
    select_library=None,
) -> Callable[[], WorkbenchToolRegistry]:
    """registry 工厂；conversations_reader 延迟取用（service 装配晚于工厂）。"""

    def factory() -> WorkbenchToolRegistry:
        from ..composition.saved_graph import create_provider
        from ..saved_graph.saved_graph_workbench import SavedGraphWorkbenchRegistry
        return SavedGraphWorkbenchRegistry(
            provider_factory=lambda workspace: create_provider(workspace),
            conversations=conversations_reader(), storage=storage, select_library=select_library,
            resume=True, persistent_sdk=True, parse_workers=4, convert_workers=4, persistent_cache=True)

    return factory


def make_publication_factory(
    *,
    runtime_store: Any,
    bindings_factory: Callable[[ToolExecutionContext], tuple],
    root_directory: Path,
    com_broker: Any,
    conversations_reader: Callable[[], Any],
) -> Callable[[ToolExecutionContext], tuple]:
    """Explicit composition for an already owned runtime and trusted plan factory.

    No provider is enrolled and no database is created/opened here. The launcher
    does not select this factory. Failed request roots remain diagnostic evidence;
    closing a failed publication never enables the legacy delivery path.
    """
    from ..application.context import ExecutionContext
    from ..delivery.authority import EvidenceAuthority
    from ..delivery.bundle_store import BundleCapturePlan
    from ..delivery.publication import PublicationService
    from ..delivery.runtime_store import RuntimeAuthorityStore

    if (type(runtime_store) is not RuntimeAuthorityStore
            or not callable(bindings_factory) or not callable(conversations_reader)):
        raise TypeError("Owned runtime and explicit trusted factories required")
    root = Path(root_directory)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("Publication parent must be an existing canonical directory")
    root_identity = PublicationService._directory_identity(root)
    lock = threading.RLock()

    def factory(execution: ToolExecutionContext) -> tuple:
        with lock:
            context = execution.execution_context
            if (type(context) is not ExecutionContext or context.scope is not context.ledger.root
                    or execution.context.request_id != context.ledger.request_id):
                raise ValueError("Publication requires the actual accepted request root")
            with context.ledger._lock:
                context.scope.epoch()
                if (execution.is_cancelled() or context.ledger._publication is not None
                        or any(context.ledger._counts.values()) or any(context.ledger._reserved.values())):
                    raise ValueError("Publication must bind once before request work")
            if PublicationService._directory_identity(root) != root_identity:
                raise ValueError("Publication parent changed")
            bindings = bindings_factory(execution)
            if (type(bindings) is not tuple or not bindings
                    or any(type(row) is not tuple or len(row) != 2
                           or type(row[0]) is not EvidenceAuthority
                           or row[0]._context is not context
                           or type(row[1]) is not BundleCapturePlan for row in bindings)):
                raise TypeError("Trusted plans must bind this request context")
            for authority, plan in bindings:
                runtime_store._authority(authority)
            conversations = conversations_reader()
            if PublicationService._directory_identity(root) != root_identity or execution.is_cancelled():
                raise ValueError("Publication parent or request changed")
            service = PublicationService(runtime_store, bindings, root / uuid.uuid4().hex)
            try:
                registry = WorkbenchToolRegistry(com_broker=com_broker,
                    conversations=conversations, output_root=service.staging,
                    publication_service=service)
                return service, registry
            except BaseException as error:
                try:
                    service.close()
                except BaseException as cleanup_error:
                    raise error from cleanup_error
                raise

    return factory


def make_client_factory(
    *,
    settings_reader: Callable[[], Any],
    secret_store: Any,
) -> Callable[[Any], CompatibleChatClient]:
    """Only consume the accepted snapshot; never re-read a worker's settings."""

    def factory(configuration) -> CompatibleChatClient:
        if isinstance(configuration, _CapturedRunConfig):
            profile = configuration.model_profile
            key = configuration.credential_lease.reveal(
                domain="chat", provider=profile.provider,
                service_identity=credential_identity(profile.provider, profile.base_url),
            )
            settings = ModelSettings(**profile.to_dict(), api_key=key)
        else:
            # Public EffectiveRunConfig and historical shaped callers preserve
            # their original canonical defaults, aliases and execution errors.
            settings = build_model_settings(dict(configuration.chat_fields), configuration.api_key)
        return compose_agent(configuration, None, None, None, settings=settings,
                             runtime_factory=CompatibleChatClient)

    return factory


def make_hooks_factory(com_broker: Any) -> Callable[[Any], CancelHooks]:
    """取消钩子：绑定 run 级 stop_event 的精确 broker 取消（§4.5）。"""

    def hooks_factory(stop_event: Any) -> CancelHooks:
        return CancelHooks(
            request=lambda: (bool(com_broker.request_cancel(stop_event)) if com_broker is not None
                             else bool(stop_event.is_set())),
            # No COM-to-PID mapping: a challenge cannot authorize image-wide kill.
            force=None,
        )

    return hooks_factory
