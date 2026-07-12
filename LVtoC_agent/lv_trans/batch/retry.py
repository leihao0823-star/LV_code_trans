"""Retry helpers for COM / AI / Golden failures."""

from __future__ import annotations

import time
from typing import Callable, TypeVar

from ..common.exceptions import ExtractError

T = TypeVar("T")

# 仅匹配瞬时/环境类失败文案；逻辑错误（空伪代码、未降低策略等）不在此列，避免盲重试烧时间。
RETRYABLE_KEYWORDS = (
    "com",
    "labview",
    "remote procedure",
    "timeout",
    "timed out",
    "connection",
    "golden",
    "ai call failed",
)


def is_retryable(exc: BaseException) -> bool:
    """ExtractError 看其 retryable 标志；其它异常用关键词启发式。"""
    if isinstance(exc, ExtractError):
        return exc.retryable
    msg = str(exc).lower()
    return any(k in msg for k in RETRYABLE_KEYWORDS)


def with_retry(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    on_retry: Callable[[int, BaseException], None] | None = None,
) -> T:
    """线性退避重试；不可重试或耗尽次数则原样抛出。"""
    last: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last = exc
            if attempt >= max_attempts or not is_retryable(exc):
                raise
            if on_retry:
                on_retry(attempt, exc)
            time.sleep(base_delay * attempt)
    raise last  # type: ignore[misc]
