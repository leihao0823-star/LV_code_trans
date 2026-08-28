import json
import queue
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from lv_trans.desktop import (
    ConversationPersistenceWriter,
    ConversationRuntime,
    DesktopEvent,
    FrameStreamBuffer,
    prepare_message_text,
    prepare_message_text_cancellable,
)
from lv_trans.desktop_app import LVAgentDesktop
from lv_trans.desktop_client import (
    load_conversations,
    save_conversation_recovery,
    save_conversations,
)


class FakeChat:
    def __init__(self):
        self.inserts = []
        self.state = "disabled"

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)

    def insert(self, _index, text, tag):
        self.inserts.append((str(text), tag))

    def see(self, _index):
        pass


class FakeRoot:
    def __init__(self):
        self.scheduled = []

    def after(self, delay, callback):
        self.scheduled.append((delay, callback))


def _streaming_app():
    app = object.__new__(LVAgentDesktop)
    runtime = ConversationRuntime("conversation-1")
    runtime.current_request_id = "request-1"
    runtime.status = "running"
    app.active_id = runtime.conversation_id
    app.runtimes = {runtime.conversation_id: runtime}
    app.conversations = [
        {
            "id": runtime.conversation_id,
            "messages": [
                {
                    "role": "assistant",
                    "content": "",
                    "request_id": "request-1",
                    "status": "running",
                }
            ],
        }
    ]
    app.events = queue.Queue()
    app.chat = FakeChat()
    app.root = FakeRoot()
    app._persist = lambda **_kwargs: None
    return app


def test_frame_buffer_coalesces_adjacent_chunks_without_reordering():
    buffer = FrameStreamBuffer()
    for _index in range(1000):
        buffer.append("chunk", "x")
    buffer.append("tool", "tool")
    buffer.append("chunk", "tail")

    segments = buffer.drain(max_segments=10, max_chars=2000)

    assert [(item.kind, item.text) for item in segments] == [
        ("chunk", "x" * 1000),
        ("tool", "tool"),
        ("chunk", "tail"),
    ]


def test_frame_buffer_splits_oversized_coalesced_segment_by_char_budget():
    buffer = FrameStreamBuffer()
    buffer.append("chunk", "x" * 100)

    first = buffer.drain(max_segments=4, max_chars=32)
    second = buffer.drain(max_segments=4, max_chars=100)

    assert first == [type(first[0])("chunk", "x" * 32)]
    assert second == [type(second[0])("chunk", "x" * 68)]


def test_polling_many_single_character_chunks_uses_frame_bounded_inserts():
    app = _streaming_app()
    for sequence in range(1, 1001):
        app.events.put(
            DesktopEvent.create(
                "chunk",
                "x",
                request_id="request-1",
                sequence=sequence,
            )
        )

    for _index in range(8):
        app._poll_events()
        if app.events.empty():
            break

    rendered = "".join(text for text, _tag in app.chat.inserts)
    assert rendered == "x" * 1000
    assert app.runtimes[app.active_id].stream_buffer == "x" * 1000
    assert len(app.chat.inserts) <= 8
    assert all(delay == 25 for delay, _callback in app.root.scheduled)


def test_stale_request_events_do_not_pollute_current_stream():
    app = _streaming_app()
    app.events.put(
        DesktopEvent.create(
            "chunk",
            "stale",
            request_id="old-request",
            sequence=1,
        )
    )
    app.events.put(
        DesktopEvent.create(
            "chunk",
            "current",
            request_id="request-1",
            sequence=2,
        )
    )

    app._poll_events()

    assert app.runtimes[app.active_id].stream_buffer == "current"
    assert app.chat.inserts == [("current", "body")]


def test_persistence_writer_debounces_and_writes_latest_snapshot_off_thread():
    writes = []
    main_thread = threading.get_ident()

    def write(snapshot):
        writes.append((snapshot, threading.get_ident()))

    writer = ConversationPersistenceWriter(write, debounce_seconds=0.05)
    try:
        writer.submit([{"id": "1", "messages": ["first"]}])
        writer.submit([{"id": "1", "messages": ["second"]}])
        writer.submit([{"id": "1", "messages": ["latest"]}])
        assert writer.flush(timeout=2.0)
    finally:
        writer.close(timeout=2.0)

    assert len(writes) == 1
    assert writes[0][0][0]["messages"] == ["latest"]
    assert writes[0][1] != main_thread


def test_persist_does_not_race_live_writer_after_flush_timeout():
    class SlowWriter:
        is_alive = True

        def submit(self, _conversations):
            return 1

        def flush(self, timeout=None):
            assert timeout == 5.0
            return False

    app = object.__new__(LVAgentDesktop)
    app.conversations = [{"id": "one", "messages": []}]
    app.persistence_writer = SlowWriter()

    with patch("lv_trans.desktop_app.save_conversations") as fallback:
        app._persist(immediate=True)

    fallback.assert_not_called()


def test_conversation_save_is_atomic_and_round_trips():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        conversations = [{"id": "one", "messages": [{"role": "user", "content": "hi"}]}]
        save_conversations(conversations)

        assert load_conversations() == conversations
        assert not (Path(folder) / "conversations.json.tmp").exists()


def test_folder_discovery_runs_off_the_calling_thread():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_app.count_vi_files",
        side_effect=lambda _path, recursive=True, cancel_event=None: (
            time.sleep(0.2) or 1
        ),
    ):
        app = object.__new__(LVAgentDesktop)
        runtime = ConversationRuntime("conversation-1")
        app.active_id = runtime.conversation_id
        app.runtimes = {runtime.conversation_id: runtime}
        app.conversations = [{"id": runtime.conversation_id, "messages": []}]
        app.events = queue.Queue()
        app._persist = lambda **_kwargs: None
        app._render_attachments = lambda: None

        started = time.monotonic()
        app._add_vi_folder(Path(folder))
        elapsed = time.monotonic() - started
        event = DesktopEvent.coerce(app.events.get(timeout=1.0))

        assert elapsed < 0.1
        assert runtime.vi_folders[0]["pending"] is True
        assert event.kind == "folder_scanned"
        assert event.payload["count"] == 1


def test_attachment_message_preparation_keeps_paths_and_bounds_text():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        text_file = root / "large.txt"
        text_file.write_text("a" * 50000, encoding="utf-8")
        vi_file = root / "Demo.vi"
        vi_file.write_bytes(b"")

        result = prepare_message_text(
            "analyze",
            [text_file, vi_file],
            [{"path": root, "count": 3}],
            max_input_chars=8000,
        )

        assert result.startswith("analyze")
        assert "附件中间内容已压缩" in result
        assert str(vi_file.resolve()) in result
        assert str(root.resolve()) in result
        assert len(result) < 12000


def test_producer_batches_many_text_deltas_into_one_queue_marker():
    app = _streaming_app()
    runtime = app.runtimes[app.active_id]

    for _index in range(1000):
        app._queue_event(runtime, "chunk", "x", request_id="request-1")

    assert app.events.qsize() == 1
    assert len(runtime.pending_text_events["request-1"]) == 1000
    app._poll_events()
    assert runtime.stream_buffer == "x" * 1000
    assert len(app.chat.inserts) == 1


def test_persistence_deepcopy_runs_on_writer_thread():
    copied_on = []
    main_thread = threading.get_ident()

    class Probe:
        def __deepcopy__(self, _memo):
            copied_on.append(threading.get_ident())
            return "copied"

    writes = []
    writer = ConversationPersistenceWriter(
        writes.append,
        debounce_seconds=0.0,
    )
    try:
        writer.submit([{"id": "one", "probe": Probe()}])
        assert writer.flush(timeout=2.0)
    finally:
        writer.close(timeout=2.0)

    assert copied_on
    assert all(thread_id != main_thread for thread_id in copied_on)
    assert writes == [[{"id": "one", "probe": "copied"}]]


def test_persistence_snapshot_uses_one_archive_wide_lock():
    class CountingLock:
        def __init__(self):
            self.entries = 0
            self._lock = threading.RLock()

        def __enter__(self):
            self._lock.acquire()
            self.entries += 1
            return self

        def __exit__(self, _exc_type, _exc, _traceback):
            self._lock.release()

    snapshot_lock = CountingLock()
    source = [
        {"id": "one", "revision": 1, "messages": [{"content": "first"}]},
        {"id": "two", "revision": 1, "messages": [{"content": "second"}]},
    ]
    writes = []
    writer = ConversationPersistenceWriter(
        writes.append,
        debounce_seconds=0.0,
        snapshot_lock=snapshot_lock,
    )
    try:
        assert not writer._thread.daemon
        writer.submit(source)
        assert writer.flush(timeout=2.0)
    finally:
        assert writer.close(timeout=2.0)

    source[0]["revision"] = 2
    source[0]["messages"][0]["content"] = "changed"

    assert snapshot_lock.entries == 1
    assert {item["revision"] for item in writes[0]} == {1}
    assert writes[0][0]["messages"][0]["content"] == "first"


def test_persistence_copy_error_releases_snapshot_lock_and_stops_worker():
    class BrokenCopy:
        def __deepcopy__(self, _memo):
            raise RuntimeError("copy failed")

    snapshot_lock = threading.RLock()
    writer = ConversationPersistenceWriter(
        lambda _snapshot: None,
        debounce_seconds=0.0,
        snapshot_lock=snapshot_lock,
    )
    writer.submit([{"id": "one", "value": BrokenCopy()}])

    assert not writer.flush(timeout=2.0)
    assert isinstance(writer.last_error, RuntimeError)
    assert snapshot_lock.acquire(timeout=1.0)
    snapshot_lock.release()
    assert not writer.close(timeout=2.0)
    assert not writer.is_alive


def test_persistence_close_closes_submission_gate_before_waiting():
    started = threading.Event()
    release = threading.Event()
    close_results = []

    def block(_snapshot):
        started.set()
        release.wait(timeout=2.0)

    writer = ConversationPersistenceWriter(block, debounce_seconds=0.0)
    writer.submit([{"id": "one"}])
    assert started.wait(timeout=1.0)

    closer = threading.Thread(
        target=lambda: close_results.append(writer.close(timeout=None)),
    )
    closer.start()
    deadline = time.monotonic() + 1.0
    while not writer._closed and time.monotonic() < deadline:
        time.sleep(0.01)

    assert writer._closed
    with pytest.raises(RuntimeError, match="closed"):
        writer.submit([{"id": "two"}])

    release.set()
    closer.join(timeout=2.0)
    assert not closer.is_alive()
    assert close_results == [True]
    assert not writer.is_alive


def test_persistence_writer_reports_background_write_errors():
    errors = []

    def fail(_snapshot):
        raise OSError("disk full")

    writer = ConversationPersistenceWriter(
        fail,
        debounce_seconds=0.0,
        on_error=errors.append,
    )
    try:
        writer.submit([{"id": "one"}])
        assert not writer.flush(timeout=2.0)
    finally:
        writer.close(timeout=2.0)

    assert len(errors) == 1
    assert isinstance(errors[0], OSError)
    assert "disk full" in str(errors[0])


def test_persistence_close_uses_one_total_timeout_budget():
    started = threading.Event()
    release = threading.Event()

    def block(_snapshot):
        started.set()
        release.wait(timeout=2.0)

    writer = ConversationPersistenceWriter(block, debounce_seconds=0.0)
    writer.submit([{"id": "one"}])
    assert started.wait(timeout=1.0)

    began = time.monotonic()
    assert not writer.close(timeout=0.1)
    assert time.monotonic() - began < 0.18

    release.set()
    assert writer.close(timeout=None)
    assert not writer.is_alive


def test_recovery_snapshot_is_authoritative_and_promoted_to_primary():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        main = [{"id": "main"}]
        recovery = [{"id": "recovery"}]
        save_conversations(main)
        save_conversation_recovery(recovery)

        # Simulate the older in-flight writer completing after recovery was
        # saved.  Its newer mtime must not make stale primary state win.
        time.sleep(0.02)
        save_conversations(main)
        assert load_conversations() == recovery
        assert not (Path(folder) / "conversations.recovery.json").exists()
        assert load_conversations() == recovery

        save_conversations(main)
        assert load_conversations() == main

        (Path(folder) / "conversations.json").write_text(
            "not json",
            encoding="utf-8",
        )
        save_conversation_recovery(recovery)
        assert load_conversations() == recovery


def _names(folder):
    return {path.name for path in Path(folder).iterdir()}


def test_save_rotates_last_good_primary_to_backup():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        first = [{"id": "a", "updated_at": 1.0, "messages": []}]
        save_conversations(first)
        second = [
            {"id": "a", "updated_at": 2.0, "messages": []},
            {"id": "b", "updated_at": 3.0, "messages": []},
        ]
        save_conversations(second)

        backup = json.loads(
            (Path(folder) / "conversations.backup.json").read_text(
                encoding="utf-8"
            )
        )
        assert backup == first
        primary = json.loads(
            (Path(folder) / "conversations.json").read_text(encoding="utf-8")
        )
        assert {item["id"] for item in primary} == {"a", "b"}


def test_load_restores_from_backup_and_quarantines_corrupt_primary():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        good = [{"id": "c1", "updated_at": 10.0, "messages": []}]
        save_conversations(good)
        # 模拟一次正常重启：读档成功即建立最近好档备份
        assert load_conversations() == good
        # 模拟主档损坏：读档必须回退备份而不是返回空导致清档
        (Path(folder) / "conversations.json").write_text(
            "{not json", encoding="utf-8"
        )

        assert load_conversations() == good
        names = _names(folder)
        assert any(
            name.startswith("conversations.corrupt-") for name in names
        )
        assert "conversations.backup.json" in names
        # 坏档不再占据主档位置，随后首次落盘不会把它当外来内容合并
        assert "conversations.json" not in names


def test_load_without_backup_quarantines_corrupt_primary():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        (Path(folder) / "conversations.json").write_text(
            "not json", encoding="utf-8"
        )

        assert load_conversations() == []
        names = _names(folder)
        assert any(
            name.startswith("conversations.corrupt-") for name in names
        )
        assert "conversations.json" not in names


def test_save_merges_foreign_conversations_from_another_instance():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        ours = [
            {"id": "a", "updated_at": 5.0, "messages": []},
            {"id": "b", "updated_at": 6.0, "messages": ["历史消息"]},
        ]
        save_conversations(ours)
        time.sleep(0.02)
        # 另一实例（陈旧列表 + 一条新对话）写入了主档
        foreign = [
            {"id": "a", "updated_at": 5.0, "messages": []},
            {"id": "c", "updated_at": 9.0, "messages": []},
        ]
        (Path(folder) / "conversations.json").write_text(
            json.dumps(foreign, ensure_ascii=False), encoding="utf-8"
        )

        # 本实例用陈旧列表再次保存：外来新对话必须保留，不得覆盖丢失
        save_conversations(ours)
        restored = load_conversations()
        assert {item["id"] for item in restored} == {"a", "b", "c"}
        assert restored[0]["id"] == "c"  # updated_at 最新者排前
        assert (Path(folder) / "conversations.foreign.json").exists()


def test_isolated_attachment_preparation_returns_text():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "notes.txt"
        path.write_text("context", encoding="utf-8")

        result = prepare_message_text_cancellable(
            "analyze",
            [path],
            [],
            max_input_chars=8000,
            stop_event=threading.Event(),
        )

    assert result.startswith("analyze")
    assert "context" in result


def test_running_attachment_preparation_terminates_isolated_reader_on_stop():
    stop_event = threading.Event()

    class Receiver:
        def poll(self, timeout=0.0):
            stop_event.wait(timeout)
            return False

        def close(self):
            pass

    class Sender:
        def close(self):
            pass

    class Process:
        exitcode = None

        def __init__(self):
            self.started = False
            self.terminated = False

        def start(self):
            self.started = True

        def is_alive(self):
            return self.started and not self.terminated

        def terminate(self):
            self.terminated = True
            self.exitcode = -1

        def join(self, timeout=None):
            pass

    process = Process()

    class Context:
        @staticmethod
        def Pipe(duplex=False):
            assert duplex is False
            return Receiver(), Sender()

        @staticmethod
        def Process(**_kwargs):
            return process

    timer = threading.Timer(0.05, stop_event.set)
    timer.start()
    try:
        with patch(
            "lv_trans.desktop.attachments.multiprocessing.get_context",
            return_value=Context(),
        ):
            try:
                prepare_message_text_cancellable(
                    "analyze",
                    [Path("notes.txt")],
                    [],
                    max_input_chars=8000,
                    stop_event=stop_event,
                )
            except Exception as exc:
                assert isinstance(exc, CancelledError)
            else:
                raise AssertionError("expected attachment cancellation")
    finally:
        timer.cancel()

    assert process.terminated


def test_shutdown_stops_writer_before_detached_fallback_and_destroy():
    calls = []
    saved_snapshots = []

    class Root:
        def destroy(self):
            calls.append("destroy")

    class Scheduler:
        def __init__(self, name, fail=False):
            self.name = name
            self.fail = fail

        def close(self, wait=False):
            calls.append(self.name)
            if self.fail:
                raise RuntimeError("close failed")

    class Broker:
        def force_cancel(self):
            calls.append("force_cancel")

        def close(self, **_kwargs):
            calls.append("broker_close")

    class Writer:
        is_alive = False

        def submit(self, _conversations):
            calls.append("submit")

        def close(self, timeout=0.0):
            assert timeout is None
            calls.append("writer_close")
            return False

    def save(snapshot):
        calls.append("fallback_save")
        saved_snapshots.append(snapshot)
        snapshot[0]["messages"].append("saved")

    app = object.__new__(LVAgentDesktop)
    app.root = Root()
    app.runtimes = {}
    app.conversations = [{"id": "one", "messages": []}]
    app.conversation_lock = threading.RLock()
    app.active_id = None
    app.events = queue.Queue()
    app.io_scheduler = Scheduler("io_close", fail=True)
    app.request_scheduler = Scheduler("request_close")
    app.file_drop = None
    app.com_broker = Broker()
    app.persistence_writer = Writer()

    with patch("lv_trans.desktop_app.save_conversations", side_effect=save):
        app._close()

    assert saved_snapshots == [[{"id": "one", "messages": ["saved"]}]]
    assert app.conversations == [{"id": "one", "messages": []}]
    assert calls == [
        "io_close",
        "request_close",
        "force_cancel",
        "broker_close",
        "submit",
        "writer_close",
        "fallback_save",
        "destroy",
    ]
