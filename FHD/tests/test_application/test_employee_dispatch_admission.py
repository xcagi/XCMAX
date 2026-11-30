"""Real SQL claims enforce employee capacity without replacing the run/lease ledger."""

from __future__ import annotations

import copy
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.dispatch_admission import (
    EmployeeDispatchError,
    bind_dispatch_contract,
)
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def dispatch_db(tmp_path, monkeypatch):
    from app.application import capability_catalog

    engine = create_engine(
        f"sqlite:///{tmp_path / 'dispatch.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA journal_mode=WAL")
    factory = sessionmaker(bind=engine)
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    runs._ensure_schema()
    queue._ensure_schema()
    state = SimpleNamespace(authorized=True, version="digest-v1", capacity=1)

    def employee(context, employee_id, expected_digest=""):
        if not state.authorized or expected_digest not in {"", state.version}:
            return None
        return {
            "employee_id": employee_id,
            "contract_digest": state.version,
            "version": "1.0.0",
            "capabilities": [{"key": "finance.review"}],
            "capability_id": f"employee.{employee_id}.execute",
            "limits": {"max_concurrency": state.capacity},
            "health_status": "unknown",
            "authorized_tool_ids": [],
        }

    monkeypatch.setattr(capability_catalog, "authorized_employee", employee)
    yield SimpleNamespace(factory=factory, runs=runs, queue=queue, authority=state)
    engine.dispose()


def _enqueue(
    db, employee="analyst", *, tenant="tenant-a", raw_limit=99, budget=None, requirements=None
):
    run = AgentRun(user_id="owner", message="original assignment", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": tenant, "employee_id": employee}
    run.metadata["task_context"] = {"task_id": run.run_id}
    bind_dispatch_contract(
        run,
        {
            "version": 1,
            "employee_id": employee,
            "employee_digest": db.authority.version,
            "required_tools": [],
            "max_concurrency": raw_limit,
            **({"requirements": requirements} if requirements else {}),
        },
    )
    if budget:
        run.metadata.update(budget)
    saved = db.runs.save(run)
    db.queue.enqueue(saved)
    return saved


def _later(seconds):
    return (datetime.fromisoformat(utc_now_iso()) + timedelta(seconds=seconds)).isoformat()


def test_distinct_runs_contend_for_one_employee_slot(dispatch_db):
    db = dispatch_db
    runs = [_enqueue(db) for _ in range(2)]
    now = utc_now_iso()

    def claim(index):
        queue = SQLAlchemyTaskExecutionRepository(session_factory=db.factory)
        return queue.claim(f"worker-{index}", lease_seconds=30, now=now)

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(claim, range(8)))
    winner = [claim for claim in claims if claim is not None]
    assert len(winner) == 1  # The proposal's max_concurrency=99 cannot grant slots.
    loser = next(run for run in runs if run.run_id != winner[0].run_id)
    assert db.queue.get(loser.run_id).execution_count == 0
    assert db.queue.get(loser.run_id).state == "queued"
    assert db.queue.get(loser.run_id).last_error_code == "employee_capacity_busy"
    assert db.queue.finish(
        winner[0].run_id,
        winner[0].lease_owner,
        "failed",
        execution_count=winner[0].execution_count,
    )
    admitted = db.queue.claim("available-worker", lease_seconds=30, now=_later(2))
    assert admitted.run_id == loser.run_id
    assert admitted.execution_count == 1
    assert admitted.last_error_code == ""


@pytest.mark.parametrize("separate_scope", ["employee", "tenant"])
def test_independent_employee_scopes_do_not_share_capacity(dispatch_db, separate_scope):
    db = dispatch_db
    first = _enqueue(db)
    second = _enqueue(
        db,
        employee="reviewer" if separate_scope == "employee" else "analyst",
        tenant="tenant-b" if separate_scope == "tenant" else "tenant-a",
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda i: db.queue.claim(str(i), lease_seconds=30), range(2)))
    assert {claim.run_id for claim in claims if claim} == {first.run_id, second.run_id}


@pytest.mark.parametrize("change", ["revoked", "version", "capacity"])
def test_changed_authority_blocks_before_claim_and_preserves_contract(dispatch_db, change):
    db = dispatch_db
    original = _enqueue(db)
    if change == "revoked":
        db.authority.authorized = False
    elif change == "version":
        db.authority.version = "digest-v2"
    else:
        db.authority.capacity = 0
    assert db.queue.claim("worker", lease_seconds=30) is None
    saved = db.runs.get(original.run_id)
    assert saved.status == db.queue.get(original.run_id).state == "blocked"
    assert saved.metadata["dispatch_contract"] == original.metadata["dispatch_contract"]
    assert saved.metadata["dispatch_decision"] == original.metadata["dispatch_decision"]
    assert db.queue.get(original.run_id).execution_count == 0
    assert saved.error == (
        "employee_capacity_invalid" if change == "capacity" else "employee_authority_changed"
    )


def test_revocation_between_claim_and_worker_stops_execution(dispatch_db):
    db = dispatch_db
    run = _enqueue(db)
    claim = db.queue.claim("worker", lease_seconds=30)
    assert claim is not None
    db.authority.authorized = False

    def forbidden(_repository):
        pytest.fail("revoked employee reached the execution kernel")

    dispatcher = AgentTaskDispatcher(
        execution_repository=db.queue, run_repository=db.runs, orchestrator_factory=forbidden
    )
    dispatcher._execute_claim(claim, "worker")
    assert db.queue.get(run.run_id).state == "blocked"
    assert db.runs.get(run.run_id).error == "employee_authority_changed"


def test_unknown_effect_retains_capacity_and_cannot_be_reassigned(dispatch_db):
    db = dispatch_db
    run = _enqueue(db)
    waiting = _enqueue(db)
    first = db.queue.claim("old-worker", lease_seconds=1, run_id=run.run_id)
    assert db.queue.mark_open_effect(
        run.run_id, "unreconciled-payment", owner_id="old-worker", execution_count=1
    )
    assert db.queue.claim("replacement", lease_seconds=30, now=_later(3)) is None
    assert db.queue.get(run.run_id).state == "unknown"
    assert db.queue.get(waiting.run_id).state == "queued"
    assert db.queue.get(waiting.run_id).execution_count == 0
    assert not db.queue.heartbeat(
        run.run_id, "old-worker", execution_count=first.execution_count, lease_seconds=30
    )
    assert (
        db.runs.get(run.run_id).metadata["dispatch_contract"] == run.metadata["dispatch_contract"]
    )


def test_restart_recovers_same_assignment_and_fences_prior_owner(dispatch_db):
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        WorkerLeaseLost,
    )

    db = dispatch_db
    run = _enqueue(db)
    old = db.queue.claim("old", lease_seconds=1)
    restarted = SQLAlchemyTaskExecutionRepository(session_factory=db.factory)
    fresh = restarted.claim("new", lease_seconds=30, now=_later(2))
    assert fresh.run_id == run.run_id
    assert (fresh.execution_count, fresh.recovery_count) == (2, 1)
    assert db.runs.get(run.run_id).metadata == run.metadata
    with pytest.raises(WorkerLeaseLost):
        ClaimedRunRepository(db.runs, old, "old").save(copy.deepcopy(run))


def test_capacity_wait_does_not_starve_other_employees(dispatch_db):
    db = dispatch_db
    _enqueue(db)
    assert db.queue.claim("busy", lease_seconds=30)
    for _ in range(9):
        _enqueue(db)
    free = _enqueue(db, employee="reviewer")
    now = utc_now_iso()
    # One bounded scan defers the first eight busy rows without consuming attempts.
    assert db.queue.claim("poll-one", lease_seconds=30, now=now) is None
    admitted = db.queue.claim("poll-two", lease_seconds=30, now=now)
    assert admitted.run_id == free.run_id


def test_original_budget_reservations_block_insolvent_dispatch(dispatch_db):
    db = dispatch_db
    run = _enqueue(db, budget={"ai_cost_budget_units": 1, "reserved_cost_units": 2})
    assert db.queue.claim("worker", lease_seconds=30) is None
    assert db.runs.get(run.run_id).error == "employee_budget_exceeded"
    assert db.queue.get(run.run_id).execution_count == 0
    assert db.runs.get(run.run_id).metadata["reserved_cost_units"] == 2


def test_contract_cannot_change_employee_or_grant_missing_tools(dispatch_db):
    db = dispatch_db
    original = _enqueue(db)
    changed = copy.deepcopy(original)
    changed.metadata["dispatch_contract"]["employee_id"] = "different"
    with pytest.raises(EmployeeDispatchError, match="身份"):
        bind_dispatch_contract(changed, changed.metadata["dispatch_contract"])
    changed = copy.deepcopy(original)
    changed.metadata["dispatch_contract"]["required_tools"] = ["payments.send"]
    with pytest.raises(EmployeeDispatchError, match="不具备"):
        bind_dispatch_contract(changed, changed.metadata["dispatch_contract"])


def _reassign(db, original, *, employee="reviewer", **overrides):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    contract = copy.deepcopy(original.metadata["dispatch_contract"])
    contract.update(employee_id=employee, capability_versions={})
    contract.update(overrides)
    return db.queue.reassign_employee(
        original.run_id,
        run_repository=db.runs,
        expected_execution_count=db.queue.get(original.run_id).execution_count,
        expected_contract_digest=canonical_hash(original.metadata["dispatch_contract"]),
        replacement_contract=contract,
    )


def test_same_run_reassignment_preserves_checkpoint_and_assignment_history(
    dispatch_db, monkeypatch
):
    from app.application.agent_orchestrator import tool_permission
    from app.application.agent_orchestrator.run_models import AgentStep

    monkeypatch.setattr(tool_permission, "actor_tool_denial", lambda *args: None)
    db = dispatch_db
    original = _enqueue(db)
    original.steps = [
        AgentStep(
            node_id="remaining_read",
            tool_id="tasks",
            action="query",
            params={"limit": 1},
            risk="low",
            idempotent=True,
        )
    ]
    original.metadata["checkpoint"] = {"remaining_goal": "verify balances", "completed": ["read"]}
    original = db.runs.save(original)
    changed = _reassign(db, original)
    assert changed.run_id == original.run_id
    assert changed.created_at == original.created_at
    assert changed.metadata["runtime_context"]["employee_id"] == "reviewer"
    assert changed.metadata["checkpoint"] == original.metadata["checkpoint"]
    assert [step.to_dict() for step in changed.steps] == [step.to_dict() for step in original.steps]
    assert (
        changed.metadata["dispatch_history"][0]["contract"]
        == original.metadata["dispatch_contract"]
    )
    assert (
        changed.metadata["dispatch_history"][0]["decision"]
        == original.metadata["dispatch_decision"]
    )
    assert db.queue.get(original.run_id).execution_count == 0
    assert db.queue.claim("new", lease_seconds=30).run_id == original.run_id


def test_concurrent_reassignment_has_one_original_contract_winner(dispatch_db):
    db = dispatch_db
    original = _enqueue(db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        transfers = list(
            pool.map(
                lambda employee: _reassign(db, original, employee=employee), ["reviewer", "auditor"]
            )
        )
    assert sum(transfer is not None for transfer in transfers) == 1
    assert len(db.runs.get(original.run_id).metadata["dispatch_history"]) == 1


@pytest.mark.parametrize("unsafe", ["active", "unknown", "sdk", "contract"])
def test_reassignment_refuses_unsettled_or_changed_original_authority(dispatch_db, unsafe):
    db = dispatch_db
    original = _enqueue(db)
    if unsafe == "active":
        assert db.queue.claim("old", lease_seconds=30)
        assert _reassign(db, original) is None
        return
    if unsafe == "unknown":
        assert db.queue.claim("old", lease_seconds=1)
        db.queue.mark_open_effect(original.run_id, "effect", owner_id="old", execution_count=1)
        assert db.queue.claim("new", lease_seconds=30, now=_later(3)) is None
        assert _reassign(db, original) is None
        return
    if unsafe == "sdk":
        original.metadata["runtime_context"]["_employee_gate_contract"] = {"employee_id": "analyst"}
        original = db.runs.save(original)
    with pytest.raises(EmployeeDispatchError) as exc:
        _reassign(db, original, **({"max_concurrency": 500} if unsafe == "contract" else {}))
    assert exc.value.code == (
        "employee_gate_reauthorization_required"
        if unsafe == "sdk"
        else "employee_reassignment_scope_changed"
    )
    assert db.runs.get(original.run_id).metadata == original.metadata


def test_normal_save_cannot_rewrite_reassignment_history(dispatch_db):
    db = dispatch_db
    original = _enqueue(db)
    changed = _reassign(db, original)
    changed.metadata["dispatch_history"] = []
    with pytest.raises(ValueError):
        db.runs.save(changed)
    assert len(db.runs.get(original.run_id).metadata["dispatch_history"]) == 1


def test_each_tool_boundary_reads_original_claim_not_caller_identity(dispatch_db):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.dispatch_admission import worker_dispatch_denial

    db = dispatch_db
    original = _enqueue(db)
    claim = db.queue.claim("worker", lease_seconds=30)
    with worker_claim_scope(db.runs, claim, "worker"):
        assert worker_dispatch_denial() is None
        db.authority.authorized = False
        denial = worker_dispatch_denial()
        assert denial["error_code"] == "employee_authority_changed"
        assert denial["outcome"] == "not_started"
    assert db.runs.get(original.run_id).metadata == original.metadata


def test_capacity_projection_keeps_unknown_occupied_and_is_read_only(dispatch_db, monkeypatch):
    from app.application.agent_orchestrator.dispatch_admission import employee_capacity_snapshot
    from app.infrastructure.auth import agent_mod_scope

    db = dispatch_db
    original = _enqueue(db)
    waiting = _enqueue(db)
    _enqueue(db, tenant="other-tenant")
    db.queue.claim("old", lease_seconds=1, run_id=original.run_id)
    db.queue.mark_open_effect(original.run_id, "effect", owner_id="old", execution_count=1)
    db.queue.claim("new", lease_seconds=30, run_id=original.run_id, now=_later(3))
    monkeypatch.setattr(agent_mod_scope, "_bound_actor", lambda context: object())
    before = [db.queue.get(run.run_id).to_dict() for run in (original, waiting)]
    snapshot = employee_capacity_snapshot(
        {"tenant_id": "tenant-a"},
        [{"employee_id": "analyst", "limits": {"max_concurrency": 1}}],
        queue=db.queue,
    )["analyst"]
    assert (
        snapshot["unknown_count"],
        snapshot["queue_depth"],
        snapshot["remaining_concurrency"],
    ) == (1, 1, 0)
    assert snapshot["estimated_wait_seconds"] is None
    assert [db.queue.get(run.run_id).to_dict() for run in (original, waiting)] == before


@pytest.fixture
def batch_dispatch(dispatch_db, monkeypatch):
    from app.application.agent_orchestrator import (
        run_repository,
        task_dispatcher,
        task_execution_repository,
        tool_permission,
    )
    from app.infrastructure.auth import agent_mod_scope

    db = dispatch_db
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: db.runs)
    monkeypatch.setattr(
        task_execution_repository, "get_task_execution_repository", lambda: db.queue
    )
    monkeypatch.setattr(task_dispatcher, "notify_agent_task_dispatcher", lambda: None)
    monkeypatch.setattr(tool_permission, "actor_tool_denial", lambda *args: None)
    monkeypatch.setattr(
        agent_mod_scope, "_bound_actor", lambda context: SimpleNamespace(id="owner")
    )
    return db


def _batch_assignments():
    return [
        {
            "employee_id": employee,
            "execution": {"tool_id": "employee", "action": "execute"},
            "assigned_task": f"Read the {employee} evidence",
            "dispatch_contract": {
                "version": 1,
                "employee_id": employee,
                "employee_digest": "digest-v1",
                "parent_goal_sha256": hashlib.sha256(
                    b"Review both independent sources"
                ).hexdigest(),
                "required_tools": [],
                "requirements": {
                    "task_id": employee,
                    "goal": f"Read the {employee} evidence",
                    "estimated_cost_units": 4.0,
                    "depends_on": [],
                    "resource_keys": [],
                },
            },
        }
        for employee in ("analyst", "reviewer")
    ]


def _submit_batch(*, assignments=None, **context):
    from app.application.agent_orchestrator.dispatch_admission import submit_dispatch_batch

    return submit_dispatch_batch(
        runtime_context={
            "tenant_id": "tenant-a",
            "user_id": "owner",
            "ai_cost_budget_units": 20,
            **context,
        },
        task="Review both independent sources",
        work_order_id="work-order-1",
        assignments=_batch_assignments() if assignments is None else assignments,
    )


def test_batch_atomically_publishes_real_parent_children_budget_and_queue(batch_dispatch):
    db = batch_dispatch
    result = _submit_batch()
    assert result["execution_state"] == "queued"
    parent = db.runs.get(result["parent_run_id"])
    assert len(parent.steps) == 1
    assert (parent.steps[0].tool_id, parent.steps[0].action) == ("tasks", "query")
    assert parent.metadata["reserved_cost_units"] == 8
    assert parent.status == "queued" and not parent.tool_calls
    for child_id in result["child_run_ids"].values():
        child = db.runs.get(child_id)
        assert db.queue.get(child_id).state == "queued"
        assert child.metadata["runtime_context"]["parent_run_id"] == parent.run_id
        assert (
            child.metadata["runtime_context"]["parent_task_id"]
            == parent.metadata["task_context"]["task_id"]
        )
        assert child.metadata["ai_cost_budget_units"] == 4
        assert child.metadata["parent_budget_reservation"]["remaining_units"] == 4
    repeated = _submit_batch()
    assert repeated == result
    assert len(db.runs.list_recent(user_id="owner")) == 3


@pytest.mark.parametrize("problem", ["budget", "dependency", "cycle", "second_child"])
def test_batch_rejects_partial_publication(batch_dispatch, monkeypatch, problem):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    db = batch_dispatch
    assignments = _batch_assignments()
    context = {}
    if problem == "budget":
        context["ai_cost_budget_units"] = 7
    elif problem == "dependency":
        assignments[1]["dispatch_contract"]["requirements"]["depends_on"] = ["missing"]
    elif problem == "cycle":
        assignments[0]["dispatch_contract"]["requirements"]["depends_on"] = ["reviewer"]
        assignments[1]["dispatch_contract"]["requirements"]["depends_on"] = ["analyst"]
    else:
        original = SQLAlchemyTaskExecutionRepository.enqueue_in_session
        count = 0

        def fail_second(self, db, run, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise ValueError("injected second child publication failure")
            return original(self, db, run, **kwargs)

        monkeypatch.setattr(SQLAlchemyTaskExecutionRepository, "enqueue_in_session", fail_second)
    with pytest.raises(ValueError):
        _submit_batch(assignments=assignments, **context)
    assert db.runs.list_recent(user_id="owner") == []
    assert db.queue.claim("worker", lease_seconds=30) is None


def test_batch_contract_budget_includes_original_verification_reserve(batch_dispatch):
    assignments = _batch_assignments()
    for row in assignments:
        row["dispatch_contract"]["parent_budget_limit_units"] = 8
    # Context authorizes 20, but the user's lower cap only covers child slices.
    with pytest.raises(EmployeeDispatchError) as exc:
        _submit_batch(assignments=assignments)
    assert exc.value.code == "employee_verification_budget_insufficient"
    assert batch_dispatch.runs.list_recent(user_id="owner") == []
    assert batch_dispatch.queue.claim("worker", lease_seconds=30) is None


@pytest.mark.parametrize("limit,expected", [(9, 9), (100, 20)])
def test_batch_contract_budget_can_tighten_but_never_expand_authority(
    batch_dispatch, limit, expected
):
    assignments = _batch_assignments()
    for row in assignments:
        row["dispatch_contract"]["parent_budget_limit_units"] = limit
    result = _submit_batch(assignments=assignments)
    parent = batch_dispatch.runs.get(result["parent_run_id"])
    assert parent.metadata["ai_cost_budget_units"] == expected
    assert parent.metadata["reserved_cost_units"] == 8


def test_batch_readback_does_not_accept_queued_child_as_parent_completion(batch_dispatch):
    from app.application.agent_orchestrator.dispatch_batch import verify_dispatch_batch

    db = batch_dispatch
    result = _submit_batch()
    parent = db.runs.get(result["parent_run_id"])
    step = parent.steps[0]
    report = verify_dispatch_batch(
        parent,
        step,
        {"success": True, "count": 1, "data": [{"task_id": step.params["task_id"]}]},
        {**parent.metadata["runtime_context"], "run_id": parent.run_id},
    )
    assert report["status"] == "inconclusive"
    assert report["code"] == "dispatch_child_pending_or_changed"


def test_child_budget_settlement_is_atomic_and_immutable(batch_dispatch):
    db = batch_dispatch
    result = _submit_batch()
    child = db.runs.get(next(iter(result["child_run_ids"].values())))
    child.metadata["ai_cost_units_total"] = 2
    child = db.runs.save(child)
    parent = db.runs.get(result["parent_run_id"])
    assert parent.metadata["ai_cost_units_total"] == 2
    assert parent.metadata["reserved_cost_units"] == 6
    assert child.metadata["parent_budget_reservation"]["accounted_units"] == 2
    db.runs.save(child)
    assert db.runs.get(parent.run_id).metadata["reserved_cost_units"] == 6
    forged = copy.deepcopy(child)
    forged.metadata["parent_budget_reservation"]["accounted_units"] = 0
    retained = db.runs.save(forged)
    assert retained.metadata["parent_budget_reservation"]["accounted_units"] == 2
    assert db.runs.get(parent.run_id).metadata["reserved_cost_units"] == 6


def test_stale_parent_snapshot_cannot_replenish_or_erase_child_budget(batch_dispatch):
    db = batch_dispatch
    result = _submit_batch()
    stale_parent = db.runs.get(result["parent_run_id"])
    child = db.runs.get(next(iter(result["child_run_ids"].values())))
    child.metadata["ai_cost_units_total"] = 3
    db.runs.save(child)
    stale_parent.metadata["reserved_cost_units"] = 0
    saved = db.runs.save(stale_parent)
    assert (saved.metadata["reserved_cost_units"], saved.metadata["ai_cost_units_total"]) == (5, 3)


def test_batch_keeps_budget_for_original_parent_verification(batch_dispatch):
    with pytest.raises(EmployeeDispatchError) as exc:
        _submit_batch(ai_cost_budget_units=8)
    assert exc.value.code == "employee_verification_budget_insufficient"
    assert batch_dispatch.runs.list_recent(user_id="owner") == []


def test_gateway_hook_lends_remaining_slice_and_charges_nested_cost_once(batch_dispatch):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_runtime.gateway import _insert_parent

    db = batch_dispatch
    result = _submit_batch()
    wrapper = db.runs.get(next(iter(result["child_run_ids"].values())))
    claim = db.queue.claim("worker", lease_seconds=30, run_id=wrapper.run_id)
    wrapper.status = "running"
    step = wrapper.steps[0]
    step.status = "running"
    wrapper.tool_calls.append(
        ToolCall(
            step_id=step.step_id,
            node_id=step.node_id,
            tool_id=step.tool_id,
            action=step.action,
            params=copy.deepcopy(step.params),
            cost_units=2,
        )
    )
    wrapper.metadata["ai_cost_units_total"] = 2
    wrapper = db.runs.save(wrapper)
    child = AgentRun(user_id=wrapper.user_id, message=wrapper.message, intent="xiaox.runtime")
    child.metadata.update(runtime_type="xiaox", xiaox_runtime={})
    child.metadata["runtime_context"] = {
        **wrapper.metadata["runtime_context"],
        "parent_run_id": wrapper.run_id,
        "parent_task_id": wrapper.metadata["task_context"]["task_id"],
        "run_id": wrapper.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
        "task_id": child.run_id,
    }
    apply_task_context(child, child.metadata["runtime_context"])
    bind_dispatch_contract(child, wrapper.metadata["dispatch_contract"])
    with worker_claim_scope(db.runs, claim, "worker"):
        child, created = _insert_parent(db.runs, child, queue=db.queue)
    assert created
    assert child.metadata["ai_cost_budget_units"] == 2
    assert child.metadata["parent_budget_reservation"]["budget_units"] == 2
    assert db.runs.get(wrapper.run_id).metadata["reserved_cost_units"] == 2
    child.metadata["ai_cost_units_total"] = 1
    child = db.runs.save(child)
    assert db.runs.get(wrapper.run_id).metadata["ai_cost_units_total"] == 3
    assert db.runs.get(result["parent_run_id"]).metadata["ai_cost_units_total"] == 3
    db.runs.save(child)
    db.runs.save(wrapper)  # A valid old display snapshot cannot reset propagated cost.
    parent = db.runs.get(result["parent_run_id"])
    assert (parent.metadata["ai_cost_units_total"], parent.metadata["reserved_cost_units"]) == (
        3,
        5,
    )


def _registered_delegation(trusted_actor, monkeypatch, *, hierarchy=True):
    from app.application import capability_catalog
    from app.application.agent_orchestrator import tool_permission
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    actor = trusted_actor()
    monkeypatch.setattr(
        capability_catalog,
        "authorized_employee",
        lambda context, employee_id, **kw: {
            "employee_id": employee_id,
            "contract_digest": "digest-v1",
            "version": "1.0",
            "limits": {"max_concurrency": 1},
        },
    )
    monkeypatch.setattr(tool_permission, "actor_tool_denial", lambda *args: None)
    runs = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    queue._ensure_schema()
    root = AgentRun(
        user_id=str(actor.user_id),
        message="Read delegated evidence",
        intent="xiaox.runtime",
        status="queued",
    )
    contract = {
        "version": 1,
        "employee_id": "analyst",
        "employee_digest": "digest-v1",
        "required_tools": [],
        "requirements": {"estimated_cost_units": 8},
    }
    root.metadata.update(runtime_type="xiaox", ai_cost_budget_units=12)
    root.metadata["runtime_context"] = {
        **actor.context,
        "employee_id": "analyst",
        "task_id": root.run_id,
        "dispatch_contract": contract,
    }
    apply_task_context(root, root.metadata["runtime_context"])
    bind_dispatch_contract(root, contract)
    goal = build_goal_contract(root)
    root.metadata.update(runtime_goal_contract=goal, runtime_goal_digest=goal["digest"])
    root = runs.save(root)
    queue.enqueue(root)
    claim = queue.claim("sdk-worker", lease_seconds=30, run_id=root.run_id)
    root.status = "running"
    runs.save(root)
    store = XiaoxBindingStore(runs)
    grant = store.create(root.run_id)
    spec = get_tool_action_spec("employee", "execute")
    assert spec is not None
    actions = ["employee.execute", "sales.query"]
    if hierarchy:
        store.revise_hierarchy(
            root.run_id,
            {
                "expected_version": 0,
                "reason": "Delegate the original evidence read",
                "nodes": [
                    {
                        "node_id": "delegate",
                        "goal": "Read the assigned evidence",
                        "kind": "atomic",
                        "covers": ["original"],
                        "capability": {
                            "tool_id": "employee",
                            "action": "execute",
                            "schema_digest": spec.schema_digest,
                        },
                        "budget_units": 6,
                        "allowed_actions": actions,
                    }
                ],
            },
            generation=grant.binding.metadata["generation"],
        )
    params = {"employee_id": "analyst", "task": "Read the assigned evidence"}
    call, created = store.claim_call(
        root.run_id,
        "delegate-call",
        tool_id="employee",
        action="execute",
        params=params,
        read_only=False,
        generation=grant.binding.metadata["generation"],
        cost_units=2,
        budget_units=6,
        goal_node_id="delegate" if hierarchy else "",
        schema_digest=spec.schema_digest,
    )
    assert created
    context = XiaoxToolBridge._child_context(store.get(root.run_id), call)
    context["tool_schema_digest"] = spec.schema_digest
    parent = AgentOrchestrator(repository=runs).start_run_from_plan(
        user_id=root.user_id,
        message="Execute the registered employee action",
        runtime_context=context,
        plan=PlanGraph(
            plan_id=f"plan_{call['child_task_id']}",
            intent="employee.execute",
            nodes=[
                WorkflowNode(node_id="action", tool_id="employee", action="execute", params=params)
            ],
        ),
        auto_execute=False,
    )
    store.record_call(root.run_id, "delegate-call", child_run_id=parent.run_id)
    parent.status = "running"
    step = parent.steps[0]
    step.status = "running"
    parent.tool_calls.append(
        ToolCall(
            step_id=step.step_id,
            node_id=step.node_id,
            tool_id=step.tool_id,
            action=step.action,
            params=copy.deepcopy(step.params),
            cost_units=2,
        )
    )
    parent.metadata["ai_cost_units_total"] = 2
    parent = runs.save(parent)
    child = AgentRun(user_id=root.user_id, message=parent.message, intent="xiaox.runtime")
    child.metadata.update(runtime_type="xiaox", xiaox_runtime={}, runtime_allowed_actions=actions)
    child.metadata["runtime_context"] = {
        **parent.metadata["runtime_context"],
        "parent_run_id": parent.run_id,
        "parent_task_id": call["child_task_id"],
        "run_id": parent.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
        "task_id": child.run_id,
    }
    apply_task_context(child, child.metadata["runtime_context"])
    bind_dispatch_contract(child, parent.metadata["dispatch_contract"])
    return SimpleNamespace(
        runs=runs, queue=queue, store=store, root=root, parent=parent, child=child, claim=claim
    )


@pytest.mark.parametrize("hierarchy", [False, True])
def test_registered_sdk_action_can_lend_its_original_slice(trusted_actor, monkeypatch, hierarchy):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_runtime.gateway import _insert_parent
    from app.infrastructure.xiaox.receipts import read_call_receipt

    db = _registered_delegation(trusted_actor, monkeypatch, hierarchy=hierarchy)
    with worker_claim_scope(db.runs, db.claim, "sdk-worker"):
        child, created = _insert_parent(db.runs, db.child, queue=db.queue)
    assert created and child.metadata["ai_cost_budget_units"] == 4
    assert child.metadata["parent_budget_reservation"]["parent_run_id"] == db.parent.run_id
    assert db.runs.get(db.parent.run_id).metadata["reserved_cost_units"] == 4
    assert db.runs.get(db.root.run_id).metadata["reserved_cost_units"] == 6
    child.metadata["ai_cost_units_total"] = 1
    db.runs.save(child)
    db.runs.save(child)
    binding = db.store.get(db.root.run_id)
    receipt = read_call_receipt(db.store, binding, binding.metadata["calls"]["delegate-call"])
    db.store.record_call(db.root.run_id, "delegate-call", receipt=receipt)
    db.store.record_call(db.root.run_id, "delegate-call", receipt=receipt)
    root = db.runs.get(db.root.run_id)
    assert (root.metadata["ai_cost_units_total"], root.metadata["reserved_cost_units"]) == (3, 3)
    assert "parent_budget_reservation" not in db.runs.get(db.parent.run_id).metadata


@pytest.mark.parametrize(
    "fault",
    [
        "unregistered",
        "fingerprint",
        "task",
        "goal_node",
        "lease",
        "grant",
        "scope",
        "seal",
        "unknown",
    ],
)
def test_delegated_budget_rejects_forged_or_expired_original_binding(
    trusted_actor, monkeypatch, fault
):
    import json

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.application.agent_runtime.gateway import _insert_parent
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    db = _registered_delegation(trusted_actor, monkeypatch)
    # Inject corruption/expiry into existing SQL facts, never grant authority by a context flag.
    with db.runs.transaction() as session:
        record = session.get(AgentRunRecord, db.root.run_id)
        saved = json.loads(record.payload_json)
        runtime = saved["metadata"]["xiaox_runtime"]
        call = runtime["calls"]["delegate-call"]
        if fault == "unregistered":
            runtime["calls"] = {}
        elif fault == "fingerprint":
            call["fingerprint"] = "0" * 64
        elif fault == "task":
            call["child_task_id"] = "unrelated-task"
        elif fault == "goal_node":
            call["goal_node_id"] = "unrelated-node"
        elif fault == "grant":
            runtime["expires_at"] = 0
        elif fault == "unknown":
            call["state"] = "unknown"
        elif fault == "lease":
            session.get(AgentTaskExecutionRecord, db.root.run_id).lease_expires_at = _later(-1)
        elif fault == "seal":
            db.child.metadata["runtime_context"]["_actor_authorization"] = {"session_row_id": -1}
        else:
            db.child.metadata["runtime_context"]["tenant_id"] = "unrelated-tenant"
        record.payload_json = json.dumps(saved)
    before = db.runs.get(db.parent.run_id).to_dict()
    with worker_claim_scope(db.runs, db.claim, "sdk-worker"):
        with pytest.raises((XiaoxBindingError, WorkerLeaseLost)):
            _insert_parent(db.runs, db.child, queue=db.queue)
    assert db.runs.get(db.child.run_id) is None
    assert db.queue.get(db.child.run_id) is None
    assert db.runs.get(db.parent.run_id).to_dict() == before


def test_original_dispatcher_recovery_rediscovers_and_scores_safe_replacement(
    batch_dispatch, monkeypatch
):
    from app.application import capability_catalog
    from app.application.agent_orchestrator.employee_reassignment import (
        recover_employee_assignments,
    )

    db = batch_dispatch
    original = _enqueue(
        db,
        requirements={
            "task_id": "finance",
            "goal": "Verify the ledger",
            "capability_ids": ["finance.review"],
            "outputs": ["ledger review"],
            "acceptance": ["independently verified balances"],
        },
    )
    db.authority.version = (
        "digest-v2"  # Same semantic version, different original capability digest.
    )
    assert db.queue.claim("old", lease_seconds=30) is None
    monkeypatch.setattr(
        capability_catalog,
        "available_employees",
        lambda context, **kw: [
            {
                **capability_catalog.authorized_employee(context, "reviewer"),
                "authorized": True,
                "employee_id": "reviewer",
                "execution": {"tool_id": "employee", "action": "execute"},
            }
        ],
    )
    assert recover_employee_assignments(repository=db.runs, queue=db.queue) == 1
    fresh = db.runs.get(original.run_id)
    assert fresh.run_id == original.run_id
    assert fresh.metadata["runtime_context"]["employee_id"] == "reviewer"
    assert (
        fresh.metadata["dispatch_contract"]["capability_versions"]["employee.reviewer.execute"]
        == "digest-v2"
    )
    assert fresh.metadata["dispatch_history"][0]["contract"]["employee_digest"] == "digest-v1"
    assert db.queue.claim("replacement", lease_seconds=30).run_id == original.run_id


def test_recovery_retains_explicit_semantic_gap_and_unknown_outcome(batch_dispatch):
    from app.application.agent_orchestrator.employee_reassignment import (
        recover_employee_assignments,
    )

    db = batch_dispatch
    original = _enqueue(db)
    db.authority.version = "digest-v2"
    assert db.queue.claim("old", lease_seconds=30) is None
    assert recover_employee_assignments(repository=db.runs, queue=db.queue) == 0
    assert db.runs.get(original.run_id).error == "employee_reassignment_semantic_evidence_required"
    assert db.queue.get(original.run_id).execution_count == 0
    assert "dispatch_history" not in db.runs.get(original.run_id).metadata


def test_concurrent_sibling_settlement_keeps_one_parent_balance(batch_dispatch):
    db = batch_dispatch
    result = _submit_batch()
    children = [db.runs.get(child_id) for child_id in result["child_run_ids"].values()]
    for child, cost in zip(children, [2, 3], strict=True):
        child.metadata["ai_cost_units_total"] = cost
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(db.runs.save, children))
    parent = db.runs.get(result["parent_run_id"])
    assert parent.metadata["ai_cost_units_total"] == 5
    assert parent.metadata["reserved_cost_units"] == 3
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(db.runs.save, children))
    assert db.runs.get(parent.run_id).metadata["ai_cost_units_total"] == 5


def test_assignment_versions_freeze_digest_even_when_semver_is_unchanged(dispatch_db):
    db = dispatch_db
    original = _enqueue(db)
    assert original.metadata["dispatch_contract"]["capability_versions"] == {
        "employee.analyst.execute": "digest-v1"
    }
    db.authority.version = "digest-v2"
    assert db.queue.claim("worker", lease_seconds=30) is None
    assert db.runs.get(original.run_id).error == "employee_authority_changed"
