"""Per-VI conversion record — human-readable audit log.

与 ConversionRegistry（增量构建缓存）分离：本模块面向人工审阅与流水线汇总，
写入 reports/conversion_records.json，不参与 stale 判定。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .bridge.agent import TargetLanguage
from .output_layout import ensure_reports_dir, report_path
from .types.naming import vi_to_function_name

from .common.output import write_output_text


@dataclass
class ConversionRecord:
    """单次 VI 转换的审计条目。"""

    vi_name: str
    vi_path: str
    function_name: str
    target: str  # python | c
    status: str  # ok | skipped | failed | ...
    source_file: str = ""
    header_file: str = ""  # C 目标时的 .h；Python 通常为空
    message: str = ""
    extraction_source: str = ""  # 伪代码来源：vi_advisor | cache | ...
    capability_strategy: str = ""  # 能力降级策略标记
    vi_mode: str = ""  # function | typedef | ...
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
        """从 VI 路径推导显示名与函数名，其余字段由调用方传入。"""
        return cls(
            vi_name=vi_path.stem,
            vi_path=str(vi_path.resolve()),
            function_name=vi_to_function_name(vi_path, target),
            target=target.value,
            status=status,
            **kwargs,
        )


class ConversionRecordBook:
    """会话内累积记录，结束时一次性写出 conversion_records.json。"""

    FILENAME = "conversion_records.json"

    def __init__(self, output_dir: Path, target: TargetLanguage, root: str = ""):
        self.output_dir = output_dir.resolve()
        self.target = target
        self.root = root  # 扫描根目录，写入 payload 便于追溯
        self.records: list[ConversionRecord] = []

    def add(self, record: ConversionRecord) -> None:
        self.records.append(record)

    def add_from_batch_item(
        self,
        vi_path: Path,
        item,
        extraction_source: str = "",
    ) -> None:
        """从批处理结果项填充审计字段（兼容缺省 attribute）。"""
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
        """写出完整账本；默认落在 output reports 目录。"""
        out = path or report_path(self.output_dir, self.FILENAME)
        ensure_reports_dir(self.output_dir)
        payload = {
            "target": self.target.value,
            "root": self.root,
            "total": len(self.records),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "records": [asdict(r) for r in self.records],
        }
        write_output_text(out, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    @classmethod
    def load(cls, path: Path) -> list[ConversionRecord]:
        """只读加载已有账本；文件不存在时返回空列表。"""
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return [ConversionRecord(**r) for r in data.get("records", [])]
