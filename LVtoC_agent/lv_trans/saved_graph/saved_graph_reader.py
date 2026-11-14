"""Read saved VI graphs within explicit request roots."""

import hashlib
from pathlib import Path


def read_saved_graph(request, connector_cache=None, *, checkpoint=lambda: None):
    from .direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from .._vendor.lvkit.cache_paths import request_cache
    from ..ir.serialize import module_to_dict

    checkpoint()
    roots = [Path(p).resolve(strict=True) for p in request["allowed_roots"]]
    cache = Path(request["cache"]).resolve(strict=True)

    class ScopedFrontend(DirectGraphFrontend):
        def load(self, path, *, connector_only=False):
            checkpoint()
            resolved = Path(path).resolve(strict=True)
            if not any(resolved == root or root in resolved.parents for root in roots + [cache]):
                raise GraphFrontendError("SOURCE_OUT_OF_SCOPE", resolved, None, "outside explicit source roots")
            return super().load(resolved, connector_only=connector_only)

    with request_cache(cache):
        frontend = ScopedFrontend(vilib_root=request.get("vilib_root"),
                                  external_calls=request.get("external_calls"), connector_cache=connector_cache,
                                  checkpoint=checkpoint)
        module = frontend.build(request["vi_path"])
    observed = dict(frontend.sources)
    observed.update(frontend.containers)
    for path, expected in observed.items():
        checkpoint()
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise GraphFrontendError("SOURCE_CHANGED", path, None, "changed during graph traversal")
    return {"protocol": 1, "request_id": request["request_id"], "ok": True,
            "ir": module_to_dict(module), "sources": observed,
            "derived_members": frontend.derived_members}
