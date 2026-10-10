"""One catalog and fail-closed execution gate for local VI tools."""
from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, Optional

from lv_trans.desktop.action_policy import AgentMode

READ_TOOLS = frozenset({'inspect_vi', 'inspect_vi_folder', 'inspect_vi_batch', 'read_vi_section'})
WRITE_TOOLS = frozenset({'convert_vi', 'convert_vi_folder', 'convert_vi_batch'})


class ToolCatalog:
    """Schemas and validation shared by desktop and runtime adapters."""

    @staticmethod
    def schemas():
        return copy.deepcopy(_TOOL_SCHEMAS)

    @staticmethod
    def select(schemas, *, mode='auto', allowed_tools=None, target=None):
        if mode not in {item.value for item in AgentMode}:
            raise ValueError('Unknown agent mode')
        selected = []
        for schema in schemas:
            value = copy.deepcopy(schema)
            name = value.get('function', {}).get('name')
            if name in READ_TOOLS | WRITE_TOOLS and 'parameters' not in value['function']:
                value = next(item for item in ToolCatalog.schemas() if item['function']['name'] == name)
            if name not in READ_TOOLS | WRITE_TOOLS:
                continue
            if allowed_tools is not None and name not in allowed_tools:
                continue
            if name in WRITE_TOOLS:
                if mode == 'plan' or target not in ('python', 'c'):
                    continue
                spec = value['function']['parameters']['properties']['target']
                spec.update(enum=[target], default=target)
            selected.append(value)
        return selected

    @classmethod
    def validate(cls, name, arguments):
        schema = next((item['function']['parameters'] for item in cls.schemas()
                       if item['function']['name'] == name), None)
        if schema is None:
            raise ValueError('Unknown tool: {}'.format(name))
        if not isinstance(arguments, dict):
            raise ValueError('Tool arguments must be an object')
        props = schema['properties']
        if set(arguments) - set(props) or set(schema.get('required', ())) - set(arguments):
            raise ValueError('Unknown or missing tool argument')
        for key, value in arguments.items():
            spec = props[key]
            kind = spec['type']
            valid = ((kind == 'string' and isinstance(value, str) and bool(value.strip()))
                     or (kind == 'boolean' and type(value) is bool)
                     or (kind == 'integer' and type(value) is int and value >= 0)
                     or (kind == 'array' and isinstance(value, list) and bool(value)
                         and all(isinstance(item, str) and item.strip() for item in value)))
            if not valid or ('enum' in spec and value not in spec['enum']):
                raise ValueError('Invalid argument: {}'.format(key))
        return dict(arguments)


class ToolDispatcher:
    """Narrow capabilities; keep approval, dependency and COM authority in registry."""

    def __init__(self, registry, *, mode=None, allowed_tools=None, target=None,
                 max_calls=32, stop_event=None):
        self.registry = registry
        raw = mode if mode is not None else getattr(registry, 'agent_mode', 'auto')
        self.mode = raw.value if isinstance(raw, AgentMode) else raw
        if self.mode not in {item.value for item in AgentMode}:
            raise ValueError('Unknown agent mode')
        self.allowed_tools = allowed_tools
        self.target = target
        self.max_calls = max_calls
        self.calls = 0
        self.stop_event = stop_event
        self.adapter_entered = False

    def execute(self, name, arguments):
        self.adapter_entered = False
        if self.stop_event is not None and self.stop_event.is_set():
            raise InterruptedError('Run cancelled')
        args = ToolCatalog.validate(name, arguments)
        if self.allowed_tools is not None and name not in self.allowed_tools:
            raise PermissionError('Tool excluded by phase skills')
        if name in WRITE_TOOLS:
            if self.mode == 'plan':
                raise PermissionError('当前 Agent 模式禁止执行转换写入操作')
            if self.target not in ('python', 'c'):
                raise PermissionError('用户本轮未明确指定 Python 或 C，禁止自动转换')
            if args.get('target', self.target) != self.target:
                raise PermissionError('用户明确指定的转换目标是 {}，禁止改为 {}'.format(
                    self.target, args.get('target')))
            if self.mode == 'manual':
                policy = getattr(self.registry, 'action_policy', None)
                if policy is None or policy.mode != AgentMode.MANUAL:
                    raise PermissionError('Manual conversion requires a confirmation-capable registry')
            args['target'] = self.target
        if self.calls >= self.max_calls:
            raise ToolBudgetExceeded('Tool call budget exhausted')
        self.calls += 1
        # Both the public desktop facade and runtime enter here. The private
        # adapter retains resource/approval/COM ownership and cannot recurse.
        adapter = getattr(self.registry, '_execute_authorized', None)
        if adapter is None:
            adapter = self.registry.execute  # Structural adapters used by offline integrations.
        self.adapter_entered = True
        return adapter(name, args)


class ToolBudgetExceeded(RuntimeError):
    pass


_TOOL_SCHEMAS = [
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "description": (
                        "读取用户明确提供的本地 LabVIEW VI，返回连线板信息和程序框图伪代码。"
                        "回答 VI 内部逻辑前必须先调用。读取子 VI 时必须原样使用此前"
                        " subvi_paths 返回的绝对路径，禁止按主 VI 目录自行拼接文件名。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vi_path": {
                                "type": "string",
                                "description": "用户消息中出现的 .vi 绝对路径",
                            }
                        },
                        "required": ["vi_path"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "convert_vi",
                    "description": (
                        "使用本地确定性流水线把用户明确提供的 VI 转换为 Python，"
                        "或同时生成 C 文件，并返回产物路径、验证状态和生成源码。"
                    ),
                    "parameters": {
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
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi_folder",
                    "description": (
                        "递归读取用户通过桌面文件夹选择器明确提供的文件夹中的全部 VI。"
                        "返回批量摘要，并把每个 VI 的完整提取结果保存到本地产物目录。"
                    ),
                    "parameters": {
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
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_vi_section",
                    "description": (
                        "按字符区间续读 inspect_vi 已解析出的伪代码全文。"
                        "inspect_vi 只返回开头预览，伪代码较长时用本工具翻页。"
                        "完整解析必须按 coverage.missing_ranges 读到 coverage_complete=true；"
                        "普通定点问题只需读取相关范围。"
                    ),
                    "parameters": {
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
                                "description": "本次最多读取的字符数，上限 {}".format(
                                    9000
                                ),
                                "default": 6000,
                            },
                        },
                        "required": ["vi_path"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "convert_vi_folder",
                    "description": (
                        "批量转换用户明确选择的文件夹中的全部 VI，逐个生成 Python，"
                        "target=c 时同时生成 C，并返回汇总报告和每个产物路径。"
                    ),
                    "parameters": {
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
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi_batch",
                    "description": (
                        "一次性解析用户明确提供的多个本地 LabVIEW VI（分散路径也可），"
                        "服务端共享会话、遇崩自动重启续跑，返回每个 VI 的连线板/伪代码大纲"
                        "与产物记录路径。用户给出多个 .vi 路径时优先本工具，而非逐个 inspect_vi。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vi_paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "用户消息中出现的多个 .vi 绝对路径",
                            }
                        },
                        "required": ["vi_paths"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "convert_vi_batch",
                    "description": (
                        "一次性转换用户明确提供的多个本地 LabVIEW VI（分散路径也可），"
                        "逐个生成 Python，target=c 时同时生成 C，并返回汇总报告和产物路径。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vi_paths": {
                                "type": "array",
                                "items": {"type": "string"},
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
                },
            },
        ]
