"""Artifact 服务：run 产物注册与 preview/reveal 的每次重验（设计 §8）。

artifact 只能由本次已授权运行的真实产物显式注册产生，绑定 run、output
root、target、类型与 manifest；模型输出的 Markdown 路径不自动登记。
preview/reveal 每次调用重新校验 canonical path、根目录 containment、
reparse/替换（指纹比对）、扩展名与存在性——文件被替换时报告 changed，
不用旧 proof 显示新内容已验证。浏览器侧只拿到 ID/标签 DTO，不拿绝对
路径或 file:// URL。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, List, Optional, Sequence

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import (
    ARTIFACT_PREVIEW_EXTENSIONS,
    MAX_ARTIFACT_HASH_BYTES,
    MAX_ARTIFACT_MANIFEST_BYTES,
    MAX_ARTIFACT_PREVIEW_BYTES,
    looks_like_credential_field,
    new_id,
    utc_now_iso,
)

ARTIFACT_KINDS = frozenset({"code", "report", "manifest", "data"})
ARTIFACT_TARGETS = frozenset({"", "python", "c"})
MAX_KIND_LENGTH = 32


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    read = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            read += len(chunk)
            if read > MAX_ARTIFACT_HASH_BYTES:
                raise WorkbenchError(
                    WorkbenchErrorCode.request_too_large,
                    "产物文件过大，无法计算校验指纹",
                    details={"size": read},
                )
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(candidate: Path, root: Path) -> bool:
    """Canonical containment：大小写不敏感的前缀比较（Windows 语义）。"""

    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        pass
    left = candidate.as_posix().lower().rstrip("/")
    right = root.as_posix().lower().rstrip("/") + "/"
    return left.startswith(right)


def _resolve_existing(path: str, *, kind: str) -> Path:
    if not isinstance(path, str) or not path:
        raise WorkbenchError(
            WorkbenchErrorCode.path_invalid, "路径必须是非空字符串"
        )
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise WorkbenchError(
            WorkbenchErrorCode.path_invalid,
            "产物路径不可用（不存在或不可访问）",
        )
    if kind == "file" and not resolved.is_file():
        raise WorkbenchError(
            WorkbenchErrorCode.path_invalid, "产物路径不是文件"
        )
    if kind == "folder" and not resolved.is_dir():
        raise WorkbenchError(
            WorkbenchErrorCode.path_invalid, "产物路径不是目录"
        )
    return resolved


def _dump_json(data: Any) -> str:
    return json.dumps(
        data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


@dataclass(frozen=True)
class ArtifactRecord:
    """服务端记录；to_dto() 才是给浏览器的内容（无绝对路径）。"""

    artifact_id: str
    request_id: str
    target: str
    kind: str
    canonical_path: str
    manifest: Dict[str, Any]
    evidence: Dict[str, Any]
    revision: int
    created_at: str
    updated_at: str

    def to_dto(self) -> Dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "request_id": self.request_id,
            "target": self.target,
            "kind": self.kind,
            "display_name": PurePath(self.canonical_path).name,
            "revision": self.revision,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ArtifactPreview:
    artifact_id: str
    display_name: str
    text: str
    truncated: bool
    size_bytes: int
    sha256: str
    revision: int

    def to_dto(self) -> Dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "display_name": self.display_name,
            "text": self.text,
            "truncated": self.truncated,
            "size_bytes": self.size_bytes,
            "revision": self.revision,
        }


class ArtifactService:
    """注册 + 重验的产物服务；存储走 D1 artifacts 表（schema v1）。"""

    def __init__(self, store: Any) -> None:
        self._store = store

    # -- 注册 ------------------------------------------------------------------

    def register(
        self,
        request_id: str,
        *,
        output_root: str,
        backend_path: str,
        target: str,
        kind: str,
        manifest: Optional[Dict[str, Any]] = None,
    ) -> ArtifactRecord:
        """注册本次 run 的真实产物；output root 进 manifest 形成绑定。"""

        if kind not in ARTIFACT_KINDS:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "artifact kind 必须是 {}".format(sorted(ARTIFACT_KINDS)),
                details={"kind": str(kind)},
            )
        if target not in ARTIFACT_TARGETS:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "artifact target 必须是 python/c/空",
                details={"target": str(target)},
            )
        extra = manifest if isinstance(manifest, dict) else {}
        for key in extra:
            if looks_like_credential_field(str(key)):
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument,
                    "manifest 含疑似凭据字段 {}".format(key),
                    details={"field": str(key)},
                )
        root = _resolve_existing(output_root, kind="folder")
        resolved = _resolve_existing(backend_path, kind="file")
        if not _is_within(resolved, root):
            raise WorkbenchError(
                WorkbenchErrorCode.path_invalid,
                "产物路径不在声明的 output root 内",
            )
        if resolved.suffix.lower() not in ARTIFACT_PREVIEW_EXTENSIONS and (
            kind == "code" or kind == "report"
        ):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "该类型的产物扩展名不在允许集合内",
                details={"suffix": resolved.suffix.lower()},
            )
        fingerprint = _sha256_file(resolved)
        record = ArtifactRecord(
            artifact_id=new_id(),
            request_id=request_id,
            target=target,
            kind=kind,
            canonical_path=str(resolved),
            manifest={
                "output_root": str(root),
                **{str(key): extra[key] for key in sorted(extra)},
            },
            evidence={"sha256": fingerprint, "size": resolved.stat().st_size},
            revision=1,
            created_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
        encoded = _dump_json(record.manifest)
        if len(encoded.encode("utf-8")) > MAX_ARTIFACT_MANIFEST_BYTES:
            raise WorkbenchError(
                WorkbenchErrorCode.request_too_large, "artifact manifest 过大"
            )

        def _op(connection: sqlite3.Connection) -> None:
            row = connection.execute(
                "SELECT 1 FROM runs WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise WorkbenchError(
                    WorkbenchErrorCode.run_not_found,
                    "run 不存在，不能注册产物",
                    details={"request_id": request_id},
                )
            connection.execute(
                "INSERT INTO artifacts (id, request_id, target, kind,"
                " backend_path, manifest_json, evidence_json, revision,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.artifact_id,
                    request_id,
                    target,
                    kind,
                    record.canonical_path,
                    encoded,
                    _dump_json(record.evidence),
                    record.revision,
                    record.created_at,
                    record.updated_at,
                ),
            )

        self._store.transaction(_op)
        return record

    # -- 查询 ------------------------------------------------------------------

    def get(self, artifact_id: str) -> ArtifactRecord:
        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT id, request_id, target, kind, backend_path,"
                " manifest_json, evidence_json, revision, created_at, updated_at"
                " FROM artifacts WHERE id = ?",
                (artifact_id,),
            ).fetchone()
        )
        if row is None:
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_not_found,
                "artifact 不存在",
                details={"artifact_id": artifact_id},
            )
        return self._row_to_record(row)

    def list_for_run(self, request_id: str) -> List[ArtifactRecord]:
        rows = self._store.execute(
            lambda connection: connection.execute(
                "SELECT id, request_id, target, kind, backend_path,"
                " manifest_json, evidence_json, revision, created_at, updated_at"
                " FROM artifacts WHERE request_id = ? ORDER BY created_at, id",
                (request_id,),
            ).fetchall()
        )
        return [self._row_to_record(row) for row in rows]

    # -- preview / reveal --------------------------------------------------------

    def preview(
        self, artifact_id: str, *, max_bytes: int = MAX_ARTIFACT_PREVIEW_BYTES
    ) -> ArtifactPreview:
        """有界文本预览；每次重验 containment/reparse/替换/扩展名。"""

        record = self.get(artifact_id)
        resolved = self._revalidate(record)
        if resolved.suffix.lower() not in ARTIFACT_PREVIEW_EXTENSIONS:
            raise WorkbenchError(
                WorkbenchErrorCode.forbidden,
                "首版 preview 只支持 {}".format(
                    sorted(ARTIFACT_PREVIEW_EXTENSIONS)
                ),
            )
        size = resolved.stat().st_size
        limit = min(int(max_bytes), MAX_ARTIFACT_PREVIEW_BYTES)
        with resolved.open("rb") as handle:
            blob = handle.read(limit + 1)
        truncated = len(blob) > limit
        text = blob[:limit].decode("utf-8", errors="replace")
        return ArtifactPreview(
            artifact_id=record.artifact_id,
            display_name=PurePath(record.canonical_path).name,
            text=text,
            truncated=truncated,
            size_bytes=size,
            sha256=str(record.evidence.get("sha256", "")),
            revision=record.revision,
        )

    def reveal(self, artifact_id: str, adapter: Callable[[str], None]) -> str:
        """打开所在目录：只指向已重验产物的父目录，经固定 adapter 调用。

        adapter 由装配方注入（D5 native 实现）；本服务不构造 shell 命令
        字符串，也不回传 file:// URL。
        """

        record = self.get(artifact_id)
        resolved = self._revalidate(record)
        directory = str(resolved.parent)
        adapter(directory)
        return directory

    # -- 内部 --------------------------------------------------------------------

    def _revalidate(self, record: ArtifactRecord) -> Path:
        """§8：preview/reveal 前的完整重验；替换/漂移一律报 changed。"""

        root_text = str(record.manifest.get("output_root", ""))
        if not root_text:
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_changed,
                "artifact 缺少 output root 绑定",
                details={"artifact_id": record.artifact_id},
            )
        resolved = _resolve_existing(record.canonical_path, kind="file")
        root = _resolve_existing(root_text, kind="folder")
        if not _is_within(resolved, root):
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_changed,
                "产物路径已移出 output root（疑似 reparse/替换）",
                details={"artifact_id": record.artifact_id},
            )
        if str(resolved) != record.canonical_path:
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_changed,
                "产物路径解析结果与注册时不一致（疑似 reparse/替换）",
                details={"artifact_id": record.artifact_id},
            )
        fingerprint = _sha256_file(resolved)
        if fingerprint != str(record.evidence.get("sha256", "")):
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_changed,
                "产物文件内容已变化，需重新生成后查看",
                details={"artifact_id": record.artifact_id},
            )
        return resolved

    @staticmethod
    def _row_to_record(row: Sequence[Any]) -> ArtifactRecord:
        return ArtifactRecord(
            artifact_id=str(row[0]),
            request_id=str(row[1]),
            target=str(row[2]),
            kind=str(row[3]),
            canonical_path=str(row[4]),
            manifest=dict(json.loads(row[5])),
            evidence=dict(json.loads(row[6])),
            revision=int(row[7]),
            created_at=str(row[8]),
            updated_at=str(row[9]),
        )
