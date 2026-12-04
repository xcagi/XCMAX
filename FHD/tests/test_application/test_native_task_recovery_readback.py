"""Original native checkpoint readback preserves authority and retry eligibility."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest

from app.application.agent_orchestrator.stale_run_reconciler import reconcile_stale_running_runs
from app.application.agent_orchestrator.task_background import task_execution_context
from app.application.agent_orchestrator.verification_recovery import (
    recover_stopped_verification,
    verification_can_resume_checkpoint,
)
from app.application.workflow.workflow_types import plan_from_dict
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_native_task_recovery import _repositories, _run


@pytest.fixture
def pending_read_checkpoint(trusted_actor, monkeypatch):
    """Retain the same pre-readback SQL window as the process-death regression."""
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        project_verification,
    )
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.infrastructure.workflow.checkpoint_bridge import run_checkpoint_thread

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(role="admin", permissions=["customer.view", "business_db.read"])
    repository, queue = _repositories(actor)
    run = _run(actor, status="running")
    run.metadata.update(
        execution={"state": "active"}, ai_cost_budget_units=10, ai_cost_units_total=1
    )
    run.metadata["checkpoint"] = {
        "backend": "langgraph",
        "schema_version": 1,
        "thread_id": run_checkpoint_thread(
            run, plan_from_dict(run.metadata["plan"]), parallel=False
        ),
    }
    step = run.steps[0]
    step.status, step.attempt_count = "completed", 1
    step.output = {"success": True, "data": []}
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id=step.tool_id,
        action=step.action,
        params=copy.deepcopy(step.params),
        status="completed",
        output=copy.deepcopy(step.output),
        metadata={
            "attempt_count": 1,
            "idempotency_key": task_execution_context(run, step)["idempotency_key"],
        },
    )
    run.tool_calls.append(call)
    freeze_verification_contract(
        run,
        step,
        call,
        get_tool_action_spec(step.tool_id, step.action),
        run.metadata["runtime_context"],
    )
    bind_execution_receipt(call)
    project_verification(run)
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("interrupted-reader", lease_seconds=60)
    assert claim is not None
    expired = (datetime.now(UTC) - timedelta(seconds=300)).isoformat()
    with actor.factory.begin() as db:
        db.get(AgentRunRecord, run.run_id).updated_at = expired
        db.get(AgentTaskExecutionRecord, run.run_id).lease_expires_at = expired
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    return actor, run, repository, queue


def test_checkpoint_readback_keeps_original_identity_when_observation_is_repaired(
    pending_read_checkpoint,
):
    _, run, repository, queue = pending_read_checkpoint
    assert reconcile_stale_running_runs() == 1
    repaired = repository.get(run.run_id)
    from app.application.agent_orchestrator.observation_contract import recover_tool_observations

    assert recover_tool_observations(repaired) == 1
    repository.save(repaired)
    result = recover_stopped_verification(run.run_id, repository=repository)
    after = repository.get(run.run_id)
    assert result == {"status": "queued", "reason_code": "verified_checkpoint_receipts"}
    assert after.status == queue.get(run.run_id).state == "queued"
    assert [step.to_dict() for step in after.steps] == [step.to_dict() for step in repaired.steps]
    assert after.tool_calls[0].call_id == run.tool_calls[0].call_id
    assert after.metadata["checkpoint"] == run.metadata["checkpoint"]
    assert after.metadata["runtime_context"] == run.metadata["runtime_context"]
    assert after.metadata["ai_cost_budget_units"] == 10
    assert after.metadata["ai_cost_units_total"] == 1
    assert queue.get(run.run_id).execution_count == 1
    assert queue.get(run.run_id).recovery_count == 1


@pytest.mark.parametrize(
    "change",
    [
        "failed",
        "inconclusive",
        "source",
        "lease",
        "generation",
        "authorization",
        "budget",
        "task_owner",
    ],
)
def test_checkpoint_readback_fences_verdict_source_authority_and_original_worker(
    pending_read_checkpoint,
    monkeypatch,
    change,
):
    from app.db.models.user import Session as UserSession

    actor, run, repository, queue = pending_read_checkpoint
    observed = []

    def readback(**kwargs):
        observed.append(kwargs["call"].call_id)
        if change in {"failed", "inconclusive"}:
            return {"status": change, "code": "source_mismatch_or_unavailable", "checks": []}
        if change == "lease":
            with actor.factory.begin() as db:
                execution = db.get(AgentTaskExecutionRecord, run.run_id)
                execution.lease_owner = "replacement-owner"
                execution.lease_expires_at = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
        return {
            "status": "verified",
            "code": "independent_source_matched",
            "checks": [
                {
                    "check_id": "readback",
                    "status": "passed",
                    "source": "test_source",
                    "evidence": {"id": 1},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )
    assert reconcile_stale_running_runs() == 1
    before = repository.get(run.run_id)
    assert before.status == queue.get(run.run_id).state == "blocked"
    if change in {"source", "budget"}:
        changed = copy.deepcopy(before)
        if change == "source":
            changed.metadata["plan"]["metadata"]["changed_after_restart"] = True
        else:
            changed.metadata["ai_cost_budget_units"] = 100
        repository.save(changed)
    elif change in {"generation", "authorization", "task_owner"}:
        with actor.factory.begin() as db:
            if change == "generation":
                db.get(AgentTaskExecutionRecord, run.run_id).execution_count += 1
            elif change == "authorization":
                db.delete(db.get(UserSession, actor.session_row_id))
            else:
                task = db.query(AgentTaskRecord).filter_by(active_run_id=run.run_id).one()
                task.active_run_id = "newer-original-task-attempt"
    result = recover_stopped_verification(run.run_id, repository=repository)
    after = repository.get(run.run_id)
    assert result["status"] != "queued", result
    assert after.status == queue.get(run.run_id).state == "blocked"
    assert [step.to_dict() for step in after.steps] == [step.to_dict() for step in before.steps]
    assert len(after.tool_calls) == 1
    assert observed == ([] if change == "authorization" else [run.tool_calls[0].call_id])
    assert queue.claim("must-not-run", lease_seconds=60) is None
    if change in {"failed", "inconclusive"}:
        assert result == {"status": "pending", "reason_code": "evidence_pending"}
        assert after.metadata["verification"]["accepted"] is False
        assert queue.get(run.run_id).execution_count == 1
    if change == "lease":
        assert queue.get(run.run_id).lease_owner == "replacement-owner"
        assert after.metadata["verification"]["accepted"] is False


@pytest.mark.parametrize(
    "unsafe", ["unknown", "write", "approval", "started", "retry_limit", "checkpoint"]
)
def test_checkpoint_readback_cannot_expand_original_retry_eligibility(
    pending_read_checkpoint,
    unsafe,
):
    from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS

    actor, run, repository, queue = pending_read_checkpoint
    if unsafe == "retry_limit":
        with actor.factory.begin() as db:
            db.get(AgentTaskExecutionRecord, run.run_id).execution_count = DEFAULT_MAX_ATTEMPTS
    else:
        changed = repository.get(run.run_id)
        if unsafe == "unknown":
            changed.metadata["non_retryable"] = True
        elif unsafe == "write":
            changed.steps[1].idempotent = False
            changed.metadata["plan"]["nodes"][1]["idempotent"] = False
        elif unsafe == "approval":
            changed.metadata["plan"]["metadata"]["approval_required_node_ids"] = ["second"]
        elif unsafe == "started":
            changed.steps[1].attempt_count = 1
        else:
            changed.metadata["checkpoint"]["thread_id"] = "agent:another-run"
        repository.save(changed)
        with actor.factory.begin() as db:
            db.get(AgentRunRecord, run.run_id).updated_at = (
                datetime.now(UTC) - timedelta(seconds=300)
            ).isoformat()
    assert reconcile_stale_running_runs() == 1
    after = repository.get(run.run_id)
    assert after.status in {"failed", "unknown"}
    assert not (after.metadata.get("interrupted") or {}).get("checkpoint_readback_sha256")
    assert not verification_can_resume_checkpoint(after)
    assert len(after.tool_calls) == 1 and after.steps[1].status == "pending"
