"""Settings 服务：chat/conversion 两个独立 scope 的非机密字段与机密写入
（设计 §7.2 末段）。

chat 复用既有 DPAPI——通过注入的 secret_store 适配器（load/save/clear，
真实实现在 D5 接线既有桌面代码，本层不 import Tk/桌面编排）。conversion
侧来源是环境变量：只读、只报 provenance 与是否设置，值一律不返回；DPAPI
adapter 完成前 conversion 的 secret 写 capability 为 false，写请求如实
失败（secret_write_unsupported），不用保存失败假成功。任何响应都不包含
secret、DPAPI blob 或环境变量值。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from functools import wraps
from dataclasses import dataclass
from .model_settings import canonical_fields, canonical_provider, chat_catalog, default_fields, service_identity


def _serialized(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped

from typing import Any, Dict, List, Optional

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import (
    MAX_SETTINGS_METADATA_BYTES,
    SETTINGS_SCOPES,
    looks_like_credential_field,
    utc_now_iso,
)

# 非机密字段白名单：只有这些键能进 settings_metadata（设计 §6.3）。
SETTINGS_FIELDS: Dict[str, frozenset] = {
    "chat": frozenset(
        {
            "provider",
            "model",
            "base_url",
            "protocol",
            "reasoning_effort",
            "thinking_enabled",
        }
    ),
    "agent": frozenset({"supplemental_prompt", "enabled_skill_ids", "max_agent_rounds",
                         "max_tool_calls", "context_budget_chars"}),
    "conversion": frozenset(
        {"provider", "model", "base_url", "protocol"}
    ),
}
CHAT_PROFILE_PREFIX = "chat-provider:"


@dataclass(frozen=True)
class SettingsSnapshot:
    scope: str
    revision: int
    fields: Dict[str, Any]
    capabilities: Dict[str, bool]
    provenance: List[Dict[str, Any]]
    has_secret: bool
    catalog: Optional[Dict[str, Any]] = None
    provider_profiles: Optional[Dict[str, Dict[str, Any]]] = None

    def to_dto(self) -> Dict[str, Any]:
        result = {
            "scope": self.scope,
            "revision": self.revision,
            "fields": dict(self.fields),
            "capabilities": dict(self.capabilities),
            "provenance": [dict(item) for item in self.provenance],
            "has_secret": self.has_secret,
            "catalog": self.catalog,
        }
        if self.provider_profiles is not None:
            result["provider_profiles"] = {name: dict(fields) for name, fields in self.provider_profiles.items()}
        return result


class SettingsService:
    """settings_metadata 表上的 scope 独立读写；revision 权威在本表。"""

    def __init__(
        self,
        store: Any,
        *,
        secret_store: Optional[Any] = None,
        conversion_env: Optional[Dict[str, str]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._secret_store = secret_store
        # 环境来源映射：字段名 → 环境变量名；默认空，真实清单随转换侧
        # 适配落地（D5），不在本层猜测。
        self._conversion_env = dict(conversion_env or {})
        from .chat_connections import ChatConnections
        self.connections = ChatConnections(self)
        # Bind migration before any provider update can occur.
        self.get("chat")

    # -- 读 --------------------------------------------------------------------

    @_serialized
    def get(self, scope: str) -> SettingsSnapshot:
        self._require_scope(scope)
        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT revision, metadata_json FROM settings_metadata"
                " WHERE scope = ?",
                (scope,),
            ).fetchone()
        )
        fields: Dict[str, Any] = {}
        revision = 0
        if row is not None:
            revision = int(row[0])
            fields = dict(json.loads(row[1]))
        persisted = dict(fields)
        if scope == "chat":
            fields = canonical_fields(fields)
        elif scope == "agent":
            fields = self._agent_fields(fields)
        provenance: List[Dict[str, Any]] = []
        if scope in ("chat", "agent"):
            provenance = [{"field": field, "source": "db" if field in persisted else "default",
                           "name": "", "set": True} for field in sorted(fields)]
        for field in sorted(self._conversion_env if scope == "conversion" else {}):
            name = self._conversion_env[field]
            provenance.append(
                {
                    "field": field,
                    "source": "env",
                    "name": name,
                    "set": bool(os.environ.get(name)),
                }
            )
        has_secret = False
        if scope == "chat" and self._secret_store is not None:
            migrate = getattr(self._secret_store, "migrate_legacy", None)
            if callable(migrate):
                migrate(service_identity(fields))
            has_secret = self._secret_store.load(self.connections.active_identity(fields)) is not None
        return SettingsSnapshot(
            scope=scope,
            revision=revision,
            fields=fields,
            capabilities={
                "secret_write": scope == "chat"
                and self._secret_store is not None
            },
            provenance=provenance,
            has_secret=has_secret,
            catalog=chat_catalog() if scope == "chat" else None,
            provider_profiles=self._chat_profiles(fields) if scope == "chat" else None,
        )

    def _chat_profiles(self, current: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        rows = self._store.execute(lambda connection: connection.execute(
            "SELECT scope, metadata_json FROM settings_metadata WHERE scope LIKE ?",
            (CHAT_PROFILE_PREFIX + "%",),
        ).fetchall())
        profiles: Dict[str, Dict[str, Any]] = {}
        for scope, encoded in rows:
            provider = canonical_provider(scope[len(CHAT_PROFILE_PREFIX):])
            fields = canonical_fields(json.loads(encoded))
            if fields["provider"] != provider:
                raise WorkbenchError(WorkbenchErrorCode.internal, "服务商配置记录不一致")
            profiles[provider] = {key: fields[key] for key in SETTINGS_FIELDS["chat"]}
        profiles[current["provider"]] = {key: current[key] for key in SETTINGS_FIELDS["chat"]}
        return profiles

    @staticmethod
    def _write_chat_profile(connection: sqlite3.Connection, fields: Dict[str, Any]) -> None:
        document = {key: fields[key] for key in SETTINGS_FIELDS["chat"]}
        connection.execute(
            "INSERT INTO settings_metadata (scope, revision, metadata_json, updated_at) VALUES (?, 1, ?, ?)"
            " ON CONFLICT(scope) DO UPDATE SET revision = settings_metadata.revision + 1,"
            " metadata_json = excluded.metadata_json, updated_at = excluded.updated_at",
            (CHAT_PROFILE_PREFIX + fields["provider"],
             json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")), utc_now_iso()),
        )

    @staticmethod
    def _merge_chat_profile(connection: sqlite3.Connection, patch: Dict[str, Any],
                            current: Dict[str, Any]) -> Dict[str, Any]:
        provider = canonical_provider(patch.get("provider", current["provider"]))
        if provider == current["provider"]:
            return canonical_fields(patch, current)
        row = connection.execute(
            "SELECT metadata_json FROM settings_metadata WHERE scope = ?",
            (CHAT_PROFILE_PREFIX + provider,),
        ).fetchone()
        selected = canonical_fields(json.loads(row[0])) if row is not None else default_fields(provider)
        if selected["provider"] != provider:
            raise WorkbenchError(WorkbenchErrorCode.internal, "服务商配置记录不一致")
        return canonical_fields(patch, selected)

    @_serialized
    def runtime_chat(self):
        """Capture configuration and credential under the same identity lock."""
        snapshot = self.get("chat")
        key = self._secret_store.load(self.connections.active_identity(snapshot.fields)) if self._secret_store is not None else None
        return snapshot, key or ""


    @_serialized
    def capture_run(self, conversation_id: str, skill_ids: List[str]):
        """One executor read boundary, then bind its secret under this lock.

        Lock order is application acceptance -> settings/secret identity lock ->
        SQL executor. SQL closures never acquire a settings lock. No such lock
        survives client construction, scheduling, network or COM execution.
        """
        from ..agent.config import _CapturedRunConfig
        from ..agent.skills import SkillRegistry

        def read(connection):
            settings = {str(row[0]): (int(row[1]), dict(json.loads(row[2])))
                        for row in connection.execute(
                            "SELECT scope, revision, metadata_json FROM settings_metadata"
                            " WHERE scope IN ('chat', 'agent')")}
            policy = connection.execute(
                "SELECT s.agent_mode, s.vi_permission_mode, s.approved_vi_paths_json,"
                " s.approved_vi_folders_json, c.revision, s.legacy_extras_json FROM conversation_state s"
                " JOIN conversations c ON c.id = s.conversation_id"
                " WHERE c.id = ? AND c.deleted_at IS NULL", (conversation_id,)
            ).fetchone()
            if policy is not None:
                from .projects import inherit_project_policy
                policy = list(policy)
                mode, folders = inherit_project_policy(connection, json.loads(policy[5]), policy[1], json.loads(policy[3]))
                policy[1], policy[3] = mode, json.dumps(folders, ensure_ascii=False)
                policy = policy[:5]
            return settings, policy

        rows, policy = self._store.transaction(read)
        if policy is None:
            raise WorkbenchError(WorkbenchErrorCode.conversation_not_found, "会话不存在或已删除")
        from ..configuration import ConfigurationService

        def normalize_chat(values):
            return canonical_fields(values)

        def normalize_agent(values):
            return self._agent_fields(values)

        def resolve_skills(selected, enabled):
            try:
                return SkillRegistry().resolve(selected, enabled)
            except ValueError as error:
                raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "技能选择无效") from error

        def load_credential(chat):
            return self._secret_store.load(self.connections.active_identity(chat)) if self._secret_store is not None else None

        return ConfigurationService.capture_workbench(
            rows, policy, skill_ids, capture_type=_CapturedRunConfig,
            canonical_chat=normalize_chat, canonical_agent=normalize_agent,
            resolve_skills=resolve_skills, load_credential=load_credential,
        )


    # -- 写 --------------------------------------------------------------------

    @_serialized
    def update(
        self, scope: str, expected_revision: int, fields: Dict[str, Any]
    ) -> SettingsSnapshot:
        """非机密字段的 CAS 更新；凭据键必须走 secret 通道，不进本表。"""

        self._require_scope(scope)
        if not isinstance(fields, dict):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "fields 必须是 JSON 对象"
            )
        if scope == "conversion" and self._conversion_env:
            # 环境来源字段是只读事实，不接受回写（§7.2）。
            for field in fields:
                if field in self._conversion_env:
                    raise WorkbenchError(
                        WorkbenchErrorCode.invalid_argument,
                        "字段 {} 来自环境变量，为只读来源".format(field),
                        details={"field": str(field)},
                    )
        whitelist = SETTINGS_FIELDS[scope]
        cleaned: Dict[str, Any] = {}
        for key, value in fields.items():
            if looks_like_credential_field(str(key)):
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument,
                    "机密字段 {} 不能写入非机密设置，请使用 secret 通道".format(key),
                    details={"field": str(key)},
                )
            if key not in whitelist:
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument,
                    "未知设置字段 {}".format(key),
                    details={"field": str(key)},
                )
            if scope == "agent":
                # Arrays and budgets are validated by their concrete field types,
                # never stringified into the metadata table.
                cleaned[key] = value
            elif value is None or isinstance(value, (str, int, float, bool)):
                cleaned[key] = value
            else:
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument,
                    "设置字段 {} 只接受标量值".format(key),
                    details={"field": str(key)},
                )
        def _op(connection: sqlite3.Connection) -> None:
            row = connection.execute(
                "SELECT revision, metadata_json FROM settings_metadata"
                " WHERE scope = ?",
                (scope,),
            ).fetchone()
            if row is None:
                if int(expected_revision) != 0:
                    raise WorkbenchError(
                        WorkbenchErrorCode.stale_revision,
                        "设置不存在，expected revision 应为 0",
                        details={"expected": int(expected_revision)},
                    )
                previous_chat = canonical_fields({}) if scope == "chat" else None
                merged = (self._merge_chat_profile(connection, cleaned, previous_chat) if scope == "chat" else
                          self._agent_fields(cleaned) if scope == "agent" else cleaned)
                new_revision = 1
            else:
                current = int(row[0])
                if current != int(expected_revision):
                    raise WorkbenchError(
                        WorkbenchErrorCode.stale_revision,
                        "设置已更新，请刷新后重试",
                        details={
                            "expected": int(expected_revision),
                            "current": current,
                        },
                    )
                merged = dict(json.loads(row[1]))
                if scope == "chat":
                    previous_chat = canonical_fields(merged)
                    merged = self._merge_chat_profile(connection, cleaned, previous_chat)
                elif scope == "agent":
                    merged = self._agent_fields(cleaned, merged)
                else:
                    merged.update(cleaned)
                new_revision = current + 1
            encoded = json.dumps(
                merged, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
            if len(encoded.encode("utf-8")) > MAX_SETTINGS_METADATA_BYTES:
                raise WorkbenchError(
                    WorkbenchErrorCode.request_too_large, "settings 元数据过大"
                )
            if scope == "chat":
                self.connections.reconcile(connection, merged)
                if previous_chat["provider"] != merged["provider"]:
                    self._write_chat_profile(connection, previous_chat)
                self._write_chat_profile(connection, merged)
            connection.execute(
                "INSERT INTO settings_metadata (scope, revision, metadata_json,"
                " updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(scope) DO UPDATE SET revision = excluded.revision,"
                " metadata_json = excluded.metadata_json,"
                " updated_at = excluded.updated_at",
                (scope, new_revision, encoded, utc_now_iso()),
            )

        if scope == "chat" and self._secret_store is not None:
            bind = getattr(self._secret_store, "ensure_legacy_binding", None)
            if callable(bind):
                bind(service_identity(self.get("chat").fields))
        self._store.transaction(_op)
        return self.get(scope)

    @_serialized
    def set_secret(self, scope: str, value: str, expected_revision: Optional[int] = None) -> None:
        """write-only 替换；值不落库、不进日志、不可读回。"""

        self._require_scope(scope)
        if scope != "chat" or self._secret_store is None:
            raise WorkbenchError(
                WorkbenchErrorCode.secret_write_unsupported,
                "该 scope 暂不支持机密写入（capability=false）",
                details={"scope": scope},
            )
        if not isinstance(value, str) or not value:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "secret 必须是非空字符串"
            )
        snapshot = self.get(scope)
        self._check_secret_revision(snapshot, expected_revision)
        self._secret_store.save(self.connections.active_identity(snapshot.fields), value)

    @_serialized
    def clear_secret(self, scope: str, expected_revision: Optional[int] = None) -> None:
        self._require_scope(scope)
        if scope != "chat" or self._secret_store is None:
            raise WorkbenchError(
                WorkbenchErrorCode.secret_write_unsupported,
                "该 scope 暂不支持机密清除（capability=false）",
                details={"scope": scope},
            )
        snapshot = self.get(scope)
        self._check_secret_revision(snapshot, expected_revision)
        self._secret_store.clear(self.connections.active_identity(snapshot.fields))

    @staticmethod
    def _check_secret_revision(snapshot, expected_revision):
        if expected_revision is not None and expected_revision != snapshot.revision:
            raise WorkbenchError(WorkbenchErrorCode.stale_revision, "设置已更新，请刷新后重试")

    # -- 内部 --------------------------------------------------------------------

    @staticmethod
    def _agent_fields(patch: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from ..agent.config import canonical_agent_fields
        try:
            return canonical_agent_fields(patch, current)
        except ValueError as error:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "Agent 配置字段无效") from error

    @staticmethod
    def _require_scope(scope: str) -> None:
        if scope not in SETTINGS_SCOPES:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "settings scope 必须是 chat/agent/conversion",
                details={"scope": str(scope)},
            )
