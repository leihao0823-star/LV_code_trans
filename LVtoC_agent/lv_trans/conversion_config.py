"""Conversion run configuration (target language python|c, output, batch options).

加载优先级：显式 path → cwd config/conversion.json → 包内 config → 环境变量默认值。
CLI merge 在加载后覆盖同名字段，不写回磁盘。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .bridge.agent import TargetLanguage
from .lowering.mode import ConversionMode


@dataclass
class ConversionConfig:
    """User-facing conversion settings."""

    target: TargetLanguage = TargetLanguage.PYTHON
    output_dir: Path = Path("output")
    recursive: bool = True
    force: bool = False  # True 时忽略 registry，强制重转
    resume: bool = False  # 断点续跑：跳过 registry 中仍新鲜的条目
    max_retries: int = 3
    use_ai: bool = True  # AI 辅助修复 / 补全开关
    run_golden: bool = False  # 是否跑 golden 对比
    mode: ConversionMode = ConversionMode.DEV
    deps_first: bool = False  # 依赖优先：先转被调用最多的叶子 VI
    top_callees: int = 20  # deps_first 时取调用频次 Top-N

    @classmethod
    def load(cls, path: Path | None = None) -> "ConversionConfig":
        """从 JSON 或环境变量构造配置；无文件时返回带环境覆盖的默认值。"""
        pkg_root = Path(__file__).resolve().parents[1]
        candidates = [
            path,
            Path("config/conversion.json"),
            pkg_root / "config" / "conversion.json",
        ]
        for p in candidates:
            if p and p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                return cls.from_dict(data)
        target_env = os.environ.get("LV_TRANS_TARGET", "").lower()
        cfg = cls()
        if target_env in ("python", "c"):
            cfg.target = TargetLanguage(target_env)
        if os.environ.get("LV_TRANS_OUTPUT"):
            cfg.output_dir = Path(os.environ["LV_TRANS_OUTPUT"])
        mode_env = os.environ.get("LV_TRANS_MODE")
        if mode_env:
            cfg.mode = ConversionMode.parse(mode_env)
        return cfg

    @classmethod
    def from_dict(cls, data: dict) -> "ConversionConfig":
        target_raw = str(data.get("target", "python")).lower()
        target = TargetLanguage(target_raw if target_raw in ("python", "c") else "python")
        return cls(
            target=target,
            output_dir=Path(data.get("output_dir", "output")),
            recursive=bool(data.get("recursive", True)),
            force=bool(data.get("force", False)),
            resume=bool(data.get("resume", False)),
            max_retries=int(data.get("max_retries", 3)),
            use_ai=bool(data.get("use_ai", True)),
            run_golden=bool(data.get("run_golden", False)),
            mode=ConversionMode.parse(data.get("mode")),
            deps_first=bool(data.get("deps_first", False)),
            top_callees=int(data.get("top_callees", 20)),
        )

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
        """就地合并 CLI 非空参数；返回 self 便于链式调用。"""
        if target is not None:
            self.target = TargetLanguage(target)
        if output is not None:
            self.output_dir = Path(output)
        if recursive is not None:
            self.recursive = recursive
        if force is not None:
            self.force = force
        if resume is not None:
            self.resume = resume
        if max_retries is not None:
            self.max_retries = max_retries
        if use_ai is not None:
            self.use_ai = use_ai
        if run_golden is not None:
            self.run_golden = run_golden
        if mode is not None:
            self.mode = ConversionMode.parse(mode)
        if deps_first is not None:
            self.deps_first = deps_first
        if top_callees is not None:
            self.top_callees = top_callees
        return self

    def to_dict(self) -> dict:
        """序列化为可写入 conversion.json 的字典。"""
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
