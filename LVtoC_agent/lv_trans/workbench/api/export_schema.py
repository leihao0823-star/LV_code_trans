"""Deterministic OpenAPI + SSE schema 导出（设计 §11.3，供 D4 契约生成）。

schema-only factory：fake facade 不初始化 COM/真实配置/DB/picker，路由
处理函数在导出过程中从不执行。输出按键排序、紧凑分隔，不含时间戳——
同一份代码必须产出字节级一致的 schema（deterministic no-diff 检查）。
"""

from __future__ import annotations

import json
from typing import Any, Dict

from fastapi import FastAPI

from ..errors import WorkbenchError, WorkbenchErrorCode
from ..events import PAYLOAD_SPECS
from ..models import DB_SCHEMA_VERSION, EVENT_SCHEMA_VERSION
from .app import create_app
from .auth import BootstrapAuth
from .sse_schema import SSE_EVENT_SCHEMA


class _RefusalFacade:
    """schema-only fake：任何调用都是 internal，绝不被真正执行。"""

    def __getattr__(self, name: str) -> Any:
        def _refuse(*args: Any, **kwargs: Any) -> Any:
            raise WorkbenchError(
                WorkbenchErrorCode.internal,
                "schema-only facade 不执行业务调用",
            )

        return _refuse


def build_schema_app() -> FastAPI:
    return create_app(
        service=_RefusalFacade(),
        auth=BootstrapAuth(launch_session="schema-only"),
        expected_host="127.0.0.1:0",
        service_origin="http://127.0.0.1",
    )


def export_openapi_dict() -> Dict[str, Any]:
    app = build_schema_app()
    schema = app.openapi()
    schema["info"]["version"] = "1"
    schema["x-lv-workbench"] = {
        "api_schema_version": 1,
        "db_schema_version": DB_SCHEMA_VERSION,
        "event_schema_version": EVENT_SCHEMA_VERSION,
        "sse": SSE_EVENT_SCHEMA,
        "durable_payload_specs": {
            event_type.value: {key: list(types) for key, types in spec.items()}
            for event_type, spec in PAYLOAD_SPECS.items()
        },
    }
    return schema


def export_openapi_json() -> str:
    return json.dumps(
        export_openapi_dict(),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="导出 workbench OpenAPI schema")
    parser.add_argument("output", nargs="?", help="输出 JSON 文件路径（位置参数）")
    parser.add_argument("--out", dest="out_flag", help="输出 JSON 文件路径（选项形式）")
    args = parser.parse_args()
    output = args.out_flag if args.out_flag is not None else args.output
    if output is None:
        parser.error("必须提供输出路径（位置参数或 --out）")
    with open(output, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(export_openapi_json())
        handle.write("\n")


if __name__ == "__main__":  # pragma: no cover
    main()
