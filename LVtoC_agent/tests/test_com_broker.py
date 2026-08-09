import threading
import time
from concurrent.futures import (
    CancelledError,
    ThreadPoolExecutor,
    TimeoutError as FutureTimeoutError,
)
from pathlib import Path

import pytest

from lv_trans.concurrency import BrokeredAdvisorClient, ComExtractionBroker


class FakeAdvisorClient:
    def __init__(self):
        self.cancel_event = threading.Event()
        self.owner_threads = set()
        self.closed = False

    def set_cancel_event(self, event):
        self.cancel_event = event or threading.Event()

    def connect(self):
        self.owner_threads.add(threading.get_ident())
        return "fake-1.0"

    def get_subvi_info(self, vi_path, need_pic=False):
        self.owner_threads.add(threading.get_ident())
        time.sleep(0.03)
        return "info:{}:{}".format(Path(vi_path).name, need_pic)

    def get_vi_content(self, vi_path, need_pic=False):
        self.owner_threads.add(threading.get_ident())
        time.sleep(0.03)
        return "pseudo:{}:{}".format(Path(vi_path).name, need_pic)

    def request_cancel(self):
        self.cancel_event.set()

    def close(self):
        self.closed = True


def test_com_broker_serializes_calls_on_one_owner_thread():
    client = FakeAdvisorClient()
    broker = ComExtractionBroker(lambda: client)
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [
                executor.submit(broker.get_vi_content, "Demo{}.vi".format(index))
                for index in range(12)
            ]
            values = [future.result() for future in futures]

        assert len(values) == 12
        assert len(client.owner_threads) == 1
        stats = broker.stats()
        assert stats.completed == 12
        assert stats.failed == 0
        assert stats.max_active == 1
    finally:
        broker.close()
    assert client.closed


def test_brokered_client_uses_shared_queue_and_preserves_cancellation():
    client = FakeAdvisorClient()
    broker = ComExtractionBroker(lambda: client)
    adapter = BrokeredAdvisorClient(broker)
    cancel_event = threading.Event()
    adapter.set_cancel_event(cancel_event)
    try:
        assert adapter.connect() == "fake-1.0"
        assert adapter.get_subvi_info("Child.vi") == "info:Child.vi:False"

        cancel_event.set()
        with pytest.raises(CancelledError):
            adapter.get_vi_content("Canceled.vi")
    finally:
        broker.close()


def test_canceling_queued_request_does_not_cancel_active_request():
    class BlockingAdvisorClient(FakeAdvisorClient):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()
            self.cancel_calls = 0

        def get_vi_content(self, vi_path, need_pic=False):
            self.owner_threads.add(threading.get_ident())
            self.started.set()
            self.release.wait(timeout=2.0)
            return "pseudo:{}:{}".format(Path(vi_path).name, need_pic)

        def request_cancel(self):
            self.cancel_calls += 1
            super().request_cancel()

    client = BlockingAdvisorClient()
    broker = ComExtractionBroker(lambda: client)
    active_cancel = threading.Event()
    queued_cancel = threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            active = executor.submit(
                broker.get_vi_content,
                "Active.vi",
                cancel_event=active_cancel,
            )
            assert client.started.wait(timeout=1.0)
            queued = broker.submit(
                "get_vi_content",
                Path("Queued.vi"),
                False,
                cancel_event=queued_cancel,
            )

            assert broker.request_cancel(queued_cancel) is False
            assert queued_cancel.is_set()
            assert not active_cancel.is_set()
            assert client.cancel_calls == 0

            client.release.set()
            assert active.result(timeout=1.0) == "pseudo:Active.vi:False"
            with pytest.raises(CancelledError):
                queued.result(timeout=1.0)
    finally:
        client.release.set()
        broker.close()


def test_broker_retries_client_factory_after_transient_start_failure():
    client = FakeAdvisorClient()
    attempts = []

    def factory():
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise RuntimeError("temporary LabVIEW startup failure")
        return client

    broker = ComExtractionBroker(factory)
    try:
        with pytest.raises(RuntimeError, match="temporary LabVIEW"):
            broker.connect()
        assert broker.connect() == "fake-1.0"
        assert len(attempts) == 2
        assert broker._client is client
    finally:
        broker.close()


def test_queued_synchronous_call_releases_caller_when_canceled():
    class BlockingAdvisorClient(FakeAdvisorClient):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def get_vi_content(self, vi_path, need_pic=False):
            self.started.set()
            self.release.wait(timeout=2.0)
            return str(vi_path)

    client = BlockingAdvisorClient()
    broker = ComExtractionBroker(lambda: client)
    active_cancel = threading.Event()
    queued_cancel = threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            active = executor.submit(
                broker.get_vi_content,
                "Active.vi",
                cancel_event=active_cancel,
            )
            assert client.started.wait(timeout=1.0)
            queued = executor.submit(
                broker.get_vi_content,
                "Queued.vi",
                cancel_event=queued_cancel,
            )
            queued_cancel.set()

            started = time.monotonic()
            with pytest.raises(CancelledError):
                queued.result(timeout=0.5)
            assert time.monotonic() - started < 0.5
            assert not active.done()

            client.release.set()
            assert active.result(timeout=1.0).endswith("Active.vi")
    finally:
        client.release.set()
        broker.close()


def test_broker_timeout_signals_active_request_cancellation():
    class CancelAwareClient(FakeAdvisorClient):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.cancel_calls = 0

        def get_vi_content(self, vi_path, need_pic=False):
            self.started.set()
            self.cancel_event.wait(timeout=2.0)
            return str(vi_path)

        def request_cancel(self):
            self.cancel_calls += 1
            super().request_cancel()

    client = CancelAwareClient()
    broker = ComExtractionBroker(lambda: client)
    try:
        with pytest.raises(FutureTimeoutError):
            broker.get_vi_content("Slow.vi", timeout=0.1)
        assert client.started.is_set()
        assert client.cancel_calls == 1
    finally:
        broker.close()


def test_cancellation_handoff_cannot_cross_to_next_request():
    class HandoffClient(FakeAdvisorClient):
        def __init__(self):
            super().__init__()
            self.active_name = ""
            self.a_started = threading.Event()
            self.a_release = threading.Event()
            self.b_started = threading.Event()
            self.cancel_entered = threading.Event()
            self.cancel_return = threading.Event()
            self.cancel_targets = []

        def get_vi_content(self, vi_path, need_pic=False):
            self.active_name = Path(vi_path).stem
            if self.active_name == "A":
                self.a_started.set()
                self.a_release.wait(timeout=2.0)
            else:
                self.b_started.set()
            return self.active_name

        def request_cancel(self):
            self.cancel_targets.append(self.active_name)
            self.cancel_entered.set()
            self.a_release.set()
            self.cancel_return.wait(timeout=2.0)

    client = HandoffClient()
    broker = ComExtractionBroker(lambda: client)
    cancel_a = threading.Event()
    cancel_b = threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            active = executor.submit(
                broker.get_vi_content,
                "A.vi",
                cancel_event=cancel_a,
            )
            assert client.a_started.wait(timeout=1.0)
            queued = broker.submit(
                "get_vi_content",
                Path("B.vi"),
                False,
                cancel_event=cancel_b,
            )
            cancel_thread = threading.Thread(
                target=broker.request_cancel,
                args=(cancel_a,),
                daemon=True,
            )
            cancel_thread.start()
            assert client.cancel_entered.wait(timeout=1.0)
            assert not client.b_started.wait(timeout=0.1)

            client.cancel_return.set()
            cancel_thread.join(timeout=1.0)
            with pytest.raises(CancelledError):
                active.result(timeout=1.0)
            assert queued.result(timeout=1.0) == "B"

        assert client.cancel_targets == ["A"]
        assert not cancel_b.is_set()
    finally:
        client.a_release.set()
        client.cancel_return.set()
        broker.close()


def test_set_cancel_event_failure_completes_future_and_worker_recovers():
    class BindingFailureClient(FakeAdvisorClient):
        def __init__(self):
            super().__init__()
            self.fail_next_binding = True

        def set_cancel_event(self, event):
            if event is not None and self.fail_next_binding:
                self.fail_next_binding = False
                raise RuntimeError("binding failed")
            super().set_cancel_event(event)

    client = BindingFailureClient()
    broker = ComExtractionBroker(lambda: client)
    try:
        with pytest.raises(RuntimeError, match="binding failed"):
            broker.connect()
        assert broker.connect() == "fake-1.0"
        assert broker.stats().failed == 1
        assert broker.stats().completed == 1
    finally:
        broker.close()
