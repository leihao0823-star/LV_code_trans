import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from lv_trans.agents.contracts import (
    AgentTaskContext,
    AggregateItem,
    ArtifactRef,
    RunAggregate,
    sha256_text,
)
from lv_trans.patch import CodePatch, PatchApplyError, PatchKind, PatchPlan, apply_patches


def test_artifact_ref_and_context_are_json_serializable():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "artifact.json"
        path.write_text('{"ok": true}', encoding="utf-8")
        artifact = ArtifactRef.from_path(path, schema="test")
        context = AgentTaskContext(
            run_id="run-1",
            task_id="task-1",
            authorized_roots=(folder,),
        )

        payload = json.loads(context.to_json())
        assert payload["run_id"] == "run-1"
        assert artifact.sha256
        assert artifact.schema == "test"
        assert artifact.bytes == path.stat().st_size


def test_patch_plan_checks_baseline_uniqueness_and_line_budget():
    source = "def demo():\n    value = 1\n    return value\n"
    plan = PatchPlan(
        vi_path="Demo.vi",
        baseline_sha256=sha256_text(source),
        max_changed_lines=2,
        patches=[
            CodePatch(
                kind=PatchKind.REPLACE_NODE,
                target="value = 1",
                content="value = 2",
            )
        ],
    )
    assert "value = 2" in apply_patches(source, plan)

    duplicate = source + "# value = 1\n"
    with pytest.raises(PatchApplyError, match="baseline hash"):
        apply_patches(duplicate, plan)

    ambiguous = PatchPlan(
        vi_path="Demo.vi",
        baseline_sha256=sha256_text(duplicate),
        patches=[
            CodePatch(
                kind=PatchKind.REPLACE_NODE,
                target="value = 1",
                content="value = 2",
            )
        ],
    )
    with pytest.raises(PatchApplyError, match="exactly once"):
        apply_patches(duplicate, ambiguous)


def test_model_context_rendering_is_bounded_and_side_effect_free():
    aggregate = RunAggregate(
        total=2,
        succeeded=2,
        items=[
            AggregateItem(
                vi_path="A.vi",
                status="succeeded",
                summary="a" * 200,
            ),
            AggregateItem(
                vi_path="B.vi",
                status="succeeded",
                summary="b" * 200,
            ),
        ],
    )

    first = aggregate.model_text(max_chars=180)
    second = aggregate.model_text(max_chars=180)

    assert first == second
    assert len(first) <= 180
    assert aggregate.omitted_results == 0
