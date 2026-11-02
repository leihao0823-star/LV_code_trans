"""Live host selections consume native stage material on the owning worker."""
import threading
from types import SimpleNamespace

import pytest

from lv_trans.application.ports import ExecutionContextConsumer
from lv_trans.application.stage_selection import StageSelectionPolicy
from lv_trans.workbench.errors import WorkbenchError
from test_workbench_execution import _Harness, _wait_until


pytestmark = pytest.mark.integration


def test_stage_selection_http_auth_strict_input_and_native_owner_roundtrip(tmp_path):
    from workbench_api_support import ApiHarness
    harness = ApiHarness(tmp_path / 'http.db')
    client = _StageClient(tmp_path / 'out')
    harness.service.engine._client_factory = lambda: client
    conversation = harness.service.create_conversation()
    base = '/api/v1/conversations/{}/runs'.format(conversation.id)
    response = harness.client.post(base, json={'message': 'synthetic conversion'}, headers=harness.headers())
    assert response.status_code == 201
    request_id = response.json()['request_id']
    path = base + '/' + request_id + '/stage-selections'
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, request_id)['items']))
        assert harness.client.get(path, headers=harness.headers(token=False)).status_code == 401
        response = harness.client.get(path, headers=harness.headers())
        assert response.status_code == 200
        ticket = response.json()['items'][0]['ticket']
        body = {'ticket': ticket, 'idempotency_key': 'http-click'}
        assert harness.client.post(path, json=body, headers=harness.headers(token=False)).status_code == 401
        assert harness.client.post(path, json=body, headers=harness.headers(origin=False, Origin='http://other.invalid')).status_code == 403
        for invalid in (dict(body, stage='extract'), dict(body, idempotency_key=True), dict(body, idempotency_key='')):
            assert harness.client.post(path, json=invalid, headers=harness.headers()).status_code == 422
        response = harness.client.post(path, json=body, headers=harness.headers())
        assert response.status_code == 200 and response.json()['ticket'] == ticket
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        response = harness.client.get(path, headers=harness.headers())
        assert response.status_code == 200 and response.json()['items'][0]['status'] == 'recovered'
        assert harness.client.post(path, json=body, headers=harness.headers()).json()['status'] == 'recovered'
        assert client.calls == 1 and len(client.attempt_threads) == 2
    finally:
        harness.service.cancel_run(conversation.id, request_id)
        worker.join(2)
        harness.close()


class _BatchStageClient(ExecutionContextConsumer):
    def __init__(self, root, output, recipe, partial_effect=False, block_after_retry=False):
        self.root, self.output, self.recipe = root, output, recipe
        self.partial_effect, self.block_after_retry = partial_effect, block_after_retry
        self.finished = threading.Event()

    def bind_execution_context(self, context):
        self.context = context

    def agent_stream(self, messages, stop_event, tool_registry, **kwargs):
        from test_batch_resume import FakeAgent, _offline_ai_runtime
        from lv_trans.batch.orchestrator import BatchConverter
        from lv_trans.bridge.agent import TargetLanguage
        self.converter = BatchConverter(agent=FakeAgent(), ai_runtime=_offline_ai_runtime(), max_retries=1)
        self.converter._application.bind_context(self.context)
        original = self.converter._material_recipe
        self.failed_calls = []
        def fail_selected(path, recipe, registry, target, inputs, callback):
            def fail():
                self.failed_calls.append(recipe)
                if self.partial_effect:
                    self.converter._current_sdk.enums['failed_partial'] = {'bad': 1}
                    self.converter._current_sdk.add_converted_vi(str(path), {}, 'failed partial code')
                raise RuntimeError('synthetic batch producer failure')
            result = original(path, recipe, registry, target, inputs, fail if recipe == self.recipe else callback)
            if self.block_after_retry and recipe == 'quality.post-codegen':
                result.blocked = True
            return result
        self.converter._material_recipe = fail_selected
        try:
            self.result = self.converter.convert_folder(self.root, TargetLanguage.PYTHON, self.output)
            yield 'batch finished'
        finally:
            self.finished.set()


@pytest.mark.parametrize('recipe', ['batch.ir', 'codegen.request', 'quality.post-codegen'])
def test_host_batch_stage_selection_uses_original_producer_without_extract_replay(tmp_path, monkeypatch, recipe):
    root = tmp_path / 'vis'
    root.mkdir()
    (root / 'Demo.vi').write_bytes(b'synthetic source')
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    harness = _Harness(tmp_path)
    client = _BatchStageClient(root, tmp_path / 'out', recipe)
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        choice = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert choice['recipe'] == recipe
        harness.service.select_stage(conversation.id, run.request_id, choice['ticket'], 'batch-once')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == 'recovered'
        assert final['published'] is False and final['effects_applied'] is False
        assert client.failed_calls == [recipe] and len(client.converter.agent.calls) == 1
        assert client.converter._batch_stage_retry is None
        assert client.result.failed == 0, [item.message for item in client.result.items]
        assert len(client.result.items) == 1 and client.result.items[0].artifact['generated']
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


@pytest.mark.parametrize('blocked', [False, True])
def test_host_batch_effect_recovery_waits_for_component_quality(tmp_path, monkeypatch, blocked):
    root = tmp_path / 'vis'
    root.mkdir()
    vi = root / 'Demo.vi'
    vi.write_bytes(b'synthetic source')
    monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    harness = _Harness(tmp_path)
    client = _BatchStageClient(root, tmp_path / 'out', 'codegen.request',
                               partial_effect=True, block_after_retry=blocked)
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        choice = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert not choice['effects_applied']
        assert 'failed_partial' not in client.converter._committed_sdk.enums
        harness.service.select_stage(conversation.id, run.request_id, choice['ticket'], 'component-once')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == 'recovered' and final['published'] is False
        assert final['effects_applied'] is (not blocked)
        assert client.result.failed == int(blocked)
        assert client.converter._active_component is None
        assert 'failed_partial' not in client.converter._committed_sdk.enums
        assert 'failed partial code' not in client.converter._committed_sdk.converted_python.values()
        if blocked:
            assert final['reason'] == 'component_effects_discarded'
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


class _StageClient(ExecutionContextConsumer):
    def __init__(self, output, stage='semantic', use_fixture=True, partial_effect=False, target_c=False, source_bound=False):
        self.output, self.stage = output, stage
        self.use_fixture = use_fixture
        self.partial_effect = partial_effect
        self.target_c = target_c
        self.source_bound = source_bound
        self.calls = 0
        self.attempt_threads = []
        self.finished = threading.Event()

    def bind_execution_context(self, context):
        self.context = context

    def agent_stream(self, messages, stop_event, tool_registry, **kwargs):
        from lv_trans.ai.client import AiClient, AiConfig
        from lv_trans.composition.conversion import compose_conversion
        from lv_trans.pipeline.single_vi import SingleVIPipeline
        self.calls += 1
        self.app = compose_conversion(ai_client=AiClient(AiConfig(enabled=False, api_key='')), use_ai=False)
        self.app.bind_context(self.context)
        if self.source_bound == 'profile':
            from lv_trans.ir.source_ledger import SourceTextProfile
            self.app.source_text_profile = SourceTextProfile()
        self.pipeline = SingleVIPipeline(output_dir=self.output, ai_runtime=self.app.model_runtime,
            conversion_application=self.app, use_llm_codegen=False)
        if self.stage == 'blocked_review':
            quality = self.pipeline._attempt_quality
            def invalid_source(work, sdk, **arguments):
                arguments['source'] = 'def broken('
                return quality(work, sdk, **arguments)
            self.pipeline._attempt_quality = invalid_source
        original = self.app.attempt
        failed = [False]
        def attempt(stage, callback, *args, **kwargs):
            if stage == self.stage:
                self.attempt_threads.append(threading.get_ident())
                if not failed[0]:
                    failed[0] = True
                    def fail():
                        if self.partial_effect:
                            self.pipeline.sdk.enums['failed_partial'] = {'value': 1}
                        raise RuntimeError('synthetic first stage failure')
                    return original(stage, fail, *args, **kwargs)
            return original(stage, callback, *args, **kwargs)
        self.app.attempt = attempt
        try:
            if not self.use_fixture:
                self.output.mkdir(parents=True, exist_ok=True)
                (self.output / 'synthetic.vi').write_bytes(b'synthetic disk source')
            options = dict(pseudo='result = 1')
            if self.source_bound:
                import json
                from lv_trans.batch.freshness import make_extraction_record
                record = self.output / 'synthetic-extraction.json'
                pseudo, info = 'result = 1', ''
                if self.source_bound == 'profile':
                    from test_ir_dataflow import _source_ledger_text
                    pseudo = _source_ledger_text()
                    info = '#Function Prototype#\n' + chr(96) * 3 + 'python\nresult=vibridge.subvi(r"' + str(self.output / 'synthetic.vi') + '", x)[0]\n' + chr(96) * 3
                record.write_text(json.dumps(make_extraction_record(self.output / 'synthetic.vi',
                    pseudo, info, producer='isolated-host-test')), encoding='utf-8')
                options = dict(extraction_record=record)
            if self.target_c:
                from lv_trans.contracts.targets import TargetLanguage
                self.result = self.pipeline.run_target(self.output / 'synthetic.vi', TargetLanguage.C,
                    use_fixture=self.use_fixture, export_ir=False, **options)
            else:
                self.result = self.pipeline.run(self.output / 'synthetic.vi',
                    use_fixture=self.use_fixture, export_ir=False, **options)
            yield 'stage recovered'
        finally:
            self.finished.set()


def test_host_stage_selection_offers_actual_blocked_review_without_claiming_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv('LV_AGENT_STRICT_REVIEW', '1')
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'out', 'blocked_review')
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        choice = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert choice['stage'] == 'review' and choice['status'] == 'waiting'
        harness.service.select_stage(conversation.id, run.request_id, choice['ticket'], 'review-once')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == 'rejected' and not final['effects_applied']
        assert client.result.errors
        assert len([stage for stage in client.app.stage_attempts if stage.stage == 'review']) == 2
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


def test_stage_selection_callback_error_preserves_original_producer_exception(tmp_path):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    app = compose_conversion(ai_client=AiClient(AiConfig(enabled=False, api_key='')), use_ai=False)
    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_runtime=app.model_runtime,
        conversion_application=app, use_llm_codegen=False)
    failure = RuntimeError('original failure')
    attempt = app.attempt
    def failing_stage(stage, callback, *args, **kwargs):
        if stage == 'semantic':
            raise failure
        return attempt(stage, callback, *args, **kwargs)
    app.attempt = failing_stage
    with pipeline.frontend_retry_materials(max_bytes=1048576, max_attempts=1) as retry:
        def broken_selector(session):
            raise RuntimeError('selector failure must not replace original')
        retry._on_failure = broken_selector
        with pytest.raises(RuntimeError) as raised:
            pipeline.run(tmp_path / 'synthetic.vi', pseudo='result = 1', use_fixture=True, export_ir=False)
        assert raised.value is failure


@pytest.mark.parametrize('case', ['unsupported_semantic', 'unsupported_codegen', 'unsupported_review', 'degraded_review'])
def test_stage_selection_does_not_expand_material_domain_or_retry_degradation(tmp_path, monkeypatch, case):
    monkeypatch.setenv('LV_AGENT_STRICT_REVIEW', '0')
    harness = _Harness(tmp_path)
    unsupported = case.startswith('unsupported_')
    stage = case[len('unsupported_'):] if unsupported else 'blocked_review'
    client = _StageClient(tmp_path / 'out', stage, use_fixture=not unsupported)
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    harness.scheduler.run_next()
    try:
        items = harness.service.stage_choices(conversation.id, run.request_id)['items']
        if unsupported:
            assert len(items) == 1 and items[0]['status'] == 'unavailable'
            assert items[0]['stage'] == stage
            assert items[0]['reason'] == 'source_bound_extraction_required'
            assert not items[0]['can_submit'] and not items[0]['effects_applied'] and not items[0]['published']
            assert client.calls == 1 and len(client.attempt_threads) == 1
            with pytest.raises(WorkbenchError):
                harness.service.select_stage(conversation.id, run.request_id, items[0]['ticket'], 'denied')
        else:
            assert items == []
            assert len([stage for stage in client.app.stage_attempts if stage.stage == 'review']) == 1
        assert client.finished.is_set()
    finally:
        harness.close()


def test_stage_selection_cancel_during_native_retry_discards_late_result(tmp_path, monkeypatch):
    from lv_trans.pipeline.frontend_retry import FrontendRetry
    entered, release = threading.Event(), threading.Event()
    original = FrontendRetry._produce
    def held_producer(self, material, app):
        value = original(self, material, app)
        entered.set()
        assert release.wait(3)
        return value
    monkeypatch.setattr(FrontendRetry, '_produce', held_producer)
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'out')
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        ticket = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]['ticket']
        harness.service.select_stage(conversation.id, run.request_id, ticket, 'cancel-in-flight')
        assert entered.wait(2)
        harness.service.cancel_run(conversation.id, run.request_id)
        release.set()
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == 'cancelled' and not final['effects_applied']
        assert harness.service.get_run(conversation.id, run.request_id).status == 'canceled'
        assert client.pipeline._frontend_retry is None
        assert harness.service.engine.stage_selection(run.request_id).context is None
    finally:
        release.set()
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


@pytest.mark.parametrize('phase', ['waiting', 'unobserved', 'queued', 'executing'])
def test_stage_selection_child_cancel_releases_owner_without_cancelling_root(tmp_path, monkeypatch, phase):
    from lv_trans.pipeline.frontend_retry import FrontendRetry
    entered, release = threading.Event(), threading.Event()
    original = FrontendRetry._produce
    def held_producer(self, material, app):
        value = original(self, material, app)
        entered.set()
        assert release.wait(3)
        return value
    if phase == 'executing':
        monkeypatch.setattr(FrontendRetry, '_produce', held_producer)
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'out', partial_effect=True)
    client.bind_execution_context = lambda context: setattr(client, 'context', context.child())
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        selection = harness.service.engine.stage_selection(run.request_id)
        root = selection.context
        ticket = selection.snapshot()[0]['ticket']
        base = client.pipeline._artifact_effects.base
        if phase == 'executing':
            selection.submit(ticket, 'child-cancel')
            assert entered.wait(2)
        # Keep the owner from consuming a queued item before cancellation.
        with selection._condition:
            if phase == 'queued':
                assert selection.submit(ticket, 'child-cancel')['status'] == 'queued'
            client.context.cancel()
            assert not root.scope.event.is_set()
            if phase != 'unobserved':
                final = selection.snapshot()[0]
                assert final['status'] == 'cancelled' and not final['can_submit']
        release.set()
        assert _wait_until(client.finished.is_set, timeout=2)
        worker.join(2)
        assert not worker.is_alive()
        final = selection.snapshot()[0]
        assert final['status'] == 'cancelled' and not final['effects_applied'] and not final['published']
        assert client.calls == 1 and len(client.attempt_threads) == (2 if phase == 'executing' else 1)
        assert 'failed_partial' not in base.enums
        assert client.pipeline._frontend_retry is None and client.pipeline._artifact_effects is None
        assert selection.context is None and selection.stop_event is None
        assert selection._current_scope is None
        if phase in ('queued', 'executing'):
            assert selection.submit(ticket, 'child-cancel')['status'] == 'cancelled'
        with pytest.raises(WorkbenchError):
            harness.service.select_stage(conversation.id, run.request_id, ticket, 'new-click')
    finally:
        release.set()
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


def test_stage_selection_sibling_cancel_keeps_selected_child_available(tmp_path):
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'out')
    client.bind_execution_context = lambda context: setattr(client, 'context', context.child())
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        selection = harness.service.engine.stage_selection(run.request_id)
        selection.context.child().cancel()
        choice = selection.snapshot()[0]
        assert choice['status'] == 'waiting' and choice['can_submit']
        selection.submit(choice['ticket'], 'sibling-unaffected')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        assert not worker.is_alive()
        assert selection.snapshot()[0]['status'] == 'recovered'
        assert client.calls == 1 and len(client.attempt_threads) == 2
        assert set(client.attempt_threads) == {worker.ident}
        assert selection._current_scope is None
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


def test_closed_stage_selection_ignores_late_native_failure(tmp_path):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.application.stage_selection import DEFAULT_STAGE_SELECTION, StageSelection
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    app = compose_conversion(ai_client=AiClient(AiConfig(enabled=False, api_key='')), use_ai=False)
    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_runtime=app.model_runtime,
        conversion_application=app, use_llm_codegen=False)
    selection = StageSelection(app.context, threading.Event(), DEFAULT_STAGE_SELECTION)
    with pipeline.frontend_retry_materials(max_bytes=1048576, max_attempts=1) as retry:
        selection.close()
        selection.close()
        assert selection.recover(retry) is None
    assert selection.snapshot() == []
    assert selection.context is None and selection.stop_event is None and selection._current_scope is None


@pytest.mark.parametrize('stage', ['semantic', 'codegen', 'review', 'c_codegen'])
@pytest.mark.parametrize('source_bound', [False, True, 'profile'])
def test_host_stage_selection_executes_native_selected_stage_once(tmp_path, stage, source_bound):
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'artifacts', 'codegen' if stage == 'c_codegen' else stage,
        target_c=stage == 'c_codegen', use_fixture=not source_bound, source_bound=source_bound)
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        choice = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert choice['stage'] == client.stage and choice['can_submit']
        ticket = choice['ticket']
        first = harness.service.select_stage(conversation.id, run.request_id, ticket, 'one-click')
        again = harness.service.select_stage(conversation.id, run.request_id, ticket, 'one-click')
        assert first['ticket'] == again['ticket'] == ticket
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == 'recovered' and not final['can_submit']
        assert final['published'] is False
        assert client.calls == 1
        assert len(client.attempt_threads) == 2
        assert set(client.attempt_threads) == {worker.ident}
        assert client.pipeline._frontend_retry is None and client.pipeline._artifact_retry is None
        assert harness.service.get_run(conversation.id, run.request_id).status == 'completed'
        if source_bound == 'profile':
            assert not client.result.errors
        closed = harness.service.engine.stage_selection(run.request_id)
        assert closed.context is None and closed.stop_event is None
        count = len(client.app.stage_attempts)
        assert harness.service.select_stage(conversation.id, run.request_id, ticket, 'one-click')['status'] == 'recovered'
        assert len(client.app.stage_attempts) == count
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


@pytest.mark.parametrize('change', ['cancel', 'source_policy', 'version', 'sdk', 'expire'])
def test_host_stage_selection_rejects_invalidated_material(tmp_path, monkeypatch, change):
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'artifacts')
    harness.configure(lambda: client)
    harness.service.engine._stage_selection_policy = StageSelectionPolicy(1048576, 1, .2 if change == 'expire' else 3, 8)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        choice = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        if change == 'cancel':
            harness.service.cancel_run(conversation.id, run.request_id)
        elif change == 'source_policy':
            client.app.source_text_profile = object()
        elif change == 'version':
            from lv_trans.registry import hashing
            monkeypatch.setattr(hashing, 'IR_VERSION', 'revoked')
        elif change == 'sdk':
            # Independent writers own the committed SDK; pipeline.sdk is the
            # isolated attempt workspace while the selector is waiting.
            client.pipeline._artifact_effects.base.enums['independent'] = {'value': 7}
        if change in ('source_policy', 'version', 'sdk'):
            harness.service.select_stage(conversation.id, run.request_id, choice['ticket'], 'click')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == ('cancelled' if change == 'cancel' else 'expired' if change == 'expire' else 'rejected')
        assert not final['can_submit'] and not final['effects_applied']
        assert client.calls == 1 and len(client.attempt_threads) == 1
        if change == 'sdk':
            assert client.pipeline.sdk.enums['independent'] == {'value': 7}
        with pytest.raises(WorkbenchError):
            harness.service.select_stage(conversation.id, run.request_id, choice['ticket'], 'new-click')
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


@pytest.mark.parametrize('stage', ['semantic', 'codegen', 'review', 'c_codegen'])
def test_host_stage_selection_applies_only_original_sdk_candidate(tmp_path, stage):
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'out', 'codegen' if stage == 'c_codegen' else stage,
                          partial_effect=True, target_c=stage == 'c_codegen')
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        assert 'failed_partial' in client.pipeline.sdk.enums
        ticket = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]['ticket']
        harness.service.select_stage(conversation.id, run.request_id, ticket, 'sdk-once')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert final['status'] == 'recovered' and final['effects_applied']
        assert not final['published'] and 'failed_partial' not in client.pipeline.sdk.enums
        assert all(attempt.ledger_finish_succeeded for attempt in client.app.stage_attempts)
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


@pytest.mark.parametrize('failure', ['record', 'artifact', 'cancel', 'independent', 'quality', 'source_material', 'source_profile', 'source_application'])
def test_single_stage_effects_remain_private_until_final_recording(tmp_path, monkeypatch, failure):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.application import producer_materials as values
    record = SingleVIPipeline._record_single_result
    def final_record(self, work):
        record(self, work)
        if failure == 'record':
            raise OSError('synthetic report failure')
        if failure == 'artifact':
            work.out_path.write_text('changed after recording', encoding='utf-8')
        if failure == 'cancel':
            self._application.context.cancel()
        if failure == 'source_material':
            work.extraction_file.write_text('{}', encoding='utf-8')
        if failure == 'source_profile':
            from lv_trans.ir.source_ledger import SourceTextProfile
            self._application.source_text_profile = SourceTextProfile()
        if failure == 'source_application':
            from test_w3_plan_contracts import _pure_facts_application
            self._application = _pure_facts_application()
    monkeypatch.setattr(SingleVIPipeline, '_record_single_result', final_record)
    if failure == 'quality':
        quality = SingleVIPipeline._attempt_quality
        def blocked(self, *args, **kwargs):
            result = quality(self, *args, **kwargs)
            result.blocked = True
            return result
        monkeypatch.setattr(SingleVIPipeline, '_attempt_quality', blocked)
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'out', 'codegen', partial_effect=True,
        source_bound='profile' if failure in ('source_profile', 'source_application') else failure == 'source_material',
        use_fixture=failure not in ('source_material', 'source_profile', 'source_application'))
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        owner = client.pipeline._artifact_effects
        base = owner.base
        before = values._capture(base)
        assert 'failed_partial' not in base.enums
        if failure == 'independent':
            base.add_converted_vi(str(tmp_path / 'independent.vi'), {}, 'independent replacement')
            before = values._capture(base)
        ticket = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]['ticket']
        harness.service.select_stage(conversation.id, run.request_id, ticket, 'final-barrier')
        assert _wait_until(client.finished.is_set)
        worker.join(2)
        final = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]
        assert not final['effects_applied'] and not final['published']
        assert values._capture(base) == before and client.pipeline.sdk is base
        assert client.pipeline._artifact_effects is None
        assert not owner._source_materials
        assert final['status'] == ('rejected' if failure == 'independent' else 'recovered')
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()


def test_host_stage_selection_cross_run_and_route_binding(tmp_path):
    from lv_trans.workbench.api.routes.runs import build
    from lv_trans.workbench.api.schemas import StageSelectionRequest
    harness = _Harness(tmp_path)
    client = _StageClient(tmp_path / 'artifacts')
    harness.configure(lambda: client)
    conversation = harness.new_conversation()
    other = harness.new_conversation('other')
    run = harness.send(conversation.id)
    worker = harness.scheduler.run_next_async()
    try:
        assert _wait_until(lambda: bool(harness.service.stage_choices(conversation.id, run.request_id)['items']))
        ticket = harness.service.stage_choices(conversation.id, run.request_id)['items'][0]['ticket']
        with pytest.raises(WorkbenchError):
            harness.service.select_stage(other.id, run.request_id, ticket, 'x')
        with pytest.raises(WorkbenchError):
            harness.service.select_stage(conversation.id, 'other-run', ticket, 'x')
        with pytest.raises(WorkbenchError):
            harness.service.select_stage(conversation.id, run.request_id, 'other-ticket', 'x')
        router = build(SimpleNamespace(service=harness.service))
        endpoint = next(route.endpoint for route in router.routes if route.path.endswith('/stage-selections') and 'POST' in route.methods)
        response = endpoint(conversation.id, run.request_id, StageSelectionRequest(ticket=ticket, idempotency_key='route-key'))
        assert response['ticket'] == ticket
        with pytest.raises(WorkbenchError):
            harness.service.select_stage(conversation.id, run.request_id, ticket, 'different-key')
        assert _wait_until(client.finished.is_set)
    finally:
        harness.service.cancel_run(conversation.id, run.request_id)
        worker.join(2)
        harness.close()
