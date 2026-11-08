"""Discover LabVIEW VIs under a directory tree."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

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
        key = normalize_key(name)
        matches = {path for path in self.by_path.values() if normalize_key(path.stem) == key}
        if matches:
            return next(iter(matches)) if len(matches) == 1 else None
        return self.by_name_key.get(key)

    def resolve_path_string(self, text: str) -> Path | None:
        """Match a .vi path string found in pseudo-code to an indexed VI."""
        text_lower = text.strip().strip("'\"").replace("\\", "/").casefold()
        exact = {path for path in self.by_path.values()
                 if str(path).replace("\\", "/").casefold() == text_lower}
        if exact:
            return next(iter(exact)) if len(exact) == 1 else None
        if Path(text_lower).is_absolute() or PureWindowsPath(text_lower).is_absolute():
            return None
        matches = {path for path in self.by_path.values()
                   if str(path).replace("\\", "/").casefold().endswith("/" + text_lower)}
        return next(iter(matches)) if len(matches) == 1 else None


def discover_vis(root: Path, *, recursive: bool = True) -> ViIndex:
    """扫描目录建立 VI 索引；同名文件保留各自路径，不按名称猜测。"""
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
