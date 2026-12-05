"""Advisor-only NI examples corpus and resumable runner tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from lv_trans.extraction.models import ExtractionArtifact
from lv_trans.pipeline.single_vi import SingleVIResult
from lv_trans.validation.ni_examples import (
    NiAdvisorValidationRunner,
    discover_manifest,
    load_corpus,
    sample_id,
    select_samples,
    summary_exit_code,
)


GOOD_PSEUDO = (
    "from viscriptpy import *\n"
    'VI=vi.VI("C to F.vi")\n'
    "main_diagram=VI.diagram\n"
    "ter_1=ctl_Celsius.t*9.0/5.0+32.0\n"
    "ter_1.connectTo(ctl_Fahrenheit.t)\n"
)


def test_saved_corpus_inventory_retains_unreadable_sources(tmp_path):
    from scripts.run_ni_lvkit_validation import saved_diagram_evidence

    real = Path(__file__).parent / "fixtures" / "e2e_real" / "inout.vi"
    evidence = saved_diagram_evidence(real)
    assert evidence["status"] == "heap_present" and evidence["heaps"] == ["BDHb"]
    broken = tmp_path / "broken.vi"
    broken.write_bytes(b"RSRC")
    assert saved_diagram_evidence(broken)["status"] == "directory_unreadable"
    assert saved_diagram_evidence(tmp_path / "missing.vi")["status"] == "source_unreadable"


def test_saved_corpus_blocker_counts_shared_dependency_once_per_root():
    from scripts.run_ni_lvkit_validation import blocker_impact

    issue = {"code": "GRAPH_LOWERING_FAILED", "path": "shared.vi"}
    rows = [{"vi": name, "generated": False, "closure": "failed", "failure_code": "GRAPH_DEPENDENCY_FAILED",
             "diagnostics": [issue, issue]} for name in ("A.vi", "B.vi")]
    rows.append({"vi": "C.vi", "generated": True, "closure": "passed"})
    assert blocker_impact(rows) == [{"code": issue["code"], "source": "shared.vi", "count": 2,
                                     "roots": ["A.vi", "B.vi"]}]


def test_saved_corpus_resume_includes_completed_groups_and_rejects_version_changes(tmp_path):
    import json
    from scripts.run_ni_lvkit_validation import read_checkpoint

    version = {"parser": "parser1", "runner": "runner1"}
    report = {"schema_version": 1, "version": version, "examples_root": str(tmp_path),
              "vilib_root": str(tmp_path), "group_size": 2, "rows": [{"vi": "A.vi"}]}
    (tmp_path / "report.json").write_text(json.dumps(report), encoding="utf-8")
    group_dir = tmp_path / "groups"
    group_dir.mkdir()
    (group_dir / "g1.json").write_text(json.dumps({"version": version, "rows": [{"vi": "B.vi"}]}), encoding="utf-8")
    assert set(read_checkpoint(tmp_path, tmp_path, tmp_path, 2, version=version)) == {"A.vi", "B.vi"}
    with pytest.raises(ValueError, match="different parser"):
        read_checkpoint(tmp_path, tmp_path, tmp_path, 2, version={"parser": "parser2"})
    with pytest.raises(ValueError, match="different inputs"):
        read_checkpoint(tmp_path, tmp_path, tmp_path, 2, extra_vilib_root=tmp_path, version=version)


class FakeClient:
    def __init__(self, *, labview_output: float = 32.0):
        self.close_calls = 0
        self.restart_count = 2
        self.last_restart_reason = "test restart"
        self.run_calls: list[tuple] = []
        self.labview_output = labview_output

    def close(self) -> None:
        self.close_calls += 1

    def run_vi(self, vi_path, inputs, outputs, *, timeout_seconds=None):
        self.run_calls.append((Path(vi_path), dict(inputs), list(outputs), timeout_seconds))
        return {outputs[0]: self.labview_output}


class FakeProvider:
    def __init__(self, vi_path: Path | None = None, *, error: Exception | None = None):
        self.vi_path = vi_path
        self.error = error
        self.calls = 0
        self.paths: list[Path] = []

    def extract(self, request):
        self.calls += 1
        self.paths.append(request.vi_path.resolve())
        if self.error is not None:
            raise self.error
        if self.vi_path is not None:
            assert request.vi_path.resolve() == self.vi_path.resolve()
        return ExtractionArtifact.advisor(
            request.vi_path,
            pseudo_code=GOOD_PSEUDO,
            subvi_info="Inputs:\n  Celsius (Double)\nOutputs:\n  Fahrenheit (Double)\n",
        )


class FakePipeline:
    def __init__(self, output_dir: Path, *, mismatch: bool = False):
        self.output_dir = output_dir
        self.mismatch = mismatch
        self.calls: list[dict] = []

    def run(self, vi_path: Path, **kwargs):
        self.calls.append(dict(kwargs))
        module_path = self.output_dir / "vi_modules" / "C_to_F.py"
        module_path.parent.mkdir(parents=True, exist_ok=True)
        offset = 33.0 if self.mismatch else 32.0
        module_path.write_text(
            "def C_to_F(celsius):\n"
            f"    return celsius * 0.0 + {offset}\n",
            encoding="utf-8",
        )
        ir_path = self.output_dir / "ir" / "C_to_F.json"
        ir_path.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text("{}\n", encoding="utf-8")
        return SingleVIResult(
            vi_path=str(vi_path),
            vi_name=vi_path.stem,
            ast_ops=4,
            source_file=str(module_path),
            validation={
                "ir_file": str(ir_path),
                "syntax_ok": True,
                "lowering_status": "SUCCESS",
                "degraded": False,
            },
            steps=["1.1 extract", "1.2 parse", "1.8 ir_ast", "1.9 codegen"],
        )


class DegradedPipeline:
    def __init__(self, output_dir: Path):
        self.output_dir = output_dir

    def run(self, vi_path: Path, **_kwargs):
        module_path = self.output_dir / "vi_modules" / "degraded.py"
        module_path.parent.mkdir(parents=True, exist_ok=True)
        module_path.write_text(
            "def degraded():\n    raise NotImplementedError('UNLOWERED')\n",
            encoding="utf-8",
        )
        return SingleVIResult(
            vi_path=str(vi_path),
            vi_name=vi_path.stem,
            source_file=str(module_path),
            validation={
                "syntax_ok": True,
                "lowering_status": "DEGRADED",
                "degraded": True,
            },
            steps=["1.1 extract", "1.2 parse", "1.9 codegen"],
        )


class RaisingClient(FakeClient):
    def run_vi(self, vi_path, inputs, outputs, *, timeout_seconds=None):
        raise RuntimeError("LabVIEW unavailable")


def _sample(
    *,
    behavior: bool = False,
    relative_path: str = "Controls/C to F.vi",
    expected_capability: str = "convert",
) -> dict:
    row = {
        "relative_path": relative_path,
        "name": Path(relative_path).name,
        "tier": 0,
        "category": "numeric",
        "expected_capability": expected_capability,
    }
    if behavior:
        row["behavior"] = {
            "function": "C_to_F",
            "outputs": ["Fahrenheit"],
            "cases": [{"Celsius": 0.0}],
            "timeout_seconds": 5.0,
        }
    return row


def test_sample_id_uses_relative_path_not_only_basename():
    first = sample_id("A/Common.vi")
    second = sample_id("B/Common.vi")
    assert first != second
    assert first.startswith("common-")
    assert second.startswith("common-")


def test_discovery_is_deterministic_and_uses_portable_relative_paths(tmp_path: Path):
    for relative in ("Controls/C to F.vi", "Arrays/Build Array.vi", "Arrays/Z Array.vi"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")

    first = discover_manifest(tmp_path, max_per_category=1)
    second = discover_manifest(tmp_path, max_per_category=1)
    assert first == second
    assert all("path" not in sample for sample in first["selected"])
    assert all(sample["id"] == sample_id(sample["relative_path"]) for sample in first["selected"])


def test_committed_corpus_loads_and_filters_tiers():
    corpus_path = Path(__file__).parent / "fixtures" / "ni_examples" / "corpus.json"
    corpus = load_corpus(corpus_path)
    tier_zero = select_samples(corpus, tiers={0}, limit=2)
    assert len(tier_zero) == 2
    assert all(sample["tier"] == 0 for sample in tier_zero)
    assert all(sample["id"] for sample in tier_zero)


def test_committed_corpus_covers_all_supported_categories():
    corpus_path = Path(__file__).parent / "fixtures" / "ni_examples" / "corpus.json"
    corpus = load_corpus(corpus_path)
    samples = select_samples(corpus)
    categories = {sample["category"] for sample in samples}
    expected_categories = {
        "numeric",
        "string_path",
        "array",
        "boolean",
        "comparison",
        "cluster",
        "collections",
        "control_flow",
        "state",
        "file_io_waveform",
        "application_control_scripting",
    }
    assert expected_categories.issubset(categories)
    assert len(samples) == 23


def test_runner_extracts_once_replays_offline_and_resumes(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient()
    provider = FakeProvider(vi_path)
    pipeline = FakePipeline(tmp_path / "unused")

    runner = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=lambda sample_dir, _agent: (
            setattr(pipeline, "output_dir", sample_dir) or pipeline
        ),
    )
    summary = runner.run([_sample()])

    assert provider.calls == 1
    assert client.close_calls == 1
    assert summary["restart_count"] == 2
    assert summary["last_restart_reason"] == "test restart"
    assert summary["expectations"] == {"met": 1, "unmet": 0}
    assert pipeline.calls[0]["use_fixture"] is True
    assert pipeline.calls[0]["pseudo"] == GOOD_PSEUDO
    sample = summary["samples"][0]
    assert sample["status"] == "passed"
    assert Path(sample["extraction"]["artifact_file"]).is_file()
    assert Path(sample["output_dir"]).name == sample_id("Controls/C to F.vi")

    resumed_client = FakeClient()
    resumed_provider = FakeProvider(vi_path)
    resumed = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: resumed_client,
        provider_factory=lambda _client: resumed_provider,
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir),
    ).run([_sample()], resume=True)
    assert resumed_provider.calls == 0
    assert resumed_client.close_calls == 1
    assert resumed["samples"][0]["resumed"] is True


def test_behavior_mismatch_is_separate_from_pipeline_success(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient(labview_output=32.0)
    provider = FakeProvider(vi_path)

    summary = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir, mismatch=True),
    ).run([_sample(behavior=True, expected_capability="convert_and_compare")])

    sample = summary["samples"][0]
    assert sample["pipeline"]["syntax_ok"] is True
    assert sample["pipeline"]["lowering_status"] == "SUCCESS"
    assert sample["behavior"]["status"] == "mismatch"
    assert sample["behavior"]["all_match"] is False
    assert summary_exit_code(summary) == 2


def test_extraction_exception_skips_pipeline_and_behavior(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient()
    provider = FakeProvider(error=RuntimeError("Advisor failed"))
    pipeline_calls = 0

    def make_pipeline(_sample_dir, _agent):
        nonlocal pipeline_calls
        pipeline_calls += 1
        raise AssertionError("pipeline must not be created after extraction failure")

    summary = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=make_pipeline,
    ).run([_sample(behavior=True, expected_capability="convert_and_compare")])

    result = summary["samples"][0]
    assert result["status"] == "failed"
    assert result["extraction"]["error_codes"] == ["ADVISOR_PROVIDER_EXCEPTION"]
    assert result["pipeline"] == {"attempted": False}
    assert result["behavior"]["status"] == "not_configured"
    assert pipeline_calls == 0
    assert client.run_calls == []
    assert summary_exit_code(summary) == 1


def test_duplicate_basenames_use_isolated_sample_directories(tmp_path: Path):
    examples = tmp_path / "examples"
    samples = [
        _sample(relative_path="A/Common.vi"),
        _sample(relative_path="B/Common.vi"),
    ]
    for sample in samples:
        path = examples / sample["relative_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    client = FakeClient()
    provider = FakeProvider()
    pipeline_dirs: list[Path] = []

    def make_pipeline(sample_dir, _agent):
        pipeline_dirs.append(sample_dir)
        return FakePipeline(sample_dir)

    summary = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=make_pipeline,
    ).run(samples)

    assert len(set(pipeline_dirs)) == 2
    assert {path.name for path in pipeline_dirs} == {
        sample_id("A/Common.vi"),
        sample_id("B/Common.vi"),
    }
    assert provider.calls == 2
    assert client.close_calls == 1
    assert summary["statuses"] == {"passed": 2}


def test_degraded_result_has_optional_strict_exit_code(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient()
    provider = FakeProvider(vi_path)

    summary = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=lambda sample_dir, _agent: DegradedPipeline(sample_dir),
    ).run(
        [
            _sample(
                behavior=True,
                expected_capability="convert_or_honest_degrade",
            )
        ]
    )

    result = summary["samples"][0]
    assert result["status"] == "degraded"
    assert result["behavior"]["status"] == "skipped"
    assert result["expectation"]["met"] is True
    assert summary_exit_code(summary) == 0
    assert summary_exit_code(summary, fail_on_degraded=True) == 1


def test_runner_accumulates_and_exports_sdk_bundle(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient()
    provider = FakeProvider(vi_path)

    runner = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=lambda sample_dir, _agent, sdk: FakePipeline(sample_dir),
    )
    summary = runner.run([_sample()])

    assert "sdk_totals" in summary
    sdk_dir = tmp_path / "out" / "sdk"
    assert sdk_dir.is_dir()
    assert (sdk_dir / "subvi_signatures.json").is_file()
    assert (sdk_dir / "enums.py").is_file()
    assert (sdk_dir / "dataclasses.py").is_file()
    assert (sdk_dir / "helpers.py").is_file()


def test_expanded_category_rules_support_new_domains(tmp_path: Path):
    sample_files = [
        "Booleans/Boolean Functions.vi",
        "Comparison/Comparison Functions.vi",
        "Collections/Map Collection - Word Counting.vi",
    ]
    for relative in sample_files:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")

    manifest = discover_manifest(tmp_path, max_per_category=1)
    categories = {sample["category"] for sample in manifest["selected"]}
    assert "boolean" in categories or "comparison" in categories or "collections" in categories


def test_required_shift_register_capability_rejects_degradation():
    summary = {
        "samples": [
            {
                "status": "degraded",
                "expected_capability": "shift_register",
                "behavior": {"status": "not_configured"},
            }
        ]
    }
    assert summary_exit_code(summary) == 1


def test_behavior_infrastructure_error_has_exit_code_one(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = RaisingClient()
    provider = FakeProvider(vi_path)

    summary = NiAdvisorValidationRunner(
        examples_root=examples,
        output_dir=tmp_path / "out",
        client_factory=lambda: client,
        provider_factory=lambda _client: provider,
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir),
    ).run([_sample(behavior=True, expected_capability="convert_and_compare")])

    result = summary["samples"][0]
    assert result["status"] == "failed"
    assert result["behavior"]["status"] == "infrastructure_error"
    assert "LabVIEW unavailable" in result["behavior"]["error"]
    assert summary_exit_code(summary) == 1


def test_real_ni_pipeline_shares_one_task_without_loading_ai(tmp_path, monkeypatch):
    from lv_trans.ai.client import AiConfig
    from lv_trans.application.context import TaskEndedError
    import pytest
    monkeypatch.setattr(AiConfig, 'load', lambda *a, **k: pytest.fail('disabled NI task must not load AI'))
    examples = tmp_path / 'examples'
    rows = [_sample(), _sample(relative_path='Controls/Other.vi')]
    for row in rows:
        vi = examples / row['relative_path']; vi.parent.mkdir(parents=True, exist_ok=True); vi.write_bytes(b'fixture')
    client, provider = FakeClient(), FakeProvider()
    runner = NiAdvisorValidationRunner(examples_root=examples, output_dir=tmp_path / 'out',
        client_factory=lambda: client, provider_factory=lambda c: provider)
    seen = []
    factory = runner.pipeline_factory
    def capture(*args):
        pipeline = factory(*args); seen.append(pipeline); return pipeline
    runner.pipeline_factory = capture
    result = runner.run(rows)
    assert result['selected_count'] == 2 and provider.calls == 2 and client.close_calls == 1
    assert len(seen) == 2
    assert all(p._application.context is runner._application.context for p in seen)
    assert all(p._ai_runtime is runner._application.model_runtime for p in seen)
    counts = runner._application.context.ledger.observation()
    assert counts['stage_attempt'] >= 6 and counts['model_call'] == counts['http_attempt'] == 0
    assert runner._application.context.owner_resources.observation().unsupported == 1
    with pytest.raises(TaskEndedError): runner._application.context.scope.begin('tool_call')


def test_ni_pipeline_internal_type_error_does_not_repeat_factory(tmp_path):
    examples = tmp_path / 'examples'; vi = examples / 'Controls/C to F.vi'
    vi.parent.mkdir(parents=True); vi.write_bytes(b'fixture')
    calls = []
    def factory(sample_dir, agent, sdk=None):
        calls.append((sample_dir, agent, sdk)); raise TypeError('internal factory failure')
    runner = NiAdvisorValidationRunner(examples_root=examples, output_dir=tmp_path / 'out',
        client_factory=FakeClient, provider_factory=lambda c: FakeProvider(), pipeline_factory=factory)
    result = runner.run([_sample()])
    assert len(calls) == 1 and result['statuses'] == {'failed': 1}
    assert 'internal factory failure' in result['samples'][0]['pipeline']['errors'][0]


@pytest.mark.parametrize('arity', [2, 3])
def test_legacy_ni_factory_real_single_keeps_capture_and_shares_task(tmp_path, monkeypatch, arity):
    from lv_trans.ai.client import AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    captures, seen = [], []
    def load(cls, *args, **kwargs):
        captures.append(True)
        return AiConfig(enabled=False)
    monkeypatch.setattr(AiConfig, 'load', classmethod(load))
    examples = tmp_path / 'examples'; vi = examples / 'Controls/C to F.vi'
    vi.parent.mkdir(parents=True); vi.write_bytes(b'fixture')
    def create(sample_dir, agent, sdk=None):
        value = SingleVIPipeline(output_dir=sample_dir, agent=agent, sdk=sdk, use_ai=False)
        seen.append((value, value._ai_runtime, value._ai_client))
        return value
    factory = (lambda sample_dir, agent: create(sample_dir, agent)) if arity == 2 else create
    runner = NiAdvisorValidationRunner(examples_root=examples, output_dir=tmp_path / 'out',
        client_factory=FakeClient, provider_factory=lambda c: FakeProvider(), pipeline_factory=factory)
    summary = runner.run([_sample()])
    assert len(seen) == len(captures) == 1
    value, runtime, client = seen[0]
    assert value._ai_runtime is runtime and value._ai_client is client
    assert value._application.context is runner._application.context
    assert runtime.client.gateway.execution_context is runner._application.context
    pipeline = summary['samples'][0]['pipeline']
    assert pipeline['lowering_status'] != 'FAILED' and pipeline['parse_ok'] is True
    assert runner._application.context.ledger.observation()['stage_attempt'] >= 3


@pytest.mark.parametrize("reference, generated", [
    (True, 1), (2 ** 53, 2 ** 53 + 1), (float("inf"), float("inf")),
])
def test_ni_behavior_comparison_rejects_false_identity(tmp_path: Path, monkeypatch, reference, generated):
    from lv_trans.validation import behavior

    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient(labview_output=reference)
    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: lambda celsius: generated)
    summary = NiAdvisorValidationRunner(
        examples_root=examples, output_dir=tmp_path / "out",
        client_factory=lambda: client, provider_factory=lambda _client: FakeProvider(vi_path),
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir),
    ).run([_sample(behavior=True, expected_capability="convert_and_compare")])
    result = summary["samples"][0]
    assert result["status"] == "passed"  # Pipeline success stays separate.
    assert result["behavior"]["status"] == "mismatch"
    assert result["behavior"]["all_match"] is False
    assert summary["expectations"] == {"met": 0, "unmet": 1}
    assert summary_exit_code(summary) == 2 and len(client.run_calls) == 1


@pytest.mark.parametrize("field, value", [
    ("function", 1), ("outputs", [1]), ("outputs", []),
    ("cases", [[("Celsius", 0.0)]]), ("cases", None),
    ("rel_tol", True), ("abs_tol", float("inf")),
])
def test_ni_behavior_configuration_is_not_coerced_before_preflight(
        tmp_path: Path, monkeypatch, field, value):
    from lv_trans.validation import behavior

    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    client = FakeClient()
    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: pytest.fail("invalid NI comparison loaded code"))
    sample = _sample(behavior=True, expected_capability="convert_and_compare")
    sample["behavior"][field] = value
    summary = NiAdvisorValidationRunner(
        examples_root=examples, output_dir=tmp_path / "out",
        client_factory=lambda: client, provider_factory=lambda _client: FakeProvider(vi_path),
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir),
    ).run([sample])
    result = summary["samples"][0]
    assert result["status"] == "failed"
    assert result["behavior"]["status"] == "infrastructure_error"
    assert "ValueError:" in result["behavior"]["error"]
    assert client.run_calls == [] and summary_exit_code(summary) == 1


@pytest.mark.parametrize("request_kind", [
    "configured", "none", "false", "empty", "missing", "failed", "negative",
])
def test_ni_resume_cannot_reuse_behavior_pass_without_revalidation(tmp_path: Path, monkeypatch, request_kind):
    import json
    from lv_trans.validation import behavior

    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    output = tmp_path / "out"
    sample = _sample(behavior=True, expected_capability="convert")
    initial = NiAdvisorValidationRunner(
        examples_root=examples, output_dir=output,
        client_factory=FakeClient, provider_factory=lambda _client: FakeProvider(vi_path),
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir),
    ).run([sample])
    assert initial["samples"][0]["behavior"]["status"] == "passed"
    path = output / "samples" / sample_id(sample["relative_path"]) / "result.json"
    cached = json.loads(path.read_text(encoding="utf-8"))
    if request_kind == "failed":
        cached["status"] = "failed"
    if request_kind == "negative":
        cached["behavior"]["status"] = "mismatch"
        cached["behavior"]["all_match"] = False
    path.write_text(json.dumps(cached), encoding="utf-8")
    before = path.read_bytes()
    sample["expected_capability"] = "convert_and_compare"
    monkeypatch.setattr(behavior, "load_generated_function",
                        lambda *args: pytest.fail("resume loaded comparison code"))
    if request_kind in {"none", "false", "empty"}:
        sample["behavior"] = {"none": None, "false": False, "empty": {}}[request_kind]
    if request_kind == "missing":
        del sample["behavior"]
    client, provider = FakeClient(), FakeProvider(vi_path)
    resumed = NiAdvisorValidationRunner(
        examples_root=examples, output_dir=output,
        client_factory=lambda: client, provider_factory=lambda _client: provider,
        pipeline_factory=lambda *args: pytest.fail("resume reran pipeline"),
    ).run([sample], resume=True)
    result = resumed["samples"][0]
    assert result["expected_capability"] == "convert_and_compare"
    assert result["resumed"] is True and result["behavior_eligible"] is False
    assert result["status"] == ("failed" if request_kind == "failed" else "degraded")
    assert result["behavior"] == {"status": "skipped", "reason": "cached_behavior_requires_revalidation"}
    assert result["cached_behavior_status"] == ("mismatch" if request_kind == "negative" else "passed")
    assert resumed["expectations"] == {"met": 0, "unmet": 1}
    assert summary_exit_code(resumed) == 1
    assert provider.calls == 0 and client.run_calls == [] and client.close_calls == 1
    assert path.read_bytes() == before


def test_ni_force_explicitly_revalidates_behavior(tmp_path: Path):
    examples = tmp_path / "examples"
    vi_path = examples / "Controls" / "C to F.vi"
    vi_path.parent.mkdir(parents=True)
    vi_path.write_bytes(b"fixture")
    provider, client = FakeProvider(vi_path), FakeClient()
    runner = NiAdvisorValidationRunner(
        examples_root=examples, output_dir=tmp_path / "out",
        client_factory=lambda: client, provider_factory=lambda _client: provider,
        pipeline_factory=lambda sample_dir, _agent: FakePipeline(sample_dir),
    )
    sample = _sample(behavior=True, expected_capability="convert_and_compare")
    runner.run([sample])
    again = runner.run([sample], resume=True, force=True)
    assert again["samples"][0]["behavior"]["status"] == "passed"
    assert again["samples"][0]["resumed"] is False
    assert provider.calls == 2 and len(client.run_calls) == 2


def _summary_adapter_runner(tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail('legacy host factory used by summary projection test')
    return NiAdvisorValidationRunner(
        examples_root=tmp_path / 'examples', output_dir=tmp_path / 'out',
        client_factory=forbidden, provider_factory=forbidden, pipeline_factory=forbidden)


@pytest.mark.parametrize('emit_c', [False, True])
@pytest.mark.parametrize('report_kind', ['counts', 'opaque'])
def test_ni_summary_explicit_adapter_preserves_report_without_proof(tmp_path, monkeypatch, emit_c, report_kind):
    from lv_trans.composition import conversion
    from lv_trans.contracts.targets import TargetLanguage

    class Opaque:
        def __bool__(self):
            raise AssertionError('summary value truthiness read')
        def __iter__(self):
            raise AssertionError('summary value iterated')
        def __getitem__(self, key):
            raise AssertionError('summary value indexed')
    opaque = Opaque()
    report = ({'schema_version': 1, 'selected_count': 42, 'statuses': {'success': 42},
               'behavior_statuses': {'passed': 42}, 'samples': []} if report_kind == 'counts' else
              {'statuses': opaque, 'samples': opaque, 'validation': opaque, 'items': opaque})
    before = report.copy()
    runner = _summary_adapter_runner(tmp_path)
    samples, calls = [{'id': 'selected'}], []
    def legacy(value, **kwargs):
        calls.append((value, kwargs))
        return report
    monkeypatch.setattr(runner, '_run_legacy', legacy)
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    assert runner.run(samples, resume=True, force=True, run_exec=True, emit_c=emit_c) is report
    assert len(calls) == 1 and calls[0][0] is samples
    assert calls[0][1] == {'resume': True, 'force': True, 'run_exec': True, 'emit_c': emit_c}
    assert report == before and all(report[key] is value for key, value in before.items())
    app = runner._application
    assert app.last_request.options.target is TargetLanguage.PYTHON
    assert [target.value for target in app.last_request.targets] == (['python', 'c'] if emit_c else ['python'])
    outcome = app.last_outcome
    assert all(target.status == 'degraded' for target in outcome.targets)
    assert all(check.state == 'not_run' for target in outcome.targets for check in target.checks)
    assert [item.code for item in outcome.diagnostics] == ['unsupported_internal_projection']
    assert not outcome.candidates and not outcome.stages
    assert app.context.ledger._terminal


@pytest.mark.parametrize('emit_c', [False, True])
@pytest.mark.parametrize('child_status', ['success', 'failed', 'cancelled', 'degraded', 'not_implemented'])
def test_ni_summary_explicit_adapter_preserves_descendant_facts(tmp_path, monkeypatch, emit_c, child_status):
    from dataclasses import replace
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import CandidateArtifactRef, CheckObservation, StageResult, TargetResult
    from lv_trans.contracts.targets import TargetLanguage

    generic = conversion.project_outcome
    runner = _summary_adapter_runner(tmp_path)
    report = {'statuses': {'success': 999}, 'samples': []}
    monkeypatch.setattr(runner, '_run_legacy', lambda *a, **k: report)
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    assert runner.run([], emit_c=emit_c) is report
    app = runner._application
    checks = tuple(CheckObservation(kind, state, 'child evidence') for kind, state in zip(
        ('syntax', 'execute', 'compile', 'equivalence'), ('passed', 'failed', 'not_run', 'not_implemented')))
    refs = tuple(CandidateArtifactRef('one.' + target.value, 'candidate', target, 'codegen', None)
                 for target in (TargetLanguage.PYTHON, TargetLanguage.C))
    child = replace(app.last_outcome,
        targets=tuple(TargetResult(target, child_status, checks) for target in (TargetLanguage.PYTHON, TargetLanguage.C)),
        diagnostics=(), candidates=refs)
    stages = (StageResult('codegen', 'degraded', 1, (), ()),)
    observed = runner._project_summary_result(app.last_request, report, stages, (child, child))
    assert observed == generic(app.last_request, report, stages, (child, child))
    expected = child_status if child_status in ('failed', 'cancelled') else 'degraded'
    assert all(target.status == expected for target in observed.targets)
    assert all(tuple(check.state for check in target.checks) ==
               ('passed', 'failed', 'not_run', 'not_implemented') for target in observed.targets)
    assert all(check.evidence_ref is None for target in observed.targets for check in target.checks)
    assert observed.stages == stages
    assert observed.candidates == (refs if emit_c else refs[:1])
    assert [item.code for item in observed.diagnostics] == ['unsupported_internal_projection']


@pytest.mark.parametrize('emit_c', [False, True])
@pytest.mark.parametrize('damage', ['none', 'list', 'namespace'])
def test_ni_summary_explicit_adapter_wrong_nominal_keeps_public_return_once(tmp_path, monkeypatch, emit_c, damage):
    from types import SimpleNamespace
    from lv_trans.composition import conversion

    value = {'none': None, 'list': [], 'namespace': SimpleNamespace(statuses={'success': 1})}[damage]
    runner = _summary_adapter_runner(tmp_path)
    calls = []
    monkeypatch.setattr(runner, '_run_legacy', lambda *a, **k: calls.append(k) or value)
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    assert runner.run([], emit_c=emit_c) is value and len(calls) == 1
    outcome = runner._application.last_outcome
    assert all(target.status == 'not_implemented' for target in outcome.targets)
    assert [item.code for item in outcome.diagnostics] == ['unsupported_internal_projection']
    assert not outcome.candidates
    assert runner._application.context.ledger._terminal


@pytest.mark.parametrize('emit_c', [False, True])
def test_ni_summary_explicit_adapter_callback_exception_seals_without_retry(tmp_path, monkeypatch, emit_c):
    runner = _summary_adapter_runner(tmp_path)
    calls = []
    failure = RuntimeError('legacy callback failed')
    def legacy(*args, **kwargs):
        calls.append(kwargs)
        raise failure
    monkeypatch.setattr(runner, '_run_legacy', legacy)
    with pytest.raises(RuntimeError) as raised:
        runner.run([], emit_c=emit_c)
    assert raised.value is failure and len(calls) == 1
    assert runner._application.context.ledger._terminal


@pytest.mark.parametrize('damage', ['c_only', 'reverse', 'extract', 'validate'])
def test_ni_summary_explicit_adapter_rejects_other_requests(tmp_path, monkeypatch, damage):
    from dataclasses import replace
    from lv_trans.contracts.errors import InternalContractError
    from lv_trans.contracts.targets import TargetLanguage

    runner = _summary_adapter_runner(tmp_path)
    report = {'samples': []}
    monkeypatch.setattr(runner, '_run_legacy', lambda *a, **k: report)
    assert runner.run([]) is report
    request = runner._application.last_request
    if damage == 'c_only':
        request = replace(request, targets=(TargetLanguage.C,))
    elif damage == 'reverse':
        request = replace(request, targets=(TargetLanguage.C, TargetLanguage.PYTHON))
    else:
        request = replace(request, operation=damage)
    with pytest.raises(InternalContractError):
        runner._project_summary_result(request, report, ())


@pytest.mark.parametrize("arity", ["default", 2, 3])
@pytest.mark.parametrize("emit_c", [False, True])
def test_ni_native_single_borrows_root_banks_on_python_and_c_admission_failure(tmp_path, monkeypatch, arity, emit_c):
    from lv_trans.ai.client import AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    monkeypatch.setattr(AiConfig, "load", lambda *a, **k: pytest.fail("captured runtime was reloaded"))
    examples = tmp_path / "examples"
    vi = examples / "Controls/C to F.vi"
    vi.parent.mkdir(parents=True)
    vi.write_bytes(b"fixture")
    client, provider = FakeClient(), FakeProvider()
    seen, observations = [], []
    runner = NiAdvisorValidationRunner(examples_root=examples, output_dir=tmp_path / "out",
        client_factory=lambda: client, provider_factory=lambda unused: provider)
    if arity != "default":
        def create(sample_dir, agent, sdk=None):
            pipeline = SingleVIPipeline(output_dir=sample_dir, agent=agent, sdk=sdk,
                use_ai=False, ai_runtime=runner._application.model_runtime)
            seen.append((pipeline, pipeline._ai_runtime, pipeline._ai_client))
            return pipeline
        runner.pipeline_factory = (lambda sample_dir, agent: create(sample_dir, agent)) if arity == 2 else create
    else:
        original = runner.pipeline_factory
        def create(*args):
            pipeline = original(*args)
            seen.append((pipeline, pipeline._ai_runtime, pipeline._ai_client))
            return pipeline
        runner.pipeline_factory = create
    original_run = SingleVIPipeline.run
    def observe(pipeline, *args, **kwargs):
        parent, child = runner._application, pipeline._application
        assert child.context is parent.context
        for name in ("stage_results", "stage_attempts", "dependency_attempts",
                     "facts_pool", "generated_materials", "outcomes"):
            assert getattr(child, name) is getattr(parent, name)
        session = child.facts_pool._session(child.context)
        generated = child.generated_materials._session(child.context)
        assert session is parent.facts_pool._session(parent.context) and session is not None
        assert generated is parent.generated_materials._session(parent.context) and generated is not None
        observations.append((session, generated))
        if emit_c:
            assert kwargs["emit_c"] is True
            # Inspect the C handoff before code generation; real C execution uses
            # the separate owned-resource qualification, not this strict layer.
            raise RuntimeError("controlled C admission failure before generation")
        return original_run(pipeline, *args, **kwargs)
    monkeypatch.setattr(SingleVIPipeline, "run", observe)
    report = runner.run([_sample(), dict(_sample(), id="same-vi-second-producer")], emit_c=emit_c)
    assert report["selected_count"] == len(seen) == len(observations) == 2
    pipeline, runtime, model = seen[0]
    assert pipeline._ai_runtime is runtime and pipeline._ai_client is model
    assert client.close_calls == 1 and provider.calls == 2 and client.run_calls == []
    parent = runner._application
    assert len(parent.stage_attempts) == len(parent.stage_results) >= (2 if emit_c else 4)
    if emit_c:
        assert report["statuses"] == {"failed": 2}
        assert "controlled C admission failure" in report["samples"][0]["pipeline"]["errors"][0]
    assert parent.last_stage_attempts == tuple(parent.stage_attempts)
    assert all(item.callback_exited and item.ledger_finish_succeeded for item in parent.stage_attempts)
    assert all(not facts.entries and not generated.entries for facts, generated in observations)
    if not emit_c:
        assert parent.facts_pool.last_observation.hits >= 1
    assert parent.facts_pool._session(parent.context) is None
    assert parent.generated_materials._session(parent.context) is None
