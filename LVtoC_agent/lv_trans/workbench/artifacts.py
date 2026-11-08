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
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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


def _read_artifact(path: Path, *, preview_bytes: int = 0) -> Tuple[str, bytes, int]:
    """Hash the full stream and retain only the bounded preview prefix."""

    digest = hashlib.sha256()
    read = 0
    prefix = bytearray()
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
            if len(prefix) < preview_bytes:
                prefix.extend(chunk[:preview_bytes - len(prefix)])
    return digest.hexdigest(), bytes(prefix), read


def _sha256_file(path: Path) -> str:
    return _read_artifact(path)[0]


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
            "storage_state": self.manifest.get("_storage_state", "legacy"),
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

    def __init__(self, store: Any, *, publication_requests=None, diagnostic_history=(), storage=None) -> None:
        from ..delivery.diagnostic_history import DiagnosticHistoryBinding
        if (type(diagnostic_history) is not tuple or
                any(type(item) is not DiagnosticHistoryBinding for item in diagnostic_history)):
            raise TypeError('Explicit diagnostic history bindings required')
        self._store = store
        self.storage = storage
        self.publication_requests = publication_requests
        self._diagnostic_history = {(item.conversation_id, item.request_id): item
                                    for item in diagnostic_history}
        if len(self._diagnostic_history) != len(diagnostic_history):
            raise ValueError('Duplicate diagnostic history binding')
        self._event_owned_requests = set()

    def bind_publication(self, service):
        from ..delivery.publication import PublicationService
        if self.publication_requests is None or type(service) is not PublicationService:
            raise TypeError('Explicit root publication registry required')
        key = service.context.ledger.request_id
        previous = self.publication_requests.get(key)
        if previous is not None and previous is not service:
            raise ValueError('Publication request already bound')
        self.publication_requests[key] = service

    @staticmethod
    def _published_record(item):
        return ArtifactRecord(
            artifact_id=item['artifact_id'], request_id=item['request_id'],
            target=item['target'], kind='code' if Path(item['member']).suffix in {'.py', '.c', '.h'} else 'data',
            canonical_path=item['member'], manifest={'publication_ref': item['publication_ref']},
            evidence={'sha256': item['sha256']}, revision=item['revision'],
            created_at=item['published_at'], updated_at=item['published_at'])

    def _publication_for_artifact(self, artifact_id, request_id=None):
        if self.publication_requests is None:
            return None
        services = ((self.publication_requests.get(request_id),) if request_id is not None
                    else tuple(self.publication_requests.values()))
        for service in services:
            if service is None:
                continue
            try:
                service.artifact(artifact_id)
            except Exception as error:
                # An unrelated retired/fenced request cannot break this one.
                # With an explicit request binding, failure remains a refusal.
                if request_id is not None:
                    raise WorkbenchError(WorkbenchErrorCode.artifact_changed,
                                         '产物未通过当前发布检查') from error
                continue
            return service
        raise WorkbenchError(WorkbenchErrorCode.artifact_not_found, '产物未通过当前发布检查')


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

        if self.publication_requests is not None:
            raise WorkbenchError(WorkbenchErrorCode.forbidden, '发布模式不接受路径或 proof 登记')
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
        extra = {key: value for key, value in extra.items() if key not in ("storage_unit", "_storage_state")}
        if self.storage is not None:
            unit_id = self.storage.artifact_binding(resolved, request_id)
            if unit_id is not None:
                extra["storage_unit"] = unit_id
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

    def get(self, artifact_id: str, *, request_id=None) -> ArtifactRecord:
        service = self._publication_for_artifact(artifact_id, request_id)
        if service is not None:
            return self._published_record(service.artifact(artifact_id))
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
        if self.publication_requests is not None:
            service = self.publication_requests.get(request_id)
            return [] if service is None else [self._published_record(item)
                                               for item in service.list_artifacts()]
        rows = self._store.execute(
            lambda connection: connection.execute(
                "SELECT id, request_id, target, kind, backend_path,"
                " manifest_json, evidence_json, revision, created_at, updated_at"
                " FROM artifacts WHERE request_id = ? ORDER BY created_at, id",
                (request_id,),
            ).fetchall()
        )
        return [self._row_to_record(row) for row in rows]

    def run_diagnostics(self, request_id: str, *, conversation_id=None) -> Dict[str, Any]:
        """Only the bound concrete publication owner can provide observations."""
        from ..delivery.publication import PublicationService, PublicationError
        from ..delivery.runtime_store import RuntimeAuthorityError
        service = (self.publication_requests or {}).get(request_id)
        unavailable = dict(availability='unavailable', observed_at='', run_status='unknown',
            dependency_basis='unavailable', units=[], total_units=0, units_truncated=False,
            history_source='unavailable')
        if type(service) is PublicationService and service.context.ledger.request_id == request_id:
            try:
                return dict(service.diagnostic_snapshot(), history_source='current_owner')
            except (PublicationError, RuntimeAuthorityError, OSError):
                pass
        binding = self._diagnostic_history.get((conversation_id, request_id))
        if binding is not None:
            from ..delivery.diagnostic_history import read_diagnostic_history
            try:
                unavailable.update(read_diagnostic_history(binding, conversation_id, request_id))
            except (RuntimeAuthorityError, OSError, ValueError, KeyError, TypeError, RecursionError):
                # Historical failure never becomes current success or discloses paths.
                pass
        return unavailable

    # -- preview / reveal --------------------------------------------------------

    def preview(
        self, artifact_id: str, *, max_bytes: int = MAX_ARTIFACT_PREVIEW_BYTES, request_id=None
    ) -> ArtifactPreview:
        record = self.get(artifact_id) if request_id is None else self.get(artifact_id, request_id=request_id)
        with self._storage_lease(record):
            return self._preview(artifact_id, max_bytes=max_bytes, request_id=request_id)

    def _storage_lease(self, record: ArtifactRecord):
        unit_id = record.manifest.get("storage_unit")
        if unit_id is None or self.storage is None:
            return nullcontext()
        if self.storage.unit_for_path(Path(record.canonical_path)) != unit_id:
            raise WorkbenchError(WorkbenchErrorCode.artifact_changed, "产物存储绑定已改变")
        return self.storage.lease(unit_id)

    def set_retained(self, record: ArtifactRecord, *, retained: bool) -> None:
        if self.storage is None:
            return
        with self._storage_lease(record):
            unit_id = self.storage.artifact_binding(Path(record.canonical_path), record.request_id)
            if unit_id is None:
                return
            if retained:
                self.storage.retain(unit_id)
            else:
                self.storage.release(unit_id)

    def _preview(
        self, artifact_id: str, *, max_bytes: int = MAX_ARTIFACT_PREVIEW_BYTES, request_id=None
    ) -> ArtifactPreview:
        """Return a bounded prefix from the same bytes checked by the full hash."""

        service = self._publication_for_artifact(artifact_id, request_id)
        if service is not None:
            item, data = service.read_artifact(artifact_id)
            limit = min(int(max_bytes), MAX_ARTIFACT_PREVIEW_BYTES)
            if limit < 0:
                raise WorkbenchError(WorkbenchErrorCode.invalid_argument, '预览字节上限不能为负数')
            if Path(item['member']).suffix.lower() not in ARTIFACT_PREVIEW_EXTENSIONS:
                raise WorkbenchError(WorkbenchErrorCode.forbidden, '不支持该产物的文本预览')
            return ArtifactPreview(artifact_id, PurePath(item['member']).name,
                data[:limit].decode('utf-8', errors='replace'), len(data) > limit,
                len(data), item['sha256'], item['revision'])
        record = self.get(artifact_id)
        resolved = self._resolve_record_path(record)
        limit = min(int(max_bytes), MAX_ARTIFACT_PREVIEW_BYTES)
        if limit < 0:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "预览字节上限不能为负数"
            )
        fingerprint, blob, size = _read_artifact(resolved, preview_bytes=limit)
        self._check_fingerprint(record, fingerprint)
        if resolved.suffix.lower() not in ARTIFACT_PREVIEW_EXTENSIONS:
            raise WorkbenchError(
                WorkbenchErrorCode.forbidden,
                "首版 preview 只支持 {}".format(
                    sorted(ARTIFACT_PREVIEW_EXTENSIONS)
                ),
            )
        truncated = size > limit
        text = blob.decode("utf-8", errors="replace")
        return ArtifactPreview(
            artifact_id=record.artifact_id,
            display_name=PurePath(record.canonical_path).name,
            text=text,
            truncated=truncated,
            size_bytes=size,
            sha256=str(record.evidence.get("sha256", "")),
            revision=record.revision,
        )

    def reveal(self, artifact_id: str, adapter: Callable[[str], None], *, request_id=None) -> str:
        record = self.get(artifact_id) if request_id is None else self.get(artifact_id, request_id=request_id)
        with self._storage_lease(record):
            return self._reveal(artifact_id, adapter, request_id=request_id)

    def _reveal(self, artifact_id: str, adapter: Callable[[str], None], *, request_id=None) -> str:
        """打开所在目录：只指向已重验产物的父目录，经固定 adapter 调用。

        adapter 由装配方注入（D5 native 实现）；本服务不构造 shell 命令
        字符串，也不回传 file:// URL。
        """

        service = self._publication_for_artifact(artifact_id, request_id)
        if service is not None:
            return service.reveal_artifact(artifact_id, adapter)
        record = self.get(artifact_id)
        resolved = self._revalidate(record)
        directory = str(resolved.parent)
        adapter(directory)
        return directory

    # -- 内部 --------------------------------------------------------------------

    def _revalidate(self, record: ArtifactRecord) -> Path:
        """§8：reveal 前的完整重验；替换/漂移一律报 changed。"""

        resolved = self._resolve_record_path(record)
        self._check_fingerprint(record, _sha256_file(resolved))
        return resolved

    def _resolve_record_path(self, record: ArtifactRecord) -> Path:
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
        return resolved

    @staticmethod
    def _check_fingerprint(record: ArtifactRecord, fingerprint: str) -> None:
        if fingerprint != str(record.evidence.get("sha256", "")):
            raise WorkbenchError(
                WorkbenchErrorCode.artifact_changed,
                "产物文件内容已变化，需重新生成后查看",
                details={"artifact_id": record.artifact_id},
            )

    def _row_to_record(self, row: Sequence[Any]) -> ArtifactRecord:
        manifest = dict(json.loads(row[5]))
        canonical_path = str(row[4])
        if self.storage is not None and "storage_unit" in manifest:
            manifest["_storage_state"] = self.storage.state(manifest["storage_unit"])
            canonical_path = str(self.storage.resolve_history_path(Path(canonical_path)))
            if isinstance(manifest.get("output_root"), str):
                manifest["output_root"] = str(self.storage.resolve_history_path(Path(manifest["output_root"])))
        return ArtifactRecord(
            artifact_id=str(row[0]),
            request_id=str(row[1]),
            target=str(row[2]),
            kind=str(row[3]),
            canonical_path=canonical_path,
            manifest=manifest,
            evidence=dict(json.loads(row[6])),
            revision=int(row[7]),
            created_at=str(row[8]),
            updated_at=str(row[9]),
        )
