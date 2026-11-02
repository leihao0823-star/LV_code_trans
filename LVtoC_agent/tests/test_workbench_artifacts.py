"""ArtifactService 测试（设计 §8、§12 artifacts 行）。

全部离线：tmp_path + 真实 WorkbenchStore/runs 仓库；preview/reveal 的
containment、reparse/替换、扩展名白名单与截断行为。
"""

from __future__ import annotations

import pytest

from lv_trans.workbench.artifacts import ArtifactService
from lv_trans.workbench.conversations import ConversationRepository
from lv_trans.workbench.errors import WorkbenchError
from lv_trans.workbench.models import CreateRunInput
from lv_trans.workbench.runs import RunRepository
from lv_trans.workbench.store import WorkbenchStore


@pytest.fixture
def store(tmp_path):
    handle = WorkbenchStore(tmp_path / "wb.db")
    yield handle
    handle.close()


@pytest.fixture
def setup(store):
    conversations = ConversationRepository(store)
    runs = RunRepository(store)
    summary = conversations.create("demo")
    created = runs.create_run(
        CreateRunInput(
            conversation_id=summary.id,
            idempotency_key="key-1",
            request_digest="digest-1",
        )
    )
    return ArtifactService(store), created.record, summary.id


def _make_output(tmp_path, name="result.py", content="print('hi')\n"):
    root = tmp_path / "out"
    root.mkdir(exist_ok=True)
    target = root / name
    # write_bytes：避免 Windows 文本模式把 \n 翻译成 \r\n 干扰内容断言。
    target.write_bytes(content.encode("utf-8"))
    return root, target


def test_register_and_preview(setup, tmp_path):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path)
    created = artifacts.register(
        record.request_id,
        output_root=str(root),
        backend_path=str(target),
        target="python",
        kind="code",
        manifest={"sources": ["a.vi"]},
    )
    assert created.revision == 1
    assert created.manifest["output_root"] == str(root.resolve())
    dto = created.to_dto()
    assert dto["display_name"] == "result.py"
    assert "canonical_path" not in dto  # 浏览器侧 DTO 不带绝对路径

    preview = artifacts.preview(created.artifact_id)
    assert preview.text == "print('hi')\n"
    assert not preview.truncated
    assert preview.size_bytes == len(b"print('hi')\n")
    again = artifacts.list_for_run(record.request_id)
    assert [item.artifact_id for item in again] == [created.artifact_id]


def test_preview_truncation_explicit(setup, tmp_path):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, content="x" * 100)
    created = artifacts.register(
        record.request_id,
        output_root=str(root),
        backend_path=str(target),
        target="",
        kind="data",
    )
    preview = artifacts.preview(created.artifact_id, max_bytes=10)
    assert preview.truncated
    assert preview.text == "x" * 10
    assert preview.size_bytes == 100


def test_rejects_outside_root_and_bad_kind(setup, tmp_path):
    artifacts, record, _ = setup
    root, _ = _make_output(tmp_path)
    outside = tmp_path / "elsewhere.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.register(
            record.request_id,
            output_root=str(root),
            backend_path=str(outside),
            target="python",
            kind="code",
        )
    assert exc_info.value.code.value == "path_invalid"
    with pytest.raises(WorkbenchError):
        artifacts.register(
            record.request_id,
            output_root=str(root),
            backend_path=str(root / "result.py"),
            target="python",
            kind="executable",
        )
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.register(
            "不存在",
            output_root=str(root),
            backend_path=str(root / "result.py"),
            target="python",
            kind="code",
        )
    assert exc_info.value.code.value == "run_not_found"
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.register(
            record.request_id,
            output_root=str(root),
            backend_path=str(root / "result.py"),
            target="python",
            kind="code",
            manifest={"api_key": "sk"},
        )
    assert exc_info.value.code.value == "invalid_argument"


def test_preview_unsupported_extension_forbidden(setup, tmp_path):
    """data 产物允许注册任意扩展名，但 preview 只放白名单文本类型。"""

    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, name="binary.bin")
    target.write_bytes(b"\x00\x01")
    created = artifacts.register(
        record.request_id,
        output_root=str(root),
        backend_path=str(target),
        target="",
        kind="data",
    )
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.preview(created.artifact_id)
    assert exc_info.value.code.value == "forbidden"


def test_replaced_file_reports_changed(setup, tmp_path):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path)
    created = artifacts.register(
        record.request_id,
        output_root=str(root),
        backend_path=str(target),
        target="python",
        kind="code",
    )
    target.write_text("print('tampered')\n", encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.preview(created.artifact_id)
    assert exc_info.value.code.value == "artifact_changed"
    # reveal 同样重验，不用旧 proof 打开被替换的产物。
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.reveal(created.artifact_id, lambda directory: None)
    assert exc_info.value.code.value == "artifact_changed"


def test_missing_artifact_or_file(setup, tmp_path):
    artifacts, record, _ = setup
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.preview("不存在")
    assert exc_info.value.code.value == "artifact_not_found"
    root, target = _make_output(tmp_path)
    created = artifacts.register(
        record.request_id,
        output_root=str(root),
        backend_path=str(target),
        target="python",
        kind="code",
    )
    target.unlink()
    with pytest.raises(WorkbenchError) as exc_info:
        artifacts.preview(created.artifact_id)
    assert exc_info.value.code.value in {"path_invalid", "artifact_changed"}


def test_reveal_uses_validated_directory(setup, tmp_path):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path)
    created = artifacts.register(
        record.request_id,
        output_root=str(root),
        backend_path=str(target),
        target="python",
        kind="code",
    )
    seen = []
    directory = artifacts.reveal(created.artifact_id, seen.append)
    assert seen == [str(root.resolve())]
    assert directory == str(root.resolve())


def _observe_preview_reads(monkeypatch, target, *, on_read=None, on_close=None, chunk_limit=None):
    from pathlib import Path

    original_open = Path.open
    handles = []
    read_sizes = []

    class ObservedFile:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            result = self.handle.__exit__(*args)
            if on_close is not None:
                on_close()
            return result

        def read(self, size=-1):
            read_sizes.append(size)
            actual_size = min(size, chunk_limit) if chunk_limit is not None else size
            data = self.handle.read(actual_size)
            if on_read is not None:
                on_read(data)
            return data

    def observed_open(path, mode="r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        if path == target and mode == "rb":
            handles.append(handle)
            return ObservedFile(handle)
        return handle

    monkeypatch.setattr(Path, "open", observed_open)
    return handles, read_sizes


@pytest.mark.parametrize("stage", ["eof", "close"])
@pytest.mark.parametrize("replacement", [b"tampered" * 5, b"x" * 22, b""])
def test_preview_returns_only_bytes_hashed_before_concurrent_rewrite(
    setup, tmp_path, monkeypatch, stage, replacement
):
    artifacts, record, _ = setup
    original = b"original snapshot text"
    root, target = _make_output(tmp_path, content=original.decode())
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    rewrites = []

    def rewrite_once():
        if not rewrites:
            target.write_bytes(replacement)
            rewrites.append(True)

    def on_read(data):
        if stage == "eof" and not data:
            rewrite_once()

    handles, _ = _observe_preview_reads(
        monkeypatch, target, on_read=on_read,
        on_close=rewrite_once if stage == "close" else None,
    )
    preview = artifacts.preview(created.artifact_id, max_bytes=8)
    assert rewrites == [True]
    assert preview.text == original[:8].decode()
    assert preview.size_bytes == len(original)
    assert preview.truncated
    assert preview.sha256 == created.evidence["sha256"]
    assert len(handles) == 1
    assert handles[0].closed
    assert set(preview.to_dto()) == {
        "artifact_id", "display_name", "text", "truncated", "size_bytes", "revision",
    }
    with pytest.raises(WorkbenchError) as raised:
        artifacts.preview(created.artifact_id, max_bytes=8)
    assert raised.value.code.value == "artifact_changed"
    assert all(handle.closed for handle in handles)


@pytest.mark.parametrize("blob,limit,expected,truncated", [
    (b'', 0, '', False),
    (b'abc', 0, '', True),
    (b'abc', 3, 'abc', False),
    (b'abcd', 3, 'abc', True),
    (b'ab\xc3\xa9', 3, 'ab�', True),
    (b'ab\xff', 3, 'ab�', False),
])
def test_preview_stream_boundaries_and_decode(setup, tmp_path, blob, limit, expected, truncated):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path)
    target.write_bytes(blob)
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    preview = artifacts.preview(created.artifact_id, max_bytes=limit)
    assert preview.text == expected
    assert preview.truncated is truncated
    assert preview.size_bytes == len(blob)
    assert preview.sha256 == created.evidence["sha256"]


@pytest.mark.parametrize("limit", [-1, -2])
def test_preview_rejects_negative_limit_without_reading_content(setup, tmp_path, monkeypatch, limit):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path)
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    handles, _ = _observe_preview_reads(monkeypatch, target)
    with pytest.raises(WorkbenchError) as raised:
        artifacts.preview(created.artifact_id, max_bytes=limit)
    assert raised.value.code.value == "invalid_argument"
    assert handles == []


@pytest.mark.parametrize("max_bytes", [5, 5.9, "5", True])
def test_preview_retains_int_conversion_and_caps_prefix(setup, tmp_path, monkeypatch, max_bytes):
    from lv_trans.workbench import artifacts as artifact_module

    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, content="abcdef")
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    monkeypatch.setattr(artifact_module, "MAX_ARTIFACT_PREVIEW_BYTES", 4)
    preview = artifacts.preview(created.artifact_id, max_bytes=max_bytes)
    assert preview.text == "abcdef"[:min(int(max_bytes), 4)]
    assert preview.truncated
    assert preview.size_bytes == 6


@pytest.mark.parametrize("size", [23, 1024 * 1024 + 11])
def test_preview_hash_checks_tail_beyond_prefix(setup, tmp_path, size):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, content="a" * size)
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    target.write_bytes(b"a" * (size - 1) + b"b")
    with pytest.raises(WorkbenchError) as raised:
        artifacts.preview(created.artifact_id, max_bytes=4)
    assert raised.value.code.value == "artifact_changed"


@pytest.mark.parametrize("failure", ["hash_limit", "read_error", "hash_mismatch"])
def test_preview_stream_failure_closes_handle(setup, tmp_path, monkeypatch, failure):
    from lv_trans.workbench import artifacts as artifact_module

    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, content="abcdefghij")
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    error = OSError("read interrupted")

    def on_read(data):
        if failure == "read_error":
            raise error

    if failure == "hash_limit":
        monkeypatch.setattr(artifact_module, "MAX_ARTIFACT_HASH_BYTES", 8)
    elif failure == "hash_mismatch":
        target.write_bytes(b"0123456789")
    handles, _ = _observe_preview_reads(monkeypatch, target, on_read=on_read, chunk_limit=3)
    if failure == "read_error":
        with pytest.raises(OSError) as raised:
            artifacts.preview(created.artifact_id, max_bytes=2)
        assert raised.value is error
    else:
        with pytest.raises(WorkbenchError) as raised:
            artifacts.preview(created.artifact_id, max_bytes=2)
        assert raised.value.code.value == ("request_too_large" if failure == "hash_limit" else "artifact_changed")
    assert len(handles) == 1
    assert handles[0].closed


def test_preview_short_reads_continue_until_eof(setup, tmp_path, monkeypatch):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, content="abcdefghijklmnop")
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    handles, read_sizes = _observe_preview_reads(monkeypatch, target, chunk_limit=3)
    preview = artifacts.preview(created.artifact_id, max_bytes=10)
    assert preview.text == "abcdefghij"
    assert preview.size_bytes == 16
    assert preview.truncated
    assert len(handles) == 1
    assert handles[0].closed
    assert len(read_sizes) >= 7
    assert all(0 < size <= 1024 * 1024 for size in read_sizes)


@pytest.mark.parametrize("tampered", [False, True])
def test_preview_keeps_hash_error_before_extension_error(setup, tmp_path, tampered):
    artifacts, record, _ = setup
    root, target = _make_output(tmp_path, name="data.bin", content="original")
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="", kind="data")
    if tampered:
        target.write_bytes(b"changed")
    with pytest.raises(WorkbenchError) as raised:
        artifacts.preview(created.artifact_id)
    assert raised.value.code.value == ("artifact_changed" if tampered else "forbidden")


@pytest.mark.parametrize("binding", ["missing", "outside"])
def test_preview_path_binding_rejected_before_content_read(setup, tmp_path, monkeypatch, binding):
    from dataclasses import replace

    artifacts, record, _ = setup
    root, target = _make_output(tmp_path)
    created = artifacts.register(record.request_id, output_root=str(root),
                                 backend_path=str(target), target="python", kind="code")
    other = tmp_path / "other"
    other.mkdir()
    manifest = {} if binding == "missing" else {"output_root": str(other)}
    monkeypatch.setattr(artifacts, "get", lambda artifact_id: replace(created, manifest=manifest))
    handles, _ = _observe_preview_reads(monkeypatch, target)
    with pytest.raises(WorkbenchError) as raised:
        artifacts.preview(created.artifact_id)
    assert raised.value.code.value == "artifact_changed"
    assert handles == []
