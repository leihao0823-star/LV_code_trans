"""Target proof and mode policy regressions; no compiler or runtime required."""
from copy import deepcopy

import pytest

from lv_trans.artifacts import ArtifactProof, artifact_accepted, reduce_artifact


def _artifact(tmp_path, target="python"):
    source = tmp_path / ("module.py" if target == "python" else "module.c")
    source.write_text("source", encoding="utf-8")
    result = {"generated": True, "source_file": str(source), "contract": {"status": "passed"},
              "syntax": "passed", "lowering": "SUCCESS", "compile": "not_run",
              "runtime": "not_run", "behavior": "not_verified", "readability": {"states": {"status": "failed"}}}
    if target == "c":
        header = tmp_path / "module.h"
        header.write_text("header", encoding="utf-8")
        result["header_file"] = str(header)
    return result


@pytest.mark.parametrize("stage", ["contract", "syntax", "lowering", "compile", "runtime", "behavior"])
def test_explicit_failure_wins(tmp_path, stage):
    data = _artifact(tmp_path)
    data[stage] = {"status": "failed"}
    proof = reduce_artifact("python", data)
    assert proof["status"] == "failed"
    assert stage + "_failed" in proof["reasons"]


def test_mirror_is_output_only_and_input_unchanged(tmp_path):
    data = _artifact(tmp_path)
    original = deepcopy(data)
    proof = ArtifactProof.from_dict("python", data).to_dict()
    assert proof["status"] == "succeeded"
    assert proof["readability"]["states"]["status"] == "succeeded"
    assert data == original


@pytest.mark.parametrize("mode,accepted", [("dev", True), ("ci", False), ("release", False)])
def test_c_uncompiled_is_not_verified_under_all_modes(tmp_path, mode, accepted):
    proof = reduce_artifact("c", _artifact(tmp_path, "c"))
    assert proof["status"] == "not_verified"
    assert artifact_accepted(proof["status"], mode) is accepted
    assert proof["status"] == "not_verified"


def test_missing_header_and_real_missing_source_fail(tmp_path):
    data = _artifact(tmp_path, "c")
    del data["header_file"]
    assert "artifact_header_missing" in reduce_artifact("c", data)["reasons"]
    data = _artifact(tmp_path)
    (tmp_path / "module.py").unlink()
    assert reduce_artifact("python", data)["status"] == "failed"
    assert reduce_artifact("python", data, check_files=False)["status"] == "succeeded"


def test_degradation_and_target_independence(tmp_path):
    python = _artifact(tmp_path)
    c = _artifact(tmp_path, "c")
    python["behavior"] = "failed"
    c["lowering"] = "DEGRADED"
    assert reduce_artifact("python", python)["status"] == "failed"
    assert reduce_artifact("c", c)["status"] == "degraded"


@pytest.mark.parametrize("stage", ["contract", "lowering", "syntax"])
def test_unknown_required_evidence_never_succeeds(tmp_path, stage):
    data = _artifact(tmp_path)
    data.pop(stage)
    assert reduce_artifact("python", data)["status"] == "not_verified"


def test_requested_behavior_must_be_verified(tmp_path):
    data = _artifact(tmp_path)
    data["require_behavior"] = True
    assert reduce_artifact("python", data)["status"] == "not_verified"
    data["behavior"] = "passed"
    assert reduce_artifact("python", data)["status"] == "succeeded"


def test_policy_rejects_unknown_mode():
    with pytest.raises(ValueError):
        artifact_accepted("succeeded", "guess")
    assert not artifact_accepted("failed", "dev")
