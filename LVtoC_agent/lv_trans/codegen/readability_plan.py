"""Shared naming policy applied only to emitted, resolved local identifiers.

Raw IR identities are never rewritten: lowering must see unavailable wires and
Advisor APIs before any presentation name is considered.
"""
from __future__ import annotations

import ast
import io
import keyword
import re
import tokenize
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..ir.nodes import IrNodeKind
from ..ir.optimize import optimize
from ..semantic.document import SemanticDocument
from ..types.naming import vi_to_function_name
from ..types.type_system import terminal_py_name, terminal_to_c
from .artifact_contract import (GeneratedArtifactContract, c_local_names, c_tokens,
                                candidate_violations, comments, digest, python_locals,
                                python_tree)

NAMING_POLICY_VERSION = 4
FORMATTING_POLICY_VERSION = 1
READABILITY_SCHEMA_VERSION = 1
_GENERATED = re.compile(r"^(?:ter_|reg_|Tunnel_|tunnel_|wire_)", re.I)
_C_RESERVED = set("auto break case char const continue default do double else enum extern float for goto if inline int long register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while _Bool _Complex _Imaginary".split())
_RESERVED = set(keyword.kwlist) | _C_RESERVED | set("self math random time Path struct os Any List Enum range len int float bool list dict set tuple sum min max abs print NotImplementedError".split())


class SymbolRole(str, Enum):
    INPUT = "input"
    OUTPUT = "output"
    RESULT = "value"
    CALL_RESULT = "call_result"
    LOOP_INDEX = "index"
    SHIFT_REGISTER = "state"
    TUNNEL = "tunnel_value"
    TEMPORARY = "temporary"


@dataclass(frozen=True)
class SymbolIdentity:
    vi_identity: str
    structure: str
    role: str
    original: str

    @property
    def stable_id(self):
        return digest(asdict(self))[:16]


@dataclass
class PlannedName:
    identity: SymbolIdentity
    canonical: str
    source: str
    confidence: float
    scope: str
    python: str
    c: str
    locked: bool = False
    collision: bool = False


@dataclass
class NamePlan:
    symbols: list = field(default_factory=list)
    diagnostics: list = field(default_factory=list)
    policy_version: int = NAMING_POLICY_VERSION

    @property
    def fingerprint(self):
        return digest([self.policy_version, [asdict(s) for s in self.symbols]])

    def mapping(self, target):
        return {s.identity.original: getattr(s, target) for s in self.symbols if not s.locked}

    def emit(self, source, target):
        """Token-position edits, restricted to proven local Name references.

        Unsupported scopes are left unchanged and reported, never guessed. Comments,
        literals, member fields, public names and raw lowering data are not replaced.
        """
        requested = self.mapping(target)
        mapping = dict(requested)

        def finish(result, reason, skipped=False, edits=0, applied_names=()):
            applied = set(applied_names) if not skipped else set()
            unchanged = {old for old, new in mapping.items() if old == new} if not skipped else set()
            symbols = [{"original": old, "planned": new,
                        "status": "applied" if old in applied else "unchanged" if old in unchanged else "skipped",
                        "reason": ("verified local token emission" if old in applied else
                                   "already named" if old in unchanged else reason if skipped else
                                   "no editable local token or destination already occupied")}
                       for old, new in requested.items()]
            diagnostic = _source_pass("name_plan", source, result, target, reason, skipped, edits)
            diagnostic["symbols"] = symbols
            diagnostic["policy_version"] = self.policy_version
            return result, diagnostic

        try:
            if target == "python":
                tree = python_tree(source)
                fn, local_names = python_locals(tree)
                mapping = {k: v for k, v in mapping.items() if k in local_names}
                occupied = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
                mapping = {k: v for k, v in mapping.items() if v not in occupied or v == k}
                # AST column offsets are UTF-8 bytes, tokenize uses character columns.
                lines = source.splitlines(True)
                positions = {}
                for n in (n for statement in fn.body for n in ast.walk(statement)):
                    if isinstance(n, ast.Name) and n.id in mapping:
                        col = len(lines[n.lineno - 1].encode("utf-8")[:n.col_offset].decode("utf-8"))
                        positions[(n.lineno, col)] = mapping[n.id]
                edits = []
                offsets = [0]
                for line in lines:
                    offsets.append(offsets[-1] + len(line))
                for token in tokenize.generate_tokens(io.StringIO(source).readline):
                    if token.type == tokenize.NAME and token.start in positions:
                        edits.append((offsets[token.start[0] - 1] + token.start[1],
                                      offsets[token.end[0] - 1] + token.end[1], positions[token.start]))
            else:
                locals_ = c_local_names(source)
                tokens = c_tokens(source)
                occupied = {t for k, t, _, _ in tokens if k == "id"}
                mapping = {k: v for k, v in mapping.items() if k in locals_ and (v not in occupied or v == k)}
                edits = [(start, end, mapping[text]) for kind, text, start, end in tokens
                         if kind == "id" and text in mapping]
            result = source
            for start, end, text in reversed(edits):
                result = result[:start] + text + result[end:]
            if candidate_violations(source, result, target):
                return finish(source, "unsupported or non-alpha emission", skipped=True)
            edits_count = sum(source[start:end] != text for start, end, text in edits)
            return finish(result, "resolved local token emission" if edits_count else "no eligible local rename",
                          edits=edits_count,
                          applied_names={source[start:end] for start, end, text in edits
                                         if source[start:end] != text})
        except (SyntaxError, ValueError, TypeError, tokenize.TokenError):
            return finish(source, "unsupported emitted scope or syntax", skipped=True)


@dataclass
class PreparedCodegen:
    module: object
    subvis: list
    name_plan: NamePlan
    contract: GeneratedArtifactContract
    pass_diagnostics: list = field(default_factory=list)


def _ident(text):
    value = re.sub(r"[^a-zA-Z0-9_]", "_", str(text)).strip("_").lower() or "value"
    if value[0].isdigit():
        value = "value_" + value
    if value in _RESERVED:
        value += "_value"
    return value


def _path_identity(path):
    return str(Path(path).resolve()).replace("\\", "/").casefold()


def _verified_result_names(node, sdk):
    """Use positional metadata actually produced by the parser/SDK, not hints."""
    attrs = node.attrs
    targets = attrs.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(t, str) for t in targets):
        return {}, None
    if node.kind == IrNodeKind.CLUSTER_UNBUNDLE and attrs.get("op") == "cluster_get":
        fields = attrs.get("fields")
        if (attrs.get("source") and isinstance(fields, list) and len(fields) == len(targets)
                and len(set(targets)) == len(targets)
                and all(isinstance(f, str) and f.strip() for f in fields)):
            return dict(zip(targets, fields)), "cluster_field"
        return {}, "cluster fields/targets lack an unambiguous ordered correspondence"
    if node.kind != IrNodeKind.CALL or attrs.get("call_kind") != "subvi":
        return {}, None
    if sdk is None:
        return {}, "SDK signature evidence not supplied"
    if not attrs.get("resolved") or not attrs.get("callee_fn") or attrs.get("index_suffix"):
        return {}, "unresolved or indexed SubVI result"
    path = attrs.get("subvi_path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        return {}, "SubVI path is not absolute"
    # get_subvi_signature deliberately falls back to a stem match. That is useful
    # for lowering, but insufficient evidence for semantic naming of return slots.
    signatures = [sig for sig in sdk.subvi_signatures.values()
                  if isinstance(sig.path, str) and Path(sig.path).is_absolute()
                  and _path_identity(sig.path) == _path_identity(path)]
    if not signatures:
        return {}, "no exact-path SDK signature"
    ordered = [tuple(p.name for p in sig.returns) for sig in signatures]
    if (any(names != ordered[0] for names in ordered) or len(ordered[0]) != len(targets)
            or len(set(targets)) != len(targets)
            or not all(isinstance(n, str) and n.strip() for n in ordered[0])):
        return {}, "ambiguous SDK signature or return slot count mismatch"
    return dict(zip(targets, ordered[0])), "subvi_return"


def _ir_metrics(module):
    counts = {"nodes": 0, "empty_raw": 0, "comments": 0, "self_assignments": 0}
    def visit(nodes):
        for node in nodes:
            counts["nodes"] += 1
            counts["comments"] += int(node.kind == IrNodeKind.COMMENT)
            counts["empty_raw"] += int(node.kind == IrNodeKind.RAW and not str(
                node.attrs.get("text") or node.source_line or "").strip())
            counts["self_assignments"] += int(node.kind == IrNodeKind.ASSIGN
                and bool(node.attrs.get("target")) and node.attrs.get("target") == node.attrs.get("value"))
            visit(node.children)
    visit(module.body)
    return counts


def prepare_codegen(module, subvis, sdk=None):
    from ..types.variable_namer import VariableNamer

    if module.interface_status == "failed":
        raise ValueError("invalid connector interface: " + "; ".join(module.interface_diagnostics))
    from ..ir.source_ledger import validate_module
    source_ledger = validate_module(module)
    if source_ledger is not None and subvis:
        raise ValueError('source text profile does not support external generated dependencies')
    prepared = optimize(module)
    validate_module(prepared, required=source_ledger is not None)
    plan = NamePlan()
    vi_identity = str(Path(module.vi_path)).replace("\\", "/").casefold()
    locked = {terminal_py_name(t) for t in module.terminals}
    locked |= {p.split(":", 1)[0].split("=", 1)[0].strip() for p in module.pseudo_params}
    locked |= {vi_to_function_name(Path(module.vi_path), target) for target in (TargetLanguage.PYTHON, TargetLanguage.C)}
    locked |= {r.function_name for r in subvis}
    candidates = []

    namer = VariableNamer()
    namer.load_semantic(SemanticDocument(module.vi_path, module.vi_name, bindings=module.semantic_bindings))
    bindings = {b.id: b for b in module.semantic_bindings if getattr(b, "id", None)}
    from .typed_naming import typed_name_hints
    typed_names = typed_name_hints(prepared)

    def visit(nodes, scope="root"):
        for node in nodes:
            if node.kind == IrNodeKind.COMMENT:
                continue
            attrs = node.attrs
            # Structural/source identity, never a mutable node-array offset.
            structural = str(attrs.get("struct_id") or attrs.get("structure_id") or attrs.get("id") or
                             digest([node.kind.value, node.source_line, attrs.get("condition"),
                                     attrs.get("target")])[:12])
            node_scope = scope + "/" + structural
            role = SymbolRole.CALL_RESULT if node.kind == IrNodeKind.CALL else SymbolRole.RESULT
            values = []
            for key in ("target", "targets"):
                value = attrs.get(key)
                if isinstance(value, str):
                    values.extend((v.strip(), role, False) for v in value.split(","))
                elif isinstance(value, list):
                    values.extend((v, role, False) for v in value if isinstance(v, str))
            canonical = (attrs.get("canonical_control_flow") is True and attrs.get("role") == "structure"
                         and attrs.get("struct_id") and node.kind in (IrNodeKind.FOR, IrNodeKind.WHILE, IrNodeKind.CASE))
            if canonical:
                if node.kind == IrNodeKind.FOR and attrs.get("struct_type") == "ForLoop":
                    # Both emitters derive this binding from the verified struct_id.
                    values.append(("i_" + str(attrs["struct_id"]).lower(), SymbolRole.LOOP_INDEX, True))
                for record in attrs.get("shift_registers") or []:
                    if isinstance(record, dict) and record.get("initial"):
                        values.append((record.get("register"), SymbolRole.SHIFT_REGISTER, False))
                for record in attrs.get("outputs") or []:
                    if isinstance(record, dict) and record.get("expression"):
                        values.append((record.get("target"), SymbolRole.TUNNEL, False))
                for record in attrs.get("inputs") or []:
                    if (node.kind == IrNodeKind.FOR and isinstance(record, dict) and record.get("indexed")
                            and record.get("source") and isinstance(record.get("tunnel"), str)):
                        # Python lowers indexed input tunnels to this local, not the
                        # original diagram tunnel (which must stay visible to lowering).
                        values.append(("item_" + record["tunnel"].split("_", 1)[-1], SymbolRole.TUNNEL, True))
                values.extend((v, SymbolRole.TUNNEL, False) for v in attrs.get("append_targets") or [])
            if (node.kind == IrNodeKind.SHIFT_REGISTER and attrs.get("phase") == "writeback"
                    and attrs.get("structure_id") and attrs.get("value")):
                values.append((attrs.get("register"), SymbolRole.SHIFT_REGISTER, False))
            verified, evidence = _verified_result_names(node, sdk)
            if evidence and not verified:
                plan.diagnostics.append({"scope": node_scope, "reason": evidence, "status": "skipped"})
            for raw, raw_role, synthetic in values:
                if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z_]\w*", raw):
                    continue
                name = verified.get(raw)
                origin, confidence, priority = evidence, 1.0, 0
                if raw in typed_names and (_GENERATED.match(raw) or raw[:1].isupper()):
                    name, origin, confidence, priority = typed_names[raw], "typed_operation", 1.0, 0
                if not name:
                    # A node-wide annotation cannot identify several independent outputs.
                    annotated_node = node if len({v[0] for v in values if isinstance(v[0], str)}) == 1 else None
                    name = namer.get_name(raw, expr=str(attrs.get("value", "")), ir_node=annotated_node)
                    binding = bindings.get(raw)
                    if annotated_node and node.semantic_name == name and node.confidence >= 0.7:
                        origin, confidence, priority = "semantic", node.confidence, 1
                    elif binding and binding.semantic_name == name and binding.confidence >= 0.7:
                        origin, confidence, priority = "semantic", binding.confidence, 1
                    else:
                        origin, priority = "rule", 2
                if not name or _GENERATED.match(name) or name.startswith("tmp_"):
                    name, origin = None, "role"
                    priority = 3 if raw_role in (SymbolRole.LOOP_INDEX, SymbolRole.SHIFT_REGISTER, SymbolRole.TUNNEL) else 4
                candidates.append((raw, node_scope, raw_role, node, name, origin, confidence, priority, synthetic))
            visit(node.children, node_scope)
    visit(prepared.body)
    used = set(_RESERVED) | locked | {item[0] for item in candidates}
    # Reservation only: never modify textual IR expressions or attributes.
    for item in candidates:
        used.update(re.findall(r"\b[A-Za-z_]\w*\b", str(item[3].attrs)))
    seen = set()
    for raw, scope, role, node, name, origin, confidence, _, synthetic in sorted(
            candidates, key=lambda item: (item[0], item[7], item[1], item[4] or "")):
        if raw in seen:
            continue
        seen.add(raw)
        identity = SymbolIdentity(vi_identity, scope, role.value, raw)
        typed_local = raw in typed_names and raw[:1].isupper()
        is_locked = raw in locked or (not _GENERATED.match(raw) and not synthetic and not typed_local)
        collision = False
        if is_locked:
            name, origin, confidence = raw, "public" if raw in locked else "existing", 1.0
        else:
            name = _ident(name or role.value + "_" + identity.stable_id[:6])
            if name in used and name != raw:
                if origin == "typed_operation":
                    base, ordinal = name, 2
                    while name in used:
                        name = base + "_" + str(ordinal)
                        ordinal += 1
                else:
                    name += "_" + identity.stable_id[:6]
                collision = True
            while name in used and name != raw:
                name += "_value"
            used.add(name)
        plan.symbols.append(PlannedName(identity, name, origin, confidence, scope, name, name, is_locked, collision))
    parameters = [(terminal_py_name(t), t.direction.name) for t in module.terminals]
    python_params = [p[0] for p in parameters if p[1] == "INPUT"]
    if not python_params:
        python_params = ([p.split(":", 1)[0].split("=", 1)[0].strip() for p in module.pseudo_params]
                         or [p[0] for p in parameters if p[1] != "OUTPUT"])
    c_parameters = [terminal_to_c(t) for t in module.terminals]
    contract = GeneratedArtifactContract(
        vi_to_function_name(Path(module.vi_path), TargetLanguage.PYTHON), parameters,
        [p[0] for p in parameters if p[1] == "OUTPUT"], [r.function_name for r in subvis], module.mode,
        python_parameters=python_params, c_parameters=c_parameters)
    before, after = _ir_metrics(module), _ir_metrics(prepared)
    return PreparedCodegen(prepared, list(subvis), plan, contract,
                           [{"pass": "normalize", "applied": before["nodes"] - after["nodes"],
                             "changed": prepared != module, "skipped": False,
                             "reason": "empty RAW and proven local self-assignments only; unknown reads retained",
                             "metric_domain": "ir", "before": before, "after": after,
                             "delta": {key: after[key] - value for key, value in before.items()}}])


def _source_pass(name, before_source, after_source, target, reason, skipped=False, applied=0):
    def metrics(source):
        report = measure_readability(source, target)
        return {"generated_identifier_references": report["naming"]["generated_identifier_references"],
                "max_identifier_length": report["naming"]["max_identifier_length"],
                **report["structure"],
                "explanatory_comments": report["comments"]["explanatory"],
                "lowering_comments": report["comments"]["lowering"]}
    before, after = metrics(before_source), metrics(after_source)
    return {"pass": name, "changed": before_source != after_source, "skipped": skipped,
            "applied": applied, "reason": reason, "metric_domain": "source", "before": before, "after": after,
            "delta": {key: after[key] - value if value is not None and after[key] is not None else None
                      for key, value in before.items()}}


def _format_horizontal_space(source, target):
    """Edit only horizontal gaps; never rebuild tokens, lines, or indentation."""
    if target == "python":
        lines = source.splitlines(True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        ignored = {tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                   tokenize.DEDENT, tokenize.ENDMARKER}
        tokens = [(tokenize.tok_name[t.type], t.string,
                   offsets[t.start[0] - 1] + t.start[1], offsets[t.end[0] - 1] + t.end[1])
                  for t in tokenize.generate_tokens(io.StringIO(source).readline) if t.type not in ignored]
    else:
        tokens = [(k, text, start, end) for k, text, start, end in c_tokens(source) if k != "space"]
    edits = []
    spaced = {"=", "==", "!=", "<=", ">=", "<", ">", "+=", "-=", "*=", "/=", "//=", "%=",
              "&=", "|=", "^=", "<<=", ">>="}
    arithmetic = {"+", "-", "*", "/", "//", "%", "&", "|", "^", "<<", ">>", "**"}
    word_kinds = {"NAME", "NUMBER", "STRING", "id", "number", "string"}
    comment_kinds = {"COMMENT", "comment"}

    def binary(index):
        if tokens[index][1] not in arithmetic or index == 0:
            return False
        kind, text, _, _ = tokens[index - 1]
        return ((kind in word_kinds and text not in {"return", "yield", "not", "and", "or", "in", "is", "else"})
                or text in {")", "]", "}"})

    for i in range(1, len(tokens)):
        left_kind, left, _, start = tokens[i - 1]
        right_kind, right, end, _ = tokens[i]
        gap = source[start:end]
        # An angle-bracket #include is a header-name token to the preprocessor,
        # not ordinary '<', identifier, '>' spacing. Leave directives verbatim.
        if target == "c" and source[source.rfind("\n", 0, start) + 1:start].lstrip().startswith("#"):
            continue
        if not re.fullmatch(r"[ \t]*", gap):
            continue
        if left_kind in comment_kinds:
            continue
        replacement = None
        if right_kind in comment_kinds:
            replacement = "  " if target == "python" else " "
        elif left in {",", ";"} and right not in {")", "]", "}"}:
            replacement = " "
        elif right in {",", ";", ")", "]"} or left in {"(", "["}:
            replacement = ""
        elif left in spaced or right in spaced or binary(i - 1) or binary(i):
            replacement = " "
        elif left_kind in word_kinds and right_kind in word_kinds:
            replacement = " "
        if replacement is not None and gap != replacement:
            edits.append((start, end, replacement))
    result = source
    for start, end, text in reversed(edits):
        result = result[:start] + text + result[end:]
    return result, len(edits)


def format_source(source, target):
    """Dependency-free formatting within the existing fail-closed scope contract.

    Unsupported scopes (C macros/for declarations, Python dynamic/nested scopes)
    are skipped. Literal spelling, comment text/order and every significant token
    are checked in addition to the complete AST/token alpha contract. No wrapping
    is attempted: line boundaries may affect comments, macros and source evidence.
    """
    reason, skipped, applied = "already formatted", False, 0
    result = source
    try:
        if candidate_violations(source, source, target):
            reason, skipped = "unsupported formatting scope or syntax", True
        else:
            candidate, edits = _format_horizontal_space(source, target)
            def significant(text):
                if target == "python":
                    ignored = {tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE,
                               tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER}
                    return [(t.type, t.string) for t in tokenize.generate_tokens(io.StringIO(text).readline)
                            if t.type not in ignored]
                return [(k, t) for k, t, _, _ in c_tokens(text) if k != "space"]
            if (significant(source) != significant(candidate)
                    or candidate_violations(source, candidate, target)):
                reason, skipped = "formatting token/structure contract rejected", True
            elif _format_horizontal_space(candidate, target)[0] != candidate:
                reason, skipped = "formatting was not idempotent", True
            else:
                result, applied = candidate, edits
                if edits:
                    reason = "horizontal token spacing; literal/comment/structure contracts preserved"
    except (SyntaxError, ValueError, TypeError, tokenize.TokenError, IndentationError):
        reason, skipped = "unsupported formatting token stream", True
    diagnostic = _source_pass("format", source, result, target, reason, skipped, applied)
    diagnostic["policy_version"] = FORMATTING_POLICY_VERSION
    diagnostic["idempotent"] = True if not skipped else None
    return result, diagnostic


def measure_readability(source, target, plan=None, passes=None, contract=None, *, planned_naming=None):
    """Versioned observable metrics; no symbols means N/A, not a perfect score."""
    identifiers = []
    defs = {}
    uses = {}
    depth = functions = 0
    complexity = 0 if target == "python" else None
    syntax = "not_run"
    try:
        if target == "python":
            tree = python_tree(source)
            syntax = "passed"
            for n in ast.walk(tree):
                if isinstance(n, ast.Name):
                    identifiers.append(n.id)
                    counts = defs if isinstance(n.ctx, ast.Store) else uses
                    counts[n.id] = counts.get(n.id, 0) + 1
                if isinstance(n, ast.FunctionDef):
                    functions += 1
                if isinstance(n, ast.expr):
                    complexity = max(complexity, sum(1 for _ in ast.walk(n)))
            def nesting(n, level=0):
                bump = int(isinstance(n, (ast.For, ast.While, ast.If, ast.Try, ast.With)))
                return max([level + bump] + [nesting(c, level + bump) for c in ast.iter_child_nodes(n)])
            depth = nesting(tree)
        else:
            tokens = c_tokens(source)
            identifiers = [t for k, t, _, _ in tokens if k == "id"]
            local_names = c_local_names(source)
            defs = {n: 1 for n in local_names}
            uses = {n: identifiers.count(n) - 1 for n in local_names}
            level = 0
            for k, t, _, _ in tokens:
                if k == "op" and t == "{":
                    level += 1
                    depth = max(depth, level)
                elif k == "op" and t == "}":
                    level -= 1
            functions = len(re.findall(r"\)\s*\{", source))
            complexity = None  # No C expression parser; do not invent an AST metric.
    except (SyntaxError, ValueError, tokenize.TokenError):
        syntax = "failed" if target == "python" else "not_run"
    try:
        comment_list = comments(source, target) if syntax != "failed" else []
    except (ValueError, tokenize.TokenError):
        comment_list = []
    degraded_comments = [c for c in comment_list if re.search(r"UNLOWERED|TODO|unsupported", c, re.I)]
    residual = sum(bool(_GENERATED.match(n)) for n in identifiers)
    widths = [len(line) for line in source.splitlines()]
    symbols = plan.symbols if plan else []
    nameable = [s for s in symbols if not s.locked]
    emitted = [symbol for diagnostic in passes or [] if diagnostic.get("pass") == "name_plan"
               for symbol in diagnostic.get("symbols", [])]
    actual_names = set(identifiers)
    verified_applied = [s for s in emitted if s["status"] == "applied" and s["planned"] in actual_names]
    planned_naming = planned_naming if plan is None and planned_naming is not None else {
                      "total_symbols": len(symbols), "nameable_symbols": len(nameable),
                      "semantic": sum(s.source == "semantic" for s in nameable),
                      "subvi_return": sum(s.source == "subvi_return" for s in nameable),
                      "cluster_field": sum(s.source == "cluster_field" for s in nameable),
                      "rule": sum(s.source == "rule" for s in nameable),
                      "role": sum(s.source == "role" for s in nameable),
                      "collisions": sum(s.collision for s in symbols),
                      "provenance": [asdict(s) for s in symbols],
                      "diagnostics": list(plan.diagnostics) if plan else []}
    nameable_count = planned_naming.get("nameable_symbols", 0)
    planned_names = {s[target] for s in planned_naming.get("provenance", [])
                     if not s.get("locked") and target in s}
    return {"schema_version": READABILITY_SCHEMA_VERSION, "target": target,
            "name_plan_fingerprint": plan.fingerprint if plan else None,
            # Keep the legacy naming view, explicitly labeled as planned coverage.
            "naming": {**planned_naming, "coverage_basis": "planned",
                       "fallback": residual, "generated_identifier_references": residual,
                       "ratio": (sum(planned_naming.get(key, 0) for key in
                                     ("semantic", "rule", "subvi_return", "cluster_field"))
                                 / nameable_count) if nameable_count else None,
                       "max_identifier_length": max([len(n) for n in identifiers] or [0])},
            "planned_naming": planned_naming,
            "actual_naming": {"measurement_basis": "emitted identifiers and verified name-pass trace",
                              "generated_identifier_references": residual,
                              "local_bindings": len(defs),
                              "applied_symbols": len(verified_applied),
                              "skipped_symbols": sum(s["status"] == "skipped" for s in emitted),
                              "untracked_symbols": nameable_count if not emitted else 0,
                              "present_planned_names": sorted(planned_names & actual_names),
                              "applied": verified_applied},
            "structure": {"max_nesting": depth, "expression_complexity": complexity,
                          "max_line_length": max(widths or [0]), "overlong_lines": sum(w > 100 for w in widths),
                          "functions": functions, "locals": len(defs),
                          "single_use_temporaries": sum(defs[n] == 1 and uses.get(n, 0) == 1 for n in defs)},
            "comments": {"explanatory": len(comment_list) - len(degraded_comments), "lowering": len(degraded_comments)},
            "passes": list(passes or []), "contract": contract or {},
            "states": {"syntax": syntax, "compile": "not_run", "runtime": "not_run", "behavior": "not_verified"}}


def readability_penalty(source, target):
    report = measure_readability(source, target)
    return (report["naming"]["generated_identifier_references"],
            report["structure"]["overlong_lines"], report["structure"]["max_line_length"])


# Definition-time observations for optional native typed-emission reuse.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace

_EMISSION_NATIVE = _capture_emission_namespace(globals())
