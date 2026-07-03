"""SDKLibrary skeleton — signatures, enums, clusters, converted IR cache."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ParamSignature:
    name: str
    label: str = ""
    type_name: str = "ANY"
    default_value: Any = None
    is_indicator: bool = False


@dataclass
class SubVISignature:
    path: str
    description: str = ""
    params: list[ParamSignature] = field(default_factory=list)
    returns: list[ParamSignature] = field(default_factory=list)
    enums: dict[str, dict[str, int]] = field(default_factory=dict)
    clusters: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class SDKLibrary:
    """阶段2核心：子VI签名与已转换VI复用（指南 §3.6）。"""

    subvi_signatures: dict[str, SubVISignature] = field(default_factory=dict)
    enums: dict[str, dict[str, int]] = field(default_factory=dict)
    clusters: dict[str, dict[str, str]] = field(default_factory=dict)
    helper_functions: dict[str, str] = field(default_factory=dict)
    converted_functions: dict[str, dict[str, Any]] = field(default_factory=dict)
    converted_python: dict[str, str] = field(default_factory=dict)

    def get_subvi_signature(self, path: str) -> SubVISignature | None:
        key = str(Path(path).resolve()).lower()
        for k, sig in self.subvi_signatures.items():
            if k.lower() == key or Path(k).stem.lower() == Path(path).stem.lower():
                return sig
        ir = self.converted_functions.get(key) or self.converted_functions.get(path)
        if ir:
            return self._ir_to_signature(path, ir)
        return None

    def get_or_create_enum(self, label: str, names: list[str], values: list[int]) -> str:
        variants = dict(zip(names, values))
        for name, existing in self.enums.items():
            if existing == variants:
                return name
        enum_name = self._sanitize(label) or "Enum"
        base = enum_name
        i = 2
        while enum_name in self.enums:
            enum_name = f"{base}_{i}"
            i += 1
        self.enums[enum_name] = variants
        return enum_name

    def get_or_create_cluster(self, label: str, fields: dict[str, str]) -> str:
        for name, existing in self.clusters.items():
            if existing == fields:
                return name
        cluster_name = self._sanitize(label) or "Cluster"
        base = cluster_name
        i = 2
        while cluster_name in self.clusters:
            cluster_name = f"{base}_{i}"
            i += 1
        self.clusters[cluster_name] = dict(fields)
        return cluster_name

    def add_converted_vi(self, path: str, ir: dict[str, Any], code: str) -> None:
        key = str(Path(path).resolve()).lower()
        self.converted_functions[key] = ir
        self.converted_python[key] = code

    def save(self, directory: str | Path) -> None:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        (root / "subvi_signatures.json").write_text(
            json.dumps({k: asdict(v) for k, v in self.subvi_signatures.items()}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (root / "enums.json").write_text(json.dumps(self.enums, ensure_ascii=False, indent=2), encoding="utf-8")
        (root / "clusters.json").write_text(json.dumps(self.clusters, ensure_ascii=False, indent=2), encoding="utf-8")
        if self.helper_functions:
            lines = [self.helper_functions[k] for k in sorted(self.helper_functions)]
            (root / "helper_functions.py").write_text("\n\n".join(lines) + "\n", encoding="utf-8")
        conv = root / "converted_functions"
        conv.mkdir(exist_ok=True)
        for k, ir in self.converted_functions.items():
            stem = Path(k).stem.replace(" ", "_")
            (conv / f"{stem}.json").write_text(json.dumps(ir, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, directory: str | Path) -> "SDKLibrary":
        root = Path(directory)
        sdk = cls()
        sig_path = root / "subvi_signatures.json"
        if sig_path.exists():
            data = json.loads(sig_path.read_text(encoding="utf-8"))
            for k, v in data.items():
                sdk.subvi_signatures[k] = SubVISignature(
                    path=v.get("path", k),
                    description=v.get("description", ""),
                    params=[ParamSignature(**p) for p in v.get("params", [])],
                    returns=[ParamSignature(**p) for p in v.get("returns", [])],
                    enums=v.get("enums", {}),
                    clusters=v.get("clusters", {}),
                )
        if (root / "enums.json").exists():
            sdk.enums = json.loads((root / "enums.json").read_text(encoding="utf-8"))
        if (root / "clusters.json").exists():
            sdk.clusters = json.loads((root / "clusters.json").read_text(encoding="utf-8"))
        return sdk

    @staticmethod
    def _sanitize(label: str) -> str:
        import re

        s = re.sub(r"[^a-zA-Z0-9]+", "_", (label or "").strip()).strip("_")
        return s[:64]

    @staticmethod
    def _ir_to_signature(path: str, ir: dict[str, Any]) -> SubVISignature:
        params = [ParamSignature(name=p.get("name", ""), type_name=p.get("type", "ANY")) for p in ir.get("params", [])]
        returns = [ParamSignature(name=r.get("name", ""), is_indicator=True) for r in ir.get("returns", [])]
        return SubVISignature(path=path, params=params, returns=returns)
