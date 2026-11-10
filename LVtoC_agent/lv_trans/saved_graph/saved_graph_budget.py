"""Finite opt-in limits; never enlarge a caller's already bound task ledger."""

from ..contracts.budgets import BudgetPolicy, FiniteBudgetProfile


def saved_graph_budget_profile(max_nodes=512):
    if type(max_nodes) is not int or not 1 <= max_nodes <= 512:
        raise ValueError("Saved graph node budget must be between 1 and 512")
    identity = "saved-graph-workbench-v1-{}".format(max_nodes)
    # Two complete conversion passes, sixteen stage attempts per VI per pass.
    return FiniteBudgetProfile(identity, BudgetPolicy(identity=identity,
        model_call=5, http_attempt=5, stage_attempt=32 * max_nodes + 32,
        tool_call=128, resource=128), 4000000)
