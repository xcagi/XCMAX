"""Embedding and vector index adapters for dataset records."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from app.application.dataset_rag.models import _DatasetState, _utc_now_iso
from app.infrastructure.rag import RetrievedChunk
from app.infrastructure.rag.dataset_vector_index import DatasetVectorIndexBackend
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _embedding_fingerprint(embedder: Callable[[str], list[float]] | None) -> str:
    owner = getattr(embedder, "__self__", embedder)
    identity = getattr(owner, "embedding_fingerprint", "")
    return identity if isinstance(identity, str) else ""


def _embedding_metadata(embedder: Callable[[str], list[float]] | None, text: str) -> dict[str, Any]:
    if embedder is None:
        return {}
    try:
        embedding = embedder(text)
    except RECOVERABLE_ERRORS:
        return {}
    if not isinstance(embedding, list) or not embedding:
        return {}
    try:
        metadata: dict[str, Any] = {"_embedding": [float(value) for value in embedding]}
    except (TypeError, ValueError):
        return {}
    fingerprint = _embedding_fingerprint(embedder)
    if fingerprint:
        metadata["_embedding_fingerprint"] = fingerprint
    return metadata


def backfill_missing_embeddings(
    embedder: Callable[[str], list[float]] | None,
    state: _DatasetState,
    *,
    allow_model_io: bool = True,
) -> bool:
    """Fill chunks that were stored before an embedder existed.

    Model identity and dimension both define compatibility. Legacy unlabelled
    vectors are rebuilt once when the embedder exposes an identity. If the new
    model is unavailable, remove incompatible vectors instead of mixing spaces.
    """
    if embedder is None:
        return False
    probe = (
        _embedding_metadata(embedder, "_dim_probe_").get("_embedding") if allow_model_io else None
    )
    expected_dim = len(probe) if isinstance(probe, list) else 0
    fingerprint = _embedding_fingerprint(embedder)
    changed = False
    for chunk in state.chunks:
        meta = chunk.metadata if isinstance(chunk.metadata, dict) else {}
        existing = meta.get("_embedding")
        if isinstance(existing, list) and existing:
            same_model = not fingerprint or meta.get("_embedding_fingerprint") == fingerprint
            if same_model and (not expected_dim or len(existing) == expected_dim):
                continue
        extra = _embedding_metadata(embedder, chunk.text) if allow_model_io else {}
        updated = {
            key: value
            for key, value in meta.items()
            if key not in {"_embedding", "_embedding_fingerprint"}
        }
        updated.update(extra)
        if updated != meta:
            chunk.metadata = updated
            changed = True
    return changed


def _semantic_embedding_available(embedding_count: int = 0) -> bool:
    """语义向量是否真正生效。

    hash 向量只是离线降级（64 维词袋哈希），不能当作语义检索；
    只有 local/remote embedding 模式才算语义可用。``embedding_count`` 不再作为判据，
    因为旧数据里的 hash 向量同样会累计计数。
    """
    del embedding_count  # 保留参数兼容既有调用
    try:
        from app.infrastructure.llm.embedding_service import get_default_embedding_service

        svc = get_default_embedding_service()
        return bool(svc is not None and svc.is_semantic())
    except RECOVERABLE_ERRORS:
        return False


def _chunks_source_digest(state: _DatasetState) -> str:
    """Include every persisted vector input, including scope and model identity."""
    return hashlib.sha256(
        json.dumps(
            [
                {
                    "text": chunk.text,
                    "source": chunk.source,
                    "chunk_index": chunk.chunk_index,
                    "char_start": chunk.char_start,
                    "char_end": chunk.char_end,
                    "source_url": chunk.source_url,
                    "page": chunk.page,
                    "metadata": chunk.metadata,
                }
                for chunk in state.chunks
            ],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


class VectorIndexService:
    """Own the embedding adapter and persistent vector index projection."""

    def __init__(
        self,
        *,
        backend: DatasetVectorIndexBackend | None,
        embedder: Callable[[str], list[float]] | None,
    ) -> None:
        self.backend = backend
        self.embedder = embedder
        self.loaded_projections: dict[str, tuple[object, str]] = {}

    def _query_vector_index_candidates(
        self,
        *,
        dataset_id: str,
        query: str,
        top_k: int,
        tenant_id: str,
        version: str | int,
        metadata_filter: dict[str, Any],
    ) -> list[RetrievedChunk] | None:
        if self.backend is None or self.embedder is None:
            return None
        try:
            query_vector = self.embedder(query)
            if not isinstance(query_vector, list) or not query_vector:
                return None
            return self.backend.query(
                dataset_id,
                [float(value) for value in query_vector],
                top_k=top_k,
                tenant_id=tenant_id,
                version=version,
                metadata_filter=metadata_filter,
            )
        except RECOVERABLE_ERRORS:
            return None

    def _sync_vector_index_locked(self, state: _DatasetState) -> None:
        # The replacement can outlive a rejected dataset snapshot publication.
        self.loaded_projections.pop(state.dataset_id, None)
        state.index.pop("vector_backend_source_digest", None)
        if self.backend is None:
            state.index["vector_backend_sync_status"] = "disabled"
            return
        try:
            digest = _chunks_source_digest(state)
            count = self.backend.replace_dataset(state.dataset_id, state.chunks)
            self.loaded_projections[state.dataset_id] = (self.backend, digest)
            state.index["vector_backend_source_digest"] = digest
            state.index["vector_backend_sync_status"] = "synced"
            state.index["vector_backend_error"] = ""
            state.index["vector_backend_synced_chunks"] = count
            state.index["vector_backend_synced_at"] = _utc_now_iso()
        except RECOVERABLE_ERRORS as exc:
            state.index["vector_backend_sync_status"] = "failed"
            state.index["vector_backend_error"] = str(exc)

    def _vector_index_backend_name(self) -> str:
        if self.backend is None:
            return "none"
        return str(getattr(self.backend, "backend_name", "vector_index"))

    def _vector_index_status(self, dataset_id: str) -> dict[str, Any]:
        if self.backend is None:
            return {
                "backend": "none",
                "persistent": False,
                "dataset_id": dataset_id,
                "chunk_count": 0,
                "index_exists": False,
            }
        try:
            return dict(self.backend.status(dataset_id))
        except RECOVERABLE_ERRORS as exc:
            return {
                "backend": self._vector_index_backend_name(),
                "persistent": True,
                "dataset_id": dataset_id,
                "chunk_count": 0,
                "index_exists": False,
                "status": "failed",
                "error": str(exc),
            }

    def _refresh_index_metadata(self, state: _DatasetState) -> None:
        embedding_count = sum(
            1
            for chunk in state.chunks
            if isinstance(chunk.metadata, dict)
            and isinstance(chunk.metadata.get("_embedding"), list)
        )
        vector_status = self._vector_index_status(state.dataset_id)
        previous = dict(state.index or {})
        state.index = {
            "schema_version": 2,
            "retriever": "hybrid_bm25_vector",
            "reranker": "lexical_overlap_v1",
            "document_count": len(state.documents),
            "chunk_count": len(state.chunks),
            "embedding_count": embedding_count,
            "embedding_persisted": embedding_count > 0,
            "embedding_fingerprint": _embedding_fingerprint(self.embedder),
            "vector_backend": vector_status,
            "vector_backend_name": vector_status.get("backend", self._vector_index_backend_name()),
            "vector_backend_chunk_count": int(vector_status.get("chunk_count") or 0),
            "vector_backend_persistent": bool(vector_status.get("persistent")),
            "vector_backend_sync_status": previous.get("vector_backend_sync_status", ""),
            "vector_backend_synced_chunks": int(previous.get("vector_backend_synced_chunks") or 0),
            "vector_backend_synced_at": str(previous.get("vector_backend_synced_at") or ""),
            "vector_backend_error": str(previous.get("vector_backend_error") or ""),
            "vector_backend_source_digest": str(previous.get("vector_backend_source_digest") or ""),
            "synonyms": previous.get("synonyms", {}),
            "qa_pairs": previous.get("qa_pairs", []),
            "updated_at": _utc_now_iso(),
        }
