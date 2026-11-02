"""Pure suite and actual-value contracts; no runner or source qualification."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, replace

import pytest

from lv_trans.delivery.contracts import BundleFile, OracleKind, TestSpec as SuiteSpec
from lv_trans.validation.test_protocol import ProtocolError, compare_case, prepare_suite


pytestmark = pytest.mark.contract

HASH = "a" * 64
SOURCE_HASH = "b" * 64
HARNESS_HASH = "c" * 64


def dbl(value):
    if type(value) is str:
        return {"tag": "dbl", "value": value}
    return {"tag": "dbl", "value": float(value).hex()}


def make_case(case_id, inputs, outputs, categories, *, state=None, error=None):
    return {
        "case_id": case_id,
        "categories": list(categories),
        "initial_state": {},
        "steps": [{"action": "call", "inputs": deepcopy(inputs), "expected": {
            "outputs": deepcopy(outputs), "state": {} if state is None else deepcopy(state),
            "error": deepcopy(error), "inputs_after": deepcopy(inputs),
        }}],
    }


def make_suite_payload(target="python"):
    """Independent boolean identity wire fixture, with both input-domain values."""
    suffix = ".py" if target == "python" else ".c"
    files = [{"schema_version": 1, "role": "source", "relative_path": "module" + suffix,
              "sha256": SOURCE_HASH, "size": 32}]
    if target == "c":
        files.append({"schema_version": 1, "role": "header", "relative_path": "module.h",
                      "sha256": HASH, "size": 16})
    return {
        "schema_version": 1, "target": target, "vi_path": "C:/declared/main.vi",
        "entrypoint": "convert", "suite_id": "boolean-identity", "suite_version": "1",
        "source_snapshot_id": "declared-snapshot",
        "interface": {
            "abi": "declared-call-v1",
            "inputs": [{"name": "x", "type": {"kind": "bool"}}],
            "outputs": [{"name": "y", "type": {"kind": "bool"}}],
            "state": [], "errors": [], "effects": [], "reset": "not_applicable",
        },
        "support_profile": "pure-compute-v1",
        "comparison": {"abs_tol": 0.0, "rel_tol": 0.0,
                       "signed_zero": "strict", "nan": "explicit"},
        "oracle": {"kind": "reviewed_reference", "hash": HASH,
                   "version": "review-1", "source_ref": "reviewed-reference-1"},
        "harness_hash": HARNESS_HASH, "seed": 0, "candidate_files": files,
        "cases": [make_case("false", {"x": False}, {"y": False}, ["normal", "boolean"]),
                  make_case("true", {"x": True}, {"y": True}, ["boolean"])],
    }


def make_actual(suite, case):
    """Build only the explicitly declared actual protocol, independently of product helpers."""
    return {"schema_version": 1, "suite_hash": suite.suite_hash,
            "case_id": case["case_id"], "entrypoint": suite.entrypoint,
            "steps": [dict({"action": step["action"]}, **deepcopy(step["expected"]))
                      for step in case["steps"]]}


def make_output_suite(value_type, value):
    payload = make_suite_payload()
    payload["interface"]["inputs"] = []
    payload["interface"]["outputs"] = [{"name": "y", "type": deepcopy(value_type)}]
    payload["cases"] = [make_case("normal", {}, {"y": value}, ["normal"])]
    return payload


def make_float_suite():
    payload = make_suite_payload()
    for direction, name in (("inputs", "x"), ("outputs", "y")):
        payload["interface"][direction] = [{"name": name, "type": {"kind": "dbl"}}]
    payload["cases"] = [make_case("normal", {"x": dbl(1)}, {"y": dbl(1)}, ["normal"])]
    for label in ("nan", "+inf", "-inf"):
        payload["cases"].append(make_case(label, {"x": dbl(label)}, {"y": dbl(label)},
                                          ["float_nonfinite"]))
    for label in ("+0", "-0"):
        payload["cases"].append(make_case(label, {"x": dbl(label)}, {"y": dbl(label)},
                                          ["signed_zero"]))
    return payload


def make_state_suite():
    payload = make_suite_payload()
    payload["support_profile"] = "state-sequence-v1"
    payload["interface"]["inputs"] = []
    payload["interface"]["state"] = [{"name": "flag", "type": {"kind": "bool"}}]
    payload["interface"]["reset"] = "initial_state"
    payload["cases"] = []
    for case_id, initial in (("toggle-reset", False), ("toggle-reset-true", True)):
        steps = []
        for action, flag in (("call", not initial), ("call", initial),
                             ("reset", initial), ("call", not initial)):
            steps.append({"action": action, "inputs": {}, "expected": {
                "outputs": {} if action == "reset" else {"y": flag},
                "state": {"flag": flag}, "error": None, "inputs_after": {},
            }})
        payload["cases"].append({
            "case_id": case_id, "initial_state": {"flag": initial},
            "categories": ["normal", "boolean", "state_sequence", "reset"], "steps": steps,
        })
    return payload


def test_prepared_suite_roundtrip_is_deeply_frozen_and_never_execution_proof():
    payload = make_suite_payload()
    suite = prepare_suite(payload)
    assert suite.target == "python"
    assert suite.vi_path == payload["vi_path"]
    assert suite.entrypoint == "convert"
    assert suite.source_snapshot_id == "declared-snapshot"
    assert type(suite.spec) is SuiteSpec
    assert suite.spec.interface_hash == suite.interface_hash
    assert suite.spec.case_ids == ("false", "true")
    assert set(suite.spec.required_categories) == {"normal", "boolean"}
    assert type(suite.candidate_files) is tuple
    assert all(type(item) is BundleFile for item in suite.candidate_files)
    original = suite.to_dict()
    payload["cases"][0]["steps"][0]["expected"]["outputs"]["y"] = True
    copy = suite.to_dict()
    copy["interface"]["inputs"][0]["name"] = "changed"
    copy["candidate_files"][0]["size"] = 999
    assert suite.to_dict() == original
    assert prepare_suite(original).suite_hash == suite.suite_hash
    with pytest.raises(FrozenInstanceError):
        suite.target = "c"
    report = compare_case(suite, "false", make_actual(suite, original["cases"][0]))
    assert report.matched is True
    assert report.status == "matched"
    assert report.compared_assertions > 0
    assert report.execution_verified is False
    assert report.reasons == ()
    with pytest.raises(FrozenInstanceError):
        report.execution_verified = True
    for numeric_bool in (0, 1):
        actual = make_actual(suite, original["cases"][0])
        actual["steps"][0]["outputs"]["y"] = numeric_bool
        assert compare_case(suite, "false", actual).matched is False


def test_comparison_revalidates_frozen_suite_metadata_and_nested_summary():
    payload = make_suite_payload()
    for field, changed in (("entrypoint", "forged"), ("suite_hash", HASH),
                           ("candidate_files", ())):
        suite = prepare_suite(payload)
        actual = make_actual(suite, payload["cases"][0])
        object.__setattr__(suite, field, changed)
        with pytest.raises(ProtocolError):
            compare_case(suite, "false", actual)
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    object.__setattr__(suite.spec, "seed", 1)
    with pytest.raises(ProtocolError):
        compare_case(suite, "false", actual)


def test_forged_prepared_suite_rejects_string_subclasses_and_summary_hooks():
    calls = []

    class HostileString(str):
        def startswith(self, *args, **kwargs):
            calls.append("startswith")
            raise AssertionError("string hook called")

        def encode(self, *args, **kwargs):
            calls.append("encode")
            raise AssertionError("string hook called")

        def __eq__(self, other):
            calls.append("eq")
            raise AssertionError("string hook called")

    class HostileValue:
        def __eq__(self, other):
            calls.append("value_eq")
            raise AssertionError("summary hook called")

        def __str__(self):
            calls.append("value_str")
            raise AssertionError("summary hook called")

    payload = make_suite_payload()
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    forged = replace(suite, _wire_json=HostileString(suite._wire_json))
    with pytest.raises(ProtocolError):
        compare_case(forged, "false", actual)
    forged = replace(suite, spec=HostileValue())
    with pytest.raises(ProtocolError):
        compare_case(forged, "false", actual)
    object.__setattr__(suite.spec, "suite_id", HostileValue())
    with pytest.raises(ProtocolError):
        compare_case(suite, "false", actual)
    assert calls == []


@pytest.mark.parametrize("field", ["interface_hash", "cases_hash", "comparator_hash", "suite_hash"])
def test_declared_digest_must_match_full_material(field):
    payload = make_suite_payload()
    payload[field] = "0" * 64
    with pytest.raises(ProtocolError):
        prepare_suite(payload)


def test_explicit_null_suite_hash_is_not_treated_as_an_absent_digest():
    payload = make_suite_payload()
    payload["suite_hash"] = None
    with pytest.raises(ProtocolError):
        prepare_suite(payload)


def test_interface_comparison_candidate_and_oracle_material_change_identity():
    original = make_suite_payload()
    baseline = prepare_suite(original)
    variants = []
    item = deepcopy(original)
    item["comparison"]["abs_tol"] = 0.25
    variants.append(item)
    item = deepcopy(original)
    item["candidate_files"][0]["sha256"] = HASH
    variants.append(item)
    item = deepcopy(original)
    item["oracle"]["source_ref"] = "another-reviewed-reference"
    variants.append(item)
    item = deepcopy(original)
    item["interface"]["outputs"][0]["name"] = "different_y"
    for case in item["cases"]:
        outputs = case["steps"][0]["expected"]["outputs"]
        outputs["different_y"] = outputs.pop("y")
    variants.append(item)
    for variant in variants:
        assert prepare_suite(variant).suite_hash != baseline.suite_hash
    untrusted = deepcopy(original)
    untrusted["oracle"]["kind"] = "model_generated"
    suite = prepare_suite(untrusted)
    assert suite.spec.oracle_kind is OracleKind.MODEL_GENERATED
    assert compare_case(suite, "false", make_actual(suite, untrusted["cases"][0])).execution_verified is False


def test_candidate_files_require_target_source_and_c_header_without_reading_them():
    suite = prepare_suite(make_suite_payload("c"))
    assert suite.target == "c"
    assert [item.relative_path for item in suite.candidate_files] == ["module.c", "module.h"]
    invalid = []
    payload = make_suite_payload("c")
    payload["candidate_files"].pop()
    invalid.append(payload)
    payload = make_suite_payload()
    payload["candidate_files"] = []
    invalid.append(payload)
    for path in ("../module.py", "C:/module.py", "CON.py", "module.c"):
        payload = make_suite_payload()
        payload["candidate_files"][0]["relative_path"] = path
        invalid.append(payload)
    payload = make_suite_payload()
    payload["candidate_files"].append(deepcopy(payload["candidate_files"][0]))
    invalid.append(payload)
    for payload in invalid:
        with pytest.raises(ProtocolError):
            prepare_suite(payload)


def test_payload_rejects_unknown_unsupported_and_empty_observation_contracts():
    invalid = []
    for field, value in (("schema_version", True), ("target", "both"), ("seed", True),
                         ("support_profile", "arbitrary-v1"), ("cases", []),
                         ("source_binding_hash", HASH), ("runner", {"qualified": True})):
        payload = make_suite_payload()
        payload[field] = value
        invalid.append(payload)
    for value in (["network"], ["filesystem"], ["device"]):
        payload = make_suite_payload()
        payload["interface"]["effects"] = value
        invalid.append(payload)
    payload = make_output_suite({"kind": "variant"}, None)
    invalid.append(payload)
    payload = make_suite_payload()
    payload["interface"]["outputs"] = []
    for case in payload["cases"]:
        case["steps"][0]["expected"]["outputs"] = {}
    invalid.append(payload)
    for payload in invalid:
        with pytest.raises(ProtocolError):
            prepare_suite(payload)


def test_profile_categories_require_actual_boundary_witnesses():
    payload = make_suite_payload()
    payload["cases"] = payload["cases"][:1]
    with pytest.raises(ProtocolError):
        prepare_suite(payload)
    payload = make_suite_payload()
    payload["cases"][0]["categories"] = ["normal", "not_applicable"]
    with pytest.raises(ProtocolError):
        prepare_suite(payload)
    payload = make_float_suite()
    suite = prepare_suite(payload)
    assert {"normal", "float_nonfinite", "signed_zero"} <= set(suite.spec.required_categories)
    payload["cases"] = [case for case in payload["cases"] if case["case_id"] != "-inf"]
    with pytest.raises(ProtocolError):
        prepare_suite(payload)


def test_input_integer_boundaries_are_checked_per_declared_width():
    payload = make_suite_payload()
    for direction, name in (("inputs", "x"), ("outputs", "y")):
        payload["interface"][direction] = [{"name": name, "type": {"kind": "i32"}}]
    payload["cases"] = [
        make_case("minimum", {"x": -(2 ** 31)}, {"y": -(2 ** 31)}, ["normal", "integer_boundary"]),
        make_case("maximum", {"x": 2 ** 31 - 1}, {"y": 2 ** 31 - 1}, ["integer_boundary"]),
    ]
    suite = prepare_suite(payload)
    assert compare_case(suite, "maximum", make_actual(suite, payload["cases"][1])).matched
    payload["cases"][1]["steps"][0]["inputs"]["x"] = 7
    payload["cases"][1]["steps"][0]["expected"]["inputs_after"]["x"] = 7
    payload["cases"][1]["steps"][0]["expected"]["outputs"]["y"] = 7
    with pytest.raises(ProtocolError):
        prepare_suite(payload)


def test_nested_input_categories_require_real_empty_and_boundary_values():
    payload = make_suite_payload()
    payload["interface"]["inputs"] = [{"name": "x", "type": {
        "kind": "cluster", "fields": [
            {"name": "label", "type": {"kind": "string"}},
            {"name": "samples", "type": {"kind": "array", "element": {"kind": "i32"},
                                         "rank": 1, "shape": [None]}},
        ],
    }}]
    payload["cases"] = [
        make_case("boundaries", {"x": {"label": "samples", "samples": {
            "shape": [2], "items": [-(2 ** 31), 2 ** 31 - 1]}}}, {"y": True},
                  ["normal", "cluster", "array_shape", "integer_boundary"]),
        make_case("empty", {"x": {"label": "", "samples": {"shape": [0], "items": []}}},
                  {"y": False}, ["cluster", "string_empty", "array_shape", "array_empty"]),
    ]
    suite = prepare_suite(payload)
    assert set(suite.spec.required_categories) == {
        "normal", "cluster", "string_empty", "array_shape", "array_empty", "integer_boundary",
    }
    assert compare_case(suite, "boundaries", make_actual(suite, payload["cases"][0])).matched
    for field, value in (("label", "nonempty"), ("samples", {"shape": [1], "items": [0]})):
        invalid = deepcopy(payload)
        step = invalid["cases"][1]["steps"][0]
        step["inputs"]["x"][field] = deepcopy(value)
        step["expected"]["inputs_after"]["x"][field] = deepcopy(value)
        with pytest.raises(ProtocolError):
            prepare_suite(invalid)


def test_fixed_zero_dimension_array_does_not_require_unreachable_element_categories():
    payload = make_suite_payload()
    payload["interface"]["inputs"] = [{"name": "x", "type": {
        "kind": "array", "element": {"kind": "bool"}, "rank": 3,
        "shape": [100000, 100000, 0],
    }}]
    payload["cases"] = [make_case(
        "empty", {"x": {"shape": [100000, 100000, 0], "items": []}}, {"y": False},
        ["normal", "array_shape", "array_empty"],
    )]
    suite = prepare_suite(payload)
    assert set(suite.spec.required_categories) == {"normal", "array_shape", "array_empty"}
    assert compare_case(suite, "empty", make_actual(suite, payload["cases"][0])).matched


def test_waveform_input_requires_empty_samples_and_all_float_special_categories():
    payload = make_suite_payload()
    payload["interface"]["inputs"] = [{"name": "x", "type": {"kind": "waveform"}}]
    stamp = {"epoch": "labview-1904", "seconds": 0, "fraction": 0}
    populated = {"t0": stamp, "dt": dbl(0.5),
                 "Y": [dbl(value) for value in ("nan", "+inf", "-inf", "+0", "-0")]}
    empty = {"t0": stamp, "dt": dbl(0.5), "Y": []}
    payload["cases"] = [
        make_case("specials", {"x": populated}, {"y": True},
                  ["normal", "waveform", "timestamp", "array_shape", "float_nonfinite", "signed_zero"]),
        make_case("empty", {"x": empty}, {"y": False},
                  ["waveform", "timestamp", "array_shape", "array_empty"]),
    ]
    suite = prepare_suite(payload)
    assert set(suite.spec.required_categories) == {
        "normal", "waveform", "timestamp", "array_shape", "array_empty", "float_nonfinite", "signed_zero",
    }
    for case in payload["cases"]:
        assert compare_case(suite, case["case_id"], make_actual(suite, case)).matched
    invalid = deepcopy(payload)
    invalid["cases"].pop()
    with pytest.raises(ProtocolError):
        prepare_suite(invalid)
    invalid = deepcopy(payload)
    step = invalid["cases"][0]["steps"][0]
    del step["inputs"]["x"]["Y"][0]
    del step["expected"]["inputs_after"]["x"]["Y"][0]
    with pytest.raises(ProtocolError):
        prepare_suite(invalid)


@pytest.mark.parametrize("kind,minimum,maximum", [
    ("i32", -(2 ** 31), 2 ** 31 - 1),
    ("i64", -(2 ** 63), 2 ** 63 - 1),
    ("u32", 0, 2 ** 32 - 1),
])
def test_integer_comparison_preserves_width_and_bool_float_distinctions(kind, minimum, maximum):
    for expected in (minimum, maximum):
        payload = make_output_suite({"kind": kind}, expected)
        suite = prepare_suite(payload)
        actual = make_actual(suite, payload["cases"][0])
        assert compare_case(suite, "normal", actual).matched
        for wrong in (minimum - 1, maximum + 1, True, float(expected)):
            changed = deepcopy(actual)
            changed["steps"][0]["outputs"]["y"] = wrong
            report = compare_case(suite, "normal", changed)
            assert report.matched is False
            assert report.execution_verified is False
    payload = make_output_suite({"kind": kind}, maximum + 1)
    with pytest.raises(ProtocolError):
        prepare_suite(payload)


def test_tagged_float_nonfinite_signed_zero_and_finite_tolerance_are_explicit():
    for expected in ("nan", "+inf", "-inf", "+0", "-0"):
        payload = make_output_suite({"kind": "dbl"}, dbl(expected))
        suite = prepare_suite(payload)
        actual = make_actual(suite, payload["cases"][0])
        assert compare_case(suite, "normal", actual).matched
        wrong = deepcopy(actual)
        wrong["steps"][0]["outputs"]["y"] = dbl("-0" if expected == "+0" else "+0")
        assert compare_case(suite, "normal", wrong).matched is False
    payload = make_output_suite({"kind": "dbl"}, dbl(10))
    payload["comparison"]["abs_tol"] = 0.125
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    actual["steps"][0]["outputs"]["y"] = dbl(10.125)
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["outputs"]["y"] = dbl(10.25)
    assert compare_case(suite, "normal", actual).matched is False
    payload["comparison"] = {"abs_tol": 0.0, "rel_tol": 0.125,
                             "signed_zero": "strict", "nan": "explicit"}
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    actual["steps"][0]["outputs"]["y"] = dbl(11)
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["outputs"]["y"] = dbl(12)
    assert compare_case(suite, "normal", actual).matched is False
    payload = make_output_suite({"kind": "dbl"}, dbl("+0"))
    payload["comparison"]["abs_tol"] = 0.125
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    actual["steps"][0]["outputs"]["y"] = dbl(0.125)
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["outputs"]["y"] = dbl("-0")
    assert compare_case(suite, "normal", actual).matched is False
    for raw in (float("nan"), float("inf"), 1.0, {"tag": "dbl", "value": "1.0"}):
        with pytest.raises(ProtocolError):
            prepare_suite(make_output_suite({"kind": "dbl"}, raw))


def test_comparison_policy_rejects_nonfinite_negative_and_silent_relaxations():
    for field, value in (("abs_tol", -1), ("abs_tol", float("nan")),
                         ("rel_tol", float("inf")), ("rel_tol", True),
                         ("signed_zero", "ignore"), ("nan", "equal-to-anything")):
        payload = make_suite_payload()
        payload["comparison"][field] = value
        with pytest.raises(ProtocolError):
            prepare_suite(payload)
    for required in ("abs_tol", "rel_tol", "signed_zero", "nan"):
        payload = make_suite_payload()
        del payload["comparison"][required]
        with pytest.raises(ProtocolError):
            prepare_suite(payload)


def test_input_mutation_is_not_hidden_by_output_tolerance():
    payload = make_float_suite()
    payload["comparison"]["abs_tol"] = 0.125
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    actual["steps"][0]["outputs"]["y"] = dbl(1.125)
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["inputs_after"]["x"] = dbl(1.125)
    assert compare_case(suite, "normal", actual).matched is False


def test_array_shape_and_cluster_keys_are_exact_even_when_flat_values_match():
    array_type = {"kind": "array", "element": {"kind": "i32"}, "rank": 2,
                  "shape": [None, None]}
    array = {"shape": [2, 2], "items": [1, 2, 3, 4]}
    payload = make_output_suite(array_type, array)
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["outputs"]["y"]["shape"] = [1, 4]
    assert compare_case(suite, "normal", actual).matched is False
    empty = make_output_suite(array_type, {"shape": [0, 2], "items": []})
    empty_suite = prepare_suite(empty)
    assert compare_case(empty_suite, "normal", make_actual(empty_suite, empty["cases"][0])).matched
    for malformed in ({"shape": [2, 2], "items": [1, 2, 3]},
                      {"shape": [2], "items": [1, 2]},
                      {"shape": [True, 2], "items": [1, 2]},
                      {"shape": [1, 1], "items": [True]}):
        with pytest.raises(ProtocolError):
            prepare_suite(make_output_suite(array_type, malformed))
    cluster_type = {"kind": "cluster", "fields": [
        {"name": "enabled", "type": {"kind": "bool"}},
        {"name": "samples", "type": array_type},
    ]}
    payload = make_output_suite(cluster_type, {"enabled": True, "samples": array})
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    assert compare_case(suite, "normal", actual).matched
    for field in ("enabled", "samples"):
        changed = deepcopy(actual)
        del changed["steps"][0]["outputs"]["y"][field]
        assert compare_case(suite, "normal", changed).matched is False
    actual["steps"][0]["outputs"]["y"]["unexpected"] = 3
    assert compare_case(suite, "normal", actual).matched is False


def test_timestamp_waveform_fields_and_time_domain_are_checked():
    stamp = {"epoch": "labview-1904", "seconds": 123, "fraction": 2 ** 63}
    payload = make_output_suite({"kind": "timestamp"}, stamp)
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["outputs"]["y"]["fraction"] += 1
    assert compare_case(suite, "normal", actual).matched is False
    for field, value in (("epoch", "unix"), ("seconds", True),
                         ("fraction", -1), ("fraction", 2 ** 64)):
        invalid = dict(stamp, **{field: value})
        with pytest.raises(ProtocolError):
            prepare_suite(make_output_suite({"kind": "timestamp"}, invalid))
    invalid = deepcopy(stamp)
    del invalid["epoch"]
    with pytest.raises(ProtocolError):
        prepare_suite(make_output_suite({"kind": "timestamp"}, invalid))
    waveform = {"t0": stamp, "dt": dbl(0.5), "Y": [dbl("+0"), dbl("nan"), dbl(1)]}
    payload = make_output_suite({"kind": "waveform"}, waveform)
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    assert compare_case(suite, "normal", actual).matched
    actual["steps"][0]["outputs"]["y"]["dt"] = dbl(1)
    assert compare_case(suite, "normal", actual).matched is False
    for dt in (dbl("+0"), dbl("-0"), dbl("nan"), dbl("+inf"), dbl(-1)):
        invalid = deepcopy(waveform)
        invalid["dt"] = dt
        with pytest.raises(ProtocolError):
            prepare_suite(make_output_suite({"kind": "waveform"}, invalid))


def test_state_sequence_requires_reset_and_checks_every_intermediate_state():
    payload = make_state_suite()
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][0])
    assert compare_case(suite, "toggle-reset", actual).matched
    for step in range(4):
        changed = deepcopy(actual)
        changed["steps"][step]["state"]["flag"] = not changed["steps"][step]["state"]["flag"]
        assert compare_case(suite, "toggle-reset", changed).matched is False
    for remove in (1, 2, 3):
        invalid = deepcopy(payload)
        del invalid["cases"][0]["steps"][remove]
        with pytest.raises(ProtocolError):
            prepare_suite(invalid)
    invalid = deepcopy(payload)
    invalid["cases"][0]["steps"][2]["expected"]["state"]["flag"] = True
    with pytest.raises(ProtocolError):
        prepare_suite(invalid)
    invalid = deepcopy(payload)
    for case in invalid["cases"]:
        steps = case["steps"]
        case["steps"] = [deepcopy(steps[index]) for index in (0, 2, 3, 2, 3)]
    with pytest.raises(ProtocolError):
        prepare_suite(invalid)


def test_exact_error_contract_and_declared_error_coverage():
    payload = make_output_suite({"kind": "bool"}, True)
    errors = [{"code": "range", "status": 1}, {"code": "state", "status": 2}]
    payload["interface"]["errors"] = errors
    payload["cases"].extend(make_case(error["code"], {}, {}, ["exact_error"], error=error)
                            for error in errors)
    suite = prepare_suite(payload)
    actual = make_actual(suite, payload["cases"][1])
    assert compare_case(suite, "range", actual).matched
    actual["steps"][0]["error"] = {"code": "state", "status": 2}
    assert compare_case(suite, "range", actual).matched is False
    actual["steps"][0]["error"] = {"code": "range", "status": True}
    assert compare_case(suite, "range", actual).matched is False
    payload["cases"].pop()
    with pytest.raises(ProtocolError):
        prepare_suite(payload)


def test_actual_envelope_identity_plan_and_guest_proof_fields_are_rejected():
    payload = make_suite_payload()
    suite = prepare_suite(payload)
    original = make_actual(suite, payload["cases"][0])
    invalid = []
    for field, value in (("schema_version", True), ("suite_hash", HASH),
                         ("case_id", "true"), ("entrypoint", "other"),
                         ("passed", True), ("assertion_count", 99), ("steps", [])):
        invalid.append(dict(deepcopy(original), **{field: value}))
    changed = deepcopy(original)
    changed["steps"][0]["passed"] = True
    invalid.append(changed)
    changed = deepcopy(original)
    changed["steps"][0]["outputs"]["other"] = False
    invalid.append(changed)
    for actual in invalid:
        report = compare_case(suite, "false", actual)
        assert report.matched is False
        assert report.status == "protocol_invalid"
        assert report.reasons
        assert report.execution_verified is False
    assert compare_case(suite, "missing", original).matched is False


def test_nonbuiltin_hooks_cycles_and_unsupported_values_are_rejected_without_hooks():
    calls = []

    class HostileDict(dict):
        def keys(self):
            calls.append("keys")
            raise AssertionError("mapping hook called")

        def __iter__(self):
            calls.append("iter")
            raise AssertionError("mapping hook called")

        def __getitem__(self, key):
            calls.append("getitem")
            raise AssertionError("mapping hook called")

    class HostileString(str):
        def strip(self):
            calls.append("strip")
            raise AssertionError("string hook called")

    for payload in (HostileDict(), dict(make_suite_payload(), vi_path=HostileString("main.vi"))):
        with pytest.raises(ProtocolError):
            prepare_suite(payload)
    payload = make_suite_payload()
    payload["interface"] = HostileDict()
    with pytest.raises(ProtocolError):
        prepare_suite(payload)
    cyclic = make_suite_payload()
    cyclic["cases"] = [cyclic]
    with pytest.raises(ProtocolError):
        prepare_suite(cyclic)
    payload = make_suite_payload()
    payload["oracle"]["source_ref"] = object()
    with pytest.raises(ProtocolError):
        prepare_suite(payload)
    suite = prepare_suite(make_suite_payload())
    assert compare_case(suite, "false", HostileDict()).matched is False
    assert calls == []
