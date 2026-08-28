import json
import threading
import time
import urllib.error
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop_tools import DesktopToolRegistry
from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    apply_known_model,
    assistant_message_from_payload,
    compact_messages,
    content_from_payload,
    fallback_conversion_target,
    model_provider_preset,
    normalize_chat_endpoint,
    normalize_model_provider,
    persisted_tool_memory,
    tool_calls_from_message,
    upsert_persisted_tool_memory,
)


def test_normalize_chat_endpoint_accepts_glm_root_and_complete_url():
    assert normalize_chat_endpoint("https://open.bigmodel.cn/api/paas/v4") == (
        "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    )
    complete = "https://example.test/v1/chat/completions"
    assert normalize_chat_endpoint(complete) == complete


def test_model_provider_presets_use_canonical_official_endpoints():
    assert tuple(MODEL_PROVIDER_PRESETS) == ("GLM", "GPT", "DeepSeek")
    assert model_provider_preset("GLM").base_url == (
        "https://open.bigmodel.cn/api/paas/v4"
    )
    assert model_provider_preset("OpenAI").base_url == "https://api.openai.com/v1"
    assert model_provider_preset("DeepSeek").base_url == "https://api.deepseek.com"
    assert model_provider_preset("DeepSeek").default_model == "deepseek-v4-flash"
    assert normalize_model_provider(
        "通用兼容",
        "https://api.openai.com/v1",
    ) == "GPT"


def test_known_model_switch_updates_provider_endpoint_wire_id_and_key():
    class Store:
        def get_api_key(self, provider, base_url=None):
            assert provider == "DeepSeek"
            assert base_url == "https://api.deepseek.com"
            return "deepseek-secret"

    settings = ModelSettings(
        provider="GLM",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        model="glm-5.2",
        api_key="glm-secret",
    )
    with patch(
        "lv_trans.desktop_client.get_secret_store",
        return_value=Store(),
    ):
        apply_known_model(settings, "deepseek-V4-pro")

    assert settings.provider == "DeepSeek"
    assert settings.base_url == "https://api.deepseek.com"
    assert settings.model == "deepseek-reasoner"
    assert settings.api_key == "deepseek-secret"


def test_desktop_settings_ignore_stored_user_defined_service_address():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(
            provider="DeepSeek",
            base_url="https://user-controlled.invalid/v1",
            model="deepseek-v4-pro",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            path = settings.save_local()
            loaded = ModelSettings.load()

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["base_url"] == "https://api.deepseek.com"
        assert loaded.provider == "DeepSeek"
        assert loaded.base_url == "https://api.deepseek.com"
        assert loaded.model == "deepseek-v4-pro"


def test_content_from_payload_handles_stream_and_message_shapes():
    assert content_from_payload(
        {"choices": [{"delta": {"content": "你好"}}]}
    ) == "你好"
    assert content_from_payload(
        {"choices": [{"message": {"content": "完成"}}]}
    ) == "完成"


def test_tool_call_payload_is_preserved_and_parsed():
    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "convert_vi",
                                "arguments": '{"vi_path":"D:\\\\demo.vi","target":"c"}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    message = assistant_message_from_payload(payload)
    calls = tool_calls_from_message(message)
    assert len(calls) == 1
    assert calls[0].id == "call-1"
    assert calls[0].name == "convert_vi"
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi", "target": "c"}


def test_fallback_conversion_target_detects_python_c_and_inspection_only():
    assert fallback_conversion_target("转换为 Python") == "python"
    assert fallback_conversion_target("请生成 C 语言代码") == "c"
    assert fallback_conversion_target("转换为 Python 或 C") == "c"
    assert fallback_conversion_target("只读取并解释这个 VI") is None
    assert fallback_conversion_target("请转换这个 VI") is None
    assert fallback_conversion_target(
        r"解析 C:\Project\Parameter Convert.vi"
    ) is None
    assert fallback_conversion_target("解析这个 C 语言转换逻辑") is None


def test_plan_mode_inspects_but_never_runs_direct_conversion():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "plan.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(
            output_root=Path(folder) / "output",
            agent_mode=AgentMode.PLAN,
        )
        client = CompatibleChatClient(ModelSettings(api_key="session-only"))
        captured = {}

        def fake_stream_turn(work, *_args, **kwargs):
            captured["messages"] = work
            captured["tools"] = kwargs.get("tools")
            if False:
                yield ""
            return {
                "role": "assistant",
                "content": "转换计划",
                "finish_reason": "stop",
            }

        with patch.object(
            registry,
            "_inspect_vi",
            return_value={
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": True,
                "degraded": False,
                "subvi_info": "connector",
                "pseudo_code": "x = 1",
                "errors": [],
            },
        ), patch.object(
            registry,
            "_convert_vi",
            side_effect=AssertionError("Plan mode must not convert"),
        ), patch.object(
            client,
            "_stream_turn",
            side_effect=fake_stream_turn,
        ):
            list(
                client.agent_stream(
                    [
                        {
                            "role": "user",
                            "content": "把 `{}` 转换为 Python".format(vi_path),
                        }
                    ],
                    threading.Event(),
                    registry,
                )
            )

        assert captured["tools"] == []
        assert any(
            "Plan 模式" in str(message.get("content", ""))
            for message in captured["messages"]
            if message.get("role") == "system"
        )


def test_desktop_settings_persist_only_dpapi_encrypted_api_key():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(
            api_key="top-secret",
            model="glm-test",
            agent_mode="plan",
            reasoning_effort="high",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            path = settings.save_local()
            loaded = ModelSettings.load()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "api_key" not in data
        assert "top-secret" not in path.read_text(encoding="utf-8")
        assert data["api_key_encrypted"]
        assert data["model"] == "glm-test"
        assert data["agent_mode"] == "plan"
        assert data["reasoning_effort"] == "high"
        assert loaded.api_key == "top-secret"
        assert loaded.agent_mode == "plan"
        assert loaded.reasoning_effort == "high"


class _FakeResponse:
    headers = {"Content-Type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        yield b'data: {"choices":[{"delta":{"content":"GLM"}}]}\n'
        yield b'data: {"choices":[{"delta":{"content":" ready"}}]}\n'
        yield b"data: [DONE]\n"


def test_compatible_client_streams_provider_text():
    settings = ModelSettings(
        base_url="https://provider.example/v1",
        model="glm-test",
        api_key="session-only",
    )
    client = CompatibleChatClient(settings)
    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=_FakeResponse(),
    ):
        chunks = list(
            client.stream(
                [{"role": "user", "content": "ping"}],
                threading.Event(),
            )
        )
    assert "".join(chunks) == "GLM ready"


def test_chat_payload_maps_effort_and_thinking_by_provider():
    gpt = CompatibleChatClient(
        ModelSettings(
            provider="GPT",
            base_url="https://api.openai.com/v1",
            model="gpt-5.6-sol",
            reasoning_effort="xhigh",
            thinking_enabled=True,
        )
    )
    gpt_payload = gpt._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=True,
    )
    assert gpt_payload["reasoning_effort"] == "high"

    glm = CompatibleChatClient(
        ModelSettings(
            provider="GLM",
            model="glm-5",
            reasoning_effort="high",
            thinking_enabled=False,
        )
    )
    glm_payload = glm._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=True,
    )
    assert glm_payload["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in glm_payload

    # GLM + thinking 开 + HIGH effort：budget_tokens 必须穿过 _chat_payload
    # （不能被 enabled/disabled 覆盖抹掉 budget_tokens）。
    glm_enabled = CompatibleChatClient(
        ModelSettings(
            provider="GLM",
            model="glm-5",
            reasoning_effort="high",
            thinking_enabled=True,
        )
    )
    glm_enabled_payload = glm_enabled._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=True,
    )
    assert glm_enabled_payload["thinking"] == {
        "type": "enabled",
        "budget_tokens": 8192,
    }

    # 用户在设置里把模型名改为 glm-5.3：wire id 必须原样发出，不得被
    # 已知模型表改写回 glm-5，否则模型名修改不生效。
    glm_53 = CompatibleChatClient(
        ModelSettings(
            provider="GLM",
            model="glm-5.3",
            reasoning_effort="high",
            thinking_enabled=True,
        )
    )
    glm_53_payload = glm_53._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=True,
    )
    assert glm_53_payload["model"] == "glm-5.3"
    assert glm_53_payload["thinking"] == {
        "type": "enabled",
        "budget_tokens": 8192,
    }
    assert apply_known_model(
        ModelSettings(provider="GLM", model="glm-5.2", api_key="keep"),
        "glm-5.3",
    ).model == "glm-5.3"

    deepseek = CompatibleChatClient(
        ModelSettings(
            provider="DeepSeek",
            base_url="https://api.deepseek.com",
            model="deepseek-reasoner",
            reasoning_effort="high",
            thinking_enabled=True,
            temperature=0.2,
        )
    )
    deepseek_payload = deepseek._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=True,
    )
    assert deepseek_payload["temperature"] == 0.7


def test_compatible_client_cancel_closes_active_stream_response():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class Response:
        closed = False

        def close(self):
            self.closed = True

    response = Response()
    client._active_response = response
    client.cancel()

    assert response.closed is True


def test_model_stop_does_not_wait_for_urlopen_before_sse_response():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    stop_event = threading.Event()
    release = threading.Event()

    class Response:
        def close(self):
            pass

    def slow_open(*_args, **_kwargs):
        release.wait(2)
        return Response()

    timer = threading.Timer(0.1, stop_event.set)
    timer.start()
    started = time.monotonic()
    try:
        with patch(
            "lv_trans.desktop_client.urllib.request.urlopen",
            side_effect=slow_open,
        ), pytest.raises(RuntimeError, match="模型请求已停止"):
            client._open_response(
                client._request(
                    {"model": "demo", "messages": []},
                    "text/event-stream",
                ),
                stop_event,
            )
    finally:
        release.set()
        timer.cancel()

    assert time.monotonic() - started < 1


class _LinesResponse:
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        return iter(self.lines)


def _drain_generator(generator):
    chunks = []
    while True:
        try:
            chunks.append(next(generator))
        except StopIteration as exc:
            return chunks, exc.value


def test_stream_turn_assembles_reasoning_and_incremental_tool_arguments():
    first_chunk = {
        "choices": [
            {
                "delta": {
                    "reasoning_content": "think-",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "convert_vi",
                                "arguments": '{"vi_',
                            },
                        }
                    ],
                }
            }
        ]
    }
    second_chunk = {
        "choices": [
            {
                "delta": {
                    "reasoning_content": "more",
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {
                                "arguments": 'path":"D:\\\\demo.vi"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    response = _LinesResponse(
        [
            ("data: " + json.dumps(first_chunk) + "\n").encode("utf-8"),
            ("data: " + json.dumps(second_chunk) + "\n").encode("utf-8"),
            b"data: [DONE]\n",
        ]
    )
    settings = ModelSettings(
        api_key="session-only",
        model="glm-5.2",
        max_output_tokens=1234,
    )
    client = CompatibleChatClient(settings)
    reasoning = []
    captured_payload = {}

    def urlopen(request, timeout=None):
        captured_payload.update(json.loads(request.data.decode("utf-8")))
        return response

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        side_effect=urlopen,
    ):
        chunks, assistant = _drain_generator(
            client._stream_turn(
                [{"role": "user", "content": "convert"}],
                threading.Event(),
                tools=_FakeToolRegistry().schemas(),
                on_reasoning=reasoning.append,
            )
        )

    assert chunks == []
    assert "".join(reasoning) == "think-more"
    calls = tool_calls_from_message(assistant)
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi"}
    assert assistant["reasoning_content"] == "think-more"
    assert captured_payload["stream"] is True
    assert captured_payload["tool_stream"] is True
    assert captured_payload["thinking"] == {"type": "enabled"}
    assert captured_payload["max_tokens"] == 1234


def test_compact_messages_bounds_old_history_and_large_tool_content():
    messages = [
        {"role": "system", "content": "rules"},
        *[
            {"role": "user", "content": "old-{}-".format(index) + "x" * 5000}
            for index in range(8)
        ],
        {"role": "tool", "content": "result-" + "y" * 20000},
        {"role": "user", "content": "latest request"},
    ]
    compacted = compact_messages(messages, 8000)
    serialized = json.dumps(compacted, ensure_ascii=False)
    assert len(serialized) < 10000
    assert "rules" in serialized
    assert "latest request" in serialized
    assert "对话记忆摘要" in serialized


def test_compact_messages_memory_keeps_old_constraints_and_local_paths():
    messages = [
        {"role": "system", "content": "rules"},
        {
            "role": "user",
            "content": (
                "必须保留 LabVIEW 错误线语义，目标 VI 是 "
                r"D:\Project\Critical Transform.vi"
                "\n```python\n"
                + "x = 1\n" * 5000
                + "```"
            ),
        },
        {"role": "assistant", "content": "已完成第一阶段。" + "a" * 12000},
        {"role": "user", "content": "继续下一步，只输出结论。"},
    ]

    compacted = compact_messages(messages, 6000)
    serialized = json.dumps(compacted, ensure_ascii=False)

    assert len(serialized) < 6500
    assert "错误线语义" in serialized
    assert r"D:\\Project\\Critical Transform.vi" in serialized
    assert "继续下一步" in serialized
    assert "x = 1\n" * 100 not in serialized


def test_compact_messages_returns_fitting_conversation_verbatim():
    # 预算内的对话必须原样放行：批处理分析轮的单条 user 提示词内联 ~29k
    # 伪代码（真实案例两个 DCDC 映射 VI），整轮仍在 48000 预算内。旧实现
    # 未查总预算就按 budget//2 逐条砍半，尾部伪代码被删并插入省略标记，
    # 模型只能拒答“伪代码已被移出上下文”。
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；\n" * 4800 + "TAIL_MARKER 框图结束"
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "system", "content": "宿主工具指令"},
        {
            "role": "user",
            "content": "任务元数据：略\n当前 VI 完整伪代码：\n" + pseudo,
        },
    ]

    compacted = compact_messages(messages, 48000)

    user = next(m for m in compacted if m.get("role") == "user")
    content = str(user["content"])
    assert len(content) == len(str(messages[2]["content"]))
    assert "HEAD_MARKER" in content
    assert "TAIL_MARKER" in content
    assert "中间内容已按上下文预算省略" not in content


def test_stream_turn_stops_and_marks_overlong_output():
    long_chunk = {
        "choices": [
            {
                "delta": {"content": "x" * 800},
                "finish_reason": None,
            }
        ]
    }
    response = _LinesResponse(
        [
            ("data: " + json.dumps(long_chunk) + "\n").encode("utf-8"),
            b"data: [DONE]\n",
        ]
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=response,
    ):
        chunks, assistant = _drain_generator(
            client._stream_turn(
                [{"role": "user", "content": "long"}],
                threading.Event(),
                output_char_limit=500,
            )
        )

    text = "".join(chunks)
    assert text.startswith("x" * 500)
    assert "输出已达到桌面端长度上限" in text
    assert assistant["truncated"] is True


class _FakeToolRegistry:
    def __init__(self):
        self.executed = []
        self.authorized = False

    def authorize_from_messages(self, _messages):
        self.authorized = True

    def schemas(self):
        return [{"type": "function", "function": {"name": "convert_vi"}}]

    def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return {"tool": name, "ok": True, "source_file": "generated.py"}


def _fake_stream_turn(responses, captured=None):
    iterator = iter(responses)

    def stream_turn(messages, _stop_event, **_kwargs):
        if captured is not None:
            captured.extend(messages)
        assistant = next(iterator)

        def generate():
            content = str(assistant.get("content", ""))
            if content:
                yield content
            return assistant

        return generate()

    return stream_turn


def test_agent_stream_executes_native_tool_call_and_returns_final_text():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "需要调用转换工具",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "convert_vi",
                        "arguments": '{"vi_path":"D:\\\\demo.vi"}',
                    },
                }
            ],
        },
        {"role": "assistant", "content": "转换完成"},
    ]
    events = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": "继续"}],
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append((phase, name, value)),
            )
        )

    assert "".join(chunks) == "转换完成"
    assert registry.authorized
    assert registry.executed == [("convert_vi", {"vi_path": r"D:\demo.vi"})]
    assert [item[:2] for item in events] == [
        ("start", "convert_vi"),
        ("done", "convert_vi"),
    ]


def test_agent_stream_continues_once_after_provider_length_finish():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "第一部分",
            "finish_reason": "length",
        },
        {
            "role": "assistant",
            "content": "补充结论",
            "finish_reason": "stop",
        },
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "给出结论"}],
                threading.Event(),
                registry,
            )
        )

    assert "第一部分" in text
    assert "补充结论" in text
    assert "达到输出长度限制" not in text


def test_agent_stream_reports_auto_closed_labview_dialog_only_at_end():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class DialogRegistry(_FakeToolRegistry):
        @staticmethod
        def dialog_checkpoint():
            return 2

        @staticmethod
        def dialog_notices_since(index):
            assert index == 2
            return ["class=#32770 title=Authentication"]

    registry = DialogRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "任务结果"}],
        ),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "继续"}],
                threading.Event(),
                registry,
            )
        )

    assert text.index("任务结果") < text.index("已自动关闭")
    assert "Authentication" in text


def test_agent_stream_auto_inspects_explicit_vi_path_before_model_turn():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "已读取真实 VI"}],
            captured,
        ),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": r"解析 `D:\LabVIEW Examples\Demo.vi`"}],
                threading.Event(),
                registry,
            )
        )

    assert "".join(chunks) == "已读取真实 VI"
    assert registry.executed == [
        ("inspect_vi", {"vi_path": r"D:\LabVIEW Examples\Demo.vi"})
    ]
    user_message = next(item for item in captured if item.get("role") == "user")
    assert "工具结果" in str(user_message["content"])
    assert '"tool": "inspect_vi"' in str(user_message["content"])


def test_agent_stream_uses_intent_filtered_tool_schemas():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class IntentRegistry(_FakeToolRegistry):
        def available_schemas(self):
            return [
                {
                    "type": "function",
                    "function": {"name": "inspect_vi"},
                }
            ]

    registry = IntentRegistry()
    captured_tools = []

    def stream_turn(_messages, _stop_event, **kwargs):
        captured_tools.extend(kwargs["tools"])

        def generate():
            yield "只解析"
            return {"role": "assistant", "content": "只解析"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "解析这个 VI"}],
                threading.Event(),
                registry,
            )
        )

    assert text == "只解析"
    assert [
        item["function"]["name"] for item in captured_tools
    ] == ["inspect_vi"]


def test_agent_stream_directly_converts_single_vi_without_duplicate_inspection():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=RuntimeError("模型服务返回 HTTP 400：tools unsupported"),
    ), patch.object(client, "stream", return_value=iter(["兼容回答"])):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": r"把 `D:\LabVIEW Examples\Demo.vi` 转换为 C",
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert "".join(chunks) == "兼容回答"
    assert registry.executed == [
        (
            "convert_vi",
            {"vi_path": r"D:\LabVIEW Examples\Demo.vi", "target": "c"},
        ),
    ]


def test_agent_stream_reuses_persisted_inspection_for_basename_followup():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    vi_path = r"D:\LabVIEW Examples\Demo.vi"
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "tool": "inspect_vi",
            "vi_path": vi_path,
            "ok": True,
            "degraded": False,
            "pseudo_code": "result = input_value + 1",
        },
    )
    captured_tools = []
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)
        captured_tools.extend(kwargs["tools"])

        def generate():
            yield "复用已有解析"
            return {"role": "assistant", "content": "复用已有解析"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(vi_path)},
                    memory,
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "继续解释 Demo.vi"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "复用已有解析"
    assert registry.executed == []
    assert captured_tools == []
    assert any(
        "本地工具记忆" in str(message.get("content", ""))
        for message in captured_messages
    )
    latest = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    assert "无需再次调用 inspect_vi" in str(latest["content"])


def test_persisted_tool_memory_upserts_same_vi_and_stays_bounded():
    messages = []
    first = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": r"D:\Project\Demo.vi",
            "ok": True,
            "pseudo_code": "a" * 30000,
        },
        max_chars=2400,
    )
    second = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": r"D:\Project\Demo.vi",
            "ok": True,
            "degraded": True,
            "pseudo_code": "updated",
        },
        max_chars=2400,
    )

    upsert_persisted_tool_memory(messages, first)
    upsert_persisted_tool_memory(messages, second)

    assert len(messages) == 1
    assert messages[0]["degraded"] is True
    assert len(str(messages[0]["content"])) <= 2400


def test_agent_stream_keeps_recursive_logic_tree_in_current_tool_memory():
    main = r"D:\Project\Main.vi"
    child = r"D:\Project\Child.vi"

    class LogicTreeRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "vi_path": arguments["vi_path"],
                "ok": True,
                "pseudo_code": "main logic",
                "logic_tree": {
                    "logic_tree_file": r"D:\\out\\Main.vi_logic_tree.json",
                    "logic_tree_paths": [child],
                    "logic_tree_summary": "Main.vi\n  Child.vi: child role",
                },
            }

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = LogicTreeRegistry()
    captured = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "已按逻辑树说明。"}],
            captured,
        ),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "分析 `{}`".format(main)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "已按逻辑树说明。"
    assert registry.executed == [("inspect_vi", {"vi_path": main})]
    tree_memory = next(
        message
        for message in captured
        if message.get("kind") == "tool_memory"
        and message.get("logic_tree_file")
    )
    assert tree_memory["logic_tree_paths"] == [child]
    assert "确定性子 Agent" in str(tree_memory["content"])
    assert "Child.vi: child role" in str(tree_memory["content"])


def test_agent_stream_auto_inspects_selected_vi_folder():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "批量读取完成"}],
            captured,
        ),
    ):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": (
                            r"本地 VI 文件夹：`D:\StarSim\Trans`"
                            "\n递归发现 3 个 VI。"
                        ),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert "批量读取完成" in "".join(chunks)
    assert registry.executed == [
        (
            "inspect_vi_folder",
            {"folder_path": r"D:\StarSim\Trans", "recursive": True},
        )
    ]
    batch_message = next(item for item in captured if item.get("role") == "user")
    assert "独立轮询" in str(batch_message["content"])
    assert "inspect_vi_folder" in str(batch_message["content"])
    assert "generated.py" in str(batch_message["content"])


def test_folder_analysis_polls_one_vi_per_independent_model_request():
    client = CompatibleChatClient(
        ModelSettings(
            api_key="session-only",
            max_input_chars=12000,
        )
    )

    class BatchRegistry(_FakeToolRegistry):
        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "ok": True,
                "total_files": 12,
                "results": [
                    {
                        "vi_path": r"D:\Folder\{}.vi".format(index),
                        "ok": True,
                        "pseudo_preview": "pseudo {}".format(index),
                    }
                    for index in range(12)
                ],
            }

    registry = BatchRegistry()
    captured = []
    assistants = [
        {"role": "assistant", "content": "vi {}".format(index)}
        for index in range(12)
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants, captured),
    ):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": r"本地 VI 文件夹：`D:\Folder`",
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    text = "".join(chunks)
    assert text.count("### VI ") == 12
    assert "vi 0" in text and "vi 11" in text
    vi_prompts = [
        str(item["content"])
        for item in captured
        if item.get("role") == "user" and "独立轮询" in str(item.get("content"))
    ]
    assert len(vi_prompts) == 12
    assert all("只处理当前一个 VI" in prompt for prompt in vi_prompts)
    assert all(prompt.count('"vi_path"') == 1 for prompt in vi_prompts)


def _make_http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="http://provider.example/v1/chat/completions",
        code=code,
        msg="HTTP {}".format(code),
        hdrs=None,
        fp=BytesIO(body),
    )


def test_provider_error_404_without_v1_suggests_version_prefix():
    client = CompatibleChatClient(
        ModelSettings(
            base_url="http://192.168.20.3:7000",
            model="glm-test",
            api_key="session-only",
        )
    )
    exc = _make_http_error(404, b'{"detail":"Not Found"}')
    err = client._provider_error(exc)
    assert "HTTP 404" in str(err)
    assert "/v1" in str(err)


def test_provider_error_404_with_v1_does_not_repeat_hint():
    client = CompatibleChatClient(
        ModelSettings(
            base_url="http://192.168.20.3:7000/v1",
            model="glm-test",
            api_key="session-only",
        )
    )
    exc = _make_http_error(404, b'{"detail":"Not Found"}')
    err = client._provider_error(exc)
    assert "HTTP 404" in str(err)
    assert "通常要求地址含 /v1" not in str(err)


def test_provider_error_non_404_is_plain():
    client = CompatibleChatClient(
        ModelSettings(
            base_url="http://192.168.20.3:7000",
            model="glm-test",
            api_key="session-only",
        )
    )
    exc = _make_http_error(500, b'{"detail":"server error"}')
    err = client._provider_error(exc)
    assert "HTTP 500" in str(err)
    assert "/v1" not in str(err)


class _InterruptedSseResponse:
    """先吐一行有效内容，随后在迭代中抛 ConnectionResetError（模拟流中途 10054）。"""

    headers = {"Content-Type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        partial = "已生成的部分".encode("utf-8")
        yield b'data: {"choices":[{"delta":{"content":"' + partial + b'"}}]}\n'
        raise ConnectionResetError("ConnectionResetError(10054)")


def test_stream_retries_connection_reset_before_any_content():
    """连接建立阶段遭遇 WinError 10054 应按 max_retries 自动重试并成功。"""

    settings = ModelSettings(
        base_url="https://provider.example/v1",
        model="glm-test",
        api_key="session-only",
        max_retries=2,
    )
    client = CompatibleChatClient(settings)
    stop_event = threading.Event()
    attempts = {"count": 0}

    def urlopen(request, timeout=None):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise ConnectionResetError("ConnectionResetError(10054)")
        return _FakeResponse()

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        side_effect=urlopen,
    ), patch("lv_trans.desktop_client.time.sleep"):
        chunks = list(
            client.stream(
                [{"role": "user", "content": "ping"}],
                stop_event,
            )
        )

    assert attempts["count"] == 3
    assert "".join(chunks) == "GLM ready"


def test_stream_midway_reset_keeps_partial_content():
    """流中途断开且已收到内容时，应保留已有输出并降级提示，而非整轮失败。"""

    settings = ModelSettings(
        base_url="https://provider.example/v1",
        model="glm-test",
        api_key="session-only",
        max_retries=2,
    )
    client = CompatibleChatClient(settings)
    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=_InterruptedSseResponse(),
    ), patch("lv_trans.desktop_client.time.sleep"):
        chunks = list(
            client.stream(
                [{"role": "user", "content": "ping"}],
                threading.Event(),
            )
        )

    text = "".join(chunks)
    assert "已生成的部分" in text
    assert "连接被转发服务中断" in text


def test_stream_midway_reset_without_content_reports_error():
    """连接建立重试耗尽、且尚未收到任何内容时，应抛出明确的错误信息。"""

    settings = ModelSettings(
        base_url="https://provider.example/v1",
        model="glm-test",
        api_key="session-only",
        max_retries=1,
    )
    client = CompatibleChatClient(settings)

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        side_effect=ConnectionResetError("ConnectionResetError(10054)"),
    ), patch("lv_trans.desktop_client.time.sleep"):
        with pytest.raises(RuntimeError, match="10054"):
            list(
                client.stream(
                    [{"role": "user", "content": "ping"}],
                    threading.Event(),
                )
            )


def test_agent_stream_converts_selected_folder_before_batched_model_analysis():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "批量转换回答"}],
        ),
    ):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": (
                            "转换为 Python\n"
                            r"本地 VI 文件夹：`D:\StarSim\Trans`"
                        ),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert "批量转换回答" in "".join(chunks)
    assert registry.executed == [
        (
            "convert_vi_folder",
            {
                "folder_path": r"D:\StarSim\Trans",
                "target": "python",
                "recursive": True,
            },
        ),
    ]
