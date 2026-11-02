"""Offline identities, extraction evidence, SCC hashing and publication tests."""
from copy import deepcopy

import pytest

from lv_trans.batch.freshness import (
    SourceIdentity, build_manifest, load_extraction_record, make_extraction_record,
    validate_extraction_record, validate_manifest,
)
from lv_trans.common.atomic import atomic_write_text
from lv_trans.registry.hashing import (
    canonical_path_digest, canonical_path_key, component_fingerprint,
    exported_dependency_fingerprint, member_intrinsic_fingerprint, stable_json_hash,
    target_entry_hash,
)


@pytest.mark.parametrize('field,value', [('model', 'other'), ('timeout_seconds', 17),
    ('base_url', 'https://synthetic.invalid/other'), ('provider_hint', 'other'),
    ('api_protocol', 'anthropic')])
def test_ai_policy_identity_tracks_executed_profile_without_secrets(field, value):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.batch.freshness import ai_policy_identity
    from lv_trans.pipeline.code_quality_gate import CodeQualityGateConfig
    import json
    gate = CodeQualityGateConfig(review_with_ai=False, max_changed_lines=27)
    config = AiConfig(enabled=True, api_key='synthetic-test-token',
                      base_url='https://synthetic.invalid/v1')
    first = resolve_ai_runtime(AiClient(config), use_ai=True)
    before = ai_policy_identity(first, quality_gate=gate)
    setattr(config, field, value)
    second = resolve_ai_runtime(AiClient(config), use_ai=True)
    assert ai_policy_identity(second, quality_gate=gate) != before
    assert ai_policy_identity(first, quality_gate=gate) == before
    assert before['timeout_seconds'] == 60
    assert before['requested'] is True and before['available'] is True
    assert before['quality_gate']['max_changed_lines'] == 27
    raw = json.dumps(before)
    assert 'synthetic-test-token' not in raw and 'synthetic.invalid' not in raw


def test_ai_policy_identity_uses_supplied_quality_policy_without_environment(monkeypatch):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.batch.freshness import ai_policy_identity
    from lv_trans.pipeline.code_quality_gate import CodeQualityGateConfig
    runtime = resolve_ai_runtime(AiClient(AiConfig(enabled=False, api_key='')), use_ai=False)
    gate = CodeQualityGateConfig(strict_review=True, max_changed_lines=19)
    monkeypatch.setenv('LV_AGENT_MAX_PATCH_LINES', 'invalid-after-capture')
    value = ai_policy_identity(runtime, quality_gate=gate)
    assert value['quality_gate']['max_changed_lines'] == 19
    assert value['quality_gate']['strict_review'] is True
    assert value['effective'] is False


def _record(tmp_path):
    vi = tmp_path / "source.vi"
    vi.write_bytes(b"current source")
    return vi, make_extraction_record(vi, "pseudo", "interface")


def test_current_extraction_and_source_changes(tmp_path):
    vi, record = _record(tmp_path)
    assert validate_extraction_record(record, vi).eligible
    assert record["source_identity"] == SourceIdentity.capture(vi).to_dict()
    vi.write_bytes(b"changed source")
    assert "source_changed" in validate_extraction_record(record, vi).reasons


@pytest.mark.parametrize("field,value,reason", [
    ("schema_version", 99, "schema_unsupported"),
    ("schema_version", True, "schema_unsupported"),
    ("source_identity", None, "source_identity_missing"),
    ("pseudo_code", "changed", "pseudo_hash_changed"),
    ("subvi_info", "changed", "subvi_hash_changed"),
    ("producer", "", "extract_provenance_missing"),
    ("errors", ["extraction failed"], "extract_failed"),
])
def test_extraction_refuses_invalid_evidence(tmp_path, field, value, reason):
    vi, record = _record(tmp_path)
    record[field] = value
    result = validate_extraction_record(record, vi)
    assert not result.eligible
    assert reason in result.reasons


def test_same_stem_and_embedded_identity(tmp_path):
    vi, record = _record(tmp_path)
    other = tmp_path / "other" / vi.name
    other.parent.mkdir()
    other.write_bytes(vi.read_bytes())
    assert canonical_path_digest(vi) != canonical_path_digest(other)
    assert canonical_path_key(vi) != canonical_path_key(other)
    assert not validate_extraction_record(record, other).eligible
    record["vi_path"] = str(other)
    assert "source_path_mismatch" in validate_extraction_record(record, vi).reasons


def test_manifest_checks_all_files_and_content(tmp_path):
    source, header, ir = (tmp_path / name for name in ("main.c", "main.h", "main.ir.json"))
    for path in (source, header, ir):
        path.write_text("original", encoding="utf-8")
    files = build_manifest("c", source, header, ir=ir)
    assert validate_manifest(files, "c").eligible
    source.write_text("tampered", encoding="utf-8")
    assert "artifact_hash_changed" in validate_manifest(files, "c").reasons
    header.unlink()
    assert "artifact_header_missing" in validate_manifest(files, "c").reasons
    assert not validate_manifest({"source": files["source"]}, "c").eligible


def test_nonrecursive_scc_hashes_stable_and_local():
    members = {"A": member_intrinsic_fingerprint({"source": "A"}),
               "B": member_intrinsic_fingerprint({"source": "B"})}
    edges = [("A", "B"), ("B", "A")]
    first = component_fingerprint(members, edges)
    assert first == component_fingerprint(dict(reversed(list(members.items()))), reversed(edges))
    assert first == component_fingerprint(members, edges + edges)
    exported = exported_dependency_fingerprint(first, {"leaf": "one"})
    assert exported != exported_dependency_fingerprint(first, {"leaf": "two"})
    changed = deepcopy(members)
    changed["B"] = member_intrinsic_fingerprint({"source": "changed"})
    assert first != component_fingerprint(changed, edges)
    assert target_entry_hash(exported, "python") != target_entry_hash(exported, "c")
    assert stable_json_hash({"b": 2, "a": 1}) == stable_json_hash({"a": 1, "b": 2})
    with pytest.raises(ValueError):
        component_fingerprint(members, [("A", "outside")])


def test_atomic_failure_preserves_old_file_and_removes_temporary(tmp_path, monkeypatch):
    import lv_trans.common.atomic as atomic

    path = tmp_path / "state.json"
    atomic_write_text(path, "old")
    def fail_replace(*args):
        raise OSError("injected publication interruption")
    monkeypatch.setattr(atomic.os, "replace", fail_replace)
    with pytest.raises(OSError):
        atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.iterdir()) == [path]


def test_bad_json_is_diagnostic_not_usable(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{bad", encoding="utf-8")
    record, result = load_extraction_record(path, tmp_path / "source.vi")
    assert record is None
    assert not result.eligible
    assert result.reasons == ("extract_load_failed",)


def _replace_file_on_binary_open(monkeypatch, source, replacement, *, when):
    """Replace one real file at a deterministic read boundary."""
    import os
    from pathlib import Path

    original_open = Path.open
    state = {"replaced": False, "closed": 0}

    def replace():
        assert not state["replaced"]
        state["replaced"] = True
        os.replace(str(replacement), str(source))

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            result = self.stream.__exit__(*args)
            state["closed"] += 1
            if when == "close" and not state["replaced"]:
                replace()
            return result

    def opened(path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if path != source or mode != "rb" or state["replaced"]:
            return original_open(path, *args, **kwargs)
        if when == "open":
            replace()
        return Reader(original_open(path, *args, **kwargs))

    monkeypatch.setattr(Path, "open", opened)
    return state


@pytest.mark.parametrize("operation", [
    "source", "manifest_file", "extraction_validation", "manifest_validation",
])
@pytest.mark.parametrize("when", ["open", "close"])
def test_file_evidence_rejects_replacement_preserving_size_and_mtime(
        tmp_path, monkeypatch, operation, when):
    import os
    from lv_trans.batch.freshness import ManifestFile

    source = tmp_path / "MixedCase.vi"
    source.write_bytes(b"one")
    old_stat = source.stat()
    record = make_extraction_record(source, "pseudo", "interface")
    manifest = build_manifest("python", source)
    replacement = tmp_path / "replacement.vi"
    replacement.write_bytes(b"two")
    os.utime(str(replacement), ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert source.stat().st_ino != replacement.stat().st_ino
    state = _replace_file_on_binary_open(monkeypatch, source, replacement, when=when)

    if operation == "source":
        with pytest.raises(OSError, match="Source changed while hashing"):
            SourceIdentity.capture(source)
    elif operation == "manifest_file":
        with pytest.raises(OSError, match="Source changed while hashing"):
            ManifestFile.capture(source)
    elif operation == "extraction_validation":
        result = validate_extraction_record(record, source)
        assert not result.eligible
        assert result.reasons == ("source_unavailable",)
    else:
        result = validate_manifest(manifest, "python")
        assert not result.eligible
        assert result.reasons == ("artifact_hash_changed",)

    assert state["replaced"] and state["closed"] == 1
    assert (source.stat().st_size, source.stat().st_mtime_ns) == (
        old_stat.st_size, old_stat.st_mtime_ns)
    assert source.stat().st_ino != old_stat.st_ino
    assert source.read_bytes() == b"two"


def _instrument_binary_reader(monkeypatch, source, *, read=None, on_close=None):
    from pathlib import Path

    original_open = Path.open
    state = {"opens": 0, "reads": [], "closed": 0}

    class Reader:
        def __init__(self, stream):
            self.stream = stream
            state["stream"] = stream
            state["fd"] = stream.fileno()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            self.stream.__enter__()
            return self

        def read(self, size):
            state["reads"].append(size)
            return read(self.stream, size, state) if read else self.stream.read(size)

        def __exit__(self, *args):
            result = self.stream.__exit__(*args)
            state["closed"] += 1
            if on_close:
                on_close(state)
            return result

    def opened(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if path == source and mode == "rb":
            state["opens"] += 1
            return Reader(stream)
        return stream

    monkeypatch.setattr(Path, "open", opened)
    return state


@pytest.mark.parametrize("length", [0, 3, 131073])
@pytest.mark.parametrize("chunk_size", [3, 65536])
def test_file_capture_streams_short_reads_once_and_preserves_fields(
        tmp_path, monkeypatch, length, chunk_size):
    import hashlib
    from lv_trans.batch.freshness import ManifestFile

    source = tmp_path / "MixedCase.vi"
    data = b"x" * length
    source.write_bytes(data)
    original = source.stat()
    expected_source = {
        "path_key": canonical_path_key(source), "size": length,
        "mtime_ns": original.st_mtime_ns, "sha256": hashlib.sha256(data).hexdigest(),
    }
    expected_manifest = {
        "path": str(source.resolve()), "size": length, "sha256": expected_source["sha256"],
    }

    def short_read(stream, size, state):
        assert 0 < size <= 65536
        return stream.read(min(size, chunk_size))

    state = _instrument_binary_reader(monkeypatch, source, read=short_read)
    assert SourceIdentity.capture(source).to_dict() == expected_source
    assert state["opens"] == state["closed"] == 1 and state["stream"].closed
    assert len(state["reads"]) == (length + chunk_size - 1) // chunk_size + 1
    assert ManifestFile.capture(source).to_dict() == expected_manifest
    assert state["opens"] == state["closed"] == 2 and state["stream"].closed


@pytest.mark.parametrize("stage", ["read", "fstat_before", "fstat_after", "path_after", "close"])
def test_file_capture_failure_closes_without_retry(tmp_path, monkeypatch, stage):
    import os
    from pathlib import Path

    source = tmp_path / "source.vi"
    source.write_bytes(b"one")

    def read(stream, size, state):
        if stage == "read":
            raise OSError("injected read failure")
        return stream.read(size)

    def close(state):
        if stage == "close":
            raise OSError("injected close failure")

    state = _instrument_binary_reader(monkeypatch, source, read=read, on_close=close)
    original_fstat = os.fstat
    original_stat = Path.stat
    fstat_calls = []

    def observed(fd):
        if fd == state.get("fd"):
            fstat_calls.append(fd)
            target = 1 if stage == "fstat_before" else 2
            if stage.startswith("fstat") and len(fstat_calls) == target:
                raise OSError("injected fstat failure")
        return original_fstat(fd)

    def path_stat(path, *args, **kwargs):
        if path == source and state["closed"] and stage == "path_after":
            raise OSError("injected path failure")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "fstat", observed)
    monkeypatch.setattr(Path, "stat", path_stat)
    with pytest.raises(OSError, match="injected"):
        SourceIdentity.capture(source)
    assert state["opens"] == state["closed"] == 1 and state["stream"].closed


@pytest.mark.parametrize("mutation", ["append", "truncate"])
def test_file_capture_rejects_observable_write_during_read(tmp_path, monkeypatch, mutation):
    from pathlib import Path

    source = tmp_path / "source.vi"
    source.write_bytes(b"original")
    original_open = Path.open

    def read(stream, size, state):
        chunk = stream.read(size)
        if len(state["reads"]) == 1:
            with original_open(source, "ab" if mutation == "append" else "wb") as writer:
                writer.write(b"changed" if mutation == "append" else b"")
        return chunk

    state = _instrument_binary_reader(monkeypatch, source, read=read)
    with pytest.raises(OSError, match="Source changed while hashing"):
        SourceIdentity.capture(source)
    assert state["opens"] == state["closed"] == 1 and state["stream"].closed


def test_file_capture_rejects_premature_eof(tmp_path, monkeypatch):
    source = tmp_path / "source.vi"
    source.write_bytes(b"not empty")
    state = _instrument_binary_reader(monkeypatch, source, read=lambda *args: b"")
    with pytest.raises(OSError, match="Source changed while hashing"):
        SourceIdentity.capture(source)
    assert state["opens"] == state["closed"] == 1 and len(state["reads"]) == 1


def test_file_capture_rejects_unavailable_descriptor_identity(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace

    source = tmp_path / "source.vi"
    source.write_bytes(b"one")
    state = _instrument_binary_reader(monkeypatch, source)
    original_fstat = os.fstat

    def observed(fd):
        value = original_fstat(fd)
        if fd != state.get("fd"):
            return value
        return SimpleNamespace(st_ino=0)

    monkeypatch.setattr(os, "fstat", observed)
    with pytest.raises(OSError, match="File identity unavailable"):
        SourceIdentity.capture(source)
    assert state["opens"] == state["closed"] == 1 and state["reads"] == []


def test_file_capture_rejects_special_file_before_open(tmp_path, monkeypatch):
    import stat
    from pathlib import Path
    from types import SimpleNamespace

    source = tmp_path / "source.vi"
    source.write_bytes(b"one")
    original_stat = Path.stat
    state = _instrument_binary_reader(monkeypatch, source)

    def path_stat(path, *args, **kwargs):
        if path == source:
            return SimpleNamespace(st_mode=stat.S_IFIFO)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", path_stat)
    with pytest.raises(OSError, match="Source is not a regular file"):
        SourceIdentity.capture(source)
    assert state["opens"] == 0


@pytest.mark.parametrize("operation", ["source", "manifest"])
def test_file_capture_rejects_observed_path_redirect(tmp_path, monkeypatch, operation):
    from pathlib import Path
    from lv_trans.batch.freshness import ManifestFile

    source, other = tmp_path / "source.vi", tmp_path / "other.vi"
    source.write_bytes(b"one")
    other.write_bytes(b"two")
    state = _instrument_binary_reader(monkeypatch, source)
    original_resolve = Path.resolve

    def resolved(path, *args, **kwargs):
        if path == source and state["closed"]:
            return other
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolved)
    capture = SourceIdentity.capture if operation == "source" else ManifestFile.capture
    with pytest.raises(OSError, match="Source changed while hashing"):
        capture(source)
    assert state["opens"] == state["closed"] == 1


def test_source_identity_capture_preserves_subclass(tmp_path):
    class Identity(SourceIdentity):
        pass

    source = tmp_path / "source.vi"
    source.write_bytes(b"one")
    assert type(Identity.capture(source)) is Identity
    assert Identity.capture(source).to_dict() == SourceIdentity.capture(source).to_dict()


@pytest.mark.parametrize("reader_name", ["load_pseudo_records", "load_pseudo_cache"])
def test_extraction_cache_readers_reject_file_replaced_during_capture(
        tmp_path, monkeypatch, reader_name):
    import json
    import os
    from lv_trans.graph import deps_first
    from lv_trans.output_layout import extract_record_path

    source = tmp_path / "source.vi"
    source.write_bytes(b"one")
    original = source.stat()
    path = extract_record_path(tmp_path / "out", source)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(make_extraction_record(source, "pseudo", "interface")), encoding="utf-8")
    replacement = tmp_path / "replacement.vi"
    replacement.write_bytes(b"two")
    os.utime(str(replacement), ns=(original.st_atime_ns, original.st_mtime_ns))
    state = _replace_file_on_binary_open(monkeypatch, source, replacement, when="close")
    assert getattr(deps_first, reader_name)(path.parent) == {}
    assert state["replaced"] and state["closed"] == 1


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("operation", ["source", "manifest"])
def test_file_capture_path_resolution_failure_uses_io_error_model(
        tmp_path, monkeypatch, when, operation):
    from pathlib import Path

    source = tmp_path / "source.vi"
    source.write_bytes(b"one")
    manifest = build_manifest("python", source)
    state = _instrument_binary_reader(monkeypatch, source)
    original_resolve = Path.resolve

    def resolved(path, *args, **kwargs):
        if path == source and (when == "before" or state["closed"]):
            raise RuntimeError("controlled path resolution failure")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolved)
    if operation == "source":
        with pytest.raises(OSError, match="Source path could not be resolved") as error:
            SourceIdentity.capture(source)
        assert isinstance(error.value.__cause__, RuntimeError)
    else:
        result = validate_manifest(manifest, "python")
        assert not result.eligible and result.reasons == ("artifact_source_missing",)
    expected = 0 if when == "before" else 1
    assert state["opens"] == state["closed"] == expected
    if expected:
        assert state["stream"].closed


@pytest.mark.parametrize("length,chunk_size", [(0, 7), (65539, 101)])
def test_retained_file_snapshot_hashes_the_exact_consumed_short_reads(tmp_path, monkeypatch, length, chunk_size):
    import hashlib
    from lv_trans.batch.freshness import _capture_file
    source = tmp_path / "snapshot.py"
    payload = b"x" * length
    source.write_bytes(payload)
    def short_read(stream, size, state):
        return stream.read(min(size, chunk_size))
    state = _instrument_binary_reader(monkeypatch, source, read=short_read)
    resolved, key, observed, digest, consumed = _capture_file(source, retain_bytes=True)
    assert consumed == payload and digest == hashlib.sha256(consumed).hexdigest()
    assert observed.st_size == len(consumed) and resolved == source.resolve()
    assert key == canonical_path_key(source)
    assert state["opens"] == state["closed"] == 1 and state["stream"].closed
    assert len(state["reads"]) == (length + chunk_size - 1) // chunk_size + 1


@pytest.mark.parametrize("when", ["open", "close"])
def test_retained_file_snapshot_rejects_same_size_mtime_replacement(tmp_path, monkeypatch, when):
    import os
    from lv_trans.batch.freshness import _capture_file
    source, replacement = tmp_path / "source.py", tmp_path / "replacement.py"
    source.write_bytes(b"one")
    before = source.stat()
    replacement.write_bytes(b"two")
    os.utime(str(replacement), ns=(before.st_atime_ns, before.st_mtime_ns))
    state = _replace_file_on_binary_open(monkeypatch, source, replacement, when=when)
    with pytest.raises(OSError, match="Source changed while hashing"):
        _capture_file(source, retain_bytes=True)
    assert state["replaced"] and state["closed"] == 1


@pytest.mark.parametrize("failure", ["short", "write"])
def test_retained_file_snapshot_rejects_changed_read_and_closes(tmp_path, monkeypatch, failure):
    from lv_trans.batch.freshness import _capture_file
    source = tmp_path / "source.py"
    source.write_bytes(b"one")
    def changed_read(stream, size, state):
        if failure == "short":
            return b""
        if len(state["reads"]) == 1:
            source.write_bytes(b"longer")
        return stream.read(size)
    state = _instrument_binary_reader(monkeypatch, source, read=changed_read)
    with pytest.raises(OSError, match="Source changed while hashing"):
        _capture_file(source, retain_bytes=True)
    assert state["opens"] == state["closed"] == 1 and state["stream"].closed
