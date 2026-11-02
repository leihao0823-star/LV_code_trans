"""Selected Batch producer recovery; detached results never publish an SCC."""
import hashlib
import threading
from pathlib import Path

from ..application.context import AdmissionRejected
from ..application.stages import StageInputIdentity, freeze_stage_value
from ..pipeline.frontend_retry import FrontendRetry, FrontendRetryError, _RequestBinding


class _BatchSourceMaterial:
    """Retain source/profile identity beyond the selected producer's lifetime."""

    def __init__(self, converter, files, resolutions=()):
        from ..application import producer_materials as values
        self.converter = converter
        self.app = converter._application
        self.context, self.request = self.app.context, self.app.last_request
        self.profile = self.app.source_text_profile
        self.profile_name = self.profile.name if self.profile is not None else None
        self.service = self.app.publication_service
        self.policy = freeze_stage_value(self.request.policy_ref.to_dict())
        self.epoch = self.context.scope.epoch()
        self.files = values._capture(files)
        self.responses = {}
        self.resolutions = resolutions

    def check(self):
        from ..application import value_graph
        from ..pipeline.artifact_retry import ArtifactStageRetry, _SOURCE_IDENTITY
        if (self.converter._application is not self.app or self.app.context is not self.context
                or self.app.last_request is not self.request or self.app.source_text_profile is not self.profile
                or self.app.publication_service is not self.service
                or freeze_stage_value(self.request.policy_ref.to_dict()) != self.policy):
            raise FrontendRetryError('batch_source_owner_changed')
        if not self.context.scope.accepts(self.epoch):
            raise AdmissionRejected('Batch source scope no longer current')
        for material in self.resolutions:
            material.check()
        if self.profile is not None:
            FrontendRetry._check_profile_implementation()
            if self.profile.name != self.profile_name:
                raise FrontendRetryError('retry_source_profile_changed')
        ArtifactStageRetry._check_source_implementation()

        for path, identity in value_graph.thaw(self.files, {}).items():
            if _SOURCE_IDENTITY.capture(Path(path)).to_dict() != identity:
                raise FrontendRetryError('batch_source_changed')
        ArtifactStageRetry._check_source_implementation()

    def replay_resolution(self):
        from ..pipeline.frontend_retry import _SourceMaterial
        return _SourceMaterial.replay_resolution(self)


class BatchStageRetry(FrontendRetry):
    slot = '_batch_stage_retry'
    result_key = 'value'
    _stages = {'batch.semantic-document': 'semantic', 'batch.ir': 'semantic',
               'codegen.request': 'codegen', 'quality.post-codegen': 'review'}

    def __init__(self, converter, vi_path, recipe, *, max_bytes, max_attempts):
        super().__init__(converter, max_bytes=max_bytes, max_attempts=max_attempts)
        if recipe not in self._stages:
            raise FrontendRetryError('unsupported_batch_recipe')
        self.vi_path = str(Path(vi_path).resolve())
        self.recipe, self.stage = recipe, self._stages[recipe]

    def selected(self, vi_path, recipe):
        return str(Path(vi_path).resolve()).lower() == self.vi_path.lower() and recipe == self.recipe

    def _binding(self):
        from ..application import producer_materials as values
        converter = self.pipeline
        return values._capture(dict(sources=converter._source_identities,
            components=converter._component_context, quality=converter._quality_config,
            force=converter.force, resume=converter.resume, max_retries=converter.max_retries,
            run_golden=converter.run_golden, mode=converter.mode.value,
            registry_entries=self._registry.all_entries(),
            qualified=sorted(self._registry.qualified_keys)))

    def capture_material(self, sdk, registry, target, inputs):
        from ..application import producer_materials as values
        from ..registry import hashing
        from ..sdk.library import SDKLibrary
        with self._lock:
            self._payload = self._result = self._post_failure = None
            self._ai_binding = None
            self._source_material = None
            self._source_profile = converter_profile = self.pipeline._application.source_text_profile
            self._publication_service = self.pipeline._application.publication_service
            self._publication_binding = None
            self._request_binding = None
            self._extra_material_bytes = 0
            self.reason = 'unsupported_batch_material'
            converter = self.pipeline
            if (self.closed or threading.get_ident() != self._thread or self.attempts
                    or converter.use_ai != converter.ai_runtime.effective
                    or type(sdk) is not SDKLibrary or sdk.publication_owner() is not self._publication_service
                    or not values.native() or not _native()):
                return
            try:
                self._registry = registry
                app = converter._application
                if self._publication_service is not None:
                    self._publication_binding = self._publication_service.stage_recovery_binding(app.context, [self.vi_path])
                if converter_profile is not None:
                    from ..ir.source_ledger import SourceTextProfile, PROFILE
                    if (type(converter_profile) is not SourceTextProfile
                            or converter_profile.name != PROFILE or converter.ai_runtime.effective):
                        raise FrontendRetryError('retry_source_profile_required')
                    self._profile_name = converter_profile.name
                    self._check_profile_implementation()
                    if self.recipe == 'codegen.request':
                        module, binding = _ArtifactStageRetry._freeze_source_module(inputs['module'])
                        inputs = dict(inputs, module=module, source_text_binding=binding)
                if converter.ai_runtime.effective:
                    from ..ai.retry_policy import AiReentryPolicy
                    self._ai_binding = AiReentryPolicy(converter.ai_runtime, app, converter._ai_fn)
                    self._extra_material_bytes = self._ai_binding.size
                self._application, self._request, self._context = app, app.last_request, app.context
                self._request_binding = _RequestBinding(converter)
                self._epoch = app.context.scope.epoch()
                self._policy = freeze_stage_value(self._request.policy_ref.to_dict())
                self._sdk = sdk
                binding = self._binding()
                files = dict(converter._source_identities)
                from ..pipeline.artifact_retry import ArtifactStageRetry, _SOURCE_IDENTITY
                ArtifactStageRetry._check_source_implementation()
                for metadata in sdk.converted_functions.values():
                    for name in ('source_file', 'header_file'):
                        path = metadata.get(name)
                        if path:
                            files[str(Path(path).resolve()).lower()] = _SOURCE_IDENTITY.capture(Path(path)).to_dict()
                pseudo = inputs.get('pseudo', getattr(inputs.get('internal'), 'pseudo', ''))
                if type(pseudo) is str and 'polymorphicsubvi' in pseudo.lower():
                    from ..parser import PseudocodeParser
                    app.facts_access.parse(PseudocodeParser(), Path(self.vi_path), pseudo)
                resolutions = app.facts_access.resolution_materials(self.vi_path)
                for material in resolutions:
                    material.check()
                if type(pseudo) is str and 'polymorphicsubvi' in pseudo.lower() and not resolutions:
                    raise FrontendRetryError('resolved_polymorphic_material_required')
                self._payload = values._capture(dict(inputs=inputs, sdk=sdk,
                                                     binding_sha256=hashlib.sha256(binding).hexdigest(),
                                                     ai_policy=self._ai_binding.digest if self._ai_binding else None,
                                                     source_text_profile=self._profile_name if converter_profile else None,
                                                      resolution_digests=tuple(hashlib.sha256(item.payload).hexdigest() for item in resolutions),
                                                     files=files, vi_path=self.vi_path))
                self._source_material = _BatchSourceMaterial(converter, files, resolutions)
                self._extra_material_bytes += len(self._source_material.files) + sum(item.size for item in resolutions)
                if len(self._payload) > self.max_bytes:
                    raise FrontendRetryError('retry_material_byte_limit')
                self._identity = StageInputIdentity.capture(self.stage,
                    self._request.policy_ref.identity,
                    (('recipe', self.recipe), ('complete_producer_material', self._payload)),
                    (target.value,), self._request.options.to_dict(),
                    tuple((name, getattr(hashing, attr)) for name, attr in _VERSIONS),
                    ('detached_batch_candidate', 'no_scc_publication', 'no_qualification_restored'))
                self._binding_hash = hashlib.sha256(binding).digest()
                self._extra_material_bytes += len(self._binding_hash)
                if len(self._payload) + self._extra_material_bytes > self.max_bytes:
                    raise FrontendRetryError('retry_material_byte_limit')
                self._check_request()
                self.reason = 'awaiting_batch_producer_failure'
            except (ValueError, TypeError, RuntimeError, OSError, AttributeError):
                self._payload = None
                self.reason = 'unsupported_or_changed_batch_material'

    def _check_request(self):
        from ..application import producer_materials as values, value_graph
        from ..ir.source_ledger import active_profile
        from ..registry import hashing
        from ..pipeline.artifact_retry import ArtifactStageRetry, _SOURCE_IDENTITY
        converter, app = self.pipeline, self._application
        def current():
            if (threading.get_ident() != self._thread or converter._application is not app
                    or app.context is not self._context or app.last_request is not self._request
                    or freeze_stage_value(self._request.policy_ref.to_dict()) != self._policy
                    or converter.use_ai != converter.ai_runtime.effective
                    or bool(converter.ai_runtime.effective) != (self._ai_binding is not None)
                    or app.source_text_profile is not self._source_profile
                    or (active_profile() is not None and active_profile() is not self._source_profile)
                    or app.publication_service is not self._publication_service
                    or converter._current_sdk is not self._sdk or self._sdk.publication_owner() is not self._publication_service
                    or not values.native() or not _native()
                    or hashlib.sha256(self._binding()).digest() != self._binding_hash):
                raise FrontendRetryError('batch_material_or_owner_changed')
            if self._publication_binding is not None:
                self._publication_binding.check()
            if self._source_profile is not None:
                self._check_profile_implementation()
                if self._source_profile.name != self._profile_name:
                    raise FrontendRetryError('retry_source_profile_changed')
            if self._ai_binding is not None:
                self._ai_binding.check(converter.ai_runtime, app, converter._ai_fn)
            if self._identity.epochs != tuple((name, getattr(hashing, attr)) for name, attr in _VERSIONS):
                raise FrontendRetryError('retry_version_changed')
            if not self._context.scope.accepts(self._epoch):
                raise AdmissionRejected('Retry scope no longer current')
        current()
        self._source_material.check()
        kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
        material = value_graph.thaw(self._payload, kinds)
        ArtifactStageRetry._check_source_implementation()
        for path, identity in material['files'].items():
            if _SOURCE_IDENTITY.capture(Path(path)).to_dict() != identity:
                raise FrontendRetryError('batch_source_changed')
        ArtifactStageRetry._check_source_implementation()
        current()

    def _produce(self, material, app):
        inputs, sdk = material['inputs'], material['sdk']
        if self.recipe == 'batch.semantic-document':
            return _semantic.build_semantic_document(inputs['internal'], facts_access=app.facts_access,
                ai_fn=self._ai_binding.semantic() if self._ai_binding else None)
        if self.recipe == 'batch.ir':
            return _ir.build_module_from_pseudo(Path(material['vi_path']), inputs['pseudo'],
                inputs['subvi_info'], sdk, scc_strategy=inputs['strategy'], facts_access=app.facts_access)
        if self.recipe == 'codegen.request':
            if self._source_profile is not None:
                _ArtifactStageRetry._thaw_source_module(inputs['module'], inputs['source_text_binding'])
            return _codegen.generate_from_ir(inputs['module'], inputs['subvis'], inputs['target'],
                use_llm=self._ai_binding is not None, sdk=sdk, facts_access=app.facts_access,
                ai_client=self._ai_binding.client if self._ai_binding else None)
        return _quality.run_code_quality_gate(**inputs, write_report=False,
            ai_runtime=self._ai_binding.runtime if self._ai_binding else None)

    def _encode_result(self, result):
        if self._source_profile is not None and self.recipe == 'batch.ir':
            module, binding = _ArtifactStageRetry._freeze_source_module(result['value'])
            result = dict(result, value=module, source_text_binding=binding)
        return super()._encode_result(result)

    def _decode_result(self, payload, kinds):
        result = super()._decode_result(payload, kinds)
        if self._source_profile is not None and self.recipe == 'batch.ir':
            _ArtifactStageRetry._thaw_source_module(result['value'], result.pop('source_text_binding'))
        return result

    def _classify(self, payload):
        if self.recipe != 'quality.post-codegen':
            return 'success'
        from ..application import producer_materials as values, value_graph
        kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
        gate = value_graph.thaw(payload, kinds)['value']
        return 'failed' if gate.blocked else 'degraded' if gate.degraded else 'success'

    def commit_sdk_effects(self, idempotency_key):
        """Stage effects only into the current component's isolated SDK."""
        component = getattr(self.pipeline, '_active_component', None)
        if component is None or not component.active:
            raise FrontendRetryError('batch_component_publication_required')
        with self._lock:
            return component.stage_retry(self, idempotency_key)

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self._registry = None
            self._binding_hash = None


from .. import codegen as _codegen
from ..pipeline import ir_stage as _ir, code_quality_gate as _quality
from ..semantic import document as _semantic
from ..pipeline.artifact_retry import ArtifactStageRetry as _ArtifactStageRetry

_VERSIONS = (('registry', 'REGISTRY_SCHEMA_VERSION'), ('ir', 'IR_VERSION'),
             ('semantic', 'SEMANTIC_VERSION'), ('generator', 'GENERATOR_VERSION'),
             ('types', 'TYPE_SYSTEM_VERSION'), ('compat', 'COMPAT_VERSION'))
_PRODUCERS = tuple((module, name, getattr(module, name), getattr(module, name).__code__)
    for module, name in ((_codegen, 'generate_from_ir'), (_ir, 'build_module_from_pseudo'),
                         (_semantic, 'build_semantic_document'), (_quality, 'run_code_quality_gate')))


def _native():
    from . import orchestrator
    return (_ArtifactStageRetry._quality_native()
            and all(getattr(module, name) is function and function.__code__ is code
                    for module, name, function, code in _PRODUCERS)
            and all(getattr(orchestrator, name) is function
                    for module, name, function, code in _PRODUCERS if module is not _ir))
