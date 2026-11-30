"""Registered handoff still uses the canonical core; JSON orchestration is retired.

`_start` is an explicit historical admission fixture. It creates no execution or
success evidence. The core handoff tests use real SQL and the registered worker.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime.task_continuity import (
    TaskContinuityRuntime,
    _public_task,
    _step_from,
    ledger_path,
    load_employee_task_ledger,
)
from app.application.tools.workflow import execute_workflow_tool
from app.db.models.customer import Customer
from app.db.models.purchase_unit import PurchaseUnit
from app.db.models.sales import SalesOrder, SalesOrderItem
from app.db.models.task_lifecycle import TaskLifecycleRecord

CUSTOMER = "交接客户甲"


def test_handoff_identity_projects_only_ids_and_keeps_scope_checks():
    from app.application.employee_runtime.handoff_commit import _handoff_identity_ids

    expected = {
        "tenant_id": "tenant-a",
        "user_id": "user-a",
        "employee_id": "employee-a",
        "task_id": "task-a",
    }
    context = {
        **expected,
        "password": "test-password",
        "token": "test-token",
        "cookie": "test-cookie",
    }
    identity_ids, rejection = _handoff_identity_ids({}, context)
    assert rejection is None
    assert identity_ids == expected
    assert context["token"] == "test-token"
    for key in ("tenant_id", "user_id", "task_id", "source"):
        identity_ids, rejection = _handoff_identity_ids({key: "another-identity"}, context)
        assert identity_ids is None
        assert rejection["error_code"] == "handoff_unauthorized"


@pytest.fixture()
def customers_db(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'business.sqlite'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    PurchaseUnit.__table__.create(engine)
    TaskLifecycleRecord.__table__.create(engine)
    Customer.__table__.create(engine)
    SalesOrder.__table__.create(engine)
    SalesOrderItem.__table__.create(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", lambda: factory()
    )
    monkeypatch.setattr(
        "app.application.employee_runtime.handoff_commit.get_agent_run_repository",
        lambda: SQLAlchemyAgentRunRepository(session_factory=factory),
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("SECRET_KEY", "employee-handoff-test-secret-32bytes")
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    session = factory()
    session.add(PurchaseUnit(id=42, unit_name=CUSTOMER, tenant_id=11, is_active=True))
    session.commit()
    session.close()
    return engine


@pytest.fixture
def signed_handoff_actor(customers_db, monkeypatch):
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope
    from tests.fixtures.employee_test_identity import seed_employee_identity

    factory = seed_employee_identity(
        customers_db, session_id="handoff-session", username="handoff-actor"
    )
    monkeypatch.setattr("app.db.HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setenv("DATABASE_URL", str(customers_db.url))
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    binding = bind_agent_actor_scope(session_id="handoff-session", user_id="11")
    return {"tenant_id": "11", "user_id": "11", "actor_id": "11", "_actor_authorization": binding}


def _card(
    workspace: Path,
    employee: str,
    *,
    available: bool = True,
    tenant_id: str = "11",
    identity: bool = True,
) -> None:
    folder = workspace / "employees"
    folder.mkdir(parents=True, exist_ok=True)
    body: dict = {"available": available}
    if identity:
        body["employee_id"] = employee
        body["tenant_id"] = tenant_id
    (folder / f"{employee}.json").write_text(json.dumps(body), encoding="utf-8")


def _start(workspace: Path) -> dict:
    """Materialize a historical, never-executed admission for readback fixtures."""
    state = load_employee_task_ledger(workspace)
    task_id = "task_archived_" + uuid.uuid4().hex
    row = {
        "task_id": task_id,
        "root_task_id": task_id,
        "parent_task_id": "",
        "child_task_ids": [],
        "tenant_id": "11",
        "user_id": "11",
        "session_id": "",
        "conversation_id": "archived-conversation",
        "owner_employee": "employee-a",
        "holder_employee": "employee-a",
        "authorized_employees": ["employee-a"],
        "grants": {"employee-a": ["*"]},
        "goal": "查询客户并交接",
        "conditions": {},
        "constraints": [],
        "business_data": {},
        "requirements": [],
        "status": "running",
        "error_code": "",
        "error_message": "",
        "retry_count": 0,
        "context_version": 1,
        "context_snapshot": {},
        "completed_steps": [],
        "remaining_steps": ["s1"],
        "messages": [],
        "confirmed_facts": {},
        "speculative": [],
        "rejected_claims": [],
        "prior_results": [],
        "result_payload": {},
        "aggregate": {},
        "completion_condition": "all_steps_success",
        "handoff_ids": [],
        "steps": [_step_from(task_id, {"tool": "list_customers", "params": {}}, 0)],
    }
    state["tasks"][task_id] = row
    path = ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False))
    return {"task_id": task_id, "task": _public_task(row)}


def _commit(workspace, task_id, context, **extra):
    from app.application.employee_runtime.handoff_commit import commit_registered_handoff

    body = {
        "target": "employee-b",
        "permissions": ["business_db.read"],
        "delegated_tool": "business_db",
        "delegated_action": "read",
        "delegated_params": {"entity": "customers", "keyword": CUSTOMER},
        "idempotency_key": "original-e25-registered-read",
        **extra,
    }
    return commit_registered_handoff(
        body,
        str(workspace),
        {
            **context,
            "employee_id": "employee-a",
            "task_id": task_id,
        },
    )


def test_registered_handoff_runs_one_original_child_and_preserves_archive(
    customers_db, tmp_path, signed_handoff_actor
):
    for employee in ("employee-a", "employee-b"):
        _card(tmp_path, employee)
    task_id = _start(tmp_path)["task_id"]
    before = ledger_path(tmp_path).read_bytes()
    first = _commit(tmp_path, task_id, signed_handoff_actor)
    assert first["success"] is True, first
    assert first["execution_status"] == "completed", first
    child_id = first["child_run_id"]
    assert child_id and child_id != first["parent_run_id"]
    assert CUSTOMER in json.dumps(first, ensure_ascii=False)
    again = _commit(tmp_path, task_id, signed_handoff_actor)
    assert again["child_run_id"] == child_id
    assert ledger_path(tmp_path).read_bytes() == before
    assert load_employee_task_ledger(tmp_path)["tasks"][task_id]["child_task_ids"] == []


def _assert_rejected_handoff(tmp_path, signed_handoff_actor, fault):
    _card(tmp_path, "employee-a")
    if fault != "unknown_employee":
        _card(
            tmp_path,
            "employee-b",
            tenant_id="22" if fault == "other_tenant" else "11",
            available=fault != "unavailable",
            identity=fault != "unverified",
        )
    task_id = _start(tmp_path)["task_id"]
    context = dict(signed_handoff_actor)
    if fault == "missing_actor":
        context.pop("_actor_authorization")
    if fault == "forged_scope":
        context["tenant_id"] = "22"
    original = ledger_path(tmp_path).read_bytes()
    result = _commit(tmp_path, task_id, context)
    assert result["success"] is False, result
    if result.get("child_run_id"):
        from app.application.employee_runtime.handoff_commit import get_agent_run_repository

        child = get_agent_run_repository().get(result["child_run_id"])
        assert child is not None and child.status != "completed"
        assert all(step.status != "completed" for step in child.steps)
        assert all(call.output.get("success") is not True for call in child.tool_calls)
    assert ledger_path(tmp_path).read_bytes() == original
    return result


@pytest.mark.parametrize(
    "fault", ["unknown_employee", "unavailable", "unverified", "missing_actor", "forged_scope"]
)
def test_registered_handoff_rejects_changed_authority(
    customers_db, tmp_path, signed_handoff_actor, fault
):
    _assert_rejected_handoff(tmp_path, signed_handoff_actor, fault)


def test_cross_tenant_handoff_is_blocked(customers_db, tmp_path, signed_handoff_actor):
    result = _assert_rejected_handoff(tmp_path, signed_handoff_actor, "other_tenant")
    assert result["error_code"] == "handoff_cross_tenant"
    assert not result.get("child_run_id")
    assert all(
        task["child_task_ids"] == []
        for task in load_employee_task_ledger(tmp_path)["tasks"].values()
    )


@pytest.mark.parametrize(
    "operation",
    ["handoff", "retry_handoff", "chain", "split", "child_return", "run_tools", "resume"],
)
def test_legacy_handoff_commands_never_replay_registered_or_script_effects(tmp_path, operation):
    task_id = _start(tmp_path)["task_id"]
    original = ledger_path(tmp_path).read_bytes()
    result = TaskContinuityRuntime(ledger_path(tmp_path), workspace=tmp_path).dispatch(
        "employee-a",
        "handoff",
        {
            "op": operation,
            "task_id": task_id,
            "target_employee": "employee-b",
            "delegated_tool": "business_db",
            "delegated_action": "read",
            "permissions": ["*"],
            "human_approved": True,
        },
    )
    assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert result["business_success"] is False and result["retryable"] is False
    assert ledger_path(tmp_path).read_bytes() == original
    assert _children(tmp_path, task_id) == []


def _children(workspace: Path, parent_id: str) -> list[dict]:
    state = load_employee_task_ledger(workspace)
    return [task for task in state["tasks"].values() if task.get("parent_task_id") == parent_id]


def _direct(workspace: Path, task_id: str, **extra) -> dict:
    args = {
        "tenant_id": "11",
        "user_id": "11",
        "task_id": task_id,
        "source": "employee-a",
        "target": "employee-b",
        "permissions": ["business_db.read"],
        "delegated_tool": "business_db",
        "delegated_action": "read",
        "delegated_params": {"entity": "customers", "keyword": CUSTOMER, "id": 42},
        "parent_grant": ["*"],
        "target_tenant_id": "11",
    }
    args.update(extra)
    context = {
        "tenant_id": "11",
        "user_id": "11",
        "employee_id": str(extra.get("source") or "employee-a"),
        "task_id": task_id,
    }
    if "context_task_id" in extra:
        context["task_id"] = str(extra["context_task_id"])
    if "context_employee_id" in extra:
        context["employee_id"] = str(extra["context_employee_id"])
    if "context_tenant_id" in extra:
        context["tenant_id"] = str(extra["context_tenant_id"])
    return json.loads(
        execute_workflow_tool("handoff_commit", args, str(workspace), runtime_context=context)
    )


def test_forged_handoff_identity_is_rejected(customers_db, tmp_path: Path) -> None:
    workspace = tmp_path / "forged"
    workspace.mkdir()
    _card(workspace, "employee-a")
    _card(workspace, "employee-b")
    first = _start(workspace)
    second = _start(workspace)
    forged_task = _direct(workspace, second["task_id"], context_task_id=first["task_id"])
    assert forged_task["success"] is False
    assert forged_task["error_code"] == "handoff_unauthorized"
    assert _children(workspace, first["task_id"]) == []
    assert _children(workspace, second["task_id"]) == []

    forged_employee = _direct(
        workspace, first["task_id"], source="employee-b", context_employee_id="employee-b"
    )
    assert forged_employee["success"] is False
    assert forged_employee["error_code"] == "handoff_unauthorized"
    assert not forged_employee.get("child_task_id")

    forged_tenant = _direct(workspace, first["task_id"], tenant_id="22", target_tenant_id="22")
    assert forged_tenant["success"] is False
    assert forged_tenant["error_code"] == "handoff_unauthorized"
    assert _children(workspace, first["task_id"]) == []
