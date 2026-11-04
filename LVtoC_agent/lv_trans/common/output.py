"""Explicit output IO seam shared by desktop, converters and worker threads.

Unmanaged CLI destinations keep Path semantics. A runtime owner binds one
canonical root to a budgeted writer; late/unknown writes below that root fail
closed in the owner rather than silently falling back to unmetered disk IO.
"""

from __future__ import annotations

import os
from pathlib import Path
import threading
from typing import Dict, Optional, Protocol, Tuple


class OutputWriter(Protocol):
    def write_text(self, path: Path, text: str, *, encoding: str = "utf-8", commit_guard=None) -> int:
        ...

    def write_bytes(self, path: Path, data) -> int:
        ...

_lock = threading.RLock()
_writers: Dict[Path, OutputWriter] = {}


def bind_output_root(root: Path, writer: OutputWriter) -> Tuple[Path, OutputWriter]:
    root = Path(os.path.abspath(str(root)))
    with _lock:
        for existing in _writers:
            if root == existing or root in existing.parents or existing in root.parents:
                raise ValueError("Output roots must have independent owners")
        _writers[root] = writer
    return root, writer


def unbind_output_root(binding: Tuple[Path, OutputWriter]) -> None:
    root, writer = binding
    with _lock:
        if _writers.get(root) is writer:
            del _writers[root]


def output_writer(path: Path) -> Optional[OutputWriter]:
    path = Path(os.path.abspath(str(path)))
    with _lock:
        for root, writer in _writers.items():
            if path == root or root in path.parents:
                return writer
    return None


def write_output_text(path: Path, text: str, encoding=None, errors=None) -> int:
    path = Path(path)
    writer = output_writer(path)
    if writer is None:
        return path.write_text(text, encoding=encoding, errors=errors)
    if errors not in (None, "strict"):
        raise ValueError("Managed output requires strict UTF-8")
    return writer.write_text(path, text, encoding=encoding or "utf-8")


def write_output_bytes(path: Path, data) -> int:
    path = Path(path)
    writer = output_writer(path)
    if writer is None:
        return path.write_bytes(data)
    return writer.write_bytes(path, data)
