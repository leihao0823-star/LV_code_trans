"""Explicit, finite text support; completeness is not VI/oracle qualification."""
from __future__ import annotations

import ast
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import keyword


PROFILE = "straightline-i32-bool-v1"
_ACTIVE = ContextVar("source_text_profile", default=None)
_C_RESERVED = frozenset(('auto break case char const continue default do double enum extern float '
                         'goto int long register return short signed sizeof static struct switch '
                         'typedef union unsigned void volatile while inline restrict _Bool _Complex '
                         '_Imaginary context status cleanup NULL bool true false int32_t int64_t '
                         'uint32_t uint64_t size_t _Atomic _Alignas _Alignof _Generic _Noreturn '
                         '_Static_assert _Thread_local').split())


class SourceLedgerError(ValueError):
    """The explicit text support domain cannot account for this input/output."""


@dataclass(frozen=True)
class SourceTextProfile:
    name: str = PROFILE

    def __post_init__(self):
        if self.name != PROFILE:
            raise SourceLedgerError("unknown source text profile")


@contextmanager
def source_text_support(profile):
    if profile is not None and type(profile) is not SourceTextProfile:
        raise SourceLedgerError("expected a concrete source text profile")
    token = _ACTIVE.set(profile)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def active_profile():
    return _ACTIVE.get()


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _require(ok, reason):
    if not ok:
        raise SourceLedgerError(reason)


def _identifier(value):
    return (isinstance(value, str) and value.isascii() and value.isidentifier()
            and not keyword.iskeyword(value) and value not in _C_RESERVED
            and not value.startswith(("_lv", "lv_", "out_")))


def _kind(value):
    return value.lv_type.kind.value


def _interface_binding(module):
    from .type_codec import terminal_to_dict
    return _json(dict(vi_path=module.vi_path, vi_name=module.vi_name,
                      terminals=[terminal_to_dict(t) for t in module.terminals],
                      panel_terminals=[terminal_to_dict(t) for t in module.panel_terminals],
                      output_slots=module.output_slots, control_bindings=module.control_bindings,
                      panel_defaults=module.panel_defaults, scc_strategy=module.scc_strategy))


def _expression(node, controls, locals_):
    if isinstance(node, ast.Constant):
        value = node.value
        _require(type(value) is bool or type(value) is int and 0 <= value <= 2147483647,
                 "only Boolean and nonnegative I32 literals are supported")
        return dict(op="literal", type="Boolean" if type(value) is bool else "I32", value=value, args=[])
    if isinstance(node, ast.Name):
        _require(node.id in locals_, "unknown or forward local read")
        return dict(op="symbol", type=locals_[node.id], name=node.id, args=[])
    if isinstance(node, ast.Attribute):
        _require(node.attr == "t" and isinstance(node.value, ast.Name)
                 and node.value.id in controls, "unsupported source read/effect")
        name, kind, direction = controls[node.value.id]
        _require(direction == "input", "indicator read is unsupported")
        return dict(op="symbol", type=kind, name=name, binding="parameter", args=[])
    operators = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Lt: "<", ast.LtE: "<=",
                 ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}
    if isinstance(node, ast.BinOp):
        op, left, right, category = node.op, node.left, node.right, "binary"
    elif isinstance(node, ast.Compare) and len(node.ops) == len(node.comparators) == 1:
        op, left, right, category = node.ops[0], node.left, node.comparators[0], "compare"
    else:
        raise SourceLedgerError("unsupported source expression/effect")
    _require(type(op) in operators, "unsupported source operator")
    args = [_expression(left, controls, locals_), _expression(right, controls, locals_)]
    _require(args[0]["type"] == args[1]["type"], "mixed expression types")
    _require(args[0]["type"] == "I32" or category == "compare" and type(op) in (ast.Eq, ast.NotEq),
             "unsupported Boolean arithmetic/order")
    return dict(op=category, type="Boolean" if category == "compare" else "I32",
                args=args, operator=operators[type(op)])


def source_plan(source):
    """Account for every physical line, including declarations and trivia."""
    _require(type(source) is str, "source text is required")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        raise SourceLedgerError("source text is not a supported statement sequence") from exc
    lines = source.splitlines(keepends=True)
    nodes = {node.lineno: node for node in tree.body}
    _require(len(nodes) == len(tree.body), "multiple statements on one line")
    controls, locals_, outputs, operations, records = {}, {}, {}, [], []
    source_hash, offset = _sha(source), 0
    for number, line in enumerate(lines, 1):
        start, offset = offset, offset + len(line.encode("utf-8"))
        record = dict(id=_sha(_json([PROFILE, source_hash, start, offset])),
                      start=start, end=offset, line=number)
        node = nodes.get(number)
        if node is None:
            _require(not line.strip() or line.lstrip().startswith("#"), "unaccounted source line")
            record["effect"] = "trivia"
            records.append(record)
            continue
        _require(node.end_lineno == number and not line[:1].isspace(), "multiline/indented statements are unsupported")
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
            _require(_identifier(target) and target not in controls and target not in locals_, "duplicate/invalid source binding")
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and isinstance(value.func.value, ast.Name) and value.func.value.id == "panel":
                _require(not operations and not value.args and value.func.attr in ("addNumericControl", "addBooleanControl"),
                         "unsupported or late panel declaration")
                kwargs = {item.arg: item.value for item in value.keywords}
                expected = {"label", "is_indicator", "dtype"} if value.func.attr == "addNumericControl" else {"label", "is_indicator"}
                _require(set(kwargs) == expected and len(kwargs) == len(value.keywords)
                         and all(isinstance(item, ast.Constant) for item in kwargs.values()), "unsupported control arguments")
                label, indicator = kwargs["label"].value, kwargs["is_indicator"].value
                _require(_identifier(label) and type(indicator) is bool
                         and label not in [item[0] for item in controls.values()], "invalid/duplicate control label")
                kind = "I32" if "dtype" in kwargs else "Boolean"
                _require("dtype" not in kwargs or kwargs["dtype"].value == "I32", "unsupported control type")
                controls[target] = (label, kind, "output" if indicator else "input")
                record.update(effect="declaration", target=target, control=controls[target])
            else:
                _require(target not in [item[0] for item in controls.values()], "local shadows a terminal")
                expression = _expression(value, controls, locals_)
                locals_[target] = expression["type"]
                record.update(effect="local_write", target=target, expression=expression)
                operations.append(record)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            _require(isinstance(call.func, ast.Attribute) and call.func.attr == "connectTo"
                     and len(call.args) == 1 and not call.keywords, "unknown source call/effect")
            destination = call.args[0]
            _require(isinstance(destination, ast.Attribute) and destination.attr == "t"
                     and isinstance(destination.value, ast.Name) and destination.value.id in controls,
                     "unsupported wire destination")
            name, kind, direction = controls[destination.value.id]
            _require(direction == "output" and name not in outputs, "duplicate/non-output wire")
            expression = _expression(call.func.value, controls, locals_)
            _require(expression["type"] == kind, "wire type mismatch")
            outputs[name] = expression
            record.update(effect="output_write", target=name, expression=expression)
            operations.append(record)
        else:
            raise SourceLedgerError("unknown source statement/effect")
        records.append(record)
    _require(controls and outputs and set(outputs) == {v[0] for v in controls.values() if v[2] == "output"},
             "all declared outputs need exactly one wire")
    return dict(profile=PROFILE, source_sha256=source_hash, records=records,
                controls=controls, operations=operations, outputs=outputs)


def check_frontend(source, *, ai_fn=None):
    if active_profile() is not None:
        _require(ai_fn is None, "source text profile requires deterministic frontend")
        source_plan(source)


def check_normalization(source, normalized):
    if active_profile() is not None:
        source_plan(source)
        source_plan(normalized)
        _require(ast.dump(ast.parse(source), include_attributes=False)
                 == ast.dump(ast.parse(normalized), include_attributes=False),
                 "source normalization changed an operation/effect")


def _canonical_expression(value):
    _require(type(value) is dict and set(value) <= {"op", "type", "args", "name", "binding", "value", "literal", "operator"},
             "unexpected IR expression/effect")
    typ = value.get("type", {})
    _require(typ == dict(kind=typ.get("kind"), element_type=None, fields=[], rank=None, shape=[])
             and typ.get("kind") in ("I32", "Boolean"), "unexpected IR type")
    if value.get("op") == "literal":
        literal = value.get("literal")
        _require(type(literal) is str, "missing literal spelling")
        try:
            parsed = ast.parse(literal, mode="eval").body
        except (SyntaxError, ValueError) as exc:
            raise SourceLedgerError("invalid literal spelling") from exc
        _require(isinstance(parsed, ast.Constant)
                 and type(parsed.value) is type(value.get("value"))
                 and parsed.value == value.get("value"), "literal spelling/value drift")
    else:
        _require("literal" not in value, "unexpected literal spelling")
    result = {key: item for key, item in value.items() if key not in ("type", "args", "literal")}
    result["type"] = typ["kind"]
    result["args"] = [_canonical_expression(item) for item in value.get("args", [])]
    return result


def validate_module(module, *, required=False):
    bound = getattr(module, "_source_text_profile", None)
    if not required and active_profile() is None and bound is None:
        return None
    _require(bound == PROFILE, "source text profile requires a bound IR module")
    plan = source_plan(module.pseudo_source)
    _require(getattr(module, "_source_text_sha256", None) == plan["source_sha256"], "source binding changed")
    _require(getattr(module, "_source_text_interface", None) == _interface_binding(module), "interface order/slot binding changed")
    _require(module.interface_status == "declared" and module.dataflow_status == "complete"
             and module.mode == "function" and not module.callees and not module.pseudo_params,
             "unsupported interface/dataflow/dependencies")
    expected = sorted(plan["controls"].values())
    actual = sorted((t.name, _kind(t), t.direction.value) for t in module.terminals)
    panel = sorted((t.name, _kind(t), t.direction.value) for t in module.panel_terminals)
    _require(expected == actual == panel, "declared source controls and interface differ")
    _require(module.control_bindings == {key: value[0] for key, value in plan["controls"].items()}, "control binding drift")
    _require(len(module.body) == len(plan["operations"]), "source operation omitted/duplicated")
    for node, record in zip(module.body, plan["operations"]):
        attrs = node.attrs
        _require(not node.children and attrs.get("disposition", {}).get("status") == "lowered", "operation was not lowered")
        _require(_json(_canonical_expression(attrs.get("expression"))) == _json(record["expression"]), "source/IR expression or type drift")
        if record["effect"] == "local_write":
            _require(node.kind.value == "assign" and attrs.get("target") == record["target"]
                     and not attrs.get("operation"), "local effect drift")
        else:
            _require(node.kind.value == "raw" and attrs.get("operation") == "output_wire"
                     and attrs.get("output") == record["target"], "output effect drift")
        _require(not set(attrs) - {"target", "value", "text", "indent", "expression", "operation", "output", "disposition"},
                 "unaccounted IR attribute/effect")
    _require(set(module.execution_outputs) == set(plan["outputs"]), "output projection drift")
    for name, expression in module.execution_outputs.items():
        _require(_json(_canonical_expression(expression)) == _json(plan["outputs"][name]), "output expression drift")
    return plan


def bind_module(module, source):
    if active_profile() is not None:
        _require(module.pseudo_source == source, "frontend changed source text")
        module._source_text_profile = PROFILE
        module._source_text_sha256 = _sha(source)
        module._source_text_interface = _interface_binding(module)
        validate_module(module)
    return module


def begin_emission(emitter, target):
    plan = validate_module(emitter.module)
    if plan is not None:
        _require(not emitter.prepared.subvis, "source text profile does not support external generated dependencies")
        emitter._source_operation_events = []
        emitter._source_operation_plan = plan
        emitter._source_operation_nodes = {id(node): record for node, record in zip(emitter.module.body, plan["operations"])}
        emitter._source_operation_outputs = {r["target"]: r for r in plan["operations"] if r["effect"] == "output_write"}
        emitter._source_operation_target = target
        emitter._source_output_staging = {}


def record_emission(emitter, node, before, operand, target):
    plan = getattr(emitter, "_source_operation_plan", None)
    if plan is None:
        return
    record = emitter._source_operation_nodes.get(id(node))
    expected = "{} = {}{}".format(emitter.name(node.attrs["target"]), operand, ";" if target == "c" else "")
    _require(record is not None and expected in [line.strip() for line in emitter.lines[before:]],
             "source operation emitted no assignment")
    emitter._source_operation_events.append(record["id"])


def record_python_outputs(emitter, terminals, values, before):
    plan = getattr(emitter, "_source_operation_plan", None)
    if plan is not None:
        _require(len(values) == len(terminals) == len(plan["outputs"])
                 and "return " + ", ".join(values) in [line.strip() for line in emitter.lines[before:]],
                 "output projection emitted no complete return")
        for terminal in terminals:
            record_output(emitter, terminal.name)


def record_output(emitter, name, before=None, identifier=None, operand=None):
    plan = getattr(emitter, "_source_operation_plan", None)
    if plan is not None:
        if before is not None:
            _require(emitter._source_output_staging.pop(name, None) == operand, "output expression staging was not emitted")
            _require("*{} = {};".format(identifier, operand) in [line.strip() for line in emitter.lines[before:]],
                     "output projection emitted no assignment")
        record = emitter._source_operation_outputs.get(name)
        _require(record is not None, "unaccounted output emission")
        emitter._source_operation_events.append(record["id"])


def record_output_staging(emitter, name, temporary, operand, before):
    if getattr(emitter, "_source_operation_plan", None) is not None:
        _require("{} = {};".format(temporary, operand) in [line.strip() for line in emitter.lines[before:]],
                 "output expression staging was not emitted")
        _require(name not in emitter._source_output_staging, "duplicate output expression staging")
        emitter._source_output_staging[name] = temporary


def emission_receipt(emitter, source, header=None):
    plan = getattr(emitter, "_source_operation_plan", None)
    if plan is None:
        return None
    validate_module(emitter.module)
    expected = [r["id"] for r in plan["operations"]]
    events = emitter._source_operation_events
    _require(len(events) == len(expected) and sorted(events) == sorted(expected), "emitter omitted/duplicated source operation")
    return dict(profile=PROFILE, source_sha256=plan["source_sha256"],
                interface_sha256=_sha(_interface_binding(emitter.module)),
                target=emitter._source_operation_target,
                records=plan["records"], emitted_operation_ids=list(events),
                generated_source_sha256=_sha(source), generated_header_sha256=_sha(header) if header is not None else None,
                qualification="text-completeness-only")


def verify_generated(receipt, source, header=None):
    if receipt is not None:
        _require(receipt["generated_source_sha256"] == _sha(source)
                 and receipt["generated_header_sha256"] == (_sha(header) if header is not None else None),
                 "generated bytes changed after source accounting")


def check_result(module, quality, source, header=None):
    plan = validate_module(module)
    if plan is not None:
        receipt = (quality or {}).get("source_operation_ledger")
        _require(type(receipt) is dict and receipt.get("profile") == PROFILE
                 and receipt.get("source_sha256") == plan["source_sha256"]
                 and receipt.get("interface_sha256") == _sha(_interface_binding(module))
                 and receipt.get("target") == ("python" if header is None else "c")
                 and receipt.get("records") == plan["records"], "missing/stale source accounting")
        expected = [record["id"] for record in plan["operations"]]
        events = receipt.get("emitted_operation_ids")
        _require(type(events) is list and len(events) == len(expected) and sorted(events) == sorted(expected),
                 "missing/stale emission accounting")
        verify_generated(receipt, source, header)


from ..common.native_snapshot import capture_native_namespace as _capture_retry_native

_RETRY_NATIVE = _capture_retry_native(globals())
