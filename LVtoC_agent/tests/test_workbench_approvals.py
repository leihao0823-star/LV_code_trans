"""ApprovalService / AuthorizationService / GrantService / NativePickerService
测试（设计 §11.2，§12 approvals/grants 行）。

全部 fake 驱动 + 临时文件：跨 c/r/session、TTL、重复/冲突决策、路径变化、
一次消费；凭据字段名拒绝；picker 取消/失败/关闭语义。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from lv_trans.workbench.approvals import (
    ApprovalDecision,
    ApprovalKind,
    ApprovalService,
)
from lv_trans.workbench.authorization import (
    AuthorizationService,
    GrantService,
    PathValidator,
    PermissionScope,
    fingerprint_path,
)
from lv_trans.workbench.errors import WorkbenchError
from lv_trans.workbench.picker import NativePickerService

SESSION = "launch-session-1"


# -- ApprovalService ------------------------------------------------------------


@pytest.fixture
def approvals():
    return ApprovalService(launch_session=SESSION)


def _create(approvals, **overrides):
    data = {
        "conversation_id": "c1",
        "request_id": "r1",
        "kind": ApprovalKind.path,
        "tool_name": "inspect_vi",
        "summary": {"vi_path": "C:/demo.vi", "action": "读取"},
    }
    data.update(overrides)
    return approvals.create(**data)


def test_approve_wait_and_idempotent_decision(approvals):
    snapshot = _create(approvals)
    assert snapshot.state == "pending"
    assert snapshot.summary == {"vi_path": "C:/demo.vi", "action": "读取"}

    results = []

    def waiter():
        results.append(approvals.wait(snapshot.approval_id))

    thread = threading.Thread(target=waiter)
    thread.start()
    resolved = approvals.decide(
        snapshot.approval_id,
        ApprovalDecision.approved,
        launch_session=SESSION,
        conversation_id="c1",
        request_id="r1",
    )
    thread.join(timeout=5)
    assert resolved.state == "approved"
    assert results[0].decision is ApprovalDecision.approved
    assert results[0].reason == "decision"
    # 重复同决策幂等。
    again = approvals.decide(
        snapshot.approval_id,
        ApprovalDecision.approved,
        launch_session=SESSION,
        conversation_id="c1",
        request_id="r1",
    )
    assert again.state == "approved"


def test_conflicting_decision_rejected(approvals):
    snapshot = _create(approvals)
    approvals.decide(
        snapshot.approval_id,
        ApprovalDecision.denied,
        launch_session=SESSION,
        conversation_id="c1",
        request_id="r1",
    )
    with pytest.raises(WorkbenchError) as exc_info:
        approvals.decide(
            snapshot.approval_id,
            ApprovalDecision.approved,
            launch_session=SESSION,
            conversation_id="c1",
            request_id="r1",
        )
    assert exc_info.value.code.value == "approval_conflict"


@pytest.mark.parametrize(
    "overrides",
    [
        {"launch_session": "other-session"},
        {"conversation_id": "c2"},
        {"request_id": "r2"},
    ],
)
def test_identity_mismatch_reports_not_found(approvals, overrides):
    snapshot = _create(approvals)
    data = {
        "launch_session": SESSION,
        "conversation_id": "c1",
        "request_id": "r1",
    }
    data.update(overrides)
    with pytest.raises(WorkbenchError) as exc_info:
        approvals.decide(
            snapshot.approval_id, ApprovalDecision.approved, **data
        )
    assert exc_info.value.code.value == "approval_not_found"


def test_unknown_approval_not_found(approvals):
    with pytest.raises(WorkbenchError) as exc_info:
        approvals.wait("不存在")
    assert exc_info.value.code.value == "approval_not_found"


def test_wait_timeout_expires_and_blocks_decision(approvals):
    snapshot = _create(approvals)
    outcome = approvals.wait(snapshot.approval_id, timeout_seconds=0.05)
    assert outcome.decision is None
    assert outcome.reason == "timeout"
    assert approvals.get(snapshot.approval_id).state == "expired"
    with pytest.raises(WorkbenchError) as exc_info:
        approvals.decide(
            snapshot.approval_id,
            ApprovalDecision.approved,
            launch_session=SESSION,
            conversation_id="c1",
            request_id="r1",
        )
    assert exc_info.value.code.value == "approval_unavailable"


def test_resolve_for_request_cancels_pending(approvals):
    first = _create(approvals)
    second = _create(approvals)
    other = _create(approvals, request_id="r2")

    results = []

    def waiter():
        results.append(approvals.wait(first.approval_id, timeout_seconds=5))

    thread = threading.Thread(target=waiter)
    thread.start()
    released = approvals.resolve_for_request("r1", "canceled")
    thread.join(timeout=5)
    assert released == 2
    assert results[0].reason == "canceled"
    assert approvals.get(first.approval_id).state == "canceled"
    assert approvals.get(second.approval_id).state == "canceled"
    assert approvals.get(other.approval_id).state == "pending"
    assert approvals.list_pending("r2") == [other]


def test_release_all_shutdown(approvals):
    _create(approvals)
    _create(approvals, request_id="r2")
    assert approvals.release_all("shutdown") == 2
    assert approvals.list_pending() == []


def test_summary_validation(approvals):
    with pytest.raises(WorkbenchError) as exc_info:
        _create(approvals, summary={"openai_api_key": "sk-xxx"})
    assert exc_info.value.code.value == "invalid_argument"
    with pytest.raises(WorkbenchError):
        _create(approvals, summary={"nested": {"deep": True}})
    with pytest.raises(WorkbenchError):
        _create(approvals, summary={"blob": "x" * (8 * 1024 + 1)})
    # 正常摘要只保留标量键；服务不持有 raw args。
    snapshot = _create(approvals, summary={"vi_path": "C:/a.vi", "count": 2})
    assert set(snapshot.summary) == {"vi_path", "count"}


# -- PathValidator / fingerprint ---------------------------------------------------


def test_path_validator_exists_and_kind(tmp_path):
    target = tmp_path / "demo.vi"
    target.write_text("x", encoding="utf-8")
    validator = PathValidator()
    ok = validator.check(str(target), kind="file")
    assert ok.ok
    assert ok.canonical == str(target.resolve())
    missing = validator.check(str(tmp_path / "nope.vi"), kind="file")
    assert not missing.ok
    assert missing.reason == "not_found"
    mismatch = validator.check(str(target), kind="folder")
    assert not mismatch.ok
    assert mismatch.reason == "kind_mismatch"


def test_fingerprint_case_insensitive():
    assert fingerprint_path("C:/A/B.vi") == fingerprint_path("c:/a/b.vi")
    assert fingerprint_path("C:/A/B.vi") != fingerprint_path("c:/a/c.vi")


# -- AuthorizationService（三道门禁） ---------------------------------------------


@pytest.fixture
def vi_file(tmp_path):
    target = tmp_path / "demo.vi"
    target.write_text("vi", encoding="utf-8")
    return target


def _scope(**overrides):
    data = {
        "agent_mode": "auto",
        "vi_permission_mode": "ask",
        "approved_vi_paths": (),
        "approved_vi_folders": (),
        "conversion_target": None,
    }
    data.update(overrides)
    return PermissionScope(**data)


def test_unknown_tool_denied(vi_file):
    service = AuthorizationService()
    check = service.evaluate(
        _scope(), "delete_everything", {"vi_path": str(vi_file)}
    )
    assert check.decision == "denied"
    assert check.reason == "unknown_tool"


def test_plan_mode_blocks_conversion(vi_file):
    service = AuthorizationService()
    check = service.evaluate(
        _scope(agent_mode="plan"), "convert_vi", {"vi_path": str(vi_file)}
    )
    assert check.decision == "denied"
    assert check.reason == "plan_mode_no_conversion"


def test_ask_mode_requires_path_approval(vi_file):
    service = AuthorizationService()
    check = service.evaluate(_scope(), "inspect_vi", {"vi_path": str(vi_file)})
    assert check.decision == "needs_approval"
    assert check.approval_kind == "path"


def test_approved_path_or_folder_allows(vi_file, tmp_path):
    service = AuthorizationService()
    approved = service.evaluate(
        _scope(approved_vi_paths=(str(vi_file),)), "inspect_vi", {"vi_path": str(vi_file)}
    )
    assert approved.decision == "allowed"
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "inner.vi").write_text("vi", encoding="utf-8")
    covered = service.evaluate(
        _scope(approved_vi_folders=(str(folder),)),
        "inspect_vi",
        {"vi_path": str(folder / "inner.vi")},
    )
    assert covered.decision == "allowed"


def test_missing_or_non_vi_denied(tmp_path):
    service = AuthorizationService()
    text_file = tmp_path / "demo.txt"
    text_file.write_text("t", encoding="utf-8")
    check = service.evaluate(_scope(), "inspect_vi", {"vi_path": str(text_file)})
    assert check.decision == "denied"
    assert check.reason == "vi_not_found"
    missing = service.evaluate(
        _scope(), "inspect_vi", {"vi_path": str(tmp_path / "nope.vi")}
    )
    assert missing.decision == "denied"
    assert missing.reason == "vi_not_found"


def test_folder_tool_requires_independent_grant(tmp_path):
    service = AuthorizationService()
    folder = tmp_path / "project"
    folder.mkdir()
    denied = service.evaluate(
        _scope(approved_vi_paths=(str(folder),)),
        "inspect_vi_folder",
        {"folder_path": str(folder)},
    )
    assert denied.decision == "denied"
    assert denied.reason == "folder_requires_grant"
    allowed = service.evaluate(
        _scope(approved_vi_folders=(str(folder),)),
        "inspect_vi_folder",
        {"folder_path": str(folder)},
    )
    assert allowed.decision == "allowed"


def test_conversion_target_must_be_explicit(vi_file):
    service = AuthorizationService()
    scope = _scope(approved_vi_paths=(str(vi_file),))
    no_target = service.evaluate(scope, "convert_vi", {"vi_path": str(vi_file)})
    assert no_target.decision == "denied"
    assert no_target.reason == "target_required"
    mismatch = service.evaluate(
        _scope(approved_vi_paths=(str(vi_file),), conversion_target="c"),
        "convert_vi",
        {"vi_path": str(vi_file), "target": "python"},
    )
    assert mismatch.decision == "denied"
    assert mismatch.reason == "target_mismatch"
    match = service.evaluate(
        _scope(approved_vi_paths=(str(vi_file),), conversion_target="python"),
        "convert_vi",
        {"vi_path": str(vi_file), "target": "python"},
    )
    assert match.decision == "allowed"


def test_manual_mode_conversion_needs_action_approval(vi_file):
    service = AuthorizationService()
    check = service.evaluate(
        _scope(
            agent_mode="manual",
            approved_vi_paths=(str(vi_file),),
            conversion_target="python",
        ),
        "convert_vi",
        {"vi_path": str(vi_file), "target": "python"},
    )
    assert check.decision == "needs_approval"
    assert check.approval_kind == "action"


def test_legacy_policy_keeps_authority(vi_file):
    """既有 registry 策略适配层保持权威：只迁职责不删门禁（§1.2）。"""

    def legacy_policy(tool_name, arguments):
        if tool_name == "legacy_tool":
            return "allowed"
        if tool_name == "inspect_vi":
            return "denied"
        return None

    service = AuthorizationService(legacy_policy=legacy_policy)
    legacy = service.evaluate(_scope(), "legacy_tool", {})
    assert legacy.decision == "allowed"
    denied = service.evaluate(_scope(), "inspect_vi", {"vi_path": str(vi_file)})
    assert denied.decision == "denied"
    assert denied.reason == "policy_denied"
    unknown = service.evaluate(_scope(), "other", {})
    assert unknown.decision == "denied"
    assert unknown.reason == "unknown_tool"


# -- GrantService ----------------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 9, 23, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def grants(clock, tmp_path):
    target = tmp_path / "demo.vi"
    target.write_text("vi", encoding="utf-8")
    return GrantService(launch_session=SESSION, ttl_seconds=300.0, now=clock), target


def test_grant_issue_and_single_redeem(grants, clock):
    service, target = grants
    record = service.issue(
        conversation_id="c1", purpose="attach", kind="file", path=str(target)
    )
    assert record.display_name == "demo.vi"
    assert record.consumed_at is None
    redeemed = service.redeem(
        record.grant_id,
        launch_session=SESSION,
        conversation_id="c1",
        purpose="attach",
    )
    assert redeemed.consumed_at is not None
    with pytest.raises(WorkbenchError) as exc_info:
        service.redeem(
            record.grant_id,
            launch_session=SESSION,
            conversation_id="c1",
            purpose="attach",
        )
    assert exc_info.value.code.value == "grant_already_consumed"


@pytest.mark.parametrize("purpose", ["attach", "conversion-target"])
def test_grant_identity_and_expiry(grants, clock, purpose):
    service, target = grants
    record = service.issue(
        conversation_id="c1", purpose=purpose, kind="file", path=str(target)
    )
    for kwargs in (
        {"launch_session": "other", "conversation_id": "c1", "purpose": purpose},
        {"launch_session": SESSION, "conversation_id": "c2", "purpose": purpose},
        {"launch_session": SESSION, "conversation_id": "c1", "purpose": "scan"},
    ):
        with pytest.raises(WorkbenchError) as exc_info:
            service.redeem(record.grant_id, **kwargs)
        assert exc_info.value.code.value == "grant_not_found"
    clock.advance(301)
    with pytest.raises(WorkbenchError) as exc_info:
        service.redeem(
            record.grant_id,
            launch_session=SESSION,
            conversation_id="c1",
            purpose=purpose,
        )
    assert exc_info.value.code.value == "grant_expired"
    with pytest.raises(WorkbenchError):
        service.redeem(
            "不存在",
            launch_session=SESSION,
            conversation_id="c1",
            purpose=purpose,
        )


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_composer_attachment_survives_editing_delay_with_scope_and_single_use(grants, clock, kind):
    service, target = grants
    selected = target if kind == "file" else target.parent
    record = service.issue(
        conversation_id="c1", purpose="composer-attachment", kind=kind, path=str(selected)
    )
    clock.advance(24 * 60 * 60)
    assert service.purge_expired() == 0
    for identity in (
        {"launch_session": "other", "conversation_id": "c1", "purpose": "composer-attachment"},
        {"launch_session": SESSION, "conversation_id": "c2", "purpose": "composer-attachment"},
        {"launch_session": SESSION, "conversation_id": "c1", "purpose": "conversion-target"},
    ):
        with pytest.raises(WorkbenchError) as error:
            service.redeem(record.grant_id, **identity)
        assert error.value.code.value == "grant_not_found"
    identity = dict(launch_session=SESSION, conversation_id="c1", purpose="composer-attachment")
    redeemed = service.redeem(record.grant_id, **identity)
    assert redeemed.canonical_path == str(selected.resolve())
    assert redeemed.consumed_at is not None
    with pytest.raises(WorkbenchError) as error:
        service.redeem(record.grant_id, **identity)
    assert error.value.code.value == "grant_already_consumed"
    assert service.purge_expired() == 1
    restarted = GrantService(launch_session="new-session", now=clock)
    with pytest.raises(WorkbenchError) as error:
        restarted.redeem(record.grant_id, **identity)
    assert error.value.code.value == "grant_not_found"


@pytest.mark.parametrize("purpose", ["attach", "composer-attachment"])
def test_grant_path_changed_invalidates(grants, purpose):
    service, target = grants
    record = service.issue(
        conversation_id="c1", purpose=purpose, kind="file", path=str(target)
    )
    # 类型替换：同一路径由文件变为目录。
    target.unlink()
    target.mkdir()
    with pytest.raises(WorkbenchError) as exc_info:
        service.redeem(
            record.grant_id,
            launch_session=SESSION,
            conversation_id="c1",
            purpose=purpose,
        )
    assert exc_info.value.code.value == "grant_path_changed"
    # 变化即作废：不能再次 redeem。
    with pytest.raises(WorkbenchError) as exc_info:
        service.redeem(
            record.grant_id,
            launch_session=SESSION,
            conversation_id="c1",
            purpose=purpose,
        )
    assert exc_info.value.code.value == "grant_already_consumed"


def test_grant_issue_rejects_bad_paths(grants, tmp_path):
    service, _ = grants
    with pytest.raises(WorkbenchError) as exc_info:
        service.issue(
            conversation_id="c1",
            purpose="attach",
            kind="file",
            path=str(tmp_path / "missing.vi"),
        )
    assert exc_info.value.code.value == "path_invalid"
    with pytest.raises(WorkbenchError):
        service.issue(
            conversation_id="c1",
            purpose="attach",
            kind="drive",
            path=str(tmp_path),
        )


# -- NativePickerService -----------------------------------------------------------


@pytest.fixture
def picker_setup(clock, tmp_path):
    target = tmp_path / "picked.vi"
    target.write_text("vi", encoding="utf-8")
    grants_service = GrantService(
        launch_session=SESSION, ttl_seconds=300.0, now=clock
    )
    holder = {"path": str(target)}

    def runner(request):
        return holder["path"]

    picker = NativePickerService(
        runner, grants=grants_service, launch_session=SESSION
    )
    return picker, grants_service, holder, target


def _request_async(picker, **overrides):
    data = {"kind": "file", "purpose": "attach", "conversation_id": "c1"}
    data.update(overrides)
    outcome = {}

    def call():
        try:
            outcome["result"] = picker.request(
                launch_session=SESSION, timeout_seconds=5, **data
            )
        except WorkbenchError as error:
            outcome["error"] = error

    thread = threading.Thread(target=call)
    thread.start()
    return thread, outcome


@pytest.mark.parametrize("cancel", [False, True])
def test_library_picker_returns_only_folder_or_releases_canceled_request(picker_setup, cancel):
    from lv_trans.workbench.picker import LABVIEW_INSTALL_PURPOSE

    picker, _, holder, target = picker_setup
    holder["path"] = str(target.parent)
    stop = threading.Event()
    thread, outcome = _request_async(picker, kind="folder", purpose=LABVIEW_INSTALL_PURPOSE,
                                     conversation_id="", cancel_event=stop)
    if cancel:
        stop.set()
        thread.join(timeout=2)
        assert outcome["error"].code.value == "picker_canceled"
        assert not picker.serve_one(timeout_seconds=0.05)
    else:
        assert picker.serve_one(timeout_seconds=2)
        thread.join(timeout=2)
        assert outcome["result"].canonical_path == str(target.parent)
        assert not outcome["result"].grant_id


def test_picker_serves_and_issues_grant(picker_setup):
    picker, grants_service, holder, target = picker_setup
    thread, outcome = _request_async(picker)
    assert picker.serve_one(timeout_seconds=2) is True
    thread.join(timeout=5)
    assert "error" not in outcome
    result = outcome["result"]
    assert result.display_name == "picked.vi"
    assert result.kind == "file"
    redeemed = grants_service.redeem(
        result.grant_id,
        launch_session=SESSION,
        conversation_id="c1",
        purpose="attach",
    )
    assert redeemed.canonical_path == str(target.resolve())


def test_picker_user_cancel(picker_setup):
    picker, _, holder, _ = picker_setup
    holder["path"] = None
    thread, outcome = _request_async(picker)
    picker.serve_one(timeout_seconds=2)
    thread.join(timeout=5)
    assert outcome["error"].code.value == "picker_canceled"


def test_picker_failure_hides_upstream_text(picker_setup):
    picker, _, holder, _ = picker_setup

    def boom(request):
        raise RuntimeError("内部敏感堆栈 boom")

    picker._runner = boom
    thread, outcome = _request_async(picker)
    picker.serve_one(timeout_seconds=2)
    thread.join(timeout=5)
    error = outcome["error"]
    assert error.code.value == "picker_failed"
    assert "boom" not in error.message  # §7.1：错误 message 不插上游异常文本
    assert "敏感" not in error.message


def test_picker_kind_mismatch_fails(picker_setup):
    picker, _, holder, target = picker_setup
    holder["path"] = str(target.parent)  # 返回目录但请求 file
    thread, outcome = _request_async(picker)
    picker.serve_one(timeout_seconds=2)
    thread.join(timeout=5)
    assert outcome["error"].code.value == "picker_failed"


def test_picker_rejects_bad_request(picker_setup):
    picker, _, _, _ = picker_setup
    with pytest.raises(WorkbenchError) as exc_info:
        picker.request(
            kind="drive",
            purpose="attach",
            conversation_id="c1",
            launch_session=SESSION,
        )
    assert exc_info.value.code.value == "invalid_argument"
    with pytest.raises(WorkbenchError) as exc_info:
        picker.request(
            kind="file",
            purpose="attach",
            conversation_id="c1",
            launch_session="other-session",
        )
    assert exc_info.value.code.value == "invalid_argument"


def test_picker_close_releases_waiters(picker_setup):
    picker, _, _, _ = picker_setup
    thread, outcome = _request_async(picker)
    released = picker.close()
    thread.join(timeout=5)
    assert released == 1
    assert outcome["error"].code.value == "picker_closed"
    with pytest.raises(WorkbenchError) as exc_info:
        picker.request(
            kind="file",
            purpose="attach",
            conversation_id="c1",
            launch_session=SESSION,
        )
    assert exc_info.value.code.value == "picker_closed"


@pytest.mark.parametrize('name', [
    'read_vi_section', 'inspect_vi_batch', 'convert_vi_folder', 'convert_vi_batch',
])
def test_native_authorization_scope_does_not_expand_with_desktop_catalog(vi_file, name):
    service = AuthorizationService()
    scope = _scope(
        approved_vi_paths=(str(vi_file),), approved_vi_folders=(str(vi_file.parent),),
        conversion_target='python',
    )
    arguments = {'vi_path': str(vi_file)} if name == 'read_vi_section' else (
        {'folder_path': str(vi_file.parent), 'target': 'python'} if name == 'convert_vi_folder'
        else {'vi_paths': [str(vi_file)]}
    )
    if name == 'convert_vi_batch':
        arguments['target'] = 'python'
    check = service.evaluate(scope, name, arguments)
    assert check.decision == 'denied'
    assert check.reason == 'unknown_tool'
