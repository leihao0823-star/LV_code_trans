"""Opt-in, single-process numeric supplement for lvkit 0.8.12.

Read saved heap types before emission. Hooks are scoped and restored; production
composition never installs them. Run in an isolated, single-threaded worker.
"""

from __future__ import annotations

from lv_trans._vendor import ast_compat as ast
import math
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Tuple
from xml.etree import ElementTree as ET

from .numeric_semantics import integer_bits_value

_active = False


def _is_sgl(lv_type):
    while lv_type is not None and lv_type.element_type is not None:
        lv_type = lv_type.element_type
    return lv_type is not None and lv_type.underlying_type == "NumFloat32"


def _fixed_layout(descriptor, max_width):
    width = int(descriptor.get("Field1E"))
    integer_bits = int(descriptor.get("Field20"))
    encoding = descriptor.get("DataEncoding")
    if descriptor.get("DataVersion") != "1" or not 1 <= width <= max_width or encoding not in ("0", "1"):
        raise ValueError("Unqualified saved fixed-point descriptor")
    return width, integer_bits, encoding == "1"


def enrich_panel_fixed_types(pane, main_xml, diagram_xml, panel_xml, call_pins=()):
    """Resolve fixed-point leaves through their own panel or saved call-terminal type descriptor."""
    def has_fixed(shape):
        return bool(shape and (shape.get("underlying_type") == "FixedPoint" or has_fixed(shape.get("element_type"))
                              or any(has_fixed(f["type"]) for f in shape.get("fields") or [])))

    pins = [pin for pin in (*pane, *call_pins) if has_fixed(pin.get("type"))]
    if not pins or panel_xml is None:
        return {}
    main = ET.parse(main_xml).getroot()
    pool = main.find("VCTP/Section")
    shift = int(main.find("DTHP/Section/TypeDescSlice").get("IndexShift"))
    flat = pool.findall("TypeDesc")
    top = {int(t.get("Index")): int(t.get("FlatTypeID")) for t in pool.findall("TopLevel/TypeDesc")}
    roots = {n.get("uid"): n.find("dco").get("uid") for n in ET.parse(diagram_xml).iter()
             if n.get("class") == "fPTerm" and n.find("dco") is not None}
    panels = {n.get("uid"): n for n in ET.parse(panel_xml).iter() if n.get("class") == "fPDCO"}

    def fill(shape, desc):
        visited = set()
        while desc is not None and (desc.get("TypeID") is not None or desc.get("Type") == "TypeDef"):
            if id(desc) in visited:
                raise ValueError("Cyclic saved connector type")
            visited.add(id(desc))
            desc = flat[int(desc.get("TypeID"))] if desc.get("TypeID") is not None else desc.find("TypeDesc")
        if desc is None:
            return False
        if shape.get("kind") == "array" and desc.get("Type") == "Array":
            return fill(shape["element_type"], desc.find("TypeDesc"))
        elif shape.get("kind") == "cluster" and desc.get("Type") == "Cluster":
            fields, members = shape.get("fields") or [], desc.findall("TypeDesc")
            if len(fields) == len(members):
                resolved = False
                for field, member in zip(fields, members):
                    if has_fixed(field["type"]) and fill(field["type"], member):
                        resolved = True
                return resolved
        elif shape.get("underlying_type") == desc.get("Type") == "FixedPoint":
            try:
                width, integer_bits, signed = _fixed_layout(desc, 64)
            except (ValueError, TypeError):
                # The pin still has a known fixed-point type, with an unknown layout.
                return False
            shape["saved_fixed_format"] = {"width": width, "integer_bits": integer_bits, "signed": signed}
            return True
        return False

    resolved_pins = {}
    for pin in pins:
        panel = panels.get(roots.get(pin["uid"].rsplit("::", 1)[-1]))
        raw = pin.get("call_type_ref") or (panel.findtext("typeDesc", "") if panel is not None else "")
        match = re.fullmatch(r"TypeID\((\d+)\)", raw)
        if not match:
            continue
        index = shift + int(match.group(1)) - 1
        if "call_type_ref" in pin and index not in top:
            continue
        if fill(pin["type"], flat[top[index]]):
            resolved_pins[pin["uid"]] = pin["type"]
    return resolved_pins


@dataclass
class SavedNumericTypes:
    fixed: Dict[str, Tuple[int, int, bool]] = field(default_factory=dict)
    quantizers: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    constants: Dict[str, float] = field(default_factory=dict)

    @classmethod
    def read(cls, main_xml: Path, diagram_xml: Path, *, retain_wide_types=False):
        main = ET.parse(main_xml).getroot()
        diagram = ET.parse(diagram_xml).getroot()
        pool = main.find("VCTP/Section")
        heap_slice = main.find("DTHP/Section/TypeDescSlice")
        if pool is None or heap_slice is None:
            raise ValueError("Saved VCTP/DTHP type evidence is missing")
        flat = pool.findall("TypeDesc")
        top = {int(t.get("Index")): int(t.get("FlatTypeID"))
               for t in pool.findall("TopLevel/TypeDesc")}
        shift = int(heap_slice.get("IndexShift"))
        result = cls()
        for term in diagram.iter():
            if term.get("class") != "term":
                continue
            dco = term.find("dco")
            if dco is None:
                continue
            match = re.fullmatch(r"TypeID\((\d+)\)", dco.findtext("typeDesc", ""))
            if not match:
                continue
            descriptor = flat[top[shift + int(match.group(1)) - 1]]
            if descriptor.get("Type") != "FixedPoint":
                continue
            uid = term.get("uid")
            width, integer_bits, signed = _fixed_layout(descriptor, 64 if retain_wide_types else 53)
            result.fixed[uid] = (width, integer_bits, signed)
            quantize, overflow = dco.findtext("quantize"), dco.findtext("overflow")
            if quantize is not None or overflow is not None:
                modes = {1: "floor", 3: "nearest_even"}
                overflows = {1: "wrap", 2: "saturate"}
                try:
                    result.quantizers[uid] = (modes[int(quantize) & 127],
                                              overflows[int(overflow) & 127])
                except (KeyError, TypeError):
                    raise ValueError("Unqualified saved quantization mode at " + uid)
            raw = dco.findtext("ConstValue")
            if raw is not None:
                bits = int.from_bytes(bytes.fromhex(raw), "big")
                coefficient = integer_bits_value(bits, width, signed)
                if int(float(coefficient)) != coefficient:
                    raise ValueError("Saved fixed-point constant is not exactly float-representable")
                result.constants[uid] = math.ldexp(coefficient, integer_bits - width)
        return result


def _uid(identifier: str) -> str:
    return identifier.rsplit("::", 1)[-1]


def narrow_assignments(statements, variables):
    """Insert a narrowing call at the producing assignment, before inlining."""
    class Narrow(ast.NodeTransformer):
        def visit_Assign(self, node):
            self.generic_visit(node)
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            selected = [variables[n] for n in names if n in variables]
            if selected:
                if len(set(selected)) != 1:
                    raise ValueError("An assignment has conflicting output types")
                template = ast.parse(selected[0], mode="eval").body
                if "__numeric_input__" in selected[0]:
                    class Substitute(ast.NodeTransformer):
                        def visit_Name(self, item):
                            return node.value if item.id == "__numeric_input__" else item
                    template = Substitute().visit(template)
                else:
                    template.args.insert(0, node.value)
                node.value = template
            return node
    transform = Narrow()
    return [transform.visit(statement) for statement in statements]


@contextmanager
def numeric_generation(saved: SavedNumericTypes,
                       runtime_import: str = "from . import numeric_semantics as _num"):
    """Install rules for one VI's generation and restore every patched hook."""
    from .._vendor.lvkit import __version__

    if __version__ != "0.8.12":
        raise ValueError("Numeric generator hooks are qualified only for lvkit 0.8.12")
    from .._vendor.lvkit.codegen import nodes
    from .._vendor.lvkit.codegen.context import CodeGenContext
    from .._vendor.lvkit.codegen.fragment import CodeFragment
    from .._vendor.lvkit.codegen.nodes import compound, primitive

    global _active
    if _active:
        raise RuntimeError("Numeric generator hooks require an exclusive worker")
    original = primitive.generate
    original_constant = CodeGenContext.constant_expression
    original_replace = nodes._PRIM_CODEGEN["aReplace"]

    def expression_fragment(node, ctx, expression, output=None):
        output = output or next(t for t in node.terminals if t.direction == "output")
        variable = ctx.make_output_var("numeric_value", node.id, terminal_id=output.id)
        return CodeFragment(
            statements=ast.parse(variable + " = " + expression).body,
            bindings={output.id: variable}, imports={runtime_import})

    def constant(ctx, item):
        value = saved.constants.get(_uid(item.id))
        return repr(value) if value is not None else original_constant(ctx, item)

    def replace(node, ctx):
        roles = compound.laid_out_roles(node, "aReplace")
        array_term = roles[0][0][1]
        elements = roles.get(2, [])
        if (compound._array_rank(array_term) != 1 or
                any(compound._array_rank(t) for _, t in elements)):
            return original_replace(node, ctx)
        pairs = []
        for placed, term in elements:
            indices = [t for index, t in roles.get(3, [])
                       if index.set_number == placed.set_number]
            if len(indices) != 1 or ctx.resolve(term.id) is None:
                raise ValueError("Incomplete scalar replacement terminals")
            index = ctx.resolve(indices[0].id) or "None"
            pairs.append("(" + index + ", " + ctx.resolve(term.id) + ")")
        return expression_fragment(node, ctx, "_num.replace_scalars_1d(" +
                                   (ctx.resolve(array_term.id) or "[]") + ", [" +
                                   ", ".join(pairs) + "])", roles[1][0][1])

    def generate(node, ctx):
        inputs = [t for t in node.terminals if t.direction == "input"]
        outputs = [t for t in node.terminals if t.direction == "output"]
        if node.prim_id == 5561:
            wired = [ctx.resolve(t.id) for t in inputs if t.index == 0 and ctx.resolve(t.id)]
            if len(wired) != 1 or len(outputs) != 1:
                raise ValueError("To Fixed-Point requires one value and a saved output type")
            if (_uid(outputs[0].id) not in saved.fixed or
                    _uid(outputs[0].id) not in saved.quantizers):
                raise ValueError("To Fixed-Point lacks saved quantization evidence")
            fragment = expression_fragment(node, ctx, wired[0])
        elif node.prim_id in (5566, 1814):
            number = next(t for t in inputs if t.index == 1)
            value = ctx.resolve(number.id)
            if value is None:
                raise ValueError("Numeric bit operation has no wired input")
            spec = saved.fixed.get(_uid(number.id))
            if spec:
                width, integer_bits, signed = spec
                value = "_num.fixed_bits(" + value + ", " + ", ".join(map(repr, spec)) + ")"
            else:
                name = number.lv_type.underlying_type if number.lv_type else ""
                match = re.fullmatch(r"NumU?Int(8|16|32|64)", name or "")
                if not match or node.prim_id == 5566:
                    raise ValueError("Numeric bit operation lacks a qualified input type")
                width = int(match.group(1))
            if node.prim_id == 1814:
                value = "_num.number_to_bools(" + value + ", " + str(width) + ")"
            fragment = expression_fragment(node, ctx, value)
        elif node.prim_id == 1815:
            output = outputs[0]
            name = output.lv_type.underlying_type if output.lv_type else ""
            match = re.fullmatch(r"Num(U?)Int(8|16|32|64)", name or "")
            if not match:
                raise ValueError("Boolean Array To Number lacks a qualified output type")
            value = ctx.resolve(next(t.id for t in inputs if t.index == 1))
            fragment = expression_fragment(node, ctx, "_num.bools_to_number(" +
                                           (value or "[]") + ", " + match.group(2) +
                                           ", " + repr(not bool(match.group(1))) + ")")
        elif node.prim_id == 1171:
            high = next(t for t in inputs if t.index == 2)
            low = next(t for t in inputs if t.index == 1)
            widths = [re.fullmatch(r"NumU?Int(8|16|32)",
                                  t.lv_type.underlying_type or "")
                      if t.lv_type else None for t in (high, low)]
            if not all(widths) or widths[0].group(1) != widths[1].group(1):
                raise ValueError("Join Numbers requires equal saved integer input widths")
            fragment = expression_fragment(node, ctx, "_num.join_numbers(" +
                                           (ctx.resolve(high.id) or "0") + ", " +
                                           (ctx.resolve(low.id) or "0") + ", " +
                                           widths[0].group(1) + ")")
        else:
            fragment = original(node, ctx)
        narrow = {}
        for output in outputs:
            bound = fragment.bindings.get(output.id)
            if not bound:
                continue
            uid = _uid(output.id)
            if uid in saved.quantizers:
                args = saved.fixed[uid] + saved.quantizers[uid]
                call = "_num.fixed_value(" + ", ".join(map(repr, args)) + ")"
                if node.prim_id == 1053 and inputs and all(_is_sgl(t.lv_type) for t in inputs):
                    call = call.replace("(", "(_num.sgl(__numeric_input__), ", 1)
            elif _is_sgl(output.lv_type):
                call = "_num.sgl()"
            else:
                continue
            fragment.imports.add(runtime_import)
            if bound.isidentifier():
                narrow[bound] = call
            else:
                if "__numeric_input__" in call:
                    fragment.bindings[output.id] = call.replace("__numeric_input__", "(" + bound + ")")
                else:
                    prefix, arguments = call.split("(", 1)
                    fragment.bindings[output.id] = (prefix + "(" + bound +
                                                    (", " if arguments != ")" else "") + arguments)
        fragment.statements = narrow_assignments(fragment.statements, narrow)
        return fragment

    _active = True
    primitive.generate = generate
    CodeGenContext.constant_expression = constant
    nodes._PRIM_CODEGEN["aReplace"] = replace
    try:
        yield
    finally:
        primitive.generate = original
        CodeGenContext.constant_expression = original_constant
        nodes._PRIM_CODEGEN["aReplace"] = original_replace
        _active = False
