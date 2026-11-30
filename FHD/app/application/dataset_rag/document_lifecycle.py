"""Versioned document ingestion, removal, comparison, and rollback."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from difflib import unified_diff
from typing import Any

from app.application.dataset_rag.access_policy import (
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _ensure_dataset_permission,
    _ensure_tenant_allowed,
    _resolve_tenant_for_access,
)
from app.application.dataset_rag.chunk_context import section_metadata
from app.application.dataset_rag.document_acl import (
    ACL_METADATA_KEY,
    document_visible_to,
    normalize_document_acl,
)
from app.application.dataset_rag.document_parser import DocumentParser
from app.application.dataset_rag.models import (
    DatasetAccessContext,
    DatasetDocument,
    _clean_key,
    _DatasetState,
    _dict_to_retrieved_chunk,
    _document_from_dict,
    _document_text_locked,
    _resolve_document_for_version,
    _resolve_document_version,
    _stable_document_id,
    _utc_now_iso,
)
from app.application.dataset_rag.repository import DatasetRepository
from app.application.dataset_rag.vector_index import VectorIndexService, _embedding_metadata
from app.infrastructure.rag import RetrievedChunk
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.security.safe_download_path import UnsafeDownloadPathError

_DATASET_DOWNLOAD_ERRORS = RECOVERABLE_ERRORS + (UnsafeDownloadPathError,)


def agent_ingest_read_repository() -> DatasetRepository:
    """Resolve the existing store without starting its writer or recovery workers."""
    from app.application import dataset_rag_app_service as service_module

    service = service_module._dataset_rag_app_service
    return (
        service._repository
        if service is not None
        else DatasetRepository(
            service_module._default_storage_path(), prepare_loaded_state=lambda state: None
        )
    )


def _snapshot_document(snapshot: dict[str, Any], document_id: str) -> tuple[dict, list[dict]]:
    document = snapshot.get("documents", {}).get(document_id)
    chunks = snapshot.get("chunks")
    if (
        not isinstance(document, dict)
        or document.get("document_id") != document_id
        or type(document.get("version")) is not int
        or document["version"] < 1
        or not isinstance(chunks, list)
        or any(
            not isinstance(chunk, dict) or not isinstance(chunk.get("metadata"), dict)
            for chunk in chunks
        )
    ):
        raise ValueError("document snapshot unavailable")
    return document, [
        chunk for chunk in chunks if chunk["metadata"].get("document_id") == document_id
    ]


def capture_agent_rollback(step, context: dict[str, Any]) -> dict[str, Any]:
    """Freeze the existing target version before the rollback can create a new one."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    try:
        access = agent_dataset_access_context(context)
        dataset_id = _clean_key(str(step.params.get("dataset_id") or ""), default="default")
        if _ensure_dataset_permission(access, DATASET_READ_PERMISSION, dataset_id=dataset_id):
            return {}
        snapshot = agent_ingest_read_repository().read_committed_dataset(dataset_id)
        if snapshot is None:
            return {}
        state = _DatasetState(
            dataset_id,
            documents={
                key: _document_from_dict(value)
                for key, value in snapshot["documents"].items()
                if isinstance(value, dict)
                and value.get("tenant_id") == access.tenant_id
                and value.get("source") == str(step.params.get("source") or "").strip()
            },
        )
        target = _resolve_document_for_version(
            state,
            source=str(step.params.get("source") or "").strip(),
            tenant_id=access.tenant_id,
            version=step.params.get("target_version"),
        )
        if target is None or not document_visible_to(target.metadata, access):
            return {}
        document, chunks = _snapshot_document(snapshot, target.document_id)
        if len(chunks) != target.chunk_count or any(
            chunk["metadata"].get("tenant_id") != access.tenant_id
            or type(chunk["metadata"].get("document_version")) is not int
            or chunk["metadata"].get("document_version") != target.version
            or not document_visible_to(chunk["metadata"], access)
            for chunk in chunks
        ):
            return {}
        return {
            "document_id": target.document_id,
            "version": target.version,
            "document_sha256": canonical_hash(document),
            "chunks_sha256": canonical_hash(chunks),
        }
    except RECOVERABLE_ERRORS:
        return {}


def document_content_mismatch(
    document: dict[str, Any],
    chunks: list[dict[str, Any]],
    *,
    text: str,
    access: DatasetAccessContext,
    dataset_id: str,
) -> str | None:
    """Check one committed document and its chunks against normalized source text.

    Callers retain authorization, receipt and source binding. This shared check
    only reads the supplied snapshot; ``chunks`` must belong to this document.
    """
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    tenant = access.tenant_id
    metadata = document.get("metadata")
    if (
        not tenant
        or document.get("tenant_id") != tenant
        or not isinstance(metadata, dict)
        or metadata.get("tenant_id") != tenant
        or metadata.get("document_content_hash") != digest
        or document.get("parser") != "inline_text"
        or document.get("text_length") != len(text)
        or type(document.get("version")) is not int
        or document["version"] < 1
        or type(metadata.get("document_version")) is not int
        or metadata.get("document_version") != document["version"]
        or type(document.get("chunk_count")) is not int
        or document["chunk_count"] < 1
        or not document_visible_to(metadata, access)
    ):
        return "result_document_mismatch"
    if len(chunks) != document["chunk_count"] or any(
        not isinstance(chunk, dict)
        or not isinstance(chunk.get("metadata"), dict)
        or type(chunk.get("char_start")) is not int
        or type(chunk.get("char_end")) is not int
        for chunk in chunks
    ):
        return "result_document_chunks_changed"
    coverage = 0
    for chunk in sorted(chunks, key=lambda chunk: chunk["char_start"]):
        start, end, chunk_meta = chunk["char_start"], chunk["char_end"], chunk["metadata"]
        if (
            not (0 <= start < end <= len(text))
            or (start > coverage and text[coverage:start].strip())
            or str(chunk.get("text") or "").strip() != text[start:end].strip()
            or chunk.get("source") != document.get("source")
            or chunk.get("source_url") != document.get("source")
            or chunk_meta.get("document_id") != document.get("document_id")
            or chunk_meta.get("dataset_id") != dataset_id
            or chunk_meta.get("tenant_id") != tenant
            or type(chunk_meta.get("document_version")) is not int
            or chunk_meta.get("document_version") != document["version"]
            or chunk_meta.get("version_label") != document.get("version_label")
            or chunk_meta.get("document_content_hash") != digest
            or not document_visible_to(chunk_meta, access)
        ):
            return "result_document_chunks_changed"
        coverage = max(coverage, end)
    return "result_document_chunks_changed" if text[coverage:].strip() else None


def verify_agent_document(
    step, call, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Read the approved inline document and chunks, never rerun ingestion or indexing."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.tool_permission import (
        _fingerprint,
        _reread_claim,
        idempotency_scope_key,
    )
    from app.application.agent_orchestrator.verification_readback import _report
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    source = "dataset_document_store"
    access = agent_dataset_access_context(context)
    dataset_id = _clean_key(str(step.params.get("dataset_id") or ""), default="default")
    if _ensure_dataset_permission(access, DATASET_READ_PERMISSION, dataset_id=dataset_id):
        return _report("inconclusive", "result_read_permission_unavailable", source)
    rollback = step.action == "rollback_version"
    text = str(step.params.get("text") or "").strip()
    if (not rollback and not text) or step.params.get("file_path"):
        return _report("inconclusive", "result_source_verification_unavailable", source)
    key = idempotency_scope_key(context, step.tool_id, step.action, step.params)
    receipt = _reread_claim(key, durable_read_only=True)
    if receipt is None or receipt.get("inflight") or not isinstance(receipt.get("output"), dict):
        return _report("inconclusive", "result_receipt_unavailable", source)
    if receipt.get("fingerprint") != _fingerprint(step.params, context) or canonical_hash(
        receipt["output"]
    ) != canonical_hash(output):
        return _report("failed", "result_receipt_mismatch", source)
    repository = agent_ingest_read_repository()
    if canonical_hash(str(repository.storage_path)) != (
        call.metadata.get("verification_contract") or {}
    ).get("dataset_store_sha256"):
        return _report("failed", "result_scope_mismatch", source)
    snapshot = repository.read_committed_dataset(dataset_id)
    returned = output.get("document")
    if (
        snapshot is None
        or not isinstance(snapshot.get("documents"), dict)
        or not isinstance(snapshot.get("chunks"), list)
        or not isinstance(returned, dict)
        or not isinstance(returned.get("document_id"), str)
    ):
        return _report("inconclusive", "result_document_unavailable", source)
    target_evidence = {}
    if rollback:
        baseline = (call.metadata.get("verification_contract") or {}).get("rollback_target") or {}
        target_id = str(baseline.get("document_id") or "")
        if not target_id:
            return _report("inconclusive", "result_document_baseline_unavailable", source)
        target, target_chunks = _snapshot_document(snapshot, target_id)
        if (
            canonical_hash(target) != baseline.get("document_sha256")
            or canonical_hash(target_chunks) != baseline.get("chunks_sha256")
            or output.get("rolled_back_from") != target
            or target.get("tenant_id") != access.tenant_id
            or target.get("version") != baseline.get("version")
            or not document_visible_to(target.get("metadata"), access)
        ):
            return _report("failed", "result_rollback_target_changed", source)
        state = _DatasetState(
            dataset_id, chunks=[_dict_to_retrieved_chunk(chunk) for chunk in target_chunks]
        )
        text = _document_text_locked(state, target_id).strip()
        target_evidence = {
            "target_document_id": target_id,
            "target_version": baseline["version"],
            "target_document_sha256": baseline["document_sha256"],
        }
    document_id = returned["document_id"]
    document = snapshot["documents"].get(document_id)
    if not isinstance(document, dict) or canonical_hash(document) != canonical_hash(returned):
        return _report("failed", "result_document_changed", source)
    metadata = document.get("metadata")
    if rollback and (
        not isinstance(metadata, dict)
        or metadata.get("rollback") is not True
        or metadata.get("rollback_from_document_id") != target_evidence["target_document_id"]
        or metadata.get("rollback_from_version") != target_evidence["target_version"]
        or document_id == target_evidence["target_document_id"]
        or type(document.get("version")) is not int
        or document["version"] <= target_evidence["target_version"]
    ):
        return _report("failed", "result_rollback_mismatch", source)
    tenant = str(context.get("tenant_id") or "")
    if (
        not tenant
        or document.get("tenant_id") != tenant
        or output.get("dataset_id") != dataset_id
        or document.get("document_id") != document_id
        or output.get("chunk_count") != document.get("chunk_count")
        or (step.params.get("document_id") and step.params["document_id"] != document_id)
    ):
        return _report("failed", "result_document_mismatch", source)
    chunks = snapshot["chunks"]
    if any(
        not isinstance(chunk, dict) or not isinstance(chunk.get("metadata"), dict)
        for chunk in chunks
    ):
        return _report("inconclusive", "result_document_unavailable", source)
    chunks = [chunk for chunk in chunks if chunk["metadata"].get("document_id") == document_id]
    mismatch = document_content_mismatch(
        document, chunks, text=text, access=access, dataset_id=dataset_id
    )
    if mismatch:
        return _report("failed", mismatch, source)
    if (
        step.params.get("version")
        and document["version"]
        != _resolve_document_version(
            _DatasetState(dataset_id),
            source=document["source"],
            tenant_id=tenant,
            requested=step.params["version"],
        )
    ) or (
        not output.get("duplicate")
        and document.get("source") != (str(step.params.get("source") or "").strip() or "inline")
    ):
        return _report("failed", "result_document_mismatch", source)
    return _report(
        "verified",
        "result_document_verified",
        source,
        dataset_id=dataset_id,
        document_id=document_id,
        tenant_id=tenant,
        actor_id=access.actor_id,
        document_version=document["version"],
        text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        chunk_count=len(chunks),
        chunks_sha256=canonical_hash(chunks),
        receipt_sha256=canonical_hash(receipt["output"]),
        scope="current_rollback_document_storage"
        if rollback
        else "current_inline_document_storage",
        vector_index_verified=False,
        **target_evidence,
    )


class DocumentLifecycle:
    """Apply document writes and version changes to the current repository snapshot."""

    def __init__(
        self,
        *,
        repository: DatasetRepository,
        parser: DocumentParser,
        vector: VectorIndexService,
        renumber: Callable[[_DatasetState], None],
    ) -> None:
        self._repository = repository
        self._parser = parser
        self._vector = vector
        self._renumber_chunks = renumber

    def ingest_document(
        self,
        *,
        dataset_id: str,
        source: str = "",
        text: str = "",
        file_path: str = "",
        document_id: str = "",
        chunk_strategy: str = "semantic",
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        metadata: dict[str, Any] | None = None,
        tenant_id: str = "",
        version: int | str | None = None,
        version_label: str = "",
        idempotency_key: str = "",
        expected_source_version: int | None = None,
        expected_document_snapshot: dict[str, Any] | None = None,
        source_write_guard: Callable[[], None] | None = None,
        allow_duplicate: bool = False,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")

        def document_output(document: DatasetDocument, **extra: Any) -> dict[str, Any]:
            return {
                "success": True,
                "dataset_id": dataset_key,
                "document": document.to_dict(),
                "chunk_count": document.chunk_count,
                **extra,
            }

        requested_document_id = document_id.strip()
        auto_version = version is None or str(version).strip() == ""
        source_label = source.strip() or file_path.strip() or "inline"
        base_metadata = dict(metadata or {})
        try:
            normalized_acl = normalize_document_acl(base_metadata.get(ACL_METADATA_KEY))
        except ValueError as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": str(exc),
                "error_code": "dataset_ingest_failed",
            }
        if normalized_acl:
            base_metadata[ACL_METADATA_KEY] = normalized_acl
        else:
            base_metadata.pop(ACL_METADATA_KEY, None)
        requested_tenant = str(
            tenant_id or base_metadata.get("tenant_id") or base_metadata.get("user_id") or ""
        )
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            requested_tenant,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="default",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        from app.application.dataset_rag.source_authority import retain_source_authority

        retain_source_authority(
            base_metadata,
            storage_path=self._repository.storage_path,
            dataset_id=dataset_key,
            tenant_id=tenant_key,
            access_context=access_context,
        )
        if source_write_guard is not None and expected_document_snapshot is not None:
            from app.application.dataset_rag.source_authority import AUTHORITY_KEY

            if base_metadata.get(AUTHORITY_KEY) != expected_document_snapshot["metadata"].get(
                AUTHORITY_KEY
            ):
                return {"success": False, "error_code": "dataset_source_authority_unavailable"}
        try:
            if text.strip():
                extracted_text = text.strip()
                parser = "inline_text"
                extract_metadata: dict[str, Any] = {}
            elif file_path.strip():
                path = self._parser._resolve_file_path(file_path)
                extracted_text, parser, extract_metadata = self._parser._extract_file_text(path)
                source_label = source.strip() or path.name
                base_metadata.setdefault("file_path", str(path))
            else:
                raise ValueError("text or file_path is required")
            if not extracted_text.strip():
                raise ValueError("document text is empty")
            chunks = self._parser._split_text(
                extracted_text,
                strategy=chunk_strategy,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
            if not chunks:
                raise ValueError("document produced no chunks")
            base_metadata.update(extract_metadata)
            base_metadata["tenant_id"] = tenant_key
            # 同一来源的重复导入必须可识别：文档级内容哈希是唯一去重键，
            # 否则每次导入都会因版本自增而新增一条文档记录。
            document_content_hash = hashlib.sha256(extracted_text.encode("utf-8")).hexdigest()
            if idempotency_key:
                fingerprint = hashlib.sha256(
                    json.dumps(
                        [
                            tenant_key,
                            source_label,
                            extracted_text,
                            base_metadata,
                            chunk_strategy,
                            chunk_size,
                            chunk_overlap,
                        ],
                        sort_keys=True,
                        ensure_ascii=False,
                        default=str,
                    ).encode("utf-8")
                ).hexdigest()
                base_metadata["ingest_idempotency_key"] = idempotency_key
                base_metadata["ingest_fingerprint"] = fingerprint
            # Keep the pre-hash fingerprint contract for durable idempotency receipts.
            base_metadata["document_content_hash"] = document_content_hash
            with self._repository.lock:
                state = self._repository.datasets.setdefault(
                    dataset_key, _DatasetState(dataset_key)
                )
                document_version = _resolve_document_version(
                    state, source=source_label, tenant_id=tenant_key, requested=version
                )
            version_text = version_label.strip() or f"v{document_version}"
            base_metadata["document_version"] = document_version
            base_metadata["version_label"] = version_text
            doc_id = document_id.strip() or _stable_document_id(
                dataset_key, tenant_key, source_label, document_version, extracted_text
            )
            document = DatasetDocument(
                document_id=doc_id,
                source=source_label,
                parser=parser,
                text_length=len(extracted_text),
                chunk_count=len(chunks),
                tenant_id=tenant_key,
                version=document_version,
                version_label=version_text,
                metadata=base_metadata,
            )
            retrieved_chunks = [
                RetrievedChunk(
                    text=chunk.text,
                    score=0.0,
                    source=source_label,
                    chunk_index=chunk.chunk_index,
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                    metadata={
                        "dataset_id": dataset_key,
                        "document_id": doc_id,
                        "source": source_label,
                        "parser": parser,
                        "strategy": chunk.strategy,
                        "tenant_id": tenant_key,
                        "document_version": document_version,
                        "version_label": version_text,
                        **section_metadata(extracted_text, chunk.char_start),
                        **_embedding_metadata(self._vector.embedder, chunk.text),
                        **base_metadata,
                    },
                    source_url=source_label,
                )
                for chunk in chunks
            ]
            # Q&A 索引增强：默认关闭，失败绝不影响入库。
            try:
                from app.infrastructure.llm.question_gen import augment_chunks

                augment_chunks(retrieved_chunks)
            except RECOVERABLE_ERRORS:
                pass
            with self._repository.lock:
                # The lock may have loaded another writer's commit while embedding
                # ran. Its new snapshot is authoritative for conflicts and versions.
                state = self._repository.datasets.setdefault(
                    dataset_key, _DatasetState(dataset_key)
                )
                if not document_id.strip() and auto_version:
                    committed_version = _resolve_document_version(
                        state, source=source_label, tenant_id=tenant_key, requested=None
                    )
                    doc_id = _stable_document_id(
                        dataset_key, tenant_key, source_label, committed_version, extracted_text
                    )
                    document.document_id = doc_id
                # Caller metadata cannot change the ownership used for deletion,
                # version reconstruction, or vector index replacement.
                for chunk in retrieved_chunks:
                    chunk.metadata = {**(chunk.metadata or {}), "document_id": doc_id}
                previous = state.documents.get(doc_id)
                if source_write_guard is not None:
                    source_write_guard()
                if expected_document_snapshot is not None and (
                    previous is None or previous.to_dict() != expected_document_snapshot
                ):
                    return {"success": False, "error_code": "dataset_source_changed_during_refresh"}
                if previous is not None:
                    # Explicit IDs are dataset-wide; admin permission does not
                    # authorize overwriting another tenant's document identity.
                    if previous.tenant_id != tenant_key:
                        return {"success": False, "error_code": "dataset_document_conflict"}
                    if idempotency_key:
                        if (
                            previous.metadata.get("ingest_idempotency_key") == idempotency_key
                            and previous.metadata.get("ingest_fingerprint") == fingerprint
                        ):
                            return document_output(previous)
                        return {"success": False, "error_code": "dataset_document_conflict"}
                # 内容级去重（护栏）：同一租户下不同来源若是完全相同的正文，
                # 成熟知识库会复用已有文档而不是再存一份，避免重复片段挤占召回。
                # 仅用于纯文本/外部抓取入库；文件上传保持指纹幂等语义，避免
                # 显式换 source / 混入内联文本时被跨来源去重吞掉（见文件幂等契约）。
                if (
                    not allow_duplicate
                    and not requested_document_id
                    and not file_path.strip()
                    and auto_version
                ):
                    existing = next(
                        (
                            doc
                            for doc in state.documents.values()
                            if doc.tenant_id == tenant_key
                            and doc.source != source_label
                            and document_visible_to(doc.metadata, access_context)
                            and str((doc.metadata or {}).get("document_content_hash") or "")
                            == document_content_hash
                        ),
                        None,
                    )
                    if existing is not None:
                        return document_output(
                            existing, duplicate=True, duplicate_of=existing.document_id
                        )
                latest_version = (
                    _resolve_document_version(
                        state, source=source_label, tenant_id=tenant_key, requested=None
                    )
                    - 1
                )
                if (
                    expected_source_version is not None
                    and latest_version != expected_source_version
                ):
                    return {"success": False, "error_code": "dataset_source_version_conflict"}
                # Only the latest file version is idempotent; restoring older content
                # must create a new version. Explicit IDs/versions and inline text are unchanged.
                if (
                    file_path.strip()
                    and not text.strip()
                    and not document_id.strip()
                    and auto_version
                ):
                    duplicate = next(
                        (
                            doc
                            for doc in state.documents.values()
                            if doc.tenant_id == tenant_key
                            and doc.source == source_label
                            and doc.version == latest_version
                            and str((doc.metadata or {}).get("document_content_hash") or "")
                            == document_content_hash
                        ),
                        None,
                    )
                    if duplicate is not None:
                        return document_output(duplicate, duplicate=True)
                if auto_version:
                    document.version = latest_version + 1
                    document.version_label = version_label.strip() or f"v{document.version}"
                    document.metadata["document_version"] = document.version
                    document.metadata["version_label"] = document.version_label
                    for chunk in retrieved_chunks:
                        chunk.metadata = {
                            **(chunk.metadata or {}),
                            "document_version": document.version,
                            "version_label": document.version_label,
                        }
                state.documents[doc_id] = document
                state.chunks = [
                    c
                    for c in state.chunks
                    if not isinstance(c.metadata, dict) or c.metadata.get("document_id") != doc_id
                ]
                state.chunks.extend(retrieved_chunks)
                self._renumber_chunks(state)
                self._vector._sync_vector_index_locked(state)
                self._vector._refresh_index_metadata(state)
                if source_write_guard is not None:
                    source_write_guard()
                self._repository._persist_locked()
            return document_output(document)
        except _DATASET_DOWNLOAD_ERRORS as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": str(exc),
                "error_code": "dataset_ingest_failed",
            }

    def delete_document(
        self,
        dataset_id: str,
        document_id: str,
        *,
        expected_version: int | None = None,
        expected_metadata: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        doc_key = document_id.strip()
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None or doc_key not in state.documents:
                # Cache absence is not durable evidence after a failed write/load.
                if self._repository.storage_path.exists():
                    payload = self._repository.read_committed_dataset(dataset_key)
                    if payload is not None:
                        if not isinstance(payload.get("documents"), dict):
                            raise ValueError("invalid durable dataset documents")
                        if doc_key in payload["documents"]:
                            self._repository.lock.revision = None
                            raise RuntimeError("dataset cache does not match durable documents")
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "document_id": doc_key,
                    "message": "document not found",
                    "error_code": "dataset_document_not_found",
                }
            document = state.documents[doc_key]
            denied = _ensure_tenant_allowed(
                context, document.tenant_id, dataset_id=dataset_key, operation="delete_document"
            )
            if denied is not None:
                denied["document_id"] = doc_key
                return denied
            if (
                expected_version is not None
                and document.version != expected_version
                or (
                    expected_metadata is not None
                    and any(
                        (
                            document.metadata.get(key) != value
                            for key, value in expected_metadata.items()
                        )
                    )
                )
            ):
                return {"success": False, "error_code": "dataset_document_conflict"}
            persisted = False
            try:
                state.documents.pop(doc_key, None)
                before = len(state.chunks)
                state.chunks = [
                    c
                    for c in state.chunks
                    if not isinstance(c.metadata, dict) or c.metadata.get("document_id") != doc_key
                ]
                self._renumber_chunks(state)
                self._vector._sync_vector_index_locked(state)
                self._vector._refresh_index_metadata(state)
                self._repository._persist_locked()
                persisted = True
            finally:
                if not persisted:
                    # Even if atomic replace succeeded before the error, only a
                    # fresh disk snapshot can establish the outcome on retry.
                    self._repository.lock.revision = None

        return {
            "success": True,
            "dataset_id": dataset_key,
            "document_id": doc_key,
            "deleted_chunks": before - len(state.chunks),
        }

    def update_document_acl(
        self,
        dataset_id: str,
        document_id: str,
        *,
        acl: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Replace one document's access list without creating a new version."""
        dataset_key = _clean_key(dataset_id, default="default")
        doc_key = document_id.strip()
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        try:
            normalized = normalize_document_acl(acl)
        except ValueError as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "message": str(exc),
                "error_code": "dataset_acl_invalid",
            }
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            document = state.documents.get(doc_key) if state is not None else None
            if state is None or document is None:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "document_id": doc_key,
                    "message": "document not found",
                    "error_code": "dataset_document_not_found",
                }
            denied = _ensure_tenant_allowed(
                context,
                document.tenant_id,
                dataset_id=dataset_key,
                operation="update_document_acl",
            )
            if denied is not None:
                denied["document_id"] = doc_key
                return denied
            metadata = dict(document.metadata or {})
            if normalized:
                metadata[ACL_METADATA_KEY] = normalized
            else:
                metadata.pop(ACL_METADATA_KEY, None)
            metadata["acl_updated_at"] = _utc_now_iso()
            metadata["acl_updated_by"] = str(getattr(context, "actor_id", "") or "")
            document.metadata = metadata
            for chunk in state.chunks:
                if not isinstance(chunk.metadata, dict):
                    continue
                if str(chunk.metadata.get("document_id") or "") != doc_key:
                    continue
                chunk_metadata = dict(chunk.metadata)
                if normalized:
                    chunk_metadata[ACL_METADATA_KEY] = normalized
                else:
                    chunk_metadata.pop(ACL_METADATA_KEY, None)
                chunk.metadata = chunk_metadata
            self._vector._sync_vector_index_locked(state)
            self._vector._refresh_index_metadata(state)
            self._repository._persist_locked()
        return {
            "success": True,
            "dataset_id": dataset_key,
            "document_id": doc_key,
            "document": document.to_dict(),
            "acl": normalized,
        }

    def diff_versions(
        self,
        *,
        dataset_id: str,
        source: str,
        from_version: str | int,
        to_version: str | int = "latest",
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        source_label = source.strip()
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="default",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None:
                return {"success": False, "dataset_id": dataset_key, "message": "dataset not found"}
            from_doc = _resolve_document_for_version(
                state, source=source_label, tenant_id=tenant_key, version=from_version
            )
            to_doc = _resolve_document_for_version(
                state, source=source_label, tenant_id=tenant_key, version=to_version
            )
            if (
                from_doc is None
                or to_doc is None
                or not document_visible_to(from_doc.metadata, access_context)
                or not document_visible_to(to_doc.metadata, access_context)
            ):
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "source": source_label,
                    "tenant_id": tenant_key,
                    "message": "document version not found",
                    "from_version": str(from_version),
                    "to_version": str(to_version),
                }
            from_text = _document_text_locked(state, from_doc.document_id)
            to_text = _document_text_locked(state, to_doc.document_id)
        from_lines = from_text.splitlines() or ([from_text] if from_text else [])
        to_lines = to_text.splitlines() or ([to_text] if to_text else [])
        diff_lines = list(
            unified_diff(
                from_lines,
                to_lines,
                fromfile=f"{source_label}@{from_doc.version_label}",
                tofile=f"{source_label}@{to_doc.version_label}",
                lineterm="",
            )
        )
        added = [
            line[1:] for line in diff_lines if line.startswith("+") and (not line.startswith("+++"))
        ]
        removed = [
            line[1:] for line in diff_lines if line.startswith("-") and (not line.startswith("---"))
        ]
        return {
            "success": True,
            "dataset_id": dataset_key,
            "source": source_label,
            "tenant_id": tenant_key,
            "from_document": from_doc.to_dict(),
            "to_document": to_doc.to_dict(),
            "from_version": from_doc.version,
            "to_version": to_doc.version,
            "changed": from_text != to_text,
            "added_lines": added,
            "removed_lines": removed,
            "diff": diff_lines,
        }

    def rollback_document_version(
        self,
        *,
        dataset_id: str,
        source: str,
        target_version: str | int,
        tenant_id: str = "",
        metadata: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        source_label = source.strip()
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            tenant_id,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="default",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None:
                return {"success": False, "dataset_id": dataset_key, "message": "dataset not found"}
            target_doc = _resolve_document_for_version(
                state, source=source_label, tenant_id=tenant_key, version=target_version
            )
            if target_doc is None:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "source": source_label,
                    "tenant_id": tenant_key,
                    "message": "document version not found",
                    "target_version": str(target_version),
                }
            rollback_text = _document_text_locked(state, target_doc.document_id)
            rollback_metadata = dict(target_doc.metadata or {})
            rollback_metadata.update(dict(metadata or {}))
            rollback_metadata.update(
                {
                    "rollback": True,
                    "rollback_from_version": target_doc.version,
                    "rollback_from_document_id": target_doc.document_id,
                    "rollback_at": _utc_now_iso(),
                }
            )
        result = self.ingest_document(
            dataset_id=dataset_key,
            source=source_label,
            text=rollback_text,
            tenant_id=tenant_key,
            metadata=rollback_metadata,
            chunk_strategy="fixed",
            access_context=access_context,
        )
        result["rolled_back_from"] = target_doc.to_dict()
        return result
