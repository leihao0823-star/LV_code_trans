"""Bounded model discovery against the saved provider; never follow redirects."""
from __future__ import annotations

import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from typing import Any, Dict

from .model_settings import canonical_fields, chat_catalog
from .errors import WorkbenchError
from ..llm.defaults import _is_internal_forwarding_base_url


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
    notice = "模型列表返回格式不可用，已保留内置目录和自定义模型入口。"
    try:
        base = fields["base_url"].rstrip("/")
        endpoint = base + "/models"
        handlers = [_NoRedirect()]
        if _is_internal_forwarding_base_url(base):
            handlers.append(ProxyHandler({}))
        opener = build_opener(*handlers)
        deadline = time.monotonic() + 10
        rows = []
        seen = set()
        cursor = ""
        total_bytes = 0
        for page in range(5):
            url = endpoint + ("?" + urlencode({"after_id": cursor}) if cursor else "")
            try:
                request = Request(url, headers=headers)
                with opener.open(request, timeout=max(0.1, deadline - time.monotonic())) as response:
                    raw = response.read(1024 * 1024 + 1)
            except HTTPError as error:
                # Bare forwarding origins commonly expose the OpenAI route under /v1.
                # Retry only a missing route on the exact same origin, never auth failures.
                if page == 0 and error.code in (404, 405) and not urlsplit(base).path:
                    endpoint = base + "/v1/models"
                    request = Request(endpoint, headers=headers)
                    with opener.open(request, timeout=max(0.1, deadline - time.monotonic())) as response:
                        raw = response.read(1024 * 1024 + 1)
                else:
                    raise
            total_bytes += len(raw)
            if time.monotonic() > deadline:
                raise TimeoutError("model discovery deadline")
            if total_bytes > 1024 * 1024:
                raise ValueError("model list limit")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise ValueError("invalid model list")
            rows.extend(payload["data"])
            if not payload.get("has_more"):
                break
            cursor = payload.get("last_id")
            if not isinstance(cursor, str) or not cursor or len(cursor) > 256 or cursor in seen:
                raise ValueError("incomplete model list")
            seen.add(cursor)
        else:
            raise ValueError("model list pagination limit")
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
            option = dict(known.get(model_id, {
                "wire_id": model_id, "display_name": model_id, "provider": fields["provider"],
                "supported_efforts": [], "supports_thinking": False, "supports_tools": False,
                "capabilities_known": False,
            }))
            display_name = row.get("name") or row.get("display_name")
            if (isinstance(display_name, str) and display_name.strip() and
                    len(display_name) <= 200 and not any(ord(c) < 32 for c in display_name)):
                option["display_name"] = display_name.strip()
            effort = row.get("effort")
            levels = effort.get("supported_levels") if isinstance(effort, dict) else None
            if (option["capabilities_known"] and isinstance(levels, list) and levels and
                    all(level in ("low", "medium", "high", "xhigh", "max") for level in levels)):
                option["supported_efforts"] = ["off"] + list(dict.fromkeys(levels))
            models[model_id] = option
        if not models:
            raise ValueError("empty model list")
        return {"models": list(models.values()), "source": "remote", "notice": ""}
    except HTTPError as error:
        if error.code == 401:
            notice = "模型列表认证失败，请在 API 密钥中为当前服务保存有效密钥，再刷新模型。"
        elif error.code == 403:
            notice = "当前凭据没有获取模型列表的权限，请检查服务商权限。"
        elif error.code in (404, 405):
            notice = "当前服务未提供模型列表接口，已保留内置目录和自定义模型入口。"
        elif error.code == 429:
            notice = "模型列表请求过于频繁，请稍后刷新。"
        else:
            notice = "模型服务暂时不可用，请稍后刷新。"
    except (URLError, TimeoutError, OSError):
        notice = "无法连接模型列表服务，请检查服务地址、网络与代理后重试。"
    except Exception:
        # Provider responses and exception strings can contain authorization
        # headers or upstream details. Only a fixed non-secret notice crosses API.
        pass
    return {"models": fallback, "source": "catalog", "notice": notice}
