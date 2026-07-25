import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lv_trans.desktop_client import (
    CompatibleChatClient,
    ModelSettings,
    content_from_payload,
    normalize_chat_endpoint,
)


def test_normalize_chat_endpoint_accepts_glm_root_and_complete_url():
    assert normalize_chat_endpoint("https://open.bigmodel.cn/api/paas/v4") == (
        "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    )
    complete = "https://example.test/v1/chat/completions"
    assert normalize_chat_endpoint(complete) == complete


def test_content_from_payload_handles_stream_and_message_shapes():
    assert content_from_payload(
        {"choices": [{"delta": {"content": "你好"}}]}
    ) == "你好"
    assert content_from_payload(
        {"choices": [{"message": {"content": "完成"}}]}
    ) == "完成"


def test_desktop_settings_never_persist_api_key():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(api_key="top-secret", model="glm-test")
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            path = settings.save_non_secret()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "api_key" not in data
        assert "top-secret" not in path.read_text(encoding="utf-8")
        assert data["model"] == "glm-test"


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
