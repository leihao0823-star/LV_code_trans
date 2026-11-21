"""W0 offline measurements, guarded tests and recoverable source snapshots.

This driver never grants delivery qualification. Raw observations and isolated
profiles are written below output/; manifests and regression tests are formal
project files. Python >=3.8, standard library only until an explicit test run.
"""
from __future__ import annotations

import argparse
import ast
import ctypes
import hashlib
from importlib import metadata
import json
import math
import os
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
import weakref
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "architecture-upgrade-v1"
DEFAULT_MANIFEST = ROOT / "tests/fixtures/architecture_benchmark/manifest.json"
DEFAULT_TESTS = [
    "tests/test_architecture_benchmark.py", "tests/test_call_graph.py",
    "tests/test_behavior_probe.py", "tests/test_cli.py",
    "tests/test_delivery_contracts.py", "tests/test_delivery_gate.py",
    "tests/test_workbench_runs.py", "tests/test_workbench_store.py",
]
LOCK_CHILD_SOURCE = (
    "import os, sys, time\n"
    "path = sys.argv[1]\n"
    "handle = open(path, 'a+b')\n"
    "os.lseek(handle.fileno(), 0, os.SEEK_SET)\n"
    "import msvcrt\n"
    "msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)\n"
    "print('locked', flush=True)\n"
    "time.sleep(60)\n"
)
RESOURCE_CHILD_SOURCE = (
    "import sys; sys.path.insert(0,sys.argv[1]); "
    "import lv_trans; import lv_trans.agent.skills as skills; "
    "assert all(module.__file__.replace(chr(92),'/').startswith("
    "sys.argv[1].replace(chr(92),'/')+'/') for module in (lv_trans, skills)); "
    "from lv_trans.agent.skills import SkillRegistry; "
    "catalog=SkillRegistry().catalog(); "
    "assert len(catalog)==5; print([item['id'] for item in catalog])"
)


def digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False,
                               indent=2) + "\n", encoding="utf-8")


def within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def redacted_process_command(executable: Any, command: Any) -> Dict[str, Any]:
    """Retain only exact, argument-free version probes; never serialize env/cwd."""
    if type(executable) is not str and isinstance(command, (list, tuple)) and command:
        executable = command[0]
    name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower() if type(executable) is str else ""
    result = {"executable": name if name in ("cmd.exe", "cmd", "command.com", "python.exe", "python")
              else "<redacted>", "command": "<redacted>", "redacted": True}
    if type(command) is not str or len(command) > 4096:
        return result
    if executable is None:
        # CPython 3.10 may leave executable unset after expanding shell=True.
        match = re.fullmatch(
            r'(?:"(?:[a-z]:[\\/][^"\r\n&|<>]*)?cmd(?:\.exe)?"|'
            r'(?:[a-z]:[\\/][^"\r\n&|<>]*)?cmd(?:\.exe)?) /c '
            r'"(ver|command /c ver|cmd /c ver)"', command, re.I)
        if match:
            result.update(executable="cmd.exe", command='<cmd.exe> /c "' + match.group(1).lower() + '"')
            return result
    for probe in ("ver", "command /c ver", "cmd /c ver"):
        if command.lower() == probe:
            result["command"] = probe
            return result
        if name not in ("cmd.exe", "cmd"):
            continue
        for prefix in (executable, '"' + executable + '"'):
            if command.lower() == (prefix + ' /c "' + probe + '"').lower():
                result["command"] = '<cmd.exe> /c "' + probe + '"'
                return result
    return result


class OfflinePolicy:
    """Process audit guard; deliberately not an OS sandbox or runner profile."""

    def __init__(self, root: Path, output: Path, *, allow_test_io: bool = False) -> None:
        self.root = Path(os.path.abspath(str(root)))
        self.output = Path(os.path.abspath(str(output)))
        self.denied = [self.root / name for name in
                       ("mock", "config", ".git", ".claude", ".codex", ".aws", ".agents")]
        self.runtime = [Path(os.path.abspath(value)) for value in
                        (sys.prefix, sys.base_prefix, os.environ.get("SystemRoot", "C:/Windows"))]
        self.violations: List[str] = []
        self.denial_sites: List[Dict[str, Any]] = []
        self._launch = threading.local()
        self.guarded_children = 0
        self.guarded_resource_children = 0
        self.allow_test_io = allow_test_io
        self.test_connections = 0
        self._listeners = weakref.WeakSet()
        self._listeners_lock = threading.RLock()

    def _record_process_denial(self, executable: Any, command: Any) -> None:
        """Bound diagnostics without source-line lookup, locals or policy changes."""
        if len(self.denial_sites) >= 32:
            return
        try:
            stack = []
            frame = sys._getframe(1)
            try:
                while frame is not None and len(stack) < 40:
                    stack.append({"file": frame.f_code.co_filename, "line": frame.f_lineno,
                                  "function": frame.f_code.co_name})
                    frame = frame.f_back
            finally:
                del frame
            self.denial_sites.append({"event": "subprocess.Popen",
                                      "process": redacted_process_command(executable, command),
                                      "stack": list(reversed(stack))})
        except Exception:
            # Diagnostics must not replace the original PermissionError or grant IO.
            self.denial_sites.append({"event": "subprocess.Popen", "diagnostic": "capture_failed"})

    def _owned_listener(self, address: Any) -> bool:
        if not isinstance(address, tuple) or len(address) not in (2, 4):
            return False
        if address[0] not in ("127.0.0.1", "::1"):
            return False
        with self._listeners_lock:
            for listener in tuple(self._listeners):
                try:
                    if (listener.getsockname() == address and
                            listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                        return True
                except OSError:
                    continue
        return False

    def _fixture_child(self, command: Any, options: Dict[str, Any]) -> Optional[tuple]:
        if (options.get("shell") or any(options.get(key) is not None for key in
                ("executable", "env", "preexec_fn")) or not isinstance(command, (list, tuple))):
            return None
        cwd = options.get("cwd")
        if cwd is not None and not within(Path(cwd).resolve(), self.output):
            return None
        if (len(command) == 4 and list(command[:2]) == [sys.executable, "-c"] and
                command[2] == LOCK_CHILD_SOURCE and
                within(Path(command[3]).resolve(), self.output)):
            return command[2], command[3], "lock"
        if not (self.allow_test_io and len(command) == 6 and
                list(command[:4]) == [sys.executable, "-B", "-I", "-c"] and
                command[4] == RESOURCE_CHILD_SOURCE):
            return None
        archive = Path(command[5]).resolve()
        if (not within(archive, self.output) or archive.name != "agent-resource-fixture.zip" or
                cwd is None or Path(cwd).resolve() != archive.parent):
            return None
        # Only the exact source/resource fixture is executable, not arbitrary ZIP code.
        expected = {"lv_trans/__init__.py": b""}
        for name in ("__init__.py", "skills.py", "tool_definitions.py", "contracts.py", "resources/__init__.py",
                     "resources/vi-inspection.txt", "resources/analysis-plan.txt",
                     "resources/python-conversion.txt", "resources/c-conversion.txt",
                     "resources/result-review.txt"):
            expected["lv_trans/agent/" + name] = (self.root / "lv_trans/agent" / name).read_bytes()
        try:
            with zipfile.ZipFile(archive) as bundle:
                if (sorted(bundle.namelist()) != sorted(expected) or
                        any(bundle.read(name) != data for name, data in expected.items())):
                    return None
        except (OSError, zipfile.BadZipFile):
            return None
        return command[4], str(archive), "resource"

    def audit(self, event: str, args: tuple) -> None:
        if self.allow_test_io and event == "socket.bind":
            sock, address = args
            if (sock.family in (socket.AF_INET, socket.AF_INET6) and
                    sock.type == socket.SOCK_STREAM and isinstance(address, tuple) and
                    address[0] in ("127.0.0.1", "::1")):
                with self._listeners_lock:
                    self._listeners.add(sock)
                return
            self.violations.append(event)
            raise PermissionError("Offline guard denied non-loopback test listener")
        if (self.allow_test_io and event in ("socket.connect", "socket.connect_ex") and
                len(args) == 2 and isinstance(args[0], socket.socket) and
                args[0].family in (socket.AF_INET, socket.AF_INET6) and
                args[0].type == socket.SOCK_STREAM and args[0].fileno() >= 0 and
                self._owned_listener(args[1]) and
                args[0].family == (socket.AF_INET if args[1][0] == "127.0.0.1" else socket.AF_INET6)):
            self.test_connections += 1
            return
        if self.allow_test_io and event == "socket.getaddrinfo":
            if args[0] in ("127.0.0.1", "::1"):
                return
            self.violations.append(event)
            raise PermissionError("Offline guard denied test DNS lookup")
        if event in ("socket.connect", "socket.connect_ex", "subprocess.Popen",
                     "socket.sendto", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                     "socket.getnameinfo",
                     "os.system", "os.spawn", "os.posix_spawn"):
            if event == "subprocess.Popen" and getattr(self._launch, "lock_child", False):
                self._launch.lock_child = False
                return
            self.violations.append(event)
            if event == "subprocess.Popen":
                self._record_process_denial(args[0] if args else None, args[1] if len(args) > 1 else None)
            raise PermissionError("Offline guard denied external operation: " + event)
        if event in ("os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.link", "os.symlink", "os.chmod", "os.utime"):
            paths = args[:2] if event in ("os.rename", "os.link", "os.symlink") else args[:1]
            for value in paths:
                if isinstance(value, (str, bytes, os.PathLike)) and not within(
                    Path(os.path.abspath(os.fsdecode(value))).resolve(), self.output):
                    self.violations.append(event)
                    raise PermissionError("Offline guard denied mutation outside isolated output")
            return
        if event != "open" or not args or isinstance(args[0], int):
            return
        path = Path(os.path.abspath(os.fsdecode(args[0])))
        if str(path).lower() in ("nul", "\\\\.\\nul", "\\\\.\\nul\\"):
            return
        path = path.resolve()
        denied = any(within(path, item) for item in self.denied)
        allowed = within(path, self.root) or any(within(path, item) for item in self.runtime)
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else 0
        writing = (isinstance(mode, str) and any(flag in mode for flag in "wax+")) or (
            isinstance(flags, int) and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)))
        if denied or not allowed or (writing and not within(path, self.output)):
            self.violations.append("open:write" if writing else "open:read")
            raise PermissionError("Offline guard denied file outside approved source/runtime/output")

    def install(self, *, allow_lock_child: bool = False, protect_ai_config: bool = True) -> None:
        profile = self.output / "profile"
        for name, directory in (("HOME", "home"), ("USERPROFILE", "home"),
                                ("APPDATA", "appdata"), ("LOCALAPPDATA", "localappdata"),
                                ("TEMP", "temp"), ("TMP", "temp")):
            target = profile / directory
            target.mkdir(parents=True, exist_ok=True)
            os.environ[name] = str(target)
        for name in list(os.environ):
            if re.search(r"API.?KEY|TOKEN|SECRET|PASSWORD|OPENAI|ANTHROPIC|LV_TRANS_|LV_AGENT_|AI_PROVIDER|AI_CONFIG", name, re.I):
                os.environ.pop(name, None)
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(self.root))
        sys.addaudithook(self.audit)

        def forbidden(*args: Any, **kwargs: Any) -> None:
            self.violations.append("COM")
            raise PermissionError("Offline guard denied real COM activation or attachment")

        sys.modules["pythoncom"] = SimpleNamespace(
            COINIT_APARTMENTTHREADED=2, IID_IDispatch="offline",
            CoInitialize=forbidden, CoInitializeEx=forbidden, CoUninitialize=forbidden,
            CLSIDFromProgID=forbidden, GetActiveObject=forbidden, CoCreateInstance=forbidden,
            PumpWaitingMessages=lambda: None,
        )
        if protect_ai_config:
            from lv_trans.ai.client import AiConfig
            AiConfig.load = classmethod(lambda cls, *args, **kwargs: forbidden())
        if allow_lock_child:
            original_popen = subprocess.Popen
            policy = self

            class GuardedPopen(original_popen):
                def __init__(child_self, command: Any, *args: Any, **kwargs: Any):
                    fixture = None if args else policy._fixture_child(command, kwargs)
                    if fixture is None:
                        policy.violations.append("subprocess.Popen")
                        policy._record_process_denial(kwargs.get("executable"), command)
                        raise PermissionError("Only exact guarded fixture children are allowed")
                    source, fixture_path, kind = fixture
                    bootstrap = ("import sys\n" + "sys.path.insert(0, " + repr(str(policy.root)) + ")\n" +
                                 "from pathlib import Path\n" +
                                 "from scripts.run_architecture_benchmark import OfflinePolicy\n" +
                                 "policy = OfflinePolicy(Path(" + repr(str(policy.root)) + "), Path(" +
                                 repr(str(policy.output)) + "))\npolicy.install(protect_ai_config=" +
                                 repr(kind != "resource") + ")\n")
                    if kind == "resource":
                        bootstrap += ("sys.path.remove(" + repr(str(policy.root)) + ")\n" +
                                      "assert not any(n == 'lv_trans' or n.startswith('lv_trans.') for n in sys.modules)\n" +
                                      "from scripts.run_architecture_benchmark import verify_child_policy\n" +
                                      "verify_child_policy(policy, Path(sys.argv[1]).parent)\n")
                    rewritten = [command[0], "-I", "-B", "-c", bootstrap + source, fixture_path]
                    policy._launch.lock_child = True
                    try:
                        original_popen.__init__(child_self, rewritten, *args, **kwargs)
                    finally:
                        policy._launch.lock_child = False
                    if kind == "resource":
                        policy.guarded_resource_children += 1
                    else:
                        policy.guarded_children += 1
            subprocess.Popen = GuardedPopen


def verify_child_policy(policy: OfflinePolicy, directory: Path) -> None:
    """Exercise child guard decisions without performing external operations."""
    for event, arguments in (("socket.connect", ()), ("subprocess.Popen", ()),
                             ("open", (str(policy.root / ".aws/credentials"), "r", 0))):
        try:
            policy.audit(event, arguments)
        except PermissionError:
            pass
        else:
            raise AssertionError("Child guard accepted " + event)
    try:
        sys.modules["pythoncom"].CoCreateInstance()
    except PermissionError:
        pass
    else:
        raise AssertionError("Child COM guard was not installed")
    write_json(directory / "resource-child-guard.json", {
        "expected_denials": policy.violations,
        "project_package_preloaded": any(n == "lv_trans" or n.startswith("lv_trans.") for n in sys.modules),
        "scope": "audit-decision probes, no external operations executed",
    })


def graph_material(spec: Dict[str, Any]) -> Dict[str, Any]:
    count = spec["nodes"]
    edges = {"n{:05d}.vi".format(i): [] for i in range(count)}
    keys = list(edges)
    kind = spec["shape"]
    if kind in ("chain", "dag"):
        # Logical i depends i-1; reverse path labels ensure sorted Tarjan roots
        # actually traverse the deep chain rather than visiting leaves first.
        for logical in range(1, count):
            key = keys[count - 1 - logical]
            deps = [keys[count - logical]]
            if kind == "dag" and logical >= 2:
                deps.append(keys[count - 1 - logical // 2])
            edges[key] = sorted(set(deps))
    elif kind == "diamond":
        for key in keys[:100]:
            edges[key] = keys[100:]
    elif kind == "cycle":
        for i, key in enumerate(keys):
            edges[key] = [keys[(i + 1) % count]]
    elif kind == "missing":
        edges[keys[0]] = ["absent.vi"]
    else:
        raise ValueError("Unknown graph shape")
    return {"edges": edges, "shape": kind, "nodes": count}


def history_material(count: int) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for i in range(count):
        cycle, slot = divmod(i, 5)
        call_id = "tool-{:05d}".format(cycle)
        if slot == 0:
            row = {"role": "user", "content": "fixture question {}".format(cycle)}
        elif slot == 1:
            row = {"role": "assistant", "content": "", "tool_calls": [{
                "id": call_id, "type": "function", "function": {"name": "read_fixture", "arguments": "{}"}}]}
        elif slot == 2:
            row = {"role": "tool", "tool_call_id": call_id, "content": "fixture result"}
        elif slot == 3:
            row = {"role": "assistant", "content": "fixture answer"}
        else:
            row = {"role": "system", "kind": "tool_memory", "memory_key": "summary-{}".format(cycle // 20),
                   "content": "fixture covered {}".format(cycle)}
        rows.append(row)
    return rows


def sample_material(spec: Dict[str, Any]) -> Any:
    if spec["kind"] == "graph":
        return graph_material(spec)
    if spec["kind"] == "history":
        return history_material(spec["messages"])
    if spec["kind"] == "codegen":
        return {"vi": "Fixture", "target": spec["target"], "constant": "6.28319",
                "operations": ["assign constant", "multiply by 2", "return"]}
    if spec["kind"] == "config":
        return {"use_ai": False, "recursive": False, "target": "python"}
    if spec["kind"] == "assets":
        return {"scope": "lv_trans/workbench/webassets", "metric": "all packaged files, not first screen"}
    raise ValueError("Unknown sample kind")


def load_manifest(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("protocol") != PROTOCOL or data.get("schema_version") != 1:
        raise ValueError("Unsupported benchmark manifest")
    ids = [item["id"] for item in data["samples"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate benchmark sample")
    for item in data["samples"]:
        if digest_bytes(canonical_bytes(sample_material(item))) != item["input_sha256"]:
            raise ValueError("Sample input identity mismatch: " + item["id"])
    for item in data.get("fixtures", []):
        if digest_bytes((path.parent / item["path"]).read_bytes()) != item["sha256"]:
            raise ValueError("Replay fixture identity mismatch")
    return data


def summarize(values: List[float]) -> Dict[str, Any]:
    if not values or any(not math.isfinite(value) or value < 0 for value in values):
        raise ValueError("Samples must be finite and non-negative")
    ordered = sorted(values)
    mean = statistics.mean(values)
    return {"n": len(values), "p50": statistics.median(values),
            "p95": ordered[math.ceil(0.95 * len(values)) - 1], "min": min(values), "max": max(values),
            "mean": mean, "cv": statistics.pstdev(values) / mean if mean > 0 else None}


def _comparison_verdict(status: str, regression_passed: bool, optimization_observed: bool) -> Dict[str, Any]:
    comparable = status == "observed"
    return {"status": status,
            "regression_budget_passed": comparable and regression_passed,
            "optimization_threshold_observed": comparable and regression_passed and optimization_observed}


def reduce_metric_comparisons(comparisons: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Conservatively aggregate metric verdicts; noise never grants acceptance."""
    statuses = [item.get("status") for item in comparisons]
    status = "not_comparable" if not statuses or any(
        value not in ("observed", "needs_retest") for value in statuses
    ) else "needs_retest" if "needs_retest" in statuses else "observed"
    return _comparison_verdict(
        status, all(item.get("regression_budget_passed") is True for item in comparisons),
        all(item.get("optimization_threshold_observed") is True for item in comparisons))


def compare_metric(before: List[float], after: List[float], *, valid: bool = True) -> Dict[str, Any]:
    old, new = summarize(before), summarize(after)
    if not valid or old["p50"] <= 0 or old["p95"] <= 0:
        result = _comparison_verdict("not_comparable", False, False)
        result.update(reason="failed semantics or zero baseline", ratio=None)
        return result
    noisy = old["cv"] is None or new["cv"] is None or old["cv"] > 0.05 or new["cv"] > 0.05
    ratios = {metric: new[metric] / old[metric] for metric in ("p50", "p95")}
    result = _comparison_verdict("needs_retest" if noisy else "observed",
                                 all(value <= 1.05 for value in ratios.values()), ratios["p50"] <= 0.9)
    result.update(ratios=ratios,
                  significance="not established by CV; paired/tail/near-threshold retest required")
    return result


def private_bytes() -> Optional[int]:
    if os.name != "nt":
        return None

    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
             "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
             "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]
    counter = Counters()
    counter.cb = ctypes.sizeof(counter)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counter), counter.cb):
        raise OSError("GetProcessMemoryInfo failed")
    return int(counter.PrivateUsage)


def build_operation(spec: Dict[str, Any], output: Path):
    """Fixture setup is outside clocks; callback invokes an actual product path."""
    kind = spec["kind"]
    if kind == "graph":
        from lv_trans.graph.dependency import DependencyGraph, find_scc_groups, topological_layers
        from lv_trans.graph.discovery import ViIndex
        material = graph_material(spec)
        index = ViIndex(Path("benchmark"))
        index.by_path = {key: Path(key) for key in material["edges"]}
        graph = DependencyGraph(material["edges"])

        def operation():
            groups = find_scc_groups(graph, index)
            layers = topological_layers(graph, index, groups)
            flat = [str(path) for layer in layers for path in layer]
            if sorted(flat) != sorted(index.by_path):
                raise AssertionError("Graph lost or duplicated nodes")
            expected_groups = 1 if spec["shape"] == "cycle" else spec["nodes"]
            if len(groups) != expected_groups:
                raise AssertionError("Graph SCC oracle mismatch")
            positions = {str(path): layer for layer, paths in enumerate(layers) for path in paths}
            if spec["shape"] != "cycle" and any(
                positions[child] >= positions[parent] for parent, children in graph.edges.items()
                for child in children if child in positions):
                raise AssertionError("Graph dependency order oracle mismatch")
            return {"nodes": len(flat), "sccs": len(groups), "layers": len(layers)}
        return operation, lambda: None
    if kind == "codegen":
        from lv_trans.bridge.agent import TargetLanguage
        from lv_trans.codegen import generate_from_ir
        from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
        module = IrModule("benchmark/Fixture.vi", "Fixture", "function", body=[
            TypedIrNode(IrNodeKind.ASSIGN, {"target": "ter_AB", "value": "6.28319"}, source_line="ter_AB = 6.28319"),
            TypedIrNode(IrNodeKind.ASSIGN, {"target": "result", "value": "ter_AB * 2"}, source_line="result = ter_AB * 2"),
            TypedIrNode(IrNodeKind.RETURN, {"value": "result"}, source_line="return result"),
        ])

        def operation():
            source, header, report, lowering = generate_from_ir(module, [], TargetLanguage(spec["target"]))
            if not source or "6.28319" not in source:
                raise AssertionError("Generated fixture lost constant")
            if spec["target"] == "python":
                compile(source, "benchmark", "exec", dont_inherit=True)
                if not any(isinstance(node, ast.Return) for node in ast.walk(ast.parse(source))):
                    raise AssertionError("Generated fixture has no return")
            return {"source_sha256": digest_bytes(source.encode("utf-8")),
                    "header_sha256": digest_bytes((header or "").encode("utf-8")), "generation_calls": 1,
                    "qualification": "candidate only; no function execution/C compilation/VI oracle"}
        return operation, lambda: None
    if kind == "config":
        from lv_trans.conversion_config import ConversionConfig

        def operation():
            config = ConversionConfig.from_dict(sample_material(spec))
            if config.use_ai or config.recursive or config.target.value != "python":
                raise AssertionError("Valid typed config changed")
            return {"valid_config": True}
        return operation, lambda: None
    if kind == "assets":
        files = sorted((ROOT / "lv_trans/workbench/webassets").rglob("*"))
        files = [path for path in files if path.is_file()]

        def operation():
            manifest = [{"path": path.relative_to(ROOT).as_posix(), "size": path.stat().st_size,
                         "sha256": digest_bytes(path.read_bytes())} for path in files]
            return {"files": len(files), "bytes": sum(item["size"] for item in manifest),
                    "manifest_sha256": digest_bytes(canonical_bytes(manifest))}
        return operation, lambda: None
    if kind == "history":
        return build_history_operation(spec, output)
    raise ValueError("Unknown operation")


def build_history_operation(spec: Dict[str, Any], output: Path):
    from lv_trans.workbench.conversations import ConversationRepository
    from lv_trans.workbench.run_application import RunApplicationService
    from lv_trans.workbench.store import WorkbenchStore
    store = WorkbenchStore(output / "fixture.db")
    repository = ConversationRepository(store)
    conversation = repository.create("benchmark synthetic history")
    material = history_material(spec["messages"])
    rows = [("fixture-{:05d}".format(i), conversation.id, None, i + 1, item["role"],
             "tool_memory" if item.get("kind") == "tool_memory" else "message", 1,
             canonical_bytes(item).decode("utf-8")) for i, item in enumerate(material)]
    store.transaction(lambda connection: connection.executemany(
        "INSERT INTO messages (id,conversation_id,request_id,ordinal,role,kind,payload_version,payload_json) "
        "VALUES (?,?,?,?,?,?,?,?)", rows))
    counters = threading.local()
    original_list = repository.list_messages

    def list_messages(*args: Any, **kwargs: Any):
        page = original_list(*args, **kwargs)
        counters.rows = getattr(counters, "rows", 0) + len(page)
        counters.pages = getattr(counters, "pages", 0) + 1
        return page
    repository.list_messages = list_messages
    original_boundary = getattr(repository, "capture_history_ordinal", None)
    if original_boundary is not None:
        def capture_history_ordinal(*args: Any, **kwargs: Any):
            upper = original_boundary(*args, **kwargs)
            counters.boundary_reads = getattr(counters, "boundary_reads", 0) + 1
            return upper
        repository.capture_history_ordinal = capture_history_ordinal
    original_snapshot = getattr(repository, "read_history_snapshot", None)
    if original_snapshot is not None:
        def read_history_snapshot(*args: Any, **kwargs: Any):
            records = original_snapshot(*args, **kwargs)
            counters.rows = getattr(counters, "rows", 0) + len(records)
            counters.snapshot_reads = getattr(counters, "snapshot_reads", 0) + 1
            return records
        repository.read_history_snapshot = read_history_snapshot
    # This fixture also contains synthetic provider-shaped rows. The persisted
    # projection is intentionally checked against its legacy content-only form;
    # it is not evidence that durable history replays provider tool-call pairs.
    last_memory = {item["memory_key"]: index for index, item in enumerate(material)
                   if item.get("kind") == "tool_memory"}
    expected = []
    for index, item in enumerate(material):
        if item.get("kind") == "tool_memory":
            if last_memory[item["memory_key"]] == index:
                expected.append(dict(item))
        elif item["role"] != "assistant" or item.get("content"):
            expected.append({"role": item["role"], "content": item["content"]})
    expected.append({"role": "user", "content": "fixture current user"})
    service = SimpleNamespace(conversations=repository,
        _require_visible_conversation=lambda cid: repository.get(cid),
        runs=SimpleNamespace(get_run_by_idempotency_key=lambda cid, key: None),
        settings=SimpleNamespace(capture_run=lambda cid, skills: SimpleNamespace(summary=lambda: {})),
        engine=SimpleNamespace(submit=lambda **kwargs: kwargs))
    application = RunApplicationService(service)
    original_lock = application._accept_lock

    class TimedLock:
        def __enter__(self):
            start = time.perf_counter_ns()
            original_lock.acquire()
            counters.lock_wait_ms = (time.perf_counter_ns() - start) / 1e6
            counters.lock_start = time.perf_counter_ns()

        def __exit__(self, *args: Any):
            counters.lock_hold_ms = (time.perf_counter_ns() - counters.lock_start) / 1e6
            original_lock.release()
    application._accept_lock = TimedLock()

    def operation():
        counters.rows, counters.pages, counters.snapshot_reads = 0, 0, 0
        counters.boundary_reads = 0
        result = application.submit(conversation.id, "fixture current user", idempotency_key="fixture-only")
        messages = result["messages"]
        if hasattr(messages, "bind_execution_context"):
            from lv_trans.application.context import ExecutionContext
            messages.bind_execution_context(ExecutionContext())
        messages = list(messages)
        if messages != expected or counters.rows != spec["messages"]:
            raise AssertionError("History projection oracle mismatch")
        return {"rows": counters.rows, "pages": counters.pages, "model_messages": len(messages),
                "snapshot_reads": counters.snapshot_reads,
                "boundary_reads": counters.boundary_reads,
                "history_reads": counters.pages + counters.snapshot_reads + counters.boundary_reads,
                "lock_wait_ms": counters.lock_wait_ms, "lock_hold_ms": counters.lock_hold_ms,
                "scope": "real submit/repository/projection; fake settings and engine; not durable HTTP acceptance"}
    return operation, store.close


def measure(spec: Dict[str, Any], args: argparse.Namespace, output: Path) -> Dict[str, Any]:
    def prepare(directory: Path):
        operations, cleanup = [], []
        count = 1 if spec["kind"] == "history" else args.concurrency
        for worker in range(count):
            worker_path = directory / "worker-{}".format(worker)
            worker_path.mkdir(parents=True)
            operation, close = build_operation(spec, worker_path)
            operations.append(operation)
            cleanup.append(close)
        if spec["kind"] == "history":
            operations *= args.concurrency
        return operations, cleanup

    operations, cleanup = prepare(output)
    rounds = []
    batch = spec.get("batch", 1)
    try:
        for ordinal in range(args.warmup + args.samples):
            if args.cache == "cold" and ordinal > 0:
                for close in cleanup:
                    close()
                operations, cleanup = prepare(output / "round-{}".format(ordinal))
            barrier = threading.Barrier(args.concurrency)
            def task(operation):
                values = []
                barrier.wait(timeout=30)
                start = time.perf_counter_ns()
                error = None
                try:
                    for _ in range(batch):
                        values.append(operation())
                except Exception as exc:
                    error = type(exc).__name__
                return {"elapsed_ms": (time.perf_counter_ns() - start) / 1e6,
                        "operations": len(values), "result": values[-1] if values else None, "error": error,
                        "generation_calls": sum(item.get("generation_calls", 0) for item in values)}
            memory = [private_bytes()]
            stop = threading.Event()

            def sample_memory():
                while not stop.wait(0.002):
                    memory.append(private_bytes())
            sampler = threading.Thread(target=sample_memory, daemon=True)
            sampler.start()
            start = time.perf_counter_ns()
            try:
                with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                    results = list(pool.map(task, operations))
            finally:
                stop.set()
                sampler.join()
            elapsed = (time.perf_counter_ns() - start) / 1e6
            memory.append(private_bytes())
            rounds.append({"ordinal": ordinal, "warmup": ordinal < args.warmup,
                           "elapsed_ms": elapsed, "workers": results,
                           "peak_process_private_bytes": max(value for value in memory if value is not None)
                           if any(value is not None for value in memory) else None})
    finally:
        for close in cleanup:
            close()
    samples = [item for item in rounds if not item["warmup"]]
    failed = any(worker["error"] for item in rounds for worker in item["workers"])
    errors = sorted({worker["error"] for item in rounds for worker in item["workers"] if worker["error"]})
    status = "known_defect" if failed and errors == spec.get("known_errors", []) else "failed" if failed else "measured"
    if spec.get("known_errors") and not failed and args.phase == "before":
        status = "unexpected_baseline_change"
    memory_samples = [item["peak_process_private_bytes"] for item in samples
                      if item["peak_process_private_bytes"] is not None]
    return {"id": spec["id"], "input_sha256": spec["input_sha256"], "status": status, "errors": errors,
            "batch": batch, "rounds": rounds, "elapsed_ms": summarize([item["elapsed_ms"] for item in samples]),
            "memory": summarize(memory_samples) if memory_samples else None,
            "performance_ratio_eligible": not failed and status == "measured",
            "resource_scope": "shared application accept lock and SQLite writer" if spec["kind"] == "history"
                              else "independent fixture per worker; common process/GIL",
            "cache_scope": "cold recreates input/fixture DB per round; warm reuses read-only input/DB; process/OS caches not flushed; no new StageExecutor cache",
            "memory_scope": "whole process private committed bytes, sampled every 2ms; includes fixtures/imports; not working set",
            "noise_status": "needs_retest" if summarize([item["elapsed_ms"] for item in samples])["cv"] > 0.05 else "observed"}


def environment() -> Dict[str, Any]:
    versions = {}
    for name in ("pytest", "pywin32", "fastapi", "uvicorn", "httpx", "pydantic", "openpyxl"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    ram = None
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in ("total_phys", "available_phys", "total_page",
                 "available_page", "total_virtual", "available_virtual", "available_extended")]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(status)):
            ram = int(status.total_phys)
    return {"python": ".".join(str(value) for value in sys.version_info[:3]), "bits": ctypes.sizeof(ctypes.c_void_p) * 8,
            "os": sys.platform, "os_version": str(sys.getwindowsversion()) if os.name == "nt" else "unmeasured",
            "machine": os.environ.get("PROCESSOR_ARCHITECTURE", "unknown"),
            "cpu": os.environ.get("PROCESSOR_IDENTIFIER", "unknown"),
            "dependencies": versions,
            "physical_memory_bytes": ram, "python_isolated": bool(sys.flags.isolated),
            "logical_cpus": os.cpu_count(), "protocol": PROTOCOL,
            "harness_sha256": digest_bytes(Path(__file__).read_bytes()), "recursion_limit": sys.getrecursionlimit(),
            "clock": "perf_counter_ns", "memory": "process_private_committed_bytes"}


def source_paths() -> List[Path]:
    paths = set()
    for directory, suffixes in (("lv_trans", (".py", ".txt", ".json", ".js", ".css", ".html", ".svg", ".png")),
                                ("scripts", (".py",)), ("tests", (".py", ".json", ".txt")),
                                ("web/src", (".ts", ".tsx", ".css", ".svg")),
                                ("web/tests", (".ts", ".tsx", ".json"))):
        for path in (ROOT / directory).rglob("*"):
            if path.is_file() and path.suffix in suffixes and not any(
                part in ("__pycache__", ".pytest_cache", "node_modules") for part in path.parts) and not path.name.startswith("_tmp_"):
                paths.add(path)
    for relative in ("pyproject.toml", "README.md", "AGENTS.md", "web/package.json", "web/package-lock.json",
                     "web/tsconfig.json", "web/vite.config.ts", "web/vitest.config.ts", "web/eslint.config.mjs",
                     "web/index.html", "web/openapi.workbench.json", "web/.gitattributes", "web/.gitignore"):
        path = ROOT / relative
        if path.is_file():
            paths.add(path)
    return sorted(paths)


def create_snapshot(output: Path) -> Dict[str, Any]:
    records = []
    target = output / "source-baseline.zip"
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in source_paths():
            data = path.read_bytes()
            relative = path.relative_to(ROOT).as_posix()
            member = zipfile.ZipInfo(relative, date_time=(2000, 1, 1, 0, 0, 0))
            member.compress_type = zipfile.ZIP_DEFLATED
            member.external_attr = 0o100644 << 16
            archive.writestr(member, data)
            records.append({"path": relative, "bytes": len(data), "sha256": digest_bytes(data)})
    record = {"schema_version": 1, "created_utc": datetime.now(timezone.utc).isoformat(),
              "archive_sha256": digest_bytes(target.read_bytes()), "files": records,
              "source_identity_sha256": digest_bytes(canonical_bytes(records)),
              "excluded": ["mock", "config", "sdk data", "VI binaries", "personal permissions", "dependencies", "Git database"],
              "scope": "rebuildable source plus W0 driver/tests; product modules unchanged; not business DB backup"}
    write_json(output / "source-baseline-manifest.json", record)
    return record


def source_identity() -> Dict[str, Any]:
    records = [{"path": path.relative_to(ROOT).as_posix(), "sha256": digest_bytes(path.read_bytes())}
               for path in source_paths()]
    return {"sha256": digest_bytes(canonical_bytes(records)), "files": records,
            "scope": "explicit safe source/resource allowlist; secret/config/mock/dependencies excluded"}


def verify_snapshot(archive_path: Path, manifest_path: Path, output: Path) -> Dict[str, Any]:
    record = json.loads(manifest_path.read_text(encoding="utf-8"))
    if digest_bytes(archive_path.read_bytes()) != record["archive_sha256"]:
        raise ValueError("Source archive hash mismatch")
    wanted = {entry["path"]: entry for entry in record["files"]}
    restored = output / "restored-source"
    restored.mkdir()
    with zipfile.ZipFile(archive_path) as archive:
        if len(archive.namelist()) != len(wanted) or set(archive.namelist()) != set(wanted):
            raise ValueError("Source archive member mismatch")
        for member in archive.infolist():
            relative = Path(member.filename)
            if relative.is_absolute() or ".." in relative.parts or ":" in member.filename or "\\" in member.filename:
                raise ValueError("Unsafe archive path")
            data = archive.read(member)
            expected = wanted[member.filename]
            if len(data) != expected["bytes"] or digest_bytes(data) != expected["sha256"]:
                raise ValueError("Source member hash mismatch")
            path = restored / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if digest_bytes(path.read_bytes()) != expected["sha256"]:
                raise ValueError("Restored source hash mismatch")
    return {"status": "verified", "files": len(wanted), "archive_sha256": record["archive_sha256"],
            "source_identity_sha256": record["source_identity_sha256"],
            "restored_source": str(restored), "execution": "not performed by byte restore; run guarded driver separately"}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("benchmark", "test", "snapshot", "verify"), default="benchmark")
    parser.add_argument("--protocol", default=PROTOCOL, choices=(PROTOCOL,))
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--phase", choices=("before", "after"), default="before")
    parser.add_argument("--cache", choices=("cold", "warm"), default="cold")
    parser.add_argument("--concurrency", type=int, choices=(1, 3), default=1)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--cases", default="")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--snapshot-manifest", type=Path)
    parser.add_argument("--test-io", action="store_true",
                        help="test mode only: process-owned loopback listeners and exact resource fixture child")
    parser.add_argument("tests", nargs="*")
    args = parser.parse_args(argv)
    if args.test_io and args.mode != "test":
        parser.error("--test-io requires --mode test")
    output = (args.out if args.out.is_absolute() else ROOT / args.out).resolve()
    if not within(output, (ROOT / "output").resolve()) or output == (ROOT / "output").resolve():
        parser.error("--out must be a new directory below the application output/")
    if args.samples < 1 or args.warmup < 0:
        parser.error("invalid repeat counts")
    output.mkdir(parents=True, exist_ok=False)
    os.chdir(ROOT)
    policy = OfflinePolicy(ROOT, output, allow_test_io=args.test_io)
    policy.install(allow_lock_child=args.mode == "test")
    started = datetime.now(timezone.utc).isoformat()
    record: Dict[str, Any] = {"started_utc": started, "mode": args.mode, "environment": environment()}
    if args.mode == "benchmark":
        record["source_identity"] = source_identity()
    exit_code = 0
    try:
        with (output / "stdout.log").open("w", encoding="utf-8") as stdout, (
            output / "stderr.log").open("w", encoding="utf-8") as stderr, redirect_stdout(stdout), redirect_stderr(stderr):
            if args.mode == "test":
                import pytest
                selected = args.tests or DEFAULT_TESTS
                if any(not item.startswith("tests/test_") or not item.endswith(".py") or
                       ".." in Path(item).parts for item in selected):
                    raise ValueError("Only explicit formal test modules permitted")
                arguments = ["-q", "-rs", "-p", "no:cacheprovider", "--capture=sys",
                             "-c", str(ROOT / "pyproject.toml"), "--rootdir=" + str(ROOT),
                             "--confcutdir=" + str(ROOT),
                             "--basetemp=" + str(output / "pytest")] + selected
                record["test_arguments"] = arguments
                exit_code = int(pytest.main(arguments))
            elif args.mode == "snapshot":
                record["snapshot"] = create_snapshot(output)
            elif args.mode == "verify":
                if not args.archive or not args.snapshot_manifest:
                    raise ValueError("verify needs archive and snapshot manifest")
                record["restore"] = verify_snapshot(args.archive, args.snapshot_manifest, output)
            else:
                manifest = load_manifest(args.manifest)
                record.update(phase=args.phase, cache=args.cache, concurrency=args.concurrency,
                              samples=args.samples, warmup=args.warmup,
                              manifest_sha256=digest_bytes(args.manifest.read_bytes()))
                selected_ids = set(filter(None, args.cases.split(",")))
                specs = [item for item in manifest["samples"] if not selected_ids or item["id"] in selected_ids]
                if selected_ids - {item["id"] for item in specs}:
                    raise ValueError("Unknown case selection")
                results = []
                for spec in specs:
                    directory = output / spec["id"]
                    directory.mkdir()
                    result = measure(spec, args, directory)
                    write_json(directory / "raw.json", result)
                    results.append({key: value for key, value in result.items() if key != "rounds"})
                record["results"] = results
                record["unmeasured"] = manifest["unmeasured"]
                exit_code = 1 if any(item["status"] in ("failed", "unexpected_baseline_change") for item in results) else 0
    except Exception as exc:
        record["error"] = type(exc).__name__
        with (output / "stderr.log").open("a", encoding="utf-8") as stderr:
            traceback.print_exc(file=stderr)
        exit_code = 1
    if policy.violations:
        exit_code = 1
    record.update(finished_utc=datetime.now(timezone.utc).isoformat(), exit_code=exit_code,
                  guard_violations=policy.violations, guarded_lock_children=policy.guarded_children,
                  guarded_resource_children=policy.guarded_resource_children,
                  guard_denial_sites=policy.denial_sites,
                  test_connections=policy.test_connections, test_io=args.test_io,
                  guard_scope="process audit; exact fixture children guarded; optional process-owned loopback; not OS sandbox")
    write_json(output / "summary.json", record)
    print(json.dumps({"summary": str(output / "summary.json"), "exit_code": exit_code}, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
