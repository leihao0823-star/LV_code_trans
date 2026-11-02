"""Run explicitly authorized owned-resource fixtures; the strict runner is unchanged.

These trusted native C fixtures are not an OS network sandbox or qualified runner.
Python descendants install the audit guard before loading the requested program.
"""
from __future__ import annotations

import argparse
import atexit
import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
import traceback

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.modules["scripts.run_owned_resource_tests"] = sys.modules[__name__]

from scripts.run_architecture_benchmark import OfflinePolicy, within

STRICT_SHA256 = "f1e68b6c12dfbddbb975314843a774053c555d7aaf682ef71a160007caed4313"
AUTHORIZATION = "owned-resource-fixtures-v1"
GROUP_NODES = {'c': ['tests/test_c_gen_structures.py::test_shift_register_output_compiles_with_msvc', 'tests/test_c_typed_runtime.py::test_c_runtime_array_build_shape_padding_and_ownership', 'tests/test_c_typed_runtime.py::test_c_runtime_allocation_failure_overflow_and_cleanup', 'tests/test_c_typed_runtime.py::test_c_runtime_timestamp_clock_and_array_scalar_arithmetic', 'tests/test_topology_pipeline.py::test_real_topology_scalar_c_call_compiles_without_promoting_proof', 'tests/test_topology_pipeline.py::test_real_explicit_c_chain_uses_actual_layout_without_promoting_proof', 'tests/test_transpiler.py::test_shift_register_output_compiles_with_msvc', 'tests/test_typed_c_codegen.py::test_legacy_scalar_subvi_outputs_compile_and_run[False]', 'tests/test_typed_c_codegen.py::test_legacy_scalar_subvi_outputs_compile_and_run[True]', 'tests/test_typed_c_codegen.py::test_legacy_c_call_uses_declared_order_symbol_and_collision_free_temporaries', 'tests/test_typed_c_codegen.py::test_c_generated_inline_constant_and_sequential_sum', 'tests/test_typed_c_codegen.py::test_c_generated_panel_adapter_rectangular_empty_and_unequal_arrays', 'tests/test_typed_c_codegen.py::test_c_generated_outputs_are_transactional_on_allocation_failure', 'tests/test_typed_c_codegen.py::test_c_generated_multiple_bounds_and_simultaneous_shift_updates', 'tests/test_typed_c_codegen.py::test_c_generated_waveform_matches_math_oracle_and_fixed_1904_clock', 'tests/test_typed_c_codegen.py::test_c_subvi_result_does_not_rebind_same_named_public_input', 'tests/test_typed_c_codegen.py::test_c_generated_parent_links_and_calls_actual_child', 'tests/test_typed_c_codegen.py::test_i32_boundaries_match_actual_python_and_c_algorithms'], 'node': ['tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[none]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[memory_parse]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[memory_stop]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[server_stop]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[server_parse]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[edge_wait]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[server_wait]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[round_write]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[jobs]', 'tests/test_workbench_browser.py::test_actual_driver_cleanup_stages_continue_after_injected_failures[launch_log_first]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[none]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[canonical]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[wrong_case]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[multiple]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[out_of_range]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[retest]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[cell]', 'tests/test_workbench_browser.py::test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection[formal]'], 'pool': ['tests/test_agent_coordinator.py::test_parallel_parse_matches_sync_hashes_and_tasks_overlap', 'tests/test_agent_coordinator.py::test_parallel_cancellation_never_reports_unfinished_tasks_as_success'], 'docs': ['tests/test_project_docs.py::test_check_and_historical_replay_are_read_only'], 'tk': ['tests/test_reentrancy_audit.py::test_gui_start_without_target_warns_and_stays_idle', 'tests/test_reentrancy_audit.py::test_gui_target_and_output_validation', 'tests/test_reentrancy_audit.py::test_gui_close_guard_while_running']}
GROUP_COUNTS = {"c": 18, "node": 18, "pool": 2, "docs": 1, "tk": 3}
DEADLINES = {"c": 45, "node": 15, "pool": 40, "docs": 150, "tk": 20}
NODE_DEADLINES = {"c": 120, "node": 30, "pool": 45, "docs": 330, "tk": 25}
_ACTIVE = None

NODE_GUARD = r"""
'use strict';
const fs = require('node:fs'), path = require('node:path');
const originalWrite = fs.writeFileSync.bind(fs);
const receipt = process.env.OWNED_NODE_RECEIPT;
const preloadSha = require('node:crypto').createHash('sha256').update(fs.readFileSync(__filename)).digest('hex');
const roots = JSON.parse(process.env.OWNED_NODE_READ_ROOTS);
const output = path.resolve(process.env.OWNED_NODE_OUTPUT);
const violations = [];
function inside(value, root) {
  const rel = path.relative(root, path.resolve(String(value)));
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}
function deny(operation) {
  violations.push(operation);
  throw new Error('owned-node-profile denied ' + operation);
}
for (const name of ['connect', 'createConnection']) require('node:net')[name] = () => deny('network');
require('node:net').Socket.prototype.connect = () => deny('network');
require('node:net').Server.prototype.listen = () => deny('listener');
require('node:tls').connect = () => deny('tls');
require('node:dgram').createSocket = () => deny('datagram');
for (const name of ['lookup', 'resolve', 'resolve4', 'resolve6', 'reverse'])
  require('node:dns')[name] = () => deny('dns');
for (const module of ['node:http', 'node:https'])
  for (const name of ['request', 'get']) require(module)[name] = () => deny('http');
globalThis.fetch = () => deny('fetch');
for (const name of ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork'])
  require('node:child_process')[name] = () => deny('child');
for (const name of ['writeFileSync', 'appendFileSync', 'mkdirSync', 'unlinkSync', 'rmdirSync',
                    'rmSync', 'renameSync', 'copyFileSync', 'chmodSync']) {
  const original = fs[name];
  if (!original) continue;
  fs[name] = function(...args) {
    if (!inside(args[0], output)) return deny('fs-write');
    if (['renameSync', 'copyFileSync'].includes(name) && !inside(args[1], output))
      return deny('fs-write-destination');
    return original.apply(fs, args);
  };
}
for (const name of ['readFileSync', 'openSync']) {
  const original = fs[name];
  fs[name] = function(...args) {
    if (typeof args[0] !== 'number' && !roots.some(root => inside(args[0], root)))
      return deny('fs-read');
    if (name === 'openSync' && /[wa+]/.test(String(args[1])) && !inside(args[0], output))
      return deny('fs-open-write');
    return original.apply(fs, args);
  };
}
require('node:module').syncBuiltinESMExports();
process.on('exit', code => {
  originalWrite(receipt, JSON.stringify({pid:process.pid, version:process.version,
    preload:true, preload_sha256:preloadSha, permission_flags:process.execArgv, violations, exit_code:code}));
  if (violations.length) process.exitCode = 70;
});
"""


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    Path(path).write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def journal(path, value):
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False) + "\n")
        stream.flush()


def clean_environment(extra=None):
    names = ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT",
             "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "NUMBER_OF_PROCESSORS")
    env = {name: os.environ[name] for name in names if name in os.environ}
    env.update({name: os.environ[name] for name in
                ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")
                if name in os.environ})
    env.update(PATH=str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"),
               PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    if extra:
        env.update(extra)
    return env


class WindowsJob:
    """Child-only Job, assigned while suspended; closing kills remaining members."""

    def __init__(self, limit):
        if os.name != "nt":
            raise RuntimeError("owned resource profiles currently require Windows")
        from ctypes import wintypes as w
        size = ctypes.c_size_t

        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", w.DWORD), ("min_working", size), ("max_working", size),
                        ("active_limit", w.DWORD), ("affinity", size),
                        ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", Counters), ("process_memory", size),
                        ("job_memory", size), ("peak_process", size), ("peak_job", size)]

        class Accounting(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in
                        ("user", "kernel", "period_user", "period_kernel")] + [
                            ("faults", w.DWORD), ("total", w.DWORD),
                            ("active", w.DWORD), ("terminated", w.DWORD)]

        self.accounting_type = Accounting
        self.finished = None
        self.cleanup_observations = []
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = w.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
        self.kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID]
        self.kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        self.kernel.CloseHandle.argtypes = [w.HANDLE]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        limits.basic.flags = 0x2000 | 0x8 | 0x100  # kill-on-close, active count, process memory
        limits.basic.active_limit = limit
        limits.process_memory = 1024 * 1024 * 1024
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            closed = bool(self.kernel.CloseHandle(self.handle))
            self.handle = None
            raise RuntimeError("Job limits failed; CloseHandle=%s: %s" % (closed, error))

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process)):
            raise ctypes.WinError(ctypes.get_last_error())

    def record(self):
        info = self.accounting_type()
        if not self.kernel.QueryInformationJobObject(
                self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            raise ctypes.WinError(ctypes.get_last_error())
        class ProcessIds(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                        ("ids", ctypes.c_size_t * 256)]
        ids = ProcessIds()
        if not self.kernel.QueryInformationJobObject(
                self.handle, 3, ctypes.byref(ids), ctypes.sizeof(ids), None):
            raise ctypes.WinError(ctypes.get_last_error())
        for pid in ids.ids[:ids.count]:
            self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            self.kernel.OpenProcess.restype = wintypes.HANDLE
            handle = self.kernel.OpenProcess(0x1000, False, pid)
            observation = {"pid": pid, "query_only": True}
            if handle:
                try:
                    image = ctypes.create_unicode_buffer(32768)
                    length = wintypes.DWORD(len(image))
                    self.kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                                       wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
                    if self.kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
                        observation["image"] = image.value
                    stamps = [wintypes.FILETIME() for unused in range(4)]
                    self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
                    if self.kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in stamps)):
                        observation["creation_filetime"] = (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime
                finally:
                    observation["query_handle_closed"] = bool(self.kernel.CloseHandle(handle))
                if not observation["query_handle_closed"]:
                    raise RuntimeError("Job observation handle close failed")
            else:
                observation["query_error"] = ctypes.get_last_error()
            if observation not in self.cleanup_observations:
                self.cleanup_observations.append(observation)
        return {"total_processes": info.total, "active_processes": info.active,
                "terminated_processes": info.terminated, "active_process_ids": list(ids.ids[:ids.count])}

    def close_expected_helper(self, pin, pid):
        """Stop only a pinned, still-owned compiler auxiliary after direct exits."""
        kernel = self.kernel
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x101001, False, pid)  # query, synchronize, terminate
        row = {"pid": pid, "pin": pin, "cleanup": "planned-owned-compiler-auxiliary"}
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            image = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(image))
            kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                         wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
                raise ctypes.WinError(ctypes.get_last_error())
            row["image"] = image.value
            member = wintypes.BOOL()
            kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
            if not kernel.IsProcessInJob(handle, self.handle, ctypes.byref(member)) or not member.value:
                raise PermissionError("auxiliary is not in this owned Job")
            row["membership_verified_on_held_handle"] = True
            if (os.path.normcase(image.value) != os.path.normcase(pin["path"]) or
                    digest(image.value) != pin["sha256"]):
                raise PermissionError("unregistered native auxiliary")
            row["image_sha256"] = pin["sha256"]
            stamps = [wintypes.FILETIME() for unused in range(4)]
            kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in stamps)):
                raise ctypes.WinError(ctypes.get_last_error())
            row["creation_filetime"] = (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            if not kernel.TerminateProcess(handle, 74):
                raise ctypes.WinError(ctypes.get_last_error())
            row["termination_requested"] = True
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            row["wait_result"] = kernel.WaitForSingleObject(handle, 5000)
            code = wintypes.DWORD()
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise ctypes.WinError(ctypes.get_last_error())
            row["actual_exit_code"] = code.value
            if row["wait_result"] != 0 or code.value != 74:
                raise RuntimeError("planned auxiliary exit was not confirmed")
        finally:
            row["held_handle_closed"] = bool(kernel.CloseHandle(handle))
            self.planned_helper_cleanup.append(row)
        if not row["held_handle_closed"]:
            raise RuntimeError("planned auxiliary handle close failed")

    def finish(self, expected_helper=None):
        if self.finished is not None:
            return self.finished
        before = after = None
        errors = []
        self.planned_helper_cleanup = []
        forced = False
        try:
            end = time.monotonic() + 5
            while self.record()["active_processes"] and time.monotonic() < end:
                time.sleep(0.02)
            before = self.record()
            if before["active_processes"]:
                if expected_helper:
                    for pid in before["active_process_ids"]:
                        self.close_expected_helper(expected_helper, pid)
                remaining = self.record()
                forced = bool(remaining["active_processes"])
            if forced:
                if not self.kernel.TerminateJobObject(self.handle, 71):
                    raise ctypes.WinError(ctypes.get_last_error())
                end = time.monotonic() + 5
                while self.record()["active_processes"] and time.monotonic() < end:
                    time.sleep(0.02)
            after = self.record()
        except BaseException:
            errors.append(traceback.format_exc())
            forced = True
            try:
                if not self.kernel.TerminateJobObject(self.handle, 71):
                    raise ctypes.WinError(ctypes.get_last_error())
                end = time.monotonic() + 5
                while self.record()["active_processes"] and time.monotonic() < end:
                    time.sleep(0.02)
                after = self.record()
            except BaseException:
                errors.append(traceback.format_exc())
        finally:
            closed = bool(self.kernel.CloseHandle(self.handle))
            if closed:
                self.handle = None
            else:
                errors.append("CloseHandle failed: %s" % ctypes.get_last_error())
        self.finished = {"before_cleanup": before, "after_cleanup": after,
                         "forced_cleanup": before is None or forced,
                         "job_handle_closed": closed, "cleanup_errors": errors,
                         "cleanup_process_observations": self.cleanup_observations,
                         "planned_helper_cleanup": self.planned_helper_cleanup}
        return self.finished


class OwnedPolicy(OfflinePolicy):
    def __init__(self, manifest, group, output, child=False):
        self.manifest = manifest
        self.group = group
        self.child = child
        self.current = None
        self.spawn_count = 0
        self.launches = []
        self.compiled = {}
        self.process_handles = []
        self.pending = threading.local()
        self.lock = threading.RLock()
        super().__init__(Path(manifest["root"]), Path(output), allow_test_io=True)
        self.output.mkdir(parents=True, exist_ok=True)
        self.runtime.extend(Path(path) for path in manifest.get("read_roots", []))
        self.job = None if child else WindowsJob(2 if group == "pool" else (4 if group == "c" else 1))
        self.original_popen = subprocess.Popen

    def audit(self, event, args):
        if event == "_winapi.CreateProcess":
            # CPython 3.8.0 reports a malformed command-line string here. The
            # wrapped CreateProcess validates the real arguments before this
            # synchronous native call; never use the damaged audit field as authority.
            launch = getattr(self.pending, "native_call", None)
            self.pending.native_call = None
            if launch is None or len(args) != 3:
                self.violations.append("unbound-native-audit")
                raise PermissionError("native audit without validated one-use wrapper call")
            launch["native_audit_observed"] = {"application": args[0],
                                               "commandline": args[1], "cwd": args[2]}
            launch["native_authority"] = "exact real CreateProcess wrapper arguments, single-use token"
            return super().audit(event, args)
        expected = getattr(self.pending, "audit_events", {})
        if event in expected:
            wanted = expected.pop(event)
            if args == wanted:
                return
            self.violations.append("owned-audit-tuple-mismatch:" + event)
            raise PermissionError("audit tuple differs from one-use launch authority")
        return super().audit(event, args)

    def tool(self, name):
        row = self.manifest["tools"][name]
        path = Path(row["path"])
        if not path.is_file() or digest(path) != row["sha256"]:
            raise PermissionError("tool identity changed: " + name)
        return str(path)

    def own(self, path):
        path = Path(path).resolve()
        if not within(path, self.output):
            raise PermissionError("path outside owned output: " + str(path))
        return path

    def _validate(self, command, options):
        if self.child or self.current not in self.manifest["groups"][self.group]:
            raise PermissionError("no node launch authority")
        if options.get("shell") or options.get("executable") or not isinstance(command, (list, tuple)):
            raise PermissionError("no shell/executable override")
        allowed_options = {"stdin", "stdout", "stderr", "cwd", "env", "text", "encoding", "errors",
                           "universal_newlines", "bufsize", "close_fds", "shell"}
        if set(options) - allowed_options or options.get("close_fds", True) is not True:
            raise PermissionError("undeclared Popen options or broad handle inheritance")
        argv = [str(value) for value in command]
        cwd = Path(options.get("cwd") or self.root).resolve()
        pins = []
        kind = None
        if self.group == "node":
            expected = self.manifest["node_plans"][self.current]
            if argv != expected:
                raise PermissionError("Node argv/source mismatch")
            node = self.tool("node")
            receipt = self.output / ("node-%03d.json" % len(self.launches))
            preload = self.output / "owned-node-guard.cjs"
            if preload.read_bytes() != NODE_GUARD.encode("utf-8"):
                raise PermissionError("Node preload changed")
            argv = [node, "--permission", "--allow-fs-read=" + str(self.output),
                    "--allow-fs-read=" + str(Path(node).parent),
                    "--allow-fs-write=" + str(self.output), "--require", str(preload)] + argv[1:]
            options["env"] = clean_environment({
                "OWNED_NODE_RECEIPT": str(receipt), "OWNED_NODE_OUTPUT": str(self.output),
                "OWNED_NODE_READ_ROOTS": json.dumps([str(self.output), str(Path(node).parent)]),
            })
            kind = "node"
            pins = [{"eval_sha256": hashlib.sha256(expected[3].encode()).hexdigest(),
                     "preload_sha256": digest(preload), "receipt": str(receipt)}]
        elif self.group == "docs":
            allowed = [str(Path(sys.executable)), "-I", "-B",
                       str(self.root / "scripts/check_project_docs.py")]
            if argv[:4] != allowed or len(argv) != 5 or argv[4] not in ("--check", "--replay-evidence"):
                raise PermissionError("docs CLI argv mismatch")
            flag = argv[4]
            payload = self.bootstrap_payload("docs", flag=flag)
            code = bootstrap_source(payload) + ";run_document_cli(" + repr(flag) + ")"
            argv = [sys.executable, "-I", "-B", "-c", code]
            options["env"] = clean_environment()
            kind = "python-docs"
            pins = [{"script_sha256": digest(self.root / "scripts/check_project_docs.py"),
                     "bootstrap_sha256": hashlib.sha256(code.encode()).hexdigest()}]
        elif self.group == "c":
            if Path(argv[0]).name.lower() == "cmd.exe":
                if len(argv) != 4 or argv[1:3] != ["/d", "/c"]:
                    raise PermissionError("MSVC environment argv mismatch")
                script = self.own(argv[3])
                expected = '@call "' + self.tool("vcvars") + '" >nul\n@set\n'
                if script.read_text(encoding="utf-8").replace("\r\n", "\n").lower() != expected.lower():
                    raise PermissionError("MSVC environment source mismatch")
                argv[0] = self.tool("cmd32" if struct.calcsize("P") == 4 else "cmd64")
                # VsDevCmd otherwise starts a background PowerShell telemetry
                # helper. This variable applies only to this owned child.
                options["env"] = clean_environment({"VSCMD_SKIP_SENDTELEMETRY": "1"})
                pins = [{"path": str(script), "sha256": digest(script)}]
                kind = "msvc-environment"
            elif Path(argv[0]).name.lower() == "cl.exe":
                argv[0] = self.tool("cl")
                if len(argv) != 7 or argv[1:5] != ["/nologo", "/W4", "/WX", "/c"]:
                    raise PermissionError("MSVC compile flags mismatch")
                source = self.own(argv[5])
                obj = self.own(argv[6][3:]) if argv[6].startswith("/Fo") else None
                if not obj or source.suffix != ".c" or obj.suffix != ".obj" or not within(cwd, self.output):
                    raise PermissionError("MSVC compile paths mismatch")
                provided = options.get("env") or {}
                keep = clean_environment()
                for key, value in provided.items():
                    if key.upper() in ("PATH", "INCLUDE", "LIB", "LIBPATH", "VCTOOLSINSTALLDIR",
                                      "WINDOWSSDKDIR", "WINDOWSSDKVERSION", "UCRTVERSION",
                                      "UNIVERSALCRTSDKDIR", "VSCMD_ARG_TGT_ARCH"):
                        keep[key] = value
                options["env"] = keep
                pins = [{"path": str(source), "sha256": digest(source)}]
                kind = "msvc-compile"
            elif Path(argv[0]).name.lower() in ("clang", "clang.exe"):
                argv[0] = self.tool("clang")
                if argv[1:5] != ["-std=c11", "-Wall", "-Wextra", "-Werror"] or "-o" not in argv:
                    raise PermissionError("Clang flags mismatch")
                stop = argv.index("-o")
                if stop < 6 or stop + 2 != len(argv) or not within(cwd, self.output):
                    raise PermissionError("Clang argv shape mismatch")
                for source in argv[5:stop]:
                    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.c", source):
                        raise PermissionError("Clang source token mismatch")
                    self.own(cwd / source)
                executable = self.own(argv[-1])
                if executable.suffix != ".exe":
                    raise PermissionError("Clang output suffix mismatch")
                pins = [{"path": str(p), "sha256": digest(p)}
                        for p in sorted(cwd.iterdir()) if p.is_file()]
                options["env"] = clean_environment()
                kind = "clang-compile"
            else:
                executable = self.own(argv[0])
                if len(argv) != 1 or str(executable) not in self.compiled:
                    raise PermissionError("no successful compile receipt for executable")
                if digest(executable) != self.compiled[str(executable)]:
                    raise PermissionError("compiled executable identity changed")
                options["env"] = clean_environment()
                pins = [{"path": str(executable), "sha256": digest(executable)}]
                kind = "compiled-fixture"
        if not kind:
            raise PermissionError("launch not in this profile")
        options["creationflags"] = options.get("creationflags", 0) | 0x08000000  # no console window
        return argv, kind, pins

    def bootstrap_payload(self, role, **extra):
        data = {"manifest_file": self.manifest["manifest_file"],
                "manifest_file_sha256": self.manifest["manifest_file_sha256"],
                "root": str(self.root), "group": self.group, "output": str(self.output),
                "node": self.current, "role": role}
        data.update(extra)
        return base64.b64encode(json.dumps(data, ensure_ascii=False).encode()).decode("ascii")

    def validate_worker_request(self, kwargs):
        if (set(kwargs) != {"parent_pid", "pipe_handle"} or kwargs["parent_pid"] != os.getpid() or
                type(kwargs["pipe_handle"]) is not int or kwargs["pipe_handle"] <= 0):
            raise PermissionError("invalid spawn handle authority")
        if self.child or self.current not in self.manifest["groups"]["pool"] or self.spawn_count >= 2:
            raise PermissionError("maximum two declared workers per node")

    def install_controls(self):
        self.install(allow_lock_child=False, protect_ai_config=True)
        import _winapi
        policy = self
        create_process = _winapi.CreateProcess

        def create(application, commandline, pa, ta, inherit, flags, env, cwd, startup):
            token = getattr(policy.pending, "token", None)
            if token is None:
                policy.violations.append("_winapi.CreateProcess")
                raise PermissionError("native launch without an owned authority token")
            policy.pending.token = None
            if token.get("expected_commandline") != commandline:
                policy.violations.append("native-commandline-mismatch")
                raise PermissionError("native command line differs from authority token")
            if application is not None and os.path.normcase(os.fsdecode(application)) != os.path.normcase(token["actual_argv"][0]):
                raise PermissionError("native executable differs from authority token")
            if cwd != token.get("expected_cwd") or env != token.get("expected_env"):
                raise PermissionError("native cwd/environment differs from authority token")
            if flags != token["expected_flags"] or pa is not None or ta is not None:
                raise PermissionError("native creation options differ from authority token")
            if token["kind"] == "python-pool-worker":
                if inherit or startup is not None:
                    raise PermissionError("worker handle inheritance differs from spawn contract")
            elif startup is not None:
                allowed_handles = {int(value) for value in
                    (startup.hStdInput, startup.hStdOutput, startup.hStdError) if value}
                listed = set((startup.lpAttributeList or {}).get("handle_list", ()))
                if listed - allowed_handles or len(listed) > 3 or (inherit and not listed):
                    raise PermissionError("unexpected inherited child handles")
            hp = ht = None
            try:
                policy.pending.native_call = token
                hp, ht, pid, tid = create_process(
                    application, commandline, pa, ta, inherit, flags | 0x4,
                    env, cwd, startup)
                policy.job.assign(hp)
                duplicate = _winapi.DuplicateHandle(
                    _winapi.GetCurrentProcess(), hp, _winapi.GetCurrentProcess(),
                    0, False, _winapi.DUPLICATE_SAME_ACCESS)
                policy.process_handles.append((token, duplicate))
                token["creation_handle_held_until_exit"] = True
                import ctypes
                resume = ctypes.WinDLL("kernel32", use_last_error=True).ResumeThread
                resume.argtypes = [wintypes.HANDLE]
                resume.restype = wintypes.DWORD
                if resume(int(ht)) == 0xFFFFFFFF:
                    raise ctypes.WinError(ctypes.get_last_error())
                token["pid"] = pid
                token["assigned_before_resume"] = True
                return hp, ht, pid, tid
            except BaseException:
                if hp is not None:
                    _winapi.TerminateProcess(hp, 72)
                    token["failed_launch_wait"] = _winapi.WaitForSingleObject(hp, 5000)
                    token["failed_launch_exit"] = _winapi.GetExitCodeProcess(hp)
                    _winapi.CloseHandle(hp)
                if ht is not None:
                    _winapi.CloseHandle(ht)
                raise
            finally:
                policy.pending.audit_events = {}
                policy.pending.native_call = None

        _winapi.CreateProcess = create

        class OwnedPopen(policy.original_popen):
            def __init__(self, command, *args, **kwargs):
                if args:
                    raise PermissionError("positional Popen options are not in this profile")
                original = [str(x) for x in command] if isinstance(command, (list, tuple)) else str(command)
                try:
                    actual, kind, pins = policy._validate(command, kwargs)
                except BaseException:
                    policy.violations.append("owned-launch-denied")
                    raise
                self.owned_record = {"nodeid": policy.current, "original_argv": original,
                                     "actual_argv": actual, "kind": kind, "input_pins": pins,
                                     "started_utc": datetime.now(timezone.utc).isoformat()}
                policy.launches.append(self.owned_record)
                self.owned_record["expected_commandline"] = subprocess.list2cmdline(actual)
                self.owned_record["expected_cwd"] = os.fsdecode(kwargs["cwd"]) if kwargs.get("cwd") is not None else None
                self.owned_record["expected_env"] = kwargs.get("env")
                self.owned_record["expected_flags"] = kwargs.get("creationflags", 0)
                policy.pending.token = self.owned_record
                try:
                    policy.pending.audit_events = {"subprocess.Popen": (
                        None, self.owned_record["expected_commandline"],
                        self.owned_record["expected_cwd"], self.owned_record["expected_env"])}
                    super().__init__(actual, **kwargs)
                finally:
                    policy.pending.audit_events = {}
                    policy.pending.token = None

            def _record_exit(self):
                if "exit" in self.owned_record:
                    return
                self.owned_record["exit"] = self.returncode
                self.owned_record["finished_utc"] = datetime.now(timezone.utc).isoformat()
                if self.returncode == 0 and self.owned_record["kind"] == "clang-compile":
                    executable = Path(self.owned_record["actual_argv"][-1]).resolve()
                    policy.compiled[str(executable)] = digest(executable)
                    self.owned_record["compiled_executable"] = {
                        "path": str(executable), "sha256": policy.compiled[str(executable)]}

            def communicate(self, input=None, timeout=None):
                limit = DEADLINES[policy.group]
                try:
                    result = super().communicate(input=input, timeout=min(timeout, limit) if timeout else limit)
                    self._record_exit()
                    return result
                except subprocess.TimeoutExpired:
                    self.owned_record["timed_out"] = True
                    self.kill()
                    super().communicate(timeout=5)
                    self._record_exit()
                    raise

            def wait(self, timeout=None):
                limit = DEADLINES[policy.group]
                result = super().wait(timeout=min(timeout, limit) if timeout is not None else limit)
                self._record_exit()
                return result

        subprocess.Popen = OwnedPopen
        if not self.child and self.group == "pool":
            import multiprocessing.spawn as spawn
            def command_line(**kwargs):
                try:
                    self.validate_worker_request(kwargs)
                except PermissionError:
                    self.violations.append("worker-limit")
                    raise
                self.spawn_count += 1
                payload = self.bootstrap_payload("pool")
                code = bootstrap_source(payload) + (
                    ";from multiprocessing.spawn import spawn_main;spawn_main(parent_pid=%d,pipe_handle=%d)"
                    % (kwargs["parent_pid"], kwargs["pipe_handle"]))
                record = {"nodeid": self.current, "kind": "python-pool-worker",
                          "bootstrap_sha256": hashlib.sha256(code.encode()).hexdigest(),
                          "pipe_handle": kwargs["pipe_handle"], "parent_pid": os.getpid()}
                self.launches.append(record)
                actual = [sys.executable, "-I", "-B", "-c", code, "--multiprocessing-fork"]
                record["actual_argv"] = actual
                record["expected_commandline"] = ' '.join('"%s"' % value for value in actual)
                record.update(expected_cwd=None, expected_env=None, expected_flags=0)
                self.pending.token = record
                return actual
            spawn.get_command_line = command_line
        (self.output / "owned-node-guard.cjs").write_bytes(NODE_GUARD.encode("utf-8"))


def bootstrap_source(payload):
    data = json.loads(base64.b64decode(payload))
    return ("import sys;sys.path.insert(0," + repr(data["root"]) +
            ");from scripts.run_owned_resource_tests import child_bootstrap,run_document_cli;" +
            "child_bootstrap(" + repr(payload) + ")")


def expected_compiler_helper(policy):
    if policy.group != "c" or policy.violations or not policy.process_handles:
        return None
    import _winapi
    complete = True
    for launch, handle in policy.process_handles:
        launch["pre_cleanup_wait"] = _winapi.WaitForSingleObject(handle, 0)
        launch["pre_cleanup_exit_code"] = _winapi.GetExitCodeProcess(handle)
        complete = complete and launch["pre_cleanup_wait"] == 0 and launch["pre_cleanup_exit_code"] == 0
    return policy.manifest["tools"]["vctip"] if complete else None


def child_bootstrap(payload):
    global _ACTIVE
    data = json.loads(base64.b64decode(payload))
    path = Path(data["manifest_file"])
    if digest(path) != data["manifest_file_sha256"]:
        raise PermissionError("child frozen manifest changed")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(manifest_file=str(path), manifest_file_sha256=data["manifest_file_sha256"])
    verify_source(manifest)
    policy = OwnedPolicy(manifest, data["group"], data["output"], child=True)
    policy.current = data["node"]
    policy.install_controls()
    _ACTIVE = policy
    worker_file = policy.output / ("python-child-%s.json" % os.getpid())
    started = datetime.now(timezone.utc).isoformat()
    write_json(worker_file, {"pid": os.getpid(), "role": data["role"], "guard_installed_before_program": True,
                             "started_utc": started, "nodeid": data["node"], "state": "started"})
    def finished():
        loaded = [{"module": name, "path": str(Path(module.__file__).resolve()),
                   "sha256": digest(module.__file__)}
                  for name, module in list(sys.modules.items())
                  if name.startswith("lv_trans") and getattr(module, "__file__", None)]
        write_json(worker_file, {"pid": os.getpid(), "role": data["role"],
                                 "guard_installed_before_program": True, "started_utc": started,
                                 "finished_utc": datetime.now(timezone.utc).isoformat(),
                                 "nodeid": data["node"], "state": "finished",
                                 "guard_violations": policy.violations, "loaded_project_modules": loaded,
                                 "manifest_sha256": hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
                                 "protocol_sha256": digest(Path(__file__)),
                                 "source_bound": all(within(Path(row["path"]), policy.root / "lv_trans") for row in loaded)})
    atexit.register(finished)


def run_document_cli(flag):
    import runpy
    script = Path(_ACTIVE.manifest["root"]) / "scripts/check_project_docs.py"
    sys.argv = [str(script), flag]
    runpy.run_path(str(script), run_name="__main__")


class NativeGuiPermit:
    """Only the dedicated runner can supply the three pinned native GUI nodes."""

    def __init__(self, policy):
        self.policy = policy

    def allows(self, item):
        return (type(self.policy) is OwnedPolicy and _ACTIVE is self.policy and not self.policy.child and
                self.policy.group == "tk" and
                tuple(getattr(item, "_lv_real_requirements", ())) == ("native_gui",) and
                item.nodeid in self.policy.manifest["groups"]["tk"] and
                Path(item.path).resolve() == self.policy.root / "tests/test_reentrancy_audit.py" and
                Path(item.config.rootpath).resolve() == self.policy.root and
                digest(Path(item.path)) == self.policy.manifest["source_pins"]["tests/test_reentrancy_audit.py"])


def permits_native_gui(item):
    plugin = item.config.pluginmanager.get_plugin("owned-native-gui-permit")
    return type(plugin) is NativeGuiPermit and plugin.allows(item)


def verify_source(manifest):
    if manifest.get("authorization") != AUTHORIZATION or manifest.get("schema") != 1:
        raise PermissionError("explicit profile authorization missing")
    root = Path(manifest["root"]).resolve()
    if root != Path(__file__).resolve().parents[1]:
        raise PermissionError("runner must be imported from the selected source")
    required = {"pyproject.toml", "tests/conftest.py", "tests/test_c_typed_runtime.py",
                "scripts/run_owned_resource_tests.py", "scripts/run_architecture_benchmark.py",
                "scripts/run_test_layers.py", "scripts/run_reentrancy_audit.py",
                "scripts/run_workbench_browser.py", "web/scripts/browser-driver.mjs"}
    required.update(node.split("::", 1)[0] for nodes in GROUP_NODES.values() for node in nodes)
    required.update(path.relative_to(root).as_posix() for path in (root / "lv_trans").rglob("*.py"))
    if not required.issubset(manifest["source_pins"]):
        raise PermissionError("required program/test/protocol pins are missing")
    tool_names = {"node", "clang", "cmd32", "cmd64", "cl", "link", "vcvars", "vctip", "python"}
    if set(manifest["tools"]) != tool_names:
        raise PermissionError("toolchain pin inventory differs from profile schema")
    names = {"node": "node.exe", "clang": "clang.exe", "cmd32": "cmd.exe", "cmd64": "cmd.exe",
              "cl": "cl.exe", "link": "link.exe", "vcvars": "vcvars64.bat", "vctip": "vctip.exe", "python": "python.exe"}
    for name, row in manifest["tools"].items():
        # Keep the Sysnative access alias for a 32-bit interpreter; resolve()
        # would turn it back into redirected System32 before the actual read.
        path = Path(os.path.abspath(row["path"]))
        if (path.name.lower() != names[name] or
                any(part.lower() in (".aws", ".codex", ".agents", ".claude", ".git", "config", "mock") for part in path.parts) or
                digest(path) != row["sha256"]):
            raise PermissionError("pinned tool identity is invalid: " + name)
    expected_roots = {str(Path(os.path.abspath(value["path"])).parent) for value in manifest["tools"].values()}
    if set(manifest.get("read_roots", ())) != expected_roots or any(len(Path(path).parts) < 3 for path in expected_roots):
        raise PermissionError("read roots must be the exact pinned tool parents")
    if Path(manifest["tools"]["python"]["path"]).resolve() != Path(sys.executable).resolve():
        raise PermissionError("selected interpreter identity mismatch")
    if Path(manifest["tools"]["vctip"]["path"]).parent != Path(manifest["tools"]["cl"]["path"]).parent:
        raise PermissionError("compiler auxiliary must be the pinned compiler sibling")
    for group, count in GROUP_COUNTS.items():
        if manifest["groups"].get(group) != GROUP_NODES[group] or len(set(manifest["groups"].get(group, ()))) != count:
            raise ValueError("incorrect exact node inventory: " + group)
    for name, wanted in manifest["source_pins"].items():
        if not within((root / name).resolve(), root) or any(part in ("config", "mock", ".aws", ".git", ".agents", ".codex", ".claude") for part in Path(name).parts):
            raise PermissionError("invalid source pin path")
        if digest(root / name) != wanted:
            raise PermissionError("source identity changed: " + name)
    if digest(root / "scripts/run_architecture_benchmark.py") != STRICT_SHA256:
        raise PermissionError("original strict policy changed")
    native_root = Path(manifest["tools"]["vcvars"]["path"]).parents[3]
    for row in manifest.get("native_scripts", []):
        path = Path(row["path"])
        if not within(path, native_root) or path.suffix.lower() != ".bat" or digest(path) != row["sha256"]:
            raise PermissionError("native toolchain script identity changed")


def run(manifest, group, output, node=None):
    global _ACTIVE
    verify_source(manifest)
    root = Path(manifest["root"]).resolve()
    output = Path(output).resolve()
    if not within(output, root / "output") or output.exists():
        raise ValueError("new owned output under selected source/output required")
    output.mkdir(parents=True)
    os.chdir(str(root))
    sys.path.insert(0, str(root))
    policy = OwnedPolicy(manifest, group, output)
    _ACTIVE = policy
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_CURRENT_TEST", "PYTEST_DEBUG"):
        os.environ.pop(name, None)
    policy.install_controls()
    import pytest
    from scripts.run_test_layers import LayerReporter
    reporter = LayerReporter()
    roots = []
    progress = {"node": None, "deadline": None, "finished": False}
    def enforce_deadline():
        while not progress["finished"]:
            deadline = progress["deadline"]
            if deadline is not None and time.monotonic() > deadline:
                journal(output / "events.jsonl", {"kind": "hard_timeout", "nodeid": progress["node"]})
                write_json(output / "hard-timeout.json", {"nodeid": progress["node"], "seconds": NODE_DEADLINES[group]})
                policy.job.kernel.TerminateJobObject(policy.job.handle, 73)
                os._exit(73)
            time.sleep(0.05)
    threading.Thread(target=enforce_deadline, name="owned-profile-deadline", daemon=True).start()
    stack = (output / "timeout-stack.log").open("w", encoding="utf-8")
    if group == "tk":
        import tkinter
        original_init = tkinter.Tk.__init__
        def initialize(widget, *args, **kwargs):
            original_init(widget, *args, **kwargs)
            roots.append(widget)
        tkinter.Tk.__init__ = initialize

    class Events:
        def pytest_runtest_logstart(self, nodeid, location):
            policy.current = nodeid
            policy.spawn_count = 0
            progress.update(node=nodeid, deadline=time.monotonic() + NODE_DEADLINES[group])
            journal(output / "events.jsonl", {"kind": "start", "nodeid": nodeid})
            faulthandler.dump_traceback_later(DEADLINES[group] + 15, file=stack)

        def pytest_runtest_setup(self, item):
            if group == "c":
                module = sys.modules.get("test_c_typed_runtime")
                if module is None:
                    from importlib import import_module
                    module = import_module("test_c_typed_runtime")
                module._COMPILE_OUTPUT_ROOT = output / "c-runtime"

        def pytest_runtest_logreport(self, report):
            journal(output / "events.jsonl", {"kind": "report", "nodeid": report.nodeid,
                    "when": report.when, "outcome": report.outcome,
                    "longrepr": str(report.longrepr) if report.failed or report.skipped else None})

        def pytest_runtest_logfinish(self, nodeid, location):
            progress["deadline"] = None
            faulthandler.cancel_dump_traceback_later()
            journal(output / "events.jsonl", {"kind": "finish", "nodeid": nodeid,
                                            "guard_violations": list(policy.violations)})

    selected = [node] if node else manifest["groups"][group]
    if any(value not in manifest["groups"][group] for value in selected):
        raise ValueError("node outside selected exact group")
    arguments = ["-q", "-rs", "-p", "no:cacheprovider", "--capture=sys",
                 "-c", str(root / "pyproject.toml"), "--rootdir=" + str(root),
                 "--confcutdir=" + str(root), "--basetemp=" + str(output / "t")] + selected
    plugins = [reporter, Events()]
    if group == "tk":
        plugin = NativeGuiPermit(policy)
        # Explicit registration name is checked by conftest, never an environment bool.
        class Register:
            def pytest_configure(self, config):
                config.pluginmanager.register(plugin, "owned-native-gui-permit")
        plugins.append(Register())
    started = datetime.now(timezone.utc).isoformat()
    code = 1
    try:
        from contextlib import redirect_stdout, redirect_stderr
        with (output / "stdout.log").open("w", encoding="utf-8") as stdout, (
                output / "stderr.log").open("w", encoding="utf-8") as stderr, redirect_stdout(stdout), redirect_stderr(stderr):
            code = int(pytest.main(arguments, plugins=plugins))
    except BaseException:
        (output / "exception.txt").write_text(traceback.format_exc(), encoding="utf-8")
    faulthandler.cancel_dump_traceback_later()
    stack.close()
    progress["finished"] = True
    job = policy.job.finish(expected_helper=expected_compiler_helper(policy))
    gui_live = []
    for widget in roots:
        try:
            if widget.winfo_exists():
                gui_live.append(str(widget))
                widget.destroy()
        except Exception:
            pass
    children = []
    for path in sorted(output.glob("python-child-*.json")):
        children.append(json.loads(path.read_text(encoding="utf-8")))
    node_children = [json.loads(path.read_text(encoding="utf-8"))
                     for path in sorted(output.glob("node-[0-9]*.json"))]
    import _winapi
    for launch, handle in policy.process_handles:
        try:
            launch["exit_wait"] = _winapi.WaitForSingleObject(handle, 5000)
            launch["actual_exit_code"] = _winapi.GetExitCodeProcess(handle)
            launch["actual_exit_confirmed"] = launch["exit_wait"] == 0 and launch["actual_exit_code"] != 259
        finally:
            _winapi.CloseHandle(handle)
            launch["held_handle_closed"] = True
    expected_python = sum(row["kind"] in ("python-docs", "python-pool-worker") for row in policy.launches)
    manifest_sha = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    child_by_pid = {row.get("pid"): row for row in children}
    bad_child = len(child_by_pid) != expected_python
    for launch in policy.launches:
        if launch["kind"] not in ("python-docs", "python-pool-worker"):
            continue
        receipt = child_by_pid.get(launch.get("pid"), {})
        role = "docs" if launch["kind"] == "python-docs" else "pool"
        if (receipt.get("state") != "finished" or receipt.get("guard_violations") or
                receipt.get("role") != role or receipt.get("nodeid") != launch["nodeid"] or
                receipt.get("manifest_sha256") != manifest_sha or not receipt.get("source_bound") or
                receipt.get("protocol_sha256") != manifest["source_pins"]["scripts/run_owned_resource_tests.py"]):
            bad_child = True
        for row in receipt.get("loaded_project_modules", []):
            path = Path(row["path"]).resolve()
            if (not within(path, root / "lv_trans") or digest(path) != row["sha256"] or
                    manifest["source_pins"].get(path.relative_to(root).as_posix()) != row["sha256"]):
                bad_child = True
    expected_nodes = sum(row["kind"] == "node" for row in policy.launches)
    node_by_pid = {row.get("pid"): row for row in node_children}
    bad_node = len(node_children) != expected_nodes or len(node_by_pid) != expected_nodes
    for launch in policy.launches:
        if launch["kind"] != "node":
            continue
        receipt = node_by_pid.get(launch.get("pid"), {})
        pins = launch["input_pins"][0]
        # execArgv excludes the positional argument following the eval source.
        expected_flags = launch["actual_argv"][1:-1]
        if (receipt.get("violations") or receipt.get("exit_code") != 0 or
                receipt.get("preload") is not True or receipt.get("preload_sha256") != pins["preload_sha256"] or
                receipt.get("permission_flags") != expected_flags or
                receipt.get("version") != "v" + ".".join(manifest["tools"]["node"]["file_version"].split(".")[:3])):
            bad_node = True
    bad_exit = any(not row.get("actual_exit_confirmed") or row.get("actual_exit_code") != 0 for row in policy.launches)
    phases = reporter.outcomes
    complete = (reporter.selected == selected and len(phases) == 3 * len(selected) and
                all(row["outcome"] == "passed" for row in phases))
    loaded = [{"module": name, "path": str(Path(module.__file__).resolve()),
               "sha256": digest(module.__file__)}
              for name, module in list(sys.modules.items())
              if name.startswith("lv_trans") and getattr(module, "__file__", None)]
    bound = all(within(Path(row["path"]), root / "lv_trans") and
                manifest["source_pins"].get(Path(row["path"]).relative_to(root).as_posix()) == row["sha256"]
                for row in loaded)
    valid = (code == 0 and complete and bound and not policy.violations and not bad_child and
             not bad_node and not bad_exit and not gui_live and not job["forced_cleanup"] and
             job["job_handle_closed"] and not job["cleanup_errors"] and
             job["after_cleanup"]["active_processes"] == 0)
    record = dict(reporter.record(), started_utc=started,
                  finished_utc=datetime.now(timezone.utc).isoformat(), group=group,
                  python=list(sys.version_info[:3]), bits=struct.calcsize("P") * 8,
                  pytest_exit=code, effective_exit=0 if valid else 1,
                  guard_violations=policy.violations, test_connections=policy.test_connections,
                  launches=policy.launches, python_children=children, node_children=node_children,
                  job=job, gui_roots_created=len(roots), gui_live_before_cleanup=gui_live,
                  loaded_project_modules=loaded, all_project_imports_source_bound=bound,
                  original_strict_SHA256=STRICT_SHA256,
                  native_scope="trusted pinned fixture tools/source + Job; native internal IO is not Python audit or OS network sandbox",
                  qualified_runner="not_verified", actual_LV_AI_VM_calls=False,
                  manifest_sha256=hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest())
    write_json(output / "summary.json", record)
    print(json.dumps({"summary": str(output / "summary.json"), "exit": record["effective_exit"]}))
    return record["effective_exit"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--group", choices=tuple(GROUP_COUNTS), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--node")
    args = parser.parse_args(argv)
    if not sys.flags.isolated or not sys.flags.dont_write_bytecode:
        parser.error("run with -I -B")
    manifest_bytes = args.manifest.read_bytes()
    if hashlib.sha256(manifest_bytes).hexdigest() != args.manifest_sha256:
        parser.error("frozen manifest digest mismatch")
    manifest = json.loads(manifest_bytes)
    manifest.update(manifest_file=str(args.manifest.resolve()), manifest_file_sha256=args.manifest_sha256)
    failure = None
    result = 1
    try:
        result = run(manifest, args.group, args.output, args.node)
    except BaseException:
        failure = {"effective_exit": 1, "group": args.group,
                   "primary_exception": traceback.format_exc(), "cleanup_errors": []}
    finally:
        policy = _ACTIVE
        cleanup_errors = []
        cleanup = None
        if policy is not None and not policy.child:
            try:
                cleanup = policy.job.finish()
                cleanup_errors.extend(cleanup["cleanup_errors"])
            except BaseException:
                cleanup_errors.append(traceback.format_exc())
            import _winapi
            for launch, handle in policy.process_handles:
                if launch.get("held_handle_closed"):
                    continue
                try:
                    launch["exit_wait"] = _winapi.WaitForSingleObject(handle, 5000)
                    launch["actual_exit_code"] = _winapi.GetExitCodeProcess(handle)
                    launch["actual_exit_confirmed"] = launch["exit_wait"] == 0 and launch["actual_exit_code"] != 259
                except BaseException:
                    cleanup_errors.append(traceback.format_exc())
                finally:
                    try:
                        _winapi.CloseHandle(handle)
                        launch["held_handle_closed"] = True
                    except BaseException:
                        cleanup_errors.append(traceback.format_exc())
            if cleanup_errors and failure is None:
                failure = {"effective_exit": 1, "group": args.group,
                           "primary_exception": "final resource cleanup failed", "cleanup_errors": []}
            if failure is not None:
                failure["cleanup_errors"].extend(cleanup_errors)
                failure.update(job=cleanup, launches=policy.launches, guard_violations=policy.violations)
                write_json(policy.output / "summary.json", failure)
        if failure is not None:
            print(json.dumps(failure, ensure_ascii=False))
            result = 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
