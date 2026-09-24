"""D5 launcher：新工作台进程入口（设计 §6.4/§10.3/§11.5）。

启动顺序：解释器位数/依赖/本地 SPA assets 检查 → 单实例锁（D1 locking）→
验证/迁移 DB（真实 %APPDATA% 迁移须单独授权；测试一律注入临时数据目录）→
构造服务/broker（生产接线见 production.py）→ 预绑定 127.0.0.1:0 socket、
后台线程跑 uvicorn → 最小隐藏 Tk root 的 picker loop → ready 后开浏览器
``/#bootstrap=<nonce>``。

退出顺序：停新命令 → 拒审批/picker → 取消或等 active run → flush → 逐层
close（engine → HTTP → scheduler join → broker → store → Tk root）→ 释放锁。
浏览器关闭不触发退出；退出由 POST /lifecycle/shutdown（UI 显式）或 Ctrl+C 触发。

fastapi/uvicorn/Tk 只在运行路径上导入：本模块顶层仅依赖 workbench 核心包，
未安装 desktop-web extra 的环境仍可 import（依赖检查会如实报缺）。
"""

from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .errors import WorkbenchError, WorkbenchErrorCode
from .locking import SingleInstanceLock

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_LOCKED = 3
EXIT_MIGRATION = 4

SERVER_START_TIMEOUT_SECONDS = 10.0
SERVER_STOP_TIMEOUT_SECONDS = 10.0
ENGINE_SHUTDOWN_WAIT_SECONDS = 10.0
PICKER_POLL_SECONDS = 0.2

ASSETS_ENV = "LV_WORKBENCH_ASSETS_ROOT"


def _assets_candidates(explicit: Optional[str] = None) -> list:
    """候选顺序：显式覆盖 → 环境变量 → 发行包 webassets → 仓库 dist-spa。"""

    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env_value = os.environ.get(ASSETS_ENV)
    if env_value:
        candidates.append(Path(env_value))
    candidates.append(Path(__file__).resolve().parent / "webassets")
    candidates.append(Path(__file__).resolve().parents[2] / "web" / "dist-spa")
    return candidates


def resolve_assets_root(explicit: Optional[str] = None) -> Path:
    """定位 SPA assets；全部候选缺 index.html 时给出可操作报错。"""

    candidates = _assets_candidates(explicit)
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    tried = "；".join(str(item) for item in candidates)
    raise WorkbenchError(
        WorkbenchErrorCode.internal,
        "未找到工作台前端 assets（缺 index.html）。已尝试：{tried}\n"
        "开发者请执行：npm --prefix web run build，然后 "
        "py -3.10-32 scripts/sync_workbench_assets.py\n"
        "安装环境请重新安装 lv-trans[desktop-web] 发行包。".format(tried=tried),
        details={"tried": tried},
    )


def web_runtime_problem() -> str:
    """desktop-web extra 缺失时的可操作报错；find_spec 只探测不导入。"""

    missing = [
        name
        for name in ("fastapi", "uvicorn")
        if importlib.util.find_spec(name) is None
    ]
    if not missing:
        return ""
    return (
        "当前 Python 缺少工作台 HTTP 运行依赖（{}）。\n\n"
        "请执行：\"{}\" -m pip install -r requirements.txt".format(
            "、".join(missing), sys.executable
        )
    )


class WorkbenchLauncher:
    """组装并托管一个工作台进程实例；外部效果均可注入以便离线测试。"""

    def __init__(
        self,
        *,
        data_dir: Optional[Path] = None,
        assets_root: Optional[str] = None,
        dialog_runner: Optional[Callable[[Any], Optional[str]]] = None,
        browser_opener: Optional[Callable[[str], bool]] = None,
        stderr: Any = None,
    ) -> None:
        self._data_dir_override = data_dir
        self._assets_override = assets_root
        self._dialog_runner = dialog_runner
        self._browser_opener = browser_opener
        self._stderr = stderr or sys.stderr
        # 运行期状态（start 后可观测，供测试断言线程回收/端口等）。
        self.service: Any = None
        self.port: Optional[int] = None
        self.server: Any = None
        self.server_thread: Optional[threading.Thread] = None
        self.scheduler: Any = None
        self.com_broker: Any = None
        self.secret_store: Any = None
        self.data_dir: Optional[Path] = None
        self.assets_root: Optional[Path] = None
        self.lock: Optional[SingleInstanceLock] = None
        self._root: Any = None

    # -- 启动 ---------------------------------------------------------------

    def start(self) -> int:
        """执行完整启动并阻塞在 picker loop，返回进程退出码。"""

        from ..desktop_runtime import desktop_runtime_problem
        from ..desktop_client import app_data_dir

        problem = desktop_runtime_problem() or web_runtime_problem()
        if problem:
            self._fail(problem)
            return EXIT_ERROR
        try:
            self.assets_root = resolve_assets_root(self._assets_override)
        except WorkbenchError as error:
            self._fail(error.message)
            return EXIT_ERROR

        self.data_dir = Path(self._data_dir_override or app_data_dir())
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self._fail(
                "无法创建工作台数据目录（{dir}）：{error}".format(
                    dir=self.data_dir, error=error
                )
            )
            return EXIT_ERROR

        lock = SingleInstanceLock(self.data_dir / "workbench.lock")
        if not lock.acquire():
            self._fail(
                "工作台已在运行（单实例锁：{path}）。请使用已打开的浏览器窗口，"
                "或先退出该实例。".format(path=lock.path)
            )
            return EXIT_LOCKED
        self.lock = lock
        try:
            return self._run_locked()
        finally:
            lock.release()

    def _run_locked(self) -> int:
        from ..desktop.controller import DesktopRequestScheduler
        from ..concurrency import ComExtractionBroker
        from .json_migration import run_json_migration
        from .models import new_id
        from .production import (
            DpapiSecretStore,
            make_client_factory,
            make_hooks_factory,
            make_registry_factory,
            make_tk_dialog_runner,
        )
        from .service import WorkbenchService
        from .store import WorkbenchStore

        assert self.data_dir is not None
        db_path = self.data_dir / "workbench.db"
        legacy_source = self.data_dir / "conversations.json"
        if legacy_source.exists():
            # §5.3：迁移一次完成；失败如实退出（EXIT_MIGRATION），不当空历史。
            migration_store = WorkbenchStore(db_path)
            try:
                run_json_migration(
                    migration_store, legacy_source, lock=self.lock
                )
            except WorkbenchError as error:
                self._fail("旧会话导入失败：{}".format(error.message))
                return EXIT_MIGRATION
            finally:
                migration_store.close()

        dialog_runner = self._dialog_runner
        if dialog_runner is None:
            # 最小隐藏 Tk root：native picker 与事件循环共用（§6.4）。
            try:
                import tkinter as tk

                root = tk.Tk()
                root.withdraw()
            except Exception as error:
                self._fail("无法初始化 Tk（native picker 不可用）：{}".format(error))
                return EXIT_ERROR
            self._root = root
            dialog_runner = make_tk_dialog_runner(root)

        launch_session = new_id()
        self.com_broker = ComExtractionBroker()
        self.scheduler = DesktopRequestScheduler(max_concurrent=3)
        self.secret_store = DpapiSecretStore(self.data_dir)
        # service 装配晚于工厂：闭包延迟取用（首次 run 发生在 open 之后）。
        cell: dict = {}

        def conversations_reader() -> Any:
            return cell["service"].conversations

        def settings_reader() -> Any:
            return cell["service"].settings

        service = WorkbenchService.open(
            db_path,
            launch_session=launch_session,
            client_factory=make_client_factory(
                settings_reader=settings_reader,
                secret_store=self.secret_store,
            ),
            registry_factory=make_registry_factory(
                com_broker=self.com_broker,
                conversations_reader=conversations_reader,
            ),
            scheduler_factory=lambda: self.scheduler,
            hooks_factory=make_hooks_factory(self.com_broker),
            dialog_runner=dialog_runner,
            secret_store=self.secret_store,
        )
        cell["service"] = service
        self.service = service

        try:
            return self._serve(launch_session)
        finally:
            self._teardown()

    def _serve(self, launch_session: str) -> int:
        """socket/uvicorn/浏览器/picker loop；返回退出码。"""

        import uvicorn

        from .api.app import create_app
        from .api.auth import BootstrapAuth

        assert self.service is not None
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
            port = int(sock.getsockname()[1])
        except OSError as error:
            sock.close()
            self._fail("无法绑定本地回环端口：{}".format(error))
            return EXIT_ERROR

        auth = BootstrapAuth(launch_session=launch_session)
        expected_host = "127.0.0.1:{port}".format(port=port)
        service_origin = "http://{host}".format(host=expected_host)
        app = create_app(
            service=self.service,
            auth=auth,
            expected_host=expected_host,
            service_origin=service_origin,
            reveal_adapter=_os_reveal,
            assets_root=self.assets_root,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app, log_level="warning", access_log=False, lifespan="off"
            )
        )
        self.server = server
        self.port = port
        thread = threading.Thread(
            target=server.run,
            args=([sock],),
            name="lvagent-workbench-http",
            daemon=True,
        )
        self.server_thread = thread
        thread.start()

        deadline = time.monotonic() + SERVER_START_TIMEOUT_SECONDS
        while not server.started and thread.is_alive():
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if not server.started:
            try:
                sock.close()  # 幂等：uvicorn 启动失败路径可能已关闭
            except OSError:
                pass
            self._fail(
                "HTTP 服务未能在 {} 秒内就绪".format(SERVER_START_TIMEOUT_SECONDS)
            )
            return EXIT_ERROR

        opener = self._browser_opener
        if opener is None:
            import webbrowser

            opener = webbrowser.open
        url = auth.bootstrap_url(port)
        opened = False
        try:
            opened = bool(opener(url))
        except Exception:
            opened = False
        if not opened:
            # 打不开浏览器不阻塞工作台：URL 落 stderr 供手动访问。
            print("工作台已启动：{}".format(url), file=self._stderr)

        return self._picker_loop()

    def _picker_loop(self) -> int:
        """主线程 picker/Tk 事件循环；退出条件：engine 关闭或 HTTP 请求退出。"""

        assert self.service is not None and self.server is not None
        root = self._root
        update = root.update if root is not None else None
        try:
            while (
                not self.service.engine.closed and not self.server.should_exit
            ):
                self.service.serve_picker_one(timeout_seconds=PICKER_POLL_SECONDS)
                if callable(update):
                    update()
        except KeyboardInterrupt:
            pass  # Ctrl+C：走 _teardown 的统一退出顺序
        return EXIT_OK

    # -- 退出 ---------------------------------------------------------------

    def _teardown(self) -> None:
        """§6.4 逐层关闭：engine/审批/picker → HTTP → scheduler → broker → store。"""

        if self.service is not None and not self.service.engine.closed:
            self.service.shutdown(wait_timeout=ENGINE_SHUTDOWN_WAIT_SECONDS)
        if self.server is not None:
            self.server.should_exit = True
        thread = self.server_thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=SERVER_STOP_TIMEOUT_SECONDS)
        if self.scheduler is not None:
            try:
                self.scheduler.close(wait=True)
            except Exception:
                pass
        if self.com_broker is not None:
            try:
                self.com_broker.close(wait=False, cancel_pending=True)
            except Exception:
                pass
        if self.service is not None:
            try:
                self.service.close()
            except Exception:
                pass
        if self._root is not None:
            try:
                self._root.destroy()
            except Exception:
                pass

    def _fail(self, message: str) -> None:
        print("LV Agent 工作台启动失败：{}".format(message), file=self._stderr)


def _os_reveal(path: str) -> None:
    os.startfile(path)  # noqa: S606 - 打开本地产物目录是显式用户动作


def main() -> None:
    launcher = WorkbenchLauncher()
    code = launcher.start()
    if code != EXIT_OK:
        sys.exit(code)


if __name__ == "__main__":
    main()
