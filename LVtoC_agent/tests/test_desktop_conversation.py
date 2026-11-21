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

def test_recently_operated_vi_paths_returns_main_vi_most_recent_first():
    first = r"D:\Project\Alpha.vi"
    second = r"D:\Project\Beta.vi"
    messages = [
        persisted_tool_memory("inspect_vi", {"vi_path": first, "ok": True, "pseudo_code": "x"}),
        persisted_tool_memory("convert_vi", {"vi_path": second, "ok": True, "pseudo_code": "y"}),
    ]

    assert recently_operated_vi_paths(messages) == [second, first]

def test_recently_operated_vi_paths_ignores_subvi_and_folder_memory():
    main_vi = r"D:\Project\Main.vi"
    subvi = r"D:\Project\Child.vi"
    folder = r"D:\Project\Folder"
    messages = [
        persisted_tool_memory(
            "inspect_vi",
            {"vi_path": main_vi, "ok": True, "subvi_paths": [subvi], "pseudo_code": "x"},
        ),
        persisted_tool_memory(
            "inspect_vi_folder", {"folder_path": folder, "ok": True},
        ),
    ]

    assert recently_operated_vi_paths(messages) == [main_vi]
    assert recently_operated_folder_paths(messages) == [folder]

def test_resolved_followup_reuses_single_operated_vi_for_conversion():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    vi = r"D:\Project\Demo.vi"
    operated = recently_operated_vi_paths(
        [persisted_tool_memory("inspect_vi", {"vi_path": vi, "ok": True, "pseudo_code": "x"})]
    )

    # 转换指令 + 单历史 -> 自动复用该 VI
    assert _resolved_followup_vi_paths(
        "转换为 python 代码", [], operated_paths=operated, allow_recent=True
    ) == [vi]
    # 非转换指令 -> 不自动选（维持需明确指向）
    assert _resolved_followup_vi_paths(
        "解释这段逻辑", [], operated_paths=operated, allow_recent=False
    ) == []

def test_resolved_followup_uses_most_recent_vi_when_conversion_and_multiple_history():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    first = r"D:\Project\Alpha.vi"
    second = r"D:\Project\Beta.vi"
    operated = recently_operated_vi_paths(
        [
            persisted_tool_memory("inspect_vi", {"vi_path": first, "ok": True, "pseudo_code": "x"}),
            persisted_tool_memory("convert_vi", {"vi_path": second, "ok": True, "pseudo_code": "y"}),
        ]
    )

    # 多历史 + 转换指令 -> 复用最近一个（Beta）
    assert _resolved_followup_vi_paths(
        "转换为 C", [], operated_paths=operated, allow_recent=True
    ) == [second]
    # 多历史 + 非转换指令 -> 不猜
    assert _resolved_followup_vi_paths(
        "整理代码逻辑", [], operated_paths=operated, allow_recent=False
    ) == []

def test_resolved_followup_explicit_path_and_basename_take_precedence_over_recent():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    current = r"D:\Project\Current.vi"
    recent = r"D:\Project\Recent.vi"
    operated = [recent]

    # 显式路径优先，不被最近操作覆盖
    assert _resolved_followup_vi_paths(
        "转换 " + current, [current], operated_paths=operated, allow_recent=True
    ) == [current]
    # 文件名匹配仍生效
    assert _resolved_followup_vi_paths(
        "转换 current.vi", [current], operated_paths=operated, allow_recent=True
    ) == [current]

def test_resolved_followup_prefers_main_vi_over_recently_operated_subvi():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    main = r"D:\Project\Mapping_Trans_AIO_Mapping3_Trans.vi"
    subvi = r"D:\Project\Trans_AO_Start_Index.vi"
    # 子 VI 刚被解析/转换过 → 位于 operated_paths 最前；但它属于主 VI 的依赖。
    operated = [subvi, main]

    # 无路径转换指令：必须选主 VI，不能被子 VI 抢占（问题 1 的核心修复）。
    assert _resolved_followup_vi_paths(
        "转换为 python 代码", [], operated_paths=operated, allow_recent=True,
        subvi_paths=[subvi],
    ) == [main]

def test_resolved_followup_main_vi_keyword_resolves_to_main():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    main = r"D:\Project\Mapping_Trans_AIO_Mapping3_Trans.vi"
    subvi = r"D:\Project\Trans_AO_Start_Index.vi"
    operated = [subvi, main]

    # "主vi"关键词 → 主 VI，即便最近操作的是子 VI（转换指令）。
    assert _resolved_followup_vi_paths(
        "将主vi转换为python代码", [], operated_paths=operated, allow_recent=True,
        subvi_paths=[subvi],
    ) == [main]
    # "主 VI"关键词 → 主 VI，即便非转换指令（纯解释请求）。
    assert _resolved_followup_vi_paths(
        "解释主 VI 的逻辑", [], operated_paths=operated, allow_recent=False,
        subvi_paths=[subvi],
    ) == [main]

def test_resolved_followup_without_subvi_info_keeps_prior_behavior():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    # 不传 subvi_paths（旧调用方/旧测试）→ 无法区分主/子，维持"最近一个"行为。
    first = r"D:\Project\Alpha.vi"
    second = r"D:\Project\Beta.vi"
    operated = [second, first]
    assert _resolved_followup_vi_paths(
        "转换为 python 代码", [], operated_paths=operated, allow_recent=True
    ) == [second]

def test_resolved_followup_folder_reuses_recent_for_conversion():
    from lv_trans.desktop_client import _resolved_followup_folder_paths

    first = r"D:\Project\FolderA"
    second = r"D:\Project\FolderB"
    operated = recently_operated_folder_paths(
        [
            persisted_tool_memory(
                "inspect_vi_folder", {"folder_path": first, "ok": True}
            ),
            persisted_tool_memory(
                "convert_vi_folder", {"folder_path": second, "ok": True}
            ),
        ]
    )

    assert _resolved_followup_folder_paths(
        "转换为 python 代码", [], operated_folders=operated, allow_recent=True
    ) == [second]
    assert _resolved_followup_folder_paths(
        "解释逻辑", [], operated_folders=operated, allow_recent=False
    ) == []

def test_agent_stream_pathless_conversion_hits_most_recent_vi_with_note():
    """复现原始 bug 场景：第3轮无路径"转换为python代码"应命中最近 VI 并加提示。"""
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    first_vi = r"D:\Project\Alpha.vi"
    second_vi = r"D:\Project\Beta.vi"
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)

        def generate():
            yield "转换完成"
            return {"role": "assistant", "content": "转换完成"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(first_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": first_vi, "ok": True, "pseudo_code": "a"},
                    ),
                    {"role": "assistant", "content": "已解析 Alpha"},
                    {"role": "user", "content": "解析 `{}`".format(second_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": second_vi, "ok": True, "pseudo_code": "b"},
                    ),
                    {"role": "assistant", "content": "已解析 Beta"},
                    {"role": "user", "content": "转换为python代码"},
                ],
                threading.Event(),
                registry,
            )
        )

    # 命中最近一个 VI（Beta）执行 convert_vi
    assert text == "转换完成"
    assert registry.executed == [
        ("convert_vi", {"vi_path": second_vi, "target": "python"}),
    ]
    # 多历史复用应注入透明提示
    latest_user = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    assert "本轮未指明对象" in str(latest_user["content"])
    assert "Beta.vi" in str(latest_user["content"])

def test_agent_stream_pathless_conversion_single_history_no_note():
    """单历史 + 无路径转换：自动复用但不加提示（行为足够确定）。"""
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    only_vi = r"D:\Project\Solo.vi"
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)

        def generate():
            yield "ok"
            return {"role": "assistant", "content": "ok"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(only_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": only_vi, "ok": True, "pseudo_code": "x"},
                    ),
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "转换为 C 代码"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "ok"
    assert registry.executed == [
        ("convert_vi", {"vi_path": only_vi, "target": "c"}),
    ]
    latest_user = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    # 单历史不加提示
    assert "本轮未指明对象" not in str(latest_user["content"])

def test_agent_stream_pathless_non_conversion_does_not_pick_recent_vi():
    """非转换指令（解释逻辑）即便多历史也不应自动选最近 VI 执行工具。"""
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    first_vi = r"D:\Project\Alpha.vi"

    def stream_turn(_messages, _stop_event, **kwargs):
        def generate():
            yield "解释"
            return {"role": "assistant", "content": "解释"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(first_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": first_vi, "ok": True, "pseudo_code": "x"},
                    ),
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "整理全部的代码逻辑"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "解释"
    # 非转换指令不触发任何本地工具执行（退化为纯 LLM 作答由模型解释）
    assert registry.executed == []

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
        "按依赖顺序分析这个 VI，整理 Mapping 和 IP 生成逻辑",
        "先分析依赖 VI，再整理主 VI 的逻辑",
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

    from lv_trans.desktop_client import _VI_FINAL_SUMMARY_RULES

    final_prompts = [
        str(message.get("content", ""))
        for message in captured
        if message.get("role") == "user"
        and "覆盖笔记已保存" in str(message.get("content", ""))
    ]
    assert len(final_prompts) == 1
    assert _VI_FINAL_SUMMARY_RULES in final_prompts[0]
    assert "按真实顺序列出每一步" not in final_prompts[0]

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

@pytest.fixture
def registry(tmp_path, monkeypatch):
    main = tmp_path / "Main.vi"
    child_a = tmp_path / "Child A.vi"
    child_b = tmp_path / "Child B.vi"
    for item in (main, child_a, child_b):
        item.write_bytes(b"RSRC")

    payloads = {
        main.name: [str(child_a), str(child_b)],
        child_a.name: [],
        child_b.name: [],
    }

    def fake_inspect(self, vi_path):
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "pseudo_code": "x" * 500,
            "subvi_paths": payloads[Path(vi_path).name],
        }
        self._record_inspection(Path(vi_path), payload)
        return payload

    monkeypatch.setattr(DesktopToolRegistry, "_inspect_vi", fake_inspect)
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    return reg, main, child_a, child_b

def test_final_synthesis_prompt_requires_flow_focused_output():
    from lv_trans.desktop_client import (
        _FINAL_SYNTHESIS_PROMPT,
        _VI_SUMMARY_ORGANIZATION_RULES,
    )

    for keyword in (
        "顶层输入输出",
        "实际数据流",
        "语义阶段",
        "关键控制与状态",
        "LabVIEW 并行路径",
        "不得把每条伪代码或每个节点翻译成独立步骤",
        "简单 VI 可用短段落",
    ):
        assert keyword in _VI_SUMMARY_ORGANIZATION_RULES
    assert _VI_SUMMARY_ORGANIZATION_RULES in _FINAL_SYNTHESIS_PROMPT
    assert "中间变量" in _FINAL_SYNTHESIS_PROMPT
    assert "按真实顺序列出每一步" not in _FINAL_SYNTHESIS_PROMPT
    assert "各子 VI/节点的调用次序" not in _FINAL_SYNTHESIS_PROMPT

def test_internal_id_rules_suppress_intermediate_variables_and_keep_fact_guards():
    from lv_trans.desktop_client import (
        _FINAL_SYNTHESIS_PROMPT,
        _SYMBOL_LIFT_RULES,
        _VI_FINAL_SUMMARY_RULES,
        _VI_SUMMARY_ORGANIZATION_RULES,
    )

    for keyword in (
        "ter_XXXX",
        "reg_XXXX",
        "loopTunnel_XXXX",
        "ctl_XXXX",
        "默认禁止解释、命名或枚举",
        "不得建立“语义名（编号）”映射",
        "禁止臆测业务含义",
        "数值事实守卫",
        "“条数”不是迭代次数",
        "不存在隐藏的模式或长度参数",
        "N=3 对应索引 0、1、2",
        "逐迭代 selector",
        "当前状态与下一状态",
        "精确来源路径",
        "dataflow 事实表示框图实际读取或消费",
        "declaration 只表示控件、配置",
        "条件为真时返回 when_true",
        "最大值、最大值索引、最小值、最小值索引",
    ):
        assert keyword in _SYMBOL_LIFT_RULES
    assert _VI_SUMMARY_ORGANIZATION_RULES in _VI_FINAL_SUMMARY_RULES
    assert _SYMBOL_LIFT_RULES in _VI_FINAL_SUMMARY_RULES
    assert _VI_FINAL_SUMMARY_RULES in _FINAL_SYNTHESIS_PROMPT

def test_batch_prompts_forbid_status_misreporting():
    import inspect

    from lv_trans.desktop_client import TOOL_SYSTEM_INSTRUCTION

    assert "ok=false" in TOOL_SYSTEM_INSTRUCTION
    assert "不得把 ok=false 的 VI 标为成功" in TOOL_SYSTEM_INSTRUCTION
    # 每批内联提示词也带“不得改判 + 直接采用元数据计数”约束
    from lv_trans.desktop_client import CompatibleChatClient

    src = inspect.getsource(CompatibleChatClient._stream_batch_reports)
    assert "不得改判" in src
    assert "succeeded/degraded_files/failed" in src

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
