"""Base types for IR-driven code generation."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..ir.nodes import IrModule, IrNode, IrNodeKind
from ..registry import ConvertedVI


class BaseGenerator(ABC):
    @abstractmethod
    def generate(
        self,
        module: IrModule,
        subvis: list[ConvertedVI],
    ) -> tuple[str, str | None]:
        """Return (source_content, optional_header_content)."""

    def _emit_node(self, node: IrNode, indent: int = 1) -> list[str]:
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
            lines.append(f"{pad}# shift_register → state['{node.attrs.get('state_key', 'sr')}']")
        elif node.kind == IrNodeKind.FEEDBACK:
            lines.append(f"{pad}# feedback → state['{node.attrs.get('state_key', 'fb')}']")
        elif node.kind == IrNodeKind.RAW:
            lines.append(f"{pad}# {node.attrs.get('text', '')}")
        else:
            desc = node.description or node.source_line or node.kind.value
            lines.append(f"{pad}# {desc}")

        return lines
