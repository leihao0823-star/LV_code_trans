"""Concrete configuration compatibility, provenance and acceptance regressions."""
from __future__ import annotations

import json
import threading
from dataclasses import FrozenInstanceError, asdict, fields
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.contract
CANARY = "SYNTHETIC-CONFIG-CREDENTIAL-NOT-A-REAL-KEY"


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _outcome(call):
    try:
        return ("value", asdict(call()))
    except Exception as error:
        return ("error", type(error).__name__, str(error), getattr(error, "code", None))


@pytest.fixture
def domains(tmp_path, monkeypatch, request):
    import lv_trans.conversion_config as options
    import lv_trans.ai.client as ai
    import lv_trans.llm.model_settings as chat

    current = {"options": options, "ai": ai, "chat": chat}
    before = getattr(request.config, "_configuration_before_modules", {})
    package = tmp_path / "package"
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    for key in ("LV_TRANS_TARGET", "LV_TRANS_OUTPUT", "LV_TRANS_MODE",
                "LV_TRANS_AI_API_KEY", "LV_TRANS_AI_BASE_URL", "LV_TRANS_AI_MODEL",
                "LV_TRANS_AI_PROTOCOL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                "ANTHROPIC_MODEL"):
        monkeypatch.delenv(key, raising=False)
    for domain, relative in (("options", "lv_trans/conversion_config.py"),
                             ("ai", "lv_trans/ai/client.py"),
                             ("chat", "lv_trans/llm/model_settings.py")):
        file = package / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        for module in (current[domain], before.get(domain)):
            if module is not None:
                monkeypatch.setattr(module, "__file__", str(file))
    authorized = getattr(request.config, "_configuration_service_ai_loader", None)
    if authorized is not None:
        monkeypatch.setattr(ai.AiConfig, "load", classmethod(authorized))

    def modules(domain):
        return ([before[domain]] if domain in before else []) + [current[domain]]

    return SimpleNamespace(current=current, before=before, modules=modules,
                           package=package, working=working, temp=tmp_path)


@pytest.mark.parametrize("selection", ["explicit", "cwd", "package", "environment"])
def test_conversion_selected_source_and_cli_capture(domains, monkeypatch, selection):
    from lv_trans.configuration import ConfigurationService
    env = {"LV_TRANS_TARGET": "c", "LV_TRANS_MODE": "ci", "LV_TRANS_OUTPUT": "env-out"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    payload = {"target": "python", "output_dir": "file-out", "top_callees": 7}
    selected = None
    if selection == "explicit":
        selected = _write(domains.temp / "explicit.json", payload)
        _write(domains.working / "config/conversion.json", {"target": "c"})
    elif selection == "cwd":
        _write(domains.working / "config/conversion.json", payload)
        _write(domains.package / "config/conversion.json", {"target": "c"})
    elif selection == "package":
        _write(domains.package / "config/conversion.json", payload)
    results = []
    current = None
    for module in domains.modules("options"):
        configuration = module.ConversionConfig.load(selected)
        configuration.merge_cli(force=False, top_callees=0)
        options = configuration.to_options()
        results.append(asdict(options))
        if module is domains.current["options"]:
            current = options
    assert all(row == results[0] for row in results)
    assert current.target.value == ("c" if selection == "environment" else "python")
    assert current.top_callees == 0 and current.force is False
    assert len(fields(current)) == 11 and len(current.to_dict()) == 11
    origin = ConfigurationService.resolution(current)
    sources = {item.field: item for item in origin.sources}
    assert sources["target"].kind == ("environment" if selection == "environment" else "file")
    assert sources["top_callees"].kind == "cli"
    assert [item.kind for item in origin.trace if item.field == "top_callees"][-1] == "cli"
    assert all(item.revision is None for item in origin.trace)


@pytest.mark.parametrize("invalid", [
    {"unknown": 1}, {"use_ai": "false"}, {"recursive": 1}, {"top_callees": None},
    {"max_retries": 0}, {"max_retries": True}, [], None,
])
def test_conversion_invalid_source_stops_without_fallback(domains, invalid):
    target = _write(domains.temp / "selected.json", invalid)
    _write(domains.working / "config/conversion.json", {"target": "c"})
    results = [_outcome(lambda module=module: module.ConversionConfig.load(target))
               for module in domains.modules("options")]
    assert all(row == results[0] for row in results)
    assert results[0][0] == "error"


def test_conversion_merge_failure_is_atomic_and_mutation_drops_old_origin(domains):
    from lv_trans.configuration import ConfigurationService
    path = _write(domains.temp / "options.json", {"target": "python"})
    config = domains.current["options"].ConversionConfig.load(path)
    before = dict(config.__dict__)
    with pytest.raises(ValueError):
        config.merge_cli(force=True, max_retries=0)
    assert config.__dict__ == before
    frozen = config.to_options()
    config.force = True
    changed = config.to_options()
    assert frozen.force is False and changed.force is True
    assert all(item.kind == "provided" for item in ConfigurationService.resolution(changed).sources)


AI_CASES = (
    ("flat", {"enabled": True, "api_key": CANARY, "model": "file-model"}, {}, "file-model", "openai"),
    ("unknown", {"unknown": 3, "model": "file-model"}, {}, "file-model", "openai"),
    ("nested", {"env": {"ANTHROPIC_AUTH_TOKEN": CANARY,
                       "ANTHROPIC_MODEL": "glm-fixture"}}, {}, "glm-fixture", "anthropic"),
    ("overlay", {"model": "flat", "env": {"ANTHROPIC_MODEL": "nested"}},
     {"ANTHROPIC_MODEL": "env-model", "LV_TRANS_AI_MODEL": "last",
      "LV_TRANS_AI_PROTOCOL": " OPENAI "}, "last", "openai"),
    ("anthropic-no-file", None, {"ANTHROPIC_AUTH_TOKEN": CANARY}, "glm-5.2", "anthropic"),
    ("key-no-file", None, {"LV_TRANS_AI_API_KEY": CANARY,
                          "LV_TRANS_AI_MODEL": "ignored-without-file"}, "gpt-4o-mini", "openai"),
    ("model-only-no-file", None, {"ANTHROPIC_MODEL": "ignored"}, "gpt-4o-mini", "openai"),
    ("missing-explicit", {"model": "fallback"}, {}, "fallback", "openai"),
)


@pytest.mark.parametrize("name,payload,environment,model,protocol", AI_CASES)
def test_conversion_ai_compatibility_and_exact_overlay(domains, monkeypatch, name,
                                                       payload, environment, model, protocol):
    from lv_trans.configuration import ConfigurationService
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    if payload is not None:
        _write(domains.working / "ai_config.json", payload)
    path = domains.temp / "missing.json" if name == "missing-explicit" else None
    results = []
    current = None
    for module in domains.modules("ai"):
        config = module.AiConfig.load(path)
        results.append(asdict(config))
        if module is domains.current["ai"]:
            current = config
    assert all(row == results[0] for row in results)
    assert current.model == model and current.api_protocol == protocol
    resolution = ConfigurationService.resolution(current)
    rendered = repr(resolution) + json.dumps(resolution.to_dict())
    assert CANARY not in rendered and "api_key" not in {item.field for item in resolution.sources}
    assert all(item.revision is None for item in resolution.sources)
    if name == "overlay":
        trail = [item for item in resolution.trace if item.field == "model"]
        assert [item.kind for item in trail] == ["file", "file", "environment", "environment"]


def test_conversion_ai_malformed_selected_json_does_not_fall_back(domains):
    bad = domains.working / "ai_config.json"
    bad.write_text("{malformed", encoding="utf-8")
    _write(domains.working / "config/ai_config.json", {"model": "must-not-use"})
    outcomes = [_outcome(module.AiConfig.load) for module in domains.modules("ai")]
    assert all(row == outcomes[0] for row in outcomes)
    assert outcomes[0][0] == "error"


@pytest.mark.parametrize("requested,key", [(False, CANARY), (None, ""), (True, CANARY)])
def test_first_ai_policy_keeps_other_field_origins_and_old_lease(domains, requested, key):
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.configuration import ConfigurationService
    module = domains.current["ai"]
    config = module.AiConfig.load(_write(domains.temp / "ai.json", {
        "enabled": True, "api_key": key, "model": "file-model",
    }))
    runtime = resolve_ai_runtime(module.AiClient(config), use_ai=requested)
    origin = ConfigurationService.resolution(runtime.client._bound_profile)
    sources = {item.field: item for item in origin.sources}
    assert sources["model"].kind == "file"
    assert sources["enabled"].kind == "derived" and sources["enabled"].name == "request-policy"
    assert [item.kind for item in origin.trace if item.field == "enabled"] == ["file", "derived"]
    assert runtime.effective is bool(key and requested is not False)
    second = resolve_ai_runtime(runtime.client, use_ai=False)
    assert second.client._bound_profile._lease is runtime.client._bound_profile._lease
    assert second.client._bound_profile.enabled is False


@pytest.mark.parametrize("value", [None, 123, {"raw": [1]}, float("nan")])
def test_raw_ai_capture_adds_no_legacy_attribute_or_serialization_calls(value):
    from lv_trans.configuration import ConfigurationService
    from lv_trans.llm.conversion_profile import ConversionProfile

    class Raw:
        def __init__(self):
            self.reads = []
        def __getattr__(self, name):
            self.reads.append(name)
            return {"enabled": True, "base_url": value, "model": "fixture",
                    "timeout_seconds": 3, "api_protocol": "openai",
                    "provider_hint": "fixture", "api_key": CANARY}[name]
    old, new = Raw(), Raw()
    before = ConversionProfile(old)
    after = ConfigurationService.capture_conversion_ai(new)
    assert new.reads == old.reads
    assert after.api_key == before.api_key == CANARY
    if type(value) in (dict, float):
        assert ConfigurationService.resolution(after).fingerprint is None


@pytest.mark.parametrize("url", ["https://user:private@host/path", "https://host/path?key=private",
                               "https://host/path#private", "//user:private@host/path",
                               "host/path?key=private", "relative#private", "https://host/path?"])
def test_secret_bearing_legacy_url_never_enters_origin_fingerprint(url):
    from lv_trans.ai.client import AiConfig
    from lv_trans.configuration import ConfigurationService
    profile = ConfigurationService.capture_conversion_ai(AiConfig(
        enabled=True, api_key=CANARY, base_url=url))
    origin = ConfigurationService.resolution(profile)
    assert origin.fingerprint is None
    rendered = repr(origin) + json.dumps(origin.to_dict())
    assert CANARY not in rendered and "private" not in rendered


def test_ai_mutated_loaded_object_is_provided_and_existing_capture_stays_frozen(domains):
    from lv_trans.configuration import ConfigurationService
    module = domains.current["ai"]
    config = module.AiConfig.load(_write(domains.temp / "ai.json", {"model": "first"}))
    first = ConfigurationService.capture_conversion_ai(config)
    config.model = "second"
    second = ConfigurationService.capture_conversion_ai(config)
    assert first.model == "first" and second.model == "second"
    assert all(item.kind == "provided" for item in ConfigurationService.resolution(second).sources)
    with pytest.raises(FrozenInstanceError):
        ConfigurationService.resolution(first).policy = "changed"


@pytest.mark.parametrize("case", ["missing", "bad-json", "valid", "decrypt-fails"])
def test_legacy_chat_loader_preserves_fallback_and_public_fields(domains, monkeypatch, case):
    path = domains.temp / "chat/settings.json"
    if case == "bad-json":
        path.parent.mkdir(parents=True)
        path.write_text("{bad", encoding="utf-8")
    elif case != "missing":
        _write(path, {"provider": "GLM", "model": "glm-5.2", "api_key_encrypted": "fixture-blob"})
    results, calls = [], []
    for module in domains.modules("chat"):
        log = []
        def unprotect(value):
            log.append(("unprotect", value))
            if case == "decrypt-fails":
                raise ValueError("fixture decryption failure")
            return CANARY
        store = SimpleNamespace(get_api_key=lambda provider, url: log.append(("store", provider, url)) or CANARY)
        with monkeypatch.context() as patch:
            patch.setattr(module, "unprotect_secret", unprotect)
            config = module.ModelSettings.load(directory=path.parent, secret_store=store)
            results.append(asdict(config))
            calls.append(log)
    assert all(row == results[0] for row in results)
    assert all(row == calls[0] for row in calls)
    assert results[-1]["api_key"] == CANARY and len(results[-1]) == 16


def test_chat_helper_replacement_during_load_keeps_original_call_stage(domains, monkeypatch):
    path = _write(domains.temp / "chat/settings.json", {"api_key_encrypted": "fixture-blob"})
    results, logs = [], []
    for module in domains.modules("chat"):
        log = []
        old_mode = module.AgentMode
        class ChangedMode:
            @staticmethod
            def parse(value):
                log.append("late-mode")
                return SimpleNamespace(value="plan")
        with monkeypatch.context() as patch:
            # Replacement must use this context so each oracle sees an independent module.
            def injected(value):
                log.append("unprotect")
                patch.setattr(module, "get_secret_store", lambda: SimpleNamespace(
                    get_api_key=lambda provider, url: log.append("late-secret") or CANARY))
                patch.setattr(module, "AgentMode", ChangedMode)
                return ""
            patch.setattr(module, "unprotect_secret", injected)
            result = module.ModelSettings.load(directory=path.parent)
            results.append((result.agent_mode, result.api_key))
            logs.append(log)
        assert module.AgentMode is old_mode
    assert all(value == ("plan", CANARY) for value in results)
    assert all(log == ["unprotect", "late-secret", "late-mode"] for log in logs)


@pytest.mark.parametrize("raw_partial", [False, True])
def test_workbench_capture_uses_actual_revisions_and_canonical_dependencies(tmp_path, raw_partial):
    from lv_trans.configuration import ConfigurationService
    from lv_trans.workbench.conversations import ConversationRepository
    from lv_trans.workbench.settings import SettingsService
    from lv_trans.workbench.store import WorkbenchStore

    from contextlib import closing
    with closing(WorkbenchStore(tmp_path / "fixture.db")) as store:
        conversation = ConversationRepository(store).create("capture fixture")
        secret = SimpleNamespace(load=lambda identity: CANARY)
        service = SettingsService(store, secret_store=secret)
        initial = service.capture_run(conversation.id, [])
        origin = ConfigurationService.resolution(initial)
        assert dict(origin.revisions) == {"policy": initial.policy_revision}
        if raw_partial:
            store.transaction(lambda connection: connection.execute(
                "INSERT INTO settings_metadata(scope, revision, metadata_json, updated_at) VALUES (?, ?, ?, ?)",
                ("chat", 1, json.dumps({"provider": "DeepSeek"}), "fixture"),
            ))
        else:
            service.update("chat", 0, {"provider": "DeepSeek"})
        capture = service.capture_run(conversation.id, [])
        origin = ConfigurationService.resolution(capture)
        sources = {item.field: item for item in origin.sources}
        assert dict(origin.revisions) == {"chat": 1, "policy": capture.policy_revision}
        assert sources["chat.model"].kind == "derived"
        assert sources["chat.model"].name == (
            "canonical.chat.provider-default" if raw_partial else "canonical.chat.model")
        assert any(item.field == "chat.provider" and item.kind == "database"
                   and item.revision == 1 for item in origin.trace)
        assert sources["chat.timeout_seconds"].kind == "default"
        assert sources["chat.timeout_seconds"].revision is None
        assert capture.derive_phase("analysis").model_profile is capture.model_profile
        assert CANARY not in repr(origin) + json.dumps(origin.to_dict()) + repr(capture.summary())


def test_conversion_root_and_child_consume_the_same_capture_without_reload(domains, monkeypatch):
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.configuration import ConfigurationService
    from lv_trans.contracts.conversion import SourceSelection
    from lv_trans.contracts.targets import TargetLanguage

    ai = domains.current["ai"]
    config = ai.AiConfig.load(_write(domains.temp / "ai.json", {"model": "root"}))
    runtime = resolve_ai_runtime(ai.AiClient(config), use_ai=False)
    options = domains.current["options"].ConversionConfig.from_dict({"use_ai": False}).to_options()
    root = compose_conversion(ai_runtime=runtime)
    calls = []
    def forbidden(*args, **kwargs):
        pytest.fail("accepted execution reloaded global configuration")
    monkeypatch.setattr(ai.AiConfig, "load", classmethod(forbidden))
    monkeypatch.setattr(domains.current["options"].ConversionConfig, "load", classmethod(forbidden))
    source = SourceSelection("single", ("D:/synthetic/leaf.vi",))
    sentinel = object()
    assert root.execute_legacy(source, (TargetLanguage.PYTHON,), options,
                               lambda targets: calls.append(targets) or sentinel) is sentinel
    child = root.child()
    assert child.execute_legacy(source, (TargetLanguage.PYTHON,), options,
                                lambda targets: calls.append(targets) or sentinel) is sentinel
    assert len(calls) == 2 and child.model_runtime is root.model_runtime is runtime
    assert child.context is root.context and child.last_request.options is root.last_request.options
    assert child.model_runtime.client._bound_profile is runtime.client._bound_profile
    assert ConfigurationService.resolution(child.last_request.options) is not None


def test_workbench_acceptance_lock_binds_one_transaction_and_one_credential(tmp_path):
    from contextlib import closing
    from lv_trans.configuration import ConfigurationService
    from lv_trans.workbench.conversations import ConversationRepository
    from lv_trans.workbench.settings import SettingsService
    from lv_trans.workbench.store import WorkbenchStore

    entered, release, update_started, update_done = (threading.Event() for _ in range(4))
    loads, transactions, captures, errors = [], [], [], []
    class Secrets:
        def load(self, identity):
            loads.append((threading.current_thread().name, identity))
            if threading.current_thread().name == "config-capture":
                entered.set()
                assert release.wait(3), "fixture capture barrier timed out"
            return CANARY if identity.startswith("GLM|") else "SYNTHETIC-SECOND-KEY"
    with closing(WorkbenchStore(tmp_path / "concurrent-fixture.db")) as store:
        conversation = ConversationRepository(store).create("concurrent capture")
        service = SettingsService(store, secret_store=Secrets())
        real_transaction = store.transaction
        def transaction(callback):
            transactions.append(threading.current_thread().name)
            return real_transaction(callback)
        store.transaction = transaction
        def capture():
            try:
                captures.append(service.capture_run(conversation.id, []))
            except BaseException as error:
                errors.append(error)
        def update():
            update_started.set()
            try:
                service.update("chat", 0, {"provider": "DeepSeek"})
            except BaseException as error:
                errors.append(error)
            finally:
                update_done.set()
        first = threading.Thread(target=capture, name="config-capture")
        second = threading.Thread(target=update, name="config-update")
        first.start()
        try:
            assert entered.wait(3), "fixture secret read was not reached"
            second.start()
            assert update_started.wait(3)
            assert not update_done.wait(0.03), "update crossed the captured identity lock"
        finally:
            release.set()
            first.join(3)
            if second.ident is not None:
                second.join(3)
        assert not first.is_alive() and not second.is_alive() and not errors
        assert transactions.count("config-capture") == 1
        captured_loads = [identity for name, identity in loads if name == "config-capture"]
        assert len(captured_loads) == 1 and captured_loads[0].startswith("GLM|")
        assert captures[0].api_key == CANARY and captures[0].chat_fields["provider"] == "GLM"
        assert ConfigurationService.resolution(captures[0]).revisions == (("policy", captures[0].policy_revision),)
        current = service.capture_run(conversation.id, [])
        assert current.chat_fields["provider"] == "DeepSeek" and current.api_key == "SYNTHETIC-SECOND-KEY"
        assert current.chat_revision == 1 and captures[0].chat_revision == 0


@pytest.mark.parametrize("mutation", ["none", "missing-facade", "extra-helper", "wrong-reader", "wrong-mode"])
def test_configuration_profile_requires_exact_read_stack(mutation):
    from scripts.run_config_loader_tests import approved_read_event
    def path_reader():
        pass
    def source_reader():
        pass
    def resolver():
        pass
    def facade():
        pass
    def wrapper():
        pass
    expected = (source_reader.__code__, resolver.__code__, facade.__code__, wrapper.__code__)
    actual = list(expected)
    if mutation == "missing-facade":
        actual.remove(facade.__code__)
    elif mutation == "extra-helper":
        actual.insert(1, wrapper.__code__)
    elif mutation == "wrong-reader":
        actual[0] = facade.__code__
    actual.insert(0, path_reader.__code__)
    frame = None
    for code in reversed(actual):
        frame = SimpleNamespace(f_code=code, f_back=frame)
    args = ("owned-fixture", "w" if mutation == "wrong-mode" else "r", 0)
    assert approved_read_event(args, frame, ("r", 0, (path_reader.__code__,)), expected) is (mutation == "none")


def test_raw_instance_dict_descriptor_is_never_probed_for_metadata():
    from lv_trans.configuration import ConfigurationService
    from lv_trans.llm.conversion_profile import ConversionProfile
    class Raw:
        def __init__(self):
            self.reads = []
        @property
        def __dict__(self):
            raise AssertionError("legacy instance dictionary descriptor was invoked")
        def __getattr__(self, name):
            self.reads.append(name)
            return {"enabled": True, "base_url": "https://fixture.invalid/v1",
                    "model": "fixture", "timeout_seconds": 3, "api_protocol": "openai",
                    "provider_hint": "fixture", "api_key": CANARY}[name]
    before, current = Raw(), Raw()
    old = ConversionProfile(before)
    new = ConfigurationService.capture_conversion_ai(current)
    assert current.reads == before.reads
    assert old.model == new.model == "fixture"
    assert all(item.kind == "provided" for item in ConfigurationService.resolution(new).sources)


@pytest.mark.parametrize("through_file", [False, True])
def test_conversion_metadata_never_adds_raw_dictionary_membership(domains, monkeypatch, through_file):
    outcomes = []
    class Raw(dict):
        def __contains__(self, name):
            raise AssertionError("additional metadata membership")
    for module in domains.modules("options"):
        if through_file:
            path = domains.temp / "raw-map.json"
            path.write_text("fixture parser material", encoding="utf-8")
            with monkeypatch.context() as patch:
                patch.setattr(module, "json", SimpleNamespace(loads=lambda text: Raw(target="python")))
                result = module.ConversionConfig.load(path)
        else:
            result = module.ConversionConfig.from_dict(Raw(target="python"))
        outcomes.append(asdict(result))
    assert all(value == outcomes[0] for value in outcomes)


def test_chat_metadata_preserves_the_raw_mapping_hook_count(domains, monkeypatch):
    path = domains.temp / "raw-chat/settings.json"
    path.parent.mkdir()
    path.write_text("fixture parser material", encoding="utf-8")
    counts, results = [], []
    for module in domains.modules("chat"):
        seen = []
        class Raw(dict):
            def __contains__(self, name):
                seen.append(name)
                return super().__contains__(name)
        with monkeypatch.context() as patch:
            patch.setattr(module, "json", SimpleNamespace(loads=lambda text: Raw(model="glm-5.2")))
            result = module.ModelSettings.load(directory=path.parent, secret_store=SimpleNamespace(
                get_api_key=lambda provider, url: CANARY))
            counts.append(seen)
            results.append(asdict(result))
    assert all(value == results[0] for value in results)
    assert all(value == counts[0] for value in counts)
    assert "provider" not in counts[-1] and "base_url" not in counts[-1]


def test_config_static_declarations_follow_only_exact_environment_ports():
    import ast
    from scripts.check_project_docs import environment_names
    source = (
        "class _ConversionAiSourceAdapter:\n"
        "    @staticmethod\n"
        "    def getenv(name, *default):\n"
        "        return os.environ.get(name, *default)\n"
        "    @staticmethod\n"
        "    def env(name):\n"
        "        return os.environ[name]\n"
    )
    assert environment_names(ast.parse(source), source_path="lv_trans/ai/client.py") == ([], [])
    changed = source.replace("return os.environ.get", "side_effect()\n        return os.environ.get")
    with pytest.raises(ValueError, match="forwarder contract"):
        environment_names(ast.parse(changed), source_path="lv_trans/ai/client.py")
    concrete = (
        "class ConfigurationService:\n"
        "    def load_conversion_ai(adapter):\n"
        "        return adapter.getenv('LV_TRANS_AI_MODEL')\n"
    )
    assert environment_names(ast.parse(concrete), source_path="lv_trans/configuration.py") == (
        ["LV_TRANS_AI_MODEL"], [])
    with pytest.raises(ValueError, match="dynamic environment"):
        environment_names(ast.parse(concrete.replace("'LV_TRANS_AI_MODEL'", "unknown")),
                          source_path="lv_trans/configuration.py")


@pytest.mark.parametrize("location", ["config", "value"])
def test_raw_metaclass_hooks_are_not_added_by_source_metadata(location):
    from lv_trans.configuration import ConfigurationService
    from lv_trans.llm.conversion_profile import ConversionProfile

    def make(log):
        class Meta(type):
            __hash__ = type.__hash__
            def __eq__(cls, other):
                log.append("metaclass-equality")
                raise AssertionError("metadata compared an unknown class by equality")
            def __getattribute__(cls, name):
                if name in ("__module__", "__name__"):
                    log.append("metaclass-" + name)
                return type.__getattribute__(cls, name)
        class Opaque(metaclass=Meta):
            def __deepcopy__(self, memo):
                return self
        class Raw(metaclass=Meta if location == "config" else type):
            def __getattr__(self, name):
                return {"enabled": True, "base_url": "https://fixture.invalid/v1",
                        "model": Opaque() if location == "value" else "fixture",
                        "timeout_seconds": 3, "api_protocol": "openai",
                        "provider_hint": "fixture", "api_key": CANARY}[name]
        return Raw()

    old_calls, new_calls = [], []
    before = ConversionProfile(make(old_calls))
    after = ConfigurationService.capture_conversion_ai(make(new_calls))
    assert new_calls == old_calls
    assert "metaclass-equality" not in new_calls
    assert after.api_key == before.api_key == CANARY
