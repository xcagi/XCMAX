"""The existing observer queues only the original genuinely unstarted dependency."""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
)
from app.application.agent_orchestrator.run_models import AgentStep, ToolCall
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.agent_orchestrator.verification_recovery import recover_stopped_verification
from app.application.workflow.workflow_types import WorkflowNode, plan_from_dict, plan_to_dict
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_verification_observer import _another, _persist
from tests.test_application.test_verification_observer import pending_receipt as pending_receipt


def _with_unstarted_dependency(runtime, *, state, damage=""):
    run = _another(runtime)
    step, call = run.steps[0], run.tool_calls[0]
    step.output = {"success": False, "execution_state": "pending", "request_id": "original"}
    call.output = copy.deepcopy(step.output)
    freeze_verification_contract(
        run,
        step,
        call,
        ToolActionSpecV2(
            tool_id=step.tool_id,
            action=step.action,
            read_only=True,
            idempotent=True,
            output_schema={
                "type": "object",
                "required": ["success"],
                "properties": {"success": {"type": "boolean"}},
            },
        ),
        run.metadata["runtime_context"],
    )
    bind_execution_receipt(call)
    future = AgentStep(
        node_id="consume",
        tool_id="products",
        action="query",
        params={"keyword": "blue"},
        depends_on=[step.node_id],
        idempotent=True,
    )
    run.steps.append(future)
    plan = plan_from_dict(run.metadata["plan"])
    plan.nodes.append(
        WorkflowNode(
            node_id=future.node_id,
            tool_id=future.tool_id,
            action=future.action,
            params=copy.deepcopy(future.params),
            depends_on=future.depends_on,
            idempotent=True,
            risk="low",
        )
    )
    run.metadata["plan"] = plan_to_dict(plan)
    if damage == "call":
        run.tool_calls.append(
            ToolCall(
                step_id=future.step_id,
                node_id=future.node_id,
                tool_id=future.tool_id,
                action=future.action,
                params=copy.deepcopy(future.params),
                status="running",
            )
        )
    elif damage == "attempt":
        future.attempt_count = 1
    run.metadata.update(non_retryable=True, recovery={"state": "result_pending"})
    _persist(runtime, run, state=state, effects=[step.step_id] if state == "unknown" else ())
    return run


@pytest.mark.parametrize("state", ["blocked", "unknown"])
def test_observer_queues_original_unstarted_dependency_without_replaying_admitted_effect(
    pending_receipt, state
):
    runtime = pending_receipt
    run = _with_unstarted_dependency(runtime, state=state)
    original = runtime.repo.get(run.run_id)
    before = runtime.queue.get(run.run_id)
    result = recover_stopped_verification(run.run_id, repository=runtime.repo, now=1000)
    assert result == {"status": "queued", "reason_code": "verified_completed_receipts"}
    queued = runtime.repo.get(run.run_id)
    assert queued.status == runtime.queue.get(run.run_id).state == "queued"
    assert queued.metadata["plan"] == original.metadata["plan"]
    assert queued.metadata["runtime_context"] == original.metadata["runtime_context"]
    assert not queued.metadata.get("non_retryable")
    assert queued.metadata["recovery"] == {
        "state": "safe_checkpoint_resume",
        "reason": "verified_completed_receipts",
    }
    assert queued.steps[0] == original.steps[0]
    assert queued.tool_calls[0].call_id == original.tool_calls[0].call_id
    assert queued.tool_calls[0].output == original.tool_calls[0].output
    assert queued.tool_calls[0].cost_units == original.tool_calls[0].cost_units
    assert queued.steps[1].status == "pending" and queued.steps[1].attempt_count == 0
    assert len(queued.tool_calls) == 1
    assert runtime.queue.lifecycle(run.run_id)["effects"] == []
    claim = runtime.queue.claim("original-dependent-worker", lease_seconds=60, run_id=run.run_id)
    assert claim is not None and claim.run_id == original.run_id
    assert claim.execution_count == before.execution_count + 1
    assert len(runtime.observed) == 1


@pytest.mark.parametrize("state", ["blocked", "unknown"])
@pytest.mark.parametrize("damage", ["call", "attempt"])
def test_observer_never_requeues_a_future_node_with_execution_evidence(
    pending_receipt, state, damage
):
    runtime = pending_receipt
    run = _with_unstarted_dependency(runtime, state=state, damage=damage)
    original = runtime.repo.get(run.run_id)
    queue = runtime.queue.get(run.run_id).to_dict()
    result = recover_stopped_verification(run.run_id, repository=runtime.repo, now=1000)
    assert result["status"] != "queued"
    observed = runtime.repo.get(run.run_id)
    assert observed.status == original.status
    assert observed.steps == original.steps
    assert observed.metadata["non_retryable"] is True
    assert observed.metadata["recovery"] == original.metadata["recovery"]
    assert observed.tool_calls[0].output == original.tool_calls[0].output
    assert observed.tool_calls[1:] == original.tool_calls[1:]
    assert runtime.queue.get(run.run_id).to_dict() == queue
    assert runtime.queue.claim("must-not-replay", lease_seconds=60, run_id=run.run_id) is None
