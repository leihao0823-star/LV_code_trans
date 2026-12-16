"""Offline desktop exe configuration and local startup failure contracts."""
from __future__ import annotations

import io
import os
import json
from pathlib import Path
import runpy
import sys
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.integration

# These contracts never start HTTP; dependency errors are part of the subject.

from lv_trans.workbench import launcher as launcher_mod
from lv_trans.workbench.locking import SingleInstanceLock


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "profile"))


def _quiet_runtime(monkeypatch):
    monkeypatch.setattr("lv_trans.desktop_runtime.desktop_runtime_problem", lambda: "")
    monkeypatch.setattr(launcher_mod, "web_runtime_problem", lambda: "")


def _assets_dir(tmp_path):
    path = tmp_path / "assets"
    path.mkdir()
    (path / "index.html").write_text("fixture", encoding="utf-8")
    return path


def _assert_launcher_released(launcher):
    assert launcher.scheduler is None and launcher.server_thread is None
    lock = SingleInstanceLock(launcher.data_dir / "workbench.lock")
    assert lock.acquire()
    lock.release()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required for the Electron host contract")
@pytest.mark.parametrize("packaged", [False, True])
def test_electron_uses_one_memory_session_for_the_window_and_permission_policy(tmp_path, packaged):
    program = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');
const path = require('node:path');
const source = fs.readFileSync(process.argv[1], 'utf8');
let selected, options, permission, preferences, backendArgs, userData, contents;
const packaged = process.argv[3] === 'true';
const memory = { setPermissionRequestHandler(callback) { permission = callback; } };
const sessions = { fromPartition(name, values) { selected = name; options = values; return memory; } };
Object.defineProperty(sessions, 'defaultSession', { get() { throw new Error('persistent default session used'); } });
const app = new EventEmitter(), ipcMain = new EventEmitter();
Object.assign(app, { requestSingleInstanceLock: () => true, whenReady: () => Promise.resolve(),
  getPath: () => process.argv[2], isPackaged: packaged,
  setPath(name, value) { assert.equal(name, 'userData'); userData = value; } });
const child = new EventEmitter();
child.stdout = new EventEmitter(); child.stdout.setEncoding = () => {};
child.stderr = { resume() {} }; child.stdin = { write() {} };
class Window extends EventEmitter {
  constructor(values) { super(); preferences = values.webPreferences;
    this.webContents = contents = new EventEmitter();
    contents.setWindowOpenHandler = () => {};
    contents.mainFrame = { url: 'http://127.0.0.1:8312/' }; }
  loadURL() { return Promise.resolve(); }
}
const electron = { app, ipcMain, session: sessions, BrowserWindow: Window, Menu: { setApplicationMenu() {} }, dialog: {} };
const dependencies = { electron, 'node:child_process': { spawn: (_exe, args) => { backendArgs = args; return child; } },
  'node:crypto': require('node:crypto'), 'node:fs': fs, 'node:path': path };
vm.runInNewContext(source, { require: (name) => dependencies[name],
  process: { env: { LV_AGENT_BACKEND_EXE: '/owned/python.exe',
    LV_AGENT_BACKEND_ARGS: '["-B","-m","lv_trans.saved_graph.saved_graph_app"]',
    LV_AGENT_DEV_USER_DATA: process.argv[2] }, resourcesPath: '/owned/resources' },
  __dirname: '/owned/app', URL });
(async () => {
  await Promise.resolve();
  assert.equal(JSON.stringify(backendArgs), packaged ? '[]' : '["-B","-m","lv_trans.saved_graph.saved_graph_app"]');
  assert.equal(userData, packaged ? undefined : path.resolve(process.argv[2]));
  child.stdout.emit('data', 'LVAGENT_READY http://127.0.0.1:8312/#bootstrap=synthetic_nonce\n');
  assert.equal(selected, 'lvagent-workbench');
  assert.equal(selected.startsWith('persist:'), false);
  assert.equal(options.cache, false);
  assert.equal(preferences.session, memory);
  assert.equal(preferences.sandbox, true);
  assert.equal(preferences.nodeIntegration, false);
  assert.equal(preferences.preload, path.join('/owned/app', 'preload.cjs'));
  const send = (operation, frame = contents.mainFrame, value) => {
    const event = { sender: contents, senderFrame: frame };
    let replies = 0, returned;
    Object.defineProperty(event, 'returnValue', { set(value) {
      assert.equal(replies++, 0, 'sendSync must reply only once');
      returned = value;
    } });
    ipcMain.emit('lvagent:theme:' + operation, event, value);
    assert.equal(replies, 1);
    return returned;
  };
  assert.equal(send('read'), null);
  assert.equal(send('write', contents.mainFrame, '/arbitrary/path'), false);
  assert.equal(send('write', { url: contents.mainFrame.url }, 'light'), false);
  assert.equal(send('write', contents.mainFrame, 'dark'), true);
  assert.equal(fs.readFileSync(path.join(process.argv[2], 'workbench-theme'), 'utf8'), 'dark\n');
  assert.equal(send('read'), 'dark');
  contents.mainFrame.url = 'http://127.0.0.1:8313/';
  assert.equal(send('read'), null);
  assert.equal(send('write', contents.mainFrame, 'light'), false);
  contents.mainFrame.url = 'http://127.0.0.1:8312/';
  assert.equal(send('read'), 'dark');
  assert.equal(send('write', contents.mainFrame, 'system'), true);
  assert.equal(send('read'), 'system');
  let allowed = true; permission(null, 'clipboard-read', (value) => { allowed = value; });
  assert.equal(allowed, false);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([shutil.which("node"), "-e", program,
        str(Path(__file__).resolve().parents[1] / "desktop/main.cjs"), str(tmp_path), str(packaged).lower()],
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_launcher_places_tool_artifacts_in_user_data_dir(tmp_path, monkeypatch):
    from lv_trans.workbench import production

    _quiet_runtime(monkeypatch)
    data_dir = tmp_path / "data"
    observed = []
    original = production.make_registry_factory

    def capture_factory(**kwargs):
        observed.append(kwargs["output_root"])
        return original(**kwargs)

    monkeypatch.setattr(production, "make_registry_factory", capture_factory)
    launcher = launcher_mod.WorkbenchLauncher(
        data_dir=data_dir,
        assets_root=str(_assets_dir(tmp_path)),
        dialog_runner=lambda _request: None,
    )
    monkeypatch.setattr(launcher, "_serve", lambda _session: launcher_mod.EXIT_OK)

    assert launcher.start() == launcher_mod.EXIT_OK
    assert observed == [data_dir / "artifacts"]
    lock = SingleInstanceLock(data_dir / "workbench.lock")
    assert lock.acquire()
    lock.release()


def test_frozen_assets_and_dependency_diagnostic_do_not_use_source_tree(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv(launcher_mod.ASSETS_ENV, raising=False)
    candidates = launcher_mod._assets_candidates()
    assert len(candidates) == 1 and candidates[0].name == "webassets"
    monkeypatch.setattr(launcher_mod.importlib.util, "find_spec", lambda name: None)
    assert "发行包" in launcher_mod.web_runtime_problem()
    assert "pip install" not in launcher_mod.web_runtime_problem()
    from lv_trans import desktop_runtime
    monkeypatch.setattr(desktop_runtime.labview_bitness, "labview_com_bitness_problem", lambda: "")
    monkeypatch.setattr(desktop_runtime, "missing_desktop_modules", lambda: ["pythoncom"])
    assert "发行包" in desktop_runtime.desktop_runtime_problem()
    assert "pip install" not in desktop_runtime.desktop_runtime_problem()


@pytest.mark.parametrize("override", [None, "64"])
@pytest.mark.parametrize("frozen", [False, True])
def test_entry_bitness_preserves_source_default_and_explicit_selection(monkeypatch, override, frozen):
    import struct
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    if override is None:
        monkeypatch.delenv("LV_TRANS_LABVIEW_BITNESS", raising=False)
    else:
        monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", override)
    observed = []
    monkeypatch.setattr(launcher_mod, "main", lambda: observed.append(
        launcher_mod.os.environ.get("LV_TRANS_LABVIEW_BITNESS")))
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/run_desktop_agent.py"),
                   run_name="__main__")
    assert observed == [override or (str(struct.calcsize("P") * 8) if frozen else None)]


def test_desktop_exe_plan_includes_runtime_resources_without_user_data(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/build_desktop_agent_exe.py"
    module = runpy.run_path(str(script))
    arguments = module["build_arguments"](tmp_path, tmp_path / "output" / "build")
    data = [arguments[i + 1] for i, arg in enumerate(arguments) if arg == "--add-data"]
    assert len(data) == len(module["DATA_DIRECTORIES"]) + len(module["VENDOR_NOTICES"])
    assert any("lv_trans/_vendor/lvkit/data" in value.replace("\\", "/") for value in data)
    assert not any("lv_trans_worker_sources.zip" in value for value in data)
    assert arguments[arguments.index("--collect-submodules") + 1] == "lv_trans._vendor.lvkit"
    assert all(any(relative in value.replace("\\", "/") for value in data)
               for relative in module["DATA_DIRECTORIES"])
    assert "--onedir" in arguments and "--console" in arguments
    hidden = [arguments[i + 1] for i, arg in enumerate(arguments) if arg == "--hidden-import"]
    assert all(name in hidden for name in (
        "pythoncom", "win32gui", "win32con", "win32com.shell.shell", "win32com.shell.shellcon"))
    assert "--noconfirm" not in arguments
    assert not any(name in " ".join(data) for name in ("config", "settings.json", "workbench.db", "sdk"))
    output = module["prepare_output"](tmp_path, tmp_path / "output" / "build")
    marker = output / "user-report.txt"
    marker.write_text("retain", encoding="utf-8")
    with pytest.raises(FileExistsError):
        module["prepare_output"](tmp_path, output)
    with pytest.raises(ValueError):
        module["prepare_output"](tmp_path, tmp_path / "outside")
    assert marker.read_text(encoding="utf-8") == "retain"


def test_electron_backend_plan_uses_packaged_service_entry(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/build_desktop_agent_exe.py"
    module = runpy.run_path(str(script))
    arguments = module["build_arguments"](
        tmp_path, tmp_path / "output" / "build", electron_backend=True
    )
    assert Path(arguments[0]).name == "run_electron_backend.py"
    assert "--onedir" in arguments and "--console" in arguments
    assert any("webassets" in value for value in arguments)


def test_electron_stop_waits_for_active_run_then_exits(monkeypatch):
    import threading
    from types import SimpleNamespace

    stop_requested = threading.Event()
    stop_requested.set()
    active = ["running-request"]
    busy = []
    picker_calls = []

    def serve_picker_one(*, timeout_seconds):
        picker_calls.append(timeout_seconds)
        active.clear()
        stop_requested.set()

    engine = SimpleNamespace(closed=False, active_request_ids=lambda: tuple(active))
    service = SimpleNamespace(engine=engine, serve_picker_one=serve_picker_one)
    launcher = launcher_mod.WorkbenchLauncher(
        stop_requested=stop_requested, stop_busy=lambda: busy.append(True)
    )
    launcher.service = service
    launcher.server = SimpleNamespace(should_exit=False)
    launcher.server_thread = SimpleNamespace(is_alive=lambda: True)

    assert launcher._picker_loop() == launcher_mod.EXIT_OK
    assert busy == [True]
    assert picker_calls == [launcher_mod.PICKER_POLL_SECONDS]


def test_desktop_exe_plan_only_does_not_import_bundler(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts/build_desktop_agent_exe.py"
    module = runpy.run_path(str(script))
    root = tmp_path / "source"
    for relative in ("scripts/run_desktop_agent.py", "lv_trans/workbench/webassets/index.html",
                     "lv_trans/agent/resources/vi-inspection.txt",
                     "lv_trans/extraction/schemas/vi_graph_v0_1.schema.json"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    monkeypatch.setitem(module["main"].__globals__, "ROOT", root)
    monkeypatch.setitem(sys.modules, "PyInstaller", None)
    output = root / "output" / "plan"
    assert module["main"](["--out", str(output), "--plan-only"]) == 0
    plan = json.loads((output / "plan.json").read_text(encoding="utf-8"))
    assert plan["target_bitness"] == 64 and plan["status"] == "prepared_only"
    assert plan["built"] is False and plan["installed_verified"] is False
    assert not (output / "dist").exists()


@pytest.mark.parametrize("layout", ["_internal", "legacy"])
def test_desktop_bundle_receipt_requires_exe_and_packaged_resources(tmp_path, layout):
    import hashlib
    script = Path(__file__).resolve().parents[1] / "scripts/build_desktop_agent_exe.py"
    module = runpy.run_path(str(script))
    output = tmp_path / "build"
    distribution = output / "dist" / "LVAgent"
    data_root = distribution / "_internal" if layout == "_internal" else distribution
    data_root.mkdir(parents=True)
    with pytest.raises(ValueError, match="executable missing"):
        module["verify_bundle"](output)
    executable = distribution / "LVAgent.exe"
    executable.write_bytes(b"fixture exe")
    with pytest.raises(ValueError, match="resources missing"):
        module["verify_bundle"](output)
    for relative in module["REQUIRED_BUNDLE_FILES"]:
        path = data_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    receipt = module["verify_bundle"](output)
    assert receipt["status"] == "bundle_files_verified"
    assert receipt["built"] is True and receipt["installed_verified"] is False
    assert receipt["executable"] == "dist/LVAgent/LVAgent.exe"
    assert receipt["executable_sha256"] == hashlib.sha256(b"fixture exe").hexdigest()
    assert receipt["resources"] == list(module["REQUIRED_BUNDLE_FILES"])
    assert receipt["user_data_embedded"] is False
    for name in ("workbench.db", "conversations.json", "settings.json", "secrets.json", "workbench-chat-test.bin"):
        private = data_root / name
        private.write_bytes(b'private fixture')
        with pytest.raises(ValueError, match="user data must not be embedded"):
            module["verify_bundle"](output)
        private.unlink()


def test_launcher_failure_protocol_never_forwards_exception_details():
    public, stderr = [], io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(stderr=stderr, failure_reporter=public.append)
    launcher._fail('private-key-and-provider-body', public_message='退出时未能释放后台组件。')
    assert public == ['退出时未能释放后台组件。']
    assert 'private-key-and-provider-body' in stderr.getvalue()
    launcher._failure_reporter = lambda message: (_ for _ in ()).throw(RuntimeError('report failed'))
    launcher._fail('original failure')  # Reporting cannot replace the original exit.


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required for the Electron host contract")
def test_electron_distinguishes_startup_running_and_shutdown_failure(tmp_path):
    program = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const { EventEmitter } = require('node:events'), path = require('node:path');
const source = fs.readFileSync(process.argv[1], 'utf8');
async function check(started, closing, title) {
  const app = new EventEmitter(), child = new EventEmitter(), errors = [];
  Object.assign(app, { requestSingleInstanceLock: () => true, whenReady: () => Promise.resolve(),
    getPath: () => '/isolated', isPackaged: true, quit() {} });
  child.stdout = new EventEmitter(); child.stdout.setEncoding = () => {}; child.exitCode = null;
  child.exitCode = null;
  child.stderr = { resume() {} }; child.stdin = { write(value) { assert.equal(value, 'SHUTDOWN\n'); } };
  let window;
  class Window extends EventEmitter {
    constructor() { super(); window = this; this.webContents = new EventEmitter(); this.webContents.setWindowOpenHandler = () => {}; }
    loadURL() { return Promise.resolve(); } isDestroyed() { return false; } destroy() {}
  }
  const dependencies = { electron: { app, ipcMain: new EventEmitter(), BrowserWindow: Window, Menu: { setApplicationMenu() {} },
    session: { fromPartition() { return { setPermissionRequestHandler() {} }; } },
    dialog: { showErrorBox(title, message) { errors.push([title, message]); } } },
    'node:child_process': { spawn: () => child }, 'node:crypto': require('node:crypto'),
    'node:fs': { mkdirSync() {} }, 'node:path': path };
  vm.runInNewContext(source, { require: (name) => dependencies[name], process: { env: {}, resourcesPath: '/resources' },
    __dirname: '/app', URL });
  await Promise.resolve();
  if (started) child.stdout.emit('data', 'LVAGENT_READY http://127.0.0.1:8312/#bootstrap=synthetic_nonce\n');
  if (closing) window.emit('close', { preventDefault() {} });
  child.stdout.emit('data', 'LVAGENT_FAILURE '+JSON.stringify({message:'Safe cleanup failure'})+'\n');
  child.stdout.emit('data', 'LVAGENT_FAILURE {invalid}\n');
  child.emit('exit', 2);
  assert.deepEqual(errors, [[title, 'Safe cleanup failure\n退出码：2']]);
}
(async () => {
  await check(false, false, 'LV Agent 启动失败');
  await check(true, false, 'LV Agent 运行中断');
  await check(true, true, 'LV Agent 退出未完成');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    result = subprocess.run([shutil.which("node"), "-e", program,
        str(Path(__file__).resolve().parents[1] / "desktop/main.cjs")], capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("failure", [OSError("database unavailable"), ValueError("invalid schema")])
def test_migration_open_failure_preserves_history_and_releases_lock(tmp_path, monkeypatch, failure):
    from lv_trans.workbench import store as store_mod
    _quiet_runtime(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    legacy = data_dir / "conversations.json"
    legacy.write_bytes(b"original history")
    database = data_dir / "workbench.db"
    database.write_bytes(b"original database")
    def fail_open(path):
        assert path == database
        raise failure
    monkeypatch.setattr(store_mod, "WorkbenchStore", fail_open)
    err = io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(
        data_dir=data_dir, assets_root=str(_assets_dir(tmp_path)), stderr=err)
    assert launcher.start() == launcher_mod.EXIT_MIGRATION
    assert "旧会话导入失败" in err.getvalue()
    assert launcher.service is None and launcher.com_broker is None
    assert legacy.read_bytes() == b"original history"
    assert database.read_bytes() == b"original database"
    _assert_launcher_released(launcher)


@pytest.mark.parametrize("failure", [None, "serve", "close"])
def test_windows_http_loop_is_thread_owned_and_reports_failures(monkeypatch, failure):
    import asyncio
    from types import SimpleNamespace
    observed = []
    class Loop:
        def run_until_complete(self, operation):
            observed.append(operation)
            if operation == failure:
                raise RuntimeError("HTTP failure")

        def shutdown_asyncgens(self):
            return "asyncgens"

        def shutdown_default_executor(self):
            return "executor"

        def close(self):
            observed.append("close")
            if failure == "close":
                raise ValueError("set_wakeup_fd only works in main thread")

    loop = Loop()
    policy = asyncio.get_event_loop_policy()
    monkeypatch.setattr(launcher_mod.sys, "platform", "win32")
    monkeypatch.setattr(asyncio, "SelectorEventLoop", lambda: loop)
    monkeypatch.setattr(asyncio, "set_event_loop", lambda value: observed.append(value))
    monkeypatch.setattr(asyncio, "all_tasks", lambda value: set())
    sock = object()
    def serve(*, sockets):
        assert sockets == [sock]
        return "serve"
    server = SimpleNamespace(serve=serve, should_exit=False)
    err = io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(stderr=err)
    launcher._run_http_server(server, sock)
    assert observed == [loop, "serve", "asyncgens", "executor", None, "close"]
    assert asyncio.get_event_loop_policy() is policy
    assert launcher._cleanup_failed is (failure is not None)
    assert server.should_exit is (failure is not None)
    assert ("HTTP 服务线程失败" in err.getvalue()) is (failure is not None)


def test_http_worker_system_exit_is_not_reported_as_success(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(launcher_mod.sys, "platform", "linux")
    def failed_run(sockets):
        raise SystemExit(1)
    server = SimpleNamespace(run=failed_run, should_exit=False)
    err = io.StringIO()
    launcher = launcher_mod.WorkbenchLauncher(stderr=err)
    launcher._run_http_server(server, object())
    assert launcher._cleanup_failed and server.should_exit
    assert "SystemExit: 1" in err.getvalue()


def test_host_parser_distribution_includes_tables_and_licenses(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/build_desktop_agent_exe.py"
    module = runpy.run_path(str(script))
    arguments = module["build_arguments"](tmp_path, tmp_path / "build")
    data = [arguments[index + 1] for index, flag in enumerate(arguments) if flag == "--add-data"]
    added = [item.split(os.pathsep, 1)[0] for item in data]
    for relative in module["VENDOR_NOTICES"]:
        assert str(tmp_path / relative) in added
    assert str(tmp_path / "lv_trans/_vendor/lvkit/data") in added
    assert all("config" not in name and not name.endswith(".zip") for name in added)


def test_desktop_build_collects_primitive_handlers_without_importing_them(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/build_desktop_agent_exe.py"
    module = runpy.run_path(str(script))
    ops = tmp_path / "lv_trans/_vendor/lvkit/codegen/nodes/ops"
    ops.mkdir(parents=True)
    (ops / "divide.py").write_text("raise RuntimeError('build must not import this')", encoding="utf-8")
    (ops / "_shared.py").write_text("", encoding="utf-8")
    arguments = module["build_arguments"](tmp_path, tmp_path / "build")
    hidden = [arguments[i + 1] for i, flag in enumerate(arguments) if flag == "--hidden-import"]
    assert "lv_trans._vendor.lvkit.codegen.nodes.ops.divide" in hidden
    assert "lv_trans._vendor.lvkit.codegen.nodes.ops._shared" not in hidden
