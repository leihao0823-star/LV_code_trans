"""Serial, resumable Advisor validation for curated NI example VIs."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from ..bridge.agent import LvTransAgent
from ..bridge.client import ViAdvisorClient
from ..extraction import AdvisorExtractionProvider, ExtractionRequest
from ..pipeline.single_vi import SingleVIPipeline, SingleVIResult
from ..sdk import SDKLibrary
from ..ai.service import AiRuntime
from ..application.ports import ConversionApplicationConsumer
from ..composition.conversion import compose_conversion
from ..contracts.targets import TargetLanguage
from .behavior import run_behavior_cases

from ..common.output import write_output_text

DEFAULT_EXAMPLES_ROOT = Path(
    os.environ.get(
        "LV_EXAMPLES_ROOT",
        r"C:\Program Files (x86)\National Instruments\LabVIEW 2020\examples",
    )
)


@dataclass(frozen=True)
class CategoryRule:
    name: str
    preferred_names: tuple[str, ...]
    keywords: tuple[str, ...]


CATEGORY_RULES = (
    CategoryRule("numeric", ("C to F.vi", "Numeric Functions.vi"), ("numeric", "mathematics", "formula", "temperature", "addition")),
    CategoryRule("string_path", ("Array to Spreadsheet String.vi", "String Length.vi", "Concatenate Strings.vi"), ("string", "path", "spreadsheet", "format")),
    CategoryRule("array", ("Build Array.vi", "Replace Array Elements.vi", "Separate Array Values.vi"), ("array", "matrix")),
    CategoryRule("boolean", ("Boolean Functions.vi",), ("boolean", "logic", "and", "or", "not")),
    CategoryRule("comparison", ("Comparison Functions.vi",), ("comparison", "equal", "greater", "less")),
    CategoryRule("cluster", ("Array to Cluster.vi", "Get XY Cluster.vi", "Bundle Unbundle.vi"), ("cluster", "bundle", "unbundle")),
    CategoryRule("collections", ("Map Collection - Word Counting.vi", "Set Collection - Word Counting.vi"), ("collections", "map", "set")),
    CategoryRule("control_flow", ("Case Structure - Selector Data Types.vi", "VI Scripting with Structures - For Loop.vi", "While Loop.vi"), ("for loop", "while loop", "case structure", "sequence structure", "structures")),
    CategoryRule("state", ("Running Average with Shift Registers.vi", "Shift Register Delay.vi"), ("shift register", "feedback node", "running average")),
    CategoryRule("file_io_waveform", ("Waveform - Get Time Array.vi", "Waveform - Create.vi", "Read Write File.vi"), ("file io", "file i-o", "waveform", "read file", "write file")),
    CategoryRule("application_control_scripting", ("Using the VI Activation Event for VI Scripting.vi",), ("application control", "vi scripting", "property node", "invoke node")),
    CategoryRule("unsupported_dynamic", (), ("event structure", "dynamic", "express", "xnode", "channel")),
)
_PREFERRED_CATEGORY = {
    name.casefold(): rule.name for rule in CATEGORY_RULES for name in rule.preferred_names
}


def sample_id(relative_path: str) -> str:
    """Return a stable, collision-safe sample ID from an NI-relative path."""

    normalized = PurePosixPath(str(relative_path).replace("\\", "/")).as_posix()
    stem = PurePosixPath(normalized).stem
    slug = re.sub(r"[^a-z0-9]+", "-", stem.casefold()).strip("-") or "vi"
    digest = hashlib.sha256(normalized.casefold().encode("utf-8")).hexdigest()[:10]
    return f"{slug[:48]}-{digest}"


def _score(path: Path, root: Path, rule: CategoryRule) -> tuple[int, str]:
    relative = path.relative_to(root).as_posix()
    lowered = relative.casefold()
    preferred = {name.casefold(): index for index, name in enumerate(rule.preferred_names)}
    filename = path.name.casefold()
    if filename in preferred:
        index = preferred[filename]
        return 10000 - index, f"preferred filename: {rule.preferred_names[index]}"
    if filename in _PREFERRED_CATEGORY and _PREFERRED_CATEGORY[filename] != rule.name:
        return 0, ""
    matches = [keyword for keyword in rule.keywords if keyword.casefold() in lowered]
    if not matches:
        return 0, ""
    return 1000 + 100 * len(matches) - len(path.relative_to(root).parts), "keywords: " + ", ".join(matches)


def discover_manifest(examples_root: Path, *, max_per_category: int = 3) -> dict[str, Any]:
    """Discover a deterministic, stratified NI example selection."""

    root = examples_root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"NI examples directory does not exist: {root}")
    all_vis = sorted(
        (path.resolve() for path in root.rglob("*.vi") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix().casefold(),
    )
    selected_paths: set[Path] = set()
    selected: list[dict[str, Any]] = []
    categories: dict[str, dict[str, int]] = {}
    for rule in CATEGORY_RULES:
        ranked: list[tuple[int, Path, str]] = []
        for path in all_vis:
            if path in selected_paths:
                continue
            score, reason = _score(path, root, rule)
            if score:
                ranked.append((score, path, reason))
        ranked.sort(key=lambda item: (-item[0], item[1].relative_to(root).as_posix().casefold()))
        chosen = ranked[:max_per_category]
        categories[rule.name] = {
            "candidate_count": len(ranked),
            "selected_count": len(chosen),
        }
        for score, path, reason in chosen:
            selected_paths.add(path)
            relative = path.relative_to(root).as_posix()
            selected.append(
                {
                    "id": sample_id(relative),
                    "category": rule.name,
                    "tier": 0 if rule.name in {"numeric", "string_path", "array", "cluster", "file_io_waveform"} else 1,
                    "relative_path": relative,
                    "name": path.name,
                    "selection_score": score,
                    "selection_reason": reason,
                }
            )
    return {
        "manifest_version": 1,
        "examples_root": str(root),
        "discovered_vi_count": len(all_vis),
        "selected_vi_count": len(selected),
        "max_per_category": max_per_category,
        "categories": categories,
        "selected": selected,
    }


def load_corpus(path: Path) -> dict[str, Any]:
    """Load the portable curated corpus and validate its minimum contract."""

    payload = json.loads(path.read_text(encoding="utf-8"))
    if int(payload.get("version", 0)) != 1:
        raise ValueError("NI examples corpus version must be 1")
    samples = payload.get("samples")
    if not isinstance(samples, list):
        raise ValueError("NI examples corpus must contain a samples list")
    for index, sample in enumerate(samples):
        if not isinstance(sample, dict) or not str(sample.get("relative_path", "")).strip():
            raise ValueError(f"corpus sample {index} is missing relative_path")
    return payload


def select_samples(
    corpus: dict[str, Any],
    *,
    tiers: set[int] | None = None,
    categories: set[str] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Filter corpus rows without resolving machine-specific absolute paths."""

    rows: list[dict[str, Any]] = []
    for raw in corpus.get("samples") or []:
        row = dict(raw)
        row.setdefault("tier", 0)
        row.setdefault("category", "uncategorized")
        row["id"] = sample_id(str(row["relative_path"]))
        if tiers is not None and int(row["tier"]) not in tiers:
            continue
        if categories is not None and str(row["category"]) not in categories:
            continue
        rows.append(row)
        if limit is not None and len(rows) >= limit:
            break
    return rows


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_output_text(path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )


def _expectation(result: dict[str, Any]) -> dict[str, Any]:
    expected = str(result.get("expected_capability", "convert"))
    status = str(result.get("status", "failed"))
    behavior_status = str((result.get("behavior") or {}).get("status", "not_configured"))
    if expected == "convert_and_compare":
        met = status == "passed" and behavior_status == "passed"
    elif expected in {"convert", "shift_register"}:
        met = status == "passed"
    elif expected in {
        "convert_or_honest_degrade",
        "shift_register_or_honest_degrade",
    }:
        met = status in {"passed", "degraded"}
    elif expected == "honest_degrade":
        met = status == "degraded"
    else:
        met = False
    return {
        "expected": expected,
        "met": met,
        "actual_status": status,
        "behavior_status": behavior_status,
    }


def _finalize_result(path: Path, result: dict[str, Any]) -> dict[str, Any]:
    result["expectation"] = _expectation(result)
    _write_json(path, result)
    return result


def _pipeline_payload(result: SingleVIResult, *, run_exec: bool) -> dict[str, Any]:
    validation = dict(result.validation)
    return {
        "attempted": True,
        "parse_ok": "1.2 parse" in result.steps,
        "ir_ok": bool(validation.get("ir_file")),
        "codegen_ok": bool(result.source_file),
        "source_file": result.source_file,
        "syntax_ok": validation.get("syntax_ok"),
        "run_ok": validation.get("run_ok") if run_exec else None,
        "lowering_status": validation.get("lowering_status", "UNKNOWN"),
        "degraded": bool(validation.get("degraded")),
        "validation": validation,
        "steps": list(result.steps),
        "errors": list(result.errors),
        "warnings": list(result.warnings),
    }


class NiAdvisorValidationRunner:
    """Run selected NI examples serially with one shared Advisor client."""

    def __init__(
        self,
        *,
        examples_root: Path,
        output_dir: Path,
        sdk: SDKLibrary | None = None,
        client_factory: Callable[[], Any] = ViAdvisorClient,
        provider_factory: Callable[[Any], Any] = AdvisorExtractionProvider,
        pipeline_factory: Callable[..., Any] | None = None,
    ):
        self.examples_root = examples_root.resolve()
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self.client_factory = client_factory
        self.provider_factory = provider_factory
        self._application = None
        self.pipeline_factory = pipeline_factory or (
            lambda sample_dir, agent, sdk=None: SingleVIPipeline(
                output_dir=sample_dir,
                sdk=sdk or self.sdk,
                agent=agent,
                use_ai=False,
                ai_runtime=self._application.model_runtime,
            )
        )

    def run(
        self,
        samples: list[dict[str, Any]],
        *,
        resume: bool = False,
        force: bool = False,
        run_exec: bool = False,
        emit_c: bool = False,
    ) -> dict[str, Any]:
        """Resume metadata only for comparisons; explicit force revalidates them.

        A cached behavior pass is not bound to the current source/configuration.
        Its old result file stays unchanged; no host call is implied by resume.
        """
        self._application = compose_conversion(ai_runtime=AiRuntime(False, False, False, None))
        targets = ((TargetLanguage.PYTHON, TargetLanguage.C) if emit_c else (TargetLanguage.PYTHON,))
        try:
            return self._application.run('directory', (self.examples_root,), targets,
                {'output_dir': self.output_dir, 'use_ai': False, 'resume': resume, 'force': force},
                lambda accepted: self._run_legacy(samples, resume=resume, force=force,
                                                  run_exec=run_exec, emit_c=emit_c),
                projector=self._project_summary_result)
        finally:
            self._application.context.ledger.seal()

    @staticmethod
    def _project_summary_result(request, value, stage_results, descendants=()):
        from ..composition.conversion import project_validation_summary_outcome
        from ..contracts.errors import InternalContractError

        if not isinstance(value, dict):
            raise InternalContractError('Expected validation summary mapping')
        return project_validation_summary_outcome(request, value, stage_results, descendants)

    def _run_legacy(self, samples, *, resume=False, force=False, run_exec=False, emit_c=False):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        samples_dir = self.output_dir / "samples"
        summary_path = self.output_dir / "summary.json"
        client = self.client_factory()
        provider = self.provider_factory(client)
        agent = LvTransAgent(client=client)
        results: list[dict[str, Any]] = []

        try:
            for sample in samples:
                self._application.context.scope.epoch()
                result = self._run_sample(
                    sample,
                    samples_dir=samples_dir,
                    client=client,
                    provider=provider,
                    agent=agent,
                    resume=resume,
                    force=force,
                    run_exec=run_exec,
                    emit_c=emit_c,
                )
                results.append(result)
                _write_json(summary_path, self._summary(results, client, self.sdk))
        finally:
            restart_count = int(getattr(client, "restart_count", 0) or 0)
            last_restart_reason = str(getattr(client, "last_restart_reason", "") or "")
            client.close()

        sdk_dir = self.output_dir / "sdk"
        self._application.context.scope.epoch()
        self.sdk.save(sdk_dir)
        self.sdk.write_bundle_files(sdk_dir)
        summary = self._summary(results, None, self.sdk)
        summary["restart_count"] = restart_count
        summary["last_restart_reason"] = last_restart_reason
        _write_json(summary_path, summary)
        return summary

    def _create_pipeline(self, sample_dir, agent):
        factory = self.pipeline_factory
        try:
            signature = inspect.signature(factory)
        except (TypeError, ValueError):
            return factory(sample_dir, agent, self.sdk)
        try:
            signature.bind(sample_dir, agent, self.sdk)
        except TypeError:
            signature.bind(sample_dir, agent)
            return factory(sample_dir, agent)
        return factory(sample_dir, agent, self.sdk)

    def _run_sample(
        self,
        sample: dict[str, Any],
        *,
        samples_dir: Path,
        client: Any,
        provider: Any,
        agent: LvTransAgent,
        resume: bool,
        force: bool,
        run_exec: bool,
        emit_c: bool,
    ) -> dict[str, Any]:
        relative = PurePosixPath(str(sample["relative_path"]).replace("\\", "/")).as_posix()
        sid = str(sample.get("id") or sample_id(relative))
        sample_dir = samples_dir / sid
        result_path = sample_dir / "result.json"
        if resume and not force and result_path.is_file():
            cached = json.loads(result_path.read_text(encoding="utf-8"))
            cached["resumed"] = True
            comparison_requested = ("behavior" in sample
                                    or sample.get("expected_capability") == "convert_and_compare")
            if comparison_requested:
                historical = cached.get("behavior")
                cached["cached_behavior_status"] = (
                    historical.get("status", "unknown") if type(historical) is dict else "unknown")
                cached["behavior_eligible"] = False
                cached["behavior"] = {"status": "skipped",
                                      "reason": "cached_behavior_requires_revalidation"}
                if cached.get("status") != "failed":
                    cached["status"] = "degraded"
                cached["expected_capability"] = str(sample.get("expected_capability", "convert"))
            cached["expectation"] = _expectation(cached)
            return cached

        vi_path = (self.examples_root / Path(*PurePosixPath(relative).parts)).resolve()
        base = {
            "schema_version": 1,
            "sample_id": sid,
            "relative_path": relative,
            "vi_path": str(vi_path),
            "name": str(sample.get("name") or vi_path.name),
            "tier": int(sample.get("tier", 0)),
            "category": str(sample.get("category", "uncategorized")),
            "expected_capability": str(sample.get("expected_capability", "convert")),
            "output_dir": str(sample_dir),
            "resumed": False,
        }
        sample_dir.mkdir(parents=True, exist_ok=True)
        if not vi_path.is_file():
            result = {
                **base,
                "status": "failed",
                "extraction": {
                    "ok": False,
                    "error_codes": ["VI_NOT_FOUND"],
                    "errors": [{"code": "VI_NOT_FOUND", "message": f"VI not found: {vi_path}"}],
                },
                "pipeline": {"attempted": False},
                "behavior": {"status": "not_configured"},
            }
            return _finalize_result(result_path, result)

        try:
            artifact = self._application.attempt('extract', lambda: self._application.owner_call(
                client, lambda: provider.extract(ExtractionRequest(vi_path=vi_path, need_pic=False))))
        except Exception as exc:
            result = {
                **base,
                "status": "failed",
                "extraction": {
                    "ok": False,
                    "error_codes": ["ADVISOR_PROVIDER_EXCEPTION"],
                    "errors": [{"code": "ADVISOR_PROVIDER_EXCEPTION", "message": f"{type(exc).__name__}: {exc}"}],
                },
                "pipeline": {"attempted": False},
                "behavior": {"status": "not_configured"},
            }
            return _finalize_result(result_path, result)

        extract_path = sample_dir / "extract.json"
        artifact_payload = artifact.to_dict(include_raw_graph=False)
        artifact_payload["schema_version"] = 1
        _write_json(extract_path, artifact_payload)
        extraction = {
            "ok": bool(artifact.ok),
            "provider": artifact.provider,
            "artifact_file": str(extract_path),
            "error_codes": [str(item.get("code", "UNKNOWN")) for item in artifact.errors],
            "warning_codes": [str(item.get("code", "UNKNOWN")) for item in artifact.warnings],
            "errors": list(artifact.errors),
            "warnings": list(artifact.warnings),
        }
        if not artifact.ok:
            result = {
                **base,
                "status": "failed",
                "extraction": extraction,
                "pipeline": {"attempted": False},
                "behavior": {"status": "not_configured"},
            }
            return _finalize_result(result_path, result)

        try:
            pipeline = self._create_pipeline(sample_dir, agent)
            if isinstance(pipeline, SingleVIPipeline):
                # Explicit legacy factories retain their already captured model.
                # Reuse that producer view; never reload or reconstruct the client.
                application = pipeline._application
                application.bind_context(self._application.context)
                application.stage_results = self._application.stage_results
                application.stage_attempts = self._application.stage_attempts
                application.dependency_attempts = self._application.dependency_attempts
                application.facts_pool = self._application.facts_pool
                application.generated_materials = self._application.generated_materials
                application.outcomes = self._application.outcomes
            elif isinstance(pipeline, ConversionApplicationConsumer):
                pipeline.bind_conversion_application(self._application.child())
            converted = pipeline.run(
                vi_path,
                use_fixture=True,
                pseudo=artifact.pseudo_code,
                subvi_info=artifact.subvi_info,
                run_exec=run_exec,
                export_ir=True,
                emit_c=emit_c,
            )
            pipeline_payload = _pipeline_payload(converted, run_exec=run_exec)
        except Exception as exc:
            pipeline_payload = {
                "attempted": True,
                "parse_ok": False,
                "ir_ok": False,
                "codegen_ok": False,
                "syntax_ok": False,
                "run_ok": None,
                "lowering_status": "FAILED",
                "degraded": False,
                "errors": [f"{type(exc).__name__}: {exc}"],
                "warnings": [],
            }
            converted = None

        behavior_config = sample.get("behavior")
        behavior: dict[str, Any] = {"status": "not_configured"}
        behavior_eligible = bool(
            behavior_config
            and converted is not None
            and pipeline_payload.get("syntax_ok") is True
            and pipeline_payload.get("lowering_status") == "SUCCESS"
            and converted.source_file
        )
        if behavior_config and not behavior_eligible:
            behavior = {
                "status": "skipped",
                "reason": "generated source is not syntax-valid with SUCCESS lowering",
            }
        elif behavior_eligible and isinstance(behavior_config, dict):
            try:
                behavior = self._application.attempt('golden', lambda: self._application.owner_call(
                    client, lambda: run_behavior_cases(
                    client=client,
                    vi_path=vi_path,
                    python_module=Path(converted.source_file),
                    function_name=behavior_config["function"],
                    output_names=behavior_config.get("outputs", []),
                    cases=behavior_config.get("cases", [{}]),
                    timeout_seconds=behavior_config.get("timeout_seconds"),
                    rel_tol=behavior_config.get("rel_tol", 1e-9),
                    abs_tol=behavior_config.get("abs_tol", 1e-12),
                )))
            except Exception as exc:
                behavior = {
                    "status": "infrastructure_error",
                    "error": f"{type(exc).__name__}: {exc}",
                }

        failed = bool(
            pipeline_payload.get("errors")
            or pipeline_payload.get("syntax_ok") is False
            or behavior.get("status") == "infrastructure_error"
        )
        degraded = bool(
            pipeline_payload.get("degraded")
            or pipeline_payload.get("lowering_status") not in {"SUCCESS"}
        )
        status = "failed" if failed else "degraded" if degraded else "passed"
        result = {
            **base,
            "status": status,
            "extraction": extraction,
            "pipeline": pipeline_payload,
            "behavior_eligible": behavior_eligible,
            "behavior": behavior,
            "restart_count": int(getattr(client, "restart_count", 0) or 0),
            "last_restart_reason": str(getattr(client, "last_restart_reason", "") or ""),
        }
        return _finalize_result(result_path, result)

    @staticmethod
    def _summary(results: list[dict[str, Any]], client: Any | None, sdk: SDKLibrary | None = None) -> dict[str, Any]:
        statuses: dict[str, int] = {}
        behavior_statuses: dict[str, int] = {}
        expectations = {"met": 0, "unmet": 0}
        for result in results:
            status = str(result.get("status", "unknown"))
            statuses[status] = statuses.get(status, 0) + 1
            behavior_status = str((result.get("behavior") or {}).get("status", "unknown"))
            behavior_statuses[behavior_status] = behavior_statuses.get(behavior_status, 0) + 1
            expectation = result.get("expectation") or _expectation(result)
            expectations["met" if expectation.get("met") else "unmet"] += 1
        summary = {
            "schema_version": 1,
            "selected_count": len(results),
            "statuses": statuses,
            "behavior_statuses": behavior_statuses,
            "expectations": expectations,
            "restart_count": int(getattr(client, "restart_count", 0) or 0) if client else 0,
            "last_restart_reason": str(getattr(client, "last_restart_reason", "") or "") if client else "",
            "samples": results,
        }
        if sdk is not None:
            summary["sdk_totals"] = {
                "signatures": len(sdk.subvi_signatures),
                "enums": len(sdk.enums),
                "clusters": len(sdk.clusters),
                "converted_functions": len(sdk.converted_functions),
            }
        return summary


def summary_exit_code(summary: dict[str, Any], *, fail_on_degraded: bool = False) -> int:
    """Map a completed ledger to stable CLI exit semantics."""

    samples = summary.get("samples") or []
    if any(
        result.get("status") == "failed"
        or (result.get("behavior") or {}).get("status") == "infrastructure_error"
        for result in samples
    ):
        return 1
    if any((result.get("behavior") or {}).get("status") == "mismatch" for result in samples):
        return 2
    if fail_on_degraded and any(result.get("status") == "degraded" for result in samples):
        return 1
    if any(not bool((result.get("expectation") or _expectation(result)).get("met")) for result in samples):
        return 1
    return 0
