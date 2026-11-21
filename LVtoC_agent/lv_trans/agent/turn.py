"""Turn decisions and lifecycle; physical capabilities remain in explicit ports."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from lv_trans.agent.cancellation import CancellationScope
from lv_trans.agent.contracts import TurnTermination, TerminationReason
from lv_trans.agent.intent import analysis_request_text


@dataclass(frozen=True)
class TurnState:
    phase: str = 'prepared'
    model_round: int = 0
    termination: Optional[TurnTermination] = None


class TurnStateMachine:
    """Own response decisions and the current phase, never execution authority."""

    _PHASES = frozenset({
        'prepared', 'planning', 'reading', 'tool_wait', 'model_wait',
        'synthesizing', 'finished',
    })

    def __init__(self):
        self._state = TurnState()

    @property
    def state(self) -> TurnState:
        return self._state

    def move(self, phase: str) -> None:
        if phase not in self._PHASES:
            raise ValueError('Unknown turn phase')
        if self._state.phase == 'finished':
            raise RuntimeError('Turn already finished')
        self._state = replace(self._state, phase=phase)

    def begin_round(self, number: int) -> None:
        self.move('planning')
        self._state = replace(self._state, model_round=number)

    def response_action(self, *, nudges_available: bool, tools_available: bool,
                        coverage: 'CoverageStatus', note_accepted: bool,
                        announced: bool, has_digest: bool) -> str:
        if (nudges_available and tools_available and not coverage.failed
                and (coverage.required or coverage.structural or announced)):
            self.move('reading')
            return 'nudge'
        self.move('synthesizing')
        if note_accepted and not coverage.pending and not coverage.failed:
            return 'notes_complete'
        if coverage.required:
            return 'partial'
        if has_digest:
            return 'digest'
        return 'answer'

    def execute_tool(self, callback: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        previous = self._state.phase
        self.move('tool_wait')
        try:
            return callback()
        finally:
            self.move(previous)

    def finish(self, termination: TurnTermination) -> None:
        self._state = replace(self._state, phase='finished', termination=termination)


@dataclass(frozen=True)
class TurnIntent:
    latest_user: Optional[Dict[str, object]]
    conversation_paths: Tuple[str, ...]
    conversation_folders: Tuple[str, ...]
    paths: Tuple[str, ...] = ()
    folders: Tuple[str, ...] = ()
    target: Optional[str] = None
    operated_paths: Tuple[str, ...] = ()
    operated_folders: Tuple[str, ...] = ()
    remembered_subvis: Tuple[str, ...] = ()


class IntentResolver:
    """Resolve conversation references; all actual access is rechecked by ports."""

    def __init__(self, *, extract_paths: Callable, extract_folders: Callable,
                 recent_paths: Callable, recent_folders: Callable,
                 remembered_paths: Callable, resolve_paths: Callable,
                 resolve_folders: Callable, fallback_target: Callable):
        self._extract_paths = extract_paths
        self._extract_folders = extract_folders
        self._recent_paths = recent_paths
        self._recent_folders = recent_folders
        self._remembered_paths = remembered_paths
        self._resolve_paths = resolve_paths
        self._resolve_folders = resolve_folders
        self._fallback_target = fallback_target

    @staticmethod
    def latest_request_text(work: Iterable[Dict[str, object]]) -> str:
        return next((str(message.get('content', '')) for message in reversed(work)
                     if message.get('role') == 'user'), '')

    def resolve(self, work: List[Dict[str, object]], policy) -> TurnIntent:
        user_messages = [message for message in work if message.get('role') == 'user']
        latest_user = next((message for message in reversed(work)
                            if message.get('role') == 'user'), None)
        paths = list(policy.paths)
        folders = list(policy.folders)
        if not policy.paths_supported or not policy.folders_supported:
            for message in reversed(user_messages):
                content = str(message.get('content', ''))
                if not policy.paths_supported:
                    for path in self._extract_paths(content):
                        if path not in paths:
                            paths.append(path)
                if not policy.folders_supported:
                    for folder in self._extract_folders(content):
                        if folder not in folders:
                            folders.append(folder)
        if latest_user is None:
            return TurnIntent(None, tuple(paths), tuple(folders))
        content = str(latest_user.get('content', ''))
        target = (policy.target if policy.target_supported and policy.target
                  else self._fallback_target(content))
        operated_paths = self._recent_paths(work)
        operated_folders = self._recent_folders(work)
        remembered = self._remembered_paths(work)
        resolved_paths = self._resolve_paths(
            content, paths, operated_paths=operated_paths,
            allow_recent=bool(target), subvi_paths=remembered)
        resolved_folders = self._resolve_folders(
            content, folders, operated_folders=operated_folders,
            allow_recent=bool(target))
        explicit = self._extract_paths(content)
        if explicit:
            # Attachment folders grant access; they are not an instruction to scan
            # the entire tree. The dispatcher still authorizes each requested VI.
            resolved_paths = explicit
            resolved_folders = []
        elif not self._extract_folders(content) and re.fullmatch(
                r"\s*(?:请\s*)?(?:重新|再次|重试)\s*(?:解析|分析|提取)(?:\s*(?:一下|一次|VI))?[。！!\s]*",
                analysis_request_text(content), re.IGNORECASE):
            for previous in reversed(user_messages[:-1]):
                previous_content = str(previous.get('content', ''))
                previous_paths = self._extract_paths(previous_content)
                previous_folders = self._extract_folders(previous_content)
                if previous_paths or previous_folders:
                    resolved_paths = previous_paths
                    resolved_folders = [] if previous_paths else previous_folders
                    break
        return TurnIntent(latest_user, tuple(paths), tuple(folders),
                          tuple(resolved_paths), tuple(resolved_folders), target,
                          tuple(operated_paths), tuple(operated_folders), tuple(remembered))


@dataclass(frozen=True)
class CoverageStatus:
    pending: List[Dict[str, Any]]
    required: bool
    failed: bool
    structural: bool
    subvis: List[str]


class CoveragePlanner:
    """Own retained-note and nudge state, observing current coverage on demand."""

    def __init__(self, work, *, complete: bool, enforced: bool, nudge_limit: int,
                 pending_subvis: Callable, pending_coverage: Callable,
                 query_failed: Callable, may_analyze: Callable):
        self.work = work
        self.complete = complete
        self.enforced = enforced
        self.nudge_limit = nudge_limit
        self.nudges_used = 0
        self._pending_subvis = pending_subvis
        self._pending_coverage = pending_coverage
        self._query_failed = query_failed
        self._may_analyze = may_analyze

    @property
    def nudges_available(self) -> bool:
        return self.nudges_used < self.nudge_limit

    def nudge(self) -> None:
        self.nudges_used += 1

    def notes_pending(self) -> bool:
        return any(bool(message.get('coverage_note_pending')) for message in self.work)

    def accept_notes(self, assistant) -> bool:
        pending = [message for message in self.work
                   if bool(message.get('coverage_note_pending'))]
        accepted = bool(self.enforced and pending
                        and '[覆盖笔记]' in str(assistant.get('content', '')))
        if accepted:
            for message in pending:
                message['coverage_note_pending'] = False
        return accepted

    def observe(self) -> CoverageStatus:
        subvis = self._pending_subvis()
        pending = self._pending_coverage() if self.complete else []
        failed = self.complete and self._query_failed()
        required = bool(pending) or self.notes_pending() or failed
        structural = bool(subvis) and self._may_analyze()
        return CoverageStatus(pending, required, failed, structural, subvis)


class ContinuationPolicy:
    """Keep continuation counters within one streaming invocation."""

    def __init__(self, *, stream_turn: Callable, bridge: Callable,
                 limit: int, max_output_chars: Callable, max_output_tokens: Callable):
        self._stream_turn = stream_turn
        self._bridge = bridge
        self._limit = limit
        self._max_output_chars = max_output_chars
        self._max_output_tokens = max_output_tokens

    def stream(self, work, assistant, stop_event, on_reasoning):
        continuations = 0
        emitted_chars = 0
        while (assistant.get('finish_reason') == 'length'
               and not assistant.get('truncated')
               and continuations < self._limit and not stop_event.is_set()):
            emitted_chars += len(str(assistant.get('content', '')))
            work.append(self._bridge(assistant))
            work.append({
                'role': 'user',
                'content': '从刚才中断处继续，完成尚未输出的剩余内容；不要重复已输出的部分。',
            })
            yield '\n\n'
            continuations += 1
            assistant = yield from self._stream_turn(
                work, stop_event, tools=None, on_reasoning=on_reasoning,
                output_char_limit=max(500, int(self._max_output_chars()) - emitted_chars),
                max_tokens=int(self._max_output_tokens()), mark_length=False)
        return assistant


class FinalResponseAssembler:
    """Append final synthesis input without inventing facts or changing messages."""

    def __init__(self, work, *, compose: Callable, begin_synthesis: Callable):
        self._work = work
        self._compose = compose
        self._begin_synthesis = begin_synthesis

    def append(self, base_prompt: str, subvi_digest: str) -> None:
        self._begin_synthesis()
        self._work.append({
            'role': 'user',
            'content': self._compose(base_prompt, subvi_digest),
        })


class RunLifecycle:
    """Bind and close one existing cancellation scope; never release physical owners."""

    def __init__(self, scope: CancellationScope, stop_event: threading.Event):
        self.scope = scope
        self.stop_event = stop_event

    @classmethod
    def start(cls, *, current_scope, parent_scope, stop_event, deadline):
        if parent_scope is None:
            current_scope.close()
            scope = CancellationScope(stop_event, deadline=deadline)
        else:
            scope = parent_scope.child(stop_event, deadline=deadline)
        return cls(scope, stop_event)

    def bind(self, model_calls, execution_context, control) -> None:
        model_calls.bind_scope(self.scope)
        execution_context.bind_cancellation(self.scope)
        self.scope.register(model_calls.cancel)
        self.scope.register(control.request_cancel)

    def resolve_termination(self, termination: Optional[TurnTermination]) -> TurnTermination:
        if termination is None:
            termination = TurnTermination(
                TerminationReason.CANCELLED if self.stop_event.is_set()
                else TerminationReason.COMPLETED)
        if self.scope.deadline_expired:
            termination = TurnTermination(TerminationReason.DEADLINE)
        elif self.stop_event.is_set():
            termination = TurnTermination(TerminationReason.CANCELLED)
        return termination

    def close(self) -> None:
        self.scope.close()


@dataclass(frozen=True)
class BatchContinuationResult:
    assistant: Dict[str, object]
    round_budget_exhausted: bool = False


class BatchContinuationPolicy:
    """Own batch-wide output and model counts without changing ordinary limits."""

    def __init__(self, *, stream_turn: Callable, bridge: Callable,
                 total_limit: int, round_limit: int, length_limit: int,
                 max_output_tokens: Callable):
        self._stream_turn = stream_turn
        self._bridge = bridge
        self._total_limit = total_limit
        self._round_limit = round_limit
        self._length_limit = length_limit
        self._max_output_tokens = max_output_tokens
        self._emitted = 0
        self._model_attempts = 0
        # Keep a partially consumed stream alive until its batch owner returns,
        # just as the original enclosing Runtime generator retained its local.
        self._turn = None

    @property
    def emitted(self) -> int:
        return self._emitted

    @property
    def model_attempts(self) -> int:
        return self._model_attempts

    @property
    def rounds_exhausted(self) -> bool:
        return self._model_attempts >= self._round_limit

    def charge(self, text: str) -> None:
        self._emitted += len(text)

    def evidence_note(self, messages, stop_event):
        """Charge an internal material-reading round to the same batch ceiling."""
        if self.rounds_exhausted or stop_event.is_set():
            return {}
        self._model_attempts += 1
        return (yield from self._stream_turn(messages, stop_event, tools=None, emit_content=False,
                                             mark_length=False, max_tokens=int(self._max_output_tokens())))

    def stream(self, messages, stop_event, on_reasoning, *, turn_budget, user_request):
        last_assistant: Dict[str, object] = {}
        for _round in range(self._length_limit + 1):
            if (turn_budget <= 0 or stop_event.is_set()
                    or self._emitted >= self._total_limit):
                break
            if self.rounds_exhausted:
                return BatchContinuationResult(last_assistant, True)
            self._model_attempts += 1
            self._turn = self._stream_turn(
                messages, stop_event, tools=None, on_reasoning=on_reasoning,
                output_char_limit=turn_budget,
                max_tokens=int(self._max_output_tokens()), mark_length=False)
            while True:
                try:
                    chunk = next(self._turn)
                except StopIteration as exc:
                    if isinstance(exc.value, dict):
                        last_assistant = exc.value
                    break
                self.charge(chunk)
                turn_budget -= len(chunk)
                yield chunk
                if self._emitted >= self._total_limit:
                    break
            if (last_assistant.get('finish_reason') != 'length'
                    or last_assistant.get('truncated')):
                break
            messages.append(self._bridge(last_assistant))
            messages.append({
                'role': 'user',
                'content': (
                    '用户原始请求：\n{}\n\n'
                    '从刚才中断处继续，完成尚未输出的剩余代码逻辑；'
                    '不要重复已输出的部分。'
                ).format(user_request),
            })
        return BatchContinuationResult(last_assistant)
