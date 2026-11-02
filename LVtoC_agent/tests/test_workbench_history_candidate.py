"""Explicit owned-copy schema candidate; never open default user storage."""
import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from lv_trans.workbench import history_index_candidate as candidate
from lv_trans.workbench.conversations import ConversationRepository
from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.history_index_candidate import (
    CandidateBudget, CandidateCancelled, CandidateHistoryStore, CandidateInvalid,
    CandidateLimit, CandidateSourceChanged, CandidateWorkspace,
)
from lv_trans.workbench.json_migration import run_json_migration
from lv_trans.workbench.locking import SingleInstanceLock
from lv_trans.workbench.models import CreateRunInput, MessageKind, MessageRole, DB_SCHEMA_VERSION
from lv_trans.workbench.runs import RunRepository
from lv_trans.workbench.service import project_model_request
from lv_trans.workbench.store import MIGRATIONS, WorkbenchStore, _statements_checksum

pytestmark = pytest.mark.integration


def budget(**changes):
    explicit = CandidateBudget(page_rows=20, read_seconds=30, rebuild_seconds=30,
                               close_seconds=0.02, wal_bytes=64 * 1024 * 1024, generations=8)
    return replace(explicit, **changes)


@pytest.fixture
def store(tmp_path):
    work = CandidateWorkspace.create(tmp_path / "owned-copy")
    result = CandidateHistoryStore(work, budget())
    yield result
    result.close()


def append(repository, cid, content, memory=False):
    return repository.append_message(cid, request_id="", role=MessageRole.system if memory else MessageRole.user,
        kind=MessageKind.tool_memory if memory else MessageKind.message,
        body={"content": content, "memory_key": "same", "subvi_paths": [] if memory else ["metadata.vi"]})


def seed(store, count=45):
    repository = ConversationRepository(store)
    cid = repository.create("synthetic candidate").id
    for ordinal in range(count):
        append(repository, cid, str(ordinal), memory=ordinal % 5 != 0)
    return repository, cid


def counts(store):
    return store.execute(lambda c: [c.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        for table in ("conversations", "messages", "runs", "run_events", "run_acceptances",
                      "import_records", "candidate_source", "candidate_facts")])


def test_default_store_and_migration_registry_remain_v2(tmp_path):
    assert DB_SCHEMA_VERSION == 2 and [row[0] for row in MIGRATIONS] == [1, 2]
    original = WorkbenchStore(tmp_path / "default.db")
    try:
        assert original.schema_versions() == [1, 2]
        assert original.execute(lambda c: c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'candidate_%'").fetchone()[0]) == 0
    finally:
        original.close()
    work = CandidateWorkspace.create(tmp_path / "explicit")
    selected = CandidateHistoryStore(work, budget())
    assert not selected.reads_enabled and selected.schema_versions() == [1, 2, 3, 4]
    selected.close()
    with pytest.raises(WorkbenchError) as error:
        WorkbenchStore(work.database)
    assert error.value.code == WorkbenchErrorCode.db_schema_future
    again = WorkbenchStore(tmp_path / "another-default.db")
    assert again.schema_versions() == [1, 2]
    again.close()


def test_candidate_requires_exclusive_marked_workspace(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(FileExistsError):
        CandidateWorkspace.create(existing)
    with pytest.raises(FileNotFoundError):
        CandidateWorkspace.reopen(existing)
    with pytest.raises(TypeError):
        CandidateHistoryStore(existing / "workbench.db", budget())
    assert not (existing / "workbench.db").exists()


@pytest.mark.parametrize("fields", [{"page_rows": 0}, {"page_rows": 201}, {"wal_bytes": True},
    {"read_seconds": float("inf")}, {"rebuild_seconds": 0}, {"close_seconds": -1}, {"generations": 0}])
def test_experimental_budgets_require_explicit_finite_bounds(fields):
    with pytest.raises(ValueError):
        budget(**fields)


@pytest.mark.parametrize("version", [1, 2])
def test_owned_v1_v2_candidate_upgrade_keeps_original_rows_and_checksums(tmp_path, version):
    work = CandidateWorkspace.create(tmp_path / "upgrade")
    connection = sqlite3.connect(str(work.database))
    connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,applied_at TEXT NOT NULL,checksum TEXT NOT NULL)")
    for number, statements, checksum in MIGRATIONS[:version]:
        for sql in statements:
            connection.execute(sql)
        connection.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (number, "original", checksum))
    connection.execute("INSERT INTO conversations(id,title,created_at,updated_at,revision) VALUES('legacy','old','now','now',1)")
    connection.execute("INSERT INTO messages VALUES('legacy-message','legacy',NULL,1,'user','message',1,?)", ('{"role":"user","content":"keep"}',))
    connection.commit()
    connection.close()
    selected = CandidateHistoryStore(work, budget())
    try:
        assert selected.schema_versions() == [1, 2, 3, 4]
        assert selected.execute(lambda c: c.execute("SELECT payload_json FROM messages").fetchone()[0]) == '{"role":"user","content":"keep"}'
        assert selected.execute(lambda c: c.execute("SELECT applied_at,checksum FROM schema_migrations WHERE version=1").fetchone()) == ("original", MIGRATIONS[0][2])
        assert selected.project_history("legacy", "current") == [{"role": "user", "content": "keep"}, {"role": "user", "content": "current"}]
    finally:
        selected.close()


def test_failed_candidate_migration_leaves_v2_data_usable(tmp_path, monkeypatch):
    work = CandidateWorkspace.create(tmp_path / "rollback")
    original = WorkbenchStore(work.database)
    repository, cid = seed(original, 1)
    original.close()
    bad = candidate.V3_STATEMENTS + ("NOT VALID SQL",)
    monkeypatch.setattr(candidate, "CANDIDATE_MIGRATION", (3, bad, _statements_checksum(bad)))
    with pytest.raises(sqlite3.OperationalError):
        CandidateHistoryStore(work, budget())
    reopened = WorkbenchStore(work.database)
    try:
        assert reopened.schema_versions() == [1, 2]
        assert reopened.execute(lambda c: c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'candidate_%'").fetchone()[0]) == 0
        append(ConversationRepository(reopened), cid, "new after rollback")
        assert [m.payload["content"] for m in ConversationRepository(reopened).list_messages(cid)] == ["0", "new after rollback"]
    finally:
        reopened.close()


def write_through(which, store, cid):
    if which == "conversation":
        append(ConversationRepository(store), cid, "ordinary")
    elif which == "run":
        request = CreateRunInput(conversation_id=cid, idempotency_key="candidate-run", request_digest="fixture")
        first = RunRepository(store).create_run(request, user_text="accepted user")
        second = RunRepository(store).create_run(request, user_text="ignored replay")
        assert first.created and not second.created
    else:
        source = Path(__file__).parent / "fixtures/workbench/conversations_schema2_full.json"
        local = store.workspace.directory / "synthetic-conversations.json"
        local.write_bytes(source.read_bytes())
        lock = SingleInstanceLock(store.workspace.directory / "synthetic.lock")
        assert lock.acquire()
        try:
            first = run_json_migration(store, local, lock=lock)
            second = run_json_migration(store, local, lock=lock)
            assert not first.already_imported and second.already_imported
        finally:
            lock.release()


@pytest.mark.parametrize("writer", ["conversation", "run", "json"])
@pytest.mark.parametrize("fail", [False, True])
def test_three_real_writers_share_atomic_candidate_updates(store, writer, fail):
    cid = ConversationRepository(store).create("writer").id
    before = counts(store)
    if fail:
        def broken(stage):
            raise RuntimeError("synthetic derived failure")
        store._fault_hook = broken
        with pytest.raises(sqlite3.OperationalError):
            write_through(writer, store, cid)
        store._fault_hook = None
        assert counts(store) == before
    else:
        write_through(writer, store, cid)
        assert store.execute(lambda c: c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]) == store.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_facts").fetchone()[0])
        assert store.execute(lambda c: c.execute("SELECT COALESCE(SUM(version),0) FROM candidate_source").fetchone()[0]) == counts(store)[1]


def test_index_reads_default_off_and_fixed_lease_excludes_later_append(store):
    repository, cid = seed(store, 45)
    expected = project_model_request(repository.list_messages(cid), "current")
    assert not store.reads_enabled and store.project_history(cid, "current") == expected
    store.reads_enabled = True
    with store.lease(cid) as lease:
        append(repository, cid, "later clear", memory=True)
        from lv_trans.workbench.service import _project_model_request_pages
        assert _project_model_request_pages(lease.pages(), "current") == expected
    current = project_model_request(repository.list_messages(cid), "current")
    assert store.project_history(cid, "current") == current
    assert any(item.get("content") == "later clear" and item.get("subvi_paths") == [] for item in current)


def test_invalid_index_falls_back_and_failed_rebuild_never_restores_old_source(store):
    repository, cid = seed(store)
    store.reads_enabled = True
    store.transaction(lambda c: c.execute("UPDATE candidate_facts SET payload_hash='bad' WHERE ordinal=1"))
    append(repository, cid, "new source message")
    before = project_model_request(repository.list_messages(cid), "current")
    assert store.project_history(cid, "current") == before
    def fail_publish(stage):
        if stage == "publish":
            append(repository, cid, "new during failed rebuild")
            raise RuntimeError("publish fixture failure")
    store._fault_hook = fail_publish
    with pytest.raises(RuntimeError, match="publish fixture failure"):
        store.rebuild(cid)
    store._fault_hook = None
    expected = project_model_request(repository.list_messages(cid), "current")
    assert store.project_history(cid, "current") == expected
    assert any(item.get("content") == "new during failed rebuild" for item in expected)
    store.rebuild(cid)
    assert store.project_history(cid, "current") == expected


@pytest.mark.parametrize("corrupt", [False, True])
def test_index_and_fallback_share_the_original_capture_watermark(store, monkeypatch, corrupt):
    repository, cid = seed(store, 5)
    expected = project_model_request(repository.list_messages(cid), "current")
    if corrupt:
        store.transaction(lambda c: c.execute("UPDATE candidate_facts SET payload_hash='bad' WHERE ordinal=1"))
    store.reads_enabled = True
    original = store.lease
    def append_before_lease(*args, **kwargs):
        append(repository, cid, "after capture")
        return original(*args, **kwargs)
    monkeypatch.setattr(store, "lease", append_before_lease)
    assert store.project_history(cid, "current") == expected
    assert repository.list_messages(cid)[-1].payload["content"] == "after capture"


@pytest.mark.parametrize("indexed", [False, True])
def test_source_rewrite_cannot_be_hidden_by_index_fallback(store, monkeypatch, indexed):
    repository, cid = seed(store, 5)
    store.reads_enabled = indexed
    original = store._anchor
    captures = []
    def rewrite_after_capture(target):
        result = original(target)
        if not captures:
            captures.append(result)
            store.transaction(lambda c: c.execute(
                "UPDATE messages SET payload_json=payload_json WHERE conversation_id=? AND ordinal=1", (cid,)))
        return result
    monkeypatch.setattr(store, "_anchor", rewrite_after_capture)
    with pytest.raises(CandidateSourceChanged):
        store.project_history(cid, "current")
    assert len(repository.list_messages(cid)) == 5


def test_cleanup_respects_generation_leases_and_close_is_bounded(store):
    _, cid = seed(store)
    lease = store.lease(cid)
    generation = lease.generation
    store.rebuild(cid)
    store.cleanup()
    assert store.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_generations WHERE id=?", (generation,)).fetchone()[0]) == 1
    lease.close()
    store.cleanup()
    assert store.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_generations WHERE id=?", (generation,)).fetchone()[0]) == 0


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("change", ["ordinal", "move", "delete"])
def test_candidate_rewrite_repairs_watermarks_and_invalidates_live_leases(store, indexed, change):
    repository, cid = seed(store, 1)
    destination = repository.create("destination").id
    append(repository, destination, "destination original")
    store.reads_enabled = indexed
    with store.lease(cid) as old, store.lease(destination) as target:
        if change == "ordinal":
            store.transaction(lambda c: c.execute(
                "UPDATE messages SET ordinal=7 WHERE conversation_id=?", (cid,)))
        elif change == "move":
            store.transaction(lambda c: c.execute(
                "UPDATE messages SET conversation_id=?,ordinal=7 WHERE conversation_id=?", (destination, cid)))
        else:
            store.transaction(lambda c: c.execute("DELETE FROM messages WHERE conversation_id=?", (cid,)))
        with pytest.raises(CandidateSourceChanged):
            list(old.pages())
        if change == "move":
            with pytest.raises(CandidateSourceChanged):
                list(target.pages())
        else:
            assert len(list(target.pages())) == 1
    assert store._anchor(cid)[2] == (7 if change == "ordinal" else 0)
    assert store._anchor(destination)[2] == (7 if change == "move" else 1)
    for current in (cid, destination):
        expected = project_model_request(repository.list_messages(current), "current")
        assert store.project_history(current, "current") == expected
        store.rebuild(current)
        with store.lease(current) as lease:
            assert [m.id for page in lease.pages() for m in page] == [m.id for m in repository.list_messages(current)]
        assert store.project_history(current, "current") == expected


def test_candidate_move_into_empty_conversation_creates_source_anchor(store):
    repository, cid = seed(store, 1)
    destination = repository.create("empty destination").id
    store.transaction(lambda c: c.execute(
        "UPDATE messages SET conversation_id=?,ordinal=9 WHERE conversation_id=?", (destination, cid)))
    assert store._anchor(destination)[2] == 9
    expected = project_model_request(repository.list_messages(destination), "current")
    assert store.project_history(destination, "current") == expected
    store.rebuild(destination)
    store.reads_enabled = True
    assert store.project_history(destination, "current") == expected


def _legacy_candidate(work, monkeypatch):
    def v3_only(self):
        self._apply_schema(3, MIGRATIONS + (candidate.CANDIDATE_MIGRATION,))
        self._executor.submit(lambda: self._connection.set_progress_handler(None, 0), cleanup=True)
    with monkeypatch.context() as scoped:
        scoped.setattr(CandidateHistoryStore, "_apply_migrations", v3_only)
        store = CandidateHistoryStore(work, budget())
    repository, cid = seed(store, 1)
    store.transaction(lambda c: c.execute(
        "UPDATE messages SET ordinal=7 WHERE conversation_id=?", (cid,)))
    assert store._anchor(cid)[2] == 1  # Actual v3 gap, retained as upgrade input.
    before = store.execute(lambda c: tuple(c.iterdump()))
    store.close()
    return cid, before


def test_v4_upgrade_repairs_old_candidate_without_rewriting_v3_checksum(tmp_path, monkeypatch):
    work = CandidateWorkspace.create(tmp_path / "v3-upgrade")
    cid, _ = _legacy_candidate(work, monkeypatch)
    store = CandidateHistoryStore(work, budget())
    try:
        assert store.schema_versions() == [1, 2, 3, 4]
        assert store.execute(lambda c: c.execute(
            "SELECT checksum FROM schema_migrations WHERE version=3").fetchone()[0]) == candidate.CANDIDATE_MIGRATION[2]
        assert store._anchor(cid)[2] == 7
        store.rebuild(cid)
        with store.lease(cid) as lease:
            assert [m.ordinal for page in lease.pages() for m in page] == [7]
    finally:
        store.close()


@pytest.mark.parametrize("failure", ["ddl", "rows", "bytes"])
def test_v4_failed_upgrade_preserves_complete_v3_candidate(tmp_path, monkeypatch, failure):
    work = CandidateWorkspace.create(tmp_path / "v3-rollback")
    _, before = _legacy_candidate(work, monkeypatch)
    limits = budget()
    if failure == "ddl":
        statements = candidate.V4_STATEMENTS + ("NOT VALID SQL",)
        monkeypatch.setattr(candidate, "CANDIDATE_REPAIR_MIGRATION", (4, statements, _statements_checksum(statements)))
        error = sqlite3.OperationalError
    else:
        limits = budget(**{"initialization_rows" if failure == "rows" else "initialization_bytes": 1})
        if failure == "rows":
            connection = sqlite3.connect(str(work.database))
            try:
                # A second source row, without invoking the candidate insert UDFs.
                connection.execute("DROP TRIGGER candidate_append")
                connection.execute("INSERT INTO messages SELECT 'second',conversation_id,NULL,8,role,kind,payload_version,payload_json FROM messages")
                connection.execute(candidate.V3_STATEMENTS[9])
                connection.commit()
                before = tuple(connection.iterdump())
            finally:
                connection.close()
        error = CandidateLimit
    with pytest.raises(error):
        CandidateHistoryStore(work, limits)
    connection = sqlite3.connect(str(work.database))
    try:
        assert tuple(connection.iterdump()) == before
        assert [r[0] for r in connection.execute("SELECT version FROM schema_migrations ORDER BY version")] == [1, 2, 3]
    finally:
        connection.close()


@pytest.mark.parametrize("reason", ["cancel", "deadline", "wal", "generations"])
def test_explicit_candidate_limits_keep_source_data(store, reason):
    repository, cid = seed(store)
    expected = project_model_request(repository.list_messages(cid), "current")
    if reason == "cancel":
        event = threading.Event(); event.set()
        with pytest.raises(CandidateCancelled):
            store.lease(cid, cancel=event)
    elif reason == "deadline":
        with store.lease(cid) as lease:
            lease.deadline = 0
            with pytest.raises(CandidateLimit, match="deadline"):
                list(lease.pages())
    elif reason == "wal":
        store.budget = replace(store.budget, wal_bytes=1)
        with pytest.raises(CandidateLimit, match="wal"):
            store.lease(cid)
    else:
        store.budget = replace(store.budget, generations=1)
        with pytest.raises(CandidateLimit, match="generations"):
            store.rebuild(cid)
    assert store.project_history(cid, "current") == expected


def test_cancel_rebuild_then_explicit_reopen_preserves_new_messages(store):
    repository, cid = seed(store)
    event = threading.Event()
    def cancel(stage):
        if stage == "rebuild-batch":
            event.set()
    store._fault_hook = cancel
    with pytest.raises(CandidateCancelled):
        store.rebuild(cid, cancel=event)
    store._fault_hook = None
    append(repository, cid, "after cancellation")
    work, limits = store.workspace, store.budget
    store.close()
    reopened = CandidateHistoryStore(CandidateWorkspace.reopen(work.directory), limits)
    try:
        assert not reopened.reads_enabled
        reopened.rebuild(cid)
        reopened.reads_enabled = True
        assert any(item.get("content") == "after cancellation" for item in reopened.project_history(cid, "current"))
    finally:
        reopened.close()


def test_close_requests_owner_thread_release_without_cross_thread_sqlite_close(store):
    _, cid = seed(store)
    opened, release = threading.Event(), threading.Event()
    errors = []
    def read():
        try:
            with store.lease(cid) as lease:
                opened.set()
                assert release.wait(5)
                list(lease.pages())
        except CandidateCancelled:
            pass
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=read)
    worker.start()
    try:
        assert opened.wait(5)
        with pytest.raises(CandidateLimit, match="active-leases"):
            store.close()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and not errors
    assert not store._leases
    store.close()
    assert not store._executor._thread.is_alive()


@pytest.fixture
def candidate_engine(store, tmp_path):
    from test_workbench_execution import FakeScheduler
    from lv_trans.agent.config import EffectiveRunConfig
    from lv_trans.agent.context import ContextEngine
    from lv_trans.agent.prompts import CompiledPrompt
    from lv_trans.application.ports import ExecutionContextConsumer
    from lv_trans.contracts.budgets import MODEL_CALL, estimate_context_chars
    from lv_trans.desktop_tools import DesktopToolRegistry
    from lv_trans.workbench.approvals import ApprovalService
    from lv_trans.workbench.events import CommittedEventHub
    from lv_trans.workbench.execution import ExecutionEngine
    from lv_trans.workbench.runs import RunCommitter

    class Client(ExecutionContextConsumer):
        def bind_execution_context(self, context):
            self.context = context
        def agent_stream(self, messages, stop_event, registry, **kwargs):
            self.messages = messages
            registry.authorize_from_messages(messages)
            self.authorization = (registry.authorized_vi_paths(), registry._discovered_subvi_paths,
                                  registry._main_to_subvis)
            prepared = ContextEngine().prepare(messages, (), CompiledPrompt((), None, "fixture", 0),
                                               EffectiveRunConfig())
            with self.context.preparing_context():
                assert self.context.measure_context(estimate_context_chars(prepared.messages))
            ticket = self.context.scope.begin(MODEL_CALL)
            self.context.ledger.finish(ticket)
            self.prepared = prepared
            self.counts = self.context.ledger.observation()
            self.measures = self.context.ledger.measurements()
            yield "offline answer"

    repository = ConversationRepository(store)
    runs = RunRepository(store)
    scheduler = FakeScheduler()
    client = Client()
    registry = DesktopToolRegistry(output_root=tmp_path / "scoped-registry")
    engine = ExecutionEngine(run_committer=RunCommitter(runs, CommittedEventHub()), run_repository=runs,
        conversations=repository, approvals=ApprovalService(launch_session="candidate"), scheduler=scheduler,
        client_factory=lambda: client, registry_factory=lambda: registry)
    yield engine, scheduler, client, runs
    engine.shutdown(wait_timeout=0.1)


@pytest.mark.parametrize("mode", ["pages", "indexed", "fallback"])
def test_scoped_engine_input_matches_full_output_authority_and_existing_budget(store, candidate_engine, mode):
    from lv_trans.agent.config import EffectiveRunConfig
    from lv_trans.agent.context import ContextEngine
    from lv_trans.agent.prompts import CompiledPrompt
    from lv_trans.common.message_quotes import bounded_message_quote
    from lv_trans.contracts.budgets import estimate_context_chars
    from lv_trans.workbench.history_index_candidate import CandidateHistoryInput
    engine, scheduler, client, runs = candidate_engine
    repository, cid = seed(store, 205)
    quote = bounded_message_quote("synthetic-quote", "assistant", "convert to C C:/quoted-only.vi")
    records = repository.list_messages(cid) + repository.list_messages(cid, after_ordinal=200)
    assert len(records) == 205
    expected = project_model_request(records, "current", quote)
    prepared = ContextEngine().prepare(expected, (), CompiledPrompt((), None, "fixture", 0), EffectiveRunConfig())
    store.reads_enabled = mode != "pages"
    if mode == "fallback":
        store.transaction(lambda c: c.execute("UPDATE candidate_facts SET payload_hash='bad' WHERE ordinal=1"))
    history = CandidateHistoryInput(store, cid, "current", quote)
    quote["content"] = "mutated caller data"
    accepted = engine.submit(conversation_id=cid, idempotency_key="scoped", request_digest="fixed",
                             messages=history, user_text="current")
    assert not store._leases
    assert history.context is client.context
    assert client.context.ledger.request_id == accepted.request_id
    assert client.context.owner_resources.observation().active == 0
    again = engine.submit(conversation_id=cid, idempotency_key="scoped", request_digest="fixed",
                          messages=history, user_text="current")
    assert again.request_id == accepted.request_id  # Must not rebind/reconsume history.
    scheduler.run_next()
    assert client.messages == expected and client.prepared == prepared
    assert client.authorization == ([], [], {})
    assert client.counts == dict(model_call=1, http_attempt=0, stage_attempt=0, tool_call=0, resource=0)
    assert client.measures["context_chars"] == estimate_context_chars(prepared.messages)
    assert runs.get_run(accepted.request_id).status == "completed"
    persisted = repository.list_messages(cid) + repository.list_messages(cid, after_ordinal=200)
    assert len(persisted) == 207
    assert sum(m.payload.get("content") == "current" for m in persisted) == 1


@pytest.mark.parametrize("ended", ["root", "child", "sealed"])
def test_scoped_reader_refuses_ended_scope_before_connection_and_releases_generation(store, monkeypatch, ended):
    from lv_trans.application.context import AdmissionRejected, ExecutionContext
    _, cid = seed(store)
    context = ExecutionContext()
    target = context.child() if ended == "child" else context
    if ended == "sealed":
        context.ledger.seal()
    else:
        target.cancel()
    def no_connection(*args, **kwargs):
        pytest.fail("Canceled scopes must not open a SQLite reader")
    monkeypatch.setattr(candidate.sqlite3, "connect", no_connection)
    with pytest.raises(AdmissionRejected):
        store.lease(cid, execution_context=target)
    assert not store._leases and context.owner_resources.observation().active == 0


def test_scoped_resource_budget_rejects_before_sqlite_and_keeps_other_owner(store, monkeypatch):
    from lv_trans.application.context import BudgetExceeded, ExecutionContext
    _, cid = seed(store)
    context = ExecutionContext()
    completed = threading.Event()
    owner = context.owner_resources.acquire(object(), completed.is_set, context.scope)
    def no_connection(*args, **kwargs):
        pytest.fail("No new physical connection when RESOURCE capacity is exhausted")
    monkeypatch.setattr(candidate.sqlite3, "connect", no_connection)
    try:
        with pytest.raises(BudgetExceeded):
            store.lease(cid, execution_context=context)
        assert not store._leases and context.ledger.observation()["resource"] == 1
    finally:
        completed.set(); owner.request_close(); context.owner_resources.reap()
    assert context.ledger.observation()["resource"] == 0


@pytest.mark.parametrize("failure", ["connect", "read"])
def test_scoped_reader_error_releases_resource_and_generation(store, monkeypatch, failure):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store)
    context = ExecutionContext()
    if failure == "connect":
        def broken(*args, **kwargs):
            raise OSError("owned reader fixture")
        monkeypatch.setattr(candidate.sqlite3, "connect", broken)
    else:
        def broken(self):
            raise OSError("owned reader fixture")
            yield []
        monkeypatch.setattr(candidate.CandidateReadLease, "_pages", broken)
    with pytest.raises(OSError, match="owned reader fixture"):
        with store.lease(cid, execution_context=context) as lease:
            list(lease.pages())
    assert context.ledger.observation()["resource"] == 0
    assert context.owner_resources.observation().active == 0 and not store._leases


def test_engine_cancel_during_candidate_projection_is_prequeue_and_closes_physical_reader(
        store, candidate_engine, monkeypatch):
    from lv_trans.workbench.history_index_candidate import CandidateHistoryInput
    engine, scheduler, client, runs = candidate_engine
    _, cid = seed(store)
    store.reads_enabled = True
    entered, release = threading.Event(), threading.Event()
    original = candidate.CandidateReadLease._pages
    contexts = []
    def blocked(self):
        contexts.append(self.cancel.context)
        assert self.cancel.context.ledger.observation()["resource"] == 1
        entered.set()
        assert release.wait(5)
        yield from original(self)
    monkeypatch.setattr(candidate.CandidateReadLease, "_pages", blocked)
    results, errors = [], []
    history = CandidateHistoryInput(store, cid, "current")
    def submit():
        try:
            results.append(engine.submit(conversation_id=cid, idempotency_key="cancel-history",
                request_digest="fixed", messages=history, user_text="current"))
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=submit)
    worker.start()
    try:
        assert entered.wait(5)
        accepted = runs.get_run_by_idempotency_key(cid, "cancel-history")
        engine.cancel(conversation_id=cid, request_id=accepted.request_id)
    finally:
        release.set(); worker.join(5)
    assert not worker.is_alive() and not errors
    assert results[0].status == "canceled" and not scheduler.pending()
    assert contexts[0].owner_resources.observation().active == 0
    assert contexts[0].ledger.observation()["resource"] == 0 and not store._leases


def test_scoped_cancel_keeps_physical_resource_pending_until_owner_closes(store):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store)
    root = ExecutionContext()
    child, sibling = root.child(), root.child()
    with store.lease(cid, execution_context=child) as lease:
        child.cancel()
        state = root.owner_resources.observation()
        assert state.active == state.pending == 1
        assert root.ledger.observation()["resource"] == 1
        sibling.scope.epoch()  # Sibling authority remains live.
        with pytest.raises(CandidateCancelled):
            list(lease.pages())
    assert root.owner_resources.observation().active == 0
    assert root.ledger.observation()["resource"] == 0 and not store._leases


def test_page_fallback_checks_scope_after_the_last_source_read(store, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    original = ConversationRepository.list_messages
    def cancel_after_read(repository, *args, **kwargs):
        rows = original(repository, *args, **kwargs)
        context.cancel()
        return rows
    monkeypatch.setattr(ConversationRepository, "list_messages", cancel_after_read)
    with pytest.raises(CandidateCancelled):
        store.project_history(cid, "current", execution_context=context)
    assert context.ledger.observation()["resource"] == 0 and not store._leases


def test_engine_consumer_exception_closes_reader_and_keeps_accepted_user_fact(
        store, candidate_engine, monkeypatch):
    from lv_trans.workbench.history_index_candidate import CandidateHistoryInput
    from lv_trans.workbench import service as service_module
    engine, scheduler, client, runs = candidate_engine
    repository, cid = seed(store, 5)
    store.reads_enabled = True
    def broken(*args, **kwargs):
        assert client.context.ledger.observation()["resource"] == 1
        raise RuntimeError("private projection diagnostic")
    monkeypatch.setattr(service_module, "_project_model_request_pages", broken)
    with pytest.raises(WorkbenchError) as error:
        engine.submit(conversation_id=cid, idempotency_key="projection-error", request_digest="fixed",
                      messages=CandidateHistoryInput(store, cid, "current"), user_text="current")
    assert error.value.code == WorkbenchErrorCode.internal
    record = runs.get_run_by_idempotency_key(cid, "projection-error")
    assert record.status == "failed" and not scheduler.pending()
    assert [m.payload["content"] for m in repository.list_messages(cid)] == [str(i) for i in range(5)] + ["current"]
    assert client.context.owner_resources.observation().active == 0
    assert client.context.ledger.observation()["resource"] == 0 and not store._leases


@pytest.mark.parametrize("mode", ["pages", "indexed", "fallback"])
def test_scoped_input_cleared_memory_never_restores_old_path_authority(store, candidate_engine, mode):
    from lv_trans.workbench.history_index_candidate import CandidateHistoryInput
    engine, scheduler, client, runs = candidate_engine
    repository, cid = seed(store)
    repository.append_message(cid, request_id="", role=MessageRole.system, kind=MessageKind.tool_memory,
        body={"memory_key": "paths", "content": "old", "local_path": "C:/old-main.vi",
              "subvi_paths": ["C:/old-child.vi"], "obsolete": {"approved": True}})
    repository.append_message(cid, request_id="", role=MessageRole.system, kind=MessageKind.tool_memory,
        body={"memory_key": "paths", "content": "cleared", "subvi_paths": []})
    expected = project_model_request(repository.list_messages(cid), "current")
    store.reads_enabled = mode != "pages"
    if mode == "fallback":
        store.transaction(lambda c: c.execute("UPDATE candidate_facts SET payload_hash='bad' WHERE ordinal=1"))
    accepted = engine.submit(conversation_id=cid, idempotency_key="clear-authority", request_digest="fixed",
        messages=CandidateHistoryInput(store, cid, "current"), user_text="current")
    scheduler.run_next()
    assert client.messages == expected
    memory = [m for m in client.messages if m.get("memory_key") == "paths"]
    assert len(memory) == 1 and memory[0]["subvi_paths"] == []
    assert "local_path" not in memory[0] and "obsolete" not in memory[0]
    assert client.authorization == ([], [], {})
    assert runs.get_run(accepted.request_id).status == "completed"
    assert not store._leases and client.context.ledger.observation()["resource"] == 0


@pytest.mark.parametrize("mode", ["pages", "indexed", "fallback"])
@pytest.mark.parametrize("failure", [False, True])
def test_facade_selects_explicit_candidate_and_preserves_acceptance(
        store, candidate_engine, monkeypatch, mode, failure):
    from lv_trans.workbench.service import WorkbenchService
    from lv_trans.workbench.events import CommittedEventHub
    from lv_trans.workbench import service as service_module
    engine, scheduler, client, runs = candidate_engine
    repository, cid = seed(store, 205)
    source = repository.list_messages(cid)[0]
    facade = WorkbenchService(store=store, conversations=repository, runs=runs,
        run_committer=engine._committer, hub=CommittedEventHub(), approvals=engine._approvals,
        grants=None, picker=None, engine=engine, launch_session="candidate-facade")
    store.reads_enabled = mode != "pages"
    if mode == "fallback":
        store.transaction(lambda c: c.execute("UPDATE candidate_facts SET payload_hash='bad' WHERE ordinal=1"))
    captured = []
    project = store.project_history
    def observed(*args, **kwargs):
        record = runs.get_run_by_idempotency_key(cid, "facade")
        assert record is not None
        assert kwargs["execution_context"].ledger.request_id == record.request_id
        captured.append(kwargs["anchor"])
        return project(*args, **kwargs)
    monkeypatch.setattr(store, "project_history", observed)
    if failure:
        def broken(*args, **kwargs):
            raise OSError("projection fixture")
        monkeypatch.setattr(service_module, "_project_model_request_pages", broken)
        with pytest.raises(WorkbenchError) as error:
            facade.send_message(cid, "current", idempotency_key="facade", quote_message_id=source.id)
        assert error.value.code == WorkbenchErrorCode.internal
        record = runs.get_run_by_idempotency_key(cid, "facade")
        assert record.status == "failed" and not scheduler.pending()
    else:
        record = facade.send_message(cid, "current", idempotency_key="facade", quote_message_id=source.id)
        scheduler.run_next()
        persisted = repository.list_messages(cid) + repository.list_messages(cid, after_ordinal=200)
        quote = next(m.payload["quoted_message"] for m in persisted if m.payload.get("content") == "current")
        expected = project_model_request(persisted[:205], "current", quote)
        assert client.messages == expected and client.authorization == ([], [], {})
        assert runs.get_run(record.request_id).status == "completed"
    replay = facade.send_message(cid, "current", idempotency_key="facade", quote_message_id=source.id)
    assert replay.request_id == record.request_id and len(captured) == 1
    persisted = repository.list_messages(cid) + repository.list_messages(cid, after_ordinal=200)
    assert sum(m.payload.get("content") == "current" for m in persisted) == 1
    assert not store._leases and client.context.owner_resources.observation().active == 0
    assert client.context.ledger.observation()["resource"] == 0


def test_facade_candidate_anchor_failure_precedes_acceptance(store, candidate_engine, monkeypatch):
    from types import SimpleNamespace
    from lv_trans.workbench.run_application import RunApplicationService
    engine, scheduler, client, runs = candidate_engine
    repository, cid = seed(store, 5)
    def broken(*args, **kwargs):
        raise OSError("anchor fixture")
    monkeypatch.setattr(store, "_anchor", broken)
    service = SimpleNamespace(_store=store, conversations=repository, runs=runs, engine=engine,
        _require_visible_conversation=lambda cid: None,
        settings=SimpleNamespace(capture_run=lambda *args: SimpleNamespace(summary=lambda: {})))
    with pytest.raises(OSError, match="anchor fixture"):
        RunApplicationService(service).submit(cid, "current", idempotency_key="anchor-failure")
    assert runs.get_run_by_idempotency_key(cid, "anchor-failure") is None
    assert [m.payload["content"] for m in repository.list_messages(cid)] == [str(i) for i in range(5)]
    assert not scheduler.pending() and not store._leases


@pytest.mark.parametrize("field,value", [
    ("rebuild_rows", -1), ("rebuild_bytes", True),
    ("cleanup_generations", 1.5), ("cleanup_facts", -1),
])
def test_maintenance_budget_validation_keeps_explicit_caps(field, value):
    with pytest.raises(ValueError):
        budget(**{field: value})


@pytest.mark.parametrize("field", ["rebuild_rows", "rebuild_bytes"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_maintenance_rebuild_exact_caps_keep_complete_source(store, field, delta):
    from lv_trans.application.context import ExecutionContext
    repository, cid = seed(store, 5)
    expected = project_model_request(repository.list_messages(cid), "current")
    total = 5 if field == "rebuild_rows" else store.execute(lambda c: c.execute(
        "SELECT SUM(LENGTH(CAST(payload_json AS BLOB))) FROM messages WHERE conversation_id=?", (cid,)).fetchone()[0])
    store.budget = replace(store.budget, page_rows=2, **{field: total + delta})
    context = ExecutionContext()
    if delta < 0:
        with pytest.raises(CandidateLimit, match=field.replace("_", "-")):
            store.rebuild(cid, execution_context=context)
    else:
        store.rebuild(cid, execution_context=context)
    store.reads_enabled = True
    assert store.project_history(cid, "current") == expected
    assert len(repository.list_messages(cid)) == 5
    assert not store._candidate_jobs
    assert context.ledger.observation()["resource"] == 0
    assert context.owner_resources.observation().active == 0


def test_maintenance_reader_resource_admission_precedes_connection(store, monkeypatch):
    from lv_trans.application.context import BudgetExceeded, ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    done = threading.Event()
    owner = context.owner_resources.acquire(object(), done.is_set, context.scope)
    def forbidden(*args, **kwargs):
        pytest.fail("Exhausted RESOURCE must refuse before opening maintenance reader")
    monkeypatch.setattr(candidate.sqlite3, "connect", forbidden)
    try:
        with pytest.raises(BudgetExceeded):
            store.rebuild(cid, execution_context=context)
        assert not store._candidate_jobs
        assert context.ledger.observation()["resource"] == 1
    finally:
        done.set()
        owner.request_close()
        context.owner_resources.reap()


@pytest.mark.parametrize("ended", ["root", "child", "sealed"])
def test_maintenance_ended_scope_does_not_mutate_index(store, ended):
    from lv_trans.application.context import AdmissionRejected, ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    target = context.child() if ended == "child" else context
    before = counts(store)
    if ended == "sealed":
        context.ledger.seal()
    else:
        target.cancel()
    with pytest.raises(AdmissionRejected):
        store.rebuild(cid, execution_context=target)
    assert counts(store) == before and not store._candidate_jobs


def test_maintenance_scope_cancel_retains_new_fact_and_physical_reader_until_close(store):
    from lv_trans.application.context import ExecutionContext
    repository, cid = seed(store, 5)
    store.budget = replace(store.budget, page_rows=2)
    context = ExecutionContext()
    child = context.child()
    observed = []
    def cancel_after_batch(stage):
        if stage == "rebuild-batch":
            append(repository, cid, "new during cancellation")
            assert context.ledger.observation()["resource"] == 1
            child.cancel()
            observation = context.owner_resources.observation()
            observed.append((observation.active, observation.pending))
    store._fault_hook = cancel_after_batch
    try:
        with pytest.raises(CandidateCancelled):
            store.rebuild(cid, execution_context=child)
    finally:
        store._fault_hook = None
    assert observed == [(1, 1)]
    assert not store._candidate_jobs
    assert context.owner_resources.observation().active == 0
    assert context.ledger.observation()["resource"] == 0
    store.reads_enabled = True
    assert store.project_history(cid, "current") == project_model_request(repository.list_messages(cid), "current")
    assert any(m.payload["content"] == "new during cancellation" for m in repository.list_messages(cid))
    assert store.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_generations WHERE status='building'").fetchone()[0]) == 0


def _maintenance_retired_pair(store):
    _, cid = seed(store, 5)
    first = store.lease(cid)
    try:
        store.rebuild(cid)
        second = store.lease(cid)
        try:
            store.rebuild(cid)
        finally:
            second.close()
    finally:
        first.close()
    return cid


@pytest.mark.parametrize("field,limit", [("cleanup_generations", 1), ("cleanup_facts", 9)])
def test_maintenance_cleanup_cap_rolls_back_all_deletions(store, field, limit):
    from lv_trans.application.context import ExecutionContext
    cid = _maintenance_retired_pair(store)
    before = counts(store)
    store.budget = replace(store.budget, page_rows=1, **{field: limit})
    with pytest.raises(CandidateLimit, match=field.replace("_", "-")):
        store.cleanup(execution_context=ExecutionContext())
    assert counts(store) == before and not store._candidate_jobs
    store.budget = replace(store.budget, **{field: limit + 1})
    assert store.cleanup() == 2
    store.reads_enabled = True
    assert store.project_history(cid, "current")[-1]["content"] == "current"


@pytest.mark.parametrize("failure", ["cancel", "exception"])
def test_maintenance_cleanup_failure_releases_job_and_rolls_back(store, failure):
    from lv_trans.application.context import ExecutionContext
    _maintenance_retired_pair(store)
    before = counts(store)
    context = ExecutionContext()
    def fail(stage):
        if stage == "cleanup-generation":
            if failure == "cancel":
                context.cancel()
            else:
                raise RuntimeError("cleanup fixture")
    store._fault_hook = fail
    try:
        with pytest.raises(CandidateCancelled if failure == "cancel" else RuntimeError):
            store.cleanup(execution_context=context)
    finally:
        store._fault_hook = None
    assert counts(store) == before and not store._candidate_jobs
    assert context.owner_resources.observation().active == 0
    assert store.cleanup() == 2


def test_maintenance_close_waits_for_reader_owner_then_reopens_cleanly(store):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    entered, release = threading.Event(), threading.Event()
    errors = []
    def gated(stage):
        if stage == "rebuild-batch":
            entered.set()
            assert release.wait(5)
    store._fault_hook = gated
    def rebuild():
        try:
            store.rebuild(cid, execution_context=context)
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=rebuild)
    worker.start()
    try:
        assert entered.wait(5)
        with pytest.raises(CandidateLimit, match="active-maintenance"):
            store.close()
        assert context.ledger.observation()["resource"] == 1
        assert store._candidate_jobs
    finally:
        release.set()
        worker.join(5)
        store._fault_hook = None
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], CandidateCancelled)
    assert not store._candidate_jobs and context.ledger.observation()["resource"] == 0
    store.close()
    reopened = CandidateHistoryStore(CandidateWorkspace.reopen(store.workspace.directory), store.budget)
    try:
        assert len(ConversationRepository(reopened).list_messages(cid)) == 5
        assert reopened.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_generations WHERE status='building'").fetchone()[0]) == 0
    finally:
        reopened.close()


def test_maintenance_close_can_cancel_cleanup_before_transaction_commits(store):
    from lv_trans.application.context import ExecutionContext
    _maintenance_retired_pair(store)
    before = counts(store)
    context = ExecutionContext()
    entered, release = threading.Event(), threading.Event()
    errors = []
    def gated(stage):
        if stage == "cleanup-generation":
            entered.set()
            assert release.wait(3)
    store._fault_hook = gated
    def cleanup():
        try:
            store.cleanup(execution_context=context)
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=cleanup)
    worker.start()
    try:
        assert entered.wait(5)
        with pytest.raises(CandidateLimit, match="active-maintenance"):
            store.close()
    finally:
        release.set()
        worker.join(5)
        store._fault_hook = None
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], CandidateCancelled)
    assert not store._candidate_jobs and context.ledger.observation()["resource"] == 0
    store.close()
    reopened = CandidateHistoryStore(CandidateWorkspace.reopen(store.workspace.directory), store.budget)
    try:
        assert counts(reopened) == before
    finally:
        reopened.close()


@pytest.mark.parametrize("mode", ["rebuild", "lease"])
def test_maintenance_opening_reader_stays_charged_until_connect_exits(store, monkeypatch, mode):
    from lv_trans.application.context import BudgetExceeded, ExecutionContext
    _, cid = seed(store, 5)
    root = ExecutionContext()
    child = root.child()
    entered, release = threading.Event(), threading.Event()
    original = candidate.sqlite3.connect
    errors = []
    def gated_connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return connection
    monkeypatch.setattr(candidate.sqlite3, "connect", gated_connect)
    def run():
        try:
            if mode == "rebuild":
                store.rebuild(cid, execution_context=child)
            else:
                with store.lease(cid, execution_context=child) as lease:
                    list(lease.pages())
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(5)
        child.cancel()
        state = root.owner_resources.observation()
        assert state.active == state.pending == 1
        assert root.ledger.observation()["resource"] == 1
        with pytest.raises(BudgetExceeded):
            root.owner_resources.acquire(object(), lambda: False, root.child().scope)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], CandidateCancelled)
    assert root.owner_resources.observation().active == 0
    assert root.ledger.observation()["resource"] == 0
    assert not store._candidate_jobs and not store._leases


def test_maintenance_success_has_no_postpublish_invalidation_transaction(store, monkeypatch):
    _, cid = seed(store, 5)
    original = store.transaction
    published = []
    def checked(operation):
        if published:
            pytest.fail("A committed successful publication must not run a failure marker")
        result = original(operation)
        ready = store.execute(lambda c: c.execute("SELECT id FROM candidate_generations WHERE status='ready' ORDER BY id DESC LIMIT 1").fetchone()[0])
        if ready > 1:
            published.append(ready)
        return result
    monkeypatch.setattr(store, "transaction", checked)
    assert store.rebuild(cid) == published[0]


def test_maintenance_marker_failure_keeps_primary_error_and_resources_visible(store, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    original = store.transaction
    marker = []
    primary = RuntimeError("primary rebuild fixture")
    cleanup = OSError("marker fixture")
    def fail(stage):
        if stage == "rebuild-batch":
            marker.append(True)
            raise primary
    def checked(operation):
        if marker:
            raise cleanup
        return original(operation)
    store._fault_hook = fail
    monkeypatch.setattr(store, "transaction", checked)
    try:
        with pytest.raises(RuntimeError, match="primary rebuild fixture") as error:
            store.rebuild(cid, execution_context=context)
        assert error.value is primary and error.value.__cause__ is cleanup
        assert context.ledger.observation()["resource"] == 0
        assert context.owner_resources.observation().active == 0
        assert not store._candidate_jobs
    finally:
        store._fault_hook = None
        monkeypatch.setattr(store, "transaction", original)
    # A failed bookkeeping write is not falsely reported as completed recovery.
    assert store.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_generations WHERE status='building'").fetchone()[0]) == 1


@pytest.mark.parametrize("failure", ["connect", "read", "publish"])
def test_maintenance_reader_fault_releases_charge_and_preserves_source(store, monkeypatch, failure):
    from lv_trans.application.context import ExecutionContext
    repository, cid = seed(store, 5)
    context = ExecutionContext()
    original = candidate.sqlite3.connect
    closed = []
    class Reader:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            if sql.startswith("SELECT ordinal"):
                raise OSError("reader fixture")
            return self.connection.execute(sql, *args)
        def close(self):
            self.connection.close()
            closed.append(True)
    def connect(*args, **kwargs):
        if failure == "connect":
            raise OSError("reader fixture")
        return Reader(original(*args, **kwargs))
    if failure != "publish":
        monkeypatch.setattr(candidate.sqlite3, "connect", connect)
    else:
        def fail_publish(stage):
            if stage == "publish":
                raise OSError("reader fixture")
        store._fault_hook = fail_publish
    try:
        with pytest.raises(OSError, match="reader fixture"):
            store.rebuild(cid, execution_context=context)
    finally:
        store._fault_hook = None
    assert closed == ([True] if failure == "read" else [])
    assert context.ledger.observation()["resource"] == 0
    assert context.owner_resources.observation().active == 0 and not store._candidate_jobs
    assert len(repository.list_messages(cid)) == 5
    assert store.execute(lambda c: c.execute("SELECT COUNT(*) FROM candidate_generations WHERE status='building'").fetchone()[0]) == 0


@pytest.mark.parametrize("field", ["rebuild_rows", "rebuild_bytes"])
def test_maintenance_zero_cap_rejects_before_payload_decoding(store, monkeypatch, field):
    _, cid = seed(store, 5)
    store.budget = replace(store.budget, **{field: 0})
    def forbidden(*args, **kwargs):
        pytest.fail("Rejected payloads must not be decoded or hashed")
    monkeypatch.setattr(candidate, "_key", forbidden)
    monkeypatch.setattr(candidate, "_hash", forbidden)
    with pytest.raises(CandidateLimit, match=field.replace("_", "-")):
        store.rebuild(cid)
    assert not store._candidate_jobs


@pytest.mark.parametrize("construction", [False, True])
def test_maintenance_failed_lease_close_keeps_generation_until_owner_retry(store, monkeypatch, construction):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    original = candidate.sqlite3.connect
    allowed = threading.Event()
    primary = OSError("constructor read fixture")
    cleanup = OSError("physical close fixture")
    class Reader:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            if construction and sql.startswith("SELECT value"):
                raise primary
            return self.connection.execute(sql, *args)
        def close(self):
            if not allowed.is_set():
                raise cleanup
            self.connection.close()
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Reader(original(*a, **k)))
    lease = None
    if construction:
        with pytest.raises(OSError) as error:
            store.lease(cid, execution_context=context)
        assert error.value is primary and error.value.__cause__ is cleanup
    else:
        lease = store.lease(cid, execution_context=context)
        with pytest.raises(OSError, match="physical close fixture"):
            lease.close()
    try:
        assert store._leases
        assert context.owner_resources.observation().active == 1
        assert context.ledger.observation()["resource"] == 1
        with pytest.raises(CandidateLimit, match="active-leases"):
            store.close()
        assert store._leases
    finally:
        allowed.set()
        store.close()  # Same owner explicitly retries failed closes, once.
    assert not store._leases and not store._failed_readers
    assert context.owner_resources.observation().active == 0
    assert context.ledger.observation()["resource"] == 0
    if lease is not None:
        lease.close()  # A repeated close must not decrement the generation twice.


def test_maintenance_failed_rebuild_close_can_only_retry_after_owner_exits(store, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    _, cid = seed(store, 5)
    context = ExecutionContext()
    original = candidate.sqlite3.connect
    allowed = threading.Event()
    class Reader:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def close(self):
            if not allowed.is_set():
                raise OSError("maintenance close fixture")
            self.connection.close()
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Reader(original(*a, **k)))
    with pytest.raises(OSError, match="maintenance close fixture"):
        store.rebuild(cid, execution_context=context)
    assert store._candidate_jobs and context.ledger.observation()["resource"] == 1
    with pytest.raises(CandidateLimit, match="active-maintenance"):
        store.close()
    allowed.set()
    store.close()
    assert not store._candidate_jobs
    assert context.owner_resources.observation().active == 0
    assert context.ledger.observation()["resource"] == 0


@pytest.mark.parametrize("stopped", [False, True])
def test_owner_candidate_admission_precedes_database_and_thread(tmp_path, monkeypatch, stopped):
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded, AdmissionRejected
    from lv_trans.contracts.budgets import BudgetPolicy
    from lv_trans.workbench import store as store_module
    context = ExecutionContext(TaskLedger("owned-init", policy=BudgetPolicy(resource=0 if not stopped else 1)))
    if stopped:
        context.cancel()
    workspace = CandidateWorkspace.create(tmp_path / "owned-admission")
    starts = []
    original = store_module.threading.Thread.start
    def start(thread):
        starts.append(thread)
        return original(thread)
    monkeypatch.setattr(store_module.threading.Thread, "start", start)
    with pytest.raises((BudgetExceeded, AdmissionRejected, CandidateCancelled)):
        CandidateHistoryStore(workspace, budget(), execution_context=context)
    assert not starts and not workspace.database.exists()
    assert context.ledger.observation()["resource"] == 0


def test_owner_candidate_resource_lasts_until_physical_close(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    workspace = CandidateWorkspace.create(tmp_path / "owned-lifetime")
    seen = []
    original = candidate.sqlite3.connect
    def connect(*args, **kwargs):
        seen.append(context.ledger.observation()["resource"])
        assert context.owner_resources.observation().active == 1
        return original(*args, **kwargs)
    monkeypatch.setattr(candidate.sqlite3, "connect", connect)
    store = CandidateHistoryStore(workspace, budget(), execution_context=context)
    try:
        assert seen == [1]
        assert store.schema_versions() == [1, 2, 3, 4]
        assert context.ledger.observation()["resource"] == 1
        context.cancel()
        assert context.owner_resources.observation().pending == 1
        assert context.ledger.observation()["resource"] == 1
        with pytest.raises((CandidateCancelled, InterruptedError)):
            store.execute(lambda c: pytest.fail("Canceled owner must not enter SQL"))
    finally:
        store.close()
    assert context.owner_resources.observation().active == 0
    assert context.ledger.observation()["resource"] == 0


def test_owner_candidate_initialization_failure_releases_resource(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    workspace = CandidateWorkspace.create(tmp_path / "owned-failure")
    original = candidate.CandidateHistoryStore._apply_pragmas
    def fail(self, connection):
        original(self, connection)
        raise OSError("owned initialization fixture")
    monkeypatch.setattr(candidate.CandidateHistoryStore, "_apply_pragmas", fail)
    with pytest.raises(OSError, match="owned initialization fixture"):
        CandidateHistoryStore(workspace, budget(), execution_context=context)
    assert context.owner_resources.observation().active == 0
    assert context.ledger.observation()["resource"] == 0


def test_owner_candidate_uncertain_thread_start_keeps_resource_until_observed_exit(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    workspace = CandidateWorkspace.create(tmp_path / "owned-start")
    original = threading.Thread.start
    def fail(thread):
        assert context.ledger.observation()["resource"] == 1
        raise OSError("thread start fixture")
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(OSError, match="thread start fixture") as error:
        CandidateHistoryStore(workspace, budget(), execution_context=context)
    assert not workspace.database.exists()
    assert context.owner_resources.observation().pending == 1
    assert context.ledger.observation()["resource"] == 1
    owner = error.value.store_owner
    # Resolve this synthetic delayed-start fixture; production never retries start.
    original(owner._executor._thread)
    owner.close()
    assert context.owner_resources.observation().active == 0
    assert context.ledger.observation()["resource"] == 0


def test_owner_candidate_migration_cancel_rolls_back_v3(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    workspace = CandidateWorkspace.create(tmp_path / "owned-migration")
    before = WorkbenchStore(workspace.database)
    before.close()
    statements = candidate.V3_STATEMENTS + ("SELECT cancel_owned_fixture()",)
    monkeypatch.setattr(candidate, "CANDIDATE_MIGRATION", (3, statements, _statements_checksum(statements)))
    original = CandidateHistoryStore._apply_pragmas
    def pragmas(self, connection):
        original(self, connection)
        connection.create_function("cancel_owned_fixture", 0, lambda: context.cancel() or 0)
    monkeypatch.setattr(CandidateHistoryStore, "_apply_pragmas", pragmas)
    with pytest.raises((CandidateCancelled, InterruptedError)):
        CandidateHistoryStore(workspace, budget(), execution_context=context)
    assert context.ledger.observation()["resource"] == 0
    reopened = WorkbenchStore(workspace.database)
    try:
        assert reopened.schema_versions() == [1, 2]
        assert reopened.execute(lambda c: c.execute("SELECT count(*) FROM sqlite_master WHERE name='candidate_metadata'").fetchone()[0]) == 0
    finally:
        reopened.close()


@pytest.mark.parametrize("initialization", [False, True])
def test_owner_candidate_failed_close_keeps_resource_and_recoverable_owner(tmp_path, monkeypatch, initialization):
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    workspace = CandidateWorkspace.create(tmp_path / "owned-close")
    original = candidate.sqlite3.connect
    close_allowed = threading.Event()
    captured = []
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def close(self):
            if not close_allowed.is_set():
                raise OSError("owned close fixture")
            return self.connection.close()
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Connection(original(*a, **k)))
    pragmas = CandidateHistoryStore._apply_pragmas
    primary = OSError("owned init fixture")
    def apply(self, connection):
        captured.append(self)
        pragmas(self, connection)
        if initialization:
            raise primary
    monkeypatch.setattr(CandidateHistoryStore, "_apply_pragmas", apply)
    store = None
    try:
        if initialization:
            with pytest.raises(OSError) as error:
                CandidateHistoryStore(workspace, budget(), execution_context=context)
            assert error.value is primary
            assert str(error.value.__cause__) == "owned close fixture"
            store = error.value.__cause__.store_owner
            assert store is captured[0]
        else:
            store = CandidateHistoryStore(workspace, budget(), execution_context=context)
            with pytest.raises(OSError, match="owned close fixture"):
                store.close()
        assert store._connection is not None and store._executor._thread.is_alive()
        assert context.ledger.observation()["resource"] == 1
        assert context.owner_resources.observation().pending == 1
        assert any(lease.key is store for lease in context.owner_resources._leases.values())
    finally:
        close_allowed.set()
        if store is not None:
            store.close()
    assert not store._executor._thread.is_alive()
    assert store._connection is None and context.ledger.observation()["resource"] == 0


@pytest.mark.parametrize("capacity", [1, 2])
def test_owner_candidate_maintenance_inherits_real_owner_budget(tmp_path, capacity):
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded
    from lv_trans.contracts.budgets import BudgetPolicy
    context = ExecutionContext(TaskLedger("owned-maintenance", policy=BudgetPolicy(resource=capacity)))
    store = CandidateHistoryStore(CandidateWorkspace.create(tmp_path / "owned-inherit"),
                                  budget(), execution_context=context)
    try:
        _, cid = seed(store, 5)
        observed = []
        def inspect(stage):
            if stage == "rebuild-batch":
                observed.append(context.ledger.observation()["resource"])
        store._fault_hook = inspect
        if capacity == 1:
            with pytest.raises(BudgetExceeded):
                store.rebuild(cid)
            assert not observed
        else:
            store.rebuild(cid)
            assert observed and set(observed) == {2}
            with store.lease(cid):
                assert context.ledger.observation()["resource"] == 2
        assert context.ledger.observation()["resource"] == 1
        assert not store._candidate_jobs and not store._leases
    finally:
        store.close()
    assert context.ledger.observation()["resource"] == 0


def _initialization_copy(tmp_path, count=43):
    work = CandidateWorkspace.create(tmp_path / "owned-initialization")
    original = WorkbenchStore(work.database)
    try:
        _, cid = seed(original, count)
        rows = original.execute(lambda c: c.execute("SELECT * FROM messages ORDER BY id").fetchall())
        if rows:
            payload = json.loads(rows[0][-1])
            payload["content"] = "\u4e2d\u6587\U0001f40d"
            original.transaction(lambda c: c.execute("UPDATE messages SET payload_json=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), rows[0][0])))
        rows = original.execute(lambda c: c.execute("SELECT * FROM messages ORDER BY id").fetchall())
        total_bytes = original.execute(lambda c: c.execute(
            "SELECT COALESCE(SUM(length(CAST(payload_json AS BLOB))),0) FROM messages").fetchone()[0])
        assert total_bytes == sum(len(row[-1].encode("utf-8")) for row in rows)
        return work, cid, rows, total_bytes
    finally:
        original.close()


def _assert_initialization_rollback(work, rows):
    original = WorkbenchStore(work.database)
    try:
        assert original.schema_versions() == [1, 2]
        assert original.execute(lambda c: c.execute("SELECT * FROM messages ORDER BY id").fetchall()) == rows
        assert original.execute(lambda c: c.execute(
            "SELECT count(*) FROM sqlite_master WHERE name LIKE 'candidate_%'").fetchone()[0]) == 0
        assert original.execute(lambda c: c.execute("PRAGMA foreign_key_check").fetchall()) == []
    finally:
        original.close()


@pytest.mark.parametrize("kind", ["rows-zero", "rows-under", "bytes-zero", "bytes-under", "exact", "over", "unbounded"])
def test_initialization_total_caps_precede_index_payload_consumers(tmp_path, monkeypatch, kind):
    from lv_trans.application.context import ExecutionContext
    work, cid, rows, total = _initialization_copy(tmp_path)
    cap_rows, cap_bytes = len(rows), total
    rejected = kind in ("rows-zero", "rows-under", "bytes-zero", "bytes-under")
    if kind == "rows-zero":
        cap_rows = 0
    elif kind == "rows-under":
        cap_rows -= 1
    elif kind == "bytes-zero":
        cap_bytes = 0
    elif kind == "bytes-under":
        cap_bytes -= 1
    elif kind == "over":
        cap_rows += 1
        cap_bytes += 1
    elif kind == "unbounded":
        cap_rows = cap_bytes = None
    if rejected:
        def forbidden(*args):
            pytest.fail("Initialization admission must precede index decoding/hashing")
        monkeypatch.setattr(candidate, "_key", forbidden)
        monkeypatch.setattr(candidate, "_hash", forbidden)
    context = ExecutionContext()
    limits = budget(page_rows=3, initialization_rows=cap_rows, initialization_bytes=cap_bytes)
    if rejected:
        with pytest.raises(CandidateLimit, match="initialization-" + kind.split("-")[0]):
            CandidateHistoryStore(work, limits, execution_context=context)
        _assert_initialization_rollback(work, rows)
    else:
        store = CandidateHistoryStore(work, limits, execution_context=context)
        try:
            assert store.schema_versions() == [1, 2, 3, 4]
            assert store.execute(lambda c: c.execute("SELECT * FROM messages ORDER BY id").fetchall()) == rows
            assert store.execute(lambda c: c.execute("SELECT count(*) FROM candidate_facts").fetchone()[0]) == len(rows)
            assert context.ledger.observation()["resource"] == 1
        finally:
            store.close()
    assert context.ledger.observation()["resource"] == 0


def test_initialization_empty_copy_accepts_zero_caps_and_existing_v3_does_not_rescan(tmp_path, monkeypatch):
    work, cid, rows, _ = _initialization_copy(tmp_path, 0)
    store = CandidateHistoryStore(work, budget(initialization_rows=0, initialization_bytes=0))
    append(ConversationRepository(store), cid, "later source fact")
    store.close()
    def forbidden(*args):
        pytest.fail("Already-applied v3 must not redo initialization payload work")
    monkeypatch.setattr(candidate, "_key", forbidden)
    monkeypatch.setattr(candidate, "_hash", forbidden)
    again = CandidateHistoryStore(work, budget(initialization_rows=0, initialization_bytes=0))
    try:
        assert len(ConversationRepository(again).list_messages(cid)) == 1
    finally:
        again.close()


@pytest.mark.parametrize("field", ["initialization_rows", "initialization_bytes"])
@pytest.mark.parametrize("value", [-1, True])
def test_initialization_caps_reject_invalid_explicit_values(field, value):
    with pytest.raises(ValueError):
        budget(**{field: value})


def test_initialization_row_refusal_skips_byte_scan_and_keeps_pages_bounded(tmp_path, monkeypatch):
    work, _, rows, _ = _initialization_copy(tmp_path, 43)
    connect = candidate.sqlite3.connect
    observed = []
    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor
        def fetchmany(self, size):
            observed.append(size)
            return self.cursor.fetchmany(size)
        def close(self):
            self.cursor.close()
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            assert not sql.startswith("SELECT length(CAST(payload_json AS BLOB)) FROM messages")
            result = self.connection.execute(sql, *args)
            return Cursor(result) if sql == "SELECT 1 FROM messages" else result
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Connection(connect(*a, **k)))
    with pytest.raises(CandidateLimit, match="initialization-rows"):
        CandidateHistoryStore(work, budget(page_rows=3, initialization_rows=8, initialization_bytes=0))
    assert observed == [3, 3, 3]
    _assert_initialization_rollback(work, rows)


@pytest.mark.parametrize("fault", ["cancel", "error"])
def test_initialization_metadata_failure_closes_cursor_rolls_back_and_retries(tmp_path, monkeypatch, fault):
    from lv_trans.application.context import ExecutionContext
    work, _, rows, total = _initialization_copy(tmp_path, 7)
    context = ExecutionContext()
    connect = candidate.sqlite3.connect
    observed, closed = [], []
    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor
        def fetchone(self):
            row = self.cursor.fetchone()
            observed.append(row)
            if len(observed) == 3:
                if fault == "cancel":
                    context.cancel()
                else:
                    raise OSError("initialization length fixture")
            return row
        def close(self):
            self.cursor.close()
            closed.append(True)
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            result = self.connection.execute(sql, *args)
            return Cursor(result) if sql == "SELECT length(CAST(payload_json AS BLOB)) FROM messages" else result
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Connection(connect(*a, **k)))
    with pytest.raises(CandidateCancelled if fault == "cancel" else OSError):
        CandidateHistoryStore(work, budget(initialization_bytes=total), execution_context=context)
    assert closed == [True] and context.ledger.observation()["resource"] == 0
    _assert_initialization_rollback(work, rows)
    monkeypatch.setattr(candidate.sqlite3, "connect", connect)
    retry = CandidateHistoryStore(work, budget(initialization_rows=len(rows), initialization_bytes=total))
    try:
        assert retry.execute(lambda c: c.execute("SELECT count(*) FROM candidate_facts").fetchone()[0]) == len(rows)
        assert retry.execute(lambda c: c.execute("SELECT * FROM messages ORDER BY id").fetchall()) == rows
    finally:
        retry.close()


def test_initialization_admission_and_fill_share_writer_snapshot(tmp_path, monkeypatch):
    work, _, rows, total = _initialization_copy(tmp_path, 7)
    connect = candidate.sqlite3.connect
    checked = []
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            if sql == "SELECT length(CAST(payload_json AS BLOB)) FROM messages":
                assert self.connection.in_transaction
                other = connect(str(work.database), isolation_level=None, timeout=0)
                try:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        other.execute("UPDATE messages SET payload_json='{}'")
                    checked.append(tuple(row[0] for row in self.connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version")))
                finally:
                    other.close()
            return self.connection.execute(sql, *args)
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Connection(connect(*a, **k)))
    store = CandidateHistoryStore(work, budget(initialization_rows=len(rows), initialization_bytes=total))
    try:
        assert checked == [(1, 2), (1, 2, 3)]
        assert store.execute(lambda c: c.execute("SELECT * FROM messages ORDER BY id").fetchall()) == rows
        assert store.execute(lambda c: c.execute("SELECT count(*) FROM candidate_facts").fetchone()[0]) == len(rows)
    finally:
        store.close()


def test_initialization_arbitrary_integer_caps_do_not_overflow_sqlite(tmp_path):
    work, _, rows, _ = _initialization_copy(tmp_path, 4)
    store = CandidateHistoryStore(work, budget(page_rows=2,
        initialization_rows=1 << 100, initialization_bytes=1 << 100))
    try:
        assert store.execute(lambda c: c.execute("SELECT count(*) FROM candidate_facts").fetchone()[0]) == len(rows)
    finally:
        store.close()


def test_initialization_scan_and_cursor_close_failure_keep_primary_and_owner_cleanup(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    work, _, rows, _ = _initialization_copy(tmp_path, 4)
    context = ExecutionContext()
    connect = candidate.sqlite3.connect
    cleanup = OSError("initialization cursor close fixture")
    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor
        def fetchmany(self, size):
            return self.cursor.fetchmany(size)
        def close(self):
            raise cleanup
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            result = self.connection.execute(sql, *args)
            return Cursor(result) if sql == "SELECT 1 FROM messages" else result
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Connection(connect(*a, **k)))
    with pytest.raises(CandidateLimit, match="initialization-rows") as error:
        CandidateHistoryStore(work, budget(initialization_rows=0), execution_context=context)
    assert error.value.__cause__ is cleanup
    assert context.ledger.observation()["resource"] == 0
    _assert_initialization_rollback(work, rows)


def test_initialization_cancel_between_scans_precedes_length_query(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext
    work, _, rows, total = _initialization_copy(tmp_path, 4)
    context = ExecutionContext()
    connect = candidate.sqlite3.connect
    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor
        def fetchmany(self, size):
            return self.cursor.fetchmany(size)
        def close(self):
            self.cursor.close()
            context.cancel()
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def execute(self, sql, *args):
            if sql == "SELECT length(CAST(payload_json AS BLOB)) FROM messages":
                pytest.fail("Canceled admission must not start the next scan")
            result = self.connection.execute(sql, *args)
            return Cursor(result) if sql == "SELECT 1 FROM messages" else result
    monkeypatch.setattr(candidate.sqlite3, "connect", lambda *a, **k: Connection(connect(*a, **k)))
    with pytest.raises(CandidateCancelled):
        CandidateHistoryStore(work, budget(initialization_rows=len(rows), initialization_bytes=total),
                              execution_context=context)
    assert context.ledger.observation()["resource"] == 0
    _assert_initialization_rollback(work, rows)
