"""Offline candidate observations and explicit, non-executing suite preflight.

These records never establish source, ABI, oracle, runner or publication trust.
No runner callback is accepted: a data-only suite cannot grant execution.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePath
from typing import Optional, Tuple

from ..delivery.contracts import BundleFile, ContractError, FileRole
from .test_protocol import PreparedSuite, prepare_suite


@dataclass(frozen=True)
class CandidateObservation:
    vi_path: str
    target: str
    entrypoint: str
    files: Tuple[BundleFile, ...] = ()
    origin: str = "unavailable"
    interface_observation_hash: str = ""


@dataclass(frozen=True)
class ValidationAdmission:
    vi_path: str
    target: str
    suite_hash: str
    material_matches: bool
    reasons: Tuple[str, ...]
    observation: CandidateObservation

    def to_dict(self) -> dict:
        return {
            "schema_version": 1, "status": "blocked", "execution_allowed": False,
            "vi_path": self.vi_path, "target": self.target, "suite_hash": self.suite_hash,
            "material_matches": self.material_matches, "reasons": list(self.reasons),
            "candidate_observation": {
                "origin": self.observation.origin,
                "entrypoint": self.observation.entrypoint,
                "interface_observation_hash": self.observation.interface_observation_hash,
                "files": [item.to_dict() for item in self.observation.files],
            },
        }


def freeze_suites(suites) -> Optional[Tuple[PreparedSuite, ...]]:
    """Freeze the explicit selection before Batch constructs any runtime ports."""
    if suites is None:
        return None
    if type(suites) not in (list, tuple):
        raise ValueError("validation_suites must be a list or tuple of PreparedSuite")
    frozen = []
    keys = set()
    for suite in suites:
        if type(suite) is not PreparedSuite:
            raise ValueError("validation_suites requires prepared suite data")
        checked = prepare_suite(PreparedSuite.to_dict(suite))
        key = (checked.vi_path, checked.target)
        if key in keys:
            raise ValueError("duplicate validation suite for VI and target")
        keys.add(key)
        frozen.append(checked)
    return tuple(frozen)


def observe_generated(vi_path: str, target: str, entrypoint: str,
                      source_name: str, source: str, *, header_name: str = "",
                      header: str = "", interface_hash: str = "") -> CandidateObservation:
    """Hash the actual UTF-8 generation buffers, without reopening output paths."""
    files = []
    for role, name, content in ((FileRole.SOURCE, source_name, source),
                                (FileRole.HEADER, header_name, header)):
        if not name:
            continue
        raw = str.encode(content, "utf-8")
        files.append(BundleFile(role, name, hashlib.sha256(raw).hexdigest(), len(raw)))
    return CandidateObservation(vi_path, target, entrypoint, tuple(files),
                                "generated_buffers", interface_hash)


def observe_manifest(vi_path: str, target: str, entrypoint: str,
                     manifest, *, interface_hash: str = "") -> CandidateObservation:
    """Copy a freshness-checked legacy manifest; do not claim a frozen bundle."""
    files = []
    try:
        if type(manifest) is not dict:
            raise ValueError("manifest unavailable")
        for role in ("source", "header") if target == "c" else ("source",):
            row = manifest.get(role)
            if type(row) is not dict or type(row.get("path")) is not str:
                raise ValueError("manifest entry unavailable")
            files.append(BundleFile(FileRole(role), PurePath(row["path"]).name,
                                    row.get("sha256"), row.get("size")))
    except (ContractError, TypeError, ValueError):
        return CandidateObservation(vi_path, target, entrypoint)
    return CandidateObservation(vi_path, target, entrypoint, tuple(files),
                                "freshness_checked_manifest", interface_hash)


def assess_validation(suite: Optional[PreparedSuite],
                      observation: CandidateObservation) -> ValidationAdmission:
    """Cross-check declared material, then preserve every missing trust boundary."""
    if type(observation) is not CandidateObservation:
        raise ValueError("candidate observation required")
    reasons = []
    if suite is None:
        reasons.append("suite_missing")
    elif type(suite) is not PreparedSuite:
        raise ValueError("prepared suite required")
    else:
        suite = prepare_suite(PreparedSuite.to_dict(suite))
        if suite.vi_path != observation.vi_path:
            reasons.append("suite_vi_mismatch")
        if suite.target != observation.target:
            reasons.append("suite_target_mismatch")
        if suite.entrypoint != observation.entrypoint:
            reasons.append("suite_entrypoint_mismatch")
        expected = {item.relative_path: item for item in suite.candidate_files}
        observed = {item.relative_path: item for item in observation.files}
        if expected != observed:
            reasons.append("candidate_files_mismatch")
    if observation.origin == "unavailable" or not observation.files:
        reasons.append("candidate_material_unavailable")
    matched = not reasons
    # Neither matching hashes nor a declared oracle kind establishes provenance.
    reasons.extend(("source_binding_unproven", "interface_abi_unverified",
                    "oracle_provenance_unverified", "support_profile_unverified",
                    "dependency_bundle_unproven", "runner_unavailable"))
    return ValidationAdmission(observation.vi_path, observation.target,
                               suite.suite_hash if suite is not None else "",
                               matched, tuple(reasons), observation)


def batch_preflight(suites: Tuple[PreparedSuite, ...], observations) -> dict:
    observed = {(item.vi_path, item.target): item for item in observations}
    selected = set()
    items = []
    for suite in suites:
        key = (suite.vi_path, suite.target)
        selected.add(key)
        if key in observed:
            items.append(assess_validation(suite, observed[key]).to_dict())
        else:
            missing = CandidateObservation(suite.vi_path, suite.target, "")
            item = assess_validation(suite, missing).to_dict()
            item["reasons"].insert(0, "candidate_not_in_batch")
            items.append(item)
    for key, observation in observed.items():
        if key not in selected:
            items.append(assess_validation(None, observation).to_dict())
    return {"schema_version": 1, "status": "blocked", "execution_allowed": False,
            "items": items}
