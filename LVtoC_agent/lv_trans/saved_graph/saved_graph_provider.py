"""Shared saved-graph admission and explicit process transport."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from ..application.context import ResourceLedger
from ..application.ports import ResourceOwner
from ..common.atomic import atomic_write_text
from ..extraction.models import ExtractionArtifact, ExtractionRequest
from ..ir.serialize import module_from_dict
from ..ir.structured_program import PROFILE, validate_program
from ..workbench.errors import WorkbenchError


@dataclass
class SavedGraphArtifact(ExtractionArtifact):
    """A distinct typed-IR payload; never advertised as Advisor pseudocode."""

    ir: object = None


@dataclass(frozen=True)
class WorkerObservation:
    supported: bool
    pending: bool


class _SavedGraphProvider(ResourceOwner):
    name = "lvkit_saved_graph"

    def __init__(self, *, workspace,
                 allowed_roots, vilib_root=None, external_calls=None,
                 timeout_seconds=30.0, max_response_bytes=64 * 1024 * 1024):
        self.workspace = workspace
        self.allowed_roots = tuple(Path(p).resolve(strict=True) for p in allowed_roots)
        if not self.allowed_roots:
            raise ValueError("Explicit saved-source roots are required")
        if not vilib_root:
            libraries = {p for p in self.allowed_roots if p.name.casefold() == "vi.lib" and p.is_dir()}
            if len(libraries) == 1:
                vilib_root = libraries.pop()
        self.vilib_root = str(Path(vilib_root).resolve(strict=True)) if vilib_root else None
        self.external_calls = json.loads(json.dumps(external_calls or {}))
        self.timeout_seconds = float(timeout_seconds)
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("Worker timeout must be finite and positive")
        if type(max_response_bytes) is not int or max_response_bytes <= 0:
            raise ValueError("Worker response limit must be positive")
        self.max_response_bytes = max_response_bytes
        self._cancel = threading.Event()
        self._serial = threading.Lock()
        self._state_lock = threading.Lock()
        self._active = False
        self._ledger = ResourceLedger()

    def resource_ledger(self):
        return self._ledger

    def capture_resource_cancel(self):
        return self._cancel.set

    def request_cancel(self):
        self._cancel.set()

    @property
    def cancelled(self):
        return self._cancel.is_set()

    def _failure(self, vi_path, code, message, stage, **details):
        issue = {"code": code, "message": message, "stage": stage,
                 "path": str(vi_path), "fatal": True, "retryable": False}
        issue.update(details)
        return SavedGraphArtifact(str(vi_path), self.name, False, errors=[issue],
                                  diagnostics={"worker": {"pending": self.resource_observation().pending}})

    def extract(self, request: ExtractionRequest) -> SavedGraphArtifact:
        activity = self.workspace.storage.begin_activity()
        try:
            return self._extract_request(request)
        finally:
            activity.finish(released=lambda: not self.resource_observation().pending)

    def _extract_request(self, request):
        path = request.resolved_vi_path
        if self._cancel.is_set():
            return self._failure(path, "CANCELED", "Saved graph request canceled", "preflight")
        if not path.is_file():
            return self._failure(path, "VI_NOT_FOUND", "Saved VI does not exist", "preflight")
        if not any(path == p or p in path.parents for p in self.allowed_roots):
            return self._failure(path, "SOURCE_OUT_OF_SCOPE", "Outside explicit source roots", "preflight")
        if request.need_pic or request.options:
            return self._failure(path, "GRAPH_OPTIONS_UNSUPPORTED", "Pictures and request options are not qualified", "preflight")
        if not self._serial.acquire(blocking=False):
            return self._failure(path, "GRAPH_WORKER_BUSY", "This request owner already has an active extraction", "admission")
        try:
            if not self.can_read():
                return self._failure(path, "GRAPH_OWNER_PENDING", "Previous parser execution has not exited", "admission")
            with self._state_lock:
                self._active = True
            result = self._extract(path)
        except WorkbenchError as error:
            result = self._failure(path, "GRAPH_STORAGE_FAILED", str(error), "storage")
        except Exception as error:
            result = self._failure(path, "GRAPH_PROVIDER_FAILED", "{}: {}".format(type(error).__name__, error), "provider")
        finally:
            with self._state_lock:
                self._active = False
            self._serial.release()
        result.diagnostics["worker"] = {**result.diagnostics.get("worker", {}),
                                        "pending": not self.can_read()}
        return result

    def _accept(self, path, original, request_id, raw):
        try:
            reply = json.loads(raw.decode("utf-8"))
            if not isinstance(reply, dict):
                raise ValueError("Worker envelope must be an object")
            if reply.get("protocol") != 1 or reply.get("request_id") != request_id or type(reply.get("ok")) is not bool:
                raise ValueError("Worker envelope identity mismatch")
            if not reply["ok"]:
                issue = reply["diagnostic"]
                details = {"path": str(issue.get("path") or path), "node": issue.get("node")}
                if isinstance(issue.get("execution_intent"), dict):
                    details["execution_intent"] = issue["execution_intent"]
                return self._failure(path, issue["code"], issue["detail"], "graph", **details)
            module = module_from_dict(reply["ir"])
            if module.capability_strategy != PROFILE or Path(module.vi_path).resolve() != path:
                raise ValueError("Worker IR profile or source mismatch")
            validate_program(module)
            if module.body[0].attrs["source_sha256"] != original:
                raise ValueError("Worker root source identity mismatch")
            sources = reply["sources"]
            if sources.get(str(path)) != original:
                raise ValueError("Worker root source observation missing")
            for source, expected in sources.items():
                observed = Path(source).resolve(strict=True)
                if not any(observed == p or p in observed.parents for p in self.allowed_roots + (self.workspace.path,)):
                    raise ValueError("Worker observed an out-of-scope source")
                if hashlib.sha256(observed.read_bytes()).hexdigest() != expected:
                    return self._failure(path, "SOURCE_CHANGED", "Saved source changed before acceptance",
                                         "accept", path=str(observed))
            derived = reply.get("derived_members", {})
            for member_path, origin in derived.items():
                member = Path(member_path).resolve(strict=True)
                archive = Path(origin["archive"]).resolve(strict=True)
                relative = Path(origin["member"])
                embedded = (archive == path and archive.suffix.lower() == ".vi" and len(relative.parts) == 1
                            and self.workspace.path / "cache" / "vins" in member.parents)
                if (self.workspace.path / "cache" not in member.parents or member.suffix.lower() != ".vi"
                        or (archive.suffix.lower() != ".llb" and not embedded) or relative.is_absolute()
                        or ".." in relative.parts or relative.name != member.name
                        or sources.get(str(member)) != origin["sha256"]
                        or sources.get(str(archive)) != origin["archive_sha256"]):
                    raise ValueError("Invalid derived archive member binding")
            return SavedGraphArtifact(str(path), self.name, True, ir=reply["ir"],
                                      diagnostics={"sources": sources, "derived_members": derived,
                                                   "source_kind": "saved_file", "memory_revision": "unknown"})
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            return self._failure(path, "GRAPH_INVALID_REPLY", "{}: {}".format(type(error).__name__, error), "accept")


class SavedGraphProvider(_SavedGraphProvider):
    """Explicit process transport for callers that select it directly."""

    def __init__(self, *, python_executable, dependency_path, **options):
        super().__init__(**options)
        self.python_executable = Path(python_executable).resolve(strict=True)
        self.dependency_path = Path(dependency_path).resolve(strict=True)
        self._process = None
        self._readers = []
        self._serve = False
        self._ready = False
        self._stderr = deque(maxlen=4)

    def fork(self, workspace):
        return SavedGraphProvider(python_executable=self.python_executable, dependency_path=self.dependency_path,
            workspace=workspace, allowed_roots=self.allowed_roots, vilib_root=self.vilib_root,
            external_calls=self.external_calls, timeout_seconds=self.timeout_seconds,
            max_response_bytes=self.max_response_bytes)

    def parser_environment(self):
        packages = sorted(self.dependency_path.glob("*.dist-info"))
        pinned = {p.name: hashlib.sha256((p / "METADATA").read_bytes()).hexdigest()
                  for p in packages if p.name.lower().startswith(
                      ("networkx-", "pillow-", "pydantic-", "pydantic_core-"))}
        return {"transport": "process", "python": str(self.python_executable),
                "dependencies": str(self.dependency_path), "packages": pinned}

    def open_reader(self):
        """A closure owns this lane until close_reader, including idle time."""
        self._serve = True

    def can_read(self):
        return self._ready or not self.resource_observation().pending

    def close_reader(self):
        with self._serial:
            if self._serve:
                self._cancel.set()
                self._stop_reader(graceful=True)

    def _stop_reader(self, *, graceful=False):
        self._ready = False
        process = self._process
        if process is None:
            return
        try:
            if graceful and process.poll() is None:
                try:
                    process.stdin.close()
                except OSError:
                    pass
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            for stop in (process.terminate, process.kill):
                if process.poll() is not None:
                    break
                try:
                    stop()
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        finally:
            for reader in self._readers:
                if reader.ident is not None:
                    reader.join(timeout=1)
            if process.poll() is not None and not any(t.is_alive() for t in self._readers):
                for stream in (process.stdin, process.stdout, process.stderr):
                    try:
                        stream.close()
                    except OSError:
                        pass

    def resource_observation(self):
        with self._state_lock:
            pending = self._active or (self._process is not None and self._process.poll() is None)
            pending = pending or any(t.is_alive() for t in self._readers)
        return WorkerObservation(True, bool(pending))

    def _command(self, request_file):
        source = Path(__file__).resolve().parents[2]
        if getattr(sys, "frozen", False):
            source = Path(sys._MEIPASS) / "lv_trans_worker_sources.zip"
            if not source.is_file():
                raise ValueError("GRAPH_WORKER_SOURCE_MISSING: packaged worker sources")
        bootstrap = ("import sys,runpy;sys.path[:0]=sys.argv[1:3];"
                     "del sys.argv[1:3];runpy.run_module('lv_trans.saved_graph.saved_graph_worker',run_name='__main__')")
        return [str(self.python_executable), "-I", "-B", "-c", bootstrap,
                str(source), str(self.dependency_path), str(request_file)]

    def _extract(self, path):
        start = time.monotonic()
        request_id = uuid.uuid4().hex
        original = hashlib.sha256(path.read_bytes()).hexdigest()
        cache = self.workspace.path / "cache"
        cache.mkdir(exist_ok=True)
        request_file = self.workspace.path / "worker-request.json"
        payload = {"protocol": 1, "request_id": request_id, "vi_path": str(path),
                   "cache": str(cache), "allowed_roots": [str(p) for p in self.allowed_roots],
                   "vilib_root": self.vilib_root, "external_calls": self.external_calls}
        atomic_write_text(request_file, json.dumps(payload, ensure_ascii=True))
        self.workspace.checkpoint()
        if self._cancel.is_set():
            return self._failure(path, "CANCELED", "Canceled before worker start", "admission")
        if self._serve:
            return self._exchange(path, original, request_id, request_file, start)
        output, error_output = bytearray(), bytearray()
        overflow = threading.Event()

        def read(stream, buffer, limit, strict):
            try:
                while True:
                    chunk = stream.read(8192)
                    if not chunk:
                        break
                    room = max(0, limit - len(buffer))
                    buffer.extend(chunk[:room])
                    if strict and len(chunk) > room:
                        overflow.set()
            finally:
                stream.close()

        process = subprocess.Popen(self._command(request_file), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        readers = [threading.Thread(target=read, args=(stream, buffer, limit, strict), daemon=True)
                   for stream, buffer, limit, strict in ((process.stdout, output, self.max_response_bytes, True),
                                                        (process.stderr, error_output, 32768, False))]
        with self._state_lock:
            self._process, self._readers = process, readers
        for thread in readers:
            thread.start()
        failure = None
        checkpoint_at = start
        try:
            while process.poll() is None:
                if self._cancel.is_set():
                    failure = ("CANCELED", "Saved graph request canceled")
                elif overflow.is_set():
                    failure = ("GRAPH_RESPONSE_LIMIT", "Worker reply exceeded its byte limit")
                elif time.monotonic() - start >= self.timeout_seconds:
                    failure = ("GRAPH_TIMEOUT", "Saved graph worker exceeded its deadline")
                elif time.monotonic() - checkpoint_at >= 1:
                    try:
                        self.workspace.checkpoint()
                    except FileNotFoundError:
                        # lvkit atomically renames its own staging files. Reconcile
                        # again at the next poll and unconditionally after exit.
                        pass
                    except Exception as error:
                        failure = ("GRAPH_STORAGE_FAILED", str(error))
                    checkpoint_at = time.monotonic()
                if failure:
                    break
                time.sleep(0.02)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
            for thread in readers:
                thread.join(timeout=1)
        observed = {"pid": process.pid, "exit_code": process.poll(),
                    "elapsed_seconds": time.monotonic() - start, "request_id": request_id}
        if self._cancel.is_set():
            failure = ("CANCELED", "Canceled result discarded")
        elif overflow.is_set():
            failure = ("GRAPH_RESPONSE_LIMIT", "Oversized reply discarded")
        elif process.poll() is None or any(t.is_alive() for t in readers):
            failure = ("GRAPH_OWNER_PENDING", "Worker resources are still pending")
        elif not failure and observed["elapsed_seconds"] >= self.timeout_seconds:
            failure = ("GRAPH_TIMEOUT", "Late worker reply discarded")
        if failure:
            result = self._failure(path, failure[0], failure[1], "worker")
        elif process.returncode != 0:
            result = self._failure(path, "GRAPH_WORKER_EXIT", "Worker exited without a valid result", "worker")
        else:
            result = self._accept(path, original, request_id, bytes(output))
        if self._cancel.is_set():
            result = self._failure(path, "CANCELED", "Canceled result discarded", "accept")
        elif result.ok and time.monotonic() - start >= self.timeout_seconds:
            result = self._failure(path, "GRAPH_TIMEOUT", "Late acceptance discarded", "accept")
        observed["stderr_tail"] = error_output.decode("utf-8", errors="replace")[-4096:]
        result.diagnostics["worker"] = observed
        if process.poll() is not None and not any(t.is_alive() for t in readers):
            try:
                self.workspace.checkpoint()
            except Exception as error:
                if result.ok:
                    result = self._failure(path, "GRAPH_STORAGE_FAILED", str(error), "storage")
                    result.diagnostics["worker"] = observed
                else:
                    result.diagnostics["storage_error"] = str(error)
        return result

    def _start_reader(self, request_file):
        process = subprocess.Popen(self._command(request_file) + ["--serve"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        stderr = deque(maxlen=4)

        def drain():
            with process.stderr as stream:
                for chunk in iter(lambda: stream.read1(1024), b""):
                    stderr.append(chunk)

        reader = threading.Thread(target=drain, daemon=True)
        with self._state_lock:
            self._process, self._readers, self._stderr = process, [reader], stderr
        reader.start()

    def _exchange(self, path, original, request_id, request_file, start):
        self._ready = False
        try:
            result = self._request_frame(path, original, request_id, request_file, start)
        finally:
            if not self._ready:
                self._stop_reader()
        process = self._process
        if process is not None:
            result.diagnostics["worker"] = {"pid": process.pid, "exit_code": process.poll(),
                "elapsed_seconds": time.monotonic() - start, "request_id": request_id,
                "stderr_tail": b"".join(self._stderr.copy()).decode("utf-8", errors="replace")[-4096:]}
        return result

    def _request_frame(self, path, original, request_id, request_file, start):
        reply = []
        received = threading.Event()
        failure = None
        try:
            if self._process is None or self._process.poll() is not None:
                self._stop_reader()
                if any(t.is_alive() for t in self._readers):
                    return self._failure(path, "GRAPH_OWNER_PENDING", "Previous reader is still pending", "admission")
                with self._state_lock:
                    self._process, self._readers = None, []
                self._start_reader(request_file)
            process = self._process

            def read_frame():
                try:
                    reply.append(process.stdout.readline(self.max_response_bytes + 2))
                except OSError:
                    reply.append(b"")
                finally:
                    received.set()

            reader = threading.Thread(target=read_frame, daemon=True)
            with self._state_lock:
                self._readers = [thread for thread in self._readers if thread.is_alive()] + [reader]
            reader.start()
            # The private pipe sends one byte per settled request. The request
            # itself is written atomically inside the owner's workspace.
            process.stdin.write(b"\n")
            process.stdin.flush()
            checkpoint_at = start
            while not received.wait(0.02):
                if self.cancelled:
                    failure = ("CANCELED", "Saved graph request canceled")
                    break
                now = time.monotonic()
                if now - start >= self.timeout_seconds:
                    failure = ("GRAPH_TIMEOUT", "Saved graph worker exceeded its deadline")
                    break
                if now - checkpoint_at >= 1:
                    try:
                        self.workspace.checkpoint()
                    except FileNotFoundError:
                        # An XML staging rename can race inventory reconciliation.
                        pass
                    except (OSError, WorkbenchError) as error:
                        if self.cancelled:
                            return self._failure(path, "CANCELED", "Canceled result discarded", "worker")
                        return self._failure(path, "GRAPH_STORAGE_FAILED", str(error), "storage")
                    checkpoint_at = now
            if not failure:
                reader.join()
                frame = reply[0]
                if not frame or process.poll() not in (None, 0):
                    failure = ("GRAPH_WORKER_EXIT", "Worker exited without a valid result")
                elif len(frame) > self.max_response_bytes + 1:
                    failure = ("GRAPH_RESPONSE_LIMIT", "Worker reply exceeded its byte limit")
                elif not frame.endswith(b"\n"):
                    failure = ("GRAPH_INVALID_REPLY", "Worker reply has no frame terminator")
            if self.cancelled:
                failure = ("CANCELED", "Canceled result discarded")
            elif not failure and time.monotonic() - start >= self.timeout_seconds:
                failure = ("GRAPH_TIMEOUT", "Late worker reply discarded")
            if failure:
                return self._failure(path, *failure, "worker")
            result = self._accept(path, original, request_id, frame[:-1])
            try:
                self.workspace.checkpoint()
            except (OSError, WorkbenchError) as error:
                if self.cancelled:
                    return self._failure(path, "CANCELED", "Canceled result discarded", "accept")
                if result.ok:
                    return self._failure(path, "GRAPH_STORAGE_FAILED", str(error), "storage")
                result.diagnostics["storage_error"] = str(error)
                return result
            if self.cancelled:
                return self._failure(path, "CANCELED", "Canceled result discarded", "accept")
            if time.monotonic() - start >= self.timeout_seconds:
                return self._failure(path, "GRAPH_TIMEOUT", "Late acceptance discarded", "accept")
            self._ready = process.poll() is None and not any(
                e["code"] == "GRAPH_INVALID_REPLY" for e in result.errors)
            return result
        except OSError as error:
            if self.cancelled:
                return self._failure(path, "CANCELED", "Canceled result discarded", "worker")
            return self._failure(path, "GRAPH_WORKER_EXIT", str(error), "worker")
