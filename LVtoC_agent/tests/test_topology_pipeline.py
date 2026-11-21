"""Offline target proof and current-graph Topology publication boundaries."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.ai.client import AiClient, AiConfig
from lv_trans.batch.freshness import make_extraction_record, member_facts
from lv_trans.bridge.agent import TargetLanguage
from lv_trans.pipeline.convert_merge import ConvertedIndex, register_topology_results
from lv_trans.pipeline.single_vi import SingleVIResult
from lv_trans.pipeline.topology_convert import TopologyConvertResult
from lv_trans.registry import ConversionRegistry
from lv_trans.registry.hashing import canonical_path_key, sha256_text


def test_single_legacy_c_projects_python_plus_c_without_changing_return_shape(tmp_path, monkeypatch):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    result = SingleVIResult('one.vi', 'one', source_file='one.py', validation={'artifacts': {
        'python': {'source_file': 'one.py', 'syntax': 'passed'},
        'c': {'source_file': 'one.c', 'header_file': 'one.h', 'compile': 'not_run'}}})
    calls = []
    def producer(path, **kwargs): calls.append((path, kwargs)); return result
    monkeypatch.setattr(pipeline, '_run_legacy', producer)
    assert pipeline.run(Path('one.vi'), emit_c=True, run_exec=False, export_ir=False) is result
    assert pipeline._application.last_request.targets == (TargetLanguage.PYTHON, TargetLanguage.C)
    assert calls[0][1]['emit_c'] is True and calls[0][1]['export_ir'] is False
    outcome = pipeline._application.last_outcome
    assert [item.target for item in outcome.targets] == [TargetLanguage.PYTHON, TargetLanguage.C]
    assert len(outcome.candidates) == 3
    assert outcome.targets[1].checks[2].state == 'not_run'
    assert outcome.targets[1].checks[3].state == 'not_run'
    assert 'published' not in outcome.to_dict()


def test_empty_legacy_topology_projection_still_executes_once(tmp_path, monkeypatch):
    from lv_trans.pipeline.topology_convert import TopologyConverter
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    pipeline = TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    expected = TopologyConvertResult()
    calls = []
    monkeypatch.setattr(pipeline, '_convert_legacy', lambda graph, cache, **kwargs: calls.append(kwargs) or expected)
    assert pipeline.convert(GuideDependencyGraph(), {}) is expected
    assert len(calls) == 1
    assert pipeline._application.projection_diagnostic.code == 'unsupported_internal_projection'
    assert pipeline._application.last_request is None


@pytest.mark.parametrize('c_state,expected', [('failed', 'failed'), ('not_verified', 'degraded')])
def test_single_target_projection_preserves_python_and_c_proof_states(tmp_path, monkeypatch, c_state, expected):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    result = SingleVIResult('one.vi', 'one', source_file='one.py', validation={'artifacts': {
        'python': {'status': 'succeeded', 'source_file': 'one.py', 'syntax': 'passed'},
        'c': {'status': c_state, 'source_file': 'one.c', 'compile': 'not_run', 'behavior': 'not_verified'}}})
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: result)
    assert pipeline.run(Path('one.vi'), emit_c=True) is result
    outcomes = {item.target.value: item for item in pipeline._application.last_outcome.targets}
    assert outcomes['python'].status == 'success'
    assert outcomes['c'].status == expected
    assert outcomes['c'].checks[2].state == outcomes['c'].checks[3].state == 'not_run'


def test_real_combined_pipeline_keeps_failed_integration_and_child_stage_facts(tmp_path, monkeypatch):
    from lv_trans.pipeline import batch as module
    from lv_trans.pipeline.integration_validate import IntegrationReport
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    pipeline = module.BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    graph = GuideDependencyGraph(); graph.levels = {}; graph.conversion_order = []
    monkeypatch.setattr(pipeline._scanner, 'scan', lambda *a, **k: graph)
    monkeypatch.setattr(module, 'run_integration_suite', lambda *a, **k: IntegrationReport(modules_ok=False))
    from lv_trans.composition import saved_graph
    original = saved_graph.convert_paths
    def batch(paths, target, output, **kwargs):
        pipeline._converter._application.attempt('extract', lambda: None)
        return original(paths, target, output, **kwargs)
    monkeypatch.setattr(saved_graph, 'convert_paths', batch)
    root = tmp_path / 'vis'; root.mkdir()
    result = pipeline.run(root)
    assert result.integration['passed'] is False
    assert '2.8 integration_failed' in result.guide_steps
    outcome = pipeline._application.last_outcome
    assert outcome.targets[0].status == 'failed'
    assert any(stage.stage == 'extract' for stage in outcome.stages)
    assert pipeline._application.context.ledger.observation()['stage_attempt'] == 1


def test_cancelled_real_single_codegen_cannot_update_sdk(tmp_path, monkeypatch):
    import threading
    from lv_trans.pipeline import single_vi as module
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.sdk import SDKLibrary
    sdk = SDKLibrary()
    pipeline = module.SingleVIPipeline(output_dir=tmp_path / 'out', sdk=sdk,
                                      ai_client=AiClient(AiConfig()), use_ai=False)
    entered, release = threading.Event(), threading.Event()
    original = module.generate_from_ir
    def generate(*args, **kwargs):
        value = original(*args, **kwargs)
        entered.set(); release.wait(2)
        return value
    monkeypatch.setattr(module, 'generate_from_ir', generate)
    errors = []
    pseudo = ('from viscriptpy import *\nVI=vi.VI("one.vi")\nmain_diagram=VI.diagram\n'
              'ter_1=ctl_Input.t+1\nter_1.connectTo(ctl_Output.t)\n')
    def run():
        try: pipeline.run(tmp_path / 'one.vi', pseudo=pseudo, subvi_info='Inputs:\n  Input (Double)\nOutputs:\n  Output (Double)\n')
        except Exception as exc: errors.append(exc)
    worker = threading.Thread(target=run)
    try:
        worker.start(); assert entered.wait(1)
        pipeline._application.context.cancel(); release.set(); worker.join(2)
        assert not worker.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], AdmissionRejected)
        assert not sdk.converted_python
        assert pipeline._application.stage_results[-1].status == 'cancelled'
    finally:
        release.set(); worker.join(2)


def topology_item(tmp_path, name="main", target="python", dependencies=()):
    vi = tmp_path / (name + ".vi")
    vi.write_bytes(b"current source")
    record = make_extraction_record(vi, "x = 1", "")
    extraction = tmp_path / (name + ".extract.json")
    extraction.write_text(json.dumps(record), encoding="utf-8")
    ir = tmp_path / (name + ".ir.json")
    ir.write_text("{}", encoding="utf-8")
    source = tmp_path / (name + (".py" if target == "python" else ".c"))
    source.write_text("pass\n" if target == "python" else "void f(void) {}", encoding="utf-8")
    artifact = dict(target=target, generated=True, source_file=str(source),
                    contract="passed", syntax="passed", lowering="passed",
                    compile="not_run", runtime="not_run", behavior="not_run")
    if target == "c":
        header = tmp_path / (name + ".h")
        header.write_text("void f(void);", encoding="utf-8")
        artifact["header_file"] = str(header)
    report = tmp_path / (name + ".proof.json")
    artifact["report_file"] = str(report)
    report.write_text(json.dumps(artifact), encoding="utf-8")
    facts = dict(vi_path=canonical_path_key(vi), source_identity=record["source_identity"],
                 ir_file=str(ir), ir_hash=sha256_text("{}"), interface_hash=sha256_text("interface"),
                 semantic_hash=sha256_text("empty"), semantic_state="empty", extraction_file=str(extraction),
                 dependency_keys=[canonical_path_key(p) for p in dependencies], unresolved_dependencies=[],
                 vi_mode="function", capability_strategy="standard", ai_identity={"effective": False},
                 artifacts={target: artifact}, graph_qualified=False)
    facts["member_facts"] = member_facts(
        source_identity=facts["source_identity"], pseudo_hash=record["pseudo_hash"], subvi_hash=record["subvi_hash"],
        ir_hash=facts["ir_hash"], interface_hash=facts["interface_hash"], semantic_hash=facts["semantic_hash"],
        semantic_state="empty", capability_strategy="standard", vi_mode="function", ai_identity=facts["ai_identity"])
    return SingleVIResult(vi_path=str(vi), vi_name=name, source_file=str(source),
                          validation={"artifacts": {target: artifact}}, registration_facts=facts)


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("mode", ["dev", "ci", "release"])
def test_target_mode_registration(tmp_path, target, mode):
    item = topology_item(tmp_path, target=target)
    topo = TopologyConvertResult(converted=[item], target=target, mode=mode)
    registry = ConversionRegistry(tmp_path, TargetLanguage(target))
    expected = int(target == "python" or mode == "dev")
    assert register_topology_results(topo, registry, tmp_path, target=TargetLanguage(target)) == expected
    assert len(ConvertedIndex.from_topology(topo).skip_keys_for_batch()) == expected
    assert len(registry.all_entries()) == expected


@pytest.mark.parametrize("damage", ["header", "ir", "source", "member", "dependency", "facts"])
def test_incomplete_or_stale_facts_never_publish(tmp_path, damage):
    item = topology_item(tmp_path, target="c")
    facts = item.registration_facts
    if damage == "header":
        Path(facts["artifacts"]["c"]["header_file"]).unlink()
    elif damage == "ir":
        Path(facts["ir_file"]).write_text('{"changed": true}', encoding="utf-8")
    elif damage == "source":
        Path(item.vi_path).write_bytes(b"changed source")
    elif damage == "member":
        facts["member_facts"]["pseudo"] = sha256_text("other")
    elif damage == "dependency":
        facts["dependency_keys"] = [canonical_path_key(tmp_path / "absent.vi")]
    else:
        del facts["interface_hash"]
    topo = TopologyConvertResult(converted=[item], target="c")
    registry = ConversionRegistry(tmp_path, TargetLanguage.C)
    assert register_topology_results(topo, registry, tmp_path, target=TargetLanguage.C) == 0
    assert not registry.all_entries()
    assert not topo.registered_keys
    assert topo.registration_reasons


def test_current_dependencies_publish_leaf_first(tmp_path):
    parent = topology_item(tmp_path, "a_parent", dependencies=[tmp_path / "z_child.vi"])
    child = topology_item(tmp_path, "z_child")
    topo = TopologyConvertResult(converted=[parent, child])
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert register_topology_results(topo, registry, tmp_path) == 2
    record = registry.get_by_path(Path(parent.vi_path))
    assert record.dep_hashes == {canonical_path_key(child.vi_path): registry.get_by_path(Path(child.vi_path)).target_entry_hash}


def test_cycles_fall_back_without_partial_publication(tmp_path):
    a = topology_item(tmp_path, "a", dependencies=[tmp_path / "b.vi"])
    b = topology_item(tmp_path, "b", dependencies=[tmp_path / "a.vi"])
    topo = TopologyConvertResult(converted=[a, b])
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    assert register_topology_results(topo, registry, tmp_path) == 0
    assert set(topo.registration_reasons.values()) == {"topology_scc_requires_batch"}
    assert not registry.all_entries()


def test_publication_error_has_no_registered_candidates(tmp_path, monkeypatch):
    topo = TopologyConvertResult(converted=[topology_item(tmp_path)])
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)

    def fail():
        raise OSError("injected replace failure")

    monkeypatch.setattr(registry, "save", fail)
    assert register_topology_results(topo, registry, tmp_path) == 0
    assert not registry.all_entries()
    assert not topo.registered_keys
    assert not ConversionRegistry(tmp_path, TargetLanguage.PYTHON).all_entries()


@pytest.mark.parametrize("target", ["python", "c"])
def test_real_single_source_record_roundtrip(tmp_path, target):
    from lv_trans.output_layout import extract_record_path
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    vi = tmp_path / "leaf.vi"
    vi.write_bytes(b"offline VI placeholder")
    output = tmp_path / "out"
    path = extract_record_path(output, vi)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(make_extraction_record(vi, "x = 1", "")), encoding="utf-8")
    item = SingleVIPipeline(output_dir=output, ai_client=AiClient(AiConfig()), use_ai=False).run(
        vi, use_fixture=False, extraction_record=path, emit_c=target == "c")
    assert item.registration_facts["graph_qualified"] is False
    topo = TopologyConvertResult(converted=[item], target=target)
    registry = ConversionRegistry(output, TargetLanguage(target))
    assert register_topology_results(topo, registry, output, target=TargetLanguage(target)) == 1, topo.registration_reasons
    assert item.registration_facts["graph_qualified"] is True


def test_topology_state_does_not_certify_batch_resume(tmp_path):
    from lv_trans.batch.state import BatchState, TaskStatus
    from lv_trans.pipeline.convert_merge import mark_batch_state_from_topology

    item = topology_item(tmp_path, target="c")
    topo = TopologyConvertResult(converted=[item], target="c")
    state = BatchState(root=str(tmp_path), target="c", output_dir=str(tmp_path))
    mark_batch_state_from_topology(state, topo)
    task = state.get(Path(item.vi_path))
    assert task.status == TaskStatus.DEGRADED.value
    assert task.producer == "generated"
    assert task.artifact["status"] == "not_verified"
    assert task.source_file.endswith(".c")
    assert not task.generation_policy
    assert not state.can_resume(Path(item.vi_path), generator_version=5,
                                generation_target="c", generation_policy="batch_codegen")


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("mode", ["dev", "ci", "release"])
def test_topology_target_runtime_and_sdk_candidate(tmp_path, monkeypatch, target, mode):
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline import topology_convert
    from lv_trans.sdk import SDKLibrary

    item = topology_item(tmp_path, target=target)
    calls = []
    runtime_ids = []

    class FakeSingle:
        def __init__(self, **kwargs):
            assert kwargs["ai_runtime"].effective is False
            runtime_ids.append(id(kwargs["ai_runtime"]))

        def run(self, path, **kwargs):
            calls.append(kwargs)
            return item

    monkeypatch.setattr(topology_convert, "SingleVIPipeline", FakeSingle)
    sdk = SDKLibrary()
    sdk.add_converted_vi(item.vi_path, {}, "stale SDK code")
    converter = topology_convert.TopologyConverter(output_dir=tmp_path, sdk=sdk, ai_client=AiClient(AiConfig()), use_ai=False)
    graph = GuideDependencyGraph()
    graph.levels = {0: [item.vi_path]}
    result = converter.convert(graph, {item.vi_path: "x = 1"}, target=target, mode=mode)
    assert len(calls) == 1
    assert calls[0]["emit_c"] is (target == "c")
    assert runtime_ids == [id(converter._ai_runtime)]
    assert not result.reused
    assert bool(result.converted) is (target == "python" or mode == "dev")
    assert result.artifacts[item.vi_path]["status"] == ("succeeded" if target == "python" else "not_verified")


def test_topology_collision_fails_before_single_write(tmp_path, monkeypatch):
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline import topology_convert

    class NoRun:
        def __init__(self, **kwargs):
            pass

        def run(self, *args, **kwargs):
            pytest.fail("colliding output must never be written")

    monkeypatch.setattr(topology_convert, "SingleVIPipeline", NoRun)
    paths = [str(tmp_path / "one" / "same.vi"), str(tmp_path / "two" / "same.vi")]
    graph = GuideDependencyGraph()
    graph.levels = {0: paths}
    result = topology_convert.TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False).convert(
        graph, {p: "x = 1" for p in paths})
    assert result.failed == {p: "artifact_path_collision" for p in paths}
    assert not result.converted


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("mode", ["dev", "ci", "release"])
@pytest.mark.parametrize("damage", ["none", "missing", "producer", "count"])
def test_batch_script_target_exit(tmp_path, monkeypatch, capsys, target, mode, damage):
    import sys
    from scripts import run_batch_pipeline as script
    from lv_trans.batch.orchestrator import BatchItemResult, BatchResult
    from lv_trans.pipeline.batch import BatchPipelineResult

    item = topology_item(tmp_path, target=target)
    artifact = item.validation["artifacts"][target]
    if damage == "missing":
        Path(artifact["source_file"]).unlink()
    batch = BatchResult(root=str(tmp_path), target=target, total=1, items=[
        BatchItemResult(vi_path=item.vi_path, status="success", artifact=artifact)])
    if damage == "producer":
        batch.failed = 1
    elif damage == "count":
        batch.total = 2
    result = BatchPipelineResult(batch=batch, integration={"passed": True})

    class FakeBatch:
        def __init__(self, **kwargs):
            assert kwargs["use_ai"] is False

        def run(self, root, **kwargs):
            assert kwargs == {"target": target, "mode": mode, "run_exec": False}
            return result

    monkeypatch.setattr(script, "BatchPipeline", FakeBatch)
    monkeypatch.setattr(sys, "argv", ["run_batch_pipeline", str(tmp_path), "--output", str(tmp_path / "out"),
                                     "--target", target, "--mode", mode, "--no-ai"])
    expected = 0 if damage == "none" and (target == "python" or mode == "dev") else 1
    assert script.main() == expected
    payload = json.loads(capsys.readouterr().out)
    assert payload["requested_target"] == target
    assert payload["mode"] == mode


@pytest.mark.parametrize('producer', ['single', 'batch', 'topology', 'combined'])
def test_conversion_application_rebinding_rejects_a_different_model_capture(tmp_path, producer):
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.batch.orchestrator import BatchConverter
    from lv_trans.pipeline.topology_convert import TopologyConverter
    from lv_trans.pipeline.batch import BatchPipeline
    runtime = resolve_ai_runtime(AiClient(AiConfig()), use_ai=False)
    if producer == 'single': value = SingleVIPipeline(output_dir=tmp_path, ai_runtime=runtime)
    elif producer == 'batch': value = BatchConverter(ai_runtime=runtime)
    elif producer == 'topology': value = TopologyConverter(output_dir=tmp_path, ai_client=runtime.client, use_ai=False); runtime = value._ai_runtime
    else: value = BatchPipeline(tmp_path, ai_client=runtime.client, use_ai=False); runtime = value._ai_runtime
    original = value._application
    unrelated = compose_conversion(ai_client=AiClient(AiConfig(enabled=True, api_key='synthetic')), use_ai=True)
    with pytest.raises(ValueError, match='captured model runtime'): value.bind_conversion_application(unrelated)
    assert value._application is original
    assert (value.ai_runtime if producer == 'batch' else value._ai_runtime) is runtime
    matching = compose_conversion(ai_runtime=runtime)
    value.bind_conversion_application(matching)
    assert value._application is matching


def test_real_topology_scalar_c_call_compiles_without_promoting_proof(tmp_path):
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    from lv_trans.pipeline.subvi_cache import register_subvi_from_info
    from lv_trans.pipeline.topology_convert import TopologyConverter
    from lv_trans.sdk import SDKLibrary
    from test_c_typed_runtime import compile_and_run

    leaf, root = [str(tmp_path / name) for name in ('leaf.vi', 'root.vi')]
    for path in (leaf, root):
        Path(path).write_bytes(b'offline VI placeholder')
    panel = ('ctl_Input=panel.addNumericControl(label="Input",is_indicator=False,dtype="double")\n'
             'ctl_Output=panel.addNumericControl(label="Output",is_indicator=True,dtype="double")\n')
    pseudo = {leaf: panel + 'value=ctl_Input.t+1\nvalue.connectTo(ctl_Output.t)\n',
              root: panel + 'ter_1=vibridge.subvi(r"' + leaf + '",ctl_Input.t)[0]\nter_1.connectTo(ctl_Output.t)\n'}
    info = {path: '#Function Prototype#\n```python\nOutput=vibridge.subvi(r"' + path + '",Input)[0]\n```'
            for path in (leaf, root)}
    sdk = SDKLibrary()
    for path in (leaf, root):
        register_subvi_from_info(sdk, path, info[path])
    graph = GuideDependencyGraph(nodes={leaf: VINode(leaf, callees=[], level=0),
        root: VINode(root, callees=[leaf], level=1)}, project_vi_paths=[leaf, root],
        levels={0: [leaf], 1: [root]}, conversion_order=[leaf, root])
    converter = TopologyConverter(output_dir=tmp_path / 'generated', sdk=sdk,
                                  ai_client=AiClient(AiConfig()), use_ai=False)
    result = converter.convert(graph, pseudo, subvi_cache=info, use_fixture=False,
                               run_exec=False, target=TargetLanguage.C)
    assert len(result.converted) == len(result.degraded) == 2
    assert not result.failed and not result.registered_keys
    files = {}
    for item in result.converted:
        artifact = item.validation['artifacts']['c']
        assert artifact['lowering'] == 'NOT_VERIFIED'
        assert artifact['compile'] == artifact['runtime'] == 'not_run'
        assert artifact['behavior'] == 'not_verified'
        assert item.registration_facts['graph_qualified'] is False
        for key in ('source_file', 'header_file'):
            path = Path(artifact[key])
            files[path.name] = path.read_text(encoding='utf-8')
    compile_and_run('''#include "root.h"
int main(void) {
    double values[] = {-3.0, 0.0, 1.5};
    for (int i = 0; i < 3; ++i) {
        double output = 0;
        root(values[i], &output);
        if (output != values[i] + 1) return 1;
    }
    return 0;
}
''', files)


def _two_vi_conversion(tmp_path):
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode

    paths = [str(tmp_path / name) for name in ('a.vi', 'b.vi')]
    for path in paths:
        Path(path).write_bytes(b'offline VI placeholder')
    graph = GuideDependencyGraph(nodes={p: VINode(p, callees=[], level=i) for i, p in enumerate(paths)},
        project_vi_paths=paths, levels={i: [p] for i, p in enumerate(paths)}, conversion_order=paths)
    pseudo = {p: 'ter_1=ctl_Input.t+1\nter_1.connectTo(ctl_Output.t)\n' for p in paths}
    info = {p: 'Inputs:\n  Input (Double)\nOutputs:\n  Output (Double)\n' for p in paths}
    return graph, pseudo, info, paths


def test_topology_builtin_preserves_shared_context_without_transient_ledger(tmp_path, monkeypatch):
    from lv_trans.application.context import TaskLedger
    from lv_trans.composition.conversion import ConversionApplication
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    application = converter._application
    context = application.context
    gateway = converter._ai_client.gateway
    counts, bindings, seen = dict(application=0, ledger=0), [], []
    original_ledger, original_application = TaskLedger.__init__, ConversionApplication.__init__
    original_bind, original_run = gateway.bind_execution_context, SingleVIPipeline.run
    def ledger(*args, **kwargs):
        counts['ledger'] += 1
        original_ledger(*args, **kwargs)
    def application_init(*args, **kwargs):
        counts['application'] += 1
        original_application(*args, **kwargs)
    def bind(value):
        bindings.append(value)
        original_bind(value)
    def run(single, *args, **kwargs):
        child = single._application
        assert child is not application and child.model_runtime is converter._ai_runtime
        assert child.context is context and child.context.scope is context.scope
        assert child.context.ledger is context.ledger and child.context.owner_resources is context.owner_resources
        assert child.stage_results is application.stage_results and child.outcomes is application.outcomes
        assert child.policy_ref is application.policy_ref and child.accepted_input is application.last_request
        assert gateway.execution_context is context
        seen.append(child)
        return original_run(single, *args, **kwargs)
    monkeypatch.setattr(TaskLedger, '__init__', ledger)
    monkeypatch.setattr(ConversionApplication, '__init__', application_init)
    monkeypatch.setattr(gateway, 'bind_execution_context', bind)
    monkeypatch.setattr(SingleVIPipeline, 'run', run)
    done = [False]
    lease = context.owner_resources.acquire(object(), lambda: done[0], context.scope)
    graph, pseudo, info, _ = _two_vi_conversion(tmp_path)
    result = converter.convert(graph, pseudo, subvi_cache=info, use_fixture=False)
    assert len(result.converted) == 2 and not result.failed
    assert len(seen) == 2 and seen[0] is seen[1]
    assert counts == dict(application=1, ledger=0)
    assert bindings == [context]
    assert context.ledger.observation()['stage_attempt'] == 6
    assert len(application.stage_results) == 6 and len(application.outcomes) == 3
    assert context.owner_resources.observation().active == 1
    lease.request_close()
    context.owner_resources.reap()
    assert context.owner_resources.observation().pending == 1
    done[0] = True
    context.owner_resources.reap()
    assert context.owner_resources.observation().active == 0


@pytest.mark.parametrize('stop', ['cancel', 'budget'])
def test_topology_shared_cancel_and_stage_budget_block_later_sdk_writes(tmp_path, stop):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import BudgetPolicy
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    context = ExecutionContext(TaskLedger('bounded', policy=BudgetPolicy(
        stage_attempt=3 if stop == 'budget' else None)))
    converter._application.bind_context(context)
    graph, pseudo, info, paths = _two_vi_conversion(tmp_path)
    def progress(done, total, path):
        if done == 1 and stop == 'cancel':
            context.cancel()
    result = converter.convert(graph, pseudo, subvi_cache=info, use_fixture=False, on_progress=progress)
    assert len(result.converted) == 1 and paths[1] in result.failed
    assert context.ledger.observation()['stage_attempt'] == 3
    assert converter.sdk.get_converted_function(paths[0]) is not None
    assert converter.sdk.get_converted_function(paths[1]) is None
    assert converter._ai_client.gateway.execution_context is context
    if stop == 'cancel':
        assert converter._application.last_outcome.targets[0].status == 'cancelled'


@pytest.mark.parametrize('consumer', [False, True])
def test_topology_replacement_factory_keeps_old_signature_and_single_call(tmp_path, monkeypatch, consumer):
    import lv_trans.pipeline.topology_convert as module
    from lv_trans.application.ports import ConversionApplicationConsumer

    calls, bound = [], []
    class OldFactory(ConversionApplicationConsumer if consumer else object):
        def __init__(self, *, output_dir, sdk, ai_client, ai_runtime):
            calls.append((output_dir, sdk, ai_client, ai_runtime))
        def bind_conversion_application(self, application):
            bound.append(application)
    monkeypatch.setattr(module, 'SingleVIPipeline', OldFactory)
    converter = module.TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    converter.convert(GuideDependencyGraph(), {})
    assert len(calls) == 1 and len(bound) == int(consumer)
    if consumer:
        assert bound[0].context is converter._application.context


def test_topology_factory_internal_type_error_is_not_retried(tmp_path, monkeypatch):
    import lv_trans.pipeline.topology_convert as module
    from lv_trans.graph.project_scanner import GuideDependencyGraph

    calls = []
    def factory(*, output_dir, sdk, ai_client, ai_runtime):
        calls.append(ai_runtime)
        raise TypeError('factory body failed')
    monkeypatch.setattr(module, 'SingleVIPipeline', factory)
    converter = module.TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    with pytest.raises(TypeError, match='factory body failed'):
        converter.convert(GuideDependencyGraph(), {})
    assert len(calls) == 1


def test_single_application_injection_requires_same_capture_and_skips_compose(tmp_path, monkeypatch):
    import lv_trans.pipeline.single_vi as module
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.composition.conversion import compose_conversion

    runtime = resolve_ai_runtime(AiClient(AiConfig()), use_ai=False)
    application = compose_conversion(ai_runtime=runtime)
    def forbidden(**kwargs):
        raise AssertionError('Injected Single must not compose a transient context')
    monkeypatch.setattr(module, 'compose_conversion', forbidden)
    pipeline = module.SingleVIPipeline(output_dir=tmp_path, ai_runtime=runtime,
                                       conversion_application=application)
    assert pipeline._application is application
    assert pipeline._ai_runtime is runtime
    other = resolve_ai_runtime(AiClient(AiConfig()), use_ai=False)
    with pytest.raises(ValueError, match='captured model runtime'):
        module.SingleVIPipeline(output_dir=tmp_path, ai_runtime=other, conversion_application=application)
    with pytest.raises(TypeError, match='ConversionApplication'):
        module.SingleVIPipeline(output_dir=tmp_path, ai_runtime=runtime, conversion_application=object())


def test_topology_patched_native_init_retains_legacy_keyword_contract(tmp_path, monkeypatch):
    import lv_trans.pipeline.topology_convert as module
    from lv_trans.graph.project_scanner import GuideDependencyGraph

    original = module.SingleVIPipeline.__init__
    calls = []
    def initialize(single, *, output_dir, sdk, ai_client, ai_runtime):
        calls.append(ai_runtime)
        original(single, output_dir=output_dir, sdk=sdk, ai_client=ai_client, ai_runtime=ai_runtime)
    monkeypatch.setattr(module.SingleVIPipeline, '__init__', initialize)
    converter = module.TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    converter.convert(GuideDependencyGraph(), {})
    assert calls == [converter._ai_runtime]
    assert converter._ai_client.gateway.execution_context is converter._application.context


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('state,expected', [
    ('succeeded', 'success'), ('failed', 'failed'),
    ('not_verified', 'degraded'), ('degraded', 'degraded'),
])
def test_single_explicit_adapter_preserves_target_observations(tmp_path, monkeypatch, target, state, expected):
    from dataclasses import asdict
    from lv_trans.composition import conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    artifact = {'target': target, 'status': state, 'source_file': 'one.' + ('py' if target == 'python' else 'c'),
                'syntax': 'passed' if target == 'python' else 'not_run',
                'compile': 'not_run', 'runtime': 'not_run', 'behavior': 'not_verified'}
    result = SingleVIResult('one.vi', 'one', source_file='one.py',
                            validation={'artifacts': {target: artifact}})
    if target == 'c':
        artifact['header_file'] = 'one.h'
        result.validation['artifacts']['python'] = {'target': 'python', 'status': 'succeeded',
                                                   'source_file': 'one.py', 'syntax': 'passed'}
        result.validation['c_files'] = ['one.h', 'one.c']
    before = json.dumps(asdict(result), sort_keys=True)
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: calls.append(k) or result)

    assert pipeline.run(Path('one.vi'), emit_c=target == 'c') is result
    assert len(calls) == 1 and calls[0]['emit_c'] == (target == 'c')
    assert json.dumps(asdict(result), sort_keys=True) == before
    outcome = pipeline._application.last_outcome
    observed = next(item for item in outcome.targets if item.target.value == target)
    assert observed.status == expected
    assert {item.kind: item.state for item in observed.checks} == {
        'syntax': artifact['syntax'], 'execute': 'not_run', 'compile': 'not_run', 'equivalence': 'not_run'}
    assert all(item.role == 'candidate' for item in outcome.candidates)
    assert all(item.path in ('one.py', 'one.c', 'one.h') for item in outcome.candidates)
    assert not outcome.diagnostics and 'published' not in outcome.to_dict()


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('field,expected', [('errors', 'failed'), ('warnings', 'degraded')])
def test_single_explicit_adapter_keeps_legacy_failure_projection(tmp_path, monkeypatch, target, field, expected):
    from lv_trans.composition import conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    result = SingleVIResult('one.vi', 'one', source_file='one.py', validation={'artifacts': {
        name: {'target': name, 'status': 'succeeded', 'source_file': 'one.' + name}
        for name in ('python', 'c')}})
    getattr(result, field).append('existing diagnostic')
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: result)
    assert pipeline.run(Path('one.vi'), emit_c=target == 'c') is result
    assert all(item.status == expected for item in pipeline._application.last_outcome.targets)
    assert getattr(result, field) == ['existing diagnostic']


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['wrong_type', 'malformed', 'target', 'null_target', 'unknown_target', 'missing'])
def test_single_explicit_adapter_rejects_unknown_observations_once(tmp_path, monkeypatch, target, damage):
    from types import SimpleNamespace
    from lv_trans.composition import conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    result = SingleVIResult('one.vi', 'one', source_file='legacy.py')
    if damage == 'wrong_type':
        result = SimpleNamespace(validation={}, errors=[], warnings=[], source_file='legacy.py')
    elif damage == 'malformed':
        result.validation = None
    elif damage in ('target', 'null_target', 'unknown_target'):
        declared = {'target': 'c' if target == 'python' else 'python',
                    'null_target': None, 'unknown_target': 'unknown'}[damage]
        result.validation = {'artifacts': {target: {'target': declared,
                                                   'status': 'succeeded', 'source_file': 'wrong'}}}
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: calls.append(True) or result)
    assert pipeline.run(Path('one.vi'), emit_c=target == 'c') is result
    assert calls == [True] and result.source_file == 'legacy.py'
    outcome = pipeline._application.last_outcome
    assert all(item.status == 'not_implemented' for item in outcome.targets)
    assert not outcome.candidates
    assert [d.code for d in outcome.diagnostics] == ([] if damage == 'missing' else ['unsupported_internal_projection'])


@pytest.mark.parametrize('target', ['python', 'c'])
def test_single_explicit_adapter_real_offline_generation(tmp_path, monkeypatch, target):
    from lv_trans.composition import conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    vi = tmp_path / 'leaf.vi'
    vi.write_bytes(b'owned offline placeholder, no LabVIEW source qualification')
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = pipeline.run(vi, pseudo='x = 1', subvi_info='', use_fixture=False,
                          run_exec=False, emit_c=target == 'c')
    assert Path(result.source_file).is_file() and Path(result.source_file).suffix == '.py'
    outcome = pipeline._application.last_outcome
    assert [item.target.value for item in outcome.targets] == (['python', 'c'] if target == 'c' else ['python'])
    assert not outcome.diagnostics
    assert all(check.state == 'not_run' for item in outcome.targets
               for check in item.checks if check.kind in ('execute', 'compile', 'equivalence'))
    if target == 'c':
        assert len(result.validation['c_files']) == 2
        assert all(Path(name).is_file() for name in result.validation['c_files'])
        assert next(item for item in outcome.targets if item.target.value == 'c').status != 'success'
    assert all(item.role == 'candidate' for item in outcome.candidates)


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('case,expected', [
    ('succeeded', 'success'), ('failed', 'failed'), ('cancelled', 'cancelled'),
    ('not_verified', 'degraded'), ('syntax_failed', 'failed'),
    ('global_failed', 'failed'), ('global_degraded', 'degraded'),
    ('global_skipped', 'degraded'), ('missing_slot', 'degraded'),
    ('empty_result', 'not_implemented'), ('missing_target_key', 'success'),
])
def test_topology_explicit_adapter_preserves_old_reduction(tmp_path, monkeypatch, target, case, expected):
    from dataclasses import asdict
    from lv_trans.composition import conversion
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    names = ['python', 'c'] if target == 'c' else ['python']
    slots = {name: {'target': name, 'status': 'succeeded', 'source_file': 'one.' + name,
                    'syntax': 'passed', 'runtime': 'not_run', 'compile': 'not_run',
                    'behavior': 'not_verified'} for name in names}
    selected = slots[target]
    if case in ('failed', 'cancelled', 'not_verified'):
        selected['status'] = case
    elif case == 'syntax_failed':
        selected['syntax'] = 'failed'
    elif case == 'missing_target_key':
        del selected['target']
    elif case == 'missing_slot':
        del slots[target]
    single = SingleVIResult('one.vi', 'one', source_file='one.py', validation={'artifacts': slots})
    result = TopologyConvertResult(converted=[] if case == 'empty_result' else [single], target=target)
    if case == 'global_failed':
        result.failed['one.vi'] = 'existing error'
    elif case == 'global_degraded':
        result.degraded['one.vi'] = 'existing warning'
    elif case == 'global_skipped':
        result.skipped.append('missing.vi')
    # Outer metadata and SDK reuse candidates are not current artifact proof.
    result.artifacts = {'ignored.vi': {'target': target, 'status': 'failed', 'source_file': 'ignore'}}
    result.reused.append('candidate.vi')
    before = asdict(result)
    calls = []
    generic = conversion.project_outcome
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(converter, '_convert_legacy', lambda *a, **k: calls.append(k) or result)
    graph = GuideDependencyGraph(levels={0: ['one.vi']})
    assert converter.convert(graph, {}, target=target, use_fixture=False) is result
    assert len(calls) == 1 and calls[0]['target'].value == target
    assert asdict(result) == before and single.source_file == 'one.py'
    application = converter._application
    observed = application.last_outcome
    assert [item.target.value for item in observed.targets] == names
    assert next(item for item in observed.targets if item.target.value == target).status == expected
    assert observed == generic(application.last_request, result, ())
    assert not observed.diagnostics and all(item.role == 'candidate' for item in observed.candidates)
    assert all(item.path != 'ignore' for item in observed.candidates)
    assert 'published' not in observed.to_dict()


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', [
    'wrong_type', 'wrong_single', 'malformed', 'result_target', 'null_result_target',
    'artifact_target', 'null_artifact_target', 'unknown_artifact_target',
])
def test_topology_explicit_adapter_rejects_unknown_once(tmp_path, monkeypatch, target, damage):
    from types import SimpleNamespace
    from lv_trans.composition import conversion
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    single = SingleVIResult('one.vi', 'one', source_file='legacy.py', validation={'artifacts': {
        name: {'target': name, 'status': 'succeeded', 'source_file': 'one.' + name}
        for name in ('python', 'c')}})
    result = TopologyConvertResult(converted=[single], target=target)
    if damage == 'wrong_type':
        result = SimpleNamespace(converted=[single], failed={}, degraded={}, skipped=[], target=target)
    elif damage == 'wrong_single':
        result.converted = [SimpleNamespace(validation=single.validation)]
    elif damage == 'malformed':
        single.validation = None
    elif damage == 'result_target':
        result.target = 'c' if target == 'python' else 'python'
    elif damage == 'null_result_target':
        result.target = None
    else:
        single.validation['artifacts'][target]['target'] = {
            'artifact_target': 'c' if target == 'python' else 'python',
            'null_artifact_target': None, 'unknown_artifact_target': 'unknown'}[damage]
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(converter, '_convert_legacy', lambda *a, **k: calls.append(True) or result)
    assert converter.convert(GuideDependencyGraph(levels={0: ['one.vi']}), {}, target=target) is result
    assert calls == [True] and single.source_file == 'legacy.py'
    outcome = converter._application.last_outcome
    assert all(item.status == 'not_implemented' for item in outcome.targets)
    assert [item.code for item in outcome.diagnostics] == ['unsupported_internal_projection']
    assert not outcome.candidates


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['operation', 'option_target', 'target_order'])
def test_topology_explicit_adapter_validates_request_contract(tmp_path, target, damage):
    from dataclasses import replace
    from lv_trans.contracts.errors import InternalContractError
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    result = converter.convert(GuideDependencyGraph(levels={0: ['one.vi']}), {},
                               target=target, use_fixture=False)
    request = converter._application.last_request
    if damage == 'operation':
        request = replace(request, operation='extract')
    elif damage == 'option_target':
        other = TargetLanguage.C if target == 'python' else TargetLanguage.PYTHON
        request = replace(request, options=replace(request.options, target=other))
    else:
        values = tuple(reversed(request.targets)) if target == 'c' else (TargetLanguage.C,)
        request = replace(request, targets=values)
    with pytest.raises(InternalContractError, match='Topology result target mismatch'):
        converter._project_result(request, result, ())


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('child_status', ['failed', 'cancelled', 'degraded', 'not_implemented'])
def test_topology_explicit_adapter_keeps_descendants_and_candidates(tmp_path, monkeypatch, target, child_status):
    from dataclasses import replace
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import CheckObservation, StageResult
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    result = TopologyConvertResult(target=target, converted=[SingleVIResult(
        'one.vi', 'one', validation={'artifacts': {
            name: {'target': name, 'status': 'succeeded', 'source_file': 'one.' + name,
                   'syntax': 'passed'} for name in ('python', 'c')}})])
    generic = conversion.project_outcome
    monkeypatch.setattr(converter, '_convert_legacy', lambda *a, **k: result)
    converter.convert(GuideDependencyGraph(levels={0: ['one.vi']}), {}, target=target)
    request = converter._application.last_request
    base = generic(request, result, ())
    children = tuple(replace(item, status=child_status, checks=tuple(
        CheckObservation(check.kind, 'failed' if check.kind == 'compile' else check.state, None)
        for check in item.checks)) for item in base.targets)
    child = replace(base, targets=children)
    stage = StageResult('codegen', 'success', 1, (), ())
    def produce(*a, **k):
        converter._application.stage_results.append(stage)
        converter._application.outcomes.append(child)
        return result
    monkeypatch.setattr(converter, '_convert_legacy', produce)
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    assert converter.convert(GuideDependencyGraph(levels={0: ['one.vi']}), {}, target=target) is result
    observed = converter._application.last_outcome
    assert observed == generic(converter._application.last_request, result, (stage,), (child,))
    assert all(item.status == child_status for item in observed.targets)
    assert all(next(c for c in item.checks if c.kind == 'compile').state == 'failed'
               for item in observed.targets)
    assert observed.stages == (stage,) and observed.candidates == base.candidates


@pytest.mark.parametrize('target', ['python', 'c'])
def test_topology_explicit_adapter_callback_failure_is_not_retried(tmp_path, monkeypatch, target):
    from lv_trans.graph.project_scanner import GuideDependencyGraph
    from lv_trans.pipeline.topology_convert import TopologyConverter

    converter = TopologyConverter(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    calls = []
    def fail(*a, **k):
        calls.append(True)
        raise RuntimeError('producer failure')
    monkeypatch.setattr(converter, '_convert_legacy', fail)
    with pytest.raises(RuntimeError, match='producer failure'):
        converter.convert(GuideDependencyGraph(levels={0: ['one.vi']}), {}, target=target)
    assert calls == [True]


@pytest.mark.parametrize('target', ['python', 'c'])
def test_topology_explicit_adapter_real_offline_graph(tmp_path, monkeypatch, target):
    from lv_trans.composition import conversion
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    from lv_trans.pipeline.topology_convert import TopologyConverter

    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    vi = tmp_path / 'leaf.vi'
    vi.write_bytes(b'owned offline placeholder; no real VI qualification')
    path = str(vi)
    graph = GuideDependencyGraph(nodes={path: VINode(path, callees=[], level=0)},
        project_vi_paths=[path], levels={0: [path]}, conversion_order=[path])
    converter = TopologyConverter(output_dir=tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = converter.convert(graph, {path: 'x = 1'}, subvi_cache={path: ''},
                               use_fixture=False, run_exec=False, target=target)
    assert len(result.converted) == 1 and not result.failed and not result.reused
    single = result.converted[0]
    assert Path(single.source_file).suffix == '.py' and Path(single.source_file).is_file()
    outcome = converter._application.last_outcome
    assert [item.target.value for item in outcome.targets] == (['python', 'c'] if target == 'c' else ['python'])
    assert not outcome.diagnostics and len(converter._application.outcomes) == 2
    assert all(check.state == 'not_run' for item in outcome.targets
               for check in item.checks if check.kind in ('execute', 'compile', 'equivalence'))
    assert all(item.role == 'candidate' for item in outcome.candidates)
    if target == 'c':
        assert len(single.validation['c_files']) == 2
        assert all(Path(path).is_file() for path in single.validation['c_files'])
        assert outcome.targets[1].status != 'success'


def _combined_adapter_value(target):
    from lv_trans.batch.orchestrator import BatchItemResult, BatchResult
    from lv_trans.pipeline.batch import BatchPipelineResult

    def artifact(name):
        return {'target': target, 'status': 'succeeded', 'source_file': name,
                'syntax': 'passed', 'compile': 'not_run', 'runtime': 'not_run', 'behavior': 'not_verified'}
    batch = BatchResult('vis', target, items=[BatchItemResult('one.vi', 'generated', artifact=artifact('one.' + target))])
    return BatchPipelineResult(batch=batch, topology={'requested_target': target,
        'artifacts': {'two.vi': artifact('two.' + target)}}, integration={'passed': True})


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('passed,expected', [(True, 'success'), (False, 'failed'),
                                           (None, 'degraded'), (0, 'degraded'), (1, 'degraded')])
def test_combined_explicit_adapter_keeps_integration_identity(tmp_path, monkeypatch, target, passed, expected):
    from dataclasses import asdict
    from lv_trans.composition import conversion
    from lv_trans.pipeline.batch import BatchPipeline

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = _combined_adapter_value(target)
    result.integration['passed'] = passed
    before = asdict(result)
    old_json = result.batch.to_dict()
    generic = conversion.project_outcome
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: calls.append(k) or result)
    assert pipeline.run(tmp_path / 'vis', target=target, mode='ci', run_exec=False,
                        skip_batch_if_topology=False) is result
    assert len(calls) == 1 and calls[0]['target'] == target
    assert calls[0]['mode'].value == 'ci' and calls[0]['skip_batch_if_topology'] is False
    assert asdict(result) == before and result.batch.to_dict() == old_json
    assert result.batch.to_dict()['failure_reasons'] is result.batch.failure_reasons
    assert result.batch.to_dict()['items'][0] is result.batch.items[0].__dict__
    app = pipeline._application
    assert app.last_outcome == generic(app.last_request, result, ())
    outcomes = {item.target.value: item for item in app.last_outcome.targets}
    assert outcomes[target].status == expected
    assert [item.target.value for item in app.last_outcome.targets] == (['python', 'c'] if target == 'c' else ['python'])
    if target == 'c':
        assert outcomes['python'].status == ('failed' if passed is False else
                                            'not_implemented' if passed is True else 'degraded')
    assert all(item.role == 'candidate' and item.target.value == target for item in app.last_outcome.candidates)
    assert not app.last_outcome.diagnostics and 'published' not in app.last_outcome.to_dict()


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('case,expected', [
    ('batch_failed', 'failed'), ('batch_degraded', 'degraded'), ('partial_success', 'degraded'),
    ('batch_skipped', 'degraded'), ('topology_failed', 'failed'), ('topology_degraded', 'degraded'),
    ('topology_skipped', 'degraded'), ('artifact_failed', 'failed'), ('syntax_failed', 'failed'),
    ('empty_topology_slot', 'degraded'), ('no_candidates', 'not_implemented'),
    ('missing_requested_target', 'success'), ('missing_artifact_target', 'success'),
    ('integration_missing', 'degraded'),
])
def test_combined_explicit_adapter_keeps_legacy_slots_and_flags(tmp_path, monkeypatch, target, case, expected):
    from lv_trans.composition import conversion
    from lv_trans.pipeline.batch import BatchPipeline

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = _combined_adapter_value(target)
    if case in ('batch_failed', 'batch_degraded', 'batch_skipped'):
        setattr(result.batch, case[6:], 1)
    elif case == 'partial_success':
        result.batch.partial_success = 1
    elif case.startswith('topology_'):
        result.topology[case[9:]] = {'one.vi': 'existing diagnostic'}
    elif case == 'artifact_failed':
        result.batch.items[0].artifact['status'] = 'failed'
    elif case == 'syntax_failed':
        result.batch.items[0].artifact['syntax'] = 'failed'
    elif case == 'empty_topology_slot':
        result.topology['artifacts']['two.vi'] = {}
    elif case == 'no_candidates':
        result.batch.items[0].artifact = {}
        result.topology['artifacts'] = {}
    elif case == 'missing_requested_target':
        del result.topology['requested_target']
        result.topology['artifacts']['two.vi']['status'] = 'failed'
    elif case == 'missing_artifact_target':
        del result.batch.items[0].artifact['target']
        del result.topology['artifacts']['two.vi']['target']
    elif case == 'integration_missing':
        result.integration = {}
    generic = conversion.project_outcome
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: result)
    assert pipeline.run(tmp_path / 'vis', target=target) is result
    app = pipeline._application
    assert app.last_outcome == generic(app.last_request, result, ())
    assert next(item for item in app.last_outcome.targets if item.target.value == target).status == expected
    if case == 'missing_requested_target':
        assert [item.path for item in app.last_outcome.candidates] == ['one.' + target]
    assert not app.last_outcome.diagnostics


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('metadata', ['conflicting_flags', 'malformed', 'null_target', 'unknown_target'])
def test_combined_explicit_adapter_batch_absent_ignores_all_metadata(tmp_path, monkeypatch, target, metadata):
    from lv_trans.composition import conversion
    from lv_trans.pipeline.batch import BatchPipeline, BatchPipelineResult

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = BatchPipelineResult(topology={'failed': {'one.vi': 'failure'},
        'requested_target': 'c' if target == 'python' else 'python'}, integration={'passed': False})
    if metadata == 'malformed':
        class Unreadable:
            def __bool__(self):
                pytest.fail('metadata truthiness accessed while batch absent')
            def get(self, *a):
                pytest.fail('metadata fields accessed while batch absent')
        result.topology = Unreadable()
        result.integration = Unreadable()
    elif metadata == 'null_target':
        result.topology['requested_target'] = None
    elif metadata == 'unknown_target':
        result.topology['requested_target'] = 'unknown'
    generic = conversion.project_outcome
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: calls.append(True) or result)
    assert pipeline.run(tmp_path / 'vis', target=target) is result and calls == [True]
    app = pipeline._application
    assert app.last_outcome == generic(app.last_request, result, ())
    assert all(item.status == 'degraded' for item in app.last_outcome.targets)
    assert [item.code for item in app.last_outcome.diagnostics] == ['unsupported_internal_projection']
    assert not app.last_outcome.candidates


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['wrong_outer', 'wrong_batch', 'batch_target', 'topology_target',
    'null_topology_target', 'unknown_topology_target', 'artifact_target', 'null_artifact_target', 'malformed'])
def test_combined_explicit_adapter_rejects_unknown_once(tmp_path, monkeypatch, target, damage):
    from types import SimpleNamespace
    from lv_trans.composition import conversion
    from lv_trans.pipeline.batch import BatchPipeline

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = _combined_adapter_value(target)
    if damage == 'wrong_outer':
        result = SimpleNamespace(batch=result.batch, topology=result.topology, integration=result.integration)
    elif damage == 'wrong_batch':
        result.batch = SimpleNamespace(**result.batch.__dict__)
    elif damage == 'batch_target':
        result.batch.target = 'c' if target == 'python' else 'python'
    elif damage in ('topology_target', 'null_topology_target', 'unknown_topology_target'):
        result.topology['requested_target'] = {'topology_target': 'c' if target == 'python' else 'python',
                                              'null_topology_target': None, 'unknown_topology_target': 'unknown'}[damage]
    elif damage in ('artifact_target', 'null_artifact_target'):
        result.batch.items[0].artifact['target'] = None if damage == 'null_artifact_target' else (
            'c' if target == 'python' else 'python')
    else:
        result.integration = object()
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: calls.append(True) or result)
    assert pipeline.run(tmp_path / 'vis', target=target) is result and calls == [True]
    observed = pipeline._application.last_outcome
    assert all(item.status == 'not_implemented' for item in observed.targets)
    assert [item.code for item in observed.diagnostics] == ['unsupported_internal_projection']
    assert not observed.candidates


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('batch_absent', [False, True])
@pytest.mark.parametrize('status', ['failed', 'cancelled', 'degraded'])
def test_combined_explicit_adapter_keeps_descendants_when_batch_absent_or_present(tmp_path, monkeypatch, target, batch_absent, status):
    from dataclasses import replace
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import StageResult
    from lv_trans.pipeline.batch import BatchPipeline

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = _combined_adapter_value(target)
    generic = conversion.project_outcome
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: result)
    pipeline.run(tmp_path / 'vis', target=target)
    base = generic(pipeline._application.last_request, result, ())
    child = replace(base, targets=tuple(replace(item, status=status) for item in base.targets))
    stage = StageResult('codegen', status, 1, (), ())
    if batch_absent:
        result.batch = None
        result.topology = object()
        result.integration = object()
    def produce(*a, **k):
        pipeline._application.outcomes.append(child)
        pipeline._application.stage_results.append(stage)
        return result
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(pipeline, '_run_legacy', produce)
    assert pipeline.run(tmp_path / 'vis', target=target) is result
    app = pipeline._application
    assert app.last_outcome == generic(app.last_request, result, (stage,), (child,))
    assert all(item.status == status for item in app.last_outcome.targets)
    assert app.last_outcome.stages == (stage,) and app.last_outcome.candidates == base.candidates
    assert [d.code for d in app.last_outcome.diagnostics] == (
        ['unsupported_internal_projection'] if batch_absent else [])


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['operation', 'option_target', 'target_order'])
def test_combined_explicit_adapter_validates_request(tmp_path, monkeypatch, target, damage):
    from dataclasses import replace
    from lv_trans.contracts.errors import InternalContractError
    from lv_trans.pipeline.batch import BatchPipeline

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = _combined_adapter_value(target)
    monkeypatch.setattr(pipeline, '_run_legacy', lambda *a, **k: result)
    pipeline.run(tmp_path / 'vis', target=target)
    request = pipeline._application.last_request
    if damage == 'operation':
        request = replace(request, operation='extract')
    elif damage == 'option_target':
        other = TargetLanguage.C if target == 'python' else TargetLanguage.PYTHON
        request = replace(request, options=replace(request.options, target=other))
    else:
        values = tuple(reversed(request.targets)) if target == 'c' else (TargetLanguage.C,)
        request = replace(request, targets=values)
    with pytest.raises(InternalContractError, match='Combined request target mismatch'):
        pipeline._project_result(request, result, ())


@pytest.mark.parametrize('target', ['python', 'c'])
def test_combined_explicit_adapter_callback_failure_propagates_once(tmp_path, monkeypatch, target):
    from lv_trans.pipeline.batch import BatchPipeline

    pipeline = BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    calls = []
    def fail(*a, **k):
        calls.append(True)
        raise RuntimeError('combined producer failure')
    monkeypatch.setattr(pipeline, '_run_legacy', fail)
    with pytest.raises(RuntimeError, match='combined producer failure'):
        pipeline.run(tmp_path / 'vis', target=target)
    assert calls == [True]


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('passed', [False, True])
def test_combined_explicit_adapter_real_empty_offline_pipeline(tmp_path, monkeypatch, target, passed):
    from lv_trans.composition import conversion
    from lv_trans.pipeline import batch as module
    from lv_trans.pipeline.integration_validate import IntegrationReport

    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(module, 'run_integration_suite', lambda *a, **k: IntegrationReport(modules_ok=passed))
    root = tmp_path / 'vis'
    root.mkdir()
    pipeline = module.BatchPipeline(tmp_path / 'out', ai_client=AiClient(AiConfig()), use_ai=False)
    result = pipeline.run(root, target=target, run_exec=False)
    assert result.batch.total == 0 and result.batch.target == target
    assert result.topology['requested_target'] == target and not result.topology['artifacts']
    assert result.integration['passed'] is passed
    assert ('2.8 integration_validate' if passed else '2.8 integration_failed') in result.guide_steps
    assert (tmp_path / 'out/reports/topology_convert.json').is_file()
    app = pipeline._application
    assert len(app.outcomes) == 2
    assert all(item.status == ('failed' if not passed else 'not_implemented') for item in app.last_outcome.targets)
    assert not app.last_outcome.diagnostics and not app.last_outcome.candidates


@pytest.mark.parametrize('target', [TargetLanguage.PYTHON, TargetLanguage.C])
def test_topology_plan_consumer_keeps_legacy_group_order_without_plan_proof(tmp_path, monkeypatch, target):
    from types import SimpleNamespace
    from lv_trans.graph import plan as plan_module
    from lv_trans.pipeline import convert_merge as module

    parent = topology_item(tmp_path, 'a_parent', target.value, [tmp_path / 'z_leaf.vi'])
    leaf = topology_item(tmp_path, 'z_leaf', target.value)
    other = topology_item(tmp_path, 'b_other', target.value)
    topo = TopologyConvertResult(converted=[parent, other, leaf], target=target.value)
    registry = ConversionRegistry(tmp_path, target)
    observed = SimpleNamespace(partitions=[], plans=[], writes=[])
    partition = plan_module.find_scc_partition
    factory = module.plan_and_classify_dependency_graph
    register = registry.register_many

    def one_partition(*args):
        value = partition(*args)
        observed.partitions.append(value)
        return value

    def layers_only(*args, **kwargs):
        value, groups = factory(*args, **kwargs)
        observed.plans.append(value)
        # Scheduling must not turn closed/hash into publication or cache proof.
        return SimpleNamespace(layers=value.layers), groups

    def record_write(staged, *, component_members):
        observed.writes.append([Path(item['vi_path']).name for item in staged])
        return register(staged, component_members=component_members)

    def old_layers_forbidden(*args, **kwargs):
        raise AssertionError('Topology registration still consumed the legacy layer builder')

    monkeypatch.setattr(plan_module, 'find_scc_partition', one_partition)
    monkeypatch.setattr(module, 'plan_and_classify_dependency_graph', layers_only)
    monkeypatch.setattr(module, 'topological_layers', old_layers_forbidden)
    monkeypatch.setattr(registry, 'register_many', record_write)
    assert register_topology_results(topo, registry, tmp_path, target=target) == 3
    assert observed.writes == [['z_leaf.vi'], ['b_other.vi'], ['a_parent.vi']]
    assert len(observed.partitions) == len(observed.plans) == 1
    value = observed.plans[0]
    assert [[Path(node.locator).name for node in layer] for layer in value.layers] == [
        ['b_other.vi', 'z_leaf.vi'], ['a_parent.vi']]
    assert len(value.nodes) == len(value.roots) == 3
    assert value.origin == 'legacy_dependency' and not value.callsite_complete
    assert not topo.registration_reasons
    assert set(topo.registered_keys) == {
        canonical_path_key(item.vi_path) for item in (parent, other, leaf)}
    parent_record = registry.get_by_path(Path(parent.vi_path))
    leaf_record = registry.get_by_path(Path(leaf.vi_path))
    assert parent_record.dep_hashes == {leaf_record.path_key: leaf_record.target_entry_hash}
    assert parent.registration_facts['graph_qualified'] is True
    assert 'plan_hash' not in parent.registration_facts


def test_topology_plan_consumer_keeps_legacy_gid_lexicographic_order(tmp_path, monkeypatch):
    from lv_trans.pipeline import convert_merge as module

    items = [topology_item(tmp_path, 'n{:02d}'.format(i)) for i in range(12)]
    topo = TopologyConvertResult(converted=list(reversed(items)))
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    writes = []
    original = registry.register_many

    def register(staged, *, component_members):
        writes.extend(Path(item['vi_path']).stem for item in staged)
        return original(staged, component_members=component_members)

    monkeypatch.setattr(registry, 'register_many', register)
    assert module.register_topology_results(topo, registry, tmp_path) == 12
    assert writes == ['n00', 'n10', 'n11', 'n01', 'n02', 'n03', 'n04',
                      'n05', 'n06', 'n07', 'n08', 'n09']


@pytest.mark.parametrize('target', [TargetLanguage.PYTHON, TargetLanguage.C])
@pytest.mark.parametrize('mutual', [False, True])
def test_topology_plan_consumer_retains_cycle_and_external_proof_refusal(tmp_path, monkeypatch, target, mutual):
    from lv_trans.graph import plan as plan_module

    a = topology_item(tmp_path, 'a', target.value,
                      [tmp_path / ('b.vi' if mutual else 'a.vi')])
    items = [a]
    if mutual:
        items.append(topology_item(tmp_path, 'b', target.value, [tmp_path / 'a.vi']))
    outside = topology_item(tmp_path, 'outside_parent', target.value, [tmp_path / 'missing.vi'])
    independent = topology_item(tmp_path, 'independent', target.value)
    items.extend([outside, independent])
    topo = TopologyConvertResult(converted=items, target=target.value)
    registry = ConversionRegistry(tmp_path, target)
    calls = []
    partition = plan_module.find_scc_partition

    def one_partition(*args):
        calls.append(True)
        return partition(*args)

    monkeypatch.setattr(plan_module, 'find_scc_partition', one_partition)
    assert register_topology_results(topo, registry, tmp_path, target=target) == 1
    assert calls == [True]
    assert topo.registered_keys == {canonical_path_key(independent.vi_path)}
    assert topo.registration_reasons[canonical_path_key(a.vi_path)] == 'topology_scc_requires_batch'
    if mutual:
        assert topo.registration_reasons[canonical_path_key(items[1].vi_path)] == 'topology_scc_requires_batch'
    assert topo.registration_reasons[canonical_path_key(outside.vi_path)] == 'dependency_proof_missing'
    assert {item.path_key for item in registry.all_entries()} == topo.registered_keys


def test_topology_plan_consumer_empty_index_preserves_empty_registration(tmp_path, monkeypatch):
    from lv_trans.graph import plan as plan_module

    topo = TopologyConvertResult()
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    calls = []
    partition = plan_module.find_scc_partition

    def one_partition(*args):
        calls.append(True)
        return partition(*args)

    monkeypatch.setattr(plan_module, 'find_scc_partition', one_partition)
    assert register_topology_results(topo, registry, tmp_path) == 0
    assert calls == [True]
    assert not topo.registered_keys and not topo.registration_reasons
    assert not registry.all_entries()


def _guide_plan_real_inputs(tmp_path):
    root = tmp_path / 'vis'
    root.mkdir()
    paths = {name: root / (name + '.vi') for name in
             ('a_leaf', 'z_leaf', 'a_parent', 'z_parent')}
    for path in paths.values():
        path.write_bytes(b'synthetic VI')
    links = {'a_parent': paths['z_leaf'], 'z_parent': paths['a_leaf']}
    pseudo = {
        str(path): ('result = vibridge.subvi(r"{}")\n'.format(links[name])
                    if name in links else 'result = 1\n')
        for name, path in paths.items()
    }
    return root, paths, pseudo


def _guide_plan_fake_single(monkeypatch, calls):
    from lv_trans.pipeline import topology_convert as module

    class Single:
        def __init__(self, **kwargs):
            pass

        def run(self, path, **kwargs):
            calls.append((path.name, kwargs))
            targets = ['python', 'c'] if kwargs['emit_c'] else ['python']
            artifacts = {
                target: dict(target=target, generated=True,
                    source_file=str(path.with_suffix('.py' if target == 'python' else '.c')),
                    contract='passed', syntax='passed', lowering='passed',
                    compile='not_run', runtime='not_run', behavior='not_verified')
                for target in targets
            }
            for target, artifact in artifacts.items():
                Path(artifact['source_file']).write_text(
                    'pass\n' if target == 'python' else 'void synthetic_fixture(void) {}\n',
                    encoding='utf-8')
            if 'c' in artifacts:
                header = path.with_suffix('.h')
                header.write_text('void synthetic_fixture(void);\n', encoding='utf-8')
                artifacts['c']['header_file'] = str(header)
            return SingleVIResult(str(path), path.stem, source_file=str(path.with_suffix('.py')),
                                  validation={'artifacts': artifacts})

    monkeypatch.setattr(module, 'SingleVIPipeline', Single)


@pytest.mark.parametrize('target', [TargetLanguage.PYTHON, TargetLanguage.C])
def test_guide_plan_actual_scan_reaches_topology_callback_and_progress(tmp_path, monkeypatch, target):
    from lv_trans.graph import plan as plan_module
    from lv_trans.graph.project_scanner import ProjectScanner
    from lv_trans.pipeline.topology_convert import TopologyConverter

    root, paths, pseudo = _guide_plan_real_inputs(tmp_path)
    plans, calls, progress = [], [], []
    factory = plan_module.adapt_guide_graph

    def observe(*args, **kwargs):
        value = factory(*args, **kwargs)
        plans.append(value)
        return value

    monkeypatch.setattr(plan_module, 'adapt_guide_graph', observe)
    _guide_plan_fake_single(monkeypatch, calls)
    graph = ProjectScanner().scan(root, pseudocode_cache=pseudo)
    converter = TopologyConverter(output_dir=tmp_path / 'out',
        ai_client=AiClient(AiConfig(enabled=False, api_key='')), use_ai=False)
    result = converter.convert(graph, pseudo, use_fixture=False, target=target,
        on_progress=lambda done, total, path: progress.append((done, total, Path(path).name)))
    expected = ['a_leaf.vi', 'z_leaf.vi', 'z_parent.vi', 'a_parent.vi']
    assert len(plans) == 1
    assert [[Path(node.locator).name for node in layer] for layer in plans[0].layers] == [
        ['a_leaf.vi', 'z_leaf.vi'], ['a_parent.vi', 'z_parent.vi']]
    assert [Path(path).name for path in graph.conversion_order] == expected
    assert [name for name, kwargs in calls] == expected
    assert all(kwargs['emit_c'] is (target == TargetLanguage.C) for name, kwargs in calls)
    assert progress == [(index + 1, 4, name) for index, name in enumerate(expected)]
    assert [Path(item.vi_path).name for item in result.converted] == expected
    assert result.target == target.value and not result.failed and not result.skipped
    assert not result.registered_keys
    payload = json.loads((tmp_path / 'out/reports/progress.json').read_text(encoding='utf-8'))
    assert payload == dict(progress='4/4 (100%)', success=4, failed=0, degraded=len(result.degraded),
                           last_vi='a_parent.vi')


@pytest.mark.parametrize('target', [TargetLanguage.PYTHON, TargetLanguage.C])
@pytest.mark.parametrize('skip', [False, True])
def test_guide_plan_actual_combined_preserves_report_and_batch_preference(tmp_path, monkeypatch, target, skip):
    from lv_trans.graph import plan as plan_module
    from lv_trans.pipeline import batch as module
    from lv_trans.pipeline.integration_validate import IntegrationReport
    from lv_trans.batch.orchestrator import BatchResult

    root, paths, pseudo = _guide_plan_real_inputs(tmp_path)
    plans, calls, batches = [], [], []
    factory = plan_module.adapt_guide_graph

    def observe(*args, **kwargs):
        value = factory(*args, **kwargs)
        plans.append(value)
        return value

    monkeypatch.setattr(plan_module, 'adapt_guide_graph', observe)
    _guide_plan_fake_single(monkeypatch, calls)
    monkeypatch.setattr(module, 'load_pseudo_cache', lambda *args, **kwargs: pseudo)
    monkeypatch.setattr(module, 'load_pseudo_records',
        lambda *args, **kwargs: {path: {'pseudo': text, 'subvi_info': ''} for path, text in pseudo.items()})
    monkeypatch.setattr(module, 'run_integration_suite',
        lambda *args, **kwargs: IntegrationReport(modules_ok=False))
    pipeline = module.BatchPipeline(tmp_path / 'out',
        ai_client=AiClient(AiConfig(enabled=False, api_key='')), use_ai=False)

    def batch(folder, selected_target, output, **kwargs):
        batches.append((folder, selected_target, output, kwargs))
        return BatchResult(str(folder), selected_target.value)

    monkeypatch.setattr(pipeline._converter, 'convert_folder', batch)
    result = pipeline.run(root, target=target.value, skip_batch_if_topology=skip)
    expected = ['a_leaf.vi', 'z_leaf.vi', 'z_parent.vi', 'a_parent.vi']
    assert len(plans) == len(batches) == 1
    assert [name for name, kwargs in calls] == expected
    assert batches[0][:3] == (root.resolve(), target, tmp_path / 'out')
    assert [path.name for path in batches[0][3]['order_paths']] == expected
    assert batches[0][3]['skip_path_keys'] == set()
    payload = json.loads((tmp_path / 'out/reports/dependency_graph.json').read_text(encoding='utf-8'))
    assert list(payload) == ['project_vi_count', 'library_vi_count', 'levels', 'conversion_order']
    assert payload == result.dependency_graph
    assert payload['project_vi_count'] == 4 and payload['library_vi_count'] == 0
    assert [[Path(path).name for path in level] for level in payload['levels'].values()] == [
        expected[:2], expected[2:]]
    assert [Path(path).name for path in payload['conversion_order']] == expected
    # Synthetic producer files/facts cannot gain publication or integration proof.
    assert result.topology['converted'] == 4 and not result.topology['failed']
    assert result.topology['registry_registered'] == 0 and not result.topology['registered_keys']
    assert result.integration['passed'] is False and '2.8 integration_failed' in result.guide_steps


@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_topology_shared_executor_native_scanner_runs_actual_single_once(tmp_path, monkeypatch, target):
    from lv_trans.graph.project_scanner import ProjectScanner
    from lv_trans.pipeline.topology_convert import TopologyConverter
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    root, paths, pseudo = _guide_plan_real_inputs(tmp_path)
    graph = ProjectScanner().scan(root, pseudocode_cache=pseudo)
    original = SingleVIPipeline.run
    calls = []
    def run(pipeline, path, **kwargs):
        calls.append(path.name)
        return original(pipeline, path, **kwargs)
    monkeypatch.setattr(SingleVIPipeline, "run", run)
    converter = TopologyConverter(output_dir=tmp_path / "out",
        ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
    result = converter.convert(graph, pseudo, use_fixture=False, target=target)
    expected = [Path(path).name for path in graph.conversion_order]
    assert calls == expected == ["a_leaf.vi", "z_leaf.vi", "z_parent.vi", "a_parent.vi"]
    observed = converter._application.dependency_attempts
    assert [Path(row.members[0].locator).name for row in observed] == expected
    assert all(row.status == "returned" and row.callback_exited for row in observed)
    assert all(row.request_id == converter._application.context.ledger.request_id for row in observed)
    assert converter._application.context.ledger.observation()["stage_attempt"] == 4 * (6 if target == TargetLanguage.C else 3)
    assert result.target == target.value and not result.reused and not result.registered_keys
    assert all(not item.registration_facts.get("graph_qualified", False) for item in result.converted)
    # Existing output and progress contracts remain in force for honest degraded results.
    report = json.loads((tmp_path / "out/reports/progress.json").read_text(encoding="utf8"))
    assert report["progress"] == "4/4 (100%)"
    assert report["success"] == len(result.converted) and report["failed"] == len(result.failed)


def _c_declaration_project(tmp_path, monkeypatch, *, depth=3, mutate=None):
    """Controlled offline source; actual C-only Single/Topology producers."""
    from types import SimpleNamespace
    from lv_trans.application.target_materials import CDeclarationView
    from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
    from lv_trans.pipeline import single_vi
    from lv_trans.pipeline.subvi_cache import register_subvi_from_info
    from lv_trans.pipeline.topology_convert import TopologyConverter
    from lv_trans.sdk import SDKLibrary

    paths = [str(tmp_path / (name + ".vi")) for name in ("leaf", "middle", "root")[:depth]]
    panel = ('ctl_Input=panel.addNumericControl(label="Input",is_indicator=False,dtype="double")\n'
             'ctl_Output=panel.addNumericControl(label="Output",is_indicator=True,dtype="double")\n')
    pseudo, info = {}, {}
    for index, path in enumerate(paths):
        Path(path).write_bytes(b"controlled offline VI")
        expression = ("ctl_Input.t" if index == 0 else
                      'vibridge.subvi(r"' + paths[index - 1] + '",ctl_Input.t)[0]')
        pseudo[path] = panel + 'ter_1=' + expression + '\nvalue=ter_1+1\nvalue.connectTo(ctl_Output.t)\n'
        info[path] = ('#Function Prototype#\n' + chr(96)*3 + 'python\nOutput=vibridge.subvi(r"'
                      + path + '",Input)[0]\n' + chr(96)*3)
    sdk = SDKLibrary()
    for path in paths:
        register_subvi_from_info(sdk, path, info[path])
    data = SimpleNamespace(paths=paths, pseudo=pseudo, info=info, sdk=sdk,
                           views=[], publications=[], snapshots=[], fetches=[], sessions=[])
    publish = CDeclarationView.publish

    def record(view, **kwargs):
        value = publish(view, **kwargs)
        data.views.append(view)
        data.publications.append((view, kwargs, value))
        return value

    class OfflineHost:
        def __init__(self, *args, **kwargs):
            self._client = self

        def get_subvi_info(self, path, *args, **kwargs):
            data.fetches.append(str(path))
            return info.get(str(path), "")

        def close(self):
            pass

    monkeypatch.setattr(CDeclarationView, "publish", record)
    monkeypatch.setattr(single_vi, "LvTransAgent", OfflineHost)
    graph = GuideDependencyGraph(
        nodes={path: VINode(path, callees=paths[index - 1:index] if index else [], level=index)
               for index, path in enumerate(paths)}, project_vi_paths=paths,
        levels={index: [path] for index, path in enumerate(paths)}, conversion_order=paths)
    converter = TopologyConverter(output_dir=tmp_path / "generated", sdk=sdk,
        ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
    data.converter = converter

    def progress(done, total, path):
        pool = converter._application.generated_materials
        session = pool._session(converter._application.context)
        data.sessions.append(session)
        data.snapshots.append(dict(session.entries))
        if mutate is not None:
            mutate(done, data)

    data.result = converter.convert_target(graph, pseudo, target=TargetLanguage.C,
        subvi_cache=info, use_fixture=False, run_exec=False, on_progress=progress)
    return data


def test_real_explicit_c_chain_uses_actual_layout_without_promoting_proof(tmp_path, monkeypatch):
    from test_c_typed_runtime import compile_and_run

    data = _c_declaration_project(tmp_path, monkeypatch)
    assert len(data.result.converted) == len(data.result.degraded) == 3, data.result.failed
    assert not data.result.failed and not data.result.registered_keys and not data.fetches
    assert not data.sdk.converted_functions and not data.sdk.converted_python
    files = {}
    for item in data.result.converted:
        assert item.source_file == "" and set(item.validation["artifacts"]) == {"c"}
        artifact = item.validation["artifacts"]["c"]
        assert artifact["lowering"] == "NOT_VERIFIED"
        assert artifact["compile"] == artifact["runtime"] == "not_run"
        assert artifact["behavior"] == "not_verified"
        assert item.validation["c_declaration_materials"]["state"] == "retained_candidate_declaration"
        assert item.registration_facts["graph_qualified"] is False
        for field in ("source_file", "header_file"):
            path = Path(artifact[field])
            assert path.parent.resolve() == (tmp_path / "generated/c").resolve()
            files[path.name] = path.read_text(encoding="utf-8")
    assert set(files) == {name + suffix for name in ("leaf", "middle", "root") for suffix in (".c", ".h")}
    assert data.converter._application.context.ledger.observation()["stage_attempt"] == 12
    assert all(not session.active and not session.entries and not session.reverse
               for session in data.sessions)
    compile_and_run("""#include "root.h"
int main(void) {
    double values[] = {-3.0, 0.0, 1.5};
    for (int i = 0; i < 3; ++i) {
        double output = 0;
        root(values[i], &output);
        if (output != values[i] + 3) return 1;
    }
    return 0;
}
""", files)


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("domain", [False, True])
def test_real_combined_producers_share_only_complete_rule_facts(tmp_path, monkeypatch, target, domain):
    from dataclasses import asdict
    from types import SimpleNamespace
    from lv_trans.pipeline import batch as combined
    from lv_trans.pipeline import single_vi
    from lv_trans.batch import orchestrator
    from lv_trans.output_layout import extract_record_path
    monkeypatch.setenv("LV_AGENT_PARSE_WORKERS", "1")
    root = tmp_path / "vis"
    root.mkdir()
    vi = root / "one.vi"
    vi.write_bytes(b"offline source fixture")
    pseudo = "ter_AB = 6.283185307\n" + ("# PLL\n" if domain else "")
    class NoExtraction:
        client = SimpleNamespace(get_subvi_info=lambda *a, **k: pytest.fail("unexpected live signature fetch"))
        def extract(self, task):pytest.fail("unexpected live extraction")
    snapshots = []
    for retained in (True, False):
        # Keep every generator input, including the report destination, identical.
        output = tmp_path / "generated"
        record = extract_record_path(output, vi)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(make_extraction_record(vi, pseudo, "")), encoding="utf-8")
        pipeline = combined.BatchPipeline(output, agent=NoExtraction(),
            ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
        pool = pipeline._application.facts_pool
        if not retained:
            pool._max_entries = 0
        original_get = pool._get
        rule_events, emissions = [], []
        def get(context, profile, materials, callback, **kwargs):
            if profile.startswith("native-rule-semantics"):
                before = pool._session(context).hits
                def compute():
                    rule_events.append("computed")
                    return callback()
                value = original_get(context, profile, materials, compute, **kwargs)
                if pool._session(context).hits > before:
                    rule_events.append("hit")
                return value
            return original_get(context, profile, materials, callback, **kwargs)
        monkeypatch.setattr(pool, "_get", get)
        original_single, original_batch = single_vi.generate_from_ir, orchestrator.generate_from_ir
        # Capture the real generators; no fake emission or assessment result.
        def capture(original, producer):
            def generate(*args, **kwargs):
                result = original(*args, **kwargs)
                source, header, quality, lowering = result
                emissions.append((producer, args[2].value, source, header, quality,
                                  asdict(lowering) if lowering is not None else None))
                return result
            return generate
        with monkeypatch.context() as local:
            local.setattr(single_vi, "generate_from_ir", capture(original_single, "single"))
            local.setattr(orchestrator, "generate_from_ir", capture(original_batch, "batch"))
            result = pipeline.run(root, target=target, run_exec=False, skip_batch_if_topology=False)
        assert result.batch.total == 1 and result.batch.items
        assert len([x for x in emissions if x[0] == "single"]) == (2 if target == "c" else 1)
        assert len([x for x in emissions if x[0] == "batch"]) == 1
        assert rule_events == (["computed", "hit"] if retained and domain else
                               ["computed", "computed"] if domain else ["computed"])
        assert len([x for x in pipeline._application.stage_results if x.stage == "semantic"]) == (2 if domain else 1)
        assert pipeline._application.context.ledger.observation()["model_call"] == 0
        assert pipeline._application.facts_pool._session(pipeline._application.context) is None
        snapshots.append((emissions, pipeline._application.context.ledger.observation()["stage_attempt"]))
    if snapshots[0] != snapshots[1]:
        (tmp_path / "rule-cache-equivalence-failure.json").write_text(
            json.dumps(snapshots, ensure_ascii=False, indent=2), encoding="utf-8")
    assert snapshots[0] == snapshots[1]



@pytest.mark.parametrize("target", ["python", "c"])
def test_real_combined_typed_emitters_use_complete_material_keys_without_skipping_effects(tmp_path, monkeypatch, target):
    import sys
    import hashlib
    from copy import deepcopy
    from dataclasses import asdict
    from types import SimpleNamespace
    from lv_trans import codegen
    from lv_trans.pipeline.batch import BatchPipeline
    from lv_trans.output_layout import extract_record_path
    monkeypatch.setenv("LV_AGENT_PARSE_WORKERS", "1")
    root = tmp_path / "vis"
    root.mkdir()
    vi = root / "Calculation.vi"
    vi.write_bytes(b"offline source fixture")
    pseudo = ('ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="double")\n'
              'ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="double")\n'
              'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n')
    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(vi) + '", values)[0]\n' + chr(96) * 3
    class NoExtraction:
        client = SimpleNamespace(get_subvi_info=lambda *a, **k: pytest.fail("unexpected live signature fetch"))
        def extract(self, task):pytest.fail("unexpected live extraction")
    snapshots = []
    for retained in (True, False):
        output = tmp_path / "generated"
        if not retained:
            current = output.resolve()
            preserved = (tmp_path / "cached-output-evidence").resolve()
            assert tmp_path.resolve() in current.parents and tmp_path.resolve() in preserved.parents
            assert not preserved.exists()
            current.rename(preserved)
        record = extract_record_path(output, vi)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(make_extraction_record(vi, pseudo, info)), encoding="utf-8")
        pipeline = BatchPipeline(output, agent=NoExtraction(),
            ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
        pool = pipeline._application.facts_pool
        if not retained:
            pool._max_entries = 0
        original = pool._get
        events, emissions, qualification_probes, raw_traces = [], [], [], []
        from lv_trans.application.materials import _FactsAccess
        from lv_trans.application import emission_materials as emission_values
        def get(context, profile, materials, callback, **kwargs):
            if not profile.startswith("native-typed-emission"):
                return original(context, profile, materials, callback, **kwargs)
            key = hashlib.sha256(kwargs["codec"][0](materials)).hexdigest()
            before = pool._session(context).hits
            def compute():
                events.append((materials[1], key, "computed"))
                return callback()
            value = original(context, profile, materials, compute, **kwargs)
            raw_traces.append(dict(key=key,
                materials=json.loads(kwargs["codec"][0](materials).decode("utf-8")),
                result=json.loads(kwargs["codec"][0](value).decode("utf-8"))))
            if pool._session(context).hits > before:
                events.append((materials[1], key, "hit"))
            return value
        monkeypatch.setattr(pool, "_get", get)
        def observe(frame, event, value):
            if event == "call" and frame.f_code is _FactsAccess.emit_typed.__code__:
                item = frame.f_locals["prepared"]
                qualification_probes.append(dict(target=frame.f_locals["target"],
                    native=emission_values.native(), subvis_type=type(item.subvis).__name__,
                    subvis_count=len(item.subvis), callees=item.module.callees,
                    records=[dict(type=type(x).__name__, vi_path=getattr(x, "vi_path", None)) for x in item.subvis]))
            if event == "return" and frame.f_code is codegen._NATIVE_GENERATE_FROM_IR_CODE:
                source, header, quality, lowering = value
                emissions.append((frame.f_locals["target"].value, source, header, deepcopy(quality),
                                  asdict(lowering) if lowering is not None else None))
        previous = sys.getprofile()
        try:
            sys.setprofile(observe)
            result = pipeline.run(root, target=target, run_exec=False, skip_batch_if_topology=False)
        finally:
            sys.setprofile(previous)
        (tmp_path / ("typed-cached-materials.json" if retained else "typed-uncached-materials.json")).write_text(
            json.dumps(raw_traces, ensure_ascii=False, indent=2), encoding="utf-8")
        assert result.batch.total == 1 and result.batch.items
        if len(events) != len(emissions):
            (tmp_path / "typed-producer-diagnostic.json").write_text(json.dumps(
                dict(events=events, probes=qualification_probes), ensure_ascii=False, indent=2), encoding="utf-8")
        assert len(events) == len(emissions) == (3 if target == "c" else 2)
        seen = set()
        for language, key, state in events:
            assert state == ("hit" if retained and (language, key) in seen else "computed")
            seen.add((language, key))
        assert all(x[-1] is not None and x[-1]["status"] == "SUCCESS" for x in emissions)
        assert pipeline._application.context.ledger.observation()["model_call"] == 0
        assert pool._session(pipeline._application.context) is None
        snapshots.append((emissions, pipeline._application.context.ledger.observation()["stage_attempt"]))
    if snapshots[0] != snapshots[1]:
        (tmp_path / "typed-cache-equivalence-failure.json").write_text(
            json.dumps(snapshots, ensure_ascii=False, indent=2), encoding="utf-8")
    assert snapshots[0] == snapshots[1]



def test_single_dual_target_rechecks_optional_codegen_at_each_call(tmp_path, monkeypatch):
    from test_w3_plan_contracts import _typed_emission_prepared
    from lv_trans.pipeline import single_vi
    from lv_trans.contracts.targets import TargetLanguage
    prepared = _typed_emission_prepared(tmp_path)
    vi = Path(prepared.module.vi_path)
    vi.write_bytes(b"offline source fixture")
    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(vi) + '", values)[0]\n' + chr(96) * 3
    pipeline = single_vi.SingleVIPipeline(output_dir=tmp_path / "generated",
        ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
    original_generate, original_attempt = single_vi.generate_from_ir, pipeline._application.attempt
    calls = []
    def old(module, subvis, target, *, use_llm=False, ai_client=None, sdk=None):
        calls.append(target)
        return original_generate(module, subvis, target, use_llm=use_llm, ai_client=ai_client, sdk=sdk)
    switched = []
    def attempt(stage, callback, *args, **kwargs):
        value = original_attempt(stage, callback, *args, **kwargs)
        if stage == "codegen" and not switched:
            switched.append(True)
            monkeypatch.setattr(single_vi, "generate_from_ir", old)
        return value
    monkeypatch.setattr(pipeline._application, "attempt", attempt)
    result = pipeline.run(vi, pseudo=prepared.module.pseudo_source, subvi_info=info,
                          emit_c=True, use_fixture=False)
    assert calls == [TargetLanguage.C] and switched == [True]
    assert not result.errors and set(result.validation["artifacts"]) == {"python", "c"}


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("domain", [False, True])
def test_real_combined_producer_audit_keeps_outputs_fees_and_recipe_distinctions(tmp_path, monkeypatch, target, domain):
    from types import SimpleNamespace
    from lv_trans.pipeline import batch as combined
    from lv_trans.output_layout import extract_record_path
    monkeypatch.setenv("LV_AGENT_PARSE_WORKERS", "1")
    root = tmp_path / "vis"
    root.mkdir()
    vi = root / "one.vi"
    vi.write_bytes(b"offline source fixture")
    pseudo = "ter_AB = 6.283185307\n" + ("# PLL\n" if domain else "")
    class NoExtraction:
        client = SimpleNamespace(get_subvi_info=lambda *a, **k: pytest.fail("live signature fetch"))
        def extract(self, task):
            pytest.fail("live extraction")
    snapshots = []
    observations = ()
    for enabled in (False, True):
        output = tmp_path / "generated"
        record = extract_record_path(output, vi)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(make_extraction_record(vi, pseudo, "")), encoding="utf-8")
        pipeline = combined.BatchPipeline(output, agent=NoExtraction(),
            ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
        if enabled:
            with pipeline._application.facts_pool.producer_audit() as audit:
                result = pipeline.run(root, target=target, run_exec=False, skip_batch_if_topology=False)
                assert audit.retained_correlations == 0 and not audit._pending and not audit._roots
                observations = audit.observations
        else:
            result = pipeline.run(root, target=target, run_exec=False, skip_batch_if_topology=False)
        assert result.batch.total == 1 and len(result.batch.items) == 1
        source_files = sorted(p for p in output.rglob("*") if p.suffix in (".py", ".c", ".h"))
        snapshots.append((
            [(str(p.relative_to(output)), p.read_bytes()) for p in source_files],
            [item.to_dict() for item in pipeline._application.stage_results],
            pipeline._application.context.ledger.observation()["stage_attempt"],
            pipeline._application.context.ledger.observation()["model_call"],
            result.batch.items[0].status, result.batch.items[0].artifact,
        ))
    assert snapshots[0] == snapshots[1]
    recipes = [item.recipe for item in observations]
    assert "single.frontend" in recipes and "batch.ir" in recipes
    assert recipes.count("batch.semantic-document") == (1 if domain else 0)
    assert "single.python-artifact" in recipes and "batch.artifact" in recipes
    assert ("single.c-artifact" in recipes) is (target == "c")
    assert all(not item.cache_eligible for item in observations)
    assert all(item.status == "observed" for item in observations), observations
    artifact = [item for item in observations if item.recipe == "batch.artifact"]
    assert len(artifact) == 1 and len(artifact[0].links) == 2
