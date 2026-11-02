"""Render the workbench favicon mark as a multi-size Windows icon."""
from __future__ import annotations

from pathlib import Path
import struct
import zlib


ROOT = Path(__file__).resolve().parents[1]
SIZES = (16, 24, 32, 48, 64, 128, 256)
SHAPES = (
    (12, 12, 22, 22, 2.7273, (False, True, True, True), (104, 196, 255)),
    (15, 2, 22, 9, 2, (True, True, True, True), (12, 121, 216)),
    (2, 15, 9, 22, 2, (True, True, True, True), (12, 121, 216)),
    (2, 2, 12, 12, 2.7273, (True, True, False, True), (46, 158, 255)),
)


def _inside(x: float, y: float, shape: tuple) -> bool:
    left, top, right, bottom, radius, corners, _ = shape
    if not (left <= x < right and top <= y < bottom):
        return False
    for enabled, cx, cy, in_corner in (
        (corners[0], left + radius, top + radius, x < left + radius and y < top + radius),
        (corners[1], right - radius, top + radius, x > right - radius and y < top + radius),
        (corners[2], right - radius, bottom - radius, x > right - radius and y > bottom - radius),
        (corners[3], left + radius, bottom - radius, x < left + radius and y > bottom - radius),
    ):
        if enabled and in_corner and (x - cx) ** 2 + (y - cy) ** 2 > radius ** 2:
            return False
    return True


def _chunk(kind: bytes, payload: bytes) -> bytes:
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))


def _png(size: int) -> bytes:
    samples = 4 if size <= 64 else 2
    rows = bytearray()
    for row in range(size):
        rows.append(0)
        for column in range(size):
            red = green = blue = alpha = 0
            for dy in range(samples):
                for dx in range(samples):
                    x = (column + (dx + 0.5) / samples) * 24 / size
                    y = (row + (dy + 0.5) / samples) * 24 / size
                    for shape in SHAPES:
                        if _inside(x, y, shape):
                            color = shape[-1]
                            red += color[0]
                            green += color[1]
                            blue += color[2]
                            alpha += 1
                            break
            if alpha:
                rows.extend((red // alpha, green // alpha, blue // alpha,
                             round(alpha * 255 / (samples * samples))))
            else:
                rows.extend((0, 0, 0, 0))
    header = struct.pack(">2I5B", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) + _chunk(
        b"IDAT", zlib.compress(bytes(rows), 9)) + _chunk(b"IEND", b"")


def main() -> None:
    frames = [_png(size) for size in SIZES]
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    for size, frame in zip(SIZES, frames):
        entries.extend(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0,
                                   1, 32, len(frame), offset))
        offset += len(frame)
    icon = struct.pack("<HHH", 0, 1, len(frames)) + entries + b"".join(frames)
    (ROOT / "desktop/icon.ico").write_bytes(icon)


if __name__ == "__main__":
    main()
