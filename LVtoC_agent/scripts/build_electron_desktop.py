"""Build the complete Windows desktop package from the current source tree.

The web tree is a development source only. Its production assets, the Python
backend and the Electron shell are included in one portable desktop exe.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
import shutil
from pathlib import Path
import struct
import subprocess
import sys

from build_desktop_agent_exe import prepare_output


ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1048576), b""):
            digest.update(block)
    return digest.hexdigest()


def _pe_machine(path: Path) -> int:
    with path.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise ValueError("not a PE executable: {}".format(path))
        stream.seek(60)
        header_offset = int.from_bytes(stream.read(4), "little")
        stream.seek(header_offset)
        if stream.read(4) != b"PE\0\0":
            raise ValueError("invalid PE header: {}".format(path))
        return int.from_bytes(stream.read(2), "little")


def _run(command: list, log_path: Path, *, cwd: Path = ROOT, env: dict = None) -> None:
    with log_path.open("w", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=str(cwd), env=env,
                                stdout=log, stderr=subprocess.STDOUT,
                                check=False)
    if result.returncode:
        raise RuntimeError("{} failed (exit {}); see {}".format(
            command[0], result.returncode, log_path))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="new output subdirectory (default: timestamped build)")
    parser.add_argument("--python", type=Path, default=Path(sys.executable),
                        help="selected 64-bit Python (default: current interpreter)")
    parser.add_argument("--pyinstaller-site", type=Path)
    args = parser.parse_args(argv)
    if sys.platform != "win32" or struct.calcsize("P") * 8 != 64:
        parser.error("run this build on 64-bit Windows")
    if not args.python.is_file():
        parser.error("--python must name the selected 64-bit Python executable")
    if args.pyinstaller_site is not None and not args.pyinstaller_site.is_dir():
        parser.error("--pyinstaller-site must name an installed site-packages directory")
    builder = ROOT / "desktop/node_modules/.bin/electron-builder.cmd"
    if not builder.is_file():
        parser.error("install desktop/package-lock.json dependencies first")
    electron_dist = ROOT / "desktop/node_modules/electron/dist"
    if not (electron_dist / "electron.exe").is_file():
        parser.error("installed Electron distribution is missing; run node desktop/node_modules/electron/install.js first")
    icon = ROOT / "desktop/icon.ico"
    if not icon.is_file():
        parser.error("generate desktop/icon.ico with scripts/build_desktop_icon.py first")

    output_path = args.out or ROOT / "output" / datetime.now().strftime("desktop-build-%Y%m%d-%H%M%S-%f")
    output = prepare_output(ROOT, output_path)
    _run(["npm.cmd", "--prefix", "web", "run", "build"], output / "frontend-build.log")
    _run([str(args.python), "-B", str(ROOT / "scripts/sync_workbench_assets.py")],
         output / "assets-sync.log")
    _run([str(args.python), "-B", str(ROOT / "scripts/sync_workbench_assets.py"),
          "--check"], output / "assets-check.log")

    backend_dir = output / "backend-build"
    backend_script = ROOT / "scripts/build_desktop_agent_exe.py"
    command = [str(args.python), "-I", "-B"]
    if args.pyinstaller_site is not None:
        code = (
            "import runpy,sys;sys.path.append(sys.argv[1]);"
            "sys.argv=[sys.argv[2]]+sys.argv[3:];"
            "runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        command.extend(["-c", code, str(args.pyinstaller_site), str(backend_script)])
    else:
        command.append(str(backend_script))
    command.extend(["--out", str(backend_dir), "--electron-backend"])
    _run(command, output / "backend-build.log")

    backend = backend_dir / "dist/LVAgent/LVAgent.exe"
    if not backend.is_file() or not (backend_dir / "bundle-receipt.json").is_file():
        raise RuntimeError("verified backend distribution is missing")
    final_dir = output / "dist"
    config = {
        "appId": "org.lvagent.desktop",
        "productName": "LVAgentDesktop",
        "artifactName": "LVAgentDesktop-${version}-${arch}.${ext}",
        "asar": True,
        "electronDist": str(electron_dist),
        "directories": {"app": str(ROOT / "desktop"), "output": str(final_dir)},
        "files": ["main.cjs", "preload.cjs", "package.json", "icon.ico"],
        "extraResources": [{"from": str(backend_dir / "dist/LVAgent"),
                            "to": "backend/LVAgent"}],
        "win": {"target": ["portable"], "icon": str(icon)},
    }
    config_path = output / "electron-builder.json"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    build_env = dict(os.environ)
    build_env["CSC_IDENTITY_AUTO_DISCOVERY"] = "false"
    _run([str(builder), "--win", "portable", "--x64", "--config", str(config_path)],
         output / "electron-build.log", cwd=ROOT / "desktop", env=build_env)

    portable = final_dir / "LVAgentDesktop-0.3.0-x64.exe"
    electron = final_dir / "win-unpacked/LVAgentDesktop.exe"
    unpacked = final_dir / "win-unpacked/resources/backend/LVAgent/LVAgent.exe"
    asar = final_dir / "win-unpacked/resources/app.asar"
    if not all(item.is_file() for item in (portable, electron, unpacked, asar)):
        raise RuntimeError("portable package, bundled backend or Electron app is missing")
    if _pe_machine(electron) != 0x8664 or _pe_machine(unpacked) != 0x8664:
        raise RuntimeError("packaged Electron and backend runtime must be x64")
    backend_receipt = json.loads((backend_dir / "bundle-receipt.json").read_text(
        encoding="utf-8"))
    if _sha256(unpacked) != backend_receipt["executable_sha256"]:
        raise RuntimeError("packaged backend differs from verified backend")
    published_dir = ROOT / "dist"
    published_dir.mkdir(exist_ok=True)
    published = published_dir / portable.name
    pending = published_dir / (portable.name + ".{}.tmp".format(os.getpid()))
    try:
        shutil.copyfile(portable, pending)
        if _sha256(pending) != _sha256(portable):
            raise RuntimeError("published portable differs from verified package")
        pending.replace(published)
    finally:
        pending.unlink(missing_ok=True)
    receipt = {
        "status": "portable_files_verified",
        "built": True,
        "runtime_verified": False,
        "portable": portable.relative_to(output).as_posix(),
        "portable_sha256": _sha256(portable),
        "published_portable": published.relative_to(ROOT).as_posix(),
        "published_sha256": _sha256(published),
        "icon_sha256": _sha256(icon),
        "portable_stub_machine": "0x{:04x}".format(_pe_machine(portable)),
        "electron_machine": "0x{:04x}".format(_pe_machine(electron)),
        "backend_machine": "0x{:04x}".format(_pe_machine(unpacked)),
        "backend_sha256": _sha256(unpacked),
        "app_asar_sha256": _sha256(asar),
    }
    receipt_text = json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    (output / "bundle-receipt.json").write_text(receipt_text, encoding="utf-8")
    (published_dir / "bundle-receipt.json").write_text(
        receipt_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
