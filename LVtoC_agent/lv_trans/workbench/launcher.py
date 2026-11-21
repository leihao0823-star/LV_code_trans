"""D5 launcher：新工作台进程入口（设计 §6.4/§10.3/§11.5）。

启动顺序：解释器位数/依赖/本地 SPA assets 检查 → 单实例锁（D1 locking）→
验证/迁移 DB（真实 %APPDATA% 迁移须单独授权；测试一律注入临时数据目录）→
构造服务/broker（生产接线见 production.py）→ 预绑定 127.0.0.1:0 socket、
后台线程跑 uvicorn → Windows native picker loop → ready 后开浏览器
``/#bootstrap=<nonce>``。

退出顺序：停新命令 → 拒审批/picker → 取消或等 active run → flush → 逐层
close（engine → HTTP → scheduler join → broker → store → picker STA）→ 释放锁。
浏览器关闭不触发退出；退出由 POST /lifecycle/shutdown 或 Ctrl+C 触发。

fastapi/uvicorn/Windows picker 只在运行路径上导入：本模块顶层仅依赖 workbench 核心包，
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
    if not getattr(sys, "frozen", False):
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
    if getattr(sys, "frozen", False):
        return "应用发行包缺少运行组件（{}）；请重新构建或更换完整发行包。".format(
            "、".join(missing)
        )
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
        stop_requested: Optional[threading.Event] = None,
        stop_is_final: Optional[threading.Event] = None,
        stop_busy: Optional[Callable[[], None]] = None,
        failure_reporter: Optional[Callable[[str], None]] = None,
        service_factory: Optional[Callable[..., Any]] = None,
        stderr: Any = None,
    ) -> None:
        self._data_dir_override = data_dir
        self._assets_override = assets_root
        self._dialog_runner = dialog_runner
        self._browser_opener = browser_opener
        self._stop_requested = stop_requested
        self._stop_is_final = stop_is_final
        self._stop_busy = stop_busy
        self._failure_reporter = failure_reporter
        self._service_factory = service_factory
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
        self._picker_runtime: Any = None
        self._socket: Optional[socket.socket] = None
        self._cleanup_failed = False
        self.storage = None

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
        from .json_migration import run_json_migration
        from .models import new_id
        from .production import (
            DpapiSecretStore,
            make_client_factory,
            make_hooks_factory,
            make_registry_factory,
        )
        from .service import WorkbenchService
        from .store import WorkbenchStore

        assert self.data_dir is not None
        db_path = self.data_dir / "workbench.db"
        legacy_source = self.data_dir / "conversations.json"
        code = EXIT_ERROR
        stage = "旧会话导入（请保留原始文件，检查数据目录与数据库）"
        try:
            if legacy_source.exists():
                # 打开数据库也可能失败；不得继续启动成空历史或泄漏异常。
                migration_store = None
                try:
                    migration_store = WorkbenchStore(db_path)
                    run_json_migration(migration_store, legacy_source, lock=self.lock)
                except Exception as error:
                    message = error.message if isinstance(error, WorkbenchError) else str(error)
                    self._fail("旧会话导入失败：{}".format(message))
                    return EXIT_MIGRATION
                finally:
                    if migration_store is not None:
                        migration_store.close()

            stage = "Windows native picker 初始化（请检查 pywin32 与主线程 STA apartment）"
            dialog_runner = self._dialog_runner
            if dialog_runner is None:
                from .windows_picker import WindowsDialogRunner

                self._picker_runtime = WindowsDialogRunner()
                dialog_runner = self._picker_runtime

            stage = "工作台服务装配（请检查数据目录权限与运行依赖）"
            launch_session = new_id()
            self.scheduler = DesktopRequestScheduler(max_concurrent=3)
            self.secret_store = DpapiSecretStore(self.data_dir)
            from .storage import ManagedStorage, default_storage_root, relocate_storage_root
            storage_root, previous_root = (relocate_storage_root(self.data_dir, self.lock)
                                           if self._data_dir_override is None
                                           else (default_storage_root(self.data_dir), None))
            self.storage = ManagedStorage(storage_root, previous_root=previous_root)
            # 工厂闭包只在 open 完成后的首次 run 取用 service。
            cell: dict = {}

            def conversations_reader() -> Any:
                return cell["service"].conversations

            def settings_reader() -> Any:
                return cell["service"].settings

            def select_library(stop_event):
                from .picker import LABVIEW_INSTALL_PURPOSE
                from .errors import WorkbenchError, WorkbenchErrorCode
                if stop_event.is_set():
                    return None
                try:
                    result = cell["service"].picker.request(
                        kind="folder", purpose=LABVIEW_INSTALL_PURPOSE, conversation_id="",
                        launch_session=launch_session, cancel_event=stop_event)
                except WorkbenchError as error:
                    if error.code in (WorkbenchErrorCode.picker_canceled, WorkbenchErrorCode.picker_closed):
                        return None
                    raise
                return None if stop_event.is_set() else result.canonical_path

            from ..saved_graph.saved_graph_budget import saved_graph_budget_profile
            self.service = (self._service_factory or WorkbenchService.open)(
                db_path,
                launch_session=launch_session,
                client_factory=make_client_factory(
                    settings_reader=settings_reader,
                    secret_store=self.secret_store,
                ),
                registry_factory=make_registry_factory(
                    com_broker=self.com_broker,
                    conversations_reader=conversations_reader,
                    output_root=self.data_dir / "artifacts",
                    storage=self.storage,
                    select_library=select_library,
                ),
                scheduler_factory=lambda: self.scheduler,
                hooks_factory=make_hooks_factory(None),
                dialog_runner=dialog_runner,
                secret_store=self.secret_store,
                storage=self.storage,
                finite_budget_profile=saved_graph_budget_profile(),
            )
            cell["service"] = self.service
            stage = "本地 HTTP 服务启动/运行（请检查 desktop-web 依赖与回环网络）"
            code = self._serve(launch_session)
        except KeyboardInterrupt:
            code = EXIT_OK
        except Exception as error:
            self._fail("{}失败：{}".format(stage, error),
                       public_message="{}失败。".format(stage.split("（")[0]))
        finally:
            self._teardown()
        return EXIT_ERROR if self._cleanup_failed else code

    def _serve(self, launch_session: str) -> int:
        """socket/uvicorn/浏览器/picker loop；返回退出码。"""

        import uvicorn

        from .api.app import create_app
        from .api.auth import BootstrapAuth

        assert self.service is not None
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket = sock  # app/config/server/thread 任一装配失败仍由 teardown 关闭。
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
            target=self._run_http_server,
            args=(server, sock),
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

    def _run_http_server(self, server: Any, sock: socket.socket) -> None:
        """Own the Windows HTTP loop in its thread; propagate teardown failures.

        Python 3.8.0's Proactor loop calls set_wakeup_fd on close even outside
        the main thread. A thread-local Selector loop serves our single socket
        without changing the process-wide policy or installing signal handlers.
        """
        import asyncio

        try:
            if sys.platform != "win32":
                server.run([sock])
                return
            loop = asyncio.SelectorEventLoop()
            try:
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(server.serve(sockets=[sock]))
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(
                            *pending, return_exceptions=True
                        ))
                        for task in pending:
                            if not task.cancelled() and task.exception() is not None:
                                self._cleanup_failed = True
                                self._fail("HTTP 异步任务关闭失败：{}".format(task.exception()),
                                           public_message="退出时未能释放本地服务任务。")
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    shutdown_executor = getattr(loop, "shutdown_default_executor", None)
                    if shutdown_executor is not None:
                        loop.run_until_complete(shutdown_executor())
            finally:
                try:
                    asyncio.set_event_loop(None)
                finally:
                    loop.close()
        except BaseException as error:
            # A worker exception must not become a successful launcher exit.
            self._cleanup_failed = True
            server.should_exit = True
            self._fail("HTTP 服务线程失败：{}: {}".format(type(error).__name__, error),
                       public_message="本地服务运行或退出时发生异常。")

    def _picker_loop(self) -> int:
        """owner thread 服务 picker 队列；原生模态对话框自行处理 Windows 消息。"""

        assert self.service is not None and self.server is not None
        try:
            while (
                not self.service.engine.closed and not self.server.should_exit
            ):
                if self._stop_requested is not None and self._stop_requested.is_set():
                    if not self.service.engine.active_request_ids():
                        return EXIT_OK
                    if self._stop_is_final is None or not self._stop_is_final.is_set():
                        self._stop_requested.clear()
                        if self._stop_busy is not None:
                            self._stop_busy()
                self.service.serve_picker_one(timeout_seconds=PICKER_POLL_SECONDS)
                if (
                    not self.service.engine.closed
                    and not self.server.should_exit
                    and self.server_thread is not None
                    and not self.server_thread.is_alive()
                ):
                    self._fail("HTTP 服务线程意外退出；请检查运行依赖后重新启动。")
                    return EXIT_ERROR
        except KeyboardInterrupt:
            pass  # Ctrl+C：走 _teardown 的统一退出顺序
        return EXIT_OK

    # -- 退出 ---------------------------------------------------------------

    def _teardown(self) -> None:
        """§6.4 逐层关闭：engine/审批/picker → HTTP → scheduler → broker → store。"""

        def cleanup(name: str, action: Callable[[], Any]) -> None:
            try:
                action()
            except Exception as error:
                self._cleanup_failed = True
                self._fail("关闭 {} 失败；请检查残留进程后重启：{}".format(name, error),
                           public_message="退出时未能释放后台组件（{}）。".format(name))

        if self.service is not None:
            cleanup("service", lambda: self.service.shutdown(
                wait_timeout=ENGINE_SHUTDOWN_WAIT_SECONDS
            ))
            # shutdown 中单个组件失败不能阻止等待 picker/事件流的调用方退出。
            cleanup("picker queue", self.service.picker.close)
            cleanup("event streams", self.service._hub.close_all)
        if self.server is not None:
            cleanup("HTTP stop", lambda: setattr(self.server, "should_exit", True))
        thread = self.server_thread
        if thread is not None and thread is not threading.current_thread():
            def join_http() -> None:
                if not thread.is_alive():
                    return
                thread.join(timeout=SERVER_STOP_TIMEOUT_SECONDS)
                if thread.is_alive():
                    self.server.force_exit = True
                    thread.join(timeout=SERVER_STOP_TIMEOUT_SECONDS)
                if thread.is_alive():
                    raise RuntimeError("HTTP 线程未退出")

            cleanup("HTTP thread", join_http)
        if self._socket is not None:
            cleanup("HTTP socket", self._socket.close)
        if self.scheduler is not None:
            cleanup("scheduler", lambda: self.scheduler.close(wait=True))
        if self.com_broker is not None:
            cleanup("COM broker", lambda: self.com_broker.close(
                wait=True, cancel_pending=True
            ))
        if self.storage is not None:
            cleanup("managed storage", self.storage.close)
        if self.service is not None:
            cleanup("service store", self.service.close)
            # close 可能在 shutdown 失败后未到达 store.close。
            cleanup("store", self.service._store.close)
        if self._picker_runtime is not None:
            cleanup("Windows picker STA", self._picker_runtime.close)

    def _fail(self, message: str, *, public_message: str = "本地后台未能完成操作，请检查运行环境。") -> None:
        print("LV Agent 工作台启动失败：{}".format(message), file=self._stderr)
        if self._failure_reporter is not None:
            try:
                self._failure_reporter(public_message)
            except Exception:
                pass  # Failure reporting cannot replace the original exit status.


def _os_reveal(path: str) -> None:
    os.startfile(path)  # noqa: S606 - 打开本地产物目录是显式用户动作


def main() -> None:
    launcher = WorkbenchLauncher()
    code = launcher.start()
    if code != EXIT_OK:
        sys.exit(code)


if __name__ == "__main__":
    main()
