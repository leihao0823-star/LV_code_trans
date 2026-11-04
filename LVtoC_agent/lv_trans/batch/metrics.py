"""工程侧运行指标：批结束后写入 reports/metrics.json，便于对比回归。"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..common.output import write_output_text


@dataclass
class RunMetrics:
    """单次批量运行的计数与耗时；字段与 BatchResult 对齐，另含 AI/golden/覆盖率。"""

    total_vis: int = 0
    success: int = 0
    degraded: int = 0  # 未完全降低但仍产出
    partial_success: int = 0  # golden 未过
    reused: int = 0
    failed: int = 0
    skipped: int = 0
    manual_review: int = 0  # 策略要求人工，计入 skipped 之外单独看趋势
    ir_coverage_pct: float = 0.0  # (success+partial+reused)/total；粗看批量产出覆盖
    golden_pass: int = 0
    golden_fail: int = 0
    golden_skipped: int = 0  # 未开 run_golden 或已 FAILED
    ai_calls: int = 0
    ai_success: int = 0
    ai_fail: int = 0
    retry_total: int = 0  # 瞬时失败重试次数（非 VI 重跑次数）
    failure_reasons: dict[str, int] = field(default_factory=dict)
    avg_seconds_per_vi: float = 0.0
    elapsed_seconds: float = 0.0

    def record_failure(self, reason: str) -> None:
        """截断原因键，与 BatchResult.record_failure 保持一致。"""
        key = reason[:80] if reason else "unknown"
        self.failure_reasons[key] = self.failure_reasons.get(key, 0) + 1

    def success_rate(self) -> float:
        """成功口径含 reused/partial，强调「可交付」而非「完美 codegen」。"""
        if not self.total_vis:
            return 0.0
        ok = self.success + self.reused + self.partial_success
        return round(100.0 * ok / self.total_vis, 1)


class MetricsCollector:
    """在编排循环里 begin/end_vi，finalize 时汇总耗时与覆盖率。"""

    def __init__(self):
        self._start = time.monotonic()
        self._vi_times: list[float] = []
        self.metrics = RunMetrics()

    def begin_vi(self) -> float:
        return time.monotonic()

    def end_vi(self, t0: float) -> None:
        self._vi_times.append(time.monotonic() - t0)

    def finalize(self) -> RunMetrics:
        self.metrics.elapsed_seconds = round(time.monotonic() - self._start, 2)
        if self._vi_times:
            self.metrics.avg_seconds_per_vi = round(
                sum(self._vi_times) / len(self._vi_times), 3
            )
        if self.metrics.total_vis:
            converted = self.metrics.success + self.metrics.partial_success + self.metrics.reused
            self.metrics.ir_coverage_pct = round(100.0 * converted / self.metrics.total_vis, 1)
        return self.metrics

    def save(self, path: Path) -> None:
        m = self.finalize()
        write_output_text(path,
            json.dumps(asdict(m), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
