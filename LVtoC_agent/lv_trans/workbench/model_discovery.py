"""Bounded model discovery against the saved provider; never follow redirects."""
from __future__ import annotations

import json
from urllib.request import HTTPRedirectHandler, Request, build_opener
from typing import Any, Dict

from .model_settings import canonical_fields, chat_catalog
from .errors import WorkbenchError


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def discover_models(fields: Dict[str, Any], key: str) -> Dict[str, Any]:
    fields = canonical_fields(fields)
    fallback = [m for m in chat_catalog()["models"] if m["provider"] == fields["provider"]]
    headers = {"Accept": "application/json"}
    if fields["protocol"] == "anthropic":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    elif key:
        headers["Authorization"] = "Bearer " + key
    try:
        request = Request(fields["base_url"].rstrip("/") + "/models", headers=headers)
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("oversized response")
        payload = json.loads(raw)
        rows = payload["data"]
        if not isinstance(rows, list) or payload.get("has_more"):
            raise ValueError("invalid or incomplete model list")
        known = {m["wire_id"]: m for m in fallback}
        models = {}
        for row in rows:
            model_id = row.get("id") if isinstance(row, dict) else None
            if not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 256 or any(ord(c) < 32 for c in model_id):
                continue
            try:
                model_id = canonical_fields({"model": model_id}, fields)["model"]
            except WorkbenchError:
                continue
            models[model_id] = known.get(model_id, {
                "wire_id": model_id, "display_name": model_id, "provider": fields["provider"],
                "supported_efforts": [], "supports_thinking": False, "supports_tools": False,
                "capabilities_known": False,
            })
        if not models:
            raise ValueError("empty model list")
        return {"models": list(models.values()), "source": "remote", "notice": ""}
    except Exception:
        # Provider responses and exception strings can contain authorization
        # headers or upstream details. Only a fixed non-secret notice crosses API.
        return {"models": fallback, "source": "catalog", "notice": "模型列表拉取失败或服务不支持，已显示内置目录；仍可填写自定义模型 ID。"}
