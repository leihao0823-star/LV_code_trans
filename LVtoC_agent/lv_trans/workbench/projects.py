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
        return {"selection_id": selection_id, "display_name": selected.display_name, "source_path": check.canonical}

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

    @staticmethod
    def _read_project(connection, project_id):
        if project_id.startswith("legacy:"):
            row = connection.execute("SELECT c.title, c.revision, s.legacy_extras_json, s.vi_permission_mode FROM conversations c"
                                     " JOIN conversation_state s ON s.conversation_id = c.id"
                                     " WHERE c.id = ? AND c.deleted_at IS NULL", (project_id[7:],)).fetchone()
            if row and row[0].startswith("项目 · ") and not json.loads(row[2]).get("workspace_project_id"):
                return row[1], {"name": row[0][len("项目 · "):], "canonical_path": "", "vi_permission_mode": row[3]}
            raise WorkbenchError(WorkbenchErrorCode.stale_revision, "原项目会话已变更，请刷新项目列表")
        row = connection.execute("SELECT revision, metadata_json FROM settings_metadata WHERE scope = ?",
                                 (PROJECT_SCOPE_PREFIX + project_id,)).fetchone()
        if row is None:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "项目不存在")
        return row[0], json.loads(row[1])

    def detail(self, project_id: str) -> dict:
        self._require_open()
        revision, project = self._service._store.execute(lambda c: self._read_project(c, project_id))
        return {"id": project_id, "name": project["name"], "source_path": project["canonical_path"],
                "revision": revision}

    def update(self, project_id, name, selection_id, expected_revision):
        name = name.strip()
        if not name or len(name) > 200:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "项目名称须为1至200字符")
        with self._lock:
            self._require_open()
            self._purge()
            selection = self._selections.get(selection_id)
            if selection_id is not None and selection is None:
                raise WorkbenchError(WorkbenchErrorCode.grant_expired, "文件夹选择已失效，请重新选择")

            def persist(connection):
                revision, project = self._read_project(connection, project_id)
                if revision != expected_revision:
                    raise WorkbenchError(WorkbenchErrorCode.stale_revision, "项目已变更，请重新打开编辑")
                previous = project["canonical_path"]
                if selection is not None:
                    self._check_source(selection[0])
                    project.update(selection[0])
                project["name"] = name
                if project_id.startswith("legacy:"):
                    if selection is None:
                        raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "请选择项目源文件夹")
                    identity = project_id[7:]
                    new_project_id = new_id()
                    connection.execute("INSERT INTO settings_metadata (scope, revision, metadata_json, updated_at)"
                                       " VALUES (?, 1, ?, ?)", (PROJECT_SCOPE_PREFIX + new_project_id,
                                       json.dumps(project, ensure_ascii=False), utc_now_iso()))
                    extras = json.loads(connection.execute("SELECT legacy_extras_json FROM conversation_state"
                                                           " WHERE conversation_id = ?", (identity,)).fetchone()[0])
                    extras["workspace_project_id"] = new_project_id
                    connection.execute("UPDATE conversation_state SET legacy_extras_json = ?, revision = revision + 1"
                                       " WHERE conversation_id = ?", (json.dumps(extras, ensure_ascii=False), identity))
                    connection.execute("UPDATE conversations SET revision = revision + 1 WHERE id = ?", (identity,))
                    return {"id": new_project_id, "name": name, "source_path": project["canonical_path"], "revision": 1}
                if project["canonical_path"].casefold() != previous.casefold():
                    # Older drafts could persist the inherited directory in the conversation state.
                    rows = connection.execute("SELECT conversation_id, legacy_extras_json, approved_vi_folders_json"
                                              " FROM conversation_state").fetchall()
                    for identity, extras, folders in rows:
                        if json.loads(extras).get("workspace_project_id") != project_id:
                            continue
                        kept = [p for p in json.loads(folders) if p.casefold() != previous.casefold()]
                        connection.execute("UPDATE conversations SET revision = revision + 1 WHERE id = ?", (identity,))
                        connection.execute("UPDATE conversation_state SET revision = revision + 1,"
                                           " approved_vi_folders_json = ? WHERE conversation_id = ?",
                                           (json.dumps(kept, ensure_ascii=False), identity))
                connection.execute("UPDATE settings_metadata SET revision = revision + 1, metadata_json = ?,"
                                   " updated_at = ? WHERE scope = ?", (json.dumps(project, ensure_ascii=False),
                                   utc_now_iso(), PROJECT_SCOPE_PREFIX + project_id))
                return {"id": project_id, "name": name, "source_path": project["canonical_path"],
                        "revision": revision + 1}
            result = self._service._store.transaction(persist)
            if selection is not None:
                del self._selections[selection_id]
            return result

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
        return {"conversation": asdict(conversation)}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._selections.clear()
