"""Atomic revisions exercise the real SQL snapshot, queue and lease boundaries."""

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

from app.application.agent_orchestrator.plan_revision import PlanRevision, goal_digest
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


def _failed_run(repo, *, parent=None, new_ids=("replacement",), approval=False):
    graph = PlanGraph(
        plan_id="original-plan",
        intent="query",
        nodes=[
            WorkflowNode("broken", "customers", "query", idempotent=True),
            WorkflowNode(
                "downstream",
                "customers",
                "query",
                params={"value": "{{broken.value}}"},
                depends_on=["broken"],
                idempotent=True,
            ),
            WorkflowNode("independent", "customers", "query", idempotent=True),
        ],
    )
    if approval:
        graph.metadata["approval_required_node_ids"] = ["broken"]
        graph.nodes[0].risk = "high"
    run = AgentRun("owner", "retrieve the original business facts", status="failed")
    run.plan_id, run.intent = graph.plan_id, graph.intent
    run.metadata["plan"] = UnifiedTaskPlanMixin._plan_snapshot(graph)
    run.metadata["task_context"] = {"task_id": run.run_id}
    run.metadata["runtime_context"] = {"tenant_id": "tenant", "max_cost_units": 100}
    if parent:
        run.metadata["runtime_context"]["parent_run_id"] = parent.run_id
    run.metadata["ai_cost_units_total"] = 7
    run.metadata["ai_cost_budget_units"] = 100
    run.metadata["ai_cost_budget_remaining_units"] = 93
    run.metadata["ai_cost_budget_exceeded"] = False
    run.steps = [
        AgentStep(
            "broken", "customers", "query", idempotent=True, status="failed", error="unavailable"
        ),
        AgentStep(
            "downstream",
            "customers",
            "query",
            idempotent=True,
            params={"value": "{{broken.value}}"},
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
    if approval:
        run.steps[0].risk = "high"
    run.tool_calls = [
        ToolCall(
            step_id=run.steps[0].step_id,
            node_id="broken",
            tool_id="customers",
            action="query",
            status="failed",
            output={"success": False, "error_code": "capability_unavailable"},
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
            "calls": {
                "original-call": {
                    "child_run_id": original.run_id,
                    "child_task_id": original.metadata["task_context"]["task_id"],
                    "state": "failed",
                    "reservation_units": 0,
                    "reservation_state": "released",
                }
            }
        }
        repo.save(parent)
    reserved = copy.deepcopy(original)
    for new_id in new_ids:
        reserve_redecomposition_attempt(
            reserved,
            attempt_id=f"attempt-{new_id}",
            expected_version=0,
            proposal=_proposal(original, new_id=new_id).model_dump(mode="json"),
        )
    assert repo.save_if_unchanged(reserved, original)
    return repo.get(original.run_id)


def _proposal(run, *, new_id="replacement"):
    contract = {
        "goal_refs": ["broken"],
        "acceptance": ["independently verify the original facts"],
        "output_schema": {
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


def _candidate(original):
    from app.application.agent_orchestrator.budget import apply_ai_budget_metadata

    candidate = prepare_plan_revision(original, _proposal(original))
    if (original.metadata.get("runtime_context") or {}).get("parent_run_id"):
        apply_ai_budget_metadata(candidate, {"ai_cost_budget_units": 12})
    return candidate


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
    candidate = _candidate(original)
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
    candidate = _candidate(original)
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
    assert repo.commit_plan_revision(_candidate(original), original)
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
    candidate = _candidate(original)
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
    assert repo.commit_plan_revision(_candidate(original), original)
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
    assert repo.commit_plan_revision(_candidate(original), original)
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
        _candidate(original),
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
        _candidate(original),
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
        _candidate(original)


@pytest.mark.parametrize("backend", ["sql", "memory"])
def test_pending_compensation_blocks_revision_until_independent_verification(sql, backend):
    sql_repo, queue, _factory = sql
    repo = sql_repo if backend == "sql" else InMemoryAgentRunRepository()
    original = _failed_run(repo)
    candidate = _candidate(original)
    original.metadata["compensation_pending_node_ids"] = ["independent"]
    original = repo.save(original)
    # A completed outcome may already have been undone even while the normal
    # active-step projection still marks that original outcome as completed.
    assert original.steps[2].status == "completed"
    with pytest.raises(ValueError, match="compensation requires independent verification"):
        _candidate(original)
    with pytest.raises(ValueError, match="compensation requires independent verification"):
        repo.commit_plan_revision(candidate, original)
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    if backend == "sql":
        assert queue.get(original.run_id) is None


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
    candidate = _candidate(original)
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


def test_parent_reservation_uses_original_cap_and_spend_not_stale_remaining_projection(sql):
    repo, _queue, _factory = sql
    parent = repo.save(
        AgentRun(
            "owner",
            "parent",
            status="running",
            metadata={"runtime_context": {"tenant_id": "tenant"}},
        )
    )
    original = _failed_run(repo, parent=parent)
    original.metadata["ai_cost_budget_remaining_units"] = 0
    original = repo.save(original)
    changed = copy.deepcopy(parent)
    changed.metadata["reserved_cost_units"] = 5
    changed.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    assert repo.commit_plan_revision(
        _candidate(original), original, parent=changed, parent_previous=parent
    )
    stored = repo.get(original.run_id)
    assert stored.metadata["ai_cost_units_total"] == 7
    assert stored.metadata["ai_cost_budget_units"] == 12
    assert stored.metadata["ai_cost_budget_remaining_units"] == 5


def test_parent_authorization_expiring_during_publication_rolls_back_all_rows(sql, monkeypatch):
    import time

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
    parent.metadata["xiaox_runtime"]["expires_at"] = 101
    parent = repo.save(parent)
    changed = copy.deepcopy(parent)
    changed.metadata["reserved_cost_units"] = 5
    changed.metadata["xiaox_runtime"]["calls"]["original-call"].update(
        state="queued", reservation_units=5, reservation_state="held"
    )
    now = 100
    save = repo.save_if_unchanged_in_session

    def advance_after_parent_save(db, run, previous, **kwargs):
        nonlocal now
        result = save(db, run, previous, **kwargs)
        if run.run_id == parent.run_id:
            now = 102
        return result

    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(repo, "save_if_unchanged_in_session", advance_after_parent_save)
    with pytest.raises(ValueError, match="authorization has expired"):
        repo.commit_plan_revision(
            _candidate(original), original, parent=changed, parent_previous=parent
        )
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert repo.get(parent.run_id).to_dict() == parent.to_dict()
    assert queue.get(original.run_id) is None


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
    candidate = _candidate(original)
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
    candidate = _candidate(original)
    command = repo.request_task_control(original.run_id, action, requested_by="owner")
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert not repo.commit_plan_revision(candidate, original)
    assert repo.latest_task_control(original.run_id).command_id == command.command_id
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    if backend == "sql":
        assert queue.get(original.run_id) is None


def test_replacement_keeps_original_explicit_approval_obligations(sql):
    repo, _queue, _factory = sql
    original = _failed_run(repo, approval=True)
    candidate = _candidate(original)
    required = set(candidate.metadata["plan"]["metadata"]["approval_required_node_ids"])
    assert required == {"replacement_lookup", "replacement"}
    assert all(step.risk == "high" for step in candidate.steps if step.node_id in required)
    assert candidate.steps[2].risk == "low"
    assert repo.commit_plan_revision(candidate, original)


@pytest.mark.parametrize("forged", [False, True])
def test_same_version_only_materializes_references_from_persisted_accepted_receipts(sql, forged):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    repo, _queue, _factory = sql
    original = _failed_run(repo)
    assert repo.commit_plan_revision(_candidate(original), original)
    current = repo.get(original.run_id)
    current.status = "running"
    source = next(step for step in current.steps if step.node_id == "replacement")
    source.status = "completed"
    source.output = {"success": True, "value": "original persisted business fact", "data": []}
    call = ToolCall(
        source.step_id,
        source.node_id,
        source.tool_id,
        source.action,
        status="completed",
        params=copy.deepcopy(source.params),
        output=copy.deepcopy(source.output),
    )
    current.tool_calls.append(call)
    freeze_verification_contract(
        current,
        source,
        call,
        get_tool_action_spec(source.tool_id, source.action),
        current.metadata["runtime_context"],
    )
    bind_execution_receipt(call)
    assert verify_step_result(
        run=current, step=source, call=call, context=current.metadata["runtime_context"]
    )["accepted"]
    current = repo.save(current)
    resolved = copy.deepcopy(current)
    concrete = {"value": "forged business object" if forged else "original persisted business fact"}
    resolved.steps[1].params = concrete
    next(node for node in resolved.metadata["plan"]["nodes"] if node["node_id"] == "downstream")[
        "params"
    ] = concrete
    if forged:
        with pytest.raises(ValueError, match="verified reference binding"):
            repo.save(resolved)
        assert repo.get(original.run_id).steps[1].params == {"value": "{{replacement.value}}"}
    else:
        stored = repo.save(resolved)
        assert stored.steps[1].params == concrete
        assert stored.metadata["plan_revision"]["version"] == 1
        assert stored.tool_calls[-1].to_dict() == current.tool_calls[-1].to_dict()


def test_revision_budget_can_tighten_but_spend_and_parent_envelope_cannot_reset(sql):
    from app.application.agent_orchestrator.budget import apply_ai_budget_metadata

    repo, _queue, _factory = sql
    original = _failed_run(repo)
    candidate = _candidate(original)
    apply_ai_budget_metadata(candidate, {"ai_cost_budget_units": 50})
    forged = copy.deepcopy(candidate)
    forged.metadata["ai_cost_units_total"] = 0
    forged.metadata["ai_cost_budget_remaining_units"] = 50
    with pytest.raises(ValueError, match="original authority, budget, evidence"):
        repo.commit_plan_revision(forged, original)
    assert repo.commit_plan_revision(candidate, original)
    stored = repo.get(original.run_id)
    assert stored.metadata["ai_cost_budget_units"] == 50
    assert stored.metadata["ai_cost_units_total"] == 7
    assert stored.metadata["ai_cost_budget_remaining_units"] == 43


def test_concurrent_first_enqueue_cannot_keep_an_old_lease_under_new_plan(sql, monkeypatch):
    repo, queue, _factory = sql
    original = _failed_run(repo)
    queue._ensure_schema()
    enqueue = SQLAlchemyTaskExecutionRepository.enqueue_in_session
    inserted = False

    def competing_insert(self, db, run, **kwargs):
        nonlocal inserted
        if kwargs.get("require_new") and not inserted:
            inserted = True
            queue.enqueue(original)
            assert queue.claim("original-worker", lease_seconds=60, run_id=original.run_id)
        return enqueue(self, db, run, **kwargs)

    monkeypatch.setattr(SQLAlchemyTaskExecutionRepository, "enqueue_in_session", competing_insert)
    assert not repo.commit_plan_revision(_candidate(original), original)
    assert repo.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).lease_owner == "original-worker"


def test_revision_lock_compiles_to_postgres_skip_locked_and_keeps_sqlite_compatible():
    from sqlalchemy.dialects import postgresql, sqlite

    from app.application.agent_orchestrator.run_sql_repository import _revision_lock_statement
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord

    for record, condition in (
        (AgentRunRecord, AgentRunRecord.run_id == "original"),
        (AgentTaskExecutionRecord, AgentTaskExecutionRecord.run_id == "original"),
        (AgentTaskRecord, AgentTaskRecord.task_id == "original"),
    ):
        statement = _revision_lock_statement(record, condition)
        pg = str(statement.compile(dialect=postgresql.dialect()))
        assert pg.endswith("FOR UPDATE SKIP LOCKED")
        assert "WHERE" in pg
        assert "FOR UPDATE" not in str(statement.compile(dialect=sqlite.dialect()))
        assert statement.get_execution_options()["populate_existing"] is True


@pytest.mark.parametrize(
    "exists,missing_ok,conflict", [(True, True, True), (False, False, True), (False, True, False)]
)
def test_postgres_skipped_busy_row_is_not_mistaken_for_missing(exists, missing_ok, conflict):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.plan_revision_storage import RevisionConflict
    from app.application.agent_orchestrator.run_sql_repository import _revision_locked_record
    from app.db.models.agent import AgentTaskExecutionRecord

    statements = []

    def execute(statement):
        statements.append(statement)
        if len(statements) == 1:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        return SimpleNamespace(first=lambda: ("original",) if exists else None)

    db = SimpleNamespace(execute=execute)
    if conflict:
        with pytest.raises(RevisionConflict):
            _revision_locked_record(
                db,
                AgentTaskExecutionRecord,
                AgentTaskExecutionRecord.run_id == "original",
                missing_ok=missing_ok,
            )
    else:
        assert (
            _revision_locked_record(
                db,
                AgentTaskExecutionRecord,
                AgentTaskExecutionRecord.run_id == "original",
                missing_ok=missing_ok,
            )
            is None
        )
    assert len(statements) == 2
    assert statements[0]._for_update_arg.skip_locked is True
    assert statements[1]._for_update_arg is None
