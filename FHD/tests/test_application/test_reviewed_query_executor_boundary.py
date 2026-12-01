"""Actual two-action executor policies; no alternate executor or ledger hook."""

from copy import deepcopy
from datetime import timedelta

import pytest
from fastapi import HTTPException

from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.infrastructure.chat_stream_lifetime import (
    StreamObservationTimeout,
    StreamReceiptPersistenceError,
)
from app.infrastructure.tenant_scope import current_tenant_id, tenant_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def dispatch_calls(monkeypatch):
    calls = []

    def dispatch(tool, action, params):
        calls.append((tool, action, current_tenant_id()))
        return {"success": True, "data": []}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    return calls


def execute(actor=None, tool="finance", action="ledger_query", params=None, context=None):
    ctx = actor.context if actor is not None else {}
    return AgentToolExecutor().execute(
        AgentStep(node_id="reviewed-query", tool_id=tool, action=action, params=params or {}),
        runtime_context=ctx if context is None else context,
    )


@pytest.mark.parametrize(
    "tool,action", [("finance", "ledger_query"), ("inventory", "query_transactions")]
)
def test_finance_exact_grant_restores_signed_scope_and_ambient_scope(
    trusted_actor, dispatch_calls, tool, action
):
    actor = trusted_actor(permissions=[f"tool.{tool}.{action}"])
    with tenant_scope(99):
        assert execute(actor, tool=tool, action=action)["success"]
        assert current_tenant_id() == 99
    assert dispatch_calls == [(tool, action, 7)]


@pytest.mark.parametrize(
    "tool,action,params,permission",
    [
        ("finance", "ledger_query", {}, "tool.finance.ledger_query"),
        ("inventory", "query_transactions", {}, "tool.inventory.query_transactions"),
        ("elt_import", "preview", {"file_path": "owned.xlsx"}, "elt.execute"),
    ],
)
def test_personal_license_cannot_reuse_business_tool_grant(
    trusted_actor, dispatch_calls, tool, action, params, permission
):
    from app.db.models.user import User

    actor = trusted_actor(permissions=[permission])
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).account_tier = "personal"
    result = execute(actor, tool=tool, action=action, params=params)
    assert result["error_code"] == "tool_permission_denied"
    assert dispatch_calls == []


@pytest.mark.parametrize(
    "tool,action", [("finance", "ledger_query"), ("inventory", "query_transactions")]
)
@pytest.mark.parametrize(
    "kind",
    ["anonymous", "forged", "expired", "tenant", "mod", "grant", "revoked", "tenant-role", "admin"],
)
def test_untrusted_or_ungranted_finance_never_queries(
    trusted_actor, dispatch_calls, kind, tool, action
):
    from app.db.models.permission import Role
    from app.db.models.user import Session
    from app.utils.time import utc_now_naive

    permission = f"tool.{tool}.{action}"
    actor = trusted_actor(permissions=[permission])
    ctx = deepcopy(actor.context)
    if kind == "anonymous":
        ctx = {}
    elif kind == "forged":
        ctx["_actor_authorization"]["proof"] = "forged"
    elif kind == "tenant":
        ctx["tenant_id"] = "8"
    elif kind == "mod":
        ctx["mod_id"] = "not-entitled"
    elif kind == "expired":
        with actor.factory.begin() as db:
            db.get(Session, actor.session_row_id).expires_at = utc_now_naive() - timedelta(
                seconds=1
            )
    elif kind == "grant":
        ctx = trusted_actor(role="no-grant", permissions=[]).context
    elif kind == "revoked":
        with actor.factory.begin() as db:
            db.query(Role).filter_by(name="user").one().permissions = []
    elif kind == "tenant-role":
        ctx = trusted_actor(role="tenant:7:reader", permissions=[permission]).context
    else:
        # Existing permission row from the first actor would be visible to admin;
        # remove it in this isolated fixture to prove there is no unconditional bypass.
        from app.db.models.permission import Permission

        with actor.factory.begin() as db:
            db.query(Permission).delete()
        ctx = trusted_actor(tenant_id=None, role="admin", tier="admin", permissions=[]).context
    with tenant_scope(99):
        result = execute(context=ctx, tool=tool, action=action)
        assert result["success"] is False and "exists" not in result
        assert current_tenant_id() == 99
    assert dispatch_calls == []


@pytest.mark.parametrize(
    "tool,action", [("finance", "ledger_query"), ("inventory", "query_transactions")]
)
def test_identity_override_and_mod_scope_do_not_change_principal(
    trusted_actor, dispatch_calls, tool, action
):
    actor = trusted_actor(mod_id="synthetic-mod", permissions=[f"tool.{tool}.{action}"])
    assert execute(actor, tool=tool, action=action)["success"]
    for field, value in {
        "tenant_id": 8,
        "user_id": 999,
        "_runtime_context": {"tenant_id": 8},
        "_actor_authorization": {"proof": "forged"},
        "_mod_authorization": {"mod_id": "ungranted"},
    }.items():
        assert (
            execute(actor, tool=tool, action=action, params={field: value})["error_code"]
            == "tool_identity_override"
        )
    assert len(dispatch_calls) == 1


@pytest.mark.parametrize("mod_id", ["", "inventory-mod"], ids=["host", "signed-mod"])
def test_inventory_query_uses_bound_database_despite_ambient_mod(
    trusted_actor, monkeypatch, tmp_path, mod_id
):
    import json

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import db as db_module
    from app.db.db_base import Base
    from app.db.models import InventoryTransaction, Product, Warehouse
    from app.request_active_mod_ctx import (
        get_request_active_mod_id,
        reset_request_active_mod_id,
        set_request_active_mod_id,
    )
    from app.utils.time import utc_now_naive

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(mod_id=mod_id, permissions=["tool.inventory.query_transactions"])
    mod_engine = create_engine(f"sqlite:///{tmp_path / 'inventory-mod.sqlite'}")
    Base.metadata.create_all(mod_engine)
    mod_sessions = sessionmaker(bind=mod_engine)
    monkeypatch.setenv(
        "XCAGI_MOD_DATABASE_URLS", json.dumps({"inventory-mod": str(mod_engine.url)})
    )
    monkeypatch.setattr(db_module, "_get_test_db_manager", lambda: None)
    monkeypatch.setattr("app.db.session.SessionLocal", db_module.SessionLocal)
    try:
        for factory, label in ((actor.factory, "HOST"), (mod_sessions, "MOD")):
            with tenant_scope(actor.tenant_id), factory.begin() as db:
                product = Product(name=label, model_number=label)
                warehouse = Warehouse(code=label, name=label, status="active")
                db.add_all([product, warehouse])
                db.flush()
                db.add(
                    InventoryTransaction(
                        transaction_type="in",
                        product_id=product.id,
                        warehouse_id=warehouse.id,
                        quantity=1,
                        transaction_date=utc_now_naive(),
                    )
                )
        token = set_request_active_mod_id("inventory-mod")
        try:
            with tenant_scope(99):
                result = execute(actor, tool="inventory", action="query_transactions")
                assert get_request_active_mod_id() == "inventory-mod"
                assert current_tenant_id() == 99
            assert result["success"] is True, result
            assert [row["product_name"] for row in result["data"]] == ["MOD" if mod_id else "HOST"]
        finally:
            reset_request_active_mod_id(token)
    finally:
        mod_engine.dispose()


@pytest.mark.parametrize("sku", ["enterprise", "personal"])
def test_product_tenant_permission_is_enterprise_only(
    trusted_actor, dispatch_calls, monkeypatch, sku
):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", sku)
    actor = trusted_actor(permissions=["product.view"])
    result = execute(actor, tool="business_db", action="read", params={"entity": "products"})
    if sku == "enterprise":
        assert result["success"] is True
        assert dispatch_calls == [("business_db", "read", 7)]
    else:
        assert result["error_code"] == "tool_permission_denied" and "exists" not in result
        assert dispatch_calls == []


def test_tenantless_product_denied_without_invented_data_scope(trusted_actor, dispatch_calls):
    actor = trusted_actor(tenant_id=None, role="admin", tier="admin", permissions=["product.view"])
    with tenant_scope(99):
        result = execute(actor, tool="business_db", action="read", params={"entity": "products"})
        assert current_tenant_id() == 99
    assert result["error_code"] == "tool_permission_denied"
    assert result["outcome"] == "denied" and result["retryable"] is False and "exists" not in result
    assert result["reason"] == "owned_tenant_required"
    assert dispatch_calls == []


def test_customer_query_uses_view_permission_and_only_owned_tenant(trusted_actor, monkeypatch):
    from app.application.customer_app_service import CustomerApplicationService
    from app.db.models.purchase_unit import PurchaseUnit

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["customer.view"])
    service = CustomerApplicationService()
    monkeypatch.setattr(service, "_get_session", actor.factory)
    monkeypatch.setattr("app.application.get_customer_app_service", lambda: service)
    with actor.factory.begin() as db:
        db.add_all([PurchaseUnit(unit_name=f"owned-{i:02}", tenant_id=7) for i in range(21)])
        db.add(PurchaseUnit(unit_name="foreign", tenant_id=8))
    result = execute(actor, tool="business_db", action="read", params={"entity": "customers"})
    assert result["success"] is True
    assert result["total"] == 21
    assert len(result["data"]) == 20
    assert all(row["customer_name"].startswith("owned-") for row in result["data"])


def test_empty_customer_query_reports_zero(trusted_actor, monkeypatch):
    from app.application.customer_app_service import CustomerApplicationService

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(permissions=["customer.view"])
    service = CustomerApplicationService()
    monkeypatch.setattr(service, "_get_session", actor.factory)
    monkeypatch.setattr("app.application.get_customer_app_service", lambda: service)
    result = execute(actor, tool="customers", action="query")
    assert result["success"] is True, result
    assert result["data"] == [] and result["total"] == 0


@pytest.mark.parametrize(
    "output",
    [
        {"outcome": "unknown", "requires_reconciliation": True},
        {"outcome": "unknown", "reconciliation_evidence": {"data": {"executed_rows": 4}}},
    ],
)
def test_unknown_import_evidence_stays_unknown_in_public_chat(output):
    from app.application.agent_orchestrator.trace_payloads import _payload_status
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.fastapi_routes.ai_intent import _public_unified_chat_payload

    # A readback count cannot establish the disposition of the original request.
    assert _payload_status({"success": False, **output}) == "blocked"
    receipt = {
        "ok": False,
        "run_id": "original-run",
        "execution_state": "unknown",
        "retryable": False,
        "reconciliation_required": True,
        "business_receipts": [{"receipt": output}],
    }
    reply = _public_unified_chat_payload(runtime_chat_payload(receipt))
    assert reply["run_id"] == "original-run"
    assert reply["execution_state"] == "unknown"
    assert reply["requires_reconciliation"] is True and reply["retryable"] is False


def test_customer_query_denies_without_view_permission(trusted_actor, dispatch_calls):
    actor = trusted_actor(role="no-customer", permissions=[])
    result = execute(actor, tool="business_db", action="read", params={"entity": "customers"})
    assert result["error_code"] == "tool_permission_denied"
    assert dispatch_calls == []


def test_customer_query_rejects_client_tenant_override(trusted_actor, dispatch_calls):
    actor = trusted_actor(permissions=["customer.view"])
    result = execute(
        actor,
        tool="business_db",
        action="read",
        params={"entity": "customers"},
        context={**actor.context, "tenant_id": "8"},
    )
    assert result["error_code"] == "tool_identity_required"
    assert result["reason"] == "actor_binding_rejected"
    assert dispatch_calls == []


def test_product_query_rejects_client_identity_params(trusted_actor, dispatch_calls):
    actor = trusted_actor(permissions=["product.view"])
    result = execute(
        actor, tool="business_db", action="read", params={"entity": "products", "tenant_id": 8}
    )
    assert result["error_code"] == "tool_identity_override"
    assert dispatch_calls == []


@pytest.mark.parametrize(
    "error", [ConnectionError("private-backend-detail"), OSError("private-io-detail")]
)
def test_operational_failure_is_unknown_without_leaking_or_replaying(
    trusted_actor, monkeypatch, error
):
    actor = trusted_actor(permissions=["tool.finance.ledger_query"])
    calls = []

    def fail(*args):
        calls.append(current_tenant_id())
        raise error

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", fail
    )
    with tenant_scope(99):
        result = execute(actor)
        assert current_tenant_id() == 99
    assert result["error_code"] == "tool_exception" and result["outcome"] == "unknown"
    assert result["retryable"] is False and "private" not in str(result)
    assert calls == [7]


@pytest.mark.parametrize(
    "error",
    [
        WorkerLeaseLost("lease"),
        TimeoutError("deadline"),
        StreamObservationTimeout("observer"),
        StreamReceiptPersistenceError("receipt"),
        HTTPException(403, "denied"),
        PermissionError("permission"),
        KeyboardInterrupt(),
    ],
)
def test_control_auth_interrupts_propagate_and_restore_scope(trusted_actor, monkeypatch, error):
    actor = trusted_actor(permissions=["tool.finance.ledger_query"])

    def fail(*args):
        raise error

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", fail
    )
    with tenant_scope(99):
        with pytest.raises(type(error)):
            execute(actor)
        assert current_tenant_id() == 99


def test_existing_write_dispatch_is_not_caught_or_newly_authorized(monkeypatch):
    def fail(*args):
        raise RuntimeError("existing-write-boundary")

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", fail
    )
    with pytest.raises(RuntimeError, match="existing-write-boundary"):
        execute(
            tool="purchase",
            action="create_supplier",
            params={"name": "synthetic"},
            context={"tenant_id": "7", "idempotency_key": "existing-write-boundary"},
        )
