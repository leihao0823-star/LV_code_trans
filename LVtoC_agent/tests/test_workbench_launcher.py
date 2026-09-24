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
    """第一轮把工具记忆写进消息列表（模拟 client upsert 行为）。"""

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
        for entry in self.memory_entries:
            messages.append(dict(entry))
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
            "base_url": "https://api.example.cn/",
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


def test_dpapi_secret_store_roundtrip_and_corruption(tmp_path):
    store = DpapiSecretStore(tmp_path)
    assert store.load("chat") is None
    store.save("chat", "plain-secret")
    assert store.load("chat") == "plain-secret"
    blob = tmp_path / "workbench-chat-secret.bin"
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


def test_registry_attach_context_freezes_policy():
    state = ConversationState(
        conversation_id="c1", revision=1, approved_vi_paths=(r"D:\proj\A.vi",)
    )
    registry = _registry_with_state(state)
    execution = SimpleNamespace(
        context=SimpleNamespace(conversation_id="c1"),
        config_summary={"action": "convert"},
        request_approval=None,
    )
    registry.attach_context(execution)
    assert registry.permission_mode == state.vi_permission_mode
    assert registry._approved_vi_paths == {_path_key(Path(r"D:\proj\A.vi"))}
    assert registry._approved_vi_folders == set()
    # convert 显式动作 → 本轮 edit 模式；未指定动作保持默认 AUTO
    assert registry.action_policy.mode is AgentMode.EDIT


def test_registry_bridge_approval_relays_summary_and_result():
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


# -- launcher --------------------------------------------------------------------


def _quiet_runtime(monkeypatch):
    monkeypatch.setattr(
        "lv_trans.desktop_runtime.desktop_runtime_problem", lambda: ""
    )


def _assets_dir(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text(
        "<html>workbench-fixture</html>", encoding="utf-8"
    )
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
    assert url.startswith("http://127.0.0.1:{}/#bootstrap=".format(port))
    nonce = url.split("#bootstrap=", 1)[1]
    try:
        with httpx.Client(timeout=10) as client:
            health = client.get(origin + "/api/v1/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            exchange = client.post(
                origin + "/api/v1/session/exchange",
                json={"nonce": nonce},
                headers={"Origin": origin},
            )
            assert exchange.status_code == 200, exchange.text
            token = exchange.json()["token"]

            # 无 bearer 的静态请求被拒；带 bearer 才能拿到 SPA index
            unauth = client.get(origin + "/")
            assert unauth.status_code == 401
            index = client.get(origin + "/", headers=_origin_headers(origin, token))
            assert index.status_code == 200
            assert "workbench-fixture" in index.text

            shutdown = client.post(
                origin + "/api/v1/lifecycle/shutdown",
                json={"wait_timeout_seconds": 5},
                headers=_origin_headers(origin, token),
            )
            assert shutdown.status_code == 200, shutdown.text
            assert shutdown.json()["shutdown"] is True
    finally:
        thread.join(timeout=JOIN_TIMEOUT)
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
        with httpx.Client(timeout=10) as client:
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
        thread.join(timeout=JOIN_TIMEOUT)
    assert result["code"] == launcher_mod.EXIT_OK
    # 迁移备份保留在数据目录（§5.3）
    backups = list(Path(launcher.data_dir).glob("conversations.pre-import.*"))
    assert backups, "迁移备份缺失"
    assert json.loads(backups[0].read_text(encoding="utf-8"))
