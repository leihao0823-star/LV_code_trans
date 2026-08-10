from lv_trans.agents.code_optimizer import CodeOptimizerAgent
from lv_trans.agents.code_reviewer import CodeReviewAgent
from lv_trans.agents.contracts import (
    AgentStatus,
    AgentTaskContext,
    CodeOptimizationRequest,
    CodeReviewRequest,
    ReviewVerdict,
    sha256_text,
)


class FakeClient:
    enabled = True

    def __init__(self, payload):
        self.payload = payload

    def chat_json(self, _system, _user):
        return self.payload


def _context():
    return AgentTaskContext(run_id="run", task_id="task")


def test_optimizer_applies_only_declared_bounded_patch():
    source = "def demo():\n    # UNLOWERED placeholder\n    return 1\n"
    client = FakeClient(
        {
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
    )
    result = CodeOptimizerAgent(client).optimize(
        CodeOptimizationRequest(
            context=_context(),
            vi_name="Demo",
            target="python",
            baseline_source=source,
            baseline_sha256=sha256_text(source),
        )
    )

    assert result.status == AgentStatus.SUCCEEDED
    assert "UNLOWERED" not in result.candidate_source
    assert result.changed_lines <= 2


def test_rules_reviewer_fails_concrete_generated_code_defects():
    result = CodeReviewAgent().review(
        CodeReviewRequest(
            context=_context(),
            vi_name="Demo",
            target="python",
            source="def demo():\n    ter_001 = None[0]\n",
        ),
        use_llm=False,
    )

    assert result.verdict == ReviewVerdict.FAIL
    codes = {finding.code for finding in result.findings}
    assert "terminal_residual" in codes
    assert "none_subscript" in codes
