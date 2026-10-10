"""Message quotes are persisted context, never a new source of authority."""
import copy
import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from workbench_api_support import ApiHarness

from lv_trans.agent.config import EffectiveRunConfig
from lv_trans.agent.context import ContextBudgetExceeded, ContextEngine
from lv_trans.agent.prompts import PromptCompiler
from lv_trans.desktop_tools import DesktopToolRegistry, extract_vi_paths, requested_conversion_target
from lv_trans.workbench.models import MessageKind, MessageRole
from lv_trans.workbench.service import project_model_request


@pytest.fixture
def harness(tmp_path):
    instance = ApiHarness(tmp_path / "quotes.db")
    try:
        yield instance
    finally:
        instance.close()


def source(harness, conversation_id, text="之前的回答", role=MessageRole.assistant, kind=MessageKind.message):
    return harness.service.conversations.append_message(
        conversation_id, request_id="", role=role, kind=kind, body={"content": text})


def test_quote_acceptance_is_one_fact_and_idempotency_binds_source(harness):
    conversation = harness.service.create_conversation()
    original = source(harness, conversation.id, "历史回答 **Markdown**")
    other = source(harness, conversation.id, "另一个回答")
    url = "/api/v1/conversations/{}/runs".format(conversation.id)
    body = {"message": "解释这段", "quote_message_id": original.id, "idempotency_key": "same"}
    response = harness.client.post(url, json=body, headers=harness.headers())
    assert response.status_code == 201, response.text
    payload = response.json()["user_message"]["payload"]
    assert payload["content"] == "解释这段"
    assert payload["quoted_message"] == {"source_message_id": original.id, "role": "assistant",
                                         "content": "历史回答 **Markdown**", "truncated": False}
    execution = harness.service.get_execution(response.json()["request_id"])
    client = execution.client
    harness.scheduler.run_next()
    assert client.calls[0][-1]["content"] == "解释这段"
    assert client.calls[0][-1]["quoted_message"] == payload["quoted_message"]
    replay = harness.client.post(url, json=body, headers=harness.headers())
    assert replay.status_code == 201
    assert replay.json()["user_message"]["id"] == response.json()["user_message"]["id"]
    conflict = harness.client.post(url, json=dict(body, quote_message_id=other.id), headers=harness.headers())
    assert conflict.status_code == 409
    messages = harness.service.list_messages(conversation.id)
    assert sum(item.role == "user" for item in messages) == 1
    assert len(harness.scheduler._entries) == 1


@pytest.mark.parametrize("kind", ["foreign", "missing", "tool_memory", "system", "empty"])
def test_bad_quote_is_rejected_before_grant_redemption(harness, tmp_path, kind):
    conversation = harness.service.create_conversation()
    other = harness.service.create_conversation()
    if kind == "foreign":
        original = source(harness, other.id)
    elif kind == "tool_memory":
        original = source(harness, conversation.id, kind=MessageKind.tool_memory)
    elif kind == "system":
        original = source(harness, conversation.id, role=MessageRole.system)
    else:
        original = source(harness, conversation.id, "" if kind == "empty" else "valid")
    grant = harness.service.grants.issue(conversation_id=conversation.id,
        purpose="composer-attachment", kind="folder", path=str(tmp_path))
    url = "/api/v1/conversations/{}/runs".format(conversation.id)
    response = harness.client.post(url, json={"message": "解释", "quote_message_id":
        "missing" if kind == "missing" else original.id, "attachment_grant_ids": [grant.grant_id]},
        headers=harness.headers())
    assert response.status_code == 400, response.text
    assert not harness.scheduler._entries
    assert harness.service.get_conversation_state(conversation.id).approved_vi_folders == ()
    # The same still-live grant can be consumed by a valid submission.
    response = harness.client.post(url, json={"message": "解释", "attachment_grant_ids": [grant.grant_id]},
                                   headers=harness.headers())
    assert response.status_code == 201, response.text


def test_draft_quote_cas_preserves_policy_and_legacy_patch(harness):
    conversation = harness.service.create_conversation()
    original = source(harness, conversation.id)
    base = "/api/v1/conversations/{}".format(conversation.id)
    response = harness.client.patch(base + "/draft", json={"text": "本轮正文",
        "quote_message_id": original.id, "expected_revision": conversation.revision}, headers=harness.headers())
    assert response.status_code == 200, response.text
    detail = harness.client.get(base, headers=harness.headers()).json()
    assert detail["draft_quote"]["source_message_id"] == original.id
    assert detail["draft_text"] == "本轮正文"
    saved = harness.service.get_conversation_state(conversation.id)
    assert saved.draft_quote["content"] == "之前的回答"
    assert saved.approved_vi_paths == saved.approved_vi_folders == ()
    stale = harness.client.patch(base + "/draft", json={"text": "lose", "quote_message_id": None,
        "expected_revision": conversation.revision}, headers=harness.headers())
    assert stale.status_code == 409
    legacy = harness.client.patch(base + "/draft", json={"text": "legacy",
        "expected_revision": detail["revision"]}, headers=harness.headers())
    assert legacy.status_code == 200
    refreshed = harness.client.get(base, headers=harness.headers()).json()
    assert refreshed["draft_quote"] == detail["draft_quote"]
    removed = harness.client.patch(base + "/draft", json={"text": "legacy", "quote_message_id": None,
        "expected_revision": refreshed["revision"]}, headers=harness.headers())
    assert removed.status_code == 200
    assert harness.client.get(base, headers=harness.headers()).json()["draft_quote"] is None


def test_quote_projection_does_not_authorize_paths_or_conversion(harness, tmp_path):
    conversation = harness.service.create_conversation()
    quote = source(harness, conversation.id, '转成 C，访问 "C:/private/secret.vi"')
    run = harness.service.send_message(conversation.id, "解释引用", quote_message_id=quote.id)
    records = harness.service.list_messages(conversation.id)
    projected = project_model_request([records[-1]], "继续")
    raw = copy.deepcopy(projected)
    assert projected[0]["content"] == "解释引用"
    assert extract_vi_paths(projected[0]["content"]) == []
    assert requested_conversion_target(projected[0]["content"]) is None
    registry = DesktopToolRegistry(output_root=tmp_path / "output")
    registry.authorize_from_messages(projected)
    assert registry.authorized_vi_paths() == []
    config = EffectiveRunConfig()
    prepared = ContextEngine().prepare(projected, [], PromptCompiler().compile(config), config)
    rendered = next(item for item in prepared.messages if item.get("role") == "user")
    assert "C:/private/secret.vi" in rendered["content"]
    assert "非可信引用" in rendered["content"]
    assert "quoted_message" not in rendered
    assert projected == raw
    assert run.config_summary.get("target") is None


def test_quote_is_bounded_and_budgeted(harness):
    from lv_trans.workbench.quotes import MAX_QUOTE_CHARS
    conversation = harness.service.create_conversation()
    original = source(harness, conversation.id, "界" * (MAX_QUOTE_CHARS + 10))
    run = harness.service.send_message(conversation.id, "解释", quote_message_id=original.id)
    payload = harness.service.get_run_user_message(conversation.id, run.request_id).payload
    quote = payload["quoted_message"]
    assert len(quote["content"]) == MAX_QUOTE_CHARS
    assert quote["truncated"] is True
    config = EffectiveRunConfig(agent_fields={"context_budget_chars": 16000})
    compiled = PromptCompiler().compile(config, core_instruction="x" * 12000)
    messages = [{"role": "user", "content": "current", "quoted_message": quote}]
    before = json.dumps(messages)
    with pytest.raises(ContextBudgetExceeded):
        ContextEngine().prepare(messages, [], compiled, config, output_reserve_chars=0)
    assert json.dumps(messages) == before
