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
        sig = self._ir_to_signature(path, ir)
        self.subvi_signatures[key] = sig

    def merge_enum(self, enum_name: str, variants: dict[str, int]) -> str:
        """Guide §6.3 — union variants when new definition is a superset."""
        if enum_name not in self.enums:
            self.enums[enum_name] = dict(variants)
            return enum_name
        existing = self.enums[enum_name]
        if all(existing.get(k) == v for k, v in variants.items()):
            return enum_name
        if all(k in existing and existing[k] == v for k, v in variants.items()):
            merged = dict(existing)
            for k, v in variants.items():
                if k not in merged:
                    merged[k] = v
            self.enums[enum_name] = merged
            return enum_name
        return self.get_or_create_enum(enum_name, list(variants.keys()), list(variants.values()))

    def export_enums_py(self) -> str:
        lines: list[str] = []
        for enum_name, variants in sorted(self.enums.items()):
            lines.append(f"class {enum_name}:")
            for variant_name, value in variants.items():
                safe = (
                    variant_name.upper()
                    .replace(" ", "_")
                    .replace("(", "")
                    .replace(")", "")
                    .replace(":", "_")
                )
                safe = "".join(c if c.isalnum() or c == "_" else "_" for c in safe) or "VALUE"
                lines.append(f"    {safe} = {value}")
            lines.append("")
        return "\n".join(lines)

    def export_clusters_py(self) -> str:
        lines = [
            "from dataclasses import dataclass, field",
            "from typing import Any, Dict, List, Optional",
            "",
        ]
        for cluster_name, fields in sorted(self.clusters.items()):
            lines.append("@dataclass")
            lines.append(f"class {cluster_name}:")
            if not fields:
                lines.append("    pass")
            else:
                for field_name, field_type in fields.items():
                    py_type = self._type_name_to_python(field_type)
                    default = self._default_for_type_name(field_type)
                    safe_name = field_name.replace(" ", "_").replace("(", "").replace(")", "")
                    lines.append(f"    {safe_name}: {py_type} = {default}")
            lines.append("")
        return "\n".join(lines)

    def export_helpers_py(self) -> str:
        lines: list[str] = []
        for vi_path in sorted(self.helper_functions):
            lines.append(f"# 对应子VI: {vi_path}")
            lines.append(self.helper_functions[vi_path])
            lines.append("")
        return "\n".join(lines)

    def write_python_bundle(self, output_root: str | Path) -> Path:
        """Guide §5.5 step 2.7 — sdk/__init__.py + enums + dataclasses + helpers."""
        sdk_dir = Path(output_root) / "sdk"
        sdk_dir.mkdir(parents=True, exist_ok=True)
        (sdk_dir / "__init__.py").write_text('"""Shared SDK for converted LabVIEW VIs."""\n', encoding="utf-8")
        (sdk_dir / "enums.py").write_text(self.export_enums_py() or "pass\n", encoding="utf-8")
        (sdk_dir / "dataclasses.py").write_text(self.export_clusters_py() or "pass\n", encoding="utf-8")
        (sdk_dir / "helpers.py").write_text(self.export_helpers_py() or "pass\n", encoding="utf-8")
        self.save(sdk_dir)
        return sdk_dir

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
        helper_path = root / "helper_functions.py"
        if helper_path.exists():
            sdk.helper_functions["__bundle__"] = helper_path.read_text(encoding="utf-8")
        conv = root / "converted_functions"
        if conv.is_dir():
            for fp in conv.glob("*.json"):
                try:
                    ir = json.loads(fp.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                key = fp.stem.lower()
                sdk.converted_functions[key] = ir
        return sdk

    @staticmethod
    def _type_name_to_python(type_name: str) -> str:
        mapping = {
            "I32": "int",
            "I64": "int",
            "U16": "int",
            "F64": "float",
            "BOOL": "bool",
            "STRING": "str",
            "PATH": "str",
            "ARRAY": "list",
            "ANY": "Any",
        }
        return mapping.get((type_name or "ANY").upper(), "Any")

    @staticmethod
    def _default_for_type_name(type_name: str) -> str:
        mapping = {
            "I32": "0",
            "I64": "0",
            "U16": "0",
            "F64": "0.0",
            "BOOL": "False",
            "STRING": '""',
            "PATH": '""',
            "ARRAY": "field(default_factory=list)",
        }
        return mapping.get((type_name or "ANY").upper(), "None")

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
