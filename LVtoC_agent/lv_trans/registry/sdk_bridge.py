"""Build SDKLibrary view from conversion registry for CALL.resolved."""

from __future__ import annotations

from ..sdk import SDKLibrary
from .registry import ConversionRegistry


def sdk_from_registry(registry: ConversionRegistry) -> SDKLibrary:
    """
    Project already-converted VIs into SDKLibrary for CALL.resolved lookup.

    Empty body string is intentional — callers only need name/path metadata
    at resolve time; full source is loaded later from the registry entry.
    """
    sdk = SDKLibrary()
    for rec in registry.all_entries():
        sdk.add_converted_vi(
            rec.vi_path,
            {
                "vi_name": rec.vi_name,
                "function_name": rec.function_name,
                "source_file": rec.source_file,
            },
            "",
        )
    return sdk
