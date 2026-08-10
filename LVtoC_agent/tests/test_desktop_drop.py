import threading
from concurrent.futures import CancelledError
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import sys

import pytest

from lv_trans.desktop_drop import (
    TkFileDrop,
    count_vi_files,
    discover_vi_files,
    merge_attachments,
    normalized_path_key,
    supported_attachment,
)


def test_merge_attachments_accepts_large_vi_and_removes_duplicates():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        vi_path = root / "Large Example.vi"
        text_path = root / "notes.txt"
        vi_path.write_bytes(b"x" * (300 * 1024))
        text_path.write_text("context", encoding="utf-8")

        merged = merge_attachments(
            [vi_path],
            [vi_path, text_path],
        )

        assert merged == [vi_path.resolve(), text_path.resolve()]
        assert supported_attachment(vi_path)


def test_merge_attachments_rejects_large_non_vi_and_directories():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        large_binary = root / "large.bin"
        large_binary.write_bytes(b"x" * (300 * 1024))

        assert not supported_attachment(large_binary)
        assert not supported_attachment(root)
        assert merge_attachments([], [large_binary, root]) == []


def test_discover_vi_files_recurses_and_sorts_case_insensitively():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()
        second = root / "B.vi"
        first = nested / "a.VI"
        second.write_bytes(b"")
        first.write_bytes(b"")
        (nested / "ignore.txt").write_text("x", encoding="utf-8")

        assert discover_vi_files(root) == sorted(
            [first.resolve(), second.resolve()],
            key=lambda path: str(path).lower(),
        )


def test_tk_file_drop_uses_tkdnd_binding_without_native_window_hook():
    received = []

    class FakeTk:
        @staticmethod
        def splitlist(_raw):
            return (r"C:\Folder A\One.vi", r"C:\Folder B\Two.vi")

    class FakeRoot:
        tk = FakeTk()

        @staticmethod
        def after_idle(callback):
            callback()

    class FakeTarget:
        def drop_target_register(self, value):
            self.registered = value

        def dnd_bind(self, sequence, callback):
            self.sequence = sequence
            self.callback = callback

    class FakeDnD:
        @staticmethod
        def require(_root):
            return "loaded"

    module = SimpleNamespace(DND_FILES="DND_Files", TkinterDnD=FakeDnD)
    target = FakeTarget()
    with patch.dict(sys.modules, {"tkinterdnd2": module}):
        drop = TkFileDrop(FakeRoot(), received.extend, target=target)
        target.callback(SimpleNamespace(data="{ignored by fake splitlist}"))

    assert drop.enabled
    assert target.registered == "DND_Files"
    assert target.sequence == "<<Drop>>"
    assert received == [
        Path(r"C:\Folder A\One.vi"),
        Path(r"C:\Folder B\Two.vi"),
    ]


def test_count_vi_files_counts_without_materializing_results():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()
        (root / "One.vi").write_bytes(b"")
        (nested / "Two.VI").write_bytes(b"")
        (nested / "ignore.txt").write_text("x", encoding="utf-8")

        assert count_vi_files(root) == 2
        assert count_vi_files(root, recursive=False) == 1


def test_count_vi_files_honors_cancellation():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "One.vi").write_bytes(b"")
        canceled = threading.Event()
        canceled.set()

        with pytest.raises(CancelledError):
            count_vi_files(root, cancel_event=canceled)


def test_normalized_path_key_matches_resolved_windows_identity():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()

        assert normalized_path_key(root / "nested" / ".." / "nested") == (
            normalized_path_key(nested)
        )
