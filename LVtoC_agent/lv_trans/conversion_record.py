"""Per-VI conversion record — human-readable audit log."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .bridge.agent import TargetLanguage
from .output_layout import ensure_reports_dir, report_path
from .types.naming import vi_to_function_name


@dataclass
class ConversionRecord:
    vi_name: str
    vi_path: str
    function_name: str
    target: str
    status: str
    source_file: str = ""
    header_file: str = ""
    message: str = ""
    extraction_source: str = ""
    capability_strategy: str = ""
    vi_mode: str = ""
    converted_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @classmethod
    def from_vi(
        cls,
        vi_path: Path,
        target: TargetLanguage,
        status: str,
        **kwargs,
    ) -> "ConversionRecord":
        return cls(
            vi_name=vi_path.stem,
            vi_path=str(vi_path.resolve()),
            function_name=vi_to_function_name(vi_path, target),
            target=target.value,
            status=status,
            **kwargs,
        )


class ConversionRecordBook:
    """Append-only style book written to conversion_records.json."""

    FILENAME = "conversion_records.json"

    def __init__(self, output_dir: Path, target: TargetLanguage, root: str = ""):
        self.output_dir = output_dir.resolve()
        self.target = target
        self.root = root
        self.records: list[ConversionRecord] = []

    def add(self, record: ConversionRecord) -> None:
        self.records.append(record)

    def add_from_batch_item(
        self,
        vi_path: Path,
        item,
        extraction_source: str = "",
    ) -> None:
        self.add(
            ConversionRecord.from_vi(
                vi_path,
                self.target,
                status=item.status,
                source_file=item.source_file or "",
                header_file=getattr(item, "header_file", "") or "",
                message=item.message,
                extraction_source=extraction_source or getattr(item, "extraction_source", ""),
                capability_strategy=item.capability_strategy,
                vi_mode=item.vi_mode,
            )
        )

    def save(self, path: Path | None = None) -> Path:
        out = path or report_path(self.output_dir, self.FILENAME)
        ensure_reports_dir(self.output_dir)
        payload = {
            "target": self.target.value,
            "root": self.root,
            "total": len(self.records),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "records": [asdict(r) for r in self.records],
        }
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    @classmethod
    def load(cls, path: Path) -> list[ConversionRecord]:
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return [ConversionRecord(**r) for r in data.get("records", [])]
