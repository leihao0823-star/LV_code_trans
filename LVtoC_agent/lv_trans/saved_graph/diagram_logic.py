"""Inspect every saved diagram independently of executable lowering."""

import hashlib
from pathlib import Path
import xml.etree.ElementTree as ET

from .analysis_codegen import library_call_contract


def describe_diagram(frontend, path):
    """Return scoped operations, directed dataflow and the native heap inventory.

    IDs are local to the source digest. A signal may fan out and a structure
    may connect two terminals internally without a corresponding heap signal.
    """
    from .._vendor.lvkit.graph.op_walk import correlate_property_terminals
    from .direct_graph_frontend import GraphFrontendError, external_call_pins

    key = frontend.load(path)
    context = frontend.contexts[key]
    graph = frontend.graph
    heap = ET.parse(frontend.xml[key][0])
    definitions = {e.get("uid"): e for e in heap.iter() if e.get("class") and e.get("uid")}
    nodes = graph.iter_nodes(key)

    def local(value):
        if isinstance(value, str):
            if value == key:
                return "@panel"
            if value.startswith(key + "::"):
                return value[len(key) + 2:]
        if isinstance(value, list):
            return [local(item) for item in value]
        if isinstance(value, dict):
            return {k: local(v) for k, v in value.items()}
        return value

    def port(t):
        return {"id": local(t.id), "slot": t.index, "direction": t.direction,
                "name": t.name or t.display_name, "type": t.type_descriptor(),
                "default": t.default_value, "dco": t.dco_uid, "field": t.field_path,
                "inverted": t.inverted, "error_cluster": t.is_error_cluster}

    scopes = []
    signals = []
    membership = {}
    parts = {}
    for diagram in (e for e in heap.iter() if e.get("class") == "diag"):
        scope = diagram.get("uid")
        members = [e.get("uid") for e in diagram.findall("nodeList/*")]
        scopes.append({"id": scope, "members": members})
        for uid in members:
            membership[uid] = scope
            saved = definitions[uid]
            parts[uid] = {"class": saved.get("class"), "scope": scope,
                          "terminals": [t.get("uid") for t in saved.findall("termList/*")]}
            if saved.get("class") == "sRN":
                parts[uid]["boundary_dcos"] = {
                    t.get("uid"): t.find("dco").get("uid") for t in saved.findall("termList/*")
                    if t.find("dco") is not None}
        for ref in diagram.findall("signalList/*"):
            saved = definitions[ref.get("uid")]
            signals.append({"id": saved.get("uid"), "scope": scope,
                            "ends": [t.get("uid") for t in saved.findall("termList/*")]})

    operations = []
    control_names = None
    for n in nodes:
        uid = local(n.id)
        # Retain semantic fields (including selector ranges, sequence locals,
        # formula text and event specs) while avoiding duplicated type trees.
        detail = n.model_dump(mode="json", exclude_defaults=True,
                              exclude={"id", "vi_path", "terminals", "children", "front_panel",
                                       "lv_type", "bound_control_type", "bg_color"})
        record = {"id": uid, "kind": n.kind, "operation": n.display_name, "scope": membership.get(uid),
                  "parent": local(n.parent), "frame": n.frame, "detail": local(detail),
                  "ports": [port(t) for t in n.terminals]}
        if n.node_type in ("iUse", "polyIUse") and n.qualified_path in frontend.external_calls:
            call = {"call_uid": uid, "saved_path": n.qualified_path,
                    "contract": frontend.external_calls[n.qualified_path]}
            record["callee"] = dict(call, status="external_contract", pins=external_call_pins(heap, call))
        elif n.node_type in ("iUse", "polyIUse"):
            try:
                callee = frontend.resolve_call(n)
            except GraphFrontendError as exc:
                record["callee"] = {"saved_path": n.qualified_path, "status": exc.diagnostic["code"]}
            else:
                called = frontend.contexts[callee]
                labels = {(t.index, t.direction): t.name for t in called.inputs + called.outputs}
                for terminal in record["ports"]:
                    terminal["callee_label"] = labels.get((terminal["slot"], terminal["direction"]))
                record["callee"] = {"saved_path": n.qualified_path, "status": "connector_read",
                                    "sha256": frontend.sources[callee]}
        if n.node_type == "propNode":
            record["property_rows"] = [
                {"name": prop.name, "terminal": local(t.id) if t else None,
                 "action": {"input": "write", "output": "read"}.get(t.direction) if t else None}
                for prop, t in correlate_property_terminals(n.properties, n.terminals, n.property_value_terminal_ids)]
        if n.node_type == "extFunc":
            record["library_call"] = library_call_contract(definitions[uid])
        if uid in definitions:
            saved = definitions[uid]
            events = saved.findall("EventNodeEvents/*")
            if events:
                if control_names is None:
                    panel_heap = ET.parse(frontend.xml[key][1])
                    control_names = {}
                    for control in panel_heap.iter("ddo"):
                        label = control.find(".//*[@class='label'][partID='16']/textRec/text")
                        if label is not None and label.text:
                            control_names[control.get("uid")] = label.text.strip('"')
                record["events"] = [dict({field.tag: field.text for field in event},
                                         control=control_names.get(event.findtext("ddoUID"))) for event in events]
            frames = [e.get("uid") for e in saved.findall("diagramList/*")]
            if frames:
                record["diagrams"] = frames
            border = {}
            for group in ("tunnelList", "srDCOList", "loopIndexDCO", "loopTestDCO", "shiftRegList",
                          "selectorDCO", "ConditionDCOList", "loopCountDCO"):
                item = saved.find(group)
                if item is not None and (item.get("uid") or len(item)):
                    border[group] = ET.tostring(item, encoding="unicode").strip()
            if border:
                record["border"] = border
        operations.append(record)

    wires = []
    for wire in graph.get_wires(key, include_internal=True):
        wires.append({"source": [local(wire.source.node_id), local(wire.source.terminal_id)],
                      "dest": [local(wire.dest.node_id), local(wire.dest.terminal_id)]})
    panel = {}
    for group in ("inputs", "outputs", "off_pane_inputs", "off_pane_outputs"):
        panel[group] = [port(t) for t in getattr(context, group)]
    described = {r["id"] for r in operations}
    boundary = {uid for uid, part in parts.items() if part["class"] == "sRN"}
    aliases = {}
    for record in operations:
        uid = record["id"]
        if (uid in parts and parts[uid]["class"] == "statVIRef" and len(parts[uid]["terminals"]) == 1
                and [p["id"] for p in record["ports"]] == [uid]):
            aliases[uid] = parts[uid]["terminals"][0]
    represented = set()
    for wire in wires:
        a, b = wire["source"][1], wire["dest"][1]
        a, b = aliases.get(a, a), aliases.get(b, b)
        represented.add((a, b))
    # The first physical terminal drives the remaining terminals of its net.
    # Check every directed branch, including each destination of a fan-out.
    unresolved = []
    for signal in signals:
        ends = signal["ends"]
        if len(ends) < 2 or any((ends[0], dst) not in represented for dst in ends[1:]):
            unresolved.append(signal["id"])
    if hashlib.sha256(Path(key).read_bytes()).hexdigest() != frontend.sources[key]:
        raise GraphFrontendError("SOURCE_CHANGED", key, None, "source changed during diagram inspection")
    return {"schema_version": 1, "vi": key, "sha256": frontend.sources[key],
            "description": context.description, "panel": panel, "diagrams": scopes,
            "native_nodes": parts, "signals": signals, "nodes": operations, "wires": wires,
            "physical_terminal_aliases": aliases,
            "coverage": {"unmapped_nodes": sorted(set(parts) - described - boundary),
                         "signal_gaps": unresolved}}
