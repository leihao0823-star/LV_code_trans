"""Generic real-VI behavior probe comparison helpers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from lv_trans.validation.behavior import run_generated, values_match

import pytest

from lv_trans.validation.golden import GoldenCase, GoldenValidator


def golden_contract(case):
    terminals = [{"name": name, "dtype": "fixture-value", "direction":
                  "inout" if name in case.inputs and name in case.expected_outputs else
                  "input" if name in case.inputs else "output"}
                 for name in sorted(set(case.inputs) | set(case.expected_outputs))]
    declaration = {"schema_version": 1, "entrypoint": "fixture", "terminals": terminals}
    return {"generated_signature": json.dumps(declaration), "expected_entrypoint": "fixture",
            "expected_terminals": terminals}


def result_envelope(case, contract, outputs, state=None, role="code"):
    # Independent wire fixture: canonical identity is calculated from the frozen specification.
    material = {"schema_version": 1, "case": asdict(case),
                "interface": json.loads(contract["generated_signature"]), "result_format": "envelope-v1"}
    encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {"schema_version": 1, "case_id": case.vi_path, "entrypoint": contract["expected_entrypoint"],
            "case_digest": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            "role": role, "outputs": outputs, "state": {} if state is None else state}


def test_generated_call_maps_labview_names_case_insensitively():
    def C_to_F(celsius):
        return celsius * 9.0 / 5.0 + 32.0

    assert run_generated(
        C_to_F,
        {"Celsius": 37.0},
        ["Fahrenheit"],
    ) == {"Fahrenheit": 98.6}


def test_behavior_comparison_is_recursive_and_tolerant():
    labview = {"out": [1.0, {"x": 2.0}]}
    generated = {"out": [1.0 + 1e-13, {"x": 2.0}]}
    assert values_match(labview, generated, rel_tol=0.0, abs_tol=1e-12)
    assert not values_match(labview, {"out": [1.1]}, rel_tol=0.0, abs_tol=1e-12)


def test_golden_rejects_wrong_nonempty_interface(tmp_path):
    validator = GoldenValidator(tmp_path / "unused.json")
    assert not validator.validate_interface([{"name": "x", "dtype": "DBL"}], "def unrelated(): pass").passed


@pytest.mark.parametrize("actual,expected", [
    ({"x": float("nan")}, {"x": 1.0}), ({"x": True}, {"x": 1}),
    ({"x": [float("nan")]}, {"x": [1.0]}),
])
def test_golden_rejects_invalid_value_identity(tmp_path, actual, expected):
    assert not GoldenValidator(tmp_path / "unused.json").validate_functional(actual, expected, 1e-9).passed


def test_golden_rejects_empty_noop_suite(tmp_path):
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        GoldenCase("fixture.vi", {}, {}), lambda inputs, state: {}, generated_signature="fixture")
    assert not result.passed


def test_golden_handles_declared_result_envelope(tmp_path):
    case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1})
    contract = golden_contract(case)
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        case, lambda inputs, state: result_envelope(case, contract, {"x": 1}),
        result_format="envelope-v1", **contract)
    assert result.passed
    assert result.code_output == {"x": 1}


@pytest.mark.parametrize("actual, expected, tolerance, passed", [
    ({"x": True}, {"x": True}, 0, True),
    ({"x": False}, {"x": 0}, 0, False),
    ({"x": 1}, {"x": True}, 0, False),
    ({"x": 2 ** 1000}, {"x": 2 ** 1000}, 0, True),
    ({"x": 2 ** 1000 + 1}, {"x": 2 ** 1000}, 10, False),
    ({"x": 1}, {"x": 1.0}, 0, True),
    ({"x": 2 ** 53 + 1}, {"x": float(2 ** 53)}, 0, False),
    ({"x": float(2 ** 53)}, {"x": 2 ** 53 + 1}, 0, False),
    ({"x": 2 ** 53 + 1}, {"x": float(2 ** 53)}, 1, True),
    ({"x": 1.125}, {"x": 1.0}, 0.125, True),
    ({"x": 1.25}, {"x": 1.0}, 0.125, False),
    ({"x": float("nan")}, {"x": float("nan")}, 1, False),
    ({"x": float("inf")}, {"x": float("inf")}, 1, False),
    ({"x": -float("inf")}, {"x": 1}, 1, False),
    ({"x": 1}, {"x": float("nan")}, 1, False),
    ({"x": 2 ** 10000}, {"x": 1.0}, 1, False),
    ({"x": [[1.125, {"z": [None, "s", False]}]]},
     {"x": [[1.0, {"z": [None, "s", False]}]]}, 0.125, True),
    ({"x": [{"z": True}]}, {"x": [{"z": 1}]}, 1, False),
    ({"x": [[float("nan")]]}, {"x": [[1.0]]}, 1, False),
    ({"x": []}, {"x": []}, 0, True),
    ({"x": [1]}, {"x": []}, 0, False),
    ({"x": (1,)}, {"x": [1]}, 0, False),
    ({"x": "1"}, {"x": 1}, 0, False),
    ({"x": None}, {"x": None}, 0, True),
    ({"x": None}, {"x": ""}, 0, False),
    ({"other": 1}, {"x": 1}, 0, False),
    ({"x": {"z": 1, "extra": 2}, "extra": 3}, {"x": {"z": 1}}, 0, True),
    ({1: "x"}, {1: "x"}, 0, False),
    ({"x": 1}, {"x": 1}, -1, False),
    ({"x": 1}, {"x": 1}, float("nan"), False),
    ({"x": 1}, {"x": 1}, float("inf"), False),
    ({"x": 1}, {"x": 1}, True, False),
    ({"x": 1}, {"x": 1}, "0", False),
    ({"x": 1}, {"x": 1}, 2 ** 10000, False),
])
def test_golden_value_contract(tmp_path, actual, expected, tolerance, passed):
    result = GoldenValidator(tmp_path / "unused.json").validate_functional(actual, expected, tolerance)
    assert result.passed is passed


def test_golden_rejects_unknown_values_without_coercion(tmp_path):
    class Trap:
        def __bool__(self):
            pytest.fail("unknown value truthiness")

        def __eq__(self, other):
            pytest.fail("unknown value equality")

        def __float__(self):
            pytest.fail("unknown value conversion")

    class Number(float):
        pass

    class Mapping(dict):
        pass

    validator = GoldenValidator(tmp_path / "unused.json")
    for value in (Trap(), Number(1)):
        assert not validator.validate_functional({"x": value}, {"x": value}, 0).passed
        assert not validator.validate_functional({"x": 1}, {"x": 1}, value).passed
    assert not validator.validate_functional(Mapping(x=1), {"x": 1}, 0).passed
    assert not validator.validate_functional({"x": 1}, Mapping(x=1), 0).passed
    assert not validator.validate_state(Trap(), {}).passed
    assert not validator.validate_state({}, Trap()).passed
    assert validator.validate_functional({"x": 1, "ignored": Trap()}, {"x": 1}, 0).passed
    assert validator.validate_functional({"x": 1, "ignored": float("nan")}, {"x": 1}, 0).passed
    assert not validator.validate_functional({"x": 1, 2: "ignored"}, {"x": 1}, 0).passed


def test_golden_recursive_container_is_not_an_equal_value(tmp_path):
    value = []
    value.append(value)
    assert not GoldenValidator(tmp_path / "unused.json").validate_functional(
        {"x": value}, {"x": value}, 0).passed


@pytest.mark.parametrize("actual, expected, passed", [
    ({"x": [1, {"b": True}]}, {"x": [1, {"b": True}]}, True),
    ({"x": True}, {"x": 1}, False),
    ({"x": [float("nan")]}, {"x": [float("nan")]}, False),
    ({"x": [float("inf")]}, {"x": [float("inf")]}, False),
    ({"x": 1, "extra": 2}, {"x": 1}, False),
    ({"x": {"z": 1, "extra": 2}}, {"x": {"z": 1}}, False),
    ({"x": 1.125}, {"x": 1.0}, False),
])
def test_golden_state_and_sequence_preserve_exact_structure(tmp_path, actual, expected, passed):
    from lv_trans.validation.golden import validate_state_sequence

    validator = GoldenValidator(tmp_path / "unused.json")
    assert validator.validate_state(actual, expected).passed is passed
    assert validate_state_sequence([actual], [expected]).passed is passed
    assert not validate_state_sequence([actual], []).passed


@pytest.mark.parametrize("inputs", [{}, {"x": 1}])
def test_golden_empty_assertions_never_call_runner(tmp_path, inputs):
    from lv_trans.validation.runner import run_golden_for_vi

    calls = []
    def run_code(*args):
        calls.append(args)
        return {}

    case = GoldenCase("fixture.vi", inputs, {})
    result = run_golden_for_vi(case, run_code_fn=run_code,
                              run_lv_fn=lambda *args: pytest.fail("empty case called LV"), generated_signature="fixture")
    assert not result.passed
    assert result.message == "no output or state assertions"
    assert calls == []


def test_golden_zero_input_case_with_assertions_calls_once(tmp_path):
    calls = []
    def run_code(inputs, state):
        calls.append((inputs, state))
        return {"constant": 7}

    case = GoldenCase("fixture.vi", {}, {"constant": 7})
    result = GoldenValidator(tmp_path / "unused.json").validate_all(case, run_code, **golden_contract(case))
    assert result.passed
    assert result.code_output == {"constant": 7}
    assert calls == [({}, {})]


@pytest.mark.parametrize("field, value", [
    ("inputs", []), ("initial_state", None), ("expected_outputs", []),
    ("expected_final_state", []), ("tolerance", float("nan")),
])
def test_golden_invalid_case_never_calls_runner(tmp_path, field, value):
    case = GoldenCase("fixture.vi", {}, {"constant": 7})
    setattr(case, field, value)
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        case, lambda *args: pytest.fail("invalid case executed"), generated_signature="fixture")
    assert not result.passed
    assert result.message


def test_golden_unknown_runner_result_cannot_invoke_get(tmp_path):
    class Trap:
        def get(self, *args):
            pytest.fail("unknown result protocol guessed")

    class Mapping(dict):
        def get(self, *args):
            pytest.fail("dict subclass result protocol guessed")

    validator = GoldenValidator(tmp_path / "unused.json")
    for value in (None, [], Trap(), Mapping(x=1)):
        case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1})
        result = validator.validate_all(case, lambda inputs, state: value, **golden_contract(case))
        assert not result.passed
        assert result.message == "runner output must be a dict"


def test_golden_result_keys_are_checked_before_state_lookup(tmp_path):
    comparisons = []
    class CollidingKey:
        def __hash__(self):
            return hash("state")

        def __eq__(self, other):
            comparisons.append(other)
            return False

    output = {CollidingKey(): 1}
    case = GoldenCase("fixture.vi", {}, {"x": 1})
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        case, lambda inputs, state: output, **golden_contract(case))
    assert not result.passed
    assert result.message == "runner output keys must be strings"
    assert comparisons == []


@pytest.mark.parametrize("damage", [
    "missing_expected", "missing_entrypoint", "entrypoint", "dtype", "direction", "order",
    "version0", "version2", "version_bool", "extra", "missing", "duplicate_key", "text", "invalid_json",
    "duplicate_terminal", "unknown_direction", "input_keys", "output_keys", "protocol", "lv_callback",
    "code_callback", "nonfinite_case", "unknown_case_value",
])
def test_golden_invalid_contract_prevents_both_callbacks(tmp_path, damage):
    from lv_trans.validation.runner import run_golden_for_vi

    case = GoldenCase("fixture.vi", {"x": 1}, {"y": 2})
    contract = golden_contract(case)
    signature = json.loads(contract["generated_signature"])
    code_calls, lv_calls = [], []
    code = lambda *args: code_calls.append(args)
    lv = lambda *args: lv_calls.append(args)
    if damage == "missing_expected": contract["expected_terminals"] = None
    elif damage == "missing_entrypoint": contract["expected_entrypoint"] = ""
    elif damage == "entrypoint": signature["entrypoint"] = "unrelated"
    elif damage in ("dtype", "direction"): signature["terminals"][0][damage] = "wrong"
    elif damage == "order": signature["terminals"].reverse()
    elif damage.startswith("version"): signature["schema_version"] = {"version0": 0, "version2": 2, "version_bool": True}[damage]
    elif damage == "extra": signature["extra"] = 1
    elif damage == "missing": del signature["terminals"]
    elif damage == "duplicate_terminal": signature["terminals"].append(signature["terminals"][0])
    elif damage == "unknown_direction": contract["expected_terminals"][0]["direction"] = "sideways"
    elif damage == "input_keys": case.inputs = {"z": 1}
    elif damage == "output_keys": case.expected_outputs = {"z": 1}
    elif damage == "protocol": contract["result_format"] = "envelope-v2"
    elif damage == "lv_callback": lv = False
    elif damage == "code_callback": code = None
    elif damage == "nonfinite_case": case.inputs["x"] = float("nan")
    elif damage == "unknown_case_value": case.inputs["x"] = object()
    contract["generated_signature"] = json.dumps(signature)
    if damage == "duplicate_key": contract["generated_signature"] = '{"schema_version":1,"schema_version":1}'
    elif damage == "text": contract["generated_signature"] = "def fixture(x): return x"
    elif damage == "invalid_json": contract["generated_signature"] = "{"
    result = run_golden_for_vi(case, run_code_fn=code, run_lv_fn=lv, **contract)
    assert not result.passed
    assert result.message
    assert code_calls == lv_calls == []


@pytest.mark.parametrize("version", [0, 2, True, "1", None])
def test_golden_result_version_is_not_coerced(tmp_path, version):
    case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1})
    contract = golden_contract(case)
    out = result_envelope(case, contract, {"x": 1})
    out["schema_version"] = version
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        case, lambda *args: out, result_format="envelope-v1", **contract)
    assert not result.passed
    assert result.message == "unsupported result schema"


@pytest.mark.parametrize("damage", ["case_id", "entrypoint", "case_digest", "role", "extra", "missing", "old", "outputs", "state"])
def test_golden_bad_result_binding_stops_before_lv(tmp_path, damage):
    from lv_trans.validation.runner import run_golden_for_vi

    case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1})
    contract = golden_contract(case)
    out = result_envelope(case, contract, {"x": 1})
    if damage in ("case_id", "entrypoint", "case_digest", "role"): out[damage] = "wrong"
    elif damage == "extra": out["extra"] = 1
    elif damage == "missing": del out["state"]
    elif damage == "old": out = {"outputs": {"x": 1}, "state": {}}
    else: out[damage] = []
    calls = []
    result = run_golden_for_vi(case, run_code_fn=lambda *args: out,
                              run_lv_fn=lambda *args: calls.append(args), result_format="envelope-v1", **contract)
    assert not result.passed
    assert calls == []


@pytest.mark.parametrize("changed", ["inputs", "expected_outputs", "initial_state", "expected_final_state", "tolerance", "interface"])
def test_golden_result_digest_binds_input_oracle_and_interface(tmp_path, changed):
    validator = GoldenValidator(tmp_path / "unused.json")
    case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1})
    contract = golden_contract(case)
    original = result_envelope(case, contract, {"x": 2})
    if changed == "tolerance":
        case.tolerance = 0.5
    elif changed == "interface":
        contract["expected_terminals"][0]["dtype"] = "new-label"
        signature = json.loads(contract["generated_signature"])
        signature["terminals"][0]["dtype"] = "new-label"
        contract["generated_signature"] = json.dumps(signature)
    else:
        setattr(case, changed, {"x": 2})
    result = validator.validate_all(case, lambda *args: original, result_format="envelope-v1", **contract)
    assert not result.passed and result.message == "result case_digest mismatch"


@pytest.mark.parametrize("protocol", ["flat-v0", "envelope-v1"])
@pytest.mark.parametrize("damage", ["none", "output", "state", "role", "exception"])
def test_golden_code_and_lv_share_comparison_rules(tmp_path, protocol, damage):
    from lv_trans.validation.runner import run_golden_for_vi

    case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1}, expected_final_state={"counter": 1})
    contract = golden_contract(case)
    calls = []
    def run(role):
        def callback(inputs, state):
            calls.append(role)
            if role == "labview" and damage == "exception": raise RuntimeError("fake failure")
            outputs = {"x": True if role == "labview" and damage == "output" else 1}
            final_state = {"counter": True if role == "labview" and damage == "state" else 1}
            if protocol == "flat-v0": return dict(outputs, state=final_state)
            wire_role = "code" if role == "labview" and damage == "role" else role
            return result_envelope(case, contract, outputs, final_state, wire_role)
        return callback
    result = run_golden_for_vi(case, run_code_fn=run("code"), run_lv_fn=run("labview"),
                              result_format=protocol, **contract)
    assert result.passed is (damage == "none" or protocol == "flat-v0" and damage == "role")
    assert calls == ["code", "labview"]
    if result.passed: assert result.lv_output["x"] == 1


def test_golden_envelope_output_names_do_not_select_protocol(tmp_path):
    case = GoldenCase("fixture.vi", {}, {"outputs": 3, "state": 4})
    contract = golden_contract(case)
    validator = GoldenValidator(tmp_path / "unused.json")
    result = validator.validate_all(case, lambda *args: result_envelope(case, contract, {"outputs": 3, "state": 4}),
                                    result_format="envelope-v1", **contract)
    assert result.passed and result.code_output == {"outputs": 3, "state": 4}
    assert not validator.validate_all(case, lambda *args: {"outputs": 3, "state": 4}, **contract).passed


def test_golden_freezes_case_callbacks_and_passed_output(tmp_path):
    from lv_trans.validation.runner import run_golden_for_vi

    case = GoldenCase("fixture.vi", {"x": [1]}, {"x": [1]}, initial_state={"seed": 0})
    contract = golden_contract(case)
    output = {"x": [1]}
    seen = []
    def code(inputs, state):
        inputs["x"].append(99)
        state["seed"] = 99
        case.expected_outputs["x"] = [99]
        case.inputs["x"] = [99]
        case.tolerance = 999
        contract["expected_terminals"].clear()
        return output
    def lv(inputs, state):
        seen.append((inputs, state))
        output["x"].append(99)
        return {"x": [1]}
    result = run_golden_for_vi(case, run_code_fn=code, run_lv_fn=lv, **contract)
    assert result.passed
    assert seen == [({"x": [1]}, {"seed": 0})]
    assert result.code_output == {"x": [1]}


def test_golden_llm_loop_cannot_change_frozen_oracle(tmp_path):
    case = GoldenCase("fixture.vi", {"x": 1}, {"x": 1})
    contract = golden_contract(case)
    calls, fixes = [], []
    def code(*args):
        calls.append(args)
        return {"x": 2}
    def fix(*args):
        fixes.append(args)
        case.expected_outputs["x"] = 2
        return "fake correction"
    result = GoldenValidator(tmp_path / "unused.json").run_with_llm_loop(
        case, code, fix, max_rounds=1, **contract)
    assert not result.passed
    assert len(calls) == 2 and len(fixes) == 1
    invalid = GoldenValidator(tmp_path / "unused.json").run_with_llm_loop(
        case, lambda *args: pytest.fail("invalid code called"), lambda *args: pytest.fail("invalid fix called"))
    assert not invalid.passed


@pytest.mark.parametrize("field", ["case_id", "entrypoint", "case_digest", "role"])
def test_golden_result_identity_rejects_subclass_before_comparison(tmp_path, field):
    class Identity(str):
        def __eq__(self, other):
            pytest.fail("identity subclass compared")

    case = GoldenCase("fixture.vi", {}, {"x": 1})
    contract = golden_contract(case)
    out = result_envelope(case, contract, {"x": 1})
    out[field] = Identity(out[field])
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        case, lambda *args: out, result_format="envelope-v1", **contract)
    assert not result.passed
    assert result.message == "result {} mismatch".format(field)


@pytest.mark.parametrize("protocol", ["flat-v0", "envelope-v1"])
def test_golden_zero_terminal_state_only_case_and_code_exception(tmp_path, protocol):
    from lv_trans.validation.runner import run_golden_for_vi

    case = GoldenCase("fixture.vi", {}, {}, expected_final_state={"counter": 1})
    contract = golden_contract(case)
    calls = []
    def runner(role):
        def callback(inputs, state):
            calls.append(role)
            return ({"state": {"counter": 1}} if protocol == "flat-v0" else
                    result_envelope(case, contract, {}, {"counter": 1}, role))
        return callback
    result = run_golden_for_vi(case, run_code_fn=runner("code"), run_lv_fn=runner("labview"),
                              result_format=protocol, **contract)
    assert result.passed and calls == ["code", "labview"]
    def failure(*args):
        raise RuntimeError("code failed")
    failed = run_golden_for_vi(case, run_code_fn=failure,
                              run_lv_fn=lambda *args: pytest.fail("failed code called LV"),
                              result_format=protocol, **contract)
    assert not failed.passed and failed.message == "code failed"


@pytest.mark.parametrize("protocol, passed", [("flat-v0", True), ("envelope-v1", False)])
def test_golden_explicit_result_value_domains(tmp_path, protocol, passed):
    case = GoldenCase("fixture.vi", {}, {"x": 1})
    contract = golden_contract(case)
    output = {"x": 1, "ignored": float("nan")}
    result = GoldenValidator(tmp_path / "unused.json").validate_all(
        case, lambda *args: output if protocol == "flat-v0" else result_envelope(case, contract, output),
        result_format=protocol, **contract)
    assert result.passed is passed


@pytest.mark.parametrize("left, right", [
    (True, 1), (2 ** 53, 2 ** 53 + 1), (float("inf"), float("inf")),
])
def test_behavior_rejects_false_numeric_identity(left, right):
    assert values_match(left, right, rel_tol=0, abs_tol=0) is False


def test_behavior_empty_outputs_are_rejected_before_execution(tmp_path, monkeypatch):
    from lv_trans.validation import behavior

    calls = []
    def load(*args):
        calls.append("load")
        return lambda: ()
    class Client:
        def run_vi(self, *args, **kwargs):
            calls.append("host")
            return {}
    monkeypatch.setattr(behavior, "load_generated_function", load)
    with pytest.raises(ValueError, match="output"):
        behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "fixture.vi",
            python_module=tmp_path / "fixture.py", function_name="fixture",
            output_names=[], cases=[{}])
    assert calls == []


@pytest.mark.parametrize("left, right, rel_tol, abs_tol, expected", [
    (True, True, 0, 0, True), (False, 0, 1, 1, False),
    (2 ** 10000, 2 ** 10000, 0, 0, True),
    (2 ** 10000 + 1, 2 ** 10000, 10, 10, False),
    (1, 1.0, 0, 0, True), (2 ** 53 + 1, float(2 ** 53), 0, 0, False),
    (float(2 ** 53), 2 ** 53 + 1, 0, 1, True),
    (2 ** 10000, 1.0, 0, 0, False),
    (2 ** 10000, 1.0, 0, 2 ** 10000, True),
    (1.125, 1.0, 0, 0.125, True), (1.25, 1.0, 0, 0.125, False),
    (1000.5, 1000.0, 0.001, 0, True),
    (-1000.5, -1000.0, 0.001, 0, True),
    (float("nan"), float("nan"), 1, 1, False),
    (-float("inf"), -float("inf"), 1, 1, False),
    ({"x": [1, {"b": True}]}, {"x": (1, {"b": True})}, 0, 0, True),
    ({"x": [True]}, {"x": [1]}, 0, 0, False),
    ({"x": float("inf")}, {"x": float("inf")}, 1, 1, False),
    ({"x": 1, "extra": 2}, {"x": 1}, 0, 0, False),
    ({1: "x"}, {1: "x"}, 0, 0, False),
    (None, None, 0, 0, True), ("1", 1, 0, 0, False),
])
def test_behavior_value_domain(left, right, rel_tol, abs_tol, expected):
    assert values_match(left, right, rel_tol=rel_tol, abs_tol=abs_tol) is expected


@pytest.mark.parametrize("field", ["rel_tol", "abs_tol"])
@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "0", None])
def test_behavior_invalid_tolerance_cannot_pass_empty_values(field, value):
    assert values_match({}, {}, **{field: value}) is False


@pytest.mark.parametrize("field, value", [
    ("output_names", []), ("output_names", ["out", "out"]),
    ("output_names", [" "]), ("output_names", [1]), ("output_names", ("out",)),
    ("cases", None), ("cases", {}), ("cases", [None]),
    ("cases", [{1: 1}]), ("cases", [{"": 1}]),
    ("cases", [{"Input A": 1, "input_a": 2}]),
    ("cases", [{"x": [float("nan")]}]),
    ("cases", [{"x": {"nested": float("inf")}}]),
    ("rel_tol", True), ("abs_tol", -1), ("function_name", "not.a.function"),
])
def test_behavior_invalid_configuration_never_loads_or_calls(tmp_path, monkeypatch, field, value):
    from lv_trans.validation import behavior

    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: pytest.fail("invalid configuration loaded code"))
    class Client:
        def run_vi(self, *args, **kwargs):
            pytest.fail("invalid configuration called host")
    kwargs = dict(client=Client(), vi_path=tmp_path / "fixture.vi",
                  python_module=tmp_path / "fixture.py", function_name="fixture",
                  output_names=["out"], cases=[{"x": 1}])
    kwargs[field] = value
    with pytest.raises(ValueError):
        behavior.run_behavior_cases(**kwargs)


def test_behavior_unknown_values_and_subclasses_never_invoke_hooks(tmp_path, monkeypatch):
    from lv_trans.validation import behavior

    class Trap:
        def __bool__(self):
            pytest.fail("opaque truthiness")
        def __eq__(self, other):
            pytest.fail("opaque equality")
        def __float__(self):
            pytest.fail("opaque float coercion")
        def __iter__(self):
            pytest.fail("opaque iteration")
        def __str__(self):
            pytest.fail("opaque string coercion")
    class Number(float):
        def __float__(self):
            pytest.fail("number subclass coercion")
    class Mapping(dict):
        def items(self):
            pytest.fail("mapping subclass iteration")
    class Sequence(list):
        def __iter__(self):
            pytest.fail("sequence subclass iteration")
    class Name(str):
        def lower(self):
            pytest.fail("name subclass normalization")
    for value in (Trap(), Number(1), Mapping(x=1), Sequence([1]), Name("x"), {1}):
        assert values_match(value, value) is False
        assert values_match({}, {}, rel_tol=value) is False
    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: pytest.fail("opaque configuration loaded code"))
    for field, value in (("cases", Trap()), ("cases", [Mapping(x=1)]),
                         ("cases", [{"x": Trap()}]), ("cases", [{Name("x"): 1}]),
                         ("output_names", Sequence(["out"])), ("output_names", [Name("out")]),
                         ("rel_tol", Number(0)), ("function_name", Trap())):
        kwargs = dict(client=object(), vi_path=tmp_path / "fixture.vi",
                      python_module=tmp_path / "fixture.py", function_name="fixture",
                      output_names=["out"], cases=[{}])
        kwargs[field] = value
        with pytest.raises(ValueError):
            behavior.run_behavior_cases(**kwargs)


def test_behavior_cycles_are_rejected_before_execution(tmp_path, monkeypatch):
    from lv_trans.validation import behavior

    cycle = []
    cycle.append(cycle)
    assert values_match(cycle, cycle) is False
    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: pytest.fail("recursive configuration loaded code"))
    with pytest.raises(ValueError, match="recursive"):
        behavior.run_behavior_cases(client=object(), vi_path=tmp_path / "fixture.vi",
            python_module=tmp_path / "fixture.py", function_name="fixture",
            output_names=["out"], cases=[{"x": cycle}])


@pytest.mark.parametrize("cases", [[], [{}]])
def test_behavior_zero_input_constant_has_real_output_assertion(tmp_path, monkeypatch, cases):
    from lv_trans.validation import behavior

    calls = []
    def constant():
        calls.append("generated")
        return 7
    class Client:
        def run_vi(self, vi_path, inputs, outputs, **kwargs):
            calls.append(("host", inputs, outputs))
            return {"out": 7}
    monkeypatch.setattr(behavior, "load_generated_function", lambda *args: constant)
    result = behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "fixture.vi",
        python_module=tmp_path / "fixture.py", function_name="constant",
        output_names=["out"], cases=cases)
    assert result["status"] == "passed" and result["all_match"] is True
    assert len(result["cases"]) == 1
    assert calls == [("host", {}, ["out"]), "generated"]


@pytest.mark.parametrize("positional_only", [False, True])
def test_behavior_binds_every_case_before_any_host_call(tmp_path, monkeypatch, positional_only):
    from lv_trans.validation import behavior

    def ordinary(x):
        pytest.fail("invalid case executed")
    def positional(x, /):
        pytest.fail("invalid positional call executed")
    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: positional if positional_only else ordinary)
    class Client:
        def run_vi(self, *args, **kwargs):
            pytest.fail("invalid later case called host")
    cases = [{"x": 1}] if positional_only else [{"x": 1}, {"y": 2}]
    with pytest.raises((RuntimeError, TypeError)):
        behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "fixture.vi",
            python_module=tmp_path / "fixture.py", function_name="fixture",
            output_names=["out"], cases=cases)


def test_behavior_callbacks_cannot_taint_each_others_inputs(tmp_path, monkeypatch):
    from lv_trans.validation import behavior

    cases, outputs = [{"x": [1]}], ["out"]
    seen = []
    class Client:
        def run_vi(self, vi_path, inputs, output_names, **kwargs):
            inputs["x"][0] = 9
            output_names.clear()
            return {"out": 9}
    def generated(x):
        seen.append(list(x))
        value = x[0]
        x[0] = 4
        return value
    monkeypatch.setattr(behavior, "load_generated_function", lambda *args: generated)
    result = behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "fixture.vi",
        python_module=tmp_path / "fixture.py", function_name="fixture",
        output_names=outputs, cases=cases)
    assert result["status"] == "mismatch" and result["all_match"] is False
    assert seen == [[1]]
    assert cases == [{"x": [1]}] and outputs == ["out"]
    assert result["cases"][0]["inputs"] == {"x": [1]}
    assert result["cases"][0]["generated_outputs"] == {"out": 1}
    assert result["outputs"] == ["out"]


@pytest.mark.parametrize("flag, value", [
    ("--rel-tol", "nan"), ("--abs-tol", "inf"), ("--rel-tol", "-1"),
    ("--output", " "), ("--function", "bad.name"), ("--input", "x=NaN"),
])
def test_behavior_cli_invalid_comparison_never_loads_or_constructs_client(
        tmp_path, monkeypatch, flag, value):
    import sys
    from scripts import run_vi_behavior_probe as probe

    args = ["probe", str(tmp_path / "fixture.vi"), "--output", "out",
            "--python-module", str(tmp_path / "fixture.py"), "--function", "fixture"]
    if flag in ("--output", "--function"):
        args[args.index(flag) + 1] = value
    else:
        args += [flag, value]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(probe, "_load_generated_function",
                        lambda *args: pytest.fail("invalid CLI loaded code"))
    monkeypatch.setattr(probe, "ViAdvisorClient",
                        lambda: pytest.fail("invalid CLI constructed host"))
    with pytest.raises(SystemExit) as exc:
        probe.main()
    assert exc.value.code == 2


def test_behavior_cli_mutation_cannot_create_false_match(tmp_path, monkeypatch, capsys):
    import sys
    from scripts import run_vi_behavior_probe as probe

    class Client:
        restart_count, last_restart_reason = 0, ""
        def run_vi(self, path, inputs, outputs, **kwargs):
            inputs["x"][0] = 9
            outputs.clear()
            return {"out": 9}
        def close(self):
            pass
    monkeypatch.setattr(sys, "argv", ["probe", str(tmp_path / "fixture.vi"), "--output", "out",
        "--python-module", str(tmp_path / "fixture.py"), "--function", "fixture", "--input", "x=[1]"])
    monkeypatch.setattr(probe, "ViAdvisorClient", Client)
    monkeypatch.setattr(probe, "_load_generated_function", lambda *args: lambda x: x[0])
    assert probe.main() == 2
    report = json.loads(capsys.readouterr().out)
    assert report["all_match"] is False
    assert report["cases"][0]["inputs"] == {"x": [1]}
    assert report["cases"][0]["generated_outputs"] == {"out": 1}


def test_behavior_cli_binds_all_cases_before_client(tmp_path, monkeypatch):
    import sys
    from scripts import run_vi_behavior_probe as probe

    monkeypatch.setattr(sys, "argv", ["probe", str(tmp_path / "fixture.vi"), "--output", "out",
        "--python-module", str(tmp_path / "fixture.py"), "--function", "fixture",
        "--case", '{"x":1}', "--case", '{"y":2}'])
    monkeypatch.setattr(probe, "_load_generated_function", lambda *args: lambda x: x)
    monkeypatch.setattr(probe, "ViAdvisorClient",
                        lambda: pytest.fail("invalid later CLI case constructed host"))
    with pytest.raises(SystemExit) as exc:
        probe.main()
    assert exc.value.code == 2


def test_behavior_cli_without_comparison_keeps_vi_only_mode(tmp_path, monkeypatch, capsys):
    import sys
    from scripts import run_vi_behavior_probe as probe

    calls = []
    class Client:
        restart_count, last_restart_reason = 0, ""
        def run_vi(self, path, inputs, outputs, **kwargs):
            calls.append((inputs, outputs))
            return {"out": 7}
        def close(self):
            calls.append("close")
    monkeypatch.setattr(sys, "argv", ["probe", str(tmp_path / "fixture.vi"), "--output", "out",
                                    "--input", "x=1", "--rel-tol", "inf"])
    monkeypatch.setattr(probe, "ViAdvisorClient", Client)
    monkeypatch.setattr(probe, "_load_generated_function",
                        lambda *args: pytest.fail("VI-only probe loaded Python"))
    assert probe.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert "all_match" not in report
    assert calls == [({"x": 1}, ["out"]), "close"]


def test_behavior_mapping_keys_and_sequence_subclasses_do_not_invoke_hooks():
    class Key:
        def __hash__(self):
            return hash("x")
        def __eq__(self, other):
            pytest.fail("opaque mapping key compared")
    class Sequence(list):
        def __len__(self):
            pytest.fail("sequence subclass length")
    assert values_match({Key(): 1}, {"x": 1}) is False
    with pytest.raises(RuntimeError, match="arity"):
        run_generated(lambda: Sequence([1, 2]), {}, ["a", "b"])


def test_behavior_prepared_values_keep_tuple_shape_and_own_nested_inputs():
    from lv_trans.validation.behavior import prepare_behavior_cases

    original = [{"x": (1, [2])}]
    prepared = prepare_behavior_cases(output_names=["out"], cases=original)
    assert type(prepared[0]["x"]) is tuple
    prepared[0]["x"][1][0] = 3
    assert original == [{"x": (1, [2])}]


def test_behavior_finite_float_boundary_preserves_math_isclose_rounding():
    assert values_match(1.1, 0.1, rel_tol=1 / 1.1, abs_tol=0) is True
    assert values_match(1.1, 0.1, rel_tol=2 ** 10000, abs_tol=0) is True


def test_behavior_unknown_type_checks_and_diagnostics_do_not_invoke_metaclass_hooks():
    from lv_trans.validation.behavior import prepare_behavior_cases

    class Meta(type):
        def __eq__(cls, other):
            pytest.fail("unknown metaclass compared")
        def __getattribute__(cls, name):
            if name == "__name__":
                pytest.fail("unknown class name read")
            return type.__getattribute__(cls, name)
    class Opaque(metaclass=Meta):
        pass
    value = Opaque()
    assert values_match(value, value) is False
    with pytest.raises(ValueError, match="unsupported"):
        prepare_behavior_cases(output_names=["out"], cases=[{"x": value}])
    with pytest.raises(RuntimeError, match="arity"):
        run_generated(lambda: value, {}, ["a", "b"])


def test_a03_shared_result_type_keeps_legacy_import_and_pickle_identity():
    import pickle
    from lv_trans.contracts.generated_result import GeneratedRunResult
    from lv_trans.validation.golden import GeneratedRunResult as Legacy
    from lv_trans.validation import GeneratedRunResult as Public

    assert GeneratedRunResult is Legacy is Public
    assert GeneratedRunResult.__module__ == "lv_trans.validation.golden"
    value = GeneratedRunResult(1, "case", "entry", "digest", "code", {"x": [1]}, {})
    assert pickle.loads(pickle.dumps(value)) == value
    assert pickle.loads(b"clv_trans.validation.golden\nGeneratedRunResult\n.") is Legacy
    assert pickle.loads(b"clv_trans.contracts.generated_result\nGeneratedRunResult\n.") is Legacy


@pytest.mark.parametrize("result_format", ["flat-v0", "named-outputs-v0", "envelope-v1"])
def test_a03_shared_result_decodes_only_declared_format(result_format):
    from lv_trans.contracts.generated_result import decode_generated_result

    identity = dict(case_id="case", entrypoint="entry", case_digest="a" * 64, role="code")
    if result_format == "envelope-v1":
        raw = dict(schema_version=1, outputs={"x": [1]}, state={"s": 2}, **identity)
    else:
        raw = {"outputs": {"x": 1}, "state": {"s": 2}}
    value = decode_generated_result(raw, result_format=result_format, **identity)
    assert (value.case_id, value.entrypoint, value.case_digest, value.role) == tuple(identity.values())
    if result_format == "envelope-v1":
        assert value.schema_version == 1 and value.outputs == {"x": [1]} and value.state == {"s": 2}
        raw["outputs"]["x"][0] = 9
        assert value.outputs == {"x": [1]}
    else:
        assert value.schema_version == 0 and value.outputs is raw
        assert value.state == ({"s": 2} if result_format == "flat-v0" else {})


@pytest.mark.parametrize("field", ["schema_version", "case_id", "entrypoint", "case_digest", "role", "extra"])
def test_a03_shared_envelope_rejects_mismatched_identity_and_extra_fields(field):
    from lv_trans.contracts.generated_result import decode_generated_result

    identity = dict(case_id="case", entrypoint="entry", case_digest="a" * 64, role="code")
    raw = dict(schema_version=1, outputs={"x": 1}, state={}, **identity)
    raw[field] = "wrong" if field != "schema_version" else True
    with pytest.raises(ValueError):
        decode_generated_result(raw, result_format="envelope-v1", **identity)
    with pytest.raises(ValueError):
        decode_generated_result({"outputs": {"x": 1}, "state": {}},
                                result_format="envelope-v1", **identity)


def test_a03_shared_decoder_rejects_opaque_selector_and_payload_without_hooks():
    from lv_trans.contracts.generated_result import decode_generated_result

    hooks = []
    class Meta(type):
        def __eq__(cls, other):
            hooks.append("metaclass")
            raise AssertionError("opaque type compared")
    class Opaque(metaclass=Meta):
        def __eq__(self, other):
            hooks.append("equality")
            raise AssertionError("opaque value compared")
        def __bool__(self):
            hooks.append("truth")
            raise AssertionError("opaque truth")
    identity = dict(case_id="case", entrypoint="entry", case_digest="a" * 64, role="code")
    with pytest.raises(ValueError, match="format"):
        decode_generated_result({}, result_format=Opaque(), **identity)
    with pytest.raises(ValueError, match="unsupported"):
        decode_generated_result(dict(schema_version=1, outputs={"x": Opaque()}, state={}, **identity),
                                result_format="envelope-v1", **identity)
    identity["role"] = Opaque()
    with pytest.raises(ValueError, match="role"):
        decode_generated_result(dict(schema_version=1, outputs={}, state={}, case_id="case",
            entrypoint="entry", case_digest="a" * 64, role="code"),
            result_format="envelope-v1", **identity)
    assert not hooks


@pytest.mark.parametrize("name", ["state", "outputs"])
def test_a03_behavior_library_uses_explicit_named_output_dto_and_original_rows(tmp_path, monkeypatch, name):
    from lv_trans.validation import behavior
    from lv_trans.contracts.generated_result import decode_generated_result

    records, calls = [], []
    nested = {"outputs": [1], "state": {"x": 2}}
    def decode(value, **kwargs):
        result = decode_generated_result(value, **kwargs)
        records.append(result)
        assert kwargs["result_format"] == "named-outputs-v0"
        return result
    class Client:
        def run_vi(self, *args, **kwargs):
            calls.append("reference")
            return {name: nested}
    def generated():
        calls.append("code")
        return nested
    monkeypatch.setattr(behavior, "load_generated_function", lambda *args: generated)
    monkeypatch.setattr(behavior, "decode_generated_result", decode)
    result = behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "local.vi",
        python_module=tmp_path / "local.py", function_name="local", output_names=[name], cases=[{}])
    assert calls == ["reference", "code"]
    assert result["all_match"] and result["status"] == "passed"
    assert set(result) == {"status", "vi", "python_module", "function", "outputs", "cases", "all_match"}
    assert result["cases"] == [dict(inputs={}, labview_outputs={name: nested},
                                  generated_outputs={name: nested}, match=True)]
    assert [item.role for item in records] == ["labview", "code"]
    assert records[0].case_digest == records[1].case_digest and records[0].entrypoint == "local"
    assert records[0].outputs == records[1].outputs == {name: nested}
    assert records[0].state == records[1].state == {}


def test_a03_behavior_cli_uses_shared_decoder_without_changing_json_or_exit(tmp_path, monkeypatch, capsys):
    import sys
    from scripts import run_vi_behavior_probe as probe
    from lv_trans.validation import behavior
    from lv_trans.contracts.generated_result import decode_generated_result

    records, calls = [], []
    def decode(value, **kwargs):
        records.append(kwargs)
        return decode_generated_result(value, **kwargs)
    class Client:
        restart_count, last_restart_reason = 0, ""
        def run_vi(self, *args, **kwargs):
            calls.append("reference")
            return {"state": 7}
        def close(self):
            calls.append("closed")
    def generated():
        calls.append("code")
        return 7
    monkeypatch.setattr(sys, "argv", ["probe", str(tmp_path / "local.vi"), "--output", "state",
        "--python-module", str(tmp_path / "local.py"), "--function", "local"])
    monkeypatch.setattr(probe, "ViAdvisorClient", Client)
    monkeypatch.setattr(probe, "_load_generated_function", lambda *args: generated)
    monkeypatch.setattr(behavior, "decode_generated_result", decode)
    assert probe.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {"vi", "cases", "restart_count", "last_restart_reason",
                           "python_module", "function", "all_match"}
    assert report["cases"] == [dict(inputs={}, labview_outputs={"state": 7},
                                  generated_outputs={"state": 7}, match=True)]
    assert calls == ["reference", "code", "closed"]
    assert [item["role"] for item in records] == ["labview", "code"]
    assert all(item["result_format"] == "named-outputs-v0" for item in records)


@pytest.mark.parametrize("reference", [None, [1], {1: 1}, {"wrong": 1}])
def test_a03_behavior_invalid_reference_remains_mismatch_without_new_exception(tmp_path, monkeypatch, reference):
    from lv_trans.validation import behavior

    class Client:
        def run_vi(self, *args, **kwargs):
            return reference
    monkeypatch.setattr(behavior, "load_generated_function", lambda *args: lambda: 1)
    result = behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "local.vi",
        python_module=tmp_path / "local.py", function_name="local", output_names=["out"], cases=[{}])
    assert result["status"] == "mismatch" and result["all_match"] is False
    assert result["cases"][0]["labview_outputs"] is reference


def test_a03_behavior_identity_preserves_tuple_and_large_integer_surrogate_support():
    from lv_trans.validation.behavior import _behavior_run_identity

    args = ("case", "entry")
    first = _behavior_run_identity(*args, {"x": (1, [2])}, ["out"], 0, 0)
    second = _behavior_run_identity(*args, {"x": [1, [2]]}, ["out"], 0, 0)
    assert first != second
    huge = 2 ** 20000
    value = _behavior_run_identity(*args, {"x": huge, "text": "\ud800"}, ["out"], huge, 0)
    assert len(value[2]) == 64
    assert value == _behavior_run_identity(*args, {"x": huge, "text": "\ud800"}, ["out"], huge, 0)


@pytest.mark.parametrize("value", [2 ** 20000, "\ud800"], ids=["large-integer", "surrogate"])
def test_a03_behavior_library_keeps_large_integer_and_surrogate_comparison(tmp_path, monkeypatch, value):
    from lv_trans.validation import behavior

    calls = []
    class Client:
        def run_vi(self, path, inputs, output_names, **kwargs):
            calls.append("reference")
            return {"out": inputs["x"]}
    def generated(x):
        calls.append("code")
        return x
    monkeypatch.setattr(behavior, "load_generated_function", lambda *args: generated)
    result = behavior.run_behavior_cases(client=Client(), vi_path=tmp_path / "local.vi",
        python_module=tmp_path / "local.py", function_name="local", output_names=["out"],
        cases=[{"x": value}], rel_tol=0, abs_tol=2 ** 20000)
    assert result["status"] == "passed" and result["all_match"]
    assert calls == ["reference", "code"]
    assert result["cases"][0]["generated_outputs"]["out"] == value
