"""Real CSV/SQLite ETL jobs exercise owner routing and terminal task outcomes."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import Workbook
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.application.elt import (
    llm_assist,
    llm_session_provider,
    service_draft,
    service_execution,
    service_preview,
    service_uploads,
)
from app.application.elt.errors import EltConflict, EltError
from app.application.elt.service import EltService
from app.application.elt.service_support import load_json
from app.application.elt.targets import get_adapter
from app.db import session as db_session
from app.db.db_base import Base
from app.db.models import Product, PurchaseUnit
from app.db.models.elt import EltRun, EltRunRow
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.infrastructure.llm.providers import registry
from app.infrastructure.tenant_scope import tenant_scope

CSV = "客户名称,电话\n隔离客户甲,13000000001\n隔离客户乙,13000000002\n".encode()


class ObservedExecutor(ThreadPoolExecutor):
    """Keep actual background execution, but make every worker exception observable."""

    def __init__(self):
        super().__init__(max_workers=1, thread_name_prefix="elt-boundary-test")
        self.futures = []

    def submit(self, fn, /, *args, **kwargs):
        future = super().submit(fn, *args, **kwargs)
        self.futures.append(future)
        return future


class FallbackProvider:
    provider_id = "fallback"
    is_configured = True

    def __init__(self):
        self.calls = 0

    async def chat_completion(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("owner request reached a different account's fallback")


@pytest.fixture
def preview_store(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'etl.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(db_session, "SessionLocal", factory)
    # Account sessions are read from the host authority, never the active Mod DB.
    monkeypatch.setattr("app.db.HostSessionLocal", factory)
    monkeypatch.setattr(service_uploads, "get_app_data_dir", lambda: str(tmp_path))
    monkeypatch.setenv("FHD_ELT_LLM", "on")
    monkeypatch.setenv("FHD_ELT_LLM_TIMEOUT", "2")
    monkeypatch.setenv("LLM_ROUTING_ORDER", "fallback")
    fallback = FallbackProvider()
    local_registry = registry.LLMProviderRegistry.__new__(registry.LLMProviderRegistry)
    local_registry._providers = {"fallback": fallback}
    monkeypatch.setattr(registry, "_registry", local_registry)
    with factory() as db:
        for owner in (7, 8):
            db.add(User(id=owner, username=f"isolated-{owner}", password="unused", tenant_id=1))
            db.add(
                UserSession(
                    session_id=f"isolated-session-{owner}",
                    user_id=owner,
                    tenant_id=1,
                    market_access_token=f"isolated-token-{owner}",
                    created_at=datetime.now(UTC) + timedelta(seconds=owner),
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                )
            )
        db.commit()
    llm_assist.clear_elt_llm_circuit()
    with ObservedExecutor() as executor, tenant_scope(1):
        for module in (service_preview, service_draft, service_execution):
            monkeypatch.setattr(module, "new_session", factory)
            monkeypatch.setattr(module, "EXECUTOR", executor)
        store = SimpleNamespace(
            factory=factory,
            executor=executor,
            service=EltService(),
            fallback=fallback,
            calls=[],
        )
        try:
            yield store
        finally:
            executor.shutdown(wait=True)
            llm_assist.clear_elt_llm_circuit()
            engine.dispose()


def install_provider(store, monkeypatch, outcome="success"):
    async def chat_completion(provider, messages, **kwargs):
        payload = next(message for message in messages if message.get("role") == "user")
        task = json.loads(payload["content"])["task"]
        store.calls.append((provider.owner_user_id, provider._token, task))
        assert "provider" not in kwargs and "conversation_service" not in kwargs
        if outcome == "type_error":
            raise TypeError("provider contract changed")
        if outcome == "missing_route":
            request = httpx.Request("GET", "https://isolated.invalid/resolve-chat-default")
            response = httpx.Response(400, request=request)
            raise httpx.HTTPStatusError("no configured model", request=request, response=response)
        if outcome == "invalid_json":
            content = "not a JSON response"
        elif task == "suggest_elt_field_mappings":
            content = json.dumps(
                {
                    "mappings": [
                        {
                            "source": "客户名称",
                            "target": "customer_name",
                            "confidence": 0.99,
                            "reason": "customer heading",
                        }
                    ]
                }
            )
        else:
            # A model recommending skip cannot override the deterministic new action.
            content = json.dumps(
                {"items": [{"index": i, "action": "skip", "reason": "advisory"} for i in range(2)]}
            )
        return {
            "choices": [{"message": {"content": content}}],
            "model": "isolated-owner-model",
        }

    monkeypatch.setattr(
        llm_session_provider.SessionMarketProvider, "chat_completion", chat_completion
    )


def create_preview(store, *, owner=7, target="customers", csv=CSV):
    with store.factory() as db:
        upload = store.service.save_upload(
            db,
            owner_user_id=owner,
            file_name="customers.csv",
            content_type="text/csv",
            stream=BytesIO(csv),
        )
        db.commit()
        result = store.service.create_preview(
            db, owner_user_id=owner, upload_id=upload["upload_id"], target_type=target
        )
    return result["id"]


def snapshot(store, run_id, owner=7):
    with store.factory() as db:
        run = db.get(EltRun, run_id)
        result = store.service.get_run(db, run_id=run_id, owner_user_id=owner)
        rows = db.query(EltRunRow).filter(EltRunRow.run_id == run_id).order_by(EltRunRow.id).all()
        result["persisted_rows"] = [
            {
                "normalized": load_json(row.normalized_json, {}),
                "advisory": load_json(row.llm_suggestion_json, {}),
                "action": row.final_action,
                "execution_status": row.execution_status,
            }
            for row in rows
        ]
        result["lease"] = (run.operation_kind, run.operation_token, run.operation_lease_until)
        result["error_code"] = run.error_code
        result["error_message"] = run.error_message
        return result


@pytest.mark.parametrize("state", ["fresh", "resume", "unreadable"])
def test_durable_identical_uploads_keep_each_approved_checkpoint(preview_store, monkeypatch, state):
    from pathlib import Path

    from app import db as app_db
    from app.application.agent_orchestrator import business_write_guard
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
    from app.application.agent_orchestrator.task_progress import task_progress_snapshot
    from app.application.elt import service as elt_service
    from app.application.elt import target_detection
    from app.application.tools import workflow_spreadsheet_scope
    from app.db.models.elt import EltUpload
    from app.domain.shared_services import tools_workflow_elt as elt
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    store = preview_store
    install_provider(store, monkeypatch)
    monkeypatch.setattr(elt_service, "get_elt_service", lambda: store.service)
    monkeypatch.setattr(app_db, "SessionLocal", store.factory)
    for module in (elt, workflow_spreadsheet_scope):
        monkeypatch.setattr(module, "_bound_actor", lambda _context: SimpleNamespace(id=7))
    monkeypatch.setattr(elt, "_resolve_template", lambda *_: ("auto", {}))
    monkeypatch.setattr(
        target_detection, "detect_elt_target", lambda *_, **__: {"target_type": "customers"}
    )
    monkeypatch.setattr(elt, "_finalize_import", lambda *_, **__: ({}, {}, ""))
    paths = []
    with store.factory() as db:
        for _ in range(2):
            upload = store.service.save_upload(
                db,
                owner_user_id=7,
                file_name="customers.csv",
                content_type="text/csv",
                stream=BytesIO(CSV),
            )
            paths.append(upload["upload_id"])
        db.commit()
        assert len(set(paths)) == 2
        assert len({db.get(EltUpload, path).sha256 for path in paths}) == 1
        if state == "unreadable":
            Path(db.get(EltUpload, paths[1]).storage_path).unlink()
    step = AgentStep(
        node_id="import",
        tool_id="elt_import",
        action="execute",
        params={"file_paths": paths},
        status="running",
    )
    run = AgentRun(user_id="7", message="导入两份已批准附件", status="running", steps=[step])
    context = {
        "user_id": 7,
        "tenant_id": 1,
        "run_id": run.run_id,
        "step_id": step.step_id,
        "durable_elt_batch": True,
    }
    run.metadata.update(runtime_context=context, plan={"metadata": {"durable_elt_batch": True}})
    monkeypatch.setattr(
        business_write_guard, "capture_worker_claim", lambda: (run.run_id, "worker", 1)
    )
    slots = elt.durable_elt_checkpoint_ids(run.run_id, step.step_id, paths)
    if state == "resume":
        can_start = elt._can_start_file_stage

        def budget_until_first_file_completes(_context):
            with store.factory() as db:
                first = db.get(EltRun, slots[paths[0]])
                return first is None or first.status != "completed"

        monkeypatch.setattr(elt, "_can_start_file_stage", budget_until_first_file_completes)
        partial = elt._preview_batch(paths, {}, context, write=True)
        assert partial["success"] is False and partial["deferred_count"] == 1
        assert partial["done_count"] == 1
        monkeypatch.setattr(elt, "_can_start_file_stage", can_start)
    result = elt._preview_batch(paths, {}, context, write=True)
    assert result["run_count"] == 2
    assert [item["file_path"] for item in result["results"]] == paths
    complete = state != "unreadable"
    assert result["success"] is complete
    assert result["done_count"] == (2 if complete else 1)
    assert result["data"]["executed_rows"] == 2
    with store.factory() as db:
        assert db.query(PurchaseUnit).count() == 2
    run.status = step.status = "completed" if complete else "failed"
    step.output = result
    progress = task_progress_snapshot(run, viewer=AgentPrincipal(user_id="7", tenant_id="1"))
    assert progress["total_units"] == 2
    assert progress["completed_units"] == (2 if complete else 1)
    assert progress["percent"] == (100 if complete else 50)
    assert step.params == {"file_paths": paths}, "the approved plan must retain both upload IDs"
    if complete:
        second = snapshot(store, slots[paths[1]])
        assert second["status"] == "completed"
        assert second["summary"]["executed"] == 0 and second["summary"]["skip"] == 2
        assert second["receipt"]["run_id"] == slots[paths[1]]
        assert second["receipt"]["executed_rows"] == 0
        assert all(row["action"] == "skip" for row in second["persisted_rows"])
        submitted = len(store.executor.futures)
        recovered = elt._preview_batch(paths, {}, context, write=True)
        assert recovered["success"] is True and recovered["done_count"] == 2
        assert len(store.executor.futures) == submitted
        with store.factory() as db:
            assert db.query(EltRun).count() == 2
            assert db.query(PurchaseUnit).count() == 2


@pytest.mark.parametrize("outcome", ["success", "missing_route", "invalid_json", "type_error"])
def test_real_csv_preview_preserves_owner_and_deterministic_rows(
    preview_store, monkeypatch, outcome
):
    store = preview_store
    install_provider(store, monkeypatch, outcome)
    run_id = create_preview(store)
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == "preview_ready"
    assert result["progress"] == 100 and result["total_rows"] == 2
    assert result["lease"] == (None, None, None)
    assert [row["normalized"]["customer_name"] for row in result["persisted_rows"]] == [
        "隔离客户甲",
        "隔离客户乙",
    ]
    assert [row["action"] for row in result["persisted_rows"]] == ["new", "new"]
    assert store.fallback.calls == 0
    assert store.calls and all(
        owner == 7 and token == "isolated-token-7" for owner, token, _ in store.calls
    )
    degraded = outcome != "success"
    mapping = result["source_features"]["llm_mapping"]
    assert mapping["degraded"] is degraded
    assert result["details"]["llm_degraded"] is degraded
    assert all(row["advisory"]["degraded"] is degraded for row in result["persisted_rows"])
    # Invalid JSON is a definite answer, not a transport/unknown-outcome failure.
    # It must not retry that task, but the independent row-advice task may run.
    # Provider failures open the owner circuit and suppress that second task.
    expected_tasks = ["suggest_elt_field_mappings"]
    if outcome in {"success", "invalid_json"}:
        expected_tasks.append("advise_elt_row_decisions")
    assert [task for _, _, task in store.calls] == expected_tasks
    if degraded:
        code = "ELT_LLM_OUTPUT_INVALID" if outcome == "invalid_json" else "ELT_LLM_UNAVAILABLE"
        assert mapping["degradation_code"] == code
        assert all(row["advisory"]["degradation_code"] == code for row in result["persisted_rows"])
    else:
        assert mapping["model"] == "isolated-owner-model"
        assert all(row["advisory"]["action"] == "skip" for row in result["persisted_rows"])
    with store.factory() as db:
        assert db.query(PurchaseUnit).count() == 0, "preview must not write business rows"
    with store.factory() as db, pytest.raises(EltError) as denied:
        store.service.get_run(db, run_id=run_id, owner_user_id=8)
    assert denied.value.code == "ELT_NOT_FOUND"
    assert snapshot(store, run_id)["persisted_rows"] == result["persisted_rows"]


def test_no_account_or_app_configuration_still_finishes_preview(preview_store, monkeypatch):
    from app.services import ai_conversation_service

    store = preview_store
    with store.factory() as db:
        db.query(UserSession).filter(UserSession.user_id == 7).update({"market_access_token": None})
        db.commit()
    store.fallback.is_configured = False
    monkeypatch.setattr(ai_conversation_service, "get_ai_conversation_service", lambda: None)
    run_id = create_preview(store)
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == "preview_ready" and result["total_rows"] == 2
    assert result["source_features"]["llm_mapping"]["degradation_code"] == "ELT_LLM_UNAVAILABLE"
    assert result["details"]["llm_degraded"] is True
    assert result["lease"] == (None, None, None)
    assert store.fallback.calls == 0


def test_unexpected_parser_error_is_persisted_and_releases_preview_lease(
    preview_store, monkeypatch
):
    def broken_parse(*_args, **_kwargs):
        raise TypeError("unexpected parser failure with private detail")

    monkeypatch.setattr(service_preview, "parse_file", broken_parse)
    run_id = create_preview(preview_store)
    preview_store.executor.futures[-1].result(timeout=10)
    result = snapshot(preview_store, run_id)
    assert result["status"] == result["stage"] == "failed"
    assert result["error_code"] == "ELT_INTERNAL_ERROR"
    assert "private detail" not in result["error_message"]
    assert result["lease"] == (None, None, None)
    assert result["persisted_rows"] == []
    assert run_id not in service_preview.SUBMITTED


def ready_preview(store, monkeypatch, *, target="customers"):
    monkeypatch.setenv("FHD_ELT_LLM", "off")
    run_id = create_preview(store, target=target)
    store.executor.futures[-1].result(timeout=10)
    assert snapshot(store, run_id)["status"] == "preview_ready"
    return run_id


def test_customer_products_csv_preview_and_confirmed_execution_persist_aggregate(
    preview_store, monkeypatch
):
    store = preview_store
    monkeypatch.setenv("FHD_ELT_LLM", "off")
    csv = (
        "客户名称,产品型号,产品名称,价格\n"
        "隔离联合客户,LOCAL-1,隔离产品甲,12.50\n"
        "\n"
        "合计,,,\n"
        "隔离联合客户,LOCAL-2,隔离产品乙,25.00\n"
    ).encode()
    run_id = create_preview(store, target="customer_products", csv=csv)
    store.executor.futures[-1].result(timeout=10)
    preview = snapshot(store, run_id)
    assert preview["status"] == "preview_ready" and preview["summary"]["new"] == 2
    chat_context = {
        "conversation_id": "conversation-1",
        "turn_id": "turn-1",
        "run_id": "agent-run-1",
        "step_id": "step-1",
    }
    with store.factory() as db:
        assert db.query(PurchaseUnit).count() == db.query(Product).count() == 0
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision=preview["preview_revision"],
            chat_context=chat_context,
        )
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == "completed" and result["summary"]["executed"] == 2
    assert result["lease"] == (None, None, None)
    with store.factory() as db:
        with pytest.raises(EltConflict, match="请先完成预演再执行"):
            store.service.execute(
                db,
                run_id=run_id,
                owner_user_id=7,
                confirmed=True,
                valid_rows_only=False,
                preview_revision=preview["preview_revision"],
                chat_context={**chat_context, "turn_id": "other-turn"},
            )
        assert load_json(db.get(EltRun, run_id).summary_json, {})["chat_import_origin"] == {
            **chat_context,
            "mod_id": "",
        }
        customer = db.query(PurchaseUnit).one()
        assert customer.unit_name == "隔离联合客户"
        products = db.query(Product).order_by(Product.model_number).all()
        assert [(row.unit, row.model_number, row.name, row.price) for row in products] == [
            (customer.unit_name, "LOCAL-1", "隔离产品甲", Decimal("12.50")),
            (customer.unit_name, "LOCAL-2", "隔离产品乙", Decimal("25.00")),
        ]
        rolled_back = store.service.rollback(db, run_id=run_id, owner_user_id=7)
        assert rolled_back["rollback_status"] == "completed"
    with store.factory() as db:
        assert db.query(PurchaseUnit).count() == db.query(Product).count() == 0
    assert snapshot(store, run_id)["lease"] == (None, None, None)


def test_one_sheet_row_splits_into_two_products_and_keeps_the_total_out(preview_store, monkeypatch):
    store = preview_store
    monkeypatch.setenv("FHD_ETL_LLM", "off")
    book = Workbook()
    sheet = book.active
    sheet.title = "并列"
    sheet.append(
        [
            "客户名称",
            "产品型号",
            "产品名称",
            "价格",
            None,
            "客户名称",
            "产品型号",
            "产品名称",
            "价格",
        ]
    )
    sheet.append(["左客户", "L-1", "左产品", 10, None, "右客户", "R-1", "右产品", 20])
    sheet.append(["备注：不要入库", None, None, None, None, None, None, None, None])
    payload = BytesIO()
    book.save(payload)
    with store.factory() as db:
        upload = store.service.save_upload(
            db,
            owner_user_id=7,
            file_name="side-by-side.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            stream=BytesIO(payload.getvalue()),
        )
        db.commit()
        run_id = store.service.create_preview(
            db, owner_user_id=7, upload_id=upload["upload_id"], target_type="customer_products"
        )["id"]
    store.executor.futures[-1].result(timeout=10)
    preview = snapshot(store, run_id)
    assert preview["status"] == "preview_ready"
    with store.factory() as db:
        run = db.get(EltRun, run_id)
        features = load_json(run.source_features_json, {})
        rows = db.query(EltRunRow).filter(EltRunRow.run_id == run_id).order_by(EltRunRow.id).all()
        split = [
            (
                row.source_row,
                row.source_slice,
                load_json(row.provenance_json, {}).get("table_id"),
                load_json(row.normalized_json, {}).get("customer_name"),
                load_json(row.normalized_json, {}).get("model_number"),
                load_json(row.normalized_json, {}).get("name"),
            )
            for row in rows
        ]
    assert split == [
        (2, 0, "并列!T1", "左客户", "L-1", "左产品"),
        (2, 1, "并列!T2", "右客户", "R-1", "右产品"),
    ]
    assert [(item["row"], item["role"]) for item in features["excluded_rows"]] == [(3, "note")]
    with store.factory() as db:
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision=preview["preview_revision"],
        )
    store.executor.futures[-1].result(timeout=10)
    with store.factory() as db:
        products = db.query(Product).order_by(Product.model_number).all()
        assert [(row.unit, row.model_number, row.name, row.price) for row in products] == [
            ("左客户", "L-1", "左产品", Decimal("10")),
            ("右客户", "R-1", "右产品", Decimal("20")),
        ]
        assert sorted(row.unit_name for row in db.query(PurchaseUnit).all()) == ["右客户", "左客户"]


def test_rollback_repairs_current_tenant_and_leaves_the_other_tenant(preview_store, monkeypatch):
    store = preview_store
    monkeypatch.setenv("FHD_ETL_LLM", "off")
    csv = ("客户名称,产品型号,产品名称,价格\n本租户客户,LOCAL-1,本租户产品,12.50\n").encode()
    run_id = create_preview(store, target="customer_products", csv=csv)
    store.executor.futures[-1].result(timeout=10)
    preview = snapshot(store, run_id)
    with store.factory() as db:
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision=preview["preview_revision"],
        )
    store.executor.futures[-1].result(timeout=10)
    with store.factory() as db:
        own = db.query(PurchaseUnit).one()
        assert own.unit_name == "本租户客户" and own.tenant_id == 1
        with db.get_bind().begin() as conn:
            conn.execute(
                text(
                    "insert into purchase_units (unit_name, tenant_id, is_active, version) "
                    "values ('租户二原客户', 2, 1, 1)"
                )
            )
        rolled_back = store.service.rollback(db, run_id=run_id, owner_user_id=7)
        assert rolled_back["rollback_status"] == "completed"
        assert db.query(PurchaseUnit).count() == db.query(Product).count() == 0
        with db.get_bind().connect() as conn:
            foreign = conn.execute(
                text("select unit_name, tenant_id from purchase_units where tenant_id = 2")
            ).one()
        assert foreign.unit_name == "租户二原客户" and foreign.tenant_id == 2


def test_unexpected_revalidation_error_fails_and_releases_lease(preview_store, monkeypatch):
    store = preview_store
    run_id = ready_preview(store, monkeypatch)

    def broken_revalidate(*_args, **_kwargs):
        raise TypeError("unexpected revalidation failure")

    monkeypatch.setattr(store.service, "_revalidate_existing_rows", broken_revalidate)
    with store.factory() as db:
        store.service.update_draft(
            db, run_id=run_id, owner_user_id=7, patch={"validation_rules": []}
        )
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == result["stage"] == "failed"
    assert result["error_code"] == "ELT_INTERNAL_ERROR"
    assert result["lease"] == (None, None, None)
    assert run_id not in service_draft.SUBMITTED


def test_unexpected_database_execution_error_rolls_back_chunk_without_replay(
    preview_store, monkeypatch
):
    store = preview_store
    run_id = ready_preview(store, monkeypatch)
    adapter = get_adapter("customers")
    execute_row = adapter.execute_row
    calls = []

    def write_then_fail(db, data, **kwargs):
        calls.append(data["customer_name"])
        result = execute_row(db, data, **kwargs)
        if len(calls) == 2:
            raise TypeError("adapter failed after SQL flush")
        return result

    monkeypatch.setattr(adapter, "execute_row", write_then_fail)
    reviewed = snapshot(store, run_id)
    with store.factory() as db:
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision=reviewed["preview_revision"],
        )
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == "failed" and result["error_code"] == "ELT_INTERNAL_ERROR"
    assert result["lease"] == (None, None, None)
    assert calls == ["隔离客户甲", "隔离客户乙"], "unexpected errors must not replay writes"
    assert all(row["execution_status"] != "success" for row in result["persisted_rows"])
    with store.factory() as db:
        assert db.query(PurchaseUnit).count() == 0


def test_unexpected_external_batch_error_retains_unknown_outcome_and_rejects_retry(
    preview_store, monkeypatch
):
    store = preview_store
    run_id = ready_preview(store, monkeypatch, target="export_csv")
    calls = []

    def external_then_fail(rows, context):
        calls.append(list(rows))
        raise TypeError("external result contract changed after dispatch")

    monkeypatch.setattr(get_adapter("export_csv"), "execute_batch", external_then_fail)
    reviewed = snapshot(store, run_id)
    with store.factory() as db:
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision=reviewed["preview_revision"],
        )
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == result["stage"] == "outcome_unknown"
    assert result["error_code"] == "ELT_OUTCOME_UNKNOWN"
    assert result["lease"][0] == "batch_execute" and all(result["lease"])
    assert len(calls) == 1 and len(calls[0]) == 2
    with store.factory() as db, pytest.raises(EltError) as error:
        store.service.retry(db, run_id=run_id, owner_user_id=7)
    assert error.value.code == "ELT_RETRY_NOT_ALLOWED"
    assert len(calls) == 1 and run_id not in service_execution.SUBMITTED


@pytest.mark.parametrize("exception", [KeyboardInterrupt, SystemExit])
def test_process_control_exceptions_are_not_translated_to_application_failure(
    preview_store, monkeypatch, exception
):
    def interrupted_parse(*_args, **_kwargs):
        raise exception("test process control")

    monkeypatch.setattr(service_preview, "parse_file", interrupted_parse)
    run_id = create_preview(preview_store)
    with pytest.raises(exception):
        preview_store.executor.futures[-1].result(timeout=10)
    result = snapshot(preview_store, run_id)
    assert result["status"] == "previewing" and result["error_code"] is None
    assert run_id not in service_preview.SUBMITTED


def test_empty_preview_is_not_confirmable(preview_store):
    store = preview_store
    run_id = create_preview(store, csv="客户名称,电话\n".encode())
    store.executor.futures[-1].result(timeout=10)
    result = snapshot(store, run_id)
    assert result["status"] == "preview_ready"
    assert result["total_rows"] == 0
    assert result["preview_revision"] is None
    assert result["details"]["empty_preview"]["code"] == "ELT_PREVIEW_EMPTY"
    reconciliation = result["details"]["row_reconciliation"]
    assert reconciliation["original_rows"] == reconciliation["recognized_rows"] == 0
    assert any(item["code"] == "ELT_NO_DATA_ROWS" for item in reconciliation["differences"])
    with store.factory() as db, pytest.raises(EltConflict) as error:
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision="a" * 64,
        )
    assert error.value.code == "ELT_PREVIEW_EMPTY"


def test_ambiguous_mapping_blocks_import_until_confirmed(preview_store):
    store = preview_store
    run_id = create_preview(store)
    store.executor.futures[-1].result(timeout=10)
    current = snapshot(store, run_id)
    mappings = current["draft"]["field_mappings"]
    mappings[0]["confidence"] = 0.84
    mappings[0]["confirmed"] = False
    with store.factory() as db:
        store.service.update_draft(
            db, run_id=run_id, owner_user_id=7, patch={"field_mappings": mappings}
        )
    store.executor.futures[-1].result(timeout=10)
    reviewed = snapshot(store, run_id)
    assert reviewed["preview_revision"]
    with store.factory() as db, pytest.raises(EltConflict) as error:
        store.service.execute(
            db,
            run_id=run_id,
            owner_user_id=7,
            confirmed=True,
            valid_rows_only=False,
            preview_revision=reviewed["preview_revision"],
        )
    assert error.value.code == "ELT_MAPPING_CONFIRMATION_REQUIRED"
    mappings[0]["confirmed"] = True
    with store.factory() as db:
        store.service.update_draft(
            db, run_id=run_id, owner_user_id=7, patch={"field_mappings": mappings}
        )
    store.executor.futures[-1].result(timeout=10)
    confirmed = snapshot(store, run_id)
    assert confirmed["preview_revision"] not in {None, reviewed["preview_revision"]}


def test_r02_marking_an_empty_preview_as_a_row_is_rejected(preview_store, monkeypatch):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from app.application.elt.service_execution import ExecutionServiceMixin
    from app.db.models.elt import EltRun

    original = ExecutionServiceMixin.execute

    def pretend_one_row(self, db, *args, **kwargs):
        run = db.get(EltRun, kwargs["run_id"])
        run.total_rows = 1
        db.flush()
        return original(self, db, *args, **kwargs)

    monkeypatch.setattr(ExecutionServiceMixin, "execute", pretend_one_row)
    with pytest.raises(AssertionError) as caught:
        test_empty_preview_is_not_confirmable(preview_store)
    assert "ELT_PREVIEW_EMPTY" in str(caught.value)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    restored = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_application/test_etl_preview_task_boundaries.py::test_empty_preview_is_not_confirmable",
            "-q",
            "-o",
            "addopts=",
            "--tb=line",
        ],
        cwd=str(Path(__file__).resolve().parents[2]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restored.returncode == 0, restored.stdout + restored.stderr
