from pathlib import Path
from tempfile import TemporaryDirectory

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
