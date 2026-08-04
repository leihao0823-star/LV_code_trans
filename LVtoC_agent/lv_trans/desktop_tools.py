"""Safe local LabVIEW tools exposed to the desktop Agent."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Set

from .bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from .common.logger import log_event
from .common.polymorphic import instance_paths
from .parser.pseudocode_parser import PseudocodeParser
from .pipeline.single_vi import SingleVIPipeline
from .sdk import SDKLibrary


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
# Mirrors desktop_app's VI_PERMISSION_* values; duplicated rather than imported
# because desktop_app imports this module.
VI_PERMISSION_ASK = "ask"
VI_PERMISSION_AUTO = "auto"
VI_PERMISSION_FULL = "full"
VI_PERMISSION_LABELS = {
    VI_PERMISSION_ASK: "请求批准",
    VI_PERMISSION_AUTO: "替我审批",
    VI_PERMISSION_FULL: "完全访问权限",
}
# Modes where the agent may reach a VI the user never named.
_AGENT_INITIATED_MODES = frozenset({VI_PERMISSION_AUTO, VI_PERMISSION_FULL})

_POLY_WRAPPER_RE = re.compile(
    r"""vibridge\.polymorphicSubVI\(\s*r?["']([^"']+\.vi)["']""",
    re.IGNORECASE,
)
_MAX_TOOL_TEXT = 60000
_MAX_BATCH_SUMMARIES = 100
_MAX_MODEL_TOOL_TEXT = 12000
_MAX_SECTION_CHARS = 9000
_DEFAULT_SECTION_CHARS = 6000
_MODEL_PSEUDO_PREVIEW_CHARS = 2400
# Fields that must survive _compact_model_value untouched.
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


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


# 与 desktop_client.labview_instability_reason 同关键词；就地判定以避免 desktop_tools
# 反向依赖 desktop_client（会循环导入）。用于批量循环内“一个 VI 中毒即停止后续开火”。
_LABVIEW_INSTABILITY_KEYWORDS = (
    "com_timeout",
    "blockingdialogerror",
    "authentication",
    "enter password",
)


def _labview_instability_in_result(result: Dict[str, Any]) -> bool:
    """单个 VI 结果是否表明 LabVIEW 会话已不稳定（COM 超时 / 阻塞对话框 / 密码框）。"""

    if not isinstance(result, dict):
        return False
    parts: List[str] = []
    for key in ("error_codes", "errors"):
        value = result.get(key)
        if isinstance(value, list):
            parts.append(" ".join(str(v) for v in value))
        elif value:
            parts.append(str(value))
    for key in ("note", "error"):
        if result.get(key):
            parts.append(str(result.get(key)))
    haystack = " ".join(parts).casefold()
    return any(keyword in haystack for keyword in _LABVIEW_INSTABILITY_KEYWORDS)



def _trim_text(value: str, limit: int = _MAX_TOOL_TEXT) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n... [desktop tool output truncated]"


def _polymorphic_wrappers(pseudo_code: str) -> List[str]:
    """Polymorphic VI paths named by ``polymorphicSubVI`` calls in pseudo-code."""

    found: List[str] = []
    seen = set()
    for match in _POLY_WRAPPER_RE.finditer(pseudo_code or ""):
        raw = match.group(1).strip()
        key = os.path.normcase(os.path.normpath(raw))
        if key not in seen:
            seen.add(key)
            found.append(raw)
    return found


def discover_existing_subvi_paths(vi_path: Path, pseudo_code: str) -> List[str]:
    """Return real subVI files referenced by extracted pseudo-code."""

    raw_paths: List[str] = []
    try:
        raw_paths.extend(
            PseudocodeParser().parse(vi_path, pseudo_code).subvi_dependencies
        )
    except Exception:
        pass
    raw_paths.extend(extract_vi_paths(pseudo_code))
    # A polymorphic wrapper is the only path the pseudo-code can name — its
    # instances appear in no diagram anywhere.  Register every instance, not
    # just the selected one: the user typically wants to inspect them by name,
    # and a path absent here can never become an approval candidate later.
    for wrapper in _polymorphic_wrappers(pseudo_code):
        raw_paths.extend(instance_paths(wrapper))

    found: List[str] = []
    seen = set()
    for raw in raw_paths:
        candidate = Path(str(raw).strip().strip("'\""))
        candidates = [candidate]
        if not candidate.is_absolute():
            candidates = [
                vi_path.parent / candidate,
                vi_path.parent / candidate.name,
            ]
        resolved = next(
            (item.resolve() for item in candidates if item.is_file()),
            None,
        )
        if resolved is None or resolved.suffix.lower() != ".vi":
            continue
        key = _path_key(resolved)
        if key == _path_key(vi_path) or key in seen:
            continue
        seen.add(key)
        found.append(str(resolved))
    return found


class DesktopToolRegistry:
    """Tool registry with user-path authorization and deterministic execution."""

    def __init__(self, output_root: Path | None = None) -> None:
        project_root = Path(__file__).resolve().parents[1]
        self.output_root = (output_root or project_root / "output" / "desktop_agent").resolve()
        self._allowed_vi_paths = set()
        self._allowed_vi_folders = set()
        self._approved_vi_paths = set()
        self._approved_vi_folders = set()
        self._authorized_vi_path_values: List[str] = []
        self._authorized_vi_folder_values: List[str] = []
        self._allowed_conversion_target: str | None = None
        self._permission_mode = VI_PERMISSION_ASK
        self._auto_granted_log: List[str] = []
        self._path_resolution_log: List[str] = []
        self._inspect_cache: Dict[tuple, Dict[str, Any]] = {}
        self._pseudo_source_cache: Dict[tuple, str] = {}
        self._subvi_info_cache: Dict[tuple, str] = {}
        self._pseudo_total_chars: Dict[tuple, int] = {}
        self._pseudo_coverage: Dict[tuple, List[tuple[int, int]]] = {}
        self._inspected_paths: List[str] = []
        self._conversation_inspected_paths: List[str] = []
        self._discovered_subvi_paths: List[str] = []
        # 已审批主 VI(_path_key) → 其经真实 inspect 得到的子 VI(_path_key 集合)。
        # 仅在 _record_inspection / authorize_from_messages 从真实 subvi_paths 填充；
        # 授权时据此对"已审批主 VI 的子 VI"免二次审批。无父→子归属，故单独建表。
        self._main_to_subvis: Dict[str, Set[str]] = {}
        self._stop_event = None
        self._progress_callback = None
        self._active_client = None
        self._active_client_lock = threading.Lock()
        # 共享 SDK：跨 _convert_vi 复用已转换 VI 的签名，避免对同一子 VI 重复 COM
        # 拉取连接板。会话内内存共享 + 落盘持久（带 .vi mtime 失效），仅复用签名
        # （不回灌 converted_functions/python，避免陈旧源码）。
        self._sdk = SDKLibrary()
        self._sdk_cache_dir = self.output_root / "sdk_cache"
        self._sig_mtimes: Dict[str, float] = {}
        self._load_sdk_cache()

    @staticmethod
    def schemas() -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "description": (
                        "读取用户明确提供的本地 LabVIEW VI，返回连线板信息和程序框图伪代码。"
                        "回答 VI 内部逻辑前必须先调用。读取子 VI 时必须原样使用此前"
                        " subvi_paths 返回的绝对路径，禁止按主 VI 目录自行拼接文件名。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vi_path": {
                                "type": "string",
                                "description": "用户消息中出现的 .vi 绝对路径",
                            }
                        },
                        "required": ["vi_path"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "convert_vi",
                    "description": (
                        "使用本地确定性流水线把用户明确提供的 VI 转换为 Python，"
                        "或同时生成 C 文件，并返回产物路径、验证状态和生成源码。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vi_path": {
                                "type": "string",
                                "description": "用户消息中出现的 .vi 绝对路径",
                            },
                            "target": {
                                "type": "string",
                                "enum": ["python", "c"],
                                "default": "python",
                            },
                        },
                        "required": ["vi_path"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi_folder",
                    "description": (
                        "递归读取用户通过桌面文件夹选择器明确提供的文件夹中的全部 VI。"
                        "返回批量摘要，并把每个 VI 的完整提取结果保存到本地产物目录。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "folder_path": {
                                "type": "string",
                                "description": "用户消息中的本地 VI 文件夹绝对路径",
                            },
                            "recursive": {
                                "type": "boolean",
                                "default": True,
                            },
                        },
                        "required": ["folder_path"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_vi_section",
                    "description": (
                        "按字符区间续读 inspect_vi 已解析出的伪代码全文。"
                        "inspect_vi 只返回开头预览，伪代码较长时用本工具翻页。"
                        "完整解析必须按 coverage.missing_ranges 读到 coverage_complete=true；"
                        "普通定点问题只需读取相关范围。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vi_path": {
                                "type": "string",
                                "description": "已经 inspect_vi 过的 VI 绝对路径",
                            },
                            "offset": {
                                "type": "integer",
                                "description": "起始字符位置；从上一次返回的 next_offset 继续",
                                "default": 0,
                            },
                            "max_chars": {
                                "type": "integer",
                                "description": "本次最多读取的字符数，上限 {}".format(
                                    _MAX_SECTION_CHARS
                                ),
                                "default": _DEFAULT_SECTION_CHARS,
                            },
                        },
                        "required": ["vi_path"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "convert_vi_folder",
                    "description": (
                        "批量转换用户明确选择的文件夹中的全部 VI，逐个生成 Python，"
                        "target=c 时同时生成 C，并返回汇总报告和每个产物路径。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "folder_path": {
                                "type": "string",
                                "description": "用户消息中的本地 VI 文件夹绝对路径",
                            },
                            "target": {
                                "type": "string",
                                "enum": ["python", "c"],
                                "default": "python",
                            },
                            "recursive": {
                                "type": "boolean",
                                "default": True,
                            },
                        },
                        "required": ["folder_path"],
                        "additionalProperties": False,
                    },
                },
            },
        ]

    def available_schemas(self) -> List[Dict[str, Any]]:
        """Expose conversion tools only for the latest explicit target request."""

        schemas = self.schemas()
        if self._allowed_conversion_target is None:
            return [
                schema
                for schema in schemas
                if schema["function"]["name"]
                not in {"convert_vi", "convert_vi_folder"}
            ]
        values = json.loads(json.dumps(schemas))
        for schema in values:
            function = schema.get("function", {})
            if function.get("name") not in {"convert_vi", "convert_vi_folder"}:
                continue
            target = (
                function.get("parameters", {})
                .get("properties", {})
                .get("target", {})
            )
            target["enum"] = [self._allowed_conversion_target]
            target["default"] = self._allowed_conversion_target
        return values

    def set_user_approved_paths(
        self,
        vi_paths: Iterable[str],
        vi_folders: Iterable[str] = (),
    ) -> None:
        """Set the current conversation's explicit local-access approvals."""

        self._approved_vi_paths = {
            _path_key(Path(raw))
            for raw in vi_paths
            if str(raw).strip()
        }
        self._approved_vi_folders = {
            _path_key(Path(raw))
            for raw in vi_folders
            if str(raw).strip()
        }

    def authorize_from_messages(self, messages: Iterable[Dict[str, object]]) -> None:
        """Allow only paths both present in context and explicitly approved."""

        allowed = set()
        allowed_folders = set()
        allowed_values: List[str] = []
        allowed_folder_values: List[str] = []
        remembered_subvis: List[str] = []
        remembered_inspected: List[str] = []
        main_to_subvis: Dict[str, Set[str]] = {}
        latest_user_content = ""
        for message in messages:
            content = str(message.get("content", ""))
            role = str(message.get("role", ""))
            candidate_paths: List[str] = []
            candidate_folders: List[str] = []
            if role == "user":
                latest_user_content = content
                candidate_paths.extend(extract_vi_paths(content))
                candidate_folders.extend(extract_vi_folder_paths(content))
            if message.get("kind") == "tool_memory":
                local_path = str(message.get("local_path") or "").strip()
                if local_path:
                    remembered_inspected.append(str(Path(local_path).resolve()))
                raw_subvis = message.get("subvi_paths", [])
                if isinstance(raw_subvis, list):
                    values = [str(raw) for raw in raw_subvis]
                    candidate_paths.extend(values)
                    remembered_subvis.extend(values)
                    if local_path:
                        try:
                            pk = _path_key(Path(local_path))
                            main_to_subvis.setdefault(pk, set()).update(
                                _path_key(Path(v)) for v in values
                            )
                        except Exception:
                            pass
            for raw in candidate_paths:
                key = _path_key(Path(raw))
                if key in self._approved_vi_paths and key not in allowed:
                    allowed.add(key)
                    allowed_values.append(str(Path(raw).resolve()))
            for raw in candidate_folders:
                key = _path_key(Path(raw))
                if key in self._approved_vi_folders and key not in allowed_folders:
                    allowed_folders.add(key)
                    allowed_folder_values.append(str(Path(raw).resolve()))
        self._allowed_vi_paths = allowed
        self._allowed_vi_folders = allowed_folders
        self._authorized_vi_path_values = allowed_values
        self._authorized_vi_folder_values = allowed_folder_values
        self._conversation_inspected_paths = list(dict.fromkeys(remembered_inspected))
        # Persisted tool memory is the durable form of the discovery index.
        # Rebuild it for this conversation so names learned in another task
        # cannot influence alias repair here. Existence and permission are
        # still enforced later by _validated_vi_path.
        self._discovered_subvi_paths = []
        for raw in remembered_subvis:
            text = str(Path(raw).resolve())
            if text not in self._discovered_subvi_paths:
                self._discovered_subvi_paths.append(text)
        # 同源重建 父→子 映射，避免跨任务残留影响本对话的子 VI 免审批判定。
        self._main_to_subvis = main_to_subvis
        self._allowed_conversion_target = requested_conversion_target(
            latest_user_content
        )

    def authorized_vi_paths(self) -> List[str]:
        """Return context paths that passed explicit approval."""

        return list(self._authorized_vi_path_values)

    def authorized_vi_folders(self) -> List[str]:
        """Return context folders that passed explicit approval."""

        return list(self._authorized_vi_folder_values)

    def set_stop_event(self, stop_event: object) -> None:
        self._stop_event = stop_event
        with self._active_client_lock:
            client = self._active_client
        if client is not None:
            client.set_cancel_event(stop_event)

    def _activate_client(self, client: object) -> None:
        setter = getattr(client, "set_cancel_event", None)
        if callable(setter):
            setter(self._stop_event)
        with self._active_client_lock:
            self._active_client = client

    def _release_client(self, client: object) -> None:
        with self._active_client_lock:
            if self._active_client is client:
                self._active_client = None

    def cancel_current(self, *, force: bool = False) -> bool:
        """Interrupt the current VI; optionally terminate a blocked LabVIEW."""

        try:
            if self._stop_event is not None:
                self._stop_event.set()
        except Exception:
            pass
        with self._active_client_lock:
            client = self._active_client
        if client is None:
            return False
        cancel = getattr(client, "force_cancel" if force else "request_cancel", None)
        if callable(cancel):
            cancel()
        return True

    def set_progress_callback(self, callback: object) -> None:
        self._progress_callback = callback

    def _progress(
        self,
        tool: str,
        current: int,
        total: int,
        vi_path: Path,
    ) -> None:
        if not callable(self._progress_callback):
            return
        try:
            self._progress_callback(
                "progress",
                tool,
                {
                    "vi_path": str(vi_path),
                    "current": current,
                    "total": total,
                },
            )
        except Exception:
            pass

    def execute(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        target_desc = str(
            arguments.get("vi_path") or arguments.get("folder_path") or ""
        )
        # Paired begin/end lines: a hang leaves a begin with no end, naming the
        # exact tool and path that stalled.
        log_event("tool begin {} {}".format(name, target_desc))
        started = time.monotonic()
        try:
            result = self._execute_inner(name, arguments)
        except BaseException as exc:
            log_event(
                "tool fail  {} {} after {:.1f}s -> {}: {}".format(
                    name, target_desc, time.monotonic() - started,
                    type(exc).__name__, exc,
                ),
                level="ERROR",
            )
            raise
        log_event(
            "tool end   {} {} in {:.1f}s".format(
                name, target_desc, time.monotonic() - started
            )
        )
        return result

    def _execute_inner(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        dialog_cursor = self._dialog_checkpoint()
        grant_cursor = self.auto_grant_checkpoint()
        resolution_cursor = self.path_resolution_checkpoint()
        if name not in {
            "inspect_vi",
            "read_vi_section",
            "convert_vi",
            "inspect_vi_folder",
            "convert_vi_folder",
        }:
            raise ValueError("未知桌面工具：{}".format(name))
        if name == "read_vi_section":
            result = self._read_vi_section(
                self._validated_vi_path(arguments.get("vi_path")),
                arguments.get("offset"),
                arguments.get("max_chars"),
            )
            result = self._attach_dialog_summary(result, dialog_cursor)
            result = self._attach_auto_grant_summary(result, grant_cursor)
            return self._attach_path_resolution_summary(result, resolution_cursor)
        if name in {"convert_vi", "convert_vi_folder"}:
            if self._allowed_conversion_target is None:
                raise PermissionError(
                    "用户本轮只授权了解析/说明 VI；未明确指定 Python 或 C，禁止自动转换"
                )
            requested_target = str(
                arguments.get("target") or self._allowed_conversion_target
            ).lower()
            if requested_target != self._allowed_conversion_target:
                raise PermissionError(
                    "用户明确指定的转换目标是 {}，禁止改为 {}".format(
                        self._allowed_conversion_target,
                        requested_target,
                    )
                )
        if name in {"inspect_vi_folder", "convert_vi_folder"}:
            folder = self._validated_vi_folder(arguments.get("folder_path"))
            recursive = bool(arguments.get("recursive", True))
            if name == "inspect_vi_folder":
                result = self._inspect_vi_folder(folder, recursive)
            else:
                result = self._convert_vi_folder(
                    folder,
                    requested_target,
                    recursive,
                )
        else:
            vi_path = self._validated_vi_path(arguments.get("vi_path"))
            if name == "inspect_vi":
                result = self._inspect_vi(vi_path)
            else:
                result = self._convert_vi(
                    vi_path,
                    requested_target,
                )
        result = self._attach_dialog_summary(result, dialog_cursor)
        result = self._attach_auto_grant_summary(result, grant_cursor)
        return self._attach_path_resolution_summary(result, resolution_cursor)

    @staticmethod
    def _dialog_guard() -> object:
        try:
            from .bridge.client import ViAdvisorClient

            return getattr(ViAdvisorClient, "_dialog_guard", None)
        except Exception:
            return None

    @classmethod
    def _dialog_checkpoint(cls) -> int:
        guard = cls._dialog_guard()
        values = getattr(guard, "handled_log", []) if guard is not None else []
        return len(values) if isinstance(values, list) else 0

    def dialog_checkpoint(self) -> int:
        return self._dialog_checkpoint()

    @classmethod
    def dialog_notices_since(cls, checkpoint: int) -> List[str]:
        guard = cls._dialog_guard()
        if guard is None:
            return []
        try:
            return list(guard.handled_since(checkpoint))
        except Exception:
            values = getattr(guard, "handled_log", [])
            return list(values[checkpoint:]) if isinstance(values, list) else []

    def _attach_auto_grant_summary(
        self,
        result: Dict[str, Any],
        checkpoint: int,
    ) -> Dict[str, Any]:
        """Surface agent-initiated reads — elevated modes are silent otherwise."""

        grants = self.auto_grants_since(checkpoint)
        if not grants:
            return result
        result["vi_paths_auto_granted"] = len(grants)
        result["vi_access_notices"] = [
            "已按当前权限策略自动放行 VI 读取：{}".format(grant) for grant in grants
        ]
        return result

    def _attach_path_resolution_summary(
        self,
        result: Dict[str, Any],
        checkpoint: int,
    ) -> Dict[str, Any]:
        resolutions = self.path_resolutions_since(checkpoint)
        if not resolutions:
            return result
        result["vi_paths_resolved_from_subvi_memory"] = len(resolutions)
        result["vi_path_resolution_notices"] = [
            "已纠正模型提供的错误 VI 路径：{}".format(value)
            for value in resolutions
        ]
        return result

    @classmethod
    def _attach_dialog_summary(
        cls,
        result: Dict[str, Any],
        checkpoint: int,
    ) -> Dict[str, Any]:
        notices = cls.dialog_notices_since(checkpoint)
        if not notices:
            return result
        result["labview_dialogs_auto_closed"] = len(notices)
        result["labview_dialog_notices"] = [
            "已自动关闭 LabVIEW 模态窗口：{}".format(notice)
            for notice in notices
        ]
        return result

    def set_permission_mode(self, mode: object) -> None:
        """Set the conversation's access policy for agent-initiated reads."""

        value = str(mode or "").strip().lower()
        self._permission_mode = (
            value if value in _AGENT_INITIATED_MODES or value == VI_PERMISSION_ASK
            else VI_PERMISSION_ASK
        )

    @property
    def permission_mode(self) -> str:
        return self._permission_mode

    def auto_grant_checkpoint(self) -> int:
        return len(self._auto_granted_log)

    def auto_grants_since(self, checkpoint: int) -> List[str]:
        """Reads this agent took on its own, for end-of-turn reporting."""

        return list(self._auto_granted_log[max(0, int(checkpoint)):])

    def path_resolution_checkpoint(self) -> int:
        return len(self._path_resolution_log)

    def path_resolutions_since(self, checkpoint: int) -> List[str]:
        """Incorrect aliases recovered from the exact discovered subVI paths."""

        return list(self._path_resolution_log[max(0, int(checkpoint)):])

    def _grant_agent_initiated(self, path: Path) -> bool:
        """Approve a path the agent asked for itself, under an elevated mode.

        替我审批 means the request is auto-granted rather than absent, and 完全
        访问权限 skips the request entirely; both are silent to the user, so both
        must leave a record.  请求批准 grants nothing here.
        """

        if self._permission_mode not in _AGENT_INITIATED_MODES:
            return False
        key = _path_key(path)
        self._allowed_vi_paths.add(key)
        self._approved_vi_paths.add(key)
        value = str(path)
        if value not in self._authorized_vi_path_values:
            self._authorized_vi_path_values.append(value)
        entry = "{}（{}，代理自行发起）".format(
            value,
            VI_PERMISSION_LABELS.get(self._permission_mode, self._permission_mode),
        )
        self._auto_granted_log.append(entry)
        log_event("DesktopTools auto-granted VI read: {}".format(entry))
        return True

    def _grant_approved_main_subvi(self, path: Path) -> bool:
        """授权"已审批主 VI 的真实子 VI"，免去逐个子 VI 二次审批。

        仅凭 _main_to_subvis（由 _record_inspection / authorize_from_messages 从真实
        inspect 的 subvi_paths 填充）判定：path 必须是某个父 VI 的子 VI，且该父 VI 已在
        _approved_vi_paths 中。命中即加入 _allowed/_approved 并记 _auto_granted_log，
        复用既有透明摘要机制。这是 ASK 模式下的增量授权；AUTO/FULL 已由
        _grant_agent_initiated 全量授权。无父→子归属或父未审批 → 返回 False。
        """

        key = _path_key(path)
        for parent_key, children in self._main_to_subvis.items():
            if key in children and parent_key in self._approved_vi_paths:
                self._allowed_vi_paths.add(key)
                self._approved_vi_paths.add(key)
                value = str(path)
                if value not in self._authorized_vi_path_values:
                    self._authorized_vi_path_values.append(value)
                entry = "{}（已审批主 VI 的子 VI，自动授权）".format(value)
                self._auto_granted_log.append(entry)
                log_event(
                    "DesktopTools auto-granted subVI of approved main: {}".format(entry)
                )
                return True
        return False

    def _resolve_discovered_vi_alias(self, requested: Path) -> Path | None:
        """Recover a fabricated path only when its VI basename is unique.

        Models occasionally retain the dependency name but join it to the main
        VI's directory. The host already knows the real absolute paths returned
        by LabVIEW, so a unique basename is deterministic. Multiple real files
        with the same name remain an error rather than an unsafe guess.
        """

        matches: List[Path] = []
        seen = set()
        requested_name = requested.name.casefold()
        known_values = [
            *self._discovered_subvi_paths,
            *self._authorized_vi_path_values,
        ]
        for raw in known_values:
            candidate = Path(raw).resolve()
            if candidate.name.casefold() != requested_name or not candidate.is_file():
                continue
            key = _path_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            matches.append(candidate)
        if not matches:
            return None
        if len(matches) > 1:
            raise FileNotFoundError(
                "VI 路径不存在，且已发现多个同名子 VI，禁止自动猜测：{}；候选：{}".format(
                    requested,
                    "；".join(str(path) for path in matches),
                )
            )
        resolved = matches[0]
        entry = "{} -> {}（按已发现 subvi_paths 唯一匹配）".format(
            requested,
            resolved,
        )
        self._path_resolution_log.append(entry)
        log_event("DesktopTools resolved subVI alias: {}".format(entry))
        return resolved

    def _validated_vi_path(self, raw: object) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise ValueError("vi_path 不能为空")
        path = Path(value).resolve()
        if path.suffix.lower() != ".vi":
            raise ValueError("桌面工具只接受 .vi 文件")
        if not path.is_file():
            recovered = self._resolve_discovered_vi_alias(path)
            if recovered is None:
                # Check existence before granting: never record a read that cannot
                # happen, and never let a typo widen the approved set.
                raise FileNotFoundError("VI 文件不存在：{}".format(path))
            path = recovered
        if _path_key(path) not in self._allowed_vi_paths:
            if not self._grant_approved_main_subvi(path):
                if not self._grant_agent_initiated(path):
                    raise PermissionError(
                        "VI 路径未获用户审批，或未出现在当前对话及 subVI 记忆中"
                    )
        return path

    def _validated_vi_folder(self, raw: object) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise ValueError("folder_path 不能为空")
        path = Path(value).resolve()
        if _path_key(path) not in self._allowed_vi_folders:
            raise PermissionError(
                "VI 文件夹未获用户审批，或未通过文件夹选择器提供"
            )
        if not path.is_dir():
            raise FileNotFoundError("VI 文件夹不存在：{}".format(path))
        return path

    def _folder_vi_paths(self, folder: Path, recursive: bool) -> List[Path]:
        iterator = folder.rglob("*") if recursive else folder.iterdir()
        return sorted(
            (
                path.resolve()
                for path in iterator
                if path.is_file() and path.suffix.lower() == ".vi"
            ),
            key=lambda path: os.path.normcase(str(path)),
        )

    def _stopped(self) -> bool:
        return bool(
            self._stop_event is not None
            and getattr(self._stop_event, "is_set", lambda: False)()
        )

    def inspected_vi_paths(self) -> List[str]:
        """VIs already parsed in this session (inspect cache is the record)."""

        return list(self._inspected_paths)

    @staticmethod
    def _inspection_cache_key(vi_path: Path) -> tuple:
        return (
            _path_key(vi_path),
            vi_path.stat().st_mtime_ns,
            vi_path.stat().st_size,
        )

    def _record_pseudocode_coverage(
        self,
        vi_path: Path,
        total: int,
        start: int,
        end: int,
    ) -> None:
        revision = self._inspection_cache_key(vi_path)
        total = max(0, int(total))
        start = max(0, min(total, int(start)))
        end = max(start, min(total, int(end)))
        self._pseudo_total_chars[revision] = total
        intervals = list(self._pseudo_coverage.get(revision, []))
        if end > start:
            intervals.append((start, end))
        merged: List[tuple[int, int]] = []
        for left, right in sorted(intervals):
            if not merged or left > merged[-1][1]:
                merged.append((left, right))
            else:
                previous_left, previous_right = merged[-1]
                merged[-1] = (previous_left, max(previous_right, right))
        self._pseudo_coverage[revision] = merged
        value = str(vi_path)
        if value not in self._conversation_inspected_paths:
            self._conversation_inspected_paths.append(value)

    def _pseudocode_coverage_report(self, vi_path: Path) -> Dict[str, Any] | None:
        revision = self._inspection_cache_key(vi_path)
        if revision not in self._pseudo_total_chars:
            return None
        total = self._pseudo_total_chars[revision]
        intervals = self._pseudo_coverage.get(revision, [])
        covered = sum(right - left for left, right in intervals)
        missing: List[Dict[str, int]] = []
        cursor = 0
        for left, right in intervals:
            if cursor < left:
                for offset in range(cursor, left, _MAX_SECTION_CHARS):
                    missing.append(
                        {
                            "offset": offset,
                            "max_chars": min(_MAX_SECTION_CHARS, left - offset),
                        }
                    )
            cursor = max(cursor, right)
        if cursor < total:
            for offset in range(cursor, total, _MAX_SECTION_CHARS):
                missing.append(
                    {
                        "offset": offset,
                        "max_chars": min(_MAX_SECTION_CHARS, total - offset),
                    }
                )
        return {
            "vi_path": str(vi_path),
            "total_chars": total,
            "covered_chars": covered,
            "coverage_percent": round(100.0 * covered / total, 1) if total else 100.0,
            "coverage_complete": not missing,
            "missing_ranges": missing,
        }

    def pseudocode_coverage(self) -> List[Dict[str, Any]]:
        """Coverage ledger for VIs involved in the current conversation."""

        reports: List[Dict[str, Any]] = []
        for raw in self._conversation_inspected_paths:
            path = Path(raw)
            if not path.is_file():
                continue
            report = self._pseudocode_coverage_report(path)
            if report is not None:
                reports.append(report)
        return reports

    def pending_subvi_paths(self) -> List[str]:
        """Discovered subVIs that have not been parsed yet.

        A structural signal for "there is still reading to do" — unlike guessing
        from the wording of a reply, this cannot drift with model phrasing.
        """

        done = {_path_key(Path(value)) for value in self._inspected_paths}
        return [
            value
            for value in self._discovered_subvi_paths
            if _path_key(Path(value)) not in done
        ]

    def _read_vi_section(
        self,
        vi_path: Path,
        offset: object,
        max_chars: object,
    ) -> Dict[str, Any]:
        """Return a bounded slice of a VI's pseudo-code, for paging past the preview."""

        def _as_int(value: object, default: int) -> int:
            try:
                return int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return default

        start = max(0, _as_int(offset, 0))
        window = _as_int(max_chars, _DEFAULT_SECTION_CHARS)
        window = max(500, min(_MAX_SECTION_CHARS, window))

        payload = self._inspect_vi(vi_path)
        revision = self._inspection_cache_key(vi_path)
        pseudo = self._pseudo_source_cache.get(
            revision,
            str(payload.get("pseudo_code") or ""),
        )
        total = len(pseudo)
        self._record_pseudocode_coverage(vi_path, total, 0, 0)
        if start >= total:
            return {
                "tool": "read_vi_section",
                "vi_path": str(vi_path),
                "total_chars": total,
                "offset": start,
                "section_text": "",
                "next_offset": total,
                "eof": True,
                "note": "offset 已越过伪代码末尾",
            }
        chunk = pseudo[start:start + window]
        next_offset = start + len(chunk)
        self._record_pseudocode_coverage(vi_path, total, start, next_offset)
        coverage = self._pseudocode_coverage_report(vi_path) or {}
        return {
            "tool": "read_vi_section",
            "vi_path": str(vi_path),
            "total_chars": total,
            "offset": start,
            "returned_chars": len(chunk),
            "section_text": chunk,
            "next_offset": next_offset,
            "eof": next_offset >= total,
            "coverage": coverage,
        }

    def _record_inspection(self, vi_path: Path, payload: Dict[str, Any]) -> None:
        """Track what has been parsed and what it revealed, for pending_subvi_paths."""

        value = str(vi_path)
        if value not in self._inspected_paths:
            self._inspected_paths.append(value)
        if value not in self._conversation_inspected_paths:
            self._conversation_inspected_paths.append(value)
        total = payload.get("pseudo_total_chars")
        if total is None:
            total = len(str(payload.get("pseudo_code") or ""))
        self._record_pseudocode_coverage(
            vi_path,
            int(total),
            0,
            min(int(total), _MODEL_PSEUDO_PREVIEW_CHARS),
        )
        for raw in payload.get("subvi_paths") or []:
            text = str(raw)
            if text not in self._discovered_subvi_paths:
                self._discovered_subvi_paths.append(text)
        # 记录 父 VI → 子 VI（仅真实解析得到），供"已审批主 VI 的子 VI"免二次审批。
        parent_key = _path_key(vi_path)
        child_keys = self._main_to_subvis.setdefault(parent_key, set())
        for raw in payload.get("subvi_paths") or []:
            try:
                child_keys.add(_path_key(Path(str(raw))))
            except Exception:
                continue

    def _inspect_vi(self, vi_path: Path) -> Dict[str, Any]:
        cache_key = self._inspection_cache_key(vi_path)
        cached = self._inspect_cache.get(cache_key)
        # 仅复用成功的解析；失败结果（如 COM 被弹窗阻塞、提取为空）一律不缓存/不复用。
        # 否则一旦缓存了失败，后续重试（即便阻塞已解除、文件未变 → 同一 cache key）
        # 仍命中陈旧失败，永远无法恢复——COM 异常造成的解析失败不能变成粘性故障。
        if cached is not None and cached.get("ok"):
            self._record_inspection(vi_path, cached)
            return dict(cached)
        if cached is not None:
            # 清掉陈旧失败缓存（含本次修复前残留的同 key 失败），确保下面重新提取。
            self._inspect_cache.pop(cache_key, None)

        agent = LvTransAgent()
        self._activate_client(agent.client)
        try:
            result = agent.extract(
                ConversionTask(
                    vi_path=vi_path,
                    target=TargetLanguage.PYTHON,
                    output_dir=self.output_root,
                    need_pic=False,
                )
            )
        finally:
            self._release_client(agent.client)
            agent.client.close()
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": bool(result.pseudo_code),
            "degraded": bool(result.pseudo_code and result.errors),
            "subvi_paths": discover_existing_subvi_paths(
                vi_path,
                result.pseudo_code,
            ),
            # Ahead of the previews: tool_result_text truncates from the end, and
            # a lost preview is re-readable via the outline while a lost outline
            # leaves the model back to blind paging.
            "pseudo_outline": build_pseudocode_outline(result.pseudo_code),
            "pseudo_total_chars": len(result.pseudo_code),
            "pseudo_code": _trim_text(result.pseudo_code),
            "subvi_info": _trim_text(result.subvi_info),
            "errors": list(result.errors),
            "error_codes": list(result.error_codes),
            "canceled": self._stopped(),
        }
        # 仅成功的解析入缓存（pseudo 非空）；失败每次都重试，避免粘性失败。
        if result.pseudo_code:
            self._inspect_cache[cache_key] = dict(payload)
            self._pseudo_source_cache[cache_key] = result.pseudo_code
            self._subvi_info_cache[cache_key] = result.subvi_info
        self._record_inspection(vi_path, payload)
        return payload

    def _inspect_vi_folder(self, folder: Path, recursive: bool) -> Dict[str, Any]:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir = self.output_root / "folder_{}_{}".format(
            re.sub(r"[^A-Za-z0-9_-]+", "_", folder.name).strip("_") or "vi",
            stamp,
        )
        records_dir = batch_dir / "extract"
        records_dir.mkdir(parents=True, exist_ok=True)
        vi_paths = self._folder_vi_paths(folder, recursive)
        summaries: List[Dict[str, Any]] = []
        succeeded = degraded = failed = 0
        labview_unstable = False
        for index, vi_path in enumerate(vi_paths):
            if self._stopped():
                break
            self._progress(
                "inspect_vi_folder",
                index + 1,
                len(vi_paths),
                vi_path,
            )
            try:
                result = self._inspect_vi(vi_path)
            except Exception as exc:
                result = {
                    "tool": "inspect_vi",
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "errors": ["{}: {}".format(type(exc).__name__, exc)],
                    "error_codes": [],
                    "subvi_info": "",
                    "pseudo_code": "",
                }
            record_path = records_dir / "{:05d}_{}.json".format(
                index + 1,
                re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_") or "vi",
            )
            record_path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            if result.get("ok"):
                succeeded += 1
                if result.get("degraded"):
                    degraded += 1
            else:
                failed += 1
            summaries.append(
                {
                    "vi_path": str(vi_path),
                    "ok": bool(result.get("ok")),
                    "degraded": bool(result.get("degraded")),
                    "pseudo_chars": len(str(result.get("pseudo_code", ""))),
                    "subvi_info_chars": len(str(result.get("subvi_info", ""))),
                    "pseudo_preview": _trim_text(
                        str(result.get("pseudo_code", "")),
                        limit=1200,
                    ),
                    "errors": list(result.get("errors", [])),
                    "error_codes": list(result.get("error_codes", [])),
                    "record_file": str(record_path),
                }
            )
            if _labview_instability_in_result(result):
                # 该 VI 触发 COM 超时 / 阻塞对话框 → LabVIEW 会话已中毒：
                # 停止对剩余 VI 继续开火，避免一个坏 VI 把整批拖成全失败。
                labview_unstable = True
                break
        if labview_unstable:
            # 剩余 VI 因 LabVIEW 会话不稳定而跳过（如实标注，不计为已处理）。
            for vi_path in vi_paths[len(summaries):]:
                summaries.append(
                    {
                        "vi_path": str(vi_path),
                        "ok": False,
                        "degraded": False,
                        "pseudo_chars": 0,
                        "subvi_info_chars": 0,
                        "pseudo_preview": "",
                        "errors": [
                            "skipped: LabVIEW 会话不稳定（前序 VI COM 超时/阻塞），本轮不再处理"
                        ],
                        "error_codes": ["SKIPPED_LABVIEW_UNSTABLE"],
                        "record_file": "",
                        "skipped_due_to_labview_instability": True,
                    }
                )
                failed += 1
        report = {
            "tool": "inspect_vi_folder",
            "folder_path": str(folder),
            "recursive": recursive,
            "ok": failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0,
            "canceled": self._stopped(),
            "total_files": len(vi_paths),
            "processed_files": len(summaries),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "results": summaries,
            "batch_dir": str(batch_dir),
            "labview_circuit_open": labview_unstable,
        }
        if labview_unstable:
            # 顶层暴露不稳定信号，让 desktop_client.execute_turn_tool 的断路器在后续
            # 工具调用上跳过（labview_instability_reason 只读顶层 error_codes/errors）。
            report["error_codes"] = ["COM_TIMEOUT"]
            report["errors"] = [
                "LabVIEW 会话不稳定：批量提前中止，剩余 VI 已跳过"
            ]
        report_path = batch_dir / "batch_inspect_report.json"
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        report["report_file"] = str(report_path)
        if len(summaries) > _MAX_BATCH_SUMMARIES:
            report["results"] = summaries[:_MAX_BATCH_SUMMARIES]
            report["omitted_from_response"] = len(summaries) - _MAX_BATCH_SUMMARIES
        return report

    # ---- 共享 SDK 签名缓存：会话内共享 + 落盘持久 + mtime 失效（仅复用签名）----

    @staticmethod
    def _norm_vi_path(path: str) -> str:
        try:
            return str(Path(path).resolve()).lower()
        except Exception:
            return os.path.normcase(os.path.normpath(str(path)))

    def _sig_file_path(self, key: str) -> str | None:
        """Map a subvi_signatures key to a real on-disk .vi path (else None)."""
        candidates = [key]
        sig = self._sdk.subvi_signatures.get(key)
        if sig is not None:
            candidates.append(str(getattr(sig, "path", "") or ""))
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                try:
                    return str(Path(candidate).resolve())
                except Exception:
                    return candidate
        return None

    def _drop_sdk_entries_for(self, path: str) -> None:
        """Remove all SDK entries (signatures + converted IR/code) for one .vi path."""
        target = self._norm_vi_path(path)
        if not target:
            return
        for store in (
            self._sdk.subvi_signatures,
            self._sdk.converted_functions,
            self._sdk.converted_python,
        ):
            for key in list(store.keys()):
                if self._norm_vi_path(str(key)) == target:
                    del store[key]

    def _invalidate_stale_signatures(self) -> None:
        """Drop cached signatures whose source .vi mtime advanced since last snapshot.

        在每次转换前调用：.vi 被编辑过 → 其签名/IR 陈旧 → 删除，强制 ensure_subvi_signatures
        重新经 COM 拉取。文件不可访问或无 mtime 记录则保留（缺失路径另有处理）。
        """
        for key in list(self._sdk.subvi_signatures.keys()):
            sig_path = self._sig_file_path(key)
            if not sig_path:
                continue
            recorded = self._sig_mtimes.get(self._norm_vi_path(sig_path))
            if recorded is None:
                continue
            try:
                current = os.path.getmtime(sig_path)
            except OSError:
                continue
            if current > recorded + 1e-6:
                self._drop_sdk_entries_for(sig_path)

    def _snapshot_signature_mtimes(self) -> None:
        """Record current .vi mtimes for all cached signatures (staleness baseline)."""
        for key in list(self._sdk.subvi_signatures.keys()):
            sig_path = self._sig_file_path(key)
            if not sig_path:
                continue
            try:
                self._sig_mtimes[self._norm_vi_path(sig_path)] = os.path.getmtime(sig_path)
            except OSError:
                continue

    def _load_sdk_cache(self) -> None:
        """Load persisted signatures (signatures-only) + mtimes; tolerate corruption."""
        sig_file = self._sdk_cache_dir / "subvi_signatures.json"
        if not sig_file.is_file():
            return
        try:
            loaded = SDKLibrary.load(self._sdk_cache_dir)
        except Exception:
            return  # 损坏缓存 → 从空开始，不阻塞转换
        # 仅复用签名：不回灌 converted_functions/python，避免上轮会话的陈旧源码混入。
        self._sdk.subvi_signatures.update(loaded.subvi_signatures)
        mtime_file = self._sdk_cache_dir / "sig_mtimes.json"
        if mtime_file.is_file():
            try:
                data = json.loads(mtime_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._sig_mtimes = {str(k): float(v) for k, v in data.items()}
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

    def _save_sdk_cache(self) -> None:
        """Persist signatures + mtimes; never let a write failure block conversion."""
        try:
            self._sdk_cache_dir.mkdir(parents=True, exist_ok=True)
            (self._sdk_cache_dir / "subvi_signatures.json").write_text(
                json.dumps(
                    {k: asdict(v) for k, v in self._sdk.subvi_signatures.items()},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (self._sdk_cache_dir / "sig_mtimes.json").write_text(
                json.dumps(self._sig_mtimes, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _cached_extraction(self, vi_path: Path) -> tuple[str, str] | None:
        """Return ``(pseudo, subvi_info)`` from a fresh inspect cache, else None.

        inspect 与 convert 的提取走的是同一个 advisor COM 调用；若本会话已 inspect 过
        该 VI 且文件未变（cache key 含 mtime_ns + size，文件改动即 key 变 → 不命中），
        直接复用其伪代码/子VI信息，跳过 pipeline 的重复 COM 提取。仅复用成功且未取消的
        inspect 结果；失败/取消/缺伪代码则返回 None，让 pipeline 自行提取。
        """
        try:
            cache_key = self._inspection_cache_key(vi_path)
        except OSError:
            return None
        payload = self._inspect_cache.get(cache_key)
        if not payload or not payload.get("ok") or payload.get("canceled"):
            return None
        pseudo = self._pseudo_source_cache.get(cache_key)
        if not pseudo:
            return None
        return pseudo, self._subvi_info_cache.get(cache_key, "")

    def _convert_vi(self, vi_path: Path, target: str) -> Dict[str, Any]:
        normalized_target = target.strip().lower()
        if normalized_target not in {"python", "c"}:
            raise ValueError("target 必须是 python 或 c")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_") or "vi"
        output_dir = self.output_root / "{}_{}".format(safe_stem, stamp)
        pipeline = SingleVIPipeline(
            output_dir=output_dir,
            sdk=self._sdk,          # 共享 SDK：复用本会话/缓存里已转换 VI 的签名
            use_ai=None,            # 跟随 ai_config.json（而非强制关闭）
            use_llm_codegen=True,   # AI 启用时优先用 LLM 生成可读代码
        )
        # 先剔除 .vi 已被外部编辑的陈旧签名，强制其重新经 COM 拉取，避免用到过期连接板。
        self._invalidate_stale_signatures()
        # 若本会话已 inspect 过该 VI（且文件未变），复用其伪代码/子VI信息，跳过 pipeline
        # 的重复 COM 提取——inspect 与 extract 走同一个 advisor 调用，结果一致。
        cached_extract = self._cached_extraction(vi_path)
        self._activate_client(pipeline.agent.client)
        try:
            run_kwargs: Dict[str, Any] = dict(
                use_fixture=False,
                run_exec=False,
                export_ir=True,
                emit_c=normalized_target == "c",
            )
            if cached_extract is not None:
                run_kwargs["pseudo"], run_kwargs["subvi_info"] = cached_extract
            result = pipeline.run(vi_path, **run_kwargs)
        finally:
            self._release_client(pipeline.agent.client)
            pipeline.agent.client.close()
            # 快照本次涉及的签名 mtime 并落盘，供后续转换跳过重复 COM 拉取。
            self._snapshot_signature_mtimes()
            self._save_sdk_cache()

        generated_source = ""
        if result.source_file:
            source_path = Path(result.source_file)
            if source_path.is_file():
                generated_source = _trim_text(source_path.read_text(encoding="utf-8"))

        c_sources: Dict[str, str] = {}
        for raw in result.validation.get("c_files", []) or []:
            path = Path(str(raw))
            if path.is_file():
                c_sources[str(path)] = _trim_text(path.read_text(encoding="utf-8"))

        return {
            "tool": "convert_vi",
            "vi_path": str(vi_path),
            "target": normalized_target,
            "ok": not result.errors,
            "degraded": bool(result.warnings or result.validation.get("degraded")),
            "steps": list(result.steps),
            "ast_ops": result.ast_ops,
            "subvi_dependencies": list(result.subvi_deps),
            "source_file": result.source_file,
            "generated_source": generated_source,
            "c_sources": c_sources,
            "validation": result.validation,
            "errors": list(result.errors),
            "warnings": list(result.warnings),
            "output_dir": str(output_dir),
            "canceled": self._stopped(),
        }

    def _convert_vi_folder(
        self,
        folder: Path,
        target: str,
        recursive: bool,
    ) -> Dict[str, Any]:
        normalized_target = target.strip().lower()
        if normalized_target not in {"python", "c"}:
            raise ValueError("target 必须是 python 或 c")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        batch_dir = self.output_root / "folder_conversion_{}_{}".format(
            re.sub(r"[^A-Za-z0-9_-]+", "_", folder.name).strip("_") or "vi",
            stamp,
        )
        batch_dir.mkdir(parents=True, exist_ok=True)
        vi_paths = self._folder_vi_paths(folder, recursive)
        results: List[Dict[str, Any]] = []
        succeeded = degraded = failed = 0
        labview_unstable = False
        for index, vi_path in enumerate(vi_paths):
            if self._stopped():
                break
            self._progress(
                "convert_vi_folder",
                index + 1,
                len(vi_paths),
                vi_path,
            )
            try:
                value = self._convert_vi(vi_path, normalized_target)
                validation = value.get("validation", {})
                summary = {
                    "vi_path": str(vi_path),
                    "ok": bool(value.get("ok")),
                    "degraded": bool(value.get("degraded")),
                    "ast_ops": value.get("ast_ops", 0),
                    "source_file": value.get("source_file", ""),
                    "output_dir": value.get("output_dir", ""),
                    "syntax_ok": validation.get("syntax_ok"),
                    "result_ok": validation.get("result_ok"),
                    "lowering_status": validation.get("lowering_status"),
                    "errors": list(value.get("errors", [])),
                    "warnings": list(value.get("warnings", [])),
                }
            except Exception as exc:
                summary = {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "errors": ["{}: {}".format(type(exc).__name__, exc)],
                }
            if summary.get("ok"):
                succeeded += 1
                if summary.get("degraded"):
                    degraded += 1
            else:
                failed += 1
            results.append(summary)
            if _labview_instability_in_result(summary):
                # LabVIEW 会话已中毒（COM 超时/阻塞）：停止对剩余 VI 开火。
                labview_unstable = True
                break
        if labview_unstable:
            for vi_path in vi_paths[len(results):]:
                results.append(
                    {
                        "vi_path": str(vi_path),
                        "ok": False,
                        "degraded": False,
                        "errors": [
                            "skipped: LabVIEW 会话不稳定（前序 VI COM 超时/阻塞），本轮不再处理"
                        ],
                        "skipped_due_to_labview_instability": True,
                    }
                )
                failed += 1
        report = {
            "tool": "convert_vi_folder",
            "folder_path": str(folder),
            "target": normalized_target,
            "recursive": recursive,
            "ok": failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0,
            "canceled": self._stopped(),
            "total_files": len(vi_paths),
            "processed_files": len(results),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "results": results,
            "batch_dir": str(batch_dir),
            "labview_circuit_open": labview_unstable,
        }
        if labview_unstable:
            report["error_codes"] = ["COM_TIMEOUT"]
            report["errors"] = [
                "LabVIEW 会话不稳定：批量提前中止，剩余 VI 已跳过"
            ]
        report_path = batch_dir / "batch_conversion_report.json"
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        report["report_file"] = str(report_path)
        if len(results) > _MAX_BATCH_SUMMARIES:
            report["results"] = results[:_MAX_BATCH_SUMMARIES]
            report["omitted_from_response"] = len(results) - _MAX_BATCH_SUMMARIES
        return report


_OUTLINE_CONTROL_RE = re.compile(
    r"^(?P<var>ctl_\w+)\s*=\s*panel\.add(?P<api>\w+)\(.*?"
    r"is_indicator\s*=\s*(?P<ind>True|False).*?label\s*=\s*\"(?P<label>[^\"]*)\"",
)
# ctl_HW_AO_Mapping=ctl_Mapping_Info.panel.addCluster(...): a nested *container*.
# Seeking here is what answers "what fields does this cluster have", so it ranks
# with the top-level controls, not with the leaf fields that follow it.
_OUTLINE_NESTED_RE = re.compile(
    r"^(?P<var>ctl_\w+)\s*=\s*(?P<parent>ctl_\w+)\.panel\.add(?P<api>\w+)\(.*?"
    r"label\s*=\s*\"(?P<label>[^\"]*)\"",
)
_OUTLINE_FIELD_RE = re.compile(
    r"^_\s*=\s*(?P<parent>ctl_\w+)\.panel\.add\w+\(.*?label\s*=\s*\"(?P<label>[^\"]*)\"",
)
_OUTLINE_SUBVI_RE = re.compile(
    r"vibridge\.(?P<kind>polymorphicSubVI|subvi)\(\s*(?:BASE_PATH\s*\+\s*)?r?[\"']"
    r"(?P<path>[^\"']+)[\"']",
    re.I,
)
_OUTLINE_STRUCT_RE = re.compile(r"add(?P<kind>CaseStructure|ForLoop|WhileLoop)\(")
_MAX_OUTLINE_ENTRIES = 80


def build_pseudocode_outline(pseudo_code: str) -> List[Dict[str, Any]]:
    """Character offsets of the landmarks worth jumping to.

    Paging blindly from 0 wastes rounds and re-reads the same prefix.  With an
    index the model seeks straight to the cluster or branch it was asked about,
    which is usually one bounded read instead of a full scan.

    Entries are ``{"o": offset, "k": kind, "n": name}`` — short keys because this
    ships inside every inspect_vi result.
    """

    entries: List[Dict[str, Any]] = []
    offset = 0
    for line in (pseudo_code or "").splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            entry = _outline_entry(stripped)
            if entry is not None:
                entry["o"] = offset
                entries.append(entry)
        offset += len(line)

    if len(entries) <= _MAX_OUTLINE_ENTRIES:
        return entries
    # Over budget: leaf fields are the most numerous and the least useful to seek
    # to, because jumping to their containing cluster lands just above them.
    # Containers and call sites are kept whole so nothing becomes unreachable.
    ranked = [item for item in entries if item["k"] != "field"]
    room = _MAX_OUTLINE_ENTRIES - len(ranked)
    if room > 0:
        fields = [item for item in entries if item["k"] == "field"]
        # Even sampling, so kept fields span the whole file rather than its head.
        stride = max(1, len(fields) // room)
        ranked.extend(fields[::stride][:room])
        ranked.sort(key=lambda item: item["o"])
    return ranked[:_MAX_OUTLINE_ENTRIES]


def _outline_entry(line: str) -> Dict[str, Any] | None:
    match = _OUTLINE_CONTROL_RE.match(line)
    if match:
        return {
            "k": "indicator" if match.group("ind") == "True" else "control",
            "n": match.group("label") or match.group("var"),
        }
    match = _OUTLINE_NESTED_RE.match(line)
    if match:
        return {"k": "cluster", "n": match.group("label") or match.group("var")}
    match = _OUTLINE_FIELD_RE.match(line)
    if match:
        return {"k": "field", "n": match.group("label")}
    match = _OUTLINE_SUBVI_RE.search(line)
    if match:
        return {
            "k": "poly_subvi" if match.group("kind").lower() != "subvi" else "subvi",
            "n": Path(match.group("path")).name,
        }
    match = _OUTLINE_STRUCT_RE.search(line)
    if match:
        return {"k": match.group("kind").lower(), "n": ""}
    return None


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
