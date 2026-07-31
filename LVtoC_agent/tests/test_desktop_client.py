import json
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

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
    requests_complete_vi_analysis,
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


def test_glm_coding_plan_endpoint_is_preserved():
    from lv_trans.desktop_client import canonical_provider_base_url

    coding = "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"
    assert canonical_provider_base_url("GLM", coding) == (
        "https://open.bigmodel.cn/api/coding/paas/v4"
    )
    assert canonical_provider_base_url(
        "GLM",
        "https://open.bigmodel.cn/api/paas/v4",
    ) == "https://open.bigmodel.cn/api/paas/v4"
    assert canonical_provider_base_url(
        "GLM",
        "https://user-controlled.invalid/v1",
    ) == "https://open.bigmodel.cn/api/paas/v4"


def test_internal_forwarding_endpoint_is_preserved():
    from lv_trans.desktop_client import canonical_provider_base_url

    internal = "http://192.168.20.3:7000/chat/completions"
    assert canonical_provider_base_url("GLM", internal) == "http://192.168.20.3:7000"
    assert canonical_provider_base_url("GPT", "http://localhost:7000/") == (
        "http://localhost:7000"
    )
    assert canonical_provider_base_url(
        "GLM", "https://user-controlled.invalid/v1"
    ) == "https://open.bigmodel.cn/api/paas/v4"


def test_nested_anthropic_env_config_selects_messages_protocol():
    from lv_trans.ai.client import AiConfig

    with TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
        path = Path(folder) / "ai_config.json"
        path.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_AUTH_TOKEN": "gateway-token",
                        "ANTHROPIC_BASE_URL": "http://192.168.20.3:7000",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.2",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.2",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.2",
                        "ANTHROPIC_MODEL": "glm-5.2",
                        "ANTHROPIC_REASONING_MODEL": "glm-5.2",
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded = AiConfig.load(path)

    assert loaded.enabled is True
    assert loaded.provider_hint == "glm"
    assert loaded.api_protocol == "anthropic"
    assert loaded.base_url == "http://192.168.20.3:7000"
    assert loaded.model == "glm-5.2"
    assert loaded.api_key == "gateway-token"
    assert normalize_anthropic_endpoint(loaded.base_url) == (
        "http://192.168.20.3:7000/v1/messages"
    )

def test_model_settings_load_keeps_internal_forwarder_from_ai_config():
    from lv_trans.ai.client import AiConfig
    from lv_trans.desktop_client import ModelSettings

    with TemporaryDirectory() as folder:
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ), patch(
            "lv_trans.desktop_client.AiConfig.load",
            return_value=AiConfig(
                enabled=True,
                base_url="http://192.168.20.3:7000",
                api_key="internal-key",
                model="glm-5.2",
                provider_hint="glm",
            ),
        ):
            loaded = ModelSettings.load()

    assert loaded.provider == "GLM"
    assert loaded.base_url == "http://192.168.20.3:7000"
    assert normalize_chat_endpoint(loaded.base_url) == (
        "http://192.168.20.3:7000/chat/completions"
    )
    assert loaded.api_key == "internal-key"

def test_model_settings_load_keeps_coding_endpoint_from_ai_config():
    from lv_trans.ai.client import AiConfig
    from lv_trans.desktop_client import ModelSettings

    with TemporaryDirectory() as folder:
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ), patch(
            "lv_trans.desktop_client.AiConfig.load",
            return_value=AiConfig(
                enabled=True,
                base_url="https://open.bigmodel.cn/api/coding/paas/v4/chat/completions",
                api_key="coding-key",
                model="glm-5.2",
                provider_hint="glm",
            ),
        ):
            loaded = ModelSettings.load()

    assert loaded.base_url == "https://open.bigmodel.cn/api/coding/paas/v4"
    assert loaded.api_key == "coding-key"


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


def test_anthropic_complete_payload_preserves_text_and_tool_use():
    payload = {
        "content": [
            {"type": "text", "text": "先读取。"},
            {
                "type": "tool_use",
                "id": "toolu-1",
                "name": "inspect_vi",
                "input": {"vi_path": r"D:\demo.vi"},
            },
        ],
        "stop_reason": "tool_use",
    }

    message = assistant_message_from_payload(payload)
    calls = tool_calls_from_message(message)

    assert message["content"] == "先读取。"
    assert message["finish_reason"] == "tool_calls"
    assert calls[0].id == "toolu-1"
    assert calls[0].name == "inspect_vi"
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi"}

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


def test_desktop_settings_persist_only_dpapi_encrypted_api_key():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(api_key="top-secret", model="glm-test")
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
        assert loaded.api_key == "top-secret"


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


def test_anthropic_gateway_stream_uses_messages_endpoint_and_headers():
    response = _LinesResponse(
        [
            ("data: " + json.dumps({"type": "message_start", "message": {}}) + "\n").encode(),
            (
                "data: "
                + json.dumps(
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    }
                )
                + "\n"
            ).encode(),
            (
                "data: "
                + json.dumps(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "GLM ready"},
                    }
                )
                + "\n"
            ).encode(),
            (
                "data: "
                + json.dumps(
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
                )
                + "\n"
            ).encode(),
            b'data: {"type":"message_stop"}\n',
        ]
    )
    settings = ModelSettings(
        base_url="http://192.168.20.3:7000",
        model="glm-5.2",
        api_key="gateway-token",
        api_protocol="anthropic",
    )
    client = CompatibleChatClient(settings)
    captured = {}

    def urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return response

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        side_effect=urlopen,
    ):
        chunks = list(
            client.stream(
                [{"role": "user", "content": "ping"}],
                threading.Event(),
            )
        )

    assert "".join(chunks) == "GLM ready"
    assert captured["url"] == "http://192.168.20.3:7000/v1/messages"
    assert captured["headers"]["authorization"] == "Bearer gateway-token"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["payload"]["model"] == "glm-5.2"
    assert captured["payload"]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "ping"}]}
    ]
    assert "system" in captured["payload"]
    assert "thinking" not in captured["payload"]


def test_anthropic_payload_converts_parallel_tool_results():
    client = CompatibleChatClient(
        ModelSettings(api_key="gateway-token", api_protocol="anthropic")
    )
    assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "toolu-1",
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "arguments": '{"vi_path":"D:\\\\a.vi"}',
                },
            },
            {
                "id": "toolu-2",
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "arguments": '{"vi_path":"D:\\\\b.vi"}',
                },
            },
        ],
    }
    payload = client._chat_payload(
        [
            assistant,
            {"role": "tool", "tool_call_id": "toolu-1", "content": "A"},
            {"role": "tool", "tool_call_id": "toolu-2", "content": "B"},
        ],
        stream=True,
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "description": "Inspect a VI",
                    "parameters": {
                        "type": "object",
                        "properties": {"vi_path": {"type": "string"}},
                    },
                },
            }
        ],
    )

    assert payload["tool_choice"] == {"type": "auto"}
    assert payload["tools"][0]["input_schema"]["properties"]["vi_path"] == {
        "type": "string"
    }
    assert [block["type"] for block in payload["messages"][0]["content"]] == [
        "tool_use",
        "tool_use",
    ]
    assert [block["type"] for block in payload["messages"][1]["content"]] == [
        "tool_result",
        "tool_result",
    ]


def test_anthropic_stream_assembles_incremental_tool_input():
    events = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu-1",
                "name": "inspect_vi",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"vi_path":"D:\\\\demo.vi"}',
            },
        },
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]
    response = _LinesResponse(
        [("data: " + json.dumps(event) + "\n").encode() for event in events]
    )
    client = CompatibleChatClient(
        ModelSettings(api_key="gateway-token", api_protocol="anthropic")
    )

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=response,
    ):
        chunks, assistant = _drain_generator(
            client._stream_turn(
                [{"role": "user", "content": "inspect"}],
                threading.Event(),
            )
        )

    calls = tool_calls_from_message(assistant)
    assert chunks == []
    assert assistant["finish_reason"] == "tool_calls"
    assert calls[0].id == "toolu-1"
    assert calls[0].name == "inspect_vi"
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi"}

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

    def stream_turn(messages, _stop_event, **kwargs):
        if captured is not None:
            captured.extend(messages)
        assistant = next(iterator)

        def generate():
            content = str(assistant.get("content", ""))
            if content and kwargs.get("emit_content", True):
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


def test_agent_stream_silently_executes_plaintext_section_calls():
    class PagingRegistry(_FakeToolRegistry):
        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            if name == "inspect_vi":
                return {
                    "tool": name,
                    "ok": True,
                    "vi_path": arguments["vi_path"],
                    "pseudo_code": "x" * 52000,
                }
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "section_text": "真实逻辑片段",
            }

    vi_path = r"C:\Project\Long Logic.vi"
    internal = (
        "我需要读取关键区间。\n\n"
        "read_vi_section\n"
        "vi_path: {}\n"
        "offset: 41017\n"
        "length: 4000\n\n"
        "read_vi_section\n"
        "vi_path: {}\n"
        "offset: 45017\n"
        "length: 3600"
    ).format(vi_path, vi_path)
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = PagingRegistry()
    assistants = [
        {"role": "assistant", "content": internal},
        {"role": "assistant", "content": "这是完整解析结论"},
    ]

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "完整解析 `{}`".format(vi_path)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "这是完整解析结论"
    assert "read_vi_section" not in text
    assert "offset" not in text
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 41017, "max_chars": 4000},
        ),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 45017, "max_chars": 3600},
        ),
    ]


def test_agent_stream_forces_summary_after_tool_round_budget():
    class BudgetRegistry(_FakeToolRegistry):
        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "section_text": "缓存中的逻辑片段" if name == "read_vi_section" else "",
            }

    vi_path = r"C:\Project\Recursive Main.vi"
    assistants = []
    for index in range(6):
        assistants.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "page-{}".format(index),
                        "type": "function",
                        "function": {
                            "name": "read_vi_section",
                            "arguments": json.dumps(
                                {
                                    "vi_path": vi_path,
                                    "offset": 41017,
                                    "max_chars": 4000,
                                }
                            ),
                        },
                    }
                ],
            }
        )
    assistants.append({"role": "assistant", "content": "预算后完整总结"})
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = BudgetRegistry()

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": "解析 `{}` 及子 VI".format(vi_path),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "预算后完整总结"
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 41017, "max_chars": 4000},
        ),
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


def test_tool_memory_keeps_subvi_relations_for_followup_approval():
    child = r"C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi"
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": r"C:\Project\Mapping_Trans_SFP_Analog_Trans.vi",
            "ok": True,
            "subvi_paths": [child],
            "pseudo_code": "x" * 30000,
        },
        max_chars=2400,
    )

    assert memory["subvi_paths"] == [child]
    assert child in str(memory["content"])
    assert "直接子 VI" in str(memory["content"])
    assert remembered_subvi_paths([memory]) == [child]
    assert approval_candidate_vi_paths(
        "这个 VI 中的 ZynqIP_Trans_save_I32_array.vi 是做什么的？",
        [memory],
    ) == [child]


def test_collective_subvi_authorization_resolves_latest_proposed_set():
    first = r"D:\Project\First Child.vi"
    second = r"D:\Project\Second Child.vi"
    old = r"D:\Old\Unrelated Child.vi"
    messages = [
        {"kind": "tool_memory", "subvi_paths": [old]},
        {
            "kind": "tool_memory",
            "subvi_paths": [first, second],
        },
        {
            "role": "assistant",
            "content": "准备读取：\n- `{}`\n- `{}`".format(first, second),
        },
    ]

    assert approval_candidate_vi_paths(
        "已提供权限，可以继续解析这些子VI，获取完整代码逻辑",
        messages,
    ) == [first, second]
    assert approval_candidate_vi_paths("继续解释主 VI", messages) == []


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
    assert "inspect_vi_folder" in str(batch_message["content"])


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

def test_labview_instability_reason_only_matches_session_poisoning_signals():
    assert "Authentication" in labview_instability_reason(
        {"labview_dialog_notices": ["class=LVDChild title='Authentication'"]}
    )
    assert "COM_TIMEOUT" in labview_instability_reason(
        {"errors": ["get_subvi_info failed: COM_TIMEOUT: stage=run"]}
    )
    assert labview_instability_reason(
        {"errors": ["LabVIEW error 0x3EB: VI is not executable"]}
    ) == ""


def test_agent_stream_stops_new_com_calls_after_between_call_auth_dialog():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    main_path = r"C:\Project\Main.vi"
    child_path = r"C:\Program Files (x86)\Vendor\SHIL_AOCalibration.vi"

    class UnstableRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def __init__(self):
            super().__init__()
            self.authentication_seen = False

        @staticmethod
        def dialog_checkpoint():
            return 0

        def dialog_notices_since(self, index):
            assert index == 0
            return (
                ["class=LVDChild title='Authentication'"]
                if self.authentication_seen
                else []
            )

        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            self.authentication_seen = True
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "pseudo_code": "main result",
                "subvi_paths": [child_path],
            }

    registry = UnstableRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "inspect-child",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": json.dumps({"vi_path": child_path}),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "基于已读取内容完成安全总结"},
    ]
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants, captured),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "解析 `{}` 及子 VI".format(main_path)}],
                threading.Event(),
                registry,
            )
        )

    assert registry.executed == [("inspect_vi", {"vi_path": main_path})]
    assert "基于已读取内容完成安全总结" in text
    assert "Authentication" in text
    tool_messages = [item for item in captured if item.get("role") == "tool"]
    assert any("skipped_due_to_labview_instability" in str(item) for item in tool_messages)
    assert any("停止新的本地读取" in str(item) for item in tool_messages)

@pytest.mark.parametrize(
    "text",
    [
        "完整解析这个 VI 的代码逻辑",
        "解析 VI 及子 VI，梳理完整代码逻辑",
        "provide a complete analysis of the VI logic",
    ],
)
def test_complete_vi_analysis_intent_is_explicit(text):
    assert requests_complete_vi_analysis(text) is True


def test_incomplete_wording_does_not_accidentally_enable_full_mode():
    assert requests_complete_vi_analysis("伪代码过长会导致代码逻辑不全") is False


def test_complete_analysis_cannot_finish_while_coverage_has_a_gap():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    vi_path = r"C:\Project\Long.vi"

    class CoverageRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def __init__(self):
            super().__init__()
            self.inspected = False
            self.complete = False

        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            if name == "inspect_vi":
                self.inspected = True
                return {
                    "tool": name,
                    "ok": True,
                    "vi_path": vi_path,
                    "pseudo_code": "preview",
                    "pseudo_total_chars": 4000,
                    "subvi_paths": [],
                }
            self.complete = True
            return {
                "tool": name,
                "ok": True,
                "vi_path": vi_path,
                "offset": 2400,
                "next_offset": 4000,
                "section_text": "confirmed tail branch",
                "coverage": {"coverage_complete": True, "missing_ranges": []},
            }

        def pseudocode_coverage(self):
            if not self.inspected:
                return []
            return [
                {
                    "vi_path": vi_path,
                    "total_chars": 4000,
                    "covered_chars": 4000 if self.complete else 2400,
                    "coverage_percent": 100.0 if self.complete else 60.0,
                    "coverage_complete": self.complete,
                    "missing_ranges": []
                    if self.complete
                    else [{"offset": 2400, "max_chars": 1600}],
                }
            ]

    registry = CoverageRegistry()
    assistants = [
        {"role": "assistant", "content": "基于变量名推断出的完整逻辑"},
        {
            "role": "assistant",
            "content": "[覆盖笔记] 已确认尾部分支",
            "tool_calls": [
                {
                    "id": "read-gap",
                    "type": "function",
                    "function": {
                        "name": "read_vi_section",
                        "arguments": json.dumps(
                            {
                                "vi_path": vi_path,
                                "offset": 2400,
                                "max_chars": 1600,
                            }
                        ),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "没有覆盖笔记就尝试总结"},
        {"role": "assistant", "content": "[覆盖笔记] 尾部分支由原文确认"},
        {"role": "assistant", "content": "覆盖完成后的事实解析"},
    ]
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants, captured),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "完整解析 `{}`".format(vi_path)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "覆盖完成后的事实解析"
    assert "基于变量名推断" not in text
    assert "没有覆盖笔记就尝试总结" not in text
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 2400, "max_chars": 1600},
        ),
    ]
    assert any(
        "完整解析覆盖校验未通过" in str(message.get("content", ""))
        for message in captured
        if message.get("role") == "user"
    )
    assert any(
        "尚无覆盖笔记" in str(message.get("content", ""))
        for message in captured
        if message.get("role") == "user"
    )
