"""Coordinator for deterministic child-agent execution and bounded aggregation."""

from __future__ import annotations

import multiprocessing
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from typing import Callable, Iterable

from ..concurrency.worker_pools import WorkerPoolConfig
from .aggregation import aggregate_subvi_results
from .contracts import (
    AgentDiagnostic,
    AgentStatus,
    DiagnosticSeverity,
    RunAggregate,
    SubVIParseRequest,
    SubVIParseResult,
)
from .subvi_parse import SubVIParseAgent

ProgressFn = Callable[[int, int, SubVIParseResult], None]
ParseWorker = Callable[[str, SubVIParseRequest], SubVIParseResult]
_PROCESS_CANCEL_EVENT: object | None = None


class AgentCoordinator:
    """Run child agents and expose only compact aggregate context upstream."""

    def __init__(
        self,
        output_root: str | Path,
        *,
        pool_config: WorkerPoolConfig | None = None,
        parse_worker: ParseWorker | None = None,
    ):
        self.output_root = Path(output_root).resolve()
        self.pool_config = pool_config or WorkerPoolConfig.from_environment()
        self.parse_worker = parse_worker or _parse_subvi_worker

    def parse_subvis(
        self,
        requests: Iterable[SubVIParseRequest],
        *,
        stop_event: object = None,
        on_progress: ProgressFn | None = None,
        execution_mode: str = "auto",
        max_workers: int | None = None,
    ) -> tuple[list[SubVIParseResult], RunAggregate]:
        ordered = sorted(list(requests), key=lambda item: item.vi_path.lower())
        config = self.pool_config
        if max_workers is not None:
            config = WorkerPoolConfig(
                max_workers=max(1, int(max_workers)),
                sync_threshold=config.sync_threshold,
                poll_interval_seconds=config.poll_interval_seconds,
            )
        if not config.should_parallelize(len(ordered), execution_mode):
            results = self._parse_sync(
                ordered,
                stop_event=stop_event,
                on_progress=on_progress,
            )
            mode = "sync"
            workers = 1 if ordered else 0
        else:
            results = self._parse_parallel(
                ordered,
                config=config,
                stop_event=stop_event,
                on_progress=on_progress,
            )
            mode = "parallel"
            workers = config.worker_count(len(ordered))

        results.sort(key=lambda item: item.vi_path.lower())
        aggregate = aggregate_subvi_results(results)
        aggregate.usage["parallelism"] = {
            "mode": mode,
            "workers": workers,
            "tasks": len(ordered),
        }
        return results, aggregate

    def _parse_sync(
        self,
        requests: list[SubVIParseRequest],
        *,
        stop_event: object,
        on_progress: ProgressFn | None,
    ) -> list[SubVIParseResult]:
        results: list[SubVIParseResult] = []
        agent = SubVIParseAgent(self.output_root)
        total = len(requests)
        for index, request in enumerate(requests, start=1):
            if _stopped(stop_event):
                result = _canceled_result(request)
            else:
                result = agent.run(request, stop_event=stop_event)
            results.append(result)
            if on_progress is not None:
                on_progress(index, total, result)
        return results

    def _parse_parallel(
        self,
        requests: list[SubVIParseRequest],
        *,
        config: WorkerPoolConfig,
        stop_event: object,
        on_progress: ProgressFn | None,
    ) -> list[SubVIParseResult]:
        total = len(requests)
        worker_count = config.worker_count(total)
        context = multiprocessing.get_context("spawn")
        process_cancel = context.Event()
        waiting = deque(enumerate(requests))
        active: dict[object, tuple[int, SubVIParseRequest]] = {}
        completed: dict[int, SubVIParseResult] = {}
        cancellation_started = False
        progress_count = 0

        executor = ProcessPoolExecutor(
            max_workers=worker_count,
            mp_context=context,
            initializer=_initialize_parse_worker,
            initargs=(process_cancel,),
        )
        try:
            _submit_available(
                executor,
                active,
                waiting,
                worker_count,
                str(self.output_root),
                self.parse_worker,
            )
            while active:
                if _stopped(stop_event) and not cancellation_started:
                    cancellation_started = True
                    process_cancel.set()
                    while waiting:
                        index, request = waiting.popleft()
                        completed[index] = _canceled_result(request)
                    for future in active:
                        future.cancel()

                done, _pending = wait(
                    tuple(active),
                    timeout=config.poll_interval_seconds,
                    return_when=FIRST_COMPLETED,
                )
                if not done:
                    continue
                for future in done:
                    index, request = active.pop(future)
                    if cancellation_started:
                        result = _canceled_result(request)
                    else:
                        try:
                            result = future.result()
                        except BaseException as exc:
                            result = _failed_result(request, exc)
                    completed[index] = result
                    progress_count += 1
                    if on_progress is not None:
                        on_progress(progress_count, total, result)

                if not cancellation_started:
                    _submit_available(
                        executor,
                        active,
                        waiting,
                        worker_count,
                        str(self.output_root),
                        self.parse_worker,
                    )
        finally:
            if cancellation_started:
                process_cancel.set()
            executor.shutdown(wait=True)

        for index, request in enumerate(requests):
            completed.setdefault(index, _canceled_result(request))
        return [completed[index] for index in range(total)]


def _initialize_parse_worker(cancel_event: object) -> None:
    global _PROCESS_CANCEL_EVENT
    _PROCESS_CANCEL_EVENT = cancel_event


def _parse_subvi_worker(
    output_root: str,
    request: SubVIParseRequest,
) -> SubVIParseResult:
    return SubVIParseAgent(output_root).run(
        request,
        stop_event=_PROCESS_CANCEL_EVENT,
    )


def _submit_available(
    executor: ProcessPoolExecutor,
    active: dict[object, tuple[int, SubVIParseRequest]],
    waiting: deque[tuple[int, SubVIParseRequest]],
    worker_count: int,
    output_root: str,
    parse_worker: ParseWorker,
) -> None:
    while waiting and len(active) < worker_count:
        index, request = waiting.popleft()
        future = executor.submit(parse_worker, output_root, request)
        active[future] = (index, request)


def _canceled_result(request: SubVIParseRequest) -> SubVIParseResult:
    return SubVIParseResult(
        context=request.context,
        vi_path=str(Path(request.vi_path).resolve()),
        vi_name=Path(request.vi_path).stem,
        status=AgentStatus.CANCELED,
        diagnostics=[
            AgentDiagnostic(
                code="subvi_parse_canceled",
                stage="parse",
                severity=DiagnosticSeverity.INFO,
                message="VI parse task was canceled",
                retryable=True,
            )
        ],
    )


def _failed_result(
    request: SubVIParseRequest,
    exc: BaseException,
) -> SubVIParseResult:
    return SubVIParseResult(
        context=request.context,
        vi_path=str(Path(request.vi_path).resolve()),
        vi_name=Path(request.vi_path).stem,
        status=AgentStatus.FAILED,
        diagnostics=[
            AgentDiagnostic(
                code="subvi_parse_worker_failed",
                stage="parse",
                severity=DiagnosticSeverity.ERROR,
                message="{}: {}".format(type(exc).__name__, exc),
                retryable=True,
            )
        ],
    )


def _stopped(stop_event: object) -> bool:
    return bool(
        stop_event is not None
        and getattr(stop_event, "is_set", lambda: False)()
    )
