"""Offline source-bound cache reader regressions."""
from __future__ import annotations

import json
import os

from lv_trans.ai.client import AiClient, AiConfig
from lv_trans.batch.freshness import make_extraction_record, validate_extraction_record
from lv_trans.graph.deps_first import load_pseudo_cache, load_pseudo_records
from lv_trans.output_layout import extract_record_path, internal_artifact_key


def _offline_ai_client():
    return AiClient(config=AiConfig(enabled=False, api_key=""))


def test_bridge_producer_shared_reader_roundtrip_and_changed_source(tmp_path):
    from lv_trans.bridge.agent import ConversionTask, ConversionResult, LvTransAgent

    vi = tmp_path / "demo.vi"
    vi.write_bytes(b"source")
    agent = LvTransAgent(client=object())
    agent.extract = lambda task: ConversionResult(str(task.vi_path), "python", "pseudo", "interface")
    path, result = agent.extract_and_save(ConversionTask(vi, output_dir=tmp_path / "out"))
    assert not result.errors
    assert path == extract_record_path(tmp_path / "out", vi)
    assert load_pseudo_records(path.parent)[str(vi)]["pseudo"] == "pseudo"

    def changed(task):
        task.vi_path.write_bytes(b"new revision")
        return ConversionResult(str(task.vi_path), "python", "stale pseudo", "interface")

    agent.extract = changed
    path, result = agent.extract_and_save(ConversionTask(vi, output_dir=tmp_path / "out"))
    assert result.pseudo_code == ""
    assert "source_changed_during_extraction" in result.errors
    assert load_pseudo_records(path.parent) == {}
    assert not validate_extraction_record(json.loads(path.read_text(encoding="utf-8")), vi).eligible


def test_single_requires_exact_bound_supplied_material(tmp_path):
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    vi = tmp_path / "demo.vi"
    vi.write_bytes(b"source")
    record = tmp_path / "bound.json"
    record.write_text(json.dumps(make_extraction_record(vi, "original", "interface")), encoding="utf-8")
    pipeline = SingleVIPipeline(output_dir=tmp_path / "out", use_ai=False, ai_client=_offline_ai_client())
    result = pipeline.run(vi, pseudo="different", extraction_record=record)
    assert result.errors == ["extraction_material_mismatch"]
    assert not result.source_file
    assert result.registration_facts == {}
    vi.write_bytes(b"modified")
    result = pipeline.run(vi, extraction_record=record)
    assert "source_changed" in result.errors
    assert not result.source_file


def test_single_bound_record_produces_factual_paths_without_graph_claim(tmp_path):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.registry.hashing import canonical_path_key

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"source")
    pseudo = ('from viscriptpy import *\nVI=vi.VI("Demo.vi")\nmain_diagram=VI.diagram\n'
              'ter_1=ctl_Input.t+1\nter_1.connectTo(ctl_Output.t)\n')
    record = tmp_path / "bound.json"
    record.write_text(json.dumps(make_extraction_record(
        vi, pseudo, "Inputs:\n  Input (Double)\nOutputs:\n  Output (Double)\n")), encoding="utf-8")
    result = SingleVIPipeline(output_dir=tmp_path / "out", use_ai=False, ai_client=_offline_ai_client()).run(vi, extraction_record=record)
    facts = result.registration_facts
    assert facts["vi_path"] == canonical_path_key(vi)
    assert facts["extraction_file"] == str(record)
    assert facts["ir_file"] == result.validation["ir_file"]
    assert facts["source_identity"] == json.loads(record.read_text(encoding="utf-8"))["source_identity"]
    assert facts["graph_qualified"] is False
    assert "component_fingerprint" not in facts
    assert len(facts["ir_hash"]) == 64
    assert facts["member_facts"]["source"] == facts["source_identity"]
    assert result.validation["artifacts"]["python"]["source_file"] == result.source_file
    assert result.validation["ai_validation"]["outcome"] == "disabled"


def test_same_stem_cache_paths_and_shared_readers(tmp_path):
    sources = []
    for directory in ("a", "b"):
        vi = tmp_path / directory / "same.vi"
        vi.parent.mkdir()
        vi.write_bytes(directory.encode())
        record = make_extraction_record(vi, directory, "interface")
        path = extract_record_path(tmp_path, vi)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        sources.append(vi)
    assert internal_artifact_key(sources[0]) != internal_artifact_key(sources[1])
    cache = extract_record_path(tmp_path, sources[0]).parent
    assert len(load_pseudo_cache(cache)) == 2
    assert load_pseudo_records(cache)[str(sources[0])]["pseudo"] == "a"
    sources[0].write_bytes(b"changed")
    assert len(load_pseudo_cache(cache)) == 1
    assert str(sources[0]) not in load_pseudo_records(cache)


def test_source_hash_detects_same_size_same_mtime_change(tmp_path):
    vi = tmp_path / "x.vi"
    vi.write_bytes(b"one")
    record = make_extraction_record(vi, "pseudo", "subvi")
    original = vi.stat()
    vi.write_bytes(b"two")
    os.utime(str(vi), ns=(original.st_atime_ns, original.st_mtime_ns))
    assert "source_changed" in validate_extraction_record(record, vi).reasons


def test_tampering_legacy_future_and_wrong_embedded_path_are_rejected(tmp_path):
    vi = tmp_path / "x.vi"
    vi.write_bytes(b"vi")
    good = make_extraction_record(vi, "pseudo", "subvi")
    assert validate_extraction_record(good, vi).eligible
    for update in ({"pseudo_code": "tampered"}, {"subvi_hash": "bad"},
                   {"schema_version": 999}, {"source_identity": {}},
                   {"vi_path": str(tmp_path / "other.vi")}, {"errors": ["failure"]}):
        assert not validate_extraction_record(dict(good, **update), vi).eligible
    legacy = {"vi_path": str(vi), "pseudo": "old", "subvi_info": ""}
    path = extract_record_path(tmp_path, vi)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert load_pseudo_cache(path.parent) == {}
    assert load_pseudo_records(path.parent) == {}
    assert path.exists()
