"""Saved compatible chat endpoints; credentials remain in the injected secret store."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional

from .errors import WorkbenchError, WorkbenchErrorCode
from .model_settings import canonical_fields, chat_catalog, default_fields, service_identity
from .models import MAX_SETTINGS_METADATA_BYTES, utc_now_iso

CONNECTION_SCOPE = "chat-connections"


def _invalid(message: str = "模型配置无效") -> None:
    raise WorkbenchError(WorkbenchErrorCode.invalid_argument, message)


def _text(value: Any, limit: int) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit or
            any(ord(char) < 32 for char in value)):
        _invalid()
    return value.strip()


def _validate_secret(value: Optional[str]) -> None:
    if value is not None and (not value or len(value) > 8192 or any(ord(char) < 32 for char in value)):
        _invalid("API 密钥无效")


def model_options(models: Any, provider: str = "Custom") -> list:
    if not isinstance(models, list) or not models or len(models) > 200:
        _invalid("请选择1至200个模型")
    known = {item["wire_id"]: item for item in chat_catalog()["models"]}
    result = {}
    for item in models:
        if not isinstance(item, dict) or set(item) != {"wire_id", "display_name"}:
            _invalid()
        wire_id = _text(item["wire_id"], 256)
        name = _text(item["display_name"], 200)
        option = dict(known.get(wire_id, {
            "wire_id": wire_id, "supported_efforts": [], "supports_thinking": False,
            "supports_tools": False, "capabilities_known": False,
        }))
        option.update(wire_id=wire_id, display_name=name, provider=provider)
        result[wire_id] = option
    return list(result.values())


class ChatConnections:
    """Uses the settings lock and the original v2 metadata transaction executor."""

    def __init__(self, settings: Any) -> None:
        self._settings = settings
        self._store = settings._store

    def _read(self, connection):
        rows = {row[0]: (int(row[1]), json.loads(row[2])) for row in connection.execute(
            "SELECT scope, revision, metadata_json FROM settings_metadata"
            " WHERE scope IN ('chat', ?) OR scope LIKE 'chat-provider:%'", (CONNECTION_SCOPE,))}
        revision, document = rows.get(CONNECTION_SCOPE, (0, {"items": [], "active_id": None}))
        chat_revision, fields = rows.get("chat", (0, {}))
        chat = canonical_fields(fields)
        legacy = {scope.split(":", 1)[1]: canonical_fields(record[1]) for scope, record in rows.items()
                  if scope.startswith("chat-provider:")}
        if not document.get("active_id"):
            legacy[chat["provider"]] = chat
        records = {item["id"]: item for item in document["items"]}
        for provider, profile in legacy.items():
            if revision:
                continue
            identity = "legacy-" + provider
            if identity in records:
                continue
            options = [dict(item) for item in chat_catalog()["models"] if item["provider"] == provider]
            if not any(item["wire_id"] == profile["model"] for item in options):
                options.extend(model_options([{"wire_id": profile["model"], "display_name": profile["model"]}], provider))
            records[identity] = {"id": identity, "name": provider, "fields": profile,
                                 "models": options, "credential_ref": service_identity(profile)}
        active = document.get("active_id")
        if active not in records or not self._matches(records[active], chat):
            active = None
            for record in records.values():
                if self._matches(record, chat) and record["credential_ref"] == service_identity(chat):
                    active = record["id"]
                    break
        if active is None:
            identity = "legacy-active"
            records[identity] = {"id": identity, "name": chat["provider"], "fields": chat,
                                 "models": model_options([{"wire_id": chat["model"], "display_name": chat["model"]}], chat["provider"]),
                                 "credential_ref": service_identity(chat)}
            active = identity
        return revision, records, chat_revision, chat, active

    @staticmethod
    def _matches(record, chat):
        return (all(record["fields"][key] == chat[key] for key in ("provider", "base_url", "protocol")) and
                any(item["wire_id"] == chat["model"] for item in record["models"]))

    @staticmethod
    def _check(revision, chat_revision, expected_revision, expected_chat_revision):
        if revision != expected_revision or chat_revision != expected_chat_revision:
            raise WorkbenchError(WorkbenchErrorCode.stale_revision, "模型配置已变更，请刷新后重试")

    @staticmethod
    def _write(connection, scope, revision, document):
        encoded = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_SETTINGS_METADATA_BYTES:
            raise WorkbenchError(WorkbenchErrorCode.request_too_large, "模型配置过大")
        connection.execute(
            "INSERT INTO settings_metadata(scope, revision, metadata_json, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision,"
            " metadata_json=excluded.metadata_json, updated_at=excluded.updated_at",
            (scope, revision, encoded, utc_now_iso()))

    def snapshot(self) -> Dict[str, Any]:
        with self._settings._lock:
            revision, records, chat_revision, chat, active = self._store.transaction(self._read)
            secret_store = self._settings._secret_store
            return {"revision": revision, "chat_revision": chat_revision,
                    "active_connection_id": active, "active_model": chat["model"],
                    "secret_write": secret_store is not None,
                    "items": [{"id": record["id"], "name": record["name"],
                               "base_url": record["fields"]["base_url"], "protocol": record["fields"]["protocol"],
                               "reasoning_effort": record["fields"]["reasoning_effort"],
                               "thinking_enabled": record["fields"]["thinking_enabled"],
                               "models": record["models"],
                               "has_secret": bool(secret_store and secret_store.load(record["credential_ref"]))}
                              for record in records.values()]}

    def active_identity(self, fields: Dict[str, Any]) -> str:
        def read(connection):
            row = connection.execute("SELECT metadata_json FROM settings_metadata WHERE scope=?", (CONNECTION_SCOPE,)).fetchone()
            if row:
                document = json.loads(row[0])
                for record in document["items"]:
                    if record["id"] == document.get("active_id") and self._matches(record, fields):
                        return record["credential_ref"]
            return service_identity(fields)
        return self._store.execute(read)

    def reconcile(self, connection, fields: Dict[str, Any]) -> None:
        row = connection.execute("SELECT revision, metadata_json FROM settings_metadata WHERE scope=?", (CONNECTION_SCOPE,)).fetchone()
        if row:
            document = json.loads(row[1])
            active = next((item for item in document["items"] if item["id"] == document.get("active_id")), None)
            if active is not None and self._matches(active, fields):
                active["fields"] = fields
            else:
                document["active_id"] = None
            self._write(connection, CONNECTION_SCOPE, int(row[0]) + 1, document)

    def preview(self, payload: Dict[str, Any], secret: Optional[str]) -> Dict[str, Any]:
        from .model_discovery import discover_models
        _validate_secret(secret)
        with self._settings._lock:
            revision, records, chat_revision, _, _ = self._store.transaction(self._read)
            self._check(revision, chat_revision, payload["expected_revision"], payload["expected_chat_revision"])
            fields = canonical_fields({"provider": "Custom", "base_url": payload["base_url"],
                                       "protocol": payload["protocol"]})
            existing = records.get(payload.get("id"))
            if secret is None and not payload.get("clear_secret") and existing and all(fields[key] == existing["fields"][key] for key in ("base_url", "protocol")):
                store = self._settings._secret_store
                secret = store.load(existing["credential_ref"]) if store else None
        # Network never holds the settings lock; the draft does not write metadata or credentials.
        return dict(discover_models(fields, secret or ""), revision=revision)

    def save(self, payload: Dict[str, Any], secret: Optional[str]) -> Dict[str, Any]:
        _validate_secret(secret)
        if secret is not None and payload.get("clear_secret"):
            _invalid("不能同时替换和清除密钥")
        with self._settings._lock:
            created_ref = None
            secret_store = self._settings._secret_store

            def write(connection):
                nonlocal created_ref
                revision, records, chat_revision, chat, active = self._read(connection)
                self._check(revision, chat_revision, payload["expected_revision"], payload["expected_chat_revision"])
                identity = payload.get("id") or "connection-" + uuid.uuid4().hex
                existing = records.get(identity)
                if payload.get("id") and existing is None:
                    _invalid("模型配置不存在")
                fields = canonical_fields({"provider": "Custom", "base_url": payload["base_url"],
                                           "protocol": payload["protocol"]})
                options = model_options(payload["models"], fields["provider"])
                fields["model"] = options[0]["wire_id"]
                fields["reasoning_effort"] = payload["reasoning_effort"]
                fields["thinking_enabled"] = payload["thinking_enabled"]
                fields = canonical_fields(fields)
                if existing and identity == active:
                    if not any(item["wire_id"] == chat["model"] for item in options):
                        _invalid("请先切换聊天模型，再移除当前正在使用的模型")
                    fields["model"] = chat["model"]
                same_endpoint = existing and all(fields[key] == existing["fields"][key] for key in ("base_url", "protocol"))
                reference = existing["credential_ref"] if same_endpoint else "connection|" + uuid.uuid4().hex
                if payload.get("clear_secret"):
                    reference = "connection|" + uuid.uuid4().hex
                if secret is not None:
                    if not secret_store:
                        raise WorkbenchError(WorkbenchErrorCode.secret_write_unsupported, "当前部署不支持保存密钥")
                    # Publish a fresh encrypted slot only with the successful metadata transaction.
                    reference = "connection|" + uuid.uuid4().hex
                    secret_store.save(reference, secret)
                    created_ref = reference
                records[identity] = {"id": identity, "name": _text(payload["name"], 80),
                                     "fields": fields, "models": options, "credential_ref": reference}
                if len(records) > 64:
                    _invalid("最多保存64份模型配置")
                self._write(connection, CONNECTION_SCOPE, revision + 1, {"items": list(records.values()), "active_id": active})
                if identity == active:
                    self._write(connection, "chat", chat_revision + 1, fields)

            try:
                self._store.transaction(write)
            except BaseException:
                if created_ref:
                    secret_store.clear(created_ref)
                raise
            return self.snapshot()

    def select(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._settings._lock:
            def write(connection):
                revision, records, chat_revision, _, _ = self._read(connection)
                self._check(revision, chat_revision, payload["expected_revision"], payload["expected_chat_revision"])
                record = records.get(payload["id"])
                if not record or not any(item["wire_id"] == payload["model"] for item in record["models"]):
                    _invalid("请选择已配置的模型")
                option = next(item for item in record["models"] if item["wire_id"] == payload["model"])
                parameters = {key: payload[key] for key in ("reasoning_effort", "thinking_enabled")
                              if payload.get(key) is not None}
                if option.get("capabilities_known"):
                    if ("reasoning_effort" in parameters and parameters["reasoning_effort"] != "off"
                            and parameters["reasoning_effort"] not in option["supported_efforts"]):
                        _invalid("当前模型不支持所选推理程度")
                    if parameters.get("thinking_enabled") is True and not option["supports_thinking"]:
                        _invalid("当前模型不支持Thinking")
                fields = canonical_fields(dict(record["fields"], model=payload["model"], **parameters))
                record["fields"] = fields
                self._write(connection, "chat", chat_revision + 1, fields)
                self._write(connection, CONNECTION_SCOPE, revision + 1,
                            {"items": list(records.values()), "active_id": record["id"]})
            self._store.transaction(write)
            return self.snapshot()

    def delete(self, identity: str, expected_revision: int, expected_chat_revision: int) -> Dict[str, Any]:
        with self._settings._lock:
            def write(connection):
                revision, records, chat_revision, _, active = self._read(connection)
                self._check(revision, chat_revision, expected_revision, expected_chat_revision)
                if identity == active:
                    _invalid("请先切换聊天模型，再删除当前配置")
                if identity not in records:
                    _invalid("模型配置不存在")
                del records[identity]
                self._write(connection, CONNECTION_SCOPE, revision + 1,
                            {"items": list(records.values()), "active_id": active})
            self._store.transaction(write)
            return self.snapshot()
