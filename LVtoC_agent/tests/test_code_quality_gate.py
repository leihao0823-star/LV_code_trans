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


def test_quality_gate_accepts_verified_improvement_and_writes_report():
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

        assert result.accepted_optimization
        assert "UNLOWERED" not in result.source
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
