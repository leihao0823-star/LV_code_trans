#!/usr/bin/env python3
"""Validate saved-graph Python generation against the installed NI examples."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_lvgraph_validation_manifest import DEFAULT_EXAMPLES_ROOT
from lv_trans._vendor.lvkit import staging
from lv_trans._vendor.lvkit.cache_paths import request_cache
from lv_trans._vendor.lvkit.extractor import extract_llb
from lv_trans.codegen.readability_plan import measure_readability
from lv_trans.common.atomic import atomic_write_text
from lv_trans.composition.saved_graph import create_provider
from lv_trans.contracts.targets import TargetLanguage
from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.storage import ManagedStorage


@contextmanager
def scratch(storage, released=lambda: True):
    activity = storage.begin_activity()
    workspace = None
    try:
        workspace = storage.begin("ni-lvkit-" + uuid.uuid4().hex)
        yield workspace
    finally:
        if workspace is not None:
            storage.finish(workspace.unit_id, discard=True, released=released)
        activity.finish(released=released)


def discover_examples(root, cache):
    examples = {}
    archives = {}
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() == ".vi" and path.is_file():
            examples[path.relative_to(root).as_posix()] = path
        elif path.suffix.lower() == ".llb" and path.is_file():
            relative = path.relative_to(root).as_posix()
            try:
                with request_cache(cache):
                    extracted = extract_llb(path)
                members = sorted(p for p in extracted.iterdir() if p.suffix.lower() == ".vi" and p.is_file())
                if not members:
                    raise ValueError("Archive extraction returned no VI files")
                archives[relative] = {"extracted_vi_count": len(members), "error": ""}
                examples.update((relative + "::" + member.name, member) for member in members)
            except (OSError, RuntimeError, ValueError) as error:
                archives[relative] = {"extracted_vi_count": 0, "error": str(error)}
    return examples, archives


def closure_evidence(tree, root_key):
    if tree is None or root_key not in tree.nodes_by_path:
        return "not_verified", [], [], []
    pending = set()
    visited = set()
    issues = []
    cycles = []
    requirements = set()

    def visit(key):
        if key in pending:
            cycles.append(tree.nodes_by_path[key].vi_path)
        elif key not in visited:
            node = tree.nodes_by_path.get(key)
            if node is None:
                issues.append({"code": "GRAPH_NOT_VISITED", "path": key})
                return
            visited.add(key)
            issues.extend(node.extraction_diagnostics)
            requirements.update(node.interface.get("runtime_requirements", ()))
            pending.add(key)
            for child in tree.edges.get(key, []):
                visit(child)
            pending.remove(key)

    visit(root_key)
    return ("failed" if issues or cycles else "passed"), issues, cycles, sorted(requirements)


def inspect_row(identity, path, digest, tree, item, output, package_dir, value=None):
    key = str(path).lower()
    node = tree.nodes_by_path.get(key) if tree is not None else None
    closure, issues, cycles, requirements = closure_evidence(tree, key)
    row = {"vi": identity, "sha256": digest,
           "root_ir": node.extraction_status if node else "not_visited", "closure": closure,
           "dependencies": list(node.dependencies) if node else [],
           "diagnostics": issues, "cycles": cycles, "runtime_requirements": requirements,
           "batch_status": item.status if item else "ERROR",
           "failure_code": item.error_kind if item else "BATCH_RESULT_MISSING",
           "message": item.message if item else "Batch did not report this VI",
           "generated": False, "syntax": "not_run", "readability": "not_measured",
           "behavior": "not_verified"}
    if value is not None and not item.source_file:
        review = value.validation.get("code_agents", {})
        row["diagnostics"].extend(value.validation.get("diagnostics", []))
        row["quality_diagnostics"] = review.get("diagnostics", [])
        row["review_findings"] = (review.get("review") or {}).get("findings", [])
    if not item or not item.source_file:
        return row
    source_path = Path(item.source_file)
    source = source_path.read_bytes()
    report = measure_readability(source.decode("utf-8"), "python")
    metrics = {"generated_identifier_references": report["naming"]["generated_identifier_references"],
               "overlong_lines": report["structure"]["overlong_lines"],
               "max_line_length": report["structure"]["max_line_length"],
               "max_nesting": report["structure"]["max_nesting"],
               "lowering_comments": report["comments"]["lowering"]}
    readability = report["states"]["syntax"] == "passed" and not any(
        metrics[name] for name in ("generated_identifier_references", "overlong_lines", "lowering_comments"))
    row.update(generated=True, artifact_status=item.artifact["status"], syntax=report["states"]["syntax"],
               readability="passed" if readability else "failed", readability_metrics=metrics,
               source_sha256=hashlib.sha256(source).hexdigest(),
               source=(package_dir / source_path.name).relative_to(output).as_posix())
    return row


def convert_group(examples, root, archive_root, library, storage, output, group_id, *, timeout_seconds=30):
    session = None
    with scratch(storage, released=lambda: session is None or not session.resource_observation().pending) as workspace:
        config = {"timeout_seconds": timeout_seconds}
        source_roots = [root, archive_root]
        if library.is_dir():
            config["vilib_root"] = str(library)
            if library.name.lower() == "vi.lib":
                source_roots.extend(path for path in (library.parent / name
                                    for name in ("instr.lib", "user.lib", "resource")) if path.is_dir())
        provider = create_provider(workspace, source_roots=source_roots, config=config)
        session = SavedGraphSession(provider)
        converter = SavedGraphBatchConverter(session=session, export_ir=False)
        paths = list(examples.values())
        digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        batch = converter.convert_paths(paths, TargetLanguage.PYTHON)
        items = {str(Path(item.vi_path)).lower(): item for item in batch.items}
        package_dir = output / "python" / group_id / "package"
        rows = [inspect_row(name, path, digests[path], converter.tree, items.get(str(path).lower()),
                            output, package_dir, converter.results.get(str(path).lower()))
                for name, path in examples.items()]
        generated = {Path(item.source_file) for item in batch.items if item.source_file}
        if any(row["generated"] for row in rows):
            source_dirs = {path.parent for path in generated}
            if len(source_dirs) != 1:
                raise ValueError("Batch Python modules do not share a package directory")
            runtime_names = {name for value in converter.results.values()
                             for name in value.validation.get("saved_graph", {}).get("runtime_files", [])}
            source_dir, = source_dirs
            package_files = generated | {source_dir / name for name in runtime_names | {"__init__.py"}}
            for path in sorted(package_files):
                atomic_write_text(package_dir / path.name, path.read_bytes().decode("utf-8"))
        return rows


def report_summary(rows):
    return {key: dict(Counter(row[key] for row in rows))
            for key in ("root_ir", "closure", "batch_status", "syntax", "readability", "behavior", "failure_code")}


def failed_rows(examples, error):
    code = error.code.value if isinstance(error, WorkbenchError) else "VALIDATION_BATCH_EXCEPTION"
    rows = [inspect_row(name, path, hashlib.sha256(path.read_bytes()).hexdigest(), None, None, None, None)
            for name, path in examples.items()]
    for row in rows:
        row.update(failure_code=code, message="{}: {}".format(type(error).__name__, error))
    return rows


def convert_with_retry(examples, root, archive_root, library, storage, output, group_id, *, timeout_seconds=30):
    try:
        rows = convert_group(examples, root, archive_root, library, storage, output, group_id,
                             timeout_seconds=timeout_seconds)
    except Exception as error:
        rows = failed_rows(examples, error)
    finally:
        collect_scratch(storage)
    if timeout_seconds >= 60:
        return rows
    retry = [row for row in rows if row["batch_status"] in ("ERROR", "SKIPPED")
             or row["failure_code"] in ("GRAPH_NODE_LIMIT", "GRAPH_TIMEOUT", "GRAPH_OWNER_PENDING")
             or any(d["code"] == "GRAPH_MODULE_COLLISION" for d in row["diagnostics"])]
    for offset, row in enumerate(retry, 1):
        name = row["vi"]
        checked, = convert_with_retry({name: examples[name]}, root, archive_root, library, storage,
                                      output, group_id + "_r" + str(offset), timeout_seconds=60)
        checked["initial_batch_failure"] = row["failure_code"]
        checked["retry_timeout_seconds"] = 60
        rows[rows.index(row)] = checked
    return rows


def collect_scratch(storage):
    result = storage.collect()
    while result["pending"] and (result["freed_files"] or result["removed_units"]):
        result = storage.collect()


def close_scratch(storage):
    deadline = time.monotonic() + 60
    while True:
        collect_scratch(storage)
        try:
            storage.close()
            return
        except WorkbenchError as error:
            if error.code != WorkbenchErrorCode.database_busy or time.monotonic() >= deadline:
                raise
        time.sleep(0.1)


def run_group(task):
    examples, root, archive_root, library, output, group_id = task
    try:
        storage = ManagedStorage(output / "scratch" / group_id, maintenance_seconds=0)
        try:
            return convert_with_retry(examples, root, archive_root, library, storage, output, group_id)
        finally:
            close_scratch(storage)
    except Exception as error:
        return failed_rows(examples, error)


def read_checkpoint(output, root, library, group_size):
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    if (report["schema_version"] != 1 or report["examples_root"] != str(root)
            or report["vilib_root"] != str(library) or report["group_size"] != group_size):
        raise ValueError("Existing report has different inputs or group size")
    return {row["vi"]: row for row in report["rows"]}


def reusable_row(row, source, output):
    if (row is None or row["batch_status"] in ("ERROR", "SKIPPED")
            or row["root_ir"] in ("not_visited", "timed_out", "canceled")
            or row["failure_code"] in ("GRAPH_TIMEOUT", "GRAPH_OWNER_PENDING")
            or row["sha256"] != hashlib.sha256(source.read_bytes()).hexdigest()):
        return False
    if not row["generated"]:
        return True
    package = (output / row["source"]).resolve()
    return (output in package.parents and package.is_file()
            and row["source_sha256"] == hashlib.sha256(package.read_bytes()).hexdigest())


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--examples-root", type=Path, default=DEFAULT_EXAMPLES_ROOT)
    parser.add_argument("--vilib-root", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    parser.add_argument("--group-size", type=int, default=12)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--resume", action="store_true", help="Recheck a previous report and complete missing groups")
    args = parser.parse_args()
    if not 1 <= args.group_size <= 32:
        parser.error("--group-size must be between 1 and 32")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    root = args.examples_root.resolve(strict=True)
    library = args.vilib_root.resolve(strict=True) if args.vilib_root else root.parent / "vi.lib"
    output = args.output.resolve()
    if not root.is_dir() or output == root or root in output.parents:
        parser.error("The examples root must be a directory and output must be outside it")
    if args.resume:
        try:
            checkpoint = read_checkpoint(output, root, library, args.group_size)
        except (KeyError, OSError, ValueError) as error:
            parser.error(str(error))
    else:
        output.mkdir(parents=True, exist_ok=False)
        checkpoint = {}
    archive_storage = ManagedStorage(output / "archive_scratch")
    started = time.monotonic()
    processed = {}
    try:
        with scratch(archive_storage) as archive_workspace:
            try:
                examples, archives = discover_examples(root, archive_workspace.path)
            finally:
                staging.release_cache(archive_workspace.path)
            if not examples:
                parser.error("The examples root contains no discoverable VI files")
            folders = defaultdict(dict)
            for name, path in examples.items():
                folders[path.parent][name] = path
            tasks = []
            for index, folder in enumerate(folders.values(), 1):
                entries = list(folder.items())
                for offset in range(0, len(entries), args.group_size):
                    group = dict(entries[offset:offset + args.group_size])
                    group_id = "g{:04d}_{:03d}".format(index, offset)
                    if all(reusable_row(checkpoint.get(name), path, output) for name, path in group.items()):
                        processed.update((name, checkpoint[name]) for name in group)
                    else:
                        tasks.append((group, root, archive_workspace.path, library, output, group_id))

            def publish():
                rows = [processed[name] for name in examples if name in processed]
                report = {"schema_version": 1, "examples_root": str(root), "vilib_root": str(library),
                          "archives": archives, "discovered": len(examples), "processed": len(rows),
                          "group_size": args.group_size, "jobs": args.jobs,
                          "seconds": round(time.monotonic() - started, 2),
                          "summary": report_summary(rows), "rows": rows}
                atomic_write_text(output / "report.json", json.dumps(report, ensure_ascii=False, indent=2))
                print("{}/{} examples, {:.1f}s".format(len(rows), len(examples), report["seconds"]), flush=True)

            publish()
            tasks.sort(key=lambda task: sum(path.stat().st_size for path in task[0].values()))
            with ProcessPoolExecutor(max_workers=args.jobs) as pool:
                jobs = [pool.submit(run_group, task) for task in tasks]
                try:
                    for index, future in enumerate(as_completed(jobs), 1):
                        processed.update((row["vi"], row) for row in future.result())
                        if index % 5 == 0:
                            publish()
                finally:
                    publish()
    finally:
        close_scratch(archive_storage)
    print(json.dumps(report_summary(processed.values()), ensure_ascii=False))
    # This entry has no behavior oracle for arbitrary examples.
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
