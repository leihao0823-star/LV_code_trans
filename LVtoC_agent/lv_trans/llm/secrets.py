"""Secure API Key store using Windows DPAPI, isolated by provider/profile and endpoint origin."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from typing import Dict, Optional

from lv_trans.desktop_secrets import protect_secret, unprotect_secret


def get_secrets_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        path = Path(appdata) / "LVAgent"
    else:
        path = Path.home() / ".lvagent"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_secrets_file_path() -> Path:
    return get_secrets_dir() / "secrets.json"


def normalize_origin(base_url: Optional[str]) -> str:
    """Extract origin (scheme + netloc) from base_url, defaulting to 'default'."""
    if not base_url:
        return "default"
    cleaned = base_url.strip()
    if not cleaned or cleaned.startswith("default"):
        return "default"
    try:
        parsed = urlparse(cleaned)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    except Exception:
        pass
    return cleaned.lower()


def mask_key(key: Optional[str]) -> str:
    """Safely mask an API key for logs and UI display."""
    if not key:
        return ""
    s = key.strip()
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}...{s[-4:]}"


class SecretStore:
    """Manages DPAPI encrypted API keys in %APPDATA%/LVAgent/secrets.json."""

    def __init__(self, secrets_path: Optional[Path] = None):
        self.secrets_path = secrets_path or get_secrets_file_path()
        self._entries: Dict[str, str] = {}
        self.load()
        self._migrate_legacy_settings()

    def _make_key(self, provider_or_profile: str, base_url: Optional[str] = None) -> str:
        provider_clean = (provider_or_profile or "default").strip().lower()
        origin = normalize_origin(base_url)
        return f"{provider_clean}@{origin}"

    def load(self) -> None:
        self._entries.clear()
        if not self.secrets_path.exists():
            return
        try:
            with open(self.secrets_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, str):
                        self._entries[k] = v
        except Exception:
            self._entries.clear()

    def save(self) -> None:
        self.secrets_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.secrets_path.parent),
            prefix="secrets_",
            suffix=".tmp",
        )
        try:
            with open(fd, "w", encoding="utf-8") as f:
                json.dump(self._entries, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, str(self.secrets_path))
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def get_api_key(
        self,
        provider_or_profile: str,
        base_url: Optional[str] = None,
    ) -> str:
        store_key = self._make_key(provider_or_profile, base_url)
        encrypted = self._entries.get(store_key)
        if not encrypted:
            # Fallback to default origin for the same provider if matching origin is not found
            fallback_key = self._make_key(provider_or_profile, None)
            encrypted = self._entries.get(fallback_key)
        if not encrypted:
            return ""
        try:
            return unprotect_secret(encrypted)
        except Exception:
            return ""

    def set_api_key(
        self,
        provider_or_profile: str,
        api_key: str,
        base_url: Optional[str] = None,
    ) -> None:
        store_key = self._make_key(provider_or_profile, base_url)
        if not api_key:
            if store_key in self._entries:
                del self._entries[store_key]
                self.save()
            return
        encrypted = protect_secret(api_key)
        self._entries[store_key] = encrypted
        self.save()

    def _migrate_legacy_settings(self) -> None:
        """One-time migration from legacy settings.json if present."""
        legacy_path = self.secrets_path.parent / "settings.json"
        if not legacy_path.exists():
            return
        try:
            with open(legacy_path, "r", encoding="utf-8") as f:
                legacy_data = json.load(f)
            if not isinstance(legacy_data, dict):
                return
            provider = legacy_data.get("provider", "GLM")
            base_url = legacy_data.get("base_url")
            encrypted_key = legacy_data.get("api_key") or legacy_data.get("encrypted_api_key")
            if encrypted_key and isinstance(encrypted_key, str):
                store_key = self._make_key(provider, base_url)
                if store_key not in self._entries:
                    # Check if encrypted_key can be unprotected directly
                    try:
                        decrypted = unprotect_secret(encrypted_key)
                        if decrypted:
                            self.set_api_key(provider, decrypted, base_url)
                    except Exception:
                        pass
        except Exception:
            pass


_global_secret_store: Optional[SecretStore] = None


def get_secret_store() -> SecretStore:
    global _global_secret_store
    if _global_secret_store is None:
        _global_secret_store = SecretStore()
    return _global_secret_store
