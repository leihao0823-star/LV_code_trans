"""SSE 传输契约的声明式描述（设计 §7.3/§7.4），随 OpenAPI 导出。

只有数据，没有行为；D4 用它生成前端事件类型与 parser 测试基准。
"""

from __future__ import annotations

from typing import Any, Dict

SSE_EVENT_SCHEMA: Dict[str, Any] = {
    "media_type": "text/event-stream",
    "charset": "utf-8",
    "line_ending": "CRLF",
    "id_format": "<request_id>:<sequence>",
    "heartbeat": ": keep-alive",
    "frames": {
        "run.ready": {
            "watermark": "int",
            "snapshot": "run projection dict（截至 watermark 的重建）",
        },
        "run.event": {
            "watermark": "int",
            "event": "durable EventEnvelope（schema_version=1）",
        },
        "run.complete": {"watermark": "int"},
        "stream.closed": {
            "watermark": "int",
            "meaning": "订阅被服务端关闭（队列满等），需带 cursor 重连",
        },
    },
    "invariants": [
        "durable sequence 严格递增、无重复终态",
        "ready 后只发 watermark 之前未覆盖的 live 事件（<=H 去重）",
        "replay 按 S+1..H 顺序补发，gap 必须触发前端重连",
        "terminal 之后发送 run.complete 并关流",
        "断线只撤销订阅，不取消 run",
    ],
}
