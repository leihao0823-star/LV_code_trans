"""Golden validation, behavior comparison, and NI example regression helpers."""

from .behavior import (
    load_generated_function,
    normalized_name,
    parse_assignment,
    parse_case,
    run_behavior_cases,
    run_generated,
    values_match,
)
from .golden import GeneratedRunResult, GoldenCase, GoldenResult, GoldenValidator, LevelResult, ValidationLevel
from .runner import noop_code_runner, run_golden_for_vi

__all__ = [
    "CATEGORY_RULES",
    "DEFAULT_EXAMPLES_ROOT",
    "GeneratedRunResult",
    "GoldenCase",
    "GoldenResult",
    "GoldenValidator",
    "LevelResult",
    "NiAdvisorValidationRunner",
    "ValidationLevel",
    "discover_manifest",
    "load_corpus",
    "load_generated_function",
    "normalized_name",
    "noop_code_runner",
    "parse_assignment",
    "parse_case",
    "run_behavior_cases",
    "run_generated",
    "run_golden_for_vi",
    "sample_id",
    "select_samples",
    "summary_exit_code",
    "values_match",
]


_NI_EXPORTS = ('DEFAULT_EXAMPLES_ROOT', 'CATEGORY_RULES', 'NiAdvisorValidationRunner', 'discover_manifest', 'load_corpus', 'sample_id', 'select_samples', 'summary_exit_code')


def __getattr__(name: str):
    if name not in _NI_EXPORTS:
        raise AttributeError(name)
    from . import ni_examples
    value = getattr(ni_examples, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
