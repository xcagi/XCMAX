"""SQL plan revision tests."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.plan_revision import (
    PlanRevision,
    PlanRevisionError,
    goal_digest,
)
from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
from app.application.agent_orchestrator.redecomposition import reserve_redecomposition_attempt
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.task_plan import UnifiedTaskPlanMixin
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _failed_run(
    repo,
    *,
    parent=None,
    new_ids=("replacement",),
    no_effect=False,
    user_id="owner",
    tenant_id="tenant",
    downstream_value="{{broken.value}}",
    output_schema=None,
):
    graph = PlanGraph(
        plan_id="original-plan",
        intent="query",
        nodes=[
            WorkflowNode("broken", "customers", "query", idempotent=True),
            WorkflowNode(
                "downstream",
                "customers",
                "query",
                params={"value": downstream_value},
                depends_on=["broken"],
                idempotent=True,
            ),
            WorkflowNode("independent", "customers", "query", idempotent=True),
        ],
    )
    run = AgentRun(user_id, "retrieve the original business facts", status="failed")
    run.plan_id, run.intent = graph.plan_id, graph.intent
    run.metadata["plan"] = UnifiedTaskPlanMixin._plan_snapshot(graph)
    run.metadata["task_context"] = {"task_id": run.run_id}
    run.metadata["runtime_context"] = {"tenant_id": str(tenant_id), "max_cost_units": 100}
    if parent:
        run.metadata["runtime_context"]["parent_run_id"] = parent.run_id
    run.metadata["ai_cost_units_total"] = 7
    run.steps = [
        AgentStep(
            "broken", "customers", "query", idempotent=True, status="failed", error="unavailable"
        ),
        AgentStep(
            "downstream",
            "customers",
            "query",
            idempotent=True,
            params={"value": downstream_value},
            depends_on=["broken"],
        ),
        AgentStep(
            "independent",
            "customers",
            "query",
            idempotent=True,
            status="completed",
            output={"value": "preserved"},
        ),
    ]
    run.tool_calls = [
        ToolCall(
            step_id=run.steps[0].step_id,
            node_id="broken",
            tool_id="customers",
            action="query",
            status="failed",
            output={
                "success": False,
                "error_code": "capability_unavailable",
                **(
                    {"execution": {"outcome": "not_executed", "committed": False}}
                    if no_effect
                    else {}
                ),
            },
        )
    ]
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
    )
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    freeze_verification_contract(
        run,
        run.steps[0],
        run.tool_calls[0],
        get_tool_action_spec("customers", "query"),
        run.metadata["runtime_context"],
    )
    bind_execution_receipt(run.tool_calls[0])
    original = repo.save(run)
    if parent:
        parent.metadata["runtime_type"] = "xiaox"
        parent.metadata["xiaox_runtime"] = {
            "version": 1,
            "calls": {
                "original-call": {
                    "child_run_id": original.run_id,
                    "child_task_id": original.metadata["task_context"]["task_id"],
                    "state": "failed",
                    "reservation_units": 0,
                    "reservation_state": "released",
                }
            },
        }
        repo.save(parent)
    reserved = copy.deepcopy(original)
    for new_id in new_ids:
        reserve_redecomposition_attempt(
            reserved,
            attempt_id=f"attempt-{new_id}",
            expected_version=0,
            proposal=_proposal(original, new_id=new_id, output_schema=output_schema).model_dump(
                mode="json"
            ),
        )
    assert repo.save_if_unchanged(reserved, original)
    return repo.get(original.run_id)


def _proposal(run, *, new_id="replacement", output_schema=None):
    contract = {
        "goal_refs": ["broken"],
        "acceptance": ["independently verify the original facts"],
        "output_schema": output_schema
        if output_schema is not None
        else {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    }
    return PlanRevision.model_validate(
        {
            "base_version": (run.metadata.get("plan_revision") or {}).get("version", 0),
            "goal_digest": goal_digest(run),
            "reason": "original capability is unavailable; use another read",
            "replacements": {"broken": [f"{new_id}_lookup", new_id]},
            "output_sources": {"broken": new_id},
            "nodes": [
                {
                    "node_id": f"{new_id}_lookup",
                    "tool_id": "customers",
                    "action": "query",
                    "params": {"keyword": "alternative"},
                    "idempotent": True,
                    "risk": "low",
                },
                {
                    "node_id": new_id,
                    "tool_id": "customers",
                    "action": "query",
                    "idempotent": True,
                    "risk": "low",
                    "depends_on": [f"{new_id}_lookup"],
                },
            ],
            "contracts": {new_id: contract, f"{new_id}_lookup": contract},
        }
    )


@pytest.fixture
def sql(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'revisions.db'}", connect_args={"timeout": 10})
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    yield repo, queue, factory
    engine.dispose()


@pytest.mark.parametrize("backend", ["sql", "memory"])
def test_revision_keeps_original_identity_receipts_and_frozen_success(sql, backend):
    sql_repo, _queue, factory = sql
    repo = sql_repo if backend == "sql" else InMemoryAgentRunRepository()
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    assert repo.commit_plan_revision(candidate, original)
    stored = (
        SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        if backend == "sql"
        else repo
    ).get(original.run_id)
    assert stored.run_id == original.run_id
    assert stored.status == "queued"
    assert stored.created_at == original.created_at
    assert stored.tool_calls[0].to_dict() == original.tool_calls[0].to_dict()
    assert stored.steps[2].to_dict() == original.steps[2].to_dict()
    assert stored.steps[0].status == "skipped"
    assert stored.steps[1].depends_on == ["replacement"]
    assert stored.steps[1].params == {"value": "{{replacement.value}}"}
    assert stored.metadata["ai_cost_units_total"] == 7
    state = stored.metadata["plan_revision"]
    assert state["version"] == 1
    assert state["history"][0]["plan"] == original.metadata["plan"]
    assert (
        state["business_operation_step_ids"][stored.steps[-1].step_id] == original.steps[0].step_id
    )


def test_two_concurrent_revisions_have_exactly_one_winner(sql):
    repo, _queue, _factory = sql
    original = _failed_run(repo, new_ids=("new_0", "new_1"))
    barrier = threading.Barrier(2)
    candidates = [
        prepare_plan_revision(original, _proposal(original, new_id=f"new_{i}")) for i in range(2)
    ]
    # Provision original queue schema before concurrent transactions begin.
    _queue._ensure_schema()

    def publish(candidate):
        barrier.wait(timeout=10)
        return repo.commit_plan_revision(candidate, original)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, candidates))
    assert sorted(results) == [False, True]
    current = repo.get(original.run_id)
    assert current.metadata["plan_revision"]["version"] == 1
    assert len(current.metadata["plan_revision"]["history"]) == 1
    assert len([step for step in current.steps if step.node_id.startswith("new_")]) == 2


def test_revision_and_queue_rollback_together_on_commit_failure(sql, monkeypatch):
    repo, queue, factory = sql
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    queue.enqueue(original)
    queue.transition(original.run_id, "failed", error_code="permanent_failure")
    queued_before = queue.get(original.run_id).to_dict()

    def fail_commit(session):
        raise RuntimeError("injected process failure before commit")

    monkeypatch.setattr(factory.class_, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="injected process failure"):
        repo.commit_plan_revision(candidate, original)
    monkeypatch.undo()
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    assert reopened.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).to_dict() == queued_before


def test_old_queue_worker_cannot_finish_after_revision(sql):
    repo, queue, _factory = sql
    original = _failed_run(repo)
    queue.enqueue(original)
    old = queue.claim("old-worker", lease_seconds=60, run_id=original.run_id)
    assert old is not None
    queue.finish(
        original.run_id,
        "old-worker",
        "failed",
        execution_count=old.execution_count,
        error_code="permanent_failure",
    )
    assert repo.commit_plan_revision(prepare_plan_revision(original, _proposal(original)), original)
    current = queue.get(original.run_id)
    assert current.state == "queued"
    assert current.execution_count == old.execution_count
    assert not current.lease_owner
    assert (
        queue.finish(
            original.run_id, "old-worker", "completed", execution_count=old.execution_count
        )
        is None
    )
    new = queue.claim("new-worker", lease_seconds=60, run_id=original.run_id)
    assert new.execution_count == old.execution_count + 1


def test_process_exit_after_flush_keeps_original_plan_and_queue(sql):
    repo, queue, factory = sql
    original = _failed_run(repo)
    queue.enqueue(original)
    queue.transition(original.run_id, "failed", error_code="permanent_failure")
    queued_before = queue.get(original.run_id).to_dict()
    code = """
import json, os, sys
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.plan_revision import PlanRevision
from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
engine = create_engine(sys.argv[1])
factory = sessionmaker(bind=engine)
repo = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
original = repo.get(sys.argv[2])
candidate = prepare_plan_revision(original, PlanRevision.model_validate_json(sys.argv[3]))
def die_after_flush(session):
    session.flush()
    os._exit(23)
factory.class_.commit = die_after_flush
repo.commit_plan_revision(candidate, original)
"""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(factory.kw["bind"].url),
            original.run_id,
            json.dumps(_proposal(original).model_dump(mode="json")),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 23, completed.stderr
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    assert reopened.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).to_dict() == queued_before


@pytest.mark.parametrize("mutation", ["goal", "budget", "evidence", "history", "no_cas"])
def test_revision_cannot_change_original_authority_or_bypass_publication(sql, mutation):
    repo, _queue, _factory = sql
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    if mutation == "goal":
        candidate.message = "replace the original goal"
    elif mutation == "budget":
        candidate.metadata["runtime_context"]["max_cost_units"] = 10000
    elif mutation == "evidence":
        candidate.steps[2].output = {"value": "invented"}
    elif mutation == "history":
        candidate.metadata["plan_revision"]["history"][0]["plan"] = {}
    with pytest.raises(ValueError):
        if mutation == "no_cas":
            repo.save(candidate)
        else:
            repo.commit_plan_revision(candidate, original)
    assert repo.get(original.run_id).to_dict() == original.to_dict()


def test_stale_worker_cannot_restore_old_plan_or_drop_attempts(sql):
    repo, _queue, _factory = sql
    original = _failed_run(repo)
    assert repo.commit_plan_revision(prepare_plan_revision(original, _proposal(original)), original)
    stale = copy.deepcopy(original)
    stale.status = "completed"
    stale.steps[0].status = "completed"
    stale.final_output = {"success": True}
    repo.save(stale)
    stored = repo.get(original.run_id)
    assert stored.status == "queued"
    assert stored.steps[0].status == "skipped"
    assert stored.metadata["plan_revision"]["version"] == 1
    assert (
        stored.metadata["plan_revision"]["attempts"]
        == original.metadata["plan_revision"]["attempts"]
    )


def test_conflicting_late_receipt_is_retained_without_activating_old_successors(sql):
    repo, _queue, _factory = sql
    original = _failed_run(repo)
    assert repo.commit_plan_revision(prepare_plan_revision(original, _proposal(original)), original)
    late = copy.deepcopy(original)
    late.tool_calls[0].status = "completed"
    late.tool_calls[0].output = {"success": True, "value": "late business fact"}
    late.steps[0].status = "completed"
    late.status = "completed"
    repo.save(late)
    stored = repo.get(original.run_id)
    assert stored.status == "blocked"
    assert stored.steps[0].status == "skipped"
    assert stored.steps[1].status == "pending"
    assert stored.tool_calls[0].to_dict() == original.tool_calls[0].to_dict()
    observations = [
        event for event in stored.events if event.event_type == "plan.late_receipt_observed"
    ]
    assert observations[-1].data["receipt"]["output"]["value"] == "late business fact"
    assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"


def test_parent_cas_conflict_rolls_back_child_and_queue(sql):
    repo, queue, _factory = sql
    parent = AgentRun(
        "owner",
        "parent goal",
        status="running",
        metadata={"runtime_context": {"tenant_id": "tenant"}},
    )
    parent = repo.save(parent)
    original = _failed_run(repo, parent=parent)
    parent_candidate = copy.deepcopy(parent)
    parent_candidate.metadata["reserved_cost_units"] = 5
    parent_candidate.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    competing = copy.deepcopy(parent)
    competing.status = "cancelled"
    repo.save(competing)
    assert not repo.commit_plan_revision(
        prepare_plan_revision(original, _proposal(original)),
        original,
        parent=parent_candidate,
        parent_previous=parent,
    )
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert repo.get(parent.run_id).status == "cancelled"
    assert queue.get(original.run_id) is None


def test_child_cas_conflict_rolls_back_parent_reservation(sql):
    repo, queue, _factory = sql
    parent = repo.save(
        AgentRun(
            "owner",
            "parent",
            status="running",
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    original = _failed_run(repo, parent=parent)
    parent_candidate = copy.deepcopy(parent)
    parent_candidate.metadata["reserved_cost_units"] = 5
    parent_candidate.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    changed = copy.deepcopy(original)
    changed.add_event("independent.progress", "new authoritative evidence")
    repo.save(changed)
    assert not repo.commit_plan_revision(
        prepare_plan_revision(original, _proposal(original)),
        original,
        parent=parent_candidate,
        parent_previous=parent,
    )
    assert repo.get(parent.run_id).to_dict() == parent.to_dict()
    assert queue.get(original.run_id) is None


@pytest.mark.parametrize("state", ["paused", "unknown", "running", "completed", "cancelled"])
def test_revision_does_not_override_control_or_unknown_outcomes(sql, state):
    repo, _queue, _factory = sql
    original = _failed_run(repo)
    original.status = state
    with pytest.raises(ValueError, match="stopped failed"):
        prepare_plan_revision(original, _proposal(original))


def test_delegated_revision_requires_original_parent_and_narrow_budget_change(sql):
    repo, queue, _factory = sql
    parent = repo.save(
        AgentRun(
            "owner",
            "parent",
            status="running",
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    original = _failed_run(repo, parent=parent)
    candidate = prepare_plan_revision(original, _proposal(original))
    with pytest.raises(ValueError, match="parent budget CAS"):
        repo.commit_plan_revision(candidate, original)
    changed = copy.deepcopy(parent)
    changed.metadata["reserved_cost_units"] = 5
    changed.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    broadened = copy.deepcopy(changed)
    broadened.metadata["runtime_context"]["allowed_tools"] = ["payments"]
    with pytest.raises(ValueError, match="only reserve"):
        repo.commit_plan_revision(candidate, original, parent=broadened, parent_previous=parent)
    assert repo.commit_plan_revision(candidate, original, parent=changed, parent_previous=parent)
    assert repo.get(parent.run_id).metadata["reserved_cost_units"] == 5
    assert repo.get(original.run_id).status == "queued"
    assert queue.get(original.run_id).state == "queued"


def test_reservation_is_required_and_immutable_even_before_first_revision(sql):
    repo, _queue, _factory = sql
    original = _failed_run(repo)
    changed = copy.deepcopy(original)
    changed.metadata["plan_revision"]["attempts"] = []
    with pytest.raises(ValueError, match="attempts cannot"):
        repo.save_if_unchanged(changed, original)
    changed = copy.deepcopy(original)
    changed.metadata["plan_revision"]["limits"]["max_attempts"] = 1000
    with pytest.raises(ValueError, match="limits cannot"):
        repo.save_if_unchanged(changed, original)
    snapshot = copy.deepcopy(original)
    snapshot.metadata["plan_revision"]["attempts"] = []
    with pytest.raises(ValueError, match="durable attempt reservation"):
        repo.commit_plan_revision(prepare_plan_revision(snapshot, _proposal(snapshot)), snapshot)


def test_unexecuted_dependency_block_is_reset_but_old_approval_is_not_inherited(sql):
    repo, _queue, _factory = sql
    original = _failed_run(repo)
    original.steps[1].status = "skipped"
    original.steps[1].error = "dependency failed"
    original.metadata["approval_receipt"] = {"step_id": original.steps[0].step_id}
    original.metadata["dispatch"] = {
        "approved_step_id": original.steps[0].step_id,
        "state": "failed",
    }
    original.add_event("step.dependency_blocked", "dependency failed", {"node_id": "downstream"})
    original = repo.save(original)
    candidate = prepare_plan_revision(original, _proposal(original))
    assert candidate.steps[1].status == "pending"
    assert candidate.steps[1].error == ""
    assert "approval_receipt" not in candidate.metadata
    assert "approved_step_id" not in candidate.metadata["dispatch"]
    assert (
        candidate.metadata["plan_revision"]["history"][-1]["approval_receipt"]
        == original.metadata["approval_receipt"]
    )
    assert repo.commit_plan_revision(candidate, original)


@pytest.mark.parametrize("backend", ["sql", "memory"])
@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_pending_human_stop_wins_even_when_run_snapshot_is_unchanged(sql, backend, action):
    sql_repo, queue, _factory = sql
    repo = sql_repo if backend == "sql" else InMemoryAgentRunRepository()
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    command = repo.request_task_control(original.run_id, action, requested_by="owner")
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert not repo.commit_plan_revision(candidate, original)
    assert repo.latest_task_control(original.run_id).command_id == command.command_id
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    if backend == "sql":
        assert queue.get(original.run_id) is None


@pytest.mark.parametrize("lease", ["lease_owner", "lease_expires_at"])
def test_stopped_queue_with_retained_lease_cannot_publish_revision(sql, lease):
    from app.db.models.agent import AgentTaskExecutionRecord

    repo, queue, factory = sql
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    queue.enqueue(original)
    queue.transition(original.run_id, "failed", error_code="permanent_failure")
    with factory.begin() as db:
        record = db.get(AgentTaskExecutionRecord, original.run_id)
        setattr(record, lease, "stale-worker" if lease == "lease_owner" else "2999-01-01T00:00:00Z")
    queue_before = queue.get(original.run_id).to_dict()
    assert not repo.commit_plan_revision(candidate, original)
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).to_dict() == queue_before


def test_revision_first_enqueue_loses_to_concurrent_original_enqueue(sql, monkeypatch):
    repo, queue, _factory = sql
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    enqueue = SQLAlchemyTaskExecutionRepository.enqueue_in_session
    competing = []

    def race(self, db, run, **kwargs):
        if kwargs.get("require_new") and not competing:
            # The rival commits after publication observed an absent queue,
            # before publication can acquire its first durable write lock.
            competing.append(queue.enqueue(original).to_dict())
        return enqueue(self, db, run, **kwargs)

    monkeypatch.setattr(SQLAlchemyTaskExecutionRepository, "enqueue_in_session", race)
    assert not repo.commit_plan_revision(candidate, original)
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).to_dict() == competing[0]


@pytest.mark.parametrize("queued", [False, True])
def test_revision_acquires_child_queue_then_child_then_parent_locks(sql, queued):
    from sqlalchemy import event

    repo, queue, factory = sql
    parent = repo.save(
        AgentRun(
            "owner",
            "parent",
            status="running",
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    original = _failed_run(repo, parent=parent)
    candidate = prepare_plan_revision(original, _proposal(original))
    changed = copy.deepcopy(parent)
    changed.metadata["reserved_cost_units"] = 5
    changed.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    if queued:
        queue.enqueue(original)
        queue.transition(original.run_id, "failed", error_code="permanent_failure")
    acquired = []

    def observe(_connection, _cursor, statement, parameters, _context, _executemany):
        query = statement.lower()
        if query.startswith(("insert into agent_task_executions", "update agent_task_executions")):
            acquired.append("queue")
        elif query.startswith("update agent_runs"):
            for identity in (original.run_id, parent.run_id):
                if identity in parameters:
                    acquired.append(identity)

    event.listen(factory.kw["bind"], "before_cursor_execute", observe)
    try:
        assert repo.commit_plan_revision(
            candidate, original, parent=changed, parent_previous=parent
        )
    finally:
        event.remove(factory.kw["bind"], "before_cursor_execute", observe)
    # A reversed child/parent or run/queue order deadlocks against the existing
    # worker save and receipt-reconciliation transactions on row-locking SQL.
    assert acquired.index("queue") < acquired.index(original.run_id) < acquired.index(parent.run_id)


@pytest.mark.parametrize("original_read_only,replacement_has_write", [(True, True), (False, False)])
def test_revision_cannot_change_original_frozen_effect_class(
    sql, monkeypatch, original_read_only, replacement_has_write
):
    from dataclasses import replace

    from app.application.agent_orchestrator import tool_spec
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
    )

    repo, queue, _factory = sql
    original = _failed_run(repo)
    spec = tool_spec.get_tool_action_spec("customers", "query")
    old_call, old_step = original.tool_calls[0], original.steps[0]
    old_call.output["execution"] = {"outcome": "not_executed", "committed": False, "effect": "none"}
    freeze_verification_contract(
        original,
        old_step,
        old_call,
        replace(spec, read_only=original_read_only),
        original.metadata["runtime_context"],
    )
    bind_execution_receipt(old_call)
    revision = _proposal(original)
    resolve_spec = tool_spec.get_tool_action_spec
    if replacement_has_write:
        revision.nodes[0].action = "write"
        monkeypatch.setattr(
            tool_spec,
            "get_tool_action_spec",
            lambda tool_id, action: (
                replace(spec, action="write", read_only=False)
                if action == "write"
                else resolve_spec(tool_id, action)
            ),
        )
    with pytest.raises(PlanRevisionError) as raised:
        prepare_plan_revision(original, revision)
    assert raised.value.code == "revision_effect_contract_changed"
    assert queue.get(original.run_id) is None


def test_original_write_may_be_split_into_read_write_and_read(sql, monkeypatch):
    from dataclasses import replace

    from app.application.agent_orchestrator import tool_spec
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
    )

    repo, _queue, _factory = sql
    original = _failed_run(repo)
    spec = tool_spec.get_tool_action_spec("customers", "query")
    old_call, old_step = original.tool_calls[0], original.steps[0]
    old_call.output["execution"] = {"outcome": "not_executed", "committed": False, "effect": "none"}
    freeze_verification_contract(
        original,
        old_step,
        old_call,
        replace(spec, read_only=False),
        original.metadata["runtime_context"],
    )
    bind_execution_receipt(old_call)
    revision = _proposal(original)
    write = copy.deepcopy(revision.nodes[0])
    write.node_id, write.action, write.depends_on = "write", "write", [revision.nodes[0].node_id]
    revision.nodes[-1].depends_on = ["write"]
    revision.nodes.insert(1, write)
    revision.replacements["broken"].insert(1, "write")
    revision.contracts["write"] = copy.deepcopy(revision.contracts["replacement"])
    resolve_spec = tool_spec.get_tool_action_spec
    monkeypatch.setattr(
        tool_spec,
        "get_tool_action_spec",
        lambda tool_id, action: (
            replace(spec, action="write", read_only=False)
            if action == "write"
            else resolve_spec(tool_id, action)
        ),
    )
    candidate = prepare_plan_revision(original, revision)
    assert candidate.run_id == original.run_id
    assert candidate.metadata["plan_revision"]["version"] == 1
    assert [node["action"] for node in candidate.metadata["plan"]["nodes"][-3:]] == [
        "query",
        "write",
        "query",
    ]


def test_revision_committed_after_initial_fence_cannot_reach_old_executor(sql, monkeypatch):
    from types import SimpleNamespace

    from app.application.agent_orchestrator import plan_revision_execution
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    repo, _queue, _factory = sql
    original = _failed_run(repo)
    candidate = prepare_plan_revision(original, _proposal(original))
    dispatched = []
    orchestrator = AgentOrchestrator(
        repository=repo,
        tool_executor=SimpleNamespace(
            execute_with_deadline=lambda *a, **k: dispatched.append(True)
        ),
    )
    checked = plan_revision_execution.check_step_revision

    def publish_after_read(repository, run, step):
        checked(repository, run, step)
        assert repo.commit_plan_revision(candidate, original)

    monkeypatch.setattr(plan_revision_execution, "check_step_revision", publish_after_read)
    with pytest.raises(WorkerLeaseLost, match="superseded"):
        orchestrator._execute_step(
            copy.deepcopy(original),
            copy.deepcopy(original.steps[0]),
            runtime_context=original.metadata["runtime_context"],
            node_outputs={},
        )
    stored = repo.get(original.run_id)
    assert stored.metadata["plan_revision"]["version"] == 1
    assert stored.tool_calls[0].to_dict() == original.tool_calls[0].to_dict()
    assert len(stored.tool_calls) == 1
    assert dispatched == []


def test_late_conflict_returns_unknown_and_fences_current_version_admission(sql):
    from app.application.agent_orchestrator.plan_revision_execution import check_step_revision
    from app.application.agent_orchestrator.run_models import active_plan_steps
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    repo, _queue, _factory = sql
    parent = repo.save(
        AgentRun(
            "owner",
            "original parent",
            status="running",
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    original = _failed_run(repo, parent=parent)
    parent.metadata["xiaox_runtime"]["version"] = 1
    contract = build_goal_contract(parent)
    parent.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    parent = repo.save(parent)
    changed = copy.deepcopy(parent)
    changed.metadata["reserved_cost_units"] = 5
    changed.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    assert repo.commit_plan_revision(
        prepare_plan_revision(original, _proposal(original)),
        original,
        parent=changed,
        parent_previous=parent,
    )
    before_late = repo.get(original.run_id)
    late = copy.deepcopy(original)
    late.tool_calls[0].status = "completed"
    late.tool_calls[0].output = {"success": True, "value": "late business fact"}
    repo.save(late)
    current = repo.get(original.run_id)
    binding = XiaoxBinding(repo.get(parent.run_id))
    receipt = read_call_receipt(
        XiaoxBindingStore(repo), binding, binding.metadata["calls"]["original-call"]
    )
    assert receipt["status"] == "unknown"
    assert receipt["success"] is receipt["verified"] is False
    assert receipt["reconciliation_required"] is True
    next_step = next(step for step in active_plan_steps(current) if step.status == "pending")
    with pytest.raises(WorkerLeaseLost, match="reconciliation"):
        check_step_revision(repo, current, next_step)
    # A stale same-version caller may have passed the read fence immediately
    # before the late fact arrived. The original SQL save still denies admission.
    before_late.tool_calls.append(
        ToolCall(
            next_step.step_id,
            next_step.node_id,
            next_step.tool_id,
            next_step.action,
            status="running",
            params=copy.deepcopy(next_step.params),
        )
    )
    with pytest.raises(WorkerLeaseLost, match="reconciliation"):
        repo.save(before_late)
    assert repo.get(original.run_id).to_dict() == current.to_dict()


def _finish_with_open_effect(queue, original):
    queue.enqueue(original)
    execution = queue.claim("worker", run_id=original.run_id, lease_seconds=60)
    assert queue.mark_open_effect(
        original.run_id,
        original.steps[0].step_id,
        owner_id="worker",
        execution_count=execution.execution_count,
    )
    queue.finish(original.run_id, "worker", "failed", execution_count=execution.execution_count)
    assert queue.get(original.run_id).state == "unknown"


@pytest.mark.parametrize("no_effect", [False, True])
def test_only_original_bound_no_effect_receipt_settles_dispatcher_marker(sql, no_effect):
    repo, queue, _factory = sql
    original = _failed_run(repo, no_effect=no_effect)
    _finish_with_open_effect(queue, original)
    before = queue.lifecycle(original.run_id)
    assert (
        repo.commit_plan_revision(prepare_plan_revision(original, _proposal(original)), original)
        is no_effect
    )
    if no_effect:
        assert queue.get(original.run_id).state == "queued"
        assert queue.lifecycle(original.run_id)["effects"] == []
        current = repo.get(original.run_id)
        event = next(
            event
            for event in current.events
            if event.event_type == "plan.original_no_effects_verified"
        )
        assert event.data["call_ids"] == [original.tool_calls[0].call_id]
        assert current.tool_calls[0].to_dict() == original.tool_calls[0].to_dict()
    else:
        assert queue.get(original.run_id).state == "unknown"
        assert queue.lifecycle(original.run_id) == before
        assert repo.get(original.run_id).to_dict() == original.to_dict()


def test_no_effect_marker_settlement_rolls_back_with_conflicting_progress(sql):
    repo, queue, _factory = sql
    original = _failed_run(repo, no_effect=True)
    _finish_with_open_effect(queue, original)
    before = queue.lifecycle(original.run_id)
    changed = copy.deepcopy(original)
    changed.add_event("business.receipt_updated", "concurrent evidence")
    repo.save(changed)
    assert not repo.commit_plan_revision(
        prepare_plan_revision(original, _proposal(original)), original
    )
    assert queue.lifecycle(original.run_id) == before
    assert queue.get(original.run_id).state == "unknown"
    assert repo.get(original.run_id).to_dict() == changed.to_dict()


def test_revision_freezes_distinct_host_schemas_and_preserves_completed_schema(sql):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    repo, _queue, _factory = sql
    original = _failed_run(repo)
    original.metadata["plan"].setdefault("metadata", {})["tool_schema_digests"] = {
        "independent": "a" * 64,
    }
    revision = _proposal(original)
    revision.nodes[0].tool_id = "products"
    candidate = prepare_plan_revision(original, revision)
    digests = candidate.metadata["plan"]["metadata"]["tool_schema_digests"]
    assert digests["replacement_lookup"] == get_tool_action_spec("products", "query").schema_digest
    assert digests["replacement"] == get_tool_action_spec("customers", "query").schema_digest
    assert digests["independent"] == "a" * 64
    assert digests["replacement_lookup"] != digests["replacement"]


def test_initial_schema_freeze_overrides_untrusted_planner_metadata():
    from app.application.agent_orchestrator.plan_revision_execution import freeze_plan_contracts
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    plan = PlanGraph(
        "p",
        "g",
        nodes=[WorkflowNode("read", "customers", "query")],
        metadata={"tool_schema_digests": {"read": "forged"}},
    )
    freeze_plan_contracts(plan)
    assert plan.metadata["tool_schema_digests"] == {
        "read": get_tool_action_spec("customers", "query").schema_digest
    }


@pytest.mark.parametrize(
    "verified,requested", [(True, "resolved"), (False, "resolved"), (True, "forged")]
)
def test_revised_graph_inputs_only_resolve_from_original_verified_predecessors(
    sql, verified, requested, trusted_actor, monkeypatch
):
    from app.application import get_customer_app_service
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.db.models.purchase_unit import PurchaseUnit
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.json_safe import json_safe

    actor = trusted_actor(role="admin", permissions=["customer.view"])
    monkeypatch.setattr("app.application.customer_app_service.get_customers_session", actor.factory)
    PurchaseUnit.__table__.create(actor.factory.kw["bind"], checkfirst=True)
    with actor.factory.begin() as db:
        db.add(PurchaseUnit(unit_name="resolved", tenant_id=actor.tenant_id, is_active=True))

    repo, _queue, _factory = sql
    official_schema = {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "data": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {"customer_name": {"type": "string"}},
                    "required": ["customer_name"],
                },
            },
            "total": {"type": "integer"},
            "raw": {"type": "object"},
        },
        "required": ["success", "data"],
    }
    original = _failed_run(
        repo,
        user_id=str(actor.user_id),
        tenant_id=str(actor.tenant_id),
        downstream_value="{{broken.data[0].customer_name}}",
        output_schema=official_schema,
    )
    assert repo.commit_plan_revision(
        prepare_plan_revision(original, _proposal(original, output_schema=official_schema)),
        original,
    )
    current = repo.get(original.run_id)
    source = next(step for step in current.steps if step.node_id == "replacement")
    source.params = {"keyword": "resolved"}
    with tenant_scope(actor.tenant_id):
        raw = get_customer_app_service().get_all(keyword="resolved", page=1, per_page=20)
    official = json_safe(
        {
            "success": bool(raw.get("success")),
            "data": raw.get("data", []),
            "total": raw.get("total"),
            "raw": raw,
        }
    )
    assert official["success"] is True
    assert official["data"][0]["customer_name"] == "resolved"
    source.status, source.output = "completed", official
    call = ToolCall(
        source.step_id,
        source.node_id,
        source.tool_id,
        source.action,
        params=copy.deepcopy(source.params),
        output=copy.deepcopy(source.output),
        status="completed",
    )
    context = {
        **actor.context,
        **current.metadata["runtime_context"],
        **task_execution_context(current, source),
        "user_id": current.user_id,
        "tenant_id": str(actor.tenant_id),
        "run_id": current.run_id,
        "step_id": source.step_id,
        "node_id": source.node_id,
    }
    freeze_verification_contract(
        current, source, call, get_tool_action_spec(source.tool_id, source.action), context
    )
    bind_execution_receipt(call)
    if verified:
        assert verify_step_result(run=current, step=source, call=call, context=context)["accepted"]
    current.tool_calls.append(call)
    current = repo.save(current)
    updated = copy.deepcopy(current)
    target = next(step for step in updated.steps if step.node_id == "downstream")
    target.params = {"value": requested}
    for node in updated.metadata["plan"]["nodes"]:
        if node["node_id"] == target.node_id:
            node["params"] = copy.deepcopy(target.params)
    if verified and requested == "resolved":
        saved = repo.save(updated)
        assert saved.metadata["plan_revision"]["version"] == 1
        assert next(step for step in saved.steps if step.node_id == "downstream").params == {
            "value": "resolved"
        }
        assert saved.tool_calls[-1].to_dict() == current.tool_calls[-1].to_dict()
    else:
        with pytest.raises(ValueError, match="active plan"):
            repo.save(updated)
        assert repo.get(current.run_id).to_dict() == current.to_dict()
