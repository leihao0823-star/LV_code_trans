"""Managed Batch checkpoints are hints, always revalidated by the fresh pipeline."""

import hashlib
import json
from pathlib import Path
import time

from ..batch.state import BatchState, BatchStateStore
from ..common.atomic import atomic_write_text
from ..registry.hashing import GENERATOR_VERSION
from ..application.context import AdmissionRejected
from ..workbench.errors import WorkbenchError


class CheckpointWriteFailed(RuntimeError):
    pass


class SavedGraphCheckpoint:
    def __init__(self, workspace, root, *, target, resume_from=None, context=None):
        self.workspace = workspace
        self.target = target
        self.store = BatchStateStore(workspace.path)
        self.state = BatchState(str(root), target, str(workspace.path))
        self.previous = {}
        self.diagnostics = []
        self.resume_from = Path(resume_from).resolve() if resume_from else workspace.path
        self.path = workspace.path / "reports" / "saved_graph_checkpoint.json"
        self.records = {}
        self.context = context

    def _write(self, callback):
        for attempt in range(5):
            if self.context is not None:
                self.context.scope.epoch()
            try:
                callback()
                return
            except PermissionError as error:
                if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                # A reader may briefly deny Windows replacement. No ACL changes.
                time.sleep(0.025 * (2 ** attempt))

    def load(self):
        storage = self.workspace.storage
        unit = storage.unit_for_path(self.resume_from)
        if not unit or self.resume_from != storage.objects / unit:
            raise ValueError("Resume requires an exact workspace in this ManagedStorage")
        with storage.lease(unit):
            path = self.resume_from / "reports" / "saved_graph_checkpoint.json"
            if not path.exists():
                return
            try:
                if path.stat().st_size > 4 * 1024 * 1024:
                    raise ValueError("checkpoint_size_limit")
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("schema") != 1 or payload.get("target") != self.target:
                    raise ValueError("checkpoint_schema_mismatch")
                self.previous = payload["records"]
                if type(self.previous) is not dict:
                    raise ValueError("checkpoint_records_invalid")
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                self.previous = {}
                self.diagnostics.append(str(error))

    @staticmethod
    def fingerprint(artifact, children):
        payload = {"ir": artifact.ir, "sources": artifact.diagnostics["sources"],
                   "children": sorted(children), "generator_version": GENERATOR_VERSION}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                                        allow_nan=False).encode("utf-8")).hexdigest()

    def candidate(self, key, fingerprint):
        record = self.previous.get(key)
        if not isinstance(record, dict) or record.get("fingerprint") != fingerprint:
            return None
        if record.get("status") not in ("SUCCESS", "DEGRADED", "REUSED"):
            return None
        storage = self.workspace.storage
        with storage.lease(storage.unit_for_path(self.resume_from)):
            try:
                relative = Path(record.get("relative_source", ""))
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("checkpoint_path_outside_workspace")
                if relative.suffix != (".py" if self.target == "python" else ".c"):
                    raise ValueError("checkpoint_target_mismatch")
                current = self.resume_from / relative
                while current != self.resume_from:
                    if current.is_symlink() or getattr(current.lstat(), "st_file_attributes", 0) & 1024:
                        raise ValueError("checkpoint_reparse_path")
                    current = current.parent
                path = (self.resume_from / relative).resolve()
                path.relative_to(self.resume_from)
                data = path.read_bytes()
                if hashlib.sha256(data).hexdigest() != record["source_sha256"]:
                    raise ValueError("checkpoint_source_changed")
                return data
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.diagnostics.append(str(error))
                return None

    def record(self, item, fingerprint):
        key = str(Path(item.vi_path).resolve()).lower()
        value = {"fingerprint": fingerprint, "status": item.status}
        if item.status in ("SUCCESS", "DEGRADED", "REUSED"):
            path = Path(item.source_file)
            value.update(relative_source=str(path.relative_to(self.workspace.path)),
                         source_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        self.records[key] = value
        self.state.get(Path(item.vi_path)).touch(status=item.status, attempts=item.attempts,
            message=item.message, error_kind=item.error_kind, source_file=item.source_file,
            artifact=item.artifact, producer="saved_graph", generator_version=GENERATOR_VERSION,
            generation_target=self.target, generation_policy="saved-graph-python-v1")
        try:
            self._write(lambda: self.store.save(self.state))
            payload = json.dumps({"schema": 1, "target": self.target, "records": self.records,
                "resume_policy": "fresh_source_ir_generation_and_quality_checks"}, ensure_ascii=True)
            self._write(lambda: atomic_write_text(self.path, payload))
        except AdmissionRejected:
            raise
        except (OSError, WorkbenchError) as error:
            raise CheckpointWriteFailed(str(error)) from error
