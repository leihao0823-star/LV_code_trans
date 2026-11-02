"""Polymorphic VI instance tables, read from the .vi file (no LabVIEW / COM).

A polymorphic VI has no block diagram — only a table of instance VIs.  The
pseudo-code emits ``vibridge.polymorphicSubVI(..., selection=N, ...)`` where N
indexes that table, so resolving N to a concrete instance is what lets the rest
of the pipeline treat the call as an ordinary subVI call.

Instance names are stored as Pascal strings (one length byte + ASCII body) and
appear in instance-table order.  Verified against COM ``VI.Callees`` on all 8
polymorphic VIs reachable here (2 in this repo, 6 in LabVIEW 2020 vi.lib): names,
count and order match exactly.  ``VI.Callees`` itself is *not* usable — it comes
back in an arbitrary order that resolved to the wrong instance in both repo cases.

Nothing here detects whether a VI is polymorphic; callers already know, because
the caller's pseudo-code named the call ``polymorphicSubVI``.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_RESOLUTION = ContextVar('polymorphic_resolution', default=None)
_TRACE = ContextVar('polymorphic_resolution_trace', default=None)


@contextmanager
def resolution_scope(handler, trace=None):
    token, trace_token = _RESOLUTION.set(handler), _TRACE.set(trace)
    try:
        yield
    finally:
        _TRACE.reset(trace_token)
        _RESOLUTION.reset(token)


def active_resolution():
    return _RESOLUTION.get()

# LabVIEW VI names: at least "a.vi", and far below the 255-byte PString ceiling.
_MIN_NAME = 4
_MAX_NAME = 200
_VI_SUFFIX_RE = re.compile(rb"\.vi", re.I)
_MAX_SCAN_BYTES = 32 * 1024 * 1024


def instance_names(poly_vi_path: str | Path) -> list[str]:
    """Instance VI file names of ``poly_vi_path``, indexed by ``selection``."""

    path = Path(poly_vi_path)
    try:
        if path.stat().st_size > _MAX_SCAN_BYTES:
            return []
        blob = path.read_bytes()
        trace = _TRACE.get()
        if trace is not None:
            trace('wrapper', str(path), blob)
    except OSError:
        return []

    own = path.name.casefold()
    found: list[str] = []
    seen: set[str] = set()
    for match in _VI_SUFFIX_RE.finditer(blob):
        end = match.end()
        name = _pascal_string_ending_at(blob, end)
        if name is None:
            continue
        key = name.casefold()
        if key == own or key in seen:
            continue
        seen.add(key)
        found.append(name)
    return found


def _pascal_string_ending_at(blob: bytes, end: int) -> str | None:
    """Longest valid ``<len><ascii body>`` Pascal string ending at ``end``."""

    for length in range(min(_MAX_NAME, end - 1), _MIN_NAME - 1, -1):
        start = end - length
        if start < 1 or blob[start - 1] != length:
            continue
        body = blob[start:end]
        try:
            name = body.decode("ascii")
        except UnicodeDecodeError:
            continue
        if any(ch < " " or ch == "\x7f" for ch in name):
            continue
        return name
    return None


def resolve_names_to_paths(
    poly_vi_path: str | Path,
    names: list[str],
    *,
    scan_limit: int = 20000,
) -> list[str]:
    """Map instance names onto files near ``poly_vi_path``.

    A polymorphic VI and its instances share a library but not necessarily a
    folder (``Method/`` vs ``subVIs/`` in this repo), so the search widens to the
    parent directory.  Unresolved names are kept verbatim — they still identify
    the instance for a human reader.  Exact filename comparison rather than
    globbing, because instance names carry ``()`` and may carry ``[]``.
    """

    wanted: dict[str, str] = {}
    for name in names:
        leaf = str(name).split(":")[-1]
        wanted.setdefault(leaf, str(name))
    if not wanted:
        return []

    found: dict[str, str] = {}
    base = Path(poly_vi_path).parent
    scanned = 0
    for root in (base, base.parent):
        for directory, _subdirs, files in os.walk(root):
            scanned += len(files)
            for leaf in files:
                if leaf in wanted and leaf not in found:
                    found[leaf] = str(Path(directory) / leaf)
            trace = _TRACE.get()
            if trace is not None:
                complete = len(found) == len(wanted)
                trace('directory', directory, (
                    None if complete else _subdirs,
                    [leaf for leaf in files if leaf in wanted],
                    None if complete else len(files), tuple(wanted)))
            if len(found) == len(wanted) or scanned > scan_limit:
                break
        if len(found) == len(wanted):
            break

    return [found.get(leaf, original) for leaf, original in wanted.items()]


def instance_paths(poly_vi_path: str | Path) -> list[str]:
    """Instance VI paths of ``poly_vi_path``, indexed by ``selection``."""

    names = instance_names(poly_vi_path)
    if not names:
        return []
    return resolve_names_to_paths(poly_vi_path, names)


def resolve_selection(poly_vi_path: str | Path, selection: int | None) -> str:
    """The instance ``selection`` picks, or "" when it cannot be resolved."""

    handler = _RESOLUTION.get()
    if handler is not None:
        return handler(poly_vi_path, selection, _resolve_selection)
    return _resolve_selection(poly_vi_path, selection)


def _resolve_selection(poly_vi_path, selection):

    if selection is None or selection < 0:
        return ""
    paths = instance_paths(poly_vi_path)
    if selection >= len(paths):
        return ""
    resolved = paths[selection]
    # An unresolved entry is still a bare name, not a usable path.
    return resolved if Path(resolved).is_file() else ""


from .native_snapshot import capture_native_namespace as _capture_native
_MATERIAL_NATIVE = _capture_native(globals())
