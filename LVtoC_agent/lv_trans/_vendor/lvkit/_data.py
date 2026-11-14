# Vendored from lvkit 0.8.12 (Apache-2.0); modified by LVtoC for private imports or parser integration.
"""Single source of truth for the bundled data directory.

lvkit ships JSON mappings (primitives, vi.lib, openg, drivers, enums,
error codes) as package data under ``src/lvkit/data/``. This module is
the one place where that location is computed — every resolver and
loader imports ``data_dir()`` instead of recomputing the path.

Centralizing this means a future move (rename, restructure, or
switch to importlib.resources) only touches one file.
"""

from __future__ import annotations

import json
from lv_trans._vendor.lvkit._compat import resource_files as files
from pathlib import Path

# The bundled data directory lives next to this module inside the
# installed package, so a single ``Path(__file__).parent`` works for
# both editable installs (``pip install -e``) and wheel installs.
_DATA_DIR = files(__package__) / "data"


def data_dir() -> Path:
    """Return the bundled data directory path."""
    return _DATA_DIR


def load_primitives(path: Path | None = None) -> dict:
    """Load the primitive catalog as one merged ``{metadata, primitives,
    node_types}`` dict.

    The shipped catalog is split into per-NI-category files under
    ``data/primitives/`` (kept small so any one file loads into context);
    this merges them. ``path`` may be that directory, or a single JSON file
    (a project-local ``.lvkit/primitives.json`` override, or a legacy
    monolith). Returns empty sections when nothing is found.
    """
    if path is None:
        path = _DATA_DIR / "primitives"
    metadata: dict = {}
    primitives: dict = {}
    node_types: dict = {}
    if path.is_dir():
        entries = sorted((entry for entry in path.iterdir()
                          if entry.is_file() and entry.name.endswith(".json")),
                         key=lambda entry: entry.name)
    elif path.is_file():
        entries = [path]
    else:
        entries = []
    for f in entries:
        with f.open(encoding="utf-8") as fh:
            d = json.load(fh)
        metadata.update(d.get("metadata", {}))
        primitives.update(d.get("primitives", {}))
        node_types.update(d.get("node_types", {}))
    return {"metadata": metadata, "primitives": primitives, "node_types": node_types}
