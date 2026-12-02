"""E25 employee handoff uses the registered handoff and a real child run."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime.task_continuity import (
    _public_task,
    _step_from,
    ledger_path,
    load_employee_task_ledger,
)
from app.application.tools.workflow import execute_workflow_tool
from app.db.db_base import Base
from app.db.models.purchase_unit import PurchaseUnit

CUSTOMER = "交接客户甲"
CUSTOMER_QUERY = {
    "entity": "customers",
    "keyword": CUSTOMER,
    "id": 42,
    "date_from": "2026-11-01",
    "date_to": "2026-11-30",
}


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
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", factory)
    monkeypatch.setattr(
        "app.application.employee_runtime.handoff_commit.get_agent_run_repository",
        lambda: SQLAlchemyAgentRunRepository(session_factory=factory),
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("SECRET_KEY", "employee-handoff-test-secret-32bytes")
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    with factory.begin() as db:
        db.add(PurchaseUnit(id=42, unit_name=CUSTOMER, tenant_id=11, is_active=True))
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


@pytest.fixture
def employee_workspace(tmp_path: Path) -> Path:
    _card(tmp_path, "employee-a")
    _card(tmp_path, "employee-b")
    return tmp_path


def _start(workspace: Path) -> dict:
    """Seed the original employee admission that both handoff readers support."""
    state = load_employee_task_ledger(workspace)
    task_id = "task_" + uuid4().hex
    step = _step_from(task_id, {"tool": "list_customers", "params": {}}, 0)
    parent = {
        "task_id": task_id,
        "root_task_id": task_id,
        "parent_task_id": "",
        "child_task_ids": [],
        "tenant_id": "11",
        "user_id": "11",
        "session_id": "",
        "conversation_id": f"conversation_{task_id}",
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
        "remaining_steps": [step["step_id"]],
        "messages": [],
        "confirmed_facts": {"goal": "查询客户并交接"},
        "speculative": [],
        "rejected_claims": [],
        "prior_results": [],
        "result_payload": {},
        "aggregate": {},
        "completion_condition": "all_steps_success",
        "handoff_ids": [],
        "steps": [step],
        "compression_strategy": "",
        "compression_count": 0,
        "compressed_summary": "",
        "facts_after_first_compression": None,
    }
    parent["created_at"] = parent["updated_at"] = "2026-11-01T00:00:00+00:00"
    state["tasks"][task_id] = parent
    path = ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return {"task_id": task_id, "task": _public_task(parent)}


def _handoff(workspace: Path, task_id: str, *, runtime_context, **extra) -> dict:
    payload = {
        "target": "employee-b",
        "permissions": ["business_db.read", "sales.query"],
        "delegated_tool": "business_db",
        "delegated_action": "read",
        "task_id": task_id,
        "delegated_params": dict(CUSTOMER_QUERY),
        "idempotency_key": f"{task_id}-handoff",
        **extra,
    }
    archive = ledger_path(workspace).read_bytes()
    result = execute_workflow_tool(
        "handoff_commit",
        payload,
        str(workspace),
        runtime_context={"employee_id": "employee-a", "task_id": task_id, **runtime_context},
    )
    assert ledger_path(workspace).read_bytes() == archive
    return json.loads(result)


def _children(workspace: Path, parent_id: str) -> list:
    from app.application.employee_runtime.handoff_commit import get_agent_run_repository

    state = load_employee_task_ledger(workspace)
    assert state["tasks"][parent_id]["child_task_ids"] == []
    return [
        run
        for run in get_agent_run_repository().list_task_runs(user_id="11", task_id=parent_id)
        if (run.metadata.get("runtime_context") or {}).get("parent_task_id") == parent_id
    ]


def _assert_handoff_denied(workspace, task_id, actor, code, **request):
    result = _handoff(workspace, task_id, runtime_context=actor, **request)
    assert result["success"] is False, result
    assert result["error_code"] == code
    assert not result.get("child_task_id") and not result.get("child_run_id")
    assert _children(workspace, task_id) == []


@pytest.fixture
def registered_handoff(employee_workspace, signed_handoff_actor):
    task_id = _start(employee_workspace)["task_id"]
    receipt = _handoff(employee_workspace, task_id, runtime_context=signed_handoff_actor)
    assert receipt["success"] is True, receipt
    return task_id, receipt


def _read_handoff(db_url, workspace, task_id):
    archive = load_employee_task_ledger(workspace)["tasks"][task_id]
    repository = SQLAlchemyAgentRunRepository(
        session_factory=sessionmaker(bind=create_engine(db_url)), auto_create=False
    )
    task = repository.get_task(user_id="11", tenant_id="11", task_id=task_id)
    parent = repository.get(task.root_run_id)
    (child,) = [
        run
        for run in repository.list_task_runs(user_id="11", task_id=task_id)
        if run.metadata["runtime_context"].get("parent_run_id") == parent.run_id
    ]
    return archive, parent, child


def _assert_stored_handoff(records, task_id, receipt):
    archive, parent, child = records
    assert task_id == archive["task_id"] == receipt["parent_task_id"]
    assert archive["child_task_ids"] == [] and parent.status != "completed"
    assert parent.message == archive["goal"]
    assert parent.run_id == receipt["parent_run_id"]
    assert child.run_id == receipt["child_task_id"] == receipt["child_run_id"] != parent.run_id
    context = child.metadata["runtime_context"]
    assert context["employee_id"] == receipt["target_employee"] == "employee-b"
    assert context["parent_run_id"] == parent.run_id and context["parent_task_id"] == task_id
    linked = parent.metadata["child_results"][child.run_id]
    assert linked["status"] == child.status == receipt["execution_status"] == "completed"
    result = receipt["result"]
    assert result["child_task_id"] == child.run_id and result["parent_task_id"] == task_id
    assert linked["final_output"] == result["final_output"] == child.final_output
    assert (result["tool_id"], result["action"], result["params"]) == (
        "business_db",
        "read",
        CUSTOMER_QUERY,
    )
    assert set(receipt["delegated_tools"]) == {"business_db.read", "sales.query"}
    (row,) = child.steps[0].output["data"]
    assert (row["id"], row["tenant_id"], row["unit_name"]) == (42, 11, CUSTOMER)


def test_employee_a_hands_off_to_employee_b(customers_db, employee_workspace, registered_handoff):
    task_id, receipt = registered_handoff
    records = _read_handoff(str(customers_db.url), employee_workspace, task_id)
    _assert_stored_handoff(records, task_id, receipt)


def test_unknown_target_employee_is_rejected(tmp_path: Path, signed_handoff_actor) -> None:
    _card(tmp_path, "employee-a")
    parent_id = _start(tmp_path)["task_id"]
    _assert_handoff_denied(tmp_path, parent_id, signed_handoff_actor, "handoff_unknown_employee")


def test_unauthorized_handoff_is_rejected(employee_workspace, signed_handoff_actor) -> None:
    parent_id = _start(employee_workspace)["task_id"]
    _assert_handoff_denied(
        employee_workspace,
        parent_id,
        signed_handoff_actor,
        "tool_contract_unavailable",
        permissions=["not_a_tool.query"],
        delegated_tool="not_a_tool",
        delegated_action="query",
    )
    state = load_employee_task_ledger(employee_workspace)
    state["tasks"][parent_id]["grants"]["employee-a"] = ["sales.query"]
    ledger_path(employee_workspace).write_text(json.dumps(state), encoding="utf-8")
    _assert_handoff_denied(
        employee_workspace,
        parent_id,
        signed_handoff_actor,
        "handoff_unauthorized",
        permissions=["business_db.read"],
        parent_grant=["*"],
    )


def test_cross_tenant_handoff_is_blocked(tmp_path: Path, signed_handoff_actor) -> None:
    _card(tmp_path, "employee-a")
    _card(tmp_path, "employee-b", tenant_id="22")
    parent_id = _start(tmp_path)["task_id"]
    _assert_handoff_denied(
        tmp_path, parent_id, signed_handoff_actor, "handoff_cross_tenant", target_tenant_id="11"
    )


def test_missing_handoff_context_is_rejected(tmp_path: Path) -> None:
    raw = json.loads(
        execute_workflow_tool(
            "handoff_commit",
            {"goal": "缺少上下文", "source": "employee-a", "target": "employee-b"},
            str(tmp_path),
        )
    )
    assert raw["success"] is False
    assert raw["error_code"] == "handoff_context_missing"
    assert not raw.get("child_task_id")


def test_repeated_handoff_does_not_create_a_second_child(
    employee_workspace, signed_handoff_actor, registered_handoff
) -> None:
    parent_id, first = registered_handoff
    second = _handoff(employee_workspace, parent_id, runtime_context=signed_handoff_actor)
    assert second["success"] is True
    child_id = first["child_run_id"]
    assert second["child_run_id"] == child_id
    assert second["parent_run_id"] == first["parent_run_id"]
    assert second["result"] == first["result"]
    (child,) = _children(employee_workspace, parent_id)
    assert child.run_id == child_id
    assert len(child.tool_calls) == 1


def test_handoff_record_survives_process_reentry(
    customers_db, employee_workspace, registered_handoff, spawn_context
):
    task_id, receipt = registered_handoff
    with spawn_context.Pool(1) as worker:
        records = worker.apply_async(
            _read_handoff, (str(customers_db.url), employee_workspace, task_id)
        ).get(timeout=30)
    _assert_stored_handoff(records, task_id, receipt)


def test_empty_roster_and_unverifiable_employee_are_rejected(
    tmp_path: Path, signed_handoff_actor
) -> None:
    for name, kwargs, code in (
        ("empty", None, "handoff_identity_unverified"),
        ("unavailable", {"available": False}, "handoff_unknown_employee"),
        ("unverified", {"identity": False}, "handoff_identity_unverified"),
    ):
        workspace = tmp_path / name
        if kwargs is not None:
            _card(workspace, "employee-a")
            _card(workspace, "employee-b", **kwargs)
        task_id = _start(workspace)["task_id"]
        _assert_handoff_denied(workspace, task_id, signed_handoff_actor, code)


def test_forged_handoff_identity_is_rejected(employee_workspace, signed_handoff_actor) -> None:
    first = _start(employee_workspace)["task_id"]
    second = _start(employee_workspace)["task_id"]
    _assert_handoff_denied(
        employee_workspace,
        second,
        {**signed_handoff_actor, "task_id": first},
        "handoff_unauthorized",
    )
    assert _children(employee_workspace, first) == []
    _assert_handoff_denied(
        employee_workspace,
        first,
        {**signed_handoff_actor, "employee_id": "employee-b"},
        "handoff_unauthorized",
        source="employee-b",
    )
    _assert_handoff_denied(
        employee_workspace,
        first,
        signed_handoff_actor,
        "handoff_unauthorized",
        tenant_id="22",
        target_tenant_id="22",
    )


def test_permission_order_does_not_change_the_delegated_call(
    tmp_path: Path, signed_handoff_actor
) -> None:
    executed = []
    for name, permissions in (
        ("forward", ["business_db.read", "sales.query"]),
        ("reverse", ["sales.query", "business_db.read"]),
    ):
        workspace = tmp_path / name
        _card(workspace, "employee-a")
        _card(workspace, "employee-b")
        started = _start(workspace)
        handed = _handoff(
            workspace,
            started["task_id"],
            runtime_context=signed_handoff_actor,
            permissions=permissions,
        )
        assert handed["success"] is True, handed
        payload = handed["result"]
        assert payload["parent_task_id"] == started["task_id"]
        assert CUSTOMER in json.dumps(payload["final_output"], ensure_ascii=False)
        executed.append((payload["tool_id"], payload["action"], payload["params"]))
    assert executed[0] == executed[1] == ("business_db", "read", CUSTOMER_QUERY)
