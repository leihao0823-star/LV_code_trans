"""Explicit, bounded Workbench naming advice using request-owned child agents."""

import json
import threading

from ..agent.subtask_contracts import SubVIAnalysisJob, SubVIAnalysisOutcome
from ..application.subvi_analysis import SubVIAnalysisRunner
from ..ir.serialize import module_from_dict
from .local_names import apply_local_names, evidence_name


_PROMPT = (
    "Suggest private LabVIEW call-result variable names. Use only words in the cited labels. "
    "Do not add numeric suffixes. End names with _result. Return only JSON "
    '{"items":[{"id":"N01","name":"pin_result","evidence":["2"]}]}. '
    "Abstain with null and an empty evidence list. Correct a rejected suggestion only using the same labels."
)


class _NamingChildren(SubVIAnalysisRunner):
    def __init__(self, factory, output):
        super().__init__(None, output, client_factory=factory, max_workers=2, max_vis=2, timeout_seconds=40)
        self._revision = threading.Lock()

    def _ask(self, client, items, stop):
        pieces = []
        size = 0
        payload = json.dumps({"items": items}, ensure_ascii=True, separators=(",", ":"))
        stream = client.stream([{"role": "system", "content": _PROMPT}, {"role": "user", "content": payload}], stop)
        try:
            for part in stream:
                size += len(part)
                if size > 16000:
                    raise ValueError("Naming reply too large")
                pieces.append(part)
        finally:
            stream.close()
        value = "".join(pieces).strip()
        if value.startswith("\x60\x60\x60"):
            value = value.split("\n", 1)[1].rsplit("\x60\x60\x60", 1)[0].strip()
        decoded = json.loads(value)
        if type(decoded) is not dict or set(decoded) != {"items"} or type(decoded["items"]) is not list:
            raise ValueError("Invalid naming reply")
        return decoded["items"]

    @staticmethod
    def _accept(items, answer):
        by_id = {item["id"]: item for item in items}
        candidates = {}
        for item in answer:
            if type(item) is not dict or type(item.get("id")) is not str or item["id"] not in by_id:
                continue
            key = item["id"]
            if key in candidates:
                candidates[key] = None
                continue
            candidates[key] = evidence_name(by_id[key]["facts"], item)
        return {key: name for key, name in candidates.items() if name}

    def analyze_one(self, job, stop_event=None, *, use_cache=False):
        client = self._thread_client.value
        try:
            items = json.loads(job.pseudo_code)
            answer = self._ask(client, items, stop_event)
            selected = self._accept(items, answer)
            rejected = {r["id"] for r in answer if type(r) is dict and type(r.get("id")) is str
                        and r.get("name") is not None and r["id"] not in selected}
            retry = [dict(row, check="Cite the evidence that supports every word.")
                     for row in items if row["id"] in rejected]
            if retry and not self._stopped(stop_event) and self._revision.acquire(blocking=False):
                try:
                    selected.update(self._accept(retry, self._ask(client, retry, stop_event)))
                except (ValueError, RuntimeError, OSError, InterruptedError):
                    pass  # Keep already validated suggestions from this child.
            outcome = SubVIAnalysisOutcome(job=job, status="succeeded", summary=json.dumps(selected))
            self._emit_done(outcome)
            return outcome
        finally:
            client.close_scope()


def suggest_workbench_names(execution, workspace, artifacts):
    """Called only on explicit user opt-in. No paths, literals or IR leave the request."""
    client = execution.client
    create = getattr(client, "_new_child_client", None)
    profile = getattr(client, "profile", None)
    if not callable(create) or profile is None:
        return {}, {"status": "unavailable", "accepted": 0}
    subjects = {}
    items = []
    for key, artifact in sorted(artifacts.items()):
        if not artifact.ok:
            continue
        _, plan = apply_local_names(module_from_dict(artifact.ir))
        for row in plan:
            if row["reason"] != "structural_ordinal":
                continue
            identity = "N{:02d}".format(len(items) + 1)
            labels = [row["producer"], *row["return_fields"], *row["destination_fields"]]
            facts = {str(i): value for i, value in enumerate(dict.fromkeys(labels), 1) if value}
            items.append({"id": identity, "facts": facts})
            subjects[identity] = key, row["old"]
            if len(items) >= 16:
                break
        if len(items) >= 16:
            break
    if not items:
        return {}, {"status": "no_candidates", "accepted": 0}
    runner = _NamingChildren(lambda: create(profile), workspace.path)
    jobs = [SubVIAnalysisJob(str(workspace.path / ("name-group-{}.vi".format(i))),
                             json.dumps(items[i:i+8], ensure_ascii=True)) for i in range(0, len(items), 8)]
    outcomes = runner.analyze_many(jobs, execution.stop_event)
    by_vi = {}
    for outcome in outcomes:
        if outcome.status == "succeeded":
            for identity, name in json.loads(outcome.summary).items():
                key, symbol = subjects[identity]
                by_vi.setdefault(key, {})[symbol] = name
    return by_vi, {"status": "finished", "suggested": sum(map(len, by_vi.values())),
                   "items": len(items), "child_statuses": [row.status for row in outcomes]}
