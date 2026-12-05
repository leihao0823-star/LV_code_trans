"""Read saved VI graphs within explicit request roots."""

import hashlib
from pathlib import Path


def extra_vilib_roots(roots):
    return sorted({Path(root).resolve() for root in roots
                   if Path(root).name.casefold() == "extravilib" and Path(root).is_dir()})


def read_saved_graph(request, connector_cache=None, *, checkpoint=lambda: None, authorize_dependency=None):
    from .direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from .._vendor.lvkit.cache_paths import request_cache
    from ..ir.serialize import module_to_dict

    checkpoint()
    roots = [Path(p).resolve(strict=True) for p in request["allowed_roots"]]
    cache = Path(request["cache"]).resolve(strict=True)
    extra_libraries = extra_vilib_roots(roots)

    def allowed(path):
        return any(path == root or root in path.parents for root in roots)

    class ScopedFrontend(DirectGraphFrontend):
        def saved_reference_path(self, caller, tokens):
            if tokens and tokens[0] == "<extravilib>" and extra_libraries:
                if len(extra_libraries) != 1:
                    raise GraphFrontendError("AMBIGUOUS_EXTRA_VILIB", caller, None,
                                             "Multiple explicit ExtraVILib roots for " + "/".join(tokens))
                if len(tokens) < 2 or any(not part or part in (".", "..") or Path(part).name != part
                                          for part in tokens[1:]):
                    return None
                base = extra_libraries[0]
                target = base.joinpath(*tokens[1:]).resolve()
                return target if base in target.parents else None
            return super().saved_reference_path(caller, tokens)

        def source_path(self, path):
            resolved = super().source_path(path)
            if not (allowed(resolved) or resolved == cache or cache in resolved.parents):
                checkpoint()
                if (authorize_dependency is None or resolved.suffix.lower() != ".vi" or
                        not authorize_dependency(resolved)):
                    raise GraphFrontendError("SOURCE_OUT_OF_SCOPE", resolved, None, "outside explicit source roots")
                roots.append(resolved)
            return resolved

    library = request.get("vilib_root")
    library_roots = {}
    if len(extra_libraries) == 1:
        library_roots["<extravilib>"] = extra_libraries[0]
    if library and Path(library).name.lower() == "vi.lib":
        install = Path(library).resolve().parent
        for marker, folder in (("<instrlib>", "instr.lib"), ("<userlib>", "user.lib"), ("<resource>", "resource")):
            candidate = (install / folder).resolve()
            if allowed(candidate) and candidate.is_dir():
                library_roots[marker] = candidate
    with request_cache(cache):
        frontend = ScopedFrontend(vilib_root=library, library_roots=library_roots,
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
