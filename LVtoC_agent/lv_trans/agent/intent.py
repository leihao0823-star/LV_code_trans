"""Pure intent and model-facing tool text; shared by host and core."""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

_MAX_TOOL_TEXT = 60000

_QUOTED_VI_PATH_RE = re.compile(
    r"""[`"']([A-Za-z]:[\\/][^`"'\r\n]+?\.vi)[`"']""",
    re.IGNORECASE,
)

_BARE_VI_PATH_RE = re.compile(
    r"""(?<![\w])([A-Za-z]:[\\/][^\r\n<>|"?*`]*?\.vi)(?=$|[^A-Za-z0-9_.\\/])""",
    re.IGNORECASE,
)

_QUOTED_VI_FOLDER_RE = re.compile(
    r"""本地\s*VI\s*文件夹\s*[：:]\s*[`"']([A-Za-z]:[\\/][^`"'\r\n]+)[`"']""",
    re.IGNORECASE,
)

_MAX_MODEL_TOOL_TEXT = 12000

_VERBATIM_MODEL_KEYS = frozenset({"section_text"})

def extract_vi_paths(text: str) -> List[str]:
    """Extract absolute Windows ``.vi`` paths from a user message."""

    found: List[str] = []
    seen = set()
    value = text or ""
    for pattern in (_QUOTED_VI_PATH_RE, _BARE_VI_PATH_RE):
        for match in pattern.finditer(value):
            raw = match.group(1).strip()
            key = os.path.normcase(os.path.normpath(raw))
            if key not in seen:
                seen.add(key)
                found.append(raw)
    return found

def extract_vi_folder_paths(text: str) -> List[str]:
    """Extract folders inserted by the desktop folder selector."""

    found: List[str] = []
    seen = set()
    for match in _QUOTED_VI_FOLDER_RE.finditer(text or ""):
        raw = match.group(1).strip().rstrip("\\/")
        key = os.path.normcase(os.path.normpath(raw))
        if key not in seen:
            seen.add(key)
            found.append(raw)
    return found

def requested_conversion_target(text: str) -> str | None:
    """Return an explicitly requested target; never infer one from "解析"."""

    value = text or ""
    # File/folder names such as "Parameter Convert.vi" are data, not intent.
    for pattern in (
        _QUOTED_VI_PATH_RE,
        _BARE_VI_PATH_RE,
        _QUOTED_VI_FOLDER_RE,
    ):
        value = pattern.sub(" [本地路径] ", value)

    python_expression = r"(?<![A-Za-z0-9_])Python(?![A-Za-z0-9_])"
    c_expression = (
        r"(?<![A-Za-z0-9_])C(?![A-Za-z0-9_])"
        r"(?!\s*[:\\/])(?:\s*(?:语言|代码|源码|文件))?"
    )
    chinese_action = (
        r"(?:转换|转化|转成|迁移|生成|导出|输出|改写|重写)"
        r"(?:为|成|到|至)?\s*.{0,12}?"
    )
    english_action = (
        r"\b(?:convert|translate|generate|export|rewrite|port)\b"
        r".{0,20}?"
    )
    python_target = bool(
        re.search(
            chinese_action + python_expression,
            value,
            re.IGNORECASE,
        )
        or re.search(
            english_action + python_expression,
            value,
            re.IGNORECASE,
        )
    )
    c_target = bool(
        re.search(
            chinese_action + c_expression,
            value,
            re.IGNORECASE,
        )
        or re.search(
            english_action + c_expression,
            value,
            re.IGNORECASE,
        )
    )
    if not python_target and not c_target:
        return None
    # C generation also emits the Python validation carrier, so it satisfies
    # an explicit request for both Python and C.
    return "c" if c_target else "python"

def _trim_text(value: str, limit: int = _MAX_TOOL_TEXT) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n... [desktop tool output truncated]"

def _compact_model_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """Remove source-sized fields while preserving model-relevant facts."""

    if depth >= 5:
        return "[嵌套内容已压缩]"
    if isinstance(value, str):
        if key in _VERBATIM_MODEL_KEYS:
            # read_vi_section's payload is already bounded by its own max_chars;
            # trimming it again would defeat the point of paging.
            return value
        if key in {"generated_source", "pseudo_code", "subvi_info"}:
            return {
                "chars": len(value),
                "preview": _trim_text(value, 2400),
                "note": (
                    "这里只是开头预览。需要预览之外的内容（簇字段、分支逻辑等）时，"
                    "先在 pseudo_outline 里按名字找到目标的 o(字符偏移)，"
                    "普通问题再用 read_vi_section 以该 offset 定点读取；完整解析则必须按"
                    "coverage.missing_ranges 消除全部缺口。禁止基于预览猜测未见内容；"
                    "回答时引用产物路径而非复述全文"
                ),
            }
        return _trim_text(value, 3000)
    if isinstance(value, dict):
        if key == "c_sources":
            return {
                str(path): {"chars": len(str(source))}
                for path, source in value.items()
            }
        return {
            str(child_key): _compact_model_value(
                child_value,
                key=str(child_key),
                depth=depth + 1,
            )
            for child_key, child_value in value.items()
            if not str(child_key).startswith("labview_dialog")
        }
    if isinstance(value, list):
        return [
            _compact_model_value(item, depth=depth + 1)
            for item in value[:100]
        ]
    return value

def tool_result_text(
    result: Dict[str, Any],
    *,
    max_chars: int = _MAX_MODEL_TOOL_TEXT,
) -> str:
    """Serialize a compact model view; full tool records remain on disk."""

    compacted = _compact_model_value(result)
    text = json.dumps(compacted, ensure_ascii=False, default=str)
    return _trim_text(text, max(1000, int(max_chars)))
