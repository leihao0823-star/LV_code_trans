"""One Single conversion workflow; borrows stage callbacks and owns no resources."""
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class SingleConversionSteps:
    prepare_source: Callable[[Any], bool]
    prepare_ir: Callable[[Any], None]
    generate: Callable[[Any], None]
    validate: Callable[[Any], None]
    record: Callable[[Any], None]


class SingleConversionUseCase:
    """Keep source rejection and the ordered conversion phases explicit per call."""

    def __init__(self, steps: SingleConversionSteps):
        self._steps = steps
        self.phase = "prepared"

    def run(self, work):
        self.phase = "source"
        if not self._steps.prepare_source(work):
            self.phase = "source_rejected"
            return
        self.phase = "semantic_ir"
        self._steps.prepare_ir(work)
        self.phase = "generation"
        self._steps.generate(work)
        self.phase = "validation"
        self._steps.validate(work)
        self.phase = "record"
        self._steps.record(work)
        self.phase = "finished"
