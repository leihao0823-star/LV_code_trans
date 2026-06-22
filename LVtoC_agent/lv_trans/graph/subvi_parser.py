"""Facade over decoupled call_graph + interface_parser pipelines."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .call_graph import CallGraph, parse_call_graph, resolve_callees
from .discovery import ViIndex
from .interface_parser import ViInterface, parse_interface
from ..types.type_system import terminal_to_c, terminal_to_python

__all__ = [
    "ParsedSubvi",
    "parse_call_graph",
    "parse_interface",
    "parse_subvi_info",
    "resolve_callees",
    "terminal_to_c",
    "terminal_to_python",
]


@dataclass
class ParsedSubvi:
    """Combined parse result (interface + call graph kept separate internally)."""

    interface: ViInterface
    call_graph: CallGraph

    @property
    def description(self) -> str:
        return self.interface.description

    @property
    def terminals(self):
        return self.interface.terminals

    @property
    def callee_paths(self) -> list[str]:
        return self.call_graph.callee_paths

    @property
    def interface_hash(self) -> str:
        return self.interface.interface_hash

    @property
    def raw(self) -> str:
        return self.interface.raw


def parse_subvi_info(text: str) -> ParsedSubvi:
    return ParsedSubvi(interface=parse_interface(text), call_graph=parse_call_graph(text))


def resolve_callees_from_iface(parsed: ParsedSubvi, index: ViIndex, self_path: Path | None = None) -> list[Path]:
    return resolve_callees(parsed.call_graph, index, self_path)
