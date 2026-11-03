"""授权模型：三道后端门禁的 scope 评估 + native picker grant（设计 §4.2/§4.4）。

grant 只在后端内存保存 canonical path 与指纹；redeem 在锁下原子消费并重验
路径（存在性/类型/reparse 变化）。scope 评估只看“已登记授权”，不伪造自动
授权——既有 DesktopToolRegistry 的自动授权策略经 legacy_policy 适配保持权威
（只迁职责不删门禁）。
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, Optional, Tuple

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import new_id

GRANT_TTL_SECONDS = 300.0
# A selected chat attachment remains pending while the user edits the message.
# It is still memory-only, scoped to this launch/conversation, and single-use.
SESSION_GRANT_PURPOSES = frozenset({"composer-attachment"})
GRANT_KINDS = frozenset({"file", "folder"})
MAX_PURPOSE_LENGTH = 64

AGENT_MODES = frozenset({"manual", "edit", "plan", "auto"})
CONVERSION_TARGETS = frozenset({"python", "c"})
CONVERSION_TOOLS = frozenset({"convert_vi"})
FOLDER_TOOLS = frozenset({"inspect_vi_folder"})
KNOWN_TOOLS = frozenset({"inspect_vi", "convert_vi", "inspect_vi_folder"})

_LEGACY_HINTS = frozenset({"allowed", "needs_approval", "denied"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def fingerprint_path(canonical: str) -> str:
    """大小写不敏感的路径身份指纹（Windows 语义；reparse/junction 体现为 canonical 变化）。"""

    return hashlib.sha256(canonical.strip().lower().encode("utf-8")).hexdigest()[:16]


# -- 路径校验 --------------------------------------------------------------


@dataclass(frozen=True)
class PathCheck:
    ok: bool
    canonical: str = ""
    fingerprint: str = ""
    reason: str = ""


class PathValidator:
    """可注入的 canonical 路径校验；默认本地 pathlib 实现（D5 可换 registry 适配）。"""

    def check(self, path: str, *, kind: str) -> PathCheck:
        if not isinstance(path, str) or not path:
            return PathCheck(ok=False, reason="not_found")
        try:
            resolved = Path(path).resolve(strict=True)
        except (OSError, RuntimeError):
            return PathCheck(ok=False, reason="not_found")
        canonical = str(resolved)
        if kind == "file" and not resolved.is_file():
            return PathCheck(ok=False, canonical=canonical, reason="kind_mismatch")
        if kind == "folder" and not resolved.is_dir():
            return PathCheck(ok=False, canonical=canonical, reason="kind_mismatch")
        return PathCheck(
            ok=True, canonical=canonical, fingerprint=fingerprint_path(canonical)
        )


# -- native picker grant（§4.4） --------------------------------------------


@dataclass(frozen=True)
class GrantRecord:
    grant_id: str
    launch_session: str
    conversation_id: str
    purpose: str
    kind: str
    display_name: str
    canonical_path: str
    fingerprint: str
    created_at: str
    expires_at: Optional[str]
    consumed_at: Optional[str] = None


@dataclass
class _Grant:
    record: GrantRecord

    @property
    def consumed(self) -> bool:
        return self.record.consumed_at is not None

    def mark_consumed(self, now_iso: str) -> None:
        self.record = GrantRecord(**{**self.record.__dict__, "consumed_at": now_iso})


class GrantService:
    """单次使用、绑定启动/会话/用途；聊天附件随启动有效，其他用途短时有效。"""

    def __init__(
        self,
        *,
        launch_session: str,
        validator: Optional[PathValidator] = None,
        ttl_seconds: float = GRANT_TTL_SECONDS,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._launch_session = launch_session
        self._validator = validator or PathValidator()
        self._ttl = timedelta(seconds=max(1.0, float(ttl_seconds)))
        self._now = now or _utcnow
        self._lock = threading.Lock()
        self._grants: Dict[str, _Grant] = {}

    def issue(
        self,
        *,
        conversation_id: str,
        purpose: str,
        kind: str,
        path: str,
        display_name: Optional[str] = None,
        launch_session: Optional[str] = None,
    ) -> GrantRecord:
        if kind not in GRANT_KINDS:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "grant kind 必须是 file/folder",
                details={"kind": str(kind)},
            )
        if not conversation_id or not purpose:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "grant 必须绑定会话与用途"
            )
        if len(purpose) > MAX_PURPOSE_LENGTH:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "grant purpose 过长"
            )
        check = self._validator.check(path, kind=kind)
        if not check.ok:
            raise WorkbenchError(
                WorkbenchErrorCode.path_invalid,
                "选择的路径不可用（{}）".format(check.reason),
                details={"kind": kind, "reason": check.reason},
            )
        now = self._now()
        name = display_name or PurePath(check.canonical).name or check.canonical
        record = GrantRecord(
            grant_id=new_id(),
            launch_session=launch_session or self._launch_session,
            conversation_id=conversation_id,
            purpose=purpose,
            kind=kind,
            display_name=name,
            canonical_path=check.canonical,
            fingerprint=check.fingerprint,
            created_at=now.isoformat(),
            expires_at=None if purpose in SESSION_GRANT_PURPOSES else (now + self._ttl).isoformat(),
        )
        with self._lock:
            self._grants[record.grant_id] = _Grant(record=record)
        return record

    def get(self, grant_id: str) -> Optional[GrantRecord]:
        with self._lock:
            grant = self._grants.get(grant_id)
            return GrantRecord(**grant.record.__dict__) if grant is not None else None

    def redeem(
        self,
        grant_id: str,
        *,
        launch_session: str,
        conversation_id: str,
        purpose: str,
    ) -> GrantRecord:
        """锁下原子消费；重复 redeem 不产生第二次授权（§4.4 规则 4）。"""

        with self._lock:
            grant = self._grants.get(grant_id)
            if (
                grant is None
                or launch_session != grant.record.launch_session
                or conversation_id != grant.record.conversation_id
                or purpose != grant.record.purpose
            ):
                # 身份不匹配按不存在处理，避免 grant 探测（§7.1 404 语义）。
                raise WorkbenchError(
                    WorkbenchErrorCode.grant_not_found,
                    "grant 不存在或不属于当前会话用途",
                    details={"grant_id": grant_id},
                )
            if grant.consumed:
                raise WorkbenchError(
                    WorkbenchErrorCode.grant_already_consumed,
                    "grant 已消费，不能重复授权",
                    details={"grant_id": grant_id},
                )
            now = self._now()
            if (grant.record.expires_at is not None
                    and datetime.fromisoformat(grant.record.expires_at) < now):
                raise WorkbenchError(
                    WorkbenchErrorCode.grant_expired,
                    "grant 已过期，需重新选择",
                    details={"grant_id": grant_id},
                )
            # 实际读取前的路径重验：reparse/junction 替换、类型变化都会改变结论。
            check = self._validator.check(
                grant.record.canonical_path, kind=grant.record.kind
            )
            if not check.ok or check.fingerprint != grant.record.fingerprint:
                grant.mark_consumed(now.isoformat())
                raise WorkbenchError(
                    WorkbenchErrorCode.grant_path_changed,
                    "路径已变化或不可用，需重新选择",
                    details={"grant_id": grant_id},
                )
            grant.mark_consumed(now.isoformat())
            return GrantRecord(**grant.record.__dict__)

    def purge_expired(self) -> int:
        now = self._now()
        removed = 0
        with self._lock:
            for grant_id in list(self._grants):
                grant = self._grants[grant_id]
                if (
                    grant.consumed
                    or (grant.record.expires_at is not None
                        and datetime.fromisoformat(grant.record.expires_at) < now)
                ):
                    del self._grants[grant_id]
                    removed += 1
        return removed


# -- 三道门禁的 scope 评估（§4.2） ------------------------------------------


@dataclass(frozen=True)
class PermissionScope:
    """一次 run 冻结的策略快照；审批发生与否不改这里的既定事实。"""

    agent_mode: str = "auto"
    vi_permission_mode: str = "ask"
    approved_vi_paths: Tuple[str, ...] = ()
    approved_vi_folders: Tuple[str, ...] = ()
    conversion_target: Optional[str] = None


@dataclass(frozen=True)
class ToolCheck:
    decision: str  # allowed / needs_approval / denied
    approval_kind: str = ""  # action / path（needs_approval 时有意义）
    reason: str = ""


class AuthorizationService:
    """scope 静态评估：未知工具拒绝、plan 不转换、folder 独立授权、目标需显式。"""

    def __init__(
        self,
        *,
        validator: Optional[PathValidator] = None,
        legacy_policy: Optional[Callable[[str, Dict[str, Any]], Optional[str]]] = None,
    ) -> None:
        self._validator = validator or PathValidator()
        self._legacy_policy = legacy_policy

    def evaluate(
        self, scope: PermissionScope, tool_name: str, arguments: Dict[str, Any]
    ) -> ToolCheck:
        if not isinstance(tool_name, str) or not tool_name:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "工具名必须是非空字符串"
            )
        arguments = arguments if isinstance(arguments, dict) else {}
        hint: Optional[str] = None
        if self._legacy_policy is not None:
            hint = self._legacy_policy(tool_name, arguments)
            if hint is not None and hint not in _LEGACY_HINTS:
                hint = None
        known = tool_name in KNOWN_TOOLS or hint is not None
        if not known:
            return ToolCheck(decision="denied", reason="unknown_tool")

        # 门禁 1：Agent 行为模式（plan 不转换；manual 按工具策略确认）。
        if tool_name in CONVERSION_TOOLS and scope.agent_mode == "plan":
            return ToolCheck(decision="denied", reason="plan_mode_no_conversion")
        if hint == "denied":
            return ToolCheck(decision="denied", reason="policy_denied")
        if scope.agent_mode == "manual" and tool_name in CONVERSION_TOOLS:
            return ToolCheck(
                decision="needs_approval", approval_kind="action", reason="manual_mode"
            )

        # 门禁 2：本轮转换意图（默认 target=None；模型参数不能创造授权）。
        # 转换目标与路径授权相互独立：路径已批准也不放过缺目标/错目标。
        if tool_name in CONVERSION_TOOLS:
            if scope.conversion_target is None:
                return ToolCheck(decision="denied", reason="target_required")
            requested = str(arguments.get("target") or "python")
            if requested != scope.conversion_target:
                return ToolCheck(decision="denied", reason="target_mismatch")

        # 门禁 3：VI 访问（folder 必须独立选择授权；ask 模式路径需审批）。
        if tool_name in FOLDER_TOOLS:
            folder = str(arguments.get("folder_path") or "")
            if folder and self._is_approved(folder, scope.approved_vi_folders):
                return ToolCheck(decision="allowed")
            return ToolCheck(decision="denied", reason="folder_requires_grant")
        vi_path = str(arguments.get("vi_path") or "")
        if vi_path:
            check = self._validator.check(vi_path, kind="file")
            if not check.ok or Path(check.canonical).suffix.lower() != ".vi":
                return ToolCheck(decision="denied", reason="vi_not_found")
            if self._is_approved(check.canonical, scope.approved_vi_paths):
                return ToolCheck(decision="allowed")
            if self._under_folder(check.canonical, scope.approved_vi_folders):
                return ToolCheck(decision="allowed")
            if scope.vi_permission_mode == "ask":
                return ToolCheck(
                    decision="needs_approval", approval_kind="path", reason="path_not_approved"
                )
            return ToolCheck(decision="denied", reason="path_not_approved")

        if hint == "needs_approval":
            return ToolCheck(
                decision="needs_approval", approval_kind="action", reason="policy_approval"
            )
        return ToolCheck(decision="allowed")

    def _is_approved(self, path: str, approved: Tuple[str, ...]) -> bool:
        target = fingerprint_path(path)
        return any(fingerprint_path(item) == target for item in approved)

    def _under_folder(self, canonical: str, folders: Tuple[str, ...]) -> bool:
        candidate = Path(canonical).as_posix().lower().rstrip("/") + "/"
        for folder in folders:
            prefix = Path(folder).as_posix().lower().rstrip("/") + "/"
            if prefix and candidate.startswith(prefix):
                return True
        return False
