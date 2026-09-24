import hashlib
import json
import shutil

import pytest

from lv_trans.workbench import json_migration
from lv_trans.workbench.conversations import ConversationRepository
from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.json_migration import run_json_migration
from lv_trans.workbench.locking import SingleInstanceLock
from lv_trans.workbench.store import WorkbenchStore


def _fixture_path(name):
    from pathlib import Path

    return Path(__file__).parent / "fixtures" / "workbench" / name


@pytest.fixture
def store(tmp_path):
    workbench = WorkbenchStore(tmp_path / "workbench.db")
    yield workbench
    workbench.close()


@pytest.fixture
def lock(tmp_path):
    instance = SingleInstanceLock(tmp_path / "workbench.lock")
    assert instance.acquire() is True
    yield instance
    instance.release()


def _copy_fixture(name, tmp_path, target_name="conversations.json"):
    source = _fixture_path(name)
    target = tmp_path / target_name
    shutil.copy(source, target)
    return target


def _row_count(store, table):
    return store.execute(
        lambda connection: connection.execute(
            "SELECT COUNT(*) FROM {}".format(table)
        ).fetchone()[0]
    )


def _import_records(store):
    return store.execute(
        lambda connection: connection.execute(
            "SELECT COUNT(*) FROM import_records"
        ).fetchone()[0]
    )


# -- happy path -----------------------------------------------------------------


def test_full_fixture_import_with_field_verification(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)
    original_bytes = source.read_bytes()

    result = run_json_migration(store, source, lock=lock)

    assert result.already_imported is False
    assert result.counts["conversations_total"] == 2
    assert result.counts["conversations_imported"] == 2
    assert result.counts["messages_imported"] == 3
    assert result.counts["tool_memories_imported"] == 1
    assert result.counts["drafts_imported"] == 1
    assert result.counts["approved_paths_imported"] == 2
    assert result.counts["approved_folders_imported"] == 1

    # 原档字节不变；备份内容与源一致。
    assert source.read_bytes() == original_bytes
    backup = tmp_path / result.backup_path.replace("\\", "/").split("/")[-1]
    assert backup.exists()
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == result.source_sha256
    assert result.source_sha256 == hashlib.sha256(original_bytes).hexdigest()

    repository = ConversationRepository(store)
    state = repository.get_state("conv-full-1")
    assert state is not None
    assert state.vi_permission_mode == "auto"
    assert state.approved_vi_paths == ("D:/proj/a.vi", "D:/proj/b.vi")
    assert state.approved_vi_folders == ("D:/proj/lib",)
    assert state.draft_text == "待发送草稿"
    assert state.draft_notice == "提示文本"
    assert state.attachments == ("D:/proj/note.txt",)
    assert state.vi_folders[0].path == "D:/proj/lib"
    assert state.vi_folders[0].count == 3
    assert state.vi_folders[0].needs_confirmation is True

    summary = repository.get("conv-full-1")
    assert summary.title == "完整会话"
    assert summary.revision == 1

    messages = repository.list_messages("conv-full-1")
    assert [item.ordinal for item in messages] == [1, 2, 3]
    assert messages[0].role == "user"
    assert messages[0].request_id == "req-1"
    assert messages[0].payload["content"] == "请解析 a.vi"
    assert messages[1].payload["reasoning"] == "思考过程"
    assert messages[1].payload["error"] is False
    tool_memory = messages[2]
    assert tool_memory.kind == "tool_memory"
    assert tool_memory.payload["cached"] is True
    assert tool_memory.payload["subvi_paths"] == ["D:/proj/sub.vi"]
    assert tool_memory.payload["critical_facts"] == ["结构事实一"]

    # schema-2 没有 created_at：诊断必须说明合成来源。
    assert len(result.diagnostics_by_code("created_at_from_updated_at")) == 2

    # 不伪造 runs / run_events。
    assert _row_count(store, "runs") == 0
    assert _row_count(store, "run_events") == 0
    assert _import_records(store) == 1


# -- unknown fields / permissions -------------------------------------------------


def test_unknown_fields_go_to_legacy_extras_without_granting_permissions(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_unknown_fields.json", tmp_path)
    result = run_json_migration(store, source, lock=lock)

    repository = ConversationRepository(store)
    state = repository.get_state("conv-unknown")
    assert state.legacy_extras["experimental_ui"] == {"theme": "dark", "density": "compact"}
    assert state.legacy_extras["draft.source_widget"] == "composer-v1"
    # extras 不赋权：权限集合保持为空。
    assert state.approved_vi_paths == ()
    assert state.approved_vi_folders == ()
    assert state.vi_permission_mode == "ask"

    messages = repository.list_messages("conv-unknown")
    assert messages[0].payload["legacy_extras"] == {"messages[0].client_note": {"x": 1}}
    assert messages[0].payload["content"] == "你好"

    assert result.counts["conversations_imported"] == 1


# -- refusal paths ------------------------------------------------------------------


def test_future_schema_rejected_with_zero_writes(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema3_future.json", tmp_path)
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_future_source

    assert _row_count(store, "conversations") == 0
    assert _import_records(store) == 0
    # future 检测发生在备份之前：不产生 pre-import 备份。
    assert list(tmp_path.glob("*.pre-import.*")) == []


def test_corrupt_source_rejected(store, lock, tmp_path):
    source = _copy_fixture("conversations_corrupt.json", tmp_path)
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_invalid_source
    assert _row_count(store, "conversations") == 0


def test_missing_source_is_not_treated_as_empty_history(store, lock, tmp_path):
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, tmp_path / "不存在.json", lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_invalid_source


def test_migration_requires_held_lock(store, tmp_path):
    source = _copy_fixture("conversations_schema2_busy.json", tmp_path)
    unheld = SingleInstanceLock(tmp_path / "workbench.lock")
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=unheld)
    assert error.value.code == WorkbenchErrorCode.instance_locked


def test_recovery_file_mismatch_pauses_migration(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)
    (tmp_path / "conversations.recovery.json").write_text("[]", encoding="utf-8")
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_recovery_pending
    assert _row_count(store, "conversations") == 0


def test_recovery_file_identical_content_proceeds(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)
    shutil.copy(source, tmp_path / "conversations.recovery.json")
    result = run_json_migration(store, source, lock=lock)
    assert result.counts["conversations_imported"] == 2


def test_oversized_source_rejected(store, lock, tmp_path, monkeypatch):
    monkeypatch.setattr(json_migration, "MAX_IMPORT_SOURCE_BYTES", 8)
    source = tmp_path / "conversations.json"
    source.write_text(json.dumps([{"id": "x"}]), encoding="utf-8")
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_too_large


def test_backup_failure_stops_before_any_db_write(store, lock, tmp_path, monkeypatch):
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)

    def _broken_replace(src, dst):
        raise OSError("磁盘不可写")

    monkeypatch.setattr(json_migration.os, "replace", _broken_replace)
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_backup_failed
    assert _row_count(store, "conversations") == 0
    assert _import_records(store) == 0


def test_source_changed_during_import_rolls_back_everything(store, lock, tmp_path, monkeypatch):
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)
    original_convert = json_migration._convert_conversation

    def _convert_then_rewrite(entry, seen, diagnostics, counts, import_time_iso):
        converted = original_convert(entry, seen, diagnostics, counts, import_time_iso)
        # 模拟旧桌面实例在导入事务提交前改写主档。
        source.write_text("[]", encoding="utf-8")
        return converted

    monkeypatch.setattr(json_migration, "_convert_conversation", _convert_then_rewrite)
    with pytest.raises(WorkbenchError) as error:
        run_json_migration(store, source, lock=lock)
    assert error.value.code == WorkbenchErrorCode.migration_source_changed
    assert _row_count(store, "conversations") == 0
    assert _row_count(store, "messages") == 0
    assert _import_records(store) == 0


# -- idempotency / coexistence -------------------------------------------------------


def test_duplicate_import_of_same_hash_is_noop(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)
    first = run_json_migration(store, source, lock=lock)
    second = run_json_migration(store, source, lock=lock)

    assert second.already_imported is True
    assert second.counts == first.counts
    assert _row_count(store, "conversations") == 2
    assert _import_records(store) == 1
    # 幂等重入不产生第二份备份。
    assert len(list(tmp_path.glob("*.pre-import.*"))) == 1


def test_existing_conversations_are_not_overwritten(store, lock, tmp_path):
    repository = ConversationRepository(store)
    existing = repository.create("新会话不被覆盖")
    source = _copy_fixture("conversations_schema2_full.json", tmp_path)
    # 把 fixture 的一个 id 换成 DB 已存在的会话 id。
    data = json.loads(source.read_text(encoding="utf-8"))
    data[0]["id"] = existing.id
    data[0]["title"] = "试图覆盖的标题"
    source.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    result = run_json_migration(store, source, lock=lock)
    assert result.counts["conversations_imported"] == 1
    assert result.counts["conversations_skipped_existing"] == 1
    assert repository.get(existing.id).title == "新会话不被覆盖"


# -- busy messages / credentials / limits --------------------------------------------


def test_busy_messages_become_interrupted_without_fabricated_runs(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_busy.json", tmp_path)
    result = run_json_migration(store, source, lock=lock)

    repository = ConversationRepository(store)
    messages = repository.list_messages("conv-busy")
    assert all(item.payload["status"] == "interrupted" for item in messages)
    assert all(item.payload.get("legacy_interrupted") is True for item in messages)
    assert result.counts["busy_messages_interrupted"] == 2
    assert result.diagnostics_by_code("message_interrupted_from_busy")
    assert _row_count(store, "runs") == 0
    assert _row_count(store, "run_events") == 0
    # 进行中的 assistant 文本保留（内容由人工核对，不静默丢弃）。
    assert messages[1].payload["reasoning"] == "进行中的推理"


def test_credential_fields_quarantined_and_user_text_kept(store, lock, tmp_path):
    source = _copy_fixture("conversations_schema2_credentials.json", tmp_path)
    result = run_json_migration(store, source, lock=lock)

    assert result.counts["credential_fields_quarantined"] == 3
    quarantined_paths = {
        item.field_path for item in result.diagnostics_by_code("credential_field_quarantined")
    }
    assert quarantined_paths == {"auth_token", "messages[0].openai_api_key", "draft.auth_secret"}

    repository = ConversationRepository(store)
    state = repository.get_state("conv-cred")
    messages = repository.list_messages("conv-cred")
    # 用户正文与含敏感词的文本原样保留。
    assert messages[0].payload["content"] == "我的 token 是多少（用户正文，不得按凭据处理）"
    assert state.draft_text == "正文包含 password 一词（保留）"
    assert "auth_token" not in state.legacy_extras
    assert "draft.auth_secret" not in state.legacy_extras
    assert "openai_api_key" not in messages[0].payload.get("legacy_extras", {})

    # 全库文本列不含被隔离的凭据值。
    def _scan(connection):
        hits = []
        for statement in (
            "SELECT payload_json FROM messages",
            "SELECT draft_json || ' ' || legacy_extras_json FROM conversation_state",
            "SELECT result_json || ' ' || diagnostics_json FROM import_records",
        ):
            for row in connection.execute(statement):
                if "sk-test-secret" in row[0] or "secret-value" in row[0]:
                    hits.append(row[0][:80])
        return hits

    assert store.execute(_scan) == []


def test_oversized_message_skipped_with_diagnostic(store, lock, tmp_path):
    source = tmp_path / "conversations.json"
    payload = {
        "id": "conv-big",
        "schema_version": 2,
        "title": "超大消息",
        "updated_at": 1750000000.0,
        "messages": [
            {
                "request_id": "r1",
                "status": "completed",
                "role": "user",
                "content": "小消息",
            },
            {
                "request_id": "r2",
                "status": "completed",
                "role": "user",
                "content": "x" * (512 * 1024 + 10),
            },
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": "ask",
    }
    source.write_text(json.dumps([payload]), encoding="utf-8")

    result = run_json_migration(store, source, lock=lock)
    repository = ConversationRepository(store)
    messages = repository.list_messages("conv-big")
    assert len(messages) == 1
    assert messages[0].payload["content"] == "小消息"
    assert result.counts["messages_skipped_too_large"] == 1
    assert result.diagnostics_by_code("message_too_large")


def test_duplicate_conversation_ids_are_regenerated(store, lock, tmp_path):
    source = tmp_path / "conversations.json"
    entry = {
        "id": "dup",
        "schema_version": 2,
        "title": "重复 id",
        "updated_at": 1750000000.0,
        "messages": [],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": "ask",
    }
    source.write_text(json.dumps([entry, dict(entry)]), encoding="utf-8")

    result = run_json_migration(store, source, lock=lock)
    assert result.counts["conversations_imported"] == 2
    assert result.counts["ids_regenerated"] == 1
    assert result.diagnostics_by_code("conversation_id_regenerated")
    assert _row_count(store, "conversations") == 2


def test_missing_schema_version_imports_with_diagnostic(store, lock, tmp_path):
    source = tmp_path / "conversations.json"
    entry = {
        "id": "conv-noschema",
        "title": "无版本号",
        "updated_at": 1750000000.0,
        "messages": [],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": "ask",
    }
    source.write_text(json.dumps([entry]), encoding="utf-8")

    result = run_json_migration(store, source, lock=lock)
    assert result.counts["conversations_imported"] == 1
    assert result.diagnostics_by_code("conversation_schema_version_assumed")
