"""WorkbenchService：唯一应用 facade（设计 §3）。

D2 装配 D1 store/repo 与 execution/approval/grant/picker 服务；D3 补充
artifacts/settings 与 §7.4 一致性流入口。模型客户端、工具 registry、
调度器、picker runner 与 secret store 全部依赖注入（生产接线在 D5
launcher，本版不做 COM/真实模型/Tk/DPAPI）。断开 SSE、切换会话或关闭
浏览器都不触发取消——取消只能来自显式 cancel 调用（§4.5）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..agent.intent import project_analysis_history

from .approvals import ApprovalDecision, ApprovalService, ApprovalSnapshot
from .artifacts import ArtifactPreview, ArtifactRecord, ArtifactService
from .authorization import (
    GrantRecord,
    GrantService,
    PathValidator,
)
from .conversations import ConversationRepository
from .errors import WorkbenchError, WorkbenchErrorCode
from .events import CommittedEventHub, EventEnvelope, EventSubscription
from .execution import (
    CancelHooks,
    ExecutionEngine,
    ForceChallenge,
    ShutdownSummary,
    ToolExecutionContext,
)
from .models import (
    ConversationState,
    ConversationSummary,
    MessageKind,
    MessageRecord,
    MessageRole,
    RunRecord,
)
from .picker import NativePickerService, PickerResult
from .runs import RunCommitter, RunRepository
from .settings import SettingsService, SettingsSnapshot
from .sse import RunStreamCoordinator, RunStreamSession
from .store import WorkbenchStore


def _missing_client_factory() -> Any:
    raise WorkbenchError(
        WorkbenchErrorCode.internal,
        "未注入模型客户端工厂（D2 首版仅支持 fake/注入客户端）",
    )


def _missing_registry_factory() -> Any:
    raise WorkbenchError(
        WorkbenchErrorCode.internal,
        "未注入工具 registry 工厂（D2 首版仅支持 fake/注入 registry）",
    )


def _refuse_dialog_runner(request: Any) -> Optional[str]:
    raise WorkbenchError(
        WorkbenchErrorCode.picker_failed,
        "未注入 native picker runner（D5 launcher 接线）",
    )


def compute_request_digest(
    user_text: str, config_summary: Optional[Dict[str, Any]] = None
) -> str:
    """规范化请求摘要（§4.1 幂等键配对）：键排序 + 紧凑 JSON 的 sha256。"""

    canonical = json.dumps(
        {"text": str(user_text), "config": config_summary or {}},
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


ATTACHMENT_GRANT_PURPOSE = "composer-attachment"
CONVERSION_TARGET_GRANT_PURPOSE = "conversion-target"


def _merge_unique(existing: Tuple[str, ...], extra: List[str]) -> List[str]:
    """大小写不敏感去重合并，保持既有顺序在前（旧链 add_unique 等价）。"""

    merged = [str(value) for value in existing]
    seen = {value.casefold() for value in merged}
    for value in extra:
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            merged.append(value)
    return merged


def _project_model_message(record: MessageRecord) -> Optional[Dict[str, Any]]:
    payload = record.payload if isinstance(record.payload, dict) else {}
    if record.kind == MessageKind.tool_memory.value:
        entry: Dict[str, Any] = {
            "role": record.role or MessageRole.system.value,
            "content": str(payload.get("content") or ""),
            "kind": MessageKind.tool_memory.value,
        }
        for key, value in payload.items():
            if key not in ("role", "kind"):
                entry[key] = deepcopy(value)
        return entry
    content = str(payload.get("content") or "")
    if record.role == MessageRole.assistant.value and not content:
        return None
    entry = {"role": record.role, "content": content}
    if payload.get("quoted_message") is not None:
        entry["quoted_message"] = deepcopy(payload["quoted_message"])
    return entry


def project_model_request(
    records: List[MessageRecord], user_text: str, quoted_message: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """把落库消息投影为一次 provider 请求（旧链 project_request_history 等价）。

    - tool_memory 消息按字段整体带出（client 的 authorize_from_messages
      依赖它重建子 VI 发现索引），字段深拷贝——调用方改写消息列表中的
      嵌套结构不会污染投影（旧链等价行为）；
    - 空 assistant 占位（canceled/failed 无正文）不进请求；
    - 本轮用户消息追加在末尾。
    """

    projected: List[Dict[str, Any]] = []
    latest_memory: Dict[str, MessageRecord] = {}
    for record in records:
        if record.kind != MessageKind.tool_memory.value:
            continue
        key = str(record.payload.get("memory_key") or "")
        if key:
            previous = latest_memory.get(key)
            if previous is None or record.ordinal > previous.ordinal:
                latest_memory[key] = record
    for record in records:
        if record.kind == MessageKind.tool_memory.value:
            payload = record.payload if isinstance(record.payload, dict) else {}
            key = str(payload.get("memory_key") or "")
            if key and latest_memory.get(key) is not record:
                continue
        entry = _project_model_message(record)
        if entry is not None:
            projected.append(entry)
    current = {"role": MessageRole.user.value, "content": str(user_text)}
    if quoted_message is not None:
        current["quoted_message"] = deepcopy(quoted_message)
    projected.append(current)
    return project_analysis_history(projected)


def _project_model_request_pages(
    pages: Iterable[List[MessageRecord]], user_text: str,
    quoted_message: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Consume repository pages once, retaining only winning keyed raw memories.

    Repository ordinals are unique. Output remains complete and may be O(N);
    raw history is bounded by one page plus one record per memory key.
    """
    projected: Dict[int, Optional[Dict[str, Any]]] = {}
    latest: Dict[str, Tuple[int, MessageRecord]] = {}
    position = 0
    for page in pages:
        for record in page:
            key = (str(record.payload.get("memory_key") or "")
                   if record.kind == MessageKind.tool_memory.value else "")
            if key:
                previous = latest.get(key)
                if previous is None or record.ordinal > previous[1].ordinal:
                    if previous is not None:
                        del projected[previous[0]]
                    latest[key] = (position, record)
                    projected[position] = None
            else:
                entry = _project_model_message(record)
                if entry is not None:
                    projected[position] = entry
            position += 1
        # Release loop-local aliases before the repository allocates its next page.
        record = previous = None
        del page
    # Updating existing placeholders preserves the winners' original order.
    for index, record in latest.values():
        projected[index] = _project_model_message(record)
    return project_analysis_history(
        list(projected.values()) + project_model_request([], user_text, quoted_message))


class WorkbenchService:
    """应用 facade：所有入口（未来的 API 路由）只调用这里，不直接碰底层。"""

    def __init__(
        self,
        *,
        store: Any,
        conversations: ConversationRepository,
        runs: RunRepository,
        run_committer: RunCommitter,
        hub: CommittedEventHub,
        approvals: ApprovalService,
        grants: GrantService,
        picker: NativePickerService,
        engine: ExecutionEngine,
        launch_session: str,
        interrupted_runs: Tuple[str, ...] = (),
        artifacts: Optional[ArtifactService] = None,
        settings: Optional[SettingsService] = None,
        streams: Optional[RunStreamCoordinator] = None,
        storage=None,
    ) -> None:
        self._store = store
        self.conversations = conversations
        self.runs = runs
        self._committer = run_committer
        self._hub = hub
        self.approvals = approvals
        self.grants = grants
        self.picker = picker
        self.engine = engine
        self.launch_session = launch_session
        self.interrupted_runs = interrupted_runs
        self.artifacts = artifacts or ArtifactService(store)
        self.settings = settings or SettingsService(store)
        self.streams = streams or RunStreamCoordinator(hub=hub, runs=runs)
        self._closed = False
        self.storage = storage
        from .run_application import RunApplicationService
        self.run_application = RunApplicationService(self)
        from .projects import WorkspaceProjects
        self.projects = WorkspaceProjects(self)

    # -- 装配 ------------------------------------------------------------------

    @classmethod
    def open(
        cls,
        db_path: Path,
        *,
        launch_session: str,
        client_factory: Optional[Callable[[], Any]] = None,
        registry_factory: Optional[Callable[[], Any]] = None,
        scheduler_factory: Optional[Callable[[], Any]] = None,
        dialog_runner: Optional[Callable[[Any], Optional[str]]] = None,
        hooks_factory: Optional[Callable[[Any], CancelHooks]] = None,
        validator: Optional[PathValidator] = None,
        secret_store: Optional[Any] = None,
        conversion_env: Optional[Dict[str, str]] = None,
        publication_factory: Optional[Callable[[ToolExecutionContext], Any]] = None,
        diagnostic_history: tuple = (),
        storage=None,
        finite_budget_profile=None,
    ) -> "WorkbenchService":
        from ..desktop.controller import DesktopRequestScheduler

        if not launch_session:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "必须提供 launch session 标识"
            )
        # 未返回 facade 前，launcher 无法访问内部 store；装配失败须在这里回收。
        # 外部 scheduler_factory 的资源仍归调用方，不在失败路径夺取其所有权。
        with ExitStack() as cleanup:
            def register_cleanup(callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
                def release(exc_type: Any, exc: Any, traceback: Any) -> None:
                    try:
                        callback(*args, **kwargs)
                    except Exception:
                        if exc is None:
                            raise
                        # 保留装配原始异常，同时记录回收失败；后续资源仍继续释放。
                        logging.getLogger(__name__).exception("WorkbenchService.open cleanup failed")
                cleanup.push(release)

            store = WorkbenchStore(db_path)
            register_cleanup(store.close)
            conversations = ConversationRepository(store)
            runs = RunRepository(store)
            hub = CommittedEventHub()
            committer = RunCommitter(runs, hub)
            approvals = ApprovalService(launch_session=launch_session)
            register_cleanup(approvals.release_all, "shutdown")
            path_validator = validator or PathValidator()
            grants = GrantService(
                launch_session=launch_session, validator=path_validator
            )
            picker = NativePickerService(
                dialog_runner or _refuse_dialog_runner,
                grants=grants,
                launch_session=launch_session,
                validator=path_validator,
            )
            register_cleanup(picker.close)
            scheduler = (
                scheduler_factory
                or (lambda: DesktopRequestScheduler(max_concurrent=3))
            )()
            if scheduler_factory is None:
                register_cleanup(scheduler.close, wait=True)
            artifacts = ArtifactService(store, publication_requests={} if publication_factory is not None else None,
                                        diagnostic_history=diagnostic_history, storage=storage)
            engine = ExecutionEngine(
                run_committer=committer,
                run_repository=runs,
                conversations=conversations,
                approvals=approvals,
                scheduler=scheduler,
                client_factory=client_factory or _missing_client_factory,
                registry_factory=registry_factory or _missing_registry_factory,
                hooks_factory=hooks_factory,
                artifacts=artifacts,
                storage=storage,
                publication_factory=publication_factory,
                finite_budget_profile=finite_budget_profile,
            )
            # 尚未发布的 engine 没有 run/worker；不能调用 shutdown，因为它
            # 会 close 注入的 scheduler。picker/审批/store 与自建 scheduler
            # 已分别注册清理，engine 本身只持内存状态。
            # §4.1：重启后发现的 queued/非终态 run 标 interrupted，不自动重跑。
            interrupted = tuple(runs.interrupt_stale_runs())
            service = cls(
                store=store,
                conversations=conversations,
                runs=runs,
                run_committer=committer,
                hub=hub,
                approvals=approvals,
                grants=grants,
                picker=picker,
                engine=engine,
                launch_session=launch_session,
                interrupted_runs=interrupted,
                artifacts=artifacts,
                storage=storage,
                settings=SettingsService(
                    store, secret_store=secret_store, conversion_env=conversion_env
                ),
            )
            cleanup.pop_all()
            return service

    # -- 会话 ------------------------------------------------------------------

    def create_conversation(self, title: str = "新对话") -> ConversationSummary:
        return self.conversations.create(title)

    def _storage_service(self):
        if self.storage is None:
            raise WorkbenchError(WorkbenchErrorCode.forbidden, "当前运行未启用受管存储")
        return self.storage

    def storage_snapshot(self) -> dict:
        return self._storage_service().snapshot()

    def clean_storage(self) -> dict:
        return self._storage_service().collect(clear=True)

    def update_storage_policy(self, values: dict, expected_revision: int) -> dict:
        return self._storage_service().update_policy(values, expected_revision)

    def retain_artifact(self, conversation_id: str, request_id: str, artifact_id: str, *, retained: bool = True) -> dict:
        record = self.get_artifact(conversation_id, request_id, artifact_id)
        self.artifacts.set_retained(record, retained=retained)
        return self.get_artifact(conversation_id, request_id, artifact_id).to_dto()

    def list_conversations(
        self, *, limit: int = 50, cursor: Optional[str] = None
    ) -> Tuple[List[ConversationSummary], Optional[str]]:
        return self.conversations.list_conversations(limit=limit, cursor=cursor)

    def get_conversation(self, conversation_id: str) -> Optional[ConversationSummary]:
        summary = self.conversations.get(conversation_id)
        # 仓储层 get() 刻意保留软删行供审计/恢复（conversations 测试契约）；
        # API 语义边界不同：已删除会话对外不可见，路由据此返回 404。
        if summary is not None and summary.deleted:
            return None
        return summary

    def conversation_activity(
        self, conversation_ids: Sequence[str]
    ) -> Dict[str, Dict[str, Any]]:
        active = self.runs.active_run_summaries(conversation_ids)
        # In-memory approvals are authoritative for this launch. A durable
        # projection may still mention an approval released on restart/cancel.
        pending = {
            (item.conversation_id, item.request_id)
            for item in self.approvals.list_pending()
        }
        return {
            conversation_id: {
                "active_run": active.get(conversation_id),
                "has_pending_approval": (
                    conversation_id in active
                    and (conversation_id, active[conversation_id]["request_id"]) in pending
                ),
            }
            for conversation_id in conversation_ids
        }

    def _require_visible_conversation(self, conversation_id: str) -> None:
        if self.get_conversation(conversation_id) is None:
            raise WorkbenchError(
                WorkbenchErrorCode.conversation_not_found, "会话不存在或已删除"
            )

    def rename_conversation(
        self, conversation_id: str, title: str, expected_revision: int
    ) -> ConversationSummary:
        return self.conversations.rename(conversation_id, title, expected_revision)

    def delete_conversation(self, conversation_id: str, expected_revision: int) -> None:
        self.conversations.delete(conversation_id, expected_revision)

    def get_conversation_state(self, conversation_id: str) -> Optional[ConversationState]:
        state = self.conversations.get_state(conversation_id)
        if state is not None and getattr(self.artifacts, 'publication_requests', None) is not None:
            from dataclasses import replace
            state = replace(state, draft_quote=self._project_publication_quote(
                conversation_id, state.draft_quote))
        return state

    def save_conversation_state(
        self, conversation_id: str, expected_revision: int, state: ConversationState
    ) -> ConversationState:
        return self.conversations.save_state(conversation_id, expected_revision, state)

    def list_message_page(
        self,
        conversation_id: str,
        *,
        after_ordinal: Optional[int] = None,
        before_ordinal: Optional[int] = None,
        latest: bool = False,
        limit: int = 200,
    ) -> Tuple[List[MessageRecord], Optional[int], Optional[int]]:
        records, next_after, next_before = self.conversations.list_message_page(
            conversation_id, after_ordinal=after_ordinal,
            before_ordinal=before_ordinal, latest=latest, limit=limit,
        )
        return self._project_publication_messages(records), next_after, next_before

    def list_messages(
        self, conversation_id: str, *, after_ordinal: int = 0, limit: int = 200
    ) -> List[MessageRecord]:
        records = self.conversations.list_messages(
            conversation_id, after_ordinal=after_ordinal, limit=limit
        )
        return self._project_publication_messages(records)

    def get_message(self, conversation_id, message_id):
        record = self.conversations.get_message(conversation_id, message_id)
        return None if record is None else self._project_publication_messages([record])[0]

    def _project_publication_quote(self, conversation_id, quote):
        if getattr(self.artifacts, 'publication_requests', None) is None or quote is None:
            return quote
        from ..common.message_quotes import bounded_message_quote
        if not isinstance(quote, dict):
            return None
        source = self.conversations.get_message(conversation_id, quote.get('source_message_id'))
        if source is None or source.kind != MessageKind.message.value:
            return None
        if source.role == MessageRole.user.value:
            text = str(source.payload.get('content') or '')
        else:
            publication = getattr(self.artifacts, 'publication_requests', None).get(source.request_id)
            text, unused = self._publication_display(publication)
        return bounded_message_quote(source.id, source.role, text)

    def _project_publication_messages(self, records):
        publications = getattr(self.artifacts, 'publication_requests', None)
        if publications is None:
            return records
        from dataclasses import replace
        projected = []
        for record in records:
            if record.role == MessageRole.user.value:
                body = dict(record.payload)
                if 'quoted_message' in body:
                    body['quoted_message'] = self._project_publication_quote(
                        record.conversation_id, body['quoted_message'])
                projected.append(replace(record, payload=body))
                continue
            publication = publications.get(record.request_id)
            text, unused = self._publication_display(publication)
            status = record.payload.get('status', '')
            if status not in ('', 'completed', 'failed', 'canceled', 'interrupted'):
                status = 'not_verified'
            projected.append(replace(record, payload={'content': text,
                'status': status, 'delivery_view': True}))
        return projected

    # -- run --------------------------------------------------------------------

    def send_message(
        self,
        conversation_id: str,
        text: str,
        *,
        idempotency_key: str = "",
        config_summary: Optional[Dict[str, Any]] = None,
        messages: Optional[List[Dict[str, Any]]] = None,
        skill_ids: Sequence[str] = (),
        attachment_grant_ids: Sequence[str] = (),
        target_grant_id: Optional[str] = None,
        quote_message_id: Optional[str] = None,
    ) -> RunRecord:
        record = self.run_application.submit(
            conversation_id, text, idempotency_key=idempotency_key,
            config_summary=config_summary, messages=messages, skill_ids=skill_ids,
            attachment_grant_ids=attachment_grant_ids, target_grant_id=target_grant_id,
            quote_message_id=quote_message_id,
        )
        return self._project_publication_run(record)

    def get_run(self, conversation_id: str, request_id: str) -> RunRecord:
        return self._project_publication_run(self._run_for_conversation(conversation_id, request_id))

    def _run_for_conversation(self, conversation_id: str, request_id: str) -> RunRecord:
        self._require_visible_conversation(conversation_id)
        record = self.runs.get_run(request_id)
        if record is None or record.conversation_id != conversation_id:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在或不属于该会话",
                details={"request_id": request_id, "conversation_id": conversation_id},
            )
        return record

    def get_run_diagnostics(self, conversation_id: str, request_id: str) -> Dict[str, Any]:
        self._run_for_conversation(conversation_id, request_id)
        return dict(self.artifacts.run_diagnostics(request_id, conversation_id=conversation_id),
                    conversation_id=conversation_id, request_id=request_id)

    def stage_choices(self, conversation_id: str, request_id: str) -> Dict[str, Any]:
        self._run_for_conversation(conversation_id, request_id)
        selection = self.engine.stage_selection(request_id)
        return dict(conversation_id=conversation_id, request_id=request_id,
                    items=selection.snapshot() if selection is not None else [],
                    wait_seconds=self.engine._stage_selection_policy.wait_seconds)

    def select_stage(self, conversation_id: str, request_id: str, ticket: str, key: str) -> Dict[str, Any]:
        from ..application.stage_selection import StageSelectionError
        self._run_for_conversation(conversation_id, request_id)
        selection = self.engine.stage_selection(request_id)
        if selection is None:
            raise WorkbenchError(WorkbenchErrorCode.invalid_transition, 'stage_material_not_available')
        try:
            return selection.submit(ticket, key)
        except StageSelectionError as error:
            raise WorkbenchError(WorkbenchErrorCode.invalid_transition, str(error)) from error

    @staticmethod
    def _publication_display(publication):
        if publication is None:
            return 'Legacy run requires publication verification.', []
        try:
            return publication.summary_text(), [item['artifact_id'] for item in publication.list_artifacts()]
        except Exception:
            return 'Delivery: blocked. Current publication check unavailable.', []

    def _project_publication_run(self, record):
        publications = getattr(self.artifacts, 'publication_requests', None)
        if publications is not None and record is not None:
            if record.request_id in getattr(self.artifacts, '_event_owned_requests', set()):
                # Already safe, canonical event history. Do not inject current
                # qualification into an unchanged UI watermark.
                return record
            from dataclasses import replace
            from .models import RunPhase, RunStatus, TERMINAL_RUN_STATUSES
            # Even during factory initialization, a same-H snapshot cannot
            # depend on a changing root registry or current qualifications.
            text, artifacts = self._publication_display(None)
            projection = dict(
                status=record.status if record.status in {item.value for item in RunStatus} else 'interrupted',
                phase=record.phase if record.phase in {item.value for item in RunPhase} else '',
                error='Execution requires current publication verification.' if record.projection.get('error') else '',
                text=text if record.projection.get('text') else '', reasoning='',
                tools=[], attachments=[], pending_approval=None,
                artifact_ids=artifacts, last_sequence=record.last_sequence,
                cancel_requested=record.status in ('canceling', 'canceled'),
                force_cancel_requested=False,
                terminal=record.status in {item.value for item in TERMINAL_RUN_STATUSES})
            record = replace(record, projection=projection)
        return record

    def get_run_user_message(
        self, conversation_id: str, request_id: str
    ) -> Optional[MessageRecord]:
        self._require_visible_conversation(conversation_id)
        self.get_run(conversation_id, request_id)
        record = self.conversations.get_user_message(conversation_id, request_id)
        return None if record is None else self._project_publication_messages([record])[0]

    def get_run_by_idempotency_key(
        self, conversation_id: str, idempotency_key: str
    ) -> Optional[RunRecord]:
        self._require_visible_conversation(conversation_id)
        if not idempotency_key or len(idempotency_key) > 128:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "幂等键不可为空或超过 128 字符"
            )
        return self._project_publication_run(
            self.runs.get_run_by_idempotency_key(conversation_id, idempotency_key))

    def list_active_runs(self, conversation_id: str) -> List[RunRecord]:
        return [self._project_publication_run(record)
                for record in self.runs.list_active_runs(conversation_id)]

    def get_run_events(
        self, conversation_id: str, request_id: str, *, after_sequence: int = 0
    ) -> List[EventEnvelope]:
        self.get_run(conversation_id, request_id)
        publications = getattr(self.artifacts, 'publication_requests', None)
        if publications is not None and request_id not in getattr(self.artifacts, '_event_owned_requests', set()):
            raise WorkbenchError(WorkbenchErrorCode.forbidden,
                                 '历史运行缺少当前发布保管绑定')
        return self.runs.load_events(request_id, after_sequence=after_sequence)

    def cancel_run(self, conversation_id: str, request_id: str) -> str:
        return self.engine.cancel(
            conversation_id=conversation_id, request_id=request_id
        )

    def issue_force_challenge(
        self, conversation_id: str, request_id: str
    ) -> ForceChallenge:
        return self.engine.issue_force_challenge(
            conversation_id=conversation_id, request_id=request_id
        )

    def consume_force_challenge(
        self,
        *,
        challenge_id: str,
        conversation_id: str,
        request_id: str,
        confirmed: bool,
    ) -> None:
        self.engine.consume_force_challenge(
            challenge_id=challenge_id,
            conversation_id=conversation_id,
            request_id=request_id,
            confirmed=confirmed,
        )

    def get_execution(self, request_id: str) -> Optional[ToolExecutionContext]:
        return self.engine.get_execution(request_id)

    # -- 审批 --------------------------------------------------------------------

    def pending_approvals(
        self, conversation_id: str, request_id: str
    ) -> List[ApprovalSnapshot]:
        self.get_run(conversation_id, request_id)
        return self.approvals.list_pending(request_id)

    def decide_approval(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        conversation_id: str,
        request_id: str,
    ) -> ApprovalSnapshot:
        return self.approvals.decide(
            approval_id,
            decision,
            launch_session=self.launch_session,
            conversation_id=conversation_id,
            request_id=request_id,
        )

    # -- picker / grants ------------------------------------------------------------

    def request_picker(
        self,
        *,
        kind: str,
        purpose: str,
        conversation_id: str,
        timeout_seconds: Optional[float] = None,
    ) -> PickerResult:
        return self.picker.request(
            kind=kind,
            purpose=purpose,
            conversation_id=conversation_id,
            launch_session=self.launch_session,
            timeout_seconds=timeout_seconds,
        )

    def serve_picker_one(self, *, timeout_seconds: Optional[float] = None) -> bool:
        """由主线程 picker loop 调用；D2 测试中由 fake 直接驱动。"""

        return self.picker.serve_one(timeout_seconds=timeout_seconds)

    def redeem_grant(
        self,
        grant_id: str,
        *,
        conversation_id: str,
        purpose: str,
    ) -> GrantRecord:
        return self.grants.redeem(
            grant_id,
            launch_session=self.launch_session,
            conversation_id=conversation_id,
            purpose=purpose,
        )

    def apply_grants_to_policy(
        self,
        conversation_id: str,
        *,
        attachment_grant_ids: Sequence[str] = (),
        target_grant_id: Optional[str] = None,
        selected_grants: Optional[List[GrantRecord]] = None,
    ) -> ConversationState:
        """消费 picker grant 并把 canonical 路径并入会话授权（§4.4→§7.2）。

        选择文件/文件夹本身即是显式授权动作（旧链语义延续）：grant 单次
        消费、失败如实上报；写入用有界 CAS 重试，避免并发草稿写把授权
        顶掉。转换目标必须是文件夹 grant。
        """

        if self.get_conversation(conversation_id) is None:
            raise WorkbenchError(
                WorkbenchErrorCode.conversation_not_found,
                "会话不存在",
                details={"conversation_id": conversation_id},
            )
        extra_paths: List[str] = []
        extra_folders: List[str] = []
        redeemed: List[GrantRecord] = []
        for raw_id in attachment_grant_ids:
            grant_id = str(raw_id)
            if not grant_id:
                continue
            record = self.redeem_grant(
                grant_id,
                conversation_id=conversation_id,
                purpose=ATTACHMENT_GRANT_PURPOSE,
            )
            redeemed.append(record)
            if record.kind == "folder":
                extra_folders.append(record.canonical_path)
            else:
                extra_paths.append(record.canonical_path)
        if target_grant_id:
            record = self.redeem_grant(
                str(target_grant_id),
                conversation_id=conversation_id,
                purpose=CONVERSION_TARGET_GRANT_PURPOSE,
            )
            if record.kind != "folder":
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument,
                    "转换目标必须是文件夹 grant",
                    details={"grant_id": str(target_grant_id)},
                )
            extra_folders.append(record.canonical_path)
            redeemed.append(record)
        if selected_grants is not None:
            selected_grants.extend(redeemed)
        if not extra_paths and not extra_folders:
            return self.conversations.get_state(conversation_id)
        stale: Optional[WorkbenchError] = None
        for _ in range(3):
            state = self.conversations.get_state(conversation_id)
            if state is None:
                raise WorkbenchError(
                    WorkbenchErrorCode.conversation_not_found,
                    "会话不存在",
                    details={"conversation_id": conversation_id},
                )
            merged_paths = _merge_unique(state.approved_vi_paths, extra_paths)
            merged_folders = _merge_unique(state.approved_vi_folders, extra_folders)
            if (
                tuple(merged_paths) == tuple(state.approved_vi_paths)
                and tuple(merged_folders) == tuple(state.approved_vi_folders)
            ):
                return state
            updated = ConversationState(
                **{
                    **state.__dict__,
                    "approved_vi_paths": tuple(merged_paths),
                    "approved_vi_folders": tuple(merged_folders),
                }
            )
            try:
                return self.conversations.save_state(
                    conversation_id, state.revision, updated
                )
            except WorkbenchError as error:
                if error.code is not WorkbenchErrorCode.stale_revision:
                    raise
                stale = error
        raise stale

    # -- 事件订阅与关闭 ---------------------------------------------------------------

    def open_run_stream(
        self,
        conversation_id: str,
        request_id: str,
        *,
        cursor: Optional[int] = None,
    ) -> RunStreamSession:
        """打开 §7.4 一致性流；断线只撤销订阅，绝不触发取消。"""

        publications = getattr(self.artifacts, 'publication_requests', None)
        if publications is not None and request_id not in getattr(self.artifacts, '_event_owned_requests', set()):
            raise WorkbenchError(WorkbenchErrorCode.forbidden,
                                 '历史运行缺少当前发布保管绑定')
        return self.streams.open(
            conversation_id, request_id, cursor=cursor
        )

    def subscribe_events(self) -> EventSubscription:
        return self._hub.subscribe()

    # -- artifacts / settings（§8、§7.2）---------------------------------------------

    def _artifact_for(
        self, conversation_id: str, request_id: str, artifact_id: str
    ) -> ArtifactRecord:
        self.get_run(conversation_id, request_id)
        record = (self.artifacts.get(artifact_id, request_id=request_id)
                  if getattr(self.artifacts, 'publication_requests', None) is not None else self.artifacts.get(artifact_id))
        if record.request_id != request_id:
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_not_found,
                "artifact 不存在或不属于该 run",
                details={
                    "artifact_id": artifact_id,
                    "request_id": request_id,
                },
            )
        return record

    def list_run_artifacts(
        self, conversation_id: str, request_id: str
    ) -> List[ArtifactRecord]:
        self.get_run(conversation_id, request_id)
        return self.artifacts.list_for_run(request_id)

    def get_artifact(
        self, conversation_id: str, request_id: str, artifact_id: str
    ) -> ArtifactRecord:
        return self._artifact_for(conversation_id, request_id, artifact_id)

    def preview_artifact(
        self, conversation_id: str, request_id: str, artifact_id: str
    ) -> ArtifactPreview:
        self._artifact_for(conversation_id, request_id, artifact_id)
        return (self.artifacts.preview(artifact_id, request_id=request_id)
                if getattr(self.artifacts, 'publication_requests', None) is not None else self.artifacts.preview(artifact_id))

    def reveal_artifact(
        self,
        conversation_id: str,
        request_id: str,
        artifact_id: str,
        *,
        adapter: Callable[[str], None],
    ) -> str:
        self._artifact_for(conversation_id, request_id, artifact_id)
        return (self.artifacts.reveal(artifact_id, adapter, request_id=request_id)
                if getattr(self.artifacts, 'publication_requests', None) is not None else self.artifacts.reveal(artifact_id, adapter))

    def get_settings(self, scope: str) -> SettingsSnapshot:
        return self.settings.get(scope)

    def update_settings(
        self, scope: str, expected_revision: int, fields: Dict[str, Any]
    ) -> SettingsSnapshot:
        return self.settings.update(scope, expected_revision, fields)

    def set_settings_secret(self, scope: str, value: str, expected_revision: Optional[int] = None) -> None:
        self.settings.set_secret(scope, value, expected_revision)

    def clear_settings_secret(self, scope: str, expected_revision: Optional[int] = None) -> None:
        self.settings.clear_secret(scope, expected_revision)

    def shutdown(self, *, wait_timeout: float = 10.0) -> ShutdownSummary:
        if self._closed:
            return ShutdownSummary(canceled=(), stuck=())
        self._closed = True
        summary = self.engine.shutdown(wait_timeout=wait_timeout)
        self.picker.close()
        self._hub.close_all()
        return summary

    def close(self) -> None:
        """立即关闭（异常路径）：不等待 worker，如实交还资源。"""

        if not self._closed:
            self.shutdown(wait_timeout=0.0)
        self.projects.close()
        self._store.close()
