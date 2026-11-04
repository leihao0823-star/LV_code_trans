// Schema-only generation; check never writes the two working-tree baselines.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";

const APP_ROOT = fileURLToPath(new URL("../../", import.meta.url));
const OUTPUTS = ["openapi.workbench.json", "src/contracts/schema.d.ts"];

export function parseOptions(argv, env = process.env, root = APP_ROOT) {
  const [mode, ...args] = argv;
  if (!["check", "generate", "openapi"].includes(mode)) {
    throw new Error("Expected check, generate, or openapi");
  }
  const options = new Map();
  for (let i = 0; i < args.length; i += 2) {
    const key = args[i];
    const value = args[i + 1];
    if (!["--python", "--out-dir"].includes(key) || options.has(key)
        || !value?.trim() || value.startsWith("--")) {
      throw new Error("Unknown, duplicate, or incomplete option: " + key);
    }
    options.set(key, value);
  }
  if (mode === "check" && options.has("--out-dir")) {
    throw new Error("check uses the fixed working-tree baselines; --out-dir is not supported");
  }
  const selectedPython = options.get("--python") ?? env.LV_TRANS_CONTRACT_PYTHON
    ?? path.join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  if (typeof selectedPython !== "string" || !selectedPython.trim()) {
    throw new Error("Python must be one executable path, not an empty value");
  }
  const python = /[\\/]/.test(selectedPython) ? path.resolve(selectedPython) : selectedPython;
  return { mode, python, root, outputRoot: path.resolve(options.get("--out-dir") ?? path.join(root, "web")) };
}

export function exportSchema(root, python, directory, spawn = spawnSync) {
  const program = "import sys; sys.path.insert(0, sys.argv[1]); "
    + "from lv_trans.workbench.api.export_schema import export_openapi_json; print(export_openapi_json())";
  const result = spawn(python, ["-I", "-X", "utf8", "-B", "-c", program, root], {
    cwd: directory, shell: false, encoding: "utf8", timeout: 60000, maxBuffer: 16 * 1024 * 1024,
    windowsHide: true,
  });
  if (result.error || result.status !== 0) {
    throw new Error("Python schema export failed: " + (result.error?.message ?? result.stderr?.trim() ?? result.status));
  }
  // Python stdout uses the platform newline; the exporter file contract uses LF.
  return Buffer.from(result.stdout.replace(/\r\n/g, "\n"), "utf8");
}

export function validateSchema(bytes) {
  const schema = JSON.parse(bytes.toString("utf8"));
  if (!schema || typeof schema !== "object" || Array.isArray(schema)
      || typeof schema.openapi !== "string" || !/^3\.[01]\./.test(schema.openapi)
      || !schema.paths || typeof schema.paths !== "object" || Array.isArray(schema.paths)) {
    throw new Error("Unsupported OpenAPI schema");
  }
  const visit = (value) => {
    if (!value || typeof value !== "object") return;
    for (const [key, item] of Object.entries(value)) {
      if (key === "$ref" && (typeof item !== "string" || !item.startsWith("#/"))) {
        throw new Error("Only local fragment $ref values are supported");
      }
      if (key === "externalValue" && typeof item === "string") {
        throw new Error("externalValue references are not supported");
      }
      if (key === "discriminator" && item && typeof item === "object" && "$ref" in item) {
        throw new Error("Referenced discriminator objects are not supported");
      }
      if (key === "discriminator" && item && typeof item === "object" && "mapping" in item) {
        const mapping = item.mapping;
        if (!mapping || typeof mapping !== "object" || Array.isArray(mapping) || "$ref" in mapping
            || Object.values(mapping).some((ref) => typeof ref !== "string" || !ref.startsWith("#/"))) {
          throw new Error("Only local fragment discriminator mappings are supported");
        }
      }
      visit(item);
    }
  };
  visit(schema);
  return schema;
}

async function buildTypes(schema) {
  // The API does not discover project/user Redocly configuration like its CLI.
  const { default: openapiTS, astToString, COMMENT_HEADER } = await import("openapi-typescript");
  const ast = await openapiTS(schema, { emptyObjectsUnknown: true });
  return Buffer.from(COMMENT_HEADER + astToString(ast), "utf8");
}

function checkPath(filename, outputRoot) {
  let current = filename;
  while (true) {
    try {
      const stat = fs.lstatSync(current);
      if (stat.isSymbolicLink() || (current === filename ? !stat.isFile() : !stat.isDirectory())) {
        throw new Error("Invalid output path: " + current);
      }
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    if (current === outputRoot) break;
    const parent = path.dirname(current);
    if (parent === current) throw new Error("Output path is outside its root");
    current = parent;
  }
}

export async function runContracts(argv, dependencies = {}) {
  let directory;
  let result;
  const remove = dependencies.remove ?? ((folder) => {
    const resolved = fs.realpathSync(folder);
    if (path.dirname(resolved) !== fs.realpathSync(os.tmpdir())) throw new Error("Unexpected temporary directory");
    fs.rmSync(resolved, { recursive: true, force: true });
  });
  try {
    const options = parseOptions(argv, dependencies.env ?? process.env, dependencies.root ?? APP_ROOT);
    const names = options.mode === "openapi" ? OUTPUTS.slice(0, 1) : OUTPUTS;
    for (const name of names) checkPath(path.join(options.outputRoot, name), options.outputRoot);
    for (const folder of [options.root, path.join(options.root, "web")]) {
      for (const name of ["redocly.yaml", "redocly.yml", "redocly.json", ".redocly.yaml", ".redocly.yml"]) {
        if (fs.existsSync(path.join(folder, name))) throw new Error("Redocly configuration is not supported: " + name);
      }
    }
    directory = fs.mkdtempSync(path.join(os.tmpdir(), "lv-contracts-"));
    const json = (dependencies.exportSchema ?? exportSchema)(options.root, options.python, directory);
    const schema = validateSchema(json);
    const artifacts = [json];
    if (options.mode !== "openapi") artifacts.push(await (dependencies.buildTypes ?? buildTypes)(schema));
    for (let i = 0; i < names.length; i++) {
      if (!Buffer.isBuffer(artifacts[i]) || artifacts[i].length === 0) throw new Error("Empty or invalid generated artifact");
      const filename = path.join(directory, names[i]);
      fs.mkdirSync(path.dirname(filename), { recursive: true });
      fs.writeFileSync(filename, artifacts[i]);
    }
    const messages = [];
    for (let i = 0; i < names.length; i++) {
      const filename = path.join(options.outputRoot, names[i]);
      if (options.mode === "check") {
        try {
          if (!fs.readFileSync(filename).equals(artifacts[i])) messages.push("different: " + names[i]);
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
          messages.push("missing: " + names[i]);
        }
      } else {
        fs.mkdirSync(path.dirname(filename), { recursive: true });
        fs.writeFileSync(filename, artifacts[i]);
      }
    }
    result = { code: messages.length ? 1 : 0, messages: messages.length ? messages : [options.mode + " passed"] };
  } catch (error) {
    result = { code: 2, messages: [error.message] };
  } finally {
    if (directory) {
      try {
        remove(directory);
      } catch (error) {
        result = { code: 2, messages: [...(result?.messages ?? []), "Temporary cleanup failed: " + error.message] };
      }
    }
  }
  return result;
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const result = await runContracts(process.argv.slice(2));
  for (const message of result.messages) (result.code ? console.error : console.log)(message);
  process.exitCode = result.code;
}
