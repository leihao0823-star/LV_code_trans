"""Explicit local run-result formats; no execution or source qualification."""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class GeneratedRunResult:
    """Decoded local result data; not authenticated execution evidence."""

    schema_version: int
    case_id: str
    entrypoint: str
    case_digest: str
    role: str
    outputs: dict
    state: dict


# Preserve existing imports and pickles while the implementation moves inward.
GeneratedRunResult.__module__ = "lv_trans.validation.golden"


def _mapping(value, message):
    if type(value) is not dict:
        raise ValueError(message + " must be a dict")
    if any(type(key) is not str for key in value):
        raise ValueError(message + " keys must be strings")
    return value


def _copy_json_value(value):
    kind = type(value)
    if kind is dict:
        return {key: _copy_json_value(item) for key, item in _mapping(value, "value").items()}
    if kind is list:
        return [_copy_json_value(item) for item in value]
    if value is None or kind is bool or kind is int or kind is str:
        return value
    if kind is float and math.isfinite(value):
        return value
    raise ValueError("unsupported or nonfinite contract value")


def decode_generated_result(value, *, result_format, case_id, entrypoint, case_digest, role):
    """Decode only the caller-declared ABI, never infer an envelope from keys."""
    _mapping(value, "runner output")
    if type(result_format) is not str:
        raise ValueError("unsupported result format")
    if result_format == "flat-v0":
        state = _mapping(value.get("state", {}), "runner state")
        return GeneratedRunResult(0, case_id, entrypoint, case_digest, role, value, state)
    if result_format == "named-outputs-v0":
        # Behavior adapters declare every returned key as a connector output.
        # In this ABI, an output named state/outputs is ordinary output data.
        return GeneratedRunResult(0, case_id, entrypoint, case_digest, role, value, {})
    if type(result_format) is not str or result_format != "envelope-v1":
        raise ValueError("unsupported result format")
    fields = {"schema_version", "case_id", "entrypoint", "case_digest", "role", "outputs", "state"}
    if set(value) != fields:
        raise ValueError("invalid result envelope fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported result schema")
    for name, expected in (("case_id", case_id), ("entrypoint", entrypoint),
                           ("case_digest", case_digest), ("role", role)):
        if type(expected) is not str or type(value[name]) is not str or value[name] != expected:
            raise ValueError("result {} mismatch".format(name))
    outputs = _copy_json_value(_mapping(value["outputs"], "runner outputs"))
    state = _copy_json_value(_mapping(value["state"], "runner state"))
    return GeneratedRunResult(1, case_id, entrypoint, case_digest, role, outputs, state)
