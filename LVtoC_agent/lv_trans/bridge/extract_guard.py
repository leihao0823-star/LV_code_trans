"""Preflight / post-extract checks — abort current VI when source or deps are unusable."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..common.exceptions import (
    ExtractError,
    ExtractErrorCode,
    MissingDependencyError,
    ViBrokenError,
    ViNotFoundError,
)
from ..compat.advisor_cycle import parse_advisor_graph_cycle
from .extract_errors import classify_message

_PLACEHOLDER_VI = re.compile(r"(?:^|[/\\])x\.vi$", re.I)
_BROKEN_PSEUDO_MARKERS = (
    r"labview error",
    r"vi is broken",
    r"corrupt",
    r"bad\s+vi",
    r"cannot open",
    r"not executable",
)
_SUBVI_PATH_PATTERNS = (
    re.compile(r"""['"]([^'"]+\.vi)['"]""", re.IGNORECASE),
    re.compile(r"(?:SubVI|子VI|调用|Call|Reference)\s*[:：]\s*([^\s'\"]+\.vi)", re.IGNORECASE),
    re.compile(r"([A-Za-z]:[^\s'\"]+\.vi)", re.IGNORECASE),
)

# LabVIEW 安装目录下的库路径段：这些子VI是内置库（含 .llb 归档成员），
# 不属于用户项目、无需转换，缺失不应判 VI 失败。
_LV_LIBRARY_PATH_MARKERS = ("vi.lib", "resource", "user.lib", "instr.lib", ".llb")
# 无处不在的 LabVIEW 库 VI 裸名（多封装在 .llb 里，按裸名引用、磁盘无独立文件）。
# 缺失应降级而非失败。按需扩充。
_LV_LIBRARY_VI_NAMES = {
    "simple error handler.vi",
    "general error handler.vi",
    "clear errors.vi",
    "merge errors.vi",
    "traverse for gobjects.vi",
    "error cluster from error code.vi",
    "find first error.vi",
}


# GUID/UUID 命名的 VI：LabVIEW malleable VI 实例 / 类型特化 / 动态生成，
# 无独立磁盘文件，缺失不应判 VI 失败（NI Collections Set/Map 语料发现）。
_UUID_VI_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.vi$", re.I
)
# Express VI 自动生成的实例子VI：如 "Instance   2 36Saved   Basic Amplitude Measurements .vi"，
# 内嵌在 Express VI 配置里、无独立文件（NI Express VIs 语料发现）。
_EXPRESS_INSTANCE_RE = re.compile(r"^Instance\s+\d+\s+\d+Saved\b", re.I)


def is_labview_library_vi(raw: str) -> bool:
    """True 若引用的是不可解析的外部 VI：LabVIEW 内置库（vi.lib/.llb、已知库裸名）
    或 GUID 命名的 malleable/动态 VI 实例。这些缺失应降级而非失败。"""
    norm = raw.replace("\\", "/").lower()
    if any(marker in norm for marker in _LV_LIBRARY_PATH_MARKERS):
        return True
    name = Path(norm).name
    if name in _LV_LIBRARY_VI_NAMES:
        return True
    # 原始（未小写）名用于 Instance/UUID 匹配（正则已 IGNORECASE）
    raw_name = Path(raw.replace("\\", "/")).name
    if _UUID_VI_RE.match(name):
        return True
    return bool(_EXPRESS_INSTANCE_RE.match(raw_name))


@dataclass
class ExtractGuardResult:
    ok: bool
    error: ExtractError | None = None
    missing_deps: list[str] = field(default_factory=list)


def check_before_extract(vi_path: Path) -> ExtractGuardResult:
    """Ensure the target VI file exists before COM / parse."""
    vi_path = vi_path.resolve()
    if not vi_path.is_file():
        err = ViNotFoundError(f"VI file not found: {vi_path}", vi_path=str(vi_path))
        return ExtractGuardResult(ok=False, error=err)
    return ExtractGuardResult(ok=True)


def check_after_extract(
    vi_path: Path,
    pseudo: str,
    *,
    errors: list[str] | None = None,
    require_pseudo: bool = True,
) -> ExtractGuardResult:
    """
    Validate extraction output. Returns fatal error when the VI is broken,
    pseudo is empty, or referenced subVI files are missing on disk.
    """
    vi_path = vi_path.resolve()
    errors = errors or []

    for msg in errors:
        classified = classify_message(str(msg), vi_path=str(vi_path))
        if classified.code in (
            ExtractErrorCode.LV_1099,
            ExtractErrorCode.LV_PASSWORD,
            ExtractErrorCode.COM_DISCONNECTED,
            ExtractErrorCode.COM_TIMEOUT,
        ):
            return ExtractGuardResult(ok=False, error=classified)

    pseudo_stripped = (pseudo or "").strip()
    if require_pseudo and not pseudo_stripped:
        detail = "; ".join(errors) if errors else "empty pseudo-code"
        err = ViBrokenError(
            f"VI broken or not extractable ({vi_path.name}): {detail}",
            vi_path=str(vi_path),
        )
        return ExtractGuardResult(ok=False, error=err)

    # Advisor 的图循环错误仍含有可保真的节点标签和失败边界。下游把它表示为
    # AdvisorGraphCycle 并发射诚实 stub；由于没有 wire endpoint，绝不猜执行顺序。
    # 其他 error: 响应仍然是致命提取错误。
    if parse_advisor_graph_cycle(pseudo_stripped) is not None:
        return ExtractGuardResult(ok=True)

    if re.match(r"error\s*:", pseudo_stripped, re.IGNORECASE):
        err = ViBrokenError(
            f"vi_advisor returned an error instead of pseudo ({vi_path.name}): "
            f"{pseudo_stripped[:160]}",
            vi_path=str(vi_path),
        )
        return ExtractGuardResult(ok=False, error=err)

    lower = pseudo_stripped.lower()
    for pat in _BROKEN_PSEUDO_MARKERS:
        if re.search(pat, lower):
            err = ViBrokenError(
                f"VI appears broken in pseudo output: matched {pat!r}",
                vi_path=str(vi_path),
            )
            return ExtractGuardResult(ok=False, error=err)

    # 缺失子VI依赖：**降级而非失败**。文件在磁盘上找不到的子VI本就无法转换，
    # 失败整个调用方 VI 无意义——VI 本身可提取、大部分可转换，未解析调用交由
    # 下游发射未解析 stub（DEGRADED）。missing_deps 仍记录供报告/依赖排序。
    # （此前对任意找不到的子VI硬失败，导致 vi.lib/UUID/Express实例等一整类假失败；
    #  逐一列举命名模式不够根本，故改为一律降级。）
    missing = find_missing_subvi_paths(pseudo_stripped, anchor=vi_path)
    if missing:
        return ExtractGuardResult(ok=True, missing_deps=missing)

    if errors and not pseudo_stripped:
        classified = classify_message(errors[0], vi_path=str(vi_path))
        if classified.code == ExtractErrorCode.LV_EMPTY_RESULT:
            return ExtractGuardResult(ok=False, error=classified)

    return ExtractGuardResult(ok=True)


def find_missing_subvi_paths(pseudo: str, *, anchor: Path) -> list[str]:
    """Return subVI paths referenced in diagram pseudo that do not exist."""
    missing: list[str] = []
    seen: set[str] = set()
    for raw in _extract_vi_paths_local(pseudo or ""):
        key = raw.replace("\\", "/").lower()
        if key in seen:
            continue
        seen.add(key)
        if _PLACEHOLDER_VI.search(raw.replace("\\", "/")):
            continue
        # LabVIEW 内置库 VI（vi.lib/.llb 等）不是项目依赖，缺失不阻断转换——
        # 调用会以未解析 stub 降级发射，而非整个 VI 失败（NI examples 语料发现）。
        if is_labview_library_vi(raw):
            continue
        if _resolve_subvi_path(raw, anchor) is None:
            missing.append(raw)
    return missing


def _resolve_subvi_path(raw: str, anchor: Path) -> Path | None:
    raw = raw.strip().strip("'\"")
    candidate = Path(raw)
    if candidate.is_file():
        return candidate.resolve()
    by_name = anchor.parent / candidate.name
    if by_name.is_file():
        return by_name.resolve()
    if not candidate.is_absolute():
        rel = anchor.parent / candidate
        if rel.is_file():
            return rel.resolve()
    return None


def _extract_vi_paths_local(text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for pat in _SUBVI_PATH_PATTERNS:
        for m in pat.finditer(text):
            p = m.group(1).replace("\\", "/")
            if p.lower() not in seen:
                seen.add(p.lower())
                paths.append(p)
    return paths
