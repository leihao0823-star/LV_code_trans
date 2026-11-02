"""Legacy runtime construction and explicit ProviderTransport composition."""
from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path

from lv_trans.agent.config import EffectiveRunConfig
from lv_trans.agent.host_ports import AgentHostPorts
from lv_trans.agent.runtime import RuntimeCore
from lv_trans.contracts.model import FrozenModelProfile, credential_identity
from lv_trans.llm.transport import CredentialBinding, ProviderTransport
from lv_trans.composition.agent_host import legacy_host_ports
from lv_trans.application.context import ExecutionContext
from lv_trans.application.ports import ExecutionContextConsumer
from lv_trans.contracts.conversion import TaskSnapshot
from lv_trans.agent.contracts import thaw
from lv_trans.agent.tools import ToolCatalog


class ProviderModelCalls:
    """Captured chat profile over the shared gateway and task accounts."""

    def __init__(self, settings, configuration):
        profile = configuration.model_profile
        lease = configuration.credential_lease
        binding = (CredentialBinding(lease, 'chat', profile.provider,
                   credential_identity(profile.provider, profile.base_url))
                   if lease is not None else None)
        self.transport = ProviderTransport(settings, credential_binding=binding,
                                           execution_profile=profile)
        self.configuration = configuration

    def bind_context(self, preparer):
        self.transport.context_preparer = preparer

    def bind_scope(self, scope):
        self.transport.scope = scope

    def stream_turn(self, *args, **kwargs):
        lease = self.configuration.credential_lease
        if lease is not None:
            profile = self.configuration.model_profile
            self.transport.settings.api_key = lease.reveal(
                domain='chat', provider=profile.provider,
                service_identity=credential_identity(profile.provider, profile.base_url))
        return self.transport._stream_turn(*args, **kwargs)

    def cancel(self):
        self.transport.cancel()


class LegacyChildRuntimeFactory:
    def __init__(self, owner, constructor):
        self.owner = owner
        self.constructor = constructor

    def create(self, context):
        settings = replace(self.owner.settings)
        for key, value in context.profile.to_dict().items():
            setattr(settings, key, value)
        child = self.constructor(settings, run_configuration=context.configuration,
                                 _parent_scope=context.scope)
        if context.execution_context is not None:
            child.bind_execution_context(context.execution_context)
        return child


class AgentRuntime(RuntimeCore, ExecutionContextConsumer):
    """Compatible settings constructor; all host imports stay in composition."""

    def __init__(self, settings, *, run_configuration=None, _parent_scope=None,
                 execution_context=None):
        self.settings = replace(settings)
        configuration = run_configuration or EffectiveRunConfig(
            chat_fields={k: v for k, v in asdict(settings).items() if k != 'api_key'},
            agent_mode=str(settings.agent_mode), api_key=settings.api_key)
        for key, value in configuration.chat_fields.items():
            if hasattr(self.settings, key) and key != 'api_key':
                setattr(self.settings, key, value)
        self.settings.api_key = configuration.api_key
        self.settings.agent_mode = configuration.agent_mode
        if configuration.credential_lease is not None:
            profile = configuration.model_profile
            self.settings.api_key = configuration.credential_lease.reveal(
                domain='chat', provider=profile.provider,
                service_identity=credential_identity(profile.provider, profile.base_url))
        calls = ProviderModelCalls(self.settings, configuration)
        self.transport = calls.transport
        self._legacy_registry = None
        self._accepted_execution_context = execution_context is not None
        execution_context = execution_context if execution_context is not None else ExecutionContext()
        calls.transport.gateway.bind_execution_context(execution_context)
        from ..configuration import ConfigurationService
        super().__init__(ConfigurationService.capture_chat(
                             self.settings, provenance=settings, accepted=configuration),
                         run_configuration=configuration, model_calls=calls,
                         child_factory=LegacyChildRuntimeFactory(self, type(self)),
                         scope=_parent_scope,
                         execution_context=execution_context,
                         explicit_configuration=run_configuration is not None)
        self._capture_task_snapshot(execution_context)

    def bind_execution_context(self, context):
        if self._active_run:
            raise RuntimeError('Cannot replace an active execution context')
        if self._accepted_execution_context and self.execution_context is not context:
            raise RuntimeError('Runtime already bound to another task')
        self.execution_context = context
        self._accepted_execution_context = True
        self.transport.gateway.bind_execution_context(context)
        context.bind_cancellation(self.scope)
        self._capture_task_snapshot(context)

    def _capture_task_snapshot(self, context):
        if context.snapshot is None:
            configuration = self._phase_root_configuration
            try:
                config = tuple((name, json.dumps(value, sort_keys=True, allow_nan=False)) for name, value in (
                    ('chat', thaw(configuration.chat_fields)), ('agent', thaw(configuration.agent_fields)),
                    ('agent_mode', configuration.agent_mode), ('vi_permission_mode', configuration.vi_permission_mode),
                    ('phase', configuration.phase), ('chat_revision', configuration.chat_revision),
                    ('agent_revision', configuration.agent_revision), ('effective_config_digest', configuration.digest)))
                context.snapshot = TaskSnapshot(context.ledger.request_id, context.ledger.request_id,
                    context.ledger.generation, config, tuple((skill.id, skill.digest) for skill in configuration.skills),
                    tuple(configuration.approved_paths), tuple(configuration.approved_folders),
                    tuple(sorted(self.compiled_prompt.allowed_tools if self.compiled_prompt.allowed_tools is not None
                                 else (item['function']['name'] for item in ToolCatalog.schemas()))),
                    configuration.policy_revision, configuration.model_profile or self.profile,
                    context.ledger.budget_identity)
                context.snapshot_status = 'captured'
            except (ValueError, TypeError):
                context.snapshot_status = 'unsupported_internal_projection'

    def _ports(self, registry):
        if isinstance(registry, AgentHostPorts):
            return registry
        if self._legacy_registry is not registry:
            if self._bound_host is not None:
                raise RuntimeError('Runtime already bound to another registry')
            self.host = legacy_host_ports(registry)
            self.host.control.bind_execution_context(self.execution_context)
            self._legacy_registry = registry
        return self.host

    def agent_stream(self, messages, stop_event, tool_registry, *args, **kwargs):
        service = getattr(tool_registry, '_publication_service', None)
        if service is not None:
            from ..delivery.publication import PublicationService, PublicationError
            from ..workbench.production import WorkbenchToolRegistry
            from ..workbench.execution import ToolExecutionContext
            execution = getattr(tool_registry, '_wb_execution', None)
            if (type(service) is not PublicationService or type(tool_registry) is not WorkbenchToolRegistry
                    or type(execution) is not ToolExecutionContext
                    or execution.publication_service is not service
                    or execution.execution_context is not service.context
                    or not service.uses_context(self.execution_context)):
                raise PublicationError('publication_chat_requires_workbench_projection')
        if not self._accepted_execution_context and not self._active_run:
            self.execution_context = ExecutionContext(owner_resources=self.execution_context.owner_resources)
            self.transport.gateway.bind_execution_context(self.execution_context)
            self._capture_task_snapshot(self.execution_context)
        ports = self._ports(tool_registry)
        return (yield from super().agent_stream(
            messages, stop_event, ports, *args, **kwargs))

    def _release_run_binding(self):
        # Only the owning generator invokes this after its actual completion.
        if self._phase_root_configuration.model_profile is None:
            self._bound_host = None
            self._legacy_registry = None
            self.host = None

    def _new_child_client(self, settings):
        profile = (settings if isinstance(settings, FrozenModelProfile) else
                   FrozenModelProfile.from_legacy_settings(settings))
        return super()._new_child_client(profile)

    def _subvi_analysis_materials(self, registry, vi_path):
        return super()._subvi_analysis_materials(self._ports(registry), vi_path)

    def _collect_subvi_analysis_jobs(self, registry, *args, **kwargs):
        # Direct legacy callers may supply their own already-authorized executor.
        # Capture its explicit result fields through this host adapter as well.
        ports = self._ports(registry)
        if not isinstance(registry, AgentHostPorts) and (len(args) >= 4 or 'execute_turn_tool' in kwargs):
            execute = args[3] if len(args) >= 4 else kwargs['execute_turn_tool']
            def observed_execute(name, arguments):
                result = execute(name, arguments)
                ports.materials.capture_result(result)
                return result
            if len(args) >= 4:
                args = args[:3] + (observed_execute,) + args[4:]
            else:
                kwargs['execute_turn_tool'] = observed_execute
        return super()._collect_subvi_analysis_jobs(self._ports(registry), *args, **kwargs)

    def _run_subvi_analysis_phase(self, registry, *args, **kwargs):
        return super()._run_subvi_analysis_phase(self._ports(registry), *args, **kwargs)

    def _fan_in_subvi_analysis(self, registry, *args, **kwargs):
        return super()._fan_in_subvi_analysis(self._ports(registry), *args, **kwargs)

    def _read_record_payload(self, record_path):
        if self.host is not None:
            return super()._read_record_payload(record_path)
        # Old direct helper calls have an explicit caller-supplied record path.
        try:
            payload = json.loads(Path(record_path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def __getattr__(self, name):
        transport = self.__dict__.get('transport')
        if transport is not None and hasattr(transport, name):
            return getattr(transport, name)
        raise AttributeError(name)

def _with_ports(name, registry, *args):
    from lv_trans.agent import runtime
    return getattr(runtime, '_core_' + name)(legacy_host_ports(registry), *args)


def compose_agent(accepted_snapshot, host_factory, gateway_factory, owner_resources, *,
                  settings, runtime_factory=AgentRuntime, execution_context=None):
    """Build an unbound runtime; an optional factory only adapts an existing host."""
    context = (execution_context if execution_context is not None else
               ExecutionContext(owner_resources=owner_resources))
    runtime = runtime_factory(settings, run_configuration=accepted_snapshot)
    if isinstance(runtime, ExecutionContextConsumer):
        runtime.bind_execution_context(context)
        runtime._accepted_execution_context = execution_context is not None
    if gateway_factory is not None:
        gateway = gateway_factory()
        gateway.bind_execution_context(context)
        runtime.transport.gateway = gateway
    if host_factory is not None:
        runtime._ports(host_factory())
    return runtime


def pending_pseudocode_coverage(registry):
    return _with_ports('pending_pseudocode_coverage', registry)


def agent_may_self_read(registry):
    return _with_ports('agent_may_self_read', registry)


def agent_may_analyze_discovered_subvis(registry):
    return _with_ports('agent_may_analyze_discovered_subvis', registry)


def pending_subvi_reads(registry, messages=()):
    return _with_ports('pending_subvi_reads', registry, messages)


def _logic_tree_child_nodes(path):
    from lv_trans.agent.subtasks import _logic_tree_child_nodes as decode
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return decode(data)


def _logic_tree_root_node(path):
    from lv_trans.agent.subtasks import _logic_tree_root_node as decode
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return decode(data)
