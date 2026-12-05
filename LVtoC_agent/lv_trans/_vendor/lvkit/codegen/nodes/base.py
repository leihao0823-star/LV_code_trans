# Vendored from lvkit 0.8.12 (Apache-2.0); modified by LVtoC for private imports or parser integration.
"""Shared helpers for node code generators."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from lv_trans._vendor.lvkit.graph.models import AnyGraphNode

from ..ast_utils import build_assign, parse_expr
from ..context import CodeGenContext
from ..elementwise import LV_IMPORT
from ..errors import CodeGenError


@dataclass
class RefInput:
    """The Python name a Property or Invoke Node reads its object from, plus the
    statements and imports that define it."""

    name: str
    statements: list[ast.stmt] = field(default_factory=list)
    imports: set[str] = field(default_factory=set)


def node_execution_intent(node: AnyGraphNode, ctx: CodeGenContext, kind: str) -> dict:
    """Record saved terminal identities and the local dataflow of an unexecuted node."""
    unique = len({t.id for t in node.terminals}) == len(node.terminals)
    ports = []
    for term in node.terminals:
        peers = None
        if ctx.graph is not None and unique and term.direction in ("input", "output"):
            lookup = ctx.graph.incoming_edges if term.direction == "input" else ctx.graph.outgoing_edges
            peers = [{"node": end.node_id, "terminal": end.terminal_id, "slot": end.index}
                     for end in lookup(term.id)]
        ports.append({"terminal": term.id, "slot": term.index, "direction": term.direction,
                      "type": term.type_descriptor(), "error_cluster": term.is_error_cluster,
                      "peers": peers})
    return {"kind": kind, "vi": node.vi_path, "node": node.id, "parent": node.parent,
            "frame": node.frame, "ports": ports}


def resolve_ref_input(node: AnyGraphNode, ctx: CodeGenContext) -> RefInput:
    """Resolve the object reference input (terminal index 0) of a Property or
    Invoke Node.

    A wired reference uses the wired value. An unwired reference uses the
    default object of the node's class: NI documents that a Property or Invoke
    Node of the Application class defaults to the current application
    instance and one of the VI class to the VI containing the node
    (https://docs-be.ni.com/api/bundle/labview-api-ref/page/functions/property-node.html,
    .../functions/invoke-node.html). The default is assigned to a variable by a
    leading statement. A wired reference that has no value raises
    ``CodeGenError``.
    """
    ref_term = next(
        (t for t in node.terminals if t.direction == "input" and t.index == 0),
        None,
    )
    if ref_term is not None:
        resolved = ctx.resolve(ref_term.id)
        if not resolved:
            flow = ctx.get_source(ref_term.id)
            if flow and flow.src_terminal:
                resolved = ctx.resolve(flow.src_terminal)
        if resolved:
            if resolved.isidentifier():
                return RefInput(resolved)
            var_name = ctx.make_output_var("reference", node.id)
            return RefInput(var_name, [build_assign(var_name, parse_expr(resolved))])
        if ctx.is_wired(ref_term.id):
            raise CodeGenError("Wired object reference has no value", node)

    class_name = getattr(node, "object_name", None)
    if not class_name:
        raise CodeGenError("Unwired object reference has no object class", node)
    owner = ctx.qualified_vi_name or ctx.vi_name or ""
    var_name = ctx.make_output_var(class_name, node.id)
    call = parse_expr(
        f"_lv.default_reference({class_name!r}, owner={owner!r})"
    )
    return RefInput(var_name, [build_assign(var_name, call)], {LV_IMPORT})
