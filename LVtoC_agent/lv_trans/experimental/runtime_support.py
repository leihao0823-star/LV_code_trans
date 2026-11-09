"""Explicit external-call seam for isolated saved-graph candidates."""

from contextvars import ContextVar

hls_provider = ContextVar("saved_graph_hls_provider", default=None)
json_provider = ContextVar("saved_graph_json_observer", default=None)


def hls_preprocess(system_info):
    provider = hls_provider.get()
    if provider is None:
        raise RuntimeError("Packed HLS external provider is required")
    outputs = provider(system_info)
    return outputs[1], outputs[3]


def flatten_json(value, node_id):
    import json
    if not isinstance(value, (list, tuple)) or any(type(x) is not int or not -(1 << 31) <= x < (1 << 31) for x in value):
        raise NotImplementedError("Only I32 JSON is qualified: " + str(node_id))
    return json.dumps(list(value), separators=(",", ":"), allow_nan=False)
