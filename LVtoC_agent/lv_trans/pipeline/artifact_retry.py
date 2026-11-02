"""Bounded same-request codegen/review reentry, without output-file replay."""
from dataclasses import fields, replace
from contextlib import nullcontext
import hashlib

from .frontend_retry import FrontendRetry, FrontendRetryError, _DeclarationBinding


class ArtifactStageRetry(FrontendRetry):
    slot = '_artifact_retry'
    result_key = 'value'

    @staticmethod
    def _quality_native():
        from ..common.native_snapshot import matches_native_namespace
        from ..application import producer_materials as values
        from ..agents import code_reviewer
        from . import code_quality_gate
        return all(matches_native_namespace(snapshot, values._metadata) for snapshot in (
            code_reviewer._RETRY_POLICY_NATIVE, code_quality_gate._RETRY_POLICY_NATIVE))

    def _check_request(self):
        super()._check_request()
        if any(getattr(module, name) is not function or function.__code__ is not code
               for module, name, function, code in _SOURCE_VALIDATORS):
            raise FrontendRetryError('artifact_validator_changed')
        view = getattr(self, '_view', None)
        if view is not None:
            from ..application import producer_materials as values
            self._check_source_implementation()
            material, _binding = view.retry_material()
            if (not view.matches_retry_binding(self._view_binding)
                    or hashlib.sha256(values._capture(material.entries)).digest() != self._view_entries):
                raise FrontendRetryError('c_declaration_material_changed')
            self._check_source_implementation()
            super()._check_request()
        if self.stage == 'review' and not self._quality_native():
            raise FrontendRetryError('quality_implementation_changed')

    def _capture_stage(self, work, sdk, stage, inputs):
        from ..application import producer_materials as values
        from ..application.target_materials import CDeclarationView
        view = sdk if type(sdk) is CDeclarationView else None
        self._vi_path = work.vi_path
        self.stage = stage
        self._view = None
        self._extra_base_bytes = 64 if view is not None else 0
        super().capture(work, view._base if view is not None else sdk, None)
        with self._lock:
            if self._payload is None:
                return
            if stage == 'review' and not self._quality_native():
                self._payload = None
                self.reason = 'quality_implementation_changed'
                return
            try:
                if self._source_profile is not None:
                    module, binding = self._freeze_source_module(inputs['module'])
                    inputs = dict(inputs, module=module, source_text_binding=binding)
                if view is not None:
                    sdk, self._view_binding = view.retry_material()
                    self._view_entries = hashlib.sha256(values._capture(sdk.entries)).digest()
                    self._view = view
                    self._declaration_binding = _DeclarationBinding(view, sdk, self._view_binding)
                payload = values._capture(dict(inputs, sdk=sdk))
                if len(payload) + self._extra_material_bytes > self.max_bytes:
                    raise FrontendRetryError('retry_material_byte_limit')
                self.stage = stage
                self._identity = replace(self._identity, stage=stage,
                    materials=self._identity.materials +
                              (('complete_producer_material', hashlib.sha256(payload).hexdigest()),))
                self._payload = payload
                self.reason = 'awaiting_' + stage + '_failure'
            except (ValueError, TypeError, RuntimeError):
                self._payload = None
                self.reason = 'unsupported_artifact_material'

    def failed(self, sdk):
        view = getattr(self, '_view', None)
        return super().failed(view._base if view is sdk else sdk)

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self._view = self._view_binding = self._view_entries = None
            self._extra_material_bytes = 0

    def capture_codegen(self, work, sdk, subvis, target):
        if target not in work.targets:
            raise FrontendRetryError('retry_target_outside_request')
        self._capture_stage(work, sdk, 'codegen', dict(module=work.module, subvis=subvis,
            target=target, use_llm=(target.value == 'python' and self.pipeline._use_llm_codegen
                                   and self.pipeline._ai_runtime.effective)))

    def capture_quality(self, work, sdk, arguments):
        self._capture_stage(work, sdk, 'review', dict(arguments=arguments, module=work.module,
            vi_path=str(work.vi_path), run_exec=work.run_exec, source_identity=work.source_identity))

    def _produce(self, material, app):
        self._restore_source_module(material)
        if self.stage == 'codegen':
            from ..codegen import generate_from_ir
            return generate_from_ir(material['module'], material['subvis'], material['target'],
                use_llm=material['use_llm'], sdk=material['sdk'], facts_access=app.facts_access,
                ai_client=self._ai_binding.client if self._ai_binding is not None else None)
        if self.stage == 'review':
            from .code_quality_gate import run_code_quality_gate
            result = run_code_quality_gate(**material['arguments'], write_report=False,
                ai_runtime=self._ai_binding.runtime if self._ai_binding is not None else None)
            if self._source_profile is not None:
                from ..ir.source_ledger import check_result
                check_result(material['module'], material['arguments']['quality_report'], result.source)
            return result
        raise FrontendRetryError('unsupported_retry_stage')

    def _restore_source_module(self, material):
        if self._source_profile is not None:
            self._thaw_source_module(material['module'], material['source_text_binding'])

    @staticmethod
    def _freeze_source_module(module):
        from ..ir.source_ledger import validate_module
        from ..application.emission_materials import _MODULE
        names = ('_source_text_profile', '_source_text_sha256', '_source_text_interface')
        if (type(module) is not _MODULE
                or set(vars(module)) != {field.name for field in fields(_MODULE)} | set(names)):
            raise FrontendRetryError('source_profile_module_material_required')
        validate_module(module, required=True)
        return replace(module), {name: vars(module)[name] for name in names}

    @staticmethod
    def _thaw_source_module(module, binding):
        from ..ir.source_ledger import validate_module
        if set(binding) != {'_source_text_profile', '_source_text_sha256', '_source_text_interface'}:
            raise FrontendRetryError('source_profile_module_material_required')
        for name, value in binding.items():
            setattr(module, name, value)
        validate_module(module, required=True)
        return module

    def commit_sdk_effects(self, idempotency_key):
        from ..application import producer_materials as values, value_graph
        with self._lock:
            if self.closed or self._result is None:
                raise FrontendRetryError('successful_retry_required')
            component = getattr(self.pipeline, '_artifact_effects', None)
            if component is not None and component.active:
                return component.stage_retry(self, idempotency_key)
            if self.stage != 'review':
                raise FrontendRetryError('quality_stage_result_required')
            kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
            result = value_graph.thaw(self._result, kinds)['value']
            if result.blocked:
                raise FrontendRetryError('quality_stage_blocked')
            return super().commit_sdk_effects(idempotency_key)

    def commit_converted_artifact(self, idempotency_key):
        """Commit the retained Python review candidate to the request-local SDK.

        No file/registry publication or qualification is granted. Only frozen
        successful stage output is consumed; caller-returned copies are ignored.
        """
        from pathlib import Path
        from ..application import producer_materials as values, value_graph
        from ..sdk.library import _SDK_EFFECT_LOCK
        from ..ir.serialize import module_to_dict
        from ..types.naming import vi_to_function_name
        from ..contracts.targets import TargetLanguage
        with self._lock, (self._publication_binding.guard() if self._publication_binding is not None
                         else nullcontext()), _SDK_EFFECT_LOCK:
            if (self.closed or self._result is None or self._payload is None
                    or idempotency_key != self._key or self.stage != 'review'):
                raise FrontendRetryError('successful_review_required')
            self._check_current()
            kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
            material = value_graph.thaw(self._payload, kinds)
            self._restore_source_module(material)
            self._check_artifact_source(material)
            self._check_current()
            if getattr(self, '_artifact_committed', False):
                return False
            result = value_graph.thaw(self._result, kinds)
            gate, module = result['value'], material['module']
            arguments = material['arguments']
            if (arguments['target'] != 'python' or gate.blocked
                    or gate.readability.get('contract', {}).get('status') != 'passed'
                    or (module.interface_status == 'declared' and module.dataflow_status != 'complete')
                    or getattr(arguments.get('lowering_report'), 'has_unlowered', False)):
                raise FrontendRetryError('converted_artifact_contract_required')
            if material['run_exec']:
                raise FrontendRetryError('original_runtime_evidence_required')
            from .validate import validate_python_source, validate_conversion_result
            if not validate_python_source(gate.source)['syntax_ok']:
                raise FrontendRetryError('converted_artifact_syntax_failed')
            checks = validate_conversion_result(source=gate.source, vi_name=module.vi_name)['checks']
            if any(not row['ok'] and row['item'] in ('no_ter_residual', 'no_ctl_terminal_residual')
                   for row in checks):
                raise FrontendRetryError('converted_artifact_hard_rule_failed')
            if values._capture(result['sdk_candidate']) != self._post_failure:
                raise FrontendRetryError('sdk_candidate_effects_must_be_committed_first')
            path = material['vi_path']
            key = str(Path(path).resolve()).lower()
            metadata = module_to_dict(module)
            metadata.update(function_name=vi_to_function_name(Path(path), TargetLanguage.PYTHON),
                            source_file='', target='python',
                            target_abis={'python': 'scalar-or-ordered-tuple-v1'})
            # The proposal may change exactly one converted triplet. Everything
            # else remains bound to the failed stage's complete SDK material.
            def remaining(sdk):
                return {name: ({k: v for k, v in table.items() if k != key}
                        if name in ('converted_functions', 'converted_python', 'subvi_signatures')
                        else table) for name, table in vars(sdk).items()}
            others = values._capture(remaining(self._sdk))
            other_tokens = tuple(pair for pair in self._tokens if pair[0] != key)
            def validate():
                self._check_request()
                self._check_artifact_source(material)
                if (values._capture(remaining(self._sdk)) != others
                        or tuple(pair for pair in self._sdk._effect_tokens() if pair[0] != key) != other_tokens):
                    raise FrontendRetryError('unrelated_sdk_effect_changed')
                self._check_request()
            proposal = self._sdk.prepare_converted_vi(path, metadata, gate.source,
                                                      validate=validate, context=self._context)
            # All retained post-state bytes/tokens are allocated before effects.
            expected = value_graph.thaw(self._post_failure, kinds)
            expected.add_converted_vi(path, metadata, gate.source)
            after = values._capture(expected)
            if (len(after) + len(self._payload) + len(self._result)
                    + self._extra_material_bytes > self.max_bytes):
                raise FrontendRetryError('retry_result_byte_limit')
            tokens = dict(self._tokens)
            tokens[key] = proposal._write_token
            after_tokens = tuple(sorted(tokens.items()))
            proposal.commit()
            self._post_failure, self._tokens = after, after_tokens
            self._artifact_committed = self._committed = True
            return True

    @staticmethod
    def _check_source_implementation():
        from ..batch import freshness
        if (freshness.SourceIdentity is not _SOURCE_IDENTITY
                or _SOURCE_IDENTITY.capture.__func__ is not _SOURCE_CAPTURE
                or _SOURCE_CAPTURE.__code__ is not _SOURCE_CAPTURE_CODE
                or _SOURCE_IDENTITY.to_dict is not _SOURCE_TO_DICT
                or _SOURCE_TO_DICT.__code__ is not _SOURCE_TO_DICT_CODE
                or freshness._capture_file is not _SOURCE_FILE
                or _SOURCE_FILE.__code__ is not _SOURCE_FILE_CODE):
            raise FrontendRetryError('artifact_source_validator_changed')

    @staticmethod
    def _check_artifact_source(material):
        if material['source_identity'] is None:
            return
        from pathlib import Path
        ArtifactStageRetry._check_source_implementation()
        if _SOURCE_IDENTITY.capture(Path(material['vi_path'])).to_dict() != material['source_identity']:
            raise FrontendRetryError('artifact_source_changed')
        ArtifactStageRetry._check_source_implementation()

    def _classify(self, payload):
        if self.stage != 'review':
            return 'success'
        from ..application import producer_materials as values, value_graph
        kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
        gate = value_graph.thaw(payload, kinds)['value']
        return 'failed' if gate.blocked else 'degraded' if gate.degraded else 'success'


from . import validate as _source_validation
from ..batch.freshness import SourceIdentity as _SOURCE_IDENTITY
from ..batch.freshness import _capture_file as _SOURCE_FILE
_SOURCE_CAPTURE = _SOURCE_IDENTITY.capture.__func__
_SOURCE_CAPTURE_CODE = _SOURCE_CAPTURE.__code__
_SOURCE_TO_DICT = _SOURCE_IDENTITY.to_dict
_SOURCE_TO_DICT_CODE = _SOURCE_TO_DICT.__code__
_SOURCE_FILE_CODE = _SOURCE_FILE.__code__
_SOURCE_VALIDATORS = tuple((_source_validation, name, getattr(_source_validation, name),
                           getattr(_source_validation, name).__code__)
                          for name in ('validate_python_source', 'validate_conversion_result'))
