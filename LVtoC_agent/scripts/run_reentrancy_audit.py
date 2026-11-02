"""Compatibility launcher for the packaged reentrancy audit adapter."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.audit.entrypoint import AuditGui, main  # noqa: E402, F401


if __name__ == "__main__":
    raise SystemExit(main())
