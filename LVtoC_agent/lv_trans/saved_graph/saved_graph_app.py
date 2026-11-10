"""Explicit isolated Workbench launcher; never changes the default Advisor factory."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys
import threading

from ..desktop_client import app_data_dir
from ..workbench.launcher import WorkbenchLauncher
from ..workbench.model_settings import canonical_fields, service_identity
from ..workbench.production import DpapiSecretStore, make_client_factory
from ..workbench.chat_connections import ChatConnections
from .saved_graph_provider import SavedGraphProvider
from .saved_graph_workbench import open_saved_graph_workbench


class ReadOnlyModelSecret:
    def __init__(self, identity, secret):
        self.identity = identity
        self.secret = secret

    def load(self, identity):
        return self.secret if identity == self.identity else None

    def save(self, identity, value):
        raise ValueError("Isolated verification uses a read-only model credential")

    def clear(self, identity):
        raise ValueError("Isolated verification uses a read-only model credential")


def current_model(source_dir=None):
    """Read only the selected connection; never copy history or credential blobs."""
    root = Path(source_dir) if source_dir is not None else app_data_dir()
    connection = sqlite3.connect((root / "workbench.db").resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = {scope: json.loads(value) for scope, value in connection.execute(
            "SELECT scope,metadata_json FROM settings_metadata WHERE scope IN ('chat','chat-connections')")}
    finally:
        connection.close()
    fields = canonical_fields(rows.get("chat", {}))
    document = rows.get("chat-connections", {})
    active = next((item for item in document.get("items", [])
                   if item["id"] == document.get("active_id")), None)
    if active is not None and not ChatConnections._matches(active, fields):
        raise ValueError("Selected model connection no longer matches the active profile")
    identity = active["credential_ref"] if active else service_identity(fields)
    secret = DpapiSecretStore(root).load(identity)
    if not secret:
        raise ValueError("The selected Workbench model has no usable credential")
    return fields, ReadOnlyModelSecret(service_identity(fields), secret)


def isolated_service_factory(config, *, model=None, on_open=None):
    """Use the ordinary model client, scheduler, HTTP service and storage owner."""
    def factory(db_path, **options):
        storage = options["storage"]
        snapshot = storage.snapshot()
        storage.update_policy({"workspace_max_bytes": 512 * 1024 * 1024,
                               "workspace_max_files": 15000}, snapshot["revision"])
        options.pop("registry_factory", None)
        cell = {}
        if model is not None:
            fields, secret_store = model
            options["secret_store"] = secret_store
            options["client_factory"] = make_client_factory(
                settings_reader=lambda: cell["service"].settings, secret_store=secret_store)

        def provider_factory(workspace):
            return SavedGraphProvider(python_executable=config["python_executable"],
                dependency_path=Path(config["dependency_path"]), workspace=workspace,
                allowed_roots=list(config["allowed_roots"]) + [str(workspace.path)],
                vilib_root=config["vilib_root"], external_calls=config.get("external_calls", {}),
                timeout_seconds=config.get("timeout_seconds", 120))

        service = open_saved_graph_workbench(db_path, provider_factory=provider_factory,
                                             persistent_sdk=True, resume=True, **options)
        cell["service"] = service
        try:
            if model is not None:
                existing = service.settings.get("chat")
                service.settings.update("chat", existing.revision, fields)
            if on_open is not None:
                on_open(service)
            return service
        except BaseException:
            service.close()
            raise
    return factory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--current-model", action="store_true")
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding="utf-8"))
    data_dir = Path(config["data_dir"]).resolve()
    output = Path(__file__).resolve().parents[2] / "output"
    data_dir.relative_to(output)
    current = data_dir
    while current != output.parent:
        if current.exists() and (current.is_symlink() or getattr(current.stat(), "st_file_attributes", 0) & 1024):
            raise ValueError("Isolated application directory cannot traverse reparse points")
        current = current.parent
    stop = threading.Event()
    disconnected = threading.Event()

    def commands():
        for line in sys.stdin:
            if line.strip() == "SHUTDOWN":
                stop.set()
        disconnected.set()
        stop.set()

    threading.Thread(target=commands, daemon=True, name="saved-graph-parent").start()
    model = current_model() if args.current_model else None
    launcher = WorkbenchLauncher(data_dir=data_dir,
        service_factory=isolated_service_factory(config, model=model),
        browser_opener=lambda url: (print("LVAGENT_READY " + url, flush=True) or True),
        stop_requested=stop, stop_is_final=disconnected,
        stop_busy=lambda: print("LVAGENT_BUSY", flush=True),
        failure_reporter=lambda message: print("LVAGENT_FAILURE " + json.dumps(
            {"message": message}, ensure_ascii=True), flush=True))
    return launcher.start()


if __name__ == "__main__":
    raise SystemExit(main())
