"""Shared naming, conservative contracts and observable readability regressions."""
from __future__ import annotations

import ast
from copy import deepcopy
from pathlib import Path

import pytest

from lv_trans.codegen.artifact_contract import candidate_violations, c_tokens, comments
from lv_trans.codegen.readability_plan import prepare_codegen, measure_readability, format_source
from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.codegen.c_gen import CGenerator
from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
from lv_trans.ir.optimize import optimize
from lv_trans.quality.constants import apply_constants
from lv_trans.quality.stmt import parse_lines, count_uses


def example_module():
    return IrModule("/example/Demo.vi", "Demo", "function", body=[
        TypedIrNode(IrNodeKind.ASSIGN, {"target": "ter_AB", "value": "6.28319"},
                    source_line="ter_AB = 6.28319", semantic_name="angular_scale", confidence=0.9),
        TypedIrNode(IrNodeKind.ASSIGN, {"target": "result", "value": "ter_AB * 2"},
                    source_line="result = ter_AB * 2"),
        TypedIrNode(IrNodeKind.RETURN, {"value": "result"}, source_line="return result"),
    ])


@pytest.mark.parametrize('target', ['python', 'c'])
def test_panel_contract_is_independent_and_blocks_invalid_adapter(tmp_path, target):
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.codegen import generate_from_ir
    from lv_trans.pipeline.code_quality_gate import run_code_quality_gate, CodeQualityGateConfig
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.sdk import SDKLibrary

    pseudo = ('ctl_a=panel.addArray(label="a",is_indicator=False,dim=1,dtype="I32",data=[])\n'
              'ctl_b=panel.addArray(label="b",is_indicator=False,dim=1,dtype="I32",data=[])\n'
              'ctl_result=panel.addArray(label="result",is_indicator=True,dim=1,dtype="I32")\n'
              'x=viarray.build_array(ctl_a.t,ctl_b.t)\nx.connectTo(ctl_result.t)\n')
    module = build_module_from_pseudo(Path('Calculation.vi'), pseudo,
        '#Function Prototype#\n```python\nvibridge.subvi("Calculation.vi",)\n```', SDKLibrary())
    prepared = prepare_codegen(module, [])
    language = TargetLanguage.PYTHON if target == 'python' else TargetLanguage.C
    source, header, quality, lowering = generate_from_ir(module, [], language)
    assessed = quality['readability']['contract']
    assert assessed['panel_adapter']['violations'] == []
    assert assessed['panel_adapter']['status'] == ('passed' if target == 'python' else 'not_verified')
    assert module.terminals == []
    if target == 'python':
        panel_fn = next(node for node in ast.parse(source).body
                        if isinstance(node, ast.FunctionDef) and node.name == 'Calculation_panel')
        returned = next(node for node in ast.walk(panel_fn) if isinstance(node, ast.Return))
        result_name = returned.value.id
        candidates = [source.replace('a: List[int], b: List[int]', 'b: List[int], a: List[int]'),
                      source.replace('return ' + result_name, 'return ' + result_name + ', ' + result_name),
                      source.replace('def Calculation_panel(', 'def Wrong_adapter(')]
    else:
        candidates = [source.replace('const lv_array_i32 * a, const lv_array_i32 * b',
                                     'const lv_array_i32 * b, const lv_array_i32 * a'),
                      source.replace('lv_array_i32 *out_result)', 'double *out_result)'),
                      source.replace('Calculation_panel(', 'Wrong_adapter(')]
    for candidate in candidates:
        contract = prepared.contract.assess_execution(candidate, target, module, header)
        assert contract['status'] == 'failed', candidate
        assert contract['panel_adapter']['violations'], candidate
        report = deepcopy(quality)
        report['readability']['contract'] = contract
        gate = run_code_quality_gate(vi_name='Calculation', target=target, source=candidate,
            output_dir=tmp_path, quality_report=report, lowering_report=lowering,
            config=CodeQualityGateConfig(review_with_ai=False))
        assert gate.blocked


def test_name_plan_stable_copy_and_comment_insertion():
    module = example_module()
    before = deepcopy(module)
    a = prepare_codegen(module, [])
    assert module == before
    module.body.insert(0, TypedIrNode(IrNodeKind.COMMENT, {"text": "A useful explanation"}))
    b = prepare_codegen(module, [])
    assert a.name_plan.fingerprint == b.name_plan.fingerprint
    assert a.name_plan.mapping("python") == a.name_plan.mapping("c")
    assert a.name_plan.mapping("python")["ter_AB"] == "angular_scale"


def test_name_plan_emit_preserves_literals_comments_and_external_names():
    plan = prepare_codegen(example_module(), []).name_plan
    source = 'def demo():\n    # ter_AB is original wire\n    ter_AB = 6.28319\n    result = ter_AB * 2\n    print("ter_AB")\n    return result\n'
    renamed, report = plan.emit(source, "python")
    assert report["changed"]
    assert 'print("ter_AB")' in renamed
    assert "# ter_AB is original wire" in renamed
    assert "angular_scale = 6.28319" in renamed
    assert not candidate_violations(source, renamed)
    namespace = {}
    exec(renamed, namespace)
    assert namespace["demo"]() == 6.28319 * 2


def test_unicode_columns_preserve_literals_and_rename_all_local_references():
    plan = prepare_codegen(example_module(), []).name_plan
    baseline = ('def demo():\n    text = "电压🙂"; ter_AB = 6.28319\n'
                '    return text, ter_AB\n')
    renamed, diagnostic = plan.emit(baseline, "python")
    assert diagnostic["changed"] and diagnostic["applied"] == 2
    assert 'text = "电压🙂"; angular_scale = 6.28319' in renamed
    assert not candidate_violations(baseline, renamed)
    namespace = {}
    exec(renamed, namespace)
    assert namespace["demo"]() == ("电压🙂", 6.28319)
    report = measure_readability(renamed, "python", plan, [diagnostic])
    assert report["actual_naming"]["applied_symbols"] == 1


@pytest.mark.parametrize("expression", ['f"电压={ter_AB:.2f}"', 'f"{ter_AB=}"'])
def test_fstring_local_references_are_never_partially_renamed(expression):
    plan = prepare_codegen(example_module(), []).name_plan
    baseline = 'def demo():\n    ter_AB = 6.28319\n    return ' + expression + '\n'
    renamed, diagnostic = plan.emit(baseline, "python")
    before, after = {}, {}
    exec(baseline, before)
    exec(renamed, after)
    assert after["demo"]() == before["demo"]()
    assert not candidate_violations(baseline, renamed)
    report = measure_readability(renamed, "python", plan, [diagnostic])
    if diagnostic["skipped"]:
        assert renamed == baseline and diagnostic["applied"] == 0
        assert report["actual_naming"]["applied_symbols"] == 0
    else:
        # Tokenization differs across supported Python versions. A supported
        # emission must update the definition and every f-string reference.
        names = {n.id for n in ast.walk(ast.parse(renamed)) if isinstance(n, ast.Name)}
        assert "ter_AB" not in names and "angular_scale" in names
        assert report["actual_naming"]["applied_symbols"] == 1


@pytest.mark.parametrize("candidate", [
    "def demo(x):\n    value = x - 2\n    return value\n",
    "def demo(x):\n    value = x + 3\n    return value\n",
    "def changed(x):\n    value = x + 2\n    return value\n",
    "def demo(y):\n    value = y + 2\n    return value\n",
    "def demo(x):\n    value = x + 2\n    return x\n",
])
def test_full_ast_rejects_semantic_or_public_changes(candidate):
    baseline = "def demo(x):\n    ter_A = x + 2\n    return ter_A\n"
    assert candidate_violations(baseline, candidate)


def test_alpha_rename_accepted_but_call_order_and_unsupported_rejected():
    baseline = "def demo(x):\n    ter_A = first(x) + second(x)\n    return ter_A\n"
    assert not candidate_violations(baseline, baseline.replace("ter_A", "combined"))
    assert candidate_violations(baseline, baseline.replace("first(x) + second(x)", "second(x) + first(x)"))
    assert candidate_violations(baseline, baseline.replace("second(x)", "unknown(x)"))
    assert candidate_violations("invalid (", "invalid (")
    reflected = "def f():\n    x = 1\n    return locals()\n"
    assert candidate_violations(reflected, reflected.replace("x =", "y ="))


def test_lowering_comments_and_return_slots_cannot_disappear():
    baseline = "def f(x, y):\n    # UNLOWERED original\n    return x, y\n"
    assert candidate_violations(baseline, baseline.replace("    # UNLOWERED original\n", ""))
    assert candidate_violations(baseline, baseline.replace("return x, y", "return y, x"))


def test_c_token_contract_preserves_operators_literals_pointers_and_calls():
    baseline = "double demo(double x) { double ter_A = x + 6.28319; return ter_A; }"
    assert not candidate_violations(baseline, baseline.replace("ter_A", "scaled"), "c")
    for old, new in [("+", "-"), ("6.28319", "6.283185307179586"), ("double x", "double *x"),
                     ("return ter_A", "return other(ter_A)")]:
        assert candidate_violations(baseline, baseline.replace(old, new), "c")


def test_optimizer_keeps_uncertain_self_reads_and_comments():
    module = example_module()
    module.body = [TypedIrNode(IrNodeKind.COMMENT, {"text": "ordinary note"}),
                   TypedIrNode(IrNodeKind.RAW, {"text": ""}),
                   TypedIrNode(IrNodeKind.ASSIGN, {"target": "unknown", "value": "unknown"}),
                   TypedIrNode(IrNodeKind.ASSIGN, {"target": "obj.x", "value": "obj.x"}),
                   TypedIrNode(IrNodeKind.ASSIGN, {"target": "x", "value": "1"}),
                   TypedIrNode(IrNodeKind.ASSIGN, {"target": "x", "value": "x"})]
    original = deepcopy(module)
    result = optimize(module)
    assert module == original
    assert len(result.body) == 4
    assert result.body[0].kind == IrNodeKind.COMMENT
    assert result.body[1].attrs["target"] == "unknown"
    assert result.body[2].attrs["target"] == "obj.x"
    assert optimize(result) == result


def test_numeric_literal_and_comment_def_use():
    stmts = parse_lines(['    x = 6.28319', '    text = "6.28319"', '    # x x x', '    return x'])
    unchanged, needs_math = apply_constants(stmts)
    assert not needs_math
    assert unchanged[0].expr == "6.28319"
    assert unchanged[1].expr == '"6.28319"'
    assert count_uses("x", stmts) == 1


def test_cross_language_reports_and_direct_generator_compatibility():
    module = example_module()
    py = PythonGenerator()
    c = CGenerator()
    source, header = py.generate(module, [])
    h, c_source = c.generate(module, [])
    assert header is None and "#ifndef" in h and '#include "Demo.h"' in c_source
    assert "angular_scale" in source and "angular_scale" in c_source
    assert "6.28319" in source and "6.28319" in c_source
    for generator in (py, c):
        report = generator.last_quality_report["readability"]
        assert report["schema_version"] == 1
        assert report["states"]["behavior"] == "not_verified"
        assert report["states"]["compile"] == "not_run"
    assert py.last_quality_report["readability"]["name_plan_fingerprint"] == c.last_quality_report["readability"]["name_plan_fingerprint"]


def test_report_na_and_real_def_use():
    empty = measure_readability("def f():\n    return 1\n", "python")
    assert empty["naming"]["ratio"] is None
    assert empty["structure"]["single_use_temporaries"] == 0
    report = measure_readability("def f():\n    x = 1\n    # x x x\n    return x\n", "python")
    assert report["structure"]["single_use_temporaries"] == 1
    assert report["comments"]["explanatory"] == 1


def test_default_annotation_and_binding_relationships_are_not_alpha_locals():
    baseline = "def f(a=external):\n    ter_A = a + 1\n    ter_B = a + 2\n    return ter_A, ter_B\n"
    assert candidate_violations(baseline, baseline.replace("return ter_A, ter_B", "return ter_A, ter_A"))
    assert candidate_violations(baseline, baseline.replace("a=external", "a=other"))
    annotation = "def f(a: int) -> int:\n    local = a + 1\n    return local\n"
    assert candidate_violations(annotation, annotation.replace("a: int", "a: float"))
    outer = "def f(a=local):\n    local = a + 1\n    return local\n"
    assert candidate_violations(outer, outer.replace("local", "other"))


def test_emit_does_not_rename_fields_keyword_arguments_or_public_names():
    plan = prepare_codegen(example_module(), []).name_plan
    baseline = 'def demo(x):\n    ter_AB = x.ter_AB\n    result = external(ter_AB=ter_AB)\n    return result\n'
    source, diagnostic = plan.emit(baseline, "python")
    assert diagnostic["changed"]
    assert "def demo(x):" in source
    assert "x.ter_AB" in source
    assert "external(ter_AB=angular_scale)" in source
    assert not candidate_violations(baseline, source)


@pytest.mark.parametrize("source", [
    "int f(int x) { { int local = x; } return x; }",
    "int f() { use(global); int global = 1; return global; }",
    "int f() { for (int i = 0; i < 3; ++i) {} return 1; }",
    "#define VALUE 1\nint f() { int local = VALUE; return local; }",
    "int f() { int local = 1; return local; } int g() { return 2; }",
    "not C",
])
def test_c_unsupported_scopes_are_rejected_not_guessed(source):
    assert candidate_violations(source, source.replace("local", "renamed"), "c")


def test_ai_semantic_contribution_outcomes_and_sensitive_errors():
    from lv_trans.ai.semantic_adapter import make_ai_semantic_fn
    from lv_trans.compat.normalizer import InternalFormat
    from lv_trans.semantic.document import build_semantic_document

    internal = InternalFormat(vi_path="/demo.vi", vi_name="demo", pseudo="", subvi_info="")
    class Client:
        enabled = True
        response = {"bindings": []}
        def chat_json(self, *args):
            if isinstance(self.response, Exception):
                raise self.response
            return self.response
    client = Client()
    empty = build_semantic_document(internal, ai_fn=make_ai_semantic_fn(client))
    assert empty.ai_contribution["outcome"] == "empty"
    assert "ai_semantic" not in empty.sources
    client.response = RuntimeError("private-provider-token")
    failed = build_semantic_document(internal, ai_fn=make_ai_semantic_fn(client))
    assert failed.ai_contribution["outcome"] == "failed"
    assert "private-provider-token" not in str(failed)
    client.enabled = False
    disabled = build_semantic_document(internal, ai_fn=make_ai_semantic_fn(client))
    assert disabled.ai_contribution["outcome"] == "disabled"
    client.enabled = True
    client.response = {"bindings": [{"id": "ter_AB", "semantic_name": "speed", "confidence": 0.9}]}
    contributed = build_semantic_document(internal, ai_fn=make_ai_semantic_fn(client))
    assert contributed.ai_contribution == {"outcome": "contributed", "binding_count": 1}
    assert "ai_semantic" in contributed.sources


def test_generator_epoch_invalidates_old_registry(tmp_path):
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.registry.hashing import GENERATOR_VERSION
    from lv_trans.registry.registry import ConversionRegistry
    vi = tmp_path / "demo.vi"
    vi.write_bytes(b"fixture")
    source = tmp_path / "demo.py"
    source.write_text("pass\n", encoding="utf-8")
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    from lv_trans.batch.freshness import SourceIdentity, build_manifest, make_extraction_record
    from lv_trans.registry.hashing import sha256_text
    import json
    ir, extraction, report = tmp_path / "ir.json", tmp_path / "extract.json", tmp_path / "proof.json"
    ir.write_text("{}", encoding="utf-8")
    extraction.write_text(json.dumps(make_extraction_record(vi, "pseudo", "interface")), encoding="utf-8")
    proof = dict(target="python", generated=True, source_file=str(source), contract="passed",
                 syntax="passed", lowering="SUCCESS", compile="not_run", runtime="not_run", behavior="not_verified")
    report.write_text(json.dumps(proof), encoding="utf-8")
    facts = dict(ir_hash=sha256_text("ir"), interface_hash=sha256_text("interface"),
                 semantic_hash=sha256_text("not_run"), semantic_state="not_run",
                 source_identity=SourceIdentity.capture(vi), dep_hashes={}, generation_policy="test",
                 mode="dev", component_fingerprint=sha256_text("component"),
                 exported_dependency_fingerprint=sha256_text("export"), target_entry_hash=sha256_text("entry"))
    record = registry.register(vi, source, **facts, ir_file=ir, pseudo_file=extraction, artifact=proof,
                               manifest=build_manifest("python", source, ir=ir, extraction=extraction, report=report))
    assert record.generator_version == GENERATOR_VERSION
    assert not record.candidate_only
    assert registry.check_freshness(vi, **facts, dep_keys=[]).eligible
    record.generator_version = GENERATOR_VERSION - 1
    decision = registry.check_freshness(vi, **facts, dep_keys=[])
    assert not decision.eligible
    assert "generator_version_changed" in decision.reasons


def test_undefined_wire_is_not_hidden_by_semantic_name():
    module = example_module()
    module.body[0].attrs["value"] = "ter_DEAD + 1"
    module.body[0].source_line = "ter_AB = ter_DEAD + 1"
    generator = PythonGenerator()
    source, _ = generator.generate(module, [])
    assert generator.last_lowering_report.has_unlowered
    assert "UNLOWERED" in source
    assert any("ter_DEAD" in entry.source_line for entry in generator.last_lowering_report.unsupported)
    namespace = {}
    exec(source, namespace)
    with pytest.raises(NotImplementedError):
        namespace["Demo"]()


def sdk_call_module():
    from lv_trans.sdk.library import SDKLibrary, ParamSignature, SubVISignature

    path = str(Path("/example/ReadSensor.vi").resolve())
    sdk = SDKLibrary(subvi_signatures={path: SubVISignature(path, returns=[
        ParamSignature("Measured Voltage", is_indicator=True),
        ParamSignature("Status Code", is_indicator=True),
    ])})
    module = IrModule("/example/Read.vi", "Read", "function", body=[
        TypedIrNode(IrNodeKind.CALL, {"call_kind": "subvi", "subvi_path": path,
                    "callee_fn": "ReadSensor", "resolved": True, "targets": ["ter_A", "ter_B"],
                    "args": "", "index_suffix": ""}, source_line="ter_A, ter_B = ReadSensor()",
                    semantic_name="untrusted_whole_tuple_name", confidence=0.99),
        TypedIrNode(IrNodeKind.RETURN, {"value": "ter_A, ter_B"}),
    ])
    return module, sdk


def test_verified_sdk_returns_outrank_semantic_and_follow_real_slots():
    module, sdk = sdk_call_module()
    original = deepcopy(module)
    prepared = prepare_codegen(module, [], sdk=sdk)
    symbols = {s.identity.original: s for s in prepared.name_plan.symbols}
    assert symbols["ter_A"].canonical == "measured_voltage"
    assert symbols["ter_B"].canonical == "status_code"
    assert symbols["ter_A"].source == symbols["ter_B"].source == "subvi_return"
    assert prepared.name_plan.mapping("python") == prepared.name_plan.mapping("c")
    generator = PythonGenerator()
    generator.prepared_context = prepared
    source, _ = generator.generate(module, [])
    namespace = {"ReadSensor": lambda: (6.28319, 12)}
    exec(source, namespace)
    assert namespace["Read"]() == (6.28319, 12)
    assert "measured_voltage, status_code = ReadSensor()" in source
    assert module == original and prepared.module == original
    assert generator.last_quality_report["readability"]["actual_naming"]["applied_symbols"] == 2


@pytest.mark.parametrize("case", ["no_sdk", "unresolved", "indexed", "arity", "same_stem", "conflict", "relative"])
def test_sdk_return_names_require_exact_unambiguous_evidence(case):
    from lv_trans.sdk.library import SubVISignature, ParamSignature

    module, sdk = sdk_call_module()
    call = module.body[0]
    signature = next(iter(sdk.subvi_signatures.values()))
    if case == "no_sdk":
        sdk = None
    elif case == "unresolved":
        call.attrs["resolved"] = False
    elif case == "indexed":
        call.attrs["index_suffix"] = "[0]"
    elif case == "arity":
        signature.returns.pop()
    elif case == "same_stem":
        signature.path = str(Path("/other/ReadSensor.vi").resolve())
    elif case == "relative":
        call.attrs["subvi_path"] = "ReadSensor.vi"
    else:
        sdk.subvi_signatures["duplicate"] = SubVISignature(signature.path, returns=[
            ParamSignature("Other Voltage"), ParamSignature("Other Status")])
    plan = prepare_codegen(module, [], sdk=sdk).name_plan
    assert all(s.source != "subvi_return" for s in plan.symbols)
    assert plan.diagnostics and all(d["status"] == "skipped" for d in plan.diagnostics)
    assert "untrusted_whole_tuple_name" not in plan.mapping("python").values()


def test_cluster_fields_are_ordered_evidence_not_arbitrary_attrs():
    module = IrModule("/example/Fields.vi", "Fields", "function", body=[
        TypedIrNode(IrNodeKind.CLUSTER_UNBUNDLE,
                    {"op": "cluster_get", "source": "sample", "fields": ["Voltage", "Current"],
                     "targets": ["ter_A", "ter_B"]}, semantic_name="whole_cluster", confidence=0.9),
    ])
    plan = prepare_codegen(module, []).name_plan
    assert plan.mapping("python") == {"ter_A": "voltage", "ter_B": "current"}
    assert all(s.source == "cluster_field" for s in plan.symbols)
    baseline = 'def fields(sample):\n    ter_A, ter_B = sample["Voltage"], sample["Current"]\n    return ter_A, ter_B\n'
    renamed, _ = plan.emit(baseline, "python")
    assert 'sample["Voltage"]' in renamed and 'sample["Current"]' in renamed
    assert not candidate_violations(baseline, renamed)
    module.body[0].attrs["fields"] = ["Only One"]
    assert all(s.source != "cluster_field" for s in prepare_codegen(module, []).name_plan.symbols)
    module.body[0].kind = IrNodeKind.ASSIGN
    module.body[0].attrs["fields"] = ["Voltage", "Current"]
    assert all(s.source != "cluster_field" for s in prepare_codegen(module, []).name_plan.symbols)


def test_structural_roles_come_from_canonical_ir_and_preserve_identity(tmp_path):
    from lv_trans.pipeline.ir_stage import build_module_from_pseudo
    from lv_trans.sdk.library import SDKLibrary

    pseudo = (
        "def Collect(values):\n"
        '    ForLoop_4=main_diagram.addForLoop(N=None,Label="For Loop")\n'
        "    loopTunnel_5=ForLoop_4.addInput(values,index=True)\n"
        "    reg_3=ForLoop_4.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with ForLoop_4.diagram as diagram_5:\n"
        "        current=loopTunnel_5.ti+reg_3.tli\n"
        "        current.connectTo(write_terminal)\n"
        "        Tunnel_6=ForLoop_4.addOutput(current,index=True).to\n"
        "    return Tunnel_6\n"
    )
    module = build_module_from_pseudo(tmp_path / "Collect.vi", pseudo, "", SDKLibrary())
    original = deepcopy(module)
    plan = prepare_codegen(module, []).name_plan
    symbols = {s.identity.original: s for s in plan.symbols}
    assert symbols["i_forloop_4"].identity.role == "index"
    assert symbols["item_5"].identity.role == "tunnel_value"
    assert symbols["reg_3"].identity.role == "state"
    assert symbols["Tunnel_6"].identity.role == "tunnel_value"
    generator = PythonGenerator()
    source, _ = generator.generate(module, [])
    namespace = {}
    exec(source, namespace)
    assert namespace["Collect"]([1, 2, 3]) == [1, 3, 6]
    assert "for " + symbols["i_forloop_4"].python in source
    assert not generator.last_lowering_report.has_unlowered
    assert module == original
    unknown = deepcopy(module)
    unknown.body[-1].attrs["text"] = "return Tunnel_missing"
    unknown.body[-1].source_line = "return Tunnel_missing"
    generator.generate(unknown, [])
    assert any(entry.kind == "DiagramControlFlow" and "Tunnel_missing" in entry.source_line
               for entry in generator.last_lowering_report.unsupported)
    # A generated-looking prefix or invented attribute is not structural proof.
    ordinary = IrModule("/example/Plain.vi", "Plain", "function", body=[
        TypedIrNode(IrNodeKind.ASSIGN, {"target": "reg_1", "value": "1", "index_var": "ter_X"}),
    ])
    plain = prepare_codegen(ordinary, []).name_plan
    assert plain.symbols[0].identity.role == "value"
    assert "ter_X" not in plain.mapping("python")


@pytest.mark.parametrize("target, baseline", [
    ("python", 'def demo(x):\n    ter_A=x*6.28319+0x10\n    text="ter_A\\n  6.28319" # keep original\n    # UNLOWERED original\n    return first(ter_A,x = x),second(text)\n'),
    ("c", '#include <math.h>\ndouble demo(double x) { double ter_A=x*6.28319+0x1.fp+2; /* keep original */\n/* UNLOWERED original */\nreturn first(ter_A,x)+second(L"ter_A  6.28319"); }\n'),
])
def test_safe_formatting_preserves_literals_comments_and_full_structure(target, baseline):
    formatted, report = format_source(baseline, target)
    assert report["changed"] and not report["skipped"]
    assert report["applied"] > 0 and report["idempotent"] is True
    assert not candidate_violations(baseline, formatted, target)
    assert comments(baseline, target) == comments(formatted, target)
    assert "6.28319" in formatted
    if target == "python":
        assert ast.dump(ast.parse(baseline)) == ast.dump(ast.parse(formatted))
    else:
        assert formatted.startswith("#include <math.h>\n")
        assert 'L"ter_A  6.28319"' in formatted and "0x1.fp+2" in formatted
        significant = lambda s: [(k, t) for k, t, _, _ in c_tokens(s) if k != "space"]
        assert significant(baseline) == significant(formatted)
    again, second = format_source(formatted, target)
    assert again == formatted and not second["changed"] and second["applied"] == 0
    assert all(delta == 0 or delta is None for delta in second["delta"].values())


@pytest.mark.parametrize("target, baseline", [
    ("python", "def f():\n    return locals()\n"),
    ("python", "class Demo:\n    def f(self):\n        x=1\n        return x\n"),
    ("python", "def f():\n    def g():\n        return 1\n    return g()\n"),
    ("c", "#define LIMIT 3\nint f() { int x=LIMIT; return x; }"),
    ("c", "int f() { for (int i=0;i<3;++i) {} return 1; }"),
    ("c", "int f() { int x=1; { int x=2; } return x; }"),
    ("c", "int f() { int a<:2:>; return 1; }"),
    ("c", "??=define X 1\nint f() { return X; }"),
    ("c", "int f() { return 1; }\\\n"),
    ("python", "not valid ("),
    ("c", "not C @"),
])
def test_formatting_unsupported_scopes_skip_with_zero_deltas(target, baseline):
    formatted, report = format_source(baseline, target)
    assert formatted == baseline and report["skipped"] and not report["changed"]
    assert report["reason"] and report["applied"] == 0
    assert report["before"] == report["after"]
    assert all(value == 0 or value is None for value in report["delta"].values())


def test_c_literal_tokens_are_not_split_or_changed_by_spacing():
    source = 'double f() { double x=0x1.fp+2; use(L"wide",u8"utf8",U\'A\'); x-=1.2300e-05; return x; }'
    literals = [(k, t) for k, t, _, _ in c_tokens(source) if k in {"number", "string"}]
    assert ("number", "0x1.fp+2") in literals
    assert ("number", "1.2300e-05") in literals
    assert ("string", 'L"wide"') in literals
    assert ("string", "U'A'") in literals
    formatted, report = format_source(source, "c")
    assert report["changed"]
    assert "x -= 1.2300e-05" in formatted
    assert literals == [(k, t) for k, t, _, _ in c_tokens(formatted) if k in {"number", "string"}]
    assert candidate_violations(source, source.replace('L"wide"', 'L "wide"'), "c")
    assert candidate_violations(source, source.replace("1.2300e-05", "0.0000123"), "c")


def test_reports_keep_planned_and_actual_naming_separate_for_skipped_scope():
    plan = prepare_codegen(example_module(), []).name_plan
    source = 'class Demo:\n    def f(self):\n        ter_AB=6.28319\n        return ter_AB\n'
    unchanged, diagnostic = plan.emit(source, "python")
    assert unchanged == source and diagnostic["skipped"]
    report = measure_readability(source, "python", plan, [diagnostic])
    assert report["planned_naming"]["semantic"] == 1
    assert report["naming"]["coverage_basis"] == "planned"
    assert report["actual_naming"]["applied_symbols"] == 0
    assert report["actual_naming"]["skipped_symbols"] == 1
    assert report["actual_naming"]["generated_identifier_references"] == 2
    measured_alone = measure_readability(source, "python", plan)
    assert measured_alone["actual_naming"]["untracked_symbols"] == 1


@pytest.mark.parametrize("with_trace", [False, True])
@pytest.mark.parametrize("occupied", [False, True])
def test_remeasurement_retains_planned_and_actual_naming_without_plan_object(with_trace, occupied):
    plan = prepare_codegen(example_module(), []).name_plan
    baseline = 'def demo():\n    ter_AB = 6.28319\n    return ter_AB\n'
    if occupied:
        baseline = baseline.replace('    ter_AB =', '    angular_scale = 0\n    ter_AB =')
    source, diagnostic = plan.emit(baseline, "python")
    passes = [diagnostic] if with_trace else []
    prior = measure_readability(source, "python", plan, passes)
    final = measure_readability(source + '# repair note\n', "python", passes=passes,
                                planned_naming=prior["planned_naming"])
    assert final["planned_naming"] == prior["planned_naming"]
    assert final["naming"] == prior["naming"]
    assert final["actual_naming"] == prior["actual_naming"]
    assert final["actual_naming"]["present_planned_names"] == ["angular_scale"]
    assert final["actual_naming"]["applied_symbols"] == int(with_trace and not occupied)
    assert final["actual_naming"]["untracked_symbols"] == int(not with_trace)


def test_every_production_pass_reports_before_after_delta_and_real_application():
    module = example_module()
    module.body.insert(0, TypedIrNode(IrNodeKind.RAW, {"text": ""}))
    for generator in (PythonGenerator(), CGenerator()):
        generator.generate(module, [])
        report = generator.last_quality_report["readability"]
        passes = report["passes"]
        assert [p["pass"] for p in passes] == ["normalize", "name_plan", "format"]
        assert passes[0]["metric_domain"] == "ir" and passes[0]["delta"]["nodes"] == -1
        assert passes[1]["delta"]["generated_identifier_references"] < 0
        assert passes[1]["after"] == passes[2]["before"]
        for diagnostic in passes:
            assert diagnostic["reason"]
            assert "applied" in diagnostic and "skipped" in diagnostic
            for metric, before in diagnostic["before"].items():
                after = diagnostic["after"][metric]
                assert diagnostic["delta"][metric] == (after - before if before is not None and after is not None else None)
        assert report["actual_naming"]["applied_symbols"] == 1
        assert report["actual_naming"]["generated_identifier_references"] == 0
def test_generated_python_wrap_keeps_ast_literals_and_comments():
    import ast

    from lv_trans.codegen.structured_python_format import string_literal, wrap_generated_python

    original = 'long literal with \'quotes\', "double quotes" and tabs\t' * 6
    source = (
        "def sample(really_long_parameter_name, second_long_parameter_name, "
        "third_long_parameter_name, fourth_long_parameter_name):\n"
        "    # Observable comment.\n"
        "    return (" + string_literal(original) + ", really_long_parameter_name, "
        "second_long_parameter_name, third_long_parameter_name, fourth_long_parameter_name)\n"
    )
    wrapped = wrap_generated_python(source)
    assert max(map(len, wrapped.splitlines())) <= 100
    assert wrap_generated_python(wrapped) == wrapped
    assert ast.dump(ast.parse(wrapped)) == ast.dump(ast.parse(source))
    assert "    # Observable comment.\n" in wrapped
    scope = {}
    exec(wrapped, scope)
    assert scope["sample"](1, 2, 3, 4) == (original, 1, 2, 3, 4)


def test_generated_python_wraps_long_subvi_import_alias():
    import ast

    from lv_trans.codegen.structured_python_format import wrap_generated_python

    name = "simex_sub_ac_machine_inductances_to_coefficients"
    source = "from .{} import ({} as call_{})\n".format(name, name, name)
    wrapped = wrap_generated_python(source)
    assert max(map(len, wrapped.splitlines())) <= 100
    assert ast.dump(ast.parse(wrapped)) == ast.dump(ast.parse(source))
