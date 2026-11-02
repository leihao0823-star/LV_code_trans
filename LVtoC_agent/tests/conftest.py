"""Offline COM sentinels and owning-STA fixtures for the formal test suite."""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest


@pytest.fixture
def scenario_execution_context():
    """Give multi-tool scenarios explicit finite quotas without changing defaults."""
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import default_finite_budget_profile

    def create(tool_calls, *, owner_resources=None):
        default = default_finite_budget_profile()
        identity = "test-scenario-{}-tools".format(tool_calls)
        profile = replace(default, identity=identity, accounts=replace(
            default.accounts, identity=identity, tool_call=tool_calls,
        ))
        return ExecutionContext(
            TaskLedger(identity, finite_profile=profile), owner_resources=owner_resources,
        )

    return create


@pytest.fixture(autouse=True)
def no_real_labview_com(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline tests must explicitly fake COM; real activation/attachment is forbidden")
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(
        COINIT_APARTMENTTHREADED=2, IID_IDispatch="fake-dispatch-iid",
        CoInitialize=forbidden, CoInitializeEx=forbidden, CoUninitialize=forbidden,
        CLSIDFromProgID=forbidden, GetActiveObject=forbidden, CoCreateInstance=forbidden,
        PumpWaitingMessages=lambda: None,
    ))


@pytest.fixture
def fake_sta_binding(monkeypatch):
    """Fake the binding adapter, not the queue/deadlines/STA lifecycle."""
    from lv_trans.bridge import client, com_binding
    events, clients, applications = [], [], []
    pythoncom = sys.modules["pythoncom"]
    monkeypatch.setattr(pythoncom, "CoInitializeEx", lambda flag: events.append(("init", threading.get_ident())))
    monkeypatch.setattr(pythoncom, "CoUninitialize", lambda: events.append(("uninit", threading.get_ident())))
    original_init = client.ViAdvisorClient.__init__

    def initialize(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        clients.append(self)
    monkeypatch.setattr(client.ViAdvisorClient, "__init__", initialize)
    observation = com_binding.ProcessObservation(41, 123, "fake/LabVIEW.exe")
    monkeypatch.setattr(com_binding, "verify_observation", lambda row, checkpoint: checkpoint())
    monkeypatch.setattr(client, "_win32com_client", lambda: SimpleNamespace(
        dynamic=SimpleNamespace(Dispatch=lambda value: value)))

    def install(application=None, *, binder=None):
        if application is not None:
            applications.append(application)
        def bind(**kwargs):
            kwargs["checkpoint"]()
            events.append(("attach", threading.get_ident()))
            if binder is not None:
                value = binder()
            else:
                value = applications[-1]
            kwargs["checkpoint"]()
            return com_binding.BoundApplication(value, observation, {"binding_mode": com_binding.BINDING_MODE})
        monkeypatch.setattr(com_binding, "attach_existing_application", bind)
        return events

    yield install
    for advisor in clients:
        advisor.close()
        assert advisor._sta_session.close(1), "fake blocked calls must be released by their test"


# Verification targets are metadata, never permission to perform external IO.
from pathlib import Path
from typing import Dict, List, Sequence, Tuple


PRIMARY_LAYERS = ("unit", "contract", "integration")
REAL_CAPABILITIES = ("labview", "qualified_runner", "model_service", "native_gui")
LEGACY_LAYER_MODULES = {'unit': ('test_build_array.py', 'test_call_graph.py', 'test_compat_normalizer.py', 'test_ir_serialize.py', 'test_parser_operations.py', 'test_python_gen_structures.py'), 'contract': ('test_agent_contracts.py', 'test_artifacts.py', 'test_behavior_probe.py', 'test_cli.py', 'test_code_agents.py', 'test_delivery_contracts.py', 'test_delivery_gate.py', 'test_extraction_providers.py', 'test_freshness.py', 'test_lvgraph_compare.py', 'test_lvgraph_validation.py', 'test_terminal_merge.py', 'test_vi_readiness.py', 'test_w3_plan_contracts.py', 'test_workbench_auth.py', 'test_workbench_events.py', 'test_workbench_windows_picker.py'), 'integration': ('test_agent_coordinator.py', 'test_agent_runtime_context.py', 'test_agent_runtime_transport.py', 'test_ai_service.py', 'test_architecture_benchmark.py', 'test_batch_resume.py', 'test_c_gen_structures.py', 'test_c_typed_runtime.py', 'test_code_quality_gate.py', 'test_codegen_readability.py', 'test_com_binding.py', 'test_com_broker.py', 'test_core_contracts.py', 'test_desktop_agent.py', 'test_desktop_client.py', 'test_desktop_tools.py', 'test_extraction_freshness.py', 'test_ir_dataflow.py', 'test_llm_module.py', 'test_lvgraph_manifest.py', 'test_ni_examples_validation.py', 'test_production_structure_lowering.py', 'test_project_docs.py', 'test_recursive_parse_coordinator.py', 'test_reentrancy_audit.py', 'test_registry_schema.py', 'test_subvi_analysis_runner.py', 'test_sync_workbench_assets.py', 'test_topology_pipeline.py', 'test_transpiler.py', 'test_typed_c_codegen.py', 'test_workbench_agent_controls.py', 'test_workbench_api_app.py', 'test_workbench_approvals.py', 'test_workbench_artifacts.py', 'test_workbench_browser.py', 'test_workbench_conversations.py', 'test_workbench_execution.py', 'test_workbench_launcher.py', 'test_workbench_message_quotes.py', 'test_workbench_migration.py', 'test_workbench_runs.py', 'test_workbench_security.py', 'test_workbench_settings.py', 'test_workbench_sse.py', 'test_workbench_store.py')}
LEGACY_LAYERS = {
    name: layer for layer, names in LEGACY_LAYER_MODULES.items() for name in names
}
KNOWN_REAL_REQUIREMENTS = {
    ("test_reentrancy_audit.py", name): ("native_gui",)
    for name in (
        "test_gui_start_without_target_warns_and_stays_idle",
        "test_gui_target_and_output_validation",
        "test_gui_close_guard_while_running",
    )
}
_TEST_ROOT = Path(__file__).resolve().parent


def resolve_test_layer(
    module: str, function: str, markers: Sequence[object]
) -> Tuple[str, Tuple[str, ...]]:
    """Validate all inherited declarations; new modules must declare a target."""
    primary = [mark for mark in markers if mark.name in PRIMARY_LAYERS]
    if len(primary) > 1:
        raise ValueError("duplicate or conflicting primary layer markers")
    if primary and (primary[0].args or primary[0].kwargs):
        raise ValueError("primary layer markers take no arguments")
    default = LEGACY_LAYERS.get(module)
    layer = primary[0].name if primary else default
    if layer is None:
        raise ValueError("new test module must explicitly declare one primary layer")
    if default is not None and layer != default:
        raise ValueError("explicit primary layer conflicts with fixed legacy default")

    declared = [mark for mark in markers if mark.name == "requires_real_environment"]
    if len(declared) > 1:
        raise ValueError("duplicate real environment markers")
    capabilities: Tuple[str, ...] = ()
    if declared:
        mark = declared[0]
        if (not mark.args or mark.kwargs or
                any(type(value) is not str or value not in REAL_CAPABILITIES
                    for value in mark.args) or len(set(mark.args)) != len(mark.args)):
            raise ValueError("real environment marker needs distinct known capability names")
        capabilities = tuple(sorted(mark.args))
    required = KNOWN_REAL_REQUIREMENTS.get((module, function), ())
    if declared and not set(required).issubset(capabilities):
        raise ValueError("known real environment requirement cannot be removed")
    capabilities = tuple(sorted(set(capabilities).union(required)))
    if capabilities and layer != "integration":
        raise ValueError("real environment requirements require the integration layer")
    return layer, capabilities


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Validate the full inventory before pytest's -m selection."""
    inventory: List[Dict[str, object]] = []
    errors = []
    for item in items:
        try:
            module = Path(str(item.path)).resolve().relative_to(_TEST_ROOT).as_posix()
        except ValueError:
            module = str(item.path)
        function = getattr(item, "originalname", None) or item.name.split("[", 1)[0]
        markers = list(item.iter_markers())
        row = {"nodeid": item.nodeid, "module": module}
        try:
            layer, requirements = resolve_test_layer(module, function, markers)
            if not any(mark.name in PRIMARY_LAYERS for mark in markers):
                item.add_marker(getattr(pytest.mark, layer))
            if requirements and not any(mark.name == "requires_real_environment" for mark in markers):
                item.add_marker(pytest.mark.requires_real_environment(*requirements))
            item._lv_test_layer = layer
            item._lv_real_requirements = requirements
            row.update(layer=layer, real_requirements=list(requirements))
        except ValueError as exc:
            row["error"] = str(exc)
            errors.append(item.nodeid + ": " + str(exc))
        inventory.append(row)
    config._lv_layer_inventory = inventory
    config._lv_layer_errors = errors
    if errors:
        raise pytest.UsageError("Invalid test layers:\n" + "\n".join(errors))


def _owned_native_gui_allowed(item):
    if item.config.pluginmanager.get_plugin("owned-native-gui-permit") is None:
        return False
    from scripts.run_owned_resource_tests import permits_native_gui
    return permits_native_gui(item)

@pytest.hookimpl(hookwrapper=True, trylast=True)
def pytest_runtest_setup(item):
    """Enter framework wrappers, then block before skip hooks and all fixtures."""
    requirements = getattr(item, "_lv_real_requirements", ())
    if requirements and not _owned_native_gui_allowed(item):
        item._lv_real_blocked = True
        pytest.fail(
            "real_environment_unavailable: " + ", ".join(requirements) +
            "; local pytest cannot authorize real qualification",
            pytrace=False,
        )
    yield


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    """Real qualification blocks remain failures even under xfail declarations."""
    outcome = yield
    report = outcome.get_result()
    if (report.when == "setup" and getattr(item, "_lv_real_requirements", ())
            and not _owned_native_gui_allowed(item)):
        report.outcome = "failed"
        report.longrepr = (
            "real_environment_unavailable: " +
            ", ".join(getattr(item, "_lv_real_requirements", ())) +
            "; local pytest cannot authorize real qualification"
        )
        if hasattr(report, "wasxfail"):
            del report.wasxfail
