"""Source-tree wrapper for the local FastAPI + browser SPA workbench launcher."""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.workbench.launcher import main  # noqa: E402


if __name__ == "__main__":
    main()
