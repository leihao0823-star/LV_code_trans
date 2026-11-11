"""Saved evidence for the inactive side of Diagram Disable tunnels."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
import json

from ..ir.type_codec import type_to_dict
from .saved_graph_ir import saved_type


def _descriptor(terminal):
    value = terminal.lv_type
    return type_to_dict(saved_type(asdict(value) if value is not None else None))


@contextmanager
def _disabled_boundaries(graph, nodes, evidence):
    from .._vendor.lvkit.graph.models import DisableStructureNode
    from .._vendor.lvkit.models import DisableStructureKind

    selected = {}
    for node in nodes:
        if not isinstance(node, DisableStructureNode) or node.kind != DisableStructureKind.DIAGRAM:
            continue
        if node.active_frame is None or not 0 <= node.active_frame < len(node.frames):
            continue
        active = node.frames[node.active_frame].selector_value
        frames = {frame.selector_value for frame in node.frames}
        for terminal in node.terminals:
            if (getattr(terminal, "boundary", None) == "inner"
                    and getattr(terminal, "tunnel_type", None) == "commentTun"
                    and terminal.frame in frames and terminal.frame != active):
                selected[terminal.id] = (node.id, terminal)
    if not selected:
        yield
        return

    terminals = {t.id: t for node in nodes for t in node.terminals}
    wires = defaultdict(dict)
    blocked = []
    for node in nodes:
        for _, _, _, edge in graph.out_edges(node.id, keys=True, data=True):
            src, dst = edge.get("source"), edge.get("dest")
            if src is None or dst is None:
                continue
            for inner, other in ((src, dst), (dst, src)):
                if inner.terminal_id not in selected:
                    continue
                structure, _ = selected[inner.terminal_id]
                if edge.get("tunnel_type") == "commentTun" and src.node_id == dst.node_id == structure:
                    blocked.append((edge, src))
                    break
                if not edge.get("tunnel_type") and other.terminal_id in terminals:
                    descriptor = _descriptor(terminals[other.terminal_id])
                    if descriptor["kind"] != "Unknown":
                        wires[inner.terminal_id][json.dumps(descriptor, sort_keys=True)] = descriptor

    for uid, (_, terminal) in selected.items():
        descriptor = _descriptor(terminal)
        if descriptor["kind"] != "Unknown":
            evidence[uid] = (descriptor, "saved_disabled_frame_terminal")
        elif len(wires[uid]) == 1:
            evidence[uid] = (next(iter(wires[uid].values())), "saved_disabled_frame_wire")
        else:
            evidence[uid] = (type_to_dict(saved_type(None)), "disabled_frame_type_unresolved")

    try:
        # Leave saved topology intact and remove only cross-frame type flow.
        for edge, _ in blocked:
            edge["source"] = None
        yield
    finally:
        for edge, source in blocked:
            edge["source"] = source


def new_saved_graph():
    from .._vendor.lvkit.graph import InMemoryVIGraph

    class SavedEvidenceGraph(InMemoryVIGraph):
        def __init__(self):
            super().__init__()
            self.disabled_types = {}

        def _propagate_types_and_rematch(self, graph, vi_node_uids):
            nodes = [graph.nodes[uid]["node"] for uid in vi_node_uids if graph.nodes[uid].get("node") is not None]
            with _disabled_boundaries(graph, nodes, self.disabled_types):
                return super()._propagate_types_and_rematch(graph, vi_node_uids)

    return SavedEvidenceGraph()
