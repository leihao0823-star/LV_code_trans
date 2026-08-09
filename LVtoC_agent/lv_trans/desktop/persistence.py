"""Debounced background persistence for desktop conversation snapshots."""

from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable


class ConversationPersistenceWriter:
    """Keep only the newest snapshot and serialize/write it off the Tk thread."""

    def __init__(
        self,
        write_fn: Callable[[list[dict[str, object]]], None],
        *,
        debounce_seconds: float = 0.25,
        thread_name: str = "lvagent-conversation-writer",
        on_error: Callable[[BaseException], None] | None = None,
        snapshot_lock: object = None,
    ):
        self._write_fn = write_fn
        self._on_error = on_error
        self._snapshot_lock = snapshot_lock
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._condition = threading.Condition()
        self._pending: list[dict[str, object]] | None = None
        self._pending_generation = 0
        self._written_generation = 0
        self._deadline = 0.0
        self._force_generation = 0
        self._closed = False
        self._worker_stopped = False
        self._last_error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._worker,
            name=thread_name,
            daemon=False,
        )
        self._thread.start()

    @property
    def last_error(self) -> BaseException | None:
        with self._condition:
            return self._last_error

    @property
    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def submit(self, conversations: list[dict[str, object]]) -> int:
        with self._condition:
            if self._closed:
                raise RuntimeError("conversation persistence writer is closed")
            self._pending_generation += 1
            generation = self._pending_generation
            # Keep the latest source reference and perform the archive-sized
            # deepcopy on the writer thread after debouncing.  A later submit
            # during the copy creates another generation, so the newest state
            # is copied and written again before flush returns.
            self._pending = conversations
            self._deadline = time.monotonic() + self._debounce_seconds
            self._condition.notify_all()
            return generation

    def flush(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            target = self._pending_generation
            if target > self._written_generation:
                self._force_generation = max(self._force_generation, target)
                self._condition.notify_all()
            return self._wait_for_generation_locked(target, deadline)

    def close(self, *, timeout: float | None = None) -> bool:
        if threading.current_thread() is self._thread:
            raise RuntimeError("conversation persistence writer cannot close itself")

        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            self._closed = True
            target = self._pending_generation
            self._force_generation = max(self._force_generation, target)
            self._condition.notify_all()
            flushed = self._wait_for_generation_locked(target, deadline)

        remaining = (
            None
            if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        self._thread.join(timeout=remaining)
        with self._condition:
            stopped = self._worker_stopped and not self._thread.is_alive()
            final_write_succeeded = (
                self._written_generation >= target and self._last_error is None
            )
        return flushed and final_write_succeeded and stopped

    def _wait_for_generation_locked(
        self,
        target: int,
        deadline: float | None,
    ) -> bool:
        while self._written_generation < target:
            if self._worker_stopped:
                return False
            if deadline is None:
                self._condition.wait()
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._condition.wait(remaining)
        return self._last_error is None

    def _worker(self) -> None:
        try:
            while True:
                with self._condition:
                    while self._pending is None and not self._closed:
                        self._condition.wait()
                    if self._pending is None and self._closed:
                        return
                    generation = self._pending_generation
                    forced = self._force_generation >= generation
                    remaining = self._deadline - time.monotonic()
                    if not forced and remaining > 0:
                        self._condition.wait(remaining)
                        continue
                    source = self._pending
                    self._pending = None

                error: BaseException | None = None
                try:
                    assert source is not None
                    snapshot = _copy_conversation_archive(
                        source,
                        self._snapshot_lock,
                    )
                    self._write_fn(snapshot)
                except BaseException as exc:
                    error = exc

                with self._condition:
                    self._written_generation = max(
                        self._written_generation,
                        generation,
                    )
                    self._last_error = error
                    self._condition.notify_all()
                if error is not None and self._on_error is not None:
                    try:
                        self._on_error(error)
                    except Exception:
                        pass
        finally:
            with self._condition:
                self._worker_stopped = True
                self._condition.notify_all()


def _copy_conversation_archive(
    conversations: list[dict[str, object]],
    snapshot_lock: object = None,
) -> list[dict[str, object]]:
    if snapshot_lock is None:
        return copy.deepcopy(conversations)

    with snapshot_lock:
        return copy.deepcopy(conversations)
