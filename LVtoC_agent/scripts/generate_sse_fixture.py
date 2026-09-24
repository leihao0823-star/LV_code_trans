# -*- coding: utf-8 -*-
"""生成前后端共享的 SSE wire fixture（设计 §12：共享 Python/TS 事件夹具）。

用真实 lv_trans.workbench.sse.StreamFrame.encode() 产出一小段流字节，
写入 web/tests/spa/fixtures/sse-wire.bin，供前端 SseParser 测试逐字节
对齐（CRLF/UTF-8/单行 data/id 行格式）。夹具是生成物：修改事件内容后
重跑本脚本即可，不要手写。

用法（应用根 LVtoC_agent/ 下）：
    python -B scripts/generate_sse_fixture.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lv_trans.workbench.events import EventEnvelope, EventType
from lv_trans.workbench.sse import StreamFrame

CONVERSATION_ID = "conv-fixture"
REQUEST_ID = "req-fixture"
OUT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "web",
    "tests",
    "spa",
    "fixtures",
    "sse-wire.bin",
)


def build_stream() -> bytes:
    parts = [
        b": keep-alive\r\n\r\n",  # 心跳注释行（routes 泵产生；解析器须跳过）
        StreamFrame(kind="ready", watermark=1, snapshot={}).encode(REQUEST_ID),
        StreamFrame(
            kind="event",
            watermark=2,
            event=EventEnvelope(
                type=EventType.assistant_delta,
                conversation_id=CONVERSATION_ID,
                request_id=REQUEST_ID,
                sequence=2,
                timestamp="2026-09-24T08:00:00+00:00",
                # 中文 + 换行：验证 UTF-8 与 data 单行转义
                payload={"text": "第一行\n第二行：包含反斜杠 \\ 与引号 \""},
            ),
        ).encode(REQUEST_ID),
        StreamFrame(
            kind="event",
            watermark=3,
            event=EventEnvelope(
                type=EventType.tool_started,
                conversation_id=CONVERSATION_ID,
                request_id=REQUEST_ID,
                sequence=3,
                timestamp="2026-09-24T08:00:01+00:00",
                payload={"tool_call_id": "call-1", "tool_name": "read_vi"},
            ),
        ).encode(REQUEST_ID),
        b": keep-alive\r\n\r\n",
        StreamFrame(kind="complete", watermark=3).encode(REQUEST_ID),
    ]
    return b"".join(parts)


def main() -> int:
    payload = build_stream()
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "wb") as handle:
        handle.write(payload)
    print("wrote {} bytes -> {}".format(len(payload), OUT_PATH))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
