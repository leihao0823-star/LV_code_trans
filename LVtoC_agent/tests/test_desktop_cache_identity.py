# Domain split from test_desktop_agent.py; original test bodies and final helper bindings retained.
from __future__ import annotations

import sys

from pathlib import Path

from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.batch.orchestrator import BatchResult

from lv_trans.bridge import labview_bitness

from lv_trans.bridge.client import (
    BlockingDialogError,
    OperationCanceledError,
    run_vi_async_with_polling,
    run_vi_with_timeout,
)

from lv_trans.common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractError,
    ExtractErrorCode,
)

from lv_trans.common.logger import set_log_file

from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    assistant_message_from_payload,
    compact_messages,
    content_from_payload,
    fallback_conversion_target,
    labview_instability_reason,
    model_provider_preset,
    normalize_anthropic_endpoint,
    normalize_chat_endpoint,
    normalize_model_provider,
    persisted_tool_memory,
    remembered_subvi_paths,
    recently_operated_folder_paths,
    recently_operated_vi_paths,
    requests_complete_vi_analysis,
    tool_calls_from_message,
    upsert_persisted_tool_memory,
)

from lv_trans.desktop_client import (
    _CONTINUATION_TAIL_CHARS,
    _SECTION_STUB_HEADER,
    _collect_artifact_paths,
    _continuation_bridge_message,
    _fit_messages_to_budget,
    _is_refetchable_section,
    agent_may_analyze_discovered_subvis,
    agent_may_self_read,
    pending_subvi_reads,
)

from lv_trans.desktop_client import announces_pending_tool_work

from lv_trans.desktop_client import vi_access_instruction

from lv_trans.desktop_runtime import (
    desktop_runtime_problem,
    missing_desktop_modules,
)

from lv_trans.desktop_tools import (
    DesktopToolRegistry,
    discover_existing_subvi_paths,
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    DesktopToolRegistry,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_AUTO,
    DesktopToolRegistry,
    _compact_model_value,
    build_pseudocode_outline,
    tool_result_text,
)

from lv_trans.desktop_tools import DesktopToolRegistry, VI_PERMISSION_AUTO

from lv_trans.desktop_tools import discover_existing_subvi_paths

from tempfile import TemporaryDirectory

from types import SimpleNamespace

from unittest.mock import patch

import json

import os

import pytest

import struct

import threading

import time

def _registry(mode, output_root):
    registry = DesktopToolRegistry(output_root=output_root)
    registry.set_user_approved_paths([], [])
    registry.authorize_from_messages([])
    registry.set_permission_mode(mode)
    return registry

def _make_signature(path):
    from lv_trans.sdk.library import ParamSignature, SubVISignature

    return SubVISignature(
        path=str(path),
        description="cached",
        params=[ParamSignature(name="x", label="x", type_name="I32")],
        returns=[ParamSignature(name="y", label="y", type_name="F64", is_indicator=True)],
    )

def _has_sig_for(reg, vi_path):
    target = DesktopToolRegistry._norm_vi_path(str(vi_path))
    return any(
        DesktopToolRegistry._norm_vi_path(str(k)) == target
        for k in reg._sdk.subvi_signatures
    )

def test_sdk_cache_persists_and_loads_signatures_only():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Sub.vi"
        vi.write_bytes(b"v1")
        reg1 = DesktopToolRegistry(output_root=root)
        reg1._sdk.subvi_signatures[str(vi)] = _make_signature(vi)
        # converted_functions 不应跨会话回灌（仅复用签名）
        reg1._sdk.converted_functions[str(vi).lower()] = {"vi_name": "Sub"}
        reg1._snapshot_signature_mtimes()
        reg1._save_sdk_cache()

        # 模拟下个会话：新 registry 从同一缓存目录加载
        reg2 = DesktopToolRegistry(output_root=root)
        assert _has_sig_for(reg2, vi)
        assert not reg2._sdk.converted_functions

def test_sdk_cache_invalidates_when_vi_mtime_advances():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Sub.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg._sdk.subvi_signatures[str(vi)] = _make_signature(vi)
        reg._snapshot_signature_mtimes()

        # 模拟 VI 被外部编辑：内容变化 + mtime 明确推后
        future = time.time() + 1000
        vi.write_bytes(b"v2-edited")
        os.utime(str(vi), (future, future))

        reg._invalidate_stale_signatures()
        assert not _has_sig_for(reg, vi)

def test_sdk_cache_keeps_entry_when_vi_unchanged():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Sub.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg._sdk.subvi_signatures[str(vi)] = _make_signature(vi)
        reg._snapshot_signature_mtimes()
        before = dict(reg._sdk.subvi_signatures)

        reg._invalidate_stale_signatures()  # mtime 未变 → 保留
        assert _has_sig_for(reg, vi)
        assert reg._sdk.subvi_signatures == before

def test_cached_extraction_reuses_inspected_pseudo_and_subvi_info():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._inspect_cache[key] = {"ok": True, "canceled": False}
        reg._pseudo_source_cache[key] = "def Demo(x):\n    return x\n"
        reg._subvi_info_cache[key] = "subvi info blob"

        pseudo, subvi_info = reg._cached_extraction(vi)
        assert pseudo == "def Demo(x):\n    return x\n"
        assert subvi_info == "subvi info blob"

def test_cached_extraction_returns_none_when_vi_changed():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._inspect_cache[key] = {"ok": True, "canceled": False}
        reg._pseudo_source_cache[key] = "def Demo(x):\n    return x\n"

        # 编辑 VI：size + mtime 都变 → cache key 变 → 不复用（重新提取）
        future = time.time() + 1000
        vi.write_bytes(b"v2-edited-with-different-length-content")
        os.utime(str(vi), (future, future))
        assert reg._cached_extraction(vi) is None

def test_inspection_cache_rejects_same_size_and_mtime_content_change(tmp_path):
    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path)
    key = reg._inspection_cache_key(vi)
    reg._inspect_cache[key] = {"ok": True, "canceled": False}
    reg._pseudo_source_cache[key] = "old pseudo"
    reg._subvi_info_cache[key] = "old interface"
    reg._record_pseudocode_coverage(vi, 10, 0, 10)
    original = vi.stat()

    vi.write_bytes(b"v2")
    os.utime(str(vi), ns=(original.st_atime_ns, original.st_mtime_ns))
    current = vi.stat()
    assert (current.st_size, current.st_mtime_ns) == (original.st_size, original.st_mtime_ns)
    assert reg._inspection_cache_key(vi) != key
    assert reg._cached_extraction(vi) is None
    assert reg._pseudocode_coverage_report(vi) is None

def test_cached_extraction_refuses_unreadable_source_identity(tmp_path, monkeypatch):
    from lv_trans.batch.freshness import SourceIdentity

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path)
    key = reg._inspection_cache_key(vi)
    reg._inspect_cache[key] = {"ok": True, "canceled": False}
    reg._pseudo_source_cache[key] = "old pseudo"

    def unavailable(cls, path):
        raise OSError("source identity unavailable")

    monkeypatch.setattr(SourceIdentity, "capture", classmethod(unavailable))
    assert reg._cached_extraction(vi) is None

def test_cached_extraction_skips_canceled_or_failed_inspect():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._pseudo_source_cache[key] = "def Demo(x):\n    return x\n"

        # 取消的 inspect 不复用（伪代码可能不完整）
        reg._inspect_cache[key] = {"ok": True, "canceled": True}
        assert reg._cached_extraction(vi) is None
        # 失败的 inspect 不复用
        reg._inspect_cache[key] = {"ok": False, "canceled": False}
        assert reg._cached_extraction(vi) is None

def _fake_agent_factory(results):
    """LvTransAgent 替身：按序弹出预设 extract 结果（替代 COM）。"""
    queue = list(results)

    class _FakeAgent:
        def __init__(self, client=None):
            self.client = client or SimpleNamespace(close=lambda: None)

        def extract(self, task):
            if queue:
                return queue.pop(0)
            return SimpleNamespace(pseudo_code="", subvi_info="", errors=[], error_codes=[])

    return _FakeAgent

def test_inspect_vi_reextracts_after_same_stat_content_change(tmp_path):
    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg.set_stop_event(threading.Event())
    old = SimpleNamespace(pseudo_code="old pseudo", subvi_info="old interface", errors=[], error_codes=[])
    new = SimpleNamespace(pseudo_code="new pseudo", subvi_info="new interface", errors=[], error_codes=[])
    with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([old, new])):
        first = reg._inspect_vi(vi)
        original = vi.stat()
        vi.write_bytes(b"v2")
        os.utime(str(vi), ns=(original.st_atime_ns, original.st_mtime_ns))
        second = reg._inspect_vi(vi)
    assert first["pseudo_code"] == "old pseudo"
    assert second["pseudo_code"] == "new pseudo"
    assert reg._cached_extraction(vi) == ("new pseudo", "new interface")

def _replace_vi_preserving_stat(vi):
    original = vi.stat()
    vi.write_bytes(b"v2")
    os.utime(str(vi), ns=(original.st_atime_ns, original.st_mtime_ns))
    assert (vi.stat().st_size, vi.stat().st_mtime_ns) == (original.st_size, original.st_mtime_ns)

@pytest.mark.parametrize("unavailable", [False, True])
def test_inspect_rejects_source_change_or_io_failure_during_extract(tmp_path, monkeypatch, unavailable):
    from lv_trans.batch.freshness import SourceIdentity

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_stop_event(threading.Event())

    class FakeAgent:
        client = SimpleNamespace(close=lambda: None)

        def extract(self, task):
            if unavailable:
                def fail(cls, path):
                    raise OSError("source unavailable after extraction")
                monkeypatch.setattr(SourceIdentity, "capture", classmethod(fail))
            else:
                _replace_vi_preserving_stat(vi)
            return SimpleNamespace(pseudo_code="old pseudo", subvi_info="", errors=[], error_codes=[])

    with pytest.raises(OSError):
        reg._inspect_vi(vi, agent=FakeAgent())
    assert not reg._inspect_cache
    assert not reg._pseudo_source_cache
    assert not reg._inspected_source_identities
    assert not reg._pseudo_coverage
    assert reg._failure_ledger.session_healthy

def test_inspect_cache_hit_cannot_mark_replacement_as_read(tmp_path, monkeypatch):
    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    key = reg._inspection_cache_key(vi)
    reg._inspect_cache[key] = {"ok": True, "pseudo_code": "old pseudo"}
    reg._pseudo_source_cache[key] = "old pseudo"
    original = reg._record_inspection

    def replace_before_record(*args, **kwargs):
        _replace_vi_preserving_stat(vi)
        return original(*args, **kwargs)

    monkeypatch.setattr(reg, "_record_inspection", replace_before_record)
    with pytest.raises(OSError):
        reg._inspect_vi(vi)
    assert reg._cached_extraction(vi) is None
    assert not reg._currently_inspected_paths()
    assert reg._pseudocode_coverage_report(vi) is None

def test_section_rejects_replacement_after_payload_lookup(tmp_path, monkeypatch):
    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")

    def inspect(path):
        _replace_vi_preserving_stat(vi)
        return {"ok": True, "pseudo_code": "old pseudo"}

    monkeypatch.setattr(reg, "_inspect_vi", inspect)
    with pytest.raises(OSError):
        reg._read_vi_section(vi, 0, 500)
    assert not reg._pseudo_coverage
    assert not reg._inspected_source_identities

def test_analysis_completion_cannot_cover_replacement_after_merge_check(tmp_path, monkeypatch):
    from lv_trans.composition.agent_host import LegacyAgentHostAdapter

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    host = LegacyAgentHostAdapter(reg)
    host.begin([str(vi)])
    original = host._may_merge

    def replace_after_check(path):
        accepted = original(path)
        if accepted:
            _replace_vi_preserving_stat(vi)
        return accepted

    monkeypatch.setattr(host, "_may_merge", replace_after_check)
    assert host.mark_analyzed(str(vi), 100) is False
    assert not reg._currently_inspected_paths()
    assert reg._pseudocode_coverage_report(vi) is None

def test_single_cached_material_keeps_original_identity_through_activation(tmp_path, monkeypatch):
    from lv_trans.batch.freshness import validate_extraction_record

    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    key = reg._inspection_cache_key(vi)
    reg._inspect_cache[key] = {"ok": True, "canceled": False, "vi_path": str(vi)}
    reg._pseudo_source_cache[key] = "old pseudo"
    agent = _fake_agent_factory([])()
    seen = []

    def run(path, **kwargs):
        assert kwargs.get("extraction_record") is not None
        record = json.loads(Path(kwargs["extraction_record"]).read_text(encoding="utf-8"))
        assert record["pseudo_code"] == "old pseudo"
        assert not validate_extraction_record(record, vi).eligible
        seen.append(record["source_identity"]["sha256"])
        raise OSError("source changed before pipeline admission")

    monkeypatch.setattr(reg, "_single_conversion_pipeline", lambda *args: SimpleNamespace(run=run))
    monkeypatch.setattr(reg, "_activate_client", lambda *args: _replace_vi_preserving_stat(vi))
    with pytest.raises(OSError):
        reg._convert_vi(vi, "python", agent=agent)
    assert len(seen) == 1
    assert seen[0] == key[3]
    assert reg._failure_ledger.session_healthy

def test_folder_preextract_rejects_replacement_inside_extractor(tmp_path, monkeypatch):
    vi = tmp_path / "Demo.vi"
    vi.write_bytes(b"v1")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    records = tmp_path / "records"
    records.mkdir()

    def extract(path, *, trim_source):
        _replace_vi_preserving_stat(vi)
        return {"ok": True, "vi_path": str(vi), "pseudo_code": "old pseudo", "subvi_info": ""}

    monkeypatch.setattr(reg, "_extract_vi_payload", extract)
    summaries, payloads, _, unstable, restarts = reg._preextract_conversion_paths(
        [vi], records_dir=records, progress_tool="convert_vi_folder",
    )
    assert not summaries[0]["ok"]
    assert not next(iter(payloads.values()))["pseudo_code"]
    assert not unstable and restarts == 0
    assert reg._failure_ledger.session_healthy

@pytest.mark.parametrize("cached_child", [False, True])
def test_tree_rejects_child_replacement_before_registration(tmp_path, monkeypatch, cached_child):
    main = tmp_path / "Main.vi"
    child = tmp_path / "Child.vi"
    main.write_bytes(b"v1")
    child.write_bytes(b"v1")
    reg = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    pseudo = 'result = vibridge.subvi(r"{}", left)\n'.format(child)
    result = SimpleNamespace(pseudo_code=pseudo, subvi_info="", errors=[], error_codes=[])
    if cached_child:
        key = reg._inspection_cache_key(child)
        reg._inspect_cache[key] = {"ok": True, "canceled": False}
        reg._pseudo_source_cache[key] = "old_child = 1\n"
        original = reg._cached_extraction

        def cached(path):
            value = original(path)
            if path == child:
                _replace_vi_preserving_stat(child)
            return value

        monkeypatch.setattr(reg, "_cached_extraction", cached)

    class FakeAgent:
        def extract(self, task):
            _replace_vi_preserving_stat(child)
            return SimpleNamespace(pseudo_code="old_child = 1\n", subvi_info="", errors=[], error_codes=[])

    reg._build_logic_tree(main, result, FakeAgent(), revision=reg._inspection_cache_key(main))
    assert reg._inspection_cache_key(child) not in reg._inspect_cache
    assert not reg._full_pseudo_for(child)
    assert os.path.normcase(str(child.resolve())) not in reg._logic_tree_record_by_path
    assert reg._failure_ledger.session_healthy

@pytest.mark.parametrize("cached_child", [False, True])
def test_tree_rechecks_child_after_record_write(tmp_path, monkeypatch, cached_child):
    main = tmp_path / "Main.vi"
    child = tmp_path / "Child.vi"
    main.write_bytes(b"v1")
    child.write_bytes(b"v1")
    reg = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    if cached_child:
        key = reg._inspection_cache_key(child)
        reg._inspect_cache[key] = {"ok": True, "canceled": False}
        reg._pseudo_source_cache[key] = "old_child = 1\n"
    original = reg._write_extract_record
    replaced = []

    def write(*args, **kwargs):
        record = original(*args, **kwargs)
        if args[2] == child:
            _replace_vi_preserving_stat(child)
            replaced.append(child)
        return record

    monkeypatch.setattr(reg, "_write_extract_record", write)
    artifact = SimpleNamespace(pseudo_code="old_child = 1\n", subvi_info="", errors=[], error_codes=[])
    agent = SimpleNamespace(extract=lambda task: artifact)
    root = SimpleNamespace(
        pseudo_code='result = vibridge.subvi(r"{}", left)\n'.format(child), subvi_info="",
    )
    tree = reg._build_logic_tree(main, root, agent, revision=reg._inspection_cache_key(main))
    assert tree is not None
    assert replaced == [child]
    assert tree["logic_tree_stats"]["skipped"] == 1
    assert tree["logic_tree_stats"]["succeeded"] == 1
    saved = json.loads(Path(tree["logic_tree_file"]).read_text(encoding="utf-8"))
    rejected = [node for node in saved["nodes_by_path"].values() if node["vi_path"] == str(child)]
    assert len(rejected) == 1 and rejected[0]["status"] == "skipped"
    assert "source_changed_during_extraction" in str(rejected[0]["diagnostics"])
    assert reg._cached_extraction(child) is None
    assert reg._failure_ledger.session_healthy

def test_tree_restore_rejects_same_stat_replaced_child(tmp_path):
    main = tmp_path / "Main.vi"
    child = tmp_path / "Child.vi"
    main.write_bytes(b"v1")
    child.write_bytes(b"v1")
    reg = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    artifact = SimpleNamespace(pseudo_code="child_value = 1\n", subvi_info="", errors=[], error_codes=[])
    root = SimpleNamespace(
        pseudo_code='result = vibridge.subvi(r"{}", left)\n'.format(child), subvi_info="",
    )
    tree = reg._build_logic_tree(
        main, root, SimpleNamespace(extract=lambda task: artifact), revision=reg._inspection_cache_key(main),
    )
    assert tree is not None
    _replace_vi_preserving_stat(child)
    cold = DesktopToolRegistry(output_root=tmp_path / "out")
    cold.set_user_approved_paths([str(main)], [])
    cold.authorize_from_messages([{"role": "user", "content": "读取 `{}`".format(main)}])
    assert cold.restore_logic_tree(tree["logic_tree_file"])
    assert cold._cached_extraction(main) is not None
    assert cold._cached_extraction(child) is None

def test_inspect_vi_does_not_cache_failure():
    fail = SimpleNamespace(
        pseudo_code="", subvi_info="", errors=["COM blocked by dialog"], error_codes=["E1"]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([fail])):
            payload = reg._inspect_vi(vi)
        assert payload["ok"] is False
        # 失败不入缓存 → 下次重试会重新提取（而非命中陈旧失败）
        assert not reg._inspect_cache

def test_inspect_vi_reextracts_after_failure_on_retry():
    fail = SimpleNamespace(pseudo_code="", subvi_info="", errors=["COM blocked"], error_codes=[])
    ok = SimpleNamespace(
        pseudo_code="def Demo(x):\n    return x\n", subvi_info="info", errors=[], error_codes=[]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([fail, ok])):
            first = reg._inspect_vi(vi)
            second = reg._inspect_vi(vi)
        assert first["ok"] is False
        # 重试（阻塞已解除）→ 重新提取成功，不再返回上次的失败
        assert second["ok"] is True
        assert "return x" in second["pseudo_code"]
        key = DesktopToolRegistry._inspection_cache_key(vi)
        assert reg._inspect_cache[key]["ok"] is True

def test_inspect_vi_skips_precached_failure_and_reextracts():
    ok = SimpleNamespace(
        pseudo_code="def Demo(x):\n    return x\n", subvi_info="info", errors=[], error_codes=[]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        # 模拟"本次修复前"残留的同 key 陈旧失败缓存
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._inspect_cache[key] = {"ok": False, "canceled": False, "errors": ["old COM fail"]}
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([ok])):
            payload = reg._inspect_vi(vi)
        assert payload["ok"] is True  # 跳过陈旧失败 → 重新提取成功
        assert reg._inspect_cache[key]["ok"] is True

@pytest.mark.parametrize('command', ['重新解析', '删除记忆，重新解析'])
def test_explicit_refresh_invalidates_success_cache_and_old_discovery(tmp_path, command):
    from lv_trans.desktop_client import persisted_tool_memory
    vi = tmp_path / 'Main.vi'
    vi.write_bytes(b'unchanged source')
    reg = DesktopToolRegistry(output_root=tmp_path / 'out')
    reg.set_stop_event(threading.Event())
    initial = {'role': 'user', 'content': str(vi)}
    reg.authorize_from_messages([initial])
    values = [SimpleNamespace(pseudo_code=value, subvi_info='info', errors=[], error_codes=[])
              for value in ['old = 1', 'fresh = 2']]
    with patch('lv_trans.desktop_tools.LvTransAgent', _fake_agent_factory(values)):
        first = reg.execute('inspect_vi', {'vi_path': str(vi)})
        reg._logic_tree_pseudo_by_path['old'] = 'old tree'
        reg._logic_tree_record_by_path['old'] = 'old record'
        reg._logic_tree_file_by_path['old'] = 'old tree file'
        reg._sdk.subvi_signatures['old'] = object()
        reg._sig_mtimes['old'] = 1.0
        reg.authorize_from_messages([initial, persisted_tool_memory('inspect_vi', first),
                                     {'role': 'user', 'content': command}])
        assert not reg._inspect_cache and not reg._pseudo_source_cache and not reg._pseudo_coverage
        assert not reg._logic_tree_pseudo_by_path and not reg._logic_tree_record_by_path
        assert not reg._logic_tree_file_by_path and not reg._sdk.subvi_signatures
        assert not reg._main_to_subvis and not reg._sig_mtimes
        second = reg.execute('inspect_vi', {'vi_path': str(vi)})
    assert second['pseudo_code'] == 'fresh = 2' and first['pseudo_code'] == 'old = 1'
    assert vi.read_bytes() == b'unchanged source'


def test_explicit_vi_in_approved_folder_does_not_require_folder_scan(tmp_path):
    folder = tmp_path / 'selected'
    folder.mkdir()
    vi = folder / 'Main.vi'
    vi.write_bytes(b'source')
    outside = tmp_path / 'selected-copy' / 'Main.vi'
    outside.parent.mkdir()
    outside.write_bytes(b'other')
    reg = DesktopToolRegistry(output_root=tmp_path / 'out')
    reg.set_user_approved_paths([], [str(folder)])
    reg.authorize_from_messages([{'role': 'user', 'content': str(vi)}])
    assert reg._validated_vi_path(str(vi)) == vi.resolve()
    with pytest.raises(PermissionError, match='附件选择'):
        reg._validated_vi_path(str(outside))
    assert reg._approved_vi_paths == set()


def test_inspect_vi_still_caches_success():
    ok = SimpleNamespace(
        pseudo_code="def Demo(x):\n    return x\n", subvi_info="info", errors=[], error_codes=[]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([ok])):
            first = reg._inspect_vi(vi)
            second = reg._inspect_vi(vi)  # 应命中缓存，不再 extract
        assert first["ok"] is True
        assert second["ok"] is True  # queue 只有一个 ok；未重新 extract 说明命中了缓存

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

@pytest.fixture
def registry(tmp_path, monkeypatch):
    main = tmp_path / "Main.vi"
    child_a = tmp_path / "Child A.vi"
    child_b = tmp_path / "Child B.vi"
    for item in (main, child_a, child_b):
        item.write_bytes(b"RSRC")

    payloads = {
        main.name: [str(child_a), str(child_b)],
        child_a.name: [],
        child_b.name: [],
    }

    def fake_inspect(self, vi_path):
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "pseudo_code": "x" * 500,
            "subvi_paths": payloads[Path(vi_path).name],
        }
        self._record_inspection(Path(vi_path), payload)
        return payload

    monkeypatch.setattr(DesktopToolRegistry, "_inspect_vi", fake_inspect)
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    return reg, main, child_a, child_b

@pytest.fixture(autouse=True)
def _isolate_model_io(monkeypatch, tmp_path):
    """No test may use user settings, credentials, or a real model endpoint."""
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
        def set_api_key(self, *args, **kwargs):
            pass
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    for module in ('lv_trans.llm.model_settings', 'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.app_data_dir', lambda: tmp_path / 'settings')
    def deny_network(*args, **kwargs):
        raise AssertionError('Real network access forbidden in offline tests')
    monkeypatch.setattr('urllib.request.urlopen', deny_network)

pytestmark = pytest.mark.integration
