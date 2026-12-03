from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application import dataset_rag_app_service as dataset_rag_module
from app.application.agent_orchestrator import InMemoryAgentRunRepository
from app.application.dataset_rag_app_service import (
    DatasetAccessContext,
    DatasetRagApplicationService,
)
from app.fastapi_routes.knowledge_v1 import router as knowledge_router
from app.infrastructure.rag.dataset_vector_index import (
    DatasetVectorPgIndex,
    DatasetVectorSQLiteIndex,
)
from app.infrastructure.rag.hybrid_retriever import RetrievedChunk
from tests.fixtures.approved_capability_client import ApprovedCapabilityClient
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_dataset_rag_component_boundaries import (
    _recheck_inline,
)
from tests.test_application.test_dataset_rag_component_boundaries import (
    verified_inline_ingest as verified_inline_ingest,
)


@pytest.fixture
def make_dataset_service(tmp_path):
    def make(*, embedder=None, allowed_roots=None, **kwargs):
        return DatasetRagApplicationService(
            embedder=embedder,
            allowed_roots=[tmp_path] if allowed_roots is None else allowed_roots,
            storage_path=tmp_path / "dataset_store.json",
            **kwargs,
        )

    return make


@pytest.fixture
def dataset_http_actor(trusted_actor, tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "dataset-claims.sqlite"))
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(tmp_path / "dataset_store.json"))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    return trusted_actor(
        tenant_id=7, role="dataset-writer", permissions=["dataset.read", "dataset.write"]
    )


@pytest.fixture
def dataset_client(monkeypatch):
    repo = InMemoryAgentRunRepository()
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository", lambda: repo
    )
    app = FastAPI()
    app.include_router(knowledge_router)

    def bind(actor):
        return ApprovedCapabilityClient(TestClient(app, raise_server_exceptions=False), repo, actor)

    return bind


def _admitted_job(client, response):
    body = response.json()
    assert response.status_code == 202 and body["execution_accepted"] is True, body
    assert body["success"] is False
    (call,) = client.repository.get(body["run_id"]).tool_calls
    assert call.metadata["verification"]["accepted"] is True
    return call.output["job"]


@pytest.fixture(autouse=True)
def _explicit_gateway_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCAGI_TRUST_DATASET_ACCESS_HEADERS", "1")


def _minimal_pdf_bytes() -> bytes:
    return b"""%PDF-1.4
1 0 obj
<< /Type /Catalog /Pages 2 0 R >>
endobj
2 0 obj
<< /Type /Pages /Kids [3 0 R] /Count 1 >>
endobj
3 0 obj
<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>
endobj
4 0 obj
<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>
endobj
5 0 obj
<< /Length 104 >>
stream
BT
/F1 18 Tf
72 720 Td
(The deployment policy says all AI routes should use the server platform XCauto model.) Tj
ET
endstream
endobj
xref
0 6
0000000000 65535 f 
0000000009 00000 n 
0000000058 00000 n 
0000000115 00000 n 
0000000241 00000 n 
0000000311 00000 n 
trailer
<< /Root 1 0 R /Size 6 >>
startxref
465
%%EOF
"""


def test_dataset_ingests_pdf_and_answers_with_citation(
    tmp_path: Path, make_dataset_service
) -> None:
    pdf_path = tmp_path / "xcauto_policy.pdf"
    pdf_path.write_bytes(_minimal_pdf_bytes())
    svc = make_dataset_service()

    ingest = svc.ingest_document(
        dataset_id="ai-platform",
        file_path=str(pdf_path),
        source="xcauto_policy.pdf",
        chunk_strategy="fixed",
        chunk_size=200,
        chunk_overlap=0,
    )

    assert ingest["success"] is True
    assert ingest["document"]["parser"] == "pdfplumber"
    assert ingest["chunk_count"] >= 1

    answer = svc.answer(
        dataset_id="ai-platform",
        query="Which model should AI routes use?",
        top_k=2,
    )

    assert answer["success"] is True
    assert "XCauto" in answer["answer"]
    assert answer["citations"]
    assert answer["citations"][0]["source_url"] == "xcauto_policy.pdf"
    assert answer["chunks"][0]["metadata"]["document_id"] == ingest["document"]["document_id"]


def test_retrieval_keeps_worksheet_provenance_for_existing_chunks(tmp_path: Path) -> None:
    from app.application.dataset_rag.models import _DatasetState

    service = DatasetRagApplicationService(embedder=None, storage_path=tmp_path / "rag.json")
    service._vector.backend = None
    service._vector.embedder = None
    document = {"document_id": "workbook", "tenant_id": "2", "source": "报表"}
    chunks = [
        RetrievedChunk(text="# sheet:宗南\n客户宗南", score=0, char_start=0, metadata=document),
        RetrievedChunk(text="# sheet:2026年\n其他客户", score=0, char_start=100, metadata=document),
        RetrievedChunk(text="AG-091 银珠漆", score=0, char_start=200, metadata=document),
    ]
    with service._repository.lock:
        service._repository.datasets["office-docking"] = _DatasetState(
            "office-docking", chunks=chunks
        )
        service._repository._persist_locked()
    access = DatasetAccessContext(
        actor_id="41", tenant_id="2", permissions=frozenset({"dataset.read"})
    )
    result = service.query(
        dataset_id="office-docking",
        query="2026年 AG-091",
        tenant_id="2",
        access_context=access,
        include_sheet_context=True,
    )
    assert any(
        row["metadata"].get("sheet_context") == "2026年" and "AG-091" in row["text"]
        for row in result["chunks"]
    )
    sheet = result["sheet_contexts"][0]
    assert sheet["sheet"] == "2026年" and "AG-091" in sheet["text"]
    assert "客户宗南" not in sheet["text"]


def test_dataset_rejects_file_outside_allowed_roots(tmp_path: Path, make_dataset_service) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    svc = make_dataset_service(allowed_roots=[allowed])

    result = svc.ingest_document(dataset_id="safe", file_path=str(outside))

    assert result["success"] is False
    assert result["error_code"] == "dataset_ingest_failed"
    assert "not under allowed dirs" in result["message"]


def test_dataset_document_delete_removes_chunks(make_dataset_service) -> None:
    svc = make_dataset_service()
    ingest = svc.ingest_document(
        dataset_id="delete-me",
        text="alpha document for delete path",
        source="inline",
        chunk_strategy="fixed",
    )
    document_id = ingest["document"]["document_id"]

    deleted = svc.delete_document("delete-me", document_id)
    status = svc.status("delete-me")

    assert deleted["success"] is True
    assert deleted["deleted_chunks"] == ingest["chunk_count"]
    assert status["document_count"] == 0
    assert status["chunk_count"] == 0

    reloaded = make_dataset_service()
    assert reloaded.status("delete-me")["document_count"] == 0


def test_clear_dataset_removes_every_document(make_dataset_service) -> None:
    svc = make_dataset_service()
    for source, text in [("a.md", "alpha document"), ("b.md", "beta document")]:
        svc.ingest_document(dataset_id="clear-me", text=text, source=source, chunk_strategy="fixed")

    cleared = svc.clear_dataset("clear-me")
    status = svc.status("clear-me")

    assert cleared["success"] is True
    assert cleared["deleted_documents"] == 2
    assert status["document_count"] == 0
    assert status["chunk_count"] == 0


def test_clear_dataset_accepts_write_only_permission(make_dataset_service) -> None:
    svc = make_dataset_service()
    svc.ingest_document(
        dataset_id="clear-me",
        text="alpha",
        source="a.md",
        chunk_strategy="fixed",
        tenant_id="2",
    )
    write_only = DatasetAccessContext(
        actor_id="7", tenant_id="2", permissions=frozenset({"dataset.write"})
    )

    cleared = svc.clear_dataset("clear-me", access_context=write_only)

    assert cleared["success"] is True
    assert cleared["deleted_documents"] == 1


def test_dataset_persists_and_reloads_documents(tmp_path: Path, make_dataset_service) -> None:
    storage_path = tmp_path / "dataset_store.json"
    svc = make_dataset_service()
    ingest = svc.ingest_document(
        dataset_id="persisted",
        text="Persistent dataset evidence says XCauto survives service restart.",
        source="persisted-policy.md",
        chunk_strategy="fixed",
    )

    reloaded = make_dataset_service()
    answer = reloaded.answer(
        dataset_id="persisted",
        query="What survives restart?",
        top_k=1,
    )
    status = reloaded.status("persisted")

    assert ingest["success"] is True
    assert status["document_count"] == 1
    assert status["chunk_count"] == ingest["chunk_count"]
    assert status["storage_path"] == str(storage_path.resolve())
    assert status["persistent"] is True
    assert "XCauto" in answer["answer"]
    assert answer["citations"][0]["source_url"] == "persisted-policy.md"


def test_dataset_tenant_version_filter_rerank_and_index_persist(tmp_path: Path) -> None:
    def embedder(text: str) -> list[float]:
        lowered = text.lower()
        return [
            float(lowered.count("xcauto")),
            float(lowered.count("deepseek")),
            float(len(lowered.split())),
        ]

    storage_path = tmp_path / "dataset_store.json"
    svc = DatasetRagApplicationService(
        embedder=embedder,
        allowed_roots=[tmp_path],
        storage_path=storage_path,
    )
    old = svc.ingest_document(
        dataset_id="governed",
        tenant_id="tenant-a",
        source="policy.md",
        text="Legacy policy says tenant A used a local model before migration.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )
    current = svc.ingest_document(
        dataset_id="governed",
        tenant_id="tenant-a",
        source="policy.md",
        text="Current policy says tenant A must use the server platform XCauto model.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )
    other_tenant = svc.ingest_document(
        dataset_id="governed",
        tenant_id="tenant-b",
        source="policy.md",
        text="Tenant B policy mentions DeepSeek and must not leak into tenant A answers.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )

    assert old["document"]["version"] == 1
    assert current["document"]["version"] == 2
    assert other_tenant["document"]["version"] == 1

    latest = svc.answer(
        dataset_id="governed",
        tenant_id="tenant-a",
        version="latest",
        metadata_filter={"doc_type": "policy"},
        rerank=True,
        query="Which server platform model does tenant A use?",
        top_k=1,
    )
    v1 = svc.answer(
        dataset_id="governed",
        tenant_id="tenant-a",
        version="1",
        query="Which model did tenant A use before migration?",
        top_k=1,
    )
    tenant_b = svc.answer(
        dataset_id="governed",
        tenant_id="tenant-b",
        version="latest",
        query="Which model is mentioned for tenant B?",
        top_k=1,
    )
    status = svc.status("governed")

    assert latest["success"] is True
    assert "XCauto" in latest["answer"]
    assert "DeepSeek" not in latest["answer"]
    assert latest["chunks"][0]["metadata"]["tenant_id"] == "tenant-a"
    assert latest["chunks"][0]["metadata"]["document_version"] == 2
    assert "_embedding" not in latest["chunks"][0]["metadata"]
    assert "Legacy" in v1["answer"]
    assert "DeepSeek" in tenant_b["answer"]
    assert status["tenant_ids"] == ["tenant-a", "tenant-b"]
    assert status["index"]["chunk_count"] == status["chunk_count"]
    assert status["index"]["embedding_count"] == status["chunk_count"]
    assert status["index"]["embedding_persisted"] is True

    reloaded = DatasetRagApplicationService(
        embedder=embedder,
        allowed_roots=[tmp_path],
        storage_path=storage_path,
    )
    reload_status = reloaded.status("governed")
    reload_latest = reloaded.answer(
        dataset_id="governed",
        tenant_id="tenant-a",
        version="latest",
        query="Which server platform model does tenant A use?",
        top_k=1,
    )

    assert reload_status["index"]["embedding_count"] == status["index"]["embedding_count"]
    assert "XCauto" in reload_latest["answer"]


def test_dataset_sqlite_vector_index_backend_filters_and_persists(tmp_path: Path) -> None:
    def embedder(text: str) -> list[float]:
        lowered = text.lower()
        return [
            float(lowered.count("xcauto")),
            float(lowered.count("deepseek")),
            float(len(lowered.split())),
        ]

    vector_path = tmp_path / "dataset_vectors.sqlite"
    storage_path = tmp_path / "dataset_store.json"
    svc = DatasetRagApplicationService(
        embedder=embedder,
        allowed_roots=[tmp_path],
        storage_path=storage_path,
        vector_index_backend_name="sqlite",
        vector_index_path=vector_path,
    )
    old = svc.ingest_document(
        dataset_id="indexed",
        tenant_id="tenant-a",
        source="policy.md",
        text="Legacy tenant A policy used a local model before migration.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )
    current = svc.ingest_document(
        dataset_id="indexed",
        tenant_id="tenant-a",
        source="policy.md",
        text="Current tenant A policy says all AI routes use the server platform XCauto model.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )
    svc.ingest_document(
        dataset_id="indexed",
        tenant_id="tenant-b",
        source="policy.md",
        text="Tenant B policy mentions DeepSeek and must not leak into tenant A answers.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )

    latest = svc.answer(
        dataset_id="indexed",
        tenant_id="tenant-a",
        version="latest",
        metadata_filter={"doc_type": "policy"},
        query="Which server platform model does tenant A use?",
        top_k=1,
        rerank=True,
    )
    status = svc.status("indexed")
    backend = DatasetVectorSQLiteIndex(vector_path)
    backend_status = backend.status("indexed")
    backend_hits = backend.query(
        "indexed",
        embedder("XCauto server platform"),
        tenant_id="tenant-a",
        version="latest",
        metadata_filter={"doc_type": "policy"},
        top_k=5,
    )

    assert old["document"]["version"] == 1
    assert current["document"]["version"] == 2
    assert latest["success"] is True
    assert latest["vector_backend_used"] is True
    assert latest["index"]["query_backend"] == "sqlite_vector"
    assert "XCauto" in latest["answer"]
    assert "DeepSeek" not in latest["answer"]
    assert status["index"]["vector_backend_name"] == "sqlite_vector"
    assert status["index"]["vector_backend_persistent"] is True
    assert status["index"]["vector_backend_sync_status"] == "synced"
    assert status["index"]["vector_backend_chunk_count"] == status["chunk_count"]
    assert backend_status["index_exists"] is True
    assert backend_status["chunk_count"] == status["chunk_count"]
    assert len(backend_hits) == 1
    assert backend_hits[0].metadata["tenant_id"] == "tenant-a"
    assert backend_hits[0].metadata["document_version"] == 2

    reloaded = DatasetRagApplicationService(
        embedder=embedder,
        allowed_roots=[tmp_path],
        storage_path=storage_path,
        vector_index_backend_name="sqlite",
        vector_index_path=vector_path,
    )
    reload_answer = reloaded.answer(
        dataset_id="indexed",
        tenant_id="tenant-a",
        version="latest",
        metadata_filter={"doc_type": "policy"},
        query="Which server platform model does tenant A use?",
        top_k=1,
        rerank=True,
    )

    assert reload_answer["vector_backend_used"] is True
    assert "XCauto" in reload_answer["answer"]


class _FakePgResult:
    def __init__(self, *, first_row=None, rows=None, rowcount: int = 1) -> None:
        self._first_row = first_row
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self):
        return self

    def first(self):
        return self._first_row

    def all(self):
        return self._rows


class _FakePgConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict | None]] = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params))
        if "SELECT chunk_count FROM dataset_vector_indexes" in sql:
            return _FakePgResult(first_row={"chunk_count": 1})
        if "SELECT index_id, dataset_id, backend" in sql and "WHERE index_id" in sql:
            return _FakePgResult(
                first_row={
                    "index_id": "dataset:docs",
                    "dataset_id": "docs",
                    "backend": "pgvector",
                    "created_at": 1.0,
                    "updated_at": 2.0,
                    "chunk_count": 1,
                }
            )
        if "SELECT" in sql and "content" in sql and "dataset_vector_chunks" in sql:
            return _FakePgResult(
                rows=[
                    {
                        "content": "Current policy uses XCauto.",
                        "source": "policy.md",
                        "source_url": "policy.md",
                        "chunk_index": 0,
                        "char_start": 0,
                        "char_end": 27,
                        "page": None,
                        "metadata": {
                            "tenant_id": "tenant-a",
                            "document_version": 2,
                            "version_label": "v2",
                            "doc_type": "policy",
                        },
                        "score": 0.98,
                    }
                ]
            )
        return _FakePgResult()


class _FakePgBegin:
    def __init__(self, conn: _FakePgConn) -> None:
        self._conn = conn

    def __enter__(self) -> _FakePgConn:
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _FakePgEngine:
    def __init__(self) -> None:
        self.conn = _FakePgConn()

    def begin(self) -> _FakePgBegin:
        return _FakePgBegin(self.conn)


def test_dataset_pgvector_builder_reads_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DATASET_RAG_PGVECTOR_DATABASE_URL", "postgresql://rag/db")
    monkeypatch.setenv("DATASET_RAG_PGVECTOR_DIMENSION", "384")
    with patch.object(dataset_rag_module, "DatasetVectorPgIndex") as mock_pg:
        backend = dataset_rag_module._build_dataset_vector_index_backend(
            backend_name="pgvector",
            storage_path=tmp_path / "store.json",
            vector_index_path=None,
        )

    mock_pg.assert_called_once_with("postgresql://rag/db", dimension=384)
    assert backend is mock_pg.return_value


def test_dataset_pgvector_index_replace_query_and_status(monkeypatch) -> None:
    fake_engine = _FakePgEngine()
    monkeypatch.setattr(
        "app.infrastructure.rag.dataset_vector_index.create_engine",
        lambda *args, **kwargs: fake_engine,
    )
    backend = DatasetVectorPgIndex("postgresql://rag/db", dimension=3)
    chunk = RetrievedChunk(
        text="Current policy uses XCauto.",
        score=0.0,
        source="policy.md",
        chunk_index=0,
        char_start=0,
        char_end=27,
        metadata={
            "_embedding": [1.0, 0.0, 0.0],
            "tenant_id": "tenant-a",
            "document_id": "doc-1",
            "document_version": 2,
            "version_label": "v2",
            "doc_type": "policy",
        },
        source_url="policy.md",
    )

    replaced = backend.replace_dataset("docs", [chunk])
    hits = backend.query(
        "docs",
        [1.0, 0.0, 0.0],
        tenant_id="tenant-a",
        version="v2",
        metadata_filter={"doc_type": "policy"},
        top_k=3,
    )
    status = backend.status("docs")

    assert replaced == 1
    assert hits[0].text == "Current policy uses XCauto."
    assert hits[0].score == 0.98
    assert hits[0].metadata["tenant_id"] == "tenant-a"
    assert status["backend"] == "pgvector"
    assert status["dimension"] == 3
    insert_call = next(
        params
        for sql, params in fake_engine.conn.calls
        if "INSERT INTO dataset_vector_chunks" in sql
    )
    assert insert_call["embedding"] == "[1.0, 0.0, 0.0]"
    query_call = next(
        params
        for sql, params in fake_engine.conn.calls
        if "ORDER BY embedding <=> CAST(:query_vector AS vector)" in sql
    )
    assert query_call["tenant_id"] == "tenant-a"
    assert query_call["document_version"] == 2
    assert query_call["metadata_key_0"] == "doc_type"
    assert query_call["metadata_filter_0"] == "policy"


def test_dataset_access_context_enforces_permissions_and_tenant_scope(make_dataset_service) -> None:
    svc = make_dataset_service()
    admin = DatasetAccessContext(
        actor_id="admin",
        permissions=frozenset({"dataset.admin"}),
        is_admin=True,
    )
    tenant_a_reader = DatasetAccessContext(
        actor_id="alice",
        tenant_id="tenant-a",
        permissions=frozenset({"dataset.read"}),
    )
    tenant_a_writer = DatasetAccessContext(
        actor_id="alice",
        tenant_id="tenant-a",
        permissions=frozenset({"dataset.read", "dataset.write"}),
    )
    tenant_b_reader = DatasetAccessContext(
        actor_id="bob",
        tenant_id="tenant-b",
        permissions=frozenset({"dataset.read"}),
    )

    tenant_a = svc.ingest_document(
        dataset_id="secure",
        tenant_id="tenant-a",
        source="policy.md",
        text="Tenant A private policy uses XCauto.",
        chunk_strategy="fixed",
        access_context=admin,
    )
    tenant_b = svc.ingest_document(
        dataset_id="secure",
        tenant_id="tenant-b",
        source="policy.md",
        text="Tenant B private policy mentions DeepSeek.",
        chunk_strategy="fixed",
        access_context=admin,
    )

    own_answer = svc.answer(
        dataset_id="secure",
        query="Which model is in my policy?",
        top_k=2,
        access_context=tenant_a_reader,
    )
    cross_query = svc.answer(
        dataset_id="secure",
        tenant_id="tenant-b",
        query="Which model is in tenant B policy?",
        access_context=tenant_a_reader,
    )
    scoped_status = svc.status("secure", access_context=tenant_a_reader)
    admin_status = svc.status("secure", access_context=admin)
    read_only_ingest = svc.ingest_document(
        dataset_id="secure",
        source="denied.md",
        text="write should fail",
        access_context=tenant_a_reader,
    )
    implicit_tenant_ingest = svc.ingest_document(
        dataset_id="secure",
        source="own.md",
        text="Tenant A writer can ingest without spoofing tenant id.",
        chunk_strategy="fixed",
        access_context=tenant_a_writer,
    )
    cross_delete = svc.delete_document(
        "secure",
        tenant_b["document"]["document_id"],
        access_context=tenant_a_writer,
    )
    rebuild = svc.start_rebuild_index(
        dataset_id="secure",
        background=False,
        access_context=tenant_a_writer,
    )
    job_id = rebuild["job"]["job_id"]
    cross_job = svc.get_rebuild_job("secure", job_id, access_context=tenant_b_reader)

    assert tenant_a["success"] is True
    assert tenant_b["success"] is True
    assert own_answer["success"] is True
    assert "XCauto" in own_answer["answer"]
    assert "DeepSeek" not in own_answer["answer"]
    assert own_answer["tenant_id"] == "tenant-a"
    assert cross_query["success"] is False
    assert cross_query["error_code"] == "dataset_permission_denied"
    assert scoped_status["document_count"] == 1
    assert scoped_status["tenant_ids"] == ["tenant-a"]
    assert scoped_status["index"]["filtered_by_tenant"] == "tenant-a"
    assert admin_status["document_count"] == 2
    assert set(admin_status["tenant_ids"]) == {"tenant-a", "tenant-b"}
    assert read_only_ingest["success"] is False
    assert read_only_ingest["required_permission"] == "dataset.write"
    assert implicit_tenant_ingest["success"] is True
    assert implicit_tenant_ingest["document"]["tenant_id"] == "tenant-a"
    assert cross_delete["success"] is False
    assert cross_delete["error_code"] == "dataset_permission_denied"
    assert rebuild["success"] is True
    assert rebuild["job"]["tenant_id"] == "tenant-a"
    assert cross_job["success"] is False
    assert cross_job["error_code"] == "dataset_permission_denied"


def _xcauto_embedding(text):
    return [float(len(text)), float(text.lower().count("xcauto"))]


def test_dataset_version_diff_rollback_and_rebuild_job_persist(make_dataset_service) -> None:
    svc = make_dataset_service(embedder=_xcauto_embedding)
    v1 = svc.ingest_document(
        dataset_id="versioned",
        tenant_id="tenant-a",
        source="policy.md",
        text="Tenant A policy uses the local model.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )
    v2 = svc.ingest_document(
        dataset_id="versioned",
        tenant_id="tenant-a",
        source="policy.md",
        text="Tenant A policy uses the server platform XCauto model.",
        chunk_strategy="fixed",
        metadata={"doc_type": "policy"},
    )

    diff = svc.diff_versions(
        dataset_id="versioned",
        tenant_id="tenant-a",
        source="policy.md",
        from_version="1",
        to_version="latest",
    )
    rollback = svc.rollback_document_version(
        dataset_id="versioned",
        tenant_id="tenant-a",
        source="policy.md",
        target_version="1",
        metadata={"rollback_reason": "operator requested"},
    )
    latest_after_rollback = svc.answer(
        dataset_id="versioned",
        tenant_id="tenant-a",
        version="latest",
        query="Which model does tenant A use?",
        top_k=1,
    )
    rebuild = svc.start_rebuild_index(
        dataset_id="versioned",
        tenant_id="tenant-a",
        metadata_filter={"doc_type": "policy"},
        background=False,
    )
    job_id = rebuild["job"]["job_id"]
    job_status = svc.get_rebuild_job("versioned", job_id)
    status = svc.status("versioned")

    assert v1["document"]["version"] == 1
    assert v2["document"]["version"] == 2
    assert diff["success"] is True
    assert diff["changed"] is True
    assert diff["from_version"] == 1
    assert diff["to_version"] == 2
    assert any("XCauto" in line for line in diff["added_lines"])
    assert any("local model" in line for line in diff["removed_lines"])
    assert rollback["success"] is True
    assert rollback["document"]["version"] == 3
    assert rollback["document"]["metadata"]["rollback"] is True
    assert rollback["document"]["metadata"]["rollback_from_version"] == 1
    assert "local model" in latest_after_rollback["answer"]
    assert rebuild["success"] is True
    assert rebuild["job"]["status"] == "completed"
    assert rebuild["job"]["chunk_count"] == status["chunk_count"]
    assert job_status["job"]["job_id"] == job_id
    assert status["rebuild_job_count"] == 1
    assert status["rebuild_jobs"][0]["status"] == "completed"

    reloaded = make_dataset_service(embedder=_xcauto_embedding)
    reloaded_status = reloaded.status("versioned")
    reloaded_job = reloaded.get_rebuild_job("versioned", job_id)

    assert reloaded_status["document_count"] == 3
    assert reloaded_status["rebuild_job_count"] == 1
    assert reloaded_job["job"]["status"] == "completed"


def test_dataset_rebuild_queue_governance_cancel_drain_and_reload(make_dataset_service) -> None:
    options = {
        "embedder": _xcauto_embedding,
        "max_concurrent_rebuild_jobs": 1,
        "rebuild_workers_enabled": False,
    }
    svc = make_dataset_service(**options)
    writer = DatasetAccessContext(
        actor_id="alice",
        tenant_id="tenant-a",
        permissions=frozenset({"dataset.read", "dataset.write"}),
    )
    ingest = svc.ingest_document(
        dataset_id="queued",
        source="policy.md",
        text="Tenant A queued rebuild policy uses XCauto.",
        chunk_strategy="fixed",
        access_context=writer,
    )

    first = svc.start_rebuild_index(
        dataset_id="queued",
        background=True,
        access_context=writer,
    )
    second = svc.start_rebuild_index(
        dataset_id="queued",
        background=True,
        access_context=writer,
    )
    first_id = first["job"]["job_id"]
    second_id = second["job"]["job_id"]
    queued_status = svc.status("queued", access_context=writer)
    cancelled = svc.cancel_rebuild_job("queued", second_id, access_context=writer)
    drained = svc.drain_rebuild_queue()
    final_status = svc.status("queued", access_context=writer)
    first_job = svc.get_rebuild_job("queued", first_id, access_context=writer)
    second_job = svc.get_rebuild_job("queued", second_id, access_context=writer)

    assert ingest["success"] is True
    assert first["job"]["status"] == "queued"
    assert first["job"]["queue_position"] == 1
    assert second["job"]["status"] == "queued"
    assert second["job"]["queue_position"] == 2
    assert queued_status["rebuild_queue"]["queued"] == 2
    assert queued_status["rebuild_queue"]["worker_enabled"] is False
    assert queued_status["rebuild_queue"]["next_job_id"] == first_id
    assert cancelled["success"] is True
    assert cancelled["job"]["status"] == "cancelled"
    assert drained["drained_count"] == 1
    assert drained["jobs"][0]["job_id"] == first_id
    assert drained["jobs"][0]["status"] == "completed"
    assert first_job["job"]["status"] == "completed"
    assert first_job["job"]["attempt_count"] == 1
    assert second_job["job"]["status"] == "cancelled"
    assert final_status["rebuild_queue"]["completed"] == 1
    assert final_status["rebuild_queue"]["cancelled"] == 1
    assert final_status["rebuild_queue"]["queued"] == 0

    reloaded = make_dataset_service(**options)
    reload_status = reloaded.status("queued", access_context=writer)

    assert reload_status["document_count"] == 1
    assert reload_status["rebuild_queue"]["completed"] == 1
    assert reload_status["rebuild_queue"]["cancelled"] == 1


def test_knowledge_v1_dataset_routes_use_dataset_service(
    make_dataset_service, dataset_http_actor, dataset_client, local_tools
) -> None:
    client = dataset_client(dataset_http_actor)
    svc = make_dataset_service()

    with (
        patch(
            "app.application.dataset_rag_app_service.get_dataset_rag_app_service", return_value=svc
        ),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", svc),
    ):
        ingest = client.post(
            "/api/knowledge/v1/datasets/route-docs/documents",
            json={
                "text": "Route dataset evidence says XCauto is the server model.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
                "metadata": {"doc_type": "route_policy"},
            },
        )
        query = client.post(
            "/api/knowledge/v1/datasets/route-docs/query",
            json={
                "query": "What is the server model?",
                "top_k": 1,
                "tenant_id": "7",
                "version": "latest",
                "metadata_filter": {"doc_type": "route_policy"},
                "rerank": True,
            },
        )

    assert ingest.status_code == 200
    assert ingest.json()["success"] is True
    assert query.status_code == 200, query.text
    body = query.json()
    assert body["success"] is True
    assert "XCauto" in body["answer"]
    assert body["citations"][0]["source_url"] == "route-policy.md"


def test_knowledge_v1_dataset_routes_enforce_access_context(
    tmp_path: Path, dataset_http_actor, dataset_client, local_tools, trusted_actor
) -> None:
    client = dataset_client(dataset_http_actor)
    tenant_a_reader = dataset_client(
        trusted_actor(tenant_id=7, role="dataset-reader", permissions=["dataset.read"])
    )
    tenant_b_writer = dataset_client(
        trusted_actor(
            tenant_id=8, role="dataset-writer", permissions=["dataset.read", "dataset.write"]
        )
    )

    # Spawned tools and direct status routes must use the same real persisted store.
    with (
        patch.dict("os.environ", DATASET_RAG_STORE_PATH=str(tmp_path / "dataset_store.json")),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", None),
    ):
        tenant_a = client.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={
                "text": "Tenant A route policy uses XCauto.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
            },
        )
        tenant_b = tenant_b_writer.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={
                "text": "Tenant B route policy mentions DeepSeek.",
                "source": "route-policy.md",
                "tenant_id": "8",
                "chunk_strategy": "fixed",
            },
        )
        own_query = tenant_a_reader.post(
            "/api/knowledge/v1/datasets/secure-route/query",
            json={"query": "Which route policy model?", "top_k": 2},
        )
        cross_query = tenant_a_reader.post(
            "/api/knowledge/v1/datasets/secure-route/query",
            json={
                "query": "Which model does tenant B mention?",
                "tenant_id": "8",
            },
        )
        read_only_ingest = tenant_a_reader.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={"text": "denied", "source": "denied.md"},
        )
        own_ingest = client.post(
            "/api/knowledge/v1/datasets/secure-route/documents",
            json={"text": "Tenant A own write.", "source": "own.md"},
        )
        assert tenant_a.status_code == 200, tenant_a.text
        assert tenant_b.status_code == 200, tenant_b.text
        delete_cross = tenant_b_writer.delete(
            f"/api/knowledge/v1/datasets/secure-route/documents/{tenant_a.json()['document']['document_id']}",
        )
        status = tenant_a_reader.get("/api/knowledge/v1/datasets/secure-route/status")
    assert own_query.status_code == 200
    assert own_query.json()["success"] is True
    assert "XCauto" in own_query.json()["answer"]
    assert "DeepSeek" not in own_query.json()["answer"]
    assert cross_query.status_code == 200
    assert "DeepSeek" not in cross_query.text
    assert {row["document_id"] for row in cross_query.json()["citations"]} == {
        tenant_a.json()["document"]["document_id"]
    }
    assert read_only_ingest.json()["success"] is False
    assert read_only_ingest.status_code == 403
    assert read_only_ingest.json()["error_code"] == "tool_permission_denied"
    assert own_ingest.json()["document"]["tenant_id"] == "7"
    assert status.json()["document_count"] == 2
    assert status.json()["tenant_ids"] == ["7"]
    denied = delete_cross.json()
    assert delete_cross.status_code == 202, denied
    assert denied["success"] is False
    assert denied["error_code"] == "dataset_permission_denied"
    assert denied["requires_reconciliation"] is True


def test_knowledge_v1_dataset_version_ops_and_rebuild_routes(
    tmp_path: Path, dataset_http_actor, dataset_client, local_tools
) -> None:
    client = dataset_client(dataset_http_actor)

    # Spawned tools and direct status routes must use the same real persisted store.
    with (
        patch.dict("os.environ", DATASET_RAG_STORE_PATH=str(tmp_path / "dataset_store.json")),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", None),
    ):
        first = client.post(
            "/api/knowledge/v1/datasets/route-versioned/documents",
            json={
                "text": "Route policy v1 says local model.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
                "metadata": {"doc_type": "route_policy"},
            },
        )
        second = client.post(
            "/api/knowledge/v1/datasets/route-versioned/documents",
            json={
                "text": "Route policy v2 says XCauto model.",
                "source": "route-policy.md",
                "tenant_id": "7",
                "chunk_strategy": "fixed",
                "metadata": {"doc_type": "route_policy"},
            },
        )
        diff = client.post(
            "/api/knowledge/v1/datasets/route-versioned/versions/diff",
            json={
                "source": "route-policy.md",
                "tenant_id": "7",
                "from_version": "1",
                "to_version": "latest",
            },
        )
        rollback = client.post(
            "/api/knowledge/v1/datasets/route-versioned/versions/rollback",
            json={
                "source": "route-policy.md",
                "tenant_id": "7",
                "target_version": "1",
                "metadata": {"rollback_reason": "route test"},
            },
        )
        rebuild = client.post(
            "/api/knowledge/v1/datasets/route-versioned/index/rebuild",
            json={
                "tenant_id": "7",
                "metadata_filter": {"doc_type": "route_policy"},
                "background": False,
            },
        )
        assert rebuild.status_code == 200, rebuild.text
        job_id = rebuild.json()["job"]["job_id"]
        job_status = client.get(
            f"/api/knowledge/v1/datasets/route-versioned/index/rebuild/{job_id}"
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["document"]["version"] == 1
    assert second.json()["document"]["version"] == 2
    assert diff.status_code == 200
    assert diff.json()["success"] is True
    assert any("XCauto" in line for line in diff.json()["added_lines"])
    assert rollback.status_code == 200
    assert rollback.json()["success"] is True
    assert rollback.json()["document"]["version"] == 3
    assert rebuild.status_code == 200
    assert rebuild.json()["job"]["status"] == "completed"
    assert job_status.status_code == 200
    assert job_status.json()["job"]["job_id"] == job_id


def test_knowledge_v1_dataset_rebuild_cancel_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dataset_http_actor,
    dataset_client,
    make_dataset_service,
) -> None:
    client = dataset_client(dataset_http_actor)
    svc = make_dataset_service(rebuild_workers_enabled=False)
    # Earlier HTTP tests may have initialized a service backed by another store.
    # Both the real write getter and the read-only status path must use this test's service.
    previous = DatasetRagApplicationService(
        embedder=None, storage_path=tmp_path / "previous-store.json", rebuild_workers_enabled=False
    )
    assert previous.ingest_document(dataset_id="previous", text="Earlier dataset")["success"]
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", previous)

    with (
        patch.dict("os.environ", DATASET_RAG_STORE_PATH=str(tmp_path / "dataset_store.json")),
        patch.object(dataset_rag_module, "_dataset_rag_app_service", svc),
        # Keep the queue paused while exercising its HTTP admission/cancellation
        # contract. Host ownership and wake-up use real workers in the separate
        # HTTP/Agent lifecycle tests below; unrelated process startup must not
        # exhaust a fake embedding operation's bounded wait here.
        patch("app.domain.app_pure.dataset_rag_queue.ensure_host_worker") as wake_host,
    ):
        ingest = client.post(
            "/api/knowledge/v1/datasets/route-queue/documents",
            json={
                "text": "Route queue policy uses XCauto.",
                "source": "route-policy.md",
                "chunk_strategy": "fixed",
            },
        )
        rebuild = client.post(
            "/api/knowledge/v1/datasets/route-queue/index/rebuild",
            json={"background": True},
        )
        job = _admitted_job(client, rebuild)
        job_id = job["job_id"]
        cancelled = client.post(
            f"/api/knowledge/v1/datasets/route-queue/index/rebuild/{job_id}/cancel",
        )
        job_status = client.get(
            f"/api/knowledge/v1/datasets/route-queue/index/rebuild/{job_id}",
        )

    wake_host.assert_called_once_with()
    assert ingest.status_code == 200, ingest.text
    assert job["status"] == "queued"
    assert cancelled.status_code == 200
    assert cancelled.json()["success"] is True
    assert cancelled.json()["job"]["status"] == "cancelled"
    status = job_status.json()
    assert job_status.status_code == 200, status
    assert status["success"] is True, status
    assert status["job"]["job_id"] == job_id
    assert status["job"]["status"] == "cancelled"
    assert dataset_rag_module._dataset_rag_app_service is previous


@pytest.fixture
def verified_rebuild(verified_inline_ingest):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    actor, service, repo, _ = verified_inline_ingest
    orchestrator = AgentOrchestrator(repository=repo)
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="Rebuild the approved dataset",
        plan=PlanGraph(
            plan_id="verified-rebuild",
            intent="rebuild",
            nodes=[
                WorkflowNode(
                    node_id="rebuild",
                    tool_id="dataset_rag",
                    action="rebuild_index",
                    params={"dataset_id": "verified", "background": False},
                )
            ],
        ),
        runtime_context=actor.context,
    )
    if run.status == "waiting_user":
        run = orchestrator.continue_run(
            run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
        )
    assert run.status == "completed", run.error
    assert run.tool_calls[0].output["job"]["status"] == "completed"
    return actor, service, repo, run


def test_rebuild_readback_is_pure_and_preserves_original_job(verified_rebuild, monkeypatch):
    import copy

    _actor, service, _repo, run = verified_rebuild
    original = copy.deepcopy(run.tool_calls[0].output)
    stored = service._storage_path.read_bytes()
    for target, method in (
        (service, "start_rebuild_index"),
        (service._repository, "_load_persisted_state"),
        (service._repository, "_persist_locked"),
        (service._vector, "_sync_vector_index_locked"),
    ):
        monkeypatch.setattr(target, method, lambda *args, **kwargs: pytest.fail("readback wrote"))
    report = _recheck_inline(run)
    assert report["accepted"] is True
    assert report["checks"][0]["evidence"]["scope"] == "rebuild_job_state"
    assert service._storage_path.read_bytes() == stored
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


@pytest.mark.parametrize(
    "change", ["missing_claim", "tenant", "metadata_filter", "status", "read_permission"]
)
def test_rebuild_readback_rejects_changed_or_missing_authority(verified_rebuild, change):
    import copy
    import json
    import os
    import sqlite3

    actor, service, _repo, run = verified_rebuild
    original = copy.deepcopy(run.tool_calls[0].output)
    if change == "missing_claim":
        with sqlite3.connect(os.environ["XCAGI_TOOL_IDEMPOTENCY_PATH"]) as db:
            db.execute("delete from tool_idempotency")
    elif change == "read_permission":
        from app.db.models.permission import Role

        with actor.factory.begin() as db:
            role = db.query(Role).filter_by(name="knowledge-writer").one()
            role.permissions = [item for item in role.permissions if item.code != "dataset.read"]
    else:
        stored = json.loads(service._storage_path.read_text())
        job = stored["datasets"]["verified"]["rebuild_jobs"][original["job"]["job_id"]]
        if change == "tenant":
            job["tenant_id"] = "foreign"
        elif change == "metadata_filter":
            job["metadata_filter"] = {"source": "foreign"}
        else:
            job["status"] = "failed"
        service._storage_path.write_text(json.dumps(stored))
    stored = service._storage_path.read_bytes()
    report = _recheck_inline(run)
    assert report["accepted"] is False, report
    assert service._storage_path.read_bytes() == stored
    assert run.tool_calls[0].output == original and len(run.tool_calls) == 1


@pytest.mark.parametrize("borrow_original", [False, True])
def test_rebuild_admission_does_not_claim_completion_or_borrow_an_old_job(
    verified_rebuild, monkeypatch, borrow_original
):
    import copy

    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    actor, service, repo, original = verified_rebuild
    if borrow_original:
        monkeypatch.setattr(
            service,
            "start_rebuild_index",
            lambda **kwargs: copy.deepcopy(original.tool_calls[0].output),
        )
    monkeypatch.setattr("app.domain.app_pure.dataset_rag_queue.ensure_host_worker", lambda: None)
    orchestrator = AgentOrchestrator(repository=repo)
    run = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="Admit another rebuild",
        plan=PlanGraph(
            plan_id="new-rebuild-admission",
            intent="rebuild",
            nodes=[
                WorkflowNode(
                    node_id="admit",
                    tool_id="dataset_rag",
                    action="rebuild_index",
                    params={"dataset_id": "verified", "background": True},
                )
            ],
        ),
        runtime_context=actor.context,
    )
    if run.status == "waiting_user":
        run = orchestrator.continue_run(
            run.run_id, approved_by=str(actor.user_id), runtime_context=actor.context
        )
    report = run.tool_calls[0].metadata["verification"]
    if borrow_original:
        assert run.status == "blocked" and report["accepted"] is False
        assert report["code"] == "result_rebuild_identity_mismatch"
    else:
        assert run.status == "completed" and report["accepted"] is True
        evidence = report["checks"][0]["evidence"]
        assert evidence["scope"] == "task_admission"
        assert evidence["admission_verified"] is True
        assert evidence["business_effect_verified"] is False
        assert run.final_output["business_result"]["success"] is False
        assert (
            run.final_output["business_result"]["evidence"]["admitted_tasks"][0]["source"]
            == "dataset_rebuild_store"
        )


@pytest.mark.parametrize("entry", ["http", "agent"])
def test_rebuild_survives_tool_exit_and_is_owned_by_host(
    tmp_path, monkeypatch, entry, dataset_http_actor, dataset_client
) -> None:
    import multiprocessing
    import threading
    import time

    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(tmp_path / "host-datasets.json"))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    client = dataset_client(dataset_http_actor)
    original_children = {p.pid for p in multiprocessing.active_children()}
    ingested = client.post(
        "/api/knowledge/v1/datasets/host-queue/documents",
        json={
            "text": "Host owns durable rebuild work.",
            "source": "host.md",
            "chunk_strategy": "fixed",
        },
    ).json()
    assert ingested["success"] is True, ingested
    assert ingested["document"]["tenant_id"] == str(dataset_http_actor.tenant_id)
    service = _host_service()
    started, release = threading.Event(), threading.Event()

    def embed(text):
        started.set()
        # This fixture spans two subsequent isolated tool calls, each with its
        # own deadline. Bound the whole scenario; finally always releases it.
        assert release.wait(60), "host rebuild did not receive release"
        return [float(len(text)), 1.0]

    service._embedder = embed
    rebuild_url = "/api/knowledge/v1/datasets/host-queue/index/rebuild"
    try:
        if entry == "http":
            first_job = _admitted_job(client, client.post(rebuild_url, json={"background": True}))
        else:
            host_reloaded = threading.Event()
            prepare_loaded_state = service._repository._prepare_loaded_state

            def observe_reload(state):
                prepare_loaded_state(state)
                host_reloaded.set()

            monkeypatch.setattr(service._repository, "_prepare_loaded_state", observe_reload)
            added = client.post(
                "/api/knowledge/v1/datasets/host-queue/documents",
                json={
                    "text": "Concurrent document",
                    "source": "another.md",
                    "chunk_strategy": "fixed",
                },
            ).json()
            assert added["success"] is True, added
            assert host_reloaded.wait(3), (
                "host snapshot refresh must not wait for the rebuild embedder"
            )
            assert not started.is_set()

            from app.application.agent_orchestrator.run_models import AgentStep
            from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

            reply = AgentToolExecutor().execute_with_deadline(
                AgentStep(
                    node_id="direct-rebuild",
                    tool_id="dataset_rag",
                    action="rebuild_index",
                    params={"dataset_id": "host-queue", "background": True},
                ),
                runtime_context={**dataset_http_actor.context, "idempotency_key": "first-rebuild"},
                deadline_monotonic=time.monotonic() + 10,
            )
            first_job = reply["job"]
        assert first_job["status"] == "queued"
        assert started.wait(5)
        assert {p.pid for p in multiprocessing.active_children()} == original_children
        job_url = f"{rebuild_url}/{first_job['job_id']}"
        assert client.get(job_url).json()["job"]["status"] == "running"
        queued = _admitted_job(client, client.post(rebuild_url, json={"background": True}))
        assert queued["status"] == "queued"
        cancel_url = f"{rebuild_url}/{queued['job_id']}"
        assert client.post(cancel_url + "/cancel").json()["job"]["status"] == "cancelled"
        assert client.get(cancel_url).json()["job"]["status"] == "cancelled"
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = client.get(job_url).json()["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["worker_id"].split(":")[0] == str(__import__("os").getpid())
        reloaded = DatasetRagApplicationService(
            storage_path=tmp_path / "host-datasets.json", rebuild_workers_enabled=False
        )
        persisted = reloaded.get_rebuild_job("host-queue", job["job_id"])["job"]
        assert persisted["status"] == "completed"
        assert persisted["attempt_count"] == 1
    finally:
        release.set()
        from app.domain.app_pure.dataset_rag_queue import stop_host_workers

        assert stop_host_workers()


def test_rebuild_admission_waits_for_storage_within_the_tool_deadline(tmp_path):
    import sqlite3
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from app.application.tool_execution_deadline import invocation_deadline

    path = tmp_path / "contended-rebuild.json"
    service = DatasetRagApplicationService(storage_path=path, rebuild_workers_enabled=False)
    access = DatasetAccessContext(
        actor_id="owner", tenant_id="tenant", permissions=frozenset({"dataset.write"})
    )
    seeded = service.ingest_document(
        dataset_id="contended", source="source.md", text="Durable rebuild", access_context=access
    )
    assert seeded["success"] is True, seeded
    held, release = threading.Event(), threading.Event()

    def hold_storage():
        with closing(sqlite3.connect(str(path) + ".lock.sqlite3")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            held.set()
            release.wait(1.25)

    with ThreadPoolExecutor(max_workers=1) as executor:
        blocker = executor.submit(hold_storage)
        try:
            assert held.wait(3)
            with invocation_deadline(time.monotonic() + 5):
                result = service.start_rebuild_index(dataset_id="contended", access_context=access)
            assert result["success"] is True, result
            assert result["job"]["status"] == "queued"
        finally:
            release.set()
        blocker.result()


def _abandoned_rebuild_host(storage, ready):
    import threading

    service = DatasetRagApplicationService(storage_path=storage)
    service.ingest_document(
        dataset_id="recover-host",
        source="restart.md",
        text="Recover only dead owners.",
        chunk_strategy="fixed",
    )

    def blocked_embed(text):
        ready.set()
        threading.Event().wait(60)
        return [1.0]

    service._embedder = blocked_embed
    service.start_rebuild_index(dataset_id="recover-host", background=True)
    threading.Event().wait(60)


def test_rebuild_recovers_only_after_real_host_process_dies(tmp_path, monkeypatch):
    import multiprocessing
    import time

    storage = tmp_path / "recover.json"
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    host = ctx.Process(target=_abandoned_rebuild_host, args=(storage, ready))
    host.start()
    try:
        assert ready.wait(10)
        reader = DatasetRagApplicationService(storage_path=storage, rebuild_workers_enabled=False)
        job_id = next(iter(reader._datasets["recover-host"].rebuild_jobs))
        assert reader.get_rebuild_job("recover-host", job_id)["job"]["status"] == "running"
        host.terminate()
        host.join(5)
        assert not host.is_alive()
        monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(storage))
        monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
        replacement = _host_service()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = replacement.get_rebuild_job("recover-host", job_id)["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["attempt_count"] == 2
        assert replacement.status("recover-host")["document_count"] == 1
    finally:
        if host.is_alive():
            host.terminate()
        host.join(5)
        from app.domain.app_pure.dataset_rag_queue import stop_host_workers

        assert stop_host_workers()


def _host_service():
    import os
    import time

    from app.domain.app_pure.dataset_rag_queue import _hosts, ensure_host_worker

    ensure_host_worker()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        holder = _hosts[os.environ.get("DATASET_RAG_STORE_PATH")][2]
        if holder:
            return holder[0]
        time.sleep(0.01)
    raise AssertionError("host consumer did not initialize")


def test_direct_agent_rebuild_wakes_host_without_waiting_for_cold_storage(
    tmp_path, monkeypatch, dataset_http_actor
):
    import threading
    import time

    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.domain.app_pure.dataset_rag_queue import stop_host_workers

    storage = tmp_path / "cold-host.json"
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(storage))
    seed = DatasetRagApplicationService(storage_path=storage, rebuild_workers_enabled=False)
    seed.ingest_document(
        dataset_id="cold-host",
        source="cold.md",
        text="Durable direct Agent job.",
        chunk_strategy="fixed",
        access_context=DatasetAccessContext(
            actor_id=str(dataset_http_actor.user_id),
            tenant_id=str(dataset_http_actor.tenant_id),
            permissions=frozenset({"dataset.read", "dataset.write"}),
        ),
    )
    entered, release = threading.Event(), threading.Event()

    def cold_storage(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return DatasetRagApplicationService(*args, **kwargs)

    monkeypatch.setattr(dataset_rag_module, "DatasetRagApplicationService", cold_storage)
    try:
        reply = AgentToolExecutor().execute_with_deadline(
            AgentStep(
                node_id="cold",
                tool_id="dataset_rag",
                action="rebuild_index",
                params={"dataset_id": "cold-host", "background": True},
            ),
            runtime_context={**dataset_http_actor.context, "idempotency_key": "cold-rebuild"},
            deadline_monotonic=time.monotonic() + 10,
        )
        assert entered.is_set()
        assert not release.is_set()
        assert reply["job"]["status"] == "queued"
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            reader = DatasetRagApplicationService(
                storage_path=storage, rebuild_workers_enabled=False
            )
            job = reader.get_rebuild_job("cold-host", reply["job"]["job_id"])["job"]
            if job["status"] == "completed":
                break
            time.sleep(0.02)
        assert job["status"] == "completed"
        assert job["attempt_count"] == 1
    finally:
        release.set()
        assert stop_host_workers()


@pytest.mark.parametrize("damage", [None, "missing", "json", "identity"])
def test_rebuild_status_reads_atomic_snapshot_without_writer_lock_or_repair(
    tmp_path, monkeypatch, damage
):
    import json
    import sqlite3

    path = tmp_path / "status.json"
    service = DatasetRagApplicationService(storage_path=path, rebuild_workers_enabled=False)
    access = DatasetAccessContext(
        tenant_id="reader", permissions=frozenset({"dataset.read", "dataset.write"})
    )
    service.ingest_document(dataset_id="status", text="synthetic status", access_context=access)
    reply = service.start_rebuild_index(dataset_id="status", background=True, access_context=access)
    job_id = reply["job"]["job_id"]
    before = path.read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("status reads must not load, repair, persist, schedule or embed")

    for target, name in [
        (service._repository, "_load_persisted_state"),
        (service._repository, "_persist_locked"),
        (service._vector, "_sync_vector_index_locked"),
        (service._rebuild, "_schedule_rebuild_jobs"),
    ]:
        monkeypatch.setattr(target, name, forbidden)
    if damage == "missing":
        path.unlink()
    elif damage == "json":
        path.write_text("{")
    elif damage == "identity":
        raw = json.loads(before)
        raw["datasets"]["status"]["rebuild_jobs"][job_id]["dataset_id"] = "other"
        path.write_text(json.dumps(raw))
    observed = path.read_bytes() if path.exists() else None
    with sqlite3.connect(str(path) + ".lock.sqlite3") as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = service.get_rebuild_job("status", job_id, access_context=access)
        if damage:
            assert result["success"] is False
            assert result["error_code"] == "dataset_rebuild_readback_unavailable"
            assert "job" not in result
        else:
            assert result["success"] is True
            assert result["job"] == reply["job"]
            other = DatasetAccessContext(tenant_id="other", permissions=frozenset({"dataset.read"}))
            assert (
                service.get_rebuild_job("status", job_id, access_context=other)["success"] is False
            )
            denied = DatasetAccessContext(tenant_id="reader", permissions=frozenset())
            assert (
                service.get_rebuild_job("status", job_id, access_context=denied)["success"] is False
            )
            assert (
                service.get_rebuild_job("status", "missing", access_context=access)["success"]
                is False
            )
    assert (path.read_bytes() if path.exists() else None) == observed


def _rebuild_status_snapshot(path):
    import json

    job = dataset_rag_module.DatasetRebuildJob(
        job_id="job",
        dataset_id="status",
        tenant_id="reader",
        status="running",
        worker_id="0:0:dead",
        attempt_count=1,
    ).to_dict()
    snapshot = {
        "version": 1,
        "datasets": {"status": {"dataset_id": "status", "rebuild_jobs": {"job": job}}},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return snapshot


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("default_path", [False, True])
def test_first_rebuild_status_http_get_never_initializes_or_repairs_storage(
    tmp_path, monkeypatch, present, default_path
):
    import sqlite3
    from contextlib import ExitStack

    from app.application.dataset_rag.repository import DatasetRepository
    from app.domain.app_pure.dataset_rag_queue import DatasetStateLock

    data = tmp_path / "new-data"
    path = data / "dataset_rag" / "datasets.json"
    if present:
        _rebuild_status_snapshot(path)
    monkeypatch.delenv("XCAGI_DATASET_RAG_STORE_PATH", raising=False)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(data))
    if default_path:
        monkeypatch.delenv("DATASET_RAG_STORE_PATH", raising=False)
    else:
        monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(path))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    app = FastAPI()
    app.include_router(knowledge_router)
    client = TestClient(app)
    url = "/api/knowledge/v1/datasets/status/index/rebuild/job"
    headers = {"X-Dataset-Tenant-ID": "reader", "X-Dataset-Permissions": "dataset.read"}

    def forbidden(*args, **kwargs):
        pytest.fail("a status GET must not initialize, lock, recover, schedule or embed")

    with ExitStack() as stack:
        if present:
            writer = stack.enter_context(sqlite3.connect(str(path) + ".lock.sqlite3"))
            writer.execute("BEGIN IMMEDIATE")
        before = {
            p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        }
        for target, name in [
            (dataset_rag_module, "DatasetRagApplicationService"),
            (dataset_rag_module, "get_dataset_rag_app_service"),
            (dataset_rag_module, "get_default_embedder"),
            (dataset_rag_module, "_build_dataset_vector_index_backend"),
            (DatasetVectorSQLiteIndex, "__init__"),
            (DatasetVectorPgIndex, "__init__"),
            (DatasetStateLock, "__enter__"),
            (DatasetRepository, "_load_persisted_state"),
            (DatasetRepository, "_persist_locked"),
            (sqlite3, "connect"),
        ]:
            monkeypatch.setattr(target, name, forbidden)
        result = client.get(url, headers=headers)
        assert result.status_code == 200
        body = result.json()
        assert body["success"] is present
        if present:
            assert body["job"]["status"] == "running"  # Readback never recovers a dead owner.
            assert body["job"]["attempt_count"] == 1
            cross = client.get(url, headers={**headers, "X-Dataset-Tenant-ID": "other"}).json()
            assert cross["error_code"] == "dataset_permission_denied" and "job" not in cross
        else:
            assert body["error_code"] == "dataset_rebuild_readback_unavailable"
            assert not data.exists()
        monkeypatch.setattr(DatasetRepository, "read_rebuild_state", forbidden)
        denied = client.get(url, headers={**headers, "X-Dataset-Permissions": ""}).json()
        assert denied["error_code"] == "dataset_permission_denied" and "job" not in denied
        assert dataset_rag_module._dataset_rag_app_service is None
        after = {
            p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        }
        assert after == before


@pytest.mark.parametrize(
    "keys, value",
    [
        (("version",), 2),
        (("version",), True),
        (("datasets", "status", "dataset_id"), "other"),
        (("datasets", "status", "rebuild_jobs"), []),
        (("job_id",), "other"),
        (("dataset_id",), "other"),
        (("tenant_id",), 1),
        (("status",), []),
        (("status",), "unknown"),
        (("attempt_count",), float("inf")),
        (("attempt_count",), True),
        (("document_count",), -1),
        (("chunk_count",), 0.5),
        (("max_attempts",), 0),
        (("metadata_filter",), []),
        (("created_at",), None),
        (("updated_at",), ""),
    ],
)
def test_rebuild_status_rejects_corrupt_snapshot_without_fabricated_values(
    tmp_path, monkeypatch, keys, value
):
    import json

    path = tmp_path / "status.json"
    raw = _rebuild_status_snapshot(path)
    row = (
        raw
        if keys[0] in {"version", "datasets"}
        else raw["datasets"]["status"]["rebuild_jobs"]["job"]
    )
    for key in keys[:-1]:
        row = row[key]
    row[keys[-1]] = value
    path.write_text(json.dumps(raw).replace("Infinity", "1e999"), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv("DATASET_RAG_STORE_PATH", str(path))
    monkeypatch.setattr(dataset_rag_module, "_dataset_rag_app_service", None)
    access = DatasetAccessContext(tenant_id="reader", permissions=frozenset({"dataset.read"}))
    result = dataset_rag_module.read_dataset_rebuild_job("status", "job", access_context=access)
    assert result["error_code"] == "dataset_rebuild_readback_unavailable" and "job" not in result
    assert path.read_bytes() == before


def test_rebuild_status_reads_latest_atomic_generation_without_refreshing_service(tmp_path):
    import json

    path = tmp_path / "status.json"
    service = DatasetRagApplicationService(
        storage_path=path, rebuild_workers_enabled=False, vector_index_backend_name="none"
    )
    raw = _rebuild_status_snapshot(path)
    assert service.get_rebuild_job("status", "job")["job"]["status"] == "running"
    raw["datasets"]["status"]["rebuild_jobs"]["job"]["status"] = "completed"
    temporary = path.with_suffix(".next")
    temporary.write_text(json.dumps(raw), encoding="utf-8")
    temporary.replace(path)
    assert service.get_rebuild_job("status", "job")["job"]["status"] == "completed"
    assert not service._datasets
