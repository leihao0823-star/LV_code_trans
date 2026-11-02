"""Source-tree wrapper for the local FastAPI + browser SPA workbench launcher."""

from pathlib import Path
import os
import struct
import sys


ROOT = Path(__file__).resolve().parents[1]
if not getattr(sys, "frozen", False) and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.workbench.launcher import main  # noqa: E402


if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        # An exe has one fixed COM architecture; preserve any explicit override.
        os.environ.setdefault("LV_TRANS_LABVIEW_BITNESS", str(struct.calcsize("P") * 8))
    main()
