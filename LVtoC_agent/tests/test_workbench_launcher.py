"""D5 launcher/打包/退出测试（设计 §11.5、§12 packaging 行）。

覆盖四块：
- 迁移等价断言：project_model_request 投影（含 tool_memory 字段保留与
  深拷贝独立性）、send_message 分页投影、引擎 tool_memory 落库下一轮可见；
- apply_grants_to_policy：picker grant 并入会话授权（合并去重、目标必须
  文件夹、单次消费、stale_revision CAS 重试）；
- production 适配器：build_model_settings / DpapiSecretStore /
  WorkbenchToolRegistry（策略下发与审批桥接）；
- launcher：依赖缺失可操作报错、assets 缺失、单实例锁、旧库迁移失败
  退出码、离线全量启动（真实 uvicorn 回环 + bootstrap 交换 + shutdown
  线程回收）、旧 JSON 会话迁移后经新 API 可见。

全部离线：注入临时数据目录/fake dialog runner/fake 浏览器 opener，不触
真实 %APPDATA%、COM、远端模型或 Tk。
"""

from __future__ import annotations

import io
import json
import runpy
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")
httpx = pytest.importorskip("httpx")

from lv_trans.desktop.action_policy import AgentMode, ToolApprovalRequest
from lv_trans.desktop_tools import _path_key
from lv_trans.workbench import launcher as launcher_mod
from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.locking import SingleInstanceLock
from lv_trans.workbench.models import (
    ConversationState,
    MessageKind,
    MessageRecord,
    MessageRole,
)
from lv_trans.workbench.production import (
    DpapiSecretStore,
    WorkbenchToolRegistry,
    build_model_settings,
)
from lv_trans.workbench.service import (
    ATTACHMENT_GRANT_PURPOSE,
    CONVERSION_TARGET_GRANT_PURPOSE,
    WorkbenchService,
    project_model_request,
)
from workbench_api_support import FakeScheduler, ScriptedClient

@pytest.fixture(autouse=True)
def isolate_legacy_secret_lookup(tmp_path, monkeypatch):
    from lv_trans import desktop_client
    from lv_trans.llm import model_settings, secrets
    monkeypatch.setenv("APPDATA", str(tmp_path / "isolated-appdata"))
    def forbidden():
        pytest.fail("workbench must not access a global secret store")
    for module in (desktop_client, model_settings, secrets):
        monkeypatch.setattr(module, "get_secret_store", forbidden)
    monkeypatch.setattr(model_settings, "app_data_dir", lambda: tmp_path / "isolated-model-settings")


START_TIMEOUT = 20.0
JOIN_TIMEOUT = 25.0


# -- 投影等价断言（迁移自旧 project_request_history 测试）----------------------


def _memory_record(payload, ordinal=1):
    return MessageRecord(
        id="m{}".format(ordinal),
        conversation_id="c1",
        ordinal=ordinal,
        request_id="r0",
        role=MessageRole.system.value,
        kind=MessageKind.tool_memory.value,
        payload_version=1,
        payload=payload,
    )


def _plain_record(role, content, ordinal):
    return MessageRecord(
        id="m{}".format(ordinal),
        conversation_id="c1",
        ordinal=ordinal,
        request_id="r0",
        role=role,
        kind=MessageKind.message.value,
        payload_version=1,
        payload={"content": content},
    )


def test_project_model_request_preserves_structured_tool_memory():
    subvi_paths = [r"D:\project\Leaf.vi"]
    logic_tree_paths = [r"D:\project\Main.vi", *subvi_paths]
    reasons = ["逻辑整理失败：超时"]
    critical_facts = [
        {
            "kind": "loop",
            "statement": "N=3 对应索引 0、1、2",
            "source": "显式 N=3",
            "effect": "每项展开三次",
            "evidence": "dataflow",
        }
    ]
    records = [
        _memory_record(
            {
                "content": "LV Agent 本地工具记忆",
                "memory_key": "subvi:leaf",
                "tool_name": "subvi_agent_analysis",
                "local_path": subvi_paths[0],
                "subvi_paths": subvi_paths,
                "logic_tree_paths": logic_tree_paths,
                "logic_tree_file": r"D:\out\Main.vi_logic_tree.json",
                "compact_summary": "叶子负责采集并输出数据",
                "critical_facts": critical_facts,
                "fact_capture_complete": True,
                "polish_status": "fallback",
                "degradation_reasons": reasons,
                "coverage_complete": True,
            },
            ordinal=1,
        ),
        # 空 assistant 占位（canceled/failed 无正文）不进请求
        _plain_record(MessageRole.assistant.value, "", ordinal=2),
        _plain_record(MessageRole.assistant.value, "有正文", ordinal=3),
    ]

    projected = project_model_request(records, "新的一轮请求")

    assert [item["role"] for item in projected] == [
        "system",
        "assistant",
        "user",
    ]
    assert projected[-1] == {"role": "user", "content": "新的一轮请求"}
    memory = projected[0]
    assert memory["kind"] == "tool_memory"
    assert memory["subvi_paths"] == subvi_paths
    assert memory["logic_tree_paths"] == logic_tree_paths
    assert memory["logic_tree_file"].endswith("Main.vi_logic_tree.json")
    assert memory["compact_summary"] == "叶子负责采集并输出数据"
    assert memory["critical_facts"] == critical_facts
    assert memory["fact_capture_complete"] is True
    assert memory["polish_status"] == "fallback"
    assert memory["degradation_reasons"] == reasons
    # 深拷贝独立性：投影后改源数据不污染请求（等价旧链断言）
    subvi_paths.append(r"D:\project\Later.vi")
    reasons.append("later")
    critical_facts[0]["statement"] = "changed"
    assert memory["subvi_paths"] == [r"D:\project\Leaf.vi"]
    assert memory["degradation_reasons"] == ["逻辑整理失败：超时"]
    assert memory["critical_facts"][0]["statement"] == "N=3 对应索引 0、1、2"


def test_project_model_request_tool_memory_role_defaults_to_system():
    record = _memory_record(
        {"content": "记忆", "memory_key": "tool|x.vi|python"}, ordinal=1
    )
    record = MessageRecord(
        **{
            **record.__dict__,
            "role": "",  # 落库 role 异常缺失时回退 system
        }
    )
    projected = project_model_request([record], "go")
    assert projected[0]["role"] == "system"


# -- send_message 分页投影 + 引擎 tool_memory 落库 -------------------------------


class MemoryWritingClient:
    """Explicit versioned memory outputs; input history is never an output channel."""

    def __init__(self):
        self.memory_entries = [
            {
                "role": "system",
                "content": "LV Agent 本地工具记忆",
                "kind": "tool_memory",
                "memory_key": "inspect_vi|leaf.vi|python",
                "tool_name": "inspect_vi",
                "local_path": r"D:\proj\Leaf.vi",
                "subvi_paths": [r"D:\proj\Leaf.vi"],
            }
        ]
        self.calls = []

    def agent_stream(
        self, messages, stop_event, tool_registry, on_tool=None, on_reasoning=None
    ):
        from lv_trans.agent.contracts import RunMemoryUpdate
        self.memory_updates = tuple(RunMemoryUpdate(entry["memory_key"], 1, entry)
                                    for entry in self.memory_entries)
        self.calls.append([dict(item) for item in messages])
        for chunk in ("完成",):
            if stop_event.is_set():
                return
            yield chunk


def _open_service(db_path, *, client, dialog_runner=None):
    scheduler = FakeScheduler()
    service = WorkbenchService.open(
        db_path,
        launch_session="sess-launcher",
        client_factory=lambda: client,
        registry_factory=lambda: object(),
        scheduler_factory=lambda: scheduler,
        dialog_runner=dialog_runner,
    )
    return service, scheduler


def test_send_message_projects_full_history_beyond_page_limit(tmp_path):
    client = ScriptedClient()
    service, scheduler = _open_service(tmp_path / "wb.db", client=client)
    try:
        summary = service.create_conversation()
        # 203 条历史 > 单页 200 上限：投影必须翻页读全
        for index in range(101):
            service.conversations.append_message(
                summary.id,
                request_id="seed",
                role=MessageRole.user,
                kind=MessageKind.message,
                body={"content": "历史 {}".format(index)},
            )
            service.conversations.append_message(
                summary.id,
                request_id="seed",
                role=MessageRole.assistant,
                kind=MessageKind.message,
                body={"content": "回答 {}".format(index)},
            )
        service.conversations.append_message(
            summary.id,
            request_id="seed",
            role=MessageRole.user,
            kind=MessageKind.message,
            body={"content": "最后一条历史"},
        )
        service.send_message(summary.id, "新一轮")
        scheduler.run_next()

        assert len(client.calls) == 1
        projected = client.calls[0]
        assert len(projected) == 204  # 203 条历史全量投影 + 本轮新消息
        assert projected[-1] == {"role": "user", "content": "新一轮"}
        assert projected[0]["content"] == "历史 0"
    finally:
        service.close()


class OfflineProviderResponse:
    def __init__(self, message=None, *, streaming=False):
        self.headers = {"Content-Type": "text/event-stream" if streaming else "application/json"}
        self.body = json.dumps({"choices": [{"message": message or {}, "finish_reason": "stop"}]}).encode("utf-8")
        self.closed = threading.Event()
        self.reading = threading.Event()
        self.offset = 0
    def read(self, size=-1):
        end = len(self.body) if size < 0 else self.offset + size
        chunk = self.body[self.offset:end]
        self.offset += len(chunk)
        return chunk
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()
    def close(self):
        self.closed.set()
    def __iter__(self):
        self.reading.set()
        assert self.closed.wait(5), "blocked fake transport was not closed"
        return
        yield b""


def test_offline_response_consumes_sized_reads_and_repeated_eof():
    response = OfflineProviderResponse({"content": "分块读取"})
    assert response.read(0) == b""
    prefix = response.read(7)
    assert len(prefix) == 7
    assert prefix + response.read() == response.body
    assert response.read(1) == response.read() == b""


@pytest.mark.parametrize("outcome", ["completed", "failed", "canceled"])
def test_production_nonstream_chunks_preserve_terminal_and_close(tmp_path, monkeypatch, outcome):
    response = OfflineProviderResponse({"role": "assistant", "content": "完整分块回答"})
    original_read = response.read
    entered, release = threading.Event(), threading.Event()
    sizes = []
    def read(size=-1):
        assert 0 < size <= 64 * 1024
        sizes.append(size)
        if len(sizes) == 2:
            if outcome == "failed":
                raise OSError("fixture read failed")
            if outcome == "canceled":
                entered.set()
                assert release.wait(5)
        return original_read(min(size, 7))
    response.read = read
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: response)
    service, scheduler = _real_production_service(tmp_path)
    worker = None
    try:
        conversation = service.create_conversation()
        record = service.send_message(conversation.id, "hello")
        if outcome == "canceled":
            worker = scheduler.run_next_async()
            assert entered.wait(5)
            service.cancel_run(conversation.id, record.request_id)
            assert response.closed.is_set()
            release.set()
            worker.join(5)
            assert not worker.is_alive()
        else:
            scheduler.run_next()
        terminal = service.get_run(conversation.id, record.request_id)
        assert terminal.status == outcome
        events = service.get_run_events(conversation.id, record.request_id)
        assert sum(e.type.value == "run.terminal" for e in events) == 1
        assert not any(e.type.value == "run.force_cancel_requested" for e in events)
        assert response.closed.is_set() and len(sizes) >= 2
        if outcome == "completed":
            messages = service.list_messages(conversation.id)
            assert any(m.payload.get("content") == "完整分块回答" for m in messages)
        else:
            assert not any(m.payload.get("content") == "完整分块回答"
                           for m in service.list_messages(conversation.id))
    finally:
        release.set()
        response.close()
        if worker is not None:
            worker.join(5)
        service.close()


def _real_production_service(tmp_path):
    from lv_trans.workbench.production import make_client_factory
    class Secrets:
        def load(self, identity):
            return "test-only-key"
        def save(self, identity, value):
            pass
        def clear(self, identity):
            pass
    secrets = Secrets()
    scheduler = FakeScheduler()
    cell = {}
    service = WorkbenchService.open(tmp_path / "production.db", launch_session="offline-production",
        client_factory=make_client_factory(settings_reader=lambda: pytest.fail("settings re-read"), secret_store=secrets),
        registry_factory=lambda: WorkbenchToolRegistry(com_broker=object(),
            conversations=cell["service"].conversations, output_root=tmp_path / "outputs"),
        scheduler_factory=lambda: scheduler, secret_store=secrets)
    cell["service"] = service
    return service, scheduler


def test_real_production_client_two_turn_memory_and_frozen_identity(tmp_path, monkeypatch):
    from lv_trans import desktop_tools
    monkeypatch.setattr(desktop_tools, "log_event", lambda *args, **kwargs: None)
    vi = tmp_path / "approved.vi"
    vi.write_bytes(b"offline VI")
    monkeypatch.setattr(WorkbenchToolRegistry, "_inspect_vi", lambda *args, **kwargs: {
        "tool": "inspect_vi", "ok": True, "vi_path": str(vi), "pseudo_code": "value = 1", "subvi_paths": [], "errors": []})
    def tool(call):
        return {"role": "assistant", "content": "", "tool_calls": [{"id": call, "type": "function",
            "function": {"name": "inspect_vi", "arguments": json.dumps({"vi_path": str(vi)})}}]}
    responses = iter([OfflineProviderResponse(tool("one")), OfflineProviderResponse({"role": "assistant", "content": "Grounded one"}),
                      OfflineProviderResponse(tool("two")), OfflineProviderResponse({"role": "assistant", "content": "Grounded two"})])
    calls = []
    def opener(request, **kwargs):
        calls.append(json.loads(request.data.decode("utf-8")))
        return next(responses)
    monkeypatch.setattr("urllib.request.urlopen", opener)
    service, scheduler = _real_production_service(tmp_path)
    try:
        conversation = service.create_conversation()
        from dataclasses import replace
        state = service.get_conversation_state(conversation.id)
        service.save_conversation_state(conversation.id, state.revision,
            replace(state, agent_mode="plan", approved_vi_paths=(str(vi),)))
        service.conversations.append_message(conversation.id, request_id="", role=MessageRole.user,
            kind=MessageKind.message, body={"content": "本地文件：" + json.dumps(str(vi))})
        first = service.send_message(conversation.id, "检查批准材料结构", skill_ids=["vi-inspection"])
        execution = service.get_execution(first.request_id)
        assert execution.client.run_configuration.digest == first.config_summary["effective_config_digest"]
        scheduler.run_next()
        assert service.get_run(conversation.id, first.request_id).status == "completed", execution.client.termination
        memories = [m for m in service.list_messages(conversation.id) if m.kind == "tool_memory"]
        assert len(memories) == 1 and memories[0].payload["memory_version"] == 1
        assert memories[0].payload["local_path"] == str(vi), memories[0].payload
        service.send_message(conversation.id, "核对批准材料结构", skill_ids=["vi-inspection"])
        scheduler.run_next()
        memories = [m for m in service.list_messages(conversation.id) if m.kind == "tool_memory"]
        assert [m.payload["memory_version"] for m in memories] == [1, 2]
        assert memories[0].payload["memory_key"] == memories[1].payload["memory_key"]
        assert all(not tool["function"]["name"].startswith("convert") for request in calls for tool in request.get("tools", []))
        projected = project_model_request(service.list_messages(conversation.id), "next")
        assert [m["memory_version"] for m in projected if m.get("kind") == "tool_memory"] == [2]
    finally:
        service.close()


def test_real_production_client_budget_exhaustion_is_traced_terminal(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("context budget must fail before HTTP")
    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    service, scheduler = _real_production_service(tmp_path)
    try:
        conversation = service.create_conversation()
        service.update_settings("agent", 0, {"context_budget_chars": 16000})
        record = service.send_message(conversation.id, "x" * 20000)
        scheduler.run_next()
        terminal = service.get_run(conversation.id, record.request_id)
        assert terminal.status == "failed"
        assert "[context_budget]" in terminal.projection["error"]
        assert len([e for e in service.get_run_events(conversation.id, record.request_id) if e.type.value == "run.terminal"]) == 1
    finally:
        service.close()


def test_real_production_cancel_closes_active_sse_without_force(tmp_path, monkeypatch):
    response = OfflineProviderResponse(streaming=True)
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: response)
    service, scheduler = _real_production_service(tmp_path)
    try:
        conversation = service.create_conversation()
        record = service.send_message(conversation.id, "hello")
        worker = scheduler.run_next_async()
        assert response.reading.wait(5)
        service.cancel_run(conversation.id, record.request_id)
        worker.join(5)
        assert response.closed.is_set() and not worker.is_alive()
        terminal = service.get_run(conversation.id, record.request_id)
        assert terminal.status == "canceled"
        assert not any(e.type.value == "run.force_cancel_requested" for e in service.get_run_events(conversation.id, record.request_id))
    finally:
        response.close()
        service.close()


def test_engine_persists_new_tool_memory_for_next_run(tmp_path):
    client = MemoryWritingClient()
    service, scheduler = _open_service(tmp_path / "wb.db", client=client)
    try:
        summary = service.create_conversation()
        service.send_message(summary.id, "第一轮")
        scheduler.run_next()

        kinds = [record.kind for record in service.list_messages(summary.id)]
        assert MessageKind.tool_memory.value in kinds

        client.memory_entries = []  # 第二轮不再新增记忆
        service.send_message(summary.id, "第二轮")
        scheduler.run_next()

        assert len(client.calls) == 2
        second = client.calls[1]
        carried = [
            item
            for item in second
            if item.get("kind") == "tool_memory"
            and item.get("memory_key") == "inspect_vi|leaf.vi|python"
        ]
        assert carried, "上一轮工具记忆应随下一轮请求带回（authorize 依赖）"
    finally:
        service.close()


# -- apply_grants_to_policy ------------------------------------------------------


def _pick_async(service, *, kind, purpose, conversation_id):
    outcome = {}

    def call():
        try:
            outcome["result"] = service.request_picker(
                kind=kind,
                purpose=purpose,
                conversation_id=conversation_id,
                timeout_seconds=5,
            )
        except WorkbenchError as error:
            outcome["error"] = error

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread, outcome


def _grant_for(service, conversation_id, *, kind, purpose, path):
    def runner(request):
        return str(path)

    service.picker._runner = runner
    thread, outcome = _pick_async(
        service,
        kind=kind,
        purpose=purpose,
        conversation_id=conversation_id,
    )
    assert service.serve_picker_one(timeout_seconds=2) is True
    thread.join(timeout=5)
    assert "error" not in outcome, outcome.get("error")
    return outcome["result"].grant_id


@pytest.fixture()
def grant_service(tmp_path):
    service, _scheduler = _open_service(
        tmp_path / "wb.db", client=ScriptedClient()
    )
    summary = service.create_conversation("授权会话")
    vi_file = tmp_path / "Leaf.vi"
    vi_file.write_bytes(b"")
    folder = tmp_path / "lib"
    folder.mkdir()
    yield service, summary.id, vi_file, folder
    service.close()


def test_apply_grants_merges_paths_and_folders(grant_service):
    service, conversation_id, vi_file, folder = grant_service
    file_grant = _grant_for(
        service,
        conversation_id,
        kind="file",
        purpose=ATTACHMENT_GRANT_PURPOSE,
        path=vi_file,
    )
    folder_grant = _grant_for(
        service,
        conversation_id,
        kind="folder",
        purpose=ATTACHMENT_GRANT_PURPOSE,
        path=folder,
    )

    state = service.apply_grants_to_policy(
        conversation_id, attachment_grant_ids=[file_grant, folder_grant]
    )

    assert str(vi_file) in [str(item) for item in state.approved_vi_paths]
    assert str(folder) in [str(item) for item in state.approved_vi_folders]
    # 空调用幂等：不加授权、不改 revision
    again = service.apply_grants_to_policy(conversation_id)
    assert again.revision == state.revision


def test_apply_grants_target_must_be_folder(grant_service):
    service, conversation_id, vi_file, _folder = grant_service
    file_grant = _grant_for(
        service,
        conversation_id,
        kind="file",
        purpose=CONVERSION_TARGET_GRANT_PURPOSE,
        path=vi_file,
    )
    with pytest.raises(WorkbenchError) as exc_info:
        service.apply_grants_to_policy(
            conversation_id, target_grant_id=file_grant
        )
    assert exc_info.value.code is WorkbenchErrorCode.invalid_argument


def test_apply_grants_target_folder_grant(grant_service):
    service, conversation_id, _vi_file, folder = grant_service
    grant = _grant_for(
        service,
        conversation_id,
        kind="folder",
        purpose=CONVERSION_TARGET_GRANT_PURPOSE,
        path=folder,
    )
    state = service.apply_grants_to_policy(conversation_id, target_grant_id=grant)
    assert [str(item) for item in state.approved_vi_folders] == [str(folder)]


def test_apply_grants_single_use(grant_service):
    service, conversation_id, vi_file, _folder = grant_service
    grant = _grant_for(
        service,
        conversation_id,
        kind="file",
        purpose=ATTACHMENT_GRANT_PURPOSE,
        path=vi_file,
    )
    service.apply_grants_to_policy(conversation_id, attachment_grant_ids=[grant])
    with pytest.raises(WorkbenchError) as exc_info:
        service.apply_grants_to_policy(conversation_id, attachment_grant_ids=[grant])
    assert exc_info.value.code is WorkbenchErrorCode.grant_already_consumed


def test_apply_grants_retries_stale_revision(grant_service, monkeypatch):
    service, conversation_id, vi_file, _folder = grant_service
    grant = _grant_for(
        service,
        conversation_id,
        kind="file",
        purpose=ATTACHMENT_GRANT_PURPOSE,
        path=vi_file,
    )
    original_save = service.conversations.save_state
    calls = {"count": 0}

    def flaky_save(cid, expected_revision, state):
        if calls["count"] == 0:
            calls["count"] += 1
            raise WorkbenchError(WorkbenchErrorCode.stale_revision, "并发写模拟")
        return original_save(cid, expected_revision, state)

    monkeypatch.setattr(service.conversations, "save_state", flaky_save)
    merged = service.apply_grants_to_policy(
        conversation_id, attachment_grant_ids=[grant]
    )
    assert calls["count"] == 1  # 首次 stale 后重试成功，无需第三次
    assert str(vi_file) in [str(item) for item in merged.approved_vi_paths]


# -- production 适配器 -----------------------------------------------------------


def test_build_model_settings_maps_chat_fields():
    settings = build_model_settings(
        {
            "provider": "GLM",
            "base_url": "http://localhost:8123/v1/",
            "model": "glm-5.3",
            "protocol": "anthropic",
            "reasoning_effort": "high",
            "thinking_enabled": True,
        },
        api_key="secret-value",
    )
    assert settings.model == "glm-5.3"
    assert settings.api_protocol == "anthropic"
    assert settings.reasoning_effort == "high"
    assert settings.thinking_enabled is True
    assert settings.api_key == "secret-value"
    assert settings.provider and settings.base_url  # 经 preset 规范化非空


def test_dpapi_secret_store_roundtrip_and_corruption(tmp_path, monkeypatch):
    from lv_trans.workbench import production
    def decrypt(value):
        if not value.startswith("encrypted:"):
            raise ValueError("invalid ciphertext")
        return value[len("encrypted:"):]
    monkeypatch.setattr(production, "protect_secret", lambda value: "encrypted:" + value)
    monkeypatch.setattr(production, "unprotect_secret", decrypt)
    store = DpapiSecretStore(tmp_path)
    assert store.load("chat") is None
    store.save("chat", "plain-secret")
    assert store.load("chat") == "plain-secret"
    blob = store._path("chat")
    blob.write_text("corrupt-not-base64!", encoding="utf-8")
    assert store.load("chat") is None  # 损坏按无凭据处理，不抛异常
    store.clear("chat")
    assert store.load("chat") is None


def _fake_conversations(state):
    class Fake:
        def get_state(self, conversation_id):
            return state

    return Fake()


def _registry_with_state(state):
    return WorkbenchToolRegistry(
        com_broker=object(), conversations=_fake_conversations(state)
    )


@pytest.mark.parametrize("mode", ["auto", "plan", "edit", "manual"])
def test_registry_attach_context_freezes_policy(mode):
    from lv_trans.agent.config import EffectiveRunConfig
    state = ConversationState(
        conversation_id="c1", revision=1, approved_vi_paths=(r"D:\proj\A.vi",)
    )
    registry = _registry_with_state(state)
    execution = SimpleNamespace(
        context=SimpleNamespace(conversation_id="c1"),
        config_summary={"action": "convert"},
        run_configuration=EffectiveRunConfig(agent_mode=mode, approved_paths=state.approved_vi_paths),
        request_approval=None,
    )
    registry.attach_context(execution)
    assert registry.permission_mode == state.vi_permission_mode
    assert registry._approved_vi_paths == {_path_key(Path(r"D:\proj\A.vi"))}
    assert registry._approved_vi_folders == set()
    # An explicit conversion action can never override the captured mode.
    assert registry.action_policy.mode is AgentMode(mode)


def test_registry_bridge_approval_relays_summary_and_result():
    from lv_trans.agent.config import EffectiveRunConfig
    registry = _registry_with_state(
        ConversationState(conversation_id="c1", revision=1)
    )
    seen = {}

    def approver(kind, tool_name, summary):
        seen.update(kind=kind, tool_name=tool_name, summary=summary)
        return True

    registry.attach_context(
        SimpleNamespace(
            context=SimpleNamespace(conversation_id="c1"),
            config_summary={},
            run_configuration=EffectiveRunConfig(),
            request_approval=approver,
        )
    )
    request = ToolApprovalRequest.create(
        "convert_vi",
        {"vi_path": r"D:\proj\A.vi", "target": "python"},
        r"D:\out",
    )
    assert registry._bridge_approval(request) is True
    assert request.approved is True and request.resolved.is_set()
    assert seen["kind"] == "action"
    assert seen["tool_name"] == "convert_vi"
    assert seen["summary"]["vi_path"] == r"D:\proj\A.vi"
    assert seen["summary"]["target"] == "python"
    # 引擎尚未注入审批入口：拒绝且不放行（不因缺审批人而放行）
    orphan = _registry_with_state(
        ConversationState(conversation_id="c1", revision=1)
    )
    orphan_request = ToolApprovalRequest.create("convert_vi", {}, r"D:\out")
    assert orphan._bridge_approval(orphan_request) is False
    assert orphan_request.approved is False


@pytest.mark.parametrize("kind", ["file", "folder"])
@pytest.mark.parametrize("outcome", ["approved", "denied", "canceled", "changed"])
def test_registry_missing_path_waits_for_explicit_approval(tmp_path, kind, outcome):
    from lv_trans.agent.config import EffectiveRunConfig
    from lv_trans.workbench.approvals import ApprovalDecision, ApprovalKind, ApprovalService

    target = tmp_path / ("target.vi" if kind == "file" else "source")
    if kind == "file":
        target.write_bytes(b"synthetic VI; no COM")
    else:
        target.mkdir()
    registry = _registry_with_state(ConversationState(conversation_id="c1", revision=1))
    approvals = ApprovalService(launch_session="test-launch")
    ready = threading.Event()
    requested, results, failures = [], [], []
    def request(kind, tool, summary):
        pending = approvals.create(conversation_id="c1", request_id="r1",
            kind=ApprovalKind(kind), tool_name=tool, summary=summary)
        requested.append(pending)
        ready.set()
        answer = approvals.wait(pending.approval_id)
        return answer.decision is ApprovalDecision.approved
    registry.attach_context(SimpleNamespace(context=SimpleNamespace(conversation_id="c1"),
        run_configuration=EffectiveRunConfig(), request_approval=request, is_cancelled=lambda: False))
    method = registry._validated_vi_path if kind == "file" else registry._validated_vi_folder
    def execute():
        try:
            results.append(method(str(target)))
        except Exception as error:
            failures.append(error)
    worker = threading.Thread(target=execute)
    worker.start()
    try:
        assert ready.wait(3)
        assert worker.is_alive() and results == []
        assert requested[0].kind == "path"
        assert str(target.resolve()) in requested[0].summary.values()
        if outcome == "canceled":
            approvals.release_all(reason="shutdown")
        else:
            if outcome == "changed":
                target.unlink() if kind == "file" else target.rmdir()
            approvals.decide(requested[0].approval_id,
                ApprovalDecision.denied if outcome == "denied" else ApprovalDecision.approved,
                launch_session="test-launch", conversation_id="c1", request_id="r1")
        worker.join(3)
        assert not worker.is_alive()
        if outcome == "approved":
            assert results == [target.resolve()] and failures == []
            assert method(str(target)) == target.resolve() and len(requested) == 1
        else:
            assert results == [] and len(failures) == 1 and isinstance(failures[0], PermissionError)
            assert _path_key(target) not in registry._approved_vi_paths
            assert _path_key(target) not in registry._approved_vi_folders
    finally:
        approvals.release_all(reason="shutdown")
        worker.join(3)
        registry.close()


# -- launcher --------------------------------------------------------------------


def _quiet_runtime(monkeypatch):
    if sys.platform == "win32":
        # Uvicorn's OS branch must not launch platform.py's shell `ver` fallback.
        monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "lv_trans.desktop_runtime.desktop_runtime_problem", lambda: ""
    )


def _assets_dir(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "assets" / "chunks").mkdir(parents=True)
    (assets / "index.html").write_text(
        '<html><head><link rel="stylesheet" href="/assets/index-a1.css">'
        '<link rel="icon" href="/favicon.svg"></head><body>workbench-fixture'
        '<script type="module" src="/assets/index-b2.js"></script></body></html>',
        encoding="utf-8",
    )
    for name, content in {
        "assets/index-a1.css": "body { color: black; }",
        "assets/index-b2.js": 'import("./chunks/lazy-c3.js");',
        "assets/chunks/lazy-c3.js": "export const loaded = true;",
        "favicon.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>',
    }.items():
        (assets / name).write_text(content, encoding="utf-8")
    (assets / "og.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    return assets


def test_missing_web_dependency_reports_actionable_fix(tmp_path, monkeypatch):
    _quiet_runtime(monkeypatch)
    real_find_spec = launcher_mod.importlib.util.find_spec

    def fake_find_spec(name, *args, **kwargs):
        if name in ("fastapi", "uvicorn"):
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr("importlib.util.find_spec", fake_find_spec)
    err = io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(
        data_dir=tmp_path, stderr=err
    )
    assert launcher.start() == launcher_mod.EXIT_ERROR
    message = err.getvalue()
    assert "fastapi、uvicorn" in message
    assert "pip install -r requirements.txt" in message


def test_assets_missing_reports_rebuild_instructions(tmp_path, monkeypatch):
    _quiet_runtime(monkeypatch)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(
        launcher_mod, "_assets_candidates", lambda explicit=None: [empty]
    )
    err = io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(
        data_dir=tmp_path, stderr=err
    )
    assert launcher.start() == launcher_mod.EXIT_ERROR
    message = err.getvalue()
    assert "index.html" in message
    assert "npm --prefix web run build" in message
    assert "sync_workbench_assets" in message


def test_assets_candidates_order_env_between_explicit_and_package():
    candidates = launcher_mod._assets_candidates(r"D:\explicit")
    assert str(candidates[0]) == r"D:\explicit"
    assert candidates[-1].name == "dist-spa"


def test_second_instance_exits_locked(tmp_path, monkeypatch):
    _quiet_runtime(monkeypatch)
    assets = _assets_dir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = SingleInstanceLock(data_dir / "workbench.lock")
    assert lock.acquire()
    try:
        err = io.StringIO()
        launcher = launcher_mod.WorkbenchLauncher(
            data_dir=data_dir,
            assets_root=str(assets),
            stderr=err,
        )
        assert launcher.start() == launcher_mod.EXIT_LOCKED
        assert "单实例锁" in err.getvalue()
    finally:
        lock.release()


def test_migration_failure_exits_with_actionable_error(tmp_path, monkeypatch):
    _quiet_runtime(monkeypatch)
    assets = _assets_dir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    shutil.copyfile(
        Path(__file__).parent / "fixtures" / "workbench" / "conversations_corrupt.json",
        data_dir / "conversations.json",
    )
    err = io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(
        data_dir=data_dir,
        assets_root=str(assets),
        dialog_runner=lambda request: None,
        stderr=err,
    )
    assert launcher.start() == launcher_mod.EXIT_MIGRATION
    assert "旧会话导入失败" in err.getvalue()


def _run_launcher_until_ready(tmp_path, monkeypatch, *, legacy_fixture=None):
    _quiet_runtime(monkeypatch)
    assets = _assets_dir(tmp_path)
    data_dir = tmp_path / "data"
    if legacy_fixture is not None:
        data_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            Path(__file__).parent / "fixtures" / "workbench" / legacy_fixture,
            data_dir / "conversations.json",
        )
    opened = {}
    launcher = launcher_mod.WorkbenchLauncher(
        data_dir=data_dir,
        assets_root=str(assets),
        dialog_runner=lambda request: None,
        browser_opener=lambda url: bool(opened.setdefault("url", url)) or True,
        stderr=io.StringIO(),
    )
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault("code", launcher.start()), daemon=True
    )
    thread.start()
    deadline = time.monotonic() + START_TIMEOUT
    try:
        while time.monotonic() < deadline:
            if (
                launcher.port is not None
                and launcher.server is not None
                and launcher.server.started
                and opened.get("url")
            ):
                return launcher, thread, result, opened
            assert thread.is_alive(), "launcher 线程提前退出：{}".format(
                launcher._stderr.getvalue()
            )
            time.sleep(0.05)
        raise AssertionError("HTTP 服务未在 {} 秒内就绪".format(START_TIMEOUT))
    except BaseException:
        _stop_launcher(launcher, thread)
        raise


def _stop_launcher(launcher, thread):
    # 即便前面的 HTTP/assert 失败，也让 owner thread 执行正常 teardown。
    if launcher.server is not None:
        launcher.server.should_exit = True
    thread.join(timeout=JOIN_TIMEOUT)
    assert not thread.is_alive(), launcher._stderr.getvalue()


def _origin_headers(origin, token=None):
    headers = {"Origin": origin}
    if token:
        headers["Authorization"] = "Bearer {}".format(token)
    return headers


def test_offline_start_bootstrap_serve_and_thread_recycling(
    tmp_path, monkeypatch
):
    launcher, thread, result, opened = _run_launcher_until_ready(
        tmp_path, monkeypatch
    )
    port = launcher.port
    origin = "http://127.0.0.1:{}".format(port)
    url = opened["url"]
    try:
        assert url.startswith("http://127.0.0.1:{}/#bootstrap=".format(port))
        nonce = url.split("#bootstrap=", 1)[1]
        with httpx.Client(timeout=10, trust_env=False) as client:
            health = client.get(origin + "/api/v1/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            # 浏览器必须先匿名加载真正的 Vite 入口与所有静态依赖，才可能 exchange。
            for path in (
                "/", "/index.html", "/assets/index-b2.js", "/assets/index-a1.css",
                "/assets/chunks/lazy-c3.js", "/favicon.svg", "/og.png",
            ):
                response = client.get(origin + path)
                assert response.status_code == 200, (path, response.text)
                assert response.headers["Cache-Control"] == "no-store"
                assert response.headers["Content-Security-Policy"]
                assert response.headers["Referrer-Policy"] == "no-referrer"
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert nonce not in response.text
            assert client.get(origin + "/api/v1/conversations").status_code == 401

            exchange = client.post(
                origin + "/api/v1/session/exchange",
                json={"nonce": nonce},
                headers={"Origin": origin},
            )
            assert exchange.status_code == 200, exchange.text
            token = exchange.json()["token"]

            listed = client.get(
                origin + "/api/v1/conversations", headers=_origin_headers(origin, token)
            )
            assert listed.status_code == 200
            reused = client.post(
                origin + "/api/v1/session/exchange", json={"nonce": nonce},
                headers={"Origin": origin},
            )
            assert reused.status_code == 401

            shutdown = client.post(
                origin + "/api/v1/lifecycle/shutdown",
                json={"wait_timeout_seconds": 5},
                headers=_origin_headers(origin, token),
            )
            assert shutdown.status_code == 200, shutdown.text
            assert shutdown.json()["shutdown"] is True
    finally:
        _stop_launcher(launcher, thread)
    assert not thread.is_alive()
    assert result["code"] == launcher_mod.EXIT_OK
    # 线程回收：uvicorn 线程与 scheduler worker 都必须结束
    assert launcher.server_thread is not None
    assert not launcher.server_thread.is_alive()
    assert all(
        not worker.is_alive() for worker in launcher.scheduler._workers
    )
    assert launcher.service is not None
    assert launcher.service._store._connection is None  # store 已关
    # 锁已释放：可再次获取
    relock = SingleInstanceLock(
        Path(launcher.data_dir) / "workbench.lock"
    )
    assert relock.acquire()
    relock.release()


def test_legacy_conversations_visible_after_migration(tmp_path, monkeypatch):
    launcher, thread, result, opened = _run_launcher_until_ready(
        tmp_path,
        monkeypatch,
        legacy_fixture="conversations_schema2_full.json",
    )
    port = launcher.port
    origin = "http://127.0.0.1:{}".format(port)
    nonce = opened["url"].split("#bootstrap=", 1)[1]
    try:
        with httpx.Client(timeout=10, trust_env=False) as client:
            exchange = client.post(
                origin + "/api/v1/session/exchange",
                json={"nonce": nonce},
                headers={"Origin": origin},
            )
            assert exchange.status_code == 200, exchange.text
            token = exchange.json()["token"]
            listed = client.get(
                origin + "/api/v1/conversations",
                headers=_origin_headers(origin, token),
            )
            assert listed.status_code == 200, listed.text
            payload = listed.json()
            items = payload.get("items", payload)
            titles = [item.get("title") for item in items]
            assert "完整会话" in titles
            assert "空会话" in titles
            client.post(
                origin + "/api/v1/lifecycle/shutdown",
                json={"wait_timeout_seconds": 5},
                headers=_origin_headers(origin, token),
            )
    finally:
        _stop_launcher(launcher, thread)
    assert result["code"] == launcher_mod.EXIT_OK
    # 迁移备份保留在数据目录（§5.3）
    backups = list(Path(launcher.data_dir).glob("conversations.pre-import.*"))
    assert backups, "迁移备份缺失"
    assert json.loads(backups[0].read_text(encoding="utf-8"))


class FakeNativeRunner:
    def __init__(self):
        self.owner = threading.get_ident()
        self.closed = False

    def __call__(self, request):
        assert threading.get_ident() == self.owner
        return None

    def close(self):
        assert threading.get_ident() == self.owner
        self.closed = True


def _native_launcher(tmp_path, monkeypatch, runner):
    _quiet_runtime(monkeypatch)
    monkeypatch.setattr(
        "lv_trans.workbench.windows_picker.WindowsDialogRunner", lambda: runner
    )
    return launcher_mod.WorkbenchLauncher(
        data_dir=tmp_path / "data", assets_root=str(_assets_dir(tmp_path)),
        stderr=io.StringIO(),
    )


def _assert_launcher_released(launcher):
    if launcher.scheduler is not None:
        assert all(not worker.is_alive() for worker in launcher.scheduler._workers)
    if launcher.server_thread is not None:
        assert not launcher.server_thread.is_alive()
    if launcher._socket is not None:
        assert launcher._socket.fileno() == -1
    relock = SingleInstanceLock(launcher.data_dir / "workbench.lock")
    assert relock.acquire()
    relock.release()


def test_default_native_runner_owned_and_no_tk(tmp_path, monkeypatch):
    runner = FakeNativeRunner()
    launcher = _native_launcher(tmp_path, monkeypatch, runner)
    monkeypatch.setitem(sys.modules, "tkinter", None)

    def serve(session):
        assert launcher.service.picker._runner is runner
        return launcher_mod.EXIT_OK

    monkeypatch.setattr(launcher, "_serve", serve)
    assert launcher.start() == launcher_mod.EXIT_OK, launcher._stderr.getvalue()
    assert runner.closed
    assert launcher.service._store._connection is None
    _assert_launcher_released(launcher)


def test_injected_runner_is_not_owned(tmp_path, monkeypatch):
    runner = FakeNativeRunner()
    launcher = _native_launcher(tmp_path, monkeypatch, None)
    launcher._dialog_runner = runner
    monkeypatch.setattr(launcher, "_serve", lambda session: launcher_mod.EXIT_OK)
    assert launcher.start() == launcher_mod.EXIT_OK
    assert launcher._picker_runtime is None
    assert not runner.closed
    _assert_launcher_released(launcher)


def test_native_init_failure_exits_before_http(tmp_path, monkeypatch):
    launcher = _native_launcher(tmp_path, monkeypatch, None)

    def fail_init():
        raise RuntimeError("STA apartment conflict")

    monkeypatch.setattr(
        "lv_trans.workbench.windows_picker.WindowsDialogRunner", fail_init
    )
    monkeypatch.setattr(launcher, "_serve", lambda session: pytest.fail("HTTP started"))
    assert launcher.start() == launcher_mod.EXIT_ERROR
    assert "STA" in launcher._stderr.getvalue()
    assert "pywin32" in launcher._stderr.getvalue()
    assert launcher.service is None and launcher.scheduler is None
    _assert_launcher_released(launcher)


@pytest.mark.parametrize("failure", ["registry", "scheduler", "secret", "app", "config", "server", "thread"])
def test_assembly_failure_releases_native_and_resources(tmp_path, monkeypatch, failure):
    runner = FakeNativeRunner()
    launcher = _native_launcher(tmp_path, monkeypatch, runner)

    def fail(*args, **kwargs):
        raise RuntimeError("injected {} failure".format(failure))

    targets = {
        "registry": "lv_trans.workbench.production.make_registry_factory",
        "scheduler": "lv_trans.desktop.controller.DesktopRequestScheduler",
        "secret": "lv_trans.workbench.production.DpapiSecretStore",
        "app": "lv_trans.workbench.api.app.create_app",
        "config": "uvicorn.Config",
        "server": "uvicorn.Server",
    }
    if failure == "thread":
        original_start = threading.Thread.start

        def start(thread):
            if thread.name == "lvagent-workbench-http":
                fail()
            return original_start(thread)

        monkeypatch.setattr(threading.Thread, "start", start)
    else:
        monkeypatch.setattr(targets[failure], fail)
    assert launcher.start() == launcher_mod.EXIT_ERROR
    assert "injected {} failure".format(failure) in launcher._stderr.getvalue()
    assert runner.closed
    if launcher.service is not None:
        assert launcher.service._store._connection is None
    _assert_launcher_released(launcher)


def test_partial_service_open_failure_closes_internal_store(tmp_path, monkeypatch):
    from lv_trans.workbench import service as service_mod

    stores = []
    real_store = service_mod.WorkbenchStore

    class CapturedStore(real_store):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            stores.append(self)

    def fail(*args):
        raise RuntimeError("stale run recovery failed")

    runner = FakeNativeRunner()
    launcher = _native_launcher(tmp_path, monkeypatch, runner)
    monkeypatch.setattr(service_mod, "WorkbenchStore", CapturedStore)
    monkeypatch.setattr(service_mod.RunRepository, "interrupt_stale_runs", fail)
    assert launcher.start() == launcher_mod.EXIT_ERROR
    assert launcher.service is None
    assert stores and all(store._connection is None for store in stores)
    assert runner.closed
    _assert_launcher_released(launcher)


@pytest.mark.parametrize("external_scheduler", [False, True])
def test_service_partial_open_cleans_only_owned_scheduler(
    tmp_path, monkeypatch, external_scheduler
):
    from lv_trans.workbench import service as service_mod

    scheduler = FakeScheduler()
    closed = []
    monkeypatch.setattr(scheduler, "close", lambda **kwargs: closed.append(kwargs))
    monkeypatch.setattr(
        "lv_trans.desktop.controller.DesktopRequestScheduler", lambda **kwargs: scheduler
    )

    def fail(*args):
        raise RuntimeError("partial facade construction")

    monkeypatch.setattr(service_mod.RunRepository, "interrupt_stale_runs", fail)
    with pytest.raises(RuntimeError, match="partial facade construction"):
        WorkbenchService.open(
            tmp_path / "partial.db", launch_session="partial",
            scheduler_factory=(lambda: scheduler) if external_scheduler else None,
        )
    assert closed == ([] if external_scheduler else [{"wait": True}])


def test_partial_open_preserves_original_error_when_cleanup_fails(tmp_path, monkeypatch, caplog):
    from lv_trans.workbench import service as service_mod

    stores = []
    real_store = service_mod.WorkbenchStore

    class CapturedStore(real_store):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            stores.append(self)

    scheduler = FakeScheduler()

    def fail_close(**kwargs):
        raise RuntimeError("scheduler cleanup failed")

    def fail_recovery(*args):
        raise ValueError("original recovery failed")

    monkeypatch.setattr(service_mod, "WorkbenchStore", CapturedStore)
    monkeypatch.setattr(scheduler, "close", fail_close)
    monkeypatch.setattr("lv_trans.desktop.controller.DesktopRequestScheduler", lambda **kwargs: scheduler)
    monkeypatch.setattr(service_mod.RunRepository, "interrupt_stale_runs", fail_recovery)
    with pytest.raises(ValueError, match="original recovery failed"):
        WorkbenchService.open(tmp_path / "cleanup.db", launch_session="cleanup")
    assert stores and all(store._connection is None for store in stores)
    assert "scheduler cleanup failed" in caplog.text


@pytest.mark.parametrize("broken", [
    None, "service", "picker", "hub", "http", "scheduler", "broker",
    "storage", "service-close", "store", "native",
])
def test_teardown_order_survives_individual_failures(tmp_path, monkeypatch, broken):
    events = []
    runner = FakeNativeRunner()
    launcher = _native_launcher(tmp_path, monkeypatch, runner)

    def action(name):
        def call(*args, **kwargs):
            events.append(name)
            if name == broken:
                raise RuntimeError(name + " close failed")
        return call

    class Server:
        @property
        def should_exit(self):
            return False

        @should_exit.setter
        def should_exit(self, value):
            action("http")()

    def serve(session):
        # Real service assembly is released first, then instrument only teardown.
        launcher.service.close()
        launcher.scheduler.close(wait=True)
        assert launcher.com_broker is None  # Default saved-graph service owns no COM broker.
        launcher.storage.close()
        launcher.storage = SimpleNamespace(close=action("storage"))
        launcher.service = SimpleNamespace(
            shutdown=action("service"), picker=SimpleNamespace(close=action("picker")),
            _hub=SimpleNamespace(close_all=action("hub")), close=action("service-close"),
            _store=SimpleNamespace(close=action("store")),
        )
        launcher.server = Server()
        launcher.scheduler = SimpleNamespace(close=action("scheduler"))
        launcher.com_broker = SimpleNamespace(close=action("broker"))
        launcher._picker_runtime = SimpleNamespace(close=action("native"))
        return launcher_mod.EXIT_OK

    original_release = SingleInstanceLock.release

    def release(lock):
        if lock.path.name == "workbench.lock":
            events.append("lock")
        return original_release(lock)

    monkeypatch.setattr(launcher, "_serve", serve)
    monkeypatch.setattr(SingleInstanceLock, "release", release)
    code = launcher.start()
    assert code == (launcher_mod.EXIT_ERROR if broken else launcher_mod.EXIT_OK)
    assert events == [
        "service", "picker", "hub", "http", "scheduler", "broker",
        "storage", "service-close", "store", "native", "lock",
    ]


def test_source_entry_forwards_only_to_launcher(monkeypatch):
    calls = []
    monkeypatch.setattr(launcher_mod, "main", lambda: calls.append("main"))
    original_path = list(sys.path)
    try:
        runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts" / "run_desktop_agent.py"),
            run_name="__main__",
        )
    finally:
        sys.path[:] = original_path
    assert calls == ["main"]


def test_console_and_all_bat_branches_share_launcher():
    root = Path(__file__).resolve().parents[1]
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'lv-agent-desktop = "lv_trans.workbench.launcher:main"' in project
    bat = (root / "run_lv_agent.bat").read_text(encoding="utf-8")
    probes = [line for line in bat.splitlines() if ' -c "' in line]
    assert len(probes) == 4
    for line in probes[:3]:
        assert all(name in line for name in ("pythoncom", "win32com.client", "fastapi", "uvicorn"))
        assert "struct.calcsize('P') * 8 == %LV_TRANS_LABVIEW_BITNESS%" in line
        assert " -B -c " in line
    assert all(name in probes[3] for name in (
        "pythoncom", "win32com.client", "fastapi", "uvicorn", "openpyxl"
    ))
    assert "actual == expected" in probes[3]
    branches = [line.strip() for line in bat.splitlines() if " -B scripts\\run_desktop_agent.py" in line]
    assert branches == [
        '".venv\\Scripts\\python.exe" -B scripts\\run_desktop_agent.py',
        'py -%%V-%LV_TRANS_LABVIEW_BITNESS% -B scripts\\run_desktop_agent.py',
        'python -B scripts\\run_desktop_agent.py',
        '"%LV_AGENT_PYTHON%" -B scripts\\run_desktop_agent.py',
    ]
    assert bat.count("goto :finish") == 3
    assert "tkinter" not in bat.lower()


def test_contract_commands_use_one_explicit_driver():
    root = Path(__file__).resolve().parents[1]
    package = json.loads((root / "web" / "package.json").read_text(encoding="utf-8"))
    for mode in ("openapi", "generate", "check"):
        assert package["scripts"]["contracts:" + mode] == "node scripts/contracts.mjs " + mode
    assert "tests/contracts/*.test.mjs" in package["scripts"]["test"]


@pytest.mark.parametrize("code", [0, 2, 3, 4])
def test_main_exit_code_contract(monkeypatch, code):
    monkeypatch.setattr(
        launcher_mod, "WorkbenchLauncher", lambda: SimpleNamespace(start=lambda: code)
    )
    if code:
        with pytest.raises(SystemExit) as error:
            launcher_mod.main()
        assert error.value.code == code
    else:
        assert launcher_mod.main() is None
