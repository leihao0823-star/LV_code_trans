const { app, BrowserWindow, dialog, ipcMain, Menu, session } = require('electron');
const { spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const READY_PREFIX = 'LVAGENT_READY ';
const FAILURE_PREFIX = 'LVAGENT_FAILURE ';
const MAX_LINE = 8192;
const themes = new Set(['system', 'light', 'dark']);
let backend = null;
let window = null;
let expectedOrigin = null;
let closing = false;
let ready = false;
let workbenchSession = null;
let failureMessage = '';

function backendPath() {
  if (!app.isPackaged && process.env.LV_AGENT_BACKEND_EXE) {
    return path.resolve(process.env.LV_AGENT_BACKEND_EXE);
  }
  return path.join(process.resourcesPath, 'backend', 'LVAgent', 'LVAgent.exe');
}

function backendArguments() {
  if (app.isPackaged || !process.env.LV_AGENT_BACKEND_ARGS) return [];
  const args = JSON.parse(process.env.LV_AGENT_BACKEND_ARGS);
  if (!Array.isArray(args) || args.some((value) => typeof value !== 'string')) {
    throw new Error('Invalid development backend arguments');
  }
  return args;
}

function parseReadyUrl(value) {
  const url = new URL(value);
  if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' ||
      !url.port || !/^#bootstrap=[A-Za-z0-9_-]+$/.test(url.hash)) {
    throw new Error('Invalid backend readiness URL');
  }
  return url;
}

function showFailure(message, title = 'LV Agent 启动失败') {
  dialog.showErrorBox(title, message);
  app.quit();
}

function isWorkbenchFrame(event) {
  const contents = window?.webContents;
  return Boolean(contents && event.sender === contents && event.senderFrame &&
    event.senderFrame === contents.mainFrame && new URL(event.senderFrame.url).origin === expectedOrigin);
}

function readTheme() {
  const filename = path.join(app.getPath('userData'), 'workbench-theme');
  const metadata = fs.lstatSync(filename);
  if (!metadata.isFile() || metadata.size > 8) return null;
  const theme = fs.readFileSync(filename, 'utf8').trim();
  return themes.has(theme) ? theme : null;
}

function writeTheme(theme) {
  const filename = path.join(app.getPath('userData'), 'workbench-theme');
  const temporary = filename + '.' + randomUUID() + '.tmp';
  fs.writeFileSync(temporary, theme + '\n', { encoding: 'utf8', flag: 'wx', flush: true });
  try {
    fs.renameSync(temporary, filename);
  } finally {
    fs.rmSync(temporary, { force: true });
  }
}

function registerThemeHandlers() {
  ipcMain.on('lvagent:theme:read', (event) => {
    let theme = null;
    try {
      if (isWorkbenchFrame(event)) theme = readTheme();
    } catch (_) {
      // Missing or unreadable preferences fall back to the renderer defaults.
    }
    event.returnValue = theme;
  });
  ipcMain.on('lvagent:theme:write', (event, theme) => {
    let saved = false;
    try {
      if (isWorkbenchFrame(event) && themes.has(theme)) {
        writeTheme(theme);
        saved = true;
      }
    } catch (_) {
      // The renderer retains the selection for this launch if storage is unavailable.
    }
    event.returnValue = saved;
  });
}

function createWindow(url) {
  expectedOrigin = url.origin;
  window = new BrowserWindow({
    width: 1280,
    height: 840,
    minWidth: 900,
    minHeight: 620,
    title: 'LV Agent 工作台',
    icon: path.join(__dirname, 'icon.ico'),
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      session: workbenchSession,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  window.webContents.on('will-navigate', (event, destination) => {
    try {
      if (new URL(destination).origin === expectedOrigin) return;
    } catch (_) {
      // Reject malformed navigation below.
    }
    event.preventDefault();
  });
  window.once('ready-to-show', () => window.show());
  window.on('close', (event) => {
    if (!backend || backend.exitCode !== null || closing) return;
    event.preventDefault();
    closing = true;
    backend.stdin.write('SHUTDOWN\n');
  });
  window.loadURL(url.toString()).catch(() => {
    if (!closing) showFailure('无法加载应用内工作台界面。');
  });
}

function handleLine(line) {
  if (line.startsWith(FAILURE_PREFIX)) {
    try {
      const value = JSON.parse(line.slice(FAILURE_PREFIX.length));
      if (typeof value.message === 'string' && value.message.length <= 512 &&
          !/[\r\n\x00-\x1f]/.test(value.message)) failureMessage = value.message;
    } catch (_) {
      // Only the bounded public failure protocol is eligible for display.
    }
  } else if (line.startsWith(READY_PREFIX) && !ready) {
    try {
      const url = parseReadyUrl(line.slice(READY_PREFIX.length));
      ready = true;
      createWindow(url);
    } catch (_) {
      showFailure('后台返回的启动地址无效。');
    }
  } else if (line === 'LVAGENT_BUSY' && closing) {
    closing = false;
    dialog.showMessageBox(window, {
      type: 'info',
      title: '仍有运行中的任务',
      message: '请先等待任务完成或在工作台中取消，再关闭窗口。',
      buttons: ['确定'],
    });
  }
}

function startBackend() {
  fs.mkdirSync(app.getPath('userData'), { recursive: true });
  backend = spawn(backendPath(), backendArguments(), {
    cwd: app.getPath('userData'),
    windowsHide: true,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  let pending = '';
  backend.stdout.setEncoding('utf8');
  backend.stdout.on('data', (chunk) => {
    pending += chunk;
    if (pending.length > MAX_LINE && !pending.includes('\n')) {
      showFailure('后台启动消息超过长度限制。');
      return;
    }
    while (pending.includes('\n')) {
      const index = pending.indexOf('\n');
      handleLine(pending.slice(0, index).trim());
      pending = pending.slice(index + 1);
    }
  });
  backend.stderr.resume();
  backend.on('error', () => showFailure('无法启动打包的 Python 后台。'));
  backend.on('exit', (code) => {
    backend = null;
    if (window && !window.isDestroyed()) window.destroy();
    if (!ready || code !== 0) {
      const title = !ready ? 'LV Agent 启动失败' : closing ? 'LV Agent 退出未完成' : 'LV Agent 运行中断';
      const message = failureMessage || (closing ? '后台退出时未能完成资源清理。' : '后台进程已退出。');
      showFailure(message + '\n退出码：' + String(code), title);
    } else {
      app.quit();
    }
  });
}

if (!app.isPackaged && process.env.LV_AGENT_DEV_USER_DATA) {
  app.setPath('userData', path.resolve(process.env.LV_AGENT_DEV_USER_DATA));
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  registerThemeHandlers();
  app.on('second-instance', () => {
    if (window && !window.isDestroyed()) {
      if (window.isMinimized()) window.restore();
      window.focus();
    }
  });
  app.whenReady().then(() => {
    Menu.setApplicationMenu(null);
    workbenchSession = session.fromPartition('lvagent-workbench', { cache: false });
    workbenchSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    startBackend();
  });
  app.on('window-all-closed', () => app.quit());
}
