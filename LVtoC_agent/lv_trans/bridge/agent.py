"""Minimal LabVIEW → Python/C conversion agent orchestrator."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

from .client import ViAdvisorClient, ViAdvisorError


class TargetLanguage(str, Enum):
    PYTHON = "python"
    C = "c"


@dataclass
class ConversionTask:
    vi_path: Path
    target: TargetLanguage = TargetLanguage.PYTHON
    output_dir: Path = Path("output")
    need_pic: bool = False


@dataclass
class ConversionResult:
    vi_path: str
    target: str
    pseudo_code: str
    subvi_info: str = ""
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class LvTransAgent:
    """
    Phase-1 agent: extract VI structure via vi_advisor.

    Pseudo-code → idiomatic Python/C is done by the LLM layer (Cursor skill),
    using the extracted artifacts as ground truth.
    """

    def __init__(self, client: ViAdvisorClient | None = None):
        self.client = client or ViAdvisorClient()

    def extract(self, task: ConversionTask) -> ConversionResult:
        vi_path = task.vi_path.resolve()
        result = ConversionResult(
            vi_path=str(vi_path),
            target=task.target.value,
            pseudo_code="",
        )

        try:
            self.client.connect()
        except Exception as exc:
            result.errors.append(f"LabVIEW connection failed: {exc}")
            return result

        try:
            result.subvi_info = self.client.get_subvi_info(vi_path, task.need_pic)
        except Exception as exc:
            result.errors.append(f"get_subvi_info failed: {exc}")

        try:
            result.pseudo_code = self.client.get_vi_content(vi_path, task.need_pic)
        except ViAdvisorError as exc:
            result.errors.append(str(exc))
        except Exception as exc:
            result.errors.append(f"get_labview_vi_content failed: {exc}")

        return result

    def extract_and_save(self, task: ConversionTask) -> tuple[Path, ConversionResult]:
        from ..output_layout import cache_dir, extract_record_path

        result = self.extract(task)
        out_dir = task.output_dir.resolve()
        cache_dir(out_dir).mkdir(parents=True, exist_ok=True)

        stem = task.vi_path.stem
        record_path = extract_record_path(out_dir, stem)
        source = "vi_advisor" if result.pseudo_code else "failed"
        record_path.write_text(
            json.dumps(
                {
                    "vi_path": str(task.vi_path.resolve()),
                    "extraction_source": source,
                    "pseudo": result.pseudo_code,
                    "subvi_info": result.subvi_info,
                    "errors": result.errors,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return record_path, result
