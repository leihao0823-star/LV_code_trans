import threading

import pytest

from lv_trans.workbench.conversations import ConversationRepository
from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.models import (
    ConversationState,
    MessageKind,
    MessageRole,
    RunStatus,
    ViFolderRef,
)
from lv_trans.workbench.runs import CreateRunInput, RunRepository
from lv_trans.workbench.store import WorkbenchStore


@pytest.fixture
def store(tmp_path):
    workbench = WorkbenchStore(tmp_path / "workbench.db")
    yield workbench
    workbench.close()


@pytest.fixture
def repository(store):
    return ConversationRepository(store)


def test_create_and_get_roundtrip(repository):
    summary = repository.create("第一个会话")
    assert summary.revision == 1
    assert not summary.deleted
    assert summary.title == "第一个会话"

    loaded = repository.get(summary.id)
    assert loaded is not None
    assert loaded.id == summary.id
    assert loaded.title == "第一个会话"
    assert loaded.created_at == summary.created_at

    state = repository.get_state(summary.id)
    assert state is not None
    assert state.revision == 1
    assert state.vi_permission_mode == "ask"
    assert state.draft_text == ""
    assert state.attachments == ()
    assert state.approved_vi_paths == ()


def test_acceptance_echo_uses_authoritative_association_with_legacy_fallback(repository, store):
    conversation = repository.create()
    runs = RunRepository(store)
    accepted = runs.create_run(CreateRunInput(conversation_id=conversation.id, idempotency_key="new", request_digest="d"), user_text="accepted")
    original = repository.get_user_message(conversation.id, accepted.record.request_id)
    repository.append_message(conversation.id, request_id=accepted.record.request_id,
        role=MessageRole.user, kind=MessageKind.message, body={"content": "duplicate"})
    assert repository.get_user_message(conversation.id, accepted.record.request_id).id == original.id
    legacy = repository.append_message(conversation.id, request_id="historical", role=MessageRole.user,
        kind=MessageKind.message, body={"content": "legacy user"})
    assert repository.get_user_message(conversation.id, "historical").id == legacy.id


def test_rename_cas_success_and_stale_revision(repository):
    summary = repository.create()
    renamed = repository.rename(summary.id, "新标题", summary.revision)
    assert renamed.title == "新标题"
    assert renamed.revision == 2

    with pytest.raises(WorkbenchError) as error:
        repository.rename(summary.id, "旧 revision 改名", summary.revision)
    assert error.value.code == WorkbenchErrorCode.stale_revision
    assert repository.get(summary.id).title == "新标题"


def test_rename_missing_conversation(repository):
    with pytest.raises(WorkbenchError) as error:
        repository.rename("missing", "标题", 1)
    assert error.value.code == WorkbenchErrorCode.conversation_not_found


def test_list_excludes_deleted_and_paginates(repository):
    first = repository.create("一")
    second = repository.create("二")
    third = repository.create("三")
    repository.delete(third.id, third.revision)

    visible, cursor = repository.list_conversations(limit=2)
    assert [item.id for item in visible] == [second.id, first.id] or len(visible) == 2
    assert cursor is None or cursor != ""

    items = []
    page_cursor = None
    while True:
        page, page_cursor = repository.list_conversations(limit=1, cursor=page_cursor)
        items.extend(item.id for item in page)
        if page_cursor is None:
            break
    assert set(items) == {first.id, second.id}
    assert third.id not in items

    including_deleted, _ = repository.list_conversations(include_deleted=True)
    assert third.id in {item.id for item in including_deleted}


def test_save_state_roundtrip(repository):
    summary = repository.create()
    state = ConversationState(
        conversation_id=summary.id,
        revision=summary.revision,
        draft_text="草稿内容",
        draft_notice="提示文本",
        attachments=("D:/proj/a.vi", "D:/proj/note.txt"),
        vi_folders=(
            ViFolderRef(path="D:/proj/lib", count=3, pending=False, needs_confirmation=True),
        ),
        vi_permission_mode="auto",
        approved_vi_paths=("D:/proj/a.vi",),
        approved_vi_folders=("D:/proj/lib",),
        legacy_extras={"experimental_ui": {"theme": "dark"}},
    )
    saved = repository.save_state(summary.id, summary.revision, state)
    assert saved.revision == 2

    loaded = repository.get_state(summary.id)
    assert loaded.draft_text == "草稿内容"
    assert loaded.draft_notice == "提示文本"
    assert loaded.attachments == ("D:/proj/a.vi", "D:/proj/note.txt")
    assert loaded.vi_folders == (
        ViFolderRef(path="D:/proj/lib", count=3, pending=False, needs_confirmation=True),
    )
    assert loaded.vi_permission_mode == "auto"
    assert loaded.approved_vi_paths == ("D:/proj/a.vi",)
    assert loaded.approved_vi_folders == ("D:/proj/lib",)
    assert loaded.legacy_extras == {"experimental_ui": {"theme": "dark"}}

    with pytest.raises(WorkbenchError) as error:
        repository.save_state(summary.id, summary.revision, state)
    assert error.value.code == WorkbenchErrorCode.stale_revision


def test_concurrent_save_state_exactly_one_wins(repository):
    summary = repository.create()
    barrier = threading.Barrier(2)
    outcomes = []

    def _worker(index):
        state = ConversationState(
            conversation_id=summary.id,
            revision=summary.revision,
            draft_text="并发草稿 {}".format(index),
        )
        barrier.wait()
        try:
            repository.save_state(summary.id, summary.revision, state)
            outcomes.append("ok")
        except WorkbenchError as error:
            outcomes.append(error.code)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(outcomes) == ["ok", WorkbenchErrorCode.stale_revision]
    assert repository.get_state(summary.id).revision == 2


def test_delete_is_soft_and_blocks_further_edits(repository):
    summary = repository.create()
    repository.delete(summary.id, summary.revision)

    loaded = repository.get(summary.id)
    assert loaded is not None and loaded.deleted

    with pytest.raises(WorkbenchError) as error:
        repository.rename(summary.id, "改名", loaded.revision)
    assert error.value.code == WorkbenchErrorCode.conversation_not_found


def test_delete_refused_while_active_run_exists(store, repository):
    summary = repository.create()
    runs = RunRepository(store)
    runs.create_run(CreateRunInput(conversation_id=summary.id, idempotency_key="k1", request_digest="d1"))

    with pytest.raises(WorkbenchError) as error:
        repository.delete(summary.id, summary.revision)
    assert error.value.code == WorkbenchErrorCode.active_run_exists

    runs.set_status(
        runs.list_active_runs(summary.id)[0].request_id,
        RunStatus.failed,
        error="结束",
    )
    repository.delete(summary.id, repository.get(summary.id).revision)
    assert repository.get(summary.id).deleted


def test_append_message_assigns_unique_ordinals(repository):
    summary = repository.create()
    first = repository.append_message(
        summary.id,
        request_id="r1",
        role=MessageRole.user,
        kind=MessageKind.message,
        body={"content": "你好", "status": "completed", "model": "glm-5.2"},
    )
    second = repository.append_message(
        summary.id,
        request_id="r1",
        role=MessageRole.assistant,
        kind=MessageKind.message,
        body={"content": "回复", "status": "completed", "reasoning": "", "error": False},
    )
    assert (first.ordinal, second.ordinal) == (1, 2)
    assert first.payload["role"] == "user"
    assert first.payload["content"] == "你好"

    tail = repository.list_messages(summary.id, after_ordinal=1)
    assert [item.id for item in tail] == [second.id]

    all_messages = repository.list_messages(summary.id)
    assert [item.ordinal for item in all_messages] == [1, 2]


def test_analysis_reset_survives_store_reopen_and_keeps_transcript(tmp_path):
    from lv_trans.workbench.service import project_model_request
    path = tmp_path / 'reset.db'
    first = WorkbenchStore(path)
    try:
        repo = ConversationRepository(first)
        conversation = repo.create()
        for role, kind, body in [
            (MessageRole.user, MessageKind.message, {'content': '读取 D:/source/Main.vi'}),
            (MessageRole.system, MessageKind.tool_memory, {'memory_key': 'old', 'content': 'old pseudo'}),
            (MessageRole.assistant, MessageKind.message, {'content': 'old explanation'}),
            (MessageRole.user, MessageKind.message, {'content': '删除记忆，重新解析'}),
            (MessageRole.system, MessageKind.tool_memory, {'memory_key': 'fresh', 'content': 'fresh pseudo'}),
        ]:
            repo.append_message(conversation.id, request_id='', role=role, kind=kind, body=body)
    finally:
        first.close()
    reopened = WorkbenchStore(path)
    try:
        records = ConversationRepository(reopened).list_messages(conversation.id)
        assert len(records) == 5 and records[1].payload['content'] == 'old pseudo'
        projected = project_model_request(records, '继续说明')
        assert 'old pseudo' not in str(projected) and 'old explanation' not in str(projected)
        assert 'fresh pseudo' in str(projected) and 'D:/source/Main.vi' in str(projected)
    finally:
        reopened.close()


def test_append_message_rejects_non_serializable_payload(repository):
    summary = repository.create()
    with pytest.raises(WorkbenchError) as error:
        repository.append_message(
            summary.id,
            request_id="r1",
            role=MessageRole.user,
            kind=MessageKind.message,
            body={"content": object()},
        )
    assert error.value.code == WorkbenchErrorCode.invalid_argument
    assert repository.list_messages(summary.id) == []


def test_append_message_rejects_oversized_payload(repository):
    summary = repository.create()
    with pytest.raises(WorkbenchError) as error:
        repository.append_message(
            summary.id,
            request_id="r1",
            role=MessageRole.user,
            kind=MessageKind.message,
            body={"content": "x" * (512 * 1024 + 1)},
        )
    assert error.value.code == WorkbenchErrorCode.invalid_argument


@pytest.mark.parametrize("count", [0, 199, 200, 201, 401])
def test_latest_before_pages_ascending_and_complete(repository, count):
    conversation = repository.create()
    for index in range(count):
        repository.append_message(
            conversation.id, request_id="r", role=MessageRole.user,
            kind=MessageKind.message, body={"content": str(index)},
        )
    records, after, before = repository.list_message_page(conversation.id, latest=True)
    assert after is None
    assert [item.ordinal for item in records] == list(range(max(1, count - 199), count + 1))
    assert before == (count - 199 if count > 200 else None)
    seen = list(records)
    while before is not None:
        page, after, before = repository.list_message_page(
            conversation.id, before_ordinal=before
        )
        assert after is None
        assert [item.ordinal for item in page] == sorted(item.ordinal for item in page)
        seen = page + seen
    assert [item.ordinal for item in seen] == list(range(1, count + 1))
    assert len({item.id for item in seen}) == count
    forward, cursor, previous = repository.list_message_page(conversation.id)
    assert [item.ordinal for item in forward] == list(range(1, min(count, 200) + 1))
    assert cursor == (200 if count >= 200 else None)
    assert previous is None


@pytest.mark.parametrize("options", [
    {"latest": True, "after_ordinal": 0},
    {"before_ordinal": 2, "after_ordinal": 0},
    {"latest": True, "before_ordinal": 2},
    {"before_ordinal": 0},
    {"after_ordinal": -1},
])
def test_message_page_rejects_incompatible_cursors(repository, options):
    conversation = repository.create()
    with pytest.raises(WorkbenchError) as error:
        repository.list_message_page(conversation.id, **options)
    assert error.value.code is WorkbenchErrorCode.invalid_argument


def test_backwards_page_anchor_stays_stable_on_concurrent_append(repository):
    conversation = repository.create()
    for index in range(6):
        repository.append_message(
            conversation.id, request_id="r", role=MessageRole.user,
            kind=MessageKind.message, body={"content": str(index)},
        )
    tail, _, anchor = repository.list_message_page(conversation.id, latest=True, limit=3)
    repository.append_message(
        conversation.id, request_id="new", role=MessageRole.user,
        kind=MessageKind.message, body={"content": "new"},
    )
    older, _, anchor = repository.list_message_page(conversation.id, before_ordinal=anchor, limit=3)
    assert [item.ordinal for item in older + tail] == list(range(1, 7))
    assert anchor is None


@pytest.mark.parametrize("options", [{}, {"latest": True}, {"before_ordinal": 4}])
def test_message_page_requires_visible_conversation(repository, options):
    conversation = repository.create()
    repository.delete(conversation.id, conversation.revision)
    for conversation_id in (conversation.id, "missing"):
        with pytest.raises(WorkbenchError) as error:
            repository.list_message_page(conversation_id, **options)
        assert error.value.code is WorkbenchErrorCode.conversation_not_found


def test_append_message_missing_conversation(repository):
    with pytest.raises(WorkbenchError) as error:
        repository.append_message(
            "missing",
            request_id="r1",
            role=MessageRole.user,
            kind=MessageKind.message,
            body={"content": "内容"},
        )
    assert error.value.code == WorkbenchErrorCode.conversation_not_found


@pytest.mark.parametrize("count", [0, 199, 200, 201, 400, 1000])
def test_fixed_history_prefix_keeps_every_boundary_row(repository, count):
    conversation = repository.create()
    for ordinal in range(count):
        repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                                  kind=MessageKind.message, body={"content": str(ordinal)})
    upper = repository.capture_history_ordinal(conversation.id)
    assert upper == count
    repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                              kind=MessageKind.message, body={"content": "after capture"})
    records = []
    after = 0
    while True:
        page = repository.list_messages(conversation.id, after_ordinal=after,
                                        through_ordinal=upper)
        records.extend(page)
        if len(page) < 200:
            break
        after = page[-1].ordinal
    assert [item.ordinal for item in records] == list(range(1, count + 1))
    assert repository.capture_history_ordinal(conversation.id) == count + 1
    assert repository.list_messages(conversation.id, after_ordinal=count)[0].payload["content"] == "after capture"


def test_history_prefix_preserves_legacy_none_limit_and_soft_delete(repository):
    conversation = repository.create()
    for ordinal in range(3):
        repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                                  kind=MessageKind.message, body={"content": str(ordinal)})
    upper = repository.capture_history_ordinal(conversation.id)
    assert repository.list_messages(conversation.id, after_ordinal=1, limit=1) == repository.list_messages(
        conversation.id, after_ordinal=1, limit=1, through_ordinal=None)
    assert [item.ordinal for item in repository.list_messages(conversation.id, limit=0)] == [1]
    assert repository.list_messages(conversation.id, through_ordinal=0) == []
    assert repository.capture_history_ordinal("missing") == 0
    repository.delete(conversation.id, conversation.revision)
    assert [item.ordinal for item in repository.list_messages(conversation.id, through_ordinal=upper)] == [1, 2, 3]
    with pytest.raises(WorkbenchError):
        repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                                  kind=MessageKind.message, body={"content": "deleted"})


@pytest.mark.parametrize("mutation", ["update", "delete"])
def test_history_prefix_does_not_claim_snapshot_for_unsupported_raw_sql(repository, store, mutation):
    conversation = repository.create()
    for ordinal in range(2):
        repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                                  kind=MessageKind.message, body={"content": "original"})
    upper = repository.capture_history_ordinal(conversation.id)
    assert repository.list_messages(conversation.id, limit=1, through_ordinal=upper)[0].ordinal == 1
    # These are deliberately outside the supported append-only repository API.
    if mutation == "update":
        store.transaction(lambda connection: connection.execute(
            "UPDATE messages SET payload_json = ? WHERE conversation_id = ? AND ordinal = 2",
            ('{"role":"user","content":"raw edit"}', conversation.id)))
    else:
        store.transaction(lambda connection: connection.execute(
            "DELETE FROM messages WHERE conversation_id = ? AND ordinal = 2", (conversation.id,)))
    remaining = repository.list_messages(conversation.id, after_ordinal=1, through_ordinal=upper)
    assert [item.payload["content"] for item in remaining] == (["raw edit"] if mutation == "update" else [])


@pytest.mark.parametrize("failure", ["capture_fetch", "page_fetch", "page_decode"])
def test_history_read_failure_closes_cursor_and_releases_executor(store, monkeypatch, failure):
    import lv_trans.workbench.conversations as module
    repository = ConversationRepository(store)
    conversation = repository.create()
    repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                              kind=MessageKind.message, body={"content": "old"})
    closed = []

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchone(self):
            if failure == "capture_fetch":
                raise OSError("capture failed")
            return self.cursor.fetchone()

        def fetchall(self):
            if failure == "page_fetch":
                raise OSError("page failed")
            return self.cursor.fetchall()

        def close(self):
            self.cursor.close()
            closed.append(True)

    class Connection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, *args):
            return Cursor(self.connection.execute(*args))

    class TrackingStore:
        def execute(self, operation):
            return store.execute(lambda connection: operation(Connection(connection)))

    tracked = ConversationRepository(TrackingStore())
    if failure == "page_decode":
        def fail_decode(row):
            raise ValueError("decode failed")
        monkeypatch.setattr(module, "_row_to_message", fail_decode)
    with pytest.raises((OSError, ValueError)):
        if failure == "capture_fetch":
            tracked.capture_history_ordinal(conversation.id)
        else:
            tracked.list_messages(conversation.id, through_ordinal=1)
    assert closed == [True]
    assert store.execute(lambda connection: (connection.in_transaction, connection.execute("SELECT 1").fetchone())) == (False, (1,))


def test_history_prefix_close_between_pages_is_explicit(tmp_path):
    workbench = WorkbenchStore(tmp_path / "prefix-close.db")
    repository = ConversationRepository(workbench)
    conversation = repository.create()
    try:
        upper = repository.capture_history_ordinal(conversation.id)
        repository.list_messages(conversation.id, through_ordinal=upper)
        workbench.close()
        with pytest.raises(WorkbenchError) as error:
            repository.list_messages(conversation.id, through_ordinal=upper)
        assert error.value.code == WorkbenchErrorCode.store_closed
        assert not workbench._executor._thread.is_alive()
    finally:
        workbench.close()



def test_run_acceptance_appends_beyond_captured_history(repository, store):
    conversation = repository.create()
    repository.append_message(conversation.id, request_id="", role=MessageRole.user,
                              kind=MessageKind.message, body={"content": "old"})
    upper = repository.capture_history_ordinal(conversation.id)
    RunRepository(store).create_run(CreateRunInput(conversation_id=conversation.id,
        idempotency_key="new-run", request_digest="fixture"), user_text="accepted")
    assert [m.payload["content"] for m in repository.list_messages(conversation.id, through_ordinal=upper)] == ["old"]
    assert [m.payload["content"] for m in repository.list_messages(conversation.id)] == ["old", "accepted"]
