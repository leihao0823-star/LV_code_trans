"""Legacy vi_advisor frontend adapted to the source-neutral provider contract."""

from __future__ import annotations

from typing import Any

from ..bridge.client import BlockingDialogError, OperationCanceledError
from ..bridge.extract_guard import check_after_extract, check_before_extract
from ..common.exceptions import ComDisconnectedError, ComTimeoutError
from .models import ExtractionArtifact, ExtractionRequest, ExtractorMode


def _issue(
    code: str,
    message: str,
    *,
    stage: str,
    fatal: bool = True,
    retryable: bool = False,
) -> dict:
    return {
        "code": code,
        "message": message,
        "stage": stage,
        "fatal": fatal,
        "retryable": retryable,
    }


class AdvisorExtractionProvider:
    """Preserve the current subVI-info-then-pseudo extraction sequence."""

    name = ExtractorMode.ADVISOR.value

    def __init__(self, client: Any):
        self.client = client

    def extract(self, request: ExtractionRequest) -> ExtractionArtifact:
        vi_path = request.resolved_vi_path
        preflight = check_before_extract(vi_path)
        if not preflight.ok and preflight.error is not None:
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                errors=[
                    _issue(
                        preflight.error.code.value,
                        preflight.error.message,
                        stage="preflight",
                        retryable=preflight.error.retryable,
                    )
                ],
            )

        errors: list[dict] = []
        subvi_info = ""
        pseudo_code = ""
        try:
            self.client.connect()
        except OperationCanceledError:
            errors.append(_issue("CANCELED", "用户已停止 VI 解析", stage="connect"))
            return ExtractionArtifact(
                vi_path=str(vi_path), provider=self.name, ok=False, errors=errors
            )
        except ComDisconnectedError as exc:
            errors.append(
                _issue(exc.code.value, str(exc), stage="connect", retryable=exc.retryable)
            )
            return ExtractionArtifact(
                vi_path=str(vi_path), provider=self.name, ok=False, errors=errors
            )
        except Exception as exc:
            errors.append(
                _issue("ADVISOR_CONNECT_FAILED", f"{type(exc).__name__}: {exc}", stage="connect")
            )
            return ExtractionArtifact(
                vi_path=str(vi_path), provider=self.name, ok=False, errors=errors
            )

        try:
            subvi_info = self.client.get_subvi_info(vi_path, request.need_pic)
        except OperationCanceledError:
            errors.append(_issue("CANCELED", "用户已停止 VI 解析", stage="subvi_info"))
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                subvi_info=subvi_info,
                errors=errors,
            )
        except BlockingDialogError as exc:
            errors.append(_issue("LV_BLOCKING_DIALOG", str(exc), stage="subvi_info"))
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                subvi_info=subvi_info,
                errors=errors,
            )
        except ComTimeoutError as exc:
            errors.append(
                _issue(
                    exc.code.value,
                    str(exc),
                    stage="subvi_info",
                    fatal=False,
                    retryable=exc.retryable,
                )
            )
        except Exception as exc:
            errors.append(
                _issue(
                    "ADVISOR_SUBVI_INFO_FAILED",
                    f"{type(exc).__name__}: {exc}",
                    stage="subvi_info",
                    fatal=False,
                )
            )

        if getattr(self.client, "cancel_requested", False):
            errors.append(_issue("CANCELED", "用户已停止 VI 解析", stage="content"))
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                subvi_info=subvi_info,
                errors=errors,
            )

        try:
            pseudo_code = self.client.get_vi_content(vi_path, request.need_pic)
        except OperationCanceledError:
            errors.append(_issue("CANCELED", "用户已停止 VI 解析", stage="content"))
        except BlockingDialogError as exc:
            errors.append(_issue("LV_BLOCKING_DIALOG", str(exc), stage="content"))
        except ComTimeoutError as exc:
            errors.append(
                _issue(exc.code.value, str(exc), stage="content", retryable=exc.retryable)
            )
        except Exception as exc:
            errors.append(
                _issue(
                    "ADVISOR_CONTENT_FAILED",
                    f"{type(exc).__name__}: {exc}",
                    stage="content",
                )
            )

        if pseudo_code:
            postflight = check_after_extract(vi_path, pseudo_code, errors=[])
            if not postflight.ok and postflight.error is not None:
                errors.append(
                    _issue(
                        postflight.error.code.value,
                        postflight.error.message,
                        stage="postflight",
                        retryable=postflight.error.retryable,
                    )
                )
                pseudo_code = ""

        if getattr(self.client, "cancel_requested", False):
            if not any(item.get("code") == "CANCELED" for item in errors):
                errors.append(_issue("CANCELED", "用户已停止 VI 解析", stage="content"))
            pseudo_code = ""

        fatal_errors = [item for item in errors if item.get("fatal", True)]
        artifact = ExtractionArtifact.advisor(
            vi_path,
            pseudo_code=pseudo_code,
            subvi_info=subvi_info,
            errors=fatal_errors,
            warnings=[item for item in errors if not item.get("fatal", True)],
        )
        return artifact
