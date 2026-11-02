"""Domain-specific configuration resolution and first execution capture.

Legacy loaders keep their own explicit compatibility policies. Source records
contain no credential values and are not source, execution or publication proof.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path, PurePath
from types import GetSetDescriptorType, MemberDescriptorType, ModuleType
import sys
from typing import Optional, Tuple
from urllib.parse import urlsplit


OPTION_FIELDS = (
    "target", "output_dir", "recursive", "force", "resume", "max_retries",
    "use_ai", "run_golden", "mode", "deps_first", "top_callees",
)
AI_FIELDS = ("enabled", "base_url", "model", "timeout_seconds", "api_protocol", "provider_hint")
CHAT_FIELDS = (
    "provider", "base_url", "model", "api_protocol", "timeout_seconds", "max_retries",
    "temperature", "max_output_tokens", "max_output_chars", "max_input_chars",
    "thinking_enabled", "show_thinking", "agent_mode", "reasoning_effort", "system_prompt",
)
POLICIES = {
    "conversion-options": "strict-conversion-v1",
    "conversion-ai": "legacy-conversion-ai-v1",
    "chat": "legacy-chat-v1",
    "workbench": "canonical-workbench-v1",
}


@dataclass(frozen=True)
class FieldSource:
    field: str
    kind: str
    name: str = ""
    revision: Optional[int] = None

    def __post_init__(self):
        if type(self.field) is not str or not self.field:
            raise ValueError("A configuration source requires a field")
        if self.kind not in ("default", "file", "environment", "cli", "database",
                             "provided", "derived"):
            raise ValueError("Unknown configuration source")
        if type(self.name) is not str:
            raise ValueError("A configuration source name must be text")
        if self.revision is not None and (type(self.revision) is not int or self.revision < 0):
            raise ValueError("A persisted revision must be a nonnegative integer")
        if self.revision is not None and self.kind != "database":
            raise ValueError("Only a database source has a persisted revision")


@dataclass(frozen=True)
class ConfigurationResolution:
    domain: str
    policy: str
    sources: Tuple[FieldSource, ...]
    revisions: Tuple[Tuple[str, int], ...] = ()
    fingerprint: Optional[str] = None
    trace: Tuple[FieldSource, ...] = ()

    def __post_init__(self):
        if self.domain not in POLICIES or self.policy != POLICIES[self.domain]:
            raise ValueError("Unknown configuration domain policy")
        if type(self.sources) is not tuple or any(type(x) is not FieldSource for x in self.sources):
            raise ValueError("Configuration sources must be immutable")
        if len({x.field for x in self.sources}) != len(self.sources):
            raise ValueError("Duplicate configuration source field")
        if type(self.trace) is not tuple or any(type(x) is not FieldSource for x in self.trace):
            raise ValueError("Configuration source trace must be immutable")
        if not self.trace:
            object.__setattr__(self, "trace", self.sources)
        if type(self.revisions) is not tuple or any(
                type(x) is not tuple or len(x) != 2 or type(x[0]) is not str
                or type(x[1]) is not int or x[1] < 0 for x in self.revisions):
            raise ValueError("Configuration revisions must be immutable actual revisions")

    def to_dict(self):
        return {
            "domain": self.domain, "policy": self.policy,
            "sources": [{"field": x.field, "kind": x.kind, "name": x.name,
                         "revision": x.revision} for x in self.sources],
            "trace": [{"field": x.field, "kind": x.kind, "name": x.name,
                       "revision": x.revision} for x in self.trace],
            "revisions": [list(x) for x in self.revisions],
            "fingerprint": self.fingerprint,
            "fingerprint_kind": "nonsecret-values" if self.fingerprint is not None else "unavailable",
        }


class _Origins(dict):
    """Mutable resolver-local builder; only immutable entries leave this scope."""

    def __init__(self, initial):
        super().__init__(initial)
        self.trace = list(self.values())

    def __setitem__(self, name, value):
        super().__setitem__(name, value)
        self.trace.append(value)



def _path_reference(value):
    # Unknown legacy path-like objects must not gain a new __str__ call.
    if type(value) is type(Path()):
        descriptor = PurePath.__dict__.get("_str")
        if type(descriptor) is MemberDescriptorType:
            try:
                cached = descriptor.__get__(value)
            except AttributeError:
                pass
            else:
                if type(cached) is str:
                    return cached
    return "provided-path"


def _instance_fields(value):
    # Invoke only the actual builtin instance-dict descriptor. A raw object's
    # property named __dict__, or a metaclass override, must never be called.
    mro = type.__dict__["__mro__"].__get__(type(value))
    for base in mro:
        namespace = type.__dict__["__dict__"].__get__(base)
        if "__dict__" not in namespace:
            continue
        descriptor = namespace["__dict__"]
        if type(descriptor) is not GetSetDescriptorType:
            return {}
        try:
            result = descriptor.__get__(value, type(value))
        except (AttributeError, TypeError):
            return {}
        return result if type(result) is dict else {}
    return {}


def _fingerprint(values):
    """Known scalar data only; unsupported/raw objects never gain a new error."""
    from .contracts.targets import TargetLanguage
    from .lowering.mode import ConversionMode

    encoded = {}
    for name, value in values.items():
        if any(type(value) is known for known in (TargetLanguage, ConversionMode)):
            value = value.value
        elif type(value) is type(Path()):
            # Existing typed validation already called str(path). Reuse its
            # stdlib cache without another possibly patched __str__ call.
            descriptor = PurePath.__dict__.get("_str")
            if type(descriptor) is not MemberDescriptorType:
                return None
            try:
                value = descriptor.__get__(value)
            except AttributeError:
                return None
            if type(value) is not str:
                return None
        if not any(type(value) is known for known in (str, int, float, bool, type(None))):
            return None
        if type(value) is float and not math.isfinite(value):
            return None
        if name == "base_url" or type(value) is str and "://" in value:
            if type(value) is not str:
                return None
            try:
                url = urlsplit(value)
                if (name == "base_url" and
                        (url.scheme not in ("http", "https") or not url.hostname
                         or "?" in value or "#" in value)):
                    return None
                if url.username is not None or url.password is not None or url.query or url.fragment:
                    return None
                if name == "base_url":
                    url.port
            except ValueError:
                return None
        encoded[name] = value
    try:
        wire = json.dumps(encoded, ensure_ascii=False, sort_keys=True,
                          allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, UnicodeError):
        return None
    return hashlib.sha256(wire).hexdigest()


def _provided(names):
    return tuple(FieldSource(name, "provided") for name in names)


def _remember(value, domain, sources, *, values=None, revisions=(), trace=()):
    names = OPTION_FIELDS if domain == "conversion-options" else AI_FIELDS if domain == "conversion-ai" else CHAT_FIELDS
    data = _instance_fields(value) if values is None else values
    material = {name: data[name] for name in names if name in data}
    fingerprint = _fingerprint(material) if len(material) == len(names) else None
    resolution = ConfigurationResolution(domain, POLICIES[domain], tuple(sources),
                                        tuple(revisions), fingerprint, tuple(trace))
    data = _instance_fields(value)
    if data:
        dict.__setitem__(data, "_configuration_resolution", resolution)
    return value


def _current_resolution(value, domain, material):
    resolution = ConfigurationService.resolution(value)
    fingerprint = _fingerprint(material)
    if (resolution is not None and resolution.domain == domain
            and fingerprint is not None and resolution.fingerprint == fingerprint):
        return resolution
    return None


def _current_sources(value, domain, material):
    resolution = _current_resolution(value, domain, material)
    return resolution.sources if resolution is not None else _provided(tuple(material))


class ConfigurationService:
    """Concrete domain adapters and captures, without file/global reads at execution."""

    @staticmethod
    def resolution(value):
        resolution = _instance_fields(value).get("_configuration_resolution")
        # ConversionProfile is our own slot-only execution object. Never probe
        # arbitrary legacy descriptors while inspecting metadata.
        module = sys.modules.get("lv_trans.llm.conversion_profile")
        namespace = ModuleType.__getattribute__(module, "__dict__") if type(module) is ModuleType else {}
        if resolution is None and type(value) is namespace.get("ConversionProfile"):
            try:
                resolution = object.__getattribute__(value, "_configuration_resolution")
            except AttributeError:
                pass
        return resolution if type(resolution) is ConfigurationResolution else None

    @staticmethod
    def capture_options(configuration):
        from .contracts.conversion import ConversionOptions
        if type(configuration) is ConversionOptions:
            options = configuration
        else:
            options = ConversionOptions.from_configuration(configuration)
        material = _instance_fields(options)
        resolution = _current_resolution(configuration, "conversion-options",
                                         {name: material[name] for name in OPTION_FIELDS})
        sources = resolution.sources if resolution is not None else _provided(OPTION_FIELDS)
        return _remember(options, "conversion-options", sources,
                         trace=resolution.trace if resolution is not None else sources)

    @staticmethod
    def capture_conversion_ai(config):
        from .llm.conversion_profile import ConversionProfile
        profile = ConversionProfile(config)
        # The existing profile has already copied these exact values; do not
        # reread the mutable public config or reveal its credential for metadata.
        material = object.__getattribute__(profile, "_fields")
        previous = _current_resolution(config, "conversion-ai", material)
        sources = previous.sources if previous is not None else _provided(AI_FIELDS)
        resolution = ConfigurationResolution("conversion-ai", POLICIES["conversion-ai"],
                                             sources, (), _fingerprint(material),
                                             previous.trace if previous is not None else sources)
        profile._configuration_resolution = resolution
        return profile

    @staticmethod
    def apply_conversion_policy(config, effective, *, profile=None):
        """Apply the original enabled assignment, with a truthful policy overlay."""
        data = _instance_fields(config)
        material = {name: data[name] for name in AI_FIELDS if name in data}
        previous = (_current_resolution(config, "conversion-ai", material)
                    if len(material) == len(AI_FIELDS) else None)
        if previous is None and profile is not None:
            previous = (_current_resolution(profile, "conversion-ai", material)
                        if len(material) == len(AI_FIELDS) else None)
        origins = _Origins({item.field: item for item in
                            (previous.sources if previous is not None else _provided(AI_FIELDS))})
        if previous is not None:
            origins.trace = list(previous.trace)
        config.enabled = effective
        origins["enabled"] = FieldSource("enabled", "derived", "request-policy")
        _remember(config, "conversion-ai", tuple(origins[name] for name in AI_FIELDS),
                  trace=tuple(origins.trace))

    @staticmethod
    def capture_chat(settings, *, provenance=None, accepted=None):
        from .contracts.model import FrozenModelProfile
        profile = FrozenModelProfile.from_legacy_settings(settings)
        material = {name: _instance_fields(profile)[name] for name in CHAT_FIELDS}
        if accepted is not None:
            accepted_profile = _instance_fields(accepted).get("model_profile")
            origin = ConfigurationService.resolution(accepted_profile)
            captured_material = _instance_fields(accepted_profile) if accepted_profile is not None else {}
            fingerprint = _fingerprint(material)
            if (origin is not None and origin.domain == "workbench" and fingerprint is not None
                    and fingerprint == _fingerprint({name: captured_material[name] for name in CHAT_FIELDS})):
                object.__setattr__(profile, "_configuration_resolution", origin)
                return profile
        previous = _current_resolution(settings if provenance is None else provenance, "chat", material)
        sources = previous.sources if previous is not None else _provided(CHAT_FIELDS)
        return _remember(profile, "chat", sources,
                         trace=previous.trace if previous is not None else sources)

    @staticmethod
    def capture_workbench(rows, policy, skill_ids, *, capture_type, canonical_chat, canonical_agent,
                          resolve_skills, load_credential):
        chat_revision, chat_raw = rows.get("chat", (0, {}))
        agent_revision, agent_raw = rows.get("agent", (0, {}))
        chat = canonical_chat(chat_raw)
        agent = canonical_agent(agent_raw)
        skills = resolve_skills(skill_ids, agent["enabled_skill_ids"])
        key = load_credential(chat)
        from .llm.defaults import DEFAULT_MODEL_FIELDS, MODEL_EXECUTION_FIELDS
        chat.update({field: chat.get(field, DEFAULT_MODEL_FIELDS[field])
                     for field in MODEL_EXECUTION_FIELDS})
        configuration = capture_type(
            chat_fields=chat, agent_fields=agent, agent_mode=str(policy[0]),
            vi_permission_mode=str(policy[1]), approved_paths=tuple(json.loads(policy[2])),
            approved_folders=tuple(json.loads(policy[3])), skills=skills,
            chat_revision=chat_revision, agent_revision=agent_revision,
            policy_revision=int(policy[4]), api_key=key or "",
        )
        origins = _Origins({})
        for scope, fields, original, revision in (
                ("chat", chat, chat_raw, chat_revision),
                ("agent", agent, agent_raw, agent_revision)):
            for name in sorted(fields):
                field_name = scope + "." + name
                if scope == "chat" and name not in (
                        "provider", "model", "base_url", "protocol", "reasoning_effort",
                        "thinking_enabled") + tuple(MODEL_EXECUTION_FIELDS):
                    continue
                origins[field_name] = FieldSource(field_name,
                    "database" if name in original else "default",
                    scope if name in original else "", revision if name in original else None)
                if scope == "chat" and name in ("provider", "model", "base_url"):
                    if name in original:
                        origins[field_name] = FieldSource(field_name, "derived",
                                                         "canonical.chat." + name)
                    elif name in ("model", "base_url") and "provider" in original:
                        origins[field_name] = FieldSource(field_name, "derived",
                                                         "canonical.chat.provider-default")
        for name in ("agent_mode", "vi_permission_mode", "approved_paths", "approved_folders"):
            field_name = "policy." + name
            origins[field_name] = FieldSource(field_name, "database", "conversation", int(policy[4]))
        origins["run.skills"] = FieldSource("run.skills", "provided", "selected_skill_ids")
        revisions = tuple((name, rows[name][0]) for name in ("chat", "agent") if name in rows)
        resolution = ConfigurationResolution("workbench", POLICIES["workbench"],
            tuple(origins.values()), revisions + (("policy", int(policy[4])),),
            None, tuple(origins.trace))
        object.__setattr__(configuration, "_configuration_resolution", resolution)
        object.__setattr__(configuration.model_profile, "_configuration_resolution", resolution)
        return configuration

    @staticmethod
    def parse_conversion(cls, data):
        from . import conversion_config as legacy
        from .contracts.errors import ConversionConfigError

        if not isinstance(data, dict):
            raise ConversionConfigError("conversion config must be an object", code="object_required")
        names = {item.name for item in legacy.fields(cls)}
        if any(name not in names for name in data):
            raise ConversionConfigError("conversion config contains an unknown field", code="unknown_field")
        values = dict(data)
        for name in ("target", "mode", "output_dir", "max_retries", "top_callees"):
            if name in values and values[name] is None:
                raise ConversionConfigError(f"{name} must not be null")
        for name, enum_type in (("target", legacy.TargetLanguage), ("mode", legacy.ConversionMode)):
            if name in values:
                values[name] = legacy._parse_enum(name, values[name], enum_type)
        if "output_dir" in values:
            values["output_dir"] = legacy._parse_output(values["output_dir"])
        for name in ("max_retries", "top_callees"):
            if name in values:
                values[name] = legacy.parse_conversion_integer(values[name])
        result = cls(**values)
        sources = tuple(FieldSource(name, "provided" if name in values else "default")
                        for name in OPTION_FIELDS)
        return _remember(result, "conversion-options", sources)

    @staticmethod
    def load_conversion_path(cls, path):
        from . import conversion_config as legacy
        from .contracts.errors import ConversionConfigError
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            raise ConversionConfigError("conversion config source is unreadable", code="source_unreadable") from None
        try:
            data = legacy.json.loads(text)
        except (ValueError, RecursionError):
            raise ConversionConfigError("conversion config source is not valid JSON", code="source_json") from None
        result = cls.from_dict(data)
        previous = ConfigurationService.resolution(result)
        sources = (tuple(FieldSource(item.field, "file", _path_reference(path))
                         if item.kind == "provided" else item for item in previous.sources)
                   if previous is not None and previous.domain == "conversion-options"
                   else _provided(OPTION_FIELDS))
        return _remember(result, "conversion-options", sources)

    @staticmethod
    def load_conversion(cls, path=None, *, package_root):
        from . import conversion_config as legacy
        from .contracts.errors import ConversionConfigError
        if path is not None:
            if not isinstance(path, legacy.Path):
                raise ConversionConfigError("config path must be a Path")
            return cls._load_path(path)
        for candidate in (legacy.Path("config/conversion.json"), package_root / "config" / "conversion.json"):
            try:
                exists = candidate.exists()
            except OSError:
                raise ConversionConfigError("conversion config source is unreadable", code="source_unreadable") from None
            if exists:
                return cls._load_path(candidate)
        data = {}
        origins = _Origins({name: FieldSource(name, "default") for name in OPTION_FIELDS})
        for name, variable in (("target", "LV_TRANS_TARGET"), ("output_dir", "LV_TRANS_OUTPUT"),
                               ("mode", "LV_TRANS_MODE")):
            value = legacy.os.environ.get(variable)
            if value is not None and value != "":
                data[name] = value
                origins[name] = FieldSource(name, "environment", variable)
        return _remember(cls.from_dict(data), "conversion-options", tuple(origins.values()), trace=tuple(origins.trace))

    @staticmethod
    def merge_conversion(configuration, *, target=None, output=None, recursive=None,
                         force=None, resume=None, max_retries=None, use_ai=None,
                         run_golden=None, mode=None, deps_first=None, top_callees=None):
        from . import conversion_config as legacy

        values = {name: getattr(configuration, name) for name in OPTION_FIELDS}
        before_sources = _current_sources(configuration, "conversion-options", values)
        overrides = {
            "recursive": recursive, "force": force, "resume": resume,
            "max_retries": max_retries, "use_ai": use_ai, "run_golden": run_golden,
            "deps_first": deps_first, "top_callees": top_callees,
        }
        values.update({name: value for name, value in overrides.items() if value is not None})
        if target is not None:
            values["target"] = legacy._parse_enum("target", target, legacy.TargetLanguage)
        if mode is not None:
            values["mode"] = legacy._parse_enum("mode", mode, legacy.ConversionMode)
        if output is not None:
            values["output_dir"] = legacy._parse_output(output)
        candidate = legacy.ConversionConfig(**values)
        origins = _Origins({item.field: item for item in before_sources})
        prior = ConfigurationService.resolution(configuration)
        if (prior is not None and prior.domain == "conversion-options"
                and prior.fingerprint is not None and prior.fingerprint == _fingerprint(
                    {name: _instance_fields(configuration).get(name) for name in OPTION_FIELDS})):
            origins.trace = list(prior.trace)
        for name, value in dict(overrides, target=target, mode=mode, output_dir=output).items():
            if value is not None:
                origins[name] = FieldSource(name, "cli", "output" if name == "output_dir" else name)
        configuration.__dict__.update(candidate.__dict__)
        return _remember(configuration, "conversion-options", tuple(origins[name] for name in OPTION_FIELDS), trace=tuple(origins.trace))

    @staticmethod
    def load_conversion_ai(cls, path=None, *, adapter):
        candidates = adapter.candidates(path)
        for candidate in candidates:
            if not candidate or not candidate.exists():
                continue
            data = adapter.read(candidate)
            if not isinstance(data, dict):
                raise ValueError("ai_config.json 顶层必须是 JSON 对象")
            flat = {key: value for key, value in data.items() if key in cls.__dataclass_fields__}
            cfg = cls(**flat)
            origins = _Origins({name: FieldSource(name, "file", _path_reference(candidate)) if name in flat
                       else FieldSource(name, "default") for name in AI_FIELDS})
            nested = data.get("env")
            nested_env = nested if isinstance(nested, dict) else {}
            nested_token = str(nested_env.get("ANTHROPIC_AUTH_TOKEN") or "")
            nested_base = str(nested_env.get("ANTHROPIC_BASE_URL") or "")
            nested_model = str(nested_env.get("ANTHROPIC_MODEL")
                               or nested_env.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "")
            if nested_token or nested_base or nested_model:
                cfg.api_protocol = "anthropic"
                origins["api_protocol"] = FieldSource("api_protocol", "derived", "file.env")
                cfg.api_key = nested_token or cfg.api_key
                cfg.base_url = nested_base or cfg.base_url
                if nested_base:
                    origins["base_url"] = FieldSource("base_url", "file", "env.ANTHROPIC_BASE_URL")
                cfg.model = nested_model or cfg.model
                if nested_model:
                    origins["model"] = FieldSource("model", "file", "env.model-selection")
                cfg.provider_hint = "glm" if cfg.model.strip().lower().startswith("glm") else "anthropic"
                origins["provider_hint"] = FieldSource("provider_hint", "derived", "file.env.model")
                if "enabled" not in data:
                    cfg.enabled = bool(cfg.api_key)
                    origins["enabled"] = FieldSource("enabled", "derived", "file.env.credential-presence")

            anthropic_token = adapter.getenv("ANTHROPIC_AUTH_TOKEN", "")
            anthropic_base = adapter.getenv("ANTHROPIC_BASE_URL", "")
            anthropic_model = adapter.getenv("ANTHROPIC_MODEL", "")
            if anthropic_token or anthropic_base or anthropic_model:
                cfg.api_protocol = "anthropic"
                origins["api_protocol"] = FieldSource("api_protocol", "derived", "anthropic.environment")
                cfg.api_key = anthropic_token or cfg.api_key
                cfg.base_url = anthropic_base or cfg.base_url
                if anthropic_base:
                    origins["base_url"] = FieldSource("base_url", "environment", "ANTHROPIC_BASE_URL")
                cfg.model = anthropic_model or cfg.model
                if anthropic_model:
                    origins["model"] = FieldSource("model", "environment", "ANTHROPIC_MODEL")
                cfg.provider_hint = "glm" if cfg.model.strip().lower().startswith("glm") else "anthropic"
                origins["provider_hint"] = FieldSource("provider_hint", "derived", "anthropic.environment.model")
                cfg.enabled = bool(cfg.api_key)
                origins["enabled"] = FieldSource("enabled", "derived", "anthropic.environment.credential-presence")
            if adapter.getenv("LV_TRANS_AI_API_KEY"):
                cfg.api_key = adapter.env("LV_TRANS_AI_API_KEY")
                cfg.enabled = True
                origins["enabled"] = FieldSource("enabled", "derived", "LV_TRANS_AI_API_KEY-presence")
            if adapter.getenv("LV_TRANS_AI_BASE_URL"):
                cfg.base_url = adapter.env("LV_TRANS_AI_BASE_URL")
                origins["base_url"] = FieldSource("base_url", "environment", "LV_TRANS_AI_BASE_URL")
            if adapter.getenv("LV_TRANS_AI_MODEL"):
                cfg.model = adapter.env("LV_TRANS_AI_MODEL")
                origins["model"] = FieldSource("model", "environment", "LV_TRANS_AI_MODEL")
            if adapter.getenv("LV_TRANS_AI_PROTOCOL"):
                cfg.api_protocol = adapter.env("LV_TRANS_AI_PROTOCOL").strip().lower()
                origins["api_protocol"] = FieldSource("api_protocol", "environment", "LV_TRANS_AI_PROTOCOL")
            return _remember(cfg, "conversion-ai", tuple(origins[name] for name in AI_FIELDS), trace=tuple(origins.trace))

        origins = _Origins({name: FieldSource(name, "default") for name in AI_FIELDS})
        anthropic_token = adapter.getenv("ANTHROPIC_AUTH_TOKEN", "")
        if anthropic_token or adapter.getenv("ANTHROPIC_BASE_URL"):
            missing = object()
            model_value = adapter.getenv("ANTHROPIC_MODEL", missing)
            model = "glm-5.2" if model_value is missing else model_value
            base_value = adapter.getenv("ANTHROPIC_BASE_URL", missing)
            base_url = "https://api.anthropic.com" if base_value is missing else base_value
            cfg = cls(enabled=bool(anthropic_token), api_key=anthropic_token,
                base_url=base_url,
                model=model, provider_hint="glm" if model.lower().startswith("glm") else "anthropic",
                api_protocol="anthropic")
            origins["enabled"] = FieldSource("enabled", "derived", "anthropic.environment.credential-presence")
            origins["api_protocol"] = FieldSource("api_protocol", "derived", "anthropic.environment")
            origins["provider_hint"] = FieldSource("provider_hint", "derived", "anthropic.environment.model")
            if base_value is not missing:
                origins["base_url"] = FieldSource("base_url", "environment", "ANTHROPIC_BASE_URL")
            if model_value is not missing:
                origins["model"] = FieldSource("model", "environment", "ANTHROPIC_MODEL")
            return _remember(cfg, "conversion-ai", tuple(origins[name] for name in AI_FIELDS), trace=tuple(origins.trace))
        api_key = adapter.getenv("LV_TRANS_AI_API_KEY", "")
        cfg = cls(enabled=bool(api_key), api_key=api_key)
        origins["enabled"] = FieldSource("enabled", "derived", "LV_TRANS_AI_API_KEY-presence")
        return _remember(cfg, "conversion-ai", tuple(origins[name] for name in AI_FIELDS), trace=tuple(origins.trace))

    @staticmethod
    def load_chat(cls, *, directory, secret_store, adapter):
        settings = cls()
        path = adapter.path(directory)
        origins = _Origins({name: FieldSource(name, "default") for name in CHAT_FIELDS})
        if path.exists():
            try:
                data = adapter.read(path)
                stored_provider = str(data.get("provider", settings.provider))
                stored_base_url = str(data.get("base_url", settings.base_url))
                stored_preset = adapter.preset(stored_provider, stored_base_url)
                settings.provider = stored_preset.name
                if type(data) is dict:
                    for name in ("provider", "base_url"):
                        if name in data:
                            origins[name] = FieldSource(name, "file", _path_reference(path))
                else:
                    origins["provider"] = FieldSource("provider", "provided")
                    origins["base_url"] = FieldSource("base_url", "provided")
                origins["provider"] = FieldSource("provider", "derived", "legacy.preset")
                settings.base_url = adapter.canonical_url(stored_preset.name, stored_base_url)
                origins["base_url"] = FieldSource("base_url", "derived", "legacy.canonical_url")
                for key in (
                    "model", "api_protocol", "timeout_seconds", "max_retries",
                    "temperature", "max_output_tokens", "max_output_chars", "max_input_chars",
                    "thinking_enabled", "show_thinking", "agent_mode", "reasoning_effort", "system_prompt",
                ):
                    if key in data:
                        setattr(settings, key, data[key])
                        origins[key] = FieldSource(key, "file", _path_reference(path))
                encrypted_key = str(data.get("api_key_encrypted", "")).strip()
                if encrypted_key:
                    settings.api_key = adapter.unprotect(encrypted_key)
            except (OSError, ValueError, TypeError):
                pass
        if not settings.api_key:
            try:
                store = secret_store if secret_store is not None else adapter.secret_store()
                key_from_store = store.get_api_key(settings.provider, settings.base_url)
                if key_from_store:
                    settings.api_key = key_from_store
            except Exception:
                pass
        settings.agent_mode = adapter.parse_mode(settings.agent_mode)
        origins["agent_mode"] = FieldSource("agent_mode", "derived", "legacy.parse_mode")
        settings.reasoning_effort = adapter.parse_effort(settings.reasoning_effort)
        origins["reasoning_effort"] = FieldSource("reasoning_effort", "derived", "legacy.parse_effort")
        return _remember(settings, "chat", tuple(origins[name] for name in CHAT_FIELDS), trace=tuple(origins.trace))
