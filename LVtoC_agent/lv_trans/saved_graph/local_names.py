"""Allocate saved call-result locals from verified lexical reads and wire roles."""

import keyword
import re
from collections import Counter, defaultdict

from ..ir.serialize import module_from_dict, module_to_dict


_RESULT_UID = re.compile(r"(.+)_result_([0-9]+)$")


def _expressions(value, parent=None):
    if isinstance(value, dict):
        yield value, parent
        for child in value.values():
            yield from _expressions(child, value)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _expressions(child, parent)


def _op(value, kind):
    return isinstance(value, dict) and value.get("op") == kind


def _label(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _projection(value):
    if _op(value, "member") and len(value["args"]) == 1 and _op(value["args"][0], "read"):
        return value["args"][0]
    return None


def _destinations(values):
    fields = defaultdict(set)
    for value, _ in values:
        if not _op(value, "invoke") or len(value.get("args", [])) != 3:
            continue
        fn, _, updates = value["args"]
        receiver = _projection(fn)
        if receiver is None or receiver["name"] != "_front" or fn["name"] != "replace_fields" or not _op(updates, "list"):
            continue
        for update in updates["args"]:
            if not _op(update, "tuple") or len(update["args"]) != 2:
                continue
            path, rhs = update["args"]
            read = _projection(rhs)
            if read is None or not _op(path, "list") or not path["args"]:
                continue
            terminal = path["args"][-1]
            if not _op(terminal, "tuple") or len(terminal["args"]) != 2:
                continue
            field = terminal["args"][1]
            if _op(field, "constant") and isinstance(field["value"], str):
                fields[id(read)].add(_label(field["value"]))
    return fields


def _candidates(function, values, aliases, other_reads):
    bindings = defaultdict(list)
    occurrences = defaultdict(list)
    for value, parent in values:
        if _op(value, "read"):
            occurrences[value["name"]].append((value, parent))
        attrs = value.get("attrs", {})
        targets = attrs.get("targets", [])
        if attrs.get("operation") == "assign" and len(targets) == 1 and _op(targets[0], "read"):
            bindings[targets[0]["name"]].append(attrs)
    destinations = _destinations(values)
    for old, definitions in bindings.items():
        match = _RESULT_UID.fullmatch(old)
        if not match or len(definitions) != 1 or old in other_reads:
            continue
        definition = definitions[0]
        expression = definition["expression"]
        if not _op(expression, "invoke") or not expression["args"]:
            continue
        callee = expression["args"][0]
        if not _op(callee, "read") or callee["name"] != "call_" + match[1] or callee["name"] not in aliases:
            continue
        uses = [(value, parent) for value, parent in occurrences[old] if value is not definition["targets"][0]]
        if not uses or any(_projection(parent) is not value for value, parent in uses):
            continue
        ports = sorted({parent["name"] for _, parent in uses})
        sinks = [destinations[id(value)] for value, _ in uses]
        sink = set.union(*sinks) if all(sinks) else set()
        selector = [(key, value["value"]) for key, value in expression.get("keywords", [])
                    if key in ("ring", "selector", "case_selector") and _op(value, "constant")
                    and type(value["value"]) is int and 0 <= value["value"] <= 65535]
        role = _label(ports[0]) if len(ports) == 1 else "_".join(match[1].split("_")[-4:])
        proposals = []
        if len(sink) == 1 and next(iter(sink)):
            proposals.append((next(iter(sink)) + "_result", "destination_field"))
        if selector:
            suffix = "_".join("{}_{}".format(key, number) for key, number in selector)
            proposals.append((role + "_" + suffix + "_result", "saved_selector"))
        proposals.append((role + "_result", "return_role"))
        yield old, role, proposals, {"scope": function["attrs"]["name"], "uid": match[2],
            "producer": match[1], "return_fields": ports, "destination_fields": sorted(sink),
            "selectors": selector, "statement": definition.get("id", "")}, occurrences[old]


def evidence_name(facts, item):
    if type(item) is not dict or set(item) != {"id", "name", "evidence"}:
        return None
    name, cited = item["name"], item["evidence"]
    if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,53}", name)
            or not name.endswith("_result") or keyword.iskeyword(name)
            or not isinstance(cited, list) or not 1 <= len(cited) <= 6
            or any(type(i) is not str or i not in facts for i in cited)):
        return None
    terms = set(name.split("_")) - {"result", "output", "array", "cluster", "data", "value"}
    supported = {word for key in cited for word in _label(facts[key]).split("_")}
    return name if terms and terms <= supported else None


def apply_local_names(module, advice=None):
    """Rename only private local bind/read pairs; preserve the saved IR's interface."""
    payload = module_to_dict(module)
    if not payload["body"] or payload["body"][0]["attrs"].get("structured_profile") is None:
        return module, []
    metadata = payload["body"][0]["attrs"]
    functions = [f for f in payload["body"] if f["kind"] == "function"]
    if not functions:
        return module, []
    values = [list(_expressions(f["children"])) for f in functions]
    readers = Counter(name for block in values for name in {v["name"] for v, _ in block if _op(v, "read")})
    imports = {alias or name for entry in metadata["imports"] for name, alias in entry["names"]}
    locked = imports | set(metadata["result_fields"]) | {metadata["entry"], metadata["result_name"]}
    locked.update(f["attrs"]["name"] for f in functions)
    locked.update(p["name"] for f in functions for p in f["attrs"]["parameters"])
    reserved = set(readers) | locked
    external = locked | {n for n, count in readers.items() if count > 1}
    candidates = [row for f, block in zip(functions, values)
                  for row in _candidates(f, block, imports, external)]
    competing = Counter(name for _, _, choices, _, _ in candidates for name in {p[0] for p in choices})
    proposed_names = Counter((advice or {}).values())
    plan = []
    for old, role, choices, proof, occurrences in sorted(candidates, key=lambda row: (int(row[3]["uid"]), row[0])):
        def available(name):
            return bool(re.fullmatch(r"[a-z][a-z0-9_]{0,53}", name) and name not in reserved and not keyword.iskeyword(name))

        proposal = next(((name, reason) for name, reason in choices if competing[name] == 1 and available(name)), None)
        if proposal is None:
            suggested = (advice or {}).get(old)
            if suggested and proposed_names[suggested] == 1 and competing[suggested] == 0 and available(suggested):
                # The child only receives these exact labels. Recheck at the lexical assignment boundary.
                labels = [proof["producer"], *proof["return_fields"], *proof["destination_fields"]]
                facts = {str(i): value for i, value in enumerate(dict.fromkeys(labels), 1) if value}
                cited = [i for i, value in facts.items()
                         if set(suggested.split("_")) & set(_label(value).split("_"))]
                if evidence_name(facts, {"id": old, "name": suggested, "evidence": cited}) == suggested:
                    proposal = (suggested, "subagent_grounded")
        if proposal is None:
            role = role[:32].rstrip("_")
            if not role or not role[0].isalpha():
                role = "subvi_value"
            for index in range(1, len(reserved) + 2):
                name = "{}_call_{:02d}_result".format(role, index)
                if available(name):
                    proposal = (name, "structural_ordinal")
                    break
        name, reason = proposal
        reserved.add(name)
        for value, _ in occurrences:
            value["name"] = name
        plan.append({"old": old, "name": name, "reason": reason, **proof})
    return (module_from_dict(payload), plan) if plan else (module, plan)
