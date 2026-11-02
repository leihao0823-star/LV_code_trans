"""Static tool declarations; metadata never grants execution or artifact rights."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional

from .contracts import freeze, thaw


@dataclass(frozen=True)
class ToolDefinition:
    """Current adapter metadata, independent of host resources and live policy.

    Results have internal dispatch-selected compatible schemas. Policy references
    invoke the existing phase, intent and host decision boundaries; metadata
    and result observations never grant execution or publication rights.
    """

    name: str
    description: str
    parameters: Mapping[str, Any]
    writes_code: bool
    uses_com: bool
    path_kind: str
    recent_operation: Optional[str]
    refreshes_subvi: bool
    artifact_role: Optional[str]
    handler_key: str
    version: str
    skill_order: int
    result_profile: str = ""
    phase_policy_ref: str = "selected-skill-intersection-v1"
    intent_policy_ref: str = ""
    authorization_policy_ref: str = "existing-desktop-and-native-scope-v1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "parameters", freeze(self.parameters))
        if not self.result_profile:
            object.__setattr__(self, "result_profile", self.name + "-result-v1")
        if not self.intent_policy_ref:
            object.__setattr__(self, "intent_policy_ref",
                               "explicit-python-c-v1" if self.writes_code else "read-request-v1")

    def result_schema(self) -> Dict[str, Any]:
        from .tool_results import result_schema
        return result_schema(self)

    def phase_allows(self, allowed_tools) -> bool:
        if self.phase_policy_ref != "selected-skill-intersection-v1":
            raise ValueError("Unknown tool phase policy")
        return allowed_tools is None or self.name in allowed_tools

    def requires_target(self) -> bool:
        if self.intent_policy_ref not in ("read-request-v1", "explicit-python-c-v1"):
            raise ValueError("Unknown tool intent policy")
        return self.intent_policy_ref == "explicit-python-c-v1"

    def action_decision(self, policy):
        if self.authorization_policy_ref != "existing-desktop-and-native-scope-v1":
            raise ValueError("Unknown tool authorization policy")
        # Keep the actual policy instance, including subclasses and overrides.
        # Native scopes/path grants remain in the existing host registry.
        return policy.decision_for(self.name)

    def execution_description(self) -> str:
        if not self.uses_com:
            return "本工具仅读取已提取缓存，不重新调用 COM。"
        return ("实际提取通过 COM 调用已核验安装中的 vi_advisor 工具 VI，"
                "可激活该安装；会话失效后停止读取，不自动重启或换绑。"
                "执行仍受路径授权、模式和权限检查约束。")

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description + self.execution_description(),
                "parameters": thaw(self.parameters),
            },
        }


# Keep schema order independent of the historical skill-tool order.
TOOL_DEFINITIONS = (
    ToolDefinition(
        name="inspect_vi",
        description=(
            "读取用户明确提供的本地 LabVIEW VI，返回连线板信息和程序框图伪代码。"
            "回答 VI 内部逻辑前必须先调用。读取子 VI 时必须原样使用此前"
            " subvi_paths 返回的绝对路径，禁止按主 VI 目录自行拼接文件名。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "vi_path": {
                    "type": "string",
                    "description": "用户消息中出现的 .vi 绝对路径",
                },
            },
            "required": ["vi_path"],
            "additionalProperties": False,
        },
        writes_code=False,
        uses_com=True,
        path_kind="vi",
        recent_operation="vi",
        refreshes_subvi=True,
        artifact_role="inspect",
        handler_key="_inspect_vi",
        version="1",
        skill_order=0,
        result_profile="inspect_vi-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="read-request-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
    ToolDefinition(
        name="convert_vi",
        description=(
            "使用本地确定性流水线把用户明确提供的 VI 转换为 Python，"
            "或同时生成 C 文件，并返回产物路径、验证状态和生成源码。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "vi_path": {
                    "type": "string",
                    "description": "用户消息中出现的 .vi 绝对路径",
                },
                "target": {
                    "type": "string",
                    "enum": ["python", "c"],
                    "default": "python",
                },
            },
            "required": ["vi_path"],
            "additionalProperties": False,
        },
        writes_code=True,
        uses_com=True,
        path_kind="vi",
        recent_operation="vi",
        refreshes_subvi=False,
        artifact_role="convert",
        handler_key="_convert_dependency_closure",
        version="1",
        skill_order=4,
        result_profile="convert_vi-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="explicit-python-c-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
    ToolDefinition(
        name="inspect_vi_folder",
        description=(
            "递归读取用户通过桌面文件夹选择器明确提供的文件夹中的全部 VI。"
            "返回批量摘要，并把每个 VI 的完整提取结果保存到本地产物目录。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "folder_path": {
                    "type": "string",
                    "description": "用户消息中的本地 VI 文件夹绝对路径",
                },
                "recursive": {
                    "type": "boolean",
                    "default": True,
                },
            },
            "required": ["folder_path"],
            "additionalProperties": False,
        },
        writes_code=False,
        uses_com=True,
        path_kind="folder",
        recent_operation="folder",
        refreshes_subvi=True,
        artifact_role="inspect",
        handler_key="_inspect_vi_folder",
        version="1",
        skill_order=2,
        result_profile="inspect_vi_folder-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="read-request-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
    ToolDefinition(
        name="read_vi_section",
        description=(
            "按字符区间续读 inspect_vi 已解析出的伪代码全文。"
            "inspect_vi 只返回开头预览，伪代码较长时用本工具翻页。"
            "完整解析必须按 coverage.missing_ranges 读到 coverage_complete=true；"
            "普通定点问题只需读取相关范围。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "vi_path": {
                    "type": "string",
                    "description": "已经 inspect_vi 过的 VI 绝对路径",
                },
                "offset": {
                    "type": "integer",
                    "description": "起始字符位置；从上一次返回的 next_offset 继续",
                    "default": 0,
                },
                "max_chars": {
                    "type": "integer",
                    "description": "本次最多读取的字符数，上限 9000",
                    "default": 6000,
                },
            },
            "required": ["vi_path"],
            "additionalProperties": False,
        },
        writes_code=False,
        uses_com=False,
        path_kind="section",
        recent_operation=None,
        refreshes_subvi=False,
        artifact_role=None,
        handler_key="_read_vi_section",
        version="1",
        skill_order=1,
        result_profile="read_vi_section-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="read-request-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
    ToolDefinition(
        name="convert_vi_folder",
        description=(
            "批量转换用户明确选择的文件夹中的全部 VI，逐个生成 Python，"
            "target=c 时同时生成 C，并返回汇总报告和每个产物路径。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "folder_path": {
                    "type": "string",
                    "description": "用户消息中的本地 VI 文件夹绝对路径",
                },
                "target": {
                    "type": "string",
                    "enum": ["python", "c"],
                    "default": "python",
                },
                "recursive": {
                    "type": "boolean",
                    "default": True,
                },
            },
            "required": ["folder_path"],
            "additionalProperties": False,
        },
        writes_code=True,
        uses_com=True,
        path_kind="folder",
        recent_operation="folder",
        refreshes_subvi=False,
        artifact_role="convert",
        handler_key="_convert_vi_folder",
        version="1",
        skill_order=5,
        result_profile="convert_vi_folder-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="explicit-python-c-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
    ToolDefinition(
        name="inspect_vi_batch",
        description=(
            "一次性解析用户明确提供的多个本地 LabVIEW VI（分散路径也可），"
            "服务端共享会话，返回每个 VI 的连线板/伪代码大纲"
            "与产物记录路径。用户给出多个 .vi 路径时优先本工具，而非逐个 inspect_vi。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "vi_paths": {
                    "type": "array",
                    "items": {
                        "type": "string",
                    },
                    "description": "用户消息中出现的多个 .vi 绝对路径",
                },
            },
            "required": ["vi_paths"],
            "additionalProperties": False,
        },
        writes_code=False,
        uses_com=True,
        path_kind="batch",
        recent_operation=None,
        refreshes_subvi=True,
        artifact_role="inspect",
        handler_key="_inspect_vi_batch",
        version="1",
        skill_order=3,
        result_profile="inspect_vi_batch-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="read-request-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
    ToolDefinition(
        name="convert_vi_batch",
        description=(
            "一次性转换用户明确提供的多个本地 LabVIEW VI（分散路径也可），"
            "逐个生成 Python，target=c 时同时生成 C，并返回汇总报告和产物路径。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "vi_paths": {
                    "type": "array",
                    "items": {
                        "type": "string",
                    },
                    "description": "用户消息中出现的多个 .vi 绝对路径",
                },
                "target": {
                    "type": "string",
                    "enum": ["python", "c"],
                    "default": "python",
                },
            },
            "required": ["vi_paths"],
            "additionalProperties": False,
        },
        writes_code=True,
        uses_com=True,
        path_kind="batch",
        recent_operation=None,
        refreshes_subvi=False,
        artifact_role="convert",
        handler_key="_convert_vi_batch",
        version="1",
        skill_order=6,
        result_profile="convert_vi_batch-result-v1",
        phase_policy_ref="selected-skill-intersection-v1",
        intent_policy_ref="explicit-python-c-v1",
        authorization_policy_ref="existing-desktop-and-native-scope-v1",
    ),
)
TOOL_DEFINITIONS_BY_NAME = MappingProxyType({item.name: item for item in TOOL_DEFINITIONS})
READ_TOOL_NAMES = frozenset(item.name for item in TOOL_DEFINITIONS if not item.writes_code)
WRITE_TOOL_NAMES = frozenset(item.name for item in TOOL_DEFINITIONS if item.writes_code)
