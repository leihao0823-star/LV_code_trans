"""Fail-closed contracts for the generated subset, not a behavior verifier."""
from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import tokenize
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace

POLICY_VERSION = 4
_REFLECTION = {"locals", "globals", "vars", "eval", "exec", "dir", "compile"}
_UNSUPPORTED = (ast.ClassDef, ast.Lambda, ast.Global, ast.Nonlocal,
                ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
                ast.AsyncFunctionDef, ast.NamedExpr)
_C_TOKEN = re.compile(
    r'(?P<space>\s+)|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|'
    r'(?P<string>(?:u8|[LuU])?(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'))|'
    # Preserve a complete preprocessing-number token, including hex floats and
    # suffixes. This is lexical preservation, not a claim that every number is C.
    r'(?P<number>(?:\d|\.\d)(?:[eEpP][+-]|[A-Za-z_0-9.])*)|'
    r'(?P<id>[A-Za-z_]\w*)|'
    r'(?P<op>%:%:|<:|:>|<%|%>|%:|\.\.\.|<<=|>>=|->|\+\+|--|&&|\|\||==|!=|<=|>=|<<|>>|[+*/%&|^!-]=|[{}\[\]();,.?:~+*/%&|^!<>=#-])'
)
_C_TYPES = {"double", "float", "int", "long", "short", "bool", "char",
            "size_t", "uint8_t", "uint16_t", "uint32_t", "uint64_t",
            "int8_t", "int16_t", "int32_t", "int64_t"}


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str).encode("utf-8")).hexdigest()


def python_tree(source):
    tree = ast.parse(source)
    # Parsing alone accepts e.g. duplicate arguments and return outside a function.
    compile(source, "<artifact-contract>", "exec", dont_inherit=True)
    return tree


def python_locals(tree):
    """Only a single free function, with no nested/dynamic binding constructs."""
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    if len(functions) != 1 or functions[0] not in tree.body:
        raise ValueError("unsupported Python scope")
    fn = functions[0]
    if fn.decorator_list:
        raise ValueError("decorated function")
    for n in ast.walk(tree):
        if isinstance(n, _UNSUPPORTED) or isinstance(n, (ast.Import, ast.ImportFrom)) and n not in tree.body:
            raise ValueError("unsupported Python binding construct")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _REFLECTION:
            raise ValueError("reflective call")
    protected = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    protected |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Call)
                  for n in [n.func] if isinstance(n, ast.Name)}
    if any(isinstance(n, ast.Name) and n.id.startswith("__alpha_local_") for n in ast.walk(tree)):
        raise ValueError("reserved normalization name")
    stores = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in protected and n.id not in stores:
            stores.append(n.id)
    # Exception handler names are binding strings, not Name nodes. Reject them.
    if any(isinstance(n, ast.ExceptHandler) and n.name for n in ast.walk(fn)):
        raise ValueError("exception binding")
    return fn, stores


def _alpha_python(source, locked_names=()):
    tree = python_tree(source)
    fn, names = python_locals(tree)
    names = [name for name in names if name not in locked_names]
    mapping = {name: "__alpha_local_{}".format(i) for i, name in enumerate(names)}
    for statement in fn.body:
        for n in ast.walk(statement):
            if isinstance(n, ast.Name) and n.id in mapping:
                n.id = mapping[n.id]
    return ast.dump(tree, include_attributes=False)


def c_tokens(source):
    # Translation-phase substitutions are outside this conservative lexer.
    if re.search(r"\?\?[=/'()!<>-]|\\\r?\n", source):
        raise ValueError("unsupported C trigraph or line splice")
    result = []
    pos = 0
    while pos < len(source):
        match = _C_TOKEN.match(source, pos)
        if not match:
            raise ValueError("unsupported C token at {}".format(pos))
        result.append((match.lastgroup, match.group(), match.start(), match.end()))
        pos = match.end()
    return result


def c_local_names(source):
    tokens = [(k, t) for k, t, _, _ in c_tokens(source) if k not in {"space", "comment"}]
    if any(t in {"<:", ":>", "<%", "%>", "%:", "%:%:"} for k, t in tokens if k == "op"):
        raise ValueError("unsupported C digraph")
    # Macros are not parsed/expanded. No candidate renames in conditional sources.
    if any(t == "#" and (i + 1 >= len(tokens) or tokens[i + 1][1] != "include")
           for i, (_, t) in enumerate(tokens)):
        raise ValueError("unsupported C preprocessor")
    if any(k == "id" and t.startswith("__alpha_local_") for k, t in tokens):
        raise ValueError("reserved C normalization identifier")
    stack = []
    for _, text in tokens:
        if text in {"(", "[", "{"}:
            stack.append(text)
        elif text in {")", "]", "}"}:
            if not stack or stack.pop() != {")": "(", "]": "[", "}": "{"}[text]:
                raise ValueError("unbalanced C delimiter")
    if stack:
        raise ValueError("unbalanced C delimiter")
    depth = 0
    parens = 0
    functions = 0
    locals_ = []
    declaration_indices = {}
    for i, (kind, text) in enumerate(tokens):
        if text == "(":
            parens += 1
        elif text == ")":
            parens -= 1
        if text == "{":
            if depth == 0:
                if not i or tokens[i - 1][1] != ")":
                    raise ValueError("unsupported C global binding")
                functions += 1
            depth += 1
        elif text == "}":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced C braces")
        if depth and text in _C_TYPES and i + 2 < len(tokens):
            next_kind, name = tokens[i + 1]
            if next_kind == "id" and tokens[i + 2][1] in {"=", ";", "["}:
                if name in locals_ or depth != 1 or parens:
                    raise ValueError("unsupported or shadowed C local scope")
                locals_.append(name)
                declaration_indices[name] = i + 1
    if depth or functions != 1:
        raise ValueError("unsupported C function scope")
    for name, declaration in declaration_indices.items():
        if any(text == name for _, text in tokens[:declaration]):
            raise ValueError("C identifier used before local declaration")
    return locals_


def _alpha_c(source):
    names = c_local_names(source)
    tokens = [(k, t) for k, t, _, _ in c_tokens(source) if k not in {"space", "comment"}]
    mapping = {n: "__alpha_local_{}".format(i) for i, n in enumerate(names)}
    # Member names and call targets must not be alpha-renamed.
    protected = {text for i, (kind, text) in enumerate(tokens) if kind == "id"
                 and ((i and tokens[i - 1][1] in {".", "->", "goto"})
                      or (i + 1 < len(tokens) and tokens[i + 1][1] in {"(", ":"}))}
    if protected.intersection(mapping):
        raise ValueError("ambiguous C binding")
    # Do not permit a local identifier to also occur in the public signature.
    prefix = source.split("{", 1)[0]
    if any(re.search(r"\b" + re.escape(n) + r"\b", prefix) for n in names):
        raise ValueError("C local collides with signature")
    return [(k, mapping.get(t, t) if k == "id" else t) for k, t in tokens]


def comments(source, target):
    if target == "python":
        return [t.string for t in tokenize.generate_tokens(io.StringIO(source).readline)
                if t.type == tokenize.COMMENT]
    return [t for k, t, _, _ in c_tokens(source) if k == "comment"]


def candidate_violations(baseline, candidate, target="python", locked_names=()):
    """Require full AST alpha-equivalence or exact C token alpha-structure.

    No algebraic rewrite, call reordering, constant substitution, interface change,
    stub removal, or reviewer score can override a failure here.
    """
    try:
        missing = Counter(comments(baseline, target)) - Counter(comments(candidate, target))
        if missing:
            return ["original comments/lowering evidence removed"]
        if target == "python":
            number_tokens = lambda text: [t.string for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.NUMBER]
            if number_tokens(baseline) != number_tokens(candidate):
                return ["numeric source literals changed"]
        normalize = (lambda text: _alpha_python(text, locked_names)) if target == "python" else _alpha_c
        if normalize(baseline) != normalize(candidate):
            return ["complete alpha-structure changed"]
    except (SyntaxError, ValueError, TypeError, tokenize.TokenError, IndentationError) as exc:
        return ["unsupported candidate contract: {}".format(type(exc).__name__)]
    return []


@dataclass
class GeneratedArtifactContract:
    public_symbol: str
    parameters: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    required_subvis: list = field(default_factory=list)
    mode: str = "function"
    policy_version: int = POLICY_VERSION
    python_parameters: list = field(default_factory=list)
    c_parameters: list = field(default_factory=list)

    @property
    def fingerprint(self):
        return digest(self.__dict__)

    def assess_execution(self, source, target, module, header=None):
        """Assess public connector and, separately, a zero-pin panel adapter.

        The adapter never changes the public SubVI signature. Its violations do
        block the artifact, while C lexical checks remain not_verified.
        """
        from ..types.type_system import terminal_py_name
        from ..ir.structured_program import structured_metadata
        from .c_runtime import parameter_declarations

        adapter = module.interface_status == "declared" and not module.terminals and bool(module.panel_terminals)
        public = self
        if target == "c":
            try:
                public = replace(self, mode="function", c_parameters=parameter_declarations(module.terminals))
            except ValueError:
                public = replace(self, mode="function", c_parameters=[])
        result = public.assess(source, target, header)
        if not adapter:
            return result
        saved = structured_metadata(module) if target == "python" else None
        if saved is not None:
            panel_result = self._assess_saved_panel(source, module, saved)
        else:
            terminals = module.panel_terminals
            parameters = [(terminal_py_name(item), item.direction.name) for item in terminals]
            panel_result = self._assess_typed_panel(source, target, header, public, terminals, parameters)
        result["panel_adapter"] = panel_result
        result["fingerprint"] = digest([result["fingerprint"], panel_result.get("fingerprint")])
        result["violations"].extend("panel adapter: " + item for item in panel_result["violations"])
        if result["violations"]:
            result["status"] = "failed"
        elif panel_result["status"] != "passed":
            result["status"] = "not_verified"
        return result

    @staticmethod
    def _assess_typed_panel(source, target, header, public, terminals, parameters):
        from .c_runtime import parameter_declarations

        try:
            c_parameters = parameter_declarations(terminals) if target == "c" else []
            panel = replace(public, public_symbol=public.public_symbol + "_panel", mode="function",
                parameters=parameters,
                python_parameters=[name for name, direction in parameters if direction != "OUTPUT"],
                outputs=[name for name, direction in parameters if direction != "INPUT"],
                c_parameters=c_parameters)
            return panel.assess(source, target, header)
        except ValueError:
            return {"status": "failed", "violations": ["panel ABI type remains unproven"]}

    def _assess_saved_panel(self, source, module, saved):
        from ..ir.nodes import IrNodeKind

        entry = next(node for node in module.body if node.kind == IrNodeKind.FUNCTION and node.attrs["entry"])
        fields = saved["result_fields"]
        panel = replace(self, public_symbol=saved["entry"], mode="function", outputs=fields,
                        python_parameters=[param["name"] for param in entry.attrs["parameters"]])
        result = replace(panel, outputs=[]).assess(source, "python")
        result["fingerprint"] = digest([panel.fingerprint, saved["result_name"]])
        if result["status"] == "failed":
            return result

        tree = python_tree(source)
        declarations = [node for node in tree.body if isinstance(node, ast.ClassDef)
                        and node.name == saved["result_name"]]
        if (len(declarations) != 1 or len(declarations[0].bases) != 1
                or not isinstance(declarations[0].bases[0], ast.Name)
                or declarations[0].bases[0].id != "NamedTuple"
                or [node.target.id for node in declarations[0].body if isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)] != fields):
            result["violations"].append("saved result fields changed")
        adapters = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == saved["entry"]]
        returns = [node.value for adapter in adapters for node in ast.walk(adapter) if isinstance(node, ast.Return)]
        call = returns[0] if len(adapters) == 1 and len(returns) == 1 else None
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                or call.func.id != saved["result_name"] or call.keywords or len(call.args) != bool(fields)
                or (fields and isinstance(call.args[0], ast.Starred) != (len(fields) > 1))):
            result["violations"].append("saved result projection changed")
        if result["violations"]:
            result["status"] = "failed"
        return result

    def assess(self, source, target, header=None):
        violations = []
        status = "passed"
        try:
            if target == "python":
                tree = python_tree(source)
                definitions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))]
                if not any(n.name == self.public_symbol for n in definitions):
                    violations.append("public symbol missing")
                functions = [n for n in definitions if isinstance(n, ast.FunctionDef) and n.name == self.public_symbol]
                if functions:
                    params = [a.arg for a in functions[0].args.args]
                    expected = self.python_parameters
                    if params != expected:
                        violations.append("ordered connector parameters changed")
                    returns = [n for n in ast.walk(functions[0]) if isinstance(n, ast.Return)]
                    stubbed = any(isinstance(n, ast.Raise) for n in ast.walk(functions[0]))
                    if self.outputs and not returns and not stubbed:
                        violations.append("required output return missing")
                    for returned in returns:
                        arity = len(returned.value.elts) if isinstance(returned.value, ast.Tuple) else int(returned.value is not None)
                        if self.outputs and arity != len(self.outputs):
                            violations.append("return slot count changed")
                    calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
                    graph_runtimes = {alias.asname or alias.name for node in tree.body
                                      if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None
                                      for alias in node.names if alias.name == "graph_runtime"}
                    if graph_runtimes:
                        imports = {alias.asname or alias.name for node in tree.body
                                   if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
                                   for alias in node.names}
                        calls.update(node.args[0].id for node in ast.walk(tree)
                                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                                     and isinstance(node.func.value, ast.Name) and node.func.value.id in graph_runtimes
                                     and node.func.attr == "call_saved_vi" and len(node.args) == 2
                                     and isinstance(node.args[0], ast.Name) and node.args[0].id in imports
                                     and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str))
                    if set(self.required_subvis) - calls:
                        if stubbed:
                            status = "not_verified"
                        else:
                            violations.append("required SubVI call missing")
                else:
                    status = "not_verified"
            else:
                c_tokens(source)
                decl = re.search(r"\b" + re.escape(self.public_symbol) + r"\s*\(([^)]*)\)", source)
                hdecl = re.search(r"\b" + re.escape(self.public_symbol) + r"\s*\(([^)]*)\)", header or "")
                if not decl or not hdecl or re.sub(r"\s+", "", decl.group()) != re.sub(r"\s+", "", hdecl.group()):
                    violations.append("header/source signature mismatch")
                if decl:
                    expected = ",".join(self.c_parameters) or "void"
                    if self.mode in {"object", "state_machine", "action_engine", "task", "stream"}:
                        expected = self.public_symbol + "_t* self" + ("," + expected if self.c_parameters else "")
                    if re.sub(r"\s+", "", decl.group(1)) != re.sub(r"\s+", "", expected):
                        violations.append("C ordered parameters/pointer categories changed")
                # This tokenizer does not establish C typing, compilation or lowering.
                status = "not_verified" if not violations else "failed"
        except (SyntaxError, ValueError, TypeError):
            violations.append("artifact parse failed")
        return {"fingerprint": self.fingerprint, "status": "failed" if violations else status,
                "violations": violations}


# Definition-time observations for optional native typed-emission reuse.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace

_EMISSION_NATIVE = _capture_emission_namespace(globals())
