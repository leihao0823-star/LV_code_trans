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
    assert captured["payload"]["model"] == "glm-5"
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

def test_chat_payload_normalizes_deepseek_display_name_to_wire_id():
    # 当前 V4 模型名称直接映射官方 wire ID，不再回退旧别名。
    settings = ModelSettings(
        base_url="https://api.deepseek.com",
        provider="DeepSeek",
        model="deepseek-v4-flash",
        api_key="session-only",
    )
    client = CompatibleChatClient(settings)
    payload = client._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=False,
    )
    assert payload["model"] == "deepseek-v4-flash"

def test_chat_payload_omits_thinking_for_gpt_model():
    # thinking 是 GLM 专属参数；GPT 模型（即便 provider 字段滞后成 GLM）
    # 不应携带 thinking 键，否则 OpenAI 严格模式会以 unknown parameter 拒绝。
    settings = ModelSettings(
        base_url="http://192.168.20.3:7000/v1",
        provider="GLM",  # 故意滞后：模拟切模型时 UI 只改 model 没联动 provider
        model="gpt-5.6-sol",
        api_key="session-only",
        thinking_enabled=True,
    )
    client = CompatibleChatClient(settings)
    payload = client._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=False,
    )
    assert "thinking" not in payload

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
    client.transport.gateway.session.activate(response)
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
    # 批处理分析轮的形状：单条 user 提示词内联 ~29k 伪代码（真实案例两个
    # DCDC 映射 VI 各 29014/28951 字符），整轮序列化后仍在 48000 预算内。
    # 回归：旧实现不查总预算就按 budget//2 逐条砍半，尾部约 40% 伪代码被删
    # 并插入省略标记，模型只能如实拒答“伪代码已被移出上下文”。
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

    total = sum(
        len(json.dumps(message, ensure_ascii=False, default=str))
        for message in compacted
    )
    assert total <= 48000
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

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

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
