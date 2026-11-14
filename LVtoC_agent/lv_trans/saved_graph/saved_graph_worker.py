"""Fresh saved graphs served by an owned Python 3.10 process."""

from __future__ import annotations

from collections import OrderedDict
import contextlib
import json
from pathlib import Path
import sys

from .saved_graph_reader import read_saved_graph as run


def _reply(request, connector_cache):
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if sys.version_info < (3, 10):
                raise RuntimeError("saved graph worker requires Python 3.10 or newer")
            result = run(request, connector_cache)
    except Exception as error:
        detail = getattr(error, "diagnostic", None) or {
            "code": "GRAPH_WORKER_FAILED", "path": request["vi_path"],
            "node": None, "detail": "{}: {}".format(type(error).__name__, error)}
        result = {"protocol": 1, "request_id": request["request_id"],
                  "ok": False, "diagnostic": detail}
    return json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def main():
    path = Path(sys.argv[1])
    if sys.argv[2:] == ["--serve"]:
        interfaces = OrderedDict()
        for signal in sys.stdin:
            if signal != "\n":
                raise ValueError("Invalid saved-graph request signal")
            request = json.loads(path.read_text(encoding="utf-8"))
            sys.stdout.buffer.write(_reply(request, interfaces).encode("ascii") + b"\n")
            sys.stdout.flush()
    else:
        request = json.loads(path.read_text(encoding="utf-8"))
        sys.stdout.write(_reply(request, None))
        sys.stdout.flush()


if __name__ == "__main__":
    main()
