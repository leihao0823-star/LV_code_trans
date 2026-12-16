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


_ANALYSIS_RESET_RE = re.compile(
    r"^\s*(?:请\s*)?(?:先\s*)?(?:删除|清除|清空|清理|重置|忘记)\s*"
    r"(?:(?:当前|本次|本轮|本会话|对话|之前|以前|旧的|历史|全部|所有)\s*)?"
    r"(?:工具记忆|解析记忆|解析缓存|解析结果|记忆|缓存)"
    r"(?:\s*(?:及|和|与|、)\s*(?:工具记忆|解析记忆|解析缓存|解析结果|记忆|缓存))*"
    r"(?=$|[\s，,。；;！!]|并|后|再|重新|重试|刷新)", re.IGNORECASE,
)


def analysis_reset_requested(text: str) -> bool:
    return bool(_ANALYSIS_RESET_RE.match(text or ""))


def analysis_request_text(text: str) -> str:
    """Remove only a leading explicit reset command, never quoted tool data."""
    text = (text or "").split("\n\n本轮选择的附件（路径数据）：", 1)[0]
    match = _ANALYSIS_RESET_RE.match(text or "")
    if match is None:
        return text or ""
    value = (text or "")[match.end():].lstrip(" \r\n，,。；;！!")
    value = re.sub(r"^(?:并且|并|然后|后)\s*", "", value).lstrip(" \r\n，,。；;！!")
    return analysis_request_text(value) if _ANALYSIS_RESET_RE.match(value) else value


def inspection_refresh_requested(text: str) -> bool:
    return analysis_reset_requested(text) or bool(re.search(
        r"(?:重新|再次|重试|刷新)(?:解析|读取|检查|提取)|文件(?:已经|已)?修改",
        text or "", re.IGNORECASE))


def frame_analysis_request(question: str) -> bool:
    value = analysis_request_text(question)
    for path in extract_vi_paths(value):
        value = value.replace(path, "")
    if re.search(r"(?:不必|不要|无需)逐帧|简要|概览|一句话|几句话|brief|overview", value, re.I):
        return False
    if re.search(r"逐帧|各帧|每(?:一|个)?帧", value):
        return True
    if (re.search(r"(?:解析|分析|整理|梳理|说明|解释)", value)
            and re.search(r"(?:Mapping|映射|IP\s*(?:帧|生成)|帧生成)", value, re.I)
            and re.search(r"逻辑|流程|调用顺序", value)):
        return True
    value = re.sub(r"(?:详细|逐项|完整)(?:地)?(?=分析|解析|说明|解释|梳理)", "", value)
    return bool(re.fullmatch(
        r"[\s请帮我]*(?:分析|解析|说明|解释|梳理)(?:一下)?[\s这个该此份的]*(?:VI|程序|代码)"
        r"(?:[\s的]*(?:逻辑|功能|工作原理|执行流程|调用流程))?[\s。.!！?？\"'`]*"
        r"|\s*(?:please\s+)?(?:analyze|explain)\s+(?:this|the)\s+vi[\s.!?]*", value, re.I))


def logic_overview_request(question: str) -> str:
    """Keep drill-down and evidence requests out of the short overview path."""
    value = analysis_request_text(question)
    for path in extract_vi_paths(value):
        value = value.replace(path, " ")
    value = re.sub(r"(?:不必|不要|无需)逐帧", "简要", value)
    if re.search(r"详细|完整|逐|每(?:一|个)?帧|各帧|所有|核对|核验|定位|源码|伪代码|"
                 r"依赖顺序|分支两侧|高低位|哨兵|公式|一览表|[a-z0-9]+_[a-z0-9]+|\b(?:detail\w*|full|each)\b", value, re.I):
        return ""
    if "一句话" in value:
        return "sentence"
    if re.search(r"简要|简述|概览|简短|概要|简明|几句话|\b(?:brief\w*|overview)\b", value, re.I):
        return "brief"
    if re.search(r"具体|为什么|如何|哪些|怎么|是否", value, re.I):
        return ""
    if frame_analysis_request(question) or re.fullmatch(
            r"[\s请帮我]*(?:分析|解析|说明|解释|梳理|总结)(?:一下)?[\s这个该此份的]*(?:VI|程序|代码)?"
            r"[\s的]*(?:整体|主要|核心)?(?:逻辑|流程|功能|数据流|工作原理)?[\s。.!！?？]*", value, re.I):
        return "general"
    return ""


def interface_request(text: str) -> str:
    """Recognize interface questions; only a declaration listing can skip synthesis."""
    value = analysis_request_text(text)
    for path in extract_vi_paths(value):
        value = value.replace(path, " ")
    if not re.search(r"接口|连接板|端子|输入\s*[和与/、]?\s*输出|\b(?:interface|connector pane)\b", value, re.I):
        return ""
    # Strip target identifiers and listing vocabulary. Questions about wiring,
    # comparisons or conditions still require the analysis path.
    rest = re.sub(r"[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+|[A-Za-z0-9_.-]+\.vi\b", "", value, flags=re.I)
    rest, full_code = re.subn(r"完整(?:的)?框图代码", "", rest)
    rest = re.sub(r"请|帮我|只需|只|仅|逐个|列出|列举|查看|展示|给出|显示|完整|全部|所有|每个|各个|"
                  r"调用树|当前|这个|该|主|子|的|输入|输出|接口|连接板|端子|结构|声明|字段|类型|槽位|"
                  r"顺序|清单|和|与|及|\b(?:vi|vis|list|show|the|interface|declarations?)\b|"
                  r"[\s`'\",，。！？?、/（）()]+", "", rest, flags=re.I)
    if rest:
        return "analysis"
    return "list_code" if full_code else "list"


def recursive_vi_analysis_enabled(text: str) -> bool:
    """Expand discovered dependencies unless this turn limits the scope."""
    value = analysis_request_text(text)
    for pattern in (_QUOTED_VI_PATH_RE, _BARE_VI_PATH_RE, _QUOTED_VI_FOLDER_RE):
        value = pattern.sub(" ", value)
    matches = list(re.finditer(
        r"(?P<main_only>(?:仅|只)(?:需要|需)?\s*(?:解析|分析|读取|读|检查)\s*"
        r"(?:指定(?:的)?|主)\s*VI|子\s*VI\s*按需(?:解析|分析|读取)?)|"
        r"(?P<negative>不需要|不要|无需|不必|禁止|不|非|do\s+not|don't|without|no)?\s*"
        r"(?:(?:自动|逐个)\s*)?(?:(?:构建|生成|展开|解析|分析|读取|遍历|进行|做|"
        r"build|parse|read|analy[sz]e|expand)\s*)?"
        r"(?:递归|(?:完整|全部|所有|整个)(?:的)?\s*调用树|"
        r"(?:所有|全部)(?:的)?\s*子\s*VI(?![A-Za-z0-9_])|"
        r"\b(?:recursiv(?:e|ely)|(?:full|entire)\s+call\s+tree|all\s+subvis?)\b)",
        value, re.IGNORECASE,
    ))
    if not matches:
        return True
    return not (matches[-1].group("main_only") or matches[-1].group("negative"))


def saved_analysis_roots(item):
    if item.get("kind") != "tool_memory":
        return []
    paths = item.get("analysis_roots") or []
    if (not paths and item.get("ok") and item.get("tool_name") in ("inspect_vi", "read_vi_section")
            and "saved-graph-ir" in str(item.get("content", ""))):
        paths = [item.get("local_path")]
    return [p for p in paths if isinstance(p, str) and p.lower().endswith(".vi")]


def continues_analysis(text):
    """An explicit request to elaborate can reuse the preceding analysis targets."""
    value = analysis_request_text(text).strip().rstrip("。.!！?")
    if re.search(r"不要|不必|无需|停止|(?:don't|do not|stop)\b", value, re.I):
        return False
    return bool(interface_request(value)
                or re.fullmatch(r"(?:请)?(?:继续|接着|再详细一点|展开说说|(?:完整|详细)(?:分析|解析))|(?:please )?continue", value, re.I)
                or re.search(r"(?:继续|接着|进一步|再|补充|完善|细化|展开|详述|细说).{0,35}"
                             r"(?:分析|解释|说明|细节|详细|逻辑|流程|输入|输出|分支|调用|算法|VI)"
                             r"|\b(?:elaborate|more details?|in more detail|continue (?:the )?analysis)\b", value, re.I))


def project_analysis_history(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep the transcript durable while honoring its last explicit reset boundary."""
    reset = next((i for i in range(len(messages) - 1, -1, -1)
                  if messages[i].get("role") == "user" and
                  analysis_reset_requested(str(messages[i].get("content", "")))), None)
    values = list(messages)
    if reset is not None:
        references = []
        current = str(messages[reset].get("content", ""))
        if not extract_vi_paths(current) and not extract_vi_folder_paths(current):
            for previous in reversed(messages[:reset]):
                if previous.get("role") != "user":
                    continue
                content = str(previous.get("content", ""))
                paths, folders = extract_vi_paths(content), extract_vi_folder_paths(content)
                if paths or folders:
                    target = "\n".join(paths) if paths else "\n".join(
                        '本地 VI 文件夹："{}"'.format(folder) for folder in folders)
                    references.append({"role": "user", "content": "解析目标：\n" + target})
                    break
        values = references + values[reset:]
    latest = next((str(item.get("content", "")) for item in reversed(values)
                   if item.get("role") == "user"), "")
    if inspection_refresh_requested(latest):
        values = [item for item in values if item.get("kind") != "tool_memory"]
    return values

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
