"""Offline target proof and current-graph Topology publication boundaries."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.batch.freshness import make_extraction_record, member_facts
from lv_trans.bridge.agent import TargetLanguage
from lv_trans.pipeline.convert_merge import ConvertedIndex, register_topology_results
from lv_trans.pipeline.single_vi import SingleVIResult
from lv_trans.pipeline.topology_convert import TopologyConvertResult
from lv_trans.registry import ConversionRegistry
from lv_trans.registry.hashing import canonical_path_key, sha256_text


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
    item = SingleVIPipeline(output_dir=output, use_ai=False).run(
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
    converter = topology_convert.TopologyConverter(output_dir=tmp_path, sdk=sdk, use_ai=False)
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
    result = topology_convert.TopologyConverter(output_dir=tmp_path, use_ai=False).convert(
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
