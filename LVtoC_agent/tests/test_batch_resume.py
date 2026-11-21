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


@pytest.mark.parametrize('recipe', ['batch.semantic-document', 'batch.ir', 'codegen.request', 'quality.post-codegen'])
def test_batch_polymorphic_selected_stage_restores_actual_resolution(tmp_path, monkeypatch, recipe):
    from test_w3_plan_contracts import _polymorphic_source
    from lv_trans.common.polymorphic import active_resolution
    _, instance, pseudo = _polymorphic_source(tmp_path)
    root = tmp_path / 'vis'
    root.mkdir()
    vi = root / ('PLL.vi' if recipe == 'batch.semantic-document' else 'Demo.vi')
    vi.write_bytes(b'explicit synthetic root')
    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime(), max_retries=1)
    extract = converter.agent.extract
    def poly_extract(task):
        value = extract(task)
        value.pseudo_code = pseudo + ('\n# PLL domain fixture' if recipe == 'batch.semantic-document' else '')
        return value
    monkeypatch.setattr(converter.agent, 'extract', poly_extract)
    native_recipe = converter._material_recipe
    selected = []
    def fail_selected(path, name, registry, target, inputs, callback):
        if name == recipe:
            def fail():
                selected.append(name)
                raise RuntimeError('injected polymorphic producer failure')
            callback = fail
        return native_recipe(path, name, registry, target, inputs, callback)
    monkeypatch.setattr(converter, '_material_recipe', fail_selected)
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    with converter.stage_retry_materials(vi, recipe, max_bytes=8 * 1024 * 1024, max_attempts=1) as retry:
        result = converter.convert_folder(root, TargetLanguage.PYTHON, tmp_path / 'out')
        assert result.failed == 1 and selected == [recipe]
        assert retry._payload is not None, retry.reason
        rows = [row for material in retry._source_material.resolutions for row in material.rows.values()]
        assert rows and all(row['result'] == str(instance) for row in rows)
        before = converter._application.context.ledger.observation()['stage_attempt']
        candidate = retry.retry('poly-stage')
        assert not candidate['effects']['applied']
        assert converter._application.context.ledger.observation()['stage_attempt'] == before + 1
        assert len(converter.agent.calls) == 1
        assert not retry._registry.qualified_keys
        assert active_resolution() is None


@pytest.mark.parametrize('recipe', ['batch.semantic-document', 'batch.ir', 'codegen.request', 'quality.post-codegen'])
@pytest.mark.parametrize('source_profile', [False, True])
def test_batch_selected_stage_recovers_without_extract_or_publication(tmp_path, monkeypatch, recipe, source_profile):
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    root = tmp_path / 'vis'
    root.mkdir()
    vi = root / ('PLL.vi' if recipe == 'batch.semantic-document' else 'Demo.vi')
    vi.write_bytes(b'synthetic source')
    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime(), max_retries=1)
    if recipe == 'batch.semantic-document':
        extract = converter.agent.extract
        def domain_extract(task, extract=extract):
            value = extract(task)
            value.pseudo_code += '\n# PLL domain fixture\n'
            return value
        monkeypatch.setattr(converter.agent, 'extract', domain_extract)
    app = converter._application
    if source_profile:
        from test_ir_dataflow import _source_ledger_text
        from lv_trans.ir.source_ledger import SourceTextProfile
        app.source_text_profile = SourceTextProfile()
        extract = converter.agent.extract
        def profile_extract(task):
            value = extract(task)
            value.pseudo_code = _source_ledger_text()
            if recipe == 'batch.semantic-document':
                value.pseudo_code += '\n# PLL domain fixture\n'
            value.subvi_info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(vi) + '", x)[0]\n' + chr(96) * 3
            return value
        monkeypatch.setattr(converter.agent, 'extract', profile_extract)
    native_recipe = converter._material_recipe
    selected = []
    def fail_selected(path, name, registry, target, inputs, callback):
        if name == recipe:
            def fail():
                selected.append(name)
                raise RuntimeError('injected producer failure')
            return native_recipe(path, name, registry, target, inputs, fail)
        return native_recipe(path, name, registry, target, inputs, callback)
    monkeypatch.setattr(converter, '_material_recipe', fail_selected)
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    with converter.stage_retry_materials(vi, recipe, max_bytes=8 * 1024 * 1024, max_attempts=1) as retry:
        result = converter.convert_folder(root, TargetLanguage.PYTHON, tmp_path / 'out')
        assert result.failed == 1 and selected == [recipe]
        assert retry.reason == 'captured_failed_frontend'
        sdk_before = retry._post_failure
        before = app.context.ledger.observation()['stage_attempt']
        candidate = retry.retry('selected-stage')
        if source_profile and recipe == 'batch.ir':
            from lv_trans.ir.source_ledger import validate_module
            validate_module(candidate['value'], required=True)
        if source_profile and recipe == 'codegen.request':
            assert candidate['value'][2]['source_operation_ledger']['qualification'] == 'text-completeness-only'
        assert candidate['effects']['applied'] is False
        assert app.context.ledger.observation()['stage_attempt'] == before + 1
        assert len(converter.agent.calls) == 1
        assert not retry._registry.all_entries() and not retry._registry.qualified_keys
        candidate['effects']['applied'] = True
        assert retry.retry('selected-stage')['effects']['applied'] is False
        assert retry._post_failure == sdk_before
        with pytest.raises(FrontendRetryError, match='batch_component_publication_required'):
            retry.commit_sdk_effects('selected-stage')
    with pytest.raises(FrontendRetryError, match='retry_session_closed'):
        retry.retry('selected-stage')


@pytest.mark.parametrize('change', ['source', 'missing', 'version', 'request', 'sdk', 'cancel',
                                   'policy', 'producer', 'alias', 'component', 'qualification',
                                   'limit', 'result_limit', 'repeat_source', 'late_cancel', 'late_source',
                                   'exception'])
def test_batch_stage_material_rejects_changed_inputs_and_releases_attempt(tmp_path, monkeypatch, change):
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application.context import AdmissionRejected
    root = tmp_path / 'vis'
    root.mkdir()
    vi = root / 'Demo.vi'
    vi.write_bytes(b'synthetic source')
    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime(), max_retries=1)
    native_recipe = converter._material_recipe
    def fail_selected(path, name, registry, target, inputs, callback):
        def fail():
            raise RuntimeError('injected producer failure')
        return native_recipe(path, name, registry, target, inputs,
                             fail if name == 'codegen.request' else callback)
    monkeypatch.setattr(converter, '_material_recipe', fail_selected)
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    app = converter._application
    with converter.stage_retry_materials(vi, 'codegen.request', max_bytes=1 if change == 'limit' else 8 * 1024 * 1024,
                                        max_attempts=1) as retry:
        assert converter.convert_folder(root, TargetLanguage.PYTHON, tmp_path / 'out').failed == 1
        if change == 'repeat_source': retry.retry('retry')
        count = len(app.stage_attempts)
        if change in ('source', 'repeat_source'): vi.write_bytes(b'changed source')
        elif change == 'missing': vi.unlink()
        elif change == 'version': monkeypatch.setattr(hashing, 'IR_VERSION', hashing.IR_VERSION + 1)
        elif change == 'request': app.last_request = None
        elif change == 'sdk': converter._current_sdk.enums['changed'] = {}
        elif change == 'cancel': app.context.cancel()
        elif change == 'policy': converter.force = not converter.force
        elif change == 'component': converter._component_context['new'] = {'dep_hashes': {}}
        elif change == 'qualification': retry._registry.qualified_keys.add('changed')
        elif change == 'result_limit': retry.max_bytes = len(retry._payload) + len(retry._post_failure) + 32
        elif change == 'alias':
            monkeypatch.setattr(orchestrator, 'generate_from_ir', lambda *a, **k: pytest.fail('must not execute'))
        elif change == 'producer':
            monkeypatch.setattr('lv_trans.codegen.generate_from_ir', lambda *a, **k: pytest.fail('must not execute'))
        elif change in ('late_cancel', 'late_source', 'exception'):
            produce = retry._produce
            def cancel_after(material, application):
                if change == 'exception': raise RuntimeError('injected retry failure')
                value = produce(material, application)
                if change == 'late_cancel': app.context.cancel()
                else: vi.write_bytes(b'changed within producer')
                return value
            monkeypatch.setattr(retry, '_produce', cancel_after)
        with pytest.raises((FrontendRetryError, AdmissionRejected, OSError, RuntimeError)):
            retry.retry('retry')
        admitted = change in ('late_cancel', 'late_source', 'exception', 'result_limit')
        assert len(app.stage_attempts) == count + int(admitted)
        if admitted:
            assert retry._result is None and app.stage_attempts[-1].ledger_finish_succeeded
            with pytest.raises((FrontendRetryError, AdmissionRejected, OSError)):
                retry.retry('retry')
            assert len(app.stage_attempts) == count + 1
        assert not retry._registry.all_entries() and len(converter.agent.calls) == 1


def test_batch_stage_capture_does_not_change_success_or_default_stage_counts(tmp_path, monkeypatch):
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    root = tmp_path / 'vis'
    root.mkdir()
    vi = root / 'Demo.vi'
    vi.write_bytes(b'synthetic source')
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    results = []
    for enabled in (False, True):
        converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime(), max_retries=1)
        from contextlib import nullcontext
        session = (converter.stage_retry_materials(vi, 'codegen.request', max_bytes=8 * 1024 * 1024, max_attempts=1)
                   if enabled else nullcontext())
        with session as retry:
            result = converter.convert_folder(root, TargetLanguage.PYTHON, tmp_path / str(enabled))
            results.append((result.items[0].status, Path(result.items[0].source_file).read_bytes(),
                            [item.stage for item in converter._application.stage_attempts]))
            if enabled:
                assert retry.reason == 'original_frontend_succeeded'
                with pytest.raises(FrontendRetryError): retry.retry('not-failed')
    assert results[0] == results[1]


def test_stage_retries_share_task_account_without_changing_total_attempt_semantics(monkeypatch):
    runtime = resolve_ai_runtime(AiClient(AiConfig()), use_ai=False)
    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=runtime, max_retries=3)
    monkeypatch.setattr('lv_trans.batch.retry.time.sleep', lambda delay: None)
    attempted = []
    def stage():
        attempted.append(True)
        if len(attempted) < 3: raise TimeoutError('timeout')
        return 'completed'
    assert converter._stage_retry('extract', stage, max_attempts=3) == 'completed'
    assert len(attempted) == 3
    assert converter._application.context.ledger.observation()['stage_attempt'] == 3
    assert [stage.status for stage in converter._application.stage_results] == ['failed', 'failed', 'success']


def test_batch_c_request_remains_c_only_and_legacy_result_identity_is_preserved(tmp_path, monkeypatch):
    converter = orchestrator.BatchConverter(agent=FakeAgent(),
        ai_runtime=resolve_ai_runtime(AiClient(AiConfig()), use_ai=False))
    expected = orchestrator.BatchResult(str(tmp_path), 'c')
    calls = []
    monkeypatch.setattr(converter, '_convert_folder_legacy',
        lambda folder, target, output, **kwargs: calls.append(target) or expected)
    assert converter.convert_folder(tmp_path, TargetLanguage.C, tmp_path) is expected
    assert calls == [TargetLanguage.C]
    assert converter._application.last_request.targets == (TargetLanguage.C,)


def _offline_ai_runtime():
    return resolve_ai_runtime(
        AiClient(config=AiConfig(enabled=False, api_key="")), use_ai=False,
    )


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
        ai_runtime=_offline_ai_runtime(),
    ).convert_folder(case.root, target, case.output, skip_path_keys=skip_path_keys)


def test_batch_consumes_same_quality_policy_as_identity(batch_case, monkeypatch):
    identity = orchestrator.ai_policy_identity
    generate = orchestrator.generate_from_ir
    def declared_fixture(*args, **kwargs):
        source, header, report, lowering = generate(*args, **kwargs)
        report['readability'] = {'contract': {'status': 'passed'}}
        return source, header, report, lowering
    observed = []
    def capture(runtime, **kwargs):
        result = identity(runtime, **kwargs)
        observed.append(result)
        monkeypatch.setenv('LV_AGENT_MAX_PATCH_LINES', 'invalid-after-identity')
        return result
    gates = []
    def gate(**kwargs):
        gates.append(kwargs['config'])
        return run_code_quality_gate(**kwargs)
    monkeypatch.setenv('LV_AGENT_MAX_PATCH_LINES', '31')
    monkeypatch.setattr(orchestrator, 'generate_from_ir', declared_fixture)
    monkeypatch.setattr(orchestrator, 'ai_policy_identity', capture)
    monkeypatch.setattr(orchestrator, 'run_code_quality_gate', gate)
    result = _run_batch(batch_case)
    assert result.failed == 0 and len(observed) == len(gates) == 1
    assert observed[0]['quality_gate']['max_changed_lines'] == gates[0].max_changed_lines == 31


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
    result = orchestrator.BatchConverter(agent=case.agent, use_ai=False, max_retries=1, ai_runtime=_offline_ai_runtime()).convert_folder(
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
    converter = orchestrator.BatchConverter(agent=batch_case.agent, use_ai=False, max_retries=1, ai_runtime=_offline_ai_runtime())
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
    decisions = [row for row in checks if row.get("allow_requalify", True)]
    assert len(decisions) == 1 and decisions[0]["source_identity"]
    # SDK access and the commit barrier independently recheck the same generation.
    assert len(checks) > 1
    assert all(row["source_identity"] == decisions[0]["source_identity"] for row in checks)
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


def test_generation_receives_isolated_registry_sdk_component(batch_case, monkeypatch):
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
    assert len(created) == 2  # Initial registry candidate and final bound projection.
    # Component preparation/generation now owns a detached SDK. The registry
    # base is updated only after all component members pass final admission.
    assert case.generated[0][1] is not created[0]
    key = str(case.vi.resolve()).lower()
    assert key not in case.generated[0][1].converted_python
    assert created[0].converted_python[key] == Path(
        created[0].converted_functions[key]['source_file']).read_text(encoding='utf-8')


def test_reused_component_commits_preparation_effects_without_registry_write(batch_case, monkeypatch):
    case = batch_case
    assert _run_batch(case).success == 1
    original = orchestrator.BatchConverter._prepare_one
    def prepare(self, *args, **kwargs):
        facts = original(self, *args, **kwargs)
        self._current_sdk.enums['prepared-on-reuse'] = {'value': 1}
        return facts
    monkeypatch.setattr(orchestrator.BatchConverter, '_prepare_one', prepare)
    converter = orchestrator.BatchConverter(agent=case.agent, use_ai=False, resume=True,
                                           max_retries=1, ai_runtime=_offline_ai_runtime())
    registry_path = ConversionRegistry(case.output, TargetLanguage.PYTHON)._path
    before = registry_path.read_bytes()
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert result.reused == 1 and result.converted == result.failed == 0
    assert converter._committed_sdk.enums['prepared-on-reuse'] == {'value': 1}
    assert registry_path.read_bytes() == before and len(case.generated) == 1


def test_downstream_generation_consumes_reviewed_component_sdk(batch_case, monkeypatch):
    case = batch_case
    leaf = case.root / 'Leaf.vi'
    leaf.write_bytes(b'offline leaf')
    extract = case.agent.extract
    def linked(task):
        result = extract(task)
        if task.vi_path == case.vi:
            result.subvi_info += '\nCall: "{}"'.format(leaf)
        return result
    case.agent.extract = linked
    generate = orchestrator.generate_from_ir
    consumed = []
    def inspect_sdk(module, subvis, target, **kwargs):
        if Path(module.vi_path) == case.vi:
            sdk = kwargs['sdk']
            key = str(leaf.resolve()).lower()
            metadata = sdk.get_converted_function(str(leaf))
            actual = Path(metadata['source_file']).read_text(encoding='utf-8')
            assert sdk.converted_python[key] == actual
            consumed.append(actual)
        return generate(module, subvis, target, **kwargs)
    monkeypatch.setattr(orchestrator, 'generate_from_ir', inspect_sdk)
    assert _run_batch(case).converted == 2
    case.vi.write_bytes(b'changed caller, unchanged leaf')
    second = _run_batch(case)
    assert second.reused == second.converted == 1 and second.failed == 0
    assert len(consumed) == 2 and consumed[0] == consumed[1]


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
    first = orchestrator.BatchConverter(agent=case.agent, use_ai=False, resume=True, max_retries=1, ai_runtime=_offline_ai_runtime()).convert_folder(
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
        ai_runtime=_offline_ai_runtime(),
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
        ai_runtime=_offline_ai_runtime(),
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


def test_empty_batch_golden_is_failure_without_behavior_proof(batch_case, monkeypatch):
    case = batch_case
    monkeypatch.setattr(orchestrator, "noop_code_runner", lambda *args: pytest.fail("empty golden executed"))
    converter = orchestrator.BatchConverter(
        agent=case.agent, use_ai=False, resume=False, run_golden=True, max_retries=1,
        ai_runtime=_offline_ai_runtime(),
    )
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert result.partial_success == 1 and result.success == result.failed == 0
    assert result.items[0].golden_passed is False
    assert result.items[0].status == TaskStatus.PARTIAL_SUCCESS.value
    assert "no output or state assertions" in result.items[0].message
    assert converter.metrics.metrics.golden_fail == 1
    assert converter.metrics.metrics.golden_pass == 0
    assert result.items[0].artifact["behavior"] == "not_verified"


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('state,expected', [
    ('succeeded', 'success'), ('failed', 'failed'),
    ('not_verified', 'degraded'), ('degraded', 'degraded'),
])
def test_batch_explicit_adapter_preserves_public_json_and_target(tmp_path, monkeypatch, target, state, expected):
    from lv_trans.composition import conversion

    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime())
    artifact = {'target': target, 'status': state, 'source_file': 'one.' + ('py' if target == 'python' else 'c'),
                'syntax': 'passed' if target == 'python' else 'not_run',
                'compile': 'not_run', 'runtime': 'not_run', 'behavior': 'not_verified'}
    if target == 'c':
        artifact['header_file'] = 'one.h'
    item = orchestrator.BatchItemResult('one.vi', 'success', source_file=artifact['source_file'],
                                       header_file=artifact.get('header_file', ''), artifact=artifact)
    result = orchestrator.BatchResult('owned/叶', target, total=1, success=1, items=[item],
                                      parallelism={'workers': 1}, failure_reasons={'legacy': 1})
    before = json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True)
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(converter, '_convert_folder_legacy',
                        lambda *a, **k: calls.append((a, k)) or result)
    assert converter.convert_folder(tmp_path, TargetLanguage(target), tmp_path / 'out') is result
    assert len(calls) == 1 and calls[0][0][1] is TargetLanguage(target)
    assert json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True) == before
    payload = result.to_dict()
    assert payload['items'][0] is item.__dict__
    assert payload['parallelism'] is result.parallelism and payload['failure_reasons'] is result.failure_reasons
    assert list(payload) == ['root', 'target', 'total', 'success', 'degraded', 'partial_success',
                             'reused', 'failed', 'skipped', 'converted', 'dialogs_dismissed',
                             'parse_failed', 'parallelism', 'agent_report_file', 'failure_reasons', 'items']
    outcome = converter._application.last_outcome
    assert len(outcome.targets) == 1 and outcome.targets[0].target is TargetLanguage(target)
    assert outcome.targets[0].status == expected
    assert {check.kind: check.state for check in outcome.targets[0].checks} == {
        'syntax': artifact['syntax'], 'execute': 'not_run', 'compile': 'not_run', 'equivalence': 'not_run'}
    assert all(ref.target is TargetLanguage(target) and ref.role == 'candidate' for ref in outcome.candidates)
    assert not outcome.diagnostics and 'published' not in outcome.to_dict()


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['request_target', 'artifact_target', 'null_target', 'unknown_target',
                                    'malformed', 'wrong_type', 'missing'])
def test_batch_explicit_adapter_rejects_unknown_observations_once(tmp_path, monkeypatch, target, damage):
    from lv_trans.composition import conversion

    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime())
    artifact = {'target': target, 'status': 'succeeded', 'source_file': 'legacy.source'}
    result = orchestrator.BatchResult('owned', target, total=1,
        items=[orchestrator.BatchItemResult('one.vi', 'success', artifact=artifact)])
    if damage == 'request_target':
        result.target = 'c' if target == 'python' else 'python'
    elif damage == 'artifact_target':
        artifact['target'] = 'c' if target == 'python' else 'python'
    elif damage in ('null_target', 'unknown_target'):
        artifact['target'] = None if damage == 'null_target' else 'unknown'
    elif damage == 'malformed':
        result.items[0].artifact = 'invalid'
    elif damage == 'wrong_type':
        result = SimpleNamespace(target=target, items=[], failed=0, degraded=0, partial_success=0, skipped=0)
    else:
        result.items = []
        result.total = 0
    calls = []
    before = dict(result.__dict__)
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(converter, '_convert_folder_legacy', lambda *a, **k: calls.append(True) or result)
    assert converter.convert_folder(tmp_path, TargetLanguage(target), tmp_path / 'out') is result
    assert calls == [True] and result.__dict__ == before
    outcome = converter._application.last_outcome
    assert [item.target.value for item in outcome.targets] == [target]
    assert outcome.targets[0].status == 'not_implemented' and not outcome.candidates
    assert [d.code for d in outcome.diagnostics] == ([] if damage == 'missing' else ['unsupported_internal_projection'])


@pytest.mark.parametrize('target', ['python', 'c'])
def test_batch_explicit_adapter_real_offline_orchestrator(batch_case, monkeypatch, target):
    from lv_trans.composition import conversion
    from lv_trans.output_layout import report_path

    case = batch_case
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    converter = orchestrator.BatchConverter(agent=case.agent, ai_runtime=_offline_ai_runtime(), max_retries=1)
    result = converter.convert_folder(case.root, TargetLanguage(target), case.output)
    assert result.total == 1 and len(case.agent.calls) == len(case.generated) == 1
    assert case.generated[0][0] is TargetLanguage(target)
    assert Path(result.items[0].source_file).suffix == ('.c' if target == 'c' else '.py')
    assert json.loads(report_path(case.output, 'batch_report.json').read_text('utf-8')) == result.to_dict()
    outcome = converter._application.last_outcome
    assert [item.target.value for item in outcome.targets] == [target] and not outcome.diagnostics
    assert all(check.state == 'not_run' for check in outcome.targets[0].checks
               if check.kind in ('execute', 'compile', 'equivalence'))
    assert all(ref.target is TargetLanguage(target) and ref.role == 'candidate' for ref in outcome.candidates)
    if target == 'c':
        assert Path(result.items[0].header_file).is_file()
        assert outcome.targets[0].status != 'success'


def _observe_batch_dependency_plan(monkeypatch):
    from lv_trans.graph import plan as plan_module

    observed = SimpleNamespace(plans=[], groups=[], preparations=[], partitions=[])
    factory = orchestrator.plan_and_classify_dependency_graph
    partition = plan_module.find_scc_partition
    prepare = orchestrator.BatchConverter._prepare_one

    def recorded_partition(*args):
        value = partition(*args)
        observed.partitions.append(value)
        return value

    def recorded_factory(*args, **kwargs):
        value, groups = factory(*args, **kwargs)
        observed.plans.append(value)
        observed.groups.append([(g.group_id, tuple(g.vi_paths), g.strategy.value) for g in groups])
        return value, groups

    def recorded_prepare(self, path, *args, **kwargs):
        observed.preparations.append(path)
        return prepare(self, path, *args, **kwargs)

    def old_layers_forbidden(*args, **kwargs):
        raise AssertionError('Batch still consumed the legacy layer builder')

    monkeypatch.setattr(plan_module, 'find_scc_partition', recorded_partition)
    monkeypatch.setattr(orchestrator, 'plan_and_classify_dependency_graph', recorded_factory)
    monkeypatch.setattr(orchestrator, 'topological_layers', old_layers_forbidden)
    monkeypatch.setattr(orchestrator.BatchConverter, '_prepare_one', recorded_prepare)
    return observed


@pytest.mark.parametrize('target', [TargetLanguage.PYTHON, TargetLanguage.C])
def test_batch_plan_consumer_shared_leaf_preference_targets_resume_and_force(batch_case, monkeypatch, target):
    case = batch_case
    paths = {'Demo': case.vi}
    for name in ('Left', 'Right', 'Leaf', 'Other'):
        paths[name] = case.root / (name + '.vi')
        paths[name].write_bytes(('owned ' + name).encode())
    edges = {'Demo': ('Left', 'Right'), 'Left': ('Leaf',),
             'Right': ('Leaf',), 'Other': ('Leaf',), 'Leaf': ()}
    original = case.agent.extract

    def linked(task):
        value = original(task)
        value.subvi_info += ''.join('\nCall: "{}"'.format(paths[name])
                                   for name in edges[task.vi_path.stem])
        return value

    case.agent.extract = linked
    observed = _observe_batch_dependency_plan(monkeypatch)
    converter = orchestrator.BatchConverter(agent=case.agent, use_ai=False, resume=True,
        max_retries=1, ai_runtime=_offline_ai_runtime())
    result = converter.convert_folder(case.root, target, case.output,
        order_paths=[paths[name] for name in ('Demo', 'Other', 'Right', 'Left', 'Leaf')])
    assert [path.name for path in observed.preparations] == [
        'Leaf.vi', 'Other.vi', 'Right.vi', 'Left.vi', 'Demo.vi']
    assert [Path(item.vi_path).name for item in result.items] == [
        'Leaf.vi', 'Other.vi', 'Right.vi', 'Left.vi', 'Demo.vi']
    assert len(case.generated) == len(case.agent.calls) == result.converted == 5
    assert result.failed == 0
    assert (result.success, result.degraded) == ((5, 0) if target is TargetLanguage.PYTHON else (0, 5))
    assert len(observed.partitions) == len(observed.plans) == 1
    assert [row[0] for row in observed.groups[0]] == [
        'scc_0_Leaf', 'scc_1_Left', 'scc_2_Right', 'scc_3_Demo', 'scc_4_Other']
    value = observed.plans[0]
    assert [[Path(node.locator).name for node in layer] for layer in value.layers] == [
        ['leaf.vi'], ['left.vi', 'other.vi', 'right.vi'], ['demo.vi']]
    assert len(value.nodes) == len(value.roots) == 5 and not value.frontier
    assert not value.callsite_complete and value.origin == 'legacy_dependency'
    assert converter._application.last_request.targets == (target,)
    assert all(check.state == 'not_run' for item in converter._application.last_outcome.targets
               for check in item.checks if check.kind in ('execute', 'compile', 'equivalence'))
    payload = result.to_dict()
    assert payload['items'][0] is result.items[0].__dict__
    assert payload['parallelism'] is result.parallelism
    if target is TargetLanguage.PYTHON:
        fingerprints = {item.path_key: item.exported_dependency_fingerprint for item in
                        ConversionRegistry(case.output, target).all_entries()}
        reused = _run_batch(case, target)
        assert reused.reused == 5 and reused.converted == 0
        assert len(case.generated) == len(case.agent.calls) == 5
        assert {item.path_key: item.exported_dependency_fingerprint for item in
                ConversionRegistry(case.output, target).all_entries()} == fingerprints
        forced = _run_batch(case, target, force=True)
        assert forced.converted == 5 and forced.reused == forced.failed == 0
        assert len(case.generated) == len(case.agent.calls) == 10
        assert len(observed.partitions) == len(observed.plans) == 3
        assert len({item.plan_hash for item in observed.plans}) == 1


def test_batch_plan_consumer_more_than_ten_components_keeps_explicit_preference(batch_case, monkeypatch):
    case = batch_case
    paths = []
    for number in range(1, 13):
        path = case.root / ('Unit{:02d}.vi'.format(number))
        path.write_bytes(b'owned isolated input')
        paths.append(path)
    observed = _observe_batch_dependency_plan(monkeypatch)
    converter = orchestrator.BatchConverter(agent=case.agent, use_ai=False,
        max_retries=1, ai_runtime=_offline_ai_runtime())
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output,
        order_paths=list(reversed(paths)))
    assert observed.preparations == list(reversed(paths)) + [case.vi]
    assert [Path(item.vi_path) for item in result.items] == observed.preparations
    assert result.converted == result.success == 13 and result.failed == 0
    assert len(observed.partitions) == 1
    assert len(observed.plans[0].components) == 13
    assert len(observed.plans[0].layers) == 1
    assert {row[0] for row in observed.groups[0]} >= {'scc_2_Unit02', 'scc_10_Unit10'}


@pytest.mark.parametrize('self_loop', [False, True])
def test_batch_plan_consumer_keeps_self_loop_and_mutual_group_strategy(batch_case, monkeypatch, self_loop):
    case = batch_case
    peer = case.vi if self_loop else case.root / 'Peer.vi'
    if not self_loop:
        peer.write_bytes(b'owned peer')
    independent = case.root / 'Independent.vi'
    independent.write_bytes(b'owned independent')
    caller = case.root / 'Caller.vi'
    caller.write_bytes(b'owned caller')
    original = case.agent.extract

    def linked(task):
        value = original(task)
        if task.vi_path == case.vi:
            value.subvi_info += '\nCall: "{}"'.format(peer)
        elif task.vi_path in (peer, caller):
            value.subvi_info += '\nCall: "{}"'.format(case.vi)
        return value

    case.agent.extract = linked
    observed = _observe_batch_dependency_plan(monkeypatch)
    converter = orchestrator.BatchConverter(agent=case.agent, use_ai=False,
        max_retries=1, ai_runtime=_offline_ai_runtime())
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output,
        order_paths=[case.vi, independent, caller, peer])
    members = [case.vi] if self_loop else [case.vi, peer]
    # The repeated Demo preference deliberately keeps the old last-write-wins rule.
    expected_order = ([independent, case.vi, caller] if self_loop
                      else members + [independent, caller])
    assert observed.preparations == expected_order
    assert result.failed == 0 and result.converted == len(members) + 2
    assert len(observed.partitions) == 1
    group = observed.groups[0][0]
    assert group[0] == ('scc_0_Demo' if self_loop else 'scc_0_Peer')
    assert group[1] == tuple(members)
    assert group[2] == ('none' if self_loop else 'forward_decl')
    cyclic = [part for part in observed.plans[0].components if part.cyclic]
    assert len(cyclic) == 1 and len(cyclic[0].members) == len(members)
    registry = ConversionRegistry(case.output, TargetLanguage.PYTHON)
    assert all(registry.get_by_path(path) is not None for path in members)


@pytest.mark.parametrize('damage,reason', [
    ('missing_material', 'extraction_unavailable'),
    ('unknown', 'unresolved_dependency'),
    ('outside', 'out_of_index_dependency'),
])
def test_batch_plan_consumer_retains_missing_facts_and_failure_propagation(batch_case, monkeypatch, damage, reason):
    case = batch_case
    leaf = case.root / 'Leaf.vi'
    if damage == 'missing_material':
        leaf.write_bytes(b'owned failed extraction')
        reference = str(leaf)
    elif damage == 'outside':
        leaf = case.root.parent / 'External.vi'
        leaf.write_bytes(b'owned outside project')
        reference = str(leaf)
    else:
        reference = 'Unknown.vi'
    original = case.agent.extract

    def linked(task):
        if damage == 'missing_material' and task.vi_path == leaf:
            case.agent.calls.append(task)
            raise RuntimeError('owned extraction failure')
        value = original(task)
        if task.vi_path == case.vi:
            value.subvi_info += '\nCall: "{}"'.format(reference)
        return value

    case.agent.extract = linked
    observed = _observe_batch_dependency_plan(monkeypatch)
    result = _run_batch(case)
    assert len(observed.partitions) == len(observed.plans) == 1
    value = observed.plans[0]
    assert not value.is_closed and {issue.reason for issue in value.frontier} == {reason}
    assert len(value.nodes) == len(value.roots) == (2 if damage == 'missing_material' else 1)
    assert {node.locator for node in value.nodes} == {
        str(case.vi).lower(), *([str(leaf).lower()] if damage == 'missing_material' else [])}
    caller = next(item for item in result.items if Path(item.vi_path) == case.vi)
    assert caller.error_kind == 'dependency_unavailable'
    assert caller.artifact['status'] == 'degraded' and result.reused == 0
    assert result.failed == int(damage == 'missing_material')
    assert ConversionRegistry(case.output, TargetLanguage.PYTHON).get_by_path(case.vi) is None
    assert not _load_state(case).can_resume(case.vi, **_context())


def test_batch_plan_consumer_same_stem_collision_stays_failed_before_extraction(batch_case, monkeypatch):
    case = batch_case
    duplicates = []
    for folder in ('left', 'right'):
        path = case.root / folder / 'Same.vi'
        path.parent.mkdir()
        path.write_bytes(b'owned distinct locator')
        duplicates.append(path)
    observed = _observe_batch_dependency_plan(monkeypatch)
    result = _run_batch(case)
    assert result.total == len(result.items) == 3 and result.failed == 2
    assert result.converted == len(case.generated) == len(case.agent.calls) == 1
    assert len(observed.partitions) == 1 and len(observed.plans[0].nodes) == 3
    assert {issue.node.locator for issue in observed.plans[0].frontier} == {
        str(path).lower() for path in duplicates}
    for item in result.items:
        if Path(item.vi_path) in duplicates:
            assert item.error_kind == 'artifact_path_collision' and not item.source_file
    registry = ConversionRegistry(case.output, TargetLanguage.PYTHON)
    assert all(registry.get_by_path(path) is None for path in duplicates)


def test_batch_plan_consumer_cancellation_does_not_bypass_stage_admission(batch_case, monkeypatch):
    case = batch_case
    observed = _observe_batch_dependency_plan(monkeypatch)
    converter = orchestrator.BatchConverter(agent=case.agent, use_ai=False,
        max_retries=1, ai_runtime=_offline_ai_runtime())
    factory = orchestrator.plan_and_classify_dependency_graph

    def cancel_after_plan(*args, **kwargs):
        value = factory(*args, **kwargs)
        converter._application.context.cancel()
        return value

    monkeypatch.setattr(orchestrator, 'plan_and_classify_dependency_graph', cancel_after_plan)
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert len(observed.partitions) == len(case.agent.calls) == 1
    assert result.failed == 1 and result.converted == 0 and not case.generated
    assert converter._application.context.scope.event.is_set()
    assert all(item.status == 'cancelled' for item in converter._application.last_outcome.targets)
    assert any(item.code == 'task_cancelled' for item in converter._application.last_outcome.diagnostics)
    assert ConversionRegistry(case.output, TargetLanguage.PYTHON).get_by_path(case.vi) is None
    from lv_trans.application.context import AdmissionRejected
    ledger = converter._application.context.ledger
    # Batch borrows its request ledger; cancelling a scope does not seal the owner.
    assert not ledger._terminal and ledger.observation()['resource'] == 0
    assert not any(ledger._reserved.values())
    assert all(entry[4] not in ('reserved', 'begun') for entry in ledger._reservations.values())
    attempted = []
    with pytest.raises(AdmissionRejected, match='Task scope cancelled'):
        converter._application.attempt('codegen', lambda: attempted.append(True))
    assert not attempted


@pytest.mark.parametrize("target", ["python", "c"])
def test_batch_real_quality_gate_uses_shared_stage_executor(batch_case, monkeypatch, target):
    from lv_trans.pipeline.code_quality_gate import run_code_quality_gate as real_gate

    case = batch_case
    monkeypatch.setattr(orchestrator, "run_code_quality_gate", real_gate)
    converter = orchestrator.BatchConverter(agent=case.agent, ai_runtime=_offline_ai_runtime(), max_retries=1)
    result = converter.convert_folder(case.root, TargetLanguage(target), case.output)
    assert len(case.generated) == len(result.items) == 1
    reviews = [row for row in converter._application.last_stage_attempts if row.stage == "review"]
    review, = reviews
    assert review.callback_exited and review.ledger_finish_succeeded
    assert review.identity is None and review.identity_status == "not_requested"
    facts = result.items[0].artifact["code_review"]
    assert review.status == ("failed" if facts["blocked"] else "degraded" if facts["degraded"] else "success")
    assert converter._application.context.ledger.observation()["stage_attempt"] == len(converter._application.last_stage_attempts)
    assert converter._application.context.ledger._reserved["stage_attempt"] == 0
    assert len(list((case.output / "reports" / "agents").glob("*.code_quality.json"))) == 1
    assert result.items[0].producer != "reused"
    if target == "c":
        assert result.items[0].artifact["compile"] == "not_run"
        assert result.items[0].artifact["behavior"] != "passed"


@pytest.mark.parametrize("target", ["python", "c"])
def test_batch_quality_gate_late_cancel_stops_source_writes_without_retry(batch_case, monkeypatch, target):
    from lv_trans.pipeline import code_quality_gate as gate

    case = batch_case
    converter = orchestrator.BatchConverter(agent=case.agent, ai_runtime=_offline_ai_runtime(), max_retries=3)
    original = gate._run_code_quality_gate
    calls, writes = [], []
    def cancel_after_gate(**kwargs):
        calls.append("gate")
        value = original(**kwargs)
        converter._application.context.cancel()
        return value
    monkeypatch.setattr(gate, "_run_code_quality_gate", cancel_after_gate)
    monkeypatch.setattr(orchestrator, "run_code_quality_gate", gate.run_code_quality_gate)
    monkeypatch.setattr(converter, "_write_sources", lambda *args: writes.append(args))
    result = converter.convert_folder(case.root, TargetLanguage(target), case.output)
    assert calls == ["gate"] and writes == [] and len(case.generated) == 1
    assert result.failed == 1 and result.items[0].producer == "failed"
    review, = [row for row in converter._application.last_stage_attempts if row.stage == "review"]
    assert review.status == "cancelled" and review.callback_exited and review.ledger_finish_succeeded
    assert converter._application.context.ledger._reserved["stage_attempt"] == 0
    assert len(list((case.output / "reports" / "agents").glob("*.code_quality.json"))) == 1


@pytest.mark.parametrize("target", ["python", "c"])
def test_batch_quality_stage_budget_rejects_before_gate_and_source_write(batch_case, monkeypatch, target):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import BudgetPolicy
    from lv_trans.pipeline import code_quality_gate as gate

    case = batch_case
    converter = orchestrator.BatchConverter(agent=case.agent, ai_runtime=_offline_ai_runtime(), max_retries=1)
    context = ExecutionContext(TaskLedger("quality-budget", policy=BudgetPolicy(stage_attempt=2)))
    converter._application.bind_context(context)
    calls, writes = [], []
    monkeypatch.setattr(orchestrator, "run_code_quality_gate", gate.run_code_quality_gate)
    monkeypatch.setattr(gate, "CodeReviewAgent", lambda *args: calls.append("reviewer"))
    monkeypatch.setattr(converter, "_write_sources", lambda *args: writes.append(args))
    result = converter.convert_folder(case.root, TargetLanguage(target), case.output)
    assert result.failed == 1 and len(case.generated) == 1
    assert calls == writes == [] and not list((case.output / "reports" / "agents").glob("*.code_quality.json"))
    review, = [row for row in converter._application.last_stage_attempts if row.stage == "review"]
    assert review.status == "rejected" and not review.callback_exited and not review.ledger_finish_succeeded
    assert context.ledger.observation()["stage_attempt"] == 2
    assert context.ledger._reserved["stage_attempt"] == 0
    assert [row.stage for row in converter._application.last_stage_attempts] == ["extract", "codegen", "review"]


@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_batch_shared_executor_dispatches_whole_scc_before_caller(batch_case, monkeypatch, target):
    from lv_trans.application.stages import DependencyExecutor
    case = batch_case
    peer, caller = case.root / "Peer.vi", case.root / "Caller.vi"
    peer.write_bytes(b"owned peer")
    caller.write_bytes(b"owned caller")
    extract = case.agent.extract
    def linked(task):
        value = extract(task)
        dependency = peer if task.vi_path == case.vi else case.vi
        value.subvi_info += '\nCall: "{}"'.format(dependency)
        return value
    case.agent.extract = linked
    observed = _observe_batch_dependency_plan(monkeypatch)
    events, runs = [], []
    execute = DependencyExecutor.run
    def dispatch(executor, plan, callback, **kwargs):
        runs.append(plan)
        def component(part):
            names = tuple(sorted(Path(node.locator).name for node in part.members))
            events.append(("start", names))
            callback(part)
            events.append(("return", names))
        return execute(executor, plan, component, **kwargs)
    monkeypatch.setattr(DependencyExecutor, "run", dispatch)
    converter = orchestrator.BatchConverter(agent=case.agent, use_ai=False, max_retries=1,
        ai_runtime=_offline_ai_runtime())
    result = converter.convert_folder(case.root, target, case.output, order_paths=[caller, peer, case.vi])
    assert len(runs) == len(observed.partitions) == 1
    assert events == [("start", ("demo.vi", "peer.vi")), ("return", ("demo.vi", "peer.vi")),
                      ("start", ("caller.vi",)), ("return", ("caller.vi",))]
    assert observed.preparations == [case.vi, peer, caller]
    assert len(converter._application.dependency_attempts) == 2
    assert all(row.status == "returned" for row in converter._application.dependency_attempts)
    assert len(case.generated) == len(case.agent.calls) == result.converted == 3
    assert result.failed == 0
    assert converter._application.last_request.targets == (target,)
    assert converter._application.context.ledger.observation()["stage_attempt"] == 6


def _a02_batch_suite(case, target, **changes):
    import hashlib
    from lv_trans.types.naming import vi_to_function_name, vi_to_module_name
    from lv_trans.validation.test_protocol import prepare_suite

    function = vi_to_function_name(case.vi, target)
    if target is TargetLanguage.C:
        sources = [
            ("source", function + ".c", "double Demo(double input) { return input + 1; }\n"),
            ("header", function + ".h", "double Demo(double input);\n"),
        ]
    else:
        sources = [("source", vi_to_module_name(case.vi) + ".py",
                    "def Demo(input):\n    return input + 1\n")]
    files = [{"schema_version": 1, "role": role, "relative_path": name,
              "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
              "size": len(content.encode("utf-8"))} for role, name, content in sources]
    # A declared bool interface deliberately does not certify the generated ABI.
    cases = [
        {"case_id": name, "categories": ["normal", "boolean"] if value is False else ["boolean"],
         "initial_state": {}, "steps": [
             {"action": "call", "inputs": {"x": value}, "expected": {
                 "outputs": {"y": value}, "state": {}, "error": None,
                 "inputs_after": {"x": value}}}]}
        for name, value in (("false", False), ("true", True))
    ]
    payload = {
        "schema_version": 1, "target": target.value, "vi_path": str(case.vi),
        "entrypoint": function, "suite_id": "offline-batch", "suite_version": "1",
        "source_snapshot_id": "declared-only", "support_profile": "pure-compute-v1",
        "interface": {"abi": "declared-call-v1",
                      "inputs": [{"name": "x", "type": {"kind": "bool"}}],
                      "outputs": [{"name": "y", "type": {"kind": "bool"}}],
                      "state": [], "errors": [], "effects": [], "reset": "not_applicable"},
        "comparison": {"abs_tol": 0.0, "rel_tol": 0.0, "signed_zero": "strict", "nan": "explicit"},
        "oracle": {"kind": "reviewed_reference", "hash": "a" * 64,
                   "version": "review-1", "source_ref": "offline-reviewed-fixture"},
        "harness_hash": "b" * 64, "seed": 0, "candidate_files": files, "cases": cases,
    }
    payload.update(changes)
    return prepare_suite(payload)


def _a02_converter(case, suites, **options):
    return orchestrator.BatchConverter(
        agent=case.agent, use_ai=False, max_retries=1, ai_runtime=_offline_ai_runtime(),
        validation_suites=suites, **options)


@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_batch_explicit_suite_preflight_binds_generation_without_execution(batch_case, target):
    case = batch_case
    suite = _a02_batch_suite(case, target)
    converter = _a02_converter(case, [suite])
    result = converter.convert_folder(case.root, target, case.output)
    report = result.to_dict()["validation_preflight"]
    assert report["status"] == "blocked" and report["execution_allowed"] is False
    [item] = report["items"]
    assert item["suite_hash"] == suite.suite_hash
    assert item["material_matches"] is True
    assert item["reasons"] == [
        "source_binding_unproven", "interface_abi_unverified", "oracle_provenance_unverified",
        "support_profile_unverified", "dependency_bundle_unproven", "runner_unavailable",
    ]
    assert item["candidate_observation"]["origin"] == "generated_buffers"
    assert result.items[0].golden_passed is None
    assert result.items[0].artifact["behavior"] == "not_verified"
    assert "validation_preflight" not in result.items[0].artifact
    assert result.failed == 0 and result.converted == 1
    assert converter._validation_observations == {}
    saved = json.loads((case.output / "reports" / "batch_report.json").read_text(encoding="utf-8"))
    assert saved["validation_preflight"] == report


def test_batch_default_preflight_has_no_extra_consumer_or_json(batch_case, monkeypatch):
    from lv_trans.validation import admission

    def forbidden(*args, **kwargs):
        pytest.fail("default conversion entered explicit suite preflight")
    for name in ("observe_generated", "observe_manifest", "batch_preflight"):
        monkeypatch.setattr(admission, name, forbidden)
    result = _run_batch(batch_case)
    assert "validation_preflight" not in result.to_dict()
    assert result.validation_preflight is None
    assert result.success == 1


@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_batch_preflight_reuse_uses_current_selection_without_registry_pollution(batch_case, target):
    case = batch_case
    first_suite = _a02_batch_suite(case, target)
    first = _a02_converter(case, [first_suite]).convert_folder(case.root, target, case.output)
    assert first.converted == 1
    registry = ConversionRegistry(case.output, target)
    before = registry.get_by_path(case.vi)
    old_artifact = json.loads(json.dumps(before.artifact))
    old_manifest = json.loads(json.dumps(before.manifest))
    second_suite = _a02_batch_suite(case, target, suite_version="2")
    second = _a02_converter(case, [second_suite], resume=True).convert_folder(case.root, target, case.output)
    assert second.reused == 1 and len(case.generated) == 1
    [item] = second.validation_preflight["items"]
    assert item["suite_hash"] == second_suite.suite_hash != first_suite.suite_hash
    assert item["material_matches"] is True
    assert item["candidate_observation"]["origin"] == "freshness_checked_manifest"
    current = ConversionRegistry(case.output, target).get_by_path(case.vi)
    assert current.artifact == old_artifact and current.manifest == old_manifest


@pytest.mark.parametrize("mismatch", ["entrypoint", "files", "target", "vi"])
def test_batch_preflight_mismatches_never_change_legacy_conversion(batch_case, mismatch):
    case = batch_case
    suite = _a02_batch_suite(case, TargetLanguage.PYTHON)
    payload = suite.to_dict()
    if mismatch == "entrypoint":
        payload["entrypoint"] = "unrelated"
    elif mismatch == "files":
        payload["candidate_files"][0]["sha256"] = "e" * 64
    elif mismatch == "target":
        suite = _a02_batch_suite(case, TargetLanguage.C)
        payload = suite.to_dict()
    else:
        payload["vi_path"] = str(case.root / "Absent.vi")
    # Derived identity fields are checked by prepare_suite, never silently replaced.
    for field in ("suite_hash", "interface_hash", "cases_hash", "comparator_hash"):
        payload.pop(field, None)
    from lv_trans.validation.test_protocol import prepare_suite
    suite = prepare_suite(payload)
    result = _a02_converter(case, [suite]).convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert result.success == 1 and result.failed == 0
    reports = result.validation_preflight["items"]
    assert all(row["execution_allowed"] is False for row in reports)
    reasons = {reason for row in reports for reason in row["reasons"]}
    expected = {"entrypoint": "suite_entrypoint_mismatch", "files": "candidate_files_mismatch",
                "target": "candidate_not_in_batch", "vi": "candidate_not_in_batch"}
    assert expected[mismatch] in reasons
    assert all(row["material_matches"] is False for row in reports)


def test_batch_preflight_failure_and_empty_run_do_not_reuse_old_observation(batch_case):
    case = batch_case
    suite = _a02_batch_suite(case, TargetLanguage.PYTHON)
    converter = _a02_converter(case, [suite], force=True)
    first = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert first.validation_preflight["items"][0]["material_matches"] is True
    case.generation_error = ValueError("offline generation refused")
    failed = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert failed.failed == 1
    [diagnostic] = failed.validation_preflight["items"]
    assert "candidate_material_unavailable" in diagnostic["reasons"]
    assert diagnostic["candidate_observation"]["files"] == []
    assert converter._validation_observations == {}
    empty = case.root.parent / "empty"
    empty.mkdir()
    result = converter.convert_folder(empty, TargetLanguage.PYTHON, case.output)
    assert result.total == 0
    assert "candidate_not_in_batch" in result.validation_preflight["items"][0]["reasons"]
    assert converter._validation_observations == {}


def test_batch_explicit_preflight_retains_old_golden_failure_and_budget(batch_case, monkeypatch):
    case = batch_case
    monkeypatch.setattr(orchestrator, "noop_code_runner", lambda *a: pytest.fail("noop executed"))
    converter = _a02_converter(case, [_a02_batch_suite(case, TargetLanguage.PYTHON)], run_golden=True)
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert result.partial_success == 1 and result.items[0].golden_passed is False
    assert "no output or state assertions" in result.items[0].message
    assert converter.metrics.metrics.golden_fail == 1
    stages = [item.stage for item in converter._application.stage_results]
    assert "golden" in stages and not any("preflight" in stage for stage in stages)


def test_batch_suite_selection_rejects_invalid_data_before_runtime_capture(batch_case, monkeypatch):
    case = batch_case
    suite = _a02_batch_suite(case, TargetLanguage.PYTHON)
    monkeypatch.setattr(orchestrator, "compose_conversion",
                        lambda **kwargs: pytest.fail("invalid suite captured runtime"))
    for invalid in ([suite, suite], [suite.to_dict()], {"suite": suite}):
        with pytest.raises(ValueError):
            _a02_converter(case, invalid)


def test_batch_preflight_freezes_selection_and_preserves_suite_order(batch_case):
    case = batch_case
    matched = _a02_batch_suite(case, TargetLanguage.PYTHON)
    missing = _a02_batch_suite(case, TargetLanguage.PYTHON,
                               vi_path=str(case.root.parent / "different" / "Demo.vi"))
    selection = [missing, matched]
    converter = _a02_converter(case, selection)
    selection.clear()
    result = converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    rows = result.validation_preflight["items"]
    assert [row["suite_hash"] for row in rows] == [missing.suite_hash, matched.suite_hash]
    assert rows[0]["material_matches"] is False and rows[1]["material_matches"] is True
    assert "candidate_not_in_batch" in rows[0]["reasons"]
    assert matched.to_dict()["vi_path"] == str(case.vi)


@pytest.mark.parametrize("empty_directory", [False, True])
def test_batch_explicit_empty_suites_remain_blocked(batch_case, empty_directory):
    case = batch_case
    folder = case.root
    if empty_directory:
        folder = case.root.parent / "empty"
        folder.mkdir()
    result = _a02_converter(case, []).convert_folder(folder, TargetLanguage.PYTHON, case.output)
    assert result.validation_preflight["status"] == "blocked"
    assert result.validation_preflight["execution_allowed"] is False
    rows = result.validation_preflight["items"]
    if empty_directory:
        assert rows == []
    else:
        assert len(rows) == 1 and "suite_missing" in rows[0]["reasons"]


@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_batch_preflight_observes_post_quality_bytes_and_empty_c_header(batch_case, monkeypatch, target):
    import hashlib
    from lv_trans.validation.test_protocol import prepare_suite

    case = batch_case
    suite = _a02_batch_suite(case, target)
    body = ("# 已优化\r\ndef Demo(input):\r\n    return input + 1\r\n"
            if target is TargetLanguage.PYTHON else
            "// 已优化\r\ndouble Demo(double input) { return input + 1; }\r\n")
    original_generate = orchestrator.generate_from_ir
    def generate(*args, **kwargs):
        source, header, quality, lowering = original_generate(*args, **kwargs)
        return source, "" if target is TargetLanguage.C else header, quality, lowering
    monkeypatch.setattr(orchestrator, "generate_from_ir", generate)
    monkeypatch.setattr(orchestrator, "run_code_quality_gate", lambda **kwargs: CodeQualityGateResult(
        source=body, baseline_sha256="offline-test",
        readability={"contract": {"status": "passed" if target is TargetLanguage.PYTHON else "not_verified"}}))
    payload = suite.to_dict()
    for item in payload["candidate_files"]:
        content = body if item["role"] == "source" else ""
        encoded = content.encode("utf-8")
        item.update(sha256=hashlib.sha256(encoded).hexdigest(), size=len(encoded))
    for field in ("suite_hash", "interface_hash", "cases_hash", "comparator_hash"):
        payload.pop(field, None)
    if target is TargetLanguage.C:
        from lv_trans.validation.test_protocol import ProtocolError
        with pytest.raises(ProtocolError, match="candidate_header"):
            prepare_suite(payload)
        original_header = next(item for item in suite.to_dict()["candidate_files"] if item["role"] == "header")
        payload["candidate_files"] = [
            original_header if item["role"] == "header" else item for item in payload["candidate_files"]]
    suite = prepare_suite(payload)
    result = _a02_converter(case, [suite]).convert_folder(case.root, target, case.output)
    [row] = result.validation_preflight["items"]
    assert row["material_matches"] is (target is TargetLanguage.PYTHON)
    if target is TargetLanguage.C:
        assert "candidate_files_mismatch" in row["reasons"]
    assert Path(result.items[0].source_file).read_bytes() == body.encode("utf-8")
    if target is TargetLanguage.C:
        assert Path(result.items[0].header_file).read_bytes() == b""
    assert row["execution_allowed"] is False


def test_batch_preflight_propagates_interrupt_and_clears_observations(batch_case, monkeypatch):
    case = batch_case
    converter = _a02_converter(case, [_a02_batch_suite(case, TargetLanguage.PYTHON)])
    marker = KeyboardInterrupt("offline interrupt")
    def interrupt(**kwargs):
        raise marker
    monkeypatch.setattr(orchestrator, "run_code_quality_gate", interrupt)
    with pytest.raises(KeyboardInterrupt) as error:
        converter.convert_folder(case.root, TargetLanguage.PYTHON, case.output)
    assert error.value is marker
    assert converter._validation_observations == {}


def test_batch_preflight_manifest_observation_rejects_invalid_metadata_without_hooks():
    from lv_trans.validation.admission import observe_manifest

    class Hostile(dict):
        def get(self, *args):
            pytest.fail("manifest subclass hook called")
    for manifest in (Hostile(source={}), {"source": Hostile(path="file.py")},
                     {"source": {"path": "file.py", "sha256": "bad", "size": 0}}):
        observed = observe_manifest("one.vi", "python", "one", manifest)
        assert observed.origin == "unavailable" and observed.files == ()


def test_batch_preflight_observation_uses_underlying_string_bytes_without_encode_hook():
    import hashlib
    from lv_trans.validation.admission import observe_generated

    class Source(str):
        def encode(self, *args, **kwargs):
            pytest.fail("source encode override called")
    source = Source("# 字节\r\n")
    observed = observe_generated("one.vi", "python", "one", "one.py", source)
    [file] = observed.files
    expected = str.encode(source, "utf-8")
    assert file.sha256 == hashlib.sha256(expected).hexdigest() and file.size == len(expected)


def test_batch_preflight_freezes_with_class_method_not_instance_callback(batch_case):
    from lv_trans.validation.admission import freeze_suites

    suite = _a02_batch_suite(batch_case, TargetLanguage.PYTHON)
    suite.__dict__["to_dict"] = lambda: pytest.fail("suite instance callback called")
    [frozen] = freeze_suites([suite])
    assert frozen.suite_hash == suite.suite_hash
    assert "to_dict" not in frozen.__dict__



@pytest.mark.parametrize('recipe', ['batch.semantic-document', 'batch.ir', 'codegen.request', 'quality.post-codegen'])
def test_batch_enabled_ai_reentry_keeps_original_stage_and_wire(tmp_path, monkeypatch, recipe):
    from test_w3_plan_contracts import _synthetic_ai_reentry_runtime
    runtime, session = _synthetic_ai_reentry_runtime()
    root = tmp_path / 'vis'
    root.mkdir()
    vi = root / 'Demo.vi'
    vi.write_bytes(b'synthetic source')
    converter = orchestrator.BatchConverter(agent=FakeAgent(), ai_runtime=runtime, max_retries=1)
    extract = converter.agent.extract
    def domain_extract(task):
        value = extract(task)
        value.pseudo_code += '\n# PLL domain fixture\n'
        return value
    monkeypatch.setattr(converter.agent, 'extract', domain_extract)
    native_recipe = converter._material_recipe
    def fault(path, name, registry, target, inputs, callback):
        def fail(): raise RuntimeError('synthetic producer interruption')
        return native_recipe(path, name, registry, target, inputs, fail if name == recipe else callback)
    monkeypatch.setattr(converter, '_material_recipe', fault)
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    with converter.stage_retry_materials(vi, recipe, max_bytes=8 * 1024 * 1024, max_attempts=1) as retry:
        result = converter.convert_folder(root, TargetLanguage.PYTHON, tmp_path / 'out')
        assert result.failed == 1 and retry._payload is not None, retry.reason
        before = len(session.requests)
        candidate = retry.retry('batch-ai')
        assert len(session.requests) == before if recipe == 'batch.ir' else len(session.requests) > before
        assert candidate['effects']['applied'] is False
        assert not retry._registry.all_entries() and len(converter.agent.calls) == 1
        assert b'synthetic-not-a-secret' not in retry._payload + retry._result + retry._ai_binding.policy
        count = len(session.requests)
        retry.retry('batch-ai')
        assert len(session.requests) == count
