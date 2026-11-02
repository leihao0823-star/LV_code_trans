/** Real installed-App fixture replay; all business data is synthetic. */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import http from "node:http";
import { spawn } from "node:child_process";

const { WebSocket } = globalThis;

const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const root = path.resolve(input.root);
const output = path.resolve(input.out);
const prepared = path.resolve(input.inputs ?? "");
const manifest = JSON.parse(fs.readFileSync(input.manifest, "utf8"));
const builds = JSON.parse(fs.readFileSync(path.join(prepared, "build-results.json"), "utf8"));
if (builds.exitCode !== 0 || builds.violations.length) throw new Error("unaccepted build inputs");
if (!input.runtime_root || !input.runtime_manifest) throw new Error("explicit frozen runtime required");
const sha = (value) => crypto.createHash("sha256").update(value).digest("hex");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const deadline = (promise, ms, label) => new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error(label)), ms);
  promise.then((value) => { clearTimeout(timer); resolve(value); }, (error) => { clearTimeout(timer); reject(error); });
});
const abort = () => fs.existsSync(path.join(output, "abort.signal"));
const memoryObservationVersion = "a16-handle-ex2-sequence-v2";
if (input.memory_observation_version !== memoryObservationVersion) throw new Error("memory observation implementation binding differs");
const report = { memoryObservationVersion, protocol: manifest.protocol, node: process.version, mode: input.mode, started: new Date().toISOString(), rounds: [], failures: [], performanceAccepted: false };
if (input.mode === "diagnostic") report.scope = "one frozen diagnostic round; not the complete smoke or performance matrix";
const write = (file, value) => fs.writeFileSync(file, JSON.stringify(value, null, 2) + "\n", { flag: "wx" });
const currentSource = JSON.parse(fs.readFileSync(input.source_manifest, "utf8"));
function observeKeyboardAndClipboard() {
  const { window, document, navigator, performance } = globalThis;
  window.__a16Copies = [];
  window.__a16CopyMode = "success";
  window.__a16KeyEvents = [];
  const record = (value) => { if (window.__a16KeyEvents.length < 512) window.__a16KeyEvents.push({ now: performance.now(), ...value }); };
  const identify = (element) => ({ tag: element?.tagName, label: element?.getAttribute?.("aria-label"), className: String(element?.className ?? ""), inert: Boolean(element?.closest?.("[inert]")) });
  for (const type of ["focusin", "focusout", "keydown", "keypress", "keyup", "click"]) {
    for (const capture of [true, false]) document.addEventListener(type, (event) => record({ type, capture, target: identify(event.target), key: event.key, code: event.code, trusted: event.isTrusted, defaultPrevented: event.defaultPrevented }), { capture, passive: true });
  }
  const writeText = (text) => {
    window.__a16Copies.push(text);
    record({ type: "clipboard-call", length: text.length, mode: window.__a16CopyMode });
    return window.__a16CopyMode === "deny" ? Promise.reject(new Error("synthetic clipboard denied")) : Promise.resolve().then(() => record({ type: "clipboard-resolved" }));
  };
  writeText.__a16Stub = true;
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
}
function observeSourceSelection(rawText) {
  const { document } = globalThis;
  const selection = globalThis.getSelection();
  const read = (element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    selection.removeAllRanges();
    selection.addRange(range);
    const style = globalThis.getComputedStyle(element);
    const bounds = range.getBoundingClientRect();
    let visibleAncestors = true;
    for (let parent = element; parent; parent = parent.parentElement) {
      const current = globalThis.getComputedStyle(parent);
      if (current.display === "none" || current.visibility !== "visible" || current.userSelect === "none" || parent.inert) visibleAncestors = false;
    }
    return {
      text: element.textContent, rangeText: range.toString(), cloneText: range.cloneContents().textContent,
      selectedText: selection.toString(),
      wholeRange: range.startContainer === element && range.startOffset === 0 && range.endContainer === element && range.endOffset === element.childNodes.length,
      wholeSelection: selection.rangeCount === 1 && !selection.isCollapsed && selection.anchorNode === element && selection.anchorOffset === 0 && selection.focusNode === element && selection.focusOffset === element.childNodes.length,
      childCount: element.childNodes.length, startOffset: range.startOffset, endOffset: range.endOffset,
      style: { whiteSpace: style.whiteSpace, userSelect: style.userSelect, display: style.display, visibility: style.visibility },
      hasLayout: bounds.width > 0 && bounds.height > 0, visibleAncestors,
    };
  };
  const targets = document.querySelectorAll(".wb-artifact-preview pre");
  if (targets.length !== 1) throw new Error("selection requires one exact preview pre");
  const target = read(targets[0]);
  const originalRange = selection.getRangeAt(0).cloneRange();
  const reference = document.createElement("pre");
  const code = document.createElement("code");
  code.textContent = rawText;
  reference.append(code);
  reference.dataset.a16SelectionReference = "plain-pre";
  document.body.append(reference);
  try {
    const plain = read(reference);
    const controls = ["alpha\nbeta\n", "alpha\nbeta", "alpha\nbeta\n\n", "alpha\r\nbeta\r\n"].map((text) => {
      code.textContent = text;
      return { expected: text, ...read(reference) };
    });
    return { target, reference: plain, controls };
  } finally {
    reference.remove();
    selection.removeAllRanges();
    selection.addRange(originalRange);
  }
}

function sourceSelectionChecks(selection, rawText, expectedSha256) {
  const complete = (value, text) => value.wholeRange && value.wholeSelection && value.hasLayout && value.visibleAncestors && value.style.whiteSpace === "pre" && value.text === text && value.rangeText === text && value.cloneText === text && value.selectedText.length > 0;
  return {
    completeOriginal: sha(rawText) === expectedSha256 && complete(selection.target, rawText) && complete(selection.reference, rawText) && selection.controls.every((value) => complete(value, value.expected)),
    referenceCalibration: rawText.endsWith("\n") && !rawText.endsWith("\n\n") && !rawText.includes("\r") && selection.reference.selectedText === rawText.slice(0, -1) && selection.controls.length === 4 && [
      ["alpha\nbeta\n", "alpha\nbeta"], ["alpha\nbeta", "alpha\nbeta"],
      ["alpha\nbeta\n\n", "alpha\nbeta\n"], ["alpha\r\nbeta\r\n", "alpha\r\nbeta"],
    ].every(([text, rendered], index) => selection.controls[index].expected === text && selection.controls[index].selectedText === rendered),
    exactRenderedReference: selection.target.selectedText === selection.reference.selectedText,
  };
}

function verifySource() {
  for (const row of currentSource.files) {
    const blob = fs.readFileSync(path.join(root, row.path));
    if (blob.length !== row.size || sha(blob) !== row.sha256) throw new Error(`source changed: ${row.path}`);
  }
}
for (const build of builds.builds) for (const row of build.files) {
  const blob = fs.readFileSync(path.join(build.directory, row.path));
  if (blob.length !== row.size || sha(blob) !== row.sha256) throw new Error("build bytes changed");
}
const environment = { ...process.env, PATH: "C:/Windows/System32", PYTHONDONTWRITEBYTECODE: "1", PYTHONNOUSERSITE: "1", PYTHONUTF8: "1" };
function ownedEnvironment(directory) {
  const env = { ...environment };
  const home = path.join(directory, "runtime-private");
  fs.mkdirSync(home);
  for (const [key, name] of [["HOME", "home"], ["USERPROFILE", "home"], ["APPDATA", "roaming"], ["LOCALAPPDATA", "local"], ["TEMP", "temp"], ["TMP", "temp"]]) {
    const folder = path.join(home, name);
    fs.mkdirSync(folder, { recursive: true });
    env[key] = folder;
  }
  return env;
}
function direct(origin, url, token, method = "POST") {
  return new Promise((resolve, reject) => {
    const address = new URL(origin);
    const request = http.request({ hostname: "127.0.0.1", port: address.port, path: url, method, headers: { Origin: origin, Authorization: `Bearer ${token}` } }, (response) => {
      const parts = [];
      response.on("data", (chunk) => parts.push(chunk));
      response.on("end", () => resolve({ status: response.statusCode, body: Buffer.concat(parts).toString("utf8") }));
    });
    request.once("error", reject);
    request.setTimeout(10000, () => request.destroy(new Error("fixture control timeout")));
    request.end();
  });
}

async function closeOwnedManagement(profile) {
  const [port, endpoint] = fs.readFileSync(path.join(profile, "DevToolsActivePort"), "utf8").split(/\r?\n/);
  if (!/^\d+$/.test(port) || !/^\/devtools\/browser\/[a-z0-9-]+$/i.test(endpoint)) throw new Error("invalid owned management endpoint");
  return new Promise((resolve) => {
    const socket = new WebSocket(`ws://127.0.0.1:${port}${endpoint}`);
    const record = { sent: false, acknowledged: false };
    const timer = setTimeout(() => { record.timeout = true; socket.close(); resolve(record); }, 15000);
    socket.addEventListener("open", () => { record.sent = true; socket.send(JSON.stringify({ id: 1, method: "Browser.close" })); });
    socket.addEventListener("message", (event) => { const reply = JSON.parse(event.data); if (reply.id === 1 && !reply.error) record.acknowledged = true; });
    socket.addEventListener("error", () => { record.transportError = true; socket.close(); });
    socket.addEventListener("close", () => { clearTimeout(timer); resolve(record); });
  });
}



function observeConversationNavigation(title) {
  const usable = (element) => {
    if (!element || element.disabled) return false;
    const rect = element.getBoundingClientRect();
    if (!(rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < globalThis.innerHeight)) return false;
    for (let current = element; current; current = current.parentElement) {
      const style = globalThis.getComputedStyle(current);
      if (current.inert || current.getAttribute("aria-hidden") === "true" || style.display === "none" || style.visibility !== "visible") return false;
    }
    return true;
  };
  const targets = [...globalThis.document.querySelectorAll(".wb-sidebar-select")].filter((element) => element.title === title);
  const right = globalThis.document.querySelector(".wb-drawer[data-side='right']");
  const left = globalThis.document.querySelector(".wb-drawer[data-side='left']");
  return {
    page: globalThis.document.querySelector(".wb-app")?.dataset.page,
    rightDrawer: Boolean(right), navigationDrawer: Boolean(left && left.querySelector("h2")?.textContent === "会话导航"),
    inlineSidebar: Boolean(globalThis.document.querySelector(".wb-app > .wb-sidebar")),
    expandUsable: usable(globalThis.document.querySelector("button[aria-label='展开侧栏']")),
    closeRightUsable: usable(right?.querySelector("button[aria-label='收起右栏']")),
    targetCount: targets.length, targetUsable: targets.length === 1 && usable(targets[0]),
    mainTitle: globalThis.document.querySelector(".wb-main .wb-main-title")?.textContent ?? null,
  };
}

async function navigateNarrowConversation({ evaluate, until, click, capture }, title) {
  const observation = "(" + observeConversationNavigation.toString() + ")(" + JSON.stringify(title) + ")";
  await until("(" + observation + ").page === 'workspace'", "returned workspace committed");
  const before = await evaluate(observation);
  await capture("navigation-before");
  if (before.rightDrawer) {
    await until("(" + observation + ").closeRightUsable", "visible right inspector close");
    await click("收起右栏");
    await until("!(" + observation + ").rightDrawer", "right inspector drawer closed");
  }
  await until("(" + observation + ").expandUsable", "visible non-inert navigation toggle");
  await click("展开侧栏");
  await until("(" + observation + ").navigationDrawer && (" + observation + ").targetCount === 1", "unique conversation in actual navigation drawer");
  const selector = ".wb-drawer[data-side='left'] .wb-sidebar-select[title=" + JSON.stringify(title) + "]";
  await evaluate("document.querySelector(" + JSON.stringify(selector) + ").scrollIntoView({block:'nearest'})");
  await until("(" + observation + ").targetUsable", "visible non-inert background conversation");
  await capture("navigation-expanded");
  await evaluate("document.querySelector(" + JSON.stringify(selector) + ").click()");
  await until("(" + observation + ").mainTitle === " + JSON.stringify(title) + " && !(" + observation + ").navigationDrawer", "background conversation committed");
  return { before, after: await evaluate(observation), path: "right drawer close, actual navigation toggle, unique visible conversation" };
}

function validateDiagnosticSchedule(input, schedule) {
  if (input.mode !== "diagnostic") {
    if (input.diagnostic_smoke_case != null) throw new Error("diagnostic case is not a complete qualification schedule");
    return;
  }
  if (input.retest || input.retest_cell != null) throw new Error("diagnostic cannot be a performance retest");
  let expected = { phase: "H0S1", size: 10000, concurrency: 1, history: 100 };
  if (input.diagnostic_smoke_case != null) {
    const index = input.diagnostic_smoke_case, original = input.diagnostic_smoke_schedule;
    if (!Number.isInteger(index) || index < 0 || index >= 18 || !Array.isArray(original) || original.length !== 18 ||
        sha(JSON.stringify(original)) !== "65671253d8bf53bfcf062dc06618e57cf3844dc4a613d3756185da2b418786e1") throw new Error("diagnostic must project one exact original smoke case");
    expected = original[index];
  }
  if (schedule.length !== 1 || JSON.stringify(schedule[0]) !== JSON.stringify(expected)) throw new Error("diagnostic is bounded to one exact frozen round");
}

async function continueCleanup(stages, result) {
  result.cleanupErrors ??= [];
  for (const [stage, operation] of stages) {
    try { await operation(); }
    catch (error) {
      const detail = String(error.stack ?? error);
      result.cleanupErrors.push({ stage, error: detail });
      result.error ??= detail;
      result.success = false;
    }
  }
}

async function round(spec, index) {
  const roundDeadline = performance.now() + manifest.bounds.round_seconds * 1000;
  verifySource();
  const folder = path.join(output, `round-${String(index).padStart(4, "0")}-${spec.phase}`);
  fs.mkdirSync(folder);
  const build = builds.builds.find((item) => item.phase === spec.phase && item.repetition === 1);
  const analysis = JSON.parse(fs.readFileSync(path.join(build.directory, ".vite/manifest.json"), "utf8"));
  const lazy = Object.entries(analysis).filter(([key, value]) => value.isDynamicEntry && (key === "node_modules/shiki/dist/index.mjs" || key.endsWith("/highlighter.ts")));
  if (lazy.length !== 1) throw new Error("ambiguous highlighter lazy entry");
  const lazyPath = `/${lazy[0][1].file}`;
  const result = { spec, started: new Date().toISOString(), checks: [], requests: [], responses: [], completed: [], networkFailures: [], externalBlocked: [], runtimeErrors: [], consoleErrors: [], logEntries: [], csp: [], frames: [], failures: [] };
  const check = (name, pass, detail) => {
    result.checks.push({ name, pass: Boolean(pass), ...(detail === undefined ? {} : { detail }) });
    if (!pass) throw new Error(`assertion: ${name}`);
  };
  const config = { out: folder, inputs: prepared, runtime_root: input.runtime_root, runtime_manifest: input.runtime_manifest, assets_root: build.directory, size: spec.size, concurrency: spec.concurrency, history: spec.history ?? 100, scenario: spec.scenario ?? "normal" };
  write(path.join(folder, "server-inputs.json"), config);
  const env = ownedEnvironment(folder);
  for (const key of Object.keys(env)) if (key.startsWith("A16_EDGE_")) delete env[key];
  const edgeEnv = { ...env };
  for (const [key, value] of Object.entries(process.env)) if (key.startsWith("A16_EDGE_")) edgeEnv[key.slice(9)] = value;
  let server, serverExit, serverLog = null, edgeLog = null;
  let browser, browserExit, socket, cdp, capture, cleaning = false;
  let token, origin, heldLazy, lazyFaults = 0;
  const responseMap = new Map();
  const jobs = [];
  const pending = new Map();
  try {
    serverLog = fs.openSync(path.join(folder, "server-stderr.log"), "wx");
    const serverSpawnStartedEpochMs = Date.now();
    server = spawn(input.python, ["-I", "-X", "utf8", "-B", path.join(root, "tests/fixtures/workbench_browser/server.py"), path.join(folder, "server-inputs.json")], { cwd: root, env, windowsHide: true, stdio: ["ignore", "pipe", serverLog] });
    serverExit = new Promise((resolve) => { server.once("exit", (code, signal) => resolve({ code, signal })); server.once("error", (error) => resolve({ error: String(error) })); });
    result.ownedServerPid = server.pid;
    write(path.join(folder, "owned-server.json"), { pid: server.pid, parent_pid: process.pid, spawn_started_epoch_ms: serverSpawnStartedEpochMs, spawn_returned_epoch_ms: Date.now(), executable: input.python, out: folder });
    fs.closeSync(serverLog); serverLog = null;
    const ready = await deadline(
      new Promise((resolve, reject) => {
        let buffer = "";
        server.stdout.on("data", (data) => { buffer += data; const line = buffer.indexOf("\n"); if (line >= 0) { try { resolve(JSON.parse(buffer.slice(0, line))); } catch (error) { reject(error); } } });
        server.once("exit", (code) => reject(new Error(`server exited before readiness: ${code}`)));
        server.once("error", reject);
      }), 15000, "server readiness deadline");
    origin = ready.origin;
    check("loopback origin", /^http:\/\/127\.0\.0\.1:\d+$/.test(origin));
    const profile = path.join(folder, "browser-edge-profile");
    fs.mkdirSync(profile);
    edgeLog = fs.openSync(path.join(folder, "edge-stderr.log"), "wx");
    const spawnStartedEpochMs = Date.now();
    browser = spawn(input.edge, ["--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync", "--disable-background-networking", "--disable-component-update", "--disable-domain-reliability", "--disable-default-apps", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "about:blank"], { env: edgeEnv, windowsHide: true, stdio: ["ignore", "ignore", edgeLog] });
    const spawnReturnedEpochMs = Date.now();
    browserExit = new Promise((resolve) => { browser.once("exit", (code, signal) => resolve({ code, signal })); browser.once("error", (error) => resolve({ error: String(error) })); });
    result.ownedEdgePid = browser.pid;
    fs.closeSync(edgeLog); edgeLog = null;
    write(path.join(folder, "owned-browser.json"), { pid: browser.pid, parent_pid: process.pid, spawn_started_epoch_ms: spawnStartedEpochMs, spawn_returned_epoch_ms: spawnReturnedEpochMs, executable: input.edge, out: folder });
    let port;
    for (let i = 0; i < 150; i++) {
      try { port = fs.readFileSync(path.join(profile, "DevToolsActivePort"), "utf8").split("\n")[0]; break; } catch { /* only the owned management file, no profile traversal */ }
      if (browser.exitCode !== null) throw new Error("owned Edge exited early");
      await sleep(100);
    }
    if (!port) throw new Error("owned DevTools port missing");
    const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(15000) })).json();
    const page = pages.find((value) => value.type === "page");
    if (!page) throw new Error("missing owned page target");
    socket = new WebSocket(page.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("WebSocket deadline")), 15000);
      socket.addEventListener("open", () => { clearTimeout(timer); resolve(); }, { once: true });
      socket.addEventListener("error", (error) => { clearTimeout(timer); reject(error); }, { once: true });
    });
    let sequence = 0;
    cdp = (method, params = {}) => new Promise((resolve, reject) => {
      if (!cleaning && (abort() || performance.now() > roundDeadline)) return reject(new Error("cooperative round/outer deadline"));
      const id = ++sequence;
      const timer = setTimeout(() => { pending.delete(id); reject(new Error(`CDP deadline: ${method}`)); }, 15000);
      pending.set(id, { resolve, reject, timer });
      socket.send(JSON.stringify({ id, method, params }));
    });
    socket.addEventListener("message", (message) => {
      const value = JSON.parse(message.data);
      if (value.id) {
        const item = pending.get(value.id);
        if (item) { clearTimeout(item.timer); pending.delete(value.id); value.error ? item.reject(new Error(JSON.stringify(value.error))) : item.resolve(value.result); }
        return;
      }
      const p = value.params;
      if (value.method === "Fetch.requestPaused") {
        const url = new URL(p.request.url);
        const allowed = url.origin === origin || ["data:", "blob:"].includes(url.protocol);
        if (!allowed) result.externalBlocked.push({ origin: url.origin, path: url.pathname });
        if (allowed && url.pathname === lazyPath && spec.fault === "delay" && heldLazy === undefined) { heldLazy = p.requestId; return; }
        const fail = allowed && url.pathname === lazyPath && spec.fault === "fail";
        if (fail) lazyFaults += 1;
        void cdp(allowed && !fail ? "Fetch.continueRequest" : "Fetch.failRequest", { requestId: p.requestId, ...(allowed && !fail ? {} : { errorReason: "BlockedByClient" }) }).catch((error) => { if (!cleaning) result.failures.push(String(error)); });
      } else if (value.method === "Network.requestWillBeSent") {
        const url = new URL(p.request.url);
        result.requests.push({ requestId: p.requestId, path: url.pathname, method: p.request.method, timestamp: p.timestamp, wallTime: p.wallTime, type: p.type });
      } else if (value.method === "Network.responseReceived") {
        const url = new URL(p.response.url);
        const item = { requestId: p.requestId, path: url.pathname, status: p.response.status, mime: p.response.mimeType, timestamp: p.timestamp, headers: p.response.headers };
        responseMap.set(p.requestId, item); result.responses.push(item);
      } else if (value.method === "Network.loadingFinished") {
        const info = responseMap.get(p.requestId);
        if (info) {
          result.completed.push({ ...info, timestamp: p.timestamp, encodedDataLength: p.encodedDataLength });
          if (info.path === "/api/v1/session/exchange") jobs.push(cdp("Network.getResponseBody", { requestId: p.requestId }).then((body) => { token = JSON.parse(body.body).token; }).catch((error) => result.failures.push(String(error))));
          if (info.path.endsWith("/preview")) jobs.push(cdp("Network.getResponseBody", { requestId: p.requestId }).then((body) => {
            const text = JSON.parse(body.body);
            result.previewBodies ??= [];
            result.previewBodies.push({ path: info.path, timestamp: p.timestamp, bytes: Buffer.byteLength(text.text), sha256: sha(text.text), sizeBytes: text.size_bytes, truncated: text.truncated, revision: text.revision });
          }).catch((error) => result.failures.push(String(error))));
          if (info.path === "/api/v1/capabilities") jobs.push(cdp("Network.getResponseBody", { requestId: p.requestId }).then((body) => { result.capabilities = { status: info.status, body: JSON.parse(body.body) }; }).catch((error) => result.failures.push(String(error))));
        }
      } else if (value.method === "Network.loadingFailed") result.networkFailures.push(p);
      else if (value.method === "Runtime.exceptionThrown") result.runtimeErrors.push(p.exceptionDetails.text);
      else if (value.method === "Runtime.consoleAPICalled" && p.type === "error") result.consoleErrors.push(p.args.map((arg) => arg.value ?? arg.description ?? arg.type).join(" "));
      else if (value.method === "Log.entryAdded") result.logEntries.push(p.entry);
      else if (value.method === "Page.screencastFrame") {
        const file = `frame-${String(result.frames.length).padStart(4, "0")}.png`;
        fs.writeFileSync(path.join(folder, file), Buffer.from(p.data, "base64"), { flag: "wx" });
        result.frames.push({ file, metadata: p.metadata, receivedMonotonicNs: process.hrtime.bigint().toString() });
        void cdp("Page.screencastFrameAck", { sessionId: p.sessionId }).catch(() => {});
      }
    });
    const evaluate = async (expression) => {
      const value = await cdp("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true, allowUnsafeEvalBlockedByCSP: false });
      if (value.exceptionDetails) throw new Error(`page evaluation: ${JSON.stringify(value.exceptionDetails)}`);
      return value.result.value;
    };
    const until = async (expression, label = expression, timeoutMs = 90000) => {
      const end = Math.min(roundDeadline, performance.now() + timeoutMs);
      while (performance.now() < end) { if (await evaluate(expression)) return; await sleep(25); }
      throw new Error(`DOM deadline: ${label}`);
    };
    const click = async (label) => {
      const find = `[...document.querySelectorAll('button')].find(x=>x.textContent.trim()===${JSON.stringify(label)}||x.getAttribute('aria-label')===${JSON.stringify(label)})`;
      await until(`Boolean(${find})`, label);
      await evaluate(`${find}.click()`);
    };
    capture = async (name) => {
      fs.writeFileSync(path.join(folder, `${name}.html.txt`), await evaluate("document.documentElement.outerHTML"), { flag: "wx" });
      const png = await cdp("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
      fs.writeFileSync(path.join(folder, `${name}.png`), Buffer.from(png.data, "base64"), { flag: "wx" });
    };
    for (const method of ["Page.enable", "Runtime.enable", "Network.enable", "Log.enable", "Performance.enable"]) await cdp(method);
    result.version = await cdp("Browser.getVersion");
    await cdp("Fetch.enable", { patterns: [{ urlPattern: "*" }] });
    await cdp("Network.setCacheDisabled", { cacheDisabled: true });
    await cdp("Network.emulateNetworkConditions", { offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1, packetLoss: 0 });
    await cdp("Emulation.setDeviceMetricsOverride", { width: spec.width ?? 1280, height: spec.height ?? 900, deviceScaleFactor: 1, mobile: false });
    await cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: spec.theme === "dark" ? "dark" : "light" }] });
    const prefs = { theme: spec.system ? "system" : spec.theme ?? "light", density: "comfortable", rightPaneOpen: false, rightPaneWidth: 360, selectedConversationId: "selected" };
    await cdp("Page.addScriptToEvaluateOnNewDocument", { source: `localStorage.setItem('wb.ui.prefs.v1',${JSON.stringify(JSON.stringify(prefs))});(${observeKeyboardAndClipboard.toString()})();window.__a16Csp=[];document.addEventListener('securitypolicyviolation',e=>window.__a16Csp.push({directive:e.effectiveDirective,blocked:e.blockedURI,policy:e.originalPolicy}));` });
    await cdp("Page.startScreencast", { format: "png", maxWidth: spec.width ?? 1280, maxHeight: spec.height ?? 900, everyNthFrame: 1 });
    for (let i = 0; i < 150 && !fs.existsSync(path.join(folder, "memory-ready.json")); i++) await sleep(100);
    const readyPath = path.join(folder, "memory-ready.json");
    const readyMemory = fs.existsSync(readyPath) ? JSON.parse(fs.readFileSync(readyPath, "utf8")) : null;
    check("native private working-set sampler ready", readyMemory?.pid === browser.pid && readyMemory?.observation_version === memoryObservationVersion);
    write(path.join(folder, "memory-start.signal"), { epoch_ms: Date.now(), pid: browser.pid });
    for (let i = 0; i < 100 && !fs.existsSync(path.join(folder, "memory-started.json")); i++) await sleep(100);
    check("native memory window started before App navigation", fs.existsSync(path.join(folder, "memory-started.json")));
    await cdp("Page.navigate", { url: ready.bootstrap });
    await until("Boolean(document.querySelector('textarea[aria-label=\"消息输入\"]:not([disabled])'))", "responsive selected idle conversation");
    await evaluate("document.querySelector('textarea').focus()");
    await cdp("Input.insertText", { text: "A16_INPUT_PROBE" });
    await until("document.querySelector('textarea').value==='A16_INPUT_PROBE'", "actual input event response");
    result.inputObservation = await evaluate("({navigationOrigin:performance.timeOrigin,now:performance.now(),value:document.querySelector('textarea').value,hash:location.hash,codeBlocks:document.querySelectorAll('.wb-code-container').length})");
    result.clock = await cdp("Performance.getMetrics");
    check("bootstrap consumed", result.inputObservation.hash === "");
    check("cold history contains no CodeBlock", result.inputObservation.codeBlocks === 0 && !result.requests.some((item) => item.path === lazyPath));
    for (let i = 0; i < 200 && !result.capabilities; i++) await sleep(25);
    check("real capabilities route returns complete synthetic features", result.capabilities?.status === 200 && result.capabilities.body.features.artifacts_preview === true && result.capabilities.body.features.chat_secret_write === false && result.capabilities.body.features.conversion_secret_write === false);
    result.firstScreenBoundary = result.inputObservation.now;
    await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "a", code: "KeyA", windowsVirtualKeyCode: 65, nativeVirtualKeyCode: 65, modifiers: 2 });
    await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: "a", code: "KeyA", windowsVirtualKeyCode: 65, nativeVirtualKeyCode: 65, modifiers: 2 });
    await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "Backspace", code: "Backspace", windowsVirtualKeyCode: 8, nativeVirtualKeyCode: 8 });
    await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: "Backspace", code: "Backspace", windowsVirtualKeyCode: 8, nativeVirtualKeyCode: 8 });
    await until("document.querySelector('textarea').value===''", "controlled input cleared by actual keyboard events");
    result.inputClearObservation = await evaluate("({now:performance.now(),value:document.querySelector('textarea').value})");
    await until(`document.querySelectorAll('.wb-message').length>=${Math.min(config.history, 100)}`, "initial history rendered");
    if (config.history === 1000) {
      for (let pageNumber = 0; pageNumber < 9; pageNumber++) {
        await until("Boolean(document.querySelector('.wb-load-older:not([disabled])'))", "pagination enabled");
        await click("加载更早消息");
        await until(`document.querySelectorAll('.wb-message').length===${(pageNumber + 2) * 100}`, "next history page rendered");
      }
      await until("document.querySelectorAll('.wb-message').length===1000", "1000 actual rendered messages");
    }
    await evaluate("document.querySelectorAll('.wb-run-link')[document.querySelectorAll('.wb-run-link').length-1].click()");
    await click("工件");
    await until("Boolean(document.querySelector('.wb-artifact-select'))", "real ArtifactsPanel list");
    await Promise.all(jobs);
    for (let i = 0; i < 100; i++) {
      result.beforePreviewState = JSON.parse((await direct(origin, "/__a16_state", token, "GET")).body);
      if (Object.values(result.beforePreviewState.streams).every((n) => n === (spec.scenario === "sse-resume" ? 2 : 1))) break;
      await sleep(50);
    }
    check("all same-App background streams live before preview", Object.values(result.beforePreviewState.streams).length === spec.concurrency && Object.values(result.beforePreviewState.streams).every((n) => n === (spec.scenario === "sse-resume" ? 2 : 1)) && Object.values(result.beforePreviewState.projections).every((p) => !p.terminal));
    const openArtifact = async (id) => {
      const selector = `[...document.querySelectorAll('.wb-artifact-select .wb-artifact-name')].filter(x=>x.textContent===${JSON.stringify(`${id}.py`)})`;
      await until(`${selector}.length===1`, `unique artifact ${id}`);
      await evaluate(`${selector}[0].closest('button').click()`);
    };
    if (spec.warm) {
      await openArtifact("warm-preview");
      await until("Boolean(document.querySelector('.wb-artifact-preview pre.shiki'))", "warm engine preload");
      await openArtifact("warm-preview");
      await until("document.querySelector('.wb-artifact-preview')===null", "preload fully unmounted");
      await capture("warm-unmounted");
    }
    check("target was not requested before its click", !result.requests.some((item) => item.path === "/api/v1/artifacts/target-preview/preview"));
    await openArtifact("target-preview");
    if (spec.fault === "delay") {
      for (let i = 0; i < 200 && heldLazy === undefined; i++) await sleep(25);
      check("exact lazy module held", heldLazy !== undefined);
      await until("Boolean(document.querySelector('.wb-artifact-preview .wb-code-plain'))", "readable delayed fallback");
      await capture("delayed-plain");
      await openArtifact("target-preview");
      await until("document.querySelector('.wb-artifact-preview')===null", "old preview unmounted");
      await openArtifact("warm-preview");
      await cdp("Fetch.continueRequest", { requestId: heldLazy });
    }
    if (spec.fault === "fail") {
      await until("Boolean(document.querySelector('.wb-artifact-preview .wb-code-plain'))", "failed highlighter fallback");
      for (let i = 0; i < 200 && lazyFaults === 0; i++) await sleep(25);
      check("exact lazy request failed", lazyFaults === 1);
    } else await until("Boolean(document.querySelector('.wb-artifact-preview pre.shiki'))", "real computed highlighter output");
    await Promise.all(jobs);
    const expectedSize = spec.fault === "delay" ? 10000 : spec.size;
    const expected = manifest.samples.find((item) => item.bytes === expectedSize);
    const text = await evaluate("document.querySelector('.wb-artifact-preview pre').textContent");
    check("full preview original bytes/hash", Buffer.byteLength(text) === expected.bytes && sha(text) === expected.sha256);
    const body = result.previewBodies?.find((item) => item.path === `/api/v1/artifacts/${spec.fault === "delay" ? "warm" : "target"}-preview/preview`);
    check("actual untruncated HTTP body", body?.bytes === expected.bytes && body.sha256 === expected.sha256 && body.sizeBytes === expected.bytes && body.truncated === false);
    result.highlightObservation = await evaluate("(()=>{const node=document.querySelector('.wb-artifact-preview pre');const span=node.querySelector('span[style]');const rect=span?.getBoundingClientRect();return {now:performance.now(),theme:node.className,visible:rect&&rect.width>0&&rect.height>0&&rect.top>=0&&rect.bottom<=innerHeight,token:span?.textContent,color:span?getComputedStyle(span).color:null,rect:rect?{x:rect.x,y:rect.y,width:rect.width,height:rect.height}:null};})()");
    if (!spec.fault) check("computed Python keyword and theme palette visible", result.highlightObservation.visible && result.highlightObservation.token === "def" && result.highlightObservation.color === (spec.theme === "dark" ? "rgb(249, 117, 131)" : "rgb(215, 58, 73)"));
    await capture("preview");
    result.highlightWindowEndEpochMs = await evaluate("performance.timeOrigin+performance.now()");
    const copy = "document.querySelector('.wb-artifact-preview button[aria-label=\"复制代码\"]')";
    const copyObservation = "({buttonCount:document.querySelectorAll('.wb-artifact-preview button[aria-label=\"复制代码\"]').length,disabled:document.querySelector('.wb-artifact-preview button[aria-label=\"复制代码\"]')?.disabled,active:{tag:document.activeElement?.tagName,label:document.activeElement?.getAttribute('aria-label'),inert:Boolean(document.activeElement?.closest('[inert]'))},hasFocus:document.hasFocus(),visibility:document.visibilityState,status:document.querySelector('.wb-code-container [role=status]')?.textContent,stub:navigator.clipboard?.writeText?.__a16Stub===true,copies:window.__a16Copies.length,events:window.__a16KeyEvents.slice()})";
    await evaluate(`${copy}.focus()`);
    result.copyProbe = { before: await evaluate(copyObservation) };
    await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13, text: "\r", unmodifiedText: "\r" });
    await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
    result.copyProbe.afterDispatch = await evaluate(copyObservation);
    try {
      await until("document.querySelector('.wb-code-container [role=status]').textContent==='已复制'", "keyboard clipboard response", input.mode === "diagnostic" ? 5000 : 90000);
    } catch (error) {
      result.copyProbe.originalError = String(error.stack ?? error);
      try {
        result.copyProbe.failure = await evaluate(copyObservation);
        await capture("copy-original-failed");
        if (input.mode === "diagnostic") {
          await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13, text: "\r", unmodifiedText: "\r" });
          await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
          await sleep(200);
          result.copyProbe.completeEnterControl = await evaluate(copyObservation);
          if (!result.copyProbe.completeEnterControl.copies) {
            await evaluate(`${copy}.click()`);
            await sleep(200);
            result.copyProbe.handlerControl = await evaluate(copyObservation);
          }
          await capture("copy-controls");
        }
      } catch (controlError) {
        result.copyProbe.controlError = String(controlError.stack ?? controlError);
      }
      throw error;
    }
    result.copyProbe.feedback = await evaluate(copyObservation);
    check("copy interface received full raw text", sha(await evaluate("window.__a16Copies.at(-1)")) === expected.sha256);
    if (input.mode === "smoke" || input.mode === "diagnostic") {
      await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 });
      await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 });
      check("code reachable by actual Tab", await evaluate("document.activeElement.classList.contains('wb-code-block')"));
      const selection = await evaluate("(" + observeSourceSelection.toString() + ")(window.__a16Copies.at(-1))");
      const rawText = await evaluate("window.__a16Copies.at(-1)");
      const summarizeSelection = (value) => {
        const { text, rangeText, cloneText, selectedText, ...rest } = value;
        return { ...rest, textSha256: sha(text), rangeSha256: sha(rangeText), cloneSha256: sha(cloneText), selectedSha256: sha(selectedText), selectedUtf8Bytes: Buffer.byteLength(selectedText), selectedTailCodePoints: [...selectedText.slice(-12)].map((char) => char.codePointAt(0)) };
      };
      fs.writeFileSync(path.join(folder, "selection-rendered.txt"), selection.target.selectedText, { flag: "wx" });
      fs.writeFileSync(path.join(folder, "selection-reference.txt"), selection.reference.selectedText, { flag: "wx" });
      result.selectionObservation = { target: summarizeSelection(selection.target), reference: summarizeSelection(selection.reference), controls: selection.controls.map((value) => ({ expected: value.expected, ...summarizeSelection(value) })), exactRenderedReference: selection.target.selectedText === selection.reference.selectedText, expectedRawSha256: expected.sha256 };
      const selectionChecks = sourceSelectionChecks(selection, rawText, expected.sha256);
      check("selection target and independent plain reference cover complete original DOM text", selectionChecks.completeOriginal);
      check("native rendered selection baseline matches frozen plain-pre controls", selectionChecks.referenceCalibration);
      check("rendered source remains selectable", selectionChecks.exactRenderedReference);
      await evaluate("getSelection().removeAllRanges()");
    }
    await evaluate("window.__a16CopyMode='deny'");
    await evaluate(`${copy}.click()`);
    await until("document.querySelector('.wb-code-container [role=status]').textContent.includes('复制失败')", "clipboard rejected feedback");
    await evaluate("navigator.clipboard.writeText=undefined");
    await evaluate(`${copy}.click()`);
    await until("document.querySelector('.wb-code-container [role=status]').textContent.includes('复制不可用')", "clipboard unavailable feedback");
    await capture("clipboard-unavailable");
    await click("收起右栏");
    await click("设置");
    await until("Boolean(document.querySelector('[aria-label=设置分类]'))", "settings mounted during background run");
    await Promise.all(jobs);
    result.inputClearAfterNavigation = await evaluate("({value:document.querySelector('textarea')?.value??null,page:document.querySelector('[aria-label=设置分类]')!==null})");
    check("same App discovered every active stream", result.requests.filter((item) => item.path.endsWith("/events")).length === (spec.scenario === "sse-resume" ? spec.concurrency * 2 : spec.concurrency));
    const historyBaseline = result.completed.length;
    result.releaseStartedMonotonicNs = process.hrtime.bigint().toString();
    result.release = await direct(origin, "/__a16_release", token);
    check("synthetic release accepted", result.release.status === 200);
    for (let i = 0; i < 200; i++) {
      const done = result.completed.slice(historyBaseline).filter((item) => /^\/api\/v1\/conversations\/background-\d+\/messages$/.test(item.path));
      if (new Set(done.map((item) => item.path)).size === spec.concurrency) break;
      await sleep(25);
    }
    result.backgroundHistoryConfirmed = [...new Set(result.completed.slice(historyBaseline).filter((item) => /^\/api\/v1\/conversations\/background-\d+\/messages$/.test(item.path)).map((item) => item.path))];
    check("every background history completed before navigation", result.backgroundHistoryConfirmed.length === spec.concurrency);
    result.afterReleaseState = JSON.parse((await direct(origin, "/__a16_state", token, "GET")).body);
    const terminalStatus = spec.scenario === "scc-blocked" ? "failed" : spec.scenario === "cancel" ? "canceled" : "completed";
    check("all terminal histories confirmed in background", new Set(result.afterReleaseState.terminal_histories).size === spec.concurrency && Object.values(result.afterReleaseState.projections).every((p) => p.terminal && p.status === terminalStatus && (spec.scenario !== "scc-blocked" || p.error === "SYNTHETIC_SCC_BLOCKED_NOT_PUBLICATION")));
    await click("返回工作区");
    if ((spec.width ?? 1280) < 900) {
      result.conversationNavigation = await navigateNarrowConversation({ evaluate, until, click, capture }, "A16 synthetic background-0");
      check("responsive navigation uses real visible drawer controls", result.conversationNavigation.after.mainTitle === "A16 synthetic background-0");
    } else {
      await evaluate("document.querySelector('.wb-sidebar-select[title=\"A16 synthetic background-0\"]').click()");
    }
    const expectedBackground = spec.scenario === "sse-resume" ? "A16_KEPT_REPLAY" : "A16_BACKGROUND_COMPLETE_background-0";
    await until(`document.body.innerText.includes(${JSON.stringify(expectedBackground)})`, "background terminal history visible");
    check("incomplete EOF payload absent", !(await evaluate("document.body.innerText.includes('_MUST_NOT_APPLY')")));
    result.backgroundVisibleMonotonicNs = process.hrtime.bigint().toString();
    await capture("background-complete");
    result.csp = await evaluate("window.__a16Csp");
    check("no new CSP violation", result.csp.length === 0);
    check("no page external request", result.externalBlocked.length === 0);
    check("no unhandled Runtime exception", result.runtimeErrors.length === 0);
    check("observer operations completed", result.failures.length === 0);
    result.clockEnd = await cdp("Performance.getMetrics");
    await cdp("Page.stopScreencast");
    while (jobs.length) await Promise.all(jobs.splice(0));
    check("late response observers drained", result.failures.length === 0);
    result.success = true;
  } catch (error) {
    result.error = String(error.stack ?? error);
    result.success = false;
    if (capture) { try { await capture("failure"); } catch (captureError) { result.failureCaptureError = String(captureError); } }
  } finally {
    cleaning = true;
    await continueCleanup([
      ["close-server-launch-log", async () => { if (serverLog !== null) fs.closeSync(serverLog); }],
      ["close-edge-launch-log", async () => { if (edgeLog !== null) fs.closeSync(edgeLog); }],
      ["memory-stop", async () => { write(path.join(folder, "memory-stop.signal"), { epoch_ms: Date.now(), stop: true }); }],
      ["memory-read", async () => {
        for (let i = 0; i < 100 && !fs.existsSync(path.join(folder, "memory.json")); i++) await sleep(100);
        if (!fs.existsSync(path.join(folder, "memory.json"))) throw new Error("native memory result missing");
        const bytes = fs.readFileSync(path.join(folder, "memory.json"));
        const memory = JSON.parse(bytes);
        result.memory = { status: memory.status, observation_version: memory.observation_version, sampled_peak: memory.sampled_peak, raw_sha256: sha(bytes) };
        if (result.memory.observation_version !== memoryObservationVersion || (input.mode !== "smoke" && result.memory.status !== "sampled")) result.success = false;
      }],
      ["browser-close", async () => {
        let management = !cdp;
        if (cdp) { try { await cdp("Browser.close"); } catch (error) { result.browserCloseObservation = String(error); management = true; } }
        if (management && browser && fs.existsSync(path.join(folder, "browser-edge-profile/DevToolsActivePort"))) result.browserManagementClose = await closeOwnedManagement(path.join(folder, "browser-edge-profile"));
      }],
      ["observer-close", async () => {
        for (const [id, item] of pending) { clearTimeout(item.timer); item.reject(new Error("observer closed before settlement")); pending.delete(id); }
        if (socket) socket.close();
      }],
      ["edge-wait", async () => {
        if (browserExit) {
          try { result.edgeExit = await deadline(browserExit, 15000, "Edge cleanup unconfirmed"); }
          catch (error) { result.edgeExit = { unconfirmed: true, error: String(error) }; throw error; }
        }
      }],
      ["server-stop", async () => { if (server) fs.writeFileSync(path.join(folder, "stop.signal"), "owned fixture stop\n", { flag: "wx" }); }],
      ["server-wait", async () => {
        if (serverExit) {
          try { result.serverExit = await deadline(serverExit, 15000, "server cleanup unconfirmed"); }
          catch (error) { result.serverExit = { unconfirmed: true, error: String(error) }; throw error; }
        }
      }],
      ["observer-settle", async () => {
        const rejected = [];
        const observerDeadline = performance.now() + 15000;
        while (jobs.length) {
          const remaining = observerDeadline - performance.now();
          if (remaining <= 0) throw new Error("observer cleanup unconfirmed");
          for (const settled of await deadline(Promise.allSettled(jobs.splice(0)), remaining, "observer cleanup unconfirmed")) if (settled.status === "rejected") rejected.push(String(settled.reason));
        }
        if (rejected.length) throw new Error("observer settlement failed: " + rejected.join("; "));
      }],
      ["classify-exits", async () => {
        if (result.edgeExit?.code !== 0 || result.serverExit?.code !== 0 || result.edgeExit?.signal !== null || result.serverExit?.signal !== null || result.failures.length) result.success = false;
        if (result.edgeExit?.unconfirmed && browser) browser.unref();
        if (result.serverExit?.unconfirmed && server) { server.stdout?.destroy(); server.unref(); }
      }],
      ["server-result", async () => {
        const serverResult = path.join(folder, "server-results.json");
        if (!fs.existsSync(serverResult)) throw new Error("fixture server result missing");
        result.server = JSON.parse(fs.readFileSync(serverResult, "utf8"));
        if (result.server.guard.length || result.server.requests.some((item) => item.kind === "unexpected_facade")) result.success = false;
      }],
      ["round-result", async () => { result.finished = new Date().toISOString(); write(path.join(folder, "result.json"), result); }],
    ], result);
  }
  verifySource();
  return result;
}

const schedule = input.schedule;
if (!Array.isArray(schedule) || !schedule.length) throw new Error("explicit accepted measurement schedule required");
validateDiagnosticSchedule(input, schedule);
if (input.mode !== "smoke" && !input.memory_sampler_bound) throw new Error("native browser sampler not bound; no performance execution");
write(path.join(output, "schedule.json"), schedule);
try {
  for (const [index, spec] of schedule.entries()) {
    if (abort()) { report.aborted = true; break; }
    const result = await round(spec, index);
    report.rounds.push({ folder: "round-" + String(index).padStart(4, "0") + "-" + spec.phase, success: result.success, spec, edgeExit: result.edgeExit, serverExit: result.serverExit });
    console.log(JSON.stringify(report.rounds.at(-1)));
    if (!result.success) { report.failures.push(result.error ?? "fixture/cleanup failure"); break; }
  }
} catch (error) {
  report.failures.push(String(error.stack ?? error));
} finally {
  report.finished = new Date().toISOString();
  report.expectedRounds = schedule.length;
  report.aborted ??= false;
  report.success = !report.aborted && !report.failures.length && report.rounds.length === schedule.length;
  process.exitCode = report.success ? 0 : 1;
  try { write(path.join(output, "browser-results.json"), report); }
  catch (error) { process.exitCode = 1; console.error("browser report publication failed:", error); }
}
