"""The single legacy registry adapter; authority remains in the host."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from pathlib import Path

from lv_trans.agent.contracts import freeze, thaw
from lv_trans.agent.host_ports import (
    AgentHostPorts, AnalysisMaterial, AuthorizedOutputRoot, CoverageView, PolicyView,
)
from lv_trans.agent.policy import AgentMode, DesktopActionPolicy
from lv_trans.agent.ports import bind_tool_executor
from lv_trans.agent.tools import ToolCatalog
from lv_trans.agent.subtasks import SubtaskCoordinator
from lv_trans.application.subvi_analysis import SubVIAnalysisRunner
from lv_trans.application.ports import ResourceOwnerProvider, ExecutionContextConsumer
from lv_trans.composition.conversion import tracked_owner_call


class LegacyAnalysisRunner:
    """Cancellation requests and actual synchronous completion are separate."""

    def __init__(self, runner):
        self.runner = runner
        self._completed = threading.Event()
        self._children = []
        self.execution_context = None

    @property
    def completed(self):
        return self._completed.is_set()

    def analyze_many(self, jobs, *, stop_event):
        lease = None
        if self.execution_context is not None:
            context = self.execution_context
            lease = context.owner_resources.acquire(self, lambda: self.completed, context.scope)
        try:
            return self.runner.analyze_many(jobs, stop_event=stop_event)
        finally:
            # Runner's executor context has returned: workers have actually exited.
            try:
                for child in self._children:
                    child.close_scope()
            finally:
                self._completed.set()
                if lease is not None:
                    lease.request_close()
                    self.execution_context.owner_resources.reap()

    def cancel(self):
        self.runner.cancel()


class LegacyAgentHostAdapter:
    """Optional legacy capabilities are resolved here, never in the core."""

    def __init__(self, registry):
        self.registry = registry
        self._stop = None
        self._record_paths = {}
        self._material_identities = {}
        self._rejected_materials = set()
        self._output = AuthorizedOutputRoot(str(getattr(registry, 'output_root', 'output/desktop_agent')))
        self.executor = None
        self._execution = getattr(registry, '_wb_execution', None)
        self._binding_configuration = None
        self.execution_context = None
        context = getattr(self._execution, 'context', None)
        self._binding_identity = tuple(getattr(context, name, None) for name in
                                       ('conversation_id', 'request_id', 'generation'))

    def _check_binding(self):
        execution = getattr(self.registry, '_wb_execution', None)
        if execution is not self._execution:
            raise RuntimeError('Host execution generation changed')
        context = getattr(execution, 'context', None)
        identity = tuple(getattr(context, name, None) for name in
                         ('conversation_id', 'request_id', 'generation'))
        if identity != self._binding_identity:
            raise RuntimeError('Host execution identity changed')
        if (execution is not None and self._binding_configuration is not None
                and execution.run_configuration is not self._binding_configuration):
            raise RuntimeError('Host accepted configuration changed')

    def _check_active(self):
        self._check_binding()
        if self._stop is not None and self._stop.is_set():
            raise InterruptedError('Run cancelled')

    def accept_configuration(self, configuration):
        self._check_binding()
        if self._execution is not None and self._execution.run_configuration is not configuration:
            raise RuntimeError('Host accepted configuration does not match runtime')
        if self._binding_configuration is not None and self._binding_configuration is not configuration:
            raise RuntimeError('Host already bound to another accepted configuration')
        self._binding_configuration = configuration

    def bind_executor(self):
        self._check_binding()
        if self.executor is None:
            self.executor = bind_tool_executor(self.registry)

    def policy_snapshot(self):
        self._check_binding()
        r = self.registry
        mode = getattr(r, 'agent_mode', AgentMode.AUTO)
        paths = getattr(r, 'authorized_vi_paths', None)
        folders = getattr(r, 'authorized_vi_folders', None)
        target = getattr(r, 'effective_conversion_target', None)
        policy = getattr(r, 'action_policy', None)
        return PolicyView(
            mode.value if isinstance(mode, AgentMode) else mode,
            str(getattr(r, 'permission_mode', 'ask')),
            tuple(paths()) if callable(paths) else (),
            tuple(folders()) if callable(folders) else (),
            target() if callable(target) else None,
            callable(target), callable(paths), callable(folders),
            policy is not None and policy.mode == AgentMode.MANUAL,
        )

    def authorize_intent(self, messages):
        self._check_binding()
        self.registry.authorize_from_messages(copy.deepcopy(messages))

    def apply_accepted_policy(self, configuration):
        self.accept_configuration(configuration)
        r = self.registry
        if hasattr(r, 'action_policy'):
            r.action_policy = DesktopActionPolicy(configuration.agent_mode)
        approvals = getattr(r, 'set_user_approved_paths', None)
        if callable(approvals):
            approvals(configuration.approved_paths, configuration.approved_folders)
        permission = getattr(r, 'set_permission_mode', None)
        if callable(permission):
            permission(configuration.vi_permission_mode)

    def schemas(self):
        reader = getattr(self.registry, 'available_schemas', None)
        result = reader() if callable(reader) else self.registry.schemas()
        return tuple(freeze(item) for item in result)

    def execute(self, name, arguments):
        self._check_binding()
        self.bind_executor()
        if self._stop is not None and self._stop.is_set():
            raise InterruptedError('Run cancelled')
        context = self.execution_context
        if (context is not None and isinstance(self.registry, ResourceOwnerProvider)
                and ToolCatalog.uses_com(name) is True and self.registry.requires_resource(name)):
            result = tracked_owner_call(context, self.registry.resource_owner(),
                                        lambda: self.executor.execute(name, arguments))
        else:
            result = self.executor.execute(name, arguments)
        self._check_active()
        self.capture_result(result)
        return result

    def bind_execution_context(self, context):
        if self.execution_context is not None and self.execution_context is not context:
            raise RuntimeError('Host adapter already bound to another task')
        self.execution_context = context
        if isinstance(self.registry, ExecutionContextConsumer):
            self.registry.bind_execution_context(context)

    def capture_result(self, result):
        self._check_active()
        # Only explicit result fields of an authorized execution can supply records.
        if isinstance(result, dict):
            for item in [result] + [v for v in result.get('results', []) if isinstance(v, dict)]:
                tree = item.get('logic_tree')
                if (item.get('representation') == 'saved-graph-ir-json'
                        and isinstance(tree, dict) and tree.get('logic_tree_file')):
                    self._capture_record(str(tree['logic_tree_file']), fresh_authorized=True)
                for field in ('record_file', 'report_file', 'logic_tree_file'):
                    if item.get(field):
                        self._capture_record(str(item[field]), fresh_authorized=True)
            report_path = result.get('report_file')
            if report_path:
                saved = thaw(self.read_record(str(report_path)))
                for item in saved.get('results', []):
                    if isinstance(item, dict) and item.get('record_file'):
                        self._capture_record(str(item['record_file']), fresh_authorized=True)
    def bind(self, stop, progress):
        self._check_binding()
        self.bind_executor()
        self._stop = stop
        setter = getattr(self.registry, 'set_stop_event', None)
        if callable(setter):
            setter(stop)
        setter = getattr(self.registry, 'set_progress_callback', None)
        if callable(setter):
            setter(progress)

    def request_cancel(self):
        self._check_binding()
        method = getattr(self.registry, 'cancel_current', None)
        if callable(method):
            method()

    def recovery_enabled(self):
        # Observation does not enable recovery or construct a new owner.
        return bool(getattr(self.registry, 'allow_process_restart', False))

    def try_recover(self):
        self._check_binding()
        method = getattr(self.registry, 'attempt_session_recovery', None)
        return bool(method()) if callable(method) else False

    def checkpoint(self):
        method = getattr(self.registry, 'dialog_checkpoint', None)
        try:
            return int(method()) if callable(method) else 0
        except Exception:
            return 0

    def notices_since(self, checkpoint):
        method = getattr(self.registry, 'dialog_notices_since', None)
        try:
            return tuple(freeze(item) for item in method(checkpoint)) if callable(method) else ()
        except Exception:
            return ()

    def coverage_snapshot(self):
        self._check_binding()
        r = self.registry
        failed = []
        def read(name, default):
            method = getattr(r, name, None)
            try:
                return method() if callable(method) else default
            except Exception:
                failed.append(name)
                return default
        reports = read('pseudocode_coverage', [])
        return CoverageView(
            tuple(freeze(item) for item in reports if isinstance(item, dict)),
            tuple(str(item) for item in read('pending_subvi_paths', [])),
            tuple(str(item) for item in read('inspected_vi_paths', [])),
            bool(read('may_analyze_discovered_subvis', False)),
            read('has_extractable_targets', None),
            callable(getattr(r, 'pseudocode_coverage', None)),
            tuple(failed),
        )

    def _read_json(self, path):
        try:
            payload = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _capture_record(self, path, *, fresh_authorized=False):
        key = os.path.normcase(os.path.abspath(path))
        if key in self._record_paths and not fresh_authorized:
            return
        try:
            data = Path(path).read_bytes()
        except OSError:
            return
        self._record_paths[key] = hashlib.sha256(data).hexdigest()

    def read_record(self, path):
        self._check_binding()
        expected = self._record_paths.get(os.path.normcase(os.path.abspath(path)))
        if expected is None:
            return freeze({})
        try:
            data = Path(path).read_bytes()
            if hashlib.sha256(data).hexdigest() != expected:
                return freeze({})
            payload = json.loads(data.decode('utf-8'))
        except (OSError, ValueError):
            return freeze({})
        return freeze(payload if isinstance(payload, dict) else {})

    def read_tree(self, path):
        path = self._analysis_history_path(path)
        result = self.read_record(path)
        if os.path.normcase(os.path.abspath(path)) in self._record_paths:
            return result
        trees = getattr(self.registry, '_logic_tree_file_by_path', None)
        if isinstance(trees, dict) and path in trees.values():
            self._capture_record(path)
            return self.read_record(path)
        # Third-party legacy hosts may lack restore/cache metadata. Their explicit
        # configured output root remains their compatibility material boundary.
        if not callable(getattr(self.registry, 'restore_logic_tree', None)):
            try:
                Path(path).resolve().relative_to(Path(self._output.path).resolve())
            except (OSError, ValueError):
                return freeze({})
            self._capture_record(path)
            return self.read_record(path)
        return freeze({})

    def restore(self, path):
        self._check_active()
        path = self._analysis_history_path(path)
        method = getattr(self.registry, 'restore_logic_tree', None)
        result = bool(method(path)) if callable(method) else False
        self._check_active()
        if result:
            self._record_paths.pop(os.path.normcase(os.path.abspath(path)), None)
            self._capture_record(path)
        return result

    def _analysis_history_path(self, path):
        resolver = getattr(self.registry, '_analysis_history_path', None)
        return str(resolver(Path(path))) if callable(resolver) else path

    def _current_identity(self, path):
        reader = getattr(self.registry, '_inspection_cache_key', None)
        try:
            if callable(reader):
                return tuple(reader(Path(path)))
            stat = Path(path).stat()
            return (os.path.normcase(os.path.abspath(path)), stat.st_mtime_ns, stat.st_size)
        except (OSError, TypeError, ValueError):
            return None

    def read(self, path):
        key = os.path.normcase(os.path.normpath(path))
        if not self._authorized_vi(path):
            self._rejected_materials.add(key)
            return AnalysisMaterial(path, key, status='rejected')
        self._rejected_materials.discard(key)
        identity = self._current_identity(path)
        self._material_identities.setdefault(key, identity)
        r = self.registry
        tree_pseudo = getattr(r, '_logic_tree_pseudo_by_path', None)
        pseudo = str(tree_pseudo.get(key) or '') if isinstance(tree_pseudo, dict) else ''
        info = ''; outline = []
        if identity:
            cache = getattr(r, '_subvi_info_cache', None)
            info = str(cache.get(identity) or '') if isinstance(cache, dict) else ''
            cache = getattr(r, '_inspect_cache', None)
            payload = cache.get(identity) if isinstance(cache, dict) else None
            if isinstance(payload, dict):
                outline = SubtaskCoordinator._normalized_pseudo_outline(payload.get('pseudo_outline'))
            # A tree pseudo without a matching current inspection is stale material.
            if isinstance(cache, dict) and payload is None:
                pseudo = ''
        if identity is None:
            pseudo = ''
        reader = getattr(r, '_full_pseudo_for', None)
        if not pseudo and callable(reader):
            try:
                pseudo = str(reader(Path(path)) or '')
            except Exception:
                pseudo = ''
        records = getattr(r, '_logic_tree_record_by_path', None)
        record_path = str(records.get(key) or '') if isinstance(records, dict) else ''
        cache = getattr(r, '_inspect_cache', None)
        current = not isinstance(cache, dict) or identity in cache
        if record_path and identity is not None and current:
            self._capture_record(record_path)
            record = thaw(self.read_record(record_path))
            if record.get('vi_path') and os.path.normcase(os.path.normpath(str(record['vi_path']))) != key:
                record = {}
            if not pseudo.strip():
                pseudo = str(record.get('pseudo_code') or '')
            if not info:
                info = str(record.get('subvi_info') or '')
            if not outline:
                outline = SubtaskCoordinator._normalized_pseudo_outline(record.get('pseudo_outline'))
        after = self._current_identity(path)
        if after != identity:
            return AnalysisMaterial(path, key, status='stale')
        return AnalysisMaterial(path, key, identity or (), pseudo, info, tuple(outline),
                                'available' if pseudo.strip() else 'missing')

    def _may_merge(self, path):
        self._check_binding()
        if self._stop is not None and self._stop.is_set():
            return False
        key = os.path.normcase(os.path.normpath(path))
        if key in self._rejected_materials or not self._authorized_vi(path):
            return False
        return key not in self._material_identities or self._material_identities[key] == self._current_identity(path)

    def _authorized_vi(self, path):
        self._check_binding()
        captured = self._binding_configuration
        if self._execution is None and (captured is None or captured.model_profile is None):
            return True  # Explicit old observation calls, no accepted authority claim.
        validator = getattr(self.registry, '_validated_vi_path', None)
        if callable(validator):
            try:
                validated = validator(path)
                return os.path.normcase(os.path.abspath(str(validated))) == os.path.normcase(os.path.abspath(path))
            except (OSError, ValueError, PermissionError):
                return False
        policy = self.policy_snapshot()
        key = os.path.normcase(os.path.abspath(path))
        if key in {os.path.normcase(os.path.abspath(p)) for p in policy.paths}:
            return True
        for folder in policy.folders:
            try:
                Path(path).resolve().relative_to(Path(folder).resolve())
                return True
            except (OSError, ValueError):
                continue
        return False

    def begin(self, paths):
        self._check_active()
        for path in paths:
            key = os.path.normcase(os.path.normpath(path))
            if key not in self._material_identities:
                self._material_identities[key] = self._current_identity(path)

    def accepts(self, path):
        return self._may_merge(path)

    def logic_view(self, job):
        reader = getattr(self.registry, 'analysis_logic_view', None)
        if callable(reader) and self._may_merge(job.vi_path):
            return reader(job.vi_path, job.pseudo_code, job.parse_degraded)
        return None

    def save_interface_report(self, paths, content):
        writer = getattr(self.registry, 'save_interface_report', None)
        if not callable(writer):
            return None
        if not all(self._may_merge(path) for path in paths):
            raise PermissionError("接口材料的来源或授权已变更")
        return writer(content)

    def record(self, path, status):
        if not self._may_merge(path):
            return
        method = getattr(self.registry, 'record_analysis_status', None)
        if callable(method):
            method(Path(path), status)

    def mark_analyzed(self, path, total):
        if not self._may_merge(path):
            return False
        method = getattr(self.registry, 'mark_subvi_analyzed', None)
        if callable(method):
            from lv_trans.desktop_tools import DesktopToolRegistry
            if isinstance(self.registry, DesktopToolRegistry):
                key = os.path.normcase(os.path.normpath(path))
                revision = self._material_identities.get(key)
                if revision is None:
                    return False
                method(Path(path), total, revision=revision)
            else:
                method(Path(path), total)
        return self._may_merge(path)

    def resolve(self):
        self._check_active()
        resolver = getattr(self.registry, 'runtime_output_root', None)
        if callable(resolver):
            self._output = AuthorizedOutputRoot(str(resolver()))
        return self._output

    def create(self, client, output_root, *, on_progress, client_factory, provenance):
        self._check_active()
        wrapper = LegacyAnalysisRunner(None)
        wrapper.execution_context = client.execution_context if client is not None else self.execution_context
        def child_factory():
            self._check_active()
            child = client_factory()
            wrapper._children.append(child)
            return child
        wrapper.runner = SubVIAnalysisRunner(
            client, output_root.path, on_progress=on_progress,
            client_factory=child_factory, provenance=thaw(provenance))
        return wrapper


class _PolicyViewPort:
    def __init__(self, adapter):
        self.adapter = adapter
    def snapshot(self):
        return self.adapter.policy_snapshot()
    def authorize_intent(self, messages):
        return self.adapter.authorize_intent(messages)
    def apply_accepted_policy(self, config):
        return self.adapter.apply_accepted_policy(config)


class _CoverageViewPort:
    def __init__(self, adapter):
        self.adapter = adapter
    def snapshot(self):
        return self.adapter.coverage_snapshot()


def legacy_host_ports(registry):
    adapter = LegacyAgentHostAdapter(registry)
    return AgentHostPorts(_PolicyViewPort(adapter), adapter, adapter, adapter,
                          adapter, _CoverageViewPort(adapter), adapter, adapter,
                          adapter, adapter)
