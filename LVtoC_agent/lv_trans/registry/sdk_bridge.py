"""Build SDKLibrary view from conversion registry for CALL.resolved."""

from __future__ import annotations

import json
from pathlib import Path

from ..ir.serialize import module_from_dict, module_to_dict
from ..sdk import SDKLibrary
from .registry import ConversionRegistry


def sdk_from_registry(registry: ConversionRegistry) -> SDKLibrary:
    """
    Project already-converted VIs into SDKLibrary for CALL.resolved lookup.

    Empty body string is intentional — callers only need name/path metadata
    at resolve time; full source is loaded later from the registry entry.
    """
    sdk = SDKLibrary()
    sync_sdk_from_registry(sdk, registry)
    return sdk


def sync_sdk_from_registry(sdk: SDKLibrary, registry: ConversionRegistry) -> None:
    """Only current qualified Python entries supply generated Python code.

    Neutral metadata can be projected for either target, but is not reuse proof.
    Existing richer SDK metadata is preserved; no stem fallback creates identity.
    """
    for rec in registry.all_entries():
        key = str(Path(rec.vi_path).resolve()).lower()
        metadata = {"vi_name": rec.vi_name, "function_name": rec.function_name,
                    "source_file": rec.source_file, "target": rec.target}
        sdk.converted_functions.setdefault(key, metadata)
        if rec.target != "python" or rec.path_key not in registry.qualified_keys:
            continue
        freshness = registry.check_freshness(Path(rec.vi_path), ir_hash=rec.ir_hash,
            interface_hash=rec.interface_hash, semantic_hash=rec.semantic_hash,
            dep_keys=list(rec.dep_hashes), dep_hashes=rec.dep_hashes,
            source_identity=rec.source_identity, semantic_state=rec.semantic_state,
            generation_policy=rec.generation_policy, mode=rec.mode,
            component_fingerprint=rec.component_fingerprint,
            exported_dependency_fingerprint=rec.exported_dependency_fingerprint,
            target_entry_hash=rec.target_entry_hash)
        if not freshness.eligible:
            continue
        try:
            code = Path(rec.source_file).read_text(encoding="utf-8")
            data = json.loads(Path(rec.ir_file).read_text(encoding="utf-8")) if rec.ir_file else {}
            contract = module_to_dict(module_from_dict(data)) if data.get("vi_path") else {}
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
            continue
        restored = dict(sdk.converted_functions[key])
        restored.update(contract)
        if contract:
            # Verified IR owns interface facts, including a legitimate empty ABI.
            restored.pop("params", None)
            restored.pop("returns", None)
        restored.update(metadata)
        contract = restored
        contract["target_abis"] = {"python": "scalar-or-ordered-tuple-v1"}
        sdk.add_converted_vi(rec.vi_path, contract, code)
