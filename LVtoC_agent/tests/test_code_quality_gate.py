import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from lv_trans.pipeline.code_quality_gate import (
    CodeQualityGateConfig,
    run_code_quality_gate,
)


class FakeOptimizerClient:
    enabled = True

    def chat_json(self, _system, _user):
        return {
            "patches": [
                {
                    "kind": "replace_node",
                    "target": "    # UNLOWERED placeholder\n",
                    "content": "",
                    "reason": "remove stale marker",
                }
            ],
            "improvements": ["remove stale marker"],
        }


def test_quality_gate_rejects_removed_lowering_evidence_and_writes_report():
    source = "def demo():\n    # UNLOWERED placeholder\n    return 1\n"
    with TemporaryDirectory() as folder:
        result = run_code_quality_gate(
            vi_name="Demo",
            target="python",
            source=source,
            output_dir=folder,
            ai_client=FakeOptimizerClient(),
            config=CodeQualityGateConfig(
                optimize_with_ai=True,
                review_with_ai=False,
            ),
        )

        assert not result.accepted_optimization
        assert result.source == source
        assert "UNLOWERED" in result.source
        assert any("evidence" in item for item in result.diagnostics)
        assert result.review is not None
        assert Path(result.report_file).is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows path limit")
def test_quality_report_compacts_long_source_keys_without_collisions(tmp_path):
    output = tmp_path / ("x" * max(1, 170 - len(str(tmp_path)) - 1))
    vi_name = "long_report_source_" * 4
    reports = []
    for folder in ("left", "right"):
        result = run_code_quality_gate(
            vi_name=vi_name, target="python", source="def demo():\n    return 1\n",
            vi_path=tmp_path / folder / (vi_name + ".vi"), output_dir=output,
            config=CodeQualityGateConfig(review_with_ai=False),
        )
        report = Path(result.report_file)
        assert report.is_file() and len(str(report)) < 260
        reports.append(report)
    assert reports[0] != reports[1]


def test_quality_gate_retains_baseline_when_optimizer_fails():
    class BrokenClient:
        enabled = True

        def chat_json(self, _system, _user):
            raise RuntimeError("provider unavailable")

    source = "def demo():\n    return 1\n"
    with TemporaryDirectory() as folder:
        result = run_code_quality_gate(
            vi_name="Demo",
            target="python",
            source=source,
            output_dir=folder,
            ai_client=BrokenClient(),
            config=CodeQualityGateConfig(
                optimize_with_ai=True,
                review_with_ai=False,
            ),
        )

        assert result.source == source
        assert not result.accepted_optimization
        assert result.diagnostics


def test_quality_gate_accepts_only_local_alpha_rename(tmp_path):
    class RenameClient:
        enabled = True
        def chat_json(self, _system, _user):
            return {"patches": [{"kind": "replace_node", "target": "    intermediate_result_with_a_long_generated_name = x + 2\n    return intermediate_result_with_a_long_generated_name\n",
                                  "content": "    total = x + 2\n    return total\n", "reason": "local naming"}]}
    source = "def demo(x):\n    intermediate_result_with_a_long_generated_name = x + 2\n    return intermediate_result_with_a_long_generated_name\n"
    result = run_code_quality_gate(vi_name="demo", target="python", source=source,
                                  output_dir=tmp_path, ai_client=RenameClient(),
                                  config=CodeQualityGateConfig(optimize_with_ai=True, review_with_ai=False))
    assert result.accepted_optimization
    assert result.source == "def demo(x):\n    total = x + 2\n    return total\n"
    namespace = {}
    exec(result.source, namespace)
    assert namespace["demo"](5) == 7
    assert result.readability["naming"]["generated_identifier_references"] == 0


def test_quality_gate_rejects_arithmetic_change_even_with_better_names(tmp_path):
    class RewriteClient:
        enabled = True
        def chat_json(self, _system, _user):
            return {"patches": [{"kind": "replace_node", "target": "    intermediate_result_with_a_long_generated_name = x + 2\n    return intermediate_result_with_a_long_generated_name\n",
                                  "content": "    total = x - 2\n    return total\n", "reason": "better names"}]}
    source = "def demo(x):\n    intermediate_result_with_a_long_generated_name = x + 2\n    return intermediate_result_with_a_long_generated_name\n"
    result = run_code_quality_gate(vi_name="demo", target="python", source=source,
                                  output_dir=tmp_path, ai_client=RewriteClient(),
                                  config=CodeQualityGateConfig(optimize_with_ai=True, review_with_ai=False))
    assert not result.accepted_optimization
    assert result.source == source
    assert "complete alpha-structure changed" in result.diagnostics

import pytest


def _quality_stage_application(context=None):
    from types import SimpleNamespace
    from lv_trans.application.context import ExecutionContext
    from lv_trans.composition.conversion import ConversionApplication

    return ConversionApplication(SimpleNamespace(client=object()), context or ExecutionContext())


@pytest.mark.parametrize("blocked,degraded,status", [
    (False, False, "success"), (False, True, "degraded"), (True, True, "failed"),
])
def test_quality_gate_stage_delegates_once_and_preserves_result(monkeypatch, tmp_path, blocked, degraded, status):
    from lv_trans.pipeline import code_quality_gate as gate
    from types import SimpleNamespace

    application = _quality_stage_application()
    value = SimpleNamespace(blocked=blocked, degraded=degraded)
    calls = []
    def evaluate(**kwargs):
        calls.append(kwargs)
        return value
    monkeypatch.setattr(gate, "_run_code_quality_gate", evaluate)
    result = gate.run_code_quality_gate(vi_name="Demo", target="python", source="source",
        output_dir=tmp_path, stage_attempt=application.attempt)
    assert result is value and len(calls) == 1
    assert "stage_attempt" not in calls[0]
    observation, = application.stage_attempts
    assert observation.stage == "review" and observation.status == status
    assert observation.callback_exited and observation.ledger_finish_succeeded
    assert observation.identity is None and observation.identity_status == "not_requested"
    assert application.context.ledger.observation()["stage_attempt"] == 1
    assert application.context.ledger._reserved["stage_attempt"] == 0


@pytest.mark.parametrize("failure", ["error", "interrupt", "late_cancel", "finish_error", "classifier_error"])
def test_quality_gate_stage_failure_propagates_without_retry(monkeypatch, tmp_path, failure):
    from types import SimpleNamespace
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.pipeline import code_quality_gate as gate

    application = _quality_stage_application()
    ordinary, interrupt = ValueError("quality callback"), GeneratorExit("quality callback")
    calls, finished = [], []
    finish = application.context.ledger.finish
    def observe_finish(reservation):
        finish(reservation)
        finished.append(reservation)
        if failure == "finish_error":
            raise ordinary
    monkeypatch.setattr(application.context.ledger, "finish", observe_finish)
    class BrokenClassification:
        @property
        def blocked(self):
            raise ordinary
    def evaluate(**kwargs):
        calls.append(kwargs)
        if failure == "error":
            raise ordinary
        if failure == "interrupt":
            raise interrupt
        if failure == "late_cancel":
            application.context.cancel()
        return BrokenClassification() if failure == "classifier_error" else SimpleNamespace(blocked=False, degraded=False)
    monkeypatch.setattr(gate, "_run_code_quality_gate", evaluate)
    error = GeneratorExit if failure == "interrupt" else AdmissionRejected if failure == "late_cancel" else ValueError
    with pytest.raises(error) as caught:
        gate.run_code_quality_gate(vi_name="Demo", target="python", source="source",
            output_dir=tmp_path, stage_attempt=application.attempt)
    if failure in ("error", "finish_error", "classifier_error"):
        assert caught.value is ordinary
    if failure == "interrupt":
        assert caught.value is interrupt
    assert len(calls) == len(finished) == 1 and finished[0].state == "finished"
    assert application.context.ledger._reserved["stage_attempt"] == 0
    observation, = application.stage_attempts
    assert observation.callback_exited
    assert observation.ledger_finish_succeeded is (failure != "finish_error")
    assert observation.status == ("cancelled" if failure == "late_cancel" else "success" if failure == "finish_error" else "failed")
    assert not tmp_path.joinpath("reports").exists()


@pytest.mark.parametrize("reason", ["cancel", "budget", "sealed"])
def test_quality_gate_stage_rejection_prevents_agents_and_reports(monkeypatch, tmp_path, reason):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import BudgetPolicy
    from lv_trans.pipeline import code_quality_gate as gate

    ledger = TaskLedger("quality", policy=BudgetPolicy(stage_attempt=0 if reason == "budget" else None))
    context = ExecutionContext(ledger)
    application = _quality_stage_application(context)
    if reason == "cancel":
        context.cancel()
    elif reason == "sealed":
        ledger.seal()
    calls = []
    monkeypatch.setattr(gate, "CodeReviewAgent", lambda *args: calls.append("agent"))
    with pytest.raises((InterruptedError, RuntimeError)):
        gate.run_code_quality_gate(vi_name="Demo", target="c", source="int demo(void) { return 1; }",
            output_dir=tmp_path, stage_attempt=application.attempt)
    assert calls == [] and not tmp_path.joinpath("reports").exists()
    assert ledger.observation()["stage_attempt"] == ledger._reserved["stage_attempt"] == 0
    observation, = application.stage_attempts
    assert observation.status == "rejected" and not observation.callback_exited
    assert not observation.ledger_finish_succeeded


@pytest.mark.parametrize("target", ["python", "c"])
def test_quality_gate_real_stage_and_standalone_reports_match(tmp_path, target):
    import json

    application = _quality_stage_application()
    source = "def demo():\n    return 1\n" if target == "python" else "int demo(void) { return 1; }\n"
    values = []
    for name, attempt in (("direct", None), ("stage", application.attempt)):
        values.append(run_code_quality_gate(vi_name="Demo", target=target, source=source,
            output_dir=tmp_path / name, config=CodeQualityGateConfig(review_with_ai=False),
            stage_attempt=attempt))
    direct, staged = values
    assert staged.source == direct.source == source
    assert (staged.blocked, staged.degraded, staged.accepted_optimization) == (
        direct.blocked, direct.degraded, direct.accepted_optimization)
    assert json.loads(Path(staged.report_file).read_text("utf-8")) == json.loads(Path(direct.report_file).read_text("utf-8"))
    assert application.context.ledger.observation()["stage_attempt"] == 1
    assert len(application.stage_attempts) == 1
    assert len(list((tmp_path / "stage" / "reports" / "agents").glob("*.json"))) == 1


def test_quality_gate_stage_adapter_failure_never_falls_back(monkeypatch, tmp_path):
    from lv_trans.pipeline import code_quality_gate as gate

    error = RuntimeError("stage admission")
    calls = []
    def rejected(*args):
        calls.append("attempt")
        raise error
    monkeypatch.setattr(gate, "_run_code_quality_gate", lambda **kwargs: calls.append("body"))
    with pytest.raises(RuntimeError) as caught:
        gate.run_code_quality_gate(vi_name="Demo", target="python", source="source",
            output_dir=tmp_path, stage_attempt=rejected)
    assert caught.value is error and calls == ["attempt"]


@pytest.mark.parametrize("target", ["python", "c"])
def test_single_real_quality_gate_preserves_one_stage_charge(tmp_path, target):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    vi = tmp_path / "leaf.vi"
    vi.write_bytes(b"offline placeholder; no real source qualification")
    pipeline = SingleVIPipeline(output_dir=tmp_path / "out",
        ai_client=AiClient(AiConfig(enabled=False, api_key="")), use_ai=False)
    result = pipeline.run(vi, pseudo="x = 1", subvi_info="", use_fixture=False,
                          run_exec=False, emit_c=target == "c")
    reviews = [row for row in pipeline._application.last_stage_attempts if row.stage == "review"]
    assert len(reviews) == (3 if target == "c" else 1)
    assert all(row.callback_exited and row.ledger_finish_succeeded and row.identity is None
               for row in reviews)
    assert pipeline._application.context.ledger.observation()["stage_attempt"] == (6 if target == "c" else 3)
    assert pipeline._application.context.ledger._reserved["stage_attempt"] == 0
    assert Path(result.validation["code_agents"]["report_file"]).is_file()
    assert result.validation["artifacts"]["python"]["code_review"] == "passed"
    if target == "c":
        assert Path(result.validation["code_agents_c"]["report_file"]).is_file()
        assert result.validation["code_agents_c"]["header_review"] is not None
    assert Path(result.source_file).suffix == ".py"
    assert all(check.state == "not_run" for item in pipeline._application.last_outcome.targets
               for check in item.checks if check.kind in ("execute", "compile", "equivalence"))
