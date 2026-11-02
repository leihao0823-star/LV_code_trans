"""Desktop Single conversion sequencing over explicitly borrowed host ports."""
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class DesktopSingleConversionPorts:
    extract: Callable[[Any], Any]
    create_pipeline: Callable[[Callable[[Any], Any]], Any]
    invalidate_signatures: Callable[[], None]
    cached_extraction: Callable[[Any], Any]
    activate: Callable[[], None]
    release: Callable[[], None]
    close_owned: Callable[[], None]
    snapshot_signatures: Callable[[], None]
    save_sdk: Callable[[], None]


@dataclass(frozen=True)
class DesktopSingleConversionResult:
    value: Any
    extraction_result: Any


class DesktopSingleConversionUseCase:
    """Borrow the host's active client; only close when the caller owns it."""

    def __init__(self, ports: DesktopSingleConversionPorts):
        self._ports = ports

    def run(self, vi_path, *, pseudo, subvi_info, emit_c, owns_agent, extraction_record=None):
        ports = self._ports
        extraction_result = None

        def extract(task):
            nonlocal extraction_result
            extraction_result = ports.extract(task)
            return extraction_result

        pipeline = ports.create_pipeline(extract)
        ports.invalidate_signatures()
        cached = ports.cached_extraction(vi_path)
        ports.activate()
        try:
            run_kwargs = dict(
                use_fixture=False, pseudo=pseudo, subvi_info=subvi_info,
                run_exec=False, export_ir=True, emit_c=emit_c,
            )
            if extraction_record is not None:
                run_kwargs["extraction_record"] = extraction_record
            elif cached is not None and pseudo is None:
                run_kwargs["pseudo"], run_kwargs["subvi_info"] = cached
            value = pipeline.run(vi_path, **run_kwargs)
        finally:
            ports.release()
            if owns_agent:
                ports.close_owned()
            ports.snapshot_signatures()
            ports.save_sdk()
        return DesktopSingleConversionResult(value, extraction_result)


@dataclass
class DesktopPathState:
    index: int = 0
    restarts_used: int = 0
    unstable: bool = False


@dataclass(frozen=True)
class DesktopPathPorts:
    stopped: Callable[[], bool]
    progress: Callable[[int, int, Any], None]
    attempt: Callable[[Any], Any]
    failure: Callable[[Any, Exception], Any]
    unstable: Callable[[Any], bool]
    terminal: Callable[[Any], bool]
    restart: Callable[[str], bool]
    restart_reason: Callable[[Any], str]
    settle: Callable[[int, Any, Any], None]
    skip: Callable[[Any], None]


class DesktopPathRun:
    """Own one live path traversal and its bounded recovery/circuit state."""

    def __init__(self, ports: DesktopPathPorts):
        self._ports = ports

    def run(self, paths, *, max_restarts):
        ports = self._ports
        state = DesktopPathState()
        total = len(paths)
        while state.index < total:
            if ports.stopped():
                break
            path = paths[state.index]
            ports.progress(state.index + 1, total, path)
            retried = False
            while True:
                try:
                    value = ports.attempt(path)
                except Exception as exc:
                    value = ports.failure(path, exc)
                if value.get("ok") or not ports.unstable(value):
                    break
                if ports.terminal(value):
                    state.unstable = True
                    break
                if retried:
                    break
                if state.restarts_used >= max_restarts:
                    state.unstable = True
                    break
                reason = ports.restart_reason(value)
                if not ports.restart(reason):
                    state.unstable = True
                    break
                state.restarts_used += 1
                retried = True
            ports.settle(state.index, path, value)
            state.index += 1
            if state.unstable:
                break
        if state.unstable:
            for path in paths[state.index:]:
                ports.skip(path)
        return state


class DesktopRecursiveRecovery:
    """Recursive extraction charges a restart attempt before invoking recovery."""

    def __init__(self, max_restarts):
        self.max_restarts = max_restarts
        self.restarts_used = 0

    def extract(self, *, attempt, unstable, terminal, restart_reason, restart):
        retried = False
        while True:
            artifact, probe = attempt()
            if not unstable(probe) or terminal(probe):
                break
            if retried or self.restarts_used >= self.max_restarts:
                break
            reason = restart_reason(probe)
            self.restarts_used += 1
            if not restart(reason):
                break
            retried = True
        return artifact


@dataclass(frozen=True)
class DesktopClientPorts:
    activate: Callable[[], None]
    release: Callable[[], None]
    close_owned: Callable[[], None]


class DesktopClientCall:
    """Borrow one existing host client without changing its admission or lifetime."""

    def __init__(self, ports: DesktopClientPorts):
        self._ports = ports

    def run(self, callback, *, owns_client=True):
        self._ports.activate()
        try:
            return callback()
        finally:
            self._ports.release()
            if owns_client:
                self._ports.close_owned()


@dataclass(frozen=True)
class DesktopInspectionSteps:
    extract: Callable[[Any], None]
    parse: Callable[[Any], None]
    report: Callable[[Any], Any]


class DesktopInspectionUseCase:
    def __init__(self, steps: DesktopInspectionSteps):
        self._steps = steps

    def run(self, work):
        self._steps.extract(work)
        self._steps.parse(work)
        return self._steps.report(work)


@dataclass(frozen=True)
class DesktopFolderConversionSteps:
    extract: Callable[[Any], None]
    parse: Callable[[Any], None]
    plan: Callable[[Any], None]
    generate: Callable[[Any], None]
    report: Callable[[Any], Any]


class DesktopFolderConversionUseCase:
    def __init__(self, steps: DesktopFolderConversionSteps):
        self._steps = steps

    def run(self, work):
        self._steps.extract(work)
        self._steps.parse(work)
        self._steps.plan(work)
        self._steps.generate(work)
        return self._steps.report(work)


@dataclass(frozen=True)
class DesktopBatchConversionSteps:
    generate: Callable[[Any], None]
    report: Callable[[Any], Any]


class DesktopBatchConversionUseCase:
    def __init__(self, steps: DesktopBatchConversionSteps):
        self._steps = steps

    def run(self, work):
        self._steps.generate(work)
        return self._steps.report(work)


@dataclass(frozen=True)
class DesktopClosureConversionSteps:
    extract: Callable[[Any], bool]
    plan: Callable[[Any], None]
    generate: Callable[[Any], None]
    report: Callable[[Any], Any]


class DesktopClosureConversionUseCase:
    def __init__(self, steps: DesktopClosureConversionSteps):
        self._steps = steps

    def run(self, work):
        if not self._steps.extract(work):
            return work.result
        self._steps.plan(work)
        self._steps.generate(work)
        return self._steps.report(work)
