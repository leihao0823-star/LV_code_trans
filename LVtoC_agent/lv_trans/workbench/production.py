"""D5 生产接线：把既有桌面链适配进 workbench 的 DI 面（设计 §3 规则 4/§6.4）。

- 模型客户端：CompatibleChatClient + workbench chat 设置（非机密字段进
  DB，API key 只经 DPAPI 存本机数据目录，值不进 DB/诊断/日志）；
- 工具 registry：DesktopToolRegistry 子类，attach_context 下发会话
  授权策略并把审批桥接到 approval 服务（只迁职责不删门禁）；
- 取消钩子：绑定 COM broker 的精确 cancel_event（普通取消绝不强停）；
- secret store：settings 服务要求的 load/save/clear 适配器。

本模块不 import fastapi/uvicorn/Tk——workbench 核心包在未安装 fastapi 的
环境仍可导入；HTTP/Tk 侧由 launcher 负责。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..desktop.action_policy import DesktopActionPolicy
from ..desktop_client import (
    CompatibleChatClient,
    ModelSettings,
    canonical_provider_base_url,
    model_provider_preset,
)
from ..desktop_secrets import protect_secret, unprotect_secret
from ..desktop_tools import DesktopToolRegistry
from .execution import CancelHooks, ToolExecutionContext
from .picker import PickerRequest

# UI 显式动作 → registry Agent 模式：convert = 本轮显式转换（edit 语义，
# 需本轮明确要求）；未指定动作维持默认 AUTO（与旧链默认一致）。
_EXPLICIT_ACTION_MODES = {"convert": "edit"}


class DpapiSecretStore:
    """chat scope 凭据的 DPAPI 适配器；blob 只存工作台数据目录。

    测试注入临时目录；生产由 launcher 传入 %APPDATA% 下的数据目录。
    解密失败按“无凭据”处理（blob 损坏不阻塞启动），但绝不返回明文猜测。
    """

    def __init__(self, base_dir: Path) -> None:
        self._base = Path(base_dir)

    def _path(self, scope: str) -> Path:
        return self._base / "workbench-{}-secret.bin".format(scope)

    def load(self, scope: str) -> Optional[str]:
        path = self._path(scope)
        try:
            encoded = path.read_text(encoding="utf-8")
        except OSError:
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
        try:
            self._path(scope).unlink()
        except OSError:
            pass


def build_model_settings(
    chat_fields: Dict[str, Any], api_key: str
) -> ModelSettings:
    """workbench chat 设置 → ModelSettings；不读旧 settings.json。"""

    settings = ModelSettings()
    provider = str(chat_fields.get("provider") or settings.provider)
    base_url = str(chat_fields.get("base_url") or settings.base_url)
    preset = model_provider_preset(provider, base_url)
    settings.provider = preset.name
    settings.base_url = canonical_provider_base_url(preset.name, base_url)
    if chat_fields.get("model"):
        settings.model = str(chat_fields["model"])
    if chat_fields.get("protocol"):
        settings.api_protocol = str(chat_fields["protocol"])
    if chat_fields.get("reasoning_effort"):
        settings.reasoning_effort = str(chat_fields["reasoning_effort"])
    if "thinking_enabled" in chat_fields:
        settings.thinking_enabled = bool(chat_fields["thinking_enabled"])
    settings.api_key = str(api_key or "")
    return settings


class WorkbenchToolRegistry(DesktopToolRegistry):
    """按 run 构造的 registry：attach_context 时下发策略并桥接审批。"""

    def __init__(
        self,
        *,
        com_broker: Any,
        conversations: Any,
    ) -> None:
        self._wb_conversations = conversations
        self._wb_execution: Optional[ToolExecutionContext] = None
        super().__init__(
            com_broker=com_broker,
            approval_callback=self._bridge_approval,
        )

    def attach_context(self, execution: ToolExecutionContext) -> None:
        """引擎在 submit 内调用：策略随 run 冻结（§3 规则 3）。"""

        self._wb_execution = execution
        state = self._wb_conversations.get_state(
            execution.context.conversation_id
        )
        if state is not None:
            self.set_permission_mode(state.vi_permission_mode)
            self.set_user_approved_paths(
                [str(value) for value in state.approved_vi_paths],
                [str(value) for value in state.approved_vi_folders],
            )
        action = str((execution.config_summary or {}).get("action") or "")
        mode = _EXPLICIT_ACTION_MODES.get(action.strip().lower())
        if mode:
            self.action_policy = DesktopActionPolicy(mode)
        # 转换目标文件夹授权经 apply_grants_to_policy 已并入会话 approved
        # folders；语言目标（python/c）与旧链一致由消息文本推断。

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
) -> Callable[[], CompatibleChatClient]:
    """client 工厂：每次 run 重读 chat 设置（变更即时生效，无需重启）。"""

    def factory() -> CompatibleChatClient:
        snapshot = settings_reader().get("chat")
        api_key = ""
        load = getattr(secret_store, "load", None)
        if callable(load):
            api_key = load("chat") or ""
        return CompatibleChatClient(
            build_model_settings(dict(snapshot.fields), api_key)
        )

    return factory


def make_hooks_factory(com_broker: Any) -> Callable[[Any], CancelHooks]:
    """取消钩子：绑定 run 级 stop_event 的精确 broker 取消（§4.5）。"""

    def hooks_factory(stop_event: Any) -> CancelHooks:
        return CancelHooks(
            request=lambda: bool(com_broker.request_cancel(stop_event)),
            force=lambda: bool(com_broker.force_cancel(stop_event)),
        )

    return hooks_factory


def make_tk_dialog_runner(root: Any) -> Callable[[PickerRequest], Optional[str]]:
    """最小隐藏 Tk root 的 native 文件/目录选择；只能在主线程调用。"""

    from tkinter import filedialog

    def runner(request: PickerRequest) -> Optional[str]:
        title = (
            "选择 LabVIEW VI 文件"
            if request.kind == "file"
            else "选择 LabVIEW VI 文件夹"
        )
        if request.kind == "file":
            return filedialog.askopenfilename(
                parent=root,
                title=title,
                filetypes=[("LabVIEW VI", "*.vi"), ("所有文件", "*.*")],
            ) or None
        return filedialog.askdirectory(parent=root, title=title) or None

    return runner
