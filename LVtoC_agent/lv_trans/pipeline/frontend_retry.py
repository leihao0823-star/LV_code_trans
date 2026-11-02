"""Explicit, request-local retries of captured frontend material.

Results and SDK effects remain detached candidates. This is not persistence,
source qualification, a general stage cache, or permission to publish effects.
"""
import hashlib
import threading
from dataclasses import replace
from pathlib import Path

from ..application.context import AdmissionRejected
from ..application.stages import freeze_stage_value


class FrontendRetryError(ValueError):
    pass


class _SourceMaterial:
    """Current disk/extraction binding, never an Advisor memory qualification."""
    def __init__(self, work, sdk, pipeline, max_bytes):
        from ..application import producer_materials as values
        from ..compat import parse_raw_output, normalize_advisor_output
        from ..batch.freshness import load_extraction_record
        from ..application.materials import _syntax_native
        from ..parser import pseudocode_parser
        from ..compat import normalizer
        from ..graph import interface_parser
        if not _syntax_native(pseudocode_parser._PURE_FACT_NATIVE,
                              normalizer._RULE_MATERIAL_NATIVE, interface_parser._LOWERING_NATIVE):
            raise FrontendRetryError('retry_source_parser_changed')
        if work.extraction_file is None or work.source_identity is None:
            raise FrontendRetryError('source_bound_extraction_required')
        self.path = Path(work.vi_path)
        self.record_path = Path(work.extraction_file)
        self.application = pipeline._application
        self.pipeline = pipeline
        self.context = self.application.context
        self.request = self.application.last_request
        self.policy = freeze_stage_value(self.request.policy_ref.to_dict())
        self.source_profile = self.application.source_text_profile
        self.service = self.application.publication_service
        self.publication_binding = (self.service.stage_recovery_binding(self.context, [self.path])
                                    if self.service is not None else None)
        self.profile_name = self.source_profile.name if self.source_profile is not None else None
        record, fresh = load_extraction_record(self.record_path, self.path)
        if (not fresh.eligible or record['source_identity'] != work.source_identity
                or record['pseudo_code'] != work.pseudo_text or record['subvi_info'] != work.subvi_text):
            raise FrontendRetryError('source_bound_extraction_changed')
        self.record = values._capture(record)
        self.files = {}
        self.max_bytes = max_bytes
        self.response_budget = 0
        self.responses = {}
        self.resolutions = ()
        self.incomplete = False
        internal = normalize_advisor_output(parse_raw_output(self.path, work.pseudo_text, work.subvi_text))
        if 'polymorphicsubvi' in internal.pseudo.lower():
            ast = self.application.facts_access.parse(pipeline.parser, self.path, internal.pseudo)
            self.resolutions = self.application.facts_access.resolution_materials(self.path, internal.pseudo)
            if not self.resolutions:
                raise FrontendRetryError('resolved_polymorphic_material_required')
            for material in self.resolutions:
                material.check()
        else:
            ast = pipeline.parser.parse(self.path, internal.pseudo)
        for path in (self.path, self.record_path) + tuple(Path(p) for p in ast.subvi_dependencies):
            self.files[str(path)] = self._observe(path)
        for metadata in sdk.converted_functions.values():
            for name in ('source_file', 'header_file'):
                path = metadata.get(name)
                if path:
                    identity = self._observe(Path(path))
                    if identity is None:
                        raise FrontendRetryError('retry_dependency_artifact_unavailable')
                    self.files[str(Path(path))] = identity
        if self.files[str(self.path)] != work.source_identity:
            raise FrontendRetryError('source_bound_extraction_changed')
        self.size = len(self.record) + len(values._capture(self.files)) + sum(item.size for item in self.resolutions)
        if self.size > max_bytes:
            raise FrontendRetryError('retry_material_byte_limit')
        self.check()

    @staticmethod
    def _observe(path):
        try:
            return _SOURCE_IDENTITY.capture(path).to_dict()
        except FileNotFoundError:
            return None

    def check(self):
        from ..application import producer_materials as values
        from ..batch import freshness
        app = self.application
        if (self.pipeline._application is not app or app.context is not self.context or app.last_request is not self.request
                or freeze_stage_value(self.request.policy_ref.to_dict()) != self.policy
                or app.source_text_profile is not self.source_profile
                or app.publication_service is not self.service):
            raise FrontendRetryError('retry_source_request_changed')
        if self.publication_binding is not None:
            self.publication_binding.check()
        for material in self.resolutions:
            material.check()
        if self.source_profile is not None:
            FrontendRetry._check_profile_implementation()
            if self.source_profile.name != self.profile_name:
                raise FrontendRetryError('retry_source_profile_changed')
        if any(getattr(owner, name) is not value or getattr(value, '__code__', None) is not code
               for owner, name, value, code in _SOURCE_BINDINGS):
            raise FrontendRetryError('retry_source_validator_changed')
        if (_SOURCE_IDENTITY.capture.__func__ is not _SOURCE_CAPTURE
                or _SOURCE_CAPTURE.__code__ is not _SOURCE_CAPTURE_CODE):
            raise FrontendRetryError('retry_source_validator_changed')
        try:
            if any(self._observe(Path(path)) != identity for path, identity in self.files.items()):
                raise FrontendRetryError('retry_source_material_changed')
            record, fresh = freshness.load_extraction_record(self.record_path, self.path)
            if not fresh.eligible or values._capture(record) != self.record:
                raise FrontendRetryError('retry_source_material_changed')
        except (OSError, ValueError, TypeError) as error:
            raise FrontendRetryError('retry_source_material_changed') from error
        if self.incomplete:
            raise FrontendRetryError('retry_dependency_material_incomplete')

    def replay_resolution(self):
        from ..application.polymorphic_materials import replay_resolutions
        return replay_resolutions(self.resolutions)

    def observing_fetch(self, fetch):
        def observe(path):
            # Collection failure never changes the original extractor behavior.
            try:
                self.check()
                before = self.files.get(str(Path(path)))
                if before is None:
                    self.incomplete = True
            except FrontendRetryError:
                self.incomplete = True
            try:
                result = fetch(path)
            except Exception:
                self.incomplete = True
                raise
            try:
                from ..application import producer_materials as values
                self.check()
                responses = dict(self.responses)
                responses[str(path)] = result
                if type(result) is not str or len(values._capture(responses)) > self.response_budget:
                    self.incomplete = True
                else:
                    self.responses = responses
            except (ValueError, TypeError, RuntimeError):
                self.incomplete = True
            return result
        return observe


class _DeclarationBinding:
    """Original C dependency versions retained through the component barrier."""
    def __init__(self, view, material, binding):
        from ..application import producer_materials as values
        self.view, self.binding = view, binding
        self.key = binding[1]
        self.entries = {key: entry for key, entry in binding[4].items() if key != self.key}
        self.digest = hashlib.sha256(values._capture(
            {key: value for key, value in material.entries.items() if key != self.key})).digest()

    def check(self):
        from ..application import producer_materials as values
        view, binding = self.view, self.binding
        FrontendRetry._check_declaration_source()
        if not values.native():
            raise FrontendRetryError('c_declaration_implementation_changed')
        material, current = view.retry_material()
        entries = {key: entry for key, entry in current[4].items() if key != self.key}
        if (current[0] is not binding[0] or current[1:3] != binding[1:3]
                or set(entries) != set(self.entries)
                or any(entries[key] is not entry for key, entry in self.entries.items())
                or hashlib.sha256(values._capture({key: value for key, value in material.entries.items()
                                                   if key != self.key})).digest() != self.digest):
            raise FrontendRetryError('c_declaration_dependency_changed')
        # Only this attempt's own root publication may replace its original mask.
        if view._published:
            if view._published_entry is None or current[4].get(self.key) is not view._published_entry:
                raise FrontendRetryError('c_declaration_root_changed')
        elif current[4].get(self.key) is not binding[4].get(self.key):
            raise FrontendRetryError('c_declaration_root_changed')
        FrontendRetry._check_declaration_source()


class _RequestBinding:
    """Original request identity retained after a recovery session closes."""

    def __init__(self, pipeline):
        self.pipeline, self.app = pipeline, pipeline._application
        self.context, self.request = self.app.context, self.app.last_request
        self.policy = freeze_stage_value(self.request.policy_ref.to_dict())
        self.profile, self.service = self.app.source_text_profile, self.app.publication_service
        self.profile_name = self.profile.name if self.profile is not None else None
        self.epoch = self.context.scope.epoch()

    def check(self):
        if (self.pipeline._application is not self.app or self.app.context is not self.context
                or self.app.last_request is not self.request
                or freeze_stage_value(self.request.policy_ref.to_dict()) != self.policy
                or self.app.source_text_profile is not self.profile
                or self.app.publication_service is not self.service):
            raise FrontendRetryError('retry_request_owner_changed')
        if not self.context.scope.accepts(self.epoch):
            raise AdmissionRejected('Retry request scope no longer current')
        if self.profile is not None:
            FrontendRetry._check_profile_implementation()
            if self.profile.name != self.profile_name:
                raise FrontendRetryError('retry_source_profile_changed')


class FrontendRetry:
    stage = 'semantic'
    result_key = 'prepared'
    slot = '_frontend_retry'

    def __init__(self, pipeline, *, max_bytes, max_attempts):
        if any(type(x) is not int or x <= 0 for x in (max_bytes, max_attempts)):
            raise FrontendRetryError('explicit_positive_retry_limits_required')
        self.pipeline = pipeline
        self.max_bytes, self.max_attempts = max_bytes, max_attempts
        self._lock = threading.RLock()
        self._payload = self._result = self._post_failure = None
        self._source_material = None
        self._source_profile = None
        self._publication_binding = self._publication_service = None
        self._request_binding = None
        self._view = self._view_binding = self._view_entries = None
        self._declaration_binding = None
        self._key = None
        self._attempted = set()
        self.attempts = 0
        self.reason = 'material_not_captured'
        self.closed = False
        self._committed = False

    def __enter__(self):
        if getattr(self.pipeline, self.slot, None) is not None or self.closed:
            raise FrontendRetryError('retry_session_unavailable')
        setattr(self.pipeline, self.slot, self)
        self._thread = threading.get_ident()
        return self

    def __exit__(self, *args):
        with self._lock:
            self.closed = True
            self._payload = self._result = self._post_failure = None
            self._attempted.clear()
            if getattr(self.pipeline, self.slot, None) is self:
                setattr(self.pipeline, self.slot, None)
            self.pipeline = None
            self._application = self._request = self._context = self._sdk = self._identity = None
            self._ai_binding = None
            self._source_material = None
            self._source_profile = None
            self._publication_binding = self._publication_service = None
            self._request_binding = None
            self._view = self._view_binding = self._view_entries = None
            self._declaration_binding = None

    def capture(self, work, sdk, fetch):
        from ..application import producer_materials as values
        from ..sdk.library import SDKLibrary
        from ..application.target_materials import CDeclarationView
        with self._lock:
            view = sdk if type(sdk) is CDeclarationView else None
            sdk = view._base if view is not None else sdk
            self._view = self._view_binding = self._view_entries = None
            self._declaration_binding = None
            self._payload = self._result = self._post_failure = None
            self._key = None
            self.reason = 'unsupported_frontend_material'
            self._ai_binding = None
            self._source_material = None
            self._publication_binding = None
            self._request_binding = None
            self._publication_service = self.pipeline._application.publication_service
            self._source_profile = pipeline_profile = self.pipeline._application.source_text_profile
            self._vi_path = work.vi_path
            self._extra_material_bytes = getattr(self, '_extra_base_bytes', 0)
            pipeline = self.pipeline
            if (self.closed or threading.get_ident() != self._thread or self.attempts
                    or (work.use_fixture and fetch is not None)
                    or type(sdk) is not SDKLibrary or sdk.publication_owner() is not self._publication_service
                    or not values.native()):
                return fetch
            try:
                if self._publication_service is not None:
                    self._publication_binding = self._publication_service.stage_recovery_binding(
                        pipeline._application.context, [work.vi_path])
                from ..ir import source_ledger
                if pipeline_profile is not None:
                    if (type(pipeline_profile) is not source_ledger.SourceTextProfile
                            or pipeline_profile.name != source_ledger.PROFILE or pipeline._ai_runtime.effective):
                        return fetch
                    self._profile_name = pipeline_profile.name
                    self._check_profile_implementation()
                inputs = values.frontend_inputs(work.vi_path, work.pseudo_text, work.subvi_text,
                    sdk, pipeline.parser, pipeline.semantic, pipeline._ai_runtime.effective, False)
                if view is not None:
                    material, self._view_binding = view.retry_material()
                    self._view = view
                    self._view_entries = hashlib.sha256(values._capture(material.entries)).digest()
                    self._declaration_binding = _DeclarationBinding(view, material, self._view_binding)
                    self._extra_material_bytes += len(self._view_entries) + len(self._declaration_binding.digest)
                    inputs['sdk'] = material
                if not work.use_fixture:
                    self._source_material = _SourceMaterial(work, sdk, pipeline, self.max_bytes)
                    self._extra_material_bytes += self._source_material.size
                if pipeline._ai_runtime.effective:
                    from ..ai.retry_policy import AiReentryPolicy
                    self._ai_binding = AiReentryPolicy(pipeline._ai_runtime, pipeline._application, pipeline._ai_fn)
                    self._extra_material_bytes += self._ai_binding.size
                self._ai_use_llm = pipeline._use_llm_codegen
                identity = pipeline._semantic_stage_identity(work.vi_path, work.pseudo_text,
                    work.subvi_text, work.source_identity, work.bound_record, use_fixture=work.use_fixture,
                    run_exec=work.run_exec, export_ir=work.export_ir, emit_c=work.emit_c, observed_sdk=sdk)
                if identity is None:
                    return fetch
                if self._ai_binding is not None:
                    identity = replace(identity, materials=identity.materials + (('ai_policy', self._ai_binding.digest),))
                if self._source_material is not None:
                    source = self._source_material
                    binding = source.record + values._capture(source.files) + b''.join(
                        material.payload for material in source.resolutions)
                    identity = replace(identity, materials=identity.materials +
                        (('current_disk_extraction', hashlib.sha256(binding).hexdigest()),))
                if pipeline_profile is not None:
                    identity = replace(identity, materials=identity.materials +
                                       (('source_text_profile', hashlib.sha256(self._profile_name.encode('utf-8')).hexdigest()),))
                payload = values._capture(inputs)
                if view is not None:
                    identity = replace(identity, materials=identity.materials +
                                       (('c_declaration_material', hashlib.sha256(payload).hexdigest()),))
                if len(payload) + getattr(self, '_extra_material_bytes', 0) > self.max_bytes:
                    self.reason = 'retry_material_byte_limit'
                    return fetch
                self._application = pipeline._application
                self._request_binding = _RequestBinding(pipeline)
                self._request = self._application.last_request
                self._context = self._application.context
                self._epoch = self._context.scope.epoch()
                self._policy = freeze_stage_value(self._request.policy_ref.to_dict())
                self._sdk = sdk
                self._identity = identity
                self._payload = payload
                if self._source_material is not None:
                    self._source_material.response_budget = self.max_bytes - len(payload) - self._extra_material_bytes
                self.reason = 'awaiting_frontend_failure'
            except (OSError, ValueError, TypeError, RuntimeError) as error:
                self._payload = None
                if type(error) is FrontendRetryError:
                    self.reason = str(error)
                else:
                    self.reason = 'unsupported_frontend_material:' + type(error).__name__
            if self._payload is not None and self._source_material is not None and fetch is not None:
                return self._source_material.observing_fetch(fetch)
            return fetch

    def failed(self, sdk):
        from ..application import producer_materials as values
        if getattr(self, '_view', None) is sdk:
            sdk = sdk._base
        with self._lock:
            if self._payload is None:
                return
            try:
                if self._source_material is not None:
                    self._source_material.check()
                    self._extra_material_bytes += len(values._capture(self._source_material.responses))
                    digest = hashlib.sha256(values._capture(self._source_material.responses)).hexdigest()
                    self._identity = replace(self._identity, materials=self._identity.materials +
                                             (('observed_dependency_replies', digest),))
                post = values._capture(sdk)
                if len(post) + len(self._payload) + getattr(self, '_extra_material_bytes', 0) > self.max_bytes:
                    raise FrontendRetryError('retry_material_byte_limit')
                self._post_failure = post
                self._tokens = sdk._effect_tokens()
                self.reason = 'captured_failed_frontend'
            except (ValueError, TypeError, RuntimeError):
                self._payload = None
                self.reason = 'failed_sdk_material_unavailable'

    def succeeded(self):
        with self._lock:
            self._payload = self._post_failure = None
            self._source_material = None
            self.reason = 'original_frontend_succeeded'

    def recover_failure(self, error):
        """An opt-in live owner may offer a choice; aborts are never retried."""
        callback = getattr(self, '_on_failure', None)
        if callback is None or not isinstance(error, Exception) or isinstance(error, InterruptedError):
            return None
        try:
            return callback(self)
        except InterruptedError:
            raise
        except Exception:
            # Selection infrastructure must not replace the original producer
            # failure. The surrounding except retains and raises that object.
            return None

    def _check_request(self):
        from ..application import producer_materials as values
        from ..ir.source_ledger import active_profile
        pipeline, app = self.pipeline, self._application
        if (threading.get_ident() != self._thread or pipeline._application is not app or app.context is not self._context
                or app.last_request is not self._request
                or freeze_stage_value(app.last_request.policy_ref.to_dict()) != self._policy
                or bool(pipeline._ai_runtime.effective) != (self._ai_binding is not None)
                or pipeline._use_llm_codegen != self._ai_use_llm
                or app.source_text_profile is not self._source_profile
                or (active_profile() is not None and active_profile() is not self._source_profile)
                or app.publication_service is not self._publication_service
                or pipeline.sdk is not self._sdk or self._sdk.publication_owner() is not self._publication_service
                or not values.native()):
            raise FrontendRetryError('retry_material_or_owner_changed')
        if self._publication_binding is not None:
            self._publication_binding.check()
        view = getattr(self, '_view', None)
        if view is not None:
            self._check_declaration_source()
            material, _binding = view.retry_material()
            if (not view.matches_retry_binding(self._view_binding)
                    or hashlib.sha256(values._capture(material.entries)).digest() != self._view_entries):
                raise FrontendRetryError('c_declaration_material_changed')
            self._check_declaration_source()
        if self._source_profile is not None:
            self._check_profile_implementation()
            if self._source_profile.name != self._profile_name:
                raise FrontendRetryError('retry_source_profile_changed')
        if self._ai_binding is not None:
            self._ai_binding.check(pipeline._ai_runtime, app, pipeline._ai_fn)
        if self._source_material is not None:
            self._source_material.check()
        from ..registry import hashing
        versions = (hashing.REGISTRY_SCHEMA_VERSION, hashing.IR_VERSION, hashing.SEMANTIC_VERSION,
                hashing.GENERATOR_VERSION, hashing.TYPE_SYSTEM_VERSION, hashing.COMPAT_VERSION)
        if tuple(version for _, version in self._identity.epochs) != versions:
            raise FrontendRetryError('retry_version_changed')
        values.frontend_inputs('', '', '', self._sdk, pipeline.parser, pipeline.semantic, False, False)
        if not app.context.scope.accepts(self._epoch):
            raise AdmissionRejected('Retry scope no longer current')

    def _check_current(self):
        from ..application import producer_materials as values
        self._check_request()
        component = (getattr(self.pipeline, '_artifact_effects', None)
                     or getattr(self.pipeline, '_active_component', None))
        if component is not None and component.active:
            try:
                component.check()
            except ValueError as error:
                raise FrontendRetryError('retry_component_owner_changed') from error
        if (values._capture(self._sdk) != self._post_failure
                or self._sdk._effect_tokens() != self._tokens):
            raise FrontendRetryError('retry_material_or_owner_changed')

    def retry(self, idempotency_key):
        """Execute only prepare_vi; same-key success returns an isolated copy."""
        from ..application import producer_materials as values, value_graph
        with self._lock:
            if type(idempotency_key) is not str or not 0 < len(idempotency_key) <= 128:
                raise FrontendRetryError('retry_idempotency_key_required')
            if (self.closed or self._payload is None or self._post_failure is None
                    or threading.get_ident() != self._thread):
                raise FrontendRetryError(self.reason if not self.closed else 'retry_session_closed')
            self._check_current()
            app = self._application
            kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
            if self._key == idempotency_key:
                if self._result is None:
                    raise FrontendRetryError('retry_key_already_attempted')
                return self._decode_result(self._result, kinds)
            if idempotency_key in self._attempted:
                raise FrontendRetryError('retry_key_already_attempted')
            if self._result is not None or self.attempts >= self.max_attempts:
                raise FrontendRetryError('retry_attempt_limit')
            material = value_graph.thaw(self._payload, kinds)
            self._bind_candidate_owner(material['sdk'])
            self._key = idempotency_key
            self._attempted.add(idempotency_key)
            self.attempts += 1
            def execute():
                before = values._capture(material['sdk'])
                from contextlib import nullcontext
                from ..ir.source_ledger import source_text_support
                with (self._source_material.replay_resolution() if self._source_material is not None else nullcontext()), source_text_support(self._source_profile), (
                        self._ai_binding.activate() if self._ai_binding is not None else nullcontext()):
                    prepared = self._produce(material, app)
                after = values._capture(material['sdk'])
                result = dict(sdk_candidate=material['sdk'],
                    effects=dict(schema='detached-frontend-effects-v1',
                        before_sha256=hashlib.sha256(before).hexdigest(),
                        after_sha256=hashlib.sha256(after).hexdigest(),
                        changed=before != after, applied=False, execution_authorized=False))
                result[self.result_key] = prepared
                payload = self._encode_result(result)
                if (len(payload) + len(self._payload) + len(self._post_failure)
                        + getattr(self, '_extra_material_bytes', 0) > self.max_bytes):
                    raise FrontendRetryError('retry_result_byte_limit')
                self._check_current()
                return payload
            with app.facts_pool.request(app.context):
                result = app.attempt(self.stage, execute, self._classify, identity=self._identity)
            self._check_current()
            self._result = result
            return self._decode_result(result, kinds)

    def _encode_result(self, result):
        from ..application import producer_materials as values
        return values._capture(result)

    def _decode_result(self, payload, kinds):
        from ..application import value_graph
        result = value_graph.thaw(payload, kinds)
        self._bind_candidate_owner(result['sdk_candidate'])
        return result

    def _bind_candidate_owner(self, candidate):
        if self._publication_binding is not None:
            from ..application.target_materials import CDeclarationMaterial
            self._publication_binding.check()
            if type(candidate) is CDeclarationMaterial:
                candidate = candidate.base
            candidate.bind_publication_candidate(self._publication_service)

    def _produce(self, material, app):
        from .prepare_vi import prepare_vi
        missing = []
        def fetch(path):
            if str(path) not in self._source_material.responses:
                missing.append(str(path))
                raise FrontendRetryError('retry_dependency_material_incomplete')
            return self._source_material.responses[str(path)]
        prepared = prepare_vi(Path(material['vi_path']), material['pseudo'], material['subvi_info'],
                          material['sdk'], facts_access=app.facts_access,
                          fetch_fn=fetch if self._source_material is not None else None,
                          ai_fn=self._ai_binding.semantic() if self._ai_binding is not None else None)
        # The legacy fetch helper catches ordinary exceptions and may infer a
        # signature. Such inference cannot make an uncaptured retry complete.
        if missing:
            raise FrontendRetryError('retry_dependency_material_incomplete')
        return prepared

    def _classify(self, payload):
        return 'success'

    def commit_sdk_effects(self, idempotency_key):
        """Apply only the stored successful candidate, under the original scope.

        The host must own this SDK exclusively; this never writes artifacts or
        converts the candidate into qualified/published source.
        """
        from ..application import producer_materials as values, value_graph
        with self._lock:
            if self.closed or self._result is None or idempotency_key != self._key:
                raise FrontendRetryError('successful_retry_required')
            self._check_current()
            if self._committed:
                return False
            if self._publication_binding is not None:
                component = getattr(self.pipeline, '_artifact_effects', None)
                if component is None or not component.active:
                    raise FrontendRetryError('live_production_component_required')
                return component.stage_retry(self, idempotency_key)
            kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
            candidate = value_graph.thaw(self._result, kinds)['sdk_candidate']
            if self._view is not None:
                from ..application.target_materials import CDeclarationMaterial
                if type(candidate) is not CDeclarationMaterial:
                    raise FrontendRetryError('c_declaration_material_required')
                candidate = candidate.base
            # Prepare the post-commit comparison before changing the live SDK.
            after = values._capture(candidate)
            component = getattr(self.pipeline, '_artifact_effects', None)
            if component is not None and component.active and self._source_material is not None:
                component.retain_source_material(self._source_material)
            tokens = self._sdk._commit_candidate_state(candidate, self._post_failure, self._tokens,
                                                       self._context, self._epoch)
            self._post_failure = after
            self._tokens = tokens
            self._committed = True
            return True

    @staticmethod
    def _check_declaration_source():
        if (any(getattr(owner, name) is not value or getattr(value, '__code__', None) is not code
                for owner, name, value, code in _SOURCE_BINDINGS)
                or _SOURCE_IDENTITY.capture.__func__ is not _SOURCE_CAPTURE
                or _SOURCE_CAPTURE.__code__ is not _SOURCE_CAPTURE_CODE):
            raise FrontendRetryError('retry_source_validator_changed')

    @staticmethod
    def _check_profile_implementation():
        from ..common.native_snapshot import matches_native_namespace
        from ..application.producer_materials import _metadata
        from ..ir import source_ledger
        if not matches_native_namespace(source_ledger._RETRY_NATIVE, _metadata):
            raise FrontendRetryError('retry_source_profile_implementation_changed')


from ..batch import freshness as _freshness
_SOURCE_IDENTITY = _freshness.SourceIdentity
_SOURCE_CAPTURE = _SOURCE_IDENTITY.capture.__func__
_SOURCE_CAPTURE_CODE = _SOURCE_CAPTURE.__code__
_SOURCE_BINDINGS = tuple((owner, name, getattr(owner, name), getattr(getattr(owner, name), '__code__', None))
    for owner, names in ((_freshness, ('SourceIdentity', '_capture_file', '_file_state',
                                     '_resolve_file_path', 'load_extraction_record', 'validate_extraction_record')),
                         (_SOURCE_IDENTITY, ('to_dict',))) for name in names)
