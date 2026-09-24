"""Single-instance workbench lock backed by an OS-level byte-range lock.

The lock is an ``msvcrt.locking`` region on a lock file: the OS releases it
when the owning process dies, so ownership never depends on PID liveness and
a stale lock file is never deleted or taken over (design §5.2).  The owner
metadata next to it is informational only.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

import msvcrt

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import utc_now_iso

_LOCK_BYTE_COUNT = 1


class SingleInstanceLock:
    """Exclusive per-path lock; ``acquire`` fails fast when already held."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._file_handle = None  # type: Optional[object]
        self._held = False

    @property
    def path(self) -> Path:
        return self._path

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self) -> bool:
        """Try to take the lock once; False means another holder exists."""

        if self._held:
            return True
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self._path, "a+b")
        except OSError as error:
            raise WorkbenchError(
                WorkbenchErrorCode.instance_locked,
                "无法访问单实例锁文件 {}".format(self._path),
                details={"error": str(error)},
            ) from error
        try:
            os.lseek(handle.fileno(), 0, os.SEEK_SET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, _LOCK_BYTE_COUNT)
        except OSError:
            handle.close()
            return False
        self._file_handle = handle
        self._held = True
        self._write_owner_metadata(handle)
        return True

    def _write_owner_metadata(self, handle: object) -> None:
        """Display-only owner info; never consulted for ownership decisions."""

        try:
            handle.seek(0)
            handle.truncate()
            handle.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "acquired_at": utc_now_iso(),
                        "wall_clock": time.time(),
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            handle.flush()
        except OSError:
            pass  # metadata is best-effort; the byte lock remains authoritative

    def release(self) -> None:
        if not self._held or self._file_handle is None:
            return
        handle = self._file_handle
        self._file_handle = None
        self._held = False
        try:
            os.lseek(handle.fileno(), 0, os.SEEK_SET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, _LOCK_BYTE_COUNT)
        except OSError:
            pass
        finally:
            handle.close()

    def require(self, action: str) -> None:
        """Raise instance_locked unless this process currently holds the lock."""

        if not self._held:
            raise WorkbenchError(
                WorkbenchErrorCode.instance_locked,
                "{} 需要先持有工作台单实例锁".format(action),
            )

    def __enter__(self) -> "SingleInstanceLock":
        if not self.acquire():
            raise WorkbenchError(
                WorkbenchErrorCode.instance_locked,
                "工作台已被其他实例锁定 ({})".format(self._path),
            )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
