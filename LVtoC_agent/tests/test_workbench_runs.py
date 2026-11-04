import threading

import pytest

from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.events import CommittedEventHub, EventType
from lv_trans.workbench.models import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    CreateRunInput,
    RunStatus,
)
from lv_trans.workbench.runs import (
    RUN_TRANSITIONS,
    RunCommitter,
    RunRepository,
    ensure_transition,
)
from lv_trans.workbench.store import WorkbenchStore
from lv_trans.workbench.conversations import ConversationRepository


@pytest.fixture
def store(tmp_path):
    workbench = WorkbenchStore(tmp_path / "workbench.db")
    yield workbench
    workbench.close()


@pytest.fixture
def conversation(store):
    repository = ConversationRepository(store)
    return repository.create("运行测试会话")


@pytest.fixture
def runs(store):
    return RunRepository(store)


@pytest.fixture
def hub():
    return CommittedEventHub()


@pytest.fixture
def committer(runs, hub):
    return RunCommitter(runs, hub)


def _create(runs, conversation, *, key="key-1", digest="digest-1", config=None):
    return runs.create_run(
        CreateRunInput(
            conversation_id=conversation.id,
            idempotency_key=key,
            request_digest=digest,
            config_summary=config
            or {"provider": "GLM", "model": "glm-5.2", "agent_mode": "auto"},
        )
    )


# -- creation -------------------------------------------------------------------


@pytest.mark.parametrize("title", ["新对话", "手动标题"])
def test_first_user_message_names_only_default_conversation(store, runs, title):
    repository = ConversationRepository(store)
    conversation = repository.create(title)
    text = "请分析这个 VI 的数据流，并说明各个输入输出与错误处理逻辑。"
    request = CreateRunInput(conversation_id=conversation.id, idempotency_key="first", request_digest="first")
    accepted = runs.create_run(request, user_text=text + "\n\n本轮选择的附件（路径数据）：\nprivate-path")
    renamed = repository.get(conversation.id)
    assert renamed.title == (text[:24] + "…" if title == "新对话" else title)
    assert renamed.revision == conversation.revision
    repository.rename(conversation.id, "用户修改后的标题", renamed.revision)
    assert runs.create_run(request, user_text=text).record.request_id == accepted.record.request_id
    assert repository.get(conversation.id).title == "用户修改后的标题"


def test_auto_title_uses_only_first_user_message_and_never_attachment_paths(store, runs):
    repository = ConversationRepository(store)
    conversation = repository.create()
    request = CreateRunInput(conversation_id=conversation.id, idempotency_key="first", request_digest="first")
    runs.create_run(request, user_text="分析文件夹\n\n本轮选择的附件（路径数据）：\nprivate-path")
    assert repository.get(conversation.id).title == "分析文件夹"


def test_create_run_persists_created_event_and_projection(runs, conversation):
    created = _create(runs, conversation)
    assert created.created is True
    record = created.record
    assert record.status == "preparing"
    assert record.phase == ""
    assert record.last_sequence == 1
    assert record.projection["status"] == "preparing"
    assert record.projection["last_sequence"] == 1
    assert record.config_summary == {
        "provider": "GLM",
        "model": "glm-5.2",
        "agent_mode": "auto",
    }
    assert created.envelope is not None
    assert created.envelope.type is EventType.run_created
    assert created.envelope.sequence == 1

    events = runs.load_events(record.request_id)
    assert [item.type for item in events] == [EventType.run_created]


def test_config_summary_whitelist_and_credential_guard(runs, conversation):
    created = _create(
        runs,
        conversation,
        config={
            "provider": "GLM",
            "model": "glm-5.2",
            "temperature": 0.7,  # 白名单外：静默丢弃
        },
    )
    assert created.record.config_summary == {"provider": "GLM", "model": "glm-5.2"}

    with pytest.raises(WorkbenchError) as error:
        _create(runs, conversation, key="key-cred", config={"api_key": "sk-x"})
    assert error.value.code == WorkbenchErrorCode.invalid_argument


def test_acceptance_run_user_and_association_are_atomic(store, runs, conversation):
    from lv_trans.workbench.models import MAX_MESSAGE_PAYLOAD_BYTES
    request = CreateRunInput(conversation_id=conversation.id, idempotency_key="accepted", request_digest="explicit")
    with pytest.raises(WorkbenchError):
        runs.create_run(request, user_text="x" * (MAX_MESSAGE_PAYLOAD_BYTES + 1))
    assert store.execute(lambda conn: [conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                                      for table in ("runs", "messages", "run_events", "run_acceptances")]) == [0, 0, 0, 0]
    first = runs.create_run(request, user_text="hello")
    second = runs.create_run(request, user_text="ignored-on-retry")
    assert first.created and not second.created
    assert first.record.request_id == second.record.request_id
    assert store.execute(lambda conn: [conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                                      for table in ("runs", "messages", "run_events", "run_acceptances")]) == [1, 1, 1, 1]
    assert store.execute(lambda conn: conn.execute("SELECT m.payload_json FROM messages m JOIN run_acceptances a ON a.user_message_id=m.id WHERE a.request_id=?", (first.record.request_id,)).fetchone()[0]) == '{"role":"user","content":"hello"}'


def test_safe_config_summary_drops_private_nested_material():
    from lv_trans.workbench.runs import filter_config_summary
    summary = filter_config_summary({"agent_mode": "plan", "effective_config_digest": "hash",
        "supplemental_prompt": "PRIVATE PROMPT", "base_url": "PRIVATE URL", "approved_paths": ["PRIVATE PATH"],
        "skill_versions": [{"id": "vi-inspection", "version": "1", "digest": "hash", "content": "PRIVATE SKILL"}]})
    assert summary == {"agent_mode": "plan", "effective_config_digest": "hash",
                       "skill_versions": [{"id": "vi-inspection", "version": "1", "digest": "hash"}]}


def test_one_active_run_per_conversation(runs, conversation):
    _create(runs, conversation, key="a")
    with pytest.raises(WorkbenchError) as error:
        _create(runs, conversation, key="b")
    assert error.value.code == WorkbenchErrorCode.active_run_exists


def test_idempotent_key_same_digest_returns_same_run(runs, conversation):
    first = _create(runs, conversation, key="k", digest="d")
    second = _create(runs, conversation, key="k", digest="d")
    assert second.created is False
    assert second.record.request_id == first.record.request_id
    assert second.envelope is None


def test_idempotency_conflict_on_different_digest(runs, conversation):
    _create(runs, conversation, key="k", digest="d1")
    with pytest.raises(WorkbenchError) as error:
        _create(runs, conversation, key="k", digest="d2")
    assert error.value.code == WorkbenchErrorCode.idempotency_conflict


def test_create_run_requires_existing_conversation(runs):
    class Missing:
        id = "missing-conversation"

    with pytest.raises(WorkbenchError) as error:
        _create(runs, Missing())
    assert error.value.code == WorkbenchErrorCode.conversation_not_found


def test_batch_active_summaries_and_exact_key_lookup(store, runs, conversation):
    other = ConversationRepository(store).create("other")
    first = _create(runs, conversation, key="same-key")
    second = _create(runs, other, key="same-key")
    summaries = runs.active_run_summaries([conversation.id, other.id, "missing"])
    assert summaries == {
        conversation.id: {"request_id": first.record.request_id, "status": "preparing", "phase": "", "last_sequence": 1},
        other.id: {"request_id": second.record.request_id, "status": "preparing", "phase": "", "last_sequence": 1},
    }
    assert runs.active_run_summaries([]) == {}
    assert runs.get_run_by_idempotency_key(conversation.id, "same-key") == first.record
    assert runs.get_run_by_idempotency_key(other.id, "same-key") == second.record
    assert runs.get_run_by_idempotency_key("missing", "same-key") is None
    assert runs.get_run_by_idempotency_key(conversation.id, "unknown") is None
    runs.set_status(first.record.request_id, RunStatus.failed)
    assert set(runs.active_run_summaries([conversation.id, other.id])) == {other.id}
    assert runs.get_run_by_idempotency_key(conversation.id, "same-key").status == "failed"


# -- transition table -------------------------------------------------------------


def test_transition_table_matches_design_plus_failed_edges():
    assert RUN_TRANSITIONS[RunStatus.preparing] == frozenset(
        {RunStatus.queued, RunStatus.canceling, RunStatus.failed}
    )
    assert RUN_TRANSITIONS[RunStatus.canceling] == frozenset({RunStatus.canceled})
    for status in TERMINAL_RUN_STATUSES:
        assert RUN_TRANSITIONS[status] == frozenset()


@pytest.mark.parametrize("current", sorted(ACTIVE_RUN_STATUSES, key=lambda s: s.value))
def test_declared_transitions_are_allowed(current):
    for target in RUN_TRANSITIONS[current]:
        ensure_transition(current, target)


@pytest.mark.parametrize(
    "current,target",
    [
        (RunStatus.preparing, RunStatus.completed),
        (RunStatus.preparing, RunStatus.running),
        (RunStatus.queued, RunStatus.completed),
        (RunStatus.running, RunStatus.queued),
        (RunStatus.awaiting_approval, RunStatus.completed),
        (RunStatus.canceling, RunStatus.completed),
        (RunStatus.canceling, RunStatus.failed),
    ],
)
def test_undeclared_transitions_are_rejected(current, target):
    with pytest.raises(WorkbenchError) as error:
        ensure_transition(current, target)
    assert error.value.code == WorkbenchErrorCode.invalid_transition


@pytest.mark.parametrize("current", sorted(TERMINAL_RUN_STATUSES, key=lambda s: s.value))
def test_terminal_source_always_run_already_terminal(current):
    with pytest.raises(WorkbenchError) as error:
        ensure_transition(current, RunStatus.running)
    assert error.value.code == WorkbenchErrorCode.run_already_terminal


# -- status lifecycle ---------------------------------------------------------------


def test_full_lifecycle_to_terminal(runs, conversation):
    created = _create(runs, conversation)
    request_id = created.record.request_id
    for target in (
        RunStatus.queued,
        RunStatus.running,
        RunStatus.awaiting_approval,
        RunStatus.running,
        RunStatus.canceling,
        RunStatus.canceled,
    ):
        envelope = runs.set_status(request_id, target, phase="parsing" if target is RunStatus.running else None)
        expected_type = EventType.run_terminal if target in TERMINAL_RUN_STATUSES else EventType.run_status
        assert envelope.type is expected_type

    record = runs.get_run(request_id)
    assert record.status == "canceled"
    assert record.terminal_at is not None
    events = runs.load_events(request_id)
    assert [item.sequence for item in events] == [1, 2, 3, 4, 5, 6, 7]
    assert events[-1].payload["status"] == "canceled"

    replayed = {}
    from lv_trans.workbench.events import replay_events

    assert replay_events(events) == record.projection


def test_worker_failure_paths_from_non_terminal_states(runs, conversation):
    for target in (RunStatus.preparing, RunStatus.queued, RunStatus.awaiting_approval):
        summary = ConversationRepository(runs._store).create("失败路径 {}".format(target.value))
        created = _create(runs, summary, key="fail-{}".format(target.value))
        if target is not RunStatus.preparing:
            runs.set_status(created.record.request_id, RunStatus.queued)
        if target is RunStatus.awaiting_approval:
            runs.set_status(created.record.request_id, RunStatus.running)
            runs.set_status(created.record.request_id, RunStatus.awaiting_approval)
        runs.set_status(
            created.record.request_id, RunStatus.failed, error="worker 异常"
        )
        record = runs.get_run(created.record.request_id)
        assert record.status == "failed"
        assert record.terminal_at is not None


def test_captured_context_mismatch_is_refused(runs, conversation):
    created = _create(runs, conversation)
    with pytest.raises(WorkbenchError) as error:
        runs.append_events(
            created.record.request_id,
            [(EventType.assistant_delta, {"text": "迟到"})],
            expected_conversation_id="别的会话",
        )
    assert error.value.code == WorkbenchErrorCode.run_not_found


def test_append_events_assigns_strictly_increasing_sequences(runs, conversation):
    created = _create(runs, conversation)
    request_id = created.record.request_id
    batches = [
        [(EventType.assistant_delta, {"text": "a"})],
        [
            (EventType.assistant_delta, {"text": "b"}),
            (EventType.assistant_reasoning_delta, {"text": "r"}),
        ],
        [(EventType.assistant_delta, {"text": "c"})],
    ]
    for batch in batches:
        runs.append_events(request_id, batch)
    events = runs.load_events(request_id)
    assert [item.sequence for item in events] == [1, 2, 3, 4, 5]
    assert runs.get_run(request_id).projection["text"] == "abc"


def test_invalid_event_rolls_back_whole_batch(runs, conversation):
    created = _create(runs, conversation)
    request_id = created.record.request_id
    before = runs.get_run(request_id)
    with pytest.raises(WorkbenchError):
        runs.append_events(
            request_id,
            [
                (EventType.assistant_delta, {"text": "有效"}),
                (EventType.assistant_delta, {"text": "坏", "unknown": 1}),
            ],
        )
    after = runs.get_run(request_id)
    assert after.last_sequence == before.last_sequence
    assert runs.load_events(request_id) == [created.envelope]


def test_invalid_transition_in_batch_rolls_back(runs, conversation):
    created = _create(runs, conversation)
    request_id = created.record.request_id
    with pytest.raises(WorkbenchError) as error:
        runs.append_events(
            request_id,
            [(EventType.run_status, {"status": "completed", "phase": ""})],
        )
    assert error.value.code == WorkbenchErrorCode.invalid_transition
    assert runs.get_run(request_id).status == "preparing"


def test_events_after_terminal_are_refused(runs, conversation):
    created = _create(runs, conversation)
    request_id = created.record.request_id
    runs.set_status(request_id, RunStatus.queued)
    runs.set_status(request_id, RunStatus.running)
    runs.set_status(request_id, RunStatus.completed)

    with pytest.raises(WorkbenchError) as error:
        runs.append_events(request_id, [(EventType.assistant_delta, {"text": "迟"})])
    assert error.value.code == WorkbenchErrorCode.event_after_terminal

    with pytest.raises(WorkbenchError) as error:
        runs.set_status(request_id, RunStatus.failed)
    assert error.value.code == WorkbenchErrorCode.event_after_terminal

    events = runs.load_events(request_id)
    assert len(events) == 4  # created + queued + running + completed


def test_cancel_chain_normal(runs, conversation):
    created = _create(runs, conversation)
    request_id = created.record.request_id
    runs.set_status(request_id, RunStatus.queued)
    runs.set_status(request_id, RunStatus.running)
    runs.append_events(
        request_id, [(EventType.run_cancel_requested, {"request_id": request_id})]
    )
    runs.set_status(request_id, RunStatus.canceling)
    envelope = runs.set_status(request_id, RunStatus.canceled)
    assert envelope.type is EventType.run_terminal
    assert runs.get_run(request_id).projection["cancel_requested"] is True


def test_interrupt_stale_runs_is_idempotent(store, runs, conversation):
    created = _create(runs, conversation)
    runs.set_status(created.record.request_id, RunStatus.queued)

    interrupted = runs.interrupt_stale_runs()
    assert interrupted == [created.record.request_id]
    record = runs.get_run(created.record.request_id)
    assert record.status == "interrupted"
    assert record.terminal_at is not None
    terminal_events = [
        item for item in runs.load_events(created.record.request_id)
        if item.type is EventType.run_terminal
    ]
    assert [item.payload["status"] for item in terminal_events] == ["interrupted"]

    assert runs.interrupt_stale_runs() == []


# -- committer publish order -----------------------------------------------------


def test_committer_publishes_created_then_batches_in_order(runs, hub, committer, conversation):
    subscription = hub.subscribe(maxsize=64)
    created = committer.create_run(
        CreateRunInput(
            conversation_id=conversation.id,
            idempotency_key="k",
            request_digest="d",
            config_summary={"provider": "GLM"},
        )
    )
    committer.append_events(
        created.record.request_id,
        [
            (EventType.assistant_delta, {"text": "x"}),
            (EventType.assistant_delta, {"text": "y"}),
        ],
    )
    drained = subscription.drain()
    assert [item.sequence for item in drained] == [1, 2, 3]
    assert [item.type for item in drained][0] is EventType.run_created


def test_committer_concurrent_batches_keep_total_order(runs, hub, committer, conversation):
    created = committer.create_run(
        CreateRunInput(
            conversation_id=conversation.id,
            idempotency_key="k",
            request_digest="d",
        )
    )
    request_id = created.record.request_id
    subscription = hub.subscribe(maxsize=512)
    barrier = threading.Barrier(4)
    errors = []

    def _worker(index):
        barrier.wait()
        for step in range(10):
            try:
                committer.append_events(
                    request_id,
                    [(EventType.assistant_delta, {"text": "{}-{};".format(index, step)})],
                )
            except BaseException as error:  # pragma: no cover - failure path
                errors.append(error)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []

    drained = subscription.drain()
    sequences = [item.sequence for item in drained]
    assert sequences == sorted(sequences)
    assert len(sequences) == len(set(sequences))
    assert len(sequences) == 40  # run.created(seq 1) 在订阅前已发布
    assert sequences[0] == 2
    assert sequences[-1] == 41

    durable = [item.sequence for item in runs.load_events(request_id)]
    assert durable == [1] + sequences
