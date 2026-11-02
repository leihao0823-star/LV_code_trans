"""Pure suite preparation and typed comparison, never execution or qualification.

The profiles below describe a data protocol and structural input coverage. They
do not prove source binding, operation coverage, ABI, oracle trust, or runner
qualification. No callback, module, candidate file, or service is opened here.
"""

from dataclasses import dataclass, field
from fractions import Fraction
import hashlib
import json
import math
import re
from typing import Tuple

from ..delivery.contracts import BundleFile, ContractError, FileRole, OracleKind, TestSpec


_MAX_DEPTH = 32
_MAX_NODES = 100000
_MAX_BYTES = 4 * 1024 * 1024
_MAX_ITEMS = 100000
_MAX_CASES = 1024
_MAX_STEPS = 4096
_INTEGER_BOUNDS = {"i32": (-(2 ** 31), 2 ** 31 - 1),
                   "i64": (-(2 ** 63), 2 ** 63 - 1), "u32": (0, 2 ** 32 - 1)}
_SCALAR_KINDS = frozenset(("bool", "i32", "i64", "u32", "dbl", "string",
                           "timestamp", "waveform"))
_PROFILES = frozenset(("pure-compute-v1", "state-sequence-v1"))
_COMPARATOR_VERSION = "declared-typed-comparison-v1"
_PROFILE_RULES_VERSION = "structural-input-categories-v1"
_TOP_FIELDS = frozenset(("schema_version", "target", "vi_path", "entrypoint",
                         "suite_id", "suite_version", "source_snapshot_id",
                         "interface", "support_profile", "comparison", "oracle",
                         "harness_hash", "seed", "candidate_files", "cases"))
_DIGEST_FIELDS = frozenset(("interface_hash", "cases_hash", "comparator_hash", "suite_hash"))


class ProtocolError(ValueError):
    """Invalid exact suite data; the message is a stable protocol reason."""


def _fail(reason):
    raise ProtocolError(reason)


def _plain(value):
    """Copy only exact JSON values, before lookup or conversion can invoke hooks."""
    count = [0]
    active = set()

    def copy(item, depth):
        count[0] += 1
        if depth > _MAX_DEPTH or count[0] > _MAX_NODES:
            _fail("protocol_size_limit")
        kind = type(item)
        if item is None or kind is bool:
            return item
        if kind is int:
            if item.bit_length() > 256:
                _fail("protocol_integer_limit")
            return item
        if kind is float:
            if not math.isfinite(item):
                _fail("raw_nonfinite_value")
            return item
        if kind is str:
            if len(item) > 65536:
                _fail("protocol_string_limit")
            try:
                item.encode("utf-8")
            except UnicodeError:
                _fail("protocol_unicode")
            return item
        if kind not in (dict, list):
            _fail("protocol_value_type")
        if id(item) in active:
            _fail("protocol_cycle")
        active.add(id(item))
        try:
            if kind is list:
                return [copy(child, depth + 1) for child in item]
            if any(type(key) is not str for key in item):
                _fail("protocol_key_type")
            return {copy(key, depth + 1): copy(child, depth + 1)
                    for key, child in item.items()}
        finally:
            active.remove(id(item))

    result = copy(value, 0)
    if len(_encoded(result).encode("utf-8")) > _MAX_BYTES:
        _fail("protocol_size_limit")
    return result


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _digest(value):
    return hashlib.sha256(_encoded(value).encode("utf-8")).hexdigest()


def _fields(value, required, optional=()):
    if type(value) is not dict or set(value) - set(required) - set(optional) or set(required) - set(value):
        _fail("protocol_fields")


def _text(value, *, limit=512):
    if (type(value) is not str or not value or len(value) > limit
            or any(ord(char) < 32 for char in value)):
        _fail("protocol_identifier")
    return value


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        _fail("protocol_integer_range")
    return value


def _hash(value):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        _fail("protocol_hash")
    return value


def _names(rows):
    if type(rows) is not list or len(rows) > 256:
        _fail("protocol_declarations")
    names = []
    for row in rows:
        _fields(row, ("name", "type"))
        name = _text(row["name"])
        if name in names:
            _fail("duplicate_declaration")
        names.append(name)
        _type(row["type"])
    return names


def _type(value):
    if type(value) is not dict or type(value.get("kind")) is not str:
        _fail("type_declaration")
    kind = value["kind"]
    if kind in _SCALAR_KINDS:
        _fields(value, ("kind",))
    elif kind == "cluster":
        _fields(value, ("kind", "fields"))
        if not _names(value["fields"]):
            _fail("empty_cluster_type")
    elif kind == "array":
        _fields(value, ("kind", "element", "rank", "shape"))
        rank = _integer(value["rank"], 1, 8)
        shape = value["shape"]
        if type(shape) is not list or len(shape) != rank:
            _fail("array_type_shape")
        for size in shape:
            if size is not None:
                _integer(size, 0, _MAX_ITEMS)
        _type(value["element"])
        if value["element"]["kind"] == "array":
            _fail("nested_array_type")
    else:
        _fail("unsupported_value_type")


def _dbl(value):
    _fields(value, ("tag", "value"))
    if value["tag"] != "dbl" or type(value["value"]) is not str:
        _fail("double_tag")
    text = value["value"]
    specials = {"nan": float("nan"), "+inf": float("inf"), "-inf": -float("inf"),
                "+0": 0.0, "-0": -0.0}
    if text in specials:
        return specials[text]
    if len(text) > 64:
        _fail("double_encoding")
    try:
        number = float.fromhex(text)
    except (ValueError, OverflowError):
        _fail("double_encoding")
    if not math.isfinite(number) or number == 0 or number.hex() != text:
        _fail("double_encoding")
    return number


def _timestamp(value):
    _fields(value, ("epoch", "seconds", "fraction"))
    if value["epoch"] != "labview-1904":
        _fail("timestamp_epoch")
    _integer(value["seconds"], -(2 ** 63), 2 ** 63 - 1)
    _integer(value["fraction"], 0, 2 ** 64 - 1)


def _typed(value, declared):
    """Validate one value and return structural witnesses, not test evidence."""
    kind = declared["kind"]
    witness = set()
    if kind == "bool":
        if type(value) is not bool:
            _fail("boolean_value")
        witness.add(("bool", value))
    elif kind in _INTEGER_BOUNDS:
        _integer(value, *_INTEGER_BOUNDS[kind])
        witness.add((kind, value))
    elif kind == "dbl":
        _dbl(value)
        witness.add(("dbl", value["value"]))
    elif kind == "string":
        if type(value) is not str:
            _fail("string_value")
        witness.add(("string", "empty" if not value else "nonempty"))
    elif kind == "cluster":
        witness.update(_mapping_values(value, declared["fields"]))
        witness.add(("cluster", "seen"))
    elif kind == "array":
        _fields(value, ("shape", "items"))
        shape, items = value["shape"], value["items"]
        if type(shape) is not list or len(shape) != declared["rank"] or type(items) is not list:
            _fail("array_value_shape")
        size = 1
        for actual, expected in zip(shape, declared["shape"]):
            _integer(actual, 0, _MAX_ITEMS)
            if expected is not None and actual != expected:
                _fail("array_declared_shape_mismatch")
            size *= actual
        if size > _MAX_ITEMS:
            _fail("array_item_limit")
        if size != len(items):
            _fail("array_value_length")
        witness.add(("array", "seen"))
        if not items:
            witness.add(("array", "empty"))
        for item in items:
            witness.update(_typed(item, declared["element"]))
    elif kind == "timestamp":
        _timestamp(value)
        witness.add(("timestamp", "seen"))
    elif kind == "waveform":
        _fields(value, ("t0", "dt", "Y"))
        _timestamp(value["t0"])
        delta = _dbl(value["dt"])
        if not math.isfinite(delta) or delta <= 0 or type(value["Y"]) is not list:
            _fail("waveform_value")
        witness.update((("timestamp", "seen"), ("waveform", "seen"), ("array", "seen")))
        if not value["Y"]:
            witness.add(("array", "empty"))
        for item in value["Y"]:
            witness.update(_typed(item, {"kind": "dbl"}))
    return witness


def _mapping_values(value, declarations):
    if type(value) is not dict or set(value) != {row["name"] for row in declarations}:
        _fail("declared_key_set")
    witness = set()
    for row in declarations:
        witness.update(_typed(value[row["name"]], row["type"]))
    return witness


def _required_categories(interface, profile):
    """Maintained input/state rules; output reachability is not guessed here."""
    rules = {"normal": {("normal", "seen")}}

    def add(category, *witnesses):
        rules.setdefault(category, set()).update(witnesses)

    def visit(declared):
        kind = declared["kind"]
        if kind == "bool":
            add("boolean", ("bool", False), ("bool", True))
        elif kind in _INTEGER_BOUNDS:
            add("integer_boundary", *((kind, value) for value in _INTEGER_BOUNDS[kind]))
        elif kind == "dbl":
            add("float_nonfinite", ("dbl", "nan"), ("dbl", "+inf"), ("dbl", "-inf"))
            add("signed_zero", ("dbl", "+0"), ("dbl", "-0"))
        elif kind == "string":
            add("string_empty", ("string", "empty"))
        elif kind == "cluster":
            add("cluster", ("cluster", "seen"))
            for row in declared["fields"]:
                visit(row["type"])
        elif kind == "array":
            add("array_shape", ("array", "seen"))
            if any(size is None or size == 0 for size in declared["shape"]):
                add("array_empty", ("array", "empty"))
            if 0 not in declared["shape"]:
                visit(declared["element"])
        elif kind == "timestamp":
            add("timestamp", ("timestamp", "seen"))
        elif kind == "waveform":
            add("waveform", ("waveform", "seen"))
            add("timestamp", ("timestamp", "seen"))
            add("array_shape", ("array", "seen"))
            add("array_empty", ("array", "empty"))
            visit({"kind": "dbl"})

    for row in interface["inputs"] + interface["state"]:
        visit(row["type"])
    if profile == "state-sequence-v1":
        add("state_sequence", ("state_sequence", "seen"))
        add("reset", ("reset", "seen"))
    for error in interface["errors"]:
        add("exact_error", ("error", error["code"], error["status"]))
    return rules


def _interface(value, profile):
    _fields(value, ("abi", "inputs", "outputs", "state", "errors", "effects", "reset"))
    if value["abi"] != "declared-call-v1" or value["effects"] != []:
        _fail("unsupported_interface_profile")
    for name in ("inputs", "outputs", "state"):
        _names(value[name])
    if type(value["errors"]) is not list:
        _fail("error_declarations")
    codes = set()
    for error in value["errors"]:
        _fields(error, ("code", "status"))
        code = _text(error["code"])
        _integer(error["status"], -(2 ** 31), 2 ** 31 - 1)
        if code in codes:
            _fail("duplicate_error_declaration")
        codes.add(code)
    if profile == "pure-compute-v1":
        if value["state"] or value["reset"] != "not_applicable":
            _fail("pure_profile_state")
    elif not value["state"] or value["reset"] != "initial_state":
        _fail("state_profile_declaration")


def _error(value, interface):
    if value is None:
        return
    _fields(value, ("code", "status"))
    _text(value["code"])
    _integer(value["status"], -(2 ** 31), 2 ** 31 - 1)
    if value not in interface["errors"]:
        _fail("undeclared_error")


def _observation(value, interface, action):
    _fields(value, ("outputs", "state", "error", "inputs_after"))
    _error(value["error"], interface)
    _mapping_values(value["state"], interface["state"])
    if action == "reset":
        if value["outputs"] != {} or value["inputs_after"] != {} or value["error"] is not None:
            _fail("reset_observation")
    else:
        _mapping_values(value["inputs_after"], interface["inputs"])
        _mapping_values(value["outputs"], [] if value["error"] is not None else interface["outputs"])


def _cases(cases, interface, profile, rules):
    if type(cases) is not list or not 0 < len(cases) <= _MAX_CASES:
        _fail("suite_case_count")
    seen, coverage, step_count = set(), {name: set() for name in rules}, 0
    for case in cases:
        _fields(case, ("case_id", "categories", "initial_state", "steps"))
        case_id = _text(case["case_id"])
        if case_id in seen:
            _fail("duplicate_case_id")
        seen.add(case_id)
        categories = case["categories"]
        if (type(categories) is not list or not categories
                or any(type(name) is not str or name not in rules for name in categories)
                or len(set(categories)) != len(categories)):
            _fail("case_categories")
        witness = _mapping_values(case["initial_state"], interface["state"])
        steps = case["steps"]
        if type(steps) is not list or not steps:
            _fail("case_steps")
        step_count += len(steps)
        if step_count > _MAX_STEPS:
            _fail("suite_step_limit")
        actions = []
        for step in steps:
            _fields(step, ("action", "inputs", "expected"))
            action = step["action"]
            if type(action) is not str or action not in ("call", "reset"):
                _fail("step_action")
            actions.append(action)
            if action == "reset":
                if profile != "state-sequence-v1" or step["inputs"] != {}:
                    _fail("reset_not_supported")
            else:
                witness.update(_mapping_values(step["inputs"], interface["inputs"]))
            expected = step["expected"]
            _observation(expected, interface, action)
            if action == "reset":
                if _encoded(expected["state"]) != _encoded(case["initial_state"]):
                    _fail("reset_state_mismatch")
                witness.add(("reset", "seen"))
            else:
                if _encoded(expected["inputs_after"]) != _encoded(step["inputs"]):
                    _fail("expected_input_mutation")
                if not expected["outputs"] and not expected["state"] and expected["error"] is None:
                    _fail("case_has_no_observation")
                if expected["error"] is None:
                    witness.add(("normal", "seen"))
                else:
                    witness.add(("error", expected["error"]["code"], expected["error"]["status"]))
        if profile == "pure-compute-v1":
            if actions != ["call"]:
                _fail("pure_profile_sequence")
        else:
            if (actions[0] != "call" or actions[-1] != "call"
                    or actions.count("call") < 3 or "reset" not in actions
                    or not any(left == right == "call" for left, right in zip(actions, actions[1:]))
                    or any(actions[index - 1] != "call" or actions[index + 1] != "call"
                           for index, action in enumerate(actions) if action == "reset")):
                _fail("incomplete_state_sequence")
            witness.add(("state_sequence", "seen"))
        for category in categories:
            relevant = witness & rules[category]
            if not relevant:
                _fail("category_without_witness")
            coverage[category].update(relevant)
    if any(coverage[name] != required for name, required in rules.items()):
        _fail("required_category_incomplete")


def _candidate_files(values, target):
    if type(values) is not list or not values or len(values) > 4096:
        _fail("candidate_files")
    try:
        files = tuple(BundleFile.from_dict(value) for value in values)
    except (ContractError, ValueError, TypeError):
        _fail("candidate_file_contract")
    if len({item.relative_path.casefold() for item in files}) != len(files):
        _fail("candidate_path_collision")
    sources = [item for item in files if item.role is FileRole.SOURCE]
    headers = [item for item in files if item.role is FileRole.HEADER]
    suffix = ".py" if target == "python" else ".c"
    if not sources or any(not item.relative_path.endswith(suffix) or item.size <= 0 for item in sources):
        _fail("candidate_source_target")
    if target == "c" and not headers:
        _fail("candidate_c_header_missing")
    if any(not item.relative_path.endswith(".h") or item.size <= 0 for item in headers):
        _fail("candidate_header")
    return files


@dataclass(frozen=True)
class PreparedSuite:
    """Deep-frozen declarations. Parsing does not authenticate any claimed hash."""

    target: str
    vi_path: str
    entrypoint: str
    interface_hash: str
    source_snapshot_id: str
    suite_hash: str
    spec: TestSpec
    candidate_files: Tuple[BundleFile, ...]
    _wire_json: str = field(repr=False)

    def to_dict(self):
        raw = object.__getattribute__(self, "_wire_json")
        if type(raw) is not str or len(raw) > _MAX_BYTES:
            _fail("comparison_suite_invalid")
        try:
            return _plain(json.loads(raw))
        except (ValueError, TypeError, RecursionError):
            _fail("comparison_suite_invalid")


@dataclass(frozen=True)
class ComparisonReport:
    case_id: str
    matched: bool
    status: str
    reasons: Tuple[str, ...]
    compared_assertions: int
    execution_verified: bool = field(default=False, init=False)

    def to_dict(self):
        return dict(case_id=self.case_id, matched=self.matched, status=self.status,
                    reasons=list(self.reasons), compared_assertions=self.compared_assertions,
                    execution_verified=False)


def prepare_suite(payload: dict) -> PreparedSuite:
    """Prepare bounded exact data; never read candidates or approve execution."""
    value = _plain(payload)
    _fields(value, _TOP_FIELDS, _DIGEST_FIELDS)
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        _fail("suite_schema_version")
    if type(value["target"]) is not str or value["target"] not in ("python", "c"):
        _fail("suite_target")
    target = value["target"]
    _text(value["vi_path"], limit=4096)
    entrypoint = _text(value["entrypoint"])
    if (not all(part.isidentifier() for part in entrypoint.split("."))
            or target == "c" and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", entrypoint) is None):
        _fail("suite_entrypoint")
    for name in ("suite_id", "suite_version", "source_snapshot_id"):
        _text(value[name])
    profile = value["support_profile"]
    if type(profile) is not str or profile not in _PROFILES:
        _fail("unsupported_profile")
    _integer(value["seed"], 0, 2 ** 63 - 1)
    _hash(value["harness_hash"])
    comparison = value["comparison"]
    _fields(comparison, ("abs_tol", "rel_tol", "signed_zero", "nan"))
    for name in ("abs_tol", "rel_tol"):
        tolerance = comparison[name]
        if type(tolerance) not in (int, float) or tolerance < 0 or not math.isfinite(tolerance):
            _fail("comparison_tolerance")
    if comparison["signed_zero"] != "strict" or comparison["nan"] != "explicit":
        _fail("comparison_policy")
    oracle = value["oracle"]
    _fields(oracle, ("kind", "hash", "version", "source_ref"))
    try:
        oracle_kind = OracleKind(oracle["kind"])
    except (TypeError, ValueError):
        _fail("oracle_kind")
    for name in ("version", "source_ref"):
        _text(oracle[name])
    _hash(oracle["hash"])
    interface = value["interface"]
    _interface(interface, profile)
    rules = _required_categories(interface, profile)
    _cases(value["cases"], interface, profile, rules)
    files = _candidate_files(value["candidate_files"], target)
    hashes = dict(interface_hash=_digest(dict(target=target, entrypoint=entrypoint, interface=interface)),
                  cases_hash=_digest(value["cases"]),
                  comparator_hash=_digest(dict(version=_COMPARATOR_VERSION, policy=comparison,
                                                profile_rules=_PROFILE_RULES_VERSION)))
    for name, digest in hashes.items():
        if name in value and _hash(value[name]) != digest:
            _fail("declared_digest_mismatch")
        value[name] = digest
    suite_hash_declared = "suite_hash" in value
    claimed_suite_hash = value.pop("suite_hash", None)
    suite_hash = _digest(value)
    if suite_hash_declared and _hash(claimed_suite_hash) != suite_hash:
        _fail("declared_digest_mismatch")
    value["suite_hash"] = suite_hash
    try:
        spec = TestSpec(suite_id=value["suite_id"], suite_version=value["suite_version"],
                        cases_hash=hashes["cases_hash"], source_snapshot_id=value["source_snapshot_id"],
                        interface_hash=hashes["interface_hash"], oracle_kind=oracle_kind,
                        oracle_hash=oracle["hash"], oracle_version=oracle["version"],
                        comparator_hash=hashes["comparator_hash"], harness_hash=value["harness_hash"],
                        support_profile=profile, entrypoints=(entrypoint,),
                        case_ids=tuple(case["case_id"] for case in value["cases"]),
                        required_categories=tuple(sorted(rules)), seed=value["seed"])
    except ContractError:
        _fail("suite_summary_contract")
    frozen_wire = _encoded(_plain(value))
    return PreparedSuite(target, value["vi_path"], entrypoint, hashes["interface_hash"],
                         value["source_snapshot_id"], suite_hash, spec, files, frozen_wire)


def _equal(actual, expected, declared, policy, *, exact=False):
    kind = declared["kind"]
    if kind == "dbl":
        left, right = _dbl(actual), _dbl(expected)
        if exact or not math.isfinite(left) or not math.isfinite(right) or left == right == 0:
            return actual["value"] == expected["value"]
        a, b = Fraction(left), Fraction(right)
        return abs(a - b) <= max(Fraction(policy["abs_tol"]),
                                 Fraction(policy["rel_tol"]) * max(abs(a), abs(b)))
    if kind == "cluster":
        return all(_equal(actual[row["name"]], expected[row["name"]], row["type"], policy,
                          exact=exact) for row in declared["fields"])
    if kind == "array":
        return actual["shape"] == expected["shape"] and all(
            _equal(a, b, declared["element"], policy, exact=exact)
            for a, b in zip(actual["items"], expected["items"]))
    if kind == "waveform":
        return (actual["t0"] == expected["t0"]
                and _equal(actual["dt"], expected["dt"], {"kind": "dbl"}, policy, exact=exact)
                and len(actual["Y"]) == len(expected["Y"])
                and all(_equal(a, b, {"kind": "dbl"}, policy, exact=exact)
                        for a, b in zip(actual["Y"], expected["Y"])))
    return actual == expected


def _checked_suite(suite):
    """Check nominal frozen fields before JSON decoding or equality can run hooks."""
    if type(suite) is not PreparedSuite:
        _fail("comparison_suite_invalid")
    names = ("target", "vi_path", "entrypoint", "interface_hash", "source_snapshot_id", "suite_hash")
    metadata = {name: object.__getattribute__(suite, name) for name in names}
    raw = object.__getattribute__(suite, "_wire_json")
    if (type(raw) is not str or len(raw) > _MAX_BYTES
            or any(type(value) is not str for value in metadata.values())):
        _fail("comparison_suite_invalid")
    spec = object.__getattribute__(suite, "spec")
    files = object.__getattribute__(suite, "candidate_files")
    if type(spec) is not TestSpec or type(files) is not tuple:
        _fail("comparison_suite_invalid")
    summary = {}
    for name in TestSpec.__dataclass_fields__:
        value = object.__getattribute__(spec, name)
        if name == "oracle_kind":
            if type(value) is not OracleKind or type(value.value) is not str:
                _fail("comparison_suite_invalid")
            value = value.value
        elif name in ("entrypoints", "case_ids", "required_categories"):
            if type(value) is not tuple or any(type(item) is not str for item in value):
                _fail("comparison_suite_invalid")
            value = list(value)
        elif name in ("seed", "schema_version"):
            if type(value) is not int:
                _fail("comparison_suite_invalid")
        elif type(value) is not str:
            _fail("comparison_suite_invalid")
        summary[name] = value
    file_data = []
    for item in files:
        if type(item) is not BundleFile:
            _fail("comparison_suite_invalid")
        row = {name: object.__getattribute__(item, name) for name in BundleFile.__dataclass_fields__}
        if type(row["role"]) is not FileRole or type(row["role"].value) is not str:
            _fail("comparison_suite_invalid")
        row["role"] = row["role"].value
        if (any(type(row[name]) is not str for name in ("relative_path", "sha256"))
                or any(type(row[name]) is not int for name in ("size", "schema_version"))):
            _fail("comparison_suite_invalid")
        file_data.append(row)
    _plain(dict(metadata=metadata, summary=summary, files=file_data))
    try:
        checked = prepare_suite(json.loads(raw))
    except (ValueError, TypeError, RecursionError):
        _fail("comparison_suite_invalid")
    if (raw != checked._wire_json
            or any(metadata[name] != object.__getattribute__(checked, name) for name in names)
            or summary != checked.spec.to_dict()
            or file_data != [item.to_dict() for item in checked.candidate_files]):
        _fail("comparison_suite_invalid")
    return checked


def compare_case(suite, case_id, actual: dict) -> ComparisonReport:
    """Compare declared actual data. Even a match is not execution evidence."""
    if type(suite) is not PreparedSuite or type(case_id) is not str:
        _fail("comparison_suite_or_case")
    try:
        checked = _checked_suite(suite)
    except AttributeError:
        _fail("comparison_suite_invalid")
    wire = PreparedSuite.to_dict(checked)
    cases = [case for case in wire["cases"] if case["case_id"] == case_id]
    if len(cases) != 1:
        return ComparisonReport(case_id, False, "protocol_invalid", ("comparison_case_unknown",), 0)
    case, interface, policy = cases[0], wire["interface"], wire["comparison"]
    try:
        observed = _plain(actual)
        _fields(observed, ("schema_version", "suite_hash", "case_id", "entrypoint", "steps"))
        if type(observed["schema_version"]) is not int or observed["schema_version"] != 1:
            _fail("result_schema_version")
        if (observed["suite_hash"] != suite.suite_hash or observed["case_id"] != case_id
                or observed["entrypoint"] != suite.entrypoint):
            _fail("result_binding_mismatch")
        steps = observed["steps"]
        if type(steps) is not list or len(steps) != len(case["steps"]):
            _fail("result_sequence_length")
        for step, planned in zip(steps, case["steps"]):
            _fields(step, ("action", "outputs", "state", "error", "inputs_after"))
            if step["action"] != planned["action"]:
                _fail("result_sequence_action")
            _observation({name: step[name] for name in ("outputs", "state", "error", "inputs_after")},
                         interface, step["action"])
    except ProtocolError as exc:
        return ComparisonReport(case_id, False, "protocol_invalid", (str(exc),), 0)
    reasons, assertions = [], 0
    for index, (step, planned) in enumerate(zip(steps, case["steps"])):
        expected = planned["expected"]
        assertions += 1
        if step["error"] != expected["error"]:
            reasons.append("step_{}_error_mismatch".format(index))
        for name, declarations in (("outputs", interface["outputs"]),
                                    ("state", interface["state"]),
                                    ("inputs_after", interface["inputs"])):
            if planned["action"] == "reset" and name != "state":
                continue
            if name == "outputs" and (step["error"] is not None or expected["error"] is not None):
                continue
            for row in declarations:
                assertions += 1
                if not _equal(step[name][row["name"]], expected[name][row["name"]],
                              row["type"], policy, exact=name == "inputs_after"):
                    reasons.append("step_{}_{}_{}_mismatch".format(index, name, row["name"]))
    return ComparisonReport(case_id, not reasons, "mismatch" if reasons else "matched",
                            tuple(reasons), assertions)
