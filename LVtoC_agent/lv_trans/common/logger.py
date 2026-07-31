"""Batch progress logging with flush for long-running COM operations.

Events also go to a file when one is configured.  The desktop app has no console,
so a stdout-only sink loses exactly the records that matter after the fact:
access grants made under an elevated permission policy, and the last thing that
ran before a hang.
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

_FILE_LOCK = threading.Lock()
_FILE_PATH: Path | None = None


def set_log_file(path: str | os.PathLike | None) -> Path | None:
    """Route events to ``path`` as well as stdout.  None disables the file sink."""

    global _FILE_PATH
    with _FILE_LOCK:
        if path is None:
            _FILE_PATH = None
            return None
        target = Path(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            _FILE_PATH = None
            return None
        _FILE_PATH = target
        return target


def log_file_path() -> Path | None:
    return _FILE_PATH


def get_logger(name: str = "lv_trans", *, stream: TextIO | None = None) -> TextIO:
    """Return the output stream used for batch logs (default stdout)."""
    return stream or sys.stdout


def _write_file(line: str) -> None:
    with _FILE_LOCK:
        target = _FILE_PATH
        if target is None:
            return
        try:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            # Logging must never take down the operation it is describing.
            pass


def log_event(
    message: str,
    *,
    level: str = "INFO",
    stream: TextIO | None = None,
    flush: bool = True,
) -> None:
    """Write one timestamped line to the batch log stream (and log file)."""
    out = get_logger(stream=stream)
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] [{level}] {message}\n"
    out.write(line)
    if flush:
        out.flush()
    if stream is None:
        _write_file(datetime.now().strftime("%Y-%m-%d ") + line)


def log_block(lines: list[str], *, stream: TextIO | None = None, flush: bool = True) -> None:
    """Write a multi-line block (e.g. progress summary)."""
    out = get_logger(stream=stream)
    for line in lines:
        out.write(line + "\n")
    if flush:
        out.flush()
    if stream is None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _write_file("".join(f"[{stamp}] {line}\n" for line in lines))
