"""Failure-atomic SDK merge preparation; no code execution or new type semantics."""
from __future__ import annotations

import ast
from dataclasses import fields
import keyword
import re
import symtable


TABLES = ("subvi_signatures", "enums", "clusters", "helper_functions",
          "converted_functions", "converted_python")
_DYNAMIC = frozenset(("eval", "exec", "globals", "locals", "vars", "__import__", "__builtins__"))


class SDKMergeError(ValueError):
    """A merge cannot safely account for its incoming material."""

    def __init__(self, code):
        self.code = code
        super().__init__("SDK merge rejected: " + code)


def _require(ok, code):
    if not ok:
        raise SDKMergeError(code)


def _mentions(text, names):
    return isinstance(text, str) and any(re.search(r"\b" + re.escape(name) + r"\b", text) for name in names)


def _namespace_aliases(tree):
    aliases = set()

    def declared_globals(body):
        names, pending = set(), list(body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Global):
                names.update(node.names)
            pending.extend(ast.iter_child_nodes(node))
        return names

    def scope(body, globals_):
        pending = list(body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope(node.body, declared_globals(node.body))
                continue
            if isinstance(node, ast.Import):
                for item in node.names:
                    bound = item.asname or item.name.split(".")[0]
                    if (globals_ is None or bound in globals_) and (
                            "sdk" in item.name.split(".") or item.name in ("enums", "dataclasses")):
                        aliases.add(bound)
            elif isinstance(node, ast.ImportFrom):
                if "sdk" in (node.module or "").split(".") or node.level:
                    for item in node.names:
                        bound = item.asname or item.name
                        if item.name in ("enums", "dataclasses") and (globals_ is None or bound in globals_):
                            aliases.add(bound)
            pending.extend(ast.iter_child_nodes(node))
    scope(tree.body, None)
    return aliases


class _References(ast.NodeVisitor):
    """Resolve lexical names with Python's symbol tables; edit original spans."""

    def __init__(self, code, renamed, tree, active_ranges=None, dynamic_only=False):
        self.code, self.renamed = code, renamed
        self.active_ranges = active_ranges
        self.dynamic_only = dynamic_only
        self.namespace_aliases = _namespace_aliases(tree)
        self.root = self.table = symtable.symtable(code, "<sdk-merge>", "exec")
        self.module_writes = set()
        pending = [self.root]
        while pending:
            table = pending.pop()
            self.module_writes.update(symbol.get_name() for symbol in table.get_symbols()
                                      if (table is self.root or symbol.is_global())
                                      and (symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()))
            pending.extend(table.get_children())
        self.lines = code.splitlines(keepends=True)
        self.offsets = [0]
        for line in self.lines:
            self.offsets.append(self.offsets[-1] + len(line))
        self.edits = []
        self.scopes = [self.root]
        self.visit(tree)

    def _enabled(self, node):
        if self.active_ranges is None:
            return True
        start, _end = self._span(node)
        return any(left <= start < right for left, right in self.active_ranges)

    def _global(self, name):
        try:
            symbol = self.table.lookup(name)
        except KeyError:
            symbol = None
        if self.table is not self.root and symbol is not None and not symbol.is_global():
            return False
        _require(name not in self.module_writes, "ambiguous_module_binding")
        return True

    def _target_available(self, name):
        _require(name not in self.module_writes, "renamed_reference_captured")
        for scope in reversed(self.scopes):
            if scope is not self.table and scope.get_type() == "class":
                continue  # Class locals do not form a method closure.
            try:
                symbol = scope.lookup(name)
            except KeyError:
                continue
            _require(not (symbol.is_local() or symbol.is_free() or symbol.is_nonlocal()
                          or symbol.is_imported() or symbol.is_assigned() or symbol.is_namespace()),
                     "renamed_reference_captured")
            if symbol.is_global():
                break
        try:
            root = self.root.lookup(name)
        except KeyError:
            return
        _require(not (root.is_assigned() or root.is_imported() or root.is_namespace()),
                 "renamed_reference_captured")

    def _span(self, node):
        def offset(line, column):
            text = self.lines[line - 1].encode("utf-8")[:column].decode("utf-8")
            return self.offsets[line - 1] + len(text)
        return offset(node.lineno, node.col_offset), offset(node.end_lineno, node.end_col_offset)

    def _builtin_global(self, name):
        try:
            symbol = self.table.lookup(name)
        except KeyError:
            symbol = None
        return self.table is self.root or symbol is None or symbol.is_global()

    def visit_Name(self, node):
        if not self._enabled(node) or not isinstance(node.ctx, ast.Load):
            return
        _require(node.id not in _DYNAMIC or not self._builtin_global(node.id), "dynamic_sdk_binding")
        if self.dynamic_only or node.id not in self.renamed:
            return
        if self.table.get_type() == "class":
            symbol = self.table.lookup(node.id)
            _require(not symbol.is_local(), "ambiguous_class_binding")
        if self._global(node.id):
            self._target_available(self.renamed[node.id])
            start, end = self._span(node)
            _require(self.code[start:end] == node.id, "unsupported_source_span")
            self.edits.append((start, end, self.renamed[node.id]))

    def visit_Attribute(self, node):
        if not self.dynamic_only and self._enabled(node) and node.attr in self.renamed:
            root = node.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in self.namespace_aliases:
                try:
                    symbol = self.table.lookup(root.id)
                except KeyError:
                    symbol = None
                _require(self.table is not self.root and symbol is not None and not symbol.is_global(),
                         "ambiguous_sdk_namespace_reference")
        self.generic_visit(node)

    def visit_Global(self, node):
        if not self._enabled(node) or self.dynamic_only:
            return
        for name in set(node.names).intersection(self.renamed):
            symbol = self.table.lookup(name)
            _require(not symbol.is_assigned() and not symbol.is_imported(), "global_sdk_write")

    def visit_Call(self, node):
        if not self._enabled(node):
            return
        if not self.dynamic_only and isinstance(node.func, ast.Name):
            if node.func.id in ("getattr", "setattr", "delattr") and len(node.args) > 1:
                argument = node.args[1]
                _require(not isinstance(argument, ast.Constant)
                         or argument.value not in self.renamed, "dynamic_sdk_attribute")
        self.generic_visit(node)

    def visit_Import(self, node):
        if not self._enabled(node):
            return
        for alias in node.names:
            _require(alias.name != "builtins", "dynamic_sdk_binding")
            if self.dynamic_only:
                continue
            bound = alias.asname or alias.name.split(".")[0]
            _require(bound not in self.renamed
                     and "sdk" not in alias.name.split(".")
                     and alias.name not in ("enums", "dataclasses"),
                     "ambiguous_sdk_import")

    def visit_ImportFrom(self, node):
        if not self._enabled(node):
            return
        _require(node.module != "builtins" or not any(alias.name in _DYNAMIC or alias.name == "*"
                                                     for alias in node.names), "dynamic_sdk_binding")
        if self.dynamic_only:
            return
        _require("sdk" not in (node.module or "").split(".")
                 and not (node.level and node.module in (None, "enums", "dataclasses")),
                 "ambiguous_sdk_import")
        _require(all(alias.name != "*" and alias.name not in self.renamed
                     and alias.asname not in self.renamed for alias in node.names),
                 "ambiguous_sdk_import")

    def _annotation(self, node):
        if node is not None and self._enabled(node):
            for item in ast.walk(node):
                _require(self.dynamic_only or not isinstance(item, ast.Constant)
                         or not isinstance(item.value, str)
                         or not _mentions(item.value, self.renamed), "string_type_reference")
            self.visit(node)

    def _scope(self, node, name, body):
        tables = [child for child in self.table.get_children()
                  if child.get_name() == name and child.get_lineno() == node.lineno]
        if len(tables) > 1 and isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            bound = {part.id for generator in node.generators for part in ast.walk(generator.target)
                     if isinstance(part, ast.Name)}
            tables = [table for table in tables
                      if {symbol.get_name() for symbol in table.get_symbols()
                          if symbol.is_local() and not symbol.is_parameter()} == bound]
        _require(len(tables) == 1, "ambiguous_lexical_scope")
        previous, self.table = self.table, tables[0]
        self.scopes.append(self.table)
        try:
            for item in body:
                self.visit(item)
        finally:
            self.scopes.pop()
            self.table = previous

    def _function(self, node):
        if not self._enabled(node):
            return
        for decorator in node.decorator_list:
            self.visit(decorator)
        args = node.args
        for value in args.defaults + [v for v in args.kw_defaults if v is not None]:
            self.visit(value)
        for argument in args.posonlyargs + args.args + args.kwonlyargs + [
                v for v in (args.vararg, args.kwarg) if v is not None]:
            self._annotation(argument.annotation)
        self._annotation(node.returns)
        self._scope(node, node.name, node.body)

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Lambda(self, node):
        if not self._enabled(node):
            return
        for value in node.args.defaults + [v for v in node.args.kw_defaults if v is not None]:
            self.visit(value)
        self._scope(node, "lambda", [node.body])

    def visit_ClassDef(self, node):
        if not self._enabled(node):
            return
        for value in node.bases + node.decorator_list + [k.value for k in node.keywords]:
            self.visit(value)
        self._scope(node, node.name, node.body)

    def visit_AnnAssign(self, node):
        if not self._enabled(node):
            return
        self.visit(node.target)
        self._annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def _comprehension(self, node):
        if not self._enabled(node):
            return
        self.visit(node.generators[0].iter)
        body = []
        for index, generator in enumerate(node.generators):
            if index:
                body.append(generator.iter)
            body.extend(generator.ifs)
        if isinstance(node, ast.DictComp):
            body.extend([node.key, node.value])
            name = "dictcomp"
        else:
            body.append(node.elt)
            name = {ast.ListComp: "listcomp", ast.SetComp: "setcomp",
                    ast.GeneratorExp: "genexpr"}[type(node)]
        self._scope(node, name, body)

    visit_ListComp = _comprehension
    visit_SetComp = _comprehension
    visit_DictComp = _comprehension
    visit_GeneratorExp = _comprehension


def rewrite(code, renamed):
    if not code or not renamed:
        return code
    _require(type(code) is str and type(renamed) is dict, "invalid_rewrite_material")
    _require(all(type(old) is str and type(new) is str
                 and old.isidentifier() and new.isidentifier()
                 and not keyword.iskeyword(old) and not keyword.iskeyword(new)
                 for old, new in renamed.items()), "invalid_type_name")
    try:
        tree = ast.parse(code)
        references = _References(code, renamed, tree)
        for start, end, name in sorted(references.edits, reverse=True):
            code = code[:start] + name + code[end:]
        ast.parse(code)
        return code
    except (SyntaxError, UnicodeError, RecursionError) as exc:
        raise SDKMergeError("unparsed_rename_source") from exc


def _clone(value):
    """Copy known inert records without invoking user copy/serialization hooks."""
    from .library import ParamSignature, SubVISignature
    memo, active = {}, set()

    def visit(item):
        kind = type(item)
        if item is None or kind in (str, bool, int, float):
            return item
        _require(kind in (dict, list, tuple, ParamSignature, SubVISignature),
                 "unsupported_sdk_material")
        identity = id(item)
        _require(identity not in active, "cyclic_sdk_material")
        if identity in memo:
            return memo[identity]
        active.add(identity)
        try:
            if kind is dict:
                _require(all(type(key) is str for key in item), "unsupported_sdk_key")
                result = {key: visit(child) for key, child in item.items()}
            elif kind in (list, tuple):
                result = [visit(child) for child in item]
                if kind is tuple:
                    result = tuple(result)
            else:
                names = [field.name for field in fields(kind)]
                _require(set(vars(item)) == set(names), "unsupported_sdk_record")
                result = kind(**{name: visit(vars(item)[name]) for name in names})
            memo[identity] = result
            return result
        finally:
            active.remove(identity)
    try:
        return visit(value)
    except RecursionError as exc:
        raise SDKMergeError("deep_sdk_material") from exc


def _rewrite_helpers(existing, incoming, renamed):
    if not renamed or not incoming:
        return incoming
    combined, ranges, offset = [], {}, 0
    final = {**existing, **incoming}
    for key in sorted(final):
        code = final[key]
        _require(type(code) is str, "unsupported_sdk_code")
        combined.append(code)
        if key in incoming:
            ranges[key] = (offset, offset + len(code))
        offset += len(code) + 2
    source = "\n\n".join(combined)
    try:
        tree = ast.parse(source)
        if any(isinstance(node, ast.Name) and node.id in _DYNAMIC
               or isinstance(node, ast.Import) and any(alias.name == "builtins" for alias in node.names)
               or isinstance(node, ast.ImportFrom) and node.module == "builtins"
               for node in ast.walk(tree)):
            _References(source, renamed, tree, dynamic_only=True)
        references = _References(source, renamed, tree, list(ranges.values()))
        result = {}
        for key, (left, right) in ranges.items():
            code = source[left:right]
            for start, end, name in sorted(references.edits, reverse=True):
                if left <= start < right:
                    _require(end <= right, "cross_block_source_span")
                    code = code[:start-left] + name + code[end-left:]
            ast.parse(code)
            result[key] = code
        return result
    except (SyntaxError, UnicodeError, RecursionError) as exc:
        raise SDKMergeError("unparsed_rename_source") from exc


def _builtin_type(name):
    from ..ir.types import LvTypeKind
    names = {kind.value.upper() for kind in LvTypeKind}
    return isinstance(name, str) and name.upper() in names | {
        "F64", "F32", "BOOL", "STRING", "PATH", "ARRAY", "ANY", "U16", "U8", "I16", "I8"}


def _type_reference(value, renamed):
    _require(_builtin_type(value) or not _mentions(value, renamed), "unmodelled_named_type")


def _snapshots(signature, incoming, mappings):
    for kind, mapping in mappings.items():
        snapshots = getattr(signature, kind)
        _require(type(snapshots) is dict, "unsupported_signature_snapshot")
        result = {}
        for name, value in snapshots.items():
            target = mapping.get(name, name)
            if target != name:
                _require(name in getattr(incoming, kind)
                         and value == getattr(incoming, kind)[name], "ambiguous_signature_snapshot")
            _require(target not in result or result[target] == value, "signature_snapshot_collision")
            result[target] = value
        setattr(signature, kind, result)
    for parameter in signature.params + signature.returns:
        _type_reference(parameter.type_name, {**mappings["enums"], **mappings["clusters"]})
    for fields_ in signature.clusters.values():
        for type_name in fields_.values():
            _type_reference(type_name, {**mappings["enums"], **mappings["clusters"]})


def _ir_references(ir, renamed):
    """Check actual executable fields; provenance and user labels are not code."""
    if not renamed or type(ir) is not dict:
        return
    local_names = set()
    for key in ("params", "returns", "terminals", "panel_terminals"):
        for item in ir.get(key, []):
            if type(item) is dict:
                _type_reference(item.get("type"), renamed)
                if type(item.get("name")) is str:
                    local_names.add(item["name"])
    # A stored scalar module can still reach the legacy C backend. Only the
    # established declared composite route makes both emitters ignore raw text.
    terminals = ir.get("terminals", []) + ir.get("panel_terminals", [])
    composite = any((item.get("type_details", {}).get("kind") if type(item.get("type_details")) is dict
                     else item.get("type")) in ("Array", "Timestamp", "Waveform")
                    for item in terminals if type(item) is dict)
    legacy_text = not (ir.get("interface_status") == "declared"
                       and ir.get("dataflow_status") == "complete" and composite)
    nodes, pending = [], list(ir.get("body", []))
    while pending:
        node = pending.pop()
        _require(type(node) is dict and type(node.get("attrs", {})) is dict,
                 "unsupported_executable_ir")
        nodes.append(node)
        attrs = node.get("attrs", {})
        for key in ("target", "targets"):
            value = attrs.get(key)
            if type(value) is str:
                local_names.add(value)
            elif type(value) is list:
                local_names.update(name for name in value if type(name) is str)
        for record in attrs.get("states", []) + attrs.get("outputs", []):
            if type(record) is dict and type(record.get("target")) is str:
                local_names.add(record["target"])
        if type(attrs.get("struct_id")) is str:
            local_names.add("index_" + attrs["struct_id"])
        pending.extend(node.get("children", []))

    def unchanged_text(text):
        if not _mentions(text, renamed):
            return True
        names = sorted(name for name in local_names
                       if name.isidentifier() and not keyword.iskeyword(name))
        scoped = "def _sdk_ir_scope({}):\n".format(", ".join(names))
        scoped += "".join("    " + line + "\n" for line in text.splitlines())
        return rewrite(scoped, renamed) == scoped

    def expression(value):
        if value is None:
            return
        _require(type(value) is dict, "unsupported_ir_expression")
        if value.get("op") == "symbol" and value.get("name") in renamed:
            _require(value["name"] in local_names, "unmodelled_ir_expression_reference")
        for argument in value.get("args", []):
            expression(argument)

    for node in nodes:
        attrs = node.get("attrs", {})
        for key in ("enum_name", "cluster_name"):
            _require(attrs.get(key) not in renamed, "unmodelled_ir_type_reference")
        if legacy_text and node.get("kind") not in ("comment", "function"):
            for key in ("value", "text", "condition"):
                text = attrs.get(key)
                if _mentions(text, renamed):
                    _require(unchanged_text(text), "unmodelled_ir_code_reference")
        expression(attrs.get("expression"))
        expression(attrs.get("selector_expression"))
        for bound in attrs.get("bounds", []):
            expression(bound)
        for state in attrs.get("states", []):
            expression(state.get("initial"))
        call = attrs.get("call_expression")
        if type(call) is dict:
            _require(call.get("function") not in renamed, "unmodelled_ir_call_reference")
            for argument in call.get("args", []):
                expression(argument)
        if legacy_text and node.get("kind") not in ("comment", "function"):
            text = node.get("source_line")
            if _mentions(text, renamed):
                _require(unchanged_text(text), "unmodelled_ir_source_reference")
    for value in ir.get("execution_outputs", {}).values():
        expression(value)


def prepare(destination, incoming):
    """Build detached tables and a report without changing either SDK or owner."""
    from .library import SDKLibrary, MergeReport, SubVISignature
    _require(type(destination) is SDKLibrary and type(incoming) is SDKLibrary,
             "unsupported_sdk_kind")
    for sdk in (destination, incoming):
        _require(all(type(getattr(sdk, name)) is dict for name in TABLES), "unsupported_sdk_table")
    prior = {name: getattr(destination, name) for name in TABLES}
    work = SDKLibrary(**_clone(prior))
    other = SDKLibrary(**_clone({name: getattr(incoming, name) for name in TABLES}))
    for table in (other.converted_python, other.helper_functions):
        _require(all(type(code) is str for code in table.values()), "unsupported_sdk_code")
    report, mappings = MergeReport(), {"enums": {}, "clusters": {}}
    for kind, method, count, category in (
            ("enums", work.merge_enum, "added_enums", "enum"),
            ("clusters", work.merge_cluster, "added_clusters", "cluster")):
        for name, definition in getattr(other, kind).items():
            before = set(getattr(work, kind))
            target = method(name, definition)
            if target != name:
                mappings[kind][name] = target
                _require(name not in report.renamed or report.renamed[name] == target,
                         "ambiguous_type_namespace")
                report.renamed[name] = target
                report.conflicts.append({"kind": category, "name": name,
                                         "resolution": "renamed:" + target})
            if target not in before:
                setattr(report, count, getattr(report, count) + 1)
    for name in set(other.enums).intersection(other.clusters):
        _require(mappings["enums"].get(name, name) == mappings["clusters"].get(name, name),
                 "ambiguous_type_namespace")
    # No currently supported cluster type grammar denotes arbitrary SDK names.
    for definition in other.clusters.values():
        for type_name in definition.values():
            _type_reference(type_name, report.renamed)
    for key, signature in other.subvi_signatures.items():
        _require(type(signature) is SubVISignature, "unsupported_sdk_signature")
        _snapshots(signature, incoming, mappings)
        existing = work.subvi_signatures.get(key)
        if existing is None:
            work.subvi_signatures[key] = signature
            report.added_signatures += 1
        elif existing != signature:
            report.conflicts.append({"kind": "signature", "name": key, "resolution": "kept_existing"})
    for key, ir in other.converted_functions.items():
        existing = work.converted_functions.get(key)
        if existing is None:
            _ir_references(ir, report.renamed)
            work.converted_functions[key] = ir
            code = other.converted_python.get(key)
            if code is not None:
                rewritten = rewrite(code, report.renamed)
                report.rewritten_code += int(rewritten != code)
                work.converted_python[key] = rewritten
            report.added_functions += 1
        elif existing != ir:
            report.conflicts.append({"kind": "function", "name": key, "resolution": "kept_existing"})
    # These blocks are exported as one module; preflight the same final scope
    # before editing only incoming blocks. Existing-winner code stays unchanged.
    incoming_helpers = {key: code for key, code in other.helper_functions.items()
                        if key not in work.helper_functions}
    rewritten_helpers = _rewrite_helpers(work.helper_functions, incoming_helpers, report.renamed)
    for key, code in other.helper_functions.items():
        if key not in work.helper_functions:
            rewritten = rewritten_helpers[key]
            report.rewritten_code += int(rewritten != code)
            work.helper_functions[key] = rewritten
        elif work.helper_functions[key] != code:
            report.conflicts.append({"kind": "helper", "name": key, "resolution": "kept_existing"})
    # Existing-wins records are the same objects; only new incoming records detach.
    for name in TABLES:
        table = getattr(work, name)
        for key, value in prior[name].items():
            if key in table and table[key] == value:
                table[key] = value
    return {name: getattr(work, name) for name in TABLES}, report
