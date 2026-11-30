"""A batch's original query waits for independently verified children without replay."""

from __future__ import annotations

import copy
from collections import Counter

from app.application import capability_catalog
from app.application.agent_orchestrator import run_repository, task_execution_repository
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.artifact_files import store_scoped_run_file
from app.application.agent_orchestrator.dispatch_batch import submit_dispatch_batch
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.agent_orchestrator.verification_recovery import (
    reconcile_pending_verifications,
    verification_report,
)
from app.application.facades import tools_facade
from app.application.tools import tasks as task_tool
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_employee_dispatch_admission import _batch_assignments


def test_parent_queries_before_children_then_recovers_without_another_call(
    trusted_actor, local_tools, monkeypatch, tmp_path
):
    actor = trusted_actor(role="admin")
    runs = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_execution_repository, "get_task_execution_repository", lambda: queue)
    monkeypatch.setattr(task_tool, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_tool, "get_task_execution_repository", lambda: queue)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_dispatcher.notify_agent_task_dispatcher",
        lambda: None,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.artifact_files.get_app_data_dir", lambda: str(tmp_path)
    )
    monkeypatch.setattr(
        capability_catalog,
        "authorized_employee",
        lambda context, employee_id, **kwargs: {
            "employee_id": employee_id,
            "contract_digest": "digest-v1",
            "version": "1.0",
            "limits": {"max_concurrency": 1},
        },
    )
    calls = Counter()
    execute = tools_facade.execute_registered_workflow_tool

    def provider(tool_id, action, params):
        calls[(tool_id, action)] += 1
        if (tool_id, action) != ("employee", "execute"):
            return execute(tool_id, action, params)
        # Only the employee/provider is controlled. The file bytes, scoped
        # artifact, SQL receipt, worker and independent host verifier are real.
        artifact = store_scoped_run_file(
            b"source,amount\noriginal,7\n",
            name="original-evidence.csv",
            context=params["_runtime_context"],
        )
        return {
            "success": True,
            "message": "Original evidence file created",
            "data": {},
            "employee_id": params["employee_id"],
            "artifacts": [artifact],
        }

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", provider)
    query_spec = get_tool_action_spec("tasks", "query")
    employee_spec = get_tool_action_spec("employee", "execute")
    assert query_spec is not None and employee_spec is not None
    budget = query_spec.cost_units + 2 * employee_spec.cost_units
    assignments = _batch_assignments()
    for assignment in assignments:
        assignment["employee_id"] = "csv-generate-employee"
        contract = assignment["dispatch_contract"]
        contract["employee_id"] = assignment["employee_id"]
        contract["parent_budget_limit_units"] = budget
        contract["requirements"]["estimated_cost_units"] = employee_spec.cost_units
    batch = submit_dispatch_batch(
        runtime_context={**actor.context, "ai_cost_budget_units": budget},
        task="Review both independent sources",
        work_order_id="parent-recovery",
        assignments=assignments,
    )
    parent_id = batch["parent_run_id"]
    parent = runs.get(parent_id)
    identity = copy.deepcopy(parent.metadata["task_context"])
    dispatcher = AgentTaskDispatcher(run_repository=runs, execution_repository=queue)
    claim = queue.claim("parent-first", lease_seconds=60, run_id=parent_id)
    assert claim is not None
    dispatcher._execute_claim(claim, "parent-first")
    waiting = runs.get(parent_id)
    assert waiting.status == "blocked", waiting.to_dict()
    assert queue.get(parent_id).state in {"blocked", "unknown"}
    assert waiting.steps[0].status == "completed"
    assert waiting.tool_calls[0].output.get("success") is True
    assert not waiting.metadata.get("non_retryable")
    assert verification_report(waiting)["accepted"] is False
    assert all(runs.get(run_id).status == "queued" for run_id in batch["child_run_ids"].values())
    assert calls[("tasks", "query")] == 1
    original_call = copy.deepcopy(waiting.tool_calls[0])
    assert original_call.cost_units == query_spec.cost_units
    assert reconcile_pending_verifications(repository=runs, now=1000) == 1
    assert runs.get(parent_id).status == "blocked"
    assert calls[("tasks", "query")] == 1

    for run_id in batch["child_run_ids"].values():
        claim = queue.claim("employee", lease_seconds=60, run_id=run_id)
        assert claim is not None
        dispatcher._execute_claim(claim, "employee")
        child = runs.get(run_id)
        assert child.status == "waiting_user" and not child.tool_calls
        grant = issue_approval_grant(child, principal_id=str(actor.user_id))["grant"]
        approve_and_enqueue(
            runs,
            queue,
            run_id=run_id,
            token=grant,
            principal_id=str(actor.user_id),
            runtime_context={},
            authenticated_actor_binding=actor.context["_actor_authorization"],
            authenticated_binding=actor.context.get("_mod_authorization"),
        )
        claim = queue.claim("approved-employee", lease_seconds=60, run_id=run_id)
        assert claim is not None
        dispatcher._execute_claim(claim, "approved-employee")
        child = runs.get(run_id)
        assert child.status == "completed", (
            child.error,
            child.metadata.get("verification"),
            [(step.status, step.output) for step in child.steps],
        )
        assert verification_report(child)["accepted"] is True
        assert child.metadata["parent_budget_reservation"]["state"] == "settled"

    settled = runs.get(parent_id)
    assert settled.metadata["ai_cost_units_total"] == budget
    assert settled.metadata["reserved_cost_units"] == 0
    restarted = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    assert reconcile_pending_verifications(repository=restarted, now=1011) == 1
    queued = restarted.get(parent_id)
    assert queued.status == queue.get(parent_id).state == "queued", queued.to_dict()
    assert verification_report(queued)["accepted"] is True
    assert queued.metadata["task_context"] == identity
    assert queued.tool_calls[0].output == original_call.output
    assert queued.tool_calls[0].call_id == original_call.call_id
    claim = queue.claim("finalize-parent", lease_seconds=60, run_id=parent_id)
    assert claim is not None
    AgentTaskDispatcher(run_repository=restarted, execution_repository=queue)._execute_claim(
        claim, "finalize-parent"
    )
    finished = restarted.get(parent_id)
    assert finished.status == "completed", finished.to_dict()
    assert queue.get(parent_id).state == "succeeded"
    assert verification_report(finished)["accepted"] is True
    assert finished.run_id == parent_id and finished.metadata["task_context"] == identity
    assert len(finished.tool_calls) == 1 and finished.steps[0].attempt_count == 1
    assert finished.tool_calls[0].call_id == original_call.call_id
    assert finished.tool_calls[0].output == original_call.output
    assert finished.tool_calls[0].cost_units == original_call.cost_units
    assert finished.metadata["ai_cost_units_total"] == settled.metadata["ai_cost_units_total"]
    assert not finished.metadata.get("ai_cost_budget_exceeded")
    assert calls == {("tasks", "query"): 1, ("employee", "execute"): 2}
