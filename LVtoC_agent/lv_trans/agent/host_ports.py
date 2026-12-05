"""Explicit host dependencies consumed by the runtime, never host objects."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable, Mapping, Optional, Protocol, Tuple

from lv_trans.agent.cancellation import CancellationScope
from lv_trans.agent.config import EffectiveRunConfig
from lv_trans.agent.ports import ToolExecutor
from lv_trans.contracts.model import FrozenModelProfile
from lv_trans.application.context import ExecutionContext


@dataclass(frozen=True)
class PolicyView:
    mode: str = 'auto'
    permission: str = 'ask'
    paths: Tuple[str, ...] = ()
    folders: Tuple[str, ...] = ()
    target: Optional[str] = None
    target_supported: bool = False
    paths_supported: bool = False
    folders_supported: bool = False
    manual_confirmation: bool = False


@dataclass(frozen=True)
class CoverageView:
    reports: Tuple[Mapping, ...] = ()
    pending: Tuple[str, ...] = ()
    inspected: Tuple[str, ...] = ()
    may_analyze: bool = False
    extractable: Optional[bool] = None
    supported: bool = False
    failed_capabilities: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AnalysisMaterial:
    path: str
    key: str
    source_identity: Tuple = ()
    pseudo: str = ''
    subvi_info: str = ''
    outline: Tuple[str, ...] = ()
    status: str = 'missing'


@dataclass(frozen=True)
class AuthorizedOutputRoot:
    path: str


class PolicyPort(Protocol):
    def snapshot(self) -> PolicyView:
        ...
    def authorize_intent(self, messages) -> None:
        ...
    def apply_accepted_policy(self, configuration: EffectiveRunConfig) -> None:
        ...


class ToolSchemaPort(Protocol):
    def schemas(self) -> Tuple[Mapping, ...]:
        ...


class CoveragePort(Protocol):
    def snapshot(self) -> CoverageView:
        ...


class HostRunControl(Protocol):
    def bind(self, stop: threading.Event, progress: Optional[Callable]) -> None:
        ...
    def request_cancel(self) -> None:
        ...
    def recovery_enabled(self) -> bool:
        ...
    def try_recover(self) -> bool:
        ...


class DialogPort(Protocol):
    def checkpoint(self) -> int:
        ...
    def notices_since(self, checkpoint: int) -> Tuple[Mapping, ...]:
        ...


class AnalysisMaterialPort(Protocol):
    def save_interface_report(self, paths, content: str) -> Optional[str]:
        ...
    def logic_view(self, job) -> Optional[Tuple[str, str]]:
        ...
    def read(self, path: str) -> AnalysisMaterial:
        ...
    def read_record(self, path: str) -> Mapping:
        ...
    def read_tree(self, path: str) -> Mapping:
        ...


class AnalysisStatePort(Protocol):
    def begin(self, paths) -> None:
        ...
    def accepts(self, path: str) -> bool:
        ...
    def restore(self, path: str) -> bool:
        ...
    def record(self, path: str, status: str) -> None:
        ...
    def mark_analyzed(self, path: str, total: Optional[int]) -> bool:
        ...


class OutputRootPort(Protocol):
    def resolve(self) -> AuthorizedOutputRoot:
        ...


class AnalysisRunnerPort(Protocol):
    def analyze_many(self, jobs, *, stop_event):
        ...
    def cancel(self) -> None:
        ...
    @property
    def completed(self) -> bool:
        ...


class AnalysisRunnerFactory(Protocol):
    def create(self, client, output_root: AuthorizedOutputRoot, *,
               on_progress: Callable, client_factory: Callable,
               provenance: Mapping) -> AnalysisRunnerPort: ...


class ModelCallPort(Protocol):
    def bind_context(self, preparer: Callable) -> None:
        ...
    def bind_scope(self, scope: CancellationScope) -> None:
        ...
    def stream_turn(self, *args, **kwargs):
        ...
    def cancel(self) -> None:
        ...


@dataclass(frozen=True)
class ChildRuntimeContext:
    profile: FrozenModelProfile
    configuration: EffectiveRunConfig
    scope: CancellationScope
    execution_context: Optional[ExecutionContext] = None


class ChildRuntimeFactory(Protocol):
    def create(self, context: ChildRuntimeContext):
        ...


@dataclass(frozen=True)
class AgentHostPorts:
    policy: PolicyPort
    schemas: ToolSchemaPort
    executor: ToolExecutor
    control: HostRunControl
    dialogs: DialogPort
    coverage: CoveragePort
    materials: AnalysisMaterialPort
    analysis_state: AnalysisStatePort
    output: OutputRootPort
    runners: AnalysisRunnerFactory
