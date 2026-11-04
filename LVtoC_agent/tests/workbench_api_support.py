"""API 层测试共享装配（test_workbench_api_app / test_workbench_security）。

依赖 fastapi/httpx（尚未安装，见 pyproject desktop-web 说明），因此两个
测试模块在 import 本模块之前先 pytest.importorskip。装配全部离线：真实
WorkbenchService（fake scheduler/client/registry）+ BootstrapAuth +
create_app + starlette TestClient（scope["client"] 注入 peer，默认
127.0.0.1，非环回对端用例用假地址覆盖）。
"""

from __future__ import annotations

import threading
from concurrent.futures import Future

from starlette.testclient import TestClient

from lv_trans.workbench.api.app import create_app
from lv_trans.workbench.api.auth import BootstrapAuth
from lv_trans.workbench.service import WorkbenchService

PORT = 8312
HOST = "127.0.0.1:{}".format(PORT)
ORIGIN = "http://127.0.0.1:{}".format(PORT)


class FakeScheduler:
    """可控调度器：submit 只入队，测试线程决定何时执行。"""

    def __init__(self):
        self._entries = []
        self._lock = threading.Lock()

    def submit(self, target, *, cancel_event=None, on_queued=None, **kwargs):
        future = Future()
        with self._lock:
            self._entries.append({"future": future, "target": target})
        if on_queued is not None:
            on_queued()
        return future

    def cancel(self, future):
        return future.cancel()

    def run_next(self):
        """在调用线程同步执行队首未完成任务。"""

        with self._lock:
            entry = next(
                (item for item in self._entries if not item["future"].done()),
                None,
            )
        if entry is None:
            return False
        if not entry["future"].set_running_or_notify_cancel():
            return True
        try:
            entry["future"].set_result(entry["target"]())
        except BaseException as error:  # noqa: BLE001 - 转交给 future
            entry["future"].set_exception(error)
        return True

    def run_next_async(self):
        thread = threading.Thread(target=self.run_next, daemon=True)
        thread.start()
        return thread

    def close(self, *, wait=False):
        with self._lock:
            entries = list(self._entries)
        for entry in entries:
            if not entry["future"].done():
                entry["future"].cancel()


class ScriptedClient:
    """按脚本输出的 fake 模型客户端（与 execution 测试同语义的精简版）。"""

    def __init__(self, chunks=("ok",)):
        self.chunks = list(chunks)
        self.calls = []

    def agent_stream(
        self, messages, stop_event, tool_registry, on_tool=None, on_reasoning=None
    ):
        self.calls.append(list(messages))
        for chunk in self.chunks:
            if stop_event.is_set():
                return
            yield chunk


class ApiHarness:
    """一个 app + 一个已交换 token 的 httpx 客户端。"""

    def __init__(
        self, db_path, *, peer=("127.0.0.1", 51000), assets_root=None,
        exchange_immediately=True,
        storage=None,
    ):
        self.scheduler = FakeScheduler()
        self.service = WorkbenchService.open(
            db_path,
            launch_session="sess-api",
            client_factory=lambda: ScriptedClient(),
            registry_factory=lambda: object(),
            scheduler_factory=lambda: self.scheduler,
            storage=storage,
        )
        self.auth = BootstrapAuth(launch_session="sess-api")

        async def asgi24(scope, receive, send):
            # TestClient 的 scope 不带 asgi.spec_version，starlette 会退回
            # 2.0 旧路径（StreamingResponse 与 listen_for_disconnect 竞速），
            # 在缓冲传输 + 同步生成器线程池下互锁。真实 uvicorn 已声明
            # 2.4，这里对齐真实服务端语义，走纯流式路径。
            if scope["type"] == "http":
                scope.setdefault("asgi", {"version": "3.0"})
                scope["asgi"]["spec_version"] = "2.4"
            await self._raw_app(scope, receive, send)

        self._raw_app = create_app(
            service=self.service,
            auth=self.auth,
            expected_host=HOST,
            service_origin=ORIGIN,
            assets_root=assets_root,
        )
        self.app = asgi24
        self.nonce = self.auth.bootstrap_url(PORT).split("#bootstrap=", 1)[1]
        # httpx 0.27 无同步 ASGI 传输：ASGITransport 只实现
        # handle_async_request，同步 Client 发送即 AttributeError。改用
        # starlette TestClient（httpx.Client 子类，portal 线程驱动 ASGI
        # app），client= 直接落到 scope["client"]，保住 peer 校验语义。
        self.client = TestClient(self.app, base_url=ORIGIN, client=peer)
        self.token = None
        if not exchange_immediately:
            return
        # 首次交换（unsafe 方法需同源 Origin），此后复用 bearer。
        response = self.client.post(
            "/api/v1/session/exchange",
            json={"nonce": self.nonce},
            headers={"Origin": ORIGIN},
        )
        if peer[0] in ("127.0.0.1", "::1", "localhost"):
            assert response.status_code == 200, response.text
            self.token = response.json()["token"]
        else:
            # 非环回 peer 连交换本身都会被 guard 拒绝——这正是被测行为；
            # harness 不持 bearer 继续，用免 token 端点验证 403。
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "forbidden"
            self.token = None

    def headers(self, *, origin=True, token=True, **extra):
        headers = dict(extra)
        if origin:
            headers["Origin"] = ORIGIN
        if token:
            headers["Authorization"] = "Bearer {}".format(self.token)
        return headers

    def close(self):
        self.client.close()
        self.service.close()
