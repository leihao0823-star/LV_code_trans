"""Prepare/build the local desktop onedir exe using the existing PyInstaller approach.

Explicit invocation only: no dependency installation, COM calls or frontend build.
The default release target is the user's 64-bit local desktop deployment.
Each --out must be a new directory below output; existing distributions stay intact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "LVAgent"
DATA_DIRECTORIES = (
    "lv_trans/workbench/webassets",
    "lv_trans/agent/resources",
    "lv_trans/extraction/schemas",
    "lv_trans/saved_graph",
)
HIDDEN_IMPORTS = (
    "pythoncom", "pywintypes", "win32com.client.dynamic", "win32timezone",
    "win32gui", "win32con", "win32com.shell.shell", "win32com.shell.shellcon",
    "uvicorn.logging", "uvicorn.loops.asyncio", "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.off",
)
REQUIRED_BUNDLE_FILES = (
    "lv_trans_worker_sources.zip",
    "lv_trans/workbench/webassets/index.html",
    "lv_trans/agent/resources/vi-inspection.txt",
    "lv_trans/extraction/schemas/vi_graph_v0_1.schema.json",
)


def build_arguments(root: Path, output: Path, *, electron_backend: bool = False) -> list:
    """Pure build configuration; no imports of bundlers or application runtime."""
    entry = "scripts/run_electron_backend.py" if electron_backend else "scripts/run_desktop_agent.py"
    arguments = [str(root / entry), "--name", APP_NAME,
                 "--onedir", "--console", "--noupx", "--paths", str(root),
                 "--exclude-module", "lv_trans._vendor",
                 "--workpath", str(output / "work"), "--specpath", str(output / "spec"),
                 "--distpath", str(output / "dist")]
    for relative in DATA_DIRECTORIES:
        arguments.extend(("--add-data", str(root / relative) + os.pathsep + relative))
    for module in HIDDEN_IMPORTS:
        arguments.extend(("--hidden-import", module))
    for header in sorted((root / "lv_trans/codegen").glob("saved_graph_*.h")):
        arguments.extend(("--add-data", str(header) + os.pathsep + "lv_trans/codegen"))
    arguments.extend(("--add-data", str(output / "lv_trans_worker_sources.zip") + os.pathsep + "."))
    return arguments


def prepare_worker_sources(root: Path, output: Path) -> Path:
    """Ship source imports for the isolated interpreter, never host bytecode/config."""
    destination = output / "lv_trans_worker_sources.zip"
    vendor = root / "lv_trans" / "_vendor"
    sources = set((root / "lv_trans").rglob("*.py"))
    sources.update((vendor / "lvkit" / "data").rglob("*.json"))
    notices = (vendor / "lvkit" / "LICENSE", vendor / "lvkit" / "NOTICE", vendor / "pylabview" / "LICENSE")
    sources.update(p for p in notices if p.is_file())
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for source in sorted(sources):
            if source.is_symlink() or getattr(source.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError("worker source cannot be a reparse point")
            archive.write(source, source.relative_to(root).as_posix())
    return destination


def prepare_output(root: Path, output: Path) -> Path:
    """Refuse existing/reparse destinations; never clean an earlier build."""
    base = root / "output"
    if not output.is_absolute() or output != output.resolve():
        raise ValueError("--out must be an absolute canonical path")
    relative = output.relative_to(base)
    if not relative.parts:
        raise ValueError("--out must name a new output subdirectory")
    current = base
    for part in ("",) + relative.parts:
        current = current / part if part else current
        if current.exists():
            stat = current.lstat()
            if current.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
                raise ValueError("reparse build paths are not supported")
    output.mkdir(parents=True, exist_ok=False)
    return output


def verify_bundle(output: Path) -> dict:
    """Check the built layout before recording a local bundle as complete."""
    distribution = output / "dist" / APP_NAME
    executable = distribution / (APP_NAME + ".exe")
    if not executable.is_file() or executable.stat().st_size == 0:
        raise ValueError("built desktop executable missing or empty")
    data_root = distribution / "_internal"
    if not data_root.is_dir():
        data_root = distribution
    missing = [relative for relative in REQUIRED_BUNDLE_FILES
               if not (data_root / relative).is_file()]
    if missing:
        raise ValueError("built desktop resources missing: " + ", ".join(missing))
    for item in distribution.rglob("*"):
        name = item.name.casefold()
        if item.is_file() and (item.suffix.casefold() in (".db", ".sqlite", ".sqlite3") or
                name in ("settings.json", "secrets.json") or
                name.startswith(("conversations.", "workbench-chat-"))):
            raise ValueError("user data must not be embedded in desktop bundle")
    digest = hashlib.sha256()
    with executable.open("rb") as stream:
        for block in iter(lambda: stream.read(1048576), b""):
            digest.update(block)
    return dict(status="bundle_files_verified", built=True, installed_verified=False,
                executable=executable.relative_to(output).as_posix(),
                executable_sha256=digest.hexdigest(),
                resources=list(REQUIRED_BUNDLE_FILES), user_data_embedded=False)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target-bitness", type=int, choices=(32, 64), default=64)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--electron-backend", action="store_true")
    args = parser.parse_args(argv)
    entry = "scripts/run_electron_backend.py" if args.electron_backend else "scripts/run_desktop_agent.py"
    required = (entry, "lv_trans/workbench/webassets/index.html",
                "lv_trans/agent/resources/vi-inspection.txt",
                "lv_trans/extraction/schemas/vi_graph_v0_1.schema.json")
    if any(not (ROOT / name).is_file() for name in required):
        parser.error("desktop entry or packaged resources missing; synchronize frontend assets first")
    if not args.plan_only and (sys.platform != "win32" or struct.calcsize("P") * 8 != args.target_bitness):
        parser.error("build with the selected Windows Python architecture; no interpreter switching")
    try:
        output = prepare_output(ROOT, args.out)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    prepare_worker_sources(ROOT, output)
    arguments = build_arguments(ROOT, output, electron_backend=args.electron_backend)
    (output / "plan.json").write_text(json.dumps(dict(
        target_bitness=args.target_bitness, arguments=arguments,
        status="prepared_only", built=False, installed_verified=False,
    ), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.plan_only:
        return 0
    try:
        import PyInstaller.__main__
    except ImportError:
        parser.error("PyInstaller is not installed in the selected build environment; no automatic installation")
    PyInstaller.__main__.run(arguments)
    receipt = verify_bundle(output)
    (output / "bundle-receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
