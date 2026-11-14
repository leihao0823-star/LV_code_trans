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

from .lvkit_numeric_codegen import SavedNumericTypes, numeric_generation
from .saved_graph_ir import build_saved_graph_module
from .graph_rules import graph_rules
from .graph_type_evidence import new_saved_graph


_ConnectorTerminal = namedtuple("_ConnectorTerminal", "id name index direction is_error_cluster")
_ConnectorInterface = namedtuple("_ConnectorInterface", "name inputs outputs off_pane_inputs off_pane_outputs")
_BUILD_LOCK = RLock()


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


class DirectGraphFrontend:
    """One read over freshly loaded graphs and exact saved paths."""

    def __init__(self, *, vilib_root=None, external_calls=None, connector_cache=None,
                 checkpoint=lambda: None):
        from .._vendor.lvkit import __version__

        if __version__ != "0.8.12":
            raise ValueError("Direct graph frontend is pinned to lvkit 0.8.12")
        self.checkpoint = checkpoint
        self.external_calls = external_calls or {}
        self.external_records = []
        self.vilib_root = Path(vilib_root).resolve() if vilib_root else None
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

    def load(self, path, *, connector_only=False):
        from .._vendor.lvkit.graph import LoadMode
        from .._vendor.lvkit.extractor import extract_vi_xml

        self.checkpoint()
        path = Path(path).resolve(strict=True)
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
        # An omitted heap integer is its zero default, not the visible frame.
        root = ET.parse(bd).getroot()
        for item in root.iter():
            uid = item.get("uid")
            if not uid:
                continue
            try:
                node = self.graph.get_graph_node(key + "::" + uid)
            except KeyError:
                continue
            if node is not None and hasattr(node, "active_frame") and item.find("activeDiag") is None:
                node.active_frame = 0
        if cache is not None:
            cache[identity] = _connector_projection(context)
            cache.move_to_end(identity)
            if len(cache) > 512:
                cache.popitem(last=False)
        return key

    def _bind_module(self, key, name):
        from .._vendor.lvkit.codegen.ast_utils import to_function_name

        module = to_function_name(name)
        if module in self.module_paths and self.module_paths[module] != key:
            raise GraphFrontendError("MODULE_NAME_COLLISION", key, None, module)
        self.module_paths[module] = key

    def resolve_call(self, node):
        from .._vendor.lvkit.parser.models import ParsedDependencyRef

        if node.id in self.calls:
            return self.calls[node.id]
        if node.node_type not in ("iUse", "polyIUse"):
            raise GraphFrontendError("DYNAMIC_CALL_UNSUPPORTED", node.vi_path, node.id, node.node_type)
        if not node.qualified_path:
            raise GraphFrontendError("SAVED_PATH_MISSING", node.vi_path, node.id, node.name)
        ref = ParsedDependencyRef(name=node.qualified_name or node.name,
                                  path_tokens=node.qualified_path.split("/"))
        tokens = ref.path_tokens
        if len(tokens[0]) == 1 and tokens[0].isalpha():
            path = Path(tokens[0] + ":/", *tokens[1:])
        else:
            path = ref.resolve_against(Path(node.vi_path),
                vilib_root=self.vilib_root)
        if path is not None and not path.is_file():
            from .._vendor.lvkit.extractor import extract_llb
            archive = next((p for p in path.parents if p.suffix.lower() == ".llb" and p.is_file()), None)
            if archive is not None:
                self.containers[str(archive)] = hashlib.sha256(archive.read_bytes()).hexdigest()
                member = path.relative_to(archive)
                path = (extract_llb(archive) / member).resolve()
                self.derived_members[str(path)] = {"archive": str(archive), "member": str(member),
                    "archive_sha256": self.containers[str(archive)],
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if path is None or not path.is_file():
            raise GraphFrontendError("SAVED_CALLEE_UNAVAILABLE", node.vi_path, node.id, str(path))
        key = self.load(path, connector_only=True)
        self.calls[node.id] = key
        return key

    def _call_fragment(self, node, ctx):
        from .._vendor.lvkit.codegen.ast_utils import parameter_names, result_field_names, to_function_name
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
        function = to_function_name(callee.name)
        variable = ctx.make_output_var(function + "_result", node.id)
        alias = "call_" + function
        inputs = list(callee.inputs)
        outputs = list(callee.outputs)
        input_names = parameter_names(inputs + list(callee.off_pane_inputs))
        output_names = result_field_names(outputs, callee.off_pane_outputs)
        slots = {(t.index, t.direction): t for t in node.terminals}
        keywords = []
        for terminal in inputs:
            if terminal.id not in input_names:
                raise GraphFrontendError("CALL_INTERFACE_UNSUPPORTED", node.vi_path, node.id, terminal.id)
            name = input_names[terminal.id]
            caller = slots.get((terminal.index, "input"))
            value = ctx.resolve(caller.id) if caller else None
            if caller and value is None and ctx.is_wired(caller.id):
                raise GraphFrontendError("CALL_INPUT_UNRESOLVED", node.vi_path, node.id, caller.id)
            if value is not None:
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
        statement = ast.Assign(targets=[ast.Name(id=variable, ctx=ast.Store())],
                               value=ast.Call(func=ast.Name(id=alias, ctx=ast.Load()), args=[], keywords=keywords))
        return CodeFragment(statements=[statement], bindings=bindings,
                            imports={"from .{} import {} as {}".format(function, function, alias)})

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

        def decode(*args, **kwargs):
            shown, size, structured = original_decode(*args, **kwargs)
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
            raise GraphFrontendError("GRAPH_LOWERING_FAILED", path, None,
                                     type(error).__name__ + ": " + str(error)) from error

    def _build_once(self, path):
        from .._vendor.lvkit.codegen import builder
        from .._vendor.lvkit.codegen.ast_utils import parameter_names, result_field_names, to_function_name

        if self._built:
            raise GraphFrontendError("SESSION_ALREADY_USED", path, None, "create a fresh frontend per root VI")
        self._built = True
        key = self.load(path)
        context = self.contexts[key]
        bd, fp, main = self.xml[key]
        saved = SavedNumericTypes.read(main, bd, retain_wide_types=True)
        captured = []
        original = builder.optimize_module

        def capture(tree):
            tree = original(tree)
            captured.append(copy.deepcopy(tree))
            return tree

        # The AST is freshly assembled from graph nodes in this call. It is
        # transient; no candidate archive or historical lowering is consulted.
        builder.optimize_module = capture
        try:
            with numeric_generation(saved), graph_rules(saved):
                builder.build_module(context, key, graph=self.graph)
        finally:
            builder.optimize_module = original
        self.checkpoint()
        tree = _FreshControlFlow().visit(captured[-1])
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
        from .graph_rules import cluster_constant
        input_names = parameter_names(context.inputs + context.off_pane_inputs)
        for function in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == to_function_name(context.name)):
            for term in context.inputs + context.off_pane_inputs:
                if term.lv_type and term.lv_type.kind == "cluster":
                    name = input_names[term.id]
                    if term.unwritable:
                        raise GraphFrontendError("SAVED_DEFAULT_INCOMPLETE", key, term.id, term.name)
                    value = cluster_constant(term.lv_type, term.default_value)
                    function.body[0:0] = ast.parse(name + " = " + value + " if " + name + " is None else " + name).body
                    if not any(isinstance(n, ast.ImportFrom) and n.module is None and any(a.asname == "_front" for a in n.names) for n in tree.body):
                        tree.body.insert(0, ast.parse("from . import graph_runtime as _front").body[0])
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
        records = [{"call_uid": uid, "callee": target, "frame_scope": "enabled"}
                   for uid, target in self.calls.items() if uid.startswith(key + "::")]
        record = {"sha256": self.sources[key], "module": to_function_name(context.name),
                  "archive_sources": self.containers,
                  "calls": records, "external_calls": self.external_records, "producer": "fresh lvkit graph traversal",
                  "diagram_sha256": hashlib.sha256(bd.read_bytes()).hexdigest(),
                  "wire_count": len(context.data_flow), "terminal_count": len(context.terminals)}
        from .saved_graph_ir import saved_type
        from ..ir.type_codec import type_to_dict
        type_pool, terminal_types = {}, {}
        for reference in context.terminals:
            terminal = self.graph.get_terminal(reference.id)
            typ = saved_type(asdict(terminal.lv_type) if terminal is not None and terminal.lv_type else None)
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
        module.body[0].attrs["provenance_scope"] = "fresh saved graph traversal; no previous lowering program"
        return module


class _FreshControlFlow(ast.NodeTransformer):
    """Normalize finite saved Case alternatives into ordinary ordered IR branches."""

    def __init__(self):
        self.serial = 0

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
