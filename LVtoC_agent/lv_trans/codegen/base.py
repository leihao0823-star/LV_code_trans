"""Base types for IR-driven code generation / IR 驱动代码生成的基类。

``BaseGenerator`` 约定后端统一入口 ``generate``，并提供共享的 ``_emit_node``
回退发射（Python 风格注释行）。具体语言映射由子类覆盖。

Shared ABC for Python/C backends: ``generate`` is the contract; ``_emit_node``
is a conservative fallback that prefers comments over inventing wrong code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..ir.nodes import IrModule, IrNode, IrNodeKind
from ..registry import ConvertedVI


class BaseGenerator(ABC):
    """代码生成器基类：子类实现 ``generate``，可选复用 ``_emit_node``。

    Abstract generator. Subclasses own language-specific lowering; this base
    only emits safe Python-ish fallback lines when a backend delegates here.
    """

    @abstractmethod
    def generate(
        self,
        module: IrModule,
        subvis: list[ConvertedVI],
    ) -> tuple[str, str | None]:
        """Return (source_content, optional_header_content).

        Python 后端第二项为 ``None``；C 后端为 ``.h`` 文本。
        """

    def _emit_node(self, node: IrNode, indent: int = 1) -> list[str]:
        """按 kind 发射单行/注释；未知或状态类节点宁可为注释。

        Why SHIFT_REGISTER / FEEDBACK / RAW become comments: they encode LV
        diagram state or unparsed text without a portable executable mapping in
        this shared fallback — backends that can lower them (e.g. C ``self->_state``)
        override before reaching here. Emitting fake assignments would lie about
        cross-iteration semantics.
        """
        pad = "    " * indent
        sem = f"  # {node.semantic_name}" if getattr(node, "semantic_name", None) else ""
        lines: list[str] = []

        if node.kind == IrNodeKind.ASSIGN:
            tgt = node.semantic_name or node.attrs.get("target", "")
            val = node.attrs.get("value", "")
            sc = node.attrs.get("semantic_constant")
            if sc and sc.replace(" ", "").isidentifier():
                val = sc
            elif sc:
                sem = f"  # {sc}" if not sem else f"{sem}; {sc}"
            lines.append(f"{pad}{tgt} = {val}{sem}")
        elif node.kind == IrNodeKind.CALL:
            callee = node.semantic_name or node.attrs.get("callee", "")
            lines.append(f"{pad}{callee}({node.attrs['args']}){sem}")
        elif node.kind == IrNodeKind.RETURN:
            lines.append(f"{pad}return {node.attrs['value']}")
        elif node.kind == IrNodeKind.SHIFT_REGISTER:
            # 跨迭代状态：基类只留提示，真实状态落在子类的 _state / self->_state
            lines.append(f"{pad}# shift_register → state['{node.attrs.get('state_key', 'sr')}']")
        elif node.kind == IrNodeKind.FEEDBACK:
            # 延迟线同理：无共享可执行语义，注释保留意图
            lines.append(f"{pad}# feedback → state['{node.attrs.get('state_key', 'fb')}']")
        elif node.kind == IrNodeKind.RAW:
            # 未解析原文：注释可见，避免当成合法语句执行
            lines.append(f"{pad}# {node.attrs.get('text', '')}")
        else:
            # 其余 kind：描述性注释，供覆盖率/人工审阅定位
            desc = node.description or node.source_line or node.kind.value
            lines.append(f"{pad}# {desc}")

        return lines
