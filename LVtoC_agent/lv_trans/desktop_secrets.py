"""Windows user-scoped secret storage for the desktop application."""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import os


_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _windows_crypto():
    if os.name != "nt":
        raise RuntimeError("桌面端 API Key 加密仅支持 Windows")
    return ctypes.windll.crypt32, ctypes.windll.kernel32


def _blob_from_bytes(value: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(value)
    blob = _DataBlob(
        len(value),
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
    )
    return blob, buffer


def protect_secret(value: str) -> str:
    """Encrypt a secret with Windows DPAPI for the current signed-in user."""

    if not value:
        return ""
    crypt32, kernel32 = _windows_crypto()
    input_blob, input_buffer = _blob_from_bytes(value.encode("utf-8"))
    output_blob = _DataBlob()
    # Keep the input buffer alive until CryptProtectData returns.
    _ = input_buffer
    ok = crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        "LV Agent API Key",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        encrypted = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return base64.b64encode(encrypted).decode("ascii")
    finally:
        kernel32.LocalFree(output_blob.pbData)


def unprotect_secret(value: str) -> str:
    """Decrypt a current-user DPAPI value stored by :func:`protect_secret`."""

    if not value:
        return ""
    try:
        encrypted = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("本地 API Key 密文格式无效") from exc
    crypt32, kernel32 = _windows_crypto()
    input_blob, input_buffer = _blob_from_bytes(encrypted)
    output_blob = _DataBlob()
    _ = input_buffer
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        raw = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return raw.decode("utf-8")
    finally:
        kernel32.LocalFree(output_blob.pbData)
