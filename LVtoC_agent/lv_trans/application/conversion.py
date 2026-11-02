"""Internal conversion orchestration; public legacy return values stay in adapters."""
from lv_trans.contracts.conversion import ConversionOutcome, ConversionRequest
from lv_trans.contracts.errors import InternalContractError
from lv_trans.contracts.errors import DomainDiagnostic
from dataclasses import replace


class ConversionUseCase:
    def __init__(self, context):
        self.context = context

    def execute(self, request, producer):
        if type(request) is not ConversionRequest:
            raise InternalContractError('Use case requires a validated request')
        epoch = self.context.scope.epoch()
        outcome, legacy_value = producer.produce(request, self.context)
        if type(outcome) is not ConversionOutcome or outcome.request_id != request.request_id:
            raise InternalContractError('Producer outcome identity mismatch')
        if tuple(item.target for item in outcome.targets) != request.targets:
            raise InternalContractError('Producer outcome targets mismatch')
        if not self.context.scope.accepts(epoch):
            diagnostic = DomainDiagnostic('task_cancelled', 'codegen', 'conversion',
                                          'not_retryable', 'unknown', 'task_cancelled')
            outcome = replace(outcome, targets=tuple(replace(item, status='cancelled') for item in outcome.targets),
                              diagnostics=outcome.diagnostics + (diagnostic,))
        return outcome, legacy_value
