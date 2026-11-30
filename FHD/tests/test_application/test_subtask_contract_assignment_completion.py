"""Assignment dependencies wait for original SQL business completion.

These local SQLite cases use registered tools, real approvals and independent
readback. Employee pack metadata is a fixture; they are not production exams.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.result_verification import (
    freeze_verification_contract,
    latest_step_call,
    verified_step_output,
    verify_step_result,
)
from app.application.agent_orchestrator.task_background import task_execution_context
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_continuity_canonical import continuity_case as continuity_case
from tests.test_application.test_verification_readback import invocation


@pytest.fixture
def write_then_read_assignment(continuity_case, monkeypatch):
    from app.application.employee_runtime import agent
    from app.db.models.purchase_unit import PurchaseUnit

    case = continuity_case
    monkeypatch.setenv(
        "XCAGI_TOOL_IDEMPOTENCY_PATH", str(case.workspace / "original-tool-idempotency.sqlite")
    )
    case.config["tools"] = ["business_db.read", "business_db.write"]
    declared = [
        {
            "type": "function",
            "function": {
                "name": f"business_db_{action}",
                "parameters": copy.deepcopy(
                    get_tool_action_spec("business_db", action).input_schema
                ),
            },
        }
        for action in ("read", "write")
    ]
    monkeypatch.setattr(agent.EmployeeAgent, "_build_agent_tools", lambda *args: declared)
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", case.actor.factory
    )
    with case.actor.factory.begin() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
    rows = [
        {
            "task_id": "create-customer",
            "employee_id": "clerk",
            "objective": "Create the original contract customer",
            "input": {
                "continuity_action": "start",
                "steps": [
                    {
                        "step_id": "write",
                        "tool_id": "business_db",
                        "action": "write",
                        "params": {
                            "entity": "customers",
                            "operation": "create",
                            "payload": {"customer_name": "Assignment approval customer"},
                        },
                    }
                ],
            },
        },
        {
            "task_id": "read-customer",
            "employee_id": "clerk",
            "objective": "Read the original contract customer",
            "depends_on": ["create-customer"],
            "input": {
                "continuity_action": "start",
                "steps": [
                    {
                        "step_id": "read",
                        "tool_id": "business_db",
                        "action": "read",
                        "params": {"entity": "customers"},
                    }
                ],
            },
        },
    ]
    host = invocation(
        case.actor,
        tool="employee",
        action="execute",
        params={"employee_id": "clerk", "task": "Create then read", "input": {"assignments": rows}},
    )
    host.context.update(
        workspace_root=str(case.workspace),
        workspace_path=str(case.workspace),
        node_id=host.step.node_id,
        chat_approval_mode="auto",
    )
    host.run.metadata["runtime_context"] = copy.deepcopy(host.context)
    freeze_verification_contract(
        host.run, host.step, host.call, get_tool_action_spec("employee", "execute"), host.context
    )
    case.repository.save(host.run)
    output = AgentToolExecutor().execute(host.step, runtime_context=host.context)
    graph = case.repository.get(output["data"]["agent_run_id"])
    assert graph.status == "waiting_user", output
    assert not any(tool == "business_db" for tool, _, _ in case.calls)
    service = AgentOrchestrator(repository=case.repository)
    graph = service.continue_run(graph.run_id, approved_by=str(case.actor.user_id))
    call = latest_step_call(graph, graph.steps[0])
    assert call is not None, (graph.status, graph.error)
    write_run = case.repository.get(call.output["data"]["agent_run_id"])
    assert write_run.status == "waiting_user" and not write_run.tool_calls
    return SimpleNamespace(
        case=case, host=host, graph=graph, call=call, write_run=write_run, service=service
    )


def test_pending_canonical_write_cannot_release_assignment_dependency(write_then_read_assignment):
    state = write_then_read_assignment
    report = state.call.metadata["verification"]
    # A fresh approval of the parent graph must never stand in for the
    # separately pending business child's approval.
    state.graph = state.service.continue_run(
        state.graph.run_id, approved_by=str(state.case.actor.user_id)
    )
    assert not any(tool == "business_db" for tool, _, _ in state.case.calls), (
        state.graph.status,
        [(step.status, step.error) for step in state.graph.steps],
        [(tool, action) for tool, action, _ in state.case.calls],
    )
    assert report["accepted"] is False, report
    assert report["code"] == "employee_assignment_pending", report
    assert state.graph.steps[1].status == "pending"
    assert len(state.graph.tool_calls) == 1


def _complete_original_write(state):
    original_receipt = copy.deepcopy(state.call.output)
    written = state.service.continue_run(
        state.write_run.run_id, approved_by=str(state.case.actor.user_id)
    )
    assert written.status == "completed", (
        written.status,
        written.error,
        [(call.output, call.metadata.get("verification")) for call in written.tool_calls],
    )
    assert len(written.tool_calls) == 1
    assert [(tool, action) for tool, action, _ in state.case.calls if tool == "business_db"] == [
        ("business_db", "write")
    ]
    assert state.case.repository.get(state.graph.run_id).tool_calls[0].output == original_receipt
    return written, original_receipt


def test_original_write_completion_releases_dependency_without_redispatch(
    write_then_read_assignment,
):
    from app.application.agent_orchestrator.verification_recovery import reverify_run

    state = write_then_read_assignment
    written, original_receipt = _complete_original_write(state)
    observed = reverify_run(state.case.repository, state.graph.run_id)
    call = latest_step_call(observed, observed.steps[0])
    assert call.metadata["verification"]["accepted"] is True, call.metadata["verification"]
    assert call.call_id == state.call.call_id and call.output == original_receipt
    delivery = verified_step_output(observed, observed.steps[0])
    assert delivery["data"]["agent_run_id"] == written.run_id
    assert delivery["data"]["business_success"] is True
    queued = state.service.retry_run(
        observed.run_id, requested_by=str(state.case.actor.user_id), auto_execute=False
    )
    assert queued.run_id == observed.run_id and queued.status == "queued"
    resumed = state.service.execute_dispatched_run(queued.run_id)
    assert resumed.steps[1].status == "waiting_user"
    completed = state.service.continue_run(
        resumed.run_id, approved_by=str(state.case.actor.user_id)
    )
    assert completed.status == "completed", (completed.status, completed.error)
    assert len(completed.tool_calls) == 2
    assert completed.tool_calls[0].call_id == state.call.call_id
    assert completed.tool_calls[0].output == original_receipt
    assert [(tool, action) for tool, action, _ in state.case.calls if tool == "business_db"] == [
        ("business_db", "write"),
        ("business_db", "read"),
    ]


@pytest.mark.parametrize("damage", ["admission_receipt", "original_business_record"])
def test_completed_assignment_rechecks_original_receipt_and_business(
    write_then_read_assignment, damage
):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.db.models.purchase_unit import PurchaseUnit
    from app.infrastructure.tenant_scope import tenant_scope

    state = write_then_read_assignment
    written, original_receipt = _complete_original_write(state)
    if damage == "admission_receipt":
        state.call.output["data"]["result_payload"] = {"invented": "unbound delivery"}
        state.call.metadata["verification_output_sha256"] = canonical_hash(state.call.output)
    else:
        with tenant_scope(state.case.actor.tenant_id), state.case.actor.factory.begin() as db:
            customer = (
                db.query(PurchaseUnit).filter_by(unit_name="Assignment approval customer").one()
            )
            customer.unit_name = "A different original business record"
    step = state.graph.steps[0]
    context = {
        **state.graph.metadata["runtime_context"],
        **task_execution_context(state.graph, step),
        "run_id": state.graph.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
    }
    report = verify_step_result(run=state.graph, step=step, call=state.call, context=context)
    assert report["accepted"] is False, report
    assert state.case.repository.get(state.graph.run_id).tool_calls[0].output == original_receipt
    assert state.case.repository.get(written.run_id).status == "completed"
    assert len(state.case.repository.get(written.run_id).tool_calls) == 1
    assert not any(
        tool == "business_db" and action == "read" for tool, action, _ in state.case.calls
    )
