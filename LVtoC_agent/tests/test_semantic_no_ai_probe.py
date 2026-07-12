"""build_semantic_document 不得在未显式授权时自行探测AI配置发起网络调用。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lv_trans.ai.client as ai_client_mod
from lv_trans.compat.normalizer import InternalFormat
from lv_trans.semantic.document import build_semantic_document


class _ProbeAttempted(Exception):
    pass


@pytest.fixture
def poisoned_ai_client(monkeypatch):
    """AiClient 一旦被实例化即抛异常——用于证明是否发生了配置探测。"""

    class _Poisoned:
        def __init__(self, *a, **k):
            raise _ProbeAttempted("AiClient was instantiated")

    monkeypatch.setattr(ai_client_mod, "AiClient", _Poisoned)
    return _Poisoned


def _internal() -> InternalFormat:
    return InternalFormat(
        vi_path="D:/proj/Demo.vi",
        vi_name="Demo",
        pseudo="def demo(x):\n    return x + 1\n",
        subvi_info="",
    )


def test_default_never_probes_ai_config(poisoned_ai_client):
    # ai_fn=None 且未显式授权 → 只走规则前端，绝不实例化 AiClient
    doc = build_semantic_document(_internal(), ai_fn=None)
    assert doc.sources == ["rule_frontend"]


def test_explicit_opt_in_does_probe(poisoned_ai_client):
    with pytest.raises(_ProbeAttempted):
        build_semantic_document(_internal(), ai_fn=None, use_ai_if_configured=True)


def test_injected_ai_fn_is_used_without_probe(poisoned_ai_client):
    calls = []

    def fake_ai_fn(internal):
        calls.append(internal.vi_name)
        return []

    doc = build_semantic_document(_internal(), ai_fn=fake_ai_fn)
    assert calls == ["Demo"]
    assert "ai_semantic" in doc.sources
