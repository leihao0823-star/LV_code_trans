# Vendored from lvkit 0.8.12 (Apache-2.0); modified by LVtoC for private imports or parser integration.
"""Code generator for Diagram, Conditional and Type Specialization Disable
structures."""

from __future__ import annotations

from lv_trans._vendor import ast_compat as ast

from lv_trans._vendor.lvkit.graph.models import DisableStructureNode
from lv_trans._vendor.lvkit.models import CaseFrame

from ..context import CodeGenContext
from ..ast_utils import default_value_expr
from ..errors import CodeGenError
from ..fragment import CodeFragment


def generate(node: DisableStructureNode, ctx: CodeGenContext) -> CodeFragment:
    """Generate the subdiagram LabVIEW compiles: the one the structure is saved
    with as enabled (``active_frame``). The other subdiagrams are not part of the
    compiled VI, so they produce no code.

    A tunnel carries a value into or out of the structure through the enabled
    subdiagram: an input tunnel's inner terminal takes the outer value, and an
    output tunnel's outer terminal takes the value the enabled subdiagram sends.
    """
    frames = ctx.frame_children(node)
    if node.active_frame is None or not 0 <= node.active_frame < len(frames):
        raise CodeGenError(
            "Disable structure has no readable enabled subdiagram "
            f"(active_frame={node.active_frame})",
            node,
        )
    frame, operations = frames[node.active_frame]
    if not isinstance(frame, CaseFrame):
        raise CodeGenError("Disable structure frame is not a case frame", node)

    outer_by_id = {t.id: t for t in node.terminals}
    bindings: dict[str, str] = {}
    for tunnel in ctx.tunnels(node):
        outer = outer_by_id[tunnel.outer_terminal_uid]
        if outer.direction == "input":
            outer_var = ctx.resolve(tunnel.outer_terminal_uid)
            if outer_var:
                ctx.bind(tunnel.inner_terminal_uid, outer_var)

    statements: list[ast.stmt] = ctx.generate_body(operations)
    for stmt in statements:
        ast.fix_missing_locations(stmt)

    for tunnel in ctx.tunnels(node):
        outer = outer_by_id[tunnel.outer_terminal_uid]
        inner = outer_by_id[tunnel.inner_terminal_uid]
        if (
            outer.direction == "output"
            and getattr(inner, "frame", None) == frame.selector_value
        ):
            inner_var = ctx.resolve(tunnel.inner_terminal_uid)
            if inner_var:
                bindings[tunnel.outer_terminal_uid] = inner_var
            elif (outer.lv_type and outer.lv_type.underlying_type == "Set"
                  and getattr(outer.lv_type.element_type, "underlying_type", None) == "String"
                  and ctx.get_source(tunnel.inner_terminal_uid) is None):
                # The selected frame has no incoming wire at this set output.
                # Its typed empty value initializes the downstream shift register.
                bindings[tunnel.outer_terminal_uid] = "frozenset()"
            elif outer.lv_type and ctx.get_source(tunnel.inner_terminal_uid) is None:
                default = default_value_expr(outer.lv_type)
                if isinstance(default, ast.Constant) and default.value is not None:
                    bindings[tunnel.outer_terminal_uid] = repr(default.value)
                elif outer.lv_type.kind == "array":
                    bindings[tunnel.outer_terminal_uid] = "[]"

    return CodeFragment(statements=statements, bindings=bindings)
