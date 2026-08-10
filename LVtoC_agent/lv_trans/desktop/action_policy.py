"""Agent execution modes and enforceable desktop tool action policy."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional


class AgentMode(str, Enum):
    MANUAL = "manual"
    EDIT = "edit"
    PLAN = "plan"
    AUTO = "auto"

    @classmethod
    def parse(
        cls,
        value: Optional[str],
        default: "AgentMode" = AUTO,
    ) -> "AgentMode":
        cleaned = str(value or "").strip().lower()
        for mode in cls:
            if mode.value == cleaned:
                return mode
        return default


class ActionDecision(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


_MODE_INSTRUCTIONS = {
    AgentMode.MANUAL: (
        "当前为 Manual 模式。可以自动读取和分析用户授权的 VI；"
        "任何生成 Python/C 文件的转换操作都必须等待桌面端逐次确认。"
    ),
    AgentMode.EDIT: (
        "当前为 Edit automatically 模式。仅当用户当前轮明确要求转换并指定"
        " Python 或 C 时，才可自动生成受控输出文件。"
    ),
    AgentMode.PLAN: (
        "当前为 Plan 模式。可以读取和分析用户授权的 VI 以形成可靠计划，"
        "但不得调用任何转换工具或写入生成文件。请给出步骤、影响和预期产物。"
    ),
    AgentMode.AUTO: (
        "当前为 Auto 模式。仅自动执行通过桌面安全策略的授权操作；"
        "遇到未知、越权或高风险操作时必须暂停，不能绕过桌面端策略。"
    ),
}


def mode_instruction(mode: AgentMode | str) -> str:
    selected = mode if isinstance(mode, AgentMode) else AgentMode.parse(mode)
    return _MODE_INSTRUCTIONS[selected]


@dataclass
class ToolApprovalRequest:
    tool_name: str
    arguments: Dict[str, Any]
    output_root: str
    resolved: threading.Event
    approved: bool = False

    @classmethod
    def create(
        cls,
        tool_name: str,
        arguments: Dict[str, Any],
        output_root: str,
    ) -> "ToolApprovalRequest":
        return cls(
            tool_name=str(tool_name),
            arguments=dict(arguments),
            output_root=str(output_root),
            resolved=threading.Event(),
        )

    def resolve(self, approved: bool) -> None:
        self.approved = bool(approved)
        self.resolved.set()


class DesktopActionPolicy:
    """Classify existing desktop tools independently of model prompting."""

    READ_ONLY_TOOLS = frozenset(
        {
            "inspect_vi",
            "read_vi_section",
            "inspect_vi_folder",
            "inspect_vi_batch",
        }
    )
    WRITE_TOOLS = frozenset(
        {"convert_vi", "convert_vi_folder", "convert_vi_batch"}
    )

    def __init__(self, mode: AgentMode | str = AgentMode.AUTO) -> None:
        self.mode = mode if isinstance(mode, AgentMode) else AgentMode.parse(mode)

    def decision_for(self, tool_name: str) -> ActionDecision:
        name = str(tool_name)
        if name in self.READ_ONLY_TOOLS:
            return ActionDecision.ALLOW
        if name not in self.WRITE_TOOLS:
            return ActionDecision.DENY
        if self.mode == AgentMode.PLAN:
            return ActionDecision.DENY
        if self.mode == AgentMode.MANUAL:
            return ActionDecision.CONFIRM
        return ActionDecision.ALLOW

    def effective_conversion_target(self, target: Optional[str]) -> Optional[str]:
        if self.mode == AgentMode.PLAN:
            return None
        return target
