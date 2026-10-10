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
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..desktop.action_policy import DesktopActionPolicy
from ..desktop_client import (
    CompatibleChatClient,
    ModelSettings,
)
from ..desktop_secrets import protect_secret, unprotect_secret
from ..desktop_tools import DesktopToolRegistry
from .execution import CancelHooks, ToolExecutionContext
from .model_settings import canonical_fields
from .tool_results import adapt_tool_result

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


# Execution-only values: these are captured once but never exposed as settings
# DTO fields or persisted wholesale in the run summary.
MODEL_EXECUTION_FIELDS = (
    "timeout_seconds", "max_retries", "temperature", "max_output_tokens",
    "max_output_chars", "max_input_chars", "show_thinking", "system_prompt",
)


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
    ) -> None:
        self._wb_conversations = conversations
        self._wb_execution: Optional[ToolExecutionContext] = None
        self._wb_output_root = ""
        super().__init__(
            com_broker=com_broker,
            output_root=output_root,
            approval_callback=self._bridge_approval,
        )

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

    def _execute_authorized(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        # Public execute and Runtime both dispatch through the sole authorized
        # adapter, retaining resource/approval/COM gates without recursive dispatch.
        result = super()._execute_authorized(name, arguments)
        execution = self._wb_execution
        if execution is not None and callable(execution.publish_tool_result):
            execution.publish_tool_result(adapt_tool_result(
                name, result, output_root=self._wb_output_root,
                target=self._allowed_conversion_target or "",
            ))
        return result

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
) -> Callable[[], WorkbenchToolRegistry]:
    """registry 工厂；conversations_reader 延迟取用（service 装配晚于工厂）。"""

    def factory() -> WorkbenchToolRegistry:
        return WorkbenchToolRegistry(
            com_broker=com_broker,
            conversations=conversations_reader(),
        )

    return factory


def make_client_factory(
    *,
    settings_reader: Callable[[], Any],
    secret_store: Any,
) -> Callable[[Any], CompatibleChatClient]:
    """Only consume the accepted snapshot; never re-read a worker's settings."""

    def factory(configuration) -> CompatibleChatClient:
        return CompatibleChatClient(
            build_model_settings(dict(configuration.chat_fields), configuration.api_key),
            run_configuration=configuration,
        )

    return factory


def make_hooks_factory(com_broker: Any) -> Callable[[Any], CancelHooks]:
    """取消钩子：绑定 run 级 stop_event 的精确 broker 取消（§4.5）。"""

    def hooks_factory(stop_event: Any) -> CancelHooks:
        return CancelHooks(
            request=lambda: bool(com_broker.request_cancel(stop_event)),
            # No COM-to-PID mapping: a challenge cannot authorize image-wide kill.
            force=None,
        )

    return hooks_factory
