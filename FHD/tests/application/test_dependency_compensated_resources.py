"""Original SQL resource claims require the exact independently verified undo.

The business rows/readback are the existing synthetic compensation fixture;
resource admission and the undo's ordinary StepExecution path are real.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.compensation import (
    execute_authorized_compensation,
    run_compensations,
)
from app.application.agent_orchestrator.dependency_recovery import (
    compensated_call,
    invalidate_dependencies,
)
from app.application.agent_orchestrator.resource_claims import admit_resources
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall, utc_now_iso
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import (
    PlanGraph,
    WorkflowNode,
    plan_from_dict,
    plan_to_dict,
)
from tests.application.test_dependency_compensation import original_task as original_task
from tests.application.test_dependency_resources import acquire, candidate


def original_claim(case, *, unknown=False):
    node = WorkflowNode("written", "products", "create", {"name_or_model": "resource owner"})
    step = AgentOrchestrator._step_from_node(node)
    step.status, step.attempt_count = "running", 1
    plan = PlanGraph("resource-compensation", "preserve the original write", nodes=[node])
    run = AgentRun("owner", plan.intent, status="running", plan_id=plan.plan_id, steps=[step])
    run.metadata.update(
        runtime_context=copy.deepcopy(case.run.metadata["runtime_context"]),
        task_context={"task_id": run.run_id},
        plan=plan_to_dict(plan),
        ai_cost_budget_units=100,
    )
    case.repository.save(run)
    call = ToolCall(step.step_id, step.node_id, step.tool_id, step.action, params=step.params)
    spec = get_tool_action_spec(step.tool_id, step.action)
    freeze_verification_contract(run, step, call, spec, run.metadata["runtime_context"])
    run.tool_calls.append(call)
    assert admit_resources(
        case.repository, run, call, spec, runtime_context=run.metadata["runtime_context"]
    )["admitted"]
    with case.engine.begin() as db:
        db.exec_driver_sql("INSERT INTO derived_effect VALUES (13)")
    step.status = call.status = "failed" if unknown else "completed"
    call.finished_at = step.finished_at = utc_now_iso()
    step.output = call.output = (
        {"success": False, "execution": {"outcome": "unknown"}, "reconciliation_required": True}
        if unknown
        else {"success": True, "id": 13}
    )
    bind_execution_receipt(call)
    report = verify_step_result(
        run=run, step=step, call=call, context=run.metadata["runtime_context"]
    )
    assert report["accepted"] is not unknown
    run.status = "blocked" if unknown else "running"
    case.repository.save(run)
    return run


def original_undo(case, run, *, identity=13):
    class Executor:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            assert (step.tool_id, step.action, step.params) == (
                "products",
                "delete",
                {"id": identity},
            )
            case.calls.append(identity)
            with case.engine.begin() as db:
                db.exec_driver_sql("DELETE FROM derived_effect WHERE id=?", (identity,))
            return {"success": True, "deleted_id": identity}

    host = AgentOrchestrator(repository=case.repository, tool_executor=Executor())
    host.auto_execution_decision = lambda step, context: {"decision": "allow"}
    source = run.steps[0]

    def execute(tool_id, action, params):
        # The wrong-target case has its own successful SQL readback. Only the
        # original declaration's precise undo may settle the original claim.
        return execute_authorized_compensation(
            host,
            run,
            tool_id,
            action,
            {**params, "id": identity},
            runtime_context=run.metadata["runtime_context"],
            source_step_id=source.step_id,
        )

    results = run_compensations(
        run,
        plan=plan_from_dict(run.metadata["plan"]),
        execute=execute,
        runtime_context=run.metadata["runtime_context"],
        node_ids={source.node_id},
        persist=case.repository.save,
    )
    assert len(results) == 1 and results[0]["success"] is True
    assert run.tool_calls[-1].metadata["resource_claim"]["call_id"] == results[0]["call_id"]
    return run


def observe_contradiction(case, run):
    run.status = "blocked"
    case.repository.save(run)
    with case.engine.begin() as db:
        db.exec_driver_sql("DELETE FROM derived_effect WHERE id=13")
    return invalidate_dependencies(
        SimpleNamespace(_repo=case.repository),
        run.run_id,
        {"written"},
        reason="independent readback no longer observes the original effect",
        receipt_id=run.tool_calls[0].call_id,
        context=run.metadata["runtime_context"],
    )


def test_exact_independent_undo_releases_original_claim_without_rewriting_receipt(original_task):
    case = original_task
    run = observe_contradiction(case, original_undo(case, original_claim(case)))
    before = copy.deepcopy(run.tool_calls[0].to_dict())
    assert before["metadata"]["verification"]["accepted"] is False
    undo = compensated_call(run, run.tool_calls[0])
    assert undo is not None and undo.call_id == run.tool_calls[-1].call_id
    contender = candidate(case.repository, "after-exact-undo", tenant="7")
    assert acquire(case.repository, *contender)["admitted"]
    assert case.repository.get(run.run_id).tool_calls[0].to_dict() == before
    assert case.calls == [13]


@pytest.mark.parametrize("defect", ["success_flag", "wrong_undo", "unknown_source"])
def test_incomplete_or_unrelated_compensation_keeps_original_claim(original_task, defect):
    case = original_task
    run = original_claim(case, unknown=defect == "unknown_source")
    if defect == "wrong_undo":
        run = original_undo(case, run, identity=11)
    if defect != "unknown_source":
        run = observe_contradiction(case, run)
    if defect != "wrong_undo":
        run.metadata.update(
            compensated_node_ids=["written"],
            compensation_results=[
                {
                    "node_id": "written",
                    "step_id": run.steps[0].step_id,
                    "compensation_step_id": "unproven-undo",
                    "call_id": "unproven-call",
                    "outcome": "completed",
                    "success": True,
                }
            ],
        )
        case.repository.save(run)
    run = case.repository.get(run.run_id)
    before = copy.deepcopy(run.tool_calls[0].to_dict())
    assert compensated_call(run, run.tool_calls[0]) is None
    contender = candidate(case.repository, "blocked-by-original", tenant="7")
    result = acquire(case.repository, *contender)
    assert not result["admitted"]
    assert any(row["call_id"] == run.tool_calls[0].call_id for row in result["blockers"])
    if defect == "unknown_source":
        assert result["blockers"][0]["code"] == "resource_reconciliation_required"
        assert case.calls == []
    assert case.repository.get(run.run_id).tool_calls[0].to_dict() == before
    assert not case.repository.get(contender[0].run_id).tool_calls
