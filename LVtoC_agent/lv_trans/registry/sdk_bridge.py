"""Build SDKLibrary view from conversion registry for CALL.resolved."""

from __future__ import annotations

import json
import weakref
from pathlib import Path

from ..ir.serialize import module_from_dict, module_to_dict
from ..sdk import SDKLibrary
from ..sdk.library import _converted_write
from ..sdk.converted import ConvertedProposalRejected
from .registry import ConvertedVI, ConversionRegistry


# SDK tables are public and may also contain fresh topology/COM contributions.
# Retire only values still owned by this bridge, never an independent replacement.
_PROJECTIONS = {}
_TABLES = ("converted_functions", "converted_python", "subvi_signatures")


def _forget_projection(reference, identity):
    entry = _PROJECTIONS.get(identity)
    if entry is not None and entry[0] is reference:
        _PROJECTIONS.pop(identity, None)


def _projection(sdk):
    identity = id(sdk)
    entry = _PROJECTIONS.get(identity)
    if entry is None or entry[0]() is not sdk:
        reference = weakref.ref(sdk, lambda ref: _forget_projection(ref, identity))
        entry = (reference, {})
        _PROJECTIONS[identity] = entry
    return entry[1]


def _retire(sdk, owned, key):
    previous = owned.pop(key, None)
    if previous is not None:
        if previous[2] is None or _converted_write(sdk, key) is not previous[1]:
            # A successful independent add owns the complete contribution, even
            # when it reused identical IR/code. Direct table edits confer no such
            # ownership; retire only the bridge values still present below.
            if key in sdk.converted_functions and key in sdk.converted_python:
                owned[key] = (previous[0], _converted_write(sdk, key), None)
                return True
            return False
        for name, value in previous[2].items():
            table = getattr(sdk, name)
            if key in table and table[key] is value:
                del table[key]
    return False


def sdk_from_registry(registry: ConversionRegistry) -> SDKLibrary:
    """
    Project already-converted VIs into SDKLibrary for CALL.resolved lookup.

    Empty body string is intentional — callers only need name/path metadata
    at resolve time; full source is loaded later from the registry entry.
    """
    sdk = SDKLibrary()
    sync_sdk_from_registry(sdk, registry)
    return sdk


def _snapshot_file(path: Path):
    # Registry imports precede batch/AI initialization in several public entries.
    from ..batch.freshness import _capture_file
    return _capture_file(path, retain_bytes=True)


def _read_bound_text(path: str, reference: dict) -> str:
    """Decode the exact bytes checked against one detached manifest reference."""
    file = Path(path)
    if (type(reference) is not dict or type(reference.get("path")) is not str
            or type(reference.get("size")) is not int):
        raise ValueError("SDK registry manifest reference mismatch")
    resolved, _, observed, digest, payload = _snapshot_file(file)
    if (str(resolved) != reference["path"] or observed.st_size != reference["size"]
            or digest != reference.get("sha256")):
        raise ValueError("SDK registry consumed bytes changed")
    # Match Path.read_text's UTF-8 and universal-newline behavior without rereading.
    return payload.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _fresh(registry: ConversionRegistry, rec: ConvertedVI):
    return registry.check_freshness(Path(rec.vi_path), ir_hash=rec.ir_hash,
        interface_hash=rec.interface_hash, semantic_hash=rec.semantic_hash,
        dep_keys=list(rec.dep_hashes), dep_hashes=rec.dep_hashes,
        source_identity=rec.source_identity, semantic_state=rec.semantic_state,
        generation_policy=rec.generation_policy, mode=rec.mode,
        component_fingerprint=rec.component_fingerprint,
        exported_dependency_fingerprint=rec.exported_dependency_fingerprint,
        target_entry_hash=rec.target_entry_hash, allow_requalify=False)


def sync_sdk_from_registry(sdk: SDKLibrary, registry: ConversionRegistry) -> None:
    """Admit only manifest-bound Python bytes from a stable current entry.

    Neutral metadata remains a candidate for either target. Local registry
    freshness and these byte checks do not confer production qualification.
    """
    owned = _projection(sdk)
    owner = str(registry._path).lower()
    # Also handles removed records and a fresh, unqualified reload of this file.
    for key, previous in tuple(owned.items()):
        if previous[0] == owner:
            _retire(sdk, owned, key)
    for rec in registry.all_entries():
        key = str(Path(rec.vi_path).resolve()).lower()
        if rec.target == "python" and _retire(sdk, owned, key):
            # A successful independent add superseded this bridge's projection.
            # Initial SDK inputs retain the established registry import behavior.
            continue
        metadata = {"vi_name": rec.vi_name, "function_name": rec.function_name,
                    "source_file": rec.source_file, "target": rec.target}
        if key not in sdk.converted_functions:
            sdk.converted_functions[key] = metadata
            owned[key] = (owner, _converted_write(sdk, key), {"converted_functions": metadata})
        if rec.target != "python" or rec.path_key not in registry.qualified_keys:
            continue
        try:
            # Detach all native record fields, including policy, dependencies and
            # manifest; do not use a live mutable reference as the read contract.
            if type(rec) is not ConvertedVI:
                continue
            from ..sdk.merge import _clone
            saved = ConvertedVI(**_clone(vars(rec)))
            if (saved.path_key not in registry.qualified_keys
                    or not _fresh(registry, saved).eligible):
                continue
            if (registry.get_by_path(Path(saved.vi_path)) is not rec
                    or vars(rec) != vars(saved)
                    or saved.path_key not in registry.qualified_keys):
                continue
            code = _read_bound_text(saved.source_file, saved.manifest.get("source"))
            data = json.loads(_read_bound_text(saved.ir_file, saved.manifest.get("ir")))
            if data.get("vi_path"):
                from ..batch.freshness import _resolve_file_path
                ir_path, _ = _resolve_file_path(Path(data["vi_path"]))
                if str(ir_path).lower() != key:
                    continue
            contract = module_to_dict(module_from_dict(data)) if data.get("vi_path") else {}
            restored = dict(sdk.converted_functions[key])
            restored.update(contract)
            if contract:
                # Verified IR owns interface facts, including a legitimate empty ABI.
                restored.pop("params", None)
                restored.pop("returns", None)
            restored.update(vi_name=saved.vi_name, function_name=saved.function_name,
                            source_file=saved.source_file, target=saved.target)
            restored["target_abis"] = {"python": "scalar-or-ordered-tuple-v1"}
            # Validate signature construction before the existing registration
            # method can write any of the implementation tables.
            def validate():
                if (saved.path_key not in registry.qualified_keys
                        or not _fresh(registry, saved).eligible
                        or registry.get_by_path(Path(saved.vi_path)) is not rec
                        or vars(rec) != vars(saved)
                        or saved.path_key not in registry.qualified_keys):
                    raise ConvertedProposalRejected('converted_proposal_registry_binding_changed')
            proposal = sdk.prepare_converted_vi(saved.vi_path, restored, code, validate=validate)
            if (saved.path_key not in registry.qualified_keys
                    or not _fresh(registry, saved).eligible
                    or registry.get_by_path(Path(saved.vi_path)) is not rec
                    or vars(rec) != vars(saved)
                    or saved.path_key not in registry.qualified_keys):
                continue
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
            continue
        previous = {name: (key in getattr(sdk, name), getattr(sdk, name).get(key))
                    for name in _TABLES}
        previous_write = _converted_write(sdk, key)
        try:
            proposal.commit()
        except ConvertedProposalRejected:
            continue
        except BaseException:
            if _converted_write(sdk, key) is not previous_write:
                # A completed independent registration supersedes this attempt.
                raise
            for name, (present, value) in previous.items():
                table = getattr(sdk, name)
                if present:
                    table[key] = value
                else:
                    table.pop(key, None)
            raise
        owned[key] = (owner, _converted_write(sdk, key), {name: getattr(sdk, name)[key] for name in _TABLES
                             if key in getattr(sdk, name) and
                             (not previous[name][0] or
                              getattr(sdk, name)[key] is not previous[name][1])})
