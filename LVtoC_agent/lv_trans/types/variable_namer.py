"""Variable Naming Engine — L1 interface / L2 propagation / L3 AI semantic."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..graph.interface_parser import ViInterface
from ..ir.nodes import TypedIrNode
from ..quality.stmt import is_ter_name
from ..semantic.document import SemanticDocument
from ..semantic.rule_frontend import SemanticBinding

_TWO_PI_STR = "6.28319"
_CTL_RE = re.compile(r"^ctl_(\w+)$", re.I)


@dataclass
class VariableNamer:
    """Resolve ter_* / ctl_* wire ids to readable names."""

    min_semantic_confidence: float = 0.7
    _interface_names: dict[str, str] = field(default_factory=dict, init=False)
    _semantic_by_id: dict[str, SemanticBinding] = field(default_factory=dict, init=False)

    def load_semantic(self, semantic: SemanticDocument | None) -> None:
        self._semantic_by_id.clear()
        if not semantic:
            return
        for binding in semantic.bindings:
            if binding.id:
                self._semantic_by_id[binding.id] = binding

    def load_interface(self, interface: ViInterface | None) -> None:
        self._interface_names.clear()
        if not interface:
            return
        for term in interface.terminals:
            stem = re.sub(r"[^a-z0-9]+", "_", term.name.lower()).strip("_")
            if stem:
                self._interface_names[term.name.lower()] = stem
                ctl_key = f"ctl_{term.name}"
                self._interface_names[ctl_key.lower()] = stem
                self._interface_names[f"{ctl_key}.t".lower()] = stem

    def get_name(
        self,
        wire_id: str,
        *,
        expr: str = "",
        ir_node: TypedIrNode | None = None,
        rename_so_far: dict[str, str] | None = None,
    ) -> str | None:
        """Return a new name, or None to keep wire_id."""
        rename_so_far = rename_so_far or {}

        if ir_node and ir_node.semantic_name and not ir_node.semantic_name.startswith("wire_"):
            if ir_node.confidence >= self.min_semantic_confidence:
                return ir_node.semantic_name

        binding = self._semantic_by_id.get(wire_id)
        if binding and binding.semantic_name and _is_usable_semantic_name(binding.semantic_name):
            if binding.confidence >= self.min_semantic_confidence:
                if not _expr_more_specific_than_name(binding.semantic_name, expr):
                    return binding.semantic_name

        l1 = self._name_from_interface(wire_id, expr)
        if l1:
            return l1

        if is_ter_name(wire_id) and expr:
            return self._propagate_name(wire_id, expr, rename_so_far)

        return None

    def _name_from_interface(self, wire_id: str, expr: str) -> str | None:
        m = _CTL_RE.match(wire_id)
        if m:
            key = wire_id.lower()
            if key in self._interface_names:
                return self._interface_names[key]
            stem = re.sub(r"[^a-z0-9]+", "_", m.group(1).lower()).strip("_")
            return stem or None

        expr = expr.strip()
        m = re.match(r"([a-z_][\w]*)\[(\d+)\]$", expr)
        if m:
            base = m.group(1).lower()
            if base in self._interface_names:
                return f"{self._interface_names[base]}_{m.group(2)}"
        return None

    def _propagate_name(self, wire_id: str, expr: str, rename: dict[str, str]) -> str:
        expr = expr.strip()
        m = re.match(r"([a-z_][\w]*)\[(\d+)\]\[(\d+)\]$", expr)
        if m:
            base = rename.get(m.group(1), m.group(1)).rstrip("_")
            return f"{base}_{m.group(2)}_{m.group(3)}"
        m = re.match(r"([a-z_][\w]*)\[(\d+)\]$", expr)
        if m:
            base = rename.get(m.group(1), m.group(1))
            return f"{base}_{m.group(2)}"
        m = re.match(r"([a-z_][\w]*)\[(\d+):(\d+)\]$", expr)
        if m:
            base = rename.get(m.group(1), m.group(1))
            return f"{base}_{m.group(2)}_to_{m.group(3)}"
        m = re.match(r"1\s*/\s*(\w+)$", expr)
        if m:
            return f"inv_{rename.get(m.group(1), m.group(1))}"
        m = re.match(r"(\w+)\s*\*\s*" + re.escape(_TWO_PI_STR) + r"$", expr)
        if m:
            return f"omega_{rename.get(m.group(1), m.group(1))}"
        m = re.match(r"(\w+)\s*\*\s*1\.5(?:0+)?$", expr)
        if m:
            base = rename.get(m.group(1), m.group(1))
            return f"{base}_x_1p5"
        m = re.match(r"(\w+)\s*/\s*(\d+(?:\.\d+)?)$", expr)
        if m:
            base = rename.get(m.group(1), m.group(1))
            denom = m.group(2).replace(".", "p")
            return f"{base}_over_{denom}"
        m = re.match(r"(\w+)\s*/\s*(\w+)$", expr)
        if m:
            return f"{rename.get(m.group(1), m.group(1))}_over_{rename.get(m.group(2), m.group(2))}"
        m = re.match(r"(\w+)\s*\*\s*(\w+)$", expr)
        if m:
            return f"{rename.get(m.group(1), m.group(1))}_times_{rename.get(m.group(2), m.group(2))}"
        m = re.match(r"(\w+)\s*\+\s*(\w+)$", expr)
        if m:
            return f"{rename.get(m.group(1), m.group(1))}_plus_{rename.get(m.group(2), m.group(2))}"
        m = re.match(r"math\.sqrt\(([\d.]+)\)$", expr)
        if m:
            return f"sqrt_{m.group(1).replace('.', 'p')}"
        m = re.match(r"(\w+)\[(\d+)\]$", expr)
        if m:
            return f"{rename.get(m.group(1), m.group(1))}_{m.group(2)}"
        return wire_id


def _is_usable_semantic_name(name: str) -> bool:
    if name.startswith("wire_") or name.startswith("ter_"):
        return False
    return bool(re.match(r"^[a-z_][\w]*$", name, re.I))


def _expr_more_specific_than_name(name: str, expr: str) -> bool:
    """True when expr indexes into name, e.g. inverse_matrix_[0][0] vs inverse_matrix_."""
    expr = expr.strip()
    if not expr or expr == name:
        return False
    return expr.startswith(f"{name}[")
