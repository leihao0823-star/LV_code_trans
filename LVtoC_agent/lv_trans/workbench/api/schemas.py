"""Wire DTO（设计 §7.1：严格 schema，未知字段拒绝）。

只使用 pydantic v1/v2 都支持的最小特性集（字段声明 + ``class Config:
extra = "forbid"``），pin 组合在获准安装时验证（设计 §10.1）。领域模型
（models.py）不依赖 pydantic——本文件是唯一的 wire 边界。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ..models import DB_SCHEMA_VERSION, EVENT_SCHEMA_VERSION


class _Strict(BaseModel):
    # extra="forbid" 在 pydantic v1/v2 通用；不可变（v2 frozen / v1
    # allow_mutation）键名不通用且 DTO 是单请求解析产物，这里不声明。
    class Config:
        extra = "forbid"


# -- session / capabilities ------------------------------------------------------


class ExchangeRequest(_Strict):
    nonce: str = Field(min_length=16, max_length=256)


class ExchangeResponse(_Strict):
    token: str
    launch_session: str
    api_schema_version: int = 1
    db_schema_version: int = DB_SCHEMA_VERSION
    event_schema_version: int = EVENT_SCHEMA_VERSION


class CapabilitiesResponse(_Strict):
    api_schema_version: int = 1
    db_schema_version: int = DB_SCHEMA_VERSION
    event_schema_version: int = EVENT_SCHEMA_VERSION
    features: Dict[str, bool]


# -- conversations ----------------------------------------------------------------


class ConversationCreateRequest(_Strict):
    title: str = Field(default="新对话", max_length=200)


class ConversationRenameRequest(_Strict):
    title: str = Field(max_length=200)
    expected_revision: int = Field(ge=0)


class ConversationListResponse(_Strict):
    items: List[Dict[str, Any]]
    next_cursor: Optional[str] = None


class DraftUpdateRequest(_Strict):
    text: str = Field(default="", max_length=512 * 1024)
    expected_revision: int = Field(ge=0)


class PolicyUpdateRequest(_Strict):
    agent_mode: Optional[str] = None
    vi_permission_mode: Optional[str] = None
    conversion_target: Optional[str] = None
    expected_revision: int = Field(ge=0)


# -- pickers / grants ---------------------------------------------------------------


class PickerRequestModel(_Strict):
    # kind 取值（file/folder）由路由层语义校验，保持 v1/v2 最小特性集。
    kind: str = Field(min_length=1, max_length=16)
    purpose: str = Field(min_length=1, max_length=64)
    conversation_id: str = Field(min_length=1)


class GrantRedeemRequest(_Strict):
    # redeem 是单次消费：必须携带签发时绑定的会话与用途，锁下重验。
    conversation_id: str = Field(min_length=1)
    purpose: str = Field(min_length=1, max_length=64)


# -- runs ---------------------------------------------------------------------------


class RunCreateRequest(_Strict):
    message: str = Field(min_length=1, max_length=1024 * 1024)
    action: Optional[str] = None
    target: Optional[str] = None
    attachment_grant_ids: List[str] = Field(default_factory=list)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)


class ForceCancelRequest(_Strict):
    challenge_id: str = Field(min_length=1)
    confirmed: bool = False


# -- approvals ------------------------------------------------------------------------


class ApprovalDecisionRequest(_Strict):
    # decision 取值（approved/denied）由路由层映射枚举并拒绝其余值。
    conversation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    decision: str = Field(min_length=1, max_length=16)


# -- settings ---------------------------------------------------------------------------


class SettingsUpdateRequest(_Strict):
    expected_revision: int = Field(ge=0)
    fields: Dict[str, Any]


class SecretWriteRequest(_Strict):
    value: str = Field(min_length=1, max_length=8192)


# -- lifecycle -----------------------------------------------------------------------------


class ShutdownRequest(_Strict):
    wait_timeout_seconds: float = Field(default=10.0, ge=0.0, le=120.0)


# -- 通用错误 DTO（§7.1）---------------------------------------------------------------------


class ErrorBody(_Strict):
    code: str
    message: str
    retryable: bool = False
    request_id: Optional[str] = None


class ErrorResponse(_Strict):
    error: ErrorBody
