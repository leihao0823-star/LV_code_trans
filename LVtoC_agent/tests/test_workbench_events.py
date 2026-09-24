import time

import pytest

from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.events import (
    CommittedEventHub,
    EventEnvelope,
    EventType,
    PAYLOAD_SPECS,
    TextBatchPolicy,
    apply_event,
    replay_events,
    sanitize_payload,
)
from lv_trans.workbench.models import EVENT_SCHEMA_VERSION, MAX_EVENT_PAYLOAD_BYTES

VALID_PAYLOADS = {
    EventType.run_created: {"request_id": "req-1"},
    EventType.run_status: {"status": "running", "phase": "parsing"},
    EventType.run_terminal: {"status": "completed", "error": ""},
    EventType.assistant_delta: {"text": "你好"},
    EventType.assistant_reasoning_delta: {"text": "思考"},
    EventType.tool_started: {"tool_call_id": "tc-1", "tool_name": "inspect_vi"},
    EventType.tool_progress: {"tool_call_id": "tc-1", "phase": "extracting"},
    EventType.tool_completed: {"tool_call_id": "tc-1", "ok": True},
    EventType.tool_failed: {"tool_call_id": "tc-1", "error": "失败"},
    EventType.approval_requested: {
        "approval_id": "ap-1",
        "kind": "operation",
        "tool_name": "convert_vi",
    },
    EventType.approval_resolved: {"approval_id": "ap-1", "decision": "approve"},
    EventType.attachment_prepared: {"attachment_id": "at-1", "name": "a.vi"},
    EventType.artifact_updated: {"artifact_id": "ar-1", "revision": 2},
    EventType.artifact_report_available: {"artifact_id": "ar-1"},
    EventType.run_cancel_requested: {"request_id": "req-1"},
    EventType.run_force_cancel_requested: {"request_id": "req-1"},
}


def _envelope(event_type, sequence, payload=None):
    return EventEnvelope(
        type=event_type,
        conversation_id="conv-1",
        request_id="req-1",
        sequence=sequence,
        timestamp="2026-09-23T10:00:00+00:00",
        payload=sanitize_payload(event_type, payload or VALID_PAYLOADS[event_type]),
    )


def test_payload_specs_cover_every_event_type():
    assert set(PAYLOAD_SPECS) == set(EventType)
    for spec in PAYLOAD_SPECS.values():
        assert spec, "每个事件类型都要有显式 payload 白名单"


def test_envelope_roundtrip_for_every_type():
    for sequence, event_type in enumerate(VALID_PAYLOADS, start=1):
        envelope = _envelope(event_type, sequence)
        restored = EventEnvelope.from_dict(envelope.to_dict())
        assert restored == envelope
        assert restored.to_dict() == envelope.to_dict()


def test_sanitize_rejects_unknown_field():
    with pytest.raises(WorkbenchError) as error:
        sanitize_payload(
            EventType.assistant_delta, {"text": "a", "extra": 1}
        )
    assert error.value.code == WorkbenchErrorCode.event_payload_invalid
    assert error.value.details["field"] == "extra"


def test_sanitize_rejects_missing_field():
    with pytest.raises(WorkbenchError) as error:
        sanitize_payload(EventType.tool_started, {"tool_call_id": "tc"})
    assert error.value.code == WorkbenchErrorCode.event_payload_invalid
    assert error.value.details["field"] == "tool_name"


def test_sanitize_rejects_wrong_types():
    for payload in (
        {"ok": 1},  # int 不是 bool
        {"text": 3},
        {"revision": True},  # bool 不是 int
    ):
        with pytest.raises(WorkbenchError):
            sanitize_payload(EventType.tool_completed if "ok" in payload else EventType.artifact_updated if "revision" in payload else EventType.assistant_delta, payload)
    with pytest.raises(WorkbenchError):
        sanitize_payload(EventType.assistant_delta, "不是对象")


def test_sanitize_rejects_unserializable_values():
    with pytest.raises(WorkbenchError) as error:
        sanitize_payload(EventType.assistant_delta, {"text": "孤立代理\ud800"})
    assert error.value.code == WorkbenchErrorCode.event_payload_invalid


def test_sanitize_rejects_oversized_payload():
    with pytest.raises(WorkbenchError) as error:
        sanitize_payload(EventType.assistant_delta, {"text": "x" * (MAX_EVENT_PAYLOAD_BYTES + 1)})
    assert error.value.code == WorkbenchErrorCode.event_too_large


def test_from_dict_rejects_envelope_violations():
    good = _envelope(EventType.run_created, 1).to_dict()

    def _broken(**overrides):
        data = dict(good)
        for key, value in overrides.items():
            if value is ...:
                data.pop(key)
            else:
                data[key] = value
        return data

    for data in (
        _broken(schema_version=2),
        _broken(type="no.such.event"),
        _broken(type=123),
        _broken(conversation_id=""),
        _broken(request_id=None),
        _broken(sequence=-1),
        _broken(sequence=True),
        _broken(sequence="1"),
        _broken(timestamp="不是时间"),
        _broken(extra=1),  # envelope 级未知字段
        _broken(schema_version=...),
        "not-a-dict",
    ):
        with pytest.raises(WorkbenchError) as error:
            EventEnvelope.from_dict(data)
        assert error.value.code == WorkbenchErrorCode.invalid_event


def test_schema_version_is_one():
    assert EVENT_SCHEMA_VERSION == 1
    envelope = _envelope(EventType.run_created, 1)
    assert envelope.to_dict()["schema_version"] == 1


# -- reducer ------------------------------------------------------------------


def _sample_sequence():
    return [
        _envelope(EventType.run_created, 1),
        _envelope(EventType.run_status, 2, {"status": "running", "phase": ""}),
        _envelope(EventType.assistant_reasoning_delta, 3, {"text": "推理"}),
        _envelope(EventType.assistant_delta, 4, {"text": "第一段"}),
        _envelope(EventType.tool_started, 5, {"tool_call_id": "tc-1", "tool_name": "inspect_vi"}),
        _envelope(EventType.tool_progress, 6, {"tool_call_id": "tc-1", "phase": "extracting"}),
        _envelope(EventType.tool_completed, 7, {"tool_call_id": "tc-1", "ok": True}),
        _envelope(EventType.assistant_delta, 8, {"text": "第二段"}),
        _envelope(EventType.run_terminal, 9, {"status": "completed", "error": ""}),
    ]


def test_reducer_accumulates_text_tools_and_terminal():
    projection = replay_events(_sample_sequence())
    assert projection["text"] == "第一段第二段"
    assert projection["reasoning"] == "推理"
    assert projection["tools"] == [
        {
            "tool_call_id": "tc-1",
            "tool_name": "inspect_vi",
            "status": "completed",
            "phase": "extracting",
            "ok": True,
        }
    ]
    assert projection["terminal"] is True
    assert projection["status"] == "completed"
    assert projection["last_sequence"] == 9


def test_reducer_is_deterministic_and_pure():
    envelopes = _sample_sequence()
    first = replay_events(envelopes)
    second = replay_events(envelopes)
    assert first == second

    projection = {}
    for envelope in envelopes:
        projection = apply_event(projection, envelope)
    assert projection == first


def test_reducer_tracks_approval_and_cancel():
    envelopes = [
        _envelope(EventType.run_created, 1),
        _envelope(EventType.run_status, 2, {"status": "awaiting_approval", "phase": ""}),
        _envelope(EventType.approval_requested, 3, {"approval_id": "ap-1", "kind": "operation", "tool_name": "convert_vi"}),
        _envelope(EventType.approval_resolved, 4, {"approval_id": "ap-1", "decision": "approve"}),
        _envelope(EventType.run_cancel_requested, 5, {"request_id": "req-1"}),
        _envelope(EventType.artifact_report_available, 6, {"artifact_id": "ar-1"}),
        _envelope(EventType.artifact_updated, 7, {"artifact_id": "ar-1", "revision": 3}),
    ]
    projection = replay_events(envelopes)
    assert projection["pending_approval"] is None
    assert projection["cancel_requested"] is True
    assert projection["artifact_ids"] == ["ar-1"]


# -- hub ----------------------------------------------------------------------


def test_hub_preserves_publish_order_per_subscription():
    hub = CommittedEventHub()
    subscription = hub.subscribe(maxsize=16)
    envelopes = _sample_sequence()
    for envelope in envelopes:
        hub.publish(envelope)
    drained = subscription.drain()
    assert [item.sequence for item in drained] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert not subscription.closed.is_set()


def test_hub_closes_subscription_when_queue_is_full():
    hub = CommittedEventHub()
    small = hub.subscribe(maxsize=2)
    large = hub.subscribe(maxsize=16)
    for envelope in _sample_sequence():
        hub.publish(envelope)
    assert small.closed.is_set()
    assert len(small.drain()) == 2  # 满之前排队的事件仍在
    assert not large.closed.is_set()
    assert len(large.drain()) == 9


def test_hub_close_all_marks_subscriptions():
    hub = CommittedEventHub()
    subscription = hub.subscribe()
    hub.close_all()
    assert subscription.closed.is_set()
    hub.publish(_envelope(EventType.run_created, 1))
    assert subscription.drain() == []


# -- text batching ------------------------------------------------------------


def test_text_batch_policy_flushes_on_size_interval_or_empty():
    policy = TextBatchPolicy(max_bytes=8, max_interval_seconds=0.05)
    assert policy.should_flush("", 0.0, 10.0) is False  # 无待发文本
    assert policy.should_flush("abcdefgh", 0.0, 0.0) is True  # 达到字节上限
    assert policy.should_flush("abc", 0.0, 0.06) is True  # 达到时间间隔
    assert policy.should_flush("abc", 0.0, 0.01) is False
    assert TextBatchPolicy().max_bytes == 8 * 1024
    assert TextBatchPolicy().max_interval_seconds == 0.05
