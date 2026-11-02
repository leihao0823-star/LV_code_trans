"""Run the one authorized synthetic config-loader test without personal config IO.

The original strict entry stays unchanged. This Windows development profile is
an audit boundary for trusted, pinned test source, not an OS sandbox or AI runner.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import traceback


ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.run_architecture_benchmark import OfflinePolicy, within
from scripts.run_test_layers import LayerReporter


PROTOCOL = "synthetic-config-loader-v2"
STRICT_SHA256 = "d109a6335255b64bbde669b08a2909b80316847812b9d80fde65b8a656c33b22"
NODE = "tests/test_desktop_agent.py::test_nested_anthropic_env_config_selects_messages_protocol"
FUNCTION = NODE.split("::")[1]
FIXTURE_SIZE = 302
FIXTURE_SHA256 = "73385ffa597815e2ffac49217b35e3180b10634698bd158e5ea5fc1313896485"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    Path(path).write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def readonly_open(args):
    mode = args[1] if len(args) > 1 else None
    flags = args[2] if len(args) > 2 else 0
    return not ((isinstance(mode, str) and any(flag in mode for flag in "wax+")) or
                (isinstance(flags, int) and flags &
                 (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))


def complete_phases(selected, outcomes):
    expected = [(NODE, when, "passed") for when in ("setup", "call", "teardown")]
    return selected == [NODE] and [
        (row["nodeid"], row["when"], row["outcome"]) for row in outcomes] == expected


def complete_load(receipts, reads, expected_reads=1):
    return (len(receipts) == 1 and receipts[0]["real_loader_called"] and reads == expected_reads and
            receipts[0]["fixture"].get("closed") is True and
            receipts[0]["fixture"].get("sha256") == FIXTURE_SHA256)


def fixture_read_pattern():
    flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    frames = (Path.open.__code__, Path.read_text.__code__)
    pattern = [("r", flags, frames)]
    if "_opener" in Path.open.__code__.co_names:
        pattern.append((None, flags, (Path._opener.__code__,) + frames))
    return pattern


def approved_read_event(args, caller, expected, loader_codes):
    if len(args) != 3 or args[1:3] != expected[:2]:
        return False
    for code in expected[2] + loader_codes:
        if caller is None or caller.f_code is not code:
            return False
        caller = caller.f_back
    return True


class HeldFixture:
    """Hold a read-only file with write/delete sharing denied during real load."""

    def __init__(self, path, expected_size=FIXTURE_SIZE, expected_sha256=FIXTURE_SHA256):
        self.path = Path(path)
        self.expected_size = expected_size
        self.expected_sha256 = expected_sha256
        self.handle = None
        self.receipt = {"closed": False}

    def __enter__(self):
        if os.name != "nt":
            raise PermissionError("synthetic loader profile requires Windows file sharing")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel = self.kernel
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                      wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.GetFileType.argtypes = [wintypes.HANDLE]
        kernel.GetFileType.restype = wintypes.DWORD
        kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                   wintypes.DWORD, wintypes.DWORD]
        kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        kernel.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        kernel.ReadFile.restype = wintypes.BOOL

        class FileInformation(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
                        ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
                        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

        kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
        kernel.GetFileInformationByHandle.restype = wintypes.BOOL
        # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, OPEN_REPARSE_POINT.
        self.handle = kernel.CreateFileW(str(self.path), 0x80000000, 1, None, 3, 0x00200000, None)
        if self.handle == ctypes.c_void_p(-1).value:
            self.handle = None
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = FileInformation()
            if not kernel.GetFileInformationByHandle(self.handle, ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            size = (info.size_high << 32) | info.size_low
            if kernel.GetFileType(self.handle) != 1 or info.attributes & (0x400 | 0x10) or info.links != 1:
                raise PermissionError("fixture must be a single-link regular non-reparse disk file")
            if size != self.expected_size:
                raise PermissionError("synthetic fixture size mismatch")
            name = ctypes.create_unicode_buffer(32768)
            length = kernel.GetFinalPathNameByHandleW(self.handle, name, len(name), 0)
            if not length or length >= len(name):
                raise PermissionError("fixture handle path unavailable")
            final = name.value
            if final.startswith("\\\\?\\"):
                final = final[4:]
            if os.path.normcase(final) != os.path.normcase(str(self.path)):
                raise PermissionError("fixture handle path mismatch")
            buffer = ctypes.create_string_buffer(self.expected_size + 1)
            count = wintypes.DWORD()
            if not kernel.ReadFile(self.handle, buffer, len(buffer), ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())
            observed = hashlib.sha256(buffer.raw[:count.value]).hexdigest()
            if count.value != self.expected_size or observed != self.expected_sha256:
                raise PermissionError("synthetic fixture digest mismatch")
            self.receipt.update(size=size, sha256=observed, single_link=True,
                                non_reparse=True, final_path_verified=True,
                                write_delete_sharing_denied=True)
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle is not None:
            self.receipt["closed"] = bool(self.kernel.CloseHandle(self.handle))
            self.handle = None
            if not self.receipt["closed"]:
                raise PermissionError("synthetic fixture CloseHandle failed")

    def __exit__(self, kind, value, tb):
        self.close()


class ConfigLoaderPolicy(OfflinePolicy):
    def __init__(self, root, output):
        super().__init__(root, output)
        self.owner_thread = threading.get_ident()
        self.current_node = None
        self.in_call = False
        self.expected_code = None
        self.used = False
        self.fixture_path = None
        self.reading_fixture = False
        self.fixture_reads = 0
        self.fixture_read_events = []
        self.read_pattern = fixture_read_pattern()
        self.real_loader_code = None
        self.loader_receipts = []

    def deny(self, reason):
        self.violations.append("config-loader:" + reason)
        raise PermissionError("synthetic config loader denied " + reason)

    def validate_request(self, path, caller):
        if (self.current_node != NODE or not self.in_call or self.used or
                threading.get_ident() != self.owner_thread):
            self.deny("node-phase-thread-or-reuse")
        code = caller.f_code
        if (code is not self.expected_code or code.co_name != FUNCTION or
                Path(code.co_filename).resolve() != self.root / NODE.split("::")[0]):
            self.deny("direct-caller")
        if type(path) is not type(Path()) or not path.is_absolute():
            self.deny("explicit-absolute-path-required")
        temp = self.output / "profile" / "temp"
        try:
            relative = path.relative_to(temp)
        except ValueError:
            self.deny("unowned-path")
        if len(relative.parts) != 2 or relative.name != "ai_config.json":
            self.deny("fixture-layout")
        for part in (temp, path.parent, path):
            if getattr(part.lstat(), "st_file_attributes", 0) & 0x400:
                self.deny("reparse-path")
        if path.resolve() != path:
            self.deny("noncanonical-path")
        # No inherited environment values are read by the real loader.
        if os.environ:
            self.deny("environment-not-empty")
        return path

    def audit(self, event, args):
        if self.reading_fixture and event in (
                "os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.link", "os.symlink",
                "os.chmod", "os.utime", "os.truncate", "os.chown", "os.setxattr", "os.removexattr"):
            self.deny("loader-filesystem-mutation")
        if self.reading_fixture and event == "open":
            if (not args or isinstance(args[0], int) or not readonly_open(args) or
                    Path(os.path.abspath(os.fsdecode(args[0]))).resolve() != self.fixture_path):
                self.deny("unapproved-loader-open")
            index = len(self.fixture_read_events)
            if (index >= len(self.read_pattern) or not approved_read_event(
                    args, sys._getframe(1), self.read_pattern[index], self.real_loader_codes)):
                self.deny("loader-read-event-pattern")
            self.fixture_read_events.append({"mode": args[1], "flags": args[2],
                "caller_names": [code.co_name for code in self.read_pattern[index][2]]})
            self.fixture_reads += 1
        return super().audit(event, args)

    def install_controls(self):
        # Guard and COM stubs precede the first product import. Only this entry
        # installs the narrow real-load wrapper before importing pytest/tests.
        self.install(allow_lock_child=False, protect_ai_config=False)
        tempfile.tempdir = str(self.output / "profile" / "temp")
        from lv_trans.ai.client import AiConfig
        original = AiConfig.load.__func__
        if (original.__name__ != "load" or
                Path(original.__code__.co_filename).resolve() != self.root / "lv_trans" / "ai" / "client.py"):
            self.deny("real-loader-source")
        from lv_trans.configuration import ConfigurationService
        from lv_trans.ai.client import _ConversionAiSourceAdapter
        # These exact metadata dependencies are loaded before the held fixture
        # read window; the window itself permits only its bound read stack.
        from lv_trans.contracts.targets import TargetLanguage
        from lv_trans.lowering.mode import ConversionMode
        source_reader = _ConversionAiSourceAdapter.read
        resolver = ConfigurationService.load_conversion_ai
        if (Path(source_reader.__code__.co_filename).resolve() != self.root / "lv_trans" / "ai" / "client.py"
                or Path(resolver.__code__.co_filename).resolve() != self.root / "lv_trans" / "configuration.py"):
            self.deny("real-resolver-source")
        policy = self

        def load(cls, path=None, *args, **kwargs):
            if cls is not AiConfig or args or kwargs:
                policy.deny("unexpected-load-signature")
            target = policy.validate_request(path, sys._getframe(1))
            policy.used = True
            held = HeldFixture(target)
            receipt = {"nodeid": policy.current_node, "real_loader_called": False,
                       "environment_empty": True, "fixture": held.receipt}
            policy.loader_receipts.append(receipt)
            with held:
                policy.fixture_path = target
                policy.reading_fixture = True
                try:
                    receipt["real_loader_called"] = True
                    return original(cls, target)
                finally:
                    policy.reading_fixture = False
                    policy.fixture_path = None

        self.real_loader_codes = (
            source_reader.__code__, resolver.__code__, original.__code__, load.__code__,
        )
        AiConfig.load = classmethod(load)


def verify_manifest(manifest):
    if manifest.get("schema") != 1 or manifest.get("protocol") != PROTOCOL or manifest.get("node") != NODE:
        raise PermissionError("exact synthetic loader manifest required")
    if Path(manifest["root"]).resolve() != ROOT:
        raise PermissionError("source root mismatch")
    interpreter = manifest["interpreter"]
    if (Path(interpreter["path"]).resolve() != Path(sys.executable).resolve() or
            digest(sys.executable) != interpreter["sha256"] or
            struct.calcsize("P") * 8 != interpreter["bits"]):
        raise PermissionError("interpreter identity mismatch")
    required = {"pyproject.toml", "tests/conftest.py", NODE.split("::")[0],
                "scripts/run_architecture_benchmark.py", "scripts/run_test_layers.py",
                "scripts/run_config_loader_tests.py"}
    required.update(p.relative_to(ROOT).as_posix() for p in (ROOT / "lv_trans").rglob("*.py"))
    pins = manifest.get("source_pins", {})
    if not required.issubset(pins):
        raise PermissionError("required source pins missing")
    for name, expected in pins.items():
        path = ROOT / name
        if (Path(name).is_absolute() or not within(path.resolve(), ROOT) or
                any(part.lower() in ("config", "mock", ".git", ".aws", ".claude", ".codex", ".agents")
                    for part in Path(name).parts) or digest(path) != expected):
            raise PermissionError("source pin mismatch")
    if digest(ROOT / "scripts/run_architecture_benchmark.py") != STRICT_SHA256:
        raise PermissionError("v2 bound strict policy changed")
    stdlib = manifest["pathlib_pin"]
    if (Path(stdlib["path"]).resolve() != Path(Path.open.__code__.co_filename).resolve() or
            digest(stdlib["path"]) != stdlib["sha256"]):
        raise PermissionError("pathlib source identity mismatch")


def run(manifest, output):
    verify_manifest(manifest)
    output = Path(output).resolve()
    if output == ROOT / "output" or not within(output, ROOT / "output"):
        raise PermissionError("new isolated output below application output required")
    output.mkdir(parents=True, exist_ok=False)
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_CURRENT_TEST", "PYTEST_DEBUG"):
        os.environ.pop(name, None)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    policy = ConfigLoaderPolicy(ROOT, output)
    policy.install_controls()
    reporter = LayerReporter()
    import pytest

    class Events:
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_runtest_call(self, item):
            policy.current_node = item.nodeid
            policy.expected_code = getattr(item.obj, "__code__", None)
            policy.in_call = True
            try:
                yield
            finally:
                policy.in_call = False
                policy.current_node = None
                policy.expected_code = None

    started = datetime.now(timezone.utc).isoformat()
    code = 1
    error = None
    with (output / "stdout.log").open("w", encoding="utf-8") as stdout, (
            output / "stderr.log").open("w", encoding="utf-8") as stderr, (
            redirect_stdout(stdout)), redirect_stderr(stderr):
        faulthandler.dump_traceback_later(30, file=stderr, exit=True)
        try:
            code = int(pytest.main(["-q", "-rs", "-p", "no:cacheprovider", "--capture=sys",
                                   "-c", str(ROOT / "pyproject.toml"), "--rootdir=" + str(ROOT),
                                   "--confcutdir=" + str(ROOT), "--basetemp=" + str(output / "pytest"),
                                   NODE], plugins=[reporter, Events()]))
        except BaseException:
            error = traceback.format_exc()
            traceback.print_exc(file=stderr)
        finally:
            faulthandler.cancel_dump_traceback_later()
    loaded = [{"module": name, "path": str(Path(module.__file__).resolve()),
               "sha256": digest(module.__file__)} for name, module in list(sys.modules.items())
              if (name == "lv_trans" or name.startswith("lv_trans.")) and getattr(module, "__file__", None)]
    bound = bool(loaded) and all(within(Path(row["path"]), ROOT / "lv_trans") and
        manifest["source_pins"].get(Path(row["path"]).relative_to(ROOT).as_posix()) == row["sha256"]
        for row in loaded)
    complete = complete_phases(reporter.selected, reporter.outcomes)
    loads = policy.loader_receipts
    valid_load = complete_load(loads, policy.fixture_reads, len(policy.read_pattern))
    valid = code == 0 and error is None and complete and bound and valid_load and not policy.violations
    record = dict(reporter.record(), protocol=PROTOCOL, started_utc=started,
                  finished_utc=datetime.now(timezone.utc).isoformat(), pytest_exit=code,
                  effective_exit=0 if valid else 1, primary_error=error,
                  python=list(sys.version_info[:3]), bits=struct.calcsize("P") * 8,
                  guard_violations=policy.violations, loader_receipts=loads,
                  real_loader_file_reads=policy.fixture_reads, loaded_project_modules=loaded,
                  loader_open_audit_events=policy.fixture_read_events,
                  logical_parser_reads=1 if valid_load else None,
                  pathlib_source_pin=manifest["pathlib_pin"],
                  all_project_imports_source_bound=bound, original_strict_sha256=STRICT_SHA256,
                  exact_loader_chain=[code.co_name for code in policy.real_loader_codes],
                  predecessor_protocol="synthetic-config-loader-v1",
                  predecessor_strict_sha256="f1e68b6c12dfbddbb975314843a774053c555d7aaf682ef71a160007caed4313",
                  original_strict_pass_claim=False, real_AI_COM_LV_VM_calls=False,
                  qualified_runner="not_verified", full_suite_passed=False)
    write_json(output / "summary.json", record)
    print(json.dumps({"summary": str(output / "summary.json"), "exit": record["effective_exit"]}))
    return record["effective_exit"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not sys.flags.isolated or not sys.flags.dont_write_bytecode or sys.flags.optimize:
        parser.error("run with -I -B and assertions enabled")
    raw = args.manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.manifest_sha256:
        parser.error("frozen manifest digest mismatch")
    return run(json.loads(raw), args.output)


if __name__ == "__main__":
    raise SystemExit(main())
