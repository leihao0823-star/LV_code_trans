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


def test_success_is_not_published_until_cancel_binding_cleanup_finishes():
    entered, release = threading.Event(), threading.Event()

    class SlowCleanup(FakeAdvisorClient):
        def set_cancel_event(self, event):
            if event is None:
                entered.set()
                assert release.wait(5)
            super().set_cancel_event(event)

    broker = ComExtractionBroker(SlowCleanup)
    try:
        future = broker.submit('get_vi_content', Path('fixture.vi'), cancel_event=threading.Event())
        assert entered.wait(2)
        assert not future.done()
        release.set()
        assert future.result(timeout=2) == 'pseudo:fixture.vi:False'
        assert broker.stats().active == 0
    finally:
        release.set()
        broker.close()


def test_new_request_rebinds_only_after_failed_sta_releases():
    from lv_trans.contracts.budgets import OwnerResourceObservation

    class Client(FakeAdvisorClient):
        def __init__(self):
            super().__init__()
            self.session_valid = True
            self.pending = True

        def resource_observation(self):
            return OwnerResourceObservation(self.pending, self.pending, self.session_valid)

        def get_vi_content(self, vi_path, need_pic=False):
            if not self.session_valid:
                raise RuntimeError('LV_SESSION_UNHEALTHY')
            self.session_valid = False
            raise RuntimeError('COM_TIMEOUT')

    failed, healthy = Client(), FakeAdvisorClient()
    created = []

    def factory():
        client = failed if not created else healthy
        created.append(client)
        return client

    broker = ComExtractionBroker(factory)
    first = threading.Event()
    try:
        with pytest.raises(RuntimeError, match='COM_TIMEOUT'):
            broker.get_vi_content('Main.vi', cancel_event=first)
        with pytest.raises(RuntimeError, match='LV_SESSION_UNHEALTHY'):
            broker.get_vi_content('Main.vi', cancel_event=threading.Event())
        assert created == [failed] and not failed.closed
        failed.pending = False
        # Releasing the owner never enables an in-turn automatic reattachment.
        with pytest.raises(RuntimeError, match='LV_SESSION_UNHEALTHY'):
            broker.get_vi_content('Main.vi', cancel_event=first)
        canceled = threading.Event()
        canceled.set()
        with pytest.raises(CancelledError):
            broker.get_vi_content('Main.vi', cancel_event=canceled)
        assert created == [failed]
        assert broker.get_vi_content('Main.vi', cancel_event=threading.Event()) == 'pseudo:Main.vi:False'
        assert created == [failed, healthy] and failed.closed
        assert broker.stats().max_active == 1
    finally:
        broker.close()


def test_invalid_client_without_observable_release_is_not_replaced():
    client = FakeAdvisorClient()
    client.session_valid = False
    created = []
    broker = ComExtractionBroker(lambda: created.append(client) or client)
    try:
        broker.connect(cancel_event=threading.Event())
        broker.connect(cancel_event=threading.Event())
        assert created == [client] and not client.closed
    finally:
        broker.close()


def test_failed_replacement_is_not_recreated_again_in_same_request():
    from lv_trans.contracts.budgets import OwnerResourceObservation

    class Client(FakeAdvisorClient):
        session_valid = True

        def resource_observation(self):
            return OwnerResourceObservation(False, False, self.session_valid)

        def get_vi_content(self, *args):
            self.session_valid = False
            raise RuntimeError('COM_TIMEOUT')

    created = []
    def factory():
        client = Client()
        created.append(client)
        return client
    broker = ComExtractionBroker(factory)
    try:
        for event in [threading.Event(), threading.Event()]:
            for _ in range(2):
                with pytest.raises(RuntimeError, match='COM_TIMEOUT'):
                    broker.get_vi_content('Main.vi', cancel_event=event)
        assert len(created) == 2
    finally:
        broker.close()


def test_replacement_factory_failure_completes_future_and_next_request_can_retry():
    from lv_trans.contracts.budgets import OwnerResourceObservation

    client = FakeAdvisorClient()
    client.session_valid = False
    client.resource_observation = lambda: OwnerResourceObservation(False, False, False)
    healthy = FakeAdvisorClient()
    attempts = []
    def factory():
        attempts.append(True)
        if len(attempts) == 2:
            raise RuntimeError('reattach failed')
        return client if len(attempts) == 1 else healthy
    broker = ComExtractionBroker(factory)
    try:
        first = threading.Event()
        with pytest.raises(RuntimeError, match='reattach failed'):
            broker.connect(cancel_event=first)
        assert broker.connect(cancel_event=first) == 'fake-1.0'
        assert len(attempts) == 2
        assert broker.connect(cancel_event=threading.Event()) == 'fake-1.0'
        assert len(attempts) == 3
    finally:
        broker.close()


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

    assert not broker.resource_observation().supported
    assert not broker.resource_observation().released
    assert client.closed


def test_broker_does_not_claim_unknown_legacy_client_owner_release():
    client = FakeAdvisorClient()
    broker = ComExtractionBroker(lambda: client)
    try:
        assert broker.connect() == 'fake-1.0'
        observation = broker.resource_observation()
        assert not observation.supported and observation.pending
        assert not observation.released
    finally:
        broker.close()


def test_broker_retains_a_retired_blocked_sta_owner_without_replacement():
    from lv_trans.contracts.budgets import OwnerResourceObservation
    class Client(FakeAdvisorClient):
        def __init__(self): super().__init__(); self.blocked = True
        def resource_observation(self): return OwnerResourceObservation(self.blocked, self.blocked, False)
    client = Client()
    factories = []
    def factory(): factories.append(True); return client
    broker = ComExtractionBroker(factory)
    assert broker.connect() == 'fake-1.0'
    broker.close()
    observation = broker.resource_observation()
    assert observation.worker_alive and observation.pending and not observation.released
    with pytest.raises(RuntimeError): broker.start()
    assert factories == [True]
    client.blocked = False
    assert broker.resource_observation().released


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


def test_old_broker_operation_cancel_cannot_cancel_new_active_task():
    from lv_trans.contracts.budgets import OwnerResourceObservation
    from lv_trans.application.context import ExecutionContext
    from lv_trans.composition.conversion import tracked_owner_call
    entered, release = threading.Event(), threading.Event()
    class Client(FakeAdvisorClient):
        def resource_observation(self): return OwnerResourceObservation(True, False, True)
        def get_vi_content(self, vi_path, need_pic=False):
            if str(vi_path) == 'B.vi':
                entered.set(); assert release.wait(2)
                assert not self.cancel_event.is_set()
            return str(vi_path)
    client = Client()
    broker = ComExtractionBroker(lambda: client)
    old, current = threading.Event(), threading.Event()
    facade = BrokeredAdvisorClient(broker)
    facade.set_cancel_event(old)
    cancel = facade.capture_resource_cancel()
    a, b = ExecutionContext(), ExecutionContext()
    try:
        assert tracked_owner_call(a, facade, lambda: facade.get_vi_content('A.vi')) == 'A.vi'
        facade.set_cancel_event(current)
        results = []
        worker = threading.Thread(target=lambda: results.append(
            tracked_owner_call(b, facade, lambda: facade.get_vi_content('B.vi'))))
        worker.start(); assert entered.wait(1)
        cancel(); a.cancel()
        assert old.is_set() and not current.is_set()
        assert broker.capture_resource_cancel() is None
        # Bare broker cancellation is explicitly unsupported; never wildcard-stop B.
        from lv_trans.application.context import ResourcePendingError
        with pytest.raises(ResourcePendingError):
            tracked_owner_call(ExecutionContext(), broker, lambda: None)
        release.set(); worker.join(2)
        assert not worker.is_alive() and results == ['B.vi']
    finally:
        release.set(); broker.close()
