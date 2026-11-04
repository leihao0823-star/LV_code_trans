"""Atomic single-file publication; a group of files still requires a manifest."""

from __future__ import annotations

import os
import tempfile
from contextlib import nullcontext
from pathlib import Path


def atomic_write_text(path: Path, text: str, *, commit_guard=None) -> None:
    from .output import output_writer
    writer = output_writer(path)
    if writer is not None:
        writer.write_text(path, text, commit_guard=commit_guard)
        return
    _atomic_write_text(path, text, commit_guard=commit_guard)


def _atomic_write_text(path: Path, text: str, *, commit_guard=None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=str(path.parent), prefix=".lv-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        # The caller may admit and serialize cancellation with the actual
        # replacement, after slow preparation/fsync. Exit must only release.
        with commit_guard() if commit_guard is not None else nullcontext():
            os.replace(str(temporary), str(path))
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _atomic_write_bytes(path: Path, data: bytes, *, commit_guard=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=str(path.parent), prefix=".lv-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        with commit_guard() if commit_guard is not None else nullcontext():
            os.replace(str(temporary), str(path))
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
