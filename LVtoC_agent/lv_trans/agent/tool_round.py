"""Turn-local tool decisions; authorization and physical owners stay in ports."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Tuple

from lv_trans.agent.contracts import thaw
from lv_trans.agent.host_ports import CoveragePort, DialogPort, HostRunControl
from lv_trans.agent.ports import ToolExecutor
from lv_trans.agent.tool_results import decode_tool_result


@dataclass(frozen=True)
class TurnToolState:
    circuit_reason: str = ''
    recovery_attempts: int = 0
    terminal_failure_seen: bool = False
    model_phase: bool = False
    model_rounds: int = 0
    model_calls: int = 0


@dataclass(frozen=True)
class ToolRoundDecision:
    result: Dict[str, Any]
    budget_reached: bool


class ToolRoundExecutor:
    """Own one turn's circuit and model-call reuse, borrowing execution ports.

    Direct pretools and SubVI callbacks use execute without changing the model
    phase cache or counters. The dispatcher retains the shared task budget,
    cancellation, authorization and resource admission for every real call.
    """

    def __init__(self, *, executor: ToolExecutor, dialogs: DialogPort,
                 control: HostRunControl, coverage: CoveragePort,
                 pending_coverage: Callable[[], bool],
                 detect_instability: Callable[[Dict[str, Any]], str],
                 circuit_result: Callable[[str, Dict[str, Any], str], Dict[str, Any]],
                 notify: Callable[[str, str, Dict[str, Any]], None],
                 logger: Callable[..., None], max_recoveries: int):
        self._executor = executor
        self._dialogs = dialogs
        self._control = control
        self._coverage = coverage
        self._pending_coverage = pending_coverage
        self._detect_instability = detect_instability
        self._circuit_result = circuit_result
        self._notify = notify
        self._logger = logger
        self._max_recoveries = max_recoveries
        self._dialog_checkpoint = dialogs.checkpoint()
        self._state = TurnToolState()
        self.last_result = None
        self._request_results: Dict[Tuple[str, str], Dict[str, Any]] = {}

    @property
    def state(self) -> TurnToolState:
        return self._state

    def terminal_targets_exhausted(self) -> bool:
        remaining = self._coverage.snapshot().extractable
        return bool(self._state.terminal_failure_seen and remaining is not None
                    and not remaining and not self._pending_coverage())

    def execute(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self.last_result = None
        if not self._state.circuit_reason:
            notices = [thaw(item) for item in
                       self._dialogs.notices_since(self._dialog_checkpoint)]
            reason = self._detect_instability({'labview_dialog_notices': notices})
            self._state = replace(self._state, circuit_reason=reason)
        if self._state.circuit_reason:
            self._logger('LabVIEW tool circuit opened: {}'.format(
                self._state.circuit_reason), level='WARNING')
            if self._state.recovery_attempts < self._max_recoveries:
                self._state = replace(self._state,
                                      recovery_attempts=self._state.recovery_attempts + 1)
                recovered = False
                try:
                    recovered = self._control.try_recover()
                except Exception as exc:
                    self._logger('circuit recovery call failed: {}: {}'.format(
                        type(exc).__name__, exc), level='WARNING')
                if recovered:
                    self._logger('LabVIEW tool circuit recovered after restart; resuming')
                    self._state = replace(self._state, circuit_reason='')
                else:
                    self._state = replace(self._state,
                                          circuit_reason=self._state.circuit_reason or '会话恢复失败')
            if self._state.circuit_reason:
                self._logger('tool skip {} {} -> {}'.format(
                    name, arguments.get('vi_path') or arguments.get('folder_path')
                    or arguments.get('vi_paths') or '', self._state.circuit_reason),
                    level='WARNING')
                result = self._circuit_result(name, arguments, self._state.circuit_reason)
                self.last_result = decode_tool_result(name, result, origin='circuit_blocked')
                return result
        result = self._executor.execute(name, arguments)
        view = decode_tool_result(name, result)
        self.last_result = view
        self._state = replace(self._state, terminal_failure_seen=(
            self._state.terminal_failure_seen or view.terminal_failure))
        detected = self._detect_instability(view.raw)
        if detected:
            self._state = replace(self._state, circuit_reason=detected)
            self._logger('LabVIEW tool circuit opened after {}: {}'.format(name, detected),
                         level='WARNING')
        return result

    def begin_model_phase(self) -> None:
        if self._state.model_phase:
            raise RuntimeError('Model tool phase already started')
        self._request_results.clear()
        self._state = replace(self._state, model_phase=True, model_rounds=0, model_calls=0)

    def begin_model_round(self) -> None:
        if not self._state.model_phase:
            raise RuntimeError('Model tool phase not started')
        self._state = replace(self._state, model_rounds=self._state.model_rounds + 1)

    def execute_model_call(self, name: str, arguments: Dict[str, Any], *,
                           exposed_tools: Callable[[], set],
                           call_limit: int) -> ToolRoundDecision:
        if not self._state.model_phase:
            raise RuntimeError('Model tool phase not started')
        key = (name, json.dumps(arguments, ensure_ascii=False, sort_keys=True))
        cached = self._request_results.get(key)
        budget_reached = False
        origin = 'returned'
        if cached is not None:
            origin = 'reused'
            result = dict(cached)
            result['reused_in_current_turn'] = True
        elif self._state.model_calls >= call_limit:
            origin = 'budget_skipped'
            budget_reached = True
            result = {'tool': name, 'ok': True, 'skipped_due_to_budget': True,
                      'vi_path': str(arguments.get('vi_path', '')),
                      'note': '内部读取预算已达到上限，请基于已有结果完成总结'}
            vi_paths = arguments.get('vi_paths')
            if isinstance(vi_paths, list):
                result['vi_paths'] = list(vi_paths)
        elif name not in exposed_tools():
            origin = 'phase_rejected'
            result = {'tool': name, 'ok': False, 'error': 'Tool not exposed in this phase'}
        else:
            self._notify('start', name, arguments)
            result = self.execute(name, arguments)
            origin = self.last_result.disposition
            self._state = replace(self._state, model_calls=self._state.model_calls + 1)
            self._request_results[key] = dict(result)
            self._notify('done', name, result)
        self.last_result = decode_tool_result(name, result, origin=origin)
        return ToolRoundDecision(result, budget_reached or bool(self._state.circuit_reason))
