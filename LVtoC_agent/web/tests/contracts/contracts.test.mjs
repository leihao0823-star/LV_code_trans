import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { exportSchema, parseOptions, runContracts, validateSchema } from "../../scripts/contracts.mjs";

const JSON_BYTES = Buffer.from('{"openapi":"3.1.0","info":{"title":"test","version":"1"},"paths":{}}\n');
const TS_BYTES = Buffer.from("export interface paths {}\n");
const NAMES = ["openapi.workbench.json", "src/contracts/schema.d.ts"];

function removeOwned(folder) {
  const resolved = fs.realpathSync(folder);
  assert.equal(path.dirname(resolved), fs.realpathSync(os.tmpdir()));
  fs.rmSync(resolved, { recursive: true, force: true });
}

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "lv contracts test "));
  t.after(() => removeOwned(root));
  fs.mkdirSync(path.join(root, "web/src/contracts"), { recursive: true });
  for (const [i, name] of NAMES.entries()) fs.writeFileSync(path.join(root, "web", name), [JSON_BYTES, TS_BYTES][i]);
  const calls = [];
  const dependencies = {
    root, env: {},
    exportSchema: (appRoot, python, directory) => {
      calls.push({ appRoot, python, directory });
      return JSON_BYTES;
    },
    buildTypes: async () => TS_BYTES,
  };
  const snapshot = () => NAMES.map((name) => {
    const file = path.join(root, "web", name);
    return fs.existsSync(file) ? { bytes: fs.readFileSync(file), mtime: fs.statSync(file, { bigint: true }).mtimeNs } : null;
  });
  return { root, calls, dependencies, snapshot };
}

test("repeated checks preserve bytes/mtime and clean independent directories", async (t) => {
  const f = fixture(t);
  const before = f.snapshot();
  for (let i = 0; i < 2; i++) {
    assert.equal((await runContracts(["check"], f.dependencies)).code, 0);
    assert.deepEqual(f.snapshot(), before);
  }
  assert.equal(f.calls.length, 2);
  assert.notEqual(f.calls[0].directory, f.calls[1].directory);
  for (const call of f.calls) assert.equal(fs.existsSync(call.directory), false);
});

for (const name of NAMES) {
  for (const kind of ["different", "missing"]) {
    test(kind + " " + name + " fails without repairing the baseline", async (t) => {
      const f = fixture(t);
      const filename = path.join(f.root, "web", name);
      if (kind === "missing") fs.unlinkSync(filename);
      else fs.appendFileSync(filename, "drift");
      const before = f.snapshot();
      const result = await runContracts(["check"], f.dependencies);
      assert.equal(result.code, 1);
      assert.deepEqual(result.messages, [kind + ": " + name]);
      assert.deepEqual(f.snapshot(), before);
    });
  }
}

for (const args of [[], ["unknown"], ["check", "--out-dir", "elsewhere"], ["check", "--redocly", "a.yml"],
  ["check", "--python"], ["check", "--python", ""], ["check", "--python", "one", "--python", "two"]]) {
  test("unsupported arguments fail before export: " + JSON.stringify(args), async (t) => {
    const f = fixture(t);
    const before = f.snapshot();
    assert.equal((await runContracts(args, f.dependencies)).code, 2);
    assert.equal(f.calls.length, 0);
    assert.deepEqual(f.snapshot(), before);
  });
}

test("interpreter precedence preserves an executable path with spaces", () => {
  const env = { LV_TRANS_CONTRACT_PYTHON: "env python.exe" };
  assert.equal(parseOptions(["check", "--python", "explicit python.exe"], env).python, "explicit python.exe");
  assert.equal(parseOptions(["check"], env).python, "env python.exe");
  assert.match(parseOptions(["check"], {}).python, /[\\/]\.venv[\\/]/);
  assert.throws(() => parseOptions(["check"], { LV_TRANS_CONTRACT_PYTHON: "" }));
});

test("Python launch uses isolated argv without shell or fallback", () => {
  const calls = [];
  const spawn = (python, args, options) => {
    calls.push({ python, args, options });
    return { status: 0, stdout: JSON_BYTES.toString().replace(/\n/g, "\r\n") };
  };
  assert.deepEqual(exportSchema("app root", "python path.exe", "temp dir", spawn), JSON_BYTES);
  assert.equal(calls[0].python, "python path.exe");
  assert.deepEqual(calls[0].args.slice(0, 5), ["-I", "-X", "utf8", "-B", "-c"]);
  assert.equal(calls[0].args.at(-1), "app root");
  assert.equal(calls[0].options.shell, false);
  assert.equal(calls[0].options.windowsHide, true);
  assert.equal(calls[0].options.cwd, "temp dir");
  let attempts = 0;
  assert.throws(() => exportSchema("root", "bad", "temp", () => {
    attempts++;
    return { error: new Error("ENOENT") };
  }), /ENOENT/);
  assert.equal(attempts, 1);
  assert.throws(() => exportSchema("root", "bad", "temp", () => ({ status: 1, stderr: "missing fastapi" })), /missing fastapi/);
});

for (const stage of ["exportSchema", "buildTypes"]) {
  test(stage + " failure leaves baselines intact and removes temporary data", async (t) => {
    const f = fixture(t);
    const before = f.snapshot();
    let directory;
    const original = f.dependencies.exportSchema;
    f.dependencies.exportSchema = (...args) => {
      directory = args[2];
      if (stage === "exportSchema") throw new Error("export failure");
      return original(...args);
    };
    if (stage === "buildTypes") f.dependencies.buildTypes = () => { throw new Error("missing dependency"); };
    assert.equal((await runContracts(["check"], f.dependencies)).code, 2);
    assert.deepEqual(f.snapshot(), before);
    assert.equal(fs.existsSync(directory), false);
  });
}

test("invalid output path fails before exporting or writing", async (t) => {
  const f = fixture(t);
  const target = path.join(f.root, "wrong output");
  fs.writeFileSync(target, "keep");
  const result = await runContracts(["generate", "--out-dir", target], f.dependencies);
  assert.equal(result.code, 2);
  assert.equal(f.calls.length, 0);
  assert.equal(fs.readFileSync(target, "utf8"), "keep");
});

test("baseline directory and unsupported configuration fail before exporting", async (t) => {
  const f = fixture(t);
  const filename = path.join(f.root, "web", NAMES[0]);
  fs.unlinkSync(filename);
  fs.mkdirSync(filename);
  assert.equal((await runContracts(["check"], f.dependencies)).code, 2);
  assert.equal(f.calls.length, 0);
  fs.rmdirSync(filename);
  fs.writeFileSync(filename, JSON_BYTES);
  fs.writeFileSync(path.join(f.root, "web/redocly.yaml"), "unsupported: true");
  assert.equal((await runContracts(["check"], f.dependencies)).code, 2);
  assert.equal(f.calls.length, 0);
});

test("bad JSON, unsupported version and nonlocal refs are refused", () => {
  for (const value of ["{", '{"openapi":"4.0.0","paths":{}}',
    '{"openapi":"3.1.0","paths":{},"$ref":"https://example.invalid/schema"}',
    '{"openapi":"3.1.0","paths":{},"$ref":"file.json#/x"}']) {
    assert.throws(() => validateSchema(Buffer.from(value)));
  }
});

test("empty generated types fail before any baseline write", async (t) => {
  const f = fixture(t);
  const before = f.snapshot();
  f.dependencies.buildTypes = async () => Buffer.alloc(0);
  assert.equal((await runContracts(["generate"], f.dependencies)).code, 2);
  assert.deepEqual(f.snapshot(), before);
});

test("explicit generate/openapi write only declared destinations", async (t) => {
  const f = fixture(t);
  const before = f.snapshot();
  const destination = path.join(f.root, "generated contracts");
  assert.equal((await runContracts(["generate", "--out-dir", destination], f.dependencies)).code, 0);
  assert.deepEqual(fs.readFileSync(path.join(destination, NAMES[0])), JSON_BYTES);
  assert.deepEqual(fs.readFileSync(path.join(destination, NAMES[1])), TS_BYTES);
  const jsonOnly = path.join(f.root, "json only");
  assert.equal((await runContracts(["openapi", "--out-dir", jsonOnly], f.dependencies)).code, 0);
  assert.deepEqual(fs.readdirSync(jsonOnly), [NAMES[0]]);
  assert.deepEqual(f.snapshot(), before);
});

test("cleanup failure cannot report success", async (t) => {
  const f = fixture(t);
  const before = f.snapshot();
  let directory;
  f.dependencies.remove = (folder) => { directory = folder; throw new Error("cleanup denied"); };
  const result = await runContracts(["check"], f.dependencies);
  try {
    assert.equal(result.code, 2);
    assert.match(result.messages.join("\n"), /cleanup denied/);
    assert.deepEqual(f.snapshot(), before);
  } finally {
    removeOwned(directory);
  }
});


for (const version of ["3.0.3", "3.1.0"]) {
  for (const kind of ["mapping", "externalValue"]) {
    for (const reference of ["https://example.invalid/schema", "./local/schema.json", "../private.json"]) {
      test(version + " " + kind + " refuses " + reference + " before type generation", async (t) => {
        const f = fixture(t);
        const before = f.snapshot();
        const schema = JSON.parse(JSON_BYTES);
        schema.openapi = version;
        schema.components = kind === "mapping"
          ? { schemas: { Item: { discriminator: { propertyName: "kind", mapping: { item: reference } } } } }
          : { examples: { item: { externalValue: reference } } };
        f.dependencies.exportSchema = () => Buffer.from(JSON.stringify(schema));
        let calls = 0;
        f.dependencies.buildTypes = () => { calls++; return TS_BYTES; };
        const result = await runContracts(["check"], f.dependencies);
        assert.equal(result.code, 2);
        assert.equal(calls, 0);
        assert.deepEqual(f.snapshot(), before);
      });
    }
  }
  test(version + " local discriminator mapping remains supported", () => {
    const schema = JSON.parse(JSON_BYTES);
    schema.openapi = version;
    schema.components = { schemas: { Item: { discriminator: { mapping: { item: "#/components/schemas/Child" } } } } };
    assert.deepEqual(validateSchema(Buffer.from(JSON.stringify(schema))), schema);
  });
}

test("relative interpreter paths resolve before changing child cwd", () => {
  const relative = path.join(".", ".venv", "Scripts", "python.exe");
  assert.equal(parseOptions(["check", "--python", relative], {}).python, path.resolve(relative));
  assert.equal(parseOptions(["check"], { LV_TRANS_CONTRACT_PYTHON: relative }).python, path.resolve(relative));
  assert.equal(parseOptions(["check", "--python", "python"], {}).python, "python");
});


for (const version of ["3.0.3", "3.1.0"]) {
  for (const kind of ["discriminator", "mapping"]) {
    test(version + " indirect " + kind + " cannot hide an external reference", async (t) => {
      const f = fixture(t);
      const before = f.snapshot();
      const schema = JSON.parse(JSON_BYTES);
      schema.openapi = version;
      schema.components = { schemas: { Item: { discriminator: kind === "discriminator"
        ? { $ref: "#/x-disc" }
        : { propertyName: "kind", mapping: { $ref: "#/x-mapping" } } } } };
      schema["x-disc"] = { propertyName: "kind", mapping: { item: "https://example.invalid/item.json" } };
      schema["x-mapping"] = { item: "../private.json" };
      f.dependencies.exportSchema = () => Buffer.from(JSON.stringify(schema));
      let calls = 0;
      f.dependencies.buildTypes = () => { calls++; return TS_BYTES; };
      assert.equal((await runContracts(["check"], f.dependencies)).code, 2);
      assert.equal(calls, 0);
      assert.deepEqual(f.snapshot(), before);
    });
  }
}
