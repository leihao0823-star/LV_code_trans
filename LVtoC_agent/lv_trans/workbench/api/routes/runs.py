"""runs 创建/查询/SSE/取消/强停（设计 §7.2、§7.3、§7.4）。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Iterator, Optional

from fastapi import APIRouter, Header, Query
from fastapi.responses import StreamingResponse

from ...errors import WorkbenchError, WorkbenchErrorCode
from ..schemas import (
    ForceCancelRequest,
    RunCreateRequest,
    RunResponse,
    RunSubmissionResponse,
)

SSE_MEDIA_TYPE = "text/event-stream"
HEARTBEAT_SECONDS = 15.0


def _parse_last_event_id(value: Optional[str]) -> Optional[int]:
    """SSE id 形如 ``<request_id>:<sequence>``；只接受序列部分。"""

    if not value:
        return None
    _, _, sequence = value.rpartition(":")
    if not sequence.isdigit():
        raise WorkbenchError(
            WorkbenchErrorCode.cursor_invalid, "Last-Event-ID 不是合法游标"
        )
    return int(sequence)


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    def _require_conversation(conversation_id: str) -> None:
        # §7.2 错误码契约：会话不存在优先 conversation_not_found，
        # 不与 run_not_found 混淆。
        if service.get_conversation(conversation_id) is None:
            raise WorkbenchError(
                WorkbenchErrorCode.conversation_not_found,
                "会话不存在",
                details={"conversation_id": conversation_id},
            )

    def _submission_response(record: Any) -> RunSubmissionResponse:
        user_message = service.get_run_user_message(record.conversation_id, record.request_id)
        return RunSubmissionResponse(
            **asdict(record),
            user_message=asdict(user_message) if user_message is not None else None,
        )

    @router.post("/conversations/{conversation_id}/runs", status_code=201, response_model_exclude_unset=True)
    def create_run(conversation_id: str, payload: RunCreateRequest) -> RunSubmissionResponse:
        _require_conversation(conversation_id)
        config = {"action": payload.action} if payload.action else {}
        record = service.send_message(
            conversation_id, payload.message,
            idempotency_key=payload.idempotency_key or "", config_summary=config,
            skill_ids=payload.skill_ids, attachment_grant_ids=payload.attachment_grant_ids,
            target_grant_id=payload.target, quote_message_id=payload.quote_message_id,
        )
        return _submission_response(record)

    # Static segment must precede request_id so a key lookup never resolves as
    # a run named "by-idempotency-key". Existing auth middleware applies.
    @router.get("/conversations/{conversation_id}/runs/by-idempotency-key", response_model_exclude_unset=True)
    def get_run_by_idempotency_key(
        conversation_id: str,
        idempotency_key: str = Query(..., min_length=1, max_length=128),
    ) -> Optional[RunSubmissionResponse]:
        record = service.get_run_by_idempotency_key(conversation_id, idempotency_key)
        return _submission_response(record) if record is not None else None

    @router.get("/conversations/{conversation_id}/runs/{request_id}", response_model_exclude_unset=True)
    def get_run(conversation_id: str, request_id: str) -> RunResponse:
        _require_conversation(conversation_id)
        record = service.get_run(conversation_id, request_id)
        payload = asdict(record)
        payload["high_water"] = record.last_sequence
        return RunResponse(**payload)

    @router.get(
        "/conversations/{conversation_id}/runs/{request_id}/events"
    )
    def stream_events(
        conversation_id: str,
        request_id: str,
        after: Optional[int] = Query(default=None, ge=0),
        last_event_id: Optional[str] = Header(default=None),
    ) -> StreamingResponse:
        _require_conversation(conversation_id)
        cursor = after if after is not None else _parse_last_event_id(last_event_id)
        state.stream_limiter.acquire()
        session = service.open_run_stream(
            conversation_id, request_id, cursor=cursor
        )

        def pump() -> Iterator[bytes]:
            # 同步生成器由 starlette 放入线程池迭代，不阻塞事件循环；
            # 断线只撤销订阅，run 继续执行（§7.4 规则 7）。
            try:
                for frame in session.initial_frames():
                    yield frame.encode(request_id)
                    if frame.kind in {"complete", "closed"}:
                        # 连接时 run 已 terminal：replay 以 complete 收尾，
                        # 直接关流（§7.4），否则退化为无限心跳、流不落闸。
                        return
                while True:
                    frame = session.next_frame(timeout=HEARTBEAT_SECONDS)
                    if frame is None:
                        yield b": keep-alive\r\n\r\n"
                        continue
                    yield frame.encode(request_id)
                    if frame.kind in {"complete", "closed"}:
                        return
            finally:
                session.close()
                state.stream_limiter.release()

        return StreamingResponse(
            pump(),
            media_type=SSE_MEDIA_TYPE,
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.post("/conversations/{conversation_id}/runs/{request_id}/cancel")
    def cancel_run(conversation_id: str, request_id: str) -> dict:
        status = service.cancel_run(conversation_id, request_id)
        return {"status": status}

    @router.post(
        "/conversations/{conversation_id}/runs/{request_id}/force-challenge"
    )
    def force_challenge(conversation_id: str, request_id: str) -> dict:
        challenge = service.issue_force_challenge(conversation_id, request_id)
        # expires_at 是单调钟内部值，不出 wire；短时有效性由消费端校验。
        return {
            "challenge_id": challenge.challenge_id,
            "issued_at": challenge.issued_at,
            "impact": challenge.impact,
        }

    @router.post(
        "/conversations/{conversation_id}/runs/{request_id}/force-cancel"
    )
    def force_cancel(
        conversation_id: str, request_id: str, payload: ForceCancelRequest
    ) -> dict:
        if not payload.confirmed:
            raise WorkbenchError(
                WorkbenchErrorCode.force_challenge_invalid,
                "强停必须显式确认（confirmed=true）",
            )
        service.consume_force_challenge(
            challenge_id=payload.challenge_id,
            conversation_id=conversation_id,
            request_id=request_id,
            confirmed=payload.confirmed,
        )
        return {"accepted": True}

    return router
