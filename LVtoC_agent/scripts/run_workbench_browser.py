"""Reproducible offline browser fixtures and A16 source-bound measurements.

Uses the existing Node/Vite/Edge and Python environment. It does not install
software, grant production qualification, or change application configuration.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import struct
import subprocess
import sys
import threading
import tempfile
import time
from typing import Any, Dict, List, Optional
import zipfile
import zlib


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/workbench_browser"
PROTOCOL = "a16-browser-acceptance-v2"
MEMORY_OBSERVATION_VERSION = "a16-handle-ex2-sequence-v2"
SOURCE_SUFFIXES = {".py", ".mjs", ".ts", ".tsx", ".css", ".json", ".html", ".bin"}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, value: Any) -> None:
    """Publish complete JSON atomically and exclusively; never replace an artifact."""
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".partial", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
        if os.name == "nt":
            # Windows rename refuses an existing destination; the same directory
            # keeps publication on one volume without requiring hard-link access.
            os.rename(temporary, str(path))
            temporary = None
        else:
            os.link(temporary, str(path))
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def contained(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def regular_path(path: Path, root: Path, *, directory: bool = False) -> Path:
    path = Path(os.path.abspath(str(path)))
    if not contained(path, root):
        raise ValueError("path outside declared root")
    current = root
    for part in ("",) + path.relative_to(root).parts:
        if part:
            current = current / part
        info = current.lstat()
        if current.is_symlink() or getattr(info, "st_file_attributes", 0) & 1024:
            raise ValueError("reparse point is not an input")
    if (directory and not path.is_dir()) or (not directory and not path.is_file()):
        raise ValueError("unexpected input kind")
    return path


def sample_code(size: int) -> bytes:
    if type(size) is not int or size not in (10000, 100000, 1000000):
        raise ValueError("undeclared preview size")
    unit = b"def f_42(x):\n    return x + 42\n"
    count, rest = divmod(size, len(unit))
    tail = b"" if rest == 0 else b"\n" if rest == 1 else b"#" + b"x" * (rest - 2) + b"\n"
    return unit * count + tail


def load_manifest(path: Path) -> Dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if value["protocol"] != PROTOCOL or value["seed"] != 42:
        raise ValueError("unsupported browser protocol")
    if [row["bytes"] for row in value["samples"]] != [10000, 100000, 1000000]:
        raise ValueError("preview set changed")
    for row in value["samples"]:
        code = sample_code(row["bytes"])
        if len(code) != row["bytes"] or digest(code) != row["sha256"]:
            raise ValueError("sample generator/hash mismatch")
    return value


def summarize(values: List[float]) -> Dict[str, Any]:
    if not values or any(not math.isfinite(x) or x < 0 for x in values):
        raise ValueError("invalid metric values")
    ordered = sorted(values)
    mean = statistics.mean(values)
    return dict(n=len(values), raw=values, p50=statistics.median(values),
                p95=ordered[math.ceil(.95 * len(values)) - 1],
                cv=statistics.pstdev(values) / mean if mean else None)


def compare(before: List[float], after: List[float]) -> Dict[str, Any]:
    left, right = summarize(before), summarize(after)
    if not left["p50"] or not left["p95"]:
        status = "invalid_zero_baseline"
    elif not right["p50"] or not right["p95"]:
        status = "invalid_zero_after"
    elif left["cv"] is None or right["cv"] is None or max(left["cv"], right["cv"]) > .05:
        status = "noise_blocked"
    else:
        status = "passed" if all(right[k] <= left[k] * 1.05 for k in ("p50", "p95")) else "regression"
    return dict(before=left, after=right, status=status,
                ratios={k: right[k] / left[k] if left[k] else None for k in ("p50", "p95")})


def phase_order(count: int) -> List[str]:
    if type(count) is not int or count < 1:
        raise ValueError("invalid sample count")
    pairs, extra = divmod(count, 2)
    return [item for _ in range(pairs) for item in ("H0S1", "H1S1", "H1S1", "H0S1")] + (["H0S1", "H1S1"] if extra else [])


def build_schedule(mode: str, retest: bool = False, cell: Optional[int] = None,
                   diagnostic_case: Optional[int] = None) -> List[Dict[str, Any]]:
    if diagnostic_case is not None and (mode != "diagnostic" or type(diagnostic_case) is not int or not 0 <= diagnostic_case < 18):
        raise ValueError("diagnostic case must select exactly one original smoke index")
    if mode == "diagnostic":
        if retest or cell is not None:
            raise ValueError("diagnostic is one fixed round, not a performance retest")
        return [dict(build_schedule("smoke")[diagnostic_case])] if diagnostic_case is not None else [dict(phase="H0S1", size=10000, concurrency=1, history=100)]
    if mode == "smoke":
        if retest or cell is not None:
            raise ValueError("smoke is not a performance retest")
        return ([dict(phase=phase, size=size, concurrency=1) for size in (10000, 100000, 1000000) for phase in ("H0S1", "H1S1")]
                + [dict(phase="H1S1", size=10000, concurrency=1, **profile) for profile in (
                    dict(width=1280, height=900, theme="dark"), dict(width=400, height=700, theme="light"), dict(width=400, height=700, theme="dark"))]
                + [dict(phase="H1S1", size=10000, concurrency=3 if scenario == "shared-multi-root" else 1, scenario=scenario) for scenario in ("single-root", "shared-multi-root", "scc-blocked", "cancel", "sse-resume")]
                + [dict(phase="H1S1", size=10000, concurrency=1, fault=fault) for fault in ("delay", "fail")]
                + [dict(phase="H1S1", size=10000, concurrency=3, warm=True, history=1000), dict(phase="H1S1", size=10000, concurrency=1, theme="dark", system=True)])
    if mode not in ("readiness", "measure") or (cell is not None and (mode != "measure" or not retest or type(cell) is not int or not 0 <= cell < 13)) or (mode == "measure" and retest and cell is None):
        raise ValueError("invalid finite performance cell selection")
    cells = [dict(size=10000, warm=False, concurrency=1)] if mode == "readiness" else [
        dict(size=size, warm=warm, concurrency=concurrency)
        for size in (10000, 100000, 1000000) for warm in (False, True) for concurrency in (1, 3)] + [dict(size=10000, warm=True, concurrency=3, history=1000)]
    count = 50 if retest or mode == "measure" else 10
    return [dict(cell=index, sample_kind=kind, sample_index=i, phase=phase, **spec)
            for index, spec in enumerate(cells) if cell is None or index == cell
            for kind, n in (("warmup", 5), ("formal", count)) for i, phase in enumerate(phase_order(n))]


def frontend_inputs() -> List[Path]:
    paths = []
    for prefix in ("web/src", "web/public", "web/tests/spa", "web/tests/contracts", "web/scripts"):
        for folder, dirs, names in os.walk(str(ROOT / prefix), followlinks=False):
            regular_path(Path(folder), ROOT, directory=True)
            dirs[:] = sorted(dirs)
            for name in sorted(names):
                p = regular_path(Path(folder) / name, ROOT)
                if p.suffix in SOURCE_SUFFIXES or prefix == "web/public":
                    paths.append(p)
    for name in ("web/package.json", "web/package-lock.json", "web/vite.config.ts", "web/tsconfig.json", "web/eslint.config.mjs", "web/index.html"):
        paths.append(regular_path(ROOT / name, ROOT))
    paths.extend(regular_path(p, ROOT) for p in FIXTURE.iterdir() if p.is_file())
    paths.append(regular_path(Path(__file__).resolve(), ROOT))
    paths.append(regular_path(ROOT / "tests/test_workbench_browser.py", ROOT))
    return sorted(set(paths))


def snapshot(output: Path) -> Dict[str, Any]:
    rows = []
    with zipfile.ZipFile(str(output / "source-inputs.zip"), "x", zipfile.ZIP_DEFLATED) as archive:
        for path in frontend_inputs():
            data = path.read_bytes()
            name = path.relative_to(ROOT).as_posix()
            rows.append(dict(path=name, size=len(data), sha256=digest(data)))
            archive.writestr(name, data)
    result = dict(files=rows, protocol=PROTOCOL, scope="safe frontend and maintained harness inputs; dependencies identified by lock/version, not private files")
    write_json(output / "source-inputs.json", result)
    return result


def verify_source(identity: Dict[str, Any]) -> None:
    if {p.relative_to(ROOT).as_posix() for p in frontend_inputs()} != {row["path"] for row in identity["files"]}:
        raise ValueError("source input set changed")
    for row in identity["files"]:
        data = regular_path(ROOT / row["path"], ROOT).read_bytes()
        if len(data) != row["size"] or digest(data) != row["sha256"]:
            raise ValueError("source input changed: " + row["path"])



# These inputs execute only after Vite's product build. The fixture manifest,
# builder, reference component and every web input remain byte-for-byte bound.
MEASUREMENT_ONLY_INPUTS = {
    "scripts/run_workbench_browser.py",
    "web/scripts/browser-driver.mjs",
    "tests/fixtures/workbench_browser/server.py",
    "tests/test_workbench_browser.py",
}


def verify_build_sources(build_bytes: bytes, archive_path: Path,
                         measurement_bytes: bytes) -> Dict[str, Any]:
    build, measurement = json.loads(build_bytes), json.loads(measurement_bytes)
    if build["protocol"] != PROTOCOL or measurement["protocol"] != PROTOCOL:
        raise ValueError("build/measurement protocol mismatch")
    old, current = {}, {}
    for identity, rows in ((build, old), (measurement, current)):
        for row in identity["files"]:
            name = row["path"]
            if name in rows:
                raise ValueError("duplicate source input")
            rows[name] = row
    if set(old) != set(current):
        raise ValueError("build/measurement input set mismatch")
    changed = []
    for name in sorted(old):
        if old[name] != current[name]:
            if name not in MEASUREMENT_ONLY_INPUTS:
                raise ValueError("build-bound source changed: " + name)
            changed.append(dict(path=name, built=old[name], measured=current[name]))
    with zipfile.ZipFile(str(archive_path)) as archive:
        if len(archive.infolist()) != len(old) or set(archive.namelist()) != set(old):
            raise ValueError("build source ZIP input set mismatch")
        for name, row in old.items():
            blob = archive.read(name)
            if len(blob) != row["size"] or digest(blob) != row["sha256"]:
                raise ValueError("build source ZIP bytes mismatch")
    return dict(version="a16-build-measurement-binding-v1",
                build_source_manifest_sha256=digest(build_bytes),
                build_source_archive_sha256=digest(archive_path.read_bytes()),
                measurement_source_manifest_sha256=digest(measurement_bytes),
                unchanged_build_inputs=len(old) - len(MEASUREMENT_ONLY_INPUTS & set(old)),
                measurement_only_changes=changed,
                scope="reuse exact product builds; current measurement harness separately bound")


def private_environment(output: Path) -> Dict[str, str]:
    env = {name: os.environ[name] for name in
           ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT") if name in os.environ}
    env.update(PATH="C:/Windows/System32", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", NODE_ENV="production")
    profile = output / "worker-private"
    profile.mkdir()
    for name, child in (("HOME", "home"), ("USERPROFILE", "home"), ("APPDATA", "roaming"), ("LOCALAPPDATA", "local"), ("TEMP", "temp"), ("TMP", "temp")):
        path = profile / child
        path.mkdir(exist_ok=True)
        env[name] = str(path)
    return env


class WindowsPrivateWorkingSet:
    """Same-tick PDH private resident bytes, joined to process IDs.

    This is a sampled working set, not committed bytes or an instantaneous peak.
    No process is opened for mutation or termination.
    """

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("this profile requires Windows PDH")
        self.lib = ctypes.WinDLL("pdh")
        self.query = wintypes.HANDLE()
        self.ids = wintypes.HANDLE()
        self.memory = wintypes.HANDLE()
        self.parents = wintypes.HANDLE()
        self.lib.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        self.lib.PdhOpenQueryW.restype = wintypes.DWORD
        self.lib.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        self.lib.PdhAddEnglishCounterW.restype = wintypes.DWORD
        self.lib.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self.lib.PdhCollectQueryData.restype = wintypes.DWORD
        self.lib.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        self.lib.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self.lib.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
        self._ok(self.lib.PdhOpenQueryW(None, 0, ctypes.byref(self.query)))
        try:
            self._ok(self.lib.PdhAddEnglishCounterW(self.query, r"\Process V2(*)\Process ID", 0, ctypes.byref(self.ids)))
            self._ok(self.lib.PdhAddEnglishCounterW(self.query, r"\Process V2(*)\Working Set - Private", 0, ctypes.byref(self.memory)))
            self._ok(self.lib.PdhAddEnglishCounterW(self.query, r"\Process V2(*)\Creating Process ID", 0, ctypes.byref(self.parents)))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _ok(status: int) -> None:
        if status:
            raise OSError("PDH status 0x%08x" % status)

    def _array(self, counter: Any) -> Dict[str, Optional[int]]:
        class ValueUnion(ctypes.Union):
            _fields_ = [("large", ctypes.c_longlong), ("real", ctypes.c_double), ("text", ctypes.c_void_p)]
        class Value(ctypes.Structure):
            _fields_ = [("status", wintypes.DWORD), ("data", ValueUnion)]
        class Item(ctypes.Structure):
            _fields_ = [("name", wintypes.LPWSTR), ("value", Value)]
        size, count = wintypes.DWORD(), wintypes.DWORD()
        status = self.lib.PdhGetFormattedCounterArrayW(counter, 0x400, ctypes.byref(size), ctypes.byref(count), None)
        if status != 0x800007D2:
            self._ok(status)
        if not size.value:
            raise RuntimeError("empty PDH array")
        buffer = ctypes.create_string_buffer(size.value)
        self._ok(self.lib.PdhGetFormattedCounterArrayW(counter, 0x400, ctypes.byref(size), ctypes.byref(count), buffer))
        items = ctypes.cast(buffer, ctypes.POINTER(Item))
        names = [items[i].name for i in range(count.value)]
        if len(set(names)) != len(names):
            raise RuntimeError("non-unique PDH instance names")
        label = "id" if counter is self.ids else "parent" if counter is self.parents else "private_ws"
        self.array_status[label] = {items[i].name: int(items[i].value.status) for i in range(count.value)}
        return {items[i].name: int(items[i].value.data.large) if items[i].value.status in (0, 1) else None for i in range(count.value)}

    def collect(self) -> Dict[int, int]:
        return {pid: row["private_ws"] for pid, row in self.collect_details().items() if row["private_ws"] is not None}

    def collect_details(self) -> Dict[int, Dict[str, Any]]:
        self.array_status = {}
        self.collection_start_wall_ns = windows_time_ns()
        self._ok(self.lib.PdhCollectQueryData(self.query))
        self.collection_end_wall_ns = windows_time_ns()
        ids, memory, parents = self._array(self.ids), self._array(self.memory), self._array(self.parents)
        result = {}
        for name in set(ids) | set(memory) | set(parents):
            suffix = name.rpartition(":")[2]
            pid = int(suffix) if suffix.isdigit() else ids.get(name)
            if pid is None or pid <= 0:
                continue
            if pid in result:
                raise RuntimeError("duplicate Process V2 PID identity")
            result[pid] = dict(parent=parents.get(name), private_ws=memory.get(name), instance=name,
                               id_valid=ids.get(name) == pid, id_value=ids.get(name),
                               counter_status={label: values.get(name) for label, values in self.array_status.items()})
        return result

    def close(self) -> None:
        if self.query:
            self.lib.PdhCloseQuery(self.query)
            self.query = wintypes.HANDLE()



def parse_process_sequences(blob: bytes, base_address: int) -> Dict[int, Dict[str, int]]:
    """Parse only documented Win64 BASICPROCESS fields; never read image names."""
    size, offset, records, generations = len(blob), 0, {}, set()
    while True:
        if offset + 48 > size:
            raise ValueError("truncated process sequence header")
        step = struct.unpack_from("<I", blob, offset)[0]
        pid, parent, sequence = struct.unpack_from("<QQQ", blob, offset + 8)
        length, maximum = struct.unpack_from("<HH", blob, offset + 32)
        pointer = struct.unpack_from("<Q", blob, offset + 40)[0]
        limit = offset + step if step else size
        if (step and (step < 48 or step % 8)) or not offset + 48 <= limit <= size:
            raise ValueError("invalid process sequence record bounds")
        if length % 2 or maximum % 2 or length > maximum:
            raise ValueError("invalid process name bounds")
        if maximum and not base_address + offset + 48 <= pointer <= pointer + maximum <= base_address + limit:
            raise ValueError("process name outside sequence record")
        if pid > 0xffffffff or parent > 0xffffffff or pid in records or sequence in generations or (not sequence and pid != 0):
            raise ValueError("invalid or duplicate process sequence identity")
        records[pid] = dict(parent=parent, sequence=sequence)
        generations.add(sequence)
        if not step:
            break
        offset = limit
    if not records or len(records) > 100000:
        raise ValueError("invalid process sequence record count")
    return records


class WindowsProcessSequences:
    """Complete public process generation snapshots on the declared Win64 profile."""
    def __init__(self) -> None:
        if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise RuntimeError("memory profile requires Windows x64 process sequences")
        self.lib = ctypes.WinDLL("ntdll")
        self.lib.NtQuerySystemInformation.argtypes = [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
        self.lib.NtQuerySystemInformation.restype = wintypes.LONG

    def snapshot(self) -> Any:
        capacity, attempts = 65536, []
        while capacity <= 16 * 1024 * 1024:
            buffer, size = ctypes.create_string_buffer(capacity), wintypes.ULONG()
            start, wall_start = time.monotonic_ns(), windows_time_ns()
            status = self.lib.NtQuerySystemInformation(252, buffer, capacity, ctypes.byref(size))
            end, wall_end = time.monotonic_ns(), windows_time_ns()
            attempts.append(dict(status=status & 0xffffffff, capacity=capacity, returned_size=size.value,
                                 start_ns=start, end_ns=end))
            if status & 0xffffffff == 0xc0000004:
                capacity = max(capacity * 2, size.value)
                continue
            if status:
                raise OSError(status & 0xffffffff, "SystemBasicProcessInformation unavailable or failed")
            if not 48 <= size.value <= capacity:
                raise ValueError("invalid process sequence buffer size")
            records = parse_process_sequences(buffer.raw[:size.value], ctypes.addressof(buffer))
            return records, dict(start_ns=start, end_ns=end, start_wall_ns=wall_start, end_wall_ns=wall_end,
                                 attempts=attempts, bytes=size.value, record_count=len(records))
        raise RuntimeError("process sequence buffer exceeded fixed 16MiB cap")


class WindowsHandlePrivateResident:
    """Private resident bytes from the exact retained process object, never commit."""
    def __init__(self) -> None:
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_ulonglong if name == "SharedCommitUsage" else ctypes.c_size_t)
                for name in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                             "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                             "PrivateUsage", "PrivateWorkingSetSize", "SharedCommitUsage")]
        if ctypes.sizeof(Counters) != 96 or Counters.PrivateWorkingSetSize.offset != 80:
            raise RuntimeError("memory profile requires documented Win64 EX2 layout")
        self.counters = Counters
        self.lib = ctypes.WinDLL("psapi", use_last_error=True)
        self.lib.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        self.lib.GetProcessMemoryInfo.restype = wintypes.BOOL

    def read(self, handle: Any) -> Dict[str, int]:
        value = self.counters()
        value.cb = ctypes.sizeof(value)
        start, precise_start = time.monotonic_ns(), time.perf_counter_ns()
        if not self.lib.GetProcessMemoryInfo(handle.handle, ctypes.byref(value), ctypes.sizeof(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        end, precise_end = time.monotonic_ns(), time.perf_counter_ns()
        if value.cb != ctypes.sizeof(value) or value.PrivateWorkingSetSize > value.WorkingSetSize:
            raise ValueError("invalid EX2 private resident record")
        return dict(private_ws=int(value.PrivateWorkingSetSize), start_ns=start, end_ns=end,
                    precise_read_duration_ns=precise_end - precise_start, read_access=0x1000)


def windows_processes() -> Dict[int, Dict[str, int]]:
    """Read PID, parent and creation identity; never open for mutation."""
    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD),
                    ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                    ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
                    ("flags", wintypes.DWORD), ("name", wintypes.WCHAR * 260)]
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    lib.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    lib.Process32FirstW.argtypes = lib.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = lib.CreateToolhelp32Snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    result = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        more = lib.Process32FirstW(handle, ctypes.byref(entry))
        while more:
            # Creation times are read only for Edge candidates, not unrelated
            # application processes. Parent links still permit tree traversal.
            result[entry.pid] = dict(parent=entry.parent, created=0)
            if entry.name.lower() == "msedge.exe":
                process = lib.OpenProcess(0x1000, False, entry.pid)
                if process:
                    try:
                        values = [wintypes.FILETIME() for _ in range(4)]
                        if lib.GetProcessTimes(process, *[ctypes.byref(v) for v in values]):
                            result[entry.pid]["created"] = (values[0].dwHighDateTime << 32) | values[0].dwLowDateTime
                    finally:
                        lib.CloseHandle(process)
            more = lib.Process32NextW(handle, ctypes.byref(entry))
    finally:
        lib.CloseHandle(handle)
    return result


def owned_tree(processes: Dict[int, Dict[str, int]], pid: int, created: int) -> Dict[int, Dict[str, int]]:
    if pid not in processes or processes[pid]["created"] != created or not created:
        return {}
    selected = {pid: processes[pid]}
    while True:
        candidates = {key: value for key, value in processes.items() if key not in selected and value["parent"] in selected}
        if any(not value["created"] for value in candidates.values()):
            raise ValueError("unidentified candidate descendant")
        extra = {key: value for key, value in candidates.items() if value["created"] >= selected[value["parent"]]["created"]}
        if not extra:
            return selected
        selected.update(extra)


class WindowsProcessHandle:
    """Read-only handle keeps creation/exit identity separate from a PID number."""
    def __init__(self, pid: int) -> None:
        self.lib = ctypes.WinDLL("kernel32", use_last_error=True)
        self.lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.lib.OpenProcess.restype = wintypes.HANDLE
        self.lib.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        self.lib.CloseHandle.argtypes = [wintypes.HANDLE]
        self.lib.CloseHandle.restype = wintypes.BOOL
        self.handle = self.lib.OpenProcess(0x1000, False, pid)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.pid = pid
        try:
            self.created = self.times()[0]
        except BaseException:
            self.close()
            raise

    def times(self) -> Any:
        values = [wintypes.FILETIME() for _ in range(4)]
        if not self.lib.GetProcessTimes(self.handle, *[ctypes.byref(v) for v in values]):
            raise ctypes.WinError(ctypes.get_last_error())
        return tuple((v.dwHighDateTime << 32) | v.dwLowDateTime for v in values[:2])

    def close(self) -> None:
        if self.handle:
            if not self.lib.CloseHandle(self.handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle = None


def filetime_ns(value: int) -> int:
    return (value - 116444736000000000) * 100


_PRECISE_TIME = None


def windows_time_ns() -> int:
    """Use the same precise Windows epoch as process creation/exit FILETIME."""
    global _PRECISE_TIME
    if _PRECISE_TIME is None:
        _PRECISE_TIME = ctypes.WinDLL("kernel32").GetSystemTimePreciseAsFileTime
        _PRECISE_TIME.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
        _PRECISE_TIME.restype = None
    result = wintypes.FILETIME()
    _PRECISE_TIME(ctypes.byref(result))
    return filetime_ns((result.dwHighDateTime << 32) | result.dwLowDateTime)


def sample_process_identity(handles: Dict[int, Any], pid: int, pending: Optional[List[Any]] = None) -> Any:
    """Keep an exited cached identity until a replacement has been queried."""
    handle = handles.get(pid)
    observation = dict(pid=pid, cached=handle is not None, stage="cached_times" if handle else "initial_lookup")
    created, exited, faults = 0, 0, []
    try:
        if handle is not None:
            created, exited = handle.times()
            observation["cached_times"] = [created, exited]
        if handle is None or exited:
            observation["stage"] = "open_replacement" if handle else "open_initial"
            replacement = WindowsProcessHandle(pid)
            if pending is not None:
                pending.append(replacement)
            try:
                new_created, new_exited = replacement.times()
                observation["queried_times"] = [new_created, new_exited]
                if handle is not None:
                    handle.close()
            except BaseException:
                try:
                    replacement.close()
                except BaseException as error:
                    observation["replacement_cleanup_error"] = repr(error)
                else:
                    if pending is not None:
                        pending.remove(replacement)
                raise
            handles[pid] = replacement
            if pending is not None:
                pending.remove(replacement)
            created, exited = new_created, new_exited
        observation["stage"] = "identity_read"
    except OSError as error:
        observation["error"] = dict(winerror=getattr(error, "winerror", None), message=str(error))
        faults.append("identity_unreadable:" + str(pid))
        # The cached creation/exit evidence remains available for diagnosis;
        # this fault still invalidates the tick, including a failed reopen.
    return created, exited, observation, faults



def prospective_tree(processes: Dict[int, Dict[str, int]], root_pid: int, historical: Optional[set] = None) -> set:
    """Include all numeric descendants before deciding exact creation ancestry."""
    selected = {root_pid}
    while True:
        extra = {pid for pid, row in processes.items() if row["parent"] in selected | (historical or set())} - selected
        if not extra:
            return selected
        selected.update(extra)


def sample_handle_bound_tree(state: Dict[str, Any], sequences: Any, reader: Any) -> Any:
    start, wall_start = time.monotonic_ns(), windows_time_ns()
    before, before_observation = sequences.snapshot()
    historical = {int(key.split(":")[0]) for key in state["identities"]}
    candidates = prospective_tree(before, state["pid"], historical)
    processes, observations, faults, reads = {}, [], [], {}
    parent_start = state["parent_handle"].times()
    if parent_start != (state["parent_created"], 0):
        faults.append("owner_parent_identity_not_live")
    for pid in sorted(candidates):
        if pid not in before:
            faults.append("sequence_pid_missing:" + str(pid))
            continue
        created, exited, observation, identity_faults = sample_process_identity(state["handles"], pid, state.setdefault("pending_handles", []))
        observations.append(observation)
        faults.extend(identity_faults)
        if not created or exited:
            faults.append("candidate_identity_not_live:" + str(pid))
        if created and filetime_ns(created) > wall_start:
            faults.append("born_during_tick:" + str(pid))
        processes[pid] = dict(parent=before[pid]["parent"], created=created, sequence=before[pid]["sequence"])
        known = state.setdefault("known_sequences", {}).get((pid, created))
        if known is not None and known != before[pid]["sequence"]:
            faults.append("sequence_changed_for_cached_creation:" + str(pid))
        state["known_sequences"][(pid, created)] = before[pid]["sequence"]
        generation = (pid, before[pid]["sequence"])
        previous_creation = state.setdefault("generation_creations", {}).get(generation)
        if previous_creation is not None and previous_creation != created:
            faults.append("creation_changed_for_same_sequence:" + str(pid))
        if pid in state["handles"] and created != state["handles"][pid].created:
            faults.append("cached_handle_creation_mismatch:" + str(pid))
        state["generation_creations"][generation] = created
    if before.get(state["pid"], {}).get("parent") != state["parent_pid"]:
        faults.append("root_parent_mismatch")
    if state["created"] < state["parent_created"]:
        faults.append("root_predates_owner_parent")
    try:
        owned = owned_tree(processes, state["pid"], state["created"])
    except ValueError as error:
        faults.append(str(error))
        owned = {}
    for pid in sorted(owned):
        handle = state["handles"][pid]
        try:
            first = handle.times()
            if first != (owned[pid]["created"], 0):
                faults.append("read_identity_not_live:" + str(pid))
                continue
            value = reader.read(handle)
            last = handle.times()
            if first != last:
                faults.append("identity_changed_during_read:" + str(pid))
            if type(value.get("private_ws")) is not int or value["private_ws"] < 0:
                raise ValueError("invalid private resident bytes")
            reads[pid] = dict(value, created=first[0], sequence=owned[pid]["sequence"], parent=owned[pid]["parent"],
                              handle_before=list(first), handle_after=list(last))
        except (OSError, ValueError, KeyError) as error:
            faults.append("private_resident_read_failed:" + str(pid))
            observations.append(dict(pid=pid, stage="read_private_resident", error=repr(error)))
    after, after_observation = sequences.snapshot()
    after_candidates = prospective_tree(after, state["pid"], historical)
    # Prove each extra identity separately. A pre-root process cannot descend
    # from this root; stale numeric parent PIDs alone are not ownership.
    historical_extras = candidates - prospective_tree(before, state["pid"])
    preexisting_identities = []
    for pid in sorted(historical_extras):
        identity = processes.get(pid, {})
        created = identity.get("created", 0)
        if not 0 < created < state["created"] or before.get(pid) != after.get(pid):
            continue
        handle = state["handles"].get(pid)
        if handle is None:
            continue
        try:
            current = handle.times()
        except OSError as error:
            faults.append("preexisting_identity_unreadable:" + str(pid))
            observations.append(dict(pid=pid, stage="preexisting_identity_check", error=repr(error)))
            continue
        if current == (created, 0):
            preexisting_identities.append(dict(pid=pid, created=created,
                                              parent=identity["parent"], sequence=identity["sequence"],
                                              root_created=state["created"], handle_after=list(current)))
    if historical_extras - {item["pid"] for item in preexisting_identities}:
        faults.append("historical_descendant_without_live_parent_chain")
    if candidates != after_candidates:
        faults.append("candidate_tree_changed_during_tick")
    for pid in sorted(candidates | after_candidates):
        if before.get(pid) != after.get(pid) or pid not in before or pid not in after:
            faults.append("sequence_or_parent_changed:" + str(pid))
    if before.get(state["parent_pid"]) != after.get(state["parent_pid"]) or state["parent_pid"] not in before:
        faults.append("owner_parent_sequence_changed")
    if state["parent_handle"].times() != parent_start:
        faults.append("owner_parent_changed_during_tick")
    for pid in sorted(owned):
        if state["handles"][pid].times() != (owned[pid]["created"], 0):
            faults.append("owned_identity_exited_during_tick:" + str(pid))
    for pid in state["previous_owned"] - set(owned):
        handle = state["handles"].get(pid)
        if handle is None:
            faults.append("known_identity_handle_missing:" + str(pid))
        else:
            _, exited = handle.times()
            if not exited or filetime_ns(exited) > wall_start:
                faults.append("known_live_identity_missing:" + str(pid))
    end, wall_end = time.monotonic_ns(), windows_time_ns()
    missing = sorted(set(owned) - set(reads))
    if any(not start <= before_observation["end_ns"] <= value["start_ns"] <= value["end_ns"] <= after_observation["start_ns"] <= end for value in reads.values()):
        faults.append("private_resident_read_outside_tick")
    for pid, identity in owned.items():
        state["identities"][str(pid) + ":" + str(identity["created"])] = identity
    row = dict(start_ns=start, end_ns=end, query_start_wall_ns=wall_start, query_end_wall_ns=wall_end,
               collection_start_wall_ns=before_observation["start_wall_ns"],
               collection_end_wall_ns=after_observation["end_wall_ns"], end_wall_ns=wall_end,
               main_pid=state["pid"], observation_version=MEMORY_OBSERVATION_VERSION,
               sequence_before_observation=before_observation, sequence_after_observation=after_observation,
               sequence_before=[dict(pid=pid, **before[pid]) for pid in sorted(candidates | {state["parent_pid"]}) if pid in before],
               sequence_after=[dict(pid=pid, **after[pid]) for pid in sorted(after_candidates | {state["parent_pid"]}) if pid in after],
               identity_observations=observations, disproven_preexisting_identities=preexisting_identities,
               measured=state["window_start"] is not None,
               processes=[dict(pid=pid, **value) for pid, value in sorted(reads.items())],
               missing=missing, faults=faults, tree_missing=not bool(owned),
               total=sum(value["private_ws"] for value in reads.values()))
    return row, owned


def close_memory_state(state: Dict[str, Any]) -> List[str]:
    if state.get("cleanup_attempted"):
        return []
    state["cleanup_attempted"] = True
    errors = []
    for label, handle in ([(str(pid), handle) for pid, handle in state["handles"].items()]
                          + [("pending", handle) for handle in state.get("pending_handles", [])]
                          + [("owner", state["parent_handle"])]):
        if handle is None:
            continue
        try:
            handle.close()
        except BaseException as error:
            errors.append(label + ":" + repr(error))
    return errors



def finalize_memory_states(active: Dict[Path, Any], finish: Any) -> List[str]:
    errors = []
    for folder, state in active.items():
        try:
            if not state.get("finished"):
                finish(folder, state, interrupted=True)
        except BaseException as error:
            errors.append("finish:" + repr(error))
        finally:
            errors.extend(close_memory_state(state))
    return errors


class BrowserMemorySampler(threading.Thread):
    """100 ms handle-bound private WS with complete before/after generation gates."""
    def __init__(self, output: Path) -> None:
        super().__init__(daemon=True)
        self.output = output
        self.stop = threading.Event()
        self.error = None

    def run(self) -> None:
        active = {}
        cleanup_errors = []
        try:
            sequences, reader = WindowsProcessSequences(), WindowsHandlePrivateResident()
            while not self.stop.is_set():
                start = time.monotonic_ns()
                for marker in sorted(self.output.glob("round-*/owned-browser.json")):
                    folder = marker.parent
                    if folder in active:
                        continue
                    try:
                        claim = json.loads(marker.read_bytes())
                    except json.JSONDecodeError:
                        continue
                    handle = WindowsProcessHandle(claim["pid"])
                    pending = dict(handles={claim["pid"]: handle}, parent_handle=None)
                    try:
                        created_ns = filetime_ns(handle.created)
                        if not claim["spawn_started_epoch_ms"] * 1000000 - 2000000 <= created_ns <= claim["spawn_returned_epoch_ms"] * 1000000 + 2000000:
                            raise ValueError("owned root creation outside actual spawn interval")
                        parent_handle = WindowsProcessHandle(claim["parent_pid"])
                        pending["parent_handle"] = parent_handle
                        active[folder] = dict(pid=claim["pid"], parent_pid=claim["parent_pid"], created=handle.created,
                                              parent_created=parent_handle.created, parent_handle=parent_handle,
                                              handles={claim["pid"]: handle}, ticks=[], identities={}, previous_owned=set(),
                                              window_start=None, window_stop=None)
                    except BaseException:
                        cleanup_errors.extend(close_memory_state(pending))
                        raise
                for folder, state in list(active.items()):
                    if state.get("finished"):
                        continue
                    for signal, key in (("memory-start.signal", "window_start"), ("memory-stop.signal", "window_stop")):
                        if state[key] is None and (folder / signal).exists():
                            try:
                                state[key] = json.loads((folder / signal).read_bytes())
                            except json.JSONDecodeError:
                                pass
                    row, owned = sample_handle_bound_tree(state, sequences, reader)
                    state["ticks"].append(row)
                    state["previous_owned"] = set(owned)
                    ready = folder / "memory-ready.json"
                    if not ready.exists() and owned and not row["missing"] and not row["faults"]:
                        write_json(ready, dict(pid=state["pid"], created=state["created"],
                                              counter="EX2.PrivateWorkingSetSize", observation_version=MEMORY_OBSERVATION_VERSION))
                    started = folder / "memory-started.json"
                    if row["measured"] and not started.exists():
                        write_json(started, dict(first_tick_end_ns=row["end_ns"], first_tick_end_wall_ns=row["end_wall_ns"]))
                    if state["window_stop"] is not None:
                        self.finish(folder, state)
                        state["finished"] = True
                        cleanup_errors.extend(close_memory_state(state))
                        if cleanup_errors:
                            raise RuntimeError("memory handle cleanup unconfirmed")
                elapsed = (time.monotonic_ns() - start) / 1e9
                self.stop.wait(max(0, .1 - elapsed))
        except BaseException as error:
            self.error = repr(error)
        finally:
            cleanup_errors.extend(finalize_memory_states(active, self.finish))
            if cleanup_errors:
                self.error = (self.error or "") + "; cleanup:" + repr(cleanup_errors)
            if self.error:
                write_json(self.output / "memory-sampler-error.json", dict(error=self.error,
                           observation_version=MEMORY_OBSERVATION_VERSION, cleanup_errors=cleanup_errors))

    @staticmethod
    def finish(folder: Path, state: Dict[str, Any], interrupted: bool = False) -> None:
        rows = [row for row in state["ticks"] if row.get("measured", True)]
        gaps = [(b["end_ns"] - a["end_ns"]) / 1e6 for a, b in zip(rows, rows[1:])]
        start_signal, stop_signal = state.get("window_start"), state.get("window_stop")
        start_gap = (rows[0]["end_wall_ns"] - start_signal["epoch_ms"] * 1000000) / 1e6 if rows and start_signal else None
        stop_gap = (rows[-1]["end_wall_ns"] - stop_signal["epoch_ms"] * 1000000) / 1e6 if rows and stop_signal else None
        durations = [(x["end_ns"] - x["start_ns"]) / 1e6 for x in rows]
        wall_drift = [abs((row["end_wall_ns"] - rows[0]["end_wall_ns"]) - (row["end_ns"] - rows[0]["end_ns"])) / 1e6 for row in rows] if rows else []
        valid = len(rows) >= 2 and start_gap is not None and stop_gap is not None and 0 <= start_gap <= 250 and 0 <= stop_gap <= 250 and not interrupted and not any(x["missing"] or x.get("faults") or x["tree_missing"] or x["total"] <= 0 for x in rows) and max(gaps or [0]) <= 250 and max(durations or [0]) <= 250 and max(wall_drift or [0]) <= 50
        write_json(folder / "memory.json", dict(status="sampled" if valid else "invalid", interrupted=interrupted,
                   units="private resident bytes", observation_version=MEMORY_OBSERVATION_VERSION,
                   interval_ms=100, maximum_interval_ms=max(gaps or [0]),
                   start_gap_ms=start_gap, stop_gap_ms=stop_gap, maximum_tick_duration_ms=max(durations or [0]), maximum_wall_clock_drift_ms=max(wall_drift or [0]), window_start=start_signal, window_stop=stop_signal,
                   sampled_peak=max([x["total"] for x in rows] or [0]), identities=state["identities"], ticks=rows,
                   pre_navigation_warming_ticks=[row for row in state["ticks"] if not row.get("measured", True)],
                   limitations="max_t(sum_owned_WS_t) over bounded sequential handle reads, not global atomic instants or sum of process maxima; sub-interval-lived children and instantaneous peaks unobserved"))


def png_pixels(data: bytes) -> Dict[str, Any]:
    """Decode only the RGB/RGBA, noninterlaced PNG emitted by Edge screencast."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not PNG")
    index, packed, header = 8, bytearray(), None
    while index < len(data):
        length = struct.unpack(">I", data[index:index + 4])[0]
        kind = data[index + 4:index + 8]
        payload = data[index + 8:index + 8 + length]
        if len(payload) != length or zlib.crc32(kind + payload) & 0xffffffff != struct.unpack(">I", data[index + 8 + length:index + 12 + length])[0]:
            raise ValueError("invalid PNG chunk")
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", payload)
        elif kind == b"IDAT":
            packed.extend(payload)
        index += length + 12
        if kind == b"IEND":
            break
    if header is None:
        raise ValueError("missing PNG header")
    width, height, depth, kind, compression, filtering, interlace = header
    if depth != 8 or kind not in (2, 6) or compression or filtering or interlace or width * height > 8000000:
        raise ValueError("unsupported PNG profile")
    channels = 3 if kind == 2 else 4
    stride = width * channels
    decoder = zlib.decompressobj()
    raw = decoder.decompress(bytes(packed), height * (stride + 1) + 1)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("invalid PNG compressed boundary")
    if len(raw) != height * (stride + 1):
        raise ValueError("PNG size mismatch")
    rows, previous = [], bytearray(stride)
    for y in range(height):
        mode = raw[y * (stride + 1)]
        row = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if mode > 4:
            raise ValueError("unknown PNG filter")
        for x in range(stride):
            left = row[x - channels] if x >= channels else 0
            up = previous[x]
            diagonal = previous[x - channels] if x >= channels else 0
            if mode == 1:
                predictor = left
            elif mode == 2:
                predictor = up
            elif mode == 3:
                predictor = (left + up) // 2
            elif mode == 4:
                p = left + up - diagonal
                distances = [abs(p - left), abs(p - up), abs(p - diagonal)]
                predictor = (left, up, diagonal)[distances.index(min(distances))]
            else:
                predictor = 0
            row[x] = (row[x] + predictor) & 255
        rows.append(bytes(row))
        previous = row
    return dict(width=width, height=height, channels=channels, rows=rows)


def observe_round(folder: Path, derived: Optional[Path] = None) -> Dict[str, float]:
    """Extract observed compositor latency, never infer paint from DOM/rAF."""
    value = json.loads((folder / "result.json").read_bytes())
    if not value.get("success"):
        raise ValueError("functional or cleanup failure")
    for kind in ("edgeExit", "serverExit"):
        if value[kind].get("code") != 0 or value[kind].get("signal") is not None or value[kind].get("unconfirmed"):
            raise ValueError("round child cleanup failed")
    memory_bytes = (folder / "memory.json").read_bytes()
    if digest(memory_bytes) != value["memory"]["raw_sha256"]:
        raise ValueError("native memory raw hash changed")
    memory = json.loads(memory_bytes)
    if memory["status"] != "sampled" or memory.get("observation_version") != MEMORY_OBSERVATION_VERSION:
        raise ValueError("invalid native private working-set sampling")
    first = value["inputObservation"]
    origin = first["navigationOrigin"] / 1000
    navigation = [x for x in value["requests"] if x["type"] == "Document"]
    if len(navigation) != 1:
        raise ValueError("ambiguous navigation clock")
    document = navigation[0]
    cdp_origin = origin - document["wallTime"] + document["timestamp"]
    perf = {x["name"]: x["value"] for x in value["clock"]["metrics"]}
    if abs(cdp_origin - perf["NavigationStart"]) > .05:
        raise ValueError("navigation clock disagreement over 50 ms")
    boundary = cdp_origin + first["now"] / 1000
    static = [x for x in value["completed"] if not x["path"].startswith("/api/") and x["timestamp"] <= boundary]
    if not any(x["path"] == "/" for x in static):
        raise ValueError("first-screen network trace incomplete")
    requests = [x for x in value["requests"] if x["path"] == "/api/v1/artifacts/target-preview/preview"]
    if len(requests) != 1:
        raise ValueError("target preview not a unique fresh HTTP request")
    request = requests[0]
    observation = value["highlightObservation"]
    # Computed CSS rgb is captured from the exact visible token rectangle.
    import re
    match = re.fullmatch(r"rgb\((\d+), (\d+), (\d+)\)", observation["color"] or "")
    if not match or not observation["visible"]:
        raise ValueError("missing colored visible token")
    color = tuple(map(int, match.groups()))
    rect = observation["rect"]
    template = png_pixels((folder / "preview.png").read_bytes())
    width, height = value["spec"].get("width", 1280), value["spec"].get("height", 900)
    if (template["width"], template["height"]) != (width, height):
        raise ValueError("unexpected reference screenshot pixel scale")
    x_range = range(max(0, math.floor(rect["x"])), min(width, math.ceil(rect["x"] + rect["width"])))
    y_range = range(max(0, math.floor(rect["y"])), min(height, math.ceil(rect["y"] + rect["height"])))
    def crop(image: Dict[str, Any]) -> List[Any]:
        return [tuple(image["rows"][y][x * image["channels"]:x * image["channels"] + 3]) for y in y_range for x in x_range]
    reference = crop(template)
    if sum(all(abs(a - b) <= 2 for a, b in zip(pixel, color)) for pixel in reference) < 3 or all(all(abs(a - b) <= 2 for a, b in zip(pixel, color)) for pixel in reference):
        raise ValueError("reference crop lacks keyword foreground/background pattern")
    paints = []
    for frame in value["frames"]:
        stamp = frame["metadata"].get("timestamp")
        if stamp is None or stamp < request["wallTime"] or stamp * 1000 > value["highlightWindowEndEpochMs"]:
            continue
        image = png_pixels((folder / frame["file"]).read_bytes())
        # DPR and screencast dimensions are fixed to viewport dimensions.
        if image["width"] != value["spec"].get("width", 1280) or image["height"] != value["spec"].get("height", 900):
            raise ValueError("unexpected screencast pixel scale")
        if frame["metadata"].get("offsetTop", 0) != 0 or frame["metadata"].get("pageScaleFactor", 1) != 1:
            raise ValueError("unsupported compositor viewport transform")
        actual = crop(image)
        if len(actual) == len(reference) and all(all(abs(a - b) <= 2 for a, b in zip(left, right)) for left, right in zip(actual, reference)):
            paints.append(dict(epoch=stamp, file=frame["file"], matching_crop_pixels=len(actual)))
    if not paints:
        raise ValueError("no compositor frame proves colored token pixels")
    paint = min(paints, key=lambda x: x["epoch"])
    if derived is not None:
        write_json(derived / (folder.name + "-paint.json"), dict(request=request, first_observed_frame=paint,
                   token=observation, window_end_epoch_ms=value["highlightWindowEndEpochMs"],
                   scope="observed matching compositor crop upper bound, frame scheduling included; not exact paint event"))
    return dict(first_input_ms=first["now"], first_screen_static_bytes=sum(x["encodedDataLength"] for x in static),
                highlight_observed_ms=(paint["epoch"] - request["wallTime"]) * 1000,
                background_takeover_ms=(int(value["backgroundVisibleMonotonicNs"]) - int(value["releaseStartedMonotonicNs"])) / 1e6,
                private_ws_sampled_peak_bytes=memory["sampled_peak"])


def analyze_run(folder: Path, derived: Optional[Path] = None) -> Dict[str, Any]:
    errors = []
    try:
        source_bytes = regular_path(folder / "source-inputs.json", ROOT).read_bytes()
        identity = json.loads(source_bytes)
        verify_source(identity)
        files = identity["files"]
        if identity["protocol"] != PROTOCOL or len(files) != len({x["path"] for x in files}):
            raise ValueError("invalid source identity")
        with zipfile.ZipFile(str(regular_path(folder / "source-inputs.zip", ROOT))) as archive:
            if len(archive.infolist()) != len(files) or set(archive.namelist()) != {x["path"] for x in files}:
                raise ValueError("source ZIP input set mismatch")
            for row in files:
                data = archive.read(row["path"])
                if len(data) != row["size"] or digest(data) != row["sha256"]:
                    raise ValueError("source ZIP bytes mismatch")
        config = json.loads(regular_path(folder / "invocation-inputs.json", ROOT).read_bytes())
        mode = config["mode"]
        if config.get("memory_observation_version") != MEMORY_OBSERVATION_VERSION:
            raise ValueError("memory observation implementation differs")
        if mode == "diagnostic":
            raise ValueError("diagnostic control round cannot qualify smoke or performance")
        if config.get("diagnostic_smoke_case") is not None:
            raise ValueError("diagnostic case cannot qualify a complete run")
        expected = build_schedule(mode, config.get("retest", False), config.get("retest_cell"))
        if Path(config["root"]) != ROOT or Path(config["out"]) != folder or Path(config["source_manifest"]) != folder / "source-inputs.json":
            raise ValueError("invocation source/output binding mismatch")
        if json.loads((folder / "schedule.json").read_bytes()) != expected or config["schedule"] != expected:
            raise ValueError("schedule is not the frozen complete finite schedule")
        if (folder / "manifest.json").read_bytes() != (FIXTURE / "manifest.json").read_bytes():
            raise ValueError("run fixture manifest changed")
        build_bytes = (folder / "build-inputs.json").read_bytes()
        runtime_bytes = (folder / "runtime-inputs.json").read_bytes()
        if digest(build_bytes) != config["build_results_sha256"] or digest(runtime_bytes) != config["runtime_manifest_sha256"]:
            raise ValueError("build/runtime provenance bytes changed")
        builds = json.loads(build_bytes)
        build_source_bytes = regular_path(folder / "build-source-inputs.json", ROOT).read_bytes()
        binding = verify_build_sources(build_source_bytes, regular_path(folder / "build-source-inputs.zip", ROOT), source_bytes)
        binding_bytes = regular_path(folder / "build-source-binding.json", ROOT).read_bytes()
        if json.loads(binding_bytes) != binding or digest(binding_bytes) != config["build_source_binding_sha256"]:
            raise ValueError("build/measurement source binding changed")
        if builds["exitCode"] != 0 or builds["violations"] or builds["sourceManifestSha256"] != digest(build_source_bytes):
            raise ValueError("build source identity differs from original build inputs")
        for build in builds["builds"]:
            for row in build["files"]:
                blob = regular_path(Path(build["directory"]) / row["path"], ROOT).read_bytes()
                if len(blob) != row["size"] or digest(blob) != row["sha256"]:
                    raise ValueError("measured build bytes changed")
        runtime_root = Path(config["runtime_root"])
        for row in json.loads(runtime_bytes)["files"]:
            if row["path"].startswith("lv_trans/"):
                for base in (ROOT, runtime_root):
                    blob = regular_path(base / row["path"], base).read_bytes()
                    if len(blob) != row["size"] or digest(blob) != row["sha256"]:
                        raise ValueError("measured runtime bytes changed")
        invocation = json.loads((folder / "invocation.json").read_bytes())
        if invocation["native_exit_code"] != 0 or invocation["timeout"] or invocation["cleanup_unconfirmed"] or not invocation["memory_thread_finished"] or invocation["memory_sampler_error"] or not invocation["source_unchanged"]:
            raise ValueError("invocation failed or sampler/cleanup unconfirmed")
        report = json.loads((folder / "browser-results.json").read_bytes())
        if report["protocol"] != PROTOCOL or report["mode"] != mode or report["expectedRounds"] != len(expected) or len(report["rounds"]) != len(expected) or not report["success"]:
            raise ValueError("incomplete or failed fixed matrix")
        for i, (row, spec) in enumerate(zip(report["rounds"], expected)):
            if row["spec"] != spec or row["folder"] != "round-%04d-%s" % (i, spec["phase"]) or not row["success"]:
                raise ValueError("round order/spec mismatch")
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as error:
        return dict(status="invalid", errors=[dict(binding=str(error))], comparisons=[], rounds=[], performance_accepted=False)
    rounds, errors = [], []
    versions = set()
    for row in report["rounds"]:
        try:
            raw = json.loads((folder / row["folder"] / "result.json").read_bytes())
            if raw["spec"] != row["spec"]:
                raise ValueError("raw round spec mismatch")
            versions.add(json.dumps(raw["version"], sort_keys=True))
            if mode == "smoke" and row["spec"].get("fault"):
                rounds.append(dict(folder=row["folder"], spec=row["spec"], metrics=None, scope="predeclared functional failure/delay profile, no performance comparison"))
                continue
            metrics = observe_round(folder / row["folder"], derived)
            rounds.append(dict(folder=row["folder"], spec=row["spec"], metrics=metrics))
        except (ValueError, KeyError, OSError, struct.error) as error:
            errors.append(dict(folder=row["folder"], error=str(error)))
    if len(versions) != 1:
        errors.append(dict(binding="Edge version changed across rounds"))
    comparisons = []
    cells = [] if mode == "smoke" else sorted({x["spec"]["cell"] for x in rounds})
    for cell in cells:
        selected = [x for x in rounds if x["spec"].get("cell", 0) == cell and x["spec"].get("sample_kind") == "formal"]
        for metric in ("first_input_ms", "first_screen_static_bytes", "highlight_observed_ms", "background_takeover_ms", "private_ws_sampled_peak_bytes"):
            values = [[x["metrics"][metric] for x in selected if x["spec"]["phase"] == phase] for phase in ("H0S1", "H1S1")]
            n = 50 if config.get("retest") or mode == "measure" else 10
            if any(len(v) != n for v in values):
                errors.append(dict(cell=cell, metric=metric, error="incomplete per-phase effective sample count"))
                continue
            result = compare(*values)
            if metric == "private_ws_sampled_peak_bytes":
                result["sampled_max_ratio"] = max(values[1]) / max(values[0])
                if result["status"] == "passed" and result["sampled_max_ratio"] > 1.05:
                    result["status"] = "regression"
            comparisons.append(dict(cell=cell, metric=metric, **result))
    if any(x["status"].startswith("invalid") for x in comparisons):
        errors.append(dict(binding="invalid comparison denominator"))
    status = "invalid" if errors else "regression" if any(x["status"] == "regression" for x in comparisons) else "noise_blocked" if any(x["status"] == "noise_blocked" for x in comparisons) else "passed" if comparisons else "functional_only"
    return dict(status=status, mode=mode, retest=config.get("retest", False), retest_cell=config.get("retest_cell"), expected_rounds=len(expected), rounds=rounds, errors=errors, comparisons=comparisons,
                performance_accepted=False, scope="one batch only; requires complete fixed matrix, allowed retest disposition and independent review for A16")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("materialize", "build", "diagnostic", "smoke", "readiness", "measure", "memory-calibration", "analyze"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--node", type=Path, default=Path("D:/Program Files/nodejs/node.exe"))
    parser.add_argument("--edge", type=Path, default=Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"))
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--runtime-manifest", type=Path)
    parser.add_argument("--retest", action="store_true", help="the single predeclared 50-sample noise retest")
    parser.add_argument("--cell", type=int, help="one original cell ID, only for a measure --retest")
    parser.add_argument("--diagnostic-case", type=int, choices=range(18), help="one original smoke case; diagnostic only, never qualification")
    args = parser.parse_args(argv)
    schedule = None
    if args.mode in ("diagnostic", "smoke", "readiness", "measure"):
        try:
            schedule = build_schedule(args.mode, args.retest, args.cell, args.diagnostic_case)
        except ValueError as error:
            parser.error(str(error))
    elif args.retest or args.cell is not None or args.diagnostic_case is not None:
        parser.error("retest/cell are only applicable to performance modes")
    output = Path(os.path.abspath(str(args.out)))
    if not contained(output, ROOT / "output/architecture-benchmark") or output.exists():
        parser.error("--out must be a new directory under output/architecture-benchmark")
    regular_path(output.parent, ROOT, directory=True)
    output.mkdir()
    manifest = load_manifest(FIXTURE / "manifest.json")
    identity = snapshot(output)
    for row in manifest["samples"]:
        (output / (row["id"] + ".txt")).write_bytes(sample_code(row["bytes"]))
    (output / "manifest.json").write_bytes((FIXTURE / "manifest.json").read_bytes())
    if args.mode == "analyze":
        if args.inputs is None:
            parser.error("--inputs is required for analysis")
        regular_path(args.inputs, ROOT, directory=True)
        result = analyze_run(args.inputs, output)
        verify_source(identity)
        write_json(output / "analysis.json", result)
        return 0 if result["status"] in ("passed", "functional_only") else 1
    if args.mode == "materialize":
        write_json(output / "summary.json", dict(status="materialized_only", performance_accepted=False, source_files=len(identity["files"])))
        return 0
    if args.mode == "memory-calibration":
        counter = WindowsPrivateWorkingSet()
        try:
            before_start = time.monotonic_ns()
            before = counter.collect().get(os.getpid())
            before_end = time.monotonic_ns()
            block = bytearray(32 * 1024 * 1024)
            for i in range(0, len(block), 4096):
                block[i] = 42
            time.sleep(.2)
            after_start = time.monotonic_ns()
            after = counter.collect().get(os.getpid())
            after_end = time.monotonic_ns()
            if before is None or after is None or before <= 0 or after <= 0 or not 16 * 1024 * 1024 <= after - before <= 96 * 1024 * 1024:
                raise RuntimeError("private resident counter calibration failed")
            verify_source(identity)
            write_json(output / "summary.json", dict(status="counter_response_checked", pid=os.getpid(), before=before, after=after, delta=after - before, units="private resident bytes", before_monotonic_ns=[before_start, before_end], after_monotonic_ns=[after_start, after_end], counter_paths=[r"\Process V2(*)\Process ID", r"\Process V2(*)\Working Set - Private", r"\Process V2(*)\Creating Process ID"], missing_counter=False, source_unchanged=True, scope="own process touched allocation response and named PDH counter only; delta does not distinguish committed bytes by itself; not complete browser sampler calibration or performance"))
        finally:
            counter.close()
        return 0
    env = private_environment(output)
    edge_metadata = ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemDrive", "USERNAME", "USERDOMAIN", "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "CommonProgramFiles", "CommonProgramFiles(x86)", "HOMEDRIVE", "HOMEPATH", "COMSPEC")
    # Edge needs Windows KnownFolder metadata; the Python facade retains its
    # private roots. Only these non-secret path values cross to the Node owner.
    for name in edge_metadata:
        if name in os.environ:
            env["A16_EDGE_" + name] = os.environ[name]
    command = [str(args.node), str(ROOT / "web/scripts" / ("browser-build.mjs" if args.mode == "build" else "browser-driver.mjs"))]
    config = dict(mode=args.mode, root=str(ROOT), out=str(output), inputs=str(args.inputs) if args.inputs else None, edge=str(args.edge), python=sys.executable, python_version=sys.version, runtime_root=str(args.runtime_root) if args.runtime_root else None, runtime_manifest=str(args.runtime_manifest) if args.runtime_manifest else None, manifest=str(FIXTURE / "manifest.json"), source_manifest=str(output / "source-inputs.json"), retest=args.retest, retest_cell=args.cell)
    if schedule is not None:
        config["schedule"] = schedule
        config["diagnostic_smoke_case"] = args.diagnostic_case
        if args.diagnostic_case is not None:
            config["diagnostic_smoke_schedule"] = build_schedule("smoke")
        if args.inputs is None or args.runtime_root is None or args.runtime_manifest is None:
            parser.error("browser modes require explicit build/runtime inputs")
        build_bytes = regular_path(args.inputs / "build-results.json", ROOT).read_bytes()
        build_source_bytes = regular_path(args.inputs / "source-inputs.json", ROOT).read_bytes()
        build_archive = regular_path(args.inputs / "source-inputs.zip", ROOT)
        binding = verify_build_sources(build_source_bytes, build_archive, (output / "source-inputs.json").read_bytes())
        builds = json.loads(build_bytes)
        if builds["exitCode"] != 0 or builds["violations"] or builds["sourceManifestSha256"] != digest(build_source_bytes):
            raise ValueError("build source provenance mismatch")
        (output / "build-source-inputs.json").write_bytes(build_source_bytes)
        (output / "build-source-inputs.zip").write_bytes(build_archive.read_bytes())
        write_json(output / "build-source-binding.json", binding)
        config["build_source_binding_sha256"] = digest((output / "build-source-binding.json").read_bytes())
        runtime_bytes = regular_path(args.runtime_manifest, ROOT).read_bytes()
        config["build_results_sha256"] = digest(build_bytes)
        config["runtime_manifest_sha256"] = digest(runtime_bytes)
        (output / "build-inputs.json").write_bytes(build_bytes)
        (output / "runtime-inputs.json").write_bytes(runtime_bytes)
    command.append(str(output / "invocation-inputs.json"))
    sampler = BrowserMemorySampler(output) if args.mode in ("diagnostic", "smoke", "readiness", "measure") else None
    if sampler:
        sampler.start()
        config["memory_sampler_bound"] = True
        config["memory_observation_version"] = MEMORY_OBSERVATION_VERSION
    # Config is written only after its complete schedule/native binding exists.
    write_json(output / "invocation-inputs.json", config)
    started = time.monotonic()
    process = subprocess.Popen(command, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # The browser driver owns cleanup; the parent never kills a Node parent and
    # silently assumes its Edge/server descendants disappeared.
    try:
        stdout, stderr = process.communicate(timeout=manifest["bounds"]["total_runtime_seconds"])
        timeout = False
    except subprocess.TimeoutExpired:
        timeout = True
        (output / "abort.signal").write_bytes(b"cooperative deadline\n")
        try:
            stdout, stderr = process.communicate(timeout=manifest["bounds"]["cleanup_grace_seconds"])
        except subprocess.TimeoutExpired as error:
            stdout, stderr = error.output or b"", error.stderr or b""
    (output / "stdout.log").write_bytes(stdout)
    (output / "stderr.log").write_bytes(stderr)
    if sampler:
        sampler.stop.set()
        sampler.join(timeout=10)
    verify_source(identity)
    memory_finished = sampler is None or not sampler.is_alive()
    memory_error = sampler.error if sampler else None
    write_json(output / "invocation.json", dict(command=command, native_exit_code=process.returncode, owned_pid=process.pid, timeout=timeout, cleanup_unconfirmed=process.poll() is None, memory_thread_finished=memory_finished, memory_sampler_error=memory_error, elapsed_seconds=time.monotonic() - started, source_unchanged=True, scope="exact isolated invocation, not OS sandbox"))
    return 0 if process.returncode == 0 and not timeout and memory_finished and not memory_error else 1


if __name__ == "__main__":
    raise SystemExit(main())
