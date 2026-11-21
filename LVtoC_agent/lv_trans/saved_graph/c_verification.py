"""Check the generated saved-graph connector ABI and compile the translation unit."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile

from ..codegen.structured_c import c_string
from ..contracts.targets import TargetLanguage
from ..types.naming import vi_to_function_name


def _version(path):
    return tuple(int(part) for part in path.name.split(".") if part.isdigit())


def _windows_compiler():
    compilers = []
    includes = []
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        if not os.environ.get(variable):
            continue
        root = Path(os.environ[variable])
        compilers.extend(root.glob("Microsoft Visual Studio/*/*/VC/Tools/MSVC/*/bin/Hostx64/x64/cl.exe"))
        includes.extend(p.parent for p in root.glob("Windows Kits/10/Include/*/ucrt")
                        if (p / "stdio.h").is_file())
    if not compilers or not includes:
        return None
    compiler = max(compilers, key=lambda p: _version(p.parents[3]))
    sdk = max(includes, key=_version)
    return compiler, (compiler.parents[3] / "include", sdk / "ucrt", sdk / "shared", sdk / "um")


def verify_saved_c(module, artifact, workspace):
    source = Path(artifact["source_file"])
    header = Path(artifact["header_file"])
    data = source.read_bytes()
    header_data = header.read_bytes()
    public = vi_to_function_name(Path(module.vi_path), TargetLanguage.C)
    signature = "sg_value *{}(sg_ctx *c, size_t argc, const sg_arg *argv)".format(public)
    text = data.decode("utf-8")
    body = text.partition(signature + " {")[2]
    bindings = module.body[0].attrs["connector_bindings"]
    inputs = [b for b in bindings if b["direction"] == "input" and b["slot"] is not None]
    outputs = [b for b in bindings if b["direction"] == "output" and b["slot"] is not None]
    violations = []
    if not body or signature + ";" not in header_data.decode("utf-8"):
        violations.append("public saved-graph signature mismatch")
    arguments = re.findall(r'sg_argument\(c, argc, argv, (\d+), ("[^"]*")\)', body)
    if arguments != [(str(i), c_string(b["public_name"])) for i, b in enumerate(inputs)]:
        violations.append("public connector inputs differ from saved slots")
    labels = re.search(r'^\s*const char \* public_outputs_\d+\[\] = \{([^\r\n]*)\};\r?$', body, re.MULTILINE)
    expected = ", ".join(c_string(b["public_name"]) for b in outputs)
    if (labels.group(1) if labels else "") != expected or (
            "return sg_seq(c, SG_CLUSTER, {}, ".format(len(outputs)) not in body):
        violations.append("public connector outputs differ from saved slots")
    contract = {"status": "failed" if violations else "passed", "violations": violations,
                "source_sha256": hashlib.sha256(data).hexdigest(),
                "header_sha256": hashlib.sha256(header_data).hexdigest()}
    artifact["contract"] = contract
    toolchain = _windows_compiler() if os.name == "nt" else None
    if violations or toolchain is None:
        return
    compiler, includes = toolchain
    environment = dict(os.environ, TEMP=str(workspace.path), TMP=str(workspace.path))
    for name in ("CL", "_CL_"):
        environment.pop(name, None)
    try:
        with tempfile.TemporaryDirectory(dir=workspace.path) as temporary:
            obj = Path(temporary) / "verified.obj"
            result = subprocess.run(
                [str(compiler), "/nologo", "/std:c11", "/W3", "/WX", "/c", "/Fo" + str(obj),
                 *["/I" + str(path) for path in includes], str(source.resolve())],
                cwd=temporary, env=environment, timeout=30, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW)
            workspace.checkpoint()
            if result.returncode == 0 and (not obj.is_file() or not obj.stat().st_size):
                artifact["compiler_error"] = "missing_object"
                return
    except (OSError, subprocess.TimeoutExpired) as error:
        artifact["compiler_error"] = type(error).__name__
        return
    artifact["compile"] = "passed" if result.returncode == 0 else "failed"
    artifact["compiler_exit_code"] = result.returncode
    if result.returncode == 0:
        artifact["syntax"] = "passed"
