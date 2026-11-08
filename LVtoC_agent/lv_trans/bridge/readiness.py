"""Read-only VI metadata, called only in the Advisor's owning COM apartment."""
from __future__ import annotations

from typing import Any, Dict

from ..common.exceptions import ExtractError, ExtractErrorCode

# LabVIEW 2020 resource/labview.tlb, ExecStateEnum and VITypeEnum.
# Static type-library inspection: eBad=0, eIdle=1, eRunTopLevel=2, eRunning=3.
EXEC_BAD = 0
EXEC_IDLE = 1
EXEC_RUNNING = (2, 3)
VI_STANDARD = 1
VI_POLYMORPHIC = 4


def _raw(value: Any) -> Any:
    return value if value is None or isinstance(value, (str, int, bool)) else repr(value)[:200]


def read_vi_readiness(vi: Any, vi_path: str, stage: str, checkpoint=lambda: None) -> Dict[str, Any]:
    """Never run, abort, save or repair the target; unknown values fail closed."""
    subject = "tool" if stage.startswith("tool_") else "target"
    details = {"stage": stage, "subject": subject, "vi_type": None, "raw_exec_state": None, "classification": "probe_failed"}
    checkpoint()
    try:
        vi_type = vi.VIType
    except Exception as exc:
        checkpoint()
        details["property_error"] = str(exc)[:2000]
        raise ExtractError(ExtractErrorCode.LV_STATE_PROBE_FAILED, "无法读取 VIType；已停止解析", vi_path, details=details) from exc
    checkpoint()
    details["vi_type"] = _raw(vi_type)
    if isinstance(vi_type, int) and not isinstance(vi_type, bool) and vi_type == VI_POLYMORPHIC:
        details["classification"] = "polymorphic"
        return details
    if not isinstance(vi_type, int) or isinstance(vi_type, bool) or vi_type != VI_STANDARD:
        details["classification"] = "unsupported_type"
        raise ExtractError(ExtractErrorCode.LV_UNSUPPORTED_TYPE, "VI 类型不支持普通框图解析", vi_path, details=details)
    try:
        state = vi.ExecState
    except Exception as exc:
        checkpoint()
        details["property_error"] = str(exc)[:2000]
        raise ExtractError(ExtractErrorCode.LV_STATE_PROBE_FAILED, "无法读取 VI 执行状态；已停止解析", vi_path, details=details) from exc
    checkpoint()
    details["raw_exec_state"] = _raw(state)
    if isinstance(state, int) and not isinstance(state, bool):
        if state == EXEC_IDLE:
            details["classification"] = "idle"
            return details
        if state == EXEC_BAD:
            details["classification"] = "broken"
            code = ExtractErrorCode.LV_BROKEN
            message = ("解析工具 VI 未就绪（ExecState=eBad）：{}；请检查 Advisor 工具及其依赖，"
                       "此状态不能用于判定目标 VI 损坏。".format(vi_path) if subject == "tool" else
                       "VI broken（ExecState=eBad）；请在 LabVIEW 检查错误列表和依赖后重新发起")
        elif state in EXEC_RUNNING:
            details["classification"] = "busy"
            code, message = ExtractErrorCode.LV_BUSY, "VI 正在运行或被占用；本次不自动重试"
        else:
            details["classification"] = "unknown"
            code, message = ExtractErrorCode.LV_STATE_UNKNOWN, "VI 执行状态未知；已停止解析"
    else:
        details["classification"] = "unknown"
        code, message = ExtractErrorCode.LV_STATE_UNKNOWN, "VI 执行状态不是已知枚举；已停止解析"
    raise ExtractError(code, message, vi_path, details=details)
