"""Task accounts and the frozen normal-completion default profile."""
import json
from dataclasses import dataclass
from typing import Optional

from .errors import InternalContractError, require_count, require_text


CONTEXT_OUTPUT_RESERVE_CHARS = 6000
CONTEXT_ESTIMATOR = 'prepared-canonical-reserve-v1'


MODEL_CALL = 'model_call'
HTTP_ATTEMPT = 'http_attempt'
STAGE_ATTEMPT = 'stage_attempt'
TOOL_CALL = 'tool_call'
RESOURCE = 'resource'
ACCOUNT_KINDS = (MODEL_CALL, HTTP_ATTEMPT, STAGE_ATTEMPT, TOOL_CALL, RESOURCE)


@dataclass(frozen=True)
class OwnerResourceObservation:
    worker_alive: bool
    pending: bool
    healthy: bool
    supported: bool = True

    @property
    def released(self):
        return self.supported and not self.worker_alive


@dataclass(frozen=True)
class BudgetPolicy:
    identity: str = 'w2-unbounded-v1'
    model_call: Optional[int] = None
    http_attempt: Optional[int] = None
    stage_attempt: Optional[int] = None
    tool_call: Optional[int] = None
    resource: Optional[int] = None

    def __post_init__(self):
        require_text(self.identity, 'identity')
        for kind in ACCOUNT_KINDS:
            limit = getattr(self, kind)
            if limit is not None:
                require_count(limit, kind)

    def limit(self, kind):
        if kind not in ACCOUNT_KINDS:
            raise InternalContractError('Unknown account')
        return getattr(self, kind)

    def to_dict(self):
        return {'identity': self.identity, 'model_call': self.model_call,
                'http_attempt': self.http_attempt, 'stage_attempt': self.stage_attempt,
                'tool_call': self.tool_call, 'resource': self.resource}


@dataclass(frozen=True)
class FiniteBudgetProfile:
    """Complete finite limits for one shared request ledger."""
    identity: str
    accounts: BudgetPolicy
    context_chars: int

    def __post_init__(self):
        require_text(self.identity, 'identity')
        if type(self.accounts) is not BudgetPolicy:
            raise InternalContractError('Expected a BudgetPolicy')
        if any(self.accounts.limit(kind) is None for kind in ACCOUNT_KINDS):
            raise InternalContractError('Finite profile requires every account limit')
        require_count(self.context_chars, 'context_chars')

    def to_dict(self):
        return {'version': 1, 'identity': self.identity, 'accounts': self.accounts.to_dict(),
                'context_chars': self.context_chars, 'context_unit': 'estimated_chars_cumulative'}


def estimate_context_chars(messages, tools=()):
    """Estimate the prepared request plus the existing output reservation."""
    return len(json.dumps(
        {'messages': messages, 'tools': list(tools or ())},
        ensure_ascii=False, allow_nan=False, separators=(',', ':'))) + CONTEXT_OUTPUT_RESERVE_CHARS


def default_finite_budget_profile():
    """Frozen normal-completion test envelope, shared by the whole request."""
    identity = 'a07-normal-completion-v1'
    return FiniteBudgetProfile(identity, BudgetPolicy(
        identity=identity, model_call=5, http_attempt=5, stage_attempt=26,
        tool_call=2, resource=1), 83227)
