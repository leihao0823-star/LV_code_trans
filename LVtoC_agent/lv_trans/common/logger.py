"""Batch progress logging with flush for long-running COM operations."""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Any, TextIO


def get_logger(name: str = "lv_trans", *, stream: TextIO | None = None) -> TextIO:
    """Return the output stream used for batch logs (default stdout)."""
    return stream or sys.stdout


def log_event(
    message: str,
    *,
    level: str = "INFO",
    stream: TextIO | None = None,
    flush: bool = True,
) -> None:
    """Write one timestamped line to the batch log stream."""
    out = get_logger(stream=stream)
    ts = datetime.now().strftime("%H:%M:%S")
    out.write(f"[{ts}] [{level}] {message}\n")
    if flush:
        out.flush()


def log_block(lines: list[str], *, stream: TextIO | None = None, flush: bool = True) -> None:
    """Write a multi-line block (e.g. progress summary)."""
    out = get_logger(stream=stream)
    for line in lines:
        out.write(line + "\n")
    if flush:
        out.flush()
