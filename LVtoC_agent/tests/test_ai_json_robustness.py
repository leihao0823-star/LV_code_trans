"""AI 响应解析失败须优雅回退，不崩溃转换（NI Variant Attribute 语料发现）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.ai.client import AiClient
from lv_trans.ai.semantic_adapter import make_ai_semantic_fn
from lv_trans.compat.normalizer import InternalFormat


def _client_returning(text):
    c = AiClient()
    c.config.enabled = True
    c.config.api_key = "x"
    c.chat = lambda s, u: text
    return c


def test_chat_json_empty_returns_dict():
    assert _client_returning("").chat_json("s", "u") == {}


def test_chat_json_invalid_returns_dict():
    assert _client_returning("garbage not json").chat_json("s", "u") == {}


def test_chat_json_array_returns_empty_dict():
    # 顶层是数组而非对象 → {}
    assert _client_returning("[1,2,3]").chat_json("s", "u") == {}


def test_chat_json_valid_passthrough():
    assert _client_returning('{"a": 1}').chat_json("s", "u") == {"a": 1}


def test_semantic_fn_empty_ai_response_no_crash():
    # 此前 json.loads("") 的 JSONDecodeError 未被 catch(只catch RuntimeError) → 崩溃
    fn = make_ai_semantic_fn(_client_returning(""))
    internal = InternalFormat(vi_path="D:/x.vi", vi_name="X", pseudo="a=1", subvi_info="")
    assert fn(internal) == []  # 优雅回退，不抛


def test_semantic_fn_malformed_ai_response_no_crash():
    fn = make_ai_semantic_fn(_client_returning("{not valid"))
    internal = InternalFormat(vi_path="D:/x.vi", vi_name="X", pseudo="a=1", subvi_info="")
    assert fn(internal) == []
