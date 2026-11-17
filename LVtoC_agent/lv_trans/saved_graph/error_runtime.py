"""Execution services used by the saved LabVIEW error handling graph."""

from contextlib import contextmanager
from contextvars import ContextVar
from html import unescape
from pathlib import Path
import re

from .graph_runtime import field, make_cluster


_services = ContextVar("labview_error_services", default={})
_ERROR_FIELDS = ("status", "code", "source")
_ERROR_ENTRY = re.compile(r"<nierror\b[^>]*\bcode\s*=\s*(['\"])(-?\d+)\1[^>]*>(.*?)</nierror\s*>", re.DOTALL)
_DIALOG_PROPERTIES = {
    ("App", "GetRTHostConnectedProp.vi", "applicationreal_time_host_connected"): ("display_enabled", True),
    ("VI", "General Error Handler Core CORE.vi", "hasremoteobservers"): ("remote_observers", False),
}


@contextmanager
def use_error_services(*, lookup=None, help_viewer=None, details_panel=None,
                       display_enabled=None, remote_observers=None):
    """Bind the error catalog, help viewer, and custom panel for this call context."""
    supplied = {"lookup": lookup, "help_viewer": help_viewer, "details_panel": details_panel,
                "display_enabled": display_enabled, "remote_observers": remote_observers}
    token = _services.set({**_services.get(), **{key: value for key, value in supplied.items() if value is not None}})
    try:
        yield
    finally:
        _services.reset(token)


def dialog_property(class_name, owner, property_name):
    key, default = _DIALOG_PROPERTIES[class_name, owner, property_name]
    return _services.get().get(key, default)


def load_error_catalog(*directories):
    """Read NI error entries while preserving literal markup in descriptions."""
    descriptions = {}
    for directory in map(Path, directories):
        for file in sorted(directory.glob("*-errors.txt")):
            raw = file.read_bytes()
            try:
                document = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                document = raw.decode("cp1252")
            document = re.sub(r"<!--.*?-->", "", document, flags=re.DOTALL)
            entries = list(_ERROR_ENTRY.finditer(document))
            if ("<nidocument" not in document or "</nidocument>" not in document
                    or len(entries) != len(re.findall(r"<nierror\b", document))):
                raise ValueError("Unrecognized NI error catalog: " + str(file))
            for entry in entries:
                text = unescape(entry.group(3)).replace("\r\n", "\n").replace("\r", "\n").strip()
                if text:
                    descriptions.setdefault(int(entry.group(2)), []).append(text)
    return {code: "\n=========================\n".join(texts) for code, texts in descriptions.items()}


def error_description(code):
    lookup = _services.get().get("lookup")
    if lookup is None:
        raise RuntimeError("Provide an NI error catalog using use_error_services(lookup=...)")
    text = lookup(code)
    if not isinstance(text, str):
        raise TypeError("The NI error catalog must return a description string")
    return int(bool(text)), text


def show_help(path, keyword, operation, error):
    error = error if error is not None else make_cluster((False, 0, ""), _ERROR_FIELDS)
    if field(error, 0, "status"):
        return error
    viewer = _services.get().get("help_viewer")
    if viewer is None:
        raise RuntimeError("Provide a help viewer using use_error_services(help_viewer=...)")
    result = viewer(path, keyword, operation)
    return error if result is None else result


def get_string_value(reference, error):
    error = error if error is not None else make_cluster((False, 0, ""), _ERROR_FIELDS)
    if field(error, 0, "status"):
        return "", error
    if reference is None:
        return "", make_cluster((True, 1055, ""), _ERROR_FIELDS)
    return reference.value, error


def set_string_value(reference, error, value):
    error = error if error is not None else make_cluster((False, 0, ""), _ERROR_FIELDS)
    if field(error, 0, "status"):
        return error
    if reference is None:
        return make_cluster((True, 1055, ""), _ERROR_FIELDS)
    reference.value = value
    return error


def write_text_properties(reference, error, changes):
    error = error if error is not None else make_cluster((False, 0, ""), _ERROR_FIELDS)
    if field(error, 0, "status"):
        return error
    if reference is None:
        return make_cluster((True, 1055, ""), _ERROR_FIELDS)
    for path, value in changes:
        target = reference
        for segment in path[:-1]:
            target = getattr(target, segment)
        setattr(target, path[-1], value)
    return error


def show_saved_panel(vi_name, inputs):
    panel = _services.get().get("details_panel")
    if panel is None:
        raise RuntimeError("Provide a LabVIEW details panel using use_error_services(details_panel=...)")
    return panel(vi_name, inputs)
