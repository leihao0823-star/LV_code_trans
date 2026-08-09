"""Safe Tk file-drop and attachment helpers for the desktop application."""

from __future__ import annotations

import os
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Callable, List


class TkFileDrop:
    """Use the TkDND extension instead of replacing the native window procedure."""

    def __init__(
        self,
        root: object,
        on_drop: Callable[[List[Path]], None],
        target: object = None,
    ) -> None:
        self.root = root
        self.target = target or root
        self.on_drop = on_drop
        self.enabled = False
        self.error = ""
        try:
            from tkinterdnd2 import DND_FILES, TkinterDnD

            TkinterDnD.require(root)
            self.target.drop_target_register(DND_FILES)
            self.target.dnd_bind("<<Drop>>", self._on_drop)
            self.enabled = True
        except Exception as exc:
            self.error = "{}: {}".format(type(exc).__name__, exc)

    def _on_drop(self, event: object) -> str:
        raw = str(getattr(event, "data", "") or "")
        if not raw:
            return "break"
        try:
            values = self.root.tk.splitlist(raw)
        except Exception:
            values = (raw,)
        paths = [Path(value) for value in values if str(value).strip()]
        if paths:
            self.root.after_idle(lambda items=paths: self.on_drop(items))
        return "break"

    def close(self) -> None:
        # Tk destroys the Tcl command and drop target with the root window.
        self.enabled = False


def supported_attachment(path: Path, text_limit: int = 256 * 1024) -> bool:
    """Return whether a dropped/selected file is safe to add as context."""

    try:
        if not path.is_file():
            return False
        if path.suffix.lower() == ".vi":
            return True
        return path.stat().st_size <= text_limit
    except OSError:
        return False


def normalized_path_key(path: Path) -> str:
    """Return the Windows-aware identity key used by desktop path lists."""

    return os.path.normcase(os.path.normpath(str(Path(path).resolve())))


def merge_attachments(
    current: List[Path],
    incoming: List[Path],
    limit: int = 8,
) -> List[Path]:
    """Merge valid attachments deterministically without duplicates."""

    result: List[Path] = []
    seen = set()
    for raw in [*current, *incoming]:
        path = Path(raw).resolve()
        key = normalized_path_key(path)
        if key in seen or not supported_attachment(path):
            continue
        seen.add(key)
        result.append(path)
        if len(result) >= limit:
            break
    return result


def discover_vi_files(folder: Path, recursive: bool = True) -> List[Path]:
    """Discover every VI below a selected folder in stable path order."""

    root = Path(folder).resolve()
    if not root.is_dir():
        return []
    iterator = root.rglob("*") if recursive else root.iterdir()
    return sorted(
        (path.resolve() for path in iterator if path.is_file() and path.suffix.lower() == ".vi"),
        key=normalized_path_key,
    )


def count_vi_files(
    folder: Path,
    recursive: bool = True,
    *,
    cancel_event: object = None,
) -> int:
    """Count VI files without retaining a full path list and honor cancellation."""

    root = Path(folder).resolve()
    if not root.is_dir():
        return 0
    iterator = root.rglob("*") if recursive else root.iterdir()
    count = 0
    for path in iterator:
        if (
            cancel_event is not None
            and getattr(cancel_event, "is_set", lambda: False)()
        ):
            raise CancelledError()
        if path.is_file() and path.suffix.lower() == ".vi":
            count += 1
    return count
