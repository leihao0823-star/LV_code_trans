"""Fresh saved graphs served by an owned Python 3.10 process."""

from __future__ import annotations

from collections import OrderedDict
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys


@contextlib.contextmanager
def _per_vi_xml_cache():
    from lvkit import cache_paths, extractor

    original = extractor._cache_target

    def per_vi(path):
        cache_paths.cleanup_legacy_cache()
        target, _, _ = cache_paths.classify(path, "extract")
        identity = os.path.normcase(str(path.resolve(strict=True)))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        key = hashlib.sha256((identity + "\0" + digest).encode("utf-8")).hexdigest()[:24]
        return target.with_name("vi-" + key)

    extractor._cache_target = per_vi
    try:
        yield
    finally:
        extractor._cache_target = original


def run(request, connector_cache=None):
    from .direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from ..ir.serialize import module_to_dict

    roots = [Path(p).resolve(strict=True) for p in request["allowed_roots"]]
    cache = Path(request["cache"]).resolve(strict=True)
    os.environ["LVKIT_CACHE_DIR"] = str(cache)

    class ScopedFrontend(DirectGraphFrontend):
        def load(self, path, *, connector_only=False):
            resolved = Path(path).resolve(strict=True)
            if not any(resolved == root or root in resolved.parents for root in roots + [cache]):
                raise GraphFrontendError("SOURCE_OUT_OF_SCOPE", resolved, None, "outside explicit source roots")
            return super().load(resolved, connector_only=connector_only)

    frontend = ScopedFrontend(vilib_root=request.get("vilib_root"),
                              external_calls=request.get("external_calls"), connector_cache=connector_cache)
    with _per_vi_xml_cache():
        module = frontend.build(request["vi_path"])
    observed = dict(frontend.sources)
    observed.update(frontend.containers)
    for path, expected in observed.items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise GraphFrontendError("SOURCE_CHANGED", path, None, "changed during graph traversal")
    return {"protocol": 1, "request_id": request["request_id"], "ok": True,
            "ir": module_to_dict(module), "sources": observed,
            "derived_members": frontend.derived_members}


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
