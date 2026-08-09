"""Advisor-only NI examples corpus and resumable runner tests."""

from __future__ import annotations

from pathlib import Path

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
