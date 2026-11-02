"""One catalog and fail-closed execution gate for local VI tools."""
from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, Optional

from .contracts import AgentMode
from .ports import ToolExecutor, bind_tool_executor
from .tool_results import decode_tool_result
from .tool_definitions import (
    TOOL_DEFINITIONS, TOOL_DEFINITIONS_BY_NAME, READ_TOOL_NAMES, WRITE_TOOL_NAMES,
)

READ_TOOLS = READ_TOOL_NAMES
WRITE_TOOLS = WRITE_TOOL_NAMES


class ToolCatalog:
    """Schemas and validation shared by desktop and runtime adapters."""

    @staticmethod
    def uses_com(name):
        capability = TOOL_DEFINITIONS_BY_NAME.get(name)
        return capability.uses_com if capability is not None else None

    @staticmethod
    def schemas():
        return [definition.schema() for definition in TOOL_DEFINITIONS]

    @staticmethod
    def select(schemas, *, mode='auto', allowed_tools=None, target=None):
        if mode not in {item.value for item in AgentMode}:
            raise ValueError('Unknown agent mode')
        selected = []
        canonical = {item['function']['name']: item for item in ToolCatalog.schemas()}
        for schema in schemas:
            value = copy.deepcopy(schema)
            name = value.get('function', {}).get('name')
            if name in READ_TOOLS | WRITE_TOOLS and 'parameters' not in value['function']:
                value = copy.deepcopy(canonical[name])
            if name not in READ_TOOLS | WRITE_TOOLS:
                continue
            value['function']['description'] = canonical[name]['function']['description']
            definition = TOOL_DEFINITIONS_BY_NAME[name]
            if definition.writes_code:
                continue  # Conversion runs inside the host from explicit natural-language intent.
            if not definition.phase_allows(allowed_tools):
                continue
            if definition.requires_target():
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
                 max_calls=32, stop_event=None, executor: Optional[ToolExecutor] = None,
                 manual_confirmation: Optional[bool] = None, execution_context=None):
        self.registry = registry
        self.manual_confirmation = manual_confirmation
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
        self.last_result = None
        self.execution_context = execution_context
        self.executor = executor if executor is not None else bind_tool_executor(registry)

    def execute(self, name, arguments):
        self.adapter_entered = False
        self.last_result = None
        if self.stop_event is not None and self.stop_event.is_set():
            raise InterruptedError('Run cancelled')
        args = ToolCatalog.validate(name, arguments)
        definition = TOOL_DEFINITIONS_BY_NAME[name]
        if not definition.phase_allows(self.allowed_tools):
            raise PermissionError('Tool excluded by phase skills')
        if definition.requires_target():
            if self.mode == 'plan':
                raise PermissionError('当前 Agent 模式禁止执行转换写入操作')
            if self.target not in ('python', 'c'):
                raise PermissionError('用户本轮未明确指定 Python 或 C，禁止自动转换')
            if args.get('target', self.target) != self.target:
                raise PermissionError('用户明确指定的转换目标是 {}，禁止改为 {}'.format(
                    self.target, args.get('target')))
            if self.mode == 'manual':
                confirmed = self.manual_confirmation
                if confirmed is None:
                    policy = getattr(self.registry, 'action_policy', None)
                    confirmed = policy is not None and policy.mode == AgentMode.MANUAL
                if not confirmed:
                    raise PermissionError('Manual conversion requires a confirmation-capable registry')
            args['target'] = self.target
        if self.calls >= self.max_calls:
            raise ToolBudgetExceeded('Tool call budget exhausted')
        reservation = None
        if self.execution_context is not None:
            reservation = self.execution_context.scope.begin('tool_call')
        self.calls += 1
        self.adapter_entered = True
        try:
            result = self.executor.execute(name, args)
            self.last_result = decode_tool_result(name, result)
            return result
        finally:
            if reservation is not None:
                self.execution_context.ledger.finish(reservation)


class ToolBudgetExceeded(RuntimeError):
    pass
