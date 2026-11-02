"""Native history measurements with a process-owned Windows observer.

Fixed offline inputs and existing budgets; no real service or VI qualification.
Create a plan, then run PLAN SHA256. Plans contain data, never executable code.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import faulthandler
import gc
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "a17-native-history-untraced-working-set-v3"
SCRIPT = Path(__file__).resolve()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_new(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def scenarios() -> List[Dict[str, Any]]:
    cases = []
    for count in (100, 1000, 10000):
        for profile in ("plain", "repeated", "unique"):
            for concurrency in (1, 3):
                for cache in ("cold", "warm"):
                    cases.append(dict(messages=count, profile=profile,
                                      concurrency=concurrency, cache=cache,
                                      mode="complete"))
    for mode in ("cancel_queued", "cancel_running"):
        for concurrency in (1, 3):
            for cache in ("cold", "warm"):
                cases.append(dict(messages=1000, profile="unique",
                                  concurrency=concurrency, cache=cache, mode=mode))
    return cases


def _source_pins() -> Dict[str, str]:
    files = list((ROOT / "lv_trans").rglob("*.py"))
    files += list((ROOT / "lv_trans/agent/resources").glob("*.txt"))
    files += [ROOT / name for name in (
        "pyproject.toml", "scripts/run_architecture_benchmark.py",
        "scripts/run_native_history_benchmark.py", "tests/conftest.py",
        "tests/test_workbench_execution.py")]
    return {path.relative_to(ROOT).as_posix(): _digest(path)
            for path in sorted(set(files)) if "__pycache__" not in path.parts}


def _interpreter(path: Path, bits: int) -> Dict[str, Any]:
    path = path.resolve(strict=True)
    return dict(path=str(path), sha256=_digest(path), bits=bits)


def _machine() -> Dict[str, Any]:
    import winreg

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (name, ctypes.c_uint64) for name in (
                "total_physical", "available_physical", "total_pagefile",
                "available_pagefile", "total_virtual", "available_virtual",
                "available_extended_virtual")]

    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise OSError("Windows memory status unavailable")
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                       r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
        cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    return dict(cpu=cpu, logical_processors=os.cpu_count(),
                total_physical_memory_bytes=memory.total_physical,
                windows_version=list(sys.getwindowsversion()),
                captured_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                read_scope="OS memory status and HKLM CPU name only")


def make_plan(directory: Path, python64: Path, python32: Path,
              prefix: str, *, samples: int = 30) -> Tuple[Path, str]:
    directory = directory.resolve()
    if type(samples) is not int or samples not in (30, 50):
        raise ValueError("Native history samples must be 30 or tail50")
    directory.relative_to(ROOT / "output")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", prefix):
        raise ValueError("Invalid job prefix")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "plan.json"
    if path.exists():
        raise FileExistsError(path)
    interpreters = [_interpreter(python64, 64), _interpreter(python32, 32)]
    jobs = []
    for interpreter in interpreters:
        for case in scenarios():
            ident = "{prefix}-{bits}-{profile}-{messages}-c{concurrency}-{cache}-{mode}".format(
                prefix=prefix, bits=interpreter["bits"], **case)
            if (directory / ident).exists() or (directory / (ident + "-outer.json")).exists():
                raise FileExistsError(ident)
            jobs.append(dict(id=ident, interpreter=dict(interpreter),
                             output=str(directory / ident), scenario=dict(case),
                             warmup=5, samples=samples, monitor_enabled=True))
    value = dict(protocol=PROTOCOL, root=str(ROOT), prefix=prefix,
                 utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                 source_pins=_source_pins(), jobs=jobs, machine=_machine(),
                 observer_interpreter=interpreters[0],
                 scope="Synthetic HTTP/Advisor and controlled scheduler; no real service or VI",
                 rules=dict(seed=42, warmup=5, effective_samples=samples,
                            job_execution="serial", p95="sorted ceil(.95*n)",
                            noise_cv_limit=.05, target_improvement_min=.10,
                            non_target_regression_max=.05,
                            memory="External owned-child PrivateWorkingSetSize, 2ms requested; actual gaps retained",
                            python_allocator_tracing=False,
                            preserve_failures=True, no_input_truncation=True,
                            no_new_task_limits=True, thresholds_changed=False,
                            before_after_same_protocol_required=True))
    _write_new(path, value)
    return path, _digest(path)


def read_job(plan_path: Path, expected_sha: str,
             job_id: str) -> Tuple[Dict[str, Any], Dict[str, Any], Path]:
    path = Path(plan_path).resolve(strict=True)
    path.relative_to(ROOT / "output")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Plan SHA256 mismatch")
    plan = json.loads(raw)
    if plan.get("protocol") != PROTOCOL or Path(plan["root"]).resolve() != ROOT:
        raise ValueError("Unsupported native history protocol/root")
    if any(key in plan for key in ("worker_source", "outer_source")):
        raise ValueError("Executable plan source is not supported")
    ids = [job["id"] for job in plan["jobs"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate job identity")
    expected = [(bits, case) for bits in (64, 32) for case in scenarios()]
    if len(plan["jobs"]) != len(expected):
        raise ValueError("Native history matrix changed")
    for candidate, (bits, case) in zip(plan["jobs"], expected):
        expected_id = "{prefix}-{bits}-{profile}-{messages}-c{concurrency}-{cache}-{mode}".format(
            prefix=plan["prefix"], bits=bits, **case)
        if (candidate["id"] != expected_id or candidate["scenario"] != case
                or candidate["interpreter"]["bits"] != bits):
            raise ValueError("Native history matrix identity changed")
    job = dict(next(job for job in plan["jobs"] if job["id"] == job_id))
    if ("argv" in job or not re.fullmatch(r"[a-z0-9_-]+", job_id)
            or Path(job["output"]).resolve() != path.parent / job_id):
        raise ValueError("Invalid job command/output identity")
    if (job["scenario"] not in scenarios() or job["warmup"] != 5
            or type(job["samples"]) is not int or job["samples"] not in (30, 50)
            or job["samples"] != plan["rules"]["effective_samples"]
            or job["monitor_enabled"] is not True):
        raise ValueError("Native history matrix or sampling changed")
    if plan["rules"].get("python_allocator_tracing") is not False:
        raise ValueError("Native history tracing profile changed")
    required = dict(noise_cv_limit=.05, target_improvement_min=.10,
                    non_target_regression_max=.05, before_after_same_protocol_required=True)
    if any(plan["rules"].get(key) != value for key, value in required.items()):
        raise ValueError("Native history thresholds changed")
    for name, expected in plan["source_pins"].items():
        source = (ROOT / name).resolve(strict=True)
        source.relative_to(ROOT)
        if _digest(source) != expected:
            raise ValueError("Source SHA256 mismatch: " + name)
    if plan["source_pins"].get(SCRIPT.relative_to(ROOT).as_posix()) != _digest(SCRIPT):
        raise ValueError("Unbound benchmark driver")
    interpreter = job["interpreter"]
    if interpreter["bits"] not in (32, 64) or _digest(Path(interpreter["path"])) != interpreter["sha256"]:
        raise ValueError("Interpreter identity changed")
    job["pins"] = plan["source_pins"]
    return plan, job, path


def worker_argv(plan_path: Path, expected_sha: str,
                job: Dict[str, Any]) -> List[str]:
    return [job["interpreter"]["path"], "-I", "-X", "utf8", "-B",
            str(SCRIPT), "worker", str(plan_path), expected_sha, job["id"]]


_OWNED_LAUNCH_LOCK = threading.Lock()
# DETACHED_PROCESS only; fixed stdio, no console or extra resource limits.


class _OwnedProcessTree:
    """An anonymous, child-only Windows Job; no memory or process-count cap."""

    def __init__(self, argv, *, cwd, env=None, record=None, receipt=None):
        self.argv, self.cwd, self.env = list(argv), str(cwd), env
        self.record = record if record is not None else {}
        self.record.update(cleanup_errors=[], assigned_before_resume=False,
                           job_handle_closed=False, process_handle_closed=False)
        self.process = None
        self.handle = None
        self.raw = {}
        self.receipt = Path(receipt) if receipt is not None else None

    def _open_job(self):
        if os.name != "nt":
            raise RuntimeError("Owned native observations require Windows")
        from ctypes import wintypes as w

        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", w.DWORD), ("min_working", ctypes.c_size_t),
                        ("max_working", ctypes.c_size_t), ("active_limit", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD),
                        ("scheduling", w.DWORD)]

        class Limits(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6),
                        ("memory", ctypes.c_size_t * 4)]

        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 4), ("faults", w.DWORD),
                        ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD)]

        self.accounting_type = Accounting
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (
                ("CreateJobObjectW", [w.LPVOID, w.LPCWSTR], w.HANDLE),
                ("SetInformationJobObject", [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
                ("QueryInformationJobObject", [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID], w.BOOL),
                ("AssignProcessToJobObject", [w.HANDLE, w.HANDLE], w.BOOL),
                ("TerminateJobObject", [w.HANDLE, w.UINT], w.BOOL),
                ("ResumeThread", [w.HANDLE], w.DWORD),
                ("CloseHandle", [w.HANDLE], w.BOOL)):
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Limits()
        limits.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE only; handle is not inherited.
        self.record["limit_flags"] = limits.basic.flags
        if not self.kernel.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _account(self):
        value = self.accounting_type()
        if not self.kernel.QueryInformationJobObject(
                self.handle, 1, ctypes.byref(value), ctypes.sizeof(value), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return dict(total_processes=value.total, active_processes=value.active,
                    terminated_processes=value.terminated)

    def __enter__(self):
        import _winapi

        owner = self
        try:
            if self.receipt is not None and self.receipt.exists():
                raise FileExistsError(self.receipt)
            self._open_job()
            with _OWNED_LAUNCH_LOCK:
                original_create, original_close = _winapi.CreateProcess, _winapi.CloseHandle
                thread_id, used = threading.get_ident(), False

                def close(handle):
                    key = next((key for key, value in owner.raw.items()
                                if key in ("hp", "ht") and value == int(handle)), None)
                    try:
                        result = original_close(handle)
                    except BaseException:
                        if key:
                            owner.raw[key + "_close_unknown"] = True
                        raise
                    if key:
                        owner.raw[key + "_closed"] = True
                    return result

                def create(application, command, pa, ta, inherit, flags, env, cwd, startup):
                    nonlocal used
                    if (used or threading.get_ident() != thread_id or pa is not None
                            or ta is not None or command != subprocess.list2cmdline(owner.argv)
                            or cwd != owner.cwd or env != owner.env or flags != 0x8
                            or application is not None):
                        raise PermissionError("Unbound owned-process creation")
                    if startup is not None:
                        allowed = {int(value) for value in
                                   (startup.hStdInput, startup.hStdOutput, startup.hStdError)
                                   if value}
                        listed = set((startup.lpAttributeList or {}).get("handle_list", ()))
                        if listed - allowed or len(listed) > 3 or inherit and not listed:
                            raise PermissionError("Unexpected owned-process inherited handles")
                    used = True
                    hp, ht, pid, unused = original_create(
                        application, command, pa, ta, inherit, flags | 0x4, env, cwd, startup)
                    owner.raw.update(hp=int(hp), ht=int(ht))
                    owner.record["pid"] = pid
                    if not owner.kernel.AssignProcessToJobObject(owner.handle, int(hp)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    owner.record["assigned_before_resume"] = True
                    if owner.kernel.ResumeThread(int(ht)) != 1:
                        raise RuntimeError("Owned process was not suspended exactly once")
                    owner.record["resumed"] = True
                    return hp, ht, pid, unused

                class TrackedProcess(subprocess.Popen):
                    def __init__(process, *args, **kwargs):
                        owner.process = process
                        super().__init__(*args, **kwargs)

                _winapi.CreateProcess, _winapi.CloseHandle = create, close
                try:
                    TrackedProcess(self.argv, cwd=self.cwd, env=self.env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, creationflags=0x8)
                finally:
                    _winapi.CreateProcess, _winapi.CloseHandle = original_create, original_close
            return self.process
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, kind, error, traceback_value):
        import _winapi

        if self.record.get("cleanup_started"):
            return False
        self.record["cleanup_started"] = True
        errors = self.record["cleanup_errors"]
        self.record["primary_exception"] = kind.__name__ if kind else None
        active = False
        # This creation handle is ours even if Job assignment itself failed.
        hp = self.raw.get("hp")
        if (hp and not self.record["assigned_before_resume"]
                and not self.raw.get("hp_closed") and not self.raw.get("hp_close_unknown")):
            try:
                _winapi.TerminateProcess(hp, 74)
            except BaseException as cleanup:
                errors.append(type(cleanup).__name__ + ": " + str(cleanup))
        try:
            if self.handle:
                before = self._account()
                self.record["before_cleanup"] = before
                active = bool(before["active_processes"])
                if active:
                    if not self.kernel.TerminateJobObject(self.handle, 74):
                        raise ctypes.WinError(ctypes.get_last_error())
                    self.record["termination_requested"] = True
                deadline = time.monotonic() + 10
                while self._account()["active_processes"] and time.monotonic() < deadline:
                    time.sleep(.01)
                after = self._account()
                self.record["after_cleanup"] = after
                if after["active_processes"]:
                    raise RuntimeError("Owned Job has unconfirmed active processes")
        except BaseException as cleanup:
            errors.append(type(cleanup).__name__ + ": " + str(cleanup))
            if self.handle:
                try:
                    if not self.kernel.TerminateJobObject(self.handle, 74):
                        raise ctypes.WinError(ctypes.get_last_error())
                    self.record["termination_requested"] = True
                    deadline = time.monotonic() + 10
                    while self._account()["active_processes"] and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.record["after_cleanup"] = self._account()
                except BaseException as retry:
                    errors.append(type(retry).__name__ + ": " + str(retry))
        finally:
            hp = self.raw.get("hp")
            try:
                if hp and not self.raw.get("hp_closed") and not self.raw.get("hp_close_unknown"):
                    if _winapi.WaitForSingleObject(hp, 10000) != 0:
                        raise RuntimeError("Owned direct process exit unconfirmed")
                    self.record["actual_exit"] = _winapi.GetExitCodeProcess(hp)
                    process = self.process
                    if getattr(process, "_handle", None) is not None:
                        process.returncode = self.record["actual_exit"]
                        try:
                            process.communicate(timeout=10)
                        except BaseException as cleanup:
                            errors.append(type(cleanup).__name__ + ": " + str(cleanup))
                        finally:
                            self.raw["hp_close_unknown"] = True
                            process._handle.Close()
                    else:
                        self.raw["hp_close_unknown"] = True
                        _winapi.CloseHandle(hp)
                        if process is not None:
                            process._child_created = False
                    self.raw["hp_closed"] = True
                    self.raw.pop("hp_close_unknown", None)
                    self.record["direct_process_reaped"] = True
                self.record["process_handle_closed"] = bool(self.raw.get("hp_closed"))
            except BaseException as cleanup:
                errors.append(type(cleanup).__name__ + ": " + str(cleanup))
            pipes_closed = True
            for name in ("stdin", "stdout", "stderr"):
                stream = getattr(self.process, name, None)
                if stream is not None:
                    try:
                        stream.close()
                    except BaseException as cleanup:
                        pipes_closed = False
                        errors.append(type(cleanup).__name__ + ": " + str(cleanup))
            self.record["pipes_closed"] = pipes_closed
            try:
                if self.raw.get("ht") and not self.raw.get("ht_closed") and not self.raw.get("ht_close_unknown"):
                    self.raw["ht_close_unknown"] = True
                    _winapi.CloseHandle(self.raw["ht"])
                    self.raw["ht_closed"] = True
                    self.raw.pop("ht_close_unknown", None)
                self.record["thread_handle_closed"] = bool(self.raw.get("ht_closed"))
                if any(self.raw.get(key + "_close_unknown") and not self.raw.get(key + "_closed")
                       for key in ("hp", "ht")):
                    raise RuntimeError("Native handle close outcome unknown; no numeric-handle retry")
            except BaseException as cleanup:
                errors.append(type(cleanup).__name__ + ": " + str(cleanup))
            if self.handle:
                self.record["job_close_unknown"] = True
                try:
                    closed = bool(self.kernel.CloseHandle(self.handle))
                    self.record["job_handle_closed"] = closed
                    self.record["job_close_unknown"] = False
                    if closed:
                        self.handle = None
                    else:
                        errors.append("Owned Job handle close failed")
                except BaseException as cleanup:
                    errors.append(type(cleanup).__name__ + ": " + str(cleanup))
        self.record["cleanup_finished"] = True
        if self.receipt is not None:
            try:
                _write_new(self.receipt, self.record)
            except BaseException as cleanup:
                errors.append("Ownership receipt failed: " + type(cleanup).__name__)
                print(errors[-1], file=sys.stderr)
        if error is None and (errors or active and self.record.get("actual_exit") == 0):
            raise RuntimeError("Owned process tree cleanup was not a clean normal exit: " + repr(errors))
        return False


def _run(plan_path: Path, expected_sha: str) -> int:
    path = Path(plan_path).resolve(strict=True)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Plan SHA256 mismatch")
    frozen = json.loads(raw)
    for candidate in frozen["jobs"]:
        plan, job, path = read_job(path, expected_sha, candidate["id"])
        receipt = path.parent / (job["id"] + "-outer.json")
        if receipt.exists():
            record = json.loads(receipt.read_bytes())
            inner_path = Path(job["output"]) / "summary.json"
            inner = json.loads(inner_path.read_bytes())
            memory = path.parent / record["external_memory_file"]
            owner = json.loads((path.parent / (job["id"] + "-coordinator.json")).read_bytes())
            if not (record.get("plan_sha256") == expected_sha
                    and record["id"] == job["id"] and record["actual_exit"] == 0
                    and record["effective_exit"] == 0 and record["reaped"]
                    and not record["timed_out"] and record["source_after_same"]
                    and inner["exit_code"] == 0 and not inner["guard_violations"]
                    and _digest(memory) == record["external_memory_sha256"]
                    and _digest(inner_path) == record["inner_sha256"]
                    and owner.get("plan_sha256") == expected_sha
                    and owner.get("id") == job["id"]
                    and owner.get("assigned_before_resume")
                    and owner.get("direct_process_reaped") and owner.get("job_handle_closed")
                    and owner.get("after_cleanup", {}).get("active_processes") == 0
                    and not owner.get("cleanup_errors") and not owner.get("primary_exception")):
                raise ValueError("Existing observation is not reusable: " + job["id"])
            print("REUSE " + job["id"], flush=True)
            continue
        print("START " + job["id"], flush=True)
        argv = [plan["observer_interpreter"]["path"], "-I", "-X", "utf8",
                "-B", str(SCRIPT), "observe", str(path), expected_sha, job["id"]]
        ownership = dict(id=job["id"], plan_sha256=expected_sha)
        coordinator = path.parent / (job["id"] + "-coordinator.json")
        with _OwnedProcessTree(argv, cwd=ROOT, record=ownership,
                               receipt=coordinator) as process:
            stdout, stderr = process.communicate(timeout=660)
        print(stdout.decode("utf-8", "replace"), end="", flush=True)
        if stderr:
            print(stderr.decode("utf-8", "replace"), file=sys.stderr, flush=True)
        if process.returncode:
            return process.returncode
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("plan", help="Freeze the original 88-group matrix")
    create.add_argument("--out", type=Path, required=True)
    create.add_argument("--python64", type=Path, required=True)
    create.add_argument("--python32", type=Path, required=True)
    create.add_argument("--prefix", required=True)
    create.add_argument("--samples", type=int, choices=(30, 50), default=30)
    for command in ("worker", "observe", "run"):
        child = commands.add_parser(command)
        child.add_argument("plan", type=Path)
        child.add_argument("sha256")
        if command != "run":
            child.add_argument("job")
    args = parser.parse_args(argv)
    if args.command == "plan":
        path, digest = make_plan(args.out, args.python64, args.python32, args.prefix,
                                 samples=args.samples)
        print(json.dumps(dict(plan=str(path), sha256=digest)))
        return 0
    if args.command == "worker":
        return _worker(args.plan, args.sha256, args.job)
    if args.command == "observe":
        return _observe(args.plan, args.sha256, args.job)
    return _run(args.plan, args.sha256)


def _worker(plan_path: Path, expected_sha: str, job_id: str) -> int:
    """Use the maintained workbench fixture with native runtime and fake HTTP."""
    (plan, job, path) = read_job(plan_path, expected_sha, job_id)
    root = Path(plan['root'])
    out = Path(job['output'])
    assert sys.flags.isolated and sys.flags.dont_write_bytecode
    assert Path(sys.executable).resolve() == Path(job['interpreter']['path']).resolve()
    assert ctypes.sizeof(ctypes.c_void_p) * 8 == job['interpreter']['bits']
    for (n, h) in job['pins'].items():
        assert hashlib.sha256((root / n).read_bytes()).hexdigest() == h, n
    assert not out.exists()
    out.mkdir()
    sys.path.insert(0, str(root))
    os.chdir(root)
    from scripts.run_architecture_benchmark import OfflinePolicy
    policy = OfflinePolicy(root, out)
    policy.install(allow_lock_child=False, protect_ai_config=True)
    import pytest
    spec = importlib.util.spec_from_file_location('owned_history_harness', root / 'tests/test_workbench_execution.py')
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    environment = dict(python=sys.version, platform=sys.platform, bits=job['interpreter']['bits'], processors=os.cpu_count(), os_version=list(sys.getwindowsversion()) if hasattr(sys, 'getwindowsversion') else None, allocator='No Python allocator tracing; primary external process PrivateWorkingSetSize', tracing_start='disabled for untraced timing/private working set', seed=42, generator='a17-native-history-v1 deterministic arithmetic, no RNG', cache='cold reconstructs owned fixture each round; warm restores exact frozen SQLite snapshot to same idle owned fixture and clears only completed controlled-scheduler entries; no OS cache flush or StageExecutor cache', timing='native send to all workers and late resources physically closed; fixture construction/reset excluded and identical before/after')
    _native_clock = ctypes.WinDLL('kernel32', use_last_error=True)
    _native_frequency = ctypes.c_longlong()
    assert _native_clock.QueryPerformanceFrequency(ctypes.byref(_native_frequency))
    environment['qpc_frequency'] = _native_frequency.value

    def qpc():
        value = ctypes.c_longlong()
        assert _native_clock.QueryPerformanceCounter(ctypes.byref(value))
        return value.value
    scope = job['scenario']
    count = scope['messages']
    concurrency = scope['concurrency']
    profile = scope['profile']
    mode = scope['mode']
    samples = []
    error = None
    code = 1
    harness = broker = mp = None
    fixture_counter = 0
    expected_wire = None
    input_digest = None

    def until(pred, seconds=5):
        end = time.monotonic() + seconds
        while not pred():
            assert time.monotonic() < end, 'bounded fixture timeout'
            time.sleep(0.001)

    def material(i):
        if profile != 'plain' and i % 4 == 0:
            return dict(role='system', kind='tool_memory', memory_key='history-key-' + str(i if profile == 'unique' else 0), memory_version=i + 1, content='synthetic memory %06d ' % i + 'm' * 32)
        return dict(role='user' if i % 2 == 0 else 'assistant', content='synthetic history row %06d ' % i + 'x' * 32)

    def fixture_open(directory):
        nonlocal harness, broker, mp, fixture_counter, input_digest
        directory.mkdir()
        mp = pytest.MonkeyPatch()
        (harness, broker, clients, registries, advisor_calls, captures) = fixture._w25_production_harness(directory, mp)

        def claim_next():
            scheduler = harness.scheduler
            with scheduler._lock:
                entry = next((e for e in scheduler._entries if not e['future'].done() and (not e['future'].running())), None)
                if entry is None:
                    return False
                if not entry['future'].set_running_or_notify_cancel():
                    return True
            try:
                entry['future'].set_result(entry['target']())
            except BaseException as failure:
                entry['future'].set_exception(failure)
            return True
        mp.setattr(harness.scheduler, 'run_next', claim_next)
        conversations = []
        inputs = hashlib.sha256()
        for index in range(concurrency):
            conv = harness.new_conversation()
            conversations.append(conv)

            def rows():
                for i in range(count):
                    d = material(i)
                    payload = json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                    if index == 0:
                        inputs.update(payload.encode('utf8') + b'\n')
                    yield ('fixture-%d-%06d' % (index, i), conv.id, None, i + 1, d['role'], d.get('kind', 'message'), 1, payload)
            harness.service._store.transaction(lambda c: c.executemany('INSERT INTO messages (id,conversation_id,request_id,ordinal,role,kind,payload_version,payload_json) VALUES (?,?,?,?,?,?,?,?)', rows()))
        digest = inputs.hexdigest()
        if input_digest is None:
            input_digest = digest
        assert digest == input_digest
        fixture_counter += 1
        return dict(conversations=conversations, clients=clients, registries=registries, advisor_calls=advisor_calls, captures=captures, directory=directory)

    def fixture_close():
        nonlocal harness, broker, mp
        if harness is not None:
            harness.close()
            harness = None
        if broker is not None:
            broker.close()
            broker = None
        if mp is not None:
            mp.undo()
            mp = None

    def save_snapshot(state):
        path = state['directory'] / 'frozen-fixture.db'
        target = sqlite3.connect(str(path), check_same_thread=False)
        try:
            harness.service._store.execute(lambda c: c.backup(target))
        finally:
            target.close()
        return path

    def restore_snapshot(path):
        source = sqlite3.connect(str(path), check_same_thread=False)
        try:
            harness.service._store.execute(lambda c: source.backup(c))
        finally:
            source.close()
        assert not harness.service.engine._handles
        assert all((e['future'].done() for e in harness.scheduler._entries))
        harness.scheduler._entries[:] = []

    def operation(state, ordinal):
        nonlocal expected_wire
        clients = state['clients']
        registries = state['registries']
        captures = state['captures']
        assert not state['advisor_calls']
        clients[:] = []
        registries[:] = []
        captures[:] = []
        wire = []
        responses = []
        entered = set()
        release = threading.Event()
        guard = threading.Lock()
        local = threading.local()
        starts = {}
        accepts = {}
        runs = {}
        firsts = {}
        lock_samples = []
        original_lock = harness.service.run_application._accept_lock

        class TimedLock:

            def __enter__(self):
                t = time.perf_counter()
                original_lock.acquire()
                self_begin = time.perf_counter()
                local.lock_begin = self_begin
                local.lock_wait = self_begin - t

            def __exit__(self, *args):
                lock_samples.append(dict(wait_ms=local.lock_wait * 1000, worker_index=local.worker_index, hold_ms=(time.perf_counter() - local.lock_begin) * 1000))
                original_lock.release()
        harness.service.run_application._accept_lock = TimedLock()
        engine = harness.service.engine
        original_worker = engine._run_worker

        def worker(handle, messages):
            local.request_id = handle.request_id
            return original_worker(handle, messages)
        original_add = fixture._StreamBuffers.add_text if hasattr(fixture, '_StreamBuffers') else None
        from lv_trans.workbench import execution as ex
        original_add = ex._StreamBuffers.add_text

        def add_text(self, value):
            if value:
                firsts.setdefault(local.request_id, time.perf_counter())
            return original_add(self, value)
        mp.setattr(engine, '_run_worker', worker)
        mp.setattr(ex._StreamBuffers, 'add_text', add_text)

        class Response:
            headers = {'Content-Type': 'application/json'}

            def __init__(self):
                self.body = json.dumps(dict(choices=[dict(message=dict(role='assistant', content='synthetic completed'), finish_reason='stop')])).encode()
                self.offset = 0
                self.closed = False

            def read(self, size=-1):
                end = len(self.body) if size < 0 else self.offset + size
                data = self.body[self.offset:end]
                self.offset += len(data)
                return data

            def close(self):
                self.closed = True

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def opened(request, timeout):
            data = json.loads(request.data)
            with guard:
                wire.append(dict(message_count=len(data['messages']), sha256=hashlib.sha256(request.data).hexdigest()))
                entered.add(threading.get_ident())
            if mode == 'cancel_running':
                assert release.wait(10)
            r = Response()
            with guard:
                responses.append(r)
            return r
        mp.setattr('urllib.request.urlopen', opened)
        barrier = threading.Barrier(concurrency)

        def submit(index):
            local.worker_index = index
            barrier.wait(timeout=10)
            starts[index] = time.perf_counter()
            runs[index] = harness.send(state['conversations'][index].id, 'synthetic current user ' + str(index), idempotency_key='owned-history-' + str(ordinal))
            accepts[index] = time.perf_counter()
        workers = []
        gc.collect()
        started_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
        begin = time.perf_counter()
        start_qpc = qpc()
        cancelled_at = None
        pending_before_release = []
        try:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                list(pool.map(submit, range(concurrency)))
            if mode == 'cancel_queued':
                for (index, run) in runs.items():
                    harness.service.cancel_run(state['conversations'][index].id, run.request_id)
                for _ in range(concurrency):
                    harness.scheduler.run_next()
            else:
                workers = [harness.scheduler.run_next_async() for _ in range(concurrency)]
                if mode == 'cancel_running':
                    until(lambda : len(entered) == concurrency)
                    cancelled_at = time.perf_counter()
                    for (index, run) in runs.items():
                        harness.service.cancel_run(state['conversations'][index].id, run.request_id)
                for w in workers:
                    w.join(10)
                    assert not w.is_alive()
                if mode == 'cancel_running':
                    pending_before_release = [c.execution_context.ledger.observation()['resource'] for c in clients]
                    assert pending_before_release == [1] * concurrency, pending_before_release
                    release.set()
                    until(lambda : len(responses) == concurrency and all((r.closed for r in responses)))
                    until(lambda : all((c.execution_context.owner_resources.observation().active == 0 for c in clients)))
                    assert all((c.execution_context.ledger.observation()['resource'] == 0 for c in clients))
            end_qpc = qpc()
            end = time.perf_counter()
            statuses = [harness.service.get_run(state['conversations'][i].id, runs[i].request_id).status for i in range(concurrency)]
            assert statuses == ['completed' if mode == 'complete' else 'canceled'] * concurrency, statuses
            expected_calls = 0 if mode == 'cancel_queued' else concurrency
            assert len(wire) == expected_calls and all((r.closed for r in responses))
            assert not state['advisor_calls'] and (not engine._handles)
            ledgers = [c.execution_context.ledger.observation() for c in clients]
            budget_profiles = [c.execution_context.ledger.finite_profile.to_dict() for c in clients]
            measured_accounts = [c.execution_context.ledger.measurements() for c in clients]
            for bp in budget_profiles:
                assert bp['context_chars'] == 83227
                assert {k: bp['accounts'][k] for k in ('model_call', 'http_attempt', 'stage_attempt', 'tool_call', 'resource')} == dict(model_call=5, http_attempt=5, stage_attempt=26, tool_call=2, resource=1)
            assert all((x['model_call'] == x['http_attempt'] == (0 if mode == 'cancel_queued' else 1) and x['tool_call'] == 0 and (x['resource'] == 0) for x in ledgers)), ledgers
            unique = count // 4 if profile == 'unique' else 1 if profile == 'repeated' else 0
            versions = sorted((len(c._memory_versions) for c in clients))
            assert versions == [0 if mode == 'cancel_queued' else unique] * concurrency, versions
            signature = sorted(((x['message_count'], x['sha256']) for x in wire))
            if expected_wire is None:
                expected_wire = signature
            assert signature == expected_wire, 'provider wire changed across identical samples'
            return dict(start_qpc=start_qpc, end_qpc=end_qpc, started_utc=started_utc, budget_profiles=budget_profiles, account_measurements=measured_accounts, ordinal=ordinal, warmup=ordinal < job['warmup'], statuses=statuses, elapsed_ms=(end - begin) * 1000, accept_ms=[(accepts[i] - starts[i]) * 1000 for i in range(concurrency)], first_text_ms=[(firsts[runs[i].request_id] - accepts[i]) * 1000 for i in range(concurrency)] if mode == 'complete' else [], lock_samples=lock_samples, wire=wire, unique_memory_keys=versions, ledgers=ledgers, pending_before_release=pending_before_release, cancel_ms=(end - cancelled_at) * 1000 if cancelled_at is not None else None)
        finally:
            release.set()
            for w in workers:
                w.join(10)
                assert not w.is_alive()
            harness.service.run_application._accept_lock = original_lock
            mp.setattr(engine, '_run_worker', original_worker)
            mp.setattr(ex._StreamBuffers, 'add_text', original_add)
    assert not __import__('tracemalloc').is_tracing()
    faulthandler.dump_traceback_later(600, exit=True)
    try:
        state = None
        snapshot = None
        for ordinal in range(job['warmup'] + job['samples']):
            if scope['cache'] == 'cold' or state is None:
                if state is not None:
                    fixture_close()
                state = fixture_open(out / ('fixture-' + str(ordinal)))
                if scope['cache'] == 'warm':
                    snapshot = save_snapshot(state)
            elif scope['cache'] == 'warm':
                restore_snapshot(snapshot)
            sample = operation(state, ordinal)
            samples.append(sample)
        fixture_close()
        code = 0
    except BaseException:
        error = traceback.format_exc()
    finally:
        try:
            fixture_close()
        except BaseException:
            error = (error or '') + traceback.format_exc()
            code = 1
        faulthandler.cancel_dump_traceback_later()
    assert not __import__('tracemalloc').is_tracing()
    loaded = []
    for (n, m) in list(sys.modules.items()):
        if (n == 'lv_trans' or n.startswith('lv_trans.')) and getattr(m, '__file__', None):
            f = Path(m.__file__).resolve()
            rel = f.relative_to(root).as_posix()
            h = hashlib.sha256(f.read_bytes()).hexdigest()
            assert job['pins'].get(rel) == h, rel
            loaded.append(dict(module=n, path=rel, sha256=h))
    for (n, h) in job['pins'].items():
        assert hashlib.sha256((root / n).read_bytes()).hexdigest() == h, n

    def stats(values):
        ordered = sorted(values)
        mean = statistics.mean(values)
        return dict(n=len(values), p50=statistics.median(values), p95=ordered[math.ceil(0.95 * len(ordered)) - 1], cv=statistics.pstdev(values) / mean if mean else 0)
    effective = [x for x in samples if not x['warmup']]
    environment.update(plan.get('machine', {}))
    r = dict(environment=environment, exit_code=code, guard_violations=policy.violations, error=error, scenario=scope, warmup=job['warmup'], sample_count=job['samples'], raw=samples, input_sha256=input_digest, metrics={k: stats([x[k] for x in effective]) for k in ('elapsed_ms',)} if effective else {}, loaded=loaded, source_after_same=True, fixture_instances=fixture_counter, scope='Native submit/worker/runtime/context, synthetic HTTP and controlled scheduler; untraced external working set, no real VI/HTTP or performance verdict')
    (out / 'summary.json').write_text(json.dumps(r, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print(json.dumps(dict(exit_code=code, guard_violations=policy.violations, error=error)))
    raise SystemExit(0 if code == 0 and (not policy.violations) else 1)


def _observe(plan_path: Path, expected_sha: str, job_id: str) -> int:
    """Sample only the Popen-owned child; retain every actual QPC gap."""
    (plan, job, path) = read_job(plan_path, expected_sha, job_id)
    root = Path(plan['root'])
    out = path.parent
    observer = plan['observer_interpreter']
    assert Path(sys.executable).resolve() == Path(observer['path']).resolve()
    assert hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest() == observer['sha256']
    for (n, h) in job['pins'].items():
        assert hashlib.sha256((root / n).read_bytes()).hexdigest() == h, n
    assert not (out / (job['id'] + '-outer.json')).exists()
    argv = worker_argv(path, expected_sha, job)
    assert len(subprocess.list2cmdline(argv)) < 32767
    env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'PATH', 'PATHEXT', 'COMSPEC', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'SYSTEMDRIVE') if k in os.environ}
    profile = out / 'profiles' / job['id']
    for (name, sub) in [('HOME', 'home'), ('USERPROFILE', 'home'), ('APPDATA', 'appdata'), ('LOCALAPPDATA', 'localappdata'), ('TEMP', 'temp'), ('TMP', 'temp')]:
        d = profile / sub
        d.mkdir(parents=True, exist_ok=True)
        env[name] = str(d)
    env['PYTHONDONTWRITEBYTECODE'] = '1'

    class C(ctypes.Structure):
        _fields_ = [('cb', ctypes.c_ulong), ('faults', ctypes.c_ulong)] + [(n, ctypes.c_size_t) for n in ('peak', 'working', 'quota_peak_paged', 'quota_paged', 'quota_peak_nonpaged', 'quota_nonpaged', 'pagefile', 'peak_pagefile', 'commit', 'private_working')] + [('shared_commit', ctypes.c_uint64)]
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    a = ctypes.WinDLL('psapi', use_last_error=True)
    a.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    a.GetProcessMemoryInfo.restype = ctypes.c_int
    k.CreateWaitableTimerExW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong]
    k.CreateWaitableTimerExW.restype = ctypes.c_void_p
    k.SetWaitableTimer.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_longlong), ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    k.SetWaitableTimer.restype = ctypes.c_int
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    k.WaitForSingleObject.restype = ctypes.c_ulong
    k.CancelWaitableTimer.argtypes = [ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    frequency = ctypes.c_longlong()
    assert k.QueryPerformanceFrequency(ctypes.byref(frequency))

    def qpc():
        value = ctypes.c_longlong()
        assert k.QueryPerformanceCounter(ctypes.byref(value))
        return value.value
    monitor = job.get('monitor_enabled', True)
    sampler_cpu_seconds = 0.0
    samples = []
    errors = []
    stop = threading.Event()
    timer_closed = False
    started = time.time()
    timed_out = False
    worker_ownership = dict(id=job['id'], plan_sha256=expected_sha)
    worker_receipt = out / (job['id'] + '-worker-ownership.json')
    with _OwnedProcessTree(argv, cwd=root, env=env, record=worker_ownership,
                           receipt=worker_receipt) as proc:

        def observe_owned_child():
            nonlocal timer_closed, sampler_cpu_seconds
            cpu_begin = time.thread_time()
            timer = None
            try:
                timer = k.CreateWaitableTimerExW(None, None, 2, 2031619)
                assert timer, ctypes.get_last_error()
                due = ctypes.c_longlong(-20000)
                assert k.SetWaitableTimer(timer, ctypes.byref(due), 2, None, None, False), ctypes.get_last_error()
                while not stop.is_set():
                    assert k.WaitForSingleObject(timer, 100) == 0
                    c = C()
                    c.cb = ctypes.sizeof(c)
                    before = qpc()
                    ok = a.GetProcessMemoryInfo(ctypes.c_void_p(int(proc._handle)), ctypes.byref(c), c.cb)
                    after = qpc()
                    samples.append(dict(qpc=(before + after) // 2, private_working_set=int(c.private_working), working_set=int(c.working), private_commit=int(c.commit), ok=bool(ok), error=ctypes.get_last_error() if not ok else 0))
            except BaseException as error:
                errors.append(type(error).__name__ + ': ' + str(error))
            finally:
                if timer:
                    k.CancelWaitableTimer(timer)
                    timer_closed = bool(k.CloseHandle(timer))
                sampler_cpu_seconds = time.thread_time() - cpu_begin
        thread = threading.Thread(target=observe_owned_child, daemon=True) if monitor else None
        if thread:
            thread.start()
        try:
            (stdout, stderr) = proc.communicate(timeout=630)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            (stdout, stderr) = proc.communicate(timeout=10)
        except BaseException:
            raise
        finally:
            stop.set()
            if thread:
                thread.join(5)
    for (ext, data) in [('stdout', stdout), ('stderr', stderr)]:
        (out / (job['id'] + '-outer.' + ext)).write_bytes(data)
    same = all((hashlib.sha256((root / n).read_bytes()).hexdigest() == h for (n, h) in job['pins'].items()))
    inner_path = Path(job['output']) / 'summary.json'
    inner = json.loads(inner_path.read_bytes()) if inner_path.exists() else None
    windows = []
    valid = bool(inner) and inner['exit_code'] == 0 and (not inner['guard_violations'])
    if inner and monitor:
        assert inner['environment']['qpc_frequency'] == frequency.value
        for sample in inner['raw']:
            data = [x for x in samples if sample['start_qpc'] <= x['qpc'] <= sample['end_qpc']]
            ok = bool(data) and all((x['ok'] and 0 < x['private_working_set'] <= x['working_set'] for x in data))
            valid = valid and ok
            windows.append(dict(ordinal=sample['ordinal'], warmup=sample['warmup'], valid=ok, samples=len(data), peak_private_working_set=max((x['private_working_set'] for x in data), default=None)))
    effective = [x['peak_private_working_set'] for x in windows if not x['warmup'] and x['valid']]
    metrics = None
    if effective:
        ordered = sorted(effective)
        mean = statistics.mean(effective)
        metrics = dict(n=len(effective), p50=statistics.median(effective), p95=ordered[math.ceil(0.95 * len(ordered)) - 1], cv=statistics.pstdev(effective) / mean if mean else 0)
    sampling = dict(counter='PROCESS_MEMORY_COUNTERS_EX2.PrivateWorkingSetSize', owned_pid=proc.pid, period_seconds=0.002, qpc_frequency=frequency.value, raw=samples, windows=windows, metrics=metrics, monitor_enabled=monitor, sampler_cpu_seconds=sampler_cpu_seconds, timer_handle_closed=timer_closed if monitor else None, errors=errors, actual_max_gap_ms=max(((samples[i + 1]['qpc'] - samples[i]['qpc']) * 1000 / frequency.value for i in range(len(samples) - 1)), default=None), scope='Owned Popen child only; no process enumeration, memory-content reads or global timer-resolution changes. Actual gaps retained; not an absolute instantaneous peak guarantee.')
    memory_path = out / (job['id'] + '-external-memory.json')
    memory_path.write_text(json.dumps(sampling, indent=2) + '\n', encoding='utf8')
    passed = proc.returncode == 0 and (not timed_out) and same and valid and (not monitor or (len(effective) == job['samples'] and (not errors) and timer_closed and (not thread.is_alive())))
    passed = passed and worker_ownership.get('after_cleanup', {}).get('active_processes') == 0 and worker_ownership.get('job_handle_closed') and worker_ownership.get('process_handle_closed') and not worker_ownership['cleanup_errors'] and not worker_ownership['primary_exception']
    record = dict(id=job['id'], plan_sha256=expected_sha, inner_sha256=hashlib.sha256(inner_path.read_bytes()).hexdigest() if inner_path.exists() else None, pid=proc.pid, actual_exit=proc.returncode, effective_exit=0 if passed else 1, reaped=proc.poll() is not None, timed_out=timed_out, source_after_same=same, elapsed_seconds=time.time() - started, external_memory_file=memory_path.name, external_memory_sha256=hashlib.sha256(memory_path.read_bytes()).hexdigest(), external_counter_scope=sampling['scope'], sampler_thread_joined=not thread.is_alive() if thread else None, monitor_enabled=monitor, sampler_cpu_seconds=sampler_cpu_seconds, owned_worker_job=worker_ownership, worker_ownership_file=worker_receipt.name, worker_ownership_sha256=_digest(worker_receipt))
    (out / (job['id'] + '-outer.json')).write_text(json.dumps(record, indent=2) + '\n', encoding='utf8')
    print(json.dumps(record))
    raise SystemExit(record['effective_exit'])


if __name__ == "__main__":
    raise SystemExit(main())
