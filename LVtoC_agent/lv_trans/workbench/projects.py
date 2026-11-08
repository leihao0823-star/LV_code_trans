"""Independent workspace projects; selecting a source never creates a chat.

Project metadata shares the existing SQLite executor and settings_metadata table.
Only the native picker can supply a source path. Public DTOs expose names and IDs.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import threading
import time
from typing import Any, Dict

from .authorization import PathValidator
from .errors import WorkbenchError, WorkbenchErrorCode
from .models import new_id, utc_now_iso
from .picker import PROJECT_FOLDER_PURPOSE


PROJECT_SCOPE_PREFIX = "workspace-project:"
SELECTION_TTL_SECONDS = 300.0
MAX_PENDING_SELECTIONS = 32


def inherit_project_policy(connection, extras: dict, mode: str, folders):
    """Read project authority without mutating it from a conversation."""
    project_id = extras.get("workspace_project_id")
    if not isinstance(project_id, str) or not project_id:
        return mode, tuple(folders)
    row = connection.execute("SELECT metadata_json FROM settings_metadata WHERE scope = ?",
                             (PROJECT_SCOPE_PREFIX + project_id,)).fetchone()
    if row is None:
        raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "所属项目不存在")
    source = json.loads(row[0])
    mode = source.get("vi_permission_mode", "auto")
    if mode not in {"ask", "auto", "full"}:
        raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "项目 VI 权限模式无效")
    check = PathValidator().check(source["canonical_path"], kind="folder")
    if not check.ok or check.fingerprint != source["fingerprint"]:
        raise WorkbenchError(WorkbenchErrorCode.grant_path_changed, "项目源文件夹已变化或不可用")
    return mode, tuple(dict.fromkeys(tuple(folders) + (check.canonical,)))


class WorkspaceProjects:
    def __init__(self, service: Any) -> None:
        self._service = service
        self._validator = PathValidator()
        self._lock = threading.RLock()
        self._selections: Dict[str, Any] = {}
        self._closed = False

    def _require_open(self) -> None:
        if self._closed or self._service._closed:
            raise WorkbenchError(WorkbenchErrorCode.workbench_closing, "工作台正在关闭")

    def _purge(self) -> None:
        now = time.monotonic()
        self._selections = {key: item for key, item in self._selections.items()
                            if item[1] > now}

    def select_folder(self) -> dict:
        with self._lock:
            self._require_open()
            self._purge()
            if len(self._selections) >= MAX_PENDING_SELECTIONS:
                raise WorkbenchError(WorkbenchErrorCode.rate_limited, "待创建项目过多，请稍后重试")
        selected = self._service.request_picker(
            kind="folder", purpose=PROJECT_FOLDER_PURPOSE,
            conversation_id="", timeout_seconds=600.0,
        )
        with self._lock:
            self._require_open()
            self._purge()
            if len(self._selections) >= MAX_PENDING_SELECTIONS:
                raise WorkbenchError(WorkbenchErrorCode.rate_limited, "待创建项目过多，请稍后重试")
            selection_id = new_id()
            check = self._validator.check(selected.canonical_path, kind="folder")
            if not check.ok:
                raise WorkbenchError(WorkbenchErrorCode.path_invalid, "源文件夹已不可用，请重新选择")
            self._selections[selection_id] = (
                {"folder": selected.display_name, "canonical_path": check.canonical,
                 "fingerprint": check.fingerprint},
                time.monotonic() + SELECTION_TTL_SECONDS,
            )
        return {"selection_id": selection_id, "display_name": selected.display_name}

    def discard_selection(self, selection_id: str) -> None:
        with self._lock:
            self._selections.pop(selection_id, None)

    def create(self, name: str, selection_id: str) -> dict:
        name = name.strip()
        if not name or len(name) > 200:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "项目名称须为1至200字符")
        with self._lock:
            self._require_open()
            self._purge()
            selection = self._selections.get(selection_id)
            if selection is None:
                raise WorkbenchError(WorkbenchErrorCode.grant_expired, "文件夹选择已失效，请重新选择")
            source = selection[0]
            self._check_source(source)
            project_id = new_id()
            document = dict(source, name=name, vi_permission_mode="auto")
            def persist(connection):
                connection.execute(
                    "INSERT INTO settings_metadata (scope, revision, metadata_json, updated_at)"
                    " VALUES (?, 1, ?, ?)",
                    (PROJECT_SCOPE_PREFIX + project_id,
                     json.dumps(document, ensure_ascii=False, allow_nan=False), utc_now_iso()),
                )
            self._service._store.transaction(persist)
            del self._selections[selection_id]
        return {"id": project_id, "name": name, "folder": source["folder"], "conversation_ids": []}

    def list(self) -> list:
        self._require_open()
        def read(connection):
            rows = connection.execute(
                "SELECT scope, metadata_json FROM settings_metadata WHERE scope LIKE ? ORDER BY updated_at, scope",
                (PROJECT_SCOPE_PREFIX + "%",),
            ).fetchall()
            states = connection.execute(
                "SELECT c.id, s.legacy_extras_json FROM conversations c"
                " JOIN conversation_state s ON s.conversation_id = c.id"
                " WHERE c.deleted_at IS NULL ORDER BY c.updated_at DESC, c.id",
            ).fetchall()
            members: Dict[str, list] = {}
            for conversation_id, extras in states:
                project_id = json.loads(extras).get("workspace_project_id")
                if isinstance(project_id, str):
                    members.setdefault(project_id, []).append(conversation_id)
            result = []
            for scope, data in rows:
                project_id = scope[len(PROJECT_SCOPE_PREFIX):]
                project = json.loads(data)
                result.append({"id": project_id, "name": project["name"],
                               "folder": project["folder"], "conversation_ids": members.get(project_id, [])})
            return result
        return self._service._store.execute(read)

    def _check_source(self, source: dict) -> None:
        check = self._validator.check(source["canonical_path"], kind="folder")
        if not check.ok or check.fingerprint != source["fingerprint"]:
            raise WorkbenchError(WorkbenchErrorCode.grant_path_changed, "项目源文件夹已变化或不可用")

    def create_conversation(self, project_id: str) -> dict:
        self._require_open()
        row = self._service._store.execute(lambda connection: connection.execute(
            "SELECT metadata_json FROM settings_metadata WHERE scope = ?",
            (PROJECT_SCOPE_PREFIX + project_id,),
        ).fetchone())
        if row is None:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "项目不存在")
        source = json.loads(row[0])
        self._check_source(source)
        conversation = self._service.conversations.create(project_id=project_id)
        grant = self._service.grants.issue(
            conversation_id=conversation.id, purpose="composer-attachment", kind="folder",
            path=source["canonical_path"], launch_session=self._service.launch_session,
        )
        return {"conversation": asdict(conversation), "attachment": {
            "grant_id": grant.grant_id, "kind": grant.kind, "display_name": grant.display_name}}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._selections.clear()
