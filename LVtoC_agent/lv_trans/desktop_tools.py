"""Safe local LabVIEW tools exposed to the desktop Agent."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .agents import AgentCoordinator
from .desktop.action_policy import (
    ActionDecision,
    AgentMode,
    DesktopActionPolicy,
    ToolApprovalRequest,
)
from .agents.contracts import AgentTaskContext, ArtifactRef, SubVIParseRequest
from .bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from .concurrency import BrokeredAdvisorClient, ComExtractionBroker
from .pipeline.single_vi import SingleVIPipeline
from .pipeline.subvi_cache import register_subvi_from_info
from .sdk import SDKLibrary


_QUOTED_VI_PATH_RE = re.compile(
    r"""[`"']([A-Za-z]:[\\/][^`"'\r\n]+?\.vi)[`"']""",
    re.IGNORECASE,
)
_BARE_VI_PATH_RE = re.compile(
    r"""(?<![\w])([A-Za-z]:[\\/][^\r\n<>|"?*`]*?\.vi)\b""",
    re.IGNORECASE,
)
_QUOTED_VI_FOLDER_RE = re.compile(
    r"""本地\s*VI\s*文件夹\s*[：:]\s*[`"']([A-Za-z]:[\\/][^`"'\r\n]+)[`"']""",
    re.IGNORECASE,
)
_MAX_TOOL_TEXT = 60000
_MAX_BATCH_SUMMARIES = 100
_MAX_MODEL_TOOL_TEXT = 12000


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


def _trim_text(value: str, limit: int = _MAX_TOOL_TEXT) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n... [desktop tool output truncated]"


class DesktopToolRegistry:
    """Tool registry with user-path authorization and deterministic execution."""

    def __init__(
        self,
        output_root: Path | None = None,
        *,
        com_broker: ComExtractionBroker | None = None,
        agent_mode: AgentMode | str = AgentMode.AUTO,
        approval_callback: Optional[Callable[[ToolApprovalRequest], bool]] = None,
    ) -> None:
        project_root = Path(__file__).resolve().parents[1]
        self.output_root = (output_root or project_root / "output" / "desktop_agent").resolve()
        self._com_broker = com_broker or ComExtractionBroker()
        self._owns_com_broker = com_broker is None
        self._allowed_vi_paths = set()
        self._allowed_vi_folders = set()
        self._allowed_conversion_target: str | None = None
        self.action_policy = DesktopActionPolicy(agent_mode)
        self._approval_callback = approval_callback
        self._inspect_cache: Dict[tuple, Dict[str, Any]] = {}
        self._stop_event = None
        self._progress_callback = None
        self._active_client = None
        self._active_client_lock = threading.Lock()

    @staticmethod
    def schemas() -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "description": (
                        "读取用户明确提供的本地 LabVIEW VI，返回连线板信息和程序框图伪代码。"
                        "回答 VI 内部逻辑前必须先调用。"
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
        conversion_target = self.effective_conversion_target()
        if conversion_target is None:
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
            target["enum"] = [conversion_target]
            target["default"] = conversion_target
        return values

    def authorize_from_messages(self, messages: Iterable[Dict[str, object]]) -> None:
        """Allow only VI paths explicitly present in user messages."""

        allowed = set()
        allowed_folders = set()
        latest_user_content = ""
        for message in messages:
            if str(message.get("role", "")) != "user":
                continue
            content = str(message.get("content", ""))
            latest_user_content = content
            for raw in extract_vi_paths(content):
                allowed.add(_path_key(Path(raw)))
            for raw in extract_vi_folder_paths(content):
                allowed_folders.add(_path_key(Path(raw)))
        self._allowed_vi_paths = allowed
        self._allowed_vi_folders = allowed_folders
        self._allowed_conversion_target = requested_conversion_target(
            latest_user_content
        )

    @property
    def agent_mode(self) -> AgentMode:
        return self.action_policy.mode

    def effective_conversion_target(self) -> str | None:
        return self.action_policy.effective_conversion_target(
            self._allowed_conversion_target
        )

    def _approve_action(
        self,
        name: str,
        arguments: Dict[str, Any],
    ) -> None:
        decision = self.action_policy.decision_for(name)
        if decision == ActionDecision.ALLOW:
            return
        if decision == ActionDecision.DENY:
            if name in self.action_policy.WRITE_TOOLS:
                raise PermissionError(
                    "当前 Agent 模式禁止执行转换写入操作"
                )
            raise PermissionError("当前 Agent 模式禁止执行工具：{}".format(name))
        if not callable(self._approval_callback):
            raise PermissionError("转换操作需要用户确认")
        request = ToolApprovalRequest.create(
            name,
            arguments,
            str(self.output_root),
        )
        if not self._approval_callback(request):
            raise PermissionError("用户未批准转换操作")

    def set_stop_event(self, stop_event: object) -> None:
        self._stop_event = stop_event
        with self._active_client_lock:
            client = self._active_client
        if client is not None:
            setter = getattr(client, "set_cancel_event", None)
            if callable(setter):
                setter(stop_event)

    def close(self) -> None:
        if self._owns_com_broker:
            self._com_broker.close(wait=True, cancel_pending=True)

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
            if client is self._com_broker:
                return bool(cancel(self._stop_event))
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
        *,
        stage: str = "run",
        status: str = "running",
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
                    "stage": stage,
                    "status": status,
                },
            )
        except Exception:
            pass

    def execute(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        dialog_cursor = self._dialog_checkpoint()
        if name not in {
            "inspect_vi",
            "convert_vi",
            "inspect_vi_folder",
            "convert_vi_folder",
        }:
            raise ValueError("未知桌面工具：{}".format(name))

        requested_target: str | None = None
        if name in self.action_policy.WRITE_TOOLS:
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
            authorized_arguments: Dict[str, Any] = {
                "folder_path": str(folder),
                "recursive": recursive,
            }
            if requested_target:
                authorized_arguments["target"] = requested_target
            self._approve_action(name, authorized_arguments)
            if name == "inspect_vi_folder":
                result = self._inspect_vi_folder(folder, recursive)
            else:
                result = self._convert_vi_folder(
                    folder,
                    str(requested_target),
                    recursive,
                )
        else:
            vi_path = self._validated_vi_path(arguments.get("vi_path"))
            authorized_arguments = {"vi_path": str(vi_path)}
            if requested_target:
                authorized_arguments["target"] = requested_target
            self._approve_action(name, authorized_arguments)
            if name == "inspect_vi":
                result = self._inspect_vi(vi_path)
            else:
                result = self._convert_vi(
                    vi_path,
                    str(requested_target),
                )
        return self._attach_dialog_summary(result, dialog_cursor)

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

    def _validated_vi_path(self, raw: object) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise ValueError("vi_path 不能为空")
        path = Path(value).resolve()
        if path.suffix.lower() != ".vi":
            raise ValueError("桌面工具只接受 .vi 文件")
        if _path_key(path) not in self._allowed_vi_paths:
            raise PermissionError("模型只能访问用户消息中明确提供的 VI 路径")
        if not path.is_file():
            raise FileNotFoundError("VI 文件不存在：{}".format(path))
        return path

    def _validated_vi_folder(self, raw: object) -> Path:
        value = str(raw or "").strip()
        if not value:
            raise ValueError("folder_path 不能为空")
        path = Path(value).resolve()
        if _path_key(path) not in self._allowed_vi_folders:
            raise PermissionError("模型只能访问用户通过文件夹选择器明确提供的文件夹")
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

    def _extract_vi_payload(
        self,
        vi_path: Path,
        *,
        trim_source: bool,
    ) -> Dict[str, Any]:
        self._activate_client(self._com_broker)
        try:
            result = self._com_broker.extract(
                ConversionTask(
                    vi_path=vi_path,
                    target=TargetLanguage.PYTHON,
                    output_dir=self.output_root,
                    need_pic=False,
                ),
                cancel_event=self._stop_event,
            )
        finally:
            self._release_client(self._com_broker)
        return {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": bool(result.pseudo_code),
            "degraded": bool(result.pseudo_code and result.errors),
            "subvi_info": (
                _trim_text(result.subvi_info)
                if trim_source
                else result.subvi_info
            ),
            "pseudo_code": (
                _trim_text(result.pseudo_code)
                if trim_source
                else result.pseudo_code
            ),
            "errors": list(result.errors),
            "error_codes": list(result.error_codes),
            "canceled": self._stopped(),
        }

    def _inspect_vi(self, vi_path: Path) -> Dict[str, Any]:
        cache_key = (_path_key(vi_path), vi_path.stat().st_mtime_ns, vi_path.stat().st_size)
        cached = self._inspect_cache.get(cache_key)
        if cached is not None:
            return dict(cached)

        payload = self._extract_vi_payload(vi_path, trim_source=True)
        self._inspect_cache[cache_key] = dict(payload)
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
        parse_requests: List[SubVIParseRequest] = []
        for index, vi_path in enumerate(vi_paths):
            if self._stopped():
                break
            self._progress(
                "inspect_vi_folder",
                index + 1,
                len(vi_paths),
                vi_path,
                stage="extract",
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
            safe_stem = re.sub(
                r"[^A-Za-z0-9_-]+",
                "_",
                vi_path.stem,
            ).strip("_") or "vi"
            record_path = records_dir / "{:05d}_{}.json".format(
                index + 1,
                safe_stem,
            )
            record_path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            summary = {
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
            summaries.append(summary)
            if result.get("ok"):
                parse_requests.append(
                    SubVIParseRequest(
                        context=AgentTaskContext(
                            run_id=stamp,
                            task_id="{:05d}-{}".format(index + 1, safe_stem),
                            output_root=str(batch_dir / "agents"),
                            execution_mode="auto",
                        ),
                        vi_path=str(vi_path),
                        extraction_artifact=ArtifactRef.from_path(
                            record_path,
                            schema="lv-trans.desktop.extract",
                        ),
                    )
                )

        coordinator = AgentCoordinator(batch_dir / "agents")
        parse_results, aggregate = coordinator.parse_subvis(
            parse_requests,
            stop_event=self._stop_event,
            execution_mode="auto",
            on_progress=lambda current, total, value: self._progress(
                "inspect_vi_folder",
                current,
                total,
                Path(value.vi_path),
                stage="parse",
                status=value.status.value,
            ),
        )
        parse_by_path = {
            _path_key(Path(value.vi_path)): value for value in parse_results
        }
        for summary in summaries:
            parsed = parse_by_path.get(_path_key(Path(summary["vi_path"])))
            if parsed is None:
                continue
            summary["agent_parse"] = {
                "status": parsed.status.value,
                "ast_ops": parsed.ast_operations,
                "dependencies": list(parsed.dependencies),
                "ir_hash": parsed.ir_hash,
                "ir_file": parsed.ir_artifact.path if parsed.ir_artifact else "",
                "summary_file": (
                    parsed.summary_artifact.path
                    if parsed.summary_artifact
                    else ""
                ),
                "diagnostics": [
                    diagnostic.message for diagnostic in parsed.diagnostics[:3]
                ],
            }
            if parsed.status.value != "succeeded":
                summary["degraded"] = bool(summary.get("ok"))

        parse_report_path = batch_dir / "agent_parse_report.json"
        parse_report_path.write_text(
            json.dumps(
                {
                    "aggregate": aggregate.to_dict(),
                    "results": [value.to_dict() for value in parse_results],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        succeeded = sum(1 for value in summaries if value.get("ok"))
        failed = sum(1 for value in summaries if not value.get("ok"))
        degraded = sum(
            1
            for value in summaries
            if value.get("ok") and value.get("degraded")
        )
        parse_failed = sum(
            1
            for value in parse_results
            if value.status.value not in {"succeeded", "canceled"}
        )
        report = {
            "tool": "inspect_vi_folder",
            "folder_path": str(folder),
            "recursive": recursive,
            "ok": failed == 0 and parse_failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0 or parse_failed > 0,
            "canceled": self._stopped() or aggregate.canceled > 0,
            "total_files": len(vi_paths),
            "processed_files": len(summaries),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "parse_failed": parse_failed,
            "parallelism": aggregate.usage.get("parallelism", {}),
            "agent_report_file": str(parse_report_path),
            "results": summaries,
            "batch_dir": str(batch_dir),
        }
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

    def _convert_vi(
        self,
        vi_path: Path,
        target: str,
        *,
        pseudo: str | None = None,
        subvi_info: str | None = None,
        sdk: SDKLibrary | None = None,
    ) -> Dict[str, Any]:
        normalized_target = target.strip().lower()
        if normalized_target not in {"python", "c"}:
            raise ValueError("target 必须是 python 或 c")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", vi_path.stem).strip("_") or "vi"
        output_dir = self.output_root / "{}_{}".format(safe_stem, stamp)
        advisor_client = BrokeredAdvisorClient(self._com_broker)
        pipeline = SingleVIPipeline(
            output_dir=output_dir,
            sdk=sdk or SDKLibrary(),
            agent=LvTransAgent(advisor_client),
            use_ai=False,
        )
        self._activate_client(advisor_client)
        try:
            result = pipeline.run(
                vi_path,
                use_fixture=False,
                pseudo=pseudo,
                subvi_info=subvi_info,
                run_exec=False,
                export_ir=True,
                emit_c=normalized_target == "c",
            )
        finally:
            self._release_client(advisor_client)
            advisor_client.close()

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
        records_dir = batch_dir / "extract"
        records_dir.mkdir(parents=True, exist_ok=True)
        vi_paths = self._folder_vi_paths(folder, recursive)
        extracted: List[tuple[Path, Dict[str, Any], Path]] = []
        parse_requests: List[SubVIParseRequest] = []

        for index, vi_path in enumerate(vi_paths):
            if self._stopped():
                break
            self._progress(
                "convert_vi_folder",
                index + 1,
                len(vi_paths),
                vi_path,
                stage="extract",
            )
            try:
                value = self._extract_vi_payload(vi_path, trim_source=False)
            except Exception as exc:
                value = {
                    "tool": "inspect_vi",
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "subvi_info": "",
                    "pseudo_code": "",
                    "errors": ["{}: {}".format(type(exc).__name__, exc)],
                    "error_codes": [],
                }
            safe_stem = re.sub(
                r"[^A-Za-z0-9_-]+",
                "_",
                vi_path.stem,
            ).strip("_") or "vi"
            record_path = records_dir / "{:05d}_{}.json".format(
                index + 1,
                safe_stem,
            )
            record_path.write_text(
                json.dumps(value, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            extracted.append((vi_path, value, record_path))
            if value.get("ok"):
                parse_requests.append(
                    SubVIParseRequest(
                        context=AgentTaskContext(
                            run_id=stamp,
                            task_id="{:05d}-{}".format(index + 1, safe_stem),
                            output_root=str(batch_dir / "agents"),
                            execution_mode="auto",
                        ),
                        vi_path=str(vi_path),
                        extraction_artifact=ArtifactRef.from_path(
                            record_path,
                            schema="lv-trans.desktop.extract",
                        ),
                    )
                )

        coordinator = AgentCoordinator(batch_dir / "agents")
        parse_results, aggregate = coordinator.parse_subvis(
            parse_requests,
            stop_event=self._stop_event,
            execution_mode="auto",
            on_progress=lambda current, total, value: self._progress(
                "convert_vi_folder",
                current,
                total,
                Path(value.vi_path),
                stage="parse",
                status=value.status.value,
            ),
        )
        parse_by_path = {
            _path_key(Path(value.vi_path)): value for value in parse_results
        }
        parse_report_path = batch_dir / "agent_parse_report.json"
        parse_report_path.write_text(
            json.dumps(
                {
                    "aggregate": aggregate.to_dict(),
                    "results": [value.to_dict() for value in parse_results],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

        shared_sdk = SDKLibrary()
        for vi_path, value, _record_path in extracted:
            if value.get("ok"):
                register_subvi_from_info(
                    shared_sdk,
                    str(vi_path),
                    str(value.get("subvi_info", "")),
                )

        results: List[Dict[str, Any]] = []
        for index, (vi_path, extracted_value, record_path) in enumerate(extracted):
            if self._stopped():
                break
            parsed = parse_by_path.get(_path_key(vi_path))
            parse_status = parsed.status.value if parsed is not None else "skipped"
            if not extracted_value.get("ok"):
                summary = {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "record_file": str(record_path),
                    "parse_status": parse_status,
                    "errors": list(extracted_value.get("errors", [])),
                    "warnings": [],
                }
            elif parsed is None or parsed.status.value != "succeeded":
                summary = {
                    "vi_path": str(vi_path),
                    "ok": False,
                    "degraded": False,
                    "record_file": str(record_path),
                    "parse_status": parse_status,
                    "errors": [
                        diagnostic.message
                        for diagnostic in (parsed.diagnostics if parsed else [])[:3]
                    ] or ["pure-Python parse did not complete"],
                    "warnings": [],
                }
            else:
                self._progress(
                    "convert_vi_folder",
                    index + 1,
                    len(extracted),
                    vi_path,
                    stage="generate",
                )
                try:
                    value = self._convert_vi(
                        vi_path,
                        normalized_target,
                        pseudo=str(extracted_value.get("pseudo_code", "")),
                        subvi_info=str(extracted_value.get("subvi_info", "")),
                        sdk=shared_sdk,
                    )
                    validation = value.get("validation", {})
                    summary = {
                        "vi_path": str(vi_path),
                        "ok": bool(value.get("ok")),
                        "degraded": bool(value.get("degraded")),
                        "ast_ops": value.get("ast_ops", 0),
                        "source_file": value.get("source_file", ""),
                        "output_dir": value.get("output_dir", ""),
                        "record_file": str(record_path),
                        "parse_status": parse_status,
                        "ir_hash": parsed.ir_hash,
                        "ir_file": parsed.ir_artifact.path if parsed.ir_artifact else "",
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
                        "record_file": str(record_path),
                        "parse_status": parse_status,
                        "errors": ["{}: {}".format(type(exc).__name__, exc)],
                        "warnings": [],
                    }
            results.append(summary)

        succeeded = sum(1 for value in results if value.get("ok"))
        degraded = sum(
            1
            for value in results
            if value.get("ok") and value.get("degraded")
        )
        failed = sum(1 for value in results if not value.get("ok"))
        report = {
            "tool": "convert_vi_folder",
            "folder_path": str(folder),
            "target": normalized_target,
            "recursive": recursive,
            "ok": failed == 0 and not self._stopped(),
            "degraded": degraded > 0 or failed > 0,
            "canceled": self._stopped() or aggregate.canceled > 0,
            "total_files": len(vi_paths),
            "processed_files": len(results),
            "succeeded": succeeded,
            "degraded_files": degraded,
            "failed": failed,
            "parallelism": aggregate.usage.get("parallelism", {}),
            "agent_report_file": str(parse_report_path),
            "results": results,
            "batch_dir": str(batch_dir),
        }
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


def _compact_model_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """Remove source-sized fields while preserving model-relevant facts."""

    if depth >= 5:
        return "[嵌套内容已压缩]"
    if isinstance(value, str):
        if key in {"generated_source", "pseudo_code", "subvi_info"}:
            return {
                "chars": len(value),
                "preview": _trim_text(value, 2400),
                "note": "完整内容保留在本地产物中，回答时请引用路径而非复述全文",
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
