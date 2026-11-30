"""Employee discovery reads existing authority, tasks and execution receipts.

Installed package discovery is a local fixture. Actor authorization, SQL task
identity, queue leases and the finance verification receipt use original code;
these are component tests, not live enterprise reliability measurements.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application import capability_catalog
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_subtask_contract_lifecycle import (
    verified_finance_child as verified_finance_child,
)

EMPLOYEE = "finance-employee"
PERMISSIONS = ["employee.list", "employee.execute", "customer.view"]


@pytest.fixture
def installed_employees(tmp_path, monkeypatch):
    from app.application.employee_runtime import loader

    rows = [
        {"pack_id": EMPLOYEE, "runtime_ok": True},
        {"pack_id": "disabled", "runtime_ok": True, "enabled": False},
        {"pack_id": "untrusted", "runtime_ok": True},
        {"pack_id": "prompt-only", "runtime_ok": False},
    ]
    paths = {}
    for row in rows:
        path = tmp_path / row["pack_id"]
        path.mkdir()
        (path / "manifest.json").write_text(
            json.dumps(
                {
                    "id": row["pack_id"],
                    "name": "Local catalog fixture",
                    "tools": [
                        "customers.query",
                        "customers.create",
                        "business_db.read",
                        "business_db.write",
                    ],
                }
            ),
            encoding="utf-8",
        )
        paths[row["pack_id"]] = path
    monkeypatch.setattr(loader, "resolve_pack_dir", paths.get)
    monkeypatch.setattr(loader, "pack_has_direct_python_runtime", lambda path: True)
    monkeypatch.setattr(
        loader,
        "verify_direct_python_pack_trust",
        lambda path: (path.name != "untrusted", "local installed-package fixture"),
    )
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory",
        lambda **kwargs: copy.deepcopy(rows),
    )
    return paths


def _ledger(actor, monkeypatch):
    runs = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: runs,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
        lambda: queue,
    )
    return SimpleNamespace(actor=actor, runs=runs, queue=queue)


@pytest.fixture
def catalog_ledger(trusted_actor, installed_employees, monkeypatch):
    return _ledger(trusted_actor(permissions=PERMISSIONS), monkeypatch)


def _run(ledger, task_id, *, status="queued", actor=None, attempt=1, employee=EMPLOYEE):
    actor = actor or ledger.actor
    context = {
        **copy.deepcopy(actor.context),
        "task_id": task_id,
        "task_attempt": attempt,
        "employee_id": employee,
    }
    run = AgentRun(
        user_id=str(actor.user_id),
        message="Read the original customer record",
        status=status,
        metadata={"runtime_context": context},
    )
    apply_task_context(run, context)
    if status in {"completed", "failed"}:
        # This original executor claim deliberately has no independent report.
        output = {"success": status == "completed", "data": []}
        step = AgentStep(
            "read", "customers", "query", params={}, status=status, output=copy.deepcopy(output)
        )
        run.steps = [step]
        run.tool_calls = [
            ToolCall(
                step.step_id,
                step.node_id,
                step.tool_id,
                step.action,
                params={},
                status="completed" if status == "completed" else "failed",
                output=copy.deepcopy(output),
            )
        ]
        run.final_output = {"node_outputs": {step.node_id: copy.deepcopy(output)}}
    ledger.runs.save(run)
    return run


def _employee(context):
    rows = capability_catalog.available_employees(context)
    assert [row["employee_id"] for row in rows] == [EMPLOYEE]
    return rows[0]


def _assert_unknown_capacity(facts):
    assert facts["capacity"] == {"status": "unknown", "limit": None, "available_slots": None}


def test_actions_are_the_live_account_and_installed_employee_intersection(catalog_ledger):
    from app.db.models.permission import Role

    actor = catalog_ledger.actor
    row = _employee(actor.context)
    assert row["actions_status"] == "observed"
    assert set(row["allowed_actions"]) == {"customers.query", "business_db.read"}
    with actor.factory.begin() as db:
        role = db.query(Role).filter_by(name="user").one()
        role.permissions = [p for p in role.permissions if p.code != "customer.view"]
    refreshed = _employee(actor.context)
    assert refreshed["actions_status"] == "observed"
    assert refreshed["allowed_actions"] == []
    assert row["allowed_actions"]  # Discovery returns a fresh projection, not a mutable cache.


@pytest.mark.parametrize("revoked", ["employee.list", "employee.execute"])
def test_missing_live_employee_permission_hides_catalog_facts(catalog_ledger, revoked):
    from app.db.models.permission import Role

    actor = catalog_ledger.actor
    _run(catalog_ledger, "private-task", status="running")
    assert _employee(actor.context)["execution_facts"]["sample"]["task_count"] == 1
    with actor.factory.begin() as db:
        role = db.query(Role).filter_by(name="user").one()
        role.permissions = [p for p in role.permissions if p.code != revoked]
    assert capability_catalog.available_employees(actor.context) == []


@pytest.mark.parametrize("action", ["list", "query"])
def test_registered_employee_discovery_uses_the_same_current_facts(catalog_ledger, action):
    from app.db.models.permission import Role
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee

    state = catalog_ledger
    _run(state, "registered-discovery-task")
    response = _registered_router_employee(
        action, {}, state.actor.context, profile="", user_message=""
    )
    assert response["success"] is True
    assert [row["employee_id"] for row in response["data"]] == [EMPLOYEE]
    row = response["data"][0]
    assert set(row["allowed_actions"]) == {"customers.query", "business_db.read"}
    assert row["execution_facts"]["sample"]["task_count"] == 1
    with state.actor.factory.begin() as db:
        role = db.query(Role).filter_by(name="user").one()
        role.permissions = [p for p in role.permissions if p.code != "employee.execute"]
    revoked = _registered_router_employee(
        action, {}, state.actor.context, profile="", user_message=""
    )
    assert revoked["data"] == []


@pytest.mark.parametrize("foreign_scope", ["owner", "tenant", "mod"])
def test_original_sql_observations_do_not_cross_owner_tenant_or_mod(
    catalog_ledger, trusted_actor, foreign_scope
):
    from app.db.models.user import User

    state = catalog_ledger
    _run(state, "owned-queued")
    if foreign_scope == "owner":
        other = trusted_actor(user_id=900, tenant_id=state.actor.tenant_id)
    elif foreign_scope == "mod":
        other = trusted_actor(user_id=state.actor.user_id, mod_id="catalog-other-mod")
    else:
        # A real prior tenant binding remains in the original SQL history after
        # the account moves back; current discovery must not expose that history.
        with state.actor.factory.begin() as db:
            db.get(User, state.actor.user_id).tenant_id = 99
        other = trusted_actor(user_id=state.actor.user_id, tenant_id=99)
    _run(state, "foreign-running", status="running", actor=other)
    if foreign_scope == "tenant":
        with state.actor.factory.begin() as db:
            db.get(User, state.actor.user_id).tenant_id = state.actor.tenant_id
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["source"] == "original_agent_sql"
    assert facts["scope"] == "owner_tenant_mod"
    assert facts["sample"]["task_count"] == 1
    assert facts["workload"]["queued"] == 1
    assert facts["workload"]["active"] == 0
    _assert_unknown_capacity(facts)


def test_same_employee_multiple_tasks_use_only_original_active_attempt(catalog_ledger):
    state = catalog_ledger
    previous = _run(state, "same-task", status="completed")
    current = _run(state, "same-task", attempt=2)
    _run(state, "independent-task", status="running")
    task = state.runs.get_task(
        user_id=str(state.actor.user_id),
        task_id="same-task",
        tenant_id=str(state.actor.tenant_id),
    )
    assert task.active_run_id == current.run_id and task.run_count == 2
    assert state.runs.get(previous.run_id).status == "completed"
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["sample"]["task_count"] == 2
    assert facts["workload"]["queued"] == facts["workload"]["active"] == 1
    assert facts["history"]["verified_completed"] == 0
    assert facts["history"]["unverified_completed"] == 0


def test_completed_executor_claim_does_not_become_verified_history(catalog_ledger):
    _run(catalog_ledger, "unverified-completion", status="completed")
    _run(catalog_ledger, "original-failure", status="failed")
    facts = _employee(catalog_ledger.actor.context)["execution_facts"]
    assert facts["history"]["verified_completed"] == 0
    assert facts["history"]["unverified_completed"] == 1
    assert facts["history"]["failed"] == 1
    _assert_unknown_capacity(facts)


@pytest.fixture
def finance_history(verified_finance_child, installed_employees, monkeypatch, request):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.db.models.permission import Permission, Role

    actor, parent, child = verified_finance_child
    limited = getattr(request, "param", None)
    if limited is not None:
        # Negative legacy-report fixtures keep the original SQL business record
        # and bound executor receipt. A structurally intact historical report
        # may describe admission/transport without certifying business success.
        report = child.tool_calls[0].metadata["verification"]
        if limited == "empty_checks":
            report["checks"] = []
        elif limited == "missing_evidence":
            report["checks"][0].pop("evidence", None)
        elif limited == "transport_source":
            report["checks"][0]["source"] = "super_employee_outbox"
        else:
            field, value = limited
            report["checks"][0]["evidence"][field] = value
        report["evidence_sha256"] = canonical_hash(report["checks"])
        report.pop("report_sha256")
        report["report_sha256"] = canonical_hash(report)
    with actor.factory.begin() as db:
        role = db.query(Role).filter_by(name="finance").one()
        for code in ("employee.list", "employee.execute"):
            permission = db.query(Permission).filter_by(code=code).one_or_none()
            if permission is None:
                permission = Permission(code=code, name=code)
                db.add(permission)
            role.permissions.append(permission)
    state = _ledger(actor, monkeypatch)
    # The source-read fixture also supplies a display snapshot. Publish the
    # original parent first; only the child SQL admission may register its link.
    parent.metadata.pop("child_results", None)
    state.runs.save(parent)
    state.runs.save(child)
    assert child.run_id in state.runs.get(parent.run_id).metadata["child_results"]
    persisted = state.runs.get(child.run_id)
    phases = run_state_dimensions(persisted)
    assert phases["execution_status"] == "completed"
    assert phases["verification_status"] == "passed"
    state.run_id, state.original = child.run_id, persisted.to_dict()

    def forbidden(*args, **kwargs):
        pytest.fail("Catalog observation must not execute or renew business verification")

    monkeypatch.setattr(
        "app.application.finance_app_service.FinanceAppService.create_transaction", forbidden
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.result_verification.verify_step_result", forbidden
    )
    return state


def test_original_independent_finance_receipt_is_counted_without_reexecution(finance_history):
    state = finance_history
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["sample"]["task_count"] == 1
    assert facts["history"]["status"] == "observed"
    assert facts["history"]["verified_completed"] == 1
    assert facts["history"]["unverified_completed"] == 0
    assert state.runs.get(state.run_id).to_dict() == state.original


@pytest.mark.parametrize(
    "finance_history",
    [
        pytest.param(("scope", "external_tool_receipt"), id="external-receipt"),
        pytest.param(("scope", "task_admission"), id="task-admission"),
        pytest.param(("business_effect_verified", False), id="unverified-effect"),
        pytest.param(("business_execution_verified", False), id="unverified-execution"),
        pytest.param(("completion_scope", "external_tool_receipt"), id="completion-scope"),
        pytest.param("transport_source", id="outbox-without-business-proof"),
        pytest.param("empty_checks", id="no-checks"),
        pytest.param("missing_evidence", id="no-evidence"),
    ],
    indirect=True,
)
def test_intact_limited_report_never_counts_as_verified_business_history(finance_history):
    state = finance_history
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["sample"]["task_count"] == 1
    assert facts["history"]["status"] == "unknown"
    assert facts["history"]["verified_completed"] == 0
    assert facts["history"]["unverified_completed"] == 1
    assert state.runs.get(state.run_id).to_dict() == state.original
    _assert_unknown_capacity(facts)


def test_empty_history_and_unknown_effects_never_invent_employee_capacity(catalog_ledger):
    empty = _employee(catalog_ledger.actor.context)["execution_facts"]
    assert empty["sample"]["task_count"] == 0
    assert empty["history"]["status"] == "unknown"
    _assert_unknown_capacity(empty)
    unknown = _run(catalog_ledger, "effect-needs-reconciliation", status="unknown")
    before = catalog_ledger.runs.get(unknown.run_id).to_dict()
    facts = _employee(catalog_ledger.actor.context)["execution_facts"]
    assert facts["workload"]["unknown"] == 1
    assert facts["history"]["verified_completed"] == 0
    _assert_unknown_capacity(facts)
    assert catalog_ledger.runs.get(unknown.run_id).to_dict() == before


def test_catalog_observes_original_queue_lease_without_renewing_or_claiming(
    catalog_ledger, monkeypatch
):
    state = catalog_ledger
    run = _run(state, "leased-task")
    state.queue.enqueue(run)
    lease = state.queue.claim("original-worker", lease_seconds=60, run_id=run.run_id)
    assert lease is not None and lease.lease_owner == "original-worker"
    before = state.queue.get(run.run_id).to_dict()

    def forbidden(*args, **kwargs):
        pytest.fail("Employee discovery cannot claim execution")

    monkeypatch.setattr(state.queue, "claim", forbidden)
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["workload"]["leased"] == 1
    assert state.queue.get(run.run_id).to_dict() == before
    _assert_unknown_capacity(facts)


def test_queue_lease_cannot_be_attributed_to_a_different_task(catalog_ledger):
    from app.db.models.agent import AgentTaskExecutionRecord

    state = catalog_ledger
    run = _run(state, "original-task")
    state.queue.enqueue(run)
    assert state.queue.claim("original-worker", lease_seconds=60, run_id=run.run_id) is not None
    with state.actor.factory.begin() as db:
        db.get(AgentTaskExecutionRecord, run.run_id).task_id = "another-task"
    before = state.queue.get(run.run_id).to_dict()
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["status"] == "partial"
    assert facts["workload"]["leased"] is None
    assert state.queue.get(run.run_id).to_dict() == before
    _assert_unknown_capacity(facts)


def test_sql_unavailable_reports_unknown_counts(catalog_ledger, monkeypatch):
    def unavailable():
        raise OSError("Original SQL temporarily unavailable")

    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository", unavailable
    )
    facts = _employee(catalog_ledger.actor.context)["execution_facts"]
    assert facts["status"] == "unknown"
    assert all(value is None for value in facts["workload"].values())
    assert facts["history"]["status"] == "unknown"
    assert all(
        facts["history"][field] is None
        for field in ("verified_completed", "unverified_completed", "failed")
    )
    _assert_unknown_capacity(facts)


@pytest.mark.parametrize("damage", ["user", "tenant", "mod", "active_mod"])
def test_fact_reader_requires_a_complete_original_scope_before_reading_sql(
    catalog_ledger, monkeypatch, damage
):
    context = copy.deepcopy(catalog_ledger.actor.context)
    if damage in {"user", "tenant"}:
        context.pop(f"{damage}_id")
    else:
        context[f"{damage}_id"] = "unbound-catalog-mod"

    def forbidden():
        pytest.fail("An incomplete or contradictory scope must not read any task SQL")

    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository", forbidden
    )
    facts = capability_catalog._employee_execution_facts(context, {EMPLOYEE})[EMPLOYEE]
    assert facts["status"] == "unknown"
    assert all(value is None for value in facts["workload"].values())
    assert facts["history"]["verified_completed"] is None
    _assert_unknown_capacity(facts)


def test_another_sql_database_cannot_supply_a_matching_task_lease(
    catalog_ledger, monkeypatch, tmp_path
):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    state = catalog_ledger
    original = _run(state, "original-task")
    engine = create_engine(f"sqlite:///{tmp_path / 'another-task-ledger.sqlite'}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    other_runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    other_queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    try:
        other_runs.save(copy.deepcopy(original))
        other_queue.enqueue(original)
        lease = other_queue.claim("another-worker", lease_seconds=60, run_id=original.run_id)
        assert lease is not None and lease.lease_owner == "another-worker"
        before = other_queue.get(original.run_id).to_dict()
        monkeypatch.setattr(
            "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
            lambda: other_queue,
        )
        facts = _employee(state.actor.context)["execution_facts"]
        assert facts["status"] == "partial"
        assert facts["sample"]["task_count"] == 1
        assert facts["workload"]["queued"] == 1
        assert facts["workload"]["leased"] is None
        assert other_queue.get(original.run_id).to_dict() == before
        _assert_unknown_capacity(facts)
    finally:
        engine.dispose()


def test_scoped_sample_is_bounded_and_foreign_mod_does_not_consume_it(
    catalog_ledger, trusted_actor, monkeypatch
):
    state = catalog_ledger
    monkeypatch.setattr(capability_catalog, "_EMPLOYEE_OBSERVATION_LIMIT", 2)
    for index in range(3):
        _run(state, f"owned-{index}")
    foreign = trusted_actor(user_id=state.actor.user_id, mod_id="catalog-other-mod")
    for index in range(3):
        _run(state, f"foreign-{index}", actor=foreign, status="running")
    facts = _employee(state.actor.context)["execution_facts"]
    assert facts["status"] == "partial"
    assert facts["sample"] == {
        "limit": 2,
        "unit": "recent_scoped_runs",
        "task_count": 2,
        "truncated": True,
    }
    assert facts["workload"]["queued"] == 2
    assert facts["workload"]["active"] == 0
    _assert_unknown_capacity(facts)
