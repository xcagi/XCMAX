"""知识库来源定时同步：环境开关、单轮执行、多库汇总与线程启停。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.application.dataset_rag import auto_sync_scheduler
from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

_ORIGINAL = "退款政策：签收后七天内可以申请退款。" * 5


def _ctx() -> DatasetAccessContext:
    return DatasetAccessContext(
        actor_id="alice",
        tenant_id="t1",
        permissions=frozenset({"dataset.read", "dataset.write"}),
        is_admin=False,
    )


def _service(tmp_path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )


def _seed(
    service: DatasetRagApplicationService,
    dataset_id: str,
    source: str,
    *,
    access=None,
    authorized=False,
) -> str:
    access = access or _ctx()
    metadata = {
        "source_kind": "url",
        "source_ref": f"https://docs.example.com/{dataset_id}/{source}",
    }
    if authorized:
        from app.application.dataset_rag.source_authority import bind_source_authority

        bind_source_authority(
            metadata,
            storage_path=service._repository.storage_path,
            dataset_id=dataset_id,
            tenant_id=access.tenant_id,
            access_context=access,
        )
    result = service.ingest_document(
        dataset_id=dataset_id,
        source=source,
        text=_ORIGINAL,
        tenant_id=access.tenant_id,
        metadata=metadata,
        access_context=access,
    )
    assert result["success"] is True
    return result["document"]["document_id"]


def test_interval_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XCAGI_KB_AUTO_REFRESH_HOURS", raising=False)
    assert auto_sync_scheduler.auto_refresh_interval_hours() == 24.0

    monkeypatch.setenv("XCAGI_KB_AUTO_REFRESH_HOURS", "bad")
    assert auto_sync_scheduler.auto_refresh_interval_hours() == 0.0

    monkeypatch.setenv("XCAGI_KB_AUTO_REFRESH_HOURS", "2.5")
    assert auto_sync_scheduler.auto_refresh_interval_hours() == 2.5


def test_run_once_is_skipped_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCAGI_KB_AUTO_REFRESH_HOURS", "0")

    assert auto_sync_scheduler.run_due_source_sync_once() == {
        "skipped": True,
        "reason": "disabled",
    }


def test_run_once_passes_interval_to_service() -> None:
    fake = SimpleNamespace(refresh_all_due_sources=Mock(return_value={"processed": 2}))

    with patch(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
        return_value=fake,
    ):
        outcome = auto_sync_scheduler.run_due_source_sync_once(interval_hours=6)

    assert outcome == {"processed": 2}
    fake.refresh_all_due_sources.assert_called_once_with(max_age_hours=6)


def test_run_once_swallows_recoverable_errors() -> None:
    def _boom(**_kwargs):
        raise OSError("store unavailable")

    fake = SimpleNamespace(refresh_all_due_sources=_boom)
    with patch(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
        return_value=fake,
    ):
        outcome = auto_sync_scheduler.run_due_source_sync_once(interval_hours=1)

    assert outcome["success"] is False
    assert outcome["error"] == "OSError"


def test_refresh_all_due_sources_aggregates_then_skips_fresh(tmp_path, trusted_actor) -> None:
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    access = agent_dataset_access_context(
        trusted_actor(permissions=["dataset.read", "dataset.write"]).context
    )
    service = _service(tmp_path)
    _seed(service, "kb1", "退款.md", access=access, authorized=True)
    _seed(service, "kb2", "退款.md", access=access, authorized=True)

    page = SimpleNamespace(text=_ORIGINAL, title="页面", url="https://docs.example.com")
    with patch("app.infrastructure.document_parsing.web_fetch.fetch_url_text", return_value=page):
        first = service.refresh_all_due_sources(max_age_hours=24)
        second = service.refresh_all_due_sources(max_age_hours=24)

    assert first["datasets"] == 2
    assert first["processed"] == 2
    assert first["unchanged"] == 2
    assert second["processed"] == 0
    assert second["fresh"] == 2


def test_status_reports_source_sync_health(tmp_path) -> None:
    service = _service(tmp_path)
    _seed(service, "kb1", "退款.md")
    service.ingest_document(
        dataset_id="kb1",
        source="内联.md",
        text="内联内容没有外部坐标。",
        tenant_id="t1",
        access_context=_ctx(),
    )

    before = service.status("kb1", tenant_id="t1", access_context=_ctx())["source_sync"]
    assert before["refreshable_documents"] == 1
    assert before["never_synced"] == 1
    assert before["last_synced_at"] == ""

    page = SimpleNamespace(text=_ORIGINAL, title="页面", url="https://docs.example.com")
    with patch("app.infrastructure.document_parsing.web_fetch.fetch_url_text", return_value=page):
        service.refresh_documents("kb1", tenant_id="t1", access_context=_ctx())

    after = service.status("kb1", tenant_id="t1", access_context=_ctx())["source_sync"]
    assert after["refreshable_documents"] == 1
    assert after["never_synced"] == 0
    assert after["last_synced_at"]


def test_scheduler_start_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCAGI_KB_AUTO_REFRESH_HOURS", "0")
    assert auto_sync_scheduler.start_auto_sync_scheduler() is False

    monkeypatch.delenv("XCAGI_KB_AUTO_REFRESH_HOURS", raising=False)
    monkeypatch.setattr(auto_sync_scheduler, "INITIAL_DELAY_SECONDS", 30)
    try:
        assert auto_sync_scheduler.start_auto_sync_scheduler() is True
        assert auto_sync_scheduler.start_auto_sync_scheduler() is True
    finally:
        auto_sync_scheduler.stop_auto_sync_scheduler()
    assert auto_sync_scheduler.start_auto_sync_scheduler() is True
    auto_sync_scheduler.stop_auto_sync_scheduler()


def _authorized_source(tmp_path, trusted_actor):
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    actor = trusted_actor(permissions=["dataset.read", "dataset.write"])
    access = agent_dataset_access_context(actor.context)
    service = _service(tmp_path)
    doc_id = _seed(service, "kb", "source", access=access, authorized=True)
    return service, actor, access, doc_id


def test_inline_coordinates_or_forged_sql_pointer_do_not_create_source_grant(
    tmp_path, trusted_actor
):
    from app.application.dataset_rag.source_authority import AUTHORITY_EVENT, AUTHORITY_KEY
    from app.db.models.neuro_event_log import NeuroEventLog
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    actor = trusted_actor(permissions=["dataset.read", "dataset.write"])
    access = agent_dataset_access_context(actor.context)
    service = _service(tmp_path)
    doc_id = _seed(service, "kb", "inline", access=access)
    with service._repository.lock:
        doc = service._repository.datasets["kb"].documents[doc_id]
        assert AUTHORITY_KEY not in doc.metadata
        doc.metadata[AUTHORITY_KEY] = 999999
        service._repository._persist_locked()
    with patch("app.infrastructure.document_parsing.web_fetch.fetch_url_text") as fetch:
        assert service.refresh_all_due_sources()["blocked"] == 1
    fetch.assert_not_called()
    with actor.factory() as db:
        assert db.query(NeuroEventLog).filter_by(event_type=AUTHORITY_EVENT).count() == 0


@pytest.mark.parametrize("revocation", ["session", "permission", "tenant", "source", "disabled"])
def test_original_sql_source_authority_and_current_scope_are_required(
    tmp_path, trusted_actor, revocation
):
    from app.db.models.permission import Role
    from app.db.models.user import Session, User

    service, actor, _access, doc_id = _authorized_source(tmp_path, trusted_actor)
    if revocation in {"source", "disabled"}:
        with service._repository.lock:
            metadata = service._repository.datasets["kb"].documents[doc_id].metadata
            metadata["source_ref" if revocation == "source" else "source_auto_refresh"] = (
                "https://other.example.com/private" if revocation == "source" else False
            )
            service._repository._persist_locked()
    else:
        with actor.factory.begin() as db:
            if revocation == "session":
                db.delete(db.get(Session, actor.session_row_id))
            elif revocation == "tenant":
                db.get(User, actor.user_id).tenant_id = 99
            else:
                db.query(Role).filter_by(name="user").one().permissions = []
    with patch("app.infrastructure.document_parsing.web_fetch.fetch_url_text") as fetch:
        result = service.refresh_all_due_sources()
    assert result["processed"] == 0
    fetch.assert_not_called()


def test_numeric_actor_or_api_context_without_sealed_session_cannot_mint_sql_authority(
    tmp_path, trusted_actor
):
    from dataclasses import replace

    from app.application.dataset_rag.source_authority import AUTHORITY_KEY, bind_source_authority
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    actor = trusted_actor(permissions=["dataset.read", "dataset.write"])
    context = agent_dataset_access_context(actor.context)
    for access in (
        replace(context, source_authorization={}),
        replace(context, actor_id="api:1"),
        replace(context, permissions=frozenset({"dataset.read"})),
    ):
        metadata = {"source_kind": "url", "source_ref": "https://docs.example.com/secret"}
        bind_source_authority(
            metadata,
            storage_path=tmp_path / "datasets.json",
            dataset_id="kb",
            tenant_id=access.tenant_id,
            access_context=access,
        )
        assert AUTHORITY_KEY not in metadata


def test_failed_source_backoff_survives_reopen_and_does_not_block_next_source(
    tmp_path, trusted_actor
):
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    actor = trusted_actor(permissions=["dataset.read", "dataset.write"])
    access = agent_dataset_access_context(actor.context)
    service = _service(tmp_path)
    _seed(service, "a-bad", "source", access=access, authorized=True)
    _seed(service, "b-good", "source", access=access, authorized=True)
    calls = []

    def fetch(url):
        calls.append(url)
        if "/a-bad/" in url:
            raise ValueError("injected disconnect")
        return SimpleNamespace(text=_ORIGINAL, title="ok", url=url)

    with patch("app.infrastructure.document_parsing.web_fetch.fetch_url_text", fetch):
        first = service.refresh_all_due_sources(total_limit=1)
        reopened = _service(tmp_path)
        second = reopened.refresh_all_due_sources(total_limit=1)
    assert first["failed"] == 1
    assert second["unchanged"] == 1 and second["deferred"] == 1
    assert len(calls) == 2


@pytest.mark.parametrize("changed", [False, True])
def test_network_return_after_document_change_cannot_replace_current_snapshot(
    tmp_path, trusted_actor, changed
):
    service, actor, _access, doc_id = _authorized_source(tmp_path, trusted_actor)

    def fetch(url):
        with service._repository.lock:
            service._repository.datasets["kb"].documents[doc_id].metadata["source_auto_refresh"] = (
                False
            )
            service._repository._persist_locked()
        return SimpleNamespace(text=_ORIGINAL + ("new" if changed else ""), title="ok", url=url)

    with patch("app.infrastructure.document_parsing.web_fetch.fetch_url_text", fetch):
        result = service.refresh_all_due_sources(total_limit=1)
    assert result["failed"] == 1 and result["changed"] == 0
    with service._repository.lock:
        doc = service._repository.datasets["kb"].documents[doc_id]
        assert doc.version == 1
        assert doc.metadata["source_auto_refresh"] is False
        assert "last_source_sync_at" not in doc.metadata


@pytest.mark.parametrize("fence", ["stop", "session", "lease", "deadline"])
def test_late_vector_return_cannot_publish_after_source_fence(
    tmp_path, trusted_actor, monkeypatch, fence
):
    import threading

    from app.db.models.task_lifecycle import TaskLifecycleRecord
    from app.db.models.user import Session
    from app.infrastructure.document_parsing import request_budget

    service, actor, _access, doc_id = _authorized_source(tmp_path, trusted_actor)
    stopped = threading.Event()
    before = service._repository.storage_path.read_bytes()

    def vector(_state):
        if fence == "stop":
            stopped.set()
        elif fence == "deadline":
            original = request_budget.time.monotonic
            monkeypatch.setattr(request_budget.time, "monotonic", lambda: original() + 30)
        else:
            with actor.factory.begin() as db:
                if fence == "session":
                    db.delete(db.get(Session, actor.session_row_id))
                else:
                    for row in db.query(TaskLifecycleRecord).filter_by(
                        module="observation.source_sync"
                    ):
                        row.body_json = "{}"

    monkeypatch.setattr(service._vector, "_sync_vector_index_locked", vector)
    with patch(
        "app.infrastructure.document_parsing.web_fetch.fetch_url_text",
        return_value=SimpleNamespace(
            text=_ORIGINAL + "updated", title="ok", url="https://docs.example.com"
        ),
    ):
        result = service.refresh_all_due_sources(total_limit=1, stopped=stopped.is_set)
    assert result["changed"] == 0 and result["failed"] == 1
    assert service._repository.storage_path.read_bytes() == before
    assert service._repository.read_committed_dataset("kb")["documents"][doc_id]["version"] == 1


def test_dispatcher_source_health_never_fetches_and_retains_live_stopping_worker(monkeypatch):
    import threading

    monkeypatch.delenv("XCAGI_KB_AUTO_REFRESH_HOURS", raising=False)
    thread = SimpleNamespace(is_alive=lambda: True, join=lambda **kwargs: None)
    monkeypatch.setattr(auto_sync_scheduler, "_thread", thread)
    monkeypatch.setattr(auto_sync_scheduler, "_stop_event", threading.Event())
    monkeypatch.setattr(
        auto_sync_scheduler,
        "run_due_source_sync_once",
        lambda **kw: pytest.fail("dispatcher performed source I/O"),
    )
    monkeypatch.setattr(auto_sync_scheduler, "_last_tick_started", 0)
    monkeypatch.setattr(auto_sync_scheduler, "_last_tick_completed", 1)
    monkeypatch.setattr(auto_sync_scheduler, "_last_outcome", {"status": "blocked", "blocked": 1})
    assert auto_sync_scheduler.ensure_source_observer()["status"] == "blocked"
    auto_sync_scheduler.stop_auto_sync_scheduler()
    assert auto_sync_scheduler.ensure_source_observer()["status"] == "stopping"
    assert auto_sync_scheduler._thread is thread


def test_acl_admin_downgrade_during_vector_write_does_not_publish(
    tmp_path, trusted_actor, monkeypatch
):
    from app.db.models.permission import Role
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    actor = trusted_actor(permissions=["dataset.read", "dataset.write", "dataset.admin"])
    access = agent_dataset_access_context(actor.context)
    service = _service(tmp_path)
    doc_id = _seed(service, "kb", "restricted", access=access, authorized=True)
    with service._repository.lock:
        service._repository.datasets["kb"].documents[doc_id].metadata["acl"] = {
            "deny_actors": [str(actor.user_id)]
        }
        service._repository._persist_locked()
    before = service._repository.storage_path.read_bytes()

    def revoke_admin(_state):
        with actor.factory.begin() as db:
            role = db.query(Role).filter_by(name="user").one()
            role.permissions = [
                permission for permission in role.permissions if permission.code != "dataset.admin"
            ]

    monkeypatch.setattr(service._vector, "_sync_vector_index_locked", revoke_admin)
    with patch(
        "app.infrastructure.document_parsing.web_fetch.fetch_url_text",
        return_value=SimpleNamespace(
            text=_ORIGINAL + "updated", title="ok", url="https://docs.example.com"
        ),
    ):
        result = service.refresh_all_due_sources(total_limit=1)
    assert result["failed"] == 1 and result["changed"] == 0
    assert service._repository.storage_path.read_bytes() == before


def test_authorized_remote_import_automatically_binds_original_sql_source(
    tmp_path, trusted_actor, monkeypatch
):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from app.application.dataset_rag.source_authority import AUTHORITY_EVENT, AUTHORITY_KEY
    from app.db.models.neuro_event_log import NeuroEventLog
    from app.fastapi_routes.knowledge.document_routes import DocumentRoutes
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    actor = trusted_actor(permissions=["dataset.read", "dataset.write"])
    service = _service(tmp_path)
    monkeypatch.setattr(
        "app.application.dataset_rag.document_lifecycle.agent_ingest_read_repository",
        lambda: service._repository,
    )
    access = agent_dataset_access_context(actor.context)

    def dispatch(**kwargs):
        return JSONResponse(service.ingest_document(**kwargs["params"], access_context=access))

    routes = DocumentRoutes(dispatch=lambda: dispatch, uploads=lambda: None)
    app = FastAPI()
    app.include_router(routes.ingestion)
    with patch(
        "app.infrastructure.document_parsing.web_fetch.fetch_url_text",
        return_value=SimpleNamespace(
            text=_ORIGINAL, title="remote", url="https://docs.example.com/source"
        ),
    ):
        with TestClient(app, headers=actor.headers) as client:
            response = client.post(
                "/datasets/kb/documents", json={"url": "https://docs.example.com/source"}
            )
    assert response.status_code == 200
    event_id = response.json()["document"]["metadata"][AUTHORITY_KEY]
    with actor.factory() as db:
        row = db.get(NeuroEventLog, event_id)
        assert row.event_type == AUTHORITY_EVENT and row.side_effect == "source_authorized"
    with patch(
        "app.infrastructure.document_parsing.web_fetch.fetch_url_text",
        return_value=SimpleNamespace(
            text=_ORIGINAL, title="remote", url="https://docs.example.com/source"
        ),
    ):
        assert service.refresh_all_due_sources()["unchanged"] == 1


def test_transient_authority_read_does_not_remove_original_source_grant(
    tmp_path, trusted_actor, monkeypatch
):
    from app.application.dataset_rag import source_authority

    service, _actor, _access, _doc_id = _authorized_source(tmp_path, trusted_actor)
    before = service._repository.storage_path.read_bytes()
    original = source_authority.source_access

    def read(snapshot, **kwargs):
        # Retain checks metadata + tenant; the automatic readback has the original document too.
        if "document_id" not in snapshot:
            raise OSError("injected SQL outage during retained authority read")
        return original(snapshot, **kwargs)

    monkeypatch.setattr(source_authority, "source_access", read)
    with patch(
        "app.infrastructure.document_parsing.web_fetch.fetch_url_text",
        return_value=SimpleNamespace(
            text=_ORIGINAL + "updated", title="ok", url="https://docs.example.com"
        ),
    ):
        result = service.refresh_all_due_sources(total_limit=1)
    assert result["failed"] == 1 and result["changed"] == 0
    assert service._repository.storage_path.read_bytes() == before
