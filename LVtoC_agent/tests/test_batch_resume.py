"""Batch checkpoints are candidates; current source, graph and artifacts prove reuse.

Exercise the real two-phase orchestrator and registry with fake extraction and
code emission. No LabVIEW, configured model client or generated-code execution.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from lv_trans.ai.client import AiClient, AiConfig
from lv_trans.ai.service import resolve_ai_runtime
from lv_trans.agents.code_reviewer import CodeReviewAgent
from lv_trans.agents.contracts import CodeReviewResult, ReviewVerdict
from lv_trans.batch import orchestrator
from lv_trans.batch.state import BatchState, BatchStateStore, TaskStatus
from lv_trans.bridge.agent import ConversionResult, TargetLanguage
from lv_trans.conversion_config import ConversionConfig
from lv_trans.lowering.mode import ConversionMode
from lv_trans.pipeline.code_quality_gate import CodeQualityGateResult, run_code_quality_gate
from lv_trans.registry import hashing
from lv_trans.registry.registry import ConversionRegistry


_GENERATION_FIELDS = ("generator_version", "generation_target", "generation_policy")


def _context(target=TargetLanguage.PYTHON):
    return {
        "generator_version": hashing.GENERATOR_VERSION,
        "generation_target": target.value,
        "generation_policy": "batch_codegen",
    }


class FakeAgent:
    def __init__(self):
        self.calls = []
        self.error = None

    def extract(self, task):
        self.calls.append(task)
        if self.error is not None:
            raise self.error
        return ConversionResult(
            vi_path=str(task.vi_path),
            target=task.target.value,
            pseudo_code=(
                "from viscriptpy import *\n"
                'VI=vi.VI("Demo.vi")\n'
                "main_diagram=VI.diagram\n"
                "ter_1=ctl_Input.t+1\n"
                "ter_1.connectTo(ctl_Output.t)\n"
            ),
            subvi_info="Inputs:\n  Input (Double)\nOutputs:\n  Output (Double)\n",
        )


@pytest.fixture
def batch_case(tmp_path, monkeypatch):
    root = tmp_path / "vis"
    root.mkdir()
    vi = root / "Demo.vi"
    vi.write_bytes(b"offline fixture")
    case = SimpleNamespace(
        root=root, vi=vi, output=tmp_path / "out", agent=FakeAgent(),
        generated=[], generation_error=None,
    )
    monkeypatch.setattr(
        orchestrator, "resolve_ai_runtime", lambda **kwargs: resolve_ai_runtime(AiClient(AiConfig()), **kwargs)
    )
    monkeypatch.setenv("LV_AGENT_PARSE_WORKERS", "1")

    def generate(module, subvis, target, *, use_llm=False, ai_client=None, sdk=None):
        assert use_llm is False
        assert ai_client.enabled is False
        assert sdk is not None
        case.generated.append((target, sdk))
        if case.generation_error is not None:
            raise case.generation_error
        if target == TargetLanguage.C:
            return (
                "double Demo(double input) { return input + 1; }\n",
                "double Demo(double input);\n",
                {"lowering_status": "NOT_VERIFIED"}, None,
            )
        return "def Demo(input):\n    return input + 1\n", None, {"lowering_status": "SUCCESS"}, None

    monkeypatch.setattr(orchestrator, "generate_from_ir", generate)
    monkeypatch.setattr(
        orchestrator, "run_code_quality_gate",
        lambda **kwargs: CodeQualityGateResult(
            source=kwargs["source"], baseline_sha256="offline-test",
            readability={"contract": {"status": "passed" if kwargs["target"] == "python" else "not_verified"}},
        ),
    )
    return case


def _run_batch(case, target=TargetLanguage.PYTHON, *, force=False, skip_path_keys=None):
    return orchestrator.BatchConverter(
        agent=case.agent, use_ai=False, resume=True, force=force, max_retries=1,
    ).convert_folder(case.root, target, case.output, skip_path_keys=skip_path_keys)


@pytest.mark.parametrize("legacy_ownership", [False, True])
def test_historical_public_path_collision_never_overwrites_source(batch_case, legacy_ownership):
    case = batch_case
    first = _run_batch(case)
    assert first.success == 1
    source = Path(first.items[0].source_file)
    before = source.read_bytes()
    if legacy_ownership:
        (case.output / "reports" / "artifact_owners.json").unlink()
    other = case.root.parent / "other"
    other.mkdir()
    (other / "Demo.vi").write_bytes(b"different VI")
    result = orchestrator.BatchConverter(agent=case.agent, use_ai=False, max_retries=1).convert_folder(
        other, TargetLanguage.PYTHON, case.output)
    assert result.failed == 1
    assert "artifact_path_collision" in result.items[0].message
    assert source.read_bytes() == before


def test_unavailable_absolute_callee_never_resolves_by_same_stem(batch_case):
    case = batch_case
    (case.root / "Leaf.vi").write_bytes(b"unrelated namesake")
    original = case.agent.extract
    missing = case.root.parent / "missing" / "Leaf.vi"

    def extract(task):
        value = original(task)
        if task.vi_path == case.vi:
            value.subvi_info += '\nCall: "{}"'.format(missing)
        return value

    case.agent.extract = extract
    result = _run_batch(case)
    caller = next(item for item in result.items if item.vi_path == str(case.vi))
    assert caller.status == "DEGRADED"
    assert caller.error_kind == "dependency_unavailable"
    assert ConversionRegistry(case.output, TargetLanguage.PYTHON).get_by_path(case.vi) is None


def test_failed_component_publication_does_not_certify_checkpoint(batch_case, monkeypatch):
    case = batch_case
    monkeypatch.setattr(ConversionRegistry, "register_many", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("publish failed")))
    result = _run_batch(case)
    assert result.failed == 1
    assert result.items[0].error_kind == "publication_failed"
    assert not _load_state(case).can_resume(case.vi, **_context())
    assert ConversionRegistry(case.output, TargetLanguage.PYTHON).get_by_path(case.vi) is None


@pytest.mark.parametrize("mode,accepted", [("dev", True), ("ci", False), ("release", False)])
def test_c_evidence_remains_unverified_under_mode_policy(batch_case, mode, accepted):
    from lv_trans.lowering.mode import ConversionMode
    converter = orchestrator.BatchConverter(agent=batch_case.agent, use_ai=False, max_retries=1)
    converter.mode = ConversionMode.parse(mode)
    result = converter.convert_folder(batch_case.root, TargetLanguage.C, batch_case.output)
    assert result.items[0].artifact["status"] == "not_verified"
    assert result.items[0].artifact["compile"] == "not_run"
    assert result.failed == int(not accepted)
    assert result.degraded == int(accepted)


def test_c_missing_header_rebuilds_whole_artifact(batch_case):
    first = _run_batch(batch_case, TargetLanguage.C)
    Path(first.items[0].header_file).unlink()
    second = _run_batch(batch_case, TargetLanguage.C)
    assert second.reused == 0
    assert second.degraded == 1
    assert Path(second.items[0].header_file).is_file()
    assert "artifact_header_missing" in second.items[0].cache["reasons"]


def _load_state(case, target=TargetLanguage.PYTHON):
    return BatchStateStore(case.output).load(
        str(case.root), target.value, str(case.output)
    )


def _assert_current_task(case, target=TargetLanguage.PYTHON):
    state = _load_state(case, target)
    assert state.target == target.value
    assert state.can_resume(case.vi, **_context(target))
    for field, value in _context(target).items():
        assert getattr(state.get(case.vi), field) == value
    return state.get(case.vi)


@pytest.mark.parametrize("status", list(TaskStatus))
def test_state_terminal_status_is_compatible_but_resume_needs_identity(tmp_path, status):
    vi = tmp_path / "Demo.vi"
    state = BatchState(str(tmp_path), "python", str(tmp_path / "out"))
    task = state.get(vi)
    task.touch(status=status.value)
    done = status not in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.FAILED)
    assert state.is_done(vi) is done
    assert not state.can_resume(vi, **_context())
    task.touch(status=status.value, **_context())
    assert state.can_resume(vi, **_context()) is done
    assert not state.can_resume(tmp_path / "unknown.vi", **_context())


@pytest.mark.parametrize("field,value", [
    ("generator_version", 0),
    ("generator_version", "previous"),
    ("generation_target", "c"),
    ("generation_policy", "topology"),
])
def test_state_rejects_unknown_or_different_generation_identity(tmp_path, field, value):
    vi = tmp_path / "Demo.vi"
    state = BatchState(str(tmp_path), "python", str(tmp_path / "out"))
    state.get(vi).touch(status=TaskStatus.SUCCESS.value, **_context())
    setattr(state.get(vi), field, value)
    assert state.is_done(vi)
    assert not state.can_resume(vi, **_context())


def test_result_updates_without_provenance_do_not_inherit_previous_identity(tmp_path):
    vi = tmp_path / "Demo.vi"
    state = BatchState(str(tmp_path), "python", str(tmp_path / "out"))
    task = state.get(vi)
    task.touch(status=TaskStatus.SUCCESS.value, **_context())
    task.touch(message="progress note")
    assert state.can_resume(vi, **_context())
    task.touch(status=TaskStatus.REUSED.value, source_file="topology.py")
    assert state.is_done(vi)
    assert not state.can_resume(vi, **_context())
    assert task.generator_version == 0
    assert task.generation_target == task.generation_policy == ""


@pytest.mark.parametrize("missing", ["all", *_GENERATION_FIELDS])
def test_legacy_checkpoint_loads_but_cannot_skip_conversion(batch_case, missing):
    case = batch_case
    store = BatchStateStore(case.output)
    state = _load_state(case)
    state.get(case.vi).touch(status=TaskStatus.SUCCESS.value, attempts=2, **_context())
    store.save(state)
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    saved_task = payload["tasks"][state.path_key(case.vi)]
    for name in _GENERATION_FIELDS if missing == "all" else (missing,):
        saved_task.pop(name)
    store.path.write_text(json.dumps(payload), encoding="utf-8")

    result = _run_batch(case)

    assert result.success == 1 and result.failed == 0
    assert len(case.agent.calls) == len(case.generated) == 1
    assert "resumed" not in result.items[0].message
    assert _assert_current_task(case).attempts == 3


@pytest.mark.parametrize("target", list(TargetLanguage))
def test_matching_generation_validates_current_facts_before_reuse(batch_case, monkeypatch, target):
    case = batch_case
    first = _run_batch(case, target)
    assert first.failed == 0 and first.converted == 1
    task = _assert_current_task(case, target)
    attempts = task.attempts

    checks = []
    original = ConversionRegistry.check_freshness

    def checked(self, *args, **kwargs):
        checks.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ConversionRegistry, "check_freshness", checked)
    resumed = _run_batch(case, target)

    assert resumed.items[0].status == TaskStatus.REUSED.value
    assert resumed.items[0].artifact["status"] == first.items[0].artifact["status"]
    assert resumed.items[0].cache["decision"] == "validated_resume"
    assert len(checks) == 1 and checks[0]["source_identity"]
    assert len(case.agent.calls) == len(case.generated) == 1
    assert _assert_current_task(case, target).attempts == attempts + 1


def test_generator_upgrade_reaches_registry_and_rebuilds_cached_extract(batch_case, monkeypatch):
    import lv_trans.registry.registry as registry_module

    case = batch_case
    first_version = hashing.GENERATOR_VERSION
    assert _run_batch(case).success == 1
    assert _load_state(case).get(case.vi).generator_version == first_version
    # Model a new release in both consumers without fixing the actual epoch number.
    monkeypatch.setattr(hashing, "GENERATOR_VERSION", first_version + 1)
    monkeypatch.setattr(registry_module, "GENERATOR_VERSION", first_version + 1)

    upgraded = _run_batch(case)

    assert upgraded.success == 1 and upgraded.reused == 0
    assert "resumed" not in upgraded.items[0].message
    assert len(case.generated) == 2
    assert len(case.agent.calls) == 1  # Generation upgrade does not invalidate extraction.
    assert upgraded.items[0].extraction_source == "cache"
    assert _assert_current_task(case).attempts == 2
    record = ConversionRegistry(case.output, TargetLanguage.PYTHON).get_by_path(case.vi)
    assert record.generator_version == first_version + 1


@pytest.mark.parametrize("mismatch", ["legacy", "policy", "future_version"])
def test_resume_mismatch_still_allows_normal_registry_reuse(batch_case, mismatch):
    case = batch_case
    assert _run_batch(case).success == 1
    state = _load_state(case)
    task = state.get(case.vi)
    if mismatch == "legacy":
        task.generator_version = 0
        task.generation_target = task.generation_policy = ""
    elif mismatch == "policy":
        task.generation_policy = "another_producer"
    else:
        task.generator_version = hashing.GENERATOR_VERSION + 1
    BatchStateStore(case.output).save(state)

    result = _run_batch(case)

    assert result.reused == 1 and result.failed == 0
    assert result.items[0].message == "validated component reuse"
    assert len(case.generated) == len(case.agent.calls) == 1
    assert _assert_current_task(case).attempts == 2


@pytest.mark.parametrize("first_target", list(TargetLanguage))
def test_target_switch_and_switch_back_do_not_reuse_other_language_checkpoint(batch_case, first_target):
    case = batch_case
    other = TargetLanguage.C if first_target == TargetLanguage.PYTHON else TargetLanguage.PYTHON
    for attempts, target in enumerate((first_target, other, first_target), start=1):
        result = _run_batch(case, target)
        assert result.failed == 0
        assert result.converted == (1 if attempts < 3 else 0)
        assert result.reused == (1 if attempts == 3 else 0)
        assert "resumed" not in result.items[0].message
        extension = ".py" if target == TargetLanguage.PYTHON else ".c"
        assert Path(result.items[0].source_file).suffix == extension
        if target == TargetLanguage.C:
            assert Path(result.items[0].header_file).is_file()
        assert _assert_current_task(case, target).attempts == 1  # foreign-target checkpoint is not loaded
    assert [target for target, _sdk in case.generated] == [first_target, other]
    assert ConversionRegistry(case.output, first_target).get_by_path(case.vi)
    assert ConversionRegistry(case.output, other).get_by_path(case.vi)


@pytest.mark.parametrize("stage", ["extract", "generate"])
def test_failed_checkpoint_is_retried_on_same_policy_resume(batch_case, stage):
    case = batch_case
    if stage == "extract":
        case.agent.error = RuntimeError("invalid offline input")
    else:
        case.generation_error = RuntimeError("invalid offline generation")
    failed = _run_batch(case)
    assert failed.failed == 1
    state = _load_state(case)
    attempts = state.get(case.vi).attempts
    assert state.get(case.vi).status == TaskStatus.FAILED.value
    assert not state.can_resume(case.vi, **_context())

    case.agent.error = case.generation_error = None
    retried = _run_batch(case)

    assert retried.success == 1 and retried.failed == 0
    assert len(case.agent.calls) == (2 if stage == "extract" else 1)
    assert _assert_current_task(case).attempts == attempts + 1


def test_second_phase_checks_identity_even_for_foreign_completed_status(batch_case, monkeypatch):
    case = batch_case
    state = _load_state(case)
    monkeypatch.setattr(BatchStateStore, "load", lambda self, *_args: state)
    original_parse = orchestrator.BatchConverter._run_parse_agents

    def parse_and_publish_foreign_status(self, *args):
        result = original_parse(self, *args)
        # Another producer's terminal status between the two guards is not proof
        # that this target/policy has generated the artifact.
        state.get(case.vi).touch(status=TaskStatus.SUCCESS.value)
        return result

    monkeypatch.setattr(orchestrator.BatchConverter, "_run_parse_agents", parse_and_publish_foreign_status)
    result = _run_batch(case)

    assert result.success == 1 and len(case.generated) == 1
    assert state.can_resume(case.vi, **_context())


def test_partial_migration_does_not_upgrade_other_tasks_on_save(batch_case):
    case = batch_case
    outside = case.root.parent / "Other.vi"
    state = _load_state(case)
    older_context = {**_context(), "generator_version": hashing.GENERATOR_VERSION - 1}
    state.get(outside).touch(status=TaskStatus.SUCCESS.value, **older_context)
    BatchStateStore(case.output).save(state)

    assert _run_batch(case).failed == 0
    migrated = _load_state(case)
    assert migrated.target == "python"
    assert migrated.can_resume(case.vi, **_context())
    assert migrated.is_done(outside)
    assert migrated.get(outside).generator_version == older_context["generator_version"]
    assert migrated.get(outside).generation_target == "python"
    assert not migrated.can_resume(outside, **_context(TargetLanguage.C))


def test_explicit_topology_skip_does_not_certify_batch_generation_policy(batch_case):
    case = batch_case
    assert _run_batch(case).success == 1
    skipped = _run_batch(case, skip_path_keys={str(case.vi.resolve()).lower()})
    assert skipped.reused == 1
    assert skipped.items[0].cache["decision"] == "validated_resume"
    state = _load_state(case)
    assert state.is_done(case.vi)
    assert state.can_resume(case.vi, **_context())  # Batch verified current facts; hint alone did not certify.

    checked = _run_batch(case)
    assert checked.reused == 1
    assert checked.items[0].message == "validated component reuse"
    assert len(case.generated) == len(case.agent.calls) == 1


@pytest.mark.parametrize("change", ["source_changed", "artifact_missing"])
def test_matching_resume_rebuilds_changed_source_or_missing_artifact(batch_case, change):
    case = batch_case
    first = _run_batch(case)
    if change == "source_changed":
        case.vi.write_bytes(b"changed after the checkpoint")
    else:
        Path(first.items[0].source_file).unlink()

    resumed = _run_batch(case)

    assert resumed.success == 1
    assert resumed.items[0].cache["decision"] == "rebuilt"
    assert resumed.items[0].cache["reasons"]
    assert len(case.generated) == 2
    assert len(case.agent.calls) == (2 if change == "source_changed" else 1)
    assert Path(resumed.items[0].source_file).is_file()


def test_force_bypasses_matching_checkpoint_and_registry(batch_case):
    case = batch_case
    assert _run_batch(case).success == 1
    forced = _run_batch(case, force=True)
    assert forced.success == 1 and "resumed" not in forced.items[0].message
    assert len(case.agent.calls) == len(case.generated) == 2
    assert _assert_current_task(case).attempts == 2


def test_generation_receives_the_registry_sdk_instance(batch_case, monkeypatch):
    from lv_trans.registry import sdk_bridge

    case = batch_case
    created = []
    original = sdk_bridge.sdk_from_registry

    def recording_sdk(registry):
        sdk = original(registry)
        created.append(sdk)
        return sdk

    monkeypatch.setattr(sdk_bridge, "sdk_from_registry", recording_sdk)
    assert _run_batch(case).success == 1
    assert len(created) == 1
    assert case.generated[0][1] is created[0]


@pytest.mark.parametrize("cyclic", [False, True])
def test_current_graph_leaf_first_and_whole_scc_reuse(batch_case, cyclic):
    case = batch_case
    leaf = case.root / "Leaf.vi"
    leaf.write_bytes(b"leaf")
    unrelated = case.root / "Independent.vi"
    unrelated.write_bytes(b"independent")
    original_extract = case.agent.extract

    def linked(task):
        result = original_extract(task)
        if task.vi_path == case.vi:
            result.subvi_info += '\nCall: "{}"'.format(leaf)
        elif task.vi_path == leaf and cyclic:
            result.subvi_info += '\nCall: "{}"'.format(case.vi)
        return result

    case.agent.extract = linked
    first = orchestrator.BatchConverter(agent=case.agent, use_ai=False, resume=True, max_retries=1).convert_folder(
        case.root, TargetLanguage.PYTHON, case.output, order_paths=[case.vi, unrelated, leaf])
    assert first.failed == 0 and first.converted == 3
    if not cyclic:
        paths = [Path(item.vi_path) for item in first.items]
        assert paths.index(leaf) < paths.index(case.vi)
    records = ConversionRegistry(case.output, TargetLanguage.PYTHON)
    exports = {rec.path_key: rec.exported_dependency_fingerprint for rec in records.all_entries()}
    second = _run_batch(case)
    assert second.reused == 3 and second.converted == 0
    assert len(case.generated) == 3
    leaf.write_bytes(b"changed leaf")
    third = _run_batch(case)
    assert third.converted == 2 and third.reused == 1 and third.failed == 0
    assert {Path(item.vi_path) for item in third.items if item.producer == "generated"} == {case.vi, leaf}
    records = ConversionRegistry(case.output, TargetLanguage.PYTHON)
    for path in (case.vi, leaf):
        assert records.get_by_path(path).exported_dependency_fingerprint != exports[hashing.canonical_path_key(path)]
    assert records.get_by_path(unrelated).exported_dependency_fingerprint == exports[hashing.canonical_path_key(unrelated)]


def test_topology_hint_without_registry_never_skips_extraction(batch_case):
    case = batch_case
    result = _run_batch(case, skip_path_keys={str(case.vi).lower()})
    assert result.converted == 1 and result.reused == 0
    assert len(case.generated) == len(case.agent.calls) == 1


def test_dependency_extraction_failure_blocks_caller_reuse(batch_case):
    case = batch_case
    leaf = case.root / "Leaf.vi"
    leaf.write_bytes(b"leaf")
    original = case.agent.extract

    def linked(task):
        result = original(task)
        if task.vi_path == case.vi:
            result.subvi_info += '\nCall: "{}"'.format(leaf)
        return result

    case.agent.extract = linked
    assert _run_batch(case).converted == 2
    leaf.write_bytes(b"changed")

    def broken(task):
        if task.vi_path == leaf:
            raise RuntimeError("leaf extraction failed")
        return linked(task)

    case.agent.extract = broken
    result = _run_batch(case)
    assert result.failed == 1 and result.reused == 0
    caller = next(item for item in result.items if Path(item.vi_path) == case.vi)
    assert caller.artifact["status"] == "degraded"
    assert not _load_state(case).can_resume(case.vi, **_context())


@pytest.mark.parametrize("self_loop", [False, True])
def test_scc_preparation_failure_isolated_and_finalized(batch_case, monkeypatch, self_loop):
    case = batch_case
    peer = case.vi if self_loop else case.root / "Peer.vi"
    if not self_loop:
        peer.write_bytes(b"offline SCC peer")
    independent = case.root / "Independent.vi"
    independent.write_bytes(b"offline independent")
    caller = case.root / "Caller.vi"
    caller.write_bytes(b"offline SCC caller")
    original_extract = case.agent.extract

    def linked(task):
        extracted = original_extract(task)
        if task.vi_path == case.vi:
            extracted.subvi_info += '\nCall: "{}"'.format(peer)
        elif task.vi_path in (peer, caller):
            extracted.subvi_info += '\nCall: "{}"'.format(case.vi)
        return extracted

    case.agent.extract = linked
    original_prepare = orchestrator.BatchConverter._prepare_one
    prepared = []

    def failing_prepare(self, vi_path, *args, **kwargs):
        prepared.append(vi_path)
        if vi_path == case.vi:
            raise RuntimeError("offline SCC preparation failed")
        return original_prepare(self, vi_path, *args, **kwargs)

    monkeypatch.setattr(orchestrator.BatchConverter, "_prepare_one", failing_prepare)
    result = orchestrator.BatchConverter(
        agent=case.agent, use_ai=False, resume=True, max_retries=1,
    ).convert_folder(
        case.root, TargetLanguage.PYTHON, case.output,
        order_paths=[case.vi, independent] + ([] if self_loop else [peer]),
    )
    members = {case.vi, peer}
    items = {Path(item.vi_path): item for item in result.items}
    assert prepared.index(case.vi) < prepared.index(independent) < prepared.index(caller)
    assert result.total == len(members) + 2 == len(result.items)
    assert result.failed == len(members) and result.success == result.degraded == 1
    assert result.converted == 2
    assert result.reused == 0
    assert items[case.vi].error_kind == "RuntimeError"
    assert items[case.vi].message == "offline SCC preparation failed"
    assert items[independent].status == TaskStatus.SUCCESS.value
    assert items[caller].status == TaskStatus.DEGRADED.value
    assert items[caller].error_kind == "dependency_unavailable"
    assert items[caller].artifact["status"] == "degraded"
    assert len(case.generated) == 2  # Independent and caller only; no incomplete SCC member.
    state = _load_state(case)
    registry = ConversionRegistry(case.output, TargetLanguage.PYTHON)
    for member in members:
        assert items[member].status == TaskStatus.FAILED.value
        assert items[member].producer == "failed"
        assert not state.can_resume(member, **_context())
        assert registry.get_by_path(member) is None
    assert state.can_resume(independent, **_context())
    assert registry.get_by_path(independent) is not None
    assert not state.can_resume(caller, **_context())
    assert registry.get_by_path(caller) is None
    # Real finalization, not merely a swallowed exception.
    report = json.loads((case.output / "reports" / "batch_report.json").read_text(encoding="utf-8"))
    metrics = json.loads((case.output / "reports" / "metrics.json").read_text(encoding="utf-8"))
    assert report["failed"] == metrics["failed"] == len(members)
    assert report["success"] == metrics["success"] == 1
    assert len(report["items"]) == result.total

    monkeypatch.setattr(orchestrator.BatchConverter, "_prepare_one", original_prepare)
    recovered = _run_batch(case)
    assert recovered.failed == 0 and recovered.converted == len(members) + 1
    assert recovered.reused == 1


@pytest.fixture
def reviewed_batch_case(batch_case, monkeypatch):
    case = batch_case
    case.review_verdict = ReviewVerdict.WARN
    monkeypatch.setenv("LV_AGENT_STRICT_REVIEW", "0")
    monkeypatch.setenv("LV_AGENT_CODE_OPTIMIZER", "0")
    original_generate = orchestrator.generate_from_ir

    def generate(*args, **kwargs):
        source, header, report, lowering = original_generate(*args, **kwargs)
        report["readability"] = {"contract": {"status": "passed"}}
        return source, header, report, lowering

    def review(self, request, *, use_llm=False):
        assert use_llm is False
        return CodeReviewResult(verdict=case.review_verdict)

    monkeypatch.setattr(orchestrator, "generate_from_ir", generate)
    monkeypatch.setattr(CodeReviewAgent, "review", review)
    monkeypatch.setattr(orchestrator, "run_code_quality_gate", run_code_quality_gate)
    return case


def _run_reviewed_batch(case, mode):
    return orchestrator.BatchConverter(
        agent=case.agent,
        config=ConversionConfig(mode=mode, use_ai=False, resume=True, max_retries=1),
    ).convert_folder(case.root, TargetLanguage.PYTHON, case.output)


@pytest.mark.parametrize("mode", list(ConversionMode))
@pytest.mark.parametrize("verdict", [ReviewVerdict.WARN, ReviewVerdict.FAIL])
def test_review_degradation_survives_status_mapping_and_reuse(reviewed_batch_case, mode, verdict):
    case = reviewed_batch_case
    case.review_verdict = verdict
    first = _run_reviewed_batch(case, mode)
    assert first.degraded == first.converted == 1
    assert first.success == first.failed == 0
    item = first.items[0]
    assert item.status == TaskStatus.DEGRADED.value and item.producer == "generated"
    assert item.artifact["status"] == "succeeded"  # Review is not a proof stage.
    assert item.artifact["contract"]["status"] == "passed"
    review = item.artifact["code_review"]
    assert review["degraded"] is True and review["blocked"] is False
    assert review["review"]["verdict"] == verdict.value
    agent_report = json.loads(Path(review["report_file"]).read_text(encoding="utf-8"))
    assert agent_report["review"] == review["review"]
    assert _assert_current_task(case).artifact["code_review"] == review
    registry = ConversionRegistry(case.output, TargetLanguage.PYTHON)
    assert registry.get_by_path(case.vi).artifact["code_review"] == review
    artifact_report = json.loads(Path(item.artifact["report_file"]).read_text(encoding="utf-8"))
    assert artifact_report["artifact"]["code_review"] == review

    reused = _run_reviewed_batch(case, mode)
    assert reused.reused == 1 and reused.converted == reused.failed == reused.success == 0
    assert len(case.generated) == len(case.agent.calls) == 1
    item = reused.items[0]
    assert item.status == TaskStatus.REUSED.value and item.producer == "reused"
    assert item.artifact["status"] == "succeeded"
    assert item.artifact["code_review"] == review
    assert "review" in item.message and "degraded" in item.message
    assert _assert_current_task(case).artifact["code_review"] == review
    batch_report = json.loads((case.output / "reports" / "batch_report.json").read_text(encoding="utf-8"))
    assert batch_report["items"][0]["artifact"]["code_review"] == review


@pytest.mark.parametrize("mode", list(ConversionMode))
def test_strict_review_change_rebuilds_without_forging_proof(reviewed_batch_case, monkeypatch, mode):
    case = reviewed_batch_case
    case.review_verdict = ReviewVerdict.FAIL
    first = _run_reviewed_batch(case, mode)
    assert first.failed == 0 and first.converted == 1
    monkeypatch.setenv("LV_AGENT_STRICT_REVIEW", "1")
    strict = _run_reviewed_batch(case, mode)
    assert strict.failed == 1 and strict.reused == strict.converted == 0
    assert len(case.generated) == 2
    item = strict.items[0]
    assert item.status == TaskStatus.FAILED.value and item.producer == "failed"
    assert item.error_kind == "code_review"
    assert item.artifact["status"] == "succeeded"
    assert item.artifact["contract"]["status"] == "passed"
    assert item.artifact["code_review"]["blocked"] is True
    assert item.artifact["code_review"]["review"]["verdict"] == "fail"
    assert not _load_state(case).can_resume(case.vi, **_context())
    # No strict-policy publication; the old non-strict entry remains only a candidate.
    record = ConversionRegistry(case.output, TargetLanguage.PYTHON).get_by_path(case.vi)
    assert record.artifact["code_review"]["blocked"] is False
    retried = _run_reviewed_batch(case, mode)
    assert retried.failed == 1 and retried.reused == 0
    assert len(case.generated) == 3
