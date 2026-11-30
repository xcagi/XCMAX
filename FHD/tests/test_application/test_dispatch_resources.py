"""The original SQL queue owns dependency waits, resource contention and recovery."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from app.application.agent_orchestrator.dispatch_admission import (
    EmployeeDispatchError,
    bind_dispatch_contract,
)
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall, utc_now_iso
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_employee_dispatch_admission import (
    _batch_assignments,
    _later,
    _registered_delegation,
    _submit_batch,
)
from tests.test_application.test_employee_dispatch_admission import (
    batch_dispatch as batch_dispatch,
)
from tests.test_application.test_employee_dispatch_admission import (
    dispatch_db as dispatch_db,
)


def _assignments(*, dependency=False, resource=False):
    rows = _batch_assignments()
    if dependency:
        rows[1]["dispatch_contract"]["requirements"]["depends_on"] = ["analyst"]
    if resource:
        for row in rows:
            row["dispatch_contract"]["requirements"]["resource_keys"] = ["original-workbook"]
    return rows


def _finish_original(db, claim, monkeypatch, *, success=True):
    """Exercise the verifier with a separate SQL readback, never a status-only pass."""
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.run_knowledge import _dispatch_outcome
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    with db.factory.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS independent_result (run_id TEXT PRIMARY KEY, accepted INTEGER)"
            )
        )
        connection.execute(
            text("INSERT INTO independent_result VALUES (:id, :accepted)"),
            {"id": claim.run_id, "accepted": int(success)},
        )

    def readback(**kwargs):
        with db.factory() as connection:
            accepted = connection.execute(
                text("SELECT accepted FROM independent_result WHERE run_id=:id"),
                {"id": claim.run_id},
            ).scalar()
        return {
            "status": "verified" if accepted else "failed",
            "code": "original_sql_readback",
            "checks": [
                {
                    "check_id": "receipt",
                    "status": "passed" if accepted else "failed",
                    "source": "separate_sql_connection",
                    "evidence": {"run_id": claim.run_id, "accepted": accepted},
                }
            ],
        }

    run = db.runs.get(claim.run_id)
    run.status = "running"
    run = db.runs.save(run)
    step = run.steps[0]
    step.status, step.attempt_count = "completed", 1
    step.output = {"success": True, "result_id": claim.run_id}
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id=step.tool_id,
        action=step.action,
        params=copy.deepcopy(step.params),
        status="completed",
        output=copy.deepcopy(step.output),
        cost_units=1,
        metadata={"attempt_count": 1},
    )
    run.tool_calls.append(call)
    context = run.metadata["runtime_context"]
    spec = ToolActionSpecV2(
        tool_id=step.tool_id,
        action=step.action,
        read_only=False,
        output_schema={"type": "object", "properties": {"success": {"type": "boolean"}}},
    )
    freeze_verification_contract(run, step, call, spec, context)
    bind_execution_receipt(call)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )
    verdict = verify_step_result(run=run, step=step, call=call, context=context)
    assert verdict["accepted"] is success
    run.status = "completed" if success else "failed"
    run.final_output = {"node_outputs": {step.node_id: copy.deepcopy(step.output)}}
    run = db.runs.save(run)
    assert _dispatch_outcome(run) is success
    assert db.queue.finish(
        run.run_id,
        claim.lease_owner,
        "succeeded" if success else "failed",
        execution_count=claim.execution_count,
    )
    return run


def test_dependency_waits_without_attempt_then_resumes_original_run_after_restart(
    batch_dispatch, monkeypatch
):
    db = batch_dispatch
    batch = _submit_batch(assignments=_assignments(dependency=True))
    first, second = (batch["child_run_ids"][key] for key in ("analyst", "reviewer"))
    assert db.queue.claim("too-early", lease_seconds=30, run_id=second) is None
    waiting = db.queue.get(second)
    assert (waiting.state, waiting.execution_count, waiting.last_error_code) == (
        "queued",
        0,
        "employee_dependency_pending",
    )
    original_contract = copy.deepcopy(db.runs.get(second).metadata["dispatch_contract"])
    claim = db.queue.claim("first-worker", lease_seconds=30, run_id=first)
    _finish_original(db, claim, monkeypatch)
    reopened = SQLAlchemyTaskExecutionRepository(session_factory=db.factory)
    resumed = reopened.claim("after-restart", lease_seconds=30, run_id=second, now=_later(2))
    assert resumed.run_id == second and resumed.execution_count == 1
    assert db.runs.get(second).metadata["dispatch_contract"] == original_contract


@pytest.mark.parametrize("outcome", ["self_report", "failed"])
def test_unverified_or_failed_predecessor_never_releases_dependant(
    batch_dispatch, monkeypatch, outcome
):
    db = batch_dispatch
    batch = _submit_batch(assignments=_assignments(dependency=True))
    first, second = (batch["child_run_ids"][key] for key in ("analyst", "reviewer"))
    claim = db.queue.claim("first", lease_seconds=30, run_id=first)
    if outcome == "failed":
        _finish_original(db, claim, monkeypatch, success=False)
    else:
        reported = db.runs.get(first)
        reported.status = "running"
        reported = db.runs.save(reported)
        reported.status, reported.final_output = (
            "completed",
            {"success": True, "independently_verified": True},
        )
        db.runs.save(reported)
        db.queue.finish(first, "first", "succeeded", execution_count=claim.execution_count)
    restarted = SQLAlchemyTaskExecutionRepository(session_factory=db.factory)
    assert restarted.claim("dependant", lease_seconds=30, run_id=second, now=_later(2)) is None
    assert restarted.get(second).execution_count == 0
    assert restarted.get(second).last_error_code == (
        "employee_dependency_failed" if outcome == "failed" else "employee_dependency_pending"
    )


@pytest.mark.parametrize("problem", ["missing", "cycle", "self"])
def test_invalid_dependency_graph_publishes_no_partial_work(batch_dispatch, problem):
    rows = _assignments(dependency=True)
    rows[0]["dispatch_contract"]["requirements"]["depends_on"] = [
        {"missing": "absent", "cycle": "reviewer", "self": "analyst"}[problem]
    ]
    with pytest.raises(EmployeeDispatchError):
        _submit_batch(assignments=rows)
    assert batch_dispatch.runs.list_recent() == []
    assert batch_dispatch.queue.claim("worker", lease_seconds=30) is None


def test_different_employees_atomically_contend_for_one_resource(batch_dispatch, monkeypatch):
    db = batch_dispatch
    batch = _submit_batch(assignments=_assignments(resource=True))
    children, now = list(batch["child_run_ids"].values()), utc_now_iso()

    def claim(item):
        return SQLAlchemyTaskExecutionRepository(session_factory=db.factory).claim(
            f"worker-{item}", lease_seconds=30, now=now, run_id=children[item]
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = [row for row in pool.map(claim, range(2)) if row is not None]
    assert len(claimed) == 1
    other = next(identifier for identifier in children if identifier != claimed[0].run_id)
    assert db.queue.get(other).execution_count == 0
    assert db.queue.get(other).last_error_code == "employee_resource_busy"
    _finish_original(db, claimed[0], monkeypatch)
    assert db.queue.claim("released", lease_seconds=30, run_id=other, now=_later(2)).run_id == other


@pytest.mark.parametrize("held", ["unknown", "result_pending"])
def test_unsettled_original_resource_stays_held_across_restart(batch_dispatch, held):
    db = batch_dispatch
    batch = _submit_batch(assignments=_assignments(resource=True))
    first, second = list(batch["child_run_ids"].values())
    original = db.queue.claim("original", lease_seconds=1, run_id=first)
    if held == "unknown":
        assert db.queue.mark_open_effect(
            first, "unsettled-write", owner_id="original", execution_count=original.execution_count
        )
        assert db.queue.claim("expired", lease_seconds=30, run_id=first, now=_later(3)) is None
        assert db.queue.get(first).state == "unknown"
    else:
        parked = db.runs.get(first)
        parked.status = "blocked"
        parked.metadata["recovery"] = {"state": "result_pending"}
        db.runs.save(parked)
        assert db.queue.finish(
            first, "original", "blocked", execution_count=original.execution_count
        )
    restarted = SQLAlchemyTaskExecutionRepository(session_factory=db.factory)
    assert restarted.claim("other", lease_seconds=30, run_id=second, now=_later(20)) is None
    assert (restarted.get(second).state, restarted.get(second).execution_count) == ("queued", 0)
    assert restarted.get(second).last_error_code == "employee_resource_busy"


@pytest.mark.parametrize("isolation", ["tenant", "mod"])
def test_resource_identity_is_scoped_by_tenant_and_mod(batch_dispatch, isolation):
    db = batch_dispatch
    db.authority.capacity = 2
    first = _submit_batch(assignments=_assignments(resource=True))
    context = (
        {"tenant_id": "other-tenant"}
        if isolation == "tenant"
        else {"_mod_authorization": {"mod_id": "other-mod"}}
    )
    second = _submit_batch(assignments=_assignments(resource=True), **context)
    ids = [batch["child_run_ids"]["analyst"] for batch in (first, second)]
    assert len(set(ids)) == 2
    for index, identifier in enumerate(ids):
        assert db.queue.claim(str(index), lease_seconds=30, run_id=identifier).run_id == identifier


def test_original_sdk_child_shares_assignment_slot_but_unrelated_employee_does_not(batch_dispatch):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.dispatch_resources import dispatch_resource_owner
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_runtime.gateway import _insert_parent

    db = batch_dispatch
    batch = _submit_batch(assignments=_assignments(resource=True))
    wrapper_id, other_id = list(batch["child_run_ids"].values())
    wrapper = db.runs.get(wrapper_id)
    claim = db.queue.claim("wrapper", lease_seconds=30, run_id=wrapper_id)
    wrapper.status, wrapper.steps[0].status = "running", "running"
    wrapper = db.runs.save(wrapper)
    step = wrapper.steps[0]
    child = AgentRun(user_id=wrapper.user_id, message=wrapper.message, intent="xiaox.runtime")
    child.metadata.update(runtime_type="xiaox", xiaox_runtime={})
    child.metadata["runtime_context"] = {
        **wrapper.metadata["runtime_context"],
        "parent_run_id": wrapper_id,
        "parent_task_id": wrapper.metadata["task_context"]["task_id"],
        "run_id": wrapper_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
        "task_id": child.run_id,
    }
    apply_task_context(child, child.metadata["runtime_context"])
    bind_dispatch_contract(child, wrapper.metadata["dispatch_contract"])
    with worker_claim_scope(db.runs, claim, "wrapper"):
        child, created = _insert_parent(db.runs, child, queue=db.queue)
    assert created
    assert db.queue.claim("sdk", lease_seconds=30, run_id=child.run_id).run_id == child.run_id
    assert db.queue.claim("unrelated", lease_seconds=30, run_id=other_id) is None
    assert db.queue.get(other_id).last_error_code == "employee_resource_busy"
    forged = copy.deepcopy(child)
    forged.run_id = "unbound-copy-of-the-contract"
    with db.factory() as connection:
        assert dispatch_resource_owner(connection, child).run_id == wrapper_id
        assert dispatch_resource_owner(connection, forged).run_id == forged.run_id


def _nested_sdk(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_runtime.gateway import _insert_parent
    from app.infrastructure.xiaox.queued_runtime import stage_queued_request

    db = _registered_delegation(trusted_actor, monkeypatch)
    db.child.metadata["runtime_requests"] = {"dispatch-request": {"state": "admitted"}}
    db.queued_receipt = stage_queued_request(
        db.child, "dispatch-request", {"task": db.child.message}
    )
    with worker_claim_scope(db.runs, db.claim, "sdk-worker"):
        db.child, created = _insert_parent(db.runs, db.child, queue=db.queue)
    assert created
    return db


@pytest.mark.parametrize("parked", [False, True])
def test_registered_sdk_chain_shares_original_slot_and_starts_consumer(
    trusted_actor, monkeypatch, parked
):
    from app.application.agent_orchestrator.dispatch_resources import dispatch_resource_owner
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    db = _nested_sdk(trusted_actor, monkeypatch)
    if parked:
        for run_id in (db.root.run_id, db.parent.run_id):
            ancestor = db.runs.get(run_id)
            ancestor.status = "blocked"
            ancestor.metadata["recovery"] = {"state": "result_pending"}
            db.runs.save(ancestor)
        assert db.queue.finish(
            db.root.run_id, "sdk-worker", "blocked", execution_count=db.claim.execution_count
        )
        db.store.close(db.root.run_id, "waiting_for_children")
    with db.runs.transaction(read_only=True) as session:
        assert (
            dispatch_resource_owner(session, db.runs.get(db.child.run_id)).run_id == db.root.run_id
        )
    claimed = db.queue.claim("next-sdk-worker", lease_seconds=30, run_id=db.child.run_id)
    assert claimed is not None and claimed.run_id == db.child.run_id
    reopened = XiaoxBindingStore(db.runs)
    grant = reopened.create(
        db.child.run_id, allowed_actions=db.child.metadata["runtime_allowed_actions"]
    )
    assert (
        reopened.check_current(
            db.child.run_id, generation=grant.binding.metadata["generation"]
        ).run_id
        == db.child.run_id
    )


@pytest.mark.parametrize(
    "fault", ["child", "task", "fingerprint", "budget", "contract", "employee", "scope", "receipt"]
)
def test_unproven_sdk_chain_cannot_borrow_original_employee_slot(trusted_actor, monkeypatch, fault):
    from app.application.agent_orchestrator.dispatch_resources import dispatch_resource_owner
    from app.db.models.agent import AgentRunRecord

    db = _nested_sdk(trusted_actor, monkeypatch)
    root_fault = fault in {"child", "task", "fingerprint"}
    with db.runs.transaction() as session:
        record = session.get(AgentRunRecord, db.root.run_id if root_fault else db.parent.run_id)
        payload = json.loads(record.payload_json)
        metadata = payload["metadata"]
        if root_fault:
            call = metadata["xiaox_runtime"]["calls"]["delegate-call"]
            call[
                {"child": "child_run_id", "task": "child_task_id", "fingerprint": "fingerprint"}[
                    fault
                ]
            ] = "unrelated"
        elif fault == "budget":
            metadata["ai_cost_budget_units"] = 7
        elif fault == "contract":
            metadata["dispatch_contract"]["requirements"]["goal"] = "another assignment"
        elif fault == "employee":
            metadata["runtime_context"]["employee_id"] = "reviewer"
            metadata["dispatch_contract"]["employee_id"] = "reviewer"
        elif fault == "scope":
            metadata["runtime_context"]["tenant_id"] = "another-tenant"
        else:
            metadata["child_results"][db.child.run_id]["contract_sha256"] = "unrelated"
        record.payload_json = json.dumps(payload)
    with db.runs.transaction(read_only=True) as session:
        assert (
            dispatch_resource_owner(session, db.runs.get(db.child.run_id)).run_id != db.root.run_id
        )
    assert db.queue.claim("unproven-chain", lease_seconds=30, run_id=db.child.run_id) is None
    assert db.queue.get(db.child.run_id).execution_count == 0
    assert db.queue.get(db.child.run_id).last_error_code == "employee_capacity_busy"


@pytest.mark.parametrize(
    "fault", ["unknown", "cancel", "pause", "unrelated_block", "missing_binding"]
)
def test_waiting_ancestor_exception_never_reopens_unknown_or_unowned_work(
    trusted_actor, monkeypatch, fault
):
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore

    db = _nested_sdk(trusted_actor, monkeypatch)
    store = XiaoxBindingStore(db.runs)
    grant = store.create(db.child.run_id)
    with db.runs.transaction() as session:
        record = session.get(AgentRunRecord, db.parent.run_id)
        payload = json.loads(record.payload_json)
        record.status = payload["status"] = "unknown" if fault == "unknown" else "blocked"
        payload["metadata"]["recovery"] = {
            "state": "waiting_for_input" if fault == "unrelated_block" else "result_pending"
        }
        if fault == "missing_binding":
            payload["metadata"]["child_results"] = {}
        record.payload_json = json.dumps(payload)
    if fault in {"cancel", "pause"}:
        db.runs.request_task_control(db.parent.run_id, fault, requested_by=db.parent.user_id)
    with pytest.raises(XiaoxBindingError) as error:
        store.check_current(db.child.run_id, generation=grant.binding.metadata["generation"])
    assert error.value.code == {"cancel": "cancelled", "pause": "paused"}.get(fault, "run_inactive")
