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
