"""One fresh saved-graph request per owned Python 3.10 process; no COM."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys


def run(request):
    from .direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from ..ir.serialize import module_to_dict

    roots = [Path(p).resolve(strict=True) for p in request["allowed_roots"]]
    cache = Path(request["cache"]).resolve(strict=True)
    os.environ["LVKIT_CACHE_DIR"] = str(cache)

    class ScopedFrontend(DirectGraphFrontend):
        def load(self, path):
            resolved = Path(path).resolve(strict=True)
            if not any(resolved == root or root in resolved.parents for root in roots + [cache]):
                raise GraphFrontendError("SOURCE_OUT_OF_SCOPE", resolved, None, "outside explicit source roots")
            return super().load(resolved)

    frontend = ScopedFrontend(vilib_root=request.get("vilib_root"),
                              external_calls=request.get("external_calls"))
    module = frontend.build(request["vi_path"])
    observed = dict(frontend.sources)
    observed.update(frontend.containers)
    for path, expected in observed.items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise GraphFrontendError("SOURCE_CHANGED", path, None, "changed during graph traversal")
    return {"protocol": 1, "request_id": request["request_id"], "ok": True,
            "ir": module_to_dict(module), "sources": observed,
            "derived_members": frontend.derived_members}


def main():
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if sys.version_info < (3, 10):
                raise RuntimeError("saved graph worker requires Python 3.10 or newer")
            result = run(request)
    except Exception as error:
        detail = getattr(error, "diagnostic", None) or {
            "code": "GRAPH_WORKER_FAILED", "path": request["vi_path"],
            "node": None, "detail": "{}: {}".format(type(error).__name__, error)}
        result = {"protocol": 1, "request_id": request["request_id"],
                  "ok": False, "diagnostic": detail}
    sys.stdout.write(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
