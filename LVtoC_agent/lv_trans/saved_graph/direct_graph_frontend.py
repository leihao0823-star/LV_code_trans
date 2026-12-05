"""Opt-in fresh saved-VI frontend; never reads a previous generated program.

lvkit supplies typed graph traversal and transient node expressions. This module
binds saved paths/connector slots, then lowers those fresh expressions into the
shared IR. Parser dependencies are loaded when a saved VI is requested.
"""

from __future__ import annotations

from lv_trans._vendor import ast_compat as ast
import copy
import hashlib
import json
from collections import namedtuple
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import RLock
from xml.etree import ElementTree as ET

from .lvkit_numeric_codegen import SavedNumericTypes, enrich_panel_fixed_types, numeric_generation
from .saved_graph_ir import build_saved_graph_module
from .graph_rules import RUNTIME, call_wire_coercion, graph_rules
from .graph_type_evidence import new_saved_graph


_ConnectorTerminal = namedtuple("_ConnectorTerminal", "id name index direction is_error_cluster")
_ConnectorInterface = namedtuple("_ConnectorInterface", "name inputs outputs off_pane_inputs off_pane_outputs")
_BUILD_LOCK = RLock()
_PREALLOCATED_STATE_SOURCES = frozenset({
    "db885d8198ee30f57c7822fbcb42cb7ef9ec6b7d6de8c0bae6181f438759fdbe",  # ma_FFT with Hanning.vi
    "97102f92f1adabb56578f17b98e5316322f2bd3a2db09e279adae0754a546a44",  # Gaussian White Noise Waveform.vi
    "5ecc11947568c8d8cbce9141723dd4049fded2dea8c6ef4cfb54b9de7df89a0c",  # Sine Waveform.vi
})
_SYSTEM_MODEL_SOURCE = "d97ff413e41c9a258fa85c342a799fe006e5d1e047aba5f6548375f39c0a2153"


def _entry_name(path, name):
    from .._vendor.lvkit.codegen.ast_utils import to_function_name
    from ..contracts.targets import TargetLanguage
    from ..types.naming import vi_to_function_name

    internal = to_function_name(name)
    public = vi_to_function_name(Path(path), TargetLanguage.PYTHON)
    return internal + "_panel" if internal == public else internal


def _restore_scalar_parameter_defaults(function, terminals, names, panel_xml):
    """Recover scalar defaults from the original control matched by its front-panel UID."""
    from .._vendor.lvkit.parser.utils import decode_xml_entities_to_bytes, strip_surrounding_quotes
    from .._vendor.lvkit.parser.vi import _decode_element

    if panel_xml is None:
        return
    parameters = function.args.args[len(function.args.args) - len(function.args.defaults):]
    offsets = {parameter.arg: i for i, parameter in enumerate(parameters)}
    candidates = [t for t in terminals if t.lv_type and t.lv_type.kind == "primitive"
                  and t.lv_type.underlying_type in ("String", "FixedPoint") and names[t.id] in offsets
                  and t.wiring_rule != 1]
    if not candidates:
        return
    controls = {n.get("uid"): n for n in ET.parse(panel_xml).iter() if n.get("class") == "fPDCO"}
    for term in candidates:
        control = controls.get(term.fp_dco_uid)
        if control is None:
            continue
        raw = control.find("DefaultData")
        offset = offsets[names[term.id]]
        if term.lv_type.underlying_type == "String" and raw is not None and raw.text:
            data = decode_xml_entities_to_bytes(strip_surrounding_quotes(raw.text))
            value, used, _ = _decode_element(data, term.lv_type)
            if value is None or used != len(data):
                raise GraphFrontendError("SAVED_DEFAULT_INCOMPLETE", function.name, term.id, term.name)
            function.args.defaults[offset] = ast.parse(value, mode="eval").body
        elif (term.lv_type.underlying_type == "FixedPoint" and raw is None and term.default_value is None
              and isinstance(function.args.defaults[offset], ast.Constant) and function.args.defaults[offset].value is None):
            function.args.defaults[offset] = ast.Constant(value=0.0)


def _coerce_indicator_writes(function, graph, context):
    """Apply a saved representation change at the final wire into each indicator."""
    from .._vendor.lvkit.codegen.ast_utils import result_field_names
    from .._vendor.lvkit.codegen.builder import build_result_class_name

    names = result_field_names(context.outputs, context.off_pane_outputs)
    schemas = {}
    unwired = {}
    for terminal in context.outputs + context.off_pane_outputs:
        if terminal.id not in names:
            continue
        edges = graph.incoming_edges(terminal.id)
        if (not edges and terminal.lv_type and terminal.default_value is None and not terminal.unwritable
                and (terminal.lv_type.kind == "array" or terminal.type_descriptor() == "Error")
                and all(n.kind in ("label", "constant") or n.node_type in ("prim", "aIndx", "cpdArith")
                        for n in graph.iter_nodes(terminal.id.rsplit("::", 1)[0]))):
            from .graph_rules import default_expression
            unwired[names[terminal.id]] = default_expression(terminal.lv_type, positional_clusters=True)
        if len(edges) != 1:
            continue
        source = graph.get_terminal(edges[0].terminal_id)
        schema = call_wire_coercion(source.lv_type if source else None, terminal.lv_type)
        if schema:
            schemas[names[terminal.id]] = schema
    if not schemas and not unwired:
        return False
    changed = False
    for ret in ast.walk(function):
        if not isinstance(ret, ast.Return) or not isinstance(ret.value, ast.Call):
            continue
        call = ret.value
        if not isinstance(call.func, ast.Name) or call.func.id != build_result_class_name(context.name):
            continue
        for field in call.keywords:
            if field.arg in unwired and isinstance(field.value, ast.Constant) and field.value.value is None:
                field.value = ast.parse(unwired[field.arg], mode="eval").body
                changed = True
            if field.arg in schemas:
                field.value = ast.Call(func=ast.parse("_front.coerce_shape", mode="eval").body,
                                       args=[field.value, ast.parse(repr(schemas[field.arg]), mode="eval").body],
                                       keywords=[])
                changed = True
    return changed


def _retain_nested_indicators(function, context, diagram, module_name):
    """An off-pane indicator written inside a frame retains its clone's last value."""
    from .._vendor.lvkit.codegen.ast_utils import result_field_names
    from .graph_rules import default_expression

    returned = function.body[-1]
    if not isinstance(returned, ast.Return) or not isinstance(returned.value, ast.Call):
        return
    nested = {t.get("uid") for d in ET.parse(diagram).iter() if d.get("class") == "diag" and d.tag != "root"
              for t in d.findall("nodeList/*[@class='sRN']/termList/*")}
    names = result_field_names(context.outputs, context.off_pane_outputs)
    values = {kw.arg: kw.value for kw in returned.value.keywords}
    for term in context.off_pane_outputs:
        uid = term.id.rsplit("::", 1)[-1]
        value = values.get(names.get(term.id))
        if (uid not in nested or not isinstance(value, ast.Name) or term.lv_type is None
                or term.lv_type.underlying_type not in ("Boolean", "NumInt32", "NumFloat32", "NumFloat64")):
            continue
        default = repr(term.default_value) if term.default_value is not None else default_expression(term.lv_type)
        cell = module_name + ":indicator_" + uid
        function.body.insert(0, ast.parse("{} = _front.read_vi_state({!r}, {})".format(value.id, cell, default)).body[0])
        function.body.insert(-1, ast.parse("_front.write_vi_state({!r}, {})".format(cell, value.id)).body[0])


def _connector_projection(context):
    def project(terminals):
        return tuple(_ConnectorTerminal(t.id, t.name, t.index, t.direction, t.is_error_cluster)
                     for t in terminals)

    return _ConnectorInterface(context.name, project(context.inputs), project(context.outputs),
                               project(context.off_pane_inputs), project(context.off_pane_outputs))


class GraphFrontendError(ValueError):
    def __init__(self, code, path, node, detail):
        self.diagnostic = {"code": code, "path": str(path), "node": node, "detail": detail}
        super().__init__("{} at {} [{}]: {}".format(code, path, node, detail))


def scalar_case_labels(xml, pane):
    """Bind literal integer labels on a single top-level Case to its wired input connector."""
    diagram = xml.find("root")
    selects = [n for n in xml.iter() if n.get("class") == "select"]
    if diagram is None or len(selects) != 1:
        return None
    case = selects[0]
    if not any(n.get("uid") == case.get("uid") for n in diagram.findall("nodeList/*")):
        return None
    ranges = case.find("SelectRangeArray32")
    if ranges is None or not len(ranges) or case.findall("SelectStringArray/*"):
        return None
    control_uid = case.find("caseSelDCO")
    control = next((n for n in case.iter() if n.get("class") == "caseSel" and control_uid is not None
                    and n.get("uid") == control_uid.get("uid")), None)
    selector_terms = control.findall("termList/*") if control is not None else []
    if not selector_terms:
        return None
    selector = selector_terms[-1].get("uid")
    inputs = {}
    integer_types = {"Num" + family + str(bits) for family in ("Int", "UInt") for bits in (8, 16, 32, 64)}
    for pin in pane:
        kind = pin.get("type") or {}
        encoding = kind.get("underlying_type") or (kind.get("numeric_format") or {}).get("encoding")
        if pin["direction"] == "input" and encoding in integer_types:
            inputs[pin["uid"].rsplit("::", 1)[-1]] = pin["arg_name"]
    names = []
    for signal in diagram.findall("signalList/*"):
        terms = [t.get("uid") for t in signal.findall("termList/*")]
        if terms and selector in terms[1:] and terms[0] in inputs:
            names.append(inputs[terms[0]])
    frames = [d.get("uid") for d in case.findall("diagramList/*")]
    if len(names) != 1 or not frames or not all(frames):
        return None
    labels = []
    try:
        default = int(case.findtext("SelectDefaultCase", "0"), 16)
        if not 0 <= default < len(frames):
            return None
        for row in ranges:
            if row.get("class") != "SelectorRange" or any(
                    int(row.findtext(key, "0")) for key in ("startRangeType", "endRangeType")):
                return None
            value = int(row.findtext("start", "0"))
            index = int(row.findtext("diagramIdx", "0"))
            if not 0 <= index < len(frames) or value != int(row.findtext("end", "0")):
                return None
            labels.append([value, frames[index]])
    except (ValueError, TypeError):
        return None
    if len({v for v, _ in labels}) != len(labels):
        return None
    return {"selector": names[0], "structure": case.get("uid"), "default_diagram": frames[default], "labels": labels}


def restore_panel_labels(pane, diagram, front):
    """Keep the saved display label when a typedef connector needs a generated public name."""
    pending = [pin for pin in pane if pin.get("label") == "connector_slot_" + str(pin["slot"])]
    if not pending:
        return
    terminals = {n.get("uid"): n.find("dco").get("uid") for n in diagram.iter()
                 if n.get("class") == "fPTerm" and n.find("dco") is not None}
    controls = {n.get("uid"): n for n in front.iter() if n.get("class") == "fPDCO"}
    for pin in pending:
        control = controls.get(terminals.get(pin["uid"].rsplit("::", 1)[-1]))
        if control is None:
            continue
        labels = [part.findtext("textRec/text") for part in control.findall("ddo/partsList/*")
                  if part.get("class") == "label" and part.findtext("partID") == "16"]
        if len(labels) == 1 and labels[0] and labels[0].startswith('"') and labels[0].endswith('"') and len(labels[0]) > 2:
            pin["label"] = labels[0][1:-1]


def unused_diagram_connections(xml):
    """Retain stored constants and incoming loop wires that have no executable consumer."""
    definitions = {item.get("uid"): item for item in xml.iter() if item.get("uid") and item.get("class")}
    connected = {}
    for diagram in xml.iter():
        if diagram.get("class") != "diag":
            continue
        for wire in diagram.findall("signalList/*"):
            ends = [t.get("uid") for t in wire.findall("termList/*")]
            for end in ends:
                connected[end] = (wire.get("uid"), ends)
    notes = []
    for diagram in xml.iter():
        if diagram.get("class") != "diag":
            continue
        for ref in diagram.findall("nodeList/*"):
            node = definitions.get(ref.get("uid"), ref)
            kind = node.get("class")
            if kind not in ("sRN", "forLoop", "whileLoop"):
                continue
            for term in node.findall("termList/*"):
                uid = term.get("uid")
                dco = term.find("dco")
                if dco is None or not uid:
                    continue
                dco = definitions.get(dco.get("uid"), dco)
                if kind == "sRN" and dco.get("class") == "bDConstDCO" and uid not in connected:
                    data = dco.findtext("ConstValue")
                    if data is not None:
                        notes.append("图 {} 中的常量端子 {} 未接线，类型 {}，保存字节 {}。".format(
                            diagram.get("uid"), uid, dco.findtext("typeDesc"), bytes.fromhex(data).hex()))
                elif kind in ("forLoop", "whileLoop") and dco.get("class") == "lpTun" and uid in connected:
                    members = [t.get("uid") for t in dco.findall("termList/*")]
                    wire, ends = connected[uid]
                    if len(members) == 2 and members[1] == uid and members[0] not in connected and uid in ends[1:]:
                        notes.append("图 {} 的接线 {} 从端子 {} 接入 {} {} 的外端子 {}，内端子 {} 未接线。".format(
                            diagram.get("uid"), wire, ends[0], kind, node.get("uid"), uid, members[0]))
    return notes


def nested_call_fixed_formats(call_pins, fixed_ids):
    rows = []
    for pin in call_pins:
        if pin["uid"] not in fixed_ids or not pin.get("callee"):
            continue
        queue = [(pin["type"], [])]
        for shape, path in queue:
            if path and shape.get("saved_fixed_format"):
                rows.append(dict(callee=pin["callee"], node=pin["node"], terminal=pin["uid"].rsplit("::", 1)[-1],
                                 direction=pin["direction"], slot=pin["slot"], path=path,
                                 format=shape["saved_fixed_format"]))
            if shape.get("element_type"):
                queue.append((shape["element_type"], path + ["元素"]))
            queue.extend((f["type"], path + [[i, f["name"]]]) for i, f in enumerate(shape.get("fields") or []))
    return rows


def external_call_pins(xml, call):
    """Bind configured packed-call slots to the caller's original terminal and wire IDs."""
    uid = call["call_uid"].rsplit("::", 1)[-1]
    node = next(n for n in xml.iter() if n.get("class") in ("iUse", "polyIUse") and n.get("uid") == uid)
    diagram = next(d for d in xml.iter() if d.get("class") == "diag"
                   and any(r.get("uid") == uid for r in d.findall("nodeList/*")))
    terminals = {t.get("uid"): t.find("dco") for t in node.findall("termList/*")}
    owners = {t.get("uid"): (n, t) for n in xml.iter() if n.get("class") in ("mux", "iUse")
              for t in n.findall("termList/*")}
    rows = []
    for wire in diagram.findall("signalList/*"):
        ends = [t.get("uid") for t in wire.findall("termList/*")]
        for index, term in enumerate(ends):
            if term not in terminals:
                continue
            dco = terminals[term]
            side = "output" if int(dco.findtext("objFlags", "0")) & 1 else "input"
            if (side == "output") != (index == 0) or len(ends) < 2:
                raise ValueError("External terminal direction differs from native wire")
            rows.append(dict(direction=side, slot=int(dco.findtext("paramIdx", "0")), terminal=term,
                             diagram=diagram.get("uid"), wire=wire.get("uid"), source=ends[0], sinks=ends[1:],
                             type_ref=dco.findtext("typeDesc")))
            peers = []
            for peer in (ends[1:] if side == "output" else ends[:1]):
                if peer not in owners:
                    continue
                owner, other = owners[peer]
                if owner.get("class") == "iUse":
                    peers.append(dict(node=owner.get("uid"), terminal=peer,
                                      member=owner.findtext("label/textRec/text", "").strip('"'),
                                      slot=int(other.findtext("dco/paramIdx", "0"))))
                elif owner.find("dcoAgg") is not None:
                    members = [r.get("uid") for r in owner.findall("dcoList/*")]
                    ref = other.find("dco").get("uid")
                    if ref in members:
                        peers.append(dict(node=owner.get("uid"), terminal=peer,
                                          aggregate=owner.find("termList/*").get("uid"), field=members.index(ref)))
            rows[-1]["peers"] = peers
    for side in ("input", "output"):
        if sorted(r["slot"] for r in rows if r["direction"] == side) != sorted(call["contract"][side + "s"]):
            raise ValueError("External contract differs from connected native slots")
    return sorted(rows, key=lambda row: (row["direction"], row["slot"]))


class DirectGraphFrontend:
    """One read over freshly loaded graphs and exact saved paths."""

    def __init__(self, *, vilib_root=None, library_roots=None, external_calls=None, connector_cache=None,
                 checkpoint=lambda: None):
        from .._vendor.lvkit import __version__

        if __version__ != "0.8.12":
            raise ValueError("Direct graph frontend is pinned to lvkit 0.8.12")
        self.checkpoint = checkpoint
        self.external_calls = external_calls or {}
        self.external_records = []
        self.vilib_root = Path(vilib_root).resolve() if vilib_root else None
        self.library_roots = library_roots or {}
        self._built = False
        self.graph = new_saved_graph()
        self.connector_cache = connector_cache
        self.contexts = {}
        self.xml = {}
        self.calls = {}
        self.sources = {}
        self.containers = {}
        self.derived_members = {}
        self.module_paths = {}

    def source_path(self, path):
        self.checkpoint()
        return Path(path).resolve()

    def load(self, path, *, connector_only=False):
        from .._vendor.lvkit.graph import LoadMode
        from .._vendor.lvkit.extractor import extract_vi_xml

        path = self.source_path(path)
        key = str(path)
        if key in self.contexts and (connector_only or key in self.xml):
            return key
        self.sources[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        identity = (key, self.sources[key])
        cache = self.connector_cache
        if connector_only and cache is not None and identity in cache:
            context = cache[identity]
            cache.move_to_end(identity)
            self._bind_module(key, context.name)
            self.contexts[key] = context
            return key
        key = self.graph.load_vi(path, mode=LoadMode.NONE)
        self.checkpoint()
        bd, fp, main = extract_vi_xml(path)
        self.xml[key] = (bd, fp, main)
        context = self.graph.get_vi_context(key)
        self._bind_module(key, context.name)
        for term in context.inputs + context.outputs:
            if not term.name:
                term.name = "connector_slot_" + str(term.index)
        self.contexts[key] = context
        # The disable parser reads activeDiag from the defining commentNode.
        # UID-only drawing references carry no frame selection.
        if cache is not None:
            cache[identity] = _connector_projection(context)
            cache.move_to_end(identity)
            if len(cache) > 512:
                cache.popitem(last=False)
        return key

    def _bind_module(self, key, name):
        module = self._module_entry(key, name)
        if module in self.module_paths and self.module_paths[module] != key:
            raise GraphFrontendError("MODULE_NAME_COLLISION", key, None, module)
        self.module_paths[module] = key

    def _module_entry(self, key, name):
        entry = _entry_name(key, name)
        root = self.library_roots.get("<extravilib>")
        path = Path(key)
        if root is None or root not in path.parents:
            return entry
        # Generated channel instances all export members such as Read.vi and Write.vi.
        # The saved relative library path identifies a member on other installations too.
        relative = path.relative_to(root).as_posix().casefold()
        suffix = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:16]
        return entry + "_extravilib_" + suffix

    def saved_reference_path(self, caller, tokens):
        from .._vendor.lvkit.parser.models import ParsedDependencyRef

        if not tokens:
            return None
        if len(tokens[0]) == 1 and tokens[0].isalpha():
            return Path(tokens[0] + ":/", *tokens[1:])
        if tokens[0] in self.library_roots and len(tokens) > 1:
            return self.library_roots[tokens[0]].joinpath(*tokens[1:])
        return ParsedDependencyRef(name=tokens[-1], path_tokens=tokens).resolve_against(
            Path(caller), vilib_root=self.vilib_root)

    def read_evidence_source(self, path):
        path = self.source_path(path)
        source = path.read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        if self.sources.setdefault(str(path), digest) != digest:
            raise GraphFrontendError("SOURCE_CHANGED", path, None, "saved evidence changed during graph build")
        return source

    def resolve_call(self, node):
        if node.id in self.calls:
            return self.calls[node.id]
        if node.node_type not in ("iUse", "polyIUse"):
            raise GraphFrontendError("DYNAMIC_CALL_UNSUPPORTED", node.vi_path, node.id, node.node_type)
        if not node.qualified_path:
            raise GraphFrontendError("SAVED_PATH_MISSING", node.vi_path, node.id, node.name)
        tokens = node.qualified_path.split("/")
        if any(part.casefold().endswith(".lvlibp") for part in tokens[:-1]):
            raise GraphFrontendError("PACKED_EXTERNAL_CONTRACT_REQUIRED", node.vi_path, node.id,
                                     "请在 external_calls 中配置打包库成员的连接板合同：" + node.qualified_path)
        if tokens[0] == "<vilib>" and self.vilib_root is None:
            raise GraphFrontendError("VILIB_ROOT_UNCONFIGURED", node.vi_path, node.id,
                                     "请在解析配置中指定对应 LabVIEW 安装的 vilib_root：" + node.qualified_path)
        path = self.saved_reference_path(node.vi_path, tokens)
        if path is None:
            raise GraphFrontendError("SAVED_CALLEE_UNAVAILABLE", node.vi_path, node.id, node.qualified_path)
        path = self.source_path(path)
        if not path.is_file():
            from .._vendor.lvkit.extractor import extract_llb, extract_vi_instance
            archive = next((p for p in path.parents if p.suffix.lower() == ".llb" and p.is_file()), None)
            embedded = path.parent == Path(node.vi_path) and path.parent.suffix.lower() == ".vi"
            if embedded:
                archive = path.parent
            if archive is not None:
                archive = self.source_path(archive)
                self.containers[str(archive)] = hashlib.sha256(archive.read_bytes()).hexdigest()
                member = path.relative_to(archive)
                extracted = extract_vi_instance(archive, member.name) if embedded else extract_llb(archive) / member
                path = self.source_path(extracted)
                if path.is_file():
                    self.derived_members[str(path)] = {"archive": str(archive), "member": str(member),
                        "archive_sha256": self.containers[str(archive)],
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if not path.is_file():
            if tokens[0] == "<vilib>":
                raise GraphFrontendError("VILIB_DEPENDENCY_MISSING", node.vi_path, node.id,
                                         "当前 LabVIEW 库中找不到依赖 {}（{}）".format(node.qualified_path, path))
            raise GraphFrontendError("SAVED_CALLEE_UNAVAILABLE", node.vi_path, node.id, str(path))
        key = self.load(path, connector_only=True)
        self.calls[node.id] = key
        return key

    def _call_fragment(self, node, ctx):
        from .._vendor.lvkit.codegen.ast_utils import parameter_names, result_field_names
        from .._vendor.lvkit.codegen.fragment import CodeFragment

        self.checkpoint()
        binding = self.external_calls.get(node.qualified_path)
        if binding is not None:
            slots = {t.index: t for t in node.terminals}
            inputs = [t for t in node.terminals if t.direction == "input" and ctx.is_wired(t.id)]
            outputs = [t for t in node.terminals if t.direction == "output" and ctx.is_wired(t.id)]
            if {t.index for t in inputs} != set(binding["inputs"]) or {t.index for t in outputs} != set(binding["outputs"]):
                raise GraphFrontendError("EXTERNAL_SLOT_MISMATCH", node.vi_path, node.id, node.qualified_path)
            variable = ctx.make_output_var("external_result", node.id)
            values = [ast.parse(ctx.resolve(slots[i].id), mode="eval").body for i in binding["inputs"]]
            statement = ast.Assign(targets=[ast.Name(id=variable, ctx=ast.Store())], value=ast.Call(func=ast.Name(id=binding["function"], ctx=ast.Load()), args=values, keywords=[]))
            self.external_records.append({"call_uid": node.id, "saved_path": node.qualified_path, "contract": binding})
            return CodeFragment(statements=[statement], bindings={slots[i].id: variable + "[" + str(n) + "]" for n, i in enumerate(binding["outputs"])}, imports={"from .runtime_support import " + binding["function"]})
        key = self.resolve_call(node)
        callee = self.contexts[key]
        function = self._module_entry(key, callee.name)
        variable = ctx.make_output_var(function + "_result", node.id)
        alias = "call_" + function
        inputs = list(callee.inputs)
        outputs = list(callee.outputs)
        input_names = parameter_names(inputs + list(callee.off_pane_inputs))
        output_names = result_field_names(outputs, callee.off_pane_outputs)
        slots = {(t.index, t.direction): t for t in node.terminals}
        keywords = []
        imports = {"from .{} import {} as {}".format(function, function, alias)}
        for terminal in inputs:
            if terminal.id not in input_names:
                raise GraphFrontendError("CALL_INTERFACE_UNSUPPORTED", node.vi_path, node.id, terminal.id)
            name = input_names[terminal.id]
            caller = slots.get((terminal.index, "input"))
            value = ctx.resolve(caller.id) if caller else None
            if caller and value is None and ctx.is_wired(caller.id):
                raise GraphFrontendError("CALL_INPUT_UNRESOLVED", node.vi_path, node.id, caller.id)
            if value is not None:
                incoming = ctx.graph.incoming_edges(caller.id)
                if len(incoming) == 1:
                    source = ctx.graph.get_terminal(incoming[0].terminal_id)
                    schema = call_wire_coercion(source.lv_type if source else None, caller.lv_type)
                    if schema:
                        value = "_front.coerce_shape({}, {!r})".format(value, schema)
                        imports.add(RUNTIME)
                keywords.append(ast.keyword(arg=name, value=ast.parse(value, mode="eval").body))
        bindings = {}
        for terminal in outputs:
            if terminal.id not in output_names:
                raise GraphFrontendError("CALL_INTERFACE_UNSUPPORTED", node.vi_path, node.id, terminal.id)
            name = output_names[terminal.id]
            caller = slots.get((terminal.index, "output"))
            if caller:
                bindings[caller.id] = variable + "." + name
        for terminal in node.terminals:
            if ctx.graph.terminal_is_wired(terminal.id) and (terminal.index, terminal.direction) not in {
                    (t.index, t.direction) for t in inputs + outputs}:
                raise GraphFrontendError("CALL_SLOT_UNBOUND", node.vi_path, node.id, str(terminal.index))
        caller = node.id.rsplit("::", 1)[-1]
        statement = ast.Assign(targets=[ast.Name(id=variable, ctx=ast.Store())],
                               value=ast.Call(func=ast.Name(id=alias, ctx=ast.Load()), args=[], keywords=keywords))
        statement.value._saved_call_uid = caller
        return CodeFragment(statements=[statement], bindings=bindings, imports=imports)

    @contextmanager
    def _rules(self):
        from .._vendor.lvkit.codegen import builder
        from .._vendor.lvkit.codegen.nodes import subvi
        from .._vendor.lvkit.models import Terminal
        from .._vendor.lvkit.parser import vi as parser_vi

        old_needs_errors = builder.needs_error_handling
        old_classifier = builder.classify_error_node
        original_decode = parser_vi._decode_element

        def render(value):
            if isinstance(value, dict):
                return "{" + ", ".join(repr(k) + ": " + render(v) for k, v in value.items()) + "}"
            if isinstance(value, list):
                return "[" + ", ".join(render(v) for v in value) + "]"
            return value if isinstance(value, str) else repr(value)

        def decode(data, elem_type):
            if elem_type is not None and elem_type.measure_flavor == "TimeStamp" and len(data) >= 16:
                stamp = (int.from_bytes(data[:8], "big", signed=True), int.from_bytes(data[8:16], "big"))
                return repr(stamp), 16, stamp
            shown, size, structured = original_decode(data, elem_type)
            if isinstance(structured, (dict, list)):
                shown = render(structured)
            return shown, size, structured

        original_error_property = Terminal.is_error_cluster
        original = subvi.generate
        try:
            builder.needs_error_handling = lambda nodes, ctx: False
            builder.classify_error_node = lambda node: builder.ErrorHandlingPattern.NONE
            parser_vi._decode_element = decode
            Terminal.is_error_cluster = property(lambda terminal: False)
            subvi.generate = self._call_fragment
            yield
        finally:
            subvi.generate = original
            Terminal.is_error_cluster = original_error_property
            parser_vi._decode_element = original_decode
            builder.needs_error_handling = old_needs_errors
            builder.classify_error_node = old_classifier

    @contextmanager
    def _build_ownership(self):
        # Rule hooks temporarily replace module functions and must have one owner.
        self.checkpoint()
        while not _BUILD_LOCK.acquire(timeout=0.02):
            self.checkpoint()
        try:
            self.checkpoint()
            yield
        finally:
            _BUILD_LOCK.release()

    def build(self, path):
        try:
            with self._build_ownership(), self._rules():
                return self._build_once(path)
        except GraphFrontendError:
            raise
        except Exception as error:
            failure = GraphFrontendError("GRAPH_LOWERING_FAILED", path, getattr(error, "node_id", None),
                                         type(error).__name__ + ": " + str(error))
            intent = getattr(error, "execution_intent", None)
            if intent is not None:
                failure.diagnostic["execution_intent"] = intent
            raise failure from error

    def _initial_indicator_reads(self, key, context):
        if self.sources[key] != _SYSTEM_MODEL_SOURCE:
            return {}
        from .._vendor.lvkit.graph.models import LocalVariableNode
        from .graph_rules import cluster_constant

        # This VI reads the connector indicator before updating its model type,
        # version and sample rate. The other fields come from its saved template.
        reference = self.graph.get_graph_node(key + "::2403")
        indicator = next((term for term in context.outputs if term.id == key + "::2395"), None)
        if (not isinstance(reference, LocalVariableNode) or reference.is_write or indicator is None
                or reference.control_terminal_id != indicator.id or len(reference.terminals) != 1
                or indicator.default_value is None or indicator.unwritable or not indicator.lv_type
                or indicator.lv_type.kind != "cluster"):
            raise ValueError("Incomplete saved system model indicator template")
        return {reference.terminals[0].id: cluster_constant(indicator.lv_type, indicator.default_value)}

    def _build_once(self, path):
        from .._vendor.lvkit.codegen import builder
        from .._vendor.lvkit.codegen.ast_utils import parameter_names, result_field_names, to_function_name
        from .._vendor.lvkit.graph.models import Reentrancy
        from .class_evidence import SavedClassValues
        from .error_codegen import details_panel_module

        if self._built:
            raise GraphFrontendError("SESSION_ALREADY_USED", path, None, "create a fresh frontend per root VI")
        self._built = True
        key = self.load(path)
        context = self.contexts[key]
        if context.properties.is_global_vi:
            # The lvkit global builder emits declarations without an executable function.
            controls = self.graph.get_graph_node(key).terminals
            labels = [term.name for term in controls if term.name]
            raise GraphFrontendError("GLOBAL_STATE_MODEL_REQUIRED", path, None,
                                     "Global VI declares {} shared controls: {}. "
                                     "Caller reads and writes require shared state.".format(
                                         len(controls), ", ".join(labels)))
        bd, fp, main = self.xml[key]
        saved = SavedNumericTypes.read(main, bd, retain_wide_types=True)
        class_values = SavedClassValues(key, main, self.saved_reference_path, self.read_evidence_source)
        captured = []
        original = builder.optimize_module

        def capture(tree):
            tree = original(tree)
            captured.append(copy.deepcopy(tree))
            return tree

        # The AST is freshly assembled from graph nodes in this call. It is
        # transient; no candidate archive or historical lowering is consulted.
        tree = details_panel_module(self.sources[key], context)
        uses_host_panel = tree is not None
        if tree is None:
            builder.optimize_module = capture
            try:
                indicator_reads = self._initial_indicator_reads(key, context)
                with numeric_generation(saved), graph_rules(saved, main, class_values, bd, indicator_reads):
                    builder.build_module(context, key, graph=self.graph)
            finally:
                builder.optimize_module = original
            tree = captured[-1]
        self.checkpoint()
        entry_name = self._module_entry(key, context.name)
        preallocated = self.graph.get_vi_properties(key).execution.reentrancy == Reentrancy.PREALLOCATED_CLONE
        first_call = any(getattr(n, "prim_id", None) == 1083 for n in self.graph.iter_nodes(key))
        scope = _SavedExecutionScope(entry_name, preallocated, first_call or self.sources[key] in _PREALLOCATED_STATE_SOURCES)
        tree = scope.visit(_FreshControlFlow().visit(tree))
        for item in ast.walk(tree):
            if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and item.func.attr in ("placeholder", "not_implemented"):
                raise GraphFrontendError("UNIMPLEMENTED_PRIMITIVE", key, None, ast.dump(item))
        ast.fix_missing_locations(tree)
        tree.body = [n for n in tree.body if not (isinstance(n, ast.If) and
                     isinstance(n.test, ast.Name) and n.test.id == "TYPE_CHECKING")]
        for function in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
            if function.args.kwonlyargs:
                if any(value is None for value in function.args.kw_defaults):
                    raise GraphFrontendError("REQUIRED_PANEL_PARAMETER", key, function.name, "missing default")
                function.args.args.extend(function.args.kwonlyargs)
                function.args.defaults.extend(function.args.kw_defaults)
                function.args.kwonlyargs = []
                function.args.kw_defaults = []
        from .aggregate_evidence import waveform_layout
        from .graph_rules import cluster_constant, saved_literal
        input_names = parameter_names(context.inputs + context.off_pane_inputs)
        for function in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == to_function_name(context.name)):
            _restore_scalar_parameter_defaults(function, context.inputs + context.off_pane_inputs, input_names, fp)
            function.name = entry_name
            if preallocated and scope.uses_runtime:
                _retain_nested_indicators(function, context, bd, entry_name)
            if not uses_host_panel and _coerce_indicator_writes(function, self.graph, context):
                if not any(isinstance(n, ast.ImportFrom) and n.module is None and any(a.asname == "_front" for a in n.names) for n in tree.body):
                    tree.body.insert(0, ast.parse(RUNTIME).body[0])
            initialized = set()
            for term in context.inputs + context.off_pane_inputs:
                typ = term.lv_type
                if typ is None or term.id in initialized:
                    continue
                initialized.add(term.id)
                name = input_names[term.id]
                if typ.kind in ("array", "cluster") or waveform_layout(typ) is not None:
                    if term.unwritable:
                        raise GraphFrontendError("SAVED_DEFAULT_INCOMPLETE", key, term.id, term.name)
                    default = term.default_value
                    if typ.kind == "array":
                        if default is None:
                            continue
                        try:
                            default = saved_literal(default) if isinstance(default, str) else default
                            value = cluster_constant(typ, default)
                        except (ValueError, TypeError, IndexError, KeyError, SyntaxError) as exc:
                            raise GraphFrontendError("SAVED_DEFAULT_INCOMPLETE", key, term.id, term.name) from exc
                        if not default:
                            continue
                    else:
                        value = cluster_constant(typ, default)
                    if not any(isinstance(n, ast.ImportFrom) and n.module is None and any(a.asname == "_front" for a in n.names) for n in tree.body):
                        tree.body.insert(0, ast.parse("from . import graph_runtime as _front").body[0])
                elif typ.measure_flavor == "TimeStamp":
                    value = repr(saved_literal(term.default_value) if term.default_value else (0, 0))
                elif typ.underlying_type == "Path" and term.default_value:
                    value = "Path({!r})".format(saved_literal(term.default_value))
                    if not any(isinstance(n, ast.ImportFrom) and n.module == "pathlib" and
                               any(a.name == "Path" and not a.asname for a in n.names) for n in tree.body):
                        tree.body.insert(0, ast.parse("from pathlib import Path").body[0])
                else:
                    continue
                replacement = ast.parse(name + " = " + value + " if " + name + " is None else " + name).body[0]
                if typ.kind == "array":
                    fallback = ast.dump(ast.parse(name + " = " + name + " or []").body[0])
                    existing = next((i for i, stmt in enumerate(function.body) if ast.dump(stmt) == fallback), None)
                    if existing is not None:
                        function.body[existing] = replacement
                        continue
                function.body.insert(0, replacement)
        pane = []
        for direction, terminals, names in (
                ("input", context.inputs + context.off_pane_inputs,
                 parameter_names(context.inputs + context.off_pane_inputs)),
                ("output", context.outputs + context.off_pane_outputs,
                 result_field_names(context.outputs, context.off_pane_outputs))):
            on_pane = context.inputs if direction == "input" else context.outputs
            for term in terminals:
                if term.id not in names:
                    raise GraphFrontendError("CONNECTOR_NOT_EMITTED", key, term.id, term.name)
                name = names[term.id]
                pane.append({"arg_name": name, "label": term.name, "direction": direction,
                             "slot": term.index if term in on_pane else None, "uid": term.id,
                             "type": asdict(term.lv_type) if term.lv_type else None})
                if term in on_pane and term.wiring_rule in (1, 2, 3):
                    pane[-1]["wiring_rule"] = {1: "required", 2: "recommended", 3: "optional"}[term.wiring_rule]
        native_xml = ET.parse(bd).getroot()
        call_pins = []
        for node in native_xml.iter():
            if node.get("class") not in ("iUse", "polyIUse"):
                continue
            for term in node.findall("termList/*"):
                type_ref = term.findtext("dco/typeDesc")
                if type_ref:
                    terminal = self.graph.get_terminal(key + "::" + term.get("uid"))
                    if terminal is not None and terminal.lv_type is not None:
                        dco = term.find("dco")
                        callee = self.calls.get(key + "::" + node.get("uid"))
                        call_pins.append(dict(uid=terminal.id, type=asdict(terminal.lv_type), call_type_ref=type_ref,
                            node=node.get("uid"), callee=Path(callee).name if callee else None,
                            slot=int(dco.findtext("paramIdx", "0")),
                            direction="output" if int(dco.findtext("objFlags", "0")) & 1 else "input"))
        fixed_term_types = enrich_panel_fixed_types(pane, main, bd, fp, call_pins)
        call_fixed_ids = {pin["uid"] for pin in call_pins if pin["uid"] in fixed_term_types}
        records = [{"call_uid": uid, "callee": target, "frame_scope": "enabled"}
                   for uid, target in self.calls.items() if uid.startswith(key + "::")]
        record = {"sha256": self.sources[key], "module": entry_name,
                  "archive_sources": self.containers,
                  "calls": records, "external_calls": self.external_records, "producer": "fresh lvkit graph traversal",
                  "diagram_sha256": hashlib.sha256(bd.read_bytes()).hexdigest(),
                  "wire_count": len(context.data_flow), "terminal_count": len(context.terminals)}
        unused = unused_diagram_connections(native_xml)
        if unused:
            record["unused_connections"] = unused
        disable_frames = []
        for definition in native_xml.iter():
            if definition.get("class") != "commentNode":
                continue
            uid = definition.get("uid")
            node = self.graph.get_graph_node(key + "::" + uid)
            frames = definition.findall("diagramList/*")
            active = int(definition.findtext("activeDiag", "0"), 16)
            if node is None or node.active_frame != active or not 0 <= active < len(frames):
                raise GraphFrontendError("DISABLE_FRAME_UNRESOLVED", key, uid, "saved active diagram differs")
            disable_frames.append(dict(node=uid, index=active, diagram=frames[active].get("uid"),
                                       diagrams=[frame.get("uid") for frame in frames]))
        if disable_frames:
            record["disable_frames"] = disable_frames
        if any(pin["label"] == "connector_slot_" + str(pin["slot"]) for pin in pane):
            restore_panel_labels(pane, native_xml, ET.parse(fp).getroot())
        record["external_calls"] = [dict(call, pins=external_call_pins(native_xml, call))
                                    for call in self.external_records if call["call_uid"].startswith(key + "::")]
        call_formats = nested_call_fixed_formats(call_pins, call_fixed_ids)
        if call_formats:
            record["call_fixed_formats"] = call_formats
        native_labels = scalar_case_labels(native_xml, pane)
        if native_labels:
            record["scalar_case_labels"] = native_labels
        reads_chain = any(isinstance(item, ast.Attribute) and item.attr == "call_chain"
                          and isinstance(item.value, ast.Name) and item.value.id == "_front"
                          for item in ast.walk(tree))
        if scope.uses_runtime or reads_chain:
            record["saved_execution_scope"] = True
            record["call_chain_name"] = self.graph.get_graph_node(key).display_name
        error_services = {"error_description": "ni_error_catalog", "show_help": "labview_help_viewer",
                          "show_saved_panel": "saved_error_dialog_host"}
        services = {error_services[item.func.attr] for item in ast.walk(tree)
                    if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                    and isinstance(item.func.value, ast.Name) and item.func.value.id == "_errors"
                    and item.func.attr in error_services}
        for item in ast.walk(tree):
            if not (isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                    and isinstance(item.func.value, ast.Name)):
                continue
            if item.func.value.id == "_front" and item.func.attr == "open_saved_vi_reference":
                services.add("saved_vi_reference_host")
            if item.func.value.id == "_analysis" and item.func.attr == "gauss":
                services.add("ni_gauss_provider")
            if (item.func.value.id == "_shared_variable" and item.args
                    and isinstance(item.args[0], ast.Constant) and item.args[0].value is not None):
                services.add("network_shared_variable_host")
        if services:
            record["runtime_requirements"] = sorted(services)
        from .saved_graph_ir import saved_type
        from ..ir.type_codec import type_to_dict
        type_pool, terminal_types = {}, {}
        for reference in context.terminals:
            terminal = self.graph.get_terminal(reference.id)
            shape = fixed_term_types.get(reference.id)
            if shape is None and terminal is not None and terminal.lv_type:
                shape = asdict(terminal.lv_type)
            typ = saved_type(shape)
            uid = reference.id.rsplit("::", 1)[-1]
            if uid in saved.fixed:
                typ = saved_type(("numeric", "FixedPoint"))
                width, integer_bits, signed = saved.fixed[uid]
                typ.numeric_format.update(encoding="FixedPoint", width=width,
                                          integer_bits=integer_bits, signed=signed)
                if uid in saved.quantizers:
                    rounding, overflow = saved.quantizers[uid]
                    typ.numeric_format.update(rounding=rounding, overflow=overflow)
            description = type_to_dict(typ)
            evidence = "saved_vctp_dco" if uid in saved.fixed else "lvkit_terminal"
            if reference.id in fixed_term_types:
                evidence = "saved_vctp_call" if reference.id in call_fixed_ids else "saved_vctp_panel"
            disabled = self.graph.disabled_types.get(reference.id)
            if disabled is not None and uid not in saved.fixed:
                description, evidence = disabled
            identity = hashlib.sha256(json.dumps(description, sort_keys=True).encode("utf-8")).hexdigest()
            type_pool.setdefault(identity, description)
            terminal_types[reference.id] = {"type_id": identity, "evidence": evidence,
                                            "resolved": description["kind"] != "Unknown"}
            if disabled is not None:
                terminal_types[reference.id]["frame_scope"] = "disabled"
        record.update(terminal_types=terminal_types, type_pool=type_pool)
        if hashlib.sha256(Path(key).read_bytes()).hexdigest() != self.sources[key]:
            raise GraphFrontendError("SOURCE_CHANGED", key, None, "source changed during graph build")
        module = build_saved_graph_module(key, record, tree, pane, source_sha256=self.sources[key])
        module.body[0].attrs["provenance_scope"] = (
            "saved panel connector and hash-qualified host operation" if uses_host_panel
            else "fresh saved graph traversal; no previous lowering program")
        return module


class _SavedExecutionScope(ast.NodeTransformer):
    """Represent the qualified preallocated VIs' saved clone state as IR calls."""

    def __init__(self, module, preallocated, known_source):
        self.module = module
        self.preallocated = preallocated
        self.known_source = known_source
        self.cells = {}
        self.uses_runtime = False

    def visit_Module(self, node):
        uses_clone_state = any(isinstance(item, ast.Attribute) and isinstance(item.value, ast.Name)
                               and item.value.id == "_analysis" and item.attr in
                               ("gauss", "iir_filter", "fir_filter", "uniform_white_noise")
                               for item in ast.walk(node))
        if self.preallocated and (uses_clone_state or self.known_source):
            kept = []
            for item in node.body:
                if (isinstance(item, ast.Assign) and len(item.targets) == 1
                        and isinstance(item.targets[0], ast.Name)
                        and item.targets[0].id.startswith(("_lv_state_", "_lv_first_call_"))
                        and isinstance(item.value, ast.Constant)):
                    name = item.targets[0].id
                    uid = name.rsplit("_", 1)[-1]
                    self.cells[name] = ("first_call_" if name.startswith("_lv_first_call_") else "shift_") + uid, item.value
                else:
                    kept.append(item)
            node.body = kept
        self.generic_visit(node)
        if self.uses_runtime and not any(isinstance(item, ast.ImportFrom) and item.module is None
                                         and any(alias.asname == "_front" for alias in item.names)
                                         for item in node.body):
            node.body.append(ast.parse("from . import graph_runtime as _front").body[0])
        return node

    def runtime_call(self, method, *args, keywords=None):
        self.uses_runtime = True
        return ast.Call(func=ast.Attribute(value=ast.Name(id="_front", ctx=ast.Load()),
                                          attr=method, ctx=ast.Load()),
                        args=list(args), keywords=keywords or [])

    def visit_Call(self, node):
        self.generic_visit(node)
        uid = getattr(node, "_saved_call_uid", None)
        if uid is not None:
            return self.runtime_call("call_saved_vi", node.func, ast.Constant(value=self.module + ":" + uid),
                                     *node.args, keywords=node.keywords)
        return node

    def visit_Global(self, node):
        node.names = [name for name in node.names if name not in self.cells]
        return node if node.names else None

    def visit_Name(self, node):
        if node.id in self.cells and isinstance(node.ctx, ast.Load):
            cell, default = self.cells[node.id]
            return self.runtime_call("read_vi_state", ast.Constant(value=self.module + ":" + cell), copy.deepcopy(default))
        return node

    def visit_Assign(self, node):
        self.generic_visit(node)
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id in self.cells:
            cell, _ = self.cells[node.targets[0].id]
            return ast.Expr(value=self.runtime_call("write_vi_state", ast.Constant(value=self.module + ":" + cell), node.value))
        return node


class _FreshControlFlow(ast.NodeTransformer):
    """Normalize finite saved Case alternatives into ordinary ordered IR branches."""

    def __init__(self):
        self.serial = 0

    def visit_Name(self, node):
        # Some saved Boolean tunnel bindings reach the AST as Name nodes.
        if node.id in ("True", "False", "None") and isinstance(node.ctx, ast.Load):
            value = {"True": True, "False": False, "None": None}[node.id]
            return ast.copy_location(ast.Constant(value=value), node)
        return node

    def visit_Match(self, node):
        self.serial += 1
        name = "_saved_selector_" + str(self.serial)
        selector = ast.Name(id=name, ctx=ast.Load())
        assignment = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=node.subject)

        def condition(pattern):
            kind = type(pattern).__name__
            if kind == "MatchValue":
                return ast.Compare(left=copy.deepcopy(selector), ops=[ast.Eq()], comparators=[pattern.value])
            if kind == "MatchSingleton":
                return ast.Compare(left=copy.deepcopy(selector), ops=[ast.Is()], comparators=[ast.Constant(value=pattern.value)])
            if kind == "MatchOr":
                return ast.BoolOp(op=ast.Or(), values=[condition(p) for p in pattern.patterns])
            if kind == "MatchAs" and pattern.pattern is None:
                return ast.Constant(value=True)
            raise ValueError("Unsupported saved Case pattern: " + kind)

        tail = []
        for case in reversed(node.cases):
            test = condition(case.pattern)
            if case.guard is not None:
                guard = copy.deepcopy(case.guard)
                bound = getattr(case.pattern, "name", None)
                for item in ast.walk(guard):
                    if isinstance(item, ast.Name) and item.id == bound:
                        item.id = name
                test = ast.BoolOp(op=ast.And(), values=[test, guard])
            elif getattr(case.pattern, "name", None):
                raise ValueError("Unqualified saved Case capture")
            body = []
            for statement in case.body:
                transformed = self.visit(statement)
                body.extend(transformed if isinstance(transformed, list) else [transformed])
            tail = [ast.If(test=test, body=body, orelse=tail)]
        return [assignment] + tail
