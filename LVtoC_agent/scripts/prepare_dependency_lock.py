"""Prepare offline inputs for the design section 10.3 dependency-lock workflow.

This command neither resolves nor installs packages. Run with the intended native
interpreter; apply the emitted process environment before any approved pip run.
Python <3.11 requires tomli from the existing test tool environment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys


APP_ROOT = Path(__file__).resolve().parents[1]
GROUPS = ("desktop-web", "test", "build")


def _read_requirements(source: bytes, groups: tuple) -> list:
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    project = tomllib.loads(source.decode("utf-8"))["project"]
    if len(set(groups)) != len(groups) or any(name not in GROUPS for name in groups):
        raise ValueError("Select distinct desktop-web/test/build groups")
    requirements = list(project["dependencies"])
    for name in groups:
        requirements.extend(project["optional-dependencies"][name])
    # Never let a declaration become pip CLI/options, another file, or a URL.
    from packaging.requirements import Requirement
    for value in requirements:
        if type(value) is not str or "\n" in value or "\r" in value:
            raise ValueError("Expected one named requirement per line")
        requirement = Requirement(value)
        if requirement.url or requirement.name.lower().replace("_", "-") == project["name"]:
            raise ValueError("Only external named-index dependencies are supported")
    return list(dict.fromkeys(requirements))


def prepare(output: Path, *, root: Path = APP_ROOT, groups: tuple = GROUPS) -> dict:
    """Create a new project-local plan without changing the calling environment."""
    root = root.resolve(strict=True)
    output = Path(os.path.abspath(str(output)))
    try:
        relative = output.relative_to(root / "output")
    except ValueError:
        raise ValueError("Output must be a new directory below project output/") from None
    if not relative.parts:
        raise ValueError("Output must be a new directory below project output/")
    cursor = root
    for part in output.relative_to(root).parts:
        cursor = cursor / part
        if cursor.exists() or cursor.is_symlink():
            info = cursor.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Output ancestry must not contain links/reparse points")
    source = (root / "pyproject.toml").read_bytes()
    requirements = _read_requirements(source, groups)
    payload = ("\n".join(requirements) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=False)
    for name in ("temp", "cache", "tracker", "wheelhouse", "logs"):
        (output / name).mkdir()
    inputs = output / "requirements.in"
    inputs.write_bytes(payload)
    environment = {
        "TEMP": str(output / "temp"), "TMP": str(output / "temp"),
        "PIP_CACHE_DIR": str(output / "cache"),
        "PIP_BUILD_TRACKER": str(output / "tracker"),
        "PIP_LOG": str(output / "logs" / "pip.log"),
    }
    plan = {
        "status": "prepared_only", "resolved": False, "installed_verified": False,
        "project_root": str(root), "output_root": str(output),
        "python": str(Path(sys.executable).resolve()),
        "python_version": list(sys.version_info[:3]),
        "platform": sys.platform, "bits": struct.calcsize("P") * 8,
        "groups": list(groups), "requirements": requirements,
        "pyproject_sha256": hashlib.sha256(source).hexdigest(),
        "input_sha256": hashlib.sha256(payload).hexdigest(),
        "process_environment": environment,
        "download_argv": [sys.executable, "-I", "-B", "-m", "pip", "--isolated",
                          "--disable-pip-version-check", "--no-cache-dir",
                          "--log", environment["PIP_LOG"], "download",
                          "--index-url", "https://pypi.org/simple", "--only-binary=:all:",
                          "--retries", "0", "--timeout", "25", "--dest",
                          str(output / "wheelhouse"), "-r", str(inputs)],
    }
    (output / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return plan


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--group", action="append", choices=GROUPS)
    args = parser.parse_args(argv)
    try:
        plan = prepare(args.out, groups=tuple(args.group) if args.group else GROUPS)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        print("Preparation failed: {}".format(exc), file=sys.stderr)
        return 2
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
