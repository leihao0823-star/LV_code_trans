/** Build a source-bound H0S1/H1S1 pair without replacing the working tree. */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { pathToFileURL } from "node:url";
import { syncBuiltinESMExports } from "node:module";
import net from "node:net";
import dns from "node:dns";
import http from "node:http";
import https from "node:https";
import cp from "node:child_process";

const config = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const root = path.resolve(config.root);
const output = path.resolve(config.out);
const source = JSON.parse(fs.readFileSync(config.source_manifest, "utf8"));
const manifest = JSON.parse(fs.readFileSync(config.manifest, "utf8"));
const sha = (data) => crypto.createHash("sha256").update(data).digest("hex");
const verify = () => {
  for (const row of source.files) {
    const data = fs.readFileSync(path.join(root, row.path));
    if (data.length !== row.size || sha(data) !== row.sha256) throw new Error(`source changed: ${row.path}`);
  }
};
const violations = [];
const netUse = { requested: 0, completed: 0 };
const deny = (name) => () => { violations.push(name); throw new Error(`offline build denied: ${name}`); };
for (const [object, names, prefix] of [
  [net, ["connect", "createConnection", "createServer"], "net"],
  [dns, ["lookup", "resolve", "resolve4", "resolve6", "reverse"], "dns"],
  [http, ["request", "get", "createServer"], "http"],
  [https, ["request", "get", "createServer"], "https"],
  [cp, ["spawn", "spawnSync", "exec", "execSync", "execFile", "execFileSync", "fork"], "child_process"],
]) for (const name of names) object[name] = deny(`${prefix}.${name}`);
for (const name of ["lookup", "resolve", "resolve4", "resolve6", "reverse"]) dns.promises[name] = deny(`dns.promises.${name}`);
cp.exec = (...args) => {
  if (args.length !== 2 || args[0] !== "net use" || typeof args[1] !== "function") return deny("child_process.exec")();
  netUse.requested += 1;
  queueMicrotask(() => {
    netUse.completed += 1;
    const error = new Error("offline: net use was not executed");
    error.code = "EOFFLINE";
    args[1](error, "", "");
  });
  return undefined;
};
globalThis.fetch = deny("fetch");
syncBuiltinESMExports();
verify();
const reference = fs.readFileSync(path.join(root, manifest.reference_source.path));
if (sha(reference) !== manifest.reference_source.sha256) throw new Error("reference source hash mismatch");
const target = path.join(root, "web/src/features/transcript/CodeBlock.tsx");
if (sha(fs.readFileSync(target)) !== manifest.current_codeblock_sha256) throw new Error("current CodeBlock identity changed");
const modules = fs.realpathSync(path.join(root, "web/node_modules"));
if ([modules, fs.realpathSync(root)].some((value) => value.startsWith("\\\\") || value.startsWith("//"))) throw new Error("UNC root not admitted");
const cacheState = () => {
  const rows = [];
  const walk = (folder) => {
    if (!fs.existsSync(folder)) { rows.push({ path: path.relative(root, folder), kind: "absent" }); return; }
    if (fs.lstatSync(folder).isSymbolicLink()) throw new Error("cache root reparse point");
    rows.push({ path: path.relative(root, folder), kind: "directory", mtimeMs: fs.statSync(folder).mtimeMs });
    for (const entry of fs.readdirSync(folder, { withFileTypes: true })) {
      const file = path.join(folder, entry.name);
      if (entry.isSymbolicLink()) throw new Error("cache reparse point");
      if (entry.isDirectory()) walk(file);
      else { const blob = fs.readFileSync(file); rows.push({ path: path.relative(root, file), kind: "file", mtimeMs: fs.statSync(file).mtimeMs, size: blob.length, sha256: sha(blob) }); }
    }
  };
  for (const folder of new Set([path.join(root, "node_modules/.vite-temp"), path.join(modules, ".vite-temp")])) walk(folder);
  return rows.sort((a, b) => a.path.localeCompare(b.path));
};
const empty = path.join(output, "empty-env");
fs.mkdirSync(empty);
const report = { protocol: manifest.protocol, node: process.version, sourceManifestSha256: sha(fs.readFileSync(config.source_manifest)), referenceSha256: sha(reference), modules, configLoader: "runner", cacheBefore: cacheState(), violations, netUse, builds: [] };
try {
  const { build, version } = await import(pathToFileURL(path.join(root, "web/node_modules/vite/dist/node/index.js")).href);
  report.vite = version;
  for (const [phase, repetition] of [["H0S1", 1], ["H1S1", 1], ["H1S1", 2], ["H0S1", 2]]) {
    verify();
    const directory = path.join(output, `${phase}-${repetition}`);
    if (fs.existsSync(directory)) throw new Error("build output already exists");
    const started = new Date().toISOString();
    const loadWitness = [];
    await build({
      root: path.join(root, "web"), configFile: path.join(root, "web/vite.config.ts"), configLoader: "runner", envDir: empty,
      plugins: [{ name: "a16-exact-reference", enforce: "pre", load(id) {
        if (path.resolve(id) === target) {
          const current = fs.readFileSync(target);
          const supplied = phase === "H0S1" ? reference : current;
          loadWitness.push({ canonicalId: path.resolve(id), originalSha256: sha(current), suppliedSha256: sha(supplied), suppliedBytes: supplied.length });
          return supplied.toString("utf8");
        }
        return null;
      } }],
      build: { outDir: directory, manifest: true, emptyOutDir: false },
    });
    if (loadWitness.length !== 1 || loadWitness[0].originalSha256 !== manifest.current_codeblock_sha256 || loadWitness[0].suppliedSha256 !== (phase === "H0S1" ? manifest.reference_source.sha256 : manifest.current_codeblock_sha256)) throw new Error("CodeBlock load witness mismatch");
    const files = [];
    const walk = (folder) => {
      for (const entry of fs.readdirSync(folder, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
        const file = path.join(folder, entry.name);
        if (entry.isSymbolicLink()) throw new Error("reparse build output");
        if (entry.isDirectory()) walk(file);
        else {
          const bytes = fs.readFileSync(file);
          files.push({ path: path.relative(directory, file).split(path.sep).join("/"), size: bytes.length, sha256: sha(bytes) });
        }
      }
    };
    walk(directory);
    report.builds.push({ phase, repetition, started, finished: new Date().toISOString(), directory, files, loadWitness });
    verify();
  }
  for (const phase of ["H0S1", "H1S1"]) {
    const [left, right] = report.builds.filter((item) => item.phase === phase);
    if (JSON.stringify(left.files) !== JSON.stringify(right.files)) throw new Error(`${phase} outputs are not deterministic`);
  }
  if (netUse.requested !== netUse.completed || violations.length) throw new Error("offline build guard failed");
  report.exitCode = 0;
} catch (error) {
  report.error = String(error.stack ?? error);
  report.exitCode = 1;
  console.error(error);
}
report.cacheAfter = cacheState();
if (JSON.stringify(report.cacheBefore) !== JSON.stringify(report.cacheAfter)) { report.exitCode = 1; report.cacheChanged = true; }
fs.writeFileSync(path.join(output, "build-results.json"), JSON.stringify(report, null, 2) + "\n", { flag: "wx" });
process.exitCode = report.exitCode;
