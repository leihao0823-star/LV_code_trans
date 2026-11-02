"""Source-neutral extraction provider policy tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.bridge.client import OperationCanceledError
from lv_trans.common.exceptions import ComTimeoutError
from lv_trans.extraction import (
    AdvisorExtractionProvider,
    AutoFallbackProvider,
    DualExtractionProvider,
    ExtractionArtifact,
    ExtractionRequest,
    LVGraphExtractionProvider,
)

FIXTURE = Path(__file__).parent / "fixtures" / "lvgraph" / "valid_numeric_wire.json"
GOOD_PSEUDO = (
    "from viscriptpy import *\n"
    'VI=vi.VI("Good.vi")\n'
    "main_diagram=VI.diagram\n"
    "ter_01=1.0\n"
)


class StaticProvider:
    def __init__(self, name: str, artifact: ExtractionArtifact):
        self.name = name
        self.artifact = artifact
        self.calls = 0

    def extract(self, request: ExtractionRequest) -> ExtractionArtifact:
        self.calls += 1
        return self.artifact


class FakeAdvisorClient:
    def __init__(self, *, subvi_error: Exception | None = None):
        self.calls: list[str] = []
        self.cancel_requested = False
        self.subvi_error = subvi_error

    def connect(self) -> None:
        self.calls.append("connect")

    def get_subvi_info(self, vi_path: Path, need_pic: bool) -> str:
        self.calls.append("subvi_info")
        if self.subvi_error:
            raise self.subvi_error
        return "Inputs:\n  x (Double)\nOutputs:\n  y (Double)\n"

    def get_vi_content(self, vi_path: Path, need_pic: bool) -> str:
        self.calls.append("content")
        return GOOD_PSEUDO


def _request(tmp_path: Path) -> ExtractionRequest:
    vi = tmp_path / "Good.vi"
    vi.write_bytes(b"fixture")
    return ExtractionRequest(vi_path=vi)


def _failure(vi_path: Path, provider: str, code: str) -> ExtractionArtifact:
    return ExtractionArtifact(
        vi_path=str(vi_path),
        provider=provider,
        ok=False,
        errors=[
            {
                "code": code,
                "message": code,
                "stage": "test",
                "fatal": True,
                "retryable": False,
            }
        ],
    )


def test_lvgraph_provider_validates_json_and_serializes_options(tmp_path: Path):
    request = _request(tmp_path)
    raw = FIXTURE.read_text(encoding="utf-8")
    received: list[str] = []

    def reader(actual_request: ExtractionRequest, options_json: str) -> str:
        assert actual_request == request
        received.append(options_json)
        return raw

    request = ExtractionRequest(
        vi_path=request.vi_path,
        options={"wires": True, "geometry": False},
    )
    artifact = LVGraphExtractionProvider(reader).extract(request)
    assert artifact.ok
    assert artifact.graph_schema_version == "0.1.0"
    assert received == ['{"geometry":false,"wires":true}']
    assert artifact.warnings[0]["code"] == "LVGRAPH_VI_PATH_MISMATCH"


def test_lvgraph_provider_preserves_validation_codes(tmp_path: Path):
    request = _request(tmp_path)
    artifact = LVGraphExtractionProvider(lambda *_: "not json").extract(request)
    assert not artifact.ok
    assert artifact.errors[0]["code"] == "LVGRAPH_INVALID_JSON"
    assert artifact.diagnostics["validation"]["valid"] is False


def test_lvgraph_provider_does_not_call_reader_for_missing_vi(tmp_path: Path):
    calls = []
    request = ExtractionRequest(tmp_path / "missing.vi")
    artifact = LVGraphExtractionProvider(lambda *_: calls.append(True) or "{}").extract(
        request
    )
    assert not artifact.ok
    assert artifact.errors[0]["code"] == "VI_NOT_FOUND"
    assert calls == []


def test_advisor_provider_preserves_legacy_call_order(tmp_path: Path):
    request = _request(tmp_path)
    client = FakeAdvisorClient()
    artifact = AdvisorExtractionProvider(client).extract(request)
    assert artifact.ok
    assert artifact.pseudo_code == GOOD_PSEUDO
    assert client.calls == ["connect", "subvi_info", "content"]


def test_advisor_subvi_timeout_is_nonfatal_when_content_succeeds(tmp_path: Path):
    request = _request(tmp_path)
    client = FakeAdvisorClient(subvi_error=ComTimeoutError("slow"))
    artifact = AdvisorExtractionProvider(client).extract(request)
    assert artifact.ok
    assert artifact.warnings[0]["code"] == "COM_TIMEOUT"
    assert client.calls == ["connect", "subvi_info", "content"]


@pytest.mark.parametrize("failure", [None, ComTimeoutError("slow"), OperationCanceledError("stop")])
def test_advisor_cancel_during_content_blocks_success_and_fallback(tmp_path: Path, failure):
    request = _request(tmp_path)

    class CancelingClient(FakeAdvisorClient):
        def get_vi_content(self, vi_path: Path, need_pic: bool) -> str:
            result = super().get_vi_content(vi_path, need_pic)
            self.cancel_requested = True
            if failure is not None:
                raise failure
            return result

    client = CancelingClient(subvi_error=ComTimeoutError("subvi slow"))
    fallback = StaticProvider(
        "lvgraph", ExtractionArtifact(vi_path=str(request.vi_path), provider="lvgraph", ok=True)
    )
    artifact = AutoFallbackProvider(AdvisorExtractionProvider(client), fallback).extract(request)
    assert not artifact.ok
    assert artifact.pseudo_code == ""
    assert sum(item["code"] == "CANCELED" for item in artifact.errors) == 1
    assert artifact.warnings[0]["code"] == "COM_TIMEOUT"
    assert client.calls == ["connect", "subvi_info", "content"]
    assert fallback.calls == 0
    assert not artifact.fallback_used


def test_advisor_cancel_during_postflight_blocks_success(tmp_path: Path, monkeypatch):
    from lv_trans.extraction import advisor_provider

    request = _request(tmp_path)
    client = FakeAdvisorClient()
    original = advisor_provider.check_after_extract

    def cancel_after_check(*args, **kwargs):
        result = original(*args, **kwargs)
        client.cancel_requested = True
        return result

    monkeypatch.setattr(advisor_provider, "check_after_extract", cancel_after_check)
    artifact = AdvisorExtractionProvider(client).extract(request)
    assert not artifact.ok
    assert artifact.pseudo_code == ""
    assert [item["code"] for item in artifact.errors] == ["CANCELED"]


def test_auto_fallback_records_both_attempts(tmp_path: Path):
    request = _request(tmp_path)
    primary = StaticProvider(
        "lvgraph", _failure(request.vi_path, "lvgraph", "LVGRAPH_INVALID_JSON")
    )
    fallback = StaticProvider(
        "advisor",
        ExtractionArtifact.advisor(request.vi_path, pseudo_code=GOOD_PSEUDO),
    )
    artifact = AutoFallbackProvider(primary, fallback).extract(request)
    assert artifact.ok
    assert artifact.provider == "advisor"
    assert artifact.fallback_used
    assert [attempt.provider for attempt in artifact.attempts] == [
        "lvgraph",
        "advisor",
    ]


def test_auto_does_not_fallback_after_cancel(tmp_path: Path):
    request = _request(tmp_path)
    primary = StaticProvider(
        "lvgraph", _failure(request.vi_path, "lvgraph", "CANCELED")
    )
    fallback = StaticProvider(
        "advisor",
        ExtractionArtifact.advisor(request.vi_path, pseudo_code=GOOD_PSEUDO),
    )
    artifact = AutoFallbackProvider(primary, fallback).extract(request)
    assert not artifact.ok
    assert fallback.calls == 0
    assert not artifact.fallback_used


def test_dual_selection_survives_comparator_failure(tmp_path: Path):
    request = _request(tmp_path)
    advisor = StaticProvider(
        "advisor",
        ExtractionArtifact.advisor(request.vi_path, pseudo_code=GOOD_PSEUDO),
    )
    graph = json.loads(FIXTURE.read_text(encoding="utf-8"))
    lvgraph = StaticProvider(
        "lvgraph",
        ExtractionArtifact.lvgraph(request.vi_path, graph=graph),
    )

    def broken_compare(*_):
        raise RuntimeError("comparison failed")

    artifact = DualExtractionProvider(
        advisor,
        lvgraph,
        selected_provider="advisor",
        compare=broken_compare,
    ).extract(request)
    assert artifact.provider == "advisor"
    assert len(artifact.attempts) == 2
    assert "comparison failed" in artifact.diagnostics["dual_comparison_error"]


@pytest.mark.parametrize("selected_provider", ["advisor", "lvgraph"])
@pytest.mark.parametrize("canceled_provider", ["advisor", "lvgraph"])
def test_dual_cancel_stops_extraction_before_selection_or_comparison(
    tmp_path: Path, selected_provider: str, canceled_provider: str
):
    request = _request(tmp_path)
    providers = [
        StaticProvider(name, _failure(request.vi_path, name, "CANCELED")
                       if name == canceled_provider else ExtractionArtifact(
                           vi_path=str(request.vi_path), provider=name, ok=True))
        for name in ("advisor", "lvgraph")
    ]
    comparisons = []
    artifact = DualExtractionProvider(
        *providers, selected_provider=selected_provider,
        compare=lambda *args: comparisons.append(args),
    ).extract(request)
    assert not artifact.ok
    assert artifact.provider == canceled_provider
    assert [item["code"] for item in artifact.errors] == ["CANCELED"]
    expected_calls = [1, 0 if canceled_provider == "advisor" else 1]
    assert [provider.calls for provider in providers] == expected_calls
    assert [attempt.provider for attempt in artifact.attempts] == [
        provider.name for provider in providers if provider.calls
    ]
    assert comparisons == []
