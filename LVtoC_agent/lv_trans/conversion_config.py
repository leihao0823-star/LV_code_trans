"""Conversion settings, source adapters and validation before conversion starts.

加载优先级：显式 path（失败不降级）→ cwd config → 包内 config → 环境默认值。
CLI merge 在完整候选通过校验后就地覆盖，不写回磁盘。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, fields
from pathlib import Path

from .contracts.targets import TargetLanguage
from .contracts.errors import ConversionBooleanError, ConversionConfigError
from .contracts.conversion import ConversionOptions, _require_boolean, validate_conversion_options
from .lowering.mode import ConversionMode


def parse_conversion_integer(value: object) -> int:
    """Adapt a JSON/CLI ASCII decimal integer without truncation or truthiness."""
    if type(value) is int:
        return value
    if type(value) is str and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:
            pass
    raise ConversionConfigError("budget must be an ASCII decimal integer")


def _parse_enum(name: str, value: object, enum_type):
    if not isinstance(value, str):
        raise ConversionConfigError(f"{name} must be a supported string")
    try:
        return enum_type(value.strip().lower())
    except ValueError:
        raise ConversionConfigError(f"{name} must be a supported value") from None


def _parse_output(value: object) -> Path:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise ConversionConfigError("output_dir must be a nonempty path string without NUL")
    return Path(value)


@dataclass
class ConversionConfig:
    """Typed conversion settings; later direct assignment is not intercepted."""

    target: TargetLanguage = TargetLanguage.PYTHON
    output_dir: Path = Path("output")
    recursive: bool = True
    force: bool = False  # True 时忽略 registry，强制重转
    resume: bool = False  # 断点续跑：跳过 registry 中仍新鲜的条目
    max_retries: int = 3  # 批量总尝试次数，至少一次；不是额外重试次数
    use_ai: bool = True
    run_golden: bool = False
    mode: ConversionMode = ConversionMode.DEV
    deps_first: bool = False
    top_callees: int = 20  # 0 保留不选择优先依赖的语义

    def __post_init__(self) -> None:
        validate_conversion_options(self)

    def to_options(self) -> ConversionOptions:
        """Revalidate and freeze the actual mutable values before execution."""
        from .configuration import ConfigurationService
        return ConfigurationService.capture_options(self)

    @classmethod
    def _load_path(cls, path: Path) -> "ConversionConfig":
        from .configuration import ConfigurationService
        return ConfigurationService.load_conversion_path(cls, path)

    @classmethod
    def load(cls, path: Path | None = None) -> "ConversionConfig":
        """Read one selected source; selected-source errors never fall back."""
        from .configuration import ConfigurationService
        return ConfigurationService.load_conversion(
            cls, path, package_root=Path(__file__).resolve().parents[1] if path is None else None,
        )

    @classmethod
    def from_dict(cls, data: dict) -> "ConversionConfig":
        """Adapt known JSON fields to the same typed constructor contract."""
        from .configuration import ConfigurationService
        return ConfigurationService.parse_conversion(cls, data)

    def merge_cli(
        self,
        *,
        target: str | None = None,
        output: str | None = None,
        recursive: bool | None = None,
        force: bool | None = None,
        resume: bool | None = None,
        max_retries: int | None = None,
        use_ai: bool | None = None,
        run_golden: bool | None = None,
        mode: str | None = None,
        deps_first: bool | None = None,
        top_callees: int | None = None,
    ) -> "ConversionConfig":
        """Validate a complete candidate, then commit it; None means no override."""
        from .configuration import ConfigurationService
        return ConfigurationService.merge_conversion(
            self, target=target, output=output, recursive=recursive, force=force,
            resume=resume, max_retries=max_retries, use_ai=use_ai,
            run_golden=run_golden, mode=mode, deps_first=deps_first,
            top_callees=top_callees,
        )

    def to_dict(self) -> dict:
        """Serialize the eleven settings without writing a configuration file."""
        return {
            "target": self.target.value,
            "output_dir": str(self.output_dir),
            "recursive": self.recursive,
            "force": self.force,
            "resume": self.resume,
            "max_retries": self.max_retries,
            "use_ai": self.use_ai,
            "run_golden": self.run_golden,
            "mode": self.mode.value,
            "deps_first": self.deps_first,
            "top_callees": self.top_callees,
        }
