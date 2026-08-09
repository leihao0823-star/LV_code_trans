import gc
import os
import queue
import subprocess
import sys
import textwrap
import threading
import weakref
from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace

import pytest

from lv_trans.desktop import (
    ConversationRuntime,
    DesktopEvent,
    DesktopRequestScheduler,
)
from lv_trans.desktop_app import LVAgentDesktop
from lv_trans.desktop_tools import DesktopToolRegistry


class FakeChat:
    def __init__(self):
        self.inserts = []
        self.state = "disabled"

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)

    def insert(self, _index, text, tag):
        self.inserts.append((str(text), tag))

    def delete(self, _start, _end):
        self.inserts = []

    def index(self, _index):
        return "1.0"

    def see(self, _index):
        pass


class FakeInput:
    def __init__(self, text=""):
        self.text = text
        self.state = "normal"

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)

    def get(self, _start, _end):
        return self.text

    def delete(self, _start, _end):
        self.text = ""

    def insert(self, _index, text):
        self.text = str(text)


class FakeRoot:
    def __init__(self):
        self.scheduled = []

    def after(self, delay, callback):
        self.scheduled.append((delay, callback))


class FakeButton:
    def __init__(self):
        self.state = "normal"
        self.text = ""
        self.packed = False

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)
        self.text = kwargs.get("text", self.text)

    def pack(self, **_kwargs):
        self.packed = True

    def pack_forget(self):
        self.packed = False


def _runtime(conversation_id, request_id):
    runtime = ConversationRuntime(conversation_id)
    runtime.current_request_id = request_id
    runtime.status = "running"
    runtime.settings_snapshot = SimpleNamespace(
        model="fake-model",
        provider="fake-provider",
        show_thinking=False,
    )
    return runtime


def _conversation(runtime):
    return {
        "id": runtime.conversation_id,
        "title": runtime.conversation_id,
        "messages": [
            {
                "role": "assistant",
                "content": "",
                "reasoning": "",
                "request_id": runtime.current_request_id,
                "status": "running",
            }
        ],
    }


def _event_app():
    app = object.__new__(LVAgentDesktop)
    runtime_a = _runtime("conversation-a", "request-a")
    runtime_b = _runtime("conversation-b", "request-b")
    app.active_id = runtime_a.conversation_id
    app.runtimes = {
        runtime_a.conversation_id: runtime_a,
        runtime_b.conversation_id: runtime_b,
    }
    app.conversations = [_conversation(runtime_a), _conversation(runtime_b)]
    app.events = queue.Queue()
    app.chat = FakeChat()
    app.root = FakeRoot()
    app._persist = lambda **_kwargs: None
    return app, runtime_a, runtime_b


def test_interleaved_events_update_each_runtime_and_only_render_active_chat():
    app, runtime_a, runtime_b = _event_app()
    app.events.put(
        DesktopEvent.create(
            "chunk",
            "A1",
            conversation_id=runtime_a.conversation_id,
            request_id=runtime_a.current_request_id,
            sequence=1,
        )
    )
    app.events.put(
        DesktopEvent.create(
            "chunk",
            "B1",
            conversation_id=runtime_b.conversation_id,
            request_id=runtime_b.current_request_id,
            sequence=1,
        )
    )
    app.events.put(
        DesktopEvent.create(
            "chunk",
            "A2",
            conversation_id=runtime_a.conversation_id,
            request_id=runtime_a.current_request_id,
            sequence=2,
        )
    )
    app.events.put(
        DesktopEvent.create(
            "chunk",
            "B2",
            conversation_id=runtime_b.conversation_id,
            request_id=runtime_b.current_request_id,
            sequence=2,
        )
    )

    app._poll_events()

    assert runtime_a.stream_buffer == "A1A2"
    assert runtime_b.stream_buffer == "B1B2"
    assert "".join(text for text, _tag in app.chat.inserts) == "A1A2"
    assert runtime_b.frame_stream.pending_segments == 0


def test_switching_running_conversations_renders_their_own_partial_stream():
    app, runtime_a, runtime_b = _event_app()
    runtime_a.stream_buffer = "partial A"
    runtime_b.stream_buffer = "partial B"
    app.settings = runtime_a.settings_snapshot
    app.title_label = SimpleNamespace(configure=lambda **_kwargs: None)

    app._render_active()
    rendered_a = "".join(text for text, _tag in app.chat.inserts)

    app.active_id = runtime_b.conversation_id
    app._render_active()
    rendered_b = "".join(text for text, _tag in app.chat.inserts)

    assert "partial A" in rendered_a
    assert "partial B" not in rendered_a
    assert "partial B" in rendered_b
    assert "partial A" not in rendered_b


def test_stopping_active_conversation_does_not_cancel_another_runtime():
    class Registry:
        def __init__(self):
            self.calls = 0

        def cancel_current(self, *, force=False):
            self.calls += 1
            return True

    class Client:
        def __init__(self):
            self.calls = 0

        def cancel(self):
            self.calls += 1

    class Button:
        def configure(self, **_kwargs):
            pass

    app, runtime_a, runtime_b = _event_app()
    runtime_a.tool_registry = Registry()
    runtime_a.client = Client()
    runtime_b.tool_registry = Registry()
    runtime_b.client = Client()
    app.stop_button = Button()
    app._refresh_conversation_list = lambda: None

    app._stop()

    assert runtime_a.stop_event.is_set()
    assert runtime_a.tool_registry.calls == 1
    assert runtime_a.client.calls == 1
    assert not runtime_b.stop_event.is_set()
    assert runtime_b.tool_registry.calls == 0
    assert runtime_b.client.calls == 0


def test_scheduler_allows_second_text_request_while_first_request_waits():
    scheduler = DesktopRequestScheduler(max_concurrent=2)
    release_first = threading.Event()
    first_started = threading.Event()
    second_started = threading.Event()

    def first():
        first_started.set()
        release_first.wait(timeout=2.0)

    def second():
        second_started.set()

    first_future = scheduler.submit(first, thread_name="first-request")
    assert first_started.wait(timeout=1.0)
    second_future = scheduler.submit(second, thread_name="second-request")

    assert second_started.wait(timeout=1.0)
    assert scheduler.max_active_observed == 2
    release_first.set()
    first_future.result(timeout=2.0)
    second_future.result(timeout=2.0)
    scheduler.close(wait=True)


def test_scheduler_cancels_queued_request_without_waiting_for_a_slot():
    scheduler = DesktopRequestScheduler(max_concurrent=1)
    release_first = threading.Event()
    first_started = threading.Event()
    queued_started = threading.Event()
    queued_cancel = threading.Event()

    first_future = scheduler.submit(
        lambda: (first_started.set(), release_first.wait(timeout=2.0)),
    )
    assert first_started.wait(timeout=1.0)
    queued_future = scheduler.submit(
        lambda: queued_started.set(),
        cancel_event=queued_cancel,
    )

    queued_cancel.set()
    assert scheduler.cancel(queued_future)
    assert queued_future.cancelled()
    assert not queued_started.is_set()

    release_first.set()
    first_future.result(timeout=2.0)
    scheduler.close(wait=True)


def test_scheduler_honors_queued_cancel_event_without_explicit_future_cancel():
    scheduler = DesktopRequestScheduler(max_concurrent=1)
    release_first = threading.Event()
    first_started = threading.Event()
    queued_started = threading.Event()
    queued_cancel = threading.Event()

    first_future = scheduler.submit(
        lambda: (first_started.set(), release_first.wait(timeout=2.0)),
    )
    assert first_started.wait(timeout=1.0)
    queued_future = scheduler.submit(
        lambda: queued_started.set(),
        cancel_event=queued_cancel,
    )

    queued_cancel.set()
    release_first.set()
    first_future.result(timeout=2.0)
    with pytest.raises(CancelledError):
        queued_future.result(timeout=2.0)

    assert not queued_started.is_set()
    scheduler.close(wait=True)


def test_scheduler_workers_are_daemon_threads_for_nonblocking_app_exit():
    scheduler = DesktopRequestScheduler(max_concurrent=2)
    try:
        assert len(scheduler._workers) == 2
        assert all(worker.daemon for worker in scheduler._workers)
    finally:
        scheduler.close(wait=True)


def test_scheduler_close_does_not_deadlock_on_queued_future_callbacks():
    scheduler = DesktopRequestScheduler(max_concurrent=1)
    release = threading.Event()
    started = threading.Event()
    scheduler.submit(lambda: (started.set(), release.wait(timeout=2.0)))
    assert started.wait(timeout=1.0)
    queued = scheduler.submit(lambda: None)
    closed = threading.Event()

    closer = threading.Thread(
        target=lambda: (scheduler.close(wait=False), closed.set()),
        daemon=True,
    )
    closer.start()
    assert closed.wait(timeout=1.0)
    assert queued.cancelled()

    release.set()
    closer.join(timeout=1.0)
    scheduler.close(wait=True)


def test_scheduler_releases_canceled_queue_closures_immediately():
    class Payload:
        pass

    scheduler = DesktopRequestScheduler(max_concurrent=1)
    release = threading.Event()
    started = threading.Event()
    active = scheduler.submit(
        lambda: (started.set(), release.wait(timeout=2.0))
    )
    assert started.wait(timeout=1.0)

    payload = Payload()
    reference = weakref.ref(payload)
    target = lambda selected=payload: selected
    queued = scheduler.submit(target)
    del target
    del payload

    assert scheduler.cancel(queued)
    gc.collect()
    assert reference() is None

    release.set()
    active.result(timeout=1.0)
    scheduler.close(wait=True)


def test_scheduler_calls_finished_callback_after_future_completion():
    scheduler = DesktopRequestScheduler(max_concurrent=1)
    finished = threading.Event()
    try:
        future = scheduler.submit(lambda: "done", on_finished=finished.set)
        assert future.result(timeout=1.0) == "done"
        assert finished.wait(timeout=1.0)
    finally:
        scheduler.close(wait=True)


def test_per_conversation_tool_registries_share_only_the_com_broker():
    broker = object()
    registry_a = DesktopToolRegistry(com_broker=broker)
    registry_b = DesktopToolRegistry(com_broker=broker)
    stop_a = threading.Event()
    stop_b = threading.Event()

    registry_a.set_stop_event(stop_a)
    registry_b.set_stop_event(stop_b)
    registry_a.authorize_from_messages(
        [{"role": "user", "content": r"D:\A\One.vi"}]
    )
    registry_b.authorize_from_messages(
        [{"role": "user", "content": r"D:\B\Two.vi"}]
    )

    assert registry_a is not registry_b
    assert registry_a._com_broker is registry_b._com_broker
    assert registry_a._stop_event is stop_a
    assert registry_b._stop_event is stop_b
    assert registry_a._allowed_vi_paths != registry_b._allowed_vi_paths


def test_each_conversation_keeps_an_independent_composer_draft():
    app, runtime_a, runtime_b = _event_app()
    app.input = FakeInput("draft A")
    runtime_a.status = "idle"
    runtime_b.status = "idle"
    runtime_b.draft_text = "draft B"

    app._capture_active_draft()
    app.active_id = runtime_b.conversation_id
    app._restore_active_draft()

    assert runtime_a.draft_text == "draft A"
    assert app.input.text == "draft B"


def test_failed_attachment_preparation_restores_draft_and_files():
    app, runtime_a, _runtime_b = _event_app()
    app.input = FakeInput()
    app._render_attachments = lambda: None
    runtime_a.pending_text = "retry this"
    runtime_a.pending_attachments = [SimpleNamespace(name="input.txt")]
    runtime_a.pending_vi_folders = [{"path": "D:/vis", "count": 2}]

    app._restore_pending_draft(runtime_a)

    assert runtime_a.draft_text == "retry this"
    assert app.input.text == "retry this"
    assert runtime_a.attachments == runtime_a.pending_attachments
    assert runtime_a.vi_folders == runtime_a.pending_vi_folders


def test_startup_marks_incomplete_persisted_messages_interrupted():
    app = object.__new__(LVAgentDesktop)
    app.conversations = [
        None,
        {"id": "broken-messages", "messages": "not-a-list"},
        {
            "id": "conversation-a",
            "messages": [
                {"role": "user", "content": "hello", "status": "running"},
                {"role": "assistant", "content": "partial", "status": "running"},
            ],
        },
    ]

    app._recover_interrupted_conversations()

    assert len(app.conversations) == 2
    assert app.conversations[0]["messages"] == []
    messages = app.conversations[1]["messages"]
    assert app.conversations[1]["schema_version"] == 2
    assert [message["status"] for message in messages] == [
        "interrupted",
        "interrupted",
    ]
    assert messages[1]["content"] == "partial"


def test_switching_from_stopping_to_running_restores_stop_button_state():
    app, runtime_a, runtime_b = _event_app()
    runtime_a.status = "stopping"
    runtime_b.status = "running"
    app.new_button = FakeButton()
    app.conversation_list = FakeButton()
    app.attach_button = FakeButton()
    app.folder_button = FakeButton()
    app.input = FakeInput()
    app.send_button = FakeButton()
    app.stop_button = FakeButton()

    app._set_busy_ui(True)
    assert app.stop_button.text == "正在停止…"
    assert app.stop_button.state == "disabled"

    app.active_id = runtime_b.conversation_id
    app._set_busy_ui(True)
    assert app.stop_button.text == "停止 ■"
    assert app.stop_button.state == "normal"


def test_inactive_folder_scan_failure_is_shown_when_conversation_is_selected():
    app, _runtime_a, runtime_b = _event_app()
    folder = Path("D:/missing-vis")
    runtime_b.status = "idle"
    runtime_b.vi_folders = [
        {"path": folder, "count": 0, "pending": True}
    ]
    app.input = FakeInput()
    app.drop_hint = FakeButton()
    app._render_attachments = lambda: None

    app._finish_folder_scan(
        runtime_b,
        {
            "path": str(folder),
            "count": 0,
            "error": "PermissionError: denied",
        },
    )
    assert "扫描失败" in runtime_b.composer_notice

    app.active_id = runtime_b.conversation_id
    app._restore_active_draft()
    assert "扫描失败" in app.drop_hint.text
    assert "denied" in app.drop_hint.text


def test_attachment_preparation_error_after_stop_is_recorded_as_canceled():
    app, runtime_a, _runtime_b = _event_app()
    app.input = FakeInput()
    app._render_attachments = lambda: None
    hints = []
    app._runtime_ui_changed = lambda _runtime, hint="": hints.append(hint)
    runtime_a.pending_text = "retry this"
    runtime_a.stop_event.set()

    app._handle_desktop_event(
        runtime_a,
        DesktopEvent.create(
            "message_error",
            "unexpected read failure",
            conversation_id=runtime_a.conversation_id,
            request_id=runtime_a.current_request_id,
        ),
    )

    assert runtime_a.status == "canceled"
    assert runtime_a.error == ""
    assert runtime_a.draft_text == "retry this"
    assert hints == ["已停止发送"]


def test_canceling_queued_attachment_preparation_restores_draft_without_message():
    app, runtime_a, _runtime_b = _event_app()
    app.input = FakeInput()
    app._render_attachments = lambda: None
    app._runtime_ui_changed = lambda *_args, **_kwargs: None
    app._refresh_conversation_list = lambda: None
    app.conversations[0]["messages"] = []
    runtime_a.status = "preparing"
    runtime_a.pending_text = "retry this"
    runtime_a.pending_attachments = [SimpleNamespace(name="input.txt")]
    runtime_a.pending_vi_folders = [{"path": "D:/vis", "count": 2}]

    class QueuedWorker:
        @staticmethod
        def cancel():
            return True

    runtime_a.worker = QueuedWorker()

    assert not app._cancel_runtime(runtime_a, refresh_ui=False)
    event = DesktopEvent.coerce(app.events.get_nowait())
    assert event.kind == "message_error"
    app._handle_desktop_event(runtime_a, event)

    assert runtime_a.status == "canceled"
    assert runtime_a.draft_text == "retry this"
    assert len(runtime_a.attachments) == 1
    assert runtime_a.vi_folders == [{"path": "D:/vis", "count": 2}]
    assert app.conversations[0]["messages"] == []


def test_stale_force_stop_cancels_only_the_captured_request_client():
    app, runtime_a, _runtime_b = _event_app()

    class Client:
        def __init__(self):
            self.calls = 0

        def cancel(self):
            self.calls += 1

    old_client = Client()
    new_client = Client()

    class SwitchingRegistry:
        def cancel_current(self, *, force=False):
            assert force
            runtime_a.current_request_id = "request-new"
            runtime_a.client = new_client
            return True

    runtime_a.client = old_client
    runtime_a.tool_registry = SwitchingRegistry()

    assert app._cancel_runtime(
        runtime_a,
        force=True,
        request_id="request-a",
        refresh_ui=False,
    )
    assert old_client.calls == 1
    assert new_client.calls == 0


def test_duplicate_persisted_conversation_ids_are_reassigned():
    app = object.__new__(LVAgentDesktop)
    app.conversations = [
        {"id": "duplicate", "messages": []},
        {"id": "duplicate", "messages": []},
    ]

    app._recover_interrupted_conversations()

    ids = [conversation["id"] for conversation in app.conversations]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    assert ids[0] == "duplicate"


def test_stale_folder_scan_does_not_complete_readded_folder():
    app, _runtime_a, runtime_b = _event_app()
    folder = Path("D:/vis")
    runtime_b.vi_folders = [
        {
            "path": folder,
            "count": 0,
            "pending": True,
            "scan_id": "new-scan",
        }
    ]

    app._finish_folder_scan(
        runtime_b,
        {
            "path": str(folder),
            "count": 100,
            "scan_id": "old-scan",
        },
    )

    assert runtime_b.vi_folders[0]["pending"] is True
    assert runtime_b.vi_folders[0]["count"] == 0


def test_done_event_records_worker_outcome_even_if_stop_arrives_later():
    app, runtime_a, _runtime_b = _event_app()
    runtime_a.stream_buffer = "complete response"
    runtime_a.stop_event.set()
    app._render_active = lambda: None
    app._runtime_ui_changed = lambda *_args, **_kwargs: None

    app._handle_desktop_event(
        runtime_a,
        DesktopEvent.create(
            "done",
            {"canceled": False},
            conversation_id=runtime_a.conversation_id,
            request_id=runtime_a.current_request_id,
        ),
    )

    assert runtime_a.status == "completed"
    assert app.conversations[0]["messages"][0]["status"] == "completed"
    assert app.conversations[0]["messages"][0]["content"] == "complete response"


def test_deleting_idle_conversation_cancels_its_folder_scans():
    app, runtime_a, runtime_b = _event_app()

    class Future:
        def __init__(self):
            self.calls = 0

        def cancel(self):
            self.calls += 1
            return True

    cancel_event = threading.Event()
    future = Future()
    runtime_a.status = "completed"
    runtime_a.folder_scan_cancel_events["scan"] = cancel_event
    runtime_a.folder_scan_futures["scan"] = future
    app._refresh_conversation_list = lambda: None
    app._render_active = lambda: None
    app._render_attachments = lambda: None
    app._set_busy_ui = lambda _busy: None
    app._restore_active_draft = lambda: None
    app._confirm_large_vi_folders = lambda _runtime: None

    app._delete_conversation()

    assert cancel_event.is_set()
    assert future.calls == 1
    assert runtime_a.folder_scan_cancel_events == {}
    assert runtime_a.folder_scan_futures == {}
    assert runtime_a.conversation_id not in app.runtimes
    assert app.active_id == runtime_b.conversation_id


def test_persisted_zero_count_folder_is_restored_as_pending_scan():
    app = object.__new__(LVAgentDesktop)
    runtime = ConversationRuntime("conversation-1")
    conversation = {
        "id": runtime.conversation_id,
        "draft": {
            "text": "analyze",
            "attachments": [],
            "vi_folders": [{"path": "D:/vis", "count": 0}],
            "notice": "",
        },
    }

    app._load_persisted_draft(runtime, conversation)

    assert runtime.vi_folders == [
        {"path": Path("D:/vis"), "count": 0, "pending": True}
    ]


def test_inactive_large_folder_persists_confirmation_before_return():
    app, _runtime_a, runtime_b = _event_app()
    folder = Path("D:/many-vis")
    runtime_b.vi_folders = [
        {
            "path": folder,
            "count": 0,
            "pending": True,
            "scan_id": "scan-large",
        }
    ]
    persisted = []
    app._persist = lambda **_kwargs: persisted.append(
        dict(app._conversation_for(runtime_b.conversation_id).get("draft", {}))
    )

    app._finish_folder_scan(
        runtime_b,
        {
            "path": str(folder),
            "count": 51,
            "scan_id": "scan-large",
        },
    )

    assert runtime_b.vi_folders[0]["needs_confirmation"] is True
    assert persisted[-1]["vi_folders"][0]["needs_confirmation"] is True


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="the native shutdown regression is Windows-specific",
)
def test_concurrent_mutation_and_background_snapshot_safety():
    project_root = Path(__file__).resolve().parents[1]
    script = textwrap.dedent(
        r"""
        import gc
        import threading
        import time

        from lv_trans.desktop.persistence import ConversationPersistenceWriter


        snapshot_lock = threading.RLock()
        conversations = [
            {
                "id": "conv-{}".format(index),
                "revision": 0,
                "messages": [{"role": "user", "content": "initial"}],
                "draft": {"text": "draft"},
            }
            for index in range(5)
        ]
        state = {"revision": 0, "writes": 0}
        stop_flag = threading.Event()
        mutator_errors = []


        def fake_write(snapshot):
            revisions = {item.get("revision") for item in snapshot}
            if len(revisions) > 1:
                raise AssertionError(
                    "torn conversation snapshot revisions: {!r}".format(revisions)
                )
            state["writes"] += 1


        def mutator(worker_index):
            iteration = 0
            try:
                while not stop_flag.is_set():
                    iteration += 1
                    with snapshot_lock:
                        state["revision"] += 1
                        revision = state["revision"]
                        if iteration % 3 == 0:
                            conversations.append(
                                {
                                    "id": "dyn-{}-{}".format(worker_index, iteration),
                                    "messages": [],
                                    "draft": {},
                                }
                            )
                        elif iteration % 5 == 0 and len(conversations) > 2:
                            conversations.pop()

                        for conversation in conversations:
                            conversation["revision"] = revision
                            messages = conversation.setdefault("messages", [])
                            messages.append(
                                {
                                    "role": "user",
                                    "content": "{}-{}".format(worker_index, iteration),
                                }
                            )
                            if len(messages) > 8:
                                del messages[:-8]
                            conversation.setdefault("draft", {})["text"] = (
                                "draft-{}".format(revision)
                            )
                    time.sleep(0)
            except BaseException as exc:
                mutator_errors.append(repr(exc))
                stop_flag.set()


        writer = ConversationPersistenceWriter(
            fake_write,
            debounce_seconds=0.0,
            snapshot_lock=snapshot_lock,
        )
        mutators = [
            threading.Thread(
                target=mutator,
                args=(index,),
                name="snapshot-mutator-{}".format(index),
                daemon=False,
            )
            for index in range(4)
        ]
        for thread in mutators:
            thread.start()

        try:
            for _index in range(25):
                writer.submit(conversations)
                if not writer.flush(timeout=5.0):
                    raise AssertionError(
                        "snapshot flush failed: {!r}".format(writer.last_error)
                    )
        finally:
            stop_flag.set()
            for thread in mutators:
                thread.join(timeout=5.0)
            alive_mutators = [thread.name for thread in mutators if thread.is_alive()]
            if alive_mutators:
                raise AssertionError(
                    "mutator threads did not stop: {!r}".format(alive_mutators)
                )
            if mutator_errors:
                raise AssertionError(
                    "mutator thread errors: {!r}".format(mutator_errors)
                )
            if not writer.close(timeout=10.0):
                raise AssertionError(
                    "writer close failed: {!r}".format(writer.last_error)
                )
            if writer.is_alive:
                raise AssertionError("persistence writer remained alive")
            if not snapshot_lock.acquire(timeout=2.0):
                raise AssertionError("snapshot RLock remained unavailable")
            snapshot_lock.release()

        if state["writes"] <= 0:
            raise AssertionError("no snapshots were written")
        del mutators
        del writer
        del conversations
        gc.collect()
        print("SNAPSHOT_STRESS_OK", flush=True)
        """
    )
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(project_root) + (
        os.pathsep + existing_pythonpath if existing_pythonpath else ""
    )
    env["PYTHONFAULTHANDLER"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        result = subprocess.run(
            [sys.executable, "-X", "faulthandler", "-c", script],
            cwd=str(project_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(
            "snapshot stress child timed out\nstdout:\n{}\nstderr:\n{}".format(
                exc.stdout or "",
                exc.stderr or "",
            )
        )

    windows_status = result.returncode & 0xFFFFFFFF
    assert result.returncode == 0, (
        "snapshot stress child failed: returncode={} status=0x{:08X}\n"
        "stdout:\n{}\nstderr:\n{}"
    ).format(
        result.returncode,
        windows_status,
        result.stdout,
        result.stderr,
    )
    assert "SNAPSHOT_STRESS_OK" in result.stdout

