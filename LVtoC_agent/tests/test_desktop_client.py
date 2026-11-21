import json
import os
import threading
import time
import urllib.error
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pytest

from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop_tools import DesktopToolRegistry
from lv_trans.desktop_subvi_analysis import SubVIAnalysisJob, SubVIAnalysisOutcome
from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    ProviderRequestError,
    _native_tools_unsupported,
    _latest_inspected_vi_path,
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
    assert model_provider_preset("DeepSeek").default_model == "deepseek-flash"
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
    assert settings.model == "deepseek-v4-pro"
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
    assert deepseek_payload["temperature"] == 0.2
    assert deepseek_payload["thinking"] == {"type": "enabled"}
    assert deepseek_payload["reasoning_effort"] == "high"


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


@pytest.mark.parametrize("model", ["glm-5.2", "deepseek-chat", "deepseek-reasoner"])
def test_stream_turn_assembles_reasoning_and_incremental_tool_arguments(model):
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
        model=model,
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
    if model.startswith("glm"):
        assert captured_payload["tool_stream"] is True
        assert captured_payload["thinking"] == {"type": "enabled"}
    else:
        assert "tool_stream" not in captured_payload
        assert captured_payload["model"].startswith("deepseek-v4-")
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


def test_compact_messages_preserves_structured_critical_facts():
    memory = persisted_tool_memory(
        "subvi_agent_analysis",
        {
            "vi_path": r"D:\Project\Leaf.vi",
            "ok": True,
            "compact_summary": "构造角度映射",
            "critical_facts": [
                {
                    "kind": "branch",
                    "statement": "i=0、1 时 selector=-1，i=2 时使用原值",
                    "source": "显式 N=3",
                    "effect": "仅最后一次循环保留原 selector",
                    "evidence": "dataflow",
                }
            ],
            "fact_capture_complete": True,
        },
    )
    memory["content"] = str(memory["content"]) + "x" * 12000
    messages = [
        {"role": "system", "content": "rules"},
        memory,
        {"role": "user", "content": "old" + "y" * 12000},
        {"role": "assistant", "content": "old answer" + "z" * 12000},
        {"role": "user", "content": "继续输出结论"},
    ]

    compacted = compact_messages(messages, 5000)
    serialized = json.dumps(compacted, ensure_ascii=False)

    assert "i=0、1 时 selector=-1，i=2 时使用原值" in serialized
    assert "仅最后一次循环保留原 selector" in serialized
    assert "构造角度映射" in serialized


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
        return DesktopToolRegistry.schemas()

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


def test_agent_stream_refreshes_subvi_analysis_after_first_inspect():
    """主 VI 首次 inspect 生成递归材料后，同轮立即运行子 VI fan-out。"""

    class InspectRegistry(_FakeToolRegistry):
        permission_mode = "ask"

        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        @staticmethod
        def may_analyze_discovered_subvis():
            return True

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "ok": True,
                "vi_path": str(arguments.get("vi_path") or ""),
            }

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = InspectRegistry()
    calls = []
    phase_calls = []

    def run_phase(_registry, work, *_args, **_kwargs):
        phase_calls.append(len(work))
        if len(phase_calls) == 2:
            work.append(
                {
                    "role": "system",
                    "content": "子 VI 负责追加式数组编码",
                    "kind": "tool_memory",
                    "compact_summary": "子 VI 负责追加式数组编码",
                }
            )
            return "- Append Array（子 VI）：负责追加式数组编码"
        return ""

    assistants = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-inspect",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": '{"vi_path":"D:\\\\Main.vi"}',
                    },
                }
            ],
        },
        {"role": "assistant", "content": "主上下文初稿（不应展示）"},
        {"role": "assistant", "content": "已完成主 VI 与子 VI 逻辑解析"},
    ]
    with patch.object(
        client,
        "_run_subvi_analysis_phase",
        side_effect=run_phase,
    ), patch.object(
        client,
        "_stream_turn",
        side_effect=_call_log_stream_turn(assistants, calls),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": "完整解析 D:\\Main.vi 及所有子 VI"}],
                threading.Event(),
                registry,
            )
        )

    assert "已完成主 VI 与子 VI 逻辑解析" in "".join(chunks)
    assert len(phase_calls) == 2
    second_turn_text = "".join(
        str(item.get("content") or "") for item in calls[1]
    )
    assert "子 VI 负责追加式数组编码" in second_turn_text


def test_agent_stream_forces_final_synthesis_after_direct_draft():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    calls = []
    digest = (
        "- Leaf（子 VI）：生成三项映射\n"
        "  关键事实：\n"
        "  - [框图数据流] i=0、1 时 selector=-1，i=2 时使用原值；"
        "来源：N=3；作用：仅最后一次保留原 selector"
    )
    replies = [
        {"role": "assistant", "content": "主上下文初稿（不应展示）"},
        {"role": "assistant", "content": "最终综合保留三次 selector 变化"},
    ]

    with patch.object(
        client,
        "_run_subvi_analysis_phase",
        return_value=digest,
    ), patch.object(
        client,
        "_stream_turn",
        side_effect=_call_log_stream_turn(replies, calls),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": "完整解析这个 VI，包括所有子 VI"}],
                threading.Event(),
                registry,
            )
        )

    visible = "".join(chunks)
    assert "最终综合保留三次 selector 变化" in visible
    assert "主上下文初稿" not in visible
    assert len(calls) == 2
    final_request = "".join(str(item.get("content")) for item in calls[-1])
    assert final_request.count("[已完成的 VI 独立整理结果]") == 1
    assert "i=0、1 时 selector=-1" in final_request
    assert "配置声明只能表述为声明" in final_request


def test_explicit_main_only_analysis_does_not_fan_out_or_nudge_discovered_children():
    class Registry(_FakeToolRegistry):
        permission_mode = "auto"
        def may_analyze_discovered_subvis(self): return True
        def pending_subvi_paths(self): return [r"D:\Child.vi"]
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = Registry()
    turns = []
    with patch.object(client, "_run_subvi_analysis_phase") as phase, patch.object(
        client, "_stream_turn", side_effect=_call_log_stream_turn(
            [{"role": "assistant", "content": "已整理主 VI 的已读逻辑"}], turns)):
        chunks = list(client.agent_stream(
            [{"role": "user", "content": "只完整解析主 VI，不要递归"},
             {"role": "system", "kind": "tool_memory", "local_path": r"D:\Main.vi",
              "subvi_paths": [r"D:\Child.vi"], "content": "主 VI 已读"}],
            threading.Event(), registry))
    assert "已整理主 VI 的已读逻辑" in "".join(chunks)
    assert len(turns) == 1
    phase.assert_not_called()
    assert not any(call[1].get("vi_path") == r"D:\Child.vi" for call in registry.executed)


def test_dialog_during_recursion_shows_child_path_without_model_repeating_it():
    main, child = r"D:\Project\Main.vi", r"D:\Project\Child.vi"

    class Registry(_FakeToolRegistry):
        def execute(self, name, arguments):
            return {"tool": name, "vi_path": main, "ok": True, "degraded": True,
                    "pseudo_code": "result = 1", "diagnostics": [
                        {"code": "LV_BLOCKING_DIALOG", "vi_path": child, "session_valid": False},
                    ]}

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    with patch.object(client, "_stream_turn", side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "主 VI 结果已整理"}], [])):
        text = "".join(client.agent_stream(
            [{"role": "user", "content": "解析 `{}`".format(main)}], threading.Event(), Registry()))
    assert child in text and main not in text
    assert text.index(child) < text.index("主 VI 结果已整理")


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
                [{"role": "user", "content": r"将 D:\demo.vi 转换为 Python"}],
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append((phase, name, value)),
            )
        )

    assert "".join(chunks) == "转换完成"
    assert registry.authorized
    assert registry.executed == [("convert_vi", {"vi_path": r"D:\demo.vi", "target": "python"})]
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
    # Conversion already ran locally and the synthesis turn has no tools.
    # Even an error mentioning tools is not grounds to repeat it without tools.
    with patch.object(
        client, "_stream_turn", side_effect=ProviderRequestError(400, "tools unsupported"),
    ), patch.object(client, "stream") as fallback:
        with pytest.raises(ProviderRequestError):
            list(client.agent_stream(
                [{"role": "user", "content": r"把 `D:\LabVIEW Examples\Demo.vi` 转换为 C"}],
                threading.Event(), registry,
            ))
    fallback.assert_not_called()
    assert registry.executed == [
        (
            "convert_vi",
            {"vi_path": r"D:\LabVIEW Examples\Demo.vi", "target": "c"},
        ),
    ]


@pytest.mark.parametrize("detail", [
    "invalid model: deepseek-chat",
    "context length exceeded",
    "invalid tool schema: unsupported type",
    "invalid messages: tool_call_id is missing",
    "unknown parameter: temperature",
])
def test_agent_does_not_mask_unrelated_provider_errors(detail):
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(client, "_stream_turn", side_effect=ProviderRequestError(400, detail)), \
            patch.object(client, "stream") as fallback:
        with pytest.raises(ProviderRequestError, match=detail):
            list(client.agent_stream(
                [{"role": "user", "content": r"解析 `D:\LabVIEW Examples\Demo.vi`"}],
                threading.Event(), registry,
            ))
    fallback.assert_not_called()


def test_agent_explicit_tools_rejection_has_one_visible_fallback():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(client, "_stream_turn", side_effect=ProviderRequestError(400, "tools unsupported")), \
            patch.object(client, "stream", return_value=iter(["模型分析"])) as fallback:
        chunks = list(client.agent_stream(
            [{"role": "user", "content": r"解析 `D:\LabVIEW Examples\Demo.vi`"}],
            threading.Event(), registry,
        ))
    fallback.assert_called_once()
    assert "无工具模式重试" in "".join(chunks)
    assert "".join(chunks).endswith("模型分析")


def test_tools_fallback_requires_typed_explicit_capability_error():
    tools = [{"type": "function"}]
    assert _native_tools_unsupported(ProviderRequestError(422, '{"message":"tools not supported"}'), tools)
    assert not _native_tools_unsupported(ProviderRequestError(400, "tools unsupported"), [])
    assert not _native_tools_unsupported(RuntimeError("HTTP 400: tools unsupported"), tools)
    assert not _native_tools_unsupported(ProviderRequestError(401, "tools unsupported"), tools)


@pytest.mark.parametrize("provider, model, expected", [
    ("GLM", "glm-5.3", {"thinking": {"type": "enabled", "budget_tokens": 32768}}),
    ("DeepSeek", "deepseek-v4-flash", {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
    ("GPT", "gpt-5.6-sol", {"reasoning_effort": "high"}),
])
def test_max_effort_survives_local_settings_reload_and_runtime_mapping(tmp_path, provider, model, expected):
    settings = ModelSettings(provider=provider, model=model, reasoning_effort="max", thinking_enabled=True)
    settings.save_local(directory=tmp_path, secret_store=Mock())
    loaded = ModelSettings.load(directory=tmp_path, secret_store=Mock(get_api_key=Mock(return_value="")))
    assert loaded.reasoning_effort == "max"
    payload = CompatibleChatClient(loaded)._chat_payload([{"role": "user", "content": "hi"}], stream=True)
    for key, value in expected.items():
        assert payload[key] == value
    loaded.thinking_enabled = False
    disabled = CompatibleChatClient(loaded)._chat_payload([{"role": "user", "content": "hi"}], stream=True)
    assert "reasoning_effort" not in disabled


def test_deepseek_current_flash_id_reaches_runtime_request_unchanged():
    client = CompatibleChatClient(ModelSettings(
        provider="DeepSeek", model="deepseek-flash", thinking_enabled=True, reasoning_effort="high",
    ))
    payload = client._chat_payload([{"role": "user", "content": "hi"}], stream=True)
    assert payload["model"] == "deepseek-flash"
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["reasoning_effort"] == "high"


def test_deepseek_payload_uses_current_wire_model_and_thinking_switch():
    client = CompatibleChatClient(ModelSettings(
        provider="DeepSeek", model="deepseek-chat", thinking_enabled=False,
    ))
    payload = client._chat_payload([{"role": "user", "content": "hi"}], stream=True)
    assert payload["model"] == "deepseek-v4-flash"
    assert payload["thinking"] == {"type": "disabled"}
    client.settings.thinking_enabled = True
    client.settings.reasoning_effort = "xhigh"
    payload = client._chat_payload([{"role": "user", "content": "hi"}], stream=True)
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["reasoning_effort"] == "max"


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
    assert all(item['function']['name'] == 'read_vi_section' for item in captured_tools)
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
            [
                {"role": "assistant", "content": "已按逻辑树说明。"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "read-child", "type": "function",
                    "function": {"name": "inspect_vi", "arguments": json.dumps({"vi_path": child})},
                }]},
                {"role": "assistant", "content": "已读取子 VI 后说明。"},
            ],
            captured,
        ),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "system", "kind": "tool_memory", "tool_name": "inspect_vi",
                  "local_path": main, "ok": True, "subvi_paths": [child], "content": "主 VI 已读"},
                 {"role": "user", "content": "分析 `{}`".format(main)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "已读取子 VI 后说明。"
    assert any("还有未解析的子 VI" in str(message.get("content")) for message in captured)
    assert registry.executed == [("inspect_vi", {"vi_path": main}), ("inspect_vi", {"vi_path": child})]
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


# ---------------------------------------------------------------------------
# 子 VI 独立分析（fan-out/fan-in）阶段
# ---------------------------------------------------------------------------


class _SubviToolRegistry:
    """Fan-out 阶段最小注册表：权限模式 + 树伪代码缓存 + execute 记录。"""

    def __init__(self, output_root, permission_mode="auto", pseudo_by_path=None):
        self.permission_mode = permission_mode
        self.output_root = Path(output_root)
        # 与真实注册表一致：键走 normcase(normpath) 归一
        self._logic_tree_pseudo_by_path = {
            os.path.normcase(os.path.normpath(str(key))): value
            for key, value in (pseudo_by_path or {}).items()
        }
        self.executed = []
        self.marked = []

    def authorize_from_messages(self, _messages):
        pass

    def schemas(self):
        return []

    def may_analyze_discovered_subvis(self):
        # 测试树中的伪代码只来自确定性递归发现，等价于真实注册表的父→子授权。
        return bool(self._logic_tree_pseudo_by_path)

    def execute(self, name, arguments):
        self.executed.append((name, arguments))
        if name == "inspect_vi_batch":
            vi_paths = [str(item) for item in arguments.get("vi_paths", [])]
            return {
                "tool": name,
                "ok": True,
                "results": [
                    {"vi_path": path, "ok": True} for path in vi_paths
                ],
            }
        return {"tool": name, "ok": True}

    def mark_subvi_analyzed(self, vi_path, total_chars):
        self.marked.append((Path(vi_path).name, int(total_chars)))


def _write_logic_tree(tmp_path: Path, main_vi: Path, child: Path) -> Path:
    tree_file = (
        tmp_path
        / "out"
        / ".lv_trans"
        / "logic_tree"
        / "Main.vi_logic_tree.json"
    )
    tree_file.parent.mkdir(parents=True, exist_ok=True)
    tree_file.write_text(
        json.dumps(
            {
                "nodes_by_path": {
                    str(main_vi): {
                        "vi_path": str(main_vi),
                        "vi_name": "Main",
                        "depth": 0,
                        "status": "succeeded",
                        "resolved_children": [str(child)],
                    },
                    str(child): {
                        "vi_path": str(child),
                        "vi_name": "Leaf",
                        "depth": 1,
                        "status": "succeeded",
                        "resolved_children": [],
                    },
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return tree_file


def _subvi_conversation(tree_file: Path):
    return [
        {
            "role": "system",
            "content": "",
            "kind": "tool_memory",
            "logic_tree_file": str(tree_file),
            "logic_tree_paths": [],
        },
        {"role": "user", "content": "完整解析这个 VI，包括所有子 VI"},
    ]


_TOOL_CALL_ASSISTANT = {
    "role": "assistant",
    "content": "",
    "tool_calls": [
        {
            "id": "call-1",
            "type": "function",
            "function": {
                "name": "inspect_vi",
                "arguments": '{"vi_path": "D:\\\\demo.vi"}',
            },
        }
    ],
}


def _grounded_vi_reply(body, facts=None):
    return {
        "content": "{}\n【关键事实台账】{}".format(
            body,
            json.dumps(facts or [], ensure_ascii=False),
        )
    }


def _polished_vi_reply(body, compact):
    return {"content": "{}\n【精简摘要】{}".format(body, compact)}


def _call_log_stream_turn(replies, calls):
    """按「每次调用一份消息快照」记录（区分主上下文轮与子 Agent 轮）。"""

    iterator = iter(replies)

    def stream_turn(messages, _stop_event, **_kwargs):
        calls.append([dict(message) for message in messages])
        assistant = next(iterator)
        if isinstance(assistant, Exception):
            raise assistant

        def generate():
            content = str(assistant.get("content", ""))
            if content:
                yield content
            return assistant

        return generate()

    return stream_turn


def test_subvi_materials_include_interface_and_label_only_outline(tmp_path):
    vi = tmp_path / "Leaf.vi"
    vi.write_bytes(b"RSRC")
    cache_key = (str(vi), 1, 4)

    class Registry:
        _logic_tree_pseudo_by_path = {
            os.path.normcase(os.path.normpath(str(vi))): "result = input\n"
        }
        _subvi_info_cache = {cache_key: "输入：input；输出：result"}
        _inspect_cache = {
            cache_key: {
                "pseudo_outline": [
                    {"o": 120, "k": "control", "n": "Input ctl_001"},
                    {"o": 260, "k": "indicator", "n": "Result ter_002"},
                ]
            }
        }

        @staticmethod
        def _inspection_cache_key(_path):
            return cache_key

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    pseudo, subvi_info, outline = client._subvi_analysis_materials(
        Registry(),
        str(vi),
    )

    assert pseudo == "result = input\n"
    assert subvi_info == "输入：input；输出：result"
    assert outline == ["- control：Input", "- indicator：Result"]
    assert all("120" not in item and "260" not in item for item in outline)
    assert all("ctl_" not in item and "ter_" not in item for item in outline)


def test_subvi_digest_uses_only_compact_logic():
    job = SubVIAnalysisJob(
        vi_path=r"D:\project\Leaf.vi",
        pseudo_code="x = 1",
        vi_name="Leaf",
        depth=1,
    )
    outcome = SubVIAnalysisOutcome(
        job=job,
        status="degraded",
        summary="FULL_SECRET ter_1234",
        compact_summary="读取输入并输出结果",
        critical_facts=[
            {
                "kind": "branch",
                "statement": "前两次 selector=-1，最后一次使用原值 reg_42",
                "source": "显式 N=3 与 i==2",
                "effect": "仅索引 2 保留原 selector",
                "evidence": "dataflow",
            },
            {
                "kind": "declaration",
                "statement": "PWMTypeForCode 已声明",
                "source": "Target_Constants.PWMTypeForCode",
                "effect": "未证明驱动当前路径",
                "evidence": "declaration",
            },
        ],
        fact_capture_complete=True,
        polish_status="fallback",
        degradation_reasons=["逻辑整理失败：超时"],
        coverage_complete=True,
        artifact_path=r"D:\secret\analysis.json",
    )

    digest = CompatibleChatClient._subvi_digest_entry(outcome)

    assert "读取输入并输出结果" in digest
    assert "逻辑整理失败：超时" in digest
    assert "前两次 selector=-1，最后一次使用原值" in digest
    assert "[框图数据流]" in digest
    assert "[配置声明]" in digest
    assert "未证明驱动当前路径" in digest
    assert "reg_42" not in digest
    assert "FULL_SECRET" not in digest
    assert "ter_1234" not in digest
    assert "analysis.json" not in digest
    assert not digest.startswith("###")


def test_subvi_digest_budget_keeps_complete_prioritized_entries():
    entries = [
        (2, "Leaf", "- Leaf（子 VI）：" + "L" * 70),
        (0, "Root", "- Root（主 VI）：关键事实 A"),
        (1, "Direct", "- Direct（子 VI）：关键事实 B"),
    ]

    digest = CompatibleChatClient._budget_subvi_digest_entries(entries, 100)

    assert "Root（主 VI）" in digest
    assert "Direct（子 VI）" in digest
    assert "Leaf（子 VI）" not in digest
    assert "因上下文预算省略的 VI 条目：Leaf" in digest
    assert "LLL" not in digest


def test_subvi_fan_in_persists_polish_state_without_exposing_artifact_path(tmp_path):
    vi = tmp_path / "Leaf.vi"
    vi.write_bytes(b"RSRC")
    artifact_path = str(tmp_path / "secret" / "analysis.json")
    outcome = SubVIAnalysisOutcome(
        job=SubVIAnalysisJob(
            vi_path=str(vi),
            pseudo_code="x = 1",
            vi_name="Leaf",
        ),
        status="degraded",
        summary="grounded fallback",
        compact_summary="叶子输出结果",
        critical_facts=[
            {
                "kind": "channel",
                "statement": "通道数为 30",
                "source": "targetInfo.Analog.PWM",
                "effect": "决定输出容量",
                "evidence": "dataflow",
            }
        ],
        fact_capture_complete=True,
        polish_status="fallback",
        degradation_reasons=["逻辑整理失败：超时"],
        coverage_complete=True,
        total_chars=5,
        artifact_path=artifact_path,
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _SubviToolRegistry(tmp_path / "out")
    work = []

    client._fan_in_subvi_analysis(registry, work, None, outcome, quiet=True)

    assert len(work) == 1
    memory = work[0]
    assert memory["compact_summary"] == "叶子输出结果"
    assert memory["critical_facts"][0]["source"] == "targetInfo.Analog.PWM"
    assert memory["fact_capture_complete"] is True
    assert "通道数为 30" in str(memory["content"])
    assert memory["polish_status"] == "fallback"
    assert memory["degradation_reasons"] == ["逻辑整理失败：超时"]
    assert memory["analysis_file"] == artifact_path
    assert artifact_path not in str(memory["content"])


def test_latest_inspected_vi_path_ignores_subvi_analysis_memory():
    """子分析记忆的 local_path 可能是任意子 VI，不能当无树场景的主 VI 候选。"""

    messages = [
        {
            "role": "system",
            "content": "",
            "kind": "tool_memory",
            "tool_name": "subvi_agent_analysis",
            "local_path": r"D:\project\Leaf.vi",
        },
        {
            "role": "system",
            "content": "",
            "kind": "tool_memory",
            "tool_name": "inspect_vi",
            "local_path": r"D:\project\Main.vi",
        },
    ]

    assert _latest_inspected_vi_path(messages) == r"D:\project\Main.vi"
    assert _latest_inspected_vi_path(messages[:1]) == ""


class _ColdBatchRegistry(_SubviToolRegistry):
    """冷注册表：批量提取写 record 文件，响应按上限截断。"""

    def __init__(self, output_root):
        super().__init__(output_root)
        self.report_file = Path(output_root) / "records" / "batch.json"

    def execute(self, name, arguments):
        self.executed.append((name, arguments))
        if name != "inspect_vi_batch":
            return {"tool": name, "ok": True}
        results = []
        self.report_file.parent.mkdir(parents=True, exist_ok=True)
        for path in [str(item) for item in arguments.get("vi_paths", [])]:
            record = self.report_file.parent / (Path(path).stem + "_record.json")
            record.write_text(
                json.dumps(
                    {
                        "pseudo_code": "value = {}\n".format(Path(path).stem),
                        "subvi_info": "接口：{}".format(Path(path).stem),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            results.append(
                {"vi_path": path, "ok": True, "record_file": str(record)}
            )
        self.report_file.write_text(
            json.dumps({"results": results}, ensure_ascii=False),
            encoding="utf-8",
        )
        # 响应里只保留第一项并声明截断：消费方必须回读 report_file 补全。
        return {
            "tool": name,
            "ok": True,
            "results": results[:1],
            "report_file": str(self.report_file),
            "omitted_from_response": len(results) - 1,
        }


@pytest.mark.parametrize("keyword_executor", [False, True])
def test_collect_jobs_restores_topology_from_truncated_batch(tmp_path, keyword_executor):
    """重启后冷缓存：批量提取恢复的节点仍带树深度/子节点，冷根节点不丢失。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    mid = tmp_path / "Mid.vi"
    mid.write_bytes(b"RSRC")
    leaf = tmp_path / "Leaf.vi"
    leaf.write_bytes(b"RSRC")
    tree_file = _write_logic_tree(tmp_path, main_vi, mid)
    data = json.loads(tree_file.read_text(encoding="utf-8"))
    data["nodes_by_path"][str(main_vi)]["resolved_children"] = [str(mid)]
    data["nodes_by_path"][str(mid)]["vi_name"] = "Mid"
    data["nodes_by_path"][str(mid)]["resolved_children"] = [str(leaf)]
    data["nodes_by_path"][str(leaf)] = {
        "vi_path": str(leaf),
        "vi_name": "Leaf",
        "depth": 2,
        "status": "succeeded",
        "resolved_children": [],
    }
    tree_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    registry = _ColdBatchRegistry(tmp_path / "out")
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    if keyword_executor:
        jobs = client._collect_subvi_analysis_jobs(
            registry, _subvi_conversation(tree_file), threading.Event(), None,
            execute_turn_tool=registry.execute,
        )
    else:
        jobs = client._collect_subvi_analysis_jobs(
            registry, _subvi_conversation(tree_file), threading.Event(), None,
            registry.execute,
        )

    # 冷根节点并入批量提取，而不是被静默跳过
    assert [name for name, _ in registry.executed] == ["inspect_vi_batch"]
    batch_paths = [
        str(item) for item in registry.executed[0][1]["vi_paths"]
    ]
    assert set(batch_paths) == {str(main_vi), str(mid), str(leaf)}
    # 截断的批量结果从 report_file 补全：全部节点都进入分析队列
    jobs_by_path = {job.vi_path: job for job in jobs}
    assert set(jobs_by_path) == {str(main_vi), str(mid), str(leaf)}
    root_job = jobs_by_path[str(main_vi)]
    assert root_job.depth == 0
    assert root_job.child_paths == [str(mid)]
    assert root_job.vi_name == "Main"
    assert "value = Main" in root_job.pseudo_code
    # 中间父节点保留树的深度与直接子节点，接口材料随 record 恢复
    mid_job = jobs_by_path[str(mid)]
    assert mid_job.depth == 1
    assert mid_job.child_paths == [str(leaf)]
    assert mid_job.vi_name == "Mid"
    assert "接口：Mid" in mid_job.subvi_info
    assert jobs_by_path[str(leaf)].depth == 2
    assert jobs_by_path[str(leaf)].child_paths == []


def test_agent_stream_fans_out_subvi_analysis_and_injects_digest(tmp_path):
    """auto 模式 + 完整解析请求：子 Agent 先跑，摘要进入最终综合提示。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    pseudo = "channel = 1\n" * 40
    tree_file = _write_logic_tree(tmp_path, main_vi, child)
    registry = _SubviToolRegistry(
        tmp_path / "out", pseudo_by_path={str(child): pseudo}
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    events = []
    replies = [
        _grounded_vi_reply("读取配置并初始化通道。"),
        _polished_vi_reply("初始化输入通道。", "叶子负责通道初始化"),
        _TOOL_CALL_ASSISTANT,
        {"role": "assistant", "content": "最终总结"},
    ]
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(replies, calls),
    ):
        chunks = list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append(
                    (phase, name, value)
                ),
            )
        )

    assert "最终总结" in "".join(chunks)
    assert len(calls) == 4  # 子 Agent 事实综合 + 润色 + 主上下文 2 轮
    # fan-out 事件：start/done 都用 subvi_agent_analysis 工具名
    phases = [(phase, name) for phase, name, _ in events]
    assert ("start", "subvi_agent_analysis") in phases
    assert ("done", "subvi_agent_analysis") in phases
    assert registry.marked == [("Leaf.vi", len(pseudo))]
    # 成功产物落盘且覆盖完整
    artifacts = list(
        (tmp_path / "out" / ".lv_trans" / "subvi_analysis").glob("*.json")
    )
    assert len(artifacts) == 1
    artifact = json.loads(artifacts[0].read_text(encoding="utf-8"))
    assert artifact["status"] == "succeeded"
    assert artifact["coverage"]["coverage_complete"] is True
    # 第 1 次调用是子 Agent 自己的会话（含伪代码全文）
    assert "channel = 1" in "".join(
        str(item.get("content")) for item in calls[0]
    )
    # 最终综合 user 消息带上了 fan-in 摘要
    synthesis_text = "".join(
        str(item.get("content")) for item in calls[-1]
    )
    assert "[已完成的 VI 独立整理结果]" in synthesis_text
    assert "叶子负责通道初始化" in synthesis_text
    assert "覆盖 100%" not in synthesis_text
    assert "完整产物：" not in synthesis_text


def test_agent_stream_ask_mode_analyzes_trusted_subvi_without_user_followup(tmp_path):
    """ask 模式下，已批准主 VI 的真实树节点仍由子 Agent 自行分析。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    pseudo = "channel = 1\n" * 40
    tree_file = _write_logic_tree(tmp_path, main_vi, child)
    registry = _SubviToolRegistry(
        tmp_path / "out",
        permission_mode="ask",
        pseudo_by_path={str(child): pseudo},
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    events = []
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _grounded_vi_reply("读取子 VI 并确认数组追加逻辑。"),
                _polished_vi_reply(
                    "子 VI 按输入顺序追加数组元素。",
                    "子 VI 负责数组追加编码",
                ),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "最终总结"},
            ],
            calls,
        ),
    ):
        chunks = list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append(
                    (phase, name, value)
                ),
            )
        )

    assert "最终总结" in "".join(chunks)
    assert len(calls) == 4
    assert ("start", "subvi_agent_analysis") in [
        (phase, name) for phase, name, _ in events
    ]
    assert registry.marked == [("Leaf.vi", len(pseudo))]
    # 根 VI 材料在测试注册表中故意保持冷缓存；收集阶段会尝试批量恢复，
    # 但子 VI 已从可信逻辑树缓存自行完成分析，不需要用户追加代码。
    assert registry.executed == [
        ("inspect_vi_batch", {"vi_paths": [str(main_vi)]})
    ]
    synthesis_text = "".join(
        str(item.get("content")) for item in calls[-1]
    )
    assert "子 VI 负责数组追加编码" in synthesis_text
    assert "不要要求用户再次提供子 VI 路径" in synthesis_text


def test_agent_stream_subvi_fanout_falls_back_to_pending_batch(tmp_path):
    """无逻辑树（Case A）：pending 子 VI 先批量提取再进入子 Agent。"""

    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    pseudo = "value = 2\n" * 30
    registry = _SubviToolRegistry(
        tmp_path / "out", pseudo_by_path={str(child): pseudo}
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    events = []
    messages = [
        {
            "role": "system",
            "content": "",
            "kind": "tool_memory",
            "subvi_paths": [str(child)],
        },
        {"role": "user", "content": "完整解析这个 VI，包括所有子 VI"},
    ]
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _grounded_vi_reply("读取输入并执行数值计算。"),
                _polished_vi_reply("执行数值计算。", "叶子负责数值计算"),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "最终总结"},
            ],
            calls,
        ),
    ):
        chunks = list(
            client.agent_stream(
                messages,
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append(
                    (phase, name, value)
                ),
            )
        )

    assert "最终总结" in "".join(chunks)
    assert ("inspect_vi_batch", {"vi_paths": [str(child)]}) in registry.executed
    phases = [(phase, name) for phase, name, _ in events]
    assert ("start", "inspect_vi_batch") in phases
    assert ("done", "subvi_agent_analysis") in phases
    synthesis_text = "".join(
        str(item.get("content")) for item in calls[-1]
    )
    assert "叶子负责数值计算" in synthesis_text
    assert registry.marked == [("Leaf.vi", len(pseudo))]


def test_agent_stream_subvi_failure_keeps_nudge_fallback(tmp_path):
    """子 Agent 失败的 VI 不落 local_path：pending 仍在，nudge 兜底可用。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    pseudo = "value = 3\n" * 30
    tree_file = _write_logic_tree(tmp_path, main_vi, child)
    registry = _SubviToolRegistry(
        tmp_path / "out", pseudo_by_path={str(child): pseudo}
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    events = []
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                # 子 Agent 两轮全失败（重试一次后放弃）→ failed
                RuntimeError("route reset a"),
                RuntimeError("route reset b"),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "最终总结"},
            ],
            [],
        ),
    ):
        chunks = list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append(
                    (phase, name, value)
                ),
            )
        )

    assert "最终总结" in "".join(chunks)
    assert registry.marked == []  # 失败不标记已读
    done_payloads = [
        value
        for phase, name, value in events
        if phase == "done" and name == "subvi_agent_analysis"
    ]
    assert len(done_payloads) == 1
    assert done_payloads[0]["ok"] is False
    assert "vi_path" not in done_payloads[0]  # 关键：不带路径 → 不清除 pending
    # 失败记录落成 tool_memory 后 pending 仍包含该子 VI（nudge 兜底）
    memory = persisted_tool_memory(
        "subvi_agent_analysis", done_payloads[0]
    )
    assert memory["local_path"] == ""
    from lv_trans.desktop_client import pending_subvi_reads

    conversation = [
        {
            "role": "system",
            "content": "",
            "kind": "tool_memory",
            "subvi_paths": [str(child)],
        },
        memory,
    ]
    assert pending_subvi_reads(registry, conversation) == [str(child)]
    # 对照：成功记录会清 pending
    ok_memory = persisted_tool_memory(
        "subvi_agent_analysis",
        {
            "tool": "subvi_agent_analysis",
            "vi_path": str(child),
            "ok": True,
        },
    )
    assert pending_subvi_reads(registry, [ok_memory]) == []


def test_agent_stream_subvi_fanout_hits_cache_on_second_ask(tmp_path):
    """同一伪代码二次询问命中产物缓存：子 Agent 零新模型调用。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    pseudo = "value = 4\n" * 30
    tree_file = _write_logic_tree(tmp_path, main_vi, child)
    registry = _SubviToolRegistry(
        tmp_path / "out", pseudo_by_path={str(child): pseudo}
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    first_calls = []
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _grounded_vi_reply("缓存事实草稿。"),
                _polished_vi_reply("缓存整理正文。", "缓存摘要内容"),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "第一次总结"},
            ],
            first_calls,
        ),
    ):
        list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
            )
        )

    second_calls = []
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "第二次总结"},
            ],
            second_calls,
        ),
    ):
        chunks = list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
            )
        )

    assert "第二次总结" in "".join(chunks)
    # 第二轮只有主上下文 2 次调用：子 Agent 走缓存零调用
    assert len(second_calls) == 2
    assert len(first_calls) == 4
    synthesis_text = "".join(
        str(item.get("content")) for item in second_calls[-1]
    )
    assert "缓存摘要内容" in synthesis_text  # 缓存摘要仍注入最终综合


def test_agent_stream_analyzes_main_vi_last_with_child_summaries(tmp_path):
    """主 VI 也走隔离子 Agent：叶子先跑，主 VI 汇总时携带子节点精简摘要。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    main_pseudo = "main = 1\n" * 30
    child_pseudo = "leaf = 2\n" * 30
    tree_file = _write_logic_tree(tmp_path, main_vi, child)
    registry = _SubviToolRegistry(
        tmp_path / "out",
        pseudo_by_path={str(main_vi): main_pseudo, str(child): child_pseudo},
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _grounded_vi_reply("叶子事实草稿。"),
                _polished_vi_reply("叶子整理正文。", "叶子负责通道初始化"),
                _grounded_vi_reply("主 VI 使用子 VI 完成配置。"),
                _polished_vi_reply("主 VI 完成配置。", "主VI整合通道配置"),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "最终总结"},
            ],
            calls,
        ),
    ):
        chunks = list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
            )
        )

    assert "最终总结" in "".join(chunks)
    assert len(calls) == 6  # Leaf 两轮 → Main 两轮 → 主上下文 2 轮
    main_round_text = "".join(
        str(item.get("content")) for item in calls[2]
    )
    assert "叶子负责通道初始化" in main_round_text  # 子摘要喂给了主 VI 汇总
    # 叶子优先：主 VI 在子 VI 之后标记
    assert registry.marked == [
        ("Leaf.vi", len(child_pseudo)),
        ("Main.vi", len(main_pseudo)),
    ]
    artifacts = list(
        (tmp_path / "out" / ".lv_trans" / "subvi_analysis").glob("*.json")
    )
    assert len(artifacts) == 2
    synthesis_text = "".join(
        str(item.get("content")) for item in calls[-1]
    )
    assert "Main（主 VI）" in synthesis_text
    assert "主VI整合通道配置" in synthesis_text
    assert "Leaf（子 VI）" in synthesis_text
    assert "覆盖 100%" not in synthesis_text


def test_agent_stream_analyzes_main_vi_even_without_children(tmp_path):
    """树只有根节点（无子 VI）时主 VI 仍独立分析——主上下文不再分页。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    pseudo = "main = 1\n" * 30
    tree_file = (
        tmp_path / "out" / ".lv_trans" / "logic_tree" / "Main.vi_logic_tree.json"
    )
    tree_file.parent.mkdir(parents=True, exist_ok=True)
    tree_file.write_text(
        json.dumps(
            {
                "nodes_by_path": {
                    str(main_vi): {
                        "vi_path": str(main_vi),
                        "vi_name": "Main",
                        "depth": 0,
                        "status": "succeeded",
                        "resolved_children": [],
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    registry = _SubviToolRegistry(
        tmp_path / "out", pseudo_by_path={str(main_vi): pseudo}
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _grounded_vi_reply("主 VI 事实草稿。"),
                _polished_vi_reply("主 VI 整理正文。", "主VI自身流程摘要"),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "最终总结"},
            ],
            calls,
        ),
    ):
        chunks = list(
            client.agent_stream(
                _subvi_conversation(tree_file),
                threading.Event(),
                registry,
            )
        )

    assert "最终总结" in "".join(chunks)
    assert len(calls) == 4  # 主 VI 事实综合 + 润色 + 主上下文 2 轮
    assert registry.marked == [("Main.vi", len(pseudo))]
    synthesis_text = "".join(
        str(item.get("content")) for item in calls[-1]
    )
    assert "Main（主 VI）" in synthesis_text
    assert "覆盖 100%" not in synthesis_text
    assert "主VI自身流程摘要" in synthesis_text


def test_agent_stream_no_tree_wires_pending_children_into_main_vi(tmp_path):
    """无树（Case A）：主 VI 取自最近读取记录，汇总时带上本次分析的子 VI。"""

    main_vi = tmp_path / "Main.vi"
    main_vi.write_bytes(b"RSRC")
    child = tmp_path / "Leaf.vi"
    child.write_bytes(b"RSRC")
    main_pseudo = "main = 1\n" * 30
    child_pseudo = "leaf = 2\n" * 30
    registry = _SubviToolRegistry(
        tmp_path / "out",
        pseudo_by_path={str(main_vi): main_pseudo, str(child): child_pseudo},
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    messages = [
        {
            "role": "system",
            "content": "",
            "kind": "tool_memory",
            "local_path": str(main_vi),
            "subvi_paths": [str(child)],
        },
        {"role": "user", "content": "完整解析这个 VI，包括所有子 VI"},
    ]
    with patch.object(
        CompatibleChatClient,
        "_stream_turn",
        side_effect=_call_log_stream_turn(
            [
                _grounded_vi_reply("叶子数值计算事实。"),
                _polished_vi_reply("叶子数值计算正文。", "叶子负责数值计算"),
                _grounded_vi_reply("主 VI 整合叶子结果。"),
                _polished_vi_reply("主 VI 整合正文。", "主VI整合数值计算"),
                _TOOL_CALL_ASSISTANT,
                {"role": "assistant", "content": "最终总结"},
            ],
            calls,
        ),
    ):
        chunks = list(
            client.agent_stream(
                messages,
                threading.Event(),
                registry,
            )
        )

    assert "最终总结" in "".join(chunks)
    assert len(calls) == 6  # Leaf 两轮 → Main 两轮 → 主上下文 2 轮
    main_round_text = "".join(
        str(item.get("content")) for item in calls[2]
    )
    assert "叶子负责数值计算" in main_round_text
    assert registry.marked == [
        ("Leaf.vi", len(child_pseudo)),
        ("Main.vi", len(main_pseudo)),
    ]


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
