"""Minimal LabVIEW → Python/C conversion agent orchestrator."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .client import (
    BlockingDialogError,
    OperationCanceledError,
    ViAdvisorClient,
    ViAdvisorError,
    default_vi_advisor_client,
)
from .extract_guard import check_after_extract, check_before_extract
from ..common.exceptions import ExtractError


from ..contracts.targets import TargetLanguage


@dataclass
class ConversionTask:
    """Phase-1 extract request for a single VI."""

    vi_path: Path
    target: TargetLanguage = TargetLanguage.PYTHON
    output_dir: Path = Path("output")
    need_pic: bool = False  # ask advisor for diagram/terminal images


@dataclass
class ConversionResult:
    """Extract artifacts + error codes for registry / extract.json."""

    vi_path: str
    target: str
    pseudo_code: str
    subvi_info: str = ""
    errors: list[str] = field(default_factory=list)
    error_codes: list[str] = field(default_factory=list)  # stable ExtractError codes
    diagnostics: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class LvTransAgent:
    """
    Phase-1 agent: extract VI structure via vi_advisor.

    Pseudo-code → idiomatic Python/C is done by the LLM layer (Cursor skill),
    using the extracted artifacts as ground truth.
    """

    def __init__(self, client: ViAdvisorClient | None = None):
        self.client = client if client is not None else default_vi_advisor_client()

    def extract(self, task: ConversionTask) -> ConversionResult:
        vi_path = task.vi_path.resolve()
        result = ConversionResult(
            vi_path=str(vi_path),
            target=task.target.value,
            pseudo_code="",
        )

        pre = check_before_extract(vi_path)
        if not pre.ok and pre.error is not None:
            result.errors.append(pre.error.message)
            result.error_codes.append(pre.error.code.value)
            result.diagnostics.append(pre.error.to_dict())
            return result

        try:
            self.client.connect()
        except OperationCanceledError:
            result.errors.append("用户已停止 VI 解析")
            return result
        except ExtractError as exc:
            result.errors.append(f"LabVIEW connection failed: {exc}")
            result.error_codes.append(exc.code.value)
            result.diagnostics.append(exc.to_dict())
            return result
        except Exception as exc:
            result.errors.append(f"LabVIEW connection failed: {exc}")
            return result

        try:
            result.subvi_info = self.client.get_subvi_info(vi_path, task.need_pic)
        except OperationCanceledError:
            result.errors.append("用户已停止 VI 解析")
            return result
        except BlockingDialogError as exc:
            result.errors.append(str(exc))
            return result
        except ExtractError as exc:
            result.errors.append(str(exc))
            result.error_codes.append(exc.code.value)
            result.diagnostics.append(exc.to_dict())
            # Only an explicitly recoverable interface failure in a healthy
            # session may degrade to diagram extraction.
            if not exc.recoverable or not exc.session_valid or not getattr(self.client, "session_valid", True):
                return result
        except Exception as exc:
            result.errors.append(f"get_subvi_info failed: {exc}")
            return result

        if self.client.cancel_requested:
            result.errors.append("用户已停止 VI 解析")
            return result
        try:
            result.pseudo_code = self.client.get_vi_content(vi_path, task.need_pic)
        except OperationCanceledError:
            result.errors.append("用户已停止 VI 解析")
            return result
        except BlockingDialogError as exc:
            result.errors.append(str(exc))
            return result
        except ExtractError as exc:
            result.errors.append(str(exc))
            if exc.code.value not in result.error_codes:
                result.error_codes.append(exc.code.value)
            result.diagnostics.append(exc.to_dict())
            result.pseudo_code = ""
            return result
        except ViAdvisorError as exc:
            result.errors.append(str(exc))
        except Exception as exc:
            result.errors.append(f"get_labview_vi_content failed: {exc}")

        post = check_after_extract(vi_path, result.pseudo_code, errors=result.errors)
        if not post.ok and post.error is not None:
            if post.error.message not in result.errors:
                result.errors.append(post.error.message)
            result.error_codes.append(post.error.code.value)
            result.diagnostics.append(post.error.to_dict())
            result.pseudo_code = ""
        return result

    def extract_and_save(self, task: ConversionTask) -> tuple[Path, ConversionResult]:
        from ..output_layout import cache_dir, extract_record_path

        from ..batch.freshness import SourceIdentity, make_extraction_record
        from ..common.atomic import atomic_write_text
        identity = None
        try:
            identity = SourceIdentity.capture(task.vi_path).to_dict() if task.vi_path.is_file() else None
        except OSError:
            pass  # Preserve a diagnostic record without claiming source binding.
        result = self.extract(task)
        if identity is not None:
            try:
                unchanged = SourceIdentity.capture(task.vi_path).to_dict() == identity
            except OSError:
                unchanged = False
            if not unchanged:
                result.errors.append("source_changed_during_extraction")
                result.pseudo_code = ""
        out_dir = task.output_dir.resolve()
        cache_dir(out_dir).mkdir(parents=True, exist_ok=True)

        record_path = extract_record_path(out_dir, task.vi_path)
        source = "vi_advisor" if result.pseudo_code else "failed"
        payload = make_extraction_record(task.vi_path, result.pseudo_code, result.subvi_info,
            producer=source, source_identity=identity) if identity is not None else {"vi_path": str(task.vi_path.resolve())}
        payload.update(extraction_source=source, pseudo=result.pseudo_code,
            subvi_info=result.subvi_info, errors=result.errors, error_codes=result.error_codes,
            diagnostics=result.diagnostics)
        atomic_write_text(record_path, json.dumps(payload, ensure_ascii=False, indent=2))
        return record_path, result
