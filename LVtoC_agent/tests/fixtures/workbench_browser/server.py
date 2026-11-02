"""Deterministic in-memory facade behind the real workbench HTTP middleware.

No database, model, VI, secret, native picker, or user file is accessed. The
fixture is an HTTP/UI oracle, not a production execution or publication oracle.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import socket
import sys
import threading
import time
import traceback


CONFIG = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
OUT = Path(CONFIG["out"]).resolve()
RUNTIME = Path(CONFIG["runtime_root"]).resolve()
ASSETS = Path(CONFIG["assets_root"]).resolve()
INPUTS = Path(CONFIG["inputs"]).resolve()
ROWS = json.loads(Path(CONFIG["runtime_manifest"]).read_bytes())["files"]
for row in ROWS:
    if not row["path"].startswith("lv_trans/"):
        continue
    path = (RUNTIME / row["path"]).resolve()
    assert RUNTIME in path.parents and path.is_file()
    blob = path.read_bytes()
    assert len(blob) == row["size"] and hashlib.sha256(blob).hexdigest() == row["sha256"]
sys.path.insert(0, str(RUNTIME))
import uvicorn
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from lv_trans.workbench.api.app import create_app
from lv_trans.workbench.api.auth import BootstrapAuth
from lv_trans.workbench.artifacts import ArtifactRecord, ArtifactPreview
from lv_trans.workbench.models import ConversationSummary, ConversationState, MessageRecord, RunRecord


def inside(path, root):
    return path == root or root in path.parents


REQUESTS, WIRE, GUARD = [], [], []
RELEASE = threading.Event()
COUNT = CONFIG["concurrency"]
assert COUNT in (1, 3)
HISTORY = CONFIG.get("history", 100)
assert HISTORY in (100, 1000)
SIZE = CONFIG["size"]
assert SIZE in (10000, 100000, 1000000)
MODE = CONFIG.get("scenario", "normal")
assert MODE in ("normal", "single-root", "shared-multi-root", "scc-blocked", "cancel", "sse-resume")
SAMPLES = {n: (INPUTS / ("preview-" + str(n) + ".txt")).read_bytes() for n in (10000, 100000, 1000000)}
manifest = json.loads((INPUTS / "manifest.json").read_bytes())
for item in manifest["samples"]:
    assert hashlib.sha256(SAMPLES[item["bytes"]]).hexdigest() == item["sha256"]


def record(kind, **values):
    REQUESTS.append(dict(t=time.monotonic(), kind=kind, **values))


def projection(status="running"):
    return dict(status=status, phase="synthetic", error="", text="", reasoning="", tools=[],
                pending_approval=None, attachments=[], artifact_ids=[], cancel_requested=False,
                force_cancel_requested=False, terminal=status != "running", last_sequence=1)


PROJECT = {"background-" + str(i): projection() for i in range(COUNT)}
STREAMS = {cid: 0 for cid in PROJECT}
STATES = {cid: ConversationState(cid, 1) for cid in ["selected"] + list(PROJECT)}


def run_id(cid):
    return "run-" + cid


def summary(cid):
    return ConversationSummary(cid, "A16 synthetic " + cid, "2026-01-01", "2026-01-01", 1)


class Settings:
    def __init__(self, scope):
        self.scope = scope
        self.capabilities = {"secret_write": False}

    def to_dto(self):
        fields = {"chat": dict(provider="GPT", model="synthetic", base_url="http://127.0.0.1",
                               protocol="openai", reasoning_effort="high", thinking_enabled=False),
                  "agent": dict(supplemental_prompt="", enabled_skill_ids=[], max_agent_rounds=1,
                                max_tool_calls=1, context_budget_chars=1000), "conversion": {}}[self.scope]
        return dict(scope=self.scope, revision=1, fields=fields, catalog=None,
                    capabilities=dict(self.capabilities), provenance=[], has_secret=False)


class Facade:
    def __getattr__(self, name):
        record("unexpected_facade", name=name)
        raise RuntimeError("fixture denies " + name)

    def list_conversations(self, **kwargs):
        return [summary(cid) for cid in STATES], None

    def conversation_activity(self, ids):
        return {cid: dict(active_run=(dict(request_id=run_id(cid), status=PROJECT[cid]["status"],
                                           phase=PROJECT[cid]["phase"], last_sequence=PROJECT[cid]["last_sequence"])
                                     if cid in PROJECT and not PROJECT[cid]["terminal"] else None),
                          has_pending_approval=False) for cid in ids}

    def get_conversation(self, cid):
        assert cid in STATES
        return summary(cid)

    def get_conversation_state(self, cid):
        return STATES[cid]

    def save_conversation_state(self, cid, revision, value):
        assert revision == STATES[cid].revision
        STATES[cid] = replace(value, revision=revision + 1)
        record("synthetic_draft", cid=cid, revision=revision + 1)
        return STATES[cid]

    def list_message_page(self, cid, **kwargs):
        if cid == "selected":
            end = kwargs.get("before_ordinal") or HISTORY + 1
            start = max(1, end - kwargs.get("limit", 100))
            rows = [MessageRecord("message-" + str(i), cid, i, "preview-run", "assistant", "text", 1,
                                  {"content": "A16_HISTORY_" + str(i) + " seed42 plain text"}) for i in range(start, end)]
            record("messages", cid=cid, first=start, last=end - 1, count=len(rows))
            return rows, None, start if start > 1 else None
        p = PROJECT[cid]
        rows = [MessageRecord("initial-" + cid, cid, 1, run_id(cid), "assistant", "text", 1,
                              {"content": "A16 background plain history"})]
        if p["terminal"]:
            rows.append(MessageRecord("terminal-" + cid, cid, 2, run_id(cid), "assistant", "text", 1,
                                      {"content": p["text"]}))
        record("messages", cid=cid, count=len(rows), terminal=p["terminal"])
        return rows, None, None

    def get_run(self, cid, rid):
        if rid == "preview-run":
            p = projection("completed")
            p["artifact_ids"] = ["warm-preview", "target-preview", "truncated-preview"]
        else:
            assert cid in PROJECT and rid == run_id(cid)
            p = PROJECT[cid]
        return RunRecord(rid, cid, p["status"], p["phase"], "synthetic", "", {},
                         p["last_sequence"], dict(p), "now", "now", "now" if p["terminal"] else None)

    def get_settings(self, scope):
        return Settings(scope)

    def list_run_artifacts(self, cid, rid):
        assert (cid, rid) == ("selected", "preview-run")
        return [self.get_artifact(cid, rid, name) for name in ("warm-preview", "target-preview", "truncated-preview")]

    def get_artifact(self, cid, rid, artifact_id):
        assert (cid, rid) == ("selected", "preview-run") and artifact_id in ("warm-preview", "target-preview", "truncated-preview")
        return ArtifactRecord(artifact_id, rid, "python", "source", artifact_id + ".py", {}, {}, 1, "now", "now")

    def preview_artifact(self, cid, rid, artifact_id):
        self.get_artifact(cid, rid, artifact_id)
        size = 10000 if artifact_id == "warm-preview" else SIZE
        blob, truncated, total = SAMPLES[size], False, size
        if artifact_id == "truncated-preview":
            blob = (SAMPLES[10000] * 105)[:1024 * 1024]
            truncated, total = True, 1024 * 1024 + 128
        record("preview", artifact_id=artifact_id, bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest(),
               size_bytes=total, truncated=truncated, revision=1)
        return ArtifactPreview(artifact_id, artifact_id + ".py", blob.decode("utf-8"), truncated,
                               total, hashlib.sha256(blob).hexdigest(), 1)


def frame(cid, kind, watermark, **values):
    body = dict(kind=kind, watermark=watermark, **values)
    return ("event: " + {"ready": "run.ready", "event": "run.event", "complete": "run.complete"}[kind] +
            "\r\nid: " + run_id(cid) + ":" + str(watermark) + "\r\ndata: " +
            json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\r\n\r\n").encode("utf-8")


def event(cid, sequence, kind, payload):
    return frame(cid, "event", sequence, event=dict(schema_version=1, conversation_id=cid,
                 request_id=run_id(cid), sequence=sequence, timestamp="synthetic-now", type=kind, payload=payload))


router = APIRouter()


@router.get("/api/v1/agent/skills")
def skills():
    return {"skills": []}


@router.get("/api/v1/settings/chat/models")
def models(expected_revision: int):
    assert expected_revision == 1
    record("synthetic_models", expected_revision=expected_revision)
    return dict(models=[], source="catalog", notice="synthetic offline model list", revision=1)


@router.post("/__a16_release")
def release():
    record("release")
    RELEASE.set()
    return {"released": True}


@router.get("/__a16_state")
def state():
    return dict(streams=STREAMS, projections={cid: dict(status=p["status"], terminal=p["terminal"], error=p["error"]) for cid, p in PROJECT.items()},
                terminal_histories=[x["cid"] for x in REQUESTS if x["kind"] == "messages" and x.get("terminal")])


@router.get("/api/v1/conversations/{cid}/runs/{rid}/events")
def events(cid: str, rid: str, after: int = None):
    assert cid in PROJECT and rid == run_id(cid)
    STREAMS[cid] += 1
    connection = STREAMS[cid]
    record("stream_open", cid=cid, connection=connection, after=after)

    def send(blob, label):
        WIRE.append(dict(cid=cid, connection=connection, label=label, hex=blob.hex()))
        return blob

    def pump():
        p = PROJECT[cid]
        try:
            yield send(frame(cid, "ready", p["last_sequence"], snapshot=dict(p)), "ready")
            time.sleep(.15)
            if MODE == "sse-resume" and connection == 1:
                p.update(text="A16_KEPT", last_sequence=2)
                yield send(event(cid, 2, "assistant.delta", {"text": "A16_KEPT"}), "delta2")
                yield send(event(cid, 3, "assistant.delta", {"text": "_MUST_NOT_APPLY"})[:-2], "incomplete3")
                return
            while not RELEASE.wait(.1):
                if (OUT / "stop.signal").exists():
                    return
            suffix = "_REPLAY" if MODE == "sse-resume" else "A16_BACKGROUND_COMPLETE_" + cid
            sequence = p["last_sequence"] + 1
            p["text"] += suffix
            p["last_sequence"] = sequence
            yield send(event(cid, sequence, "assistant.delta", {"text": suffix}), "delta")
            status = "failed" if MODE == "scc-blocked" else "canceled" if MODE == "cancel" else "completed"
            error = "SYNTHETIC_SCC_BLOCKED_NOT_PUBLICATION" if MODE == "scc-blocked" else ""
            p.update(status=status, error=error, terminal=True, last_sequence=sequence + 1)
            yield send(event(cid, sequence + 1, "run.terminal", {"status": status, "error": error}), "terminal")
            yield send(frame(cid, "complete", sequence + 1), "complete")
        finally:
            record("stream_closed", cid=cid, connection=connection)
    return StreamingResponse(pump(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen(128)
port = sock.getsockname()[1]
origin = "http://127.0.0.1:" + str(port)
auth = BootstrapAuth(launch_session="a16-fixture", ttl_seconds=120)
app = create_app(service=Facade(), auth=auth, expected_host="127.0.0.1:" + str(port),
                 service_origin=origin, assets_root=ASSETS)
previous = len(app.router.routes)
app.include_router(router)
app.router.routes[:] = app.router.routes[previous:] + app.router.routes[:previous]


@app.middleware("http")
async def observe(request, call_next):
    record("http", method=request.method, path=request.url.path, query=request.url.query)
    try:
        response = await call_next(request)
    except Exception as error:
        record("response_exception", path=request.url.path, error_type=type(error).__name__)
        raise
    record("response", path=request.url.path, status=response.status_code)
    return response


# Windows platform probing is irrelevant to this facade and must not spawn cmd.
import platform
platform._syscmd_ver = lambda system="", release="", version="", supported_platforms=None: (system, release, version)
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)


def deny(event_name, reason):
    GUARD.append(dict(event=event_name, reason=reason, stack=[dict(file=x.filename, line=x.lineno, name=x.name) for x in traceback.extract_stack(limit=8)]))
    raise PermissionError("offline fixture denied " + event_name)


def audit(event_name, arguments):
    read_roots = [OUT, INPUTS, ASSETS, RUNTIME, Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()]
    if event_name == "open" and isinstance(arguments[0], (str, bytes)):
        p = Path(arguments[0]).resolve()
        mode, flags = arguments[1:3]
        writing = isinstance(mode, str) and any(x in mode for x in "wax+") or isinstance(flags, int) and bool(flags & 0x70b)
        if writing and not inside(p, OUT):
            deny(event_name, "outside owned output mutation")
        if not writing and not any(inside(p, root) for root in read_roots):
            deny(event_name, "outside explicit runtime/fixture roots")
    if event_name in ("os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.replace", "os.chmod", "os.utime"):
        targets = arguments[:2] if event_name in ("os.rename", "os.replace") else arguments[:1]
        for target in targets:
            if isinstance(target, (str, bytes)) and not inside(Path(target).resolve(), OUT):
                deny(event_name, "outside owned output mutation")
    if event_name in ("sqlite3.connect", "subprocess.Popen", "os.system", "ctypes.dlopen", "socket.connect", "socket.bind"):
        deny(event_name, "not admitted by synthetic facade")
sys.addaudithook(audit)


async def main():
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, loop="asyncio", lifespan="off", timeout_graceful_shutdown=1))
    async def watch():
        while not (OUT / "stop.signal").exists():
            await asyncio.sleep(.1)
        server.should_exit = True
    task = asyncio.create_task(watch())
    print(json.dumps(dict(origin=origin, bootstrap=auth.bootstrap_url(port))), flush=True)
    try:
        await server.serve(sockets=[sock])
    finally:
        task.cancel()
        write = dict(requests=REQUESTS, wire=WIRE, guard=GUARD, streams=STREAMS, projections=PROJECT,
                     runtime_root=str(RUNTIME), assets_root=str(ASSETS), scope="synthetic DTO/UI replay only")
        (OUT / "server-results.json").write_text(json.dumps(write, ensure_ascii=False, indent=2), encoding="utf-8")


try:
    loop.run_until_complete(main())
finally:
    loop.close()
    sock.close()
