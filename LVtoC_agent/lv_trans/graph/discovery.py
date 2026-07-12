"""Discover LabVIEW VIs under a directory tree."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..types.naming import normalize_key


@dataclass
class ViIndex:
    """Index of VIs in a project folder."""

    root: Path
    by_path: dict[str, Path] = field(default_factory=dict)
    by_name_key: dict[str, Path] = field(default_factory=dict)

    def all_paths(self) -> list[Path]:
        return list(self.by_path.values())

    def resolve_by_name(self, name: str) -> Path | None:
        return self.by_name_key.get(normalize_key(name))

    def resolve_path_string(self, text: str) -> Path | None:
        """Match a .vi path string found in pseudo-code to an indexed VI."""
        text_lower = text.replace("\\", "/").lower()
        for key, path in self.by_path.items():
            if key in text_lower or text_lower.endswith(path.name.lower()):
                return path
        return None


def discover_vis(root: Path, *, recursive: bool = True) -> ViIndex:
    """扫描目录建立 VI 索引；同名 VI 后写入覆盖先写入（按 sorted 路径）。"""
    root = root.resolve()
    index = ViIndex(root=root)

    pattern = "**/*.vi" if recursive else "*.vi"
    for vi_path in sorted(root.glob(pattern)):
        if not vi_path.is_file():
            continue
        key = str(vi_path.resolve()).lower()
        index.by_path[key] = vi_path.resolve()
        index.by_name_key[normalize_key(vi_path.stem)] = vi_path.resolve()

    return index
