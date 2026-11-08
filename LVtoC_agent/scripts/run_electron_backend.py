"""Run the packaged workbench service for the Electron desktop window.

The child process writes one readiness URL to its parent over stdout. The
parent owns the browser window and requests graceful shutdown over stdin.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import sys
import threading


ROOT = Path(__file__).resolve().parents[1]
if not getattr(sys, "frozen", False) and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.workbench.launcher import EXIT_OK, WorkbenchLauncher  # noqa: E402


def main() -> int:
    if getattr(sys, "frozen", False):
        os.environ.setdefault("LV_TRANS_LABVIEW_BITNESS", str(struct.calcsize("P") * 8))

    stop_requested = threading.Event()
    parent_disconnected = threading.Event()

    def read_parent_commands() -> None:
        for line in sys.stdin:
            if line.strip() == "SHUTDOWN":
                stop_requested.set()
        # A crashed parent must not leave a detached workbench running.
        parent_disconnected.set()
        stop_requested.set()

    reader = threading.Thread(target=read_parent_commands, daemon=True,
                              name="lvagent-electron-parent")
    reader.start()

    def ready(url: str) -> bool:
        print("LVAGENT_READY " + url, flush=True)
        return True

    launcher = WorkbenchLauncher(
        browser_opener=ready,
        stop_requested=stop_requested,
        stop_is_final=parent_disconnected,
        stop_busy=lambda: print("LVAGENT_BUSY", flush=True),
        failure_reporter=lambda message: print("LVAGENT_FAILURE " + json.dumps(
            {"message": message}, ensure_ascii=True), flush=True),
    )
    return launcher.start()


if __name__ == "__main__":
    raise SystemExit(main())
