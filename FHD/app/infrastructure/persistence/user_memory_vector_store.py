from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from typing import Any

import numpy as np
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.domain.excel.ports import VectorStorePort
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.path_io.external_sqlite import connect_sqlite
from app.utils.path_io.path_utils import get_app_data_dir

logger = logging.getLogger(__name__)


_USER_MEMORY_VECTOR_DIM = 256


class PgUserMemoryVectorStore(VectorStorePort):
    """用户记忆向量存储（Postgres + pgvector）。

    表结构：
    - user_memory_vector_indexes
    - user_memory_vector_chunks
    """

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._engine: Engine = create_engine(database_url, pool_pre_ping=True, echo=False)
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS user_memory_vector_indexes (
                        index_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        updated_at DOUBLE PRECISION NOT NULL,
                        chunk_count INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS user_memory_vector_chunks (
                        chunk_id TEXT PRIMARY KEY,
                        index_id TEXT NOT NULL REFERENCES user_memory_vector_indexes(index_id) ON DELETE CASCADE,
                        content TEXT NOT NULL,
                        embedding vector(256) NOT NULL,
                        metadata JSONB NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS user_memory_semantic_vectors (
                        chunk_id TEXT NOT NULL REFERENCES user_memory_vector_chunks(chunk_id) ON DELETE CASCADE,
                        fingerprint TEXT NOT NULL,
                        content_sha TEXT NOT NULL,
                        embedding TEXT NOT NULL,
                        PRIMARY KEY (chunk_id, fingerprint)
                    )"""
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_user_memory_vector_chunks_index_id ON user_memory_vector_chunks(index_id)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_user_memory_vector_chunks_embedding ON user_memory_vector_chunks USING ivfflat (embedding vector_cosine_ops)"
                )
            )

    def create_or_update_index(self, index_id: str, user_id: str) -> None:
        now = time.time()
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO user_memory_vector_indexes(index_id, user_id, created_at, updated_at, chunk_count)
                    VALUES(:index_id, :user_id, :created_at, :updated_at, 0)
                    ON CONFLICT(index_id) DO UPDATE
                    SET user_id = EXCLUDED.user_id,
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                {"index_id": index_id, "user_id": user_id, "created_at": now, "updated_at": now},
            )

    def upsert_chunks(self, index_id: str, chunks: list[dict[str, Any]]) -> int:
        if not chunks:
            return 0
        now = time.time()
        written = 0
        with self._engine.begin() as conn:
            for chunk in chunks:
                inserted = conn.execute(
                    text(
                        """
                        INSERT INTO user_memory_vector_chunks(chunk_id, index_id, content, embedding, metadata, created_at)
                        VALUES(
                            :chunk_id,
                            :index_id,
                            :content,
                            CAST(:embedding AS vector),
                            CAST(:metadata AS jsonb),
                            :created_at
                        )
                        ON CONFLICT(chunk_id) DO UPDATE SET
                            content = EXCLUDED.content,
                            embedding = EXCLUDED.embedding,
                            metadata = EXCLUDED.metadata,
                            created_at = EXCLUDED.created_at,
                            index_id = EXCLUDED.index_id
                        WHERE user_memory_vector_chunks.index_id = EXCLUDED.index_id
                          AND COALESCE((user_memory_vector_chunks.metadata->>'source_revision')::bigint, 0)
                              <= COALESCE((EXCLUDED.metadata->>'source_revision')::bigint, 0)
                          AND (
                              COALESCE((user_memory_vector_chunks.metadata->>'source_revision')::bigint, 0)
                                  < COALESCE((EXCLUDED.metadata->>'source_revision')::bigint, 0)
                              OR user_memory_vector_chunks.content = EXCLUDED.content
                              OR (
                                  user_memory_vector_chunks.metadata->>'source_revision' IS NULL
                                  AND EXCLUDED.metadata->>'source_revision' IS NULL
                              )
                          )
                        """
                    ),
                    {
                        "chunk_id": str(chunk["chunk_id"]),
                        "index_id": index_id,
                        "content": str(chunk["content"]),
                        "embedding": json.dumps(chunk["embedding"], ensure_ascii=False),
                        "metadata": json.dumps(chunk.get("metadata", {}), ensure_ascii=False),
                        "created_at": now,
                    },
                )
                written += max(0, int(inserted.rowcount or 0))

            conn.execute(
                text(
                    """
                    UPDATE user_memory_vector_indexes
                    SET chunk_count = (
                        SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = :index_id
                    ),
                    updated_at = :updated_at
                    WHERE index_id = :index_id
                    """
                ),
                {"updated_at": now, "index_id": index_id},
            )

        return written

    def query(
        self,
        index_id: str,
        query_vector: list[float],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        query_filter = filters if isinstance(filters, dict) else {}
        try:
            raw_created_after = query_filter.get("created_after")
            created_after = float(raw_created_after) if raw_created_after is not None else None
        except (TypeError, ValueError):
            created_after = None
        created_clause = " AND created_at >= :created_after" if created_after is not None else ""
        if query_filter.get("governed_only"):
            created_clause += " AND metadata->>'source_owner_id' = :index_id AND metadata->>'source_memory_id' IS NOT NULL"
        params = {
            "index_id": index_id,
            "query_vector": json.dumps(query_vector, ensure_ascii=False),
            "top_k": max(int(top_k), 1),
        }
        if created_after is not None:
            params["created_after"] = created_after
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        f"""
                    SELECT
                        chunk_id,
                        content,
                        metadata,
                        1 - (embedding <=> CAST(:query_vector AS vector)) AS score
                    FROM user_memory_vector_chunks
                    WHERE index_id = :index_id{created_clause}
                    ORDER BY embedding <=> CAST(:query_vector AS vector)
                    LIMIT :top_k
                    """
                    ),
                    params,
                )
                .mappings()
                .all()
            )

        return [
            {
                "chunk_id": row["chunk_id"],
                "content": row["content"],
                "metadata": row["metadata"] or {},
                "score": float(row["score"] or 0.0),
            }
            for row in rows
        ]

    def semantic_snapshot(
        self, index_id: str, fingerprint: str, cutoff: float, governed_only: bool, limit: int
    ) -> list[dict[str, Any]]:
        governed = (
            " AND c.metadata->>'source_owner_id' = :owner "
            "AND c.metadata->>'source_memory_id' IS NOT NULL"
            if governed_only
            else ""
        )
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT c.chunk_id, c.content, c.metadata, s.content_sha, s.embedding "
                        "FROM user_memory_vector_chunks c LEFT JOIN user_memory_semantic_vectors s "
                        "ON s.chunk_id = c.chunk_id AND s.fingerprint = :fingerprint "
                        "WHERE c.index_id = :owner AND c.created_at >= :cutoff"
                        + governed
                        + " ORDER BY c.created_at DESC, c.chunk_id DESC LIMIT :limit"
                    ),
                    {
                        "owner": index_id,
                        "fingerprint": fingerprint,
                        "cutoff": cutoff,
                        "limit": limit,
                    },
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    def cache_semantic_vectors(
        self, index_id: str, fingerprint: str, rows: list[dict[str, Any]]
    ) -> None:
        with self._engine.begin() as conn:
            for row in rows:
                conn.execute(
                    text(
                        "INSERT INTO user_memory_semantic_vectors "
                        "(chunk_id, fingerprint, content_sha, embedding) "
                        "SELECT chunk_id, :fingerprint, :content_sha, :embedding "
                        "FROM user_memory_vector_chunks "
                        "WHERE index_id = :owner AND chunk_id = :chunk_id AND content = :content "
                        "ON CONFLICT (chunk_id, fingerprint) DO UPDATE SET "
                        "content_sha = EXCLUDED.content_sha, embedding = EXCLUDED.embedding"
                    ),
                    {**row, "owner": index_id, "fingerprint": fingerprint},
                )

    def prune_index(self, *, index_id: str, older_than: float, max_chunks: int) -> int:
        """Physically expire old user memory and retain only the newest bounded set."""
        bounded = max(1, min(10000, int(max_chunks)))
        with self._engine.begin() as conn:
            before = conn.execute(
                text("SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = :index_id"),
                {"index_id": index_id},
            ).scalar_one()
            conn.execute(
                text(
                    "DELETE FROM user_memory_vector_chunks WHERE index_id = :index_id AND created_at < :older_than"
                ),
                {"index_id": index_id, "older_than": float(older_than)},
            )
            conn.execute(
                text(
                    """
                    DELETE FROM user_memory_vector_chunks
                    WHERE index_id = :index_id
                      AND chunk_id IN (
                        SELECT chunk_id FROM user_memory_vector_chunks
                        WHERE index_id = :index_id
                        ORDER BY created_at DESC, chunk_id DESC
                        OFFSET :max_chunks
                      )
                    """
                ),
                {"index_id": index_id, "max_chunks": bounded},
            )
            conn.execute(
                text(
                    "UPDATE user_memory_vector_indexes SET chunk_count = "
                    "(SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = :index_id), "
                    "updated_at = :updated_at WHERE index_id = :index_id"
                ),
                {"index_id": index_id, "updated_at": time.time()},
            )
            after = conn.execute(
                text("SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = :index_id"),
                {"index_id": index_id},
            ).scalar_one()
        return max(0, int(before or 0) - int(after or 0))

    def list_indexes(self) -> list[dict[str, Any]]:
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        """
                    SELECT index_id, user_id, created_at, updated_at, chunk_count
                    FROM user_memory_vector_indexes
                    ORDER BY updated_at DESC
                    """
                    )
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    def delete_source(self, *, index_id: str, source_memory_id: str) -> int:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "DELETE FROM user_memory_vector_chunks WHERE index_id = :index_id "
                    "AND metadata->>'source_memory_id' = :source_id"
                ),
                {"index_id": index_id, "source_id": source_memory_id},
            )
            conn.execute(
                text(
                    "UPDATE user_memory_vector_indexes SET chunk_count = "
                    "(SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = :index_id) "
                    "WHERE index_id = :index_id"
                ),
                {"index_id": index_id},
            )
        return max(0, int(result.rowcount or 0))

    def delete_index(self, index_id: str) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM user_memory_vector_indexes WHERE index_id = :index_id"),
                {"index_id": index_id},
            )
        return bool(getattr(result, "rowcount", 0) > 0)


class SQLiteUserMemoryVectorStore(VectorStorePort):
    """用户记忆向量存储（SQLite + Python 相似度计算）。"""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._ensure_tables()

    @contextmanager
    def _get_conn(self):
        conn = connect_sqlite(self._db_path)
        # SQLite 默认不开启外键约束；不启用会导致 ON DELETE CASCADE 无效。
        try:
            conn.execute("PRAGMA foreign_keys = ON")
        except RECOVERABLE_ERRORS:
            pass
        conn.row_factory = None
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_tables(self) -> None:
        with self._get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memory_vector_indexes (
                    index_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memory_vector_chunks (
                    chunk_id TEXT PRIMARY KEY,
                    index_id TEXT NOT NULL REFERENCES user_memory_vector_indexes(index_id) ON DELETE CASCADE,
                    content TEXT NOT NULL,
                    embedding TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS user_memory_semantic_vectors (
                    chunk_id TEXT NOT NULL REFERENCES user_memory_vector_chunks(chunk_id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL,
                    content_sha TEXT NOT NULL,
                    embedding TEXT NOT NULL,
                    PRIMARY KEY (chunk_id, fingerprint)
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_memory_vector_chunks_index_id ON user_memory_vector_chunks(index_id)"
            )
            conn.commit()

    def create_or_update_index(self, index_id: str, user_id: str) -> None:
        now = time.time()
        with self._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO user_memory_vector_indexes(index_id, user_id, created_at, updated_at, chunk_count)
                VALUES(?, ?, ?, ?, 0)
                ON CONFLICT(index_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    updated_at = excluded.updated_at
                """,
                (index_id, user_id, now, now),
            )
            conn.commit()

    def upsert_chunks(self, index_id: str, chunks: list[dict[str, Any]]) -> int:
        if not chunks:
            return 0
        now = time.time()
        written = 0
        with self._get_conn() as conn:
            for chunk in chunks:
                inserted = conn.execute(
                    """
                    INSERT INTO user_memory_vector_chunks(chunk_id, index_id, content, embedding, metadata, created_at)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                        index_id = excluded.index_id,
                        content = excluded.content,
                        embedding = excluded.embedding,
                        metadata = excluded.metadata,
                        created_at = excluded.created_at
                    WHERE user_memory_vector_chunks.index_id = excluded.index_id
                      AND COALESCE(CAST(json_extract(user_memory_vector_chunks.metadata, '$.source_revision') AS INTEGER), 0)
                          <= COALESCE(CAST(json_extract(excluded.metadata, '$.source_revision') AS INTEGER), 0)
                      AND (
                          COALESCE(CAST(json_extract(user_memory_vector_chunks.metadata, '$.source_revision') AS INTEGER), 0)
                              < COALESCE(CAST(json_extract(excluded.metadata, '$.source_revision') AS INTEGER), 0)
                          OR user_memory_vector_chunks.content = excluded.content
                          OR (
                              json_extract(user_memory_vector_chunks.metadata, '$.source_revision') IS NULL
                              AND json_extract(excluded.metadata, '$.source_revision') IS NULL
                          )
                      )
                    """,
                    (
                        str(chunk["chunk_id"]),
                        index_id,
                        str(chunk["content"]),
                        json.dumps(chunk["embedding"], ensure_ascii=False),
                        json.dumps(chunk.get("metadata", {}), ensure_ascii=False),
                        now,
                    ),
                )
                written += max(0, int(inserted.rowcount or 0))

            conn.execute(
                """
                UPDATE user_memory_vector_indexes
                SET chunk_count = (
                    SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = ?
                ),
                updated_at = ?
                WHERE index_id = ?
                """,
                (index_id, now, index_id),
            )
            conn.commit()
        return written

    @staticmethod
    def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
        denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
        if denominator == 0.0:
            return 0.0
        return float(np.dot(a, b) / denominator)

    def query(
        self,
        index_id: str,
        query_vector: list[float],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        query_filter = filters if isinstance(filters, dict) else {}
        try:
            raw_created_after = query_filter.get("created_after")
            created_after = float(raw_created_after) if raw_created_after is not None else None
        except (TypeError, ValueError):
            created_after = None
        where = "index_id = ?"
        parameters: list[Any] = [index_id]
        if created_after is not None:
            where += " AND created_at >= ?"
            parameters.append(created_after)
        if query_filter.get("governed_only"):
            where += " AND json_extract(metadata, '$.source_owner_id') = ? AND json_extract(metadata, '$.source_memory_id') IS NOT NULL"
            parameters.append(index_id)
        query_arr = np.array(query_vector, dtype=np.float32)
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT chunk_id, content, embedding, metadata FROM user_memory_vector_chunks WHERE "
                + where,
                parameters,
            ).fetchall()

        scored: list[dict[str, Any]] = []
        for chunk_id, content, embedding_text, metadata_text in rows:
            try:
                emb = np.array(json.loads(embedding_text), dtype=np.float32)
                score = self._cosine_similarity(query_arr, emb)
                scored.append(
                    {
                        "chunk_id": chunk_id,
                        "content": content,
                        "metadata": json.loads(metadata_text or "{}"),
                        "score": score,
                    }
                )
            except RECOVERABLE_ERRORS:
                continue

        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[: max(int(top_k), 1)]

    def semantic_snapshot(
        self, index_id: str, fingerprint: str, cutoff: float, governed_only: bool, limit: int
    ) -> list[dict[str, Any]]:
        where = "c.index_id = ? AND c.created_at >= ?"
        params: list[Any] = [fingerprint, index_id, cutoff]
        if governed_only:
            where += (
                " AND json_extract(c.metadata, '$.source_owner_id') = ?"
                " AND json_extract(c.metadata, '$.source_memory_id') IS NOT NULL"
            )
            params.append(index_id)
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT c.chunk_id, c.content, c.metadata, s.content_sha, s.embedding "
                "FROM user_memory_vector_chunks c LEFT JOIN user_memory_semantic_vectors s "
                "ON s.chunk_id = c.chunk_id AND s.fingerprint = ? WHERE "
                + where
                + " ORDER BY c.created_at DESC, c.chunk_id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [
            {
                "chunk_id": row[0],
                "content": row[1],
                "metadata": json.loads(row[2]),
                "content_sha": row[3],
                "embedding": row[4],
            }
            for row in rows
        ]

    def cache_semantic_vectors(
        self, index_id: str, fingerprint: str, rows: list[dict[str, Any]]
    ) -> None:
        with self._get_conn() as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO user_memory_semantic_vectors "
                    "(chunk_id, fingerprint, content_sha, embedding) "
                    "SELECT chunk_id, ?, ?, ? FROM user_memory_vector_chunks "
                    "WHERE index_id = ? AND chunk_id = ? AND content = ? "
                    "ON CONFLICT(chunk_id, fingerprint) DO UPDATE SET "
                    "content_sha = excluded.content_sha, embedding = excluded.embedding",
                    (
                        fingerprint,
                        row["content_sha"],
                        row["embedding"],
                        index_id,
                        row["chunk_id"],
                        row["content"],
                    ),
                )
            conn.commit()

    def prune_index(self, *, index_id: str, older_than: float, max_chunks: int) -> int:
        """Physically expire old user memory and retain only the newest bounded set."""
        bounded = max(1, min(10000, int(max_chunks)))
        with self._get_conn() as conn:
            before = conn.execute(
                "SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = ?",
                (index_id,),
            ).fetchone()[0]
            conn.execute(
                "DELETE FROM user_memory_vector_chunks WHERE index_id = ? AND created_at < ?",
                (index_id, float(older_than)),
            )
            conn.execute(
                """
                DELETE FROM user_memory_vector_chunks
                WHERE index_id = ? AND chunk_id IN (
                    SELECT chunk_id FROM user_memory_vector_chunks
                    WHERE index_id = ? ORDER BY created_at DESC, chunk_id DESC LIMIT -1 OFFSET ?
                )
                """,
                (index_id, index_id, bounded),
            )
            conn.execute(
                "UPDATE user_memory_vector_indexes SET chunk_count = "
                "(SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = ?), updated_at = ? "
                "WHERE index_id = ?",
                (index_id, time.time(), index_id),
            )
            after = conn.execute(
                "SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = ?",
                (index_id,),
            ).fetchone()[0]
            conn.commit()
        return max(0, int(before or 0) - int(after or 0))

    def list_indexes(self) -> list[dict[str, Any]]:
        with self._get_conn() as conn:
            rows = conn.execute(
                """
                SELECT index_id, user_id, created_at, updated_at, chunk_count
                FROM user_memory_vector_indexes
                ORDER BY updated_at DESC
                """
            ).fetchall()
        return [
            {
                "index_id": r[0],
                "user_id": r[1],
                "created_at": r[2],
                "updated_at": r[3],
                "chunk_count": r[4],
            }
            for r in rows
        ]

    def delete_source(self, *, index_id: str, source_memory_id: str) -> int:
        with self._get_conn() as conn:
            result = conn.execute(
                "DELETE FROM user_memory_vector_chunks WHERE index_id = ? "
                "AND json_extract(metadata, '$.source_memory_id') = ?",
                (index_id, source_memory_id),
            )
            conn.execute(
                "UPDATE user_memory_vector_indexes SET chunk_count = "
                "(SELECT COUNT(*) FROM user_memory_vector_chunks WHERE index_id = ?) "
                "WHERE index_id = ?",
                (index_id, index_id),
            )
            conn.commit()
        return max(0, int(result.rowcount or 0))

    def delete_index(self, index_id: str) -> bool:
        with self._get_conn() as conn:
            result = conn.execute(
                "DELETE FROM user_memory_vector_indexes WHERE index_id = ?", (index_id,)
            )
            conn.commit()
        return bool(getattr(result, "rowcount", 0) > 0)


_user_memory_sqlite_vector_store_instance: SQLiteUserMemoryVectorStore | None = None
_user_memory_pg_vector_store_instance: PgUserMemoryVectorStore | None = None
_user_memory_pg_bound_url: str | None = None
_user_memory_vector_store_instance: VectorStorePort | None = None


def _clear_user_memory_vector_app_singletons() -> None:
    try:
        import app.application.user_memory_vector_app_service as um

        um._user_memory_vector_ingest_service = None
        um._user_memory_rag_service = None
    except RECOVERABLE_ERRORS:
        logger.debug("clear user_memory_vector_app_service singletons skipped", exc_info=True)


def _default_user_memory_vector_db_path() -> str:
    env_path = os.environ.get("USER_MEMORY_VECTOR_DB_PATH", "").strip()
    if env_path:
        folder = os.path.dirname(env_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        return env_path
    folder = os.path.join(get_app_data_dir(), "vectors")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "user_memory_vectors.db")


def get_user_memory_sqlite_vector_store() -> SQLiteUserMemoryVectorStore:
    global _user_memory_sqlite_vector_store_instance
    if _user_memory_sqlite_vector_store_instance is None:
        _user_memory_sqlite_vector_store_instance = SQLiteUserMemoryVectorStore(
            db_path=_default_user_memory_vector_db_path()
        )
    return _user_memory_sqlite_vector_store_instance


def get_user_memory_pg_vector_store() -> PgUserMemoryVectorStore:
    """与主库 / Excel 向量一致：对 VECTOR_DB_URL 应用当前请求的 Mod 选库规则。"""
    global _user_memory_pg_vector_store_instance, _user_memory_pg_bound_url
    from app.db import database_url_for_active_extension

    base = (os.environ.get("VECTOR_DB_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if not base:
        raise ValueError("缺少 VECTOR_DB_URL / DATABASE_URL 配置")
    want = database_url_for_active_extension(base)
    if _user_memory_pg_vector_store_instance is None or (_user_memory_pg_bound_url or "") != want:
        if _user_memory_pg_vector_store_instance is not None:
            try:
                _user_memory_pg_vector_store_instance._engine.dispose()
            except RECOVERABLE_ERRORS:
                logger.debug("user_memory pg vector engine dispose failed", exc_info=True)
            _clear_user_memory_vector_app_singletons()
        _user_memory_pg_vector_store_instance = PgUserMemoryVectorStore(database_url=want)
        _user_memory_pg_bound_url = want
    return _user_memory_pg_vector_store_instance


def get_user_memory_vector_store() -> VectorStorePort:
    """获取用户记忆向量存储实例（带 SQLite fallback）。"""

    global _user_memory_vector_store_instance
    use_sqlite_fallback = (
        os.environ.get("ENABLE_SQLITE_VECTOR_FALLBACK", "0") or "0"
    ).strip() == "1"
    if not use_sqlite_fallback:
        # 桌面端 DATABASE_URL 就是 SQLite；PG store 会在 SQLite 连接上执行
        # CREATE EXTENSION vector 直接语法报错。URL 为 sqlite 时自动降级，
        # 无需再依赖显式环境变量。
        base = (os.environ.get("VECTOR_DB_URL") or os.environ.get("DATABASE_URL") or "").strip()
        use_sqlite_fallback = base.lower().startswith("sqlite")
    if use_sqlite_fallback:
        if _user_memory_vector_store_instance is None:
            _user_memory_vector_store_instance = get_user_memory_sqlite_vector_store()
        return _user_memory_vector_store_instance
    return get_user_memory_pg_vector_store()
