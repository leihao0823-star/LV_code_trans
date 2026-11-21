"""Neutral import, frozen execution view and legacy boundary regression tests."""
import importlib
import importlib.abc
import json
import pickle
import sys
from dataclasses import FrozenInstanceError, fields, replace

import pytest


class NoHost(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = ("lv_trans.bridge", "lv_trans.desktop", "lv_trans.workbench",
                     "lv_trans.ai", "lv_trans.llm.model_settings",
                     "lv_trans.llm.compatible_client", "lv_trans.llm.secrets",
                     "lv_trans.llm.transport")
        if any(fullname == prefix or fullname.startswith(prefix + ".") or
               (prefix == "lv_trans.desktop" and fullname.startswith(prefix + "_"))
               for prefix in forbidden):
            raise AssertionError("Host import: " + fullname)


def captured_config(**changes):
    from lv_trans.agent.config import _CapturedRunConfig
    from lv_trans.contracts.model import FrozenModelProfile
    chat = FrozenModelProfile().to_dict()
    chat["protocol"] = chat.pop("api_protocol")
    chat.pop("agent_mode")
    chat.update(changes.pop("chat_fields", {}))
    return _CapturedRunConfig(chat_fields=chat, **changes)


@pytest.mark.parametrize("module", ["lv_trans", "lv_trans.llm.contracts",
    "lv_trans.contracts.targets", "lv_trans.contracts.conversion",
    "lv_trans.contracts.model", "lv_trans.llm.defaults", "lv_trans.agent.config",
    "lv_trans.conversion_config", "lv_trans:TargetLanguage",
    "lv_trans.llm:TokenUsage", "lv_trans.llm:EffortLevel",
    "lv_trans.agent.runtime", "lv_trans.agent.subtasks", "lv_trans.agent.policy",
    "lv_trans.agent.intent", "lv_trans.agent.subtask_contracts", "lv_trans.agent.host_ports",
    "lv_trans.llm.gateway", "lv_trans.llm.http_session", "lv_trans.llm.gateway_profiles",
    "lv_trans.llm.conversion_profile", "lv_trans.contracts.budgets", "lv_trans.application.context",
    "lv_trans.application.ports", "lv_trans.application.conversion"])
def test_neutral_imports_do_not_load_hosts(module):
    saved = {key: value for key, value in sys.modules.items()
             if key == "lv_trans" or key.startswith("lv_trans.")}
    for key in saved:
        del sys.modules[key]
    blocker = NoHost()
    sys.meta_path.insert(0, blocker)
    try:
        module_name, separator, symbol = module.partition(":")
        loaded = importlib.import_module(module_name)
        if separator:
            assert getattr(loaded, symbol) is getattr(loaded, symbol)
            assert __import__(module_name, fromlist=[symbol]).__dict__[symbol] is getattr(loaded, symbol)
        assert not any(key.startswith("lv_trans.desktop") or
                       key == "lv_trans.llm.model_settings" for key in sys.modules)
    finally:
        sys.meta_path.remove(blocker)
        for key in list(sys.modules):
            if key == "lv_trans" or key.startswith("lv_trans."):
                del sys.modules[key]
        sys.modules.update(saved)


def test_target_alias_identity_and_old_pickle_path():
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.bridge.agent import TargetLanguage as old
    import lv_trans
    assert old is lv_trans.TargetLanguage is TargetLanguage
    assert pickle.loads(pickle.dumps(TargetLanguage.C)) is TargetLanguage.C
    old_pickle = b"clv_trans.bridge.agent\nTargetLanguage\np0\n(Vc\np1\ntp2\nRp3\n."
    assert pickle.loads(old_pickle) is TargetLanguage.C
    from lv_trans.delivery.contracts import Target
    assert Target is not TargetLanguage


def test_public_lazy_export_identity():
    import lv_trans
    import lv_trans.llm as llm
    import lv_trans.pipeline as pipeline
    import lv_trans.validation as validation
    for module in (lv_trans, llm, validation):
        names = tuple(module.__all__)
        for name in names:
            first = getattr(module, name)
            assert getattr(module, name) is first
            assert name in dir(module)
        assert tuple(module.__all__) == names
        with pytest.raises(AttributeError):
            getattr(module, "unknown_export")
    from lv_trans.pipeline import single_vi
    from lv_trans.validation import ni_examples
    for name in ("SingleVIPipeline", "SingleVIResult"):
        assert getattr(pipeline, name) is getattr(single_vi, name)
        assert getattr(pipeline, name) is getattr(pipeline, name)
        assert name in dir(pipeline)
    for name in validation._NI_EXPORTS:
        assert getattr(validation, name) is getattr(ni_examples, name)


def test_options_are_validated_copies_with_all_fields():
    from lv_trans.conversion_config import ConversionConfig, ConversionConfigError
    from lv_trans.contracts.conversion import ConversionOptions
    config = ConversionConfig()
    options = config.to_options()
    assert type(options) is ConversionOptions
    assert len(fields(options)) == 11
    assert options.to_dict() == config.to_dict()
    config.force = True
    assert options.force is False
    with pytest.raises(FrozenInstanceError):
        options.force = True
    config.recursive = "false"
    with pytest.raises(ConversionConfigError):
        config.to_options()


@pytest.mark.parametrize("field,value", [("recursive", "false"), ("max_retries", 0),
    ("max_retries", True), ("top_callees", -1), ("target", "c"), ("output_dir", "output")])
def test_options_use_public_constructor_validation(field, value):
    from lv_trans.contracts.conversion import ConversionOptions
    from lv_trans.conversion_config import ConversionConfigError
    with pytest.raises(ConversionConfigError):
        ConversionOptions(**{field: value})


def test_model_profile_has_all_nonsecret_fields_and_separate_strict_parser():
    from lv_trans.contracts.model import FrozenModelProfile
    from lv_trans.llm.model_settings import ModelSettings
    original = ModelSettings(temperature="legacy-value", max_retries=True)
    profile = FrozenModelProfile.from_legacy_settings(original)
    assert profile.temperature == "legacy-value" and profile.max_retries is True
    assert len(fields(profile)) == 15
    assert "api_key" not in profile.to_dict()
    with pytest.raises(ValueError):
        FrozenModelProfile.from_dict(profile.to_dict())
    valid = FrozenModelProfile.from_dict(FrozenModelProfile().to_dict())
    assert valid == FrozenModelProfile()
    with pytest.raises(FrozenInstanceError):
        valid.model = "changed"


@pytest.mark.parametrize("patch", [{"api_key": "synthetic"}, {"temperature": float("nan")},
    {"timeout_seconds": True}, {"thinking_enabled": "true"}, {"model": None},
    {"agent_mode": "invalid"}, {"api_protocol": "invalid"}])
def test_strict_profile_rejects_unknown_null_and_wrong_types(patch):
    from lv_trans.contracts.model import FrozenModelProfile
    data = FrozenModelProfile().to_dict()
    data.update(patch)
    with pytest.raises(ValueError):
        FrozenModelProfile.from_dict(data)


def test_credential_lease_domain_identity_close_and_safe_views():
    from lv_trans.contracts.model import CredentialLease
    from lv_trans.agent.config import EffectiveRunConfig
    lease = CredentialLease("synthetic-only", domain="chat", provider="GLM",
                            service_identity="GLM|https://open.bigmodel.cn")
    assert lease.reveal(domain="chat", provider="GLM",
                        service_identity="GLM|https://open.bigmodel.cn") == "synthetic-only"
    with pytest.raises(ValueError):
        lease.reveal(domain="conversion", provider="GLM",
                     service_identity="GLM|https://open.bigmodel.cn")
    captured = captured_config(api_key="synthetic-only")
    assert captured.credential_lease is not None
    assert captured.derive_phase("analysis").credential_lease is captured.credential_lease
    assert "synthetic-only" not in repr(lease) + repr(captured) + json.dumps(captured.summary())
    assert captured.digest == captured_config(api_key="different-only").digest
    lease.close()
    lease.close()
    with pytest.raises(ValueError):
        lease.reveal(domain="chat", provider="GLM", service_identity="GLM|https://open.bigmodel.cn")


def test_model_defaults_alias_and_attach_only_prompt():
    from lv_trans.llm.defaults import DEFAULT_SYSTEM_PROMPT, MODEL_EXECUTION_FIELDS
    from lv_trans.llm.model_settings import DEFAULT_SYSTEM_PROMPT as old
    from lv_trans.workbench.production import MODEL_EXECUTION_FIELDS as old_fields
    assert old is DEFAULT_SYSTEM_PROMPT
    assert old_fields is MODEL_EXECUTION_FIELDS
    assert "自动重启续跑" not in DEFAULT_SYSTEM_PROMPT
    assert "已有" in DEFAULT_SYSTEM_PROMPT


@pytest.mark.parametrize("url", ["https://localhost:bad/path", "https://localhost/path?x=1",
    "https://localhost/path#x", "https://local host/path", "https://localhost/\\path"])
def test_strict_profile_endpoint_shape_only(url):
    from lv_trans.contracts.model import FrozenModelProfile
    values = FrozenModelProfile().to_dict()
    values["base_url"] = url
    with pytest.raises(ValueError):
        FrozenModelProfile.from_dict(values)
    assert FrozenModelProfile(base_url=url).base_url == url


def test_legacy_replace_reprojects_child_caps_model_policy_and_credentials():
    from lv_trans.agent.config import EffectiveRunConfig
    from lv_trans.contracts.model import FrozenModelProfile, CredentialLease, credential_identity
    captured = captured_config(chat_fields={"max_input_chars": 48000}, api_key="first-only")
    changed = replace(captured, chat_fields=dict(captured.chat_fields, max_input_chars=12000, model="custom-model"),
                      api_key="second-only", agent_mode="plan")
    assert changed.model_profile.max_input_chars == 12000
    assert changed.model_profile.model == "custom-model"
    assert changed.model_profile.agent_mode == "plan"
    assert captured.model_profile.max_input_chars == 48000
    identity = credential_identity(changed.model_profile.provider, changed.model_profile.base_url)
    assert changed.credential_lease.reveal(domain="chat", provider=changed.model_profile.provider,
                                           service_identity=identity) == "second-only"
    with pytest.raises(TypeError):
        EffectiveRunConfig(model_profile=FrozenModelProfile(max_input_chars=12000))
    with pytest.raises(TypeError):
        EffectiveRunConfig(credential_lease=CredentialLease("synthetic", domain="conversion",
                            provider="GLM", service_identity=identity))


@pytest.mark.parametrize("chat", [{"base_url": "https://[bad"}, {"base_url": None},
    {"base_url": 123}, {"provider": None}, {"provider": 123}, {"provider": "OpenAI"}])
def test_legacy_raw_configuration_does_not_parse_execution_identity(chat):
    from lv_trans.agent.config import EffectiveRunConfig
    from lv_trans.agent.contracts import thaw
    config = EffectiveRunConfig(chat_fields=chat)
    assert thaw(config.chat_fields) == chat
    assert config.model_profile is None and config.credential_lease is None
    assert thaw(config.derive_phase("analysis").chat_fields) == chat
    assert replace(config, chat_fields=chat).model_profile is None


def test_internal_capture_requires_all_fourteen_fields():
    from lv_trans.agent.config import _CapturedRunConfig
    with pytest.raises(ValueError, match="Incomplete"):
        _CapturedRunConfig(chat_fields={"provider": "OpenAI"})


@pytest.mark.parametrize("module", ["lv_trans.agent.runtime", "lv_trans.agents.code_reviewer",
    "lv_trans.pipeline.single_vi", "lv_trans.pipeline.validate"])
def test_legacy_cold_import_orders(module):
    saved = {key: value for key, value in sys.modules.items()
             if key == "lv_trans" or key.startswith("lv_trans.")}
    for key in saved:
        del sys.modules[key]
    try:
        importlib.import_module(module)
    finally:
        for key in list(sys.modules):
            if key == "lv_trans" or key.startswith("lv_trans."):
                del sys.modules[key]
        sys.modules.update(saved)


def test_runtime_source_has_no_host_imports_cache_reads_or_file_opens():
    import ast
    from pathlib import Path
    for name in ('runtime', 'subtasks'):
        source = (Path(__file__).parents[1] / 'lv_trans/agent' / (name + '.py')).read_text(encoding='utf-8')
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not node.module.startswith(('lv_trans.desktop', 'lv_trans.workbench',
                    'lv_trans.llm.model_settings', 'lv_trans.llm.transport'))
            if isinstance(node, ast.Call):
                assert not (isinstance(node.func, ast.Name) and node.func.id == 'open')
                assert not (isinstance(node.func, ast.Attribute) and node.func.attr in ('read_text', 'read_bytes'))
        for private in ('_inspect_cache', '_subvi_info_cache', '_logic_tree_pseudo_by_path',
                        '_logic_tree_record_by_path', '_inspection_cache_key', '_full_pseudo_for'):
            assert private not in source


def test_policy_intent_and_subvi_old_aliases_are_the_same_objects():
    from lv_trans.agent import policy, intent, subtask_contracts
    from lv_trans.desktop import action_policy
    from lv_trans import desktop_tools, desktop_subvi_analysis
    for name in ('AgentMode', 'ActionDecision', 'ToolApprovalRequest', 'DesktopActionPolicy', 'mode_instruction'):
        assert getattr(policy, name) is getattr(action_policy, name)
    for name in ('extract_vi_paths', 'extract_vi_folder_paths', 'requested_conversion_target', 'tool_result_text'):
        assert getattr(intent, name) is getattr(desktop_tools, name)
    for name in ('ChildAnalysisSummary', 'SubVIAnalysisJob', 'SubVIAnalysisOutcome', '_normalize_critical_facts'):
        assert getattr(subtask_contracts, name) is getattr(desktop_subvi_analysis, name)


def test_core_constructs_and_streams_with_only_neutral_dependencies():
    import threading
    from lv_trans.agent.runtime import RuntimeCore
    from lv_trans.contracts.model import FrozenModelProfile
    class Calls:
        def bind_context(self, preparer): self.preparer = preparer
        def bind_scope(self, scope): self.scope = scope
        def cancel(self): pass
        def stream_turn(self, *args, **kwargs):
            yield 'answer'
            return {'role': 'assistant', 'content': 'answer', 'finish_reason': 'stop'}
    class Factory:
        def create(self, context): raise AssertionError('unexpected child')
    calls = Calls()
    core = RuntimeCore(FrozenModelProfile(), run_configuration=captured_config(),
                       model_calls=calls, child_factory=Factory())
    assert ''.join(core.stream([{'role': 'user', 'content': 'hello'}], threading.Event())) == 'answer'
    assert not hasattr(core, 'transport') and not hasattr(core, 'api_key')
    assert not hasattr(core, '_active_response')
    core.close_scope()


def test_legacy_views_are_frozen_and_failed_coverage_is_explicit(tmp_path):
    from lv_trans.composition.agent_host import legacy_host_ports
    from lv_trans.agent.tools import ToolCatalog
    class Host:
        output_root = tmp_path
        schema_values = ToolCatalog.schemas()
        def schemas(self): return self.schema_values
        def pseudocode_coverage(self): raise RuntimeError('coverage unavailable')
    host = Host()
    ports = legacy_host_ports(host)
    schema = ports.schemas.schemas()
    host.schema_values[0]['function']['name'] = 'changed'
    assert schema[0]['function']['name'] != 'changed'
    with pytest.raises(TypeError): schema[0]['function']['name'] = 'changed'
    coverage = ports.coverage.snapshot()
    assert coverage.supported and coverage.reports == ()
    assert coverage.failed_capabilities == ('pseudocode_coverage',)


def test_material_paths_require_trusted_execution_and_pin_bytes(tmp_path):
    from lv_trans.composition.agent_host import legacy_host_ports
    from lv_trans.agent.contracts import thaw
    record = tmp_path / 'record.json'
    record.write_text('{"pseudo_code":"trusted"}', encoding='utf-8')
    class Host:
        output_root = tmp_path
        def execute(self, name, args): return {'ok': True, 'record_file': str(record)}
        def restore_logic_tree(self, path): return False
    ports = legacy_host_ports(Host())
    assert not ports.materials.read_record(str(record))
    assert not ports.materials.read_tree(str(record))
    assert not ports.analysis_state.restore(str(record))
    assert not ports.materials.read_tree(str(record))
    ports.executor.execute('inspect_vi', {'vi_path': 'caller-controlled.vi'})
    assert thaw(ports.materials.read_record(str(record))) == {'pseudo_code': 'trusted'}
    record.write_text('{"pseudo_code":"tampered"}', encoding='utf-8')
    assert not ports.materials.read_record(str(record))


def test_stale_inspection_material_and_late_child_cannot_update_parent(tmp_path):
    import os
    import threading
    from lv_trans.composition.agent_host import legacy_host_ports
    vi = tmp_path / 'leaf.vi'
    vi.write_bytes(b'RSRC')
    key = os.path.normcase(os.path.normpath(str(vi)))
    class Host:
        output_root = tmp_path
        identity = ('leaf', 1, 4)
        _logic_tree_pseudo_by_path = {key: 'old pseudo'}
        _inspect_cache = {('leaf', 1, 4): {'pseudo_outline': [{'k': 'input', 'n': 'value'}]}}
        marked = []
        def _inspection_cache_key(self, path): return self.identity
        def mark_subvi_analyzed(self, path, total): self.marked.append(str(path))
    host = Host(); ports = legacy_host_ports(host)
    material = ports.materials.read(str(vi))
    assert material.pseudo == 'old pseudo' and material.source_identity == host.identity
    host.identity = ('leaf', 2, 4)
    ports.analysis_state.mark_analyzed(str(vi), 5)
    assert host.marked == []
    assert ports.materials.read(str(vi)).pseudo == ''
    stop = threading.Event(); ports.control.bind(stop, None); stop.set()
    ports.analysis_state.mark_analyzed(str(vi), 5)
    assert host.marked == []


def test_child_factory_propagates_configuration_caps_and_parent_cancellation():
    import threading
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.contracts.model import FrozenModelProfile
    config = captured_config(agent_fields={'enabled_skill_ids': ['vi-inspection'],
        'supplemental_prompt': '', 'max_agent_rounds': 5, 'max_tool_calls': 9,
        'context_budget_chars': 16000})
    parent = AgentRuntime(ModelSettings(), run_configuration=config)
    child = parent._new_child_client(FrozenModelProfile(max_input_chars=12000))
    assert child.transport is not parent.transport
    assert child.profile.max_input_chars == 12000 and parent.profile.max_input_chars == 48000
    assert child.run_configuration.phase == 'analysis'
    assert child.run_configuration.agent_fields == config.agent_fields
    assert child.run_configuration.credential_lease is config.credential_lease
    canceled = []
    child.scope.register(lambda: canceled.append(True))
    parent.cancel()
    assert child.scope.event.is_set() and canceled == [True]
    child.close_scope(); parent.close_scope()


def test_child_scope_agent_stream_rebinding_retains_parent_registration():
    import threading
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.agent.tools import ToolCatalog
    class Host:
        def schemas(self): return ToolCatalog.schemas()
        def authorize_from_messages(self, messages): pass
    parent = AgentRuntime(ModelSettings())
    child = parent._new_child_client(parent.settings)
    def turn(*args, **kwargs):
        yield 'first'
        return {'role': 'assistant', 'content': 'first', 'finish_reason': 'stop'}
    child._stream_turn = turn
    stream = child.agent_stream([{'role': 'user', 'content': 'hello'}], threading.Event(), Host())
    assert next(stream) == 'first'
    parent.cancel()
    assert child.scope.event.is_set()
    stream.close()
    assert child.termination.reason.value == 'cancelled'
    child.close_scope(); parent.close_scope()


def test_accepted_runtime_rejects_switching_registry_authority():
    import threading
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.agent.tools import ToolCatalog
    class Host:
        def schemas(self): return ToolCatalog.schemas()
        def authorize_from_messages(self, messages): pass
    runtime = AgentRuntime(ModelSettings(), run_configuration=captured_config())
    def turn(*args, **kwargs):
        yield 'answer'
        return {'role': 'assistant', 'content': 'answer', 'finish_reason': 'stop'}
    runtime._stream_turn = turn
    host = Host()
    assert ''.join(runtime.agent_stream([], threading.Event(), host)) == 'answer'
    assert ''.join(runtime.agent_stream([], threading.Event(), host)) == 'answer'
    with pytest.raises(RuntimeError, match='another registry'):
        list(runtime.agent_stream([], threading.Event(), Host()))
    runtime.close_scope()


def test_manual_confirmation_capability_is_explicit_without_registry_probe():
    from lv_trans.agent.tools import ToolDispatcher
    from lv_trans.agent.ports import CallableToolExecutor
    class ForbiddenRegistry:
        def __getattr__(self, name): raise AssertionError('registry probe: ' + name)
    calls = []
    executor = CallableToolExecutor(lambda name, args: calls.append((name, args)))
    dispatcher = ToolDispatcher(ForbiddenRegistry(), mode='manual', target='c',
        executor=executor, manual_confirmation=False)
    with pytest.raises(PermissionError, match='confirmation'):
        dispatcher.execute('convert_vi', {'vi_path': 'C:/main.vi'})
    assert dispatcher.calls == 0 and calls == []
    dispatcher = ToolDispatcher(ForbiddenRegistry(), mode='manual', target='c',
        executor=executor, manual_confirmation=True)
    dispatcher.execute('convert_vi', {'vi_path': 'C:/main.vi'})
    assert dispatcher.calls == 1 and calls[0][1]['target'] == 'c'


def test_closed_captured_lease_cannot_create_child_or_start_new_transport_call():
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.llm.model_settings import ModelSettings
    config = captured_config(api_key='synthetic-only')
    parent = AgentRuntime(ModelSettings(), run_configuration=config)
    child = parent._new_child_client(parent.profile)
    assert child.run_configuration.credential_lease is config.credential_lease
    child.set_phase('refinement')
    assert child.run_configuration.credential_lease is config.credential_lease
    config.credential_lease.close()
    with pytest.raises(ValueError, match='closed'):
        parent._new_child_client(parent.profile)
    with pytest.raises(ValueError, match='closed'):
        child.model_calls.stream_turn([], child.scope.event)
    child.close_scope(); parent.close_scope()


def test_observation_helpers_do_not_bind_nominal_executor():
    from lv_trans.agent.ports import ToolExecutorProvider
    from lv_trans.agent.runtime import agent_may_self_read, pending_subvi_reads, pending_pseudocode_coverage
    from lv_trans.composition.agent_host import legacy_host_ports
    class Host(ToolExecutorProvider):
        permission_mode = 'auto'
        def tool_executor(self): raise RuntimeError('executor unavailable')
        def pending_subvi_paths(self): return ['C:/leaf.vi']
    host = Host()
    assert agent_may_self_read(host)
    assert pending_subvi_reads(host) == ['C:/leaf.vi']
    assert pending_pseudocode_coverage(host) == []
    ports = legacy_host_ports(host)
    with pytest.raises(RuntimeError, match='executor unavailable'):
        ports.executor.execute('inspect_vi', {'vi_path': 'C:/leaf.vi'})


def test_same_registry_changed_execution_generation_is_rejected(tmp_path):
    from types import SimpleNamespace
    from lv_trans.composition.agent_host import legacy_host_ports
    configuration = captured_config()
    context = SimpleNamespace(conversation_id='conversation', request_id='request', generation=1)
    execution = SimpleNamespace(context=context, run_configuration=configuration)
    host = SimpleNamespace(output_root=tmp_path, _wb_execution=execution)
    ports = legacy_host_ports(host)
    ports.policy.apply_accepted_policy(configuration)
    context.generation = 2
    with pytest.raises(RuntimeError, match='identity changed'):
        ports.materials.read_record(str(tmp_path / 'untrusted.json'))
    with pytest.raises(RuntimeError, match='identity changed'):
        ports.analysis_state.mark_analyzed('C:/leaf.vi', 1)


def test_legacy_sequential_registries_remain_compatible_and_active_switch_is_rejected():
    import threading
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.agent.tools import ToolCatalog
    class Host:
        def schemas(self): return ToolCatalog.schemas()
        def authorize_from_messages(self, messages): pass
    runtime = AgentRuntime(ModelSettings())
    def turn(*args, **kwargs):
        yield 'answer'
        return {'role': 'assistant', 'content': 'answer', 'finish_reason': 'stop'}
    runtime._stream_turn = turn
    stream = runtime.agent_stream([], threading.Event(), Host())
    assert next(stream) == 'answer'
    with pytest.raises(RuntimeError, match='another registry'):
        list(runtime.agent_stream([], threading.Event(), Host()))
    stream.close()
    assert ''.join(runtime.agent_stream([], threading.Event(), Host())) == 'answer'
    runtime.close_scope()


def test_record_bytes_can_refresh_only_after_authorized_execution(tmp_path):
    from lv_trans.composition.agent_host import legacy_host_ports
    record = tmp_path / 'record.json'
    class Host:
        output_root = tmp_path
        def execute(self, name, args): return {'ok': True, 'record_file': str(record)}
    ports = legacy_host_ports(Host())
    record.write_text('{"pseudo_code":"first"}', encoding='utf-8')
    ports.executor.execute('inspect_vi', {})
    record.write_text('{"pseudo_code":"changed"}', encoding='utf-8')
    assert not ports.materials.read_record(str(record))
    ports.executor.execute('inspect_vi', {})
    assert ports.materials.read_record(str(record))['pseudo_code'] == 'changed'


def test_captured_material_requires_current_host_path_authority(tmp_path):
    import os
    from types import SimpleNamespace
    from lv_trans.desktop_tools import DesktopToolRegistry
    from lv_trans.composition.agent_host import legacy_host_ports
    main = tmp_path / 'main.vi'; main.write_bytes(b'RSRC')
    leaf = tmp_path / 'leaf.vi'; leaf.write_bytes(b'RSRC')
    registry = DesktopToolRegistry(output_root=tmp_path / 'output', com_broker=SimpleNamespace())
    config = captured_config(approved_paths=(str(main),))
    ports = legacy_host_ports(registry)
    ports.policy.apply_accepted_policy(config)
    ports.policy.authorize_intent([{'role': 'user', 'content': 'read ' + str(main)}])
    key = os.path.normcase(os.path.normpath(str(leaf)))
    registry._logic_tree_pseudo_by_path[key] = 'not authorized'
    registry._inspect_cache[registry._inspection_cache_key(leaf)] = {'pseudo_outline': []}
    assert ports.materials.read(str(leaf)).status == 'rejected'
    assert not ports.analysis_state.accepts(str(leaf))
    assert not registry._conversation_inspected_paths


def test_tree_tamper_cannot_refresh_pinned_hash_through_private_mapping(tmp_path):
    from lv_trans.composition.agent_host import legacy_host_ports
    tree = tmp_path / 'tree.json'
    tree.write_text('{"nodes_by_path":{"a":{"vi_path":"a.vi"}}}', encoding='utf-8')
    class Host:
        output_root = tmp_path
        _logic_tree_file_by_path = {'a': str(tree)}
        def restore_logic_tree(self, path): return True
    ports = legacy_host_ports(Host())
    assert ports.analysis_state.restore(str(tree))
    assert ports.materials.read_tree(str(tree))
    tree.write_text('{"nodes_by_path":{"b":{"vi_path":"b.vi"}}}', encoding='utf-8')
    assert not ports.materials.read_tree(str(tree))
    assert not ports.materials.read_tree(str(tree))


def test_stale_subvi_fan_in_cannot_emit_success_memory_or_mark_analyzed(tmp_path):
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob, SubVIAnalysisOutcome
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.composition.agent_host import legacy_host_ports
    vi = tmp_path / 'leaf.vi'; vi.write_bytes(b'RSRC')
    class Host:
        output_root = tmp_path
        marked = []
        def mark_subvi_analyzed(self, path, total): self.marked.append(str(path))
    host = Host(); ports = legacy_host_ports(host)
    ports.materials.read(str(vi))
    ports.analysis_state.begin((str(vi),))
    vi.write_bytes(b'changed source identity')
    runtime = AgentRuntime(ModelSettings())
    outcome = SubVIAnalysisOutcome(SubVIAnalysisJob(str(vi), 'old pseudo'), 'succeeded', total_chars=10)
    work = []; events = []
    runtime._fan_in_subvi_analysis(ports, work, lambda *args: events.append(args), outcome)
    assert work == [] and runtime.memory_updates == () and events == [] and host.marked == []
    runtime.close_scope()


@pytest.mark.parametrize('mutation', ['cancel', 'source'])
def test_done_observer_invalidation_cannot_produce_success_memory(tmp_path, mutation):
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob, SubVIAnalysisOutcome
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.composition.agent_host import legacy_host_ports
    vi = tmp_path / 'leaf.vi'; vi.write_bytes(b'RSRC')
    class Host:
        output_root = tmp_path
        marked = []
        def mark_subvi_analyzed(self, path, total): self.marked.append(str(path))
    host = Host(); ports = legacy_host_ports(host)
    ports.materials.read(str(vi))
    runtime = AgentRuntime(ModelSettings())
    ports.control.bind(runtime.scope.event, None)
    def observer(*args):
        if mutation == 'cancel': runtime.cancel()
        else: vi.write_bytes(b'changed source')
    outcome = SubVIAnalysisOutcome(SubVIAnalysisJob(str(vi), 'old pseudo'), 'succeeded', total_chars=10)
    work = []
    assert runtime._fan_in_subvi_analysis(ports, work, observer, outcome) is False
    assert work == [] and runtime.memory_updates == () and host.marked == []
    runtime.close_scope()


@pytest.mark.parametrize('provider,endpoint', [('OpenAI', 'https://api.openai.com/v1'),
                                             ('DeepSeek', 'https://api.deepseek.com/v1')])
def test_legacy_child_default_settings_use_the_actual_captured_parent_domain(provider, endpoint):
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.llm.model_settings import ModelSettings
    config = captured_config(chat_fields={'provider': provider, 'base_url': endpoint})
    parent = AgentRuntime(ModelSettings(), run_configuration=config)
    child = parent._new_child_client(ModelSettings(max_input_chars=12000))
    assert child.profile.provider == provider and child.profile.base_url == endpoint
    assert child.profile.max_input_chars == 12000
    assert child.run_configuration.credential_lease is config.credential_lease
    child.close_scope(); parent.close_scope()


@pytest.mark.parametrize('failed_query', ['pseudocode_coverage', 'pending_subvi_paths'])
@pytest.mark.parametrize('tools_available', [False, True])
def test_failed_coverage_query_forces_partial_final_through_actual_turn_loop(failed_query, tools_available):
    import threading
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.agent.tools import ToolCatalog
    from lv_trans.llm.model_settings import ModelSettings
    class Host:
        def schemas(self): return ToolCatalog.schemas() if tools_available else []
        def authorize_from_messages(self, messages): pass
        def pseudocode_coverage(self):
            if failed_query == 'pseudocode_coverage': raise RuntimeError('coverage unavailable')
            return []
        def pending_subvi_paths(self):
            if failed_query == 'pending_subvi_paths': raise RuntimeError('pending unavailable')
            return []
    runtime = AgentRuntime(ModelSettings())
    requests = []
    def turn(messages, *args, **kwargs):
        requests.append([dict(message) for message in messages])
        yield 'partial' if len(requests) > 1 else 'unsupported complete answer'
        return {'role': 'assistant', 'content': 'answer', 'finish_reason': 'stop'}
    runtime._stream_turn = turn
    result = ''.join(runtime.agent_stream([{'role': 'user', 'content': '完整解析'}],
                                         threading.Event(), Host()))
    assert result == 'partial'
    assert len(requests) == 2
    prompt = requests[-1][-1]['content']
    assert '覆盖查询失败' in prompt and '覆盖状态未知' in prompt
    assert '不得宣称覆盖完成或完整解析' in prompt
    runtime.close_scope()


@pytest.mark.parametrize('invalidated', ['generation', 'cancel', 'configuration'])
def test_invalidated_host_cannot_restore_or_create_subtasks(tmp_path, invalidated):
    import threading
    from types import SimpleNamespace
    from lv_trans.composition.agent_host import legacy_host_ports
    configuration = captured_config()
    execution = SimpleNamespace(context=SimpleNamespace(conversation_id='c', request_id='r', generation=1),
                                run_configuration=configuration)
    calls = []
    class Host:
        output_root = tmp_path
        _wb_execution = execution
        def restore_logic_tree(self, path): calls.append(path); return True
        def execute(self, name, args): raise AssertionError('unexpected tool')
    host = Host(); ports = legacy_host_ports(host)
    ports.policy.apply_accepted_policy(configuration)
    stop = threading.Event(); ports.control.bind(stop, None)
    if invalidated == 'generation': execution.context.generation += 1
    elif invalidated == 'configuration': execution.run_configuration = captured_config()
    else: stop.set()
    error = InterruptedError if invalidated == 'cancel' else RuntimeError
    with pytest.raises(error): ports.analysis_state.restore(str(tmp_path / 'tree.json'))
    with pytest.raises(error): ports.analysis_state.begin(('C:/leaf.vi',))
    with pytest.raises(error):
        ports.runners.create(None, ports.output.resolve(), on_progress=None, client_factory=None, provenance={})
    assert calls == []


def test_cancel_during_tool_execution_cannot_refresh_record_grant(tmp_path):
    import threading
    from lv_trans.composition.agent_host import legacy_host_ports
    record = tmp_path / 'record.json'
    record.write_text('{"pseudo_code":"first"}', encoding='utf-8')
    stop = threading.Event()
    class Host:
        output_root = tmp_path
        def execute(self, name, args):
            if args.get('cancel'):
                record.write_text('{"pseudo_code":"late"}', encoding='utf-8')
                stop.set()
            return {'ok': True, 'record_file': str(record)}
    ports = legacy_host_ports(Host()); ports.control.bind(stop, None)
    ports.executor.execute('inspect_vi', {})
    with pytest.raises(InterruptedError): ports.executor.execute('inspect_vi', {'cancel': True})
    assert not ports.materials.read_record(str(record))
    with pytest.raises(InterruptedError): ports.materials.capture_result({'record_file': str(record)})


def test_captured_phase_view_preserves_the_original_host_acceptance_authority():
    import threading
    from types import SimpleNamespace
    from lv_trans.agent.runtime import AgentRuntime
    from lv_trans.agent.tools import ToolCatalog
    from lv_trans.llm.model_settings import ModelSettings
    configuration = captured_config()
    class Host:
        _wb_execution = SimpleNamespace(context=SimpleNamespace(conversation_id='c', request_id='r', generation=1),
                                        run_configuration=configuration)
        def schemas(self): return ToolCatalog.schemas()
        def authorize_from_messages(self, messages): pass
    runtime = AgentRuntime(ModelSettings(), run_configuration=configuration)
    runtime.set_phase('analysis')
    assert runtime.run_configuration is not configuration
    def turn(*args, **kwargs):
        yield 'answer'
        return {'role': 'assistant', 'content': 'answer', 'finish_reason': 'stop'}
    runtime._stream_turn = turn
    assert ''.join(runtime.agent_stream([], threading.Event(), Host())) == 'answer'
    assert runtime.host.policy.adapter._binding_configuration is configuration
    runtime.close_scope()


def test_model_http_opening_has_one_production_owner():
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    calls = []
    for path in sorted((root / 'lv_trans').rglob('*.py')):
        if '_mock' in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        aliases = {name.asname or name.name for node in ast.walk(tree)
                   if isinstance(node, ast.ImportFrom) and node.module == 'urllib.request'
                   for name in node.names if name.name == 'urlopen'}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                    isinstance(node.func, ast.Attribute) and node.func.attr == 'urlopen' or
                    isinstance(node.func, ast.Name) and node.func.id in aliases):
                calls.append(path.relative_to(root).as_posix())
    assert calls == ['lv_trans/llm/http_session.py']


def internal_request():
    from lv_trans.contracts.conversion import ConversionRequest, ConversionOptions, SourceSelection, PolicyRef
    from lv_trans.contracts.targets import TargetLanguage
    return ConversionRequest('w2-internal-v1', 'request', SourceSelection('single', ('one.vi',)),
                             (TargetLanguage.PYTHON,), ConversionOptions(), PolicyRef('legacy-cli', 'policy', None), 'generate')


def test_internal_request_round_trip_is_deeply_frozen_and_target_authoritative():
    from lv_trans.contracts.conversion import ConversionRequest
    from lv_trans.contracts.targets import TargetLanguage
    request = internal_request()
    wire = request.to_dict()
    wire['options']['target'] = 'c'
    parsed = ConversionRequest.from_dict(wire)
    wire['source']['paths'].append('late.vi')
    assert parsed.source.paths == ('one.vi',)
    assert parsed.targets == (TargetLanguage.PYTHON,)
    assert parsed.options.target == TargetLanguage.C
    with pytest.raises(FrozenInstanceError): parsed.source.kind = 'directory'
    assert ConversionRequest.from_dict(parsed.to_dict()) == parsed


@pytest.mark.parametrize('mutation', [
    lambda value: value.update(extra=True), lambda value: value.update(schema='v1'),
    lambda value: value.update(operation='publish'), lambda value: value.update(targets=[]),
    lambda value: value.update(targets=['python', 'python']), lambda value: value.update(targets=None),
    lambda value: value['source'].update(paths=['one.vi', 'two.vi']),
    lambda value: value['source'].update(kind='guess'), lambda value: value['source'].update(paths=['']),
    lambda value: value['options'].update(force='false'), lambda value: value['options'].update(max_retries=True),
    lambda value: value['options'].update(max_retries=float('nan')), lambda value: value['options'].update(extra=True),
    lambda value: value['policy_ref'].update(revision=True), lambda value: value['policy_ref'].update(identity=None),
    lambda value: value.pop('request_id'),
])
def test_internal_request_rejects_unknown_missing_and_noncanonical_values(mutation):
    from lv_trans.contracts.conversion import ConversionRequest
    value = internal_request().to_dict()
    mutation(value)
    with pytest.raises((ValueError, TypeError)): ConversionRequest.from_dict(value)


def test_material_candidate_and_nested_outcome_do_not_upgrade_unknown_evidence():
    from lv_trans.contracts.conversion import (MaterialRef, CandidateArtifactRef, StageResult,
        ConversionOutcome, TargetResult, CheckObservation)
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.contracts.errors import InternalContractError
    pending = MaterialRef('pending', 'source', 'pseudo', None)
    assert MaterialRef.from_dict(pending.to_dict()) == pending
    for state, digest in [('ready', None), ('pending', 'a' * 64), ('ready', 'A' * 64)]:
        with pytest.raises(InternalContractError): MaterialRef(state, 'source', 'pseudo', digest)
    candidate = CandidateArtifactRef('one.c', 'candidate', TargetLanguage.C, 'codegen', None)
    stage = StageResult('codegen', 'success', 1, (), (candidate,))
    result = TargetResult(TargetLanguage.PYTHON, 'success', (CheckObservation('syntax', 'passed', None),))
    with pytest.raises(InternalContractError):
        ConversionOutcome('w2-internal-v1', 'request', (result,), (stage,), (), ())
    c_result = TargetResult(TargetLanguage.C, 'degraded', tuple(CheckObservation(kind, 'not_run', None)
                          for kind in ('syntax', 'execute', 'compile', 'equivalence')))
    outcome = ConversionOutcome('w2-internal-v1', 'request', (c_result,), (stage,), (), (candidate,))
    assert ConversionOutcome.from_dict(outcome.to_dict()) == outcome
    assert 'published' not in outcome.to_dict()


def test_task_reservations_are_owned_one_time_and_cannot_be_forged():
    from lv_trans.application.context import TaskLedger, Reservation, LedgerScope, BudgetExceeded
    from lv_trans.contracts.budgets import BudgetPolicy
    ledger = TaskLedger('request', policy=BudgetPolicy(tool_call=1))
    forged = Reservation(ledger, ledger.root, 'tool_call', 500, ledger.root.epoch())
    with pytest.raises(ValueError): ledger.begin(forged)
    real = ledger.reserve('tool_call', ledger.root)
    with pytest.raises(FrozenInstanceError): real.amount = 500
    ledger.begin(real)
    with pytest.raises(ValueError): ledger.begin(real)
    ledger.finish(real); ledger.finish(real)
    with pytest.raises(BudgetExceeded): ledger.reserve('tool_call', ledger.root)
    foreign = TaskLedger('other')
    with pytest.raises(ValueError): foreign.begin(real)
    fake_scope = LedgerScope(ledger, ledger.root.identity, None)
    with pytest.raises(ValueError): ledger.reserve('tool_call', fake_scope)
    assert ledger.observation()['tool_call'] == 1


def test_shared_parent_child_accounts_and_local_cancel_leave_siblings_active():
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    context = ExecutionContext()
    child, sibling = context.child(), context.child()
    assert child.ledger is sibling.ledger is context.ledger
    assert child.owner_resources is context.owner_resources
    pending = child.ledger.reserve('http_attempt', child.scope)
    child.cancel()
    with pytest.raises(AdmissionRejected): child.ledger.begin(pending)
    assert pending.state == 'rejected'
    sibling.scope.record_model_attempt(); context.scope.begin('tool_call')
    with pytest.raises(FrozenInstanceError): child.scope.parent = None
    assert context.ledger.observation()['http_attempt'] == 1
    context.cancel()
    with pytest.raises(AdmissionRejected): sibling.scope.begin('tool_call')


def test_cancel_and_begin_race_has_exactly_one_linearized_outcome():
    import threading
    from lv_trans.application.context import TaskLedger, AdmissionRejected
    for _ in range(30):
        ledger = TaskLedger('race')
        reserved = ledger.reserve('http_attempt', ledger.root)
        barrier = threading.Barrier(3)
        results = []
        def begin():
            barrier.wait()
            try: ledger.begin(reserved); results.append('begun')
            except AdmissionRejected: results.append('rejected')
        def cancel(): barrier.wait(); ledger.cancel()
        workers = [threading.Thread(target=begin), threading.Thread(target=cancel)]
        for worker in workers: worker.start()
        barrier.wait()
        for worker in workers: worker.join(1); assert not worker.is_alive()
        assert results in (['begun'], ['rejected'])
        assert ledger.observation()['http_attempt'] == int(results == ['begun'])
        with pytest.raises(AdmissionRejected): ledger.root.begin('http_attempt')


def test_resource_capacity_survives_task_completion_and_same_owner_reconstruction():
    from lv_trans.application.context import ExecutionContext, ResourceLedger, AdmissionRejected
    resources = ResourceLedger()
    context = ExecutionContext(owner_resources=resources)
    exited = [True]
    owner = object()
    lease = resources.acquire(owner, lambda: exited[0], context.scope)
    resources.reap()  # Initial idle does not release work that has not ended.
    assert resources.observation().active == 1
    assert context.ledger.observation()['resource'] == 1
    exited[0] = False; context.cancel(); lease.request_close()
    later = ExecutionContext(owner_resources=resources)
    with pytest.raises(AdmissionRejected): resources.acquire(owner, lambda: True, later.scope)
    assert resources.observation().pending == 1
    exited[0] = True; resources.reap(); resources.reap()
    assert context.ledger.observation()['resource'] == 0
    assert resources.observation().active == 0
    new = resources.acquire(owner, lambda: True, later.scope)
    new.request_close(); resources.reap()
    assert later.ledger.observation()['resource'] == 0


def test_use_case_rejects_an_outcome_for_another_identity_or_target():
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.conversion import ConversionUseCase
    from lv_trans.contracts.conversion import ConversionOutcome, TargetResult
    from lv_trans.contracts.targets import TargetLanguage
    request = internal_request()
    class Producer:
        def produce(self, request, context):
            return ConversionOutcome('w2-internal-v1', request.request_id,
                (TargetResult(TargetLanguage.C, 'success', ()),), (), (), ()), object()
    with pytest.raises(ValueError, match='targets mismatch'):
        ConversionUseCase(ExecutionContext()).execute(request, Producer())


def test_cancelled_unbegun_child_reservation_returns_capacity_for_sibling():
    from lv_trans.application.context import TaskLedger, AdmissionRejected
    from lv_trans.contracts.budgets import BudgetPolicy
    ledger = TaskLedger('request', policy=BudgetPolicy(tool_call=1))
    child, sibling = ledger.root.child(), ledger.root.child()
    reservation = ledger.reserve('tool_call', child)
    child.cancel()
    sibling.begin('tool_call')
    with pytest.raises(AdmissionRejected): ledger.begin(reservation)
    assert ledger.observation()['tool_call'] == 1


def test_host_capacity_cannot_be_reset_by_a_new_task_ledger():
    from lv_trans.application.context import ExecutionContext, ResourceLedger, TaskLedger, BudgetExceeded
    from lv_trans.contracts.budgets import BudgetPolicy
    bank = ResourceLedger()
    contexts = [ExecutionContext(TaskLedger(str(index), policy=BudgetPolicy(resource=1)), owner_resources=bank)
                for index in range(2)]
    lease = bank.acquire(object(), lambda: False, contexts[0].scope)
    lease.request_close()
    with pytest.raises(FrozenInstanceError): lease.probe = lambda: True
    with pytest.raises(BudgetExceeded): bank.acquire(object(), lambda: True, contexts[1].scope)
    assert bank.observation().active == 1
    assert contexts[1].ledger.observation()['resource'] == 0


def test_captured_task_snapshot_is_frozen_credential_free_and_replays_strictly():
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.composition.agent import AgentRuntime
    from lv_trans.contracts.conversion import TaskSnapshot
    from lv_trans.llm.model_settings import ModelSettings
    configuration = captured_config(api_key='synthetic-private-key')
    runtime = AgentRuntime(ModelSettings(), run_configuration=configuration)
    context = ExecutionContext(TaskLedger('accepted'))
    runtime.bind_execution_context(context)
    try:
        assert context.snapshot_status == 'captured'
        snapshot = context.snapshot
        assert snapshot.request_id == 'accepted' and snapshot.generation == 1
        wire = snapshot.to_dict()
        assert 'synthetic-private-key' not in json.dumps(wire)
        assert TaskSnapshot.from_dict(wire) == snapshot
        assert context.child().snapshot is snapshot
        wire['configuration']['chat'] = '{"api_key":"unsafe"}'
        with pytest.raises(ValueError): TaskSnapshot.from_dict(wire)
        with pytest.raises(FrozenInstanceError): snapshot.generation = 2
    finally:
        runtime.close_scope()


def test_logical_completion_blocks_admission_without_releasing_pending_resources():
    from lv_trans.application.context import ExecutionContext, TaskEndedError
    context = ExecutionContext()
    lease = context.owner_resources.acquire(object(), lambda: False, context.scope)
    reservation = context.ledger.reserve('tool_call', context.scope)
    context.ledger.seal()
    assert not context.scope.event.is_set()
    with pytest.raises(TaskEndedError): context.ledger.begin(reservation)
    with pytest.raises(TaskEndedError): context.scope.begin('model_call')
    assert context.owner_resources.observation().active == 1
    assert context.ledger.observation()['resource'] == 1
    lease.request_close()
    assert context.owner_resources.observation().pending == 1


def test_independent_http_turns_do_not_borrow_each_others_resource_completion():
    from lv_trans.application.context import ExecutionContext, TaskLedger
    context = ExecutionContext(TaskLedger("independent-owner-completion"))
    owner = object()
    first = context.owner_resources.acquire(owner, lambda: True, context.scope)
    second = context.owner_resources.acquire(owner, lambda: False, context.scope)
    assert first is not second and context.ledger.observation()['resource'] == 2
    first.request_close(); context.owner_resources.reap()
    assert context.owner_resources.observation().active == 1
    assert context.ledger.observation()['resource'] == 1
    second.request_close()
    assert context.owner_resources.observation().pending == 1


def test_concurrent_cancel_requests_stop_each_owned_resource_once_and_keep_occupancy():
    import threading
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    calls = []
    context.owner_resources.acquire(object(), lambda: False, context.scope,
                                    cancel_callback=lambda: calls.append(True))
    workers = [threading.Thread(target=context.cancel) for _ in range(10)]
    for worker in workers: worker.start()
    for worker in workers: worker.join(1); assert not worker.is_alive()
    assert calls == [True]
    assert context.owner_resources.observation().pending == 1
    assert context.ledger.observation()['resource'] == 1


def test_com_borrow_requires_same_thread_nested_scope_and_cancel_admission():
    import threading
    from lv_trans.application.context import ExecutionContext, ResourcePendingError, AdmissionRejected
    context = ExecutionContext()
    bank, owner = context.owner_resources, object()
    lease = bank.acquire(owner, lambda: True, context.scope, allow_borrow=True)
    child = context.child()
    calls = []
    nested = bank.acquire(owner, lambda: True, child.scope, allow_borrow=True,
                          cancel_callback=lambda: calls.append('child'))
    assert context.ledger.observation()['resource'] == 1
    child.cancel()
    assert calls == ['child']
    with pytest.raises(AdmissionRejected):
        bank.acquire(owner, lambda: True, child.scope, allow_borrow=True)
    nested.request_close()
    results = []
    def independent():
        try: bank.acquire(owner, lambda: False, context.scope, allow_borrow=True)
        except ResourcePendingError: results.append('rejected')
    worker = threading.Thread(target=independent)
    worker.start(); worker.join(1)
    assert not worker.is_alive() and results == ['rejected']
    assert bank.observation().active == 1
    lease.request_close(); bank.reap()
    assert bank.observation().active == 0


def test_nested_borrow_cannot_release_parent_until_all_actual_calls_return():
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    bank, owner = context.owner_resources, object()
    lease = bank.acquire(owner, lambda: True, context.scope, allow_borrow=True)
    nested = bank.acquire(owner, lambda: True, context.child().scope, allow_borrow=True)
    lease.request_close(); bank.reap()
    assert bank.observation().pending == 1
    assert context.ledger.observation()['resource'] == 1
    nested.request_close(); bank.reap()
    assert bank.observation().active == 0
    assert context.ledger.observation()['resource'] == 0


@pytest.mark.parametrize('section,key,value', [
    ('agent', 'max_agent_rounds', True), ('agent', 'max_tool_calls', '10'),
    ('agent', 'context_budget_chars', None), ('agent', 'enabled_skill_ids', 'parse'),
    ('chat', 'thinking_enabled', 'false'), ('chat', 'max_input_chars', None),
    ('chat', 'max_retries', True), ('chat', 'timeout_seconds', '30'),
])
def test_task_snapshot_rejects_invalid_nested_execution_types(section, key, value):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.composition.agent import AgentRuntime
    from lv_trans.contracts.conversion import TaskSnapshot
    from lv_trans.llm.model_settings import ModelSettings
    runtime = AgentRuntime(ModelSettings(), run_configuration=captured_config())
    context = ExecutionContext(TaskLedger('accepted'))
    runtime.bind_execution_context(context)
    try:
        wire = context.snapshot.to_dict()
        nested = json.loads(wire['configuration'][section]); nested[key] = value
        wire['configuration'][section] = json.dumps(nested)
        with pytest.raises(ValueError): TaskSnapshot.from_dict(wire)
    finally: runtime.close_scope()


@pytest.mark.parametrize('alias', [None, False, 'anthropic', 'openai'])
def test_task_snapshot_rejects_dual_protocol_aliases(alias):
    from lv_trans.application.context import ExecutionContext
    from lv_trans.composition.agent import AgentRuntime
    from lv_trans.contracts.conversion import TaskSnapshot
    from lv_trans.llm.model_settings import ModelSettings
    runtime = AgentRuntime(ModelSettings(), run_configuration=captured_config())
    context = ExecutionContext(); runtime.bind_execution_context(context)
    try:
        wire = context.snapshot.to_dict()
        chat = json.loads(wire['configuration']['chat'])
        chat['protocol'] = 'openai'; chat['api_protocol'] = alias
        wire['configuration']['chat'] = json.dumps(chat)
        with pytest.raises(ValueError, match='Ambiguous protocol aliases'):
            TaskSnapshot.from_dict(wire)
    finally: runtime.close_scope()


def test_related_http_bank_survives_registration_and_pending_owner_then_reaps():
    import threading
    from lv_trans.application.context import ExecutionContext, ResourceLedger
    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(owner_resources=root)
    root.register_owner_ledger(bank)
    assert root.observation().active == 0 and bank in root._related
    completed = threading.Event()
    lease = bank.acquire(object(), completed.is_set, context.scope)
    lease.request_close()
    root.release_owner_ledger(bank)
    assert root.observation().pending == 1 and context.ledger.observation()['resource'] == 1
    completed.set()
    assert root.observation().active == 0 and context.ledger.observation()['resource'] == 0
    assert bank not in root._related
    root.register_owner_ledger(bank)
    assert bank in root._related
    root.release_owner_ledger(bank)
    assert bank not in root._related


def _conversion_resource_owner(bank, *, pending=False, capture_error=False):
    from lv_trans.application.ports import ResourceOwner
    from lv_trans.contracts.budgets import OwnerResourceObservation

    class Owner(ResourceOwner):
        def __init__(self):
            self.pending = pending
            self.stops = 0

        def resource_ledger(self):
            return bank

        def resource_observation(self):
            return OwnerResourceObservation(False, self.pending, True)

        def request_cancel(self):
            self.stops += 1

        def capture_resource_cancel(self):
            if capture_error:
                raise RuntimeError('capture failed')
            return self.request_cancel

    return Owner()


def test_conversion_owner_completed_bank_is_released():
    from lv_trans.application.context import ExecutionContext, ResourceLedger
    from lv_trans.composition.conversion import tracked_owner_call

    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(owner_resources=root)
    owner = _conversion_resource_owner(bank)
    assert tracked_owner_call(context, owner, lambda: 'completed') == 'completed'
    assert root.observation().active == context.ledger.observation()['resource'] == 0
    assert bank not in root._related
    assert not root._related_users and not root._persistent_related
    assert not bank._leases


@pytest.mark.parametrize('failure', ['capture', 'acquire', 'callback', 'reap', 'close'])
def test_conversion_owner_registration_balances_failures(monkeypatch, failure):
    from lv_trans.application.context import ExecutionContext, ResourceLedger, TaskLedger, BudgetExceeded
    from lv_trans.composition.conversion import tracked_owner_call
    from lv_trans.contracts.budgets import BudgetPolicy

    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(TaskLedger('owned', policy=BudgetPolicy(resource=0 if failure == 'acquire' else 1)),
                               owner_resources=root)
    owner = _conversion_resource_owner(bank, capture_error=failure == 'capture')
    calls, cleanup = [], []
    original_reap = bank.reap
    should_fail = [False]

    def reap(*args, **kwargs):
        if should_fail[0]:
            should_fail[0] = False
            raise RuntimeError('reap failed')
        return original_reap(*args, **kwargs)

    if failure == 'reap':
        monkeypatch.setattr(bank, 'reap', reap)

    def callback():
        calls.append(True)
        if failure == 'callback':
            raise RuntimeError('callback failed')
        if failure == 'reap':
            should_fail[0] = True
        if failure == 'close':
            lease = next(iter(bank._leases.values()))
            original_close = type(lease).request_close
            cleanup.append(lambda: original_close(lease))

            def close(self):
                raise RuntimeError('close failed')

            monkeypatch.setattr(type(lease), 'request_close', close)
        return 'completed'

    exception = BudgetExceeded if failure == 'acquire' else RuntimeError
    pattern = 'capacity exhausted|budget exhausted' if failure == 'acquire' else failure + ' failed'
    try:
        with pytest.raises(exception, match=pattern):
            tracked_owner_call(context, owner, callback)
        assert len(calls) == (0 if failure in ('capture', 'acquire') else 1)
        if failure == 'close':
            assert root._related_users[bank][0] == 0
            assert root.observation().active == context.ledger.observation()['resource'] == 1
        else:
            assert bank not in root._related and not root._related_users
            assert context.ledger.observation()['resource'] == 0
    finally:
        for close in cleanup:
            close()
        original_reap()
        root.reap()
    assert not root._related and not root._related_users


def test_conversion_pending_owner_remains_owned_after_logical_completion():
    from lv_trans.application.context import ExecutionContext, ResourceLedger, TaskLedger, ResourcePendingError
    from lv_trans.composition.conversion import tracked_owner_call
    from lv_trans.contracts.budgets import BudgetPolicy

    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(TaskLedger('first', policy=BudgetPolicy(resource=1)), owner_resources=root)
    owner = _conversion_resource_owner(bank, pending=True)
    assert tracked_owner_call(context, owner, lambda: 'pending') == 'pending'
    context.cancel()
    context.cancel()
    context.ledger.seal()
    assert owner.stops == 1
    assert root._related_users[bank][0] == 0
    assert root.observation().pending == context.ledger.observation()['resource'] == 1
    next_context = ExecutionContext(TaskLedger('next', policy=BudgetPolicy(resource=1)))
    calls = []
    try:
        with pytest.raises(ResourcePendingError):
            tracked_owner_call(next_context, owner, lambda: calls.append(True))
        assert not calls and root.observation().active == 1
    finally:
        owner.pending = False
        root.reap()
        next_context.owner_resources.reap()
    assert root.observation().active == context.ledger.observation()['resource'] == 0
    assert not root._related and not next_context.owner_resources._related


def test_conversion_nested_borrow_keeps_registration_until_outer_completion():
    from lv_trans.application.context import ExecutionContext, ResourceLedger
    from lv_trans.composition.conversion import tracked_owner_call

    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(owner_resources=root)
    owner = _conversion_resource_owner(bank)
    calls = []

    def inner():
        calls.append('inner')
        assert root._related_users[bank][0] == 2
        assert context.ledger.observation()['resource'] == 1
        assert len(bank._borrowers) == 1
        return 'inner'

    def outer():
        assert tracked_owner_call(context.child(), owner, inner) == 'inner'
        assert root._related_users[bank][0] == 1
        assert len(bank._leases) == 1 and not bank._borrowers
        return 'outer'

    assert tracked_owner_call(context, owner, outer) == 'outer'
    assert calls == ['inner'] and context.ledger.observation()['resource'] == 0
    assert not root._related and not root._related_users and not bank._leases


def test_conversion_parallel_calls_cancel_once_and_release_each_registration():
    import threading
    from lv_trans.application.context import AdmissionRejected, ExecutionContext, ResourceLedger, TaskLedger
    from lv_trans.composition.conversion import tracked_owner_call

    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(TaskLedger("parallel-owner-cancellation"), owner_resources=root)
    owners = [_conversion_resource_owner(bank), _conversion_resource_owner(bank)]
    entered, release = threading.Barrier(3), threading.Event()
    errors = []

    def callback():
        entered.wait(2)
        assert release.wait(2)
        return 'late'

    def run(owner):
        try:
            tracked_owner_call(context, owner, callback)
        except BaseException as exc:
            errors.append(exc)

    workers = [threading.Thread(target=run, args=(owner,)) for owner in owners]
    try:
        for worker in workers:
            worker.start()
        entered.wait(2)
        assert root._related_users[bank][0] == 2 and root.observation().active == 2
        context.cancel()
        context.cancel()
        assert [owner.stops for owner in owners] == [1, 1]
        assert root.observation().pending == 2
    finally:
        release.set()
        for worker in workers:
            worker.join(3)
    assert all(not worker.is_alive() for worker in workers)
    assert len(errors) == 2 and all(isinstance(exc, AdmissionRejected) for exc in errors)
    assert context.ledger.observation()['resource'] == 0
    assert not root._related and not root._related_users and not bank._leases


def test_conversion_unsupported_observation_cannot_release_owner(monkeypatch):
    from lv_trans.application.context import ExecutionContext, ResourceLedger
    from lv_trans.composition.conversion import tracked_owner_call
    from lv_trans.contracts.budgets import OwnerResourceObservation

    root, bank = ResourceLedger(), ResourceLedger()
    context = ExecutionContext(owner_resources=root)
    owner = _conversion_resource_owner(bank)
    monkeypatch.setattr(owner, 'resource_observation',
                        lambda: OwnerResourceObservation(False, False, True, supported=False))
    try:
        assert tracked_owner_call(context, owner, lambda: 'unknown') == 'unknown'
        assert root.observation().pending == context.ledger.observation()['resource'] == 1
        assert root._related_users[bank][0] == 0
    finally:
        monkeypatch.setattr(owner, 'resource_observation',
                            lambda: OwnerResourceObservation(False, False, True))
        root.reap()
    assert not root._related and not root._related_users


def test_conversion_owner_bank_can_be_the_context_bank():
    from lv_trans.application.context import ExecutionContext, ResourceLedger
    from lv_trans.composition.conversion import tracked_owner_call

    bank = ResourceLedger()
    context = ExecutionContext(owner_resources=bank)
    owner = _conversion_resource_owner(bank)
    assert tracked_owner_call(context, owner, lambda: 'same bank') == 'same bank'
    assert bank.observation().active == context.ledger.observation()['resource'] == 0
    assert not bank._related and not bank._related_users


def test_conversion_unknown_owner_remains_explicitly_unsupported():
    from lv_trans.application.context import ExecutionContext
    from lv_trans.composition.conversion import tracked_owner_call

    context = ExecutionContext()
    assert tracked_owner_call(context, object(), lambda: 'legacy') == 'legacy'
    assert context.owner_resources.observation().unsupported == 1
    assert context.ledger.observation()['resource'] == 0


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('cancel', [False, True])
def test_explicit_conversion_projector_failure_keeps_single_execution_and_stage_facts(monkeypatch, target, cancel):
    from lv_trans.ai.service import AiRuntime
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import ConversionOptions, SourceSelection
    from lv_trans.contracts.targets import TargetLanguage

    app = conversion.compose_conversion(ai_runtime=AiRuntime(False, False, False, None))
    value = object()
    calls, projections = [], []

    def callback(targets):
        calls.append(targets)
        return app.attempt('codegen', lambda: value)

    def projector(request, result, stages, descendants):
        projections.append((request, result, tuple(stages), tuple(descendants)))
        if cancel:
            app.context.cancel()
        raise TypeError('unrecognized old producer payload')

    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic fallback used'))
    language = TargetLanguage(target)
    assert app.execute_legacy(SourceSelection('single', ('one.vi',)), (language,),
                              ConversionOptions(target=language), callback, projector=projector) is value
    assert calls == [(language,)] and len(projections) == 1
    assert projections[0][1] is value and len(projections[0][2]) == 1
    assert app.last_outcome.targets[0].status == ('cancelled' if cancel else 'not_implemented')
    assert not app.last_outcome.candidates
    assert [stage.stage for stage in app.last_outcome.stages] == ['codegen']
    assert app.context.ledger.observation()['stage_attempt'] == 1
    assert [d.code for d in app.last_outcome.diagnostics] == (
        ['unsupported_internal_projection', 'task_cancelled'] if cancel else ['unsupported_internal_projection'])


def _turn_tool_fixture(results=(), recoveries=(), max_recoveries=0):
    from types import SimpleNamespace
    from lv_trans.agent.host_ports import CoverageView
    from lv_trans.agent.ports import CallableToolExecutor
    from lv_trans.agent.runtime import labview_instability_reason, _labview_circuit_result
    from lv_trans.agent.tool_round import ToolRoundExecutor

    fixture = SimpleNamespace(calls=[], events=[], logs=[], notices=[], recoveries=[],
                              extractable=True, pending=False)
    values = iter(results)
    recover = iter(recoveries)

    def execute(name, arguments):
        fixture.calls.append((name, dict(arguments)))
        value = next(values)
        if isinstance(value, BaseException):
            raise value
        return value

    def try_recover():
        fixture.recoveries.append(True)
        value = next(recover)
        if isinstance(value, BaseException):
            raise value
        return value

    fixture.round = ToolRoundExecutor(
        executor=CallableToolExecutor(execute),
        dialogs=SimpleNamespace(checkpoint=lambda: 7,
                                notices_since=lambda checkpoint: tuple(fixture.notices)
                                if checkpoint == 7 else pytest.fail('changed checkpoint')),
        control=SimpleNamespace(try_recover=try_recover),
        coverage=SimpleNamespace(snapshot=lambda: CoverageView(extractable=fixture.extractable)),
        pending_coverage=lambda: fixture.pending,
        detect_instability=labview_instability_reason,
        circuit_result=_labview_circuit_result,
        notify=lambda phase, name, value: fixture.events.append((phase, name, value)),
        logger=lambda message, **kwargs: fixture.logs.append((message, kwargs)),
        max_recoveries=max_recoveries,
    )
    return fixture


def test_turn_tools_have_neutral_dependencies_and_python38_syntax():
    import ast
    from pathlib import Path
    test_neutral_imports_do_not_load_hosts('lv_trans.agent.tool_round')
    source = (Path(__file__).parents[1] / 'lv_trans/agent/tool_round.py').read_text(encoding='utf-8')
    tree = ast.parse(source, feature_version=8)
    forbidden = ('lv_trans.desktop', 'lv_trans.workbench', 'lv_trans.bridge',
                 'lv_trans.agent.runtime', 'lv_trans.llm.model_settings')
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not node.module.startswith(forbidden)
        if isinstance(node, ast.Call):
            assert not (isinstance(node.func, ast.Name) and node.func.id == 'open')
            assert not (isinstance(node.func, ast.Attribute) and node.func.attr in ('read_bytes', 'read_text'))


def test_turn_tools_cache_is_shallow_and_precedes_cap_and_exposure():
    value = {'ok': True, 'nested': ['before']}
    fixture = _turn_tool_fixture([value])
    owner = fixture.round
    owner.begin_model_phase()
    owner.begin_model_round()
    first = owner.execute_model_call('inspect_vi', {'z': '字', 'a': 1},
                                    exposed_tools=lambda: {'inspect_vi'}, call_limit=1)
    assert first.result is value and not first.budget_reached
    first.result['outside_cache'] = True
    first.result['nested'].append('after')

    def must_not_probe():
        raise AssertionError('cache must precede exposure')

    reused = owner.execute_model_call('inspect_vi', {'a': 1, 'z': '字'},
                                     exposed_tools=must_not_probe, call_limit=0)
    assert reused.result is not value and reused.result['reused_in_current_turn'] is True
    assert 'outside_cache' not in reused.result
    assert reused.result['nested'] is value['nested'] and reused.result['nested'] == ['before', 'after']
    assert not reused.budget_reached
    assert len(fixture.calls) == 1 and [x[0] for x in fixture.events] == ['start', 'done']
    assert owner.state.model_calls == owner.state.model_rounds == 1
    with pytest.raises(FrozenInstanceError):
        owner.state.model_calls = 0
    other = _turn_tool_fixture([{'ok': True}])
    other.round.begin_model_phase()
    other.round.execute_model_call('inspect_vi', {'a': 1, 'z': '字'},
                                  exposed_tools=lambda: {'inspect_vi'}, call_limit=1)
    assert len(other.calls) == 1 and other.round.state is not owner.state


def test_turn_tools_budget_and_phase_rejections_are_not_cached():
    fixture = _turn_tool_fixture([{'ok': True}])
    owner = fixture.round
    with pytest.raises(RuntimeError, match='not started'):
        owner.begin_model_round()
    owner.begin_model_phase()
    with pytest.raises(RuntimeError, match='already started'):
        owner.begin_model_phase()
    args = {'vi_path': 'one.vi', 'vi_paths': ['one.vi']}

    def must_not_probe():
        raise AssertionError('cap must precede exposure')

    skipped = owner.execute_model_call('inspect_vi', args, exposed_tools=must_not_probe, call_limit=0)
    assert skipped.budget_reached and skipped.result['ok'] is True
    assert skipped.result['skipped_due_to_budget'] is True
    assert skipped.result['vi_paths'] == args['vi_paths'] and skipped.result['vi_paths'] is not args['vi_paths']
    rejected = owner.execute_model_call('inspect_vi', args, exposed_tools=lambda: set(), call_limit=1)
    assert rejected.result == {'tool': 'inspect_vi', 'ok': False, 'error': 'Tool not exposed in this phase'}
    assert owner.state.model_calls == 0 and fixture.calls == fixture.events == []
    owner.execute_model_call('inspect_vi', args, exposed_tools=lambda: {'inspect_vi'}, call_limit=1)
    assert len(fixture.calls) == 1 and owner.state.model_calls == 1
    with pytest.raises(TypeError):
        owner.execute_model_call('inspect_vi', {'x': object()}, exposed_tools=must_not_probe, call_limit=0)


def test_turn_tools_direct_phase_preserves_circuit_and_separate_model_count():
    fixture = _turn_tool_fixture([{'ok': False, 'terminal_failure': True, 'errors': ['COM_TIMEOUT']}])
    owner = fixture.round
    owner.execute('inspect_vi', {'vi_path': 'broken.vi'})
    prior = owner.state
    assert prior.terminal_failure_seen and prior.circuit_reason and prior.model_calls == 0
    owner.begin_model_phase()
    assert owner.state.circuit_reason == prior.circuit_reason and owner.state.terminal_failure_seen
    skipped = owner.execute_model_call('inspect_vi', {'vi_path': 'other.vi'},
                                      exposed_tools=lambda: {'inspect_vi'}, call_limit=1)
    assert skipped.result['skipped_due_to_labview_instability'] and skipped.budget_reached
    assert owner.state.model_calls == 1 and len(fixture.calls) == 1
    assert [x[0] for x in fixture.events] == ['start', 'done']
    reused = owner.execute_model_call('inspect_vi', {'vi_path': 'other.vi'},
                                     exposed_tools=lambda: set(), call_limit=0)
    assert reused.result['reused_in_current_turn'] and reused.budget_reached


@pytest.mark.parametrize('recovery', [True, False, RuntimeError('recovery failed')])
def test_turn_tools_recovery_retains_existing_success_failure_and_limit(recovery):
    fixture = _turn_tool_fixture(
        [{'ok': False, 'errors': ['COM_TIMEOUT']}, {'ok': True}, {'ok': True}],
        [recovery], max_recoveries=1)
    owner = fixture.round
    owner.execute('inspect_vi', {'vi_path': 'first.vi'})
    second = owner.execute('inspect_vi', {'vi_path': 'second.vi'})
    third = owner.execute('inspect_vi', {'vi_path': 'third.vi'})
    assert owner.state.recovery_attempts == 1 and fixture.recoveries == [True]
    if recovery is True:
        assert second['ok'] and third['ok'] and not owner.state.circuit_reason
        assert len(fixture.calls) == 3
    else:
        assert second['skipped_due_to_labview_instability'] and third['skipped_due_to_labview_instability']
        assert len(fixture.calls) == 1 and owner.state.circuit_reason


def test_turn_tools_repeated_poisoning_cannot_reset_recovery_allowance():
    poison = {'ok': False, 'errors': ['COM_TIMEOUT']}
    fixture = _turn_tool_fixture([poison, poison], [True], max_recoveries=1)
    owner = fixture.round
    owner.execute('inspect_vi', {})
    owner.execute('inspect_vi', {})
    result = owner.execute('inspect_vi', {})
    assert result['skipped_due_to_labview_instability']
    assert len(fixture.calls) == 2 and fixture.recoveries == [True]
    assert owner.state.recovery_attempts == 1


def test_turn_tools_dialog_poison_and_terminal_failure_keep_healthy_siblings():
    fixture = _turn_tool_fixture([{'ok': False, 'terminal_failure': True}])
    owner = fixture.round
    owner.execute('inspect_vi', {})
    assert not owner.terminal_targets_exhausted()
    fixture.extractable = False
    fixture.pending = True
    assert not owner.terminal_targets_exhausted()
    fixture.pending = False
    assert owner.terminal_targets_exhausted()
    fixture.extractable = None
    assert not owner.terminal_targets_exhausted()
    fixture.notices.append('Authentication')
    result = owner.execute('inspect_vi_batch', {'vi_paths': ['A.vi', 'B.vi']})
    assert result['vi_paths'] == ['A.vi', 'B.vi'] and result['labview_circuit_open']
    assert len(fixture.calls) == 1 and fixture.recoveries == []


@pytest.mark.parametrize('error', [RuntimeError('port failure'), InterruptedError('cancel'),
                                   GeneratorExit(), KeyboardInterrupt()])
def test_turn_tools_exception_does_not_finish_notify_count_or_cache(error):
    fixture = _turn_tool_fixture([error, {'ok': True}])
    owner = fixture.round
    owner.begin_model_phase()
    with pytest.raises(type(error)) as caught:
        owner.execute_model_call('inspect_vi', {}, exposed_tools=lambda: {'inspect_vi'}, call_limit=1)
    assert caught.value is error and owner.state.model_calls == 0
    assert [x[0] for x in fixture.events] == ['start']
    owner.execute_model_call('inspect_vi', {}, exposed_tools=lambda: {'inspect_vi'}, call_limit=1)
    assert len(fixture.calls) == 2 and owner.state.model_calls == 1
    assert [x[0] for x in fixture.events] == ['start', 'start', 'done']


def _turn_runtime_fixture(monkeypatch, assistants, *, max_calls=4, paths=(), backend=None):
    import threading
    from types import SimpleNamespace
    from lv_trans.agent import runtime as module
    from lv_trans.agent.host_ports import AgentHostPorts, CoverageView, PolicyView
    from lv_trans.agent.ports import CallableToolExecutor
    from lv_trans.contracts.model import FrozenModelProfile

    fixture = SimpleNamespace(owners=[], calls=[], requests=[], events=[], stop=threading.Event())
    original = module.ToolRoundExecutor

    class ObservedRound(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            fixture.owners.append(self)

    monkeypatch.setattr(module, 'ToolRoundExecutor', ObservedRound)
    queue = iter(assistants)

    class Calls:
        def bind_context(self, callback): self.context = callback
        def bind_scope(self, scope): self.scope = scope
        def cancel(self): pass
        def stream_turn(self, messages, *args, **kwargs):
            fixture.requests.append([dict(message) for message in messages])
            value = next(queue)
            if isinstance(value, BaseException):
                raise value
            if kwargs.get('emit_content', True) and value.get('content'):
                yield value['content']
            return value

    def execute(name, arguments):
        fixture.calls.append((name, dict(arguments)))
        if backend is not None:
            return backend(name, arguments)
        return {'tool': name, 'ok': True, 'vi_path': arguments.get('vi_path', ''),
                'pseudo_code': 'fixture-only', 'chars': 12}

    def forbidden(*args, **kwargs):
        raise AssertionError('unexpected physical host operation')

    fixture.ports = AgentHostPorts(
        policy=SimpleNamespace(snapshot=lambda: PolicyView(
            paths=tuple(paths), paths_supported=True, folders_supported=True),
            authorize_intent=lambda work: None, apply_accepted_policy=lambda config: None),
        schemas=SimpleNamespace(schemas=lambda: ({
            'type': 'function', 'function': {'name': 'inspect_vi'}},)),
        executor=CallableToolExecutor(execute),
        control=SimpleNamespace(bind=lambda *args: None, request_cancel=lambda: None,
                                try_recover=lambda: False),
        dialogs=SimpleNamespace(checkpoint=lambda: 0, notices_since=lambda checkpoint: ()),
        coverage=SimpleNamespace(snapshot=lambda: CoverageView(extractable=True)),
        materials=SimpleNamespace(read=forbidden, read_record=forbidden, read_tree=forbidden),
        analysis_state=SimpleNamespace(restore=forbidden),
        output=SimpleNamespace(resolve=forbidden), runners=SimpleNamespace(create=forbidden),
    )
    fixture.core = module.RuntimeCore(
        FrozenModelProfile(), run_configuration=captured_config(
            agent_fields={'max_tool_calls': max_calls}, approved_paths=tuple(paths)),
        model_calls=Calls(), child_factory=SimpleNamespace(create=forbidden))
    return fixture


def _turn_assistant_calls(*values):
    return {'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': key, 'type': 'function', 'function': {'name': name,
         'arguments': json.dumps(arguments, ensure_ascii=False)}}
        for key, name, arguments in values]}


def test_turn_owner_actual_runtime_reuses_requests_and_preserves_messages_events_memory(monkeypatch):
    path = 'D:/fixture/one.vi'
    call = _turn_assistant_calls(('first', 'inspect_vi', {'vi_path': path}),
                                 ('second', 'inspect_vi', {'vi_path': path}))
    fixture = _turn_runtime_fixture(monkeypatch, [call, {'role': 'assistant', 'content': 'done'}])
    core = fixture.core
    try:
        text = ''.join(core.agent_stream([{'role': 'user', 'content': 'hello'}],
            fixture.stop, fixture.ports, on_event=fixture.events.append))
        assert text == 'done' and len(fixture.calls) == 1 and len(fixture.owners) == 1
        state = fixture.owners[0].state
        assert state.model_calls == state.model_rounds == 1
        assert core.execution_context.ledger.observation()['tool_call'] == 1
        tools = [x for x in fixture.requests[-1] if x.get('role') == 'tool']
        assert [x['tool_call_id'] for x in tools] == ['first', 'second']
        assert 'reused_in_current_turn' not in tools[0]['content']
        assert 'reused_in_current_turn' in tools[1]['content']
        events = [x for x in fixture.events if x.kind == 'tool']
        assert [x.data['phase'] for x in events] == ['start', 'done']
        assert [x.version for x in core.memory_updates] == [1, 2]
        assert len({x.key for x in core.memory_updates}) == 1
    finally:
        core.close_scope()


def test_turn_owner_actual_runtime_model_cache_does_not_cross_turns(monkeypatch):
    path = 'D:/fixture/one.vi'
    call = _turn_assistant_calls(('id', 'inspect_vi', {'vi_path': path}))
    fixture = _turn_runtime_fixture(monkeypatch, [
        call, {'role': 'assistant', 'content': 'one'},
        call, {'role': 'assistant', 'content': 'two'}])
    core = fixture.core
    try:
        outputs = [''.join(core.agent_stream([{'role': 'user', 'content': 'hello'}],
                    fixture.stop, fixture.ports)) for _ in range(2)]
        assert outputs == ['one', 'two'] and len(fixture.calls) == 2
        assert len(fixture.owners) == 2 and fixture.owners[0] is not fixture.owners[1]
        assert [x.state.model_calls for x in fixture.owners] == [1, 1]
        assert [x.version for x in core.memory_updates] == [1]
        assert core.execution_context.ledger.observation()['tool_call'] == 2
    finally:
        core.close_scope()


def test_turn_owner_pretool_retains_shared_budget_without_consuming_model_counter(monkeypatch):
    from lv_trans.agent.tools import ToolBudgetExceeded
    path = 'D:/fixture/one.vi'
    call = _turn_assistant_calls(('model', 'inspect_vi', {'vi_path': path}))
    fixture = _turn_runtime_fixture(monkeypatch, [call], max_calls=1, paths=(path,))
    try:
        with pytest.raises(ToolBudgetExceeded):
            list(fixture.core.agent_stream([{'role': 'user', 'content': '读取 ' + path}],
                                          fixture.stop, fixture.ports))
        assert len(fixture.calls) == 1 and fixture.owners[0].state.model_calls == 0
        assert fixture.core.execution_context.ledger.observation()['tool_call'] == 1
        assert fixture.core.termination.reason.value == 'tool_budget'
    finally:
        fixture.core.close_scope()


@pytest.mark.parametrize('error', [ValueError('ordinary failure'), InterruptedError('cancel'),
                                   GeneratorExit(), KeyboardInterrupt()])
def test_turn_owner_actual_runtime_preserves_port_exception_semantics(monkeypatch, error):
    path = 'D:/fixture/one.vi'
    call = _turn_assistant_calls(('tool', 'inspect_vi', {'vi_path': path}))

    def failed(name, arguments):
        raise error

    fixture = _turn_runtime_fixture(monkeypatch, [
        call, {'role': 'assistant', 'content': 'explanation'}], backend=failed)
    core = fixture.core
    try:
        if isinstance(error, ValueError):
            assert ''.join(core.agent_stream([{'role': 'user', 'content': 'hello'}],
                                             fixture.stop, fixture.ports)) == 'explanation'
            tools = [x for x in fixture.requests[-1] if x.get('role') == 'tool']
            assert 'ValueError: ordinary failure' in tools[0]['content']
            assert fixture.owners[0].state.model_calls == 1
        else:
            with pytest.raises(type(error)) as caught:
                list(core.agent_stream([{'role': 'user', 'content': 'hello'}],
                                      fixture.stop, fixture.ports))
            assert caught.value is error and fixture.owners[0].state.model_calls == 0
        assert len(fixture.calls) == 1
        assert core.execution_context.ledger.observation()['tool_call'] == 1
    finally:
        core.close_scope()


def _stage_observation_application(context=None):
    from lv_trans.ai.service import AiRuntime
    from lv_trans.composition.conversion import compose_conversion

    return compose_conversion(ai_runtime=AiRuntime(False, False, False, None), context=context)


@pytest.mark.parametrize("exit_kind", ["success", "classified", "error", "interrupt", "cancel",
                                      "classifier_error", "finish_error"])
def test_stage_executor_preserves_result_exception_and_ledger_cleanup(monkeypatch, exit_kind):
    from lv_trans.application.context import AdmissionRejected

    app = _stage_observation_application()
    ledger = app.context.ledger
    value = object()
    ordinary, interrupt = ValueError("callback"), GeneratorExit("callback")
    calls, finished = [], []
    finish = ledger.finish

    def observe_finish(reservation):
        finish(reservation)
        finished.append(reservation)
        if exit_kind == "finish_error":
            raise RuntimeError("finish")

    monkeypatch.setattr(ledger, "finish", observe_finish)
    def callback():
        calls.append("callback")
        if exit_kind == "error":
            raise ordinary
        if exit_kind == "interrupt":
            raise interrupt
        if exit_kind == "cancel":
            app.context.cancel()
        return value
    def classify(result):
        assert result is value
        if exit_kind == "classifier_error":
            raise ordinary
        return "degraded"

    error = {"error": ValueError, "interrupt": GeneratorExit, "cancel": AdmissionRejected,
             "classifier_error": ValueError, "finish_error": RuntimeError}.get(exit_kind)
    classifier = classify if exit_kind in ("classified", "classifier_error") else None
    if error:
        with pytest.raises(error) as caught:
            app.attempt("semantic", callback, classifier)
        if exit_kind in ("error", "classifier_error"):
            assert caught.value is ordinary
        if exit_kind == "interrupt":
            assert caught.value is interrupt
    else:
        assert app.attempt("semantic", callback, classifier) is value
    assert calls == ["callback"] and len(finished) == 1
    assert finished[0].state == "finished"
    assert ledger.observation()["stage_attempt"] == 1
    assert ledger._reserved["stage_attempt"] == 0 and ledger.observation()["resource"] == 0
    observation, = app.stage_attempts
    assert observation.identity is None and observation.callback_exited is True
    assert observation.ledger_finish_succeeded is (exit_kind != "finish_error")
    assert observation.request_id == ledger.request_id and observation.epoch == finished[0].epoch
    expected = {"classified": "degraded", "error": "failed", "interrupt": "failed",
                "cancel": "cancelled", "classifier_error": "failed"}.get(exit_kind, "success")
    assert observation.status == expected
    if exit_kind == "classifier_error":
        assert app.stage_results == []  # Preserve the old classifier boundary.
    else:
        assert len(app.stage_results) == 1 and app.stage_results[0].status == expected
        if expected in ("failed", "cancelled"):
            assert app.stage_results[0].diagnostics[0].to_dict() == {
                "code": "stage_failed", "stage": "semantic", "scope": "conversion",
                "retryability": "unknown", "resource_health": "unknown",
                "message_key": "stage_failed", "details": {}, "cause_ref": None}


@pytest.mark.parametrize("reason", ["cancel", "budget", "sealed"])
def test_stage_executor_rejects_before_callback_without_charge(reason):
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import BudgetPolicy

    ledger = TaskLedger("stage-request", policy=BudgetPolicy(stage_attempt=0)) if reason == "budget" else TaskLedger("stage-request")
    context = ExecutionContext(ledger)
    app = _stage_observation_application(context)
    if reason == "cancel":
        context.cancel()
    elif reason == "sealed":
        ledger.seal()
    calls = []
    with pytest.raises((InterruptedError, RuntimeError)):
        app.attempt("semantic", lambda: calls.append("entered"))
    assert calls == [] and app.stage_results == []
    assert ledger.observation()["stage_attempt"] == ledger._reserved["stage_attempt"] == 0
    observation, = app.stage_attempts
    assert observation.status == "rejected" and observation.callback_exited is False
    assert observation.epoch is None and observation.ledger_finish_succeeded is False


def test_stage_executor_identity_does_not_cache_and_child_rebinding_uses_current_scope():
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.application.stages import StageIdentityError, StageInputIdentity

    app = _stage_observation_application()
    identity = StageInputIdentity.capture("semantic", "domain", (("pseudo", "x=1"),),
                                         ("python",), {}, (("generator", 10),), ("unverified",))
    calls = []
    for _ in range(2):
        assert app.attempt("semantic", lambda: calls.append(1) or len(calls), identity=identity) == len(calls)
    assert calls == [1, 1] and app.context.ledger.observation()["stage_attempt"] == 2
    child = app.child()
    assert child.stage_attempts is app.stage_attempts
    original = app.context
    replacement = ExecutionContext(TaskLedger("other-stage-request"))
    child.bind_context(replacement)
    child.attempt("semantic", lambda: "child", identity=identity)
    assert app.stage_attempts[-1].request_id == "other-stage-request"
    assert replacement.ledger.observation()["stage_attempt"] == 1
    assert original.ledger.observation()["stage_attempt"] == 2
    with pytest.raises(StageIdentityError):
        child.attempt("codegen", lambda: pytest.fail("mismatched identity admitted"), identity=identity)
    assert replacement.ledger.observation()["stage_attempt"] == 1


@pytest.mark.parametrize("emit_c", [False, True])
def test_real_single_semantic_stage_records_full_inert_identity(tmp_path, emit_c):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    vi = tmp_path / "leaf.vi"
    vi.write_bytes(b"offline placeholder, no source memory qualification")
    pipeline = SingleVIPipeline(output_dir=tmp_path / "out",
                                ai_client=AiClient(AiConfig()), use_ai=False)
    result = pipeline.run(vi, pseudo="x = 1", subvi_info="", use_fixture=True,
                          run_exec=False, export_ir=False, emit_c=emit_c)
    assert not result.errors and result.source_file.endswith(".py")
    records = pipeline._application.stage_attempts
    semantic = [row for row in records if row.stage == "semantic"]
    assert len(semantic) == 1 and semantic[0].status == "success"
    identity = semantic[0].identity
    assert identity is not None and identity.cache_eligible is False
    assert identity.targets == (("python", "c") if emit_c else ("python",))
    assert [role for role, _ in identity.materials] == [
        "policy", "source_selection", "model_observation", "vi_path", "pseudo",
        "subvi_info", "source_observation", "extraction_record", "sdk"]
    assert dict(identity.epochs)["generator"] == 10
    assert identity.blockers == ("effectful_frontend", "source_binding_unverified", "producer_profile_unbound",
                                 "sdk_snapshot_not_transactional")
    assert all(row.status == "success" for row in records)
    assert pipeline._application.context.ledger.observation()["stage_attempt"] == len(records)
    assert result.registration_facts.get("graph_qualified") is False
    if emit_c:
        assert len(result.validation["c_files"]) == 2
        assert result.validation["artifacts"]["c"]["compile"] != "passed"


@pytest.mark.parametrize("damage", ["sdk", "signature", "default", "extra", "order"])
def test_single_stage_snapshot_keeps_order_and_declines_custom_hooks(damage):
    from lv_trans.application.stages import StageIdentityError, freeze_stage_value
    from lv_trans.pipeline.single_vi import _stage_sdk_snapshot
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.library import ParamSignature, SubVISignature

    calls = []
    class CustomSDK(SDKLibrary):
        def to_dict(self):
            calls.append(1)
            raise AssertionError("hook")
    class Custom:
        def __deepcopy__(self, memo):
            calls.append(1)
            raise AssertionError("hook")
    sdk = SDKLibrary()
    if damage == "sdk":
        sdk = CustomSDK()
    elif damage == "signature":
        sdk.subvi_signatures["one"] = Custom()
    elif damage == "default":
        sdk.subvi_signatures["one"] = SubVISignature("one", params=[ParamSignature("p", default_value=Custom())])
    elif damage == "extra":
        sdk.new_unbound_input = "unknown"
    else:
        sdk.enums = {"Z": {"z": 1}, "A": {"a": 2}}
        first = freeze_stage_value(_stage_sdk_snapshot(sdk))
        sdk.enums = {"A": {"a": 2}, "Z": {"z": 1}}
        assert freeze_stage_value(_stage_sdk_snapshot(sdk)) != first
        return
    with pytest.raises(StageIdentityError):
        _stage_sdk_snapshot(sdk)
    assert calls == []


def test_stage_executor_module_keeps_neutral_import_boundary():
    test_neutral_imports_do_not_load_hosts("lv_trans.application.stages")


def test_single_missing_stage_identity_still_executes_legacy_callback_once(tmp_path, monkeypatch):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline import single_vi
    from lv_trans.sdk import SDKLibrary

    class CustomSDK(SDKLibrary):
        def to_dict(self):
            pytest.fail("custom serializer invoked")
    pipeline = single_vi.SingleVIPipeline(output_dir=tmp_path / "out", sdk=CustomSDK(),
                                         ai_client=AiClient(AiConfig()), use_ai=False)
    original = RuntimeError("legacy frontend exception")
    calls = []
    def prepare(*args, **kwargs):
        calls.append((args, kwargs))
        raise original
    monkeypatch.setattr(single_vi, "prepare_vi", prepare)
    with pytest.raises(RuntimeError) as caught:
        pipeline.run(tmp_path / "one.vi", pseudo="x = 1", subvi_info="", export_ir=False)
    assert caught.value is original and len(calls) == 1
    record, = pipeline._application.last_stage_attempts
    assert record.identity_status == "unavailable"
    assert record.identity is None and record.status == "failed" and record.ledger_finish_succeeded
    assert pipeline._application.context.ledger.observation()["stage_attempt"] == 1


@pytest.mark.parametrize("field", ["subvi_signatures", "enums", "clusters", "helper_functions",
                                  "converted_functions", "converted_python"])
def test_single_stage_identity_includes_every_sdk_material_field(field):
    from lv_trans.pipeline.single_vi import _stage_sdk_snapshot
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.library import SubVISignature
    from lv_trans.application.stages import StageInputIdentity

    sdk = SDKLibrary()
    def identity():
        return StageInputIdentity.capture("semantic", "domain", (("sdk", _stage_sdk_snapshot(sdk)),),
                                          ("python",), {}, (("generator", 10),), ("unverified",))
    before = identity().content_hash
    values = {"subvi_signatures": SubVISignature("one.vi"), "enums": {"one": 1},
              "clusters": {"one": "I32"}, "helper_functions": "def one(): pass",
              "converted_functions": {"version": 1}, "converted_python": "x = 1"}
    getattr(sdk, field)["one"] = values[field]
    assert identity().content_hash != before


@pytest.mark.parametrize("name,value", [
    ("target", "c"), ("output_dir", "other"), ("recursive", False), ("force", True),
    ("resume", True), ("max_retries", 4), ("use_ai", True), ("run_golden", True),
    ("mode", "ci"), ("deps_first", True), ("top_callees", 21),
])
def test_single_stage_identity_includes_all_conversion_options(tmp_path, name, value):
    from pathlib import Path
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.contracts.conversion import (ConversionOptions, ConversionRequest, INTERNAL_SCHEMA,
                                               PolicyRef, SourceSelection)
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.lowering.mode import ConversionMode
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    pipeline = SingleVIPipeline(output_dir=tmp_path, ai_client=AiClient(AiConfig()), use_ai=False)
    app = pipeline._application
    request = ConversionRequest(INTERNAL_SCHEMA, app.context.ledger.request_id,
        SourceSelection("single", ("one.vi",)), (TargetLanguage.PYTHON,),
        ConversionOptions(use_ai=False), PolicyRef("legacy-cli", "domain", None), "generate")
    app.last_request = request
    def capture():
        return pipeline._semantic_stage_identity(Path("one.vi"), "x = 1", "", None, None,
            use_fixture=True, run_exec=False, export_ir=False, emit_c=False)
    before = capture()
    typed = TargetLanguage(value) if name == "target" else (
        ConversionMode(value) if name == "mode" else Path(value) if name == "output_dir" else value)
    app.last_request = replace(request, options=replace(request.options, **{name: typed}))
    after = capture()
    assert before is not None and after is not None
    assert before.content_hash != after.content_hash
    assert before.targets == after.targets == ("python",)


@pytest.mark.parametrize("case", ["cancel_before", "budget", "snapshot_error", "snapshot_cancel", "snapshot_interrupt"])
def test_stage_identity_capture_is_admitted_and_best_effort(case):
    from lv_trans.application.context import AdmissionRejected, BudgetExceeded, ExecutionContext, TaskLedger
    from lv_trans.application.stages import StageInputIdentity
    from lv_trans.contracts.budgets import BudgetPolicy

    context = ExecutionContext(TaskLedger("capture", policy=BudgetPolicy(stage_attempt=0) if case == "budget" else None))
    app = _stage_observation_application(context)
    calls = []
    original = GeneratorExit("snapshot interrupt")
    def capture():
        calls.append("capture")
        if case == "snapshot_error":
            raise OSError("inert snapshot failed")
        if case == "snapshot_interrupt":
            raise original
        if case == "snapshot_cancel":
            context.cancel()
        return StageInputIdentity.capture("semantic", "domain", (("pseudo", "x=1"),),
                                         ("python",), {}, (("generator", 10),), ("unverified",))
    if case == "cancel_before":
        context.cancel()
    def callback():
        calls.append("callback")
        return "legacy value"
    error = {"cancel_before": AdmissionRejected, "budget": BudgetExceeded,
             "snapshot_cancel": AdmissionRejected, "snapshot_interrupt": GeneratorExit}.get(case)
    if error:
        with pytest.raises(error) as caught:
            app.attempt("semantic", callback, capture_identity=capture)
        if case == "snapshot_interrupt":
            assert caught.value is original
    else:
        assert app.attempt("semantic", callback, capture_identity=capture) == "legacy value"
    record, = app.stage_attempts
    if case in ("budget", "cancel_before"):
        assert calls == [] and context.ledger.observation()["stage_attempt"] == 0
        assert record.status == "rejected" and not record.callback_exited
        assert record.identity_status == "not_started"
    else:
        assert calls == (["capture", "callback"] if case == "snapshot_error" else ["capture"])
        assert context.ledger.observation()["stage_attempt"] == 1
        assert record.ledger_finish_succeeded
        if case == "snapshot_error":
            assert record.identity is None and record.identity_status == "unavailable"
        if case == "snapshot_cancel":
            assert record.status == "cancelled" and not record.callback_exited


def test_stage_observation_windows_do_not_mix_sequential_runs_or_exceptions():
    from lv_trans.contracts.targets import TargetLanguage

    app = _stage_observation_application()
    targets = (TargetLanguage.PYTHON,)
    first = object()
    assert app.run("single", ("one.vi",), targets, {},
                   lambda _: app.attempt("semantic", lambda: first)) is first
    window1 = app.last_stage_attempts
    assert len(window1) == 1
    assert app.run("single", ("two.vi",), targets, {},
                   lambda _: app.attempt("codegen", lambda: 2)) == 2
    window2 = app.last_stage_attempts
    assert len(window2) == 1 and window2[0].stage == "codegen"
    assert window1[0].stage == "semantic" and len(app.stage_attempts) == 2
    original = ValueError("third callback")
    def failed(_):
        def callback():
            raise original
        app.attempt("review", callback)
    with pytest.raises(ValueError) as caught:
        app.run("single", ("three.vi",), targets, {}, failed)
    assert caught.value is original
    assert len(app.last_stage_attempts) == 1 and app.last_stage_attempts[0].status == "failed"
    assert len(app.stage_attempts) == 3 and window1[0].stage == "semantic"
    # Invalid legacy projection inputs still get their own observation window.
    assert app.run("list", (), targets, {},
                   lambda _: app.attempt("semantic", lambda: 4)) == 4
    assert len(app.last_stage_attempts) == 1 and app.last_stage_attempts[0].stage == "semantic"
    assert len(app.stage_attempts) == 4



def _a06_dependency_violations(source, module, package):
    """Check source dependencies, including relative and dynamic import forms."""
    import ast
    from importlib.util import resolve_name

    tree = ast.parse(source, feature_version=(3, 8))
    legacy = ast.parse("""def __getattr__(name):
    if name not in _LEGACY_EXPORTS:
        raise AttributeError(name)
    from lv_trans.composition import agent
    return getattr(agent, name)
""").body[0]
    allowed = set()
    if module == 'lv_trans.agent.runtime':
        actual = next(node for node in tree.body
                      if isinstance(node, ast.FunctionDef) and node.name == '__getattr__')
        assert ast.dump(actual) == ast.dump(legacy), 'legacy facade boundary changed'
        allowed.add(id(actual.body[1]))
    forbidden = ('lv_trans.bridge', 'lv_trans.desktop', 'lv_trans.workbench',
                 'lv_trans.composition', 'lv_trans.ai', 'lv_trans.llm.model_settings',
                 'lv_trans.llm.compatible_client', 'lv_trans.llm.transport',
                 'lv_trans.llm.secrets', 'pythoncom', 'win32com')
    dynamic = {'__import__'}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == 'importlib':
            dynamic.update(item.asname or item.name for item in node.names
                           if item.name == 'import_module')
    violations = []
    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        names = []
        if isinstance(node, ast.Import):
            names = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name('.' * node.level + (node.module or ''), package) if node.level else node.module
            names = [base] + [base + '.' + item.name for item in node.names]
        elif isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name) and node.func.id in dynamic or
                isinstance(node.func, ast.Attribute) and node.func.attr == 'import_module'):
            violations.append(('dynamic_import', node.lineno))
        for name in names:
            if any(name == prefix or name.startswith(prefix + '.') or
                   prefix == 'lv_trans.desktop' and name.startswith(prefix + '_')
                   for prefix in forbidden):
                violations.append((name, node.lineno))
    return violations


def test_complete_agent_package_and_vi_service_keep_dependency_direction():
    from pathlib import Path

    root = Path(__file__).parents[1]
    files = sorted((root / 'lv_trans/agent').rglob('*.py'))
    files.append(root / 'lv_trans/application/subvi_analysis.py')
    assert files
    for path in files:
        parts = path.relative_to(root).with_suffix('').parts
        package = '.'.join(parts[:-1])
        module = package if parts[-1] == '__init__' else '.'.join(parts)
        assert not _a06_dependency_violations(path.read_text(encoding='utf-8'), module, package), path


@pytest.mark.parametrize('source', [
    'import lv_trans.desktop_tools',
    'from lv_trans import desktop_subvi_analysis',
    'from ..desktop import action_policy',
    'from .. import bridge',
    'from lv_trans.composition.agent import AgentRuntime',
    'import importlib as loader\nloader.import_module("lv_trans.desktop_tools")',
    'from importlib import import_module as load\nload(".desktop_tools", "lv_trans")',
    '__import__("lv_trans.workbench")',
])
def test_agent_dependency_rule_rejects_reverse_and_dynamic_imports(source):
    assert _a06_dependency_violations(source, 'lv_trans.agent.probe', 'lv_trans.agent')


def test_every_agent_module_and_vi_service_import_without_transitive_host():
    from pathlib import Path

    root = Path(__file__).parents[1]
    for path in sorted((root / 'lv_trans/agent').rglob('*.py')):
        parts = path.relative_to(root).with_suffix('').parts
        module = '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)
        test_neutral_imports_do_not_load_hosts(module)
    test_neutral_imports_do_not_load_hosts('lv_trans.application.subvi_analysis')


def test_vi_analysis_service_preserves_legacy_exports_and_class_serialization():
    import inspect
    from lv_trans import desktop_subvi_analysis as legacy
    from lv_trans.application import subvi_analysis as service
    from lv_trans.composition import agent_host
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans import output_layout
    from lv_trans.types import naming
    from lv_trans.registry import registry
    from lv_trans.ir import ast_builder

    assert legacy.SubVIAnalysisRunner is service.SubVIAnalysisRunner is agent_host.SubVIAnalysisRunner
    assert service.SubVIAnalysisRunner.__module__ == 'lv_trans.desktop_subvi_analysis'
    assert pickle.loads(pickle.dumps(service.SubVIAnalysisRunner)) is service.SubVIAnalysisRunner
    assert pickle.loads(b'clv_trans.desktop_subvi_analysis\nSubVIAnalysisRunner\n.') is service.SubVIAnalysisRunner
    assert inspect.signature(legacy.SubVIAnalysisRunner) == inspect.signature(service.SubVIAnalysisRunner)
    assert service.SubVIAnalysisRunner.analyze_many.__globals__ is vars(service)
    for name in legacy.__all__:
        assert getattr(legacy, name) is getattr(service, name)
    for name in ('_analysis_input_hash', '_normalize_critical_facts', '_Interrupted'):
        assert getattr(legacy, name) is getattr(service, name) and name in dir(legacy)
    with pytest.raises(AttributeError):
        legacy.unknown_application_export
    assert all(module.TargetLanguage is TargetLanguage
               for module in (output_layout, naming, registry, ast_builder))


def test_vi_analysis_composition_propagates_constructor_failure_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans.composition import agent_host

    original = RuntimeError('application service construction failed')
    calls = []
    def construct(*args, **kwargs):
        calls.append((args, kwargs))
        raise original
    monkeypatch.setattr(agent_host, 'SubVIAnalysisRunner', construct)
    ports = agent_host.legacy_host_ports(SimpleNamespace(output_root=tmp_path))
    with pytest.raises(RuntimeError) as caught:
        ports.runners.create(None, ports.output.resolve(), on_progress=None,
                             client_factory=None, provenance={})
    assert caught.value is original and len(calls) == 1


@pytest.mark.parametrize('failed', [False, True])
def test_vi_analysis_composed_service_finishes_children_and_resource_on_return(tmp_path, monkeypatch, failed):
    import threading
    from types import SimpleNamespace
    from lv_trans.application.context import ExecutionContext
    from lv_trans.application.subvi_analysis import SubVIAnalysisRunner
    from lv_trans.composition.agent_host import legacy_host_ports

    context = ExecutionContext()
    ports = legacy_host_ports(SimpleNamespace(output_root=tmp_path))
    client = SimpleNamespace(execution_context=context)
    wrapper = ports.runners.create(client, ports.output.resolve(), on_progress=None,
                                   client_factory=None, provenance={})
    assert type(wrapper.runner) is SubVIAnalysisRunner and not wrapper.completed
    events, result = [], []
    original = ValueError('analysis failed')
    wrapper._children.append(SimpleNamespace(close_scope=lambda: events.append('child_closed')))
    def analyze(jobs, stop_event):
        assert not wrapper.completed and context.ledger.observation()['resource'] == 1
        events.append('callback_exit')
        if failed:
            raise original
        return result
    monkeypatch.setattr(wrapper.runner, 'analyze_many', analyze)
    if failed:
        with pytest.raises(ValueError) as caught:
            wrapper.analyze_many([], stop_event=threading.Event())
        assert caught.value is original
    else:
        assert wrapper.analyze_many([], stop_event=threading.Event()) is result
    assert events == ['callback_exit', 'child_closed'] and wrapper.completed
    assert context.ledger.observation()['resource'] == 0



def test_runtime_legacy_export_allowlist_cannot_expand_host_authority():
    from lv_trans.agent import runtime

    assert runtime._LEGACY_EXPORTS == frozenset({
        'AgentRuntime', 'pending_pseudocode_coverage', 'agent_may_self_read',
        'agent_may_analyze_discovered_subvis', 'pending_subvi_reads',
        '_logic_tree_child_nodes', '_logic_tree_root_node',
    })
    class NoComposition(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == 'lv_trans.composition' or fullname.startswith('lv_trans.composition.'):
                raise AssertionError('unknown name loaded composition')
    saved = {name: module for name, module in sys.modules.items()
             if name == 'lv_trans.composition' or name.startswith('lv_trans.composition.')}
    for name in saved:
        del sys.modules[name]
    blocker = NoComposition()
    sys.meta_path.insert(0, blocker)
    try:
        with pytest.raises(AttributeError):
            runtime.__getattr__('unknown_host_capability')
        assert not any(name == 'lv_trans.composition' or name.startswith('lv_trans.composition.')
                       for name in sys.modules)
    finally:
        sys.meta_path.remove(blocker)
        sys.modules.update(saved)



@pytest.mark.parametrize('state', ['alternating', 'pending', 'unsupported', 'error'])
def test_conversion_owner_release_uses_one_coherent_observation(state, monkeypatch):
    import itertools
    from lv_trans.application.context import BudgetExceeded, ExecutionContext, ResourceLedger, TaskLedger
    from lv_trans.application.ports import ResourceOwner
    from lv_trans.composition.conversion import tracked_owner_call
    from lv_trans.contracts.budgets import BudgetPolicy, OwnerResourceObservation

    pending = OwnerResourceObservation(False, True, True)
    unsupported = OwnerResourceObservation(False, False, False, supported=False)
    bank = ResourceLedger()
    context = ExecutionContext(TaskLedger('coherent-owner', policy=BudgetPolicy(resource=1)))
    error = RuntimeError('owner observation unavailable')
    finished = []
    finish = context.ledger.finish
    def observe_finish(reservation):
        finished.append(reservation)
        finish(reservation)
    monkeypatch.setattr(context.ledger, 'finish', observe_finish)
    class Owner(ResourceOwner):
        available = False
        reads = 0
        views = itertools.cycle((pending, unsupported))
        def resource_ledger(self): return bank
        def resource_observation(self):
            self.reads += 1
            if self.available:
                # A healthy persistent worker may remain alive between calls.
                return OwnerResourceObservation(True, False, True)
            if state == 'error':
                raise error
            return next(self.views) if state == 'alternating' else (
                pending if state == 'pending' else unsupported)
        def request_cancel(self): pass
        def capture_resource_cancel(self): return self.request_cancel
    owner = Owner()
    calls, value = [], object()
    def callback():
        calls.append('callback')
        lease, = bank._leases.values()
        reads = owner.reads
        assert lease.probe() is False and owner.reads == reads
        return value
    assert tracked_owner_call(context, owner, callback) is value
    assert calls == ['callback'] and context.ledger.observation()['resource'] == 1
    assert bank in context.owner_resources._related and not finished
    with pytest.raises(BudgetExceeded):
        context.scope.begin('resource')
    lease, = bank._leases.values()
    reads = owner.reads
    if state == 'error':
        with pytest.raises(RuntimeError) as caught:
            lease.probe()
        assert caught.value is error
    else:
        assert lease.probe() is False
    assert owner.reads == reads + 1
    owner.available = True
    for _ in range(3):
        bank.reap()
        context.owner_resources.reap()
    assert context.ledger.observation()['resource'] == 0 and len(finished) == 1
    assert not bank._leases and bank not in context.owner_resources._related
    assert tracked_owner_call(context, owner, lambda: value) is value
    assert context.ledger.observation()['resource'] == 0 and len(finished) == 2


def test_conversion_owner_idle_live_worker_releases_with_one_observation():
    from lv_trans.application.context import ExecutionContext, ResourceLedger
    from lv_trans.application.ports import ResourceOwner
    from lv_trans.composition.conversion import tracked_owner_call
    from lv_trans.contracts.budgets import OwnerResourceObservation

    bank = ResourceLedger()
    context = ExecutionContext()
    class Owner(ResourceOwner):
        reads = 0
        def resource_ledger(self): return bank
        def resource_observation(self):
            self.reads += 1
            return OwnerResourceObservation(True, False, True)
        def request_cancel(self): raise AssertionError('completed call canceled')
        def capture_resource_cancel(self): return self.request_cancel
    owner, value = Owner(), object()
    assert tracked_owner_call(context, owner, lambda: value) is value
    assert owner.reads == 1
    assert context.ledger.observation()['resource'] == 0
    assert not bank._leases and not context.owner_resources._related


@pytest.mark.parametrize('required,failed,structural,announced,available,notes,digest,expected', [
    (True, False, False, False, True, False, False, 'nudge'),
    (False, False, True, False, True, False, False, 'nudge'),
    (False, False, False, True, True, False, False, 'nudge'),
    (True, True, True, True, True, True, True, 'partial'),
    (False, False, False, False, True, True, True, 'notes_complete'),
    (True, False, False, False, False, False, True, 'partial'),
    (False, False, False, False, True, False, True, 'digest'),
    (False, False, False, False, True, False, False, 'answer'),
])
def test_turn_machine_uses_response_priority_and_keeps_reason_separate(
        required, failed, structural, announced, available, notes, digest, expected):
    from dataclasses import FrozenInstanceError
    from lv_trans.agent.contracts import TerminationReason, TurnTermination
    from lv_trans.agent.turn import CoverageStatus, TurnStateMachine
    machine = TurnStateMachine()
    machine.begin_round(1)
    status = CoverageStatus([{}] if required and not notes else [], required,
                            failed, structural, ['child.vi'] if structural else [])
    action = machine.response_action(
        nudges_available=True, tools_available=available, coverage=status,
        note_accepted=notes, announced=announced, has_digest=digest)
    assert action == expected
    assert machine.state.phase == ('reading' if expected == 'nudge' else 'synthesizing')
    assert machine.state.termination is None and machine.state.model_round == 1
    with pytest.raises(FrozenInstanceError):
        machine.state.phase = 'finished'
    reason = TurnTermination(TerminationReason.TOOL_BUDGET)
    machine.finish(reason)
    assert machine.state.phase == 'finished' and machine.state.termination is reason
    with pytest.raises(RuntimeError, match='finished'):
        machine.move('planning')


@pytest.mark.parametrize('error', [ValueError('ordinary'), GeneratorExit(), KeyboardInterrupt()])
def test_turn_machine_tool_phase_restores_without_masking_errors(error):
    from lv_trans.agent.turn import TurnStateMachine
    machine = TurnStateMachine()
    machine.move('reading')

    def execute():
        assert machine.state.phase == 'tool_wait'
        raise error

    with pytest.raises(type(error)) as caught:
        machine.execute_tool(execute)
    assert caught.value is error and machine.state.phase == 'reading'


@pytest.mark.parametrize('target,supported,expected', [
    ('c', True, 'c'), ('c', False, 'python'), (None, True, 'python'),
])
def test_turn_intent_retains_supported_target_and_untrusted_candidates(target, supported, expected):
    from lv_trans.agent import runtime
    from lv_trans.agent.host_ports import PolicyView
    from lv_trans.agent.turn import IntentResolver
    calls = []

    def resolve_paths(content, paths, **kwargs):
        calls.append((content, list(paths), kwargs))
        return list(paths)

    def forbidden(*args, **kwargs):
        raise AssertionError('unexpected authorization operation')

    work = [{'role': 'user', 'content': 'D:/old.vi'},
            {'role': 'assistant', 'content': 'old'},
            {'role': 'user', 'content': '转换为 Python'}]
    resolver = IntentResolver(
        extract_paths=lambda text: [], extract_folders=lambda text: [],
        recent_paths=lambda work: ['D:/recent.vi'], recent_folders=lambda work: [],
        remembered_paths=lambda work: ['D:/child.vi'], resolve_paths=resolve_paths,
        resolve_folders=lambda *args, **kwargs: [], fallback_target=runtime.fallback_conversion_target)
    policy = PolicyView(paths=('D:/candidate.vi',), paths_supported=True,
                        folders_supported=True, target=target, target_supported=supported)
    intent = resolver.resolve(work, policy)
    assert intent.target == expected and intent.paths == ('D:/candidate.vi',)
    assert intent.latest_user is work[-1] and len(work) == 3
    assert calls == [('转换为 Python', ['D:/candidate.vi'],
                      {'operated_paths': ['D:/recent.vi'], 'allow_recent': True,
                       'subvi_paths': ['D:/child.vi']})]
    assert IntentResolver.latest_request_text(work) == '转换为 Python'


@pytest.mark.parametrize('retry', ['', '重新解析', '再次解析', '重试解析'])
def test_turn_intent_explicit_vi_overrides_attachment_folder_without_grant(retry):
    from lv_trans.agent import runtime
    from lv_trans.agent.host_ports import PolicyView
    from lv_trans.agent.turn import IntentResolver
    path = 'D:/outside/Main.vi'
    folder = 'C:/project'
    work = [{'role': 'user', 'content': path + '\n本轮选择的附件（路径数据）： 本地 VI 文件夹： "' + folder + '"'}]
    if retry:
        work.extend([{'role': 'assistant', 'content': 'VI 1/100 Child.vi'},
                     {'role': 'user', 'content': retry}])
    policy = PolicyView(paths=(), folders=(folder,), paths_supported=True, folders_supported=True)
    intent = IntentResolver(
        extract_paths=runtime.extract_vi_paths, extract_folders=runtime.extract_vi_folder_paths,
        recent_paths=lambda work: ['C:/project/Child.vi'], recent_folders=lambda work: [folder],
        remembered_paths=lambda work: ['C:/project/Child.vi'],
        resolve_paths=runtime._resolved_followup_vi_paths,
        resolve_folders=runtime._resolved_followup_folder_paths,
        fallback_target=runtime.fallback_conversion_target).resolve(work, policy)
    assert intent.paths == (path,) and intent.folders == ()
    assert intent.conversation_paths == () and policy.paths == ()
    assert policy.folders == (folder,)


def test_pretool_failure_finishes_locally_and_retry_reads_original_vi(monkeypatch):
    path = 'D:/fixture/Main.vi'
    results = iter([{'ok': False, 'errors': ['COM_TIMEOUT']},
                    {'ok': True, 'vi_path': path, 'pseudo_code': 'real fixture content', 'chars': 20}])
    fixture = _turn_runtime_fixture(monkeypatch, [{'content': '解析完成'}], paths=(path,),
                                    backend=lambda name, arguments: next(results))
    work = [{'role': 'user', 'content': '解析 ' + path}]
    try:
        first = ''.join(fixture.core.agent_stream(work, fixture.stop, fixture.ports))
        assert 'COM_TIMEOUT' in first and not fixture.requests
        assert fixture.core.termination.reason.value == 'failed'
        work.extend([{'role': 'assistant', 'content': first}, {'role': 'user', 'content': '重新解析'}])
        second = ''.join(fixture.core.agent_stream(work, fixture.stop, fixture.ports))
        assert second == '解析完成' and len(fixture.requests) == 1
        assert fixture.calls == [('inspect_vi', {'vi_path': path})] * 2
    finally:
        fixture.core.close_scope()


def test_failed_batch_finishes_without_model_and_mixed_batch_explains_only_success(monkeypatch):
    fixture = _turn_runtime_fixture(monkeypatch, [{'content': '成功 VI 的解释'}])
    failed = [{'vi_path': 'D:/failed{}.vi'.format(i), 'ok': False,
               'errors': ['COM_TIMEOUT' if i == 0 else 'SKIPPED_LABVIEW_UNSTABLE']} for i in range(560)]
    try:
        first = ''.join(fixture.core._stream_batch_reports(
            [{'ok': False, 'results': failed}], '重新解析', fixture.stop, None))
        assert '560 项' in first and 'COM_TIMEOUT' in first and len(first) < 1500
        assert 'VI 1/' not in first and not fixture.requests
        assert fixture.core.termination.reason.value == 'failed'
        second = ''.join(fixture.core._stream_batch_reports(
            [{'ok': False, 'results': failed + [{'vi_path': 'D:/Good.vi', 'ok': True}]}],
            '解析', fixture.stop, None))
        assert 'VI 1/1' in second and 'Good.vi' in second and '成功 VI 的解释' in second
        assert len(fixture.requests) == 1
        assert 'failed0.vi' not in str(fixture.requests)
    finally:
        fixture.core.close_scope()


@pytest.mark.parametrize('command', ['删除记忆，重新解析', '清除记忆及缓存后再次解析',
                                   '请先清空解析缓存并重新解析', '重置记忆，重试解析',
                                   '清理历史记忆，清理缓存，重新解析'])
def test_clear_analysis_history_retries_original_target_without_old_material(monkeypatch, command):
    path = 'D:/fixture/Main.vi'
    fixture = _turn_runtime_fixture(monkeypatch, [{'content': 'fresh explanation'}], paths=(path,))
    messages = [{'role': 'user', 'content': '解析 ' + path},
                {'role': 'system', 'kind': 'tool_memory', 'tool_name': 'inspect_vi',
                 'local_path': path, 'ok': True, 'content': 'stale pseudo',
                 'logic_tree_file': 'D:/stale/tree.json', 'subvi_paths': ['D:/old/Child.vi']},
                {'role': 'assistant', 'content': 'stale explanation'},
                {'role': 'user', 'content': command}]
    try:
        text = ''.join(fixture.core.agent_stream(messages, fixture.stop, fixture.ports))
        assert '已清除本会话' in text and 'fresh explanation' in text
        assert fixture.calls == [('inspect_vi', {'vi_path': path})]
        assert len(fixture.requests) == 1 and 'stale' not in str(fixture.requests)
        assert 'D:/old/Child.vi' not in str(fixture.requests)
        assert messages[1]['content'] == 'stale pseudo'
    finally:
        fixture.core.close_scope()


@pytest.mark.parametrize('suffix', ['', '\n\n本轮选择的附件（路径数据）：\n本地 VI 文件夹："D:/source"'])
def test_clear_analysis_only_finishes_without_tools_or_model(monkeypatch, suffix):
    fixture = _turn_runtime_fixture(monkeypatch, [])
    try:
        text = ''.join(fixture.core.agent_stream(
            [{'role': 'user', 'content': '删除记忆及缓存' + suffix}], fixture.stop, fixture.ports))
        assert '已清除本会话' in text and not fixture.calls and not fixture.requests
        assert fixture.core.termination.reason.value == 'completed'
    finally:
        fixture.core.close_scope()


@pytest.mark.parametrize('text', ['不要删除记忆', '“删除记忆”是什么意思', '删除记忆的按钮在哪里',
                                '说明清除缓存的影响', 'D:/删除记忆/Main.vi'])
def test_analysis_reset_requires_explicit_leading_command(text):
    from lv_trans.agent.intent import analysis_reset_requested, project_analysis_history
    messages = [{'role': 'system', 'kind': 'tool_memory', 'content': 'keep'},
                {'role': 'user', 'content': text}]
    assert not analysis_reset_requested(text)
    assert project_analysis_history(messages) == messages


def test_turn_coverage_keeps_live_work_notes_and_observes_each_decision():
    from lv_trans.agent.turn import CoveragePlanner
    work = [{'role': 'tool', 'coverage_note_pending': True}]
    reads = []
    pending = [{'vi_path': 'D:/one.vi', 'missing_ranges': [{}]}]
    planner = CoveragePlanner(work, complete=True, enforced=True, nudge_limit=1,
        pending_subvis=lambda: reads.append('subvis') or [],
        pending_coverage=lambda: reads.append('coverage') or list(pending),
        query_failed=lambda: reads.append('failed') or False,
        may_analyze=lambda: reads.append('may') or True)
    assert planner.work is work and planner.notes_pending()
    assert not planner.accept_notes({'content': 'not a coverage note'})
    first = planner.observe()
    assert first.required and first.pending == pending
    assert planner.accept_notes({'content': '[覆盖笔记]原文直接事实'})
    assert not work[0]['coverage_note_pending'] and not planner.notes_pending()
    pending.clear()
    assert not planner.observe().required
    assert reads == ['subvis', 'coverage', 'failed'] * 2
    planner.nudge()
    assert not planner.nudges_available
    from lv_trans.agent.turn import CoverageStatus, TurnStateMachine
    machine = TurnStateMachine()
    machine.move('planning')
    assert machine.response_action(
        nudges_available=planner.nudges_available, tools_available=True,
        coverage=CoverageStatus([{}], True, False, False, []),
        note_accepted=False, announced=True, has_digest=True) == 'partial'


@pytest.mark.parametrize('truncated,stopped,limit,expected_calls', [
    (False, False, 2, 2), (True, False, 2, 0),
    (False, True, 2, 0), (False, False, 0, 0),
])
def test_turn_continuation_preserves_generator_return_and_cumulative_caps(
        truncated, stopped, limit, expected_calls):
    import threading
    from lv_trans.agent.turn import ContinuationPolicy
    stop = threading.Event()
    if stopped:
        stop.set()
    calls = []
    work = []
    first = {'content': 'a' * 700, 'finish_reason': 'length', 'truncated': truncated}
    results = []

    def stream(messages, event, **kwargs):
        calls.append((list(messages), event, kwargs))
        result = {'content': 'b' * 400, 'finish_reason': 'length'}
        results.append(result)
        yield result['content']
        return result

    policy = ContinuationPolicy(stream_turn=stream,
        bridge=lambda value: {'role': 'assistant', 'content': value['content']},
        limit=limit, max_output_chars=lambda: 1400, max_output_tokens=lambda: 123)
    emitted = []
    iterator = policy.stream(work, first, stop, None)
    while True:
        try:
            emitted.append(next(iterator))
        except StopIteration as done:
            final = done.value
            break
    assert len(calls) == expected_calls
    assert final is (results[-1] if results else first)
    assert emitted == ['\n\n', 'b' * 400] * expected_calls
    for index, (messages, event, kwargs) in enumerate(calls):
        assert event is stop and len(messages) == 2 * (index + 1)
        assert messages[-1]['role'] == 'user'
        assert kwargs == dict(tools=None, on_reasoning=None,
            output_char_limit=700 if index == 0 else 500, max_tokens=123, mark_length=False)


@pytest.mark.parametrize('deadline,cancelled,expected', [
    (False, False, 'failed'), (False, True, 'cancelled'), (True, True, 'deadline'),
])
def test_turn_lifecycle_keeps_bind_order_and_reason_before_close(
        monkeypatch, deadline, cancelled, expected):
    import threading
    from types import SimpleNamespace
    from lv_trans.agent import turn
    from lv_trans.agent.contracts import TerminationReason, TurnTermination
    events = []
    holder = SimpleNamespace(scope=None, termination=None)

    class Scope:
        deadline_expired = deadline
        def __init__(self, stop=None, **kwargs):
            events.append('new')
        def close(self):
            events.append(('close', holder.termination.reason.value
                           if holder.termination else None))
        def register(self, callback):
            events.append(('register', callback))

    old = Scope()
    events.clear()
    stop = threading.Event()
    if cancelled:
        stop.set()
    monkeypatch.setattr(turn, 'CancellationScope', Scope)
    lifecycle = turn.RunLifecycle.start(current_scope=old, parent_scope=None,
                                         stop_event=stop, deadline=12)
    holder.scope = lifecycle.scope
    model_cancel = lambda: None
    host_cancel = lambda: None

    def bind(scope):
        assert scope is holder.scope
        events.append('model-bind')

    model = SimpleNamespace(bind_scope=bind, cancel=model_cancel)
    context = SimpleNamespace(bind_cancellation=lambda scope: events.append('context-bind'))
    class Control:
        @property
        def request_cancel(self):
            events.append('resolve-control')
            return host_cancel

    lifecycle.bind(model, context, Control())
    holder.termination = lifecycle.resolve_termination(TurnTermination(TerminationReason.FAILED))
    lifecycle.close()
    assert events == [('close', None), 'new', 'model-bind', 'context-bind',
                      ('register', model_cancel), 'resolve-control',
                      ('register', host_cancel), ('close', expected)]
    assert holder.termination.reason.value == expected


def test_turn_components_actual_runtime_failed_coverage_uses_partial_synthesis(monkeypatch):
    from types import SimpleNamespace
    from lv_trans.agent import turn
    from lv_trans.agent.host_ports import CoverageView
    fixture = _turn_runtime_fixture(monkeypatch, [
        {'role': 'assistant', 'content': 'hidden draft'},
        {'role': 'assistant', 'content': 'partial facts'}])
    ports = fixture.ports
    object.__setattr__(ports, 'coverage', SimpleNamespace(snapshot=lambda: CoverageView(
        supported=True, failed_capabilities=('reports',))))
    seen = []
    original_action = turn.TurnStateMachine.response_action
    original_append = turn.FinalResponseAssembler.append

    def action(self, **kwargs):
        result = original_action(self, **kwargs)
        seen.append(result)
        return result

    def append(self, base, digest):
        seen.append('synthesis')
        return original_append(self, base, digest)

    monkeypatch.setattr(turn.TurnStateMachine, 'response_action', action)
    monkeypatch.setattr(turn.FinalResponseAssembler, 'append', append)
    try:
        text = ''.join(fixture.core.agent_stream(
            [{'role': 'user', 'content': '完整解析'}], fixture.stop, ports,
            on_event=fixture.events.append))
        assert text == 'partial facts' and not fixture.calls
        assert seen == ['partial', 'synthesis']
        assert '覆盖状态未知' in fixture.requests[-1][-1]['content']
        assert fixture.core.turn_state.phase == 'finished'
        assert fixture.core.turn_state.termination is fixture.core.termination
        assert [event.kind for event in fixture.events].count('termination') == 1
    finally:
        fixture.core.close_scope()


def test_turn_components_generator_close_finishes_once_and_next_run_is_fresh(monkeypatch):
    fixture = _turn_runtime_fixture(monkeypatch, [
        {'role': 'assistant', 'content': 'first'},
        {'role': 'assistant', 'content': 'second'}])
    core = fixture.core
    try:
        iterator = core.agent_stream([{'role': 'user', 'content': 'hello'}],
            fixture.stop, fixture.ports, on_event=fixture.events.append)
        assert next(iterator) == 'first'
        first_state = core.turn_state
        assert first_state.phase == 'model_wait'
        iterator.close()
        assert core.turn_state.phase == 'finished'
        assert core.termination.reason.value == 'cancelled' and not core._active_run
        assert [event.kind for event in fixture.events].count('termination') == 1
        fixture.stop.clear()
        assert ''.join(core.agent_stream([{'role': 'user', 'content': 'hello'}],
            fixture.stop, fixture.ports)) == 'second'
        assert core.termination.reason.value == 'completed'
        assert core.turn_state.phase == 'finished' and core.turn_state is not first_state
    finally:
        core.close_scope()


def test_batch_continuation_owns_global_and_absolute_counts_across_vis():
    import threading
    from lv_trans.agent.turn import BatchContinuationPolicy
    calls = []

    def stream(messages, stop, **kwargs):
        calls.append((list(messages), dict(kwargs)))
        yield '1234'
        return {'content': '1234', 'finish_reason': 'length'}

    policy = BatchContinuationPolicy(stream_turn=stream,
        bridge=lambda value: {'role': 'assistant', 'content': value['content']},
        total_limit=20, round_limit=2, length_limit=3, max_output_tokens=lambda: 17)
    policy.charge('HEAD')
    messages = [{'role': 'user', 'content': 'original'}]
    iterator = policy.stream(messages, threading.Event(), None,
                             turn_budget=12, user_request='full request')
    emitted = []
    while True:
        try:
            emitted.append(next(iterator))
        except StopIteration as done:
            result = done.value
            break
    assert emitted == ['1234', '1234'] and result.round_budget_exhausted
    assert policy.emitted == 12 and policy.model_attempts == 2
    assert [value[1]['output_char_limit'] for value in calls] == [12, 8]
    assert all(value[1]['max_tokens'] == 17 for value in calls)
    assert 'full request' in messages[-1]['content']
    iterator = policy.stream([], threading.Event(), None,
                             turn_budget=5, user_request='second VI')
    with pytest.raises(StopIteration) as done:
        next(iterator)
    assert done.value.value.round_budget_exhausted and len(calls) == 2


@pytest.mark.parametrize('kind', ['stop', 'no-turn-cap', 'global-cap', 'truncated', 'length-slots'])
def test_batch_continuation_prechecks_and_local_length_end_do_not_fake_round_rejection(kind):
    import threading
    from lv_trans.agent.turn import BatchContinuationPolicy
    stop = threading.Event()
    calls = []
    if kind == 'stop':
        stop.set()

    def stream(messages, stop, **kwargs):
        calls.append(kwargs)
        yield '123'
        return {'content': '123', 'finish_reason': 'length', 'truncated': kind == 'truncated'}

    policy = BatchContinuationPolicy(stream_turn=stream, bridge=lambda value: dict(value),
        total_limit=3 if kind == 'global-cap' else 100,
        round_limit=1, length_limit=0, max_output_tokens=lambda: 19)
    if kind == 'global-cap':
        policy.charge('abc')
    iterator = policy.stream([], stop, None,
        turn_budget=0 if kind == 'no-turn-cap' else 9, user_request='request')
    pieces = []
    while True:
        try:
            pieces.append(next(iterator))
        except StopIteration as done:
            result = done.value
            break
    assert not result.round_budget_exhausted
    assert len(calls) == (1 if kind in {'truncated', 'length-slots'} else 0)
    assert pieces == (['123'] if calls else [])


def test_batch_continuation_keeps_only_last_stream_alive_until_batch_owner_releases():
    import gc
    import threading
    from lv_trans.agent.turn import BatchContinuationPolicy
    events = []

    def stream(*args, **kwargs):
        try:
            events.append('start')
            yield '12345'
            events.append('drained')
            return {'finish_reason': 'length'}
        finally:
            events.append('closed')

    policy = BatchContinuationPolicy(stream_turn=stream, bridge=lambda value: dict(value),
        total_limit=5, round_limit=3, length_limit=2, max_output_tokens=lambda: 19)
    iterator = policy.stream([], threading.Event(), None, turn_budget=9, user_request='request')
    assert next(iterator) == '12345'
    with pytest.raises(StopIteration) as done:
        next(iterator)
    assert done.value.value.assistant == {} and not done.value.value.round_budget_exhausted
    assert policy.emitted == 5 and policy.model_attempts == 1 and events == ['start']
    del iterator, policy
    gc.collect()
    assert events == ['start', 'closed']


def test_batch_continuation_actual_runtime_rejects_next_model_before_second_vi(monkeypatch):
    from lv_trans.agent import runtime
    fixture = _turn_runtime_fixture(monkeypatch, [
        {'content': 'begin', 'finish_reason': 'length'}])
    fixture.core.run_configuration = captured_config(agent_fields={'max_agent_rounds': 1})
    owners = []
    original = runtime.BatchContinuationPolicy

    class Observed(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            owners.append(self)

    monkeypatch.setattr(runtime, 'BatchContinuationPolicy', Observed)
    reports = [{'results': [{'vi_path': 'D:/one.vi', 'ok': True},
                            {'vi_path': 'D:/two.vi', 'ok': True}]}]
    try:
        text = ''.join(fixture.core._stream_batch_reports(
            reports, 'complete original request', fixture.stop, None))
        assert 'begin' in text and '当前 VI 说明未完成' in text and 'VI 2/2' not in text
        assert len(fixture.requests) == 1 and len(owners) == 1
        assert owners[0].model_attempts == 1 and fixture.core.termination.reason.value == 'round_budget'
        assert 'complete original request' in fixture.requests[0][-1]['content']
    finally:
        fixture.core.close_scope()


@pytest.mark.parametrize("module", [
    "lv_trans.application.single_conversion", "lv_trans.application.desktop_conversion",
])
def test_conversion_use_cases_import_without_host_dependencies(module):
    test_neutral_imports_do_not_load_hosts(module)


@pytest.mark.parametrize("accepted", [False, True])
def test_single_use_case_source_gate_orders_real_work_without_new_scope(accepted):
    from lv_trans.application.single_conversion import SingleConversionSteps, SingleConversionUseCase
    work = object()
    calls = []
    def source(value):
        assert value is work
        calls.append("source")
        return accepted
    def step(name):
        def invoke(value):
            assert value is work
            calls.append(name)
        return invoke
    use_case = SingleConversionUseCase(SingleConversionSteps(
        source, step("ir"), step("generation"), step("validation"), step("record"),
    ))
    use_case.run(work)
    assert calls == (["source", "ir", "generation", "validation", "record"] if accepted else ["source"])
    assert use_case.phase == ("finished" if accepted else "source_rejected")


@pytest.mark.parametrize("stage", ["source", "semantic_ir", "generation", "validation", "record"])
@pytest.mark.parametrize("error_type", [RuntimeError, InterruptedError, GeneratorExit])
def test_single_use_case_propagates_same_exception_and_stops_later_work(stage, error_type):
    from lv_trans.application.single_conversion import SingleConversionSteps, SingleConversionUseCase
    phases = ["source", "semantic_ir", "generation", "validation", "record"]
    calls = []
    original = error_type("unchanged")
    def step(name):
        def invoke(work):
            calls.append(name)
            if name == stage:
                raise original
            return True
        return invoke
    use_case = SingleConversionUseCase(SingleConversionSteps(*(step(name) for name in phases)))
    with pytest.raises(error_type) as caught:
        use_case.run(object())
    assert caught.value is original
    assert calls == phases[:phases.index(stage) + 1] and use_case.phase == stage


@pytest.mark.parametrize("emit_c", [False, True])
def test_single_actual_workflow_owns_fresh_work_and_keeps_original_stage_budget(tmp_path, monkeypatch, emit_c):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    pipeline = SingleVIPipeline(output_dir=tmp_path / "out", ai_client=AiClient(AiConfig()), use_ai=False)
    names = ["_prepare_single_source", "_prepare_single_ir", "_generate_single_artifacts",
             "_validate_single_artifacts", "_record_single_result"]
    calls, works = [], []
    for name in names:
        original = getattr(pipeline, name)
        def invoke(work, name=name, original=original):
            calls.append(name)
            if name == names[0]:
                works.append(work)
            assert work is works[-1]
            return original(work)
        monkeypatch.setattr(pipeline, name, invoke)
    for index in range(2):
        vi = tmp_path / ("leaf{}.vi".format(index))
        vi.write_bytes(b"offline source placeholder")
        result = pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False, emit_c=emit_c)
        assert works[-1].result is result and not result.errors
        assert result.registration_facts["graph_qualified"] is False
        assert [row.stage for row in pipeline._application.last_stage_attempts] == (
            ["semantic", "codegen", "review", "codegen", "review", "review"] if emit_c else ["semantic", "codegen", "review"])
        assert result.source_file.endswith(".py")
        if emit_c:
            assert result.validation["artifacts"]["c"]["compile"] != "passed"
    assert works[0] is not works[1] and calls == names * 2
    assert works[0].vi_path != works[1].vi_path


def test_single_source_rejection_does_not_enter_semantic_or_emit_artifacts(tmp_path, monkeypatch):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline import single_vi
    pipeline = single_vi.SingleVIPipeline(output_dir=tmp_path / "out",
                                         ai_client=AiClient(AiConfig()), use_ai=False)
    vi = tmp_path / "leaf.vi"
    vi.write_bytes(b"offline source")
    def unavailable(*args):
        raise OSError("source inaccessible")
    monkeypatch.setattr(single_vi.SourceIdentity, "capture", unavailable)
    monkeypatch.setattr(pipeline, "_prepare_single_ir", lambda work: pytest.fail("source gate bypassed"))
    result = pipeline.run(vi, pseudo="x = 1", export_ir=False)
    assert result.errors == ["source_unavailable: source inaccessible"] and result.steps == []
    assert pipeline._application.last_stage_attempts == ()
    assert not result.source_file
    assert [p.relative_to(tmp_path / "out").as_posix() for p in (tmp_path / "out").rglob("*.py")] == [
        "tests/__init__.py"]


def _candidate_task_plan():
    from lv_trans.application.task_plan import PlanStep, TaskPlan
    digest = "a" * 64
    return TaskPlan("plan", "request", (("source", digest),), digest, (("guide", digest),), digest, (
        PlanStep("inspect", "inspect", "", ("source",), permissions=("read_source",),
                 completed_facts=(("fact", digest),)),
        PlanStep("generate", "generate", "c", ("source",), ("inspect",), ("generate_c",)),
    ))


def test_task_plan_candidate_roundtrip_is_frozen_credential_free_and_neutral():
    from dataclasses import FrozenInstanceError
    from lv_trans.application.task_plan import TaskPlan
    test_neutral_imports_do_not_load_hosts("lv_trans.application.task_plan")
    plan = _candidate_task_plan()
    assert TaskPlan.from_json(plan.to_json()) == plan
    payload = plan.to_dict()
    payload["steps"][0]["sources"].append("changed")
    assert plan.steps[0].sources == ("source",)
    assert not any(key in plan.to_json() for key in ("credential", "api_key", "base_url", "prompt"))
    with pytest.raises(FrozenInstanceError):
        plan.steps = ()


@pytest.mark.parametrize("damage", ["credential", "version", "bool_version", "unknown_step",
                                  "unknown_dependency", "cycle", "unknown_source", "target"])
def test_task_plan_candidate_rejects_unknown_or_inconsistent_persistent_protocol(damage):
    from lv_trans.application.task_plan import TaskPlan
    from lv_trans.contracts.errors import InternalContractError
    payload = _candidate_task_plan().to_dict()
    if damage == "credential":
        payload["api_key"] = "forbidden"
    elif damage == "version":
        payload["version"] = 2
    elif damage == "bool_version":
        payload["version"] = True
    elif damage == "unknown_step":
        payload["steps"][0]["secret"] = "forbidden"
    elif damage == "unknown_dependency":
        payload["steps"][0]["depends_on"] = ["missing"]
    elif damage == "cycle":
        payload["steps"][0]["depends_on"] = ["generate"]
    elif damage == "unknown_source":
        payload["steps"][0]["sources"] = ["missing"]
    else:
        payload["steps"][1]["target"] = "javascript"
    with pytest.raises(InternalContractError):
        TaskPlan.from_dict(payload)


@pytest.mark.parametrize("text", ['{"version":1,"version":1}', '{"version":NaN}'])
def test_task_plan_candidate_rejects_duplicate_fields_and_non_json_numbers(text):
    from lv_trans.application.task_plan import TaskPlan
    from lv_trans.contracts.errors import InternalContractError
    with pytest.raises(InternalContractError):
        TaskPlan.from_json(text)


@pytest.mark.parametrize("change", ["none", "source", "configuration", "skill", "resource", "pending", "permission", "fact"])
def test_task_plan_resume_revalidates_every_domain_without_granting_authority(change):
    from lv_trans.contracts.budgets import OwnerResourceObservation
    plan = _candidate_task_plan()
    digest, changed = "a" * 64, "b" * 64
    values = dict(sources={"source": digest}, configuration_sha256=digest, skills={"guide": digest},
                  resource_identity_sha256=digest,
                  resource_observation=OwnerResourceObservation(True, False, True),
                  permission_check=lambda *a: change != "permission", fact_check=lambda *a: change != "fact")
    if change == "source":
        values["sources"]["source"] = changed
    elif change == "configuration":
        values["configuration_sha256"] = changed
    elif change == "skill":
        values["skills"]["guide"] = changed
    elif change == "resource":
        values["resource_identity_sha256"] = changed
    elif change == "pending":
        values["resource_observation"] = OwnerResourceObservation(True, True, True)
    assessment = plan.assess_resume(**values)
    assert assessment.revalidation_passed is (change == "none")
    assert assessment.execution_authorized is False
    assert bool(assessment.reasons) is (change != "none")


def _finite_task_profile(*, context_chars=6):
    from lv_trans.contracts.budgets import BudgetPolicy, FiniteBudgetProfile
    return FiniteBudgetProfile("test-finite-v1", BudgetPolicy(
        identity="test-accounts-v1", model_call=2, http_attempt=2, stage_attempt=2, tool_call=2, resource=2),
        context_chars)


def test_finite_budget_profile_requires_all_accounts_and_preserves_legacy_json_and_defaults():
    from lv_trans.contracts.budgets import ACCOUNT_KINDS, BudgetPolicy, FiniteBudgetProfile
    from lv_trans.contracts.errors import InternalContractError
    from lv_trans.application.context import TaskLedger
    with pytest.raises(InternalContractError):
        FiniteBudgetProfile("missing", BudgetPolicy(), 1)
    assert all(BudgetPolicy().limit(kind) is None for kind in ACCOUNT_KINDS)
    assert set(BudgetPolicy().to_dict()) == {"identity", "model_call", "http_attempt", "stage_attempt", "tool_call", "resource"}
    profile = _finite_task_profile()
    assert profile.to_dict()["context_unit"] == "estimated_chars_cumulative"
    with pytest.raises(ValueError):
        TaskLedger("one", policy=BudgetPolicy(), finite_profile=profile)
    assert TaskLedger("legacy").measure("context_chars", 1000000)


@pytest.mark.parametrize("kind", ["model_call", "http_attempt", "stage_attempt", "tool_call", "resource"])
def test_finite_budget_root_child_and_repeated_attempts_share_total_accounts(kind):
    from lv_trans.application.context import TaskLedger, BudgetExceeded
    ledger = TaskLedger("finite", finite_profile=_finite_task_profile())
    child = ledger.root.child()
    first, second = ledger.root.begin(kind), child.begin(kind)
    assert ledger.observation()[kind] == 2
    with pytest.raises(BudgetExceeded):
        child.begin(kind)
    ledger.finish(first)
    ledger.finish(second)
    if kind == "resource":
        assert ledger.observation()[kind] == 0
        another = child.begin(kind)
        ledger.finish(another)
    else:
        with pytest.raises(BudgetExceeded):
            ledger.root.begin(kind)


def test_finite_context_total_is_atomic_across_child_cancel_and_retry():
    from lv_trans.application.context import TaskLedger, BudgetExceeded
    ledger = TaskLedger("finite", finite_profile=_finite_task_profile())
    root, child = ledger.root, ledger.root.child()
    assert ledger.measure("context_chars", 4, root, root.epoch())
    assert ledger.measure("context_chars", 2, child, child.epoch())
    with pytest.raises(BudgetExceeded):
        ledger.measure("context_chars", 1, root, root.epoch())
    epoch = child.epoch()
    child.cancel()
    assert ledger.measure("context_chars", 99, child, epoch) is False
    assert ledger.measurements()["context_chars"] == 6


def test_finite_context_cap_is_used_by_actual_runtime_context_preparation(monkeypatch):
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded
    fixture = _turn_runtime_fixture(monkeypatch, [])
    core = fixture.core
    try:
        core._prepare_context([{"role": "user", "content": "owned"}], ())
        measured = core.execution_context.ledger.measurements()["context_chars"]
        assert measured > 0
        context = ExecutionContext(TaskLedger("finite", finite_profile=_finite_task_profile(context_chars=measured)))
        core.execution_context = context
        core._prepare_context([{"role": "user", "content": "owned"}], ())
        core.execution_context = context.child()
        with pytest.raises(BudgetExceeded, match="context_chars"):
            core._prepare_context([{"role": "user", "content": "owned"}], ())
        assert context.ledger.measurements()["context_chars"] == measured and fixture.requests == []
    finally:
        core.close_scope()

def test_task_plan_long_valid_dependency_chain_does_not_use_python_recursion():
    from lv_trans.application.task_plan import PlanStep, TaskPlan
    digest = "a" * 64
    steps = tuple(PlanStep("step{}".format(index), "inspect", "",
                           depends_on=(("step{}".format(index - 1),) if index else ()))
                  for index in range(2000))
    plan = TaskPlan("long-plan", "request", (), digest, (), digest, steps)
    assert len(TaskPlan.from_json(plan.to_json()).steps) == 2000


def test_task_plan_revalidation_rejects_non_boolean_resource_flags():
    from lv_trans.contracts.budgets import OwnerResourceObservation
    from lv_trans.contracts.errors import InternalContractError
    digest = "a" * 64
    with pytest.raises(InternalContractError):
        _candidate_task_plan().assess_resume(
            sources={"source": digest}, configuration_sha256=digest, skills={"guide": digest},
            resource_identity_sha256=digest, resource_observation=OwnerResourceObservation(1, False, True),
            permission_check=lambda *args: True, fact_check=lambda *args: True)


def test_default_request_profile_is_finite_shared_and_keeps_explicit_legacy_policy():
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded
    from lv_trans.contracts.budgets import ACCOUNT_KINDS, default_finite_budget_profile
    profile = default_finite_budget_profile()
    assert [profile.accounts.limit(kind) for kind in ACCOUNT_KINDS] == [5, 5, 26, 2, 1]
    assert profile.context_chars == 83227
    context = ExecutionContext()
    child = context.child()
    assert context.ledger.finite_profile == profile
    assert child.ledger is context.ledger and child.owner_resources is context.owner_resources
    for index in range(5):
        ticket = (context if index % 2 else child).scope.begin("model_call")
        context.ledger.finish(ticket)
    with pytest.raises(BudgetExceeded):
        child.scope.begin("model_call")
    assert context.ledger.observation()["model_call"] == 5
    legacy = TaskLedger("explicit-legacy")
    assert ExecutionContext(legacy).ledger is legacy and legacy.finite_profile is None
    assert all(legacy.policy.limit(kind) is None for kind in ACCOUNT_KINDS)


def test_finite_profile_identity_binds_context_and_existing_snapshot_field():
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import default_finite_budget_profile
    from lv_trans.composition.agent import AgentRuntime
    from lv_trans.desktop_client import ModelSettings
    profile = default_finite_budget_profile()
    first = TaskLedger("first", finite_profile=profile)
    second = TaskLedger("second", finite_profile=replace(profile, context_chars=profile.context_chars + 1))
    assert first.budget_identity != second.budget_identity
    assert first.budget_identity.startswith(profile.identity + ":")
    assert len(first.budget_identity.rsplit(":", 1)[1]) == 64
    client = AgentRuntime(ModelSettings(api_key="synthetic-only"),
                          run_configuration=captured_config(api_key="synthetic-only"))
    context = ExecutionContext(first)
    try:
        client._capture_task_snapshot(context)
        assert context.snapshot.budget_policy_identity == first.budget_identity
        assert context.snapshot.to_dict()["budget_policy_identity"] == first.budget_identity
        assert set(context.snapshot.to_dict()) == {
            "request_id", "run_id", "generation", "configuration", "skill_hashes",
            "approved_paths", "approved_folders", "capabilities", "policy_revision",
            "model_profile", "budget_policy_identity"}
    finally:
        client.close_scope()


def test_context_preparation_credit_is_per_thread_and_failure_does_not_reuse_it():
    import threading
    from dataclasses import replace
    from lv_trans.application.context import ExecutionContext, TaskLedger, BudgetExceeded
    from lv_trans.contracts.budgets import default_finite_budget_profile
    context = ExecutionContext(TaskLedger("atomic-preparation", finite_profile=replace(
        default_finite_budget_profile(), context_chars=19)))
    barrier = threading.Barrier(2)
    outcomes = []
    def prepare():
        try:
            with context.preparing_context():
                barrier.wait(timeout=2)
                context.measure_context(10)
                context.measure_context(10)
            outcomes.append("accepted")
        except BudgetExceeded:
            outcomes.append("rejected")
    workers = [threading.Thread(target=prepare) for unused in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=3)
    assert all(not worker.is_alive() for worker in workers)
    assert sorted(outcomes) == ["accepted", "rejected"]
    assert context.ledger.measurements()["context_chars"] == 10
    with pytest.raises(ValueError, match="prepare failed"):
        with context.preparing_context():
            context.measure_context(4)
            raise ValueError("prepare failed")
    with context.preparing_context():
        context.measure_context(4)
    assert context.ledger.measurements()["context_chars"] == 18
    with pytest.raises(BudgetExceeded):
        with context.preparing_context():
            context.measure_context(2)


def test_canceled_context_preparation_cannot_consume_or_refund_root_budget():
    from lv_trans.application.context import ExecutionContext
    context = ExecutionContext()
    child = context.child()
    assert context.measure_context(10)
    child.cancel()
    assert child.measure_context(99) is False
    assert context.ledger.measurements()["context_chars"] == 10


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("shape", ["reversed", "partial", "missing-in-one-child"])
def test_nested_conversion_checks_merge_by_kind_and_keep_missing_unknown(target, shape):
    from types import SimpleNamespace
    from lv_trans.composition.conversion import project_single_outcome
    from lv_trans.contracts.conversion import (
        CheckObservation, ConversionOptions, ConversionOutcome, ConversionRequest,
        INTERNAL_SCHEMA, PolicyRef, SourceSelection, TargetResult,
    )
    from lv_trans.contracts.targets import TargetLanguage
    language = TargetLanguage(target)
    request = ConversionRequest(INTERNAL_SCHEMA, "nested-result", SourceSelection("single", ("one.vi",)),
        (language,), ConversionOptions(target=language), PolicyRef("legacy-cli", "test", None), "generate")
    full = tuple(CheckObservation(kind, state, None) for kind, state in (
        ("equivalence", "not_implemented"), ("compile", "not_run"),
        ("execute", "failed"), ("syntax", "passed")))
    partial = (CheckObservation("syntax", "passed", None),)
    sequences = [full] if shape == "reversed" else [partial] if shape == "partial" else [tuple(reversed(full)), ()]
    children = tuple(ConversionOutcome(INTERNAL_SCHEMA, request.request_id,
        (TargetResult(language, "degraded", checks),), (), (), ()) for checks in sequences)
    value = SimpleNamespace(validation={}, errors=[], warnings=[])
    outcome = project_single_outcome(request, value, (), children)
    checks = {check.kind: check.state for check in outcome.targets[0].checks}
    assert checks["syntax"] == ("not_run" if shape == "missing-in-one-child" else "passed")
    assert checks["execute"] == ("failed" if shape != "partial" else "not_run")
    assert checks["compile"] == "not_run"
    assert checks["equivalence"] == ("not_implemented" if shape != "partial" else "not_run")
    assert not outcome.candidates


@pytest.mark.parametrize("projector", ["single", "combined", "validation-summary"])
def test_nested_conversion_diagnostics_are_retained_once_in_first_seen_order(projector):
    from types import SimpleNamespace
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import (
        ConversionOptions, ConversionOutcome, ConversionRequest, INTERNAL_SCHEMA,
        PolicyRef, SourceSelection, TargetResult,
    )
    from lv_trans.contracts.errors import DomainDiagnostic
    from lv_trans.contracts.targets import TargetLanguage
    target = TargetLanguage.PYTHON
    request = ConversionRequest(INTERNAL_SCHEMA, "diagnostic-result",
        SourceSelection("single", ("one.vi",)), (target,), ConversionOptions(),
        PolicyRef("legacy-cli", "test", None), "generate")
    first = DomainDiagnostic("dependency_unavailable", "semantic", "dependency",
        "not_retryable", "unknown", "dependency_unavailable")
    second = DomainDiagnostic("resource_pending", "codegen", "dependency",
        "unknown", "pending", "resource_pending", (("count", 1),))
    child = ConversionOutcome(INTERNAL_SCHEMA, request.request_id,
        (TargetResult(target, "degraded", ()),), (), (first, second, first), ())
    if projector == "single":
        value = SimpleNamespace(validation={}, errors=[], warnings=[])
        observe = conversion.project_single_outcome
    elif projector == "combined":
        value = SimpleNamespace(batch=None)
        observe = conversion.project_combined_outcome
    else:
        value = {"samples": []}
        observe = conversion.project_validation_summary_outcome
    outcome = observe(request, value, (), (child, child))
    assert tuple(item for item in outcome.diagnostics if item.code != "unsupported_internal_projection") == (first, second)
    assert len(outcome.diagnostics) == (2 if projector == "single" else 3)
    assert not outcome.candidates


def test_nested_conversion_ignores_diagnostics_from_an_unrequested_target():
    from types import SimpleNamespace
    from lv_trans.composition.conversion import project_single_outcome
    from lv_trans.contracts.conversion import (
        ConversionOptions, ConversionOutcome, ConversionRequest, INTERNAL_SCHEMA,
        PolicyRef, SourceSelection, TargetResult,
    )
    from lv_trans.contracts.errors import DomainDiagnostic
    from lv_trans.contracts.targets import TargetLanguage
    request = ConversionRequest(INTERNAL_SCHEMA, "target-scope",
        SourceSelection("single", ("one.vi",)), (TargetLanguage.C,),
        ConversionOptions(target=TargetLanguage.C), PolicyRef("legacy-cli", "test", None), "generate")
    diagnostic = DomainDiagnostic("python_only", "codegen", "conversion",
        "unknown", "unknown", "python_only")
    child = ConversionOutcome(INTERNAL_SCHEMA, request.request_id,
        (TargetResult(TargetLanguage.PYTHON, "failed", ()),), (), (diagnostic,), ())
    outcome = project_single_outcome(request, SimpleNamespace(validation={}, errors=[], warnings=[]), (), (child,))
    assert outcome.diagnostics == ()
    assert outcome.targets[0].status == "not_implemented"


@pytest.mark.parametrize("name", [
    "inspect_vi", "convert_vi", "inspect_vi_folder", "read_vi_section",
    "convert_vi_folder", "inspect_vi_batch", "convert_vi_batch",
])
@pytest.mark.parametrize("kind", ["normal", "failure", "canceled", "budget", "malformed"])
def test_tool_result_contract_seven_dispatch_profiles_preserve_wire_and_real_status(name, kind):
    from lv_trans.agent.tool_results import decode_tool_result
    from lv_trans.agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME
    from lv_trans.workbench.tool_results import normalize_tool_status

    proof = {"target": "python", "generated": True, "source_file": "not-opened.py",
             "contract": "passed", "lowering": "passed", "syntax": "passed"}
    raw = {"tool": name, "ok": True, "extension": {"allowed": True, "passed": True}}
    if name.startswith("convert"):
        raw.update(target="python", requested_target_status="succeeded", requested_artifact=proof)
    if name == "read_vi_section":
        raw.update(total_chars=80, section_text="", offset=80, next_offset=80, eof=True)
    if name.endswith(("_folder", "_batch")):
        member = {"ok": True}
        if name.startswith("convert"):
            member.update(target="python", requested_target_status="succeeded", requested_artifact=proof)
            raw.pop("requested_artifact")
            raw.pop("requested_target_status")
        raw.update(results=[member], processed_files=103, total_files=103,
                   succeeded=103, failed=0, omitted_from_response=102)
    expected = "succeeded"
    if kind == "failure":
        raw.update(ok=False, errors=["original failure"])
        expected = "failed"
    elif kind == "canceled":
        raw.update(ok=False, errors=["failure still retained"], canceled=True)
        expected = "canceled"
    elif kind == "budget":
        raw = {"tool": name, "ok": True, "skipped_due_to_budget": True}
        expected = "degraded"
    elif kind == "malformed":
        raw["results"] = "not a list"
        expected = "failed"
    original = json.dumps(raw, ensure_ascii=False)
    view = decode_tool_result(name, raw)
    assert view.raw is raw and view.operation_status == expected
    assert view.profile == TOOL_DEFINITIONS_BY_NAME[name].result_profile
    assert normalize_tool_status(name, raw) == expected
    assert bool(view.schema_issues) is (kind == "malformed")
    assert json.dumps(raw, ensure_ascii=False) == original
    if kind == "budget":
        assert view.disposition == "budget_skipped" and not view.adapter_called


def test_inspect_vi_compact_preview_fields_preserve_success_status():
    from lv_trans.agent.tool_results import decode_tool_result
    from lv_trans.workbench.tool_results import adapt_tool_result, normalize_tool_status

    result = {
        "tool": "inspect_vi", "ok": True, "degraded": False, "errors": [],
        "pseudo_code": {"chars": 1014, "preview": "from viscriptpy import *"},
        "pseudo_outline": [{"k": "control", "n": "Array of Strings", "o": 217}],
        "pseudo_total_chars": 1014,
        "subvi_info": {"chars": 455, "preview": "#Description#"},
        "logic_tree": {"logic_tree_file": "C:/output/tree.json"},
    }
    view = decode_tool_result("inspect_vi", result)
    assert view.schema_issues == ()
    assert view.operation_status == "succeeded"
    assert normalize_tool_status("inspect_vi", result) == "succeeded"
    adapted = adapt_tool_result("inspect_vi", result, output_root="C:/output")
    assert adapted.status == "succeeded"
    assert len(adapted.artifacts) == 1
    assert adapted.artifacts[0].backend_path == "C:/output/tree.json"

    result["pseudo_outline"] = True
    assert decode_tool_result("inspect_vi", result).operation_status == "failed"


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("missing", ["generated", "source_file", "header_file",
                                    "contract", "lowering", "compile_or_syntax", "runtime", "behavior"])
def test_tool_result_contract_retains_complete_target_proof_requirements(target, missing):
    from lv_trans.agent.tool_results import decode_tool_result
    artifact = {"target": target, "generated": True, "source_file": "x." + ("py" if target == "python" else "c"),
                "header_file": "x.h", "contract": {"status": "passed"},
                "lowering": "passed", "syntax": True, "compile": "passed",
                "runtime": "passed", "behavior": "passed", "require_runtime": True, "require_behavior": True}
    if missing == "header_file" and target == "python":
        artifact.pop("header_file")
        expected = "succeeded"
    else:
        field = ("syntax" if target == "python" else "compile") if missing == "compile_or_syntax" else missing
        artifact.pop(field)
        expected = "failed" if missing in ("generated", "source_file", "header_file") else "degraded"
    raw = {"ok": True, "target": target, "requested_target_status": "succeeded",
           "requested_artifact": artifact, "allowed": True}
    assert decode_tool_result("convert_vi", raw).operation_status == expected


def test_tool_result_contract_does_not_copy_extensions_or_let_wire_choose_profile():
    from lv_trans.agent.tool_results import decode_tool_result
    class Extension:
        def __deepcopy__(self, memo):
            raise AssertionError("opaque extension was copied")
    marker = Extension()
    artifact = {"target": "python", "generated": True, "source_file": "x.py",
                "contract": "passed", "lowering": "passed", "syntax": "passed", "extension": marker}
    raw = {"tool": "inspect_vi", "version": "caller-claims-a-new-profile", "ok": True,
           "target": "python", "requested_target_status": "succeeded", "requested_artifact": artifact}
    view = decode_tool_result("convert_vi", raw)
    assert view.operation_status == "succeeded" and view.raw is raw
    assert view.profile == "convert_vi-result-v1" and artifact["extension"] is marker
    root_claim = {"ok": True, "target": "python", "requested_target_status": "published",
                  "delivery": {"schema": "published-delivery-report-v1", "status": "completed",
                               "delivery_status": "published", "units": [], "artifact_ids": []},
                  "allowed": True, "passed": True}
    assert decode_tool_result("convert_vi", root_claim).operation_status == "failed"


def test_tool_result_contract_section_eof_empty_source_and_session_facts_are_separate():
    from lv_trans.agent.tool_results import decode_tool_result, session_instability_reason
    from lv_trans.agent.runtime import labview_instability_reason
    eof = {"ok": True, "total_chars": 20, "section_text": "", "offset": 20, "next_offset": 20, "eof": True}
    assert decode_tool_result("read_vi_section", eof).operation_status == "succeeded"
    empty = dict(eof, total_chars=0, offset=0, next_offset=0)
    assert decode_tool_result("read_vi_section", empty).operation_status == "failed"
    result = {"ok": False, "diagnostics": [{"session_valid": False}], "terminal_failure": True}
    view = decode_tool_result("inspect_vi", result)
    assert view.session_invalid and view.terminal_failure and not view.canceled
    assert session_instability_reason(result) == labview_instability_reason(result)
    reused = decode_tool_result("inspect_vi", result, origin="reused")
    assert not reused.terminal_failure and not reused.adapter_called


def test_tool_result_contract_is_consumed_by_actual_dispatch_round_and_policy_instance():
    from types import SimpleNamespace
    from lv_trans.agent.tools import ToolDispatcher
    from lv_trans.agent.ports import CallableToolExecutor
    from lv_trans.agent.tool_definitions import TOOL_DEFINITIONS_BY_NAME
    from lv_trans.agent.policy import DesktopActionPolicy, ActionDecision
    class CustomPolicy(DesktopActionPolicy):
        READ_ONLY_TOOLS = frozenset()
        WRITE_TOOLS = frozenset()
        def decision_for(self, name):
            self.observed = name
            return ActionDecision.DENY
    policy = CustomPolicy()
    definition = TOOL_DEFINITIONS_BY_NAME["inspect_vi"]
    assert definition.action_decision(policy) is ActionDecision.DENY and policy.observed == "inspect_vi"
    assert definition.phase_allows(None) and not definition.phase_allows(set())
    schema = definition.result_schema()
    schema["properties"]["ok"]["type"] = "string"
    assert definition.result_schema()["properties"]["ok"]["type"] == "boolean"
    raw = {"ok": True, "results": "malformed"}
    dispatcher = ToolDispatcher(SimpleNamespace(), mode="auto", target="python",
                                executor=CallableToolExecutor(lambda name, args: raw))
    assert dispatcher.execute("inspect_vi", {"vi_path": "owned.vi"}) is raw
    assert dispatcher.last_result.raw is raw and dispatcher.last_result.operation_status == "failed"
    fixture = _turn_tool_fixture([{"ok": True, "terminal_failure": True}])
    owner = fixture.round
    owner.begin_model_phase()
    owner.execute_model_call("inspect_vi", {"vi_path": "owned.vi"},
                             exposed_tools=lambda: {"inspect_vi"}, call_limit=1)
    assert owner.last_result.terminal_failure and owner.state.terminal_failure_seen
    owner.execute_model_call("inspect_vi", {"vi_path": "owned.vi"},
                             exposed_tools=lambda: set(), call_limit=0)
    assert owner.last_result.disposition == "reused" and not owner.last_result.terminal_failure
    assert len(fixture.calls) == 1 and owner.state.model_calls == 1
    skipped = owner.execute_model_call("inspect_vi", {"vi_path": "other.vi"},
                                     exposed_tools=lambda: set(), call_limit=0)
    assert skipped.result["ok"] is True and owner.last_result.operation_status == "degraded"
    assert owner.last_result.disposition == "budget_skipped" and len(fixture.calls) == 1

def test_tool_result_contract_actual_model_circuit_never_claims_adapter_called():
    fixture = _turn_tool_fixture()
    fixture.notices.append("Authentication")
    owner = fixture.round
    owner.begin_model_phase()
    decision = owner.execute_model_call("inspect_vi", {"vi_path": "owned.vi"},
                                       exposed_tools=lambda: {"inspect_vi"}, call_limit=1)
    assert decision.result["labview_circuit_open"] and fixture.calls == []
    assert owner.last_result.disposition == "circuit_blocked"
    assert not owner.last_result.adapter_called and owner.last_result.operation_status == "failed"
    assert owner.state.model_calls == 1  # Existing model attempt accounting is retained.
    assert [row[0] for row in fixture.events] == ["start", "done"]
