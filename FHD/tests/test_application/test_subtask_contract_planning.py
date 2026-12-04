"""Assignment proposals reach the original employee, SQL and LangGraph boundaries."""

from __future__ import annotations

import copy
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator

from app.application.employee_runtime.orchestrator import (
    CollaborationPlanError,
    EmployeeOrchestrator,
    verify_assignment_completion,
)
from app.domain.employee.collaboration_graph import CollaborationGraph
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_continuity_canonical import continuity_case as continuity_case


def _assignments(count=2):
    return [
        {
            "task_id": f"work_{index}",
            "employee_id": "clerk",
            "objective": f"Read original customer records {index}",
            "depends_on": [f"work_{index - 1}"] if index else [],
        }
        for index in range(count)
    ]


def _plan(rows, **context):
    return EmployeeOrchestrator(CollaborationGraph()).build_plan(
        "lead",
        "Prepare the customer report",
        assignments=rows,
        runtime_context={"run_id": "parent", "step_id": "original-step", **context},
    )


@pytest.mark.parametrize("count", [1, 2, 9, 256])
def test_same_employee_can_hold_any_admitted_number_of_independent_tasks(count):
    rows = _assignments(count)
    plan = _plan(rows)
    assert len(plan.nodes) == count
    assert len({node.node_id for node in plan.nodes}) == count
    assert {node.params["employee_id"] for node in plan.nodes} == {"clerk"}
    assert {node.action for node in plan.nodes} == {"execute"}
    task_ids = plan.metadata["assignment_task_ids"]
    assert not set(task_ids.values()) & {"clerk", *task_ids}
    for index, node in enumerate(plan.nodes):
        assert node.depends_on == ([plan.nodes[index - 1].node_id] if index else [])
    assert [node.node_id for node in _plan(rows).nodes] == [node.node_id for node in plan.nodes]
    assert not {node.node_id for node in _plan(rows, run_id="other-parent").nodes} & {
        node.node_id for node in plan.nodes
    }


def test_proposal_inputs_and_acceptance_are_retained_and_references_use_host_tasks():
    rows = _assignments()
    rows[1].update(
        input={"customer": "{{work_0.data.name}}", "note": "original {{outputs.work_0.data.name}}"},
        acceptance_conditions=["Customer report matches the original record"],
        output_schema={"type": "object", "required": ["report"]},
        in_scope=["original customer report"],
        out_of_scope=["billing"],
        required_capabilities=["business_db.read"],
    )
    original = copy.deepcopy(rows)
    plan = _plan(rows)
    first, second = plan.nodes
    assert second.params["input"] == {
        "customer": "{{" + first.node_id + ".data.name}}",
        "note": "original {{" + first.node_id + ".data.name}}",
    }
    contract = plan.metadata["assignment_contracts"][second.node_id]
    assert contract["dependency_task_ids"] == [first.node_id]
    for field in (
        "acceptance_conditions",
        "output_schema",
        "in_scope",
        "out_of_scope",
        "required_capabilities",
    ):
        assert contract[field] == rows[1][field]
    assert rows == original


@pytest.mark.parametrize(
    "fault",
    [
        "empty",
        "too_many",
        "duplicate",
        "missing",
        "cycle",
        "self",
        "bool",
        "identity",
        "reference",
        "nested",
        "authority",
        "input_identity",
        "schema",
    ],
)
def test_invalid_proposals_are_rejected_before_building_an_executable_graph(fault):
    rows = _assignments()
    if fault == "empty":
        rows = []
    elif fault == "too_many":
        rows = _assignments(257)
    elif fault == "duplicate":
        rows[1]["task_id"] = rows[0]["task_id"]
    elif fault == "missing":
        rows[1]["depends_on"] = ["missing"]
    elif fault == "cycle":
        rows[0]["depends_on"] = ["work_1"]
    elif fault == "self":
        rows[0]["depends_on"] = ["work_0"]
    elif fault == "bool":
        rows[0]["employee_id"] = True
    elif fault == "identity":
        rows[0]["tenant_id"] = "other-tenant"
    elif fault == "reference":
        rows[0]["input"] = {"name": "{{work_1.data.name}}"}
    elif fault == "nested":
        rows[0]["input"] = {"assignments": _assignments(1)}
    elif fault == "authority":
        rows[0]["input"] = {"_actor_authorization": {"role": "admin"}}
    elif fault == "input_identity":
        rows[0]["input"] = {"tenant_id": "other-tenant"}
    else:
        rows[0]["output_schema"] = {"$ref": "https://example.invalid/schema"}
    with pytest.raises(CollaborationPlanError):
        _plan(rows)


def test_missing_installed_employee_dependency_is_rejected_before_execution():
    orchestrator = EmployeeOrchestrator(CollaborationGraph({"lead": ["not-installed"]}))
    result = orchestrator.run_upstream("lead", "read")
    assert result["error_code"] == "employee_dependency_missing"
    assert result["node_results"] == []


def test_actual_capability_schema_describes_validated_assignment_proposals():
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    schema = get_tool_action_spec("employee", "execute").input_schema
    validator = Draft202012Validator(schema)
    params = {"employee_id": "lead", "task": "report", "input": {"assignments": _assignments()}}
    validator.validate(params)
    params["input"]["assignments"][0]["tenant_id"] = "forged"
    assert list(validator.iter_errors(params))
    assert schema["properties"]["input"]["properties"]["assignments"]["minItems"] == 1


@pytest.mark.parametrize(
    "action,context",
    [
        ("context", {}),
        ("execute", {"employee_collaboration_run": True}),
        ("execute", {"_employee_assignment_plan": True}),
    ],
)
def test_actual_employee_router_never_promotes_context_or_nested_assignments(
    monkeypatch, action, context
):
    from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee

    monkeypatch.setattr(
        "app.mod_sdk.employee_tool_registry.build_employee_tools_status", lambda: {}
    )
    execution = Mock(side_effect=AssertionError("context assignment executed"))
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execution
    )
    result = _registered_router_employee(
        action,
        {"employee_id": "lead", "task": "report", "input": {"assignments": _assignments()}},
        context,
        "",
        "report",
    )
    assert result["success"] is False
    assert result["error_code"] == "employee_assignment_scope_denied"
    execution.assert_not_called()


def test_model_assignment_path_cannot_skip_the_original_employee_risk_gate(
    continuity_case, monkeypatch
):
    from app.application.employee_runtime import agent

    case = continuity_case
    monkeypatch.setattr(
        agent, "gate_action_or_block", lambda *args: {"ok": False, "reason": "revoked"}
    )
    dispatch = Mock(side_effect=AssertionError("revoked employee dispatched assignments"))
    monkeypatch.setattr(EmployeeOrchestrator, "run_with_dependencies", dispatch)
    result = case.employee.run(
        "report",
        {"assignments": _assignments()},
        user_id=case.actor.user_id,
        workspace_root=str(case.workspace),
        runtime_context=case.actor.context,
    )
    assert result["success"] is False
    dispatch.assert_not_called()


def test_assignment_proposal_cannot_be_hidden_behind_a_continuity_operation(
    continuity_case, monkeypatch
):
    dispatch = Mock(side_effect=AssertionError("ambiguous assignment dispatched"))
    monkeypatch.setattr(EmployeeOrchestrator, "run_with_dependencies", dispatch)
    monkeypatch.setattr(
        "app.application.employee_runtime.task_continuity.maybe_continue_employee_task", dispatch
    )
    case = continuity_case
    result = case.employee.run(
        "report",
        {"assignments": _assignments(), "continuity_action": "start", "steps": []},
        user_id=case.actor.user_id,
        workspace_root=str(case.workspace),
        runtime_context=case.actor.context,
    )
    assert result["error_code"] == "employee_assignment_scope_denied"
    dispatch.assert_not_called()


def test_registered_employee_assignments_use_real_sql_and_original_business_readback(
    continuity_case, monkeypatch
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verified_step_output,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from tests.test_application.test_verification_readback import invocation

    case = continuity_case
    rows = _assignments()
    for row in rows:
        row["input"] = {
            "continuity_action": "start",
            "steps": [
                {
                    "step_id": "read",
                    "tool_id": "business_db",
                    "action": "read",
                    "params": {"entity": "customers"},
                }
            ],
        }
    host = invocation(
        case.actor,
        tool="employee",
        action="execute",
        params={
            "employee_id": "clerk",
            "task": "Read both customer subsets",
            "input": {"assignments": rows},
        },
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
    observed_child = case.repository.get(str((output.get("data") or {}).get("agent_run_id") or ""))
    assert observed_child is not None and observed_child.status == "waiting_user", output
    assert not any(tool == "business_db" for tool, _, _ in case.calls)
    host.call.output = copy.deepcopy(output)
    host.step.output = copy.deepcopy(output)
    host.call.status = host.step.status = "completed"
    bind_execution_receipt(host.call)
    admission = verify_assignment_completion(host.run, host.step, host.call, host.context)
    assert admission["checks"][0]["evidence"]["admission_verified"] is True
    assert admission["checks"][0]["evidence"]["business_effect_verified"] is False
    pending = verify_step_result(run=host.run, step=host.step, call=host.call, context=host.context)
    assert pending["accepted"] is False and pending["code"] == "employee_assignment_pending", (
        pending
    )
    service = AgentOrchestrator(repository=case.repository)
    for index, _ in enumerate(rows):
        observed_child = service.continue_run(
            observed_child.run_id, approved_by=str(case.actor.user_id)
        )
        if index == 0:
            partial = verify_step_result(
                run=host.run, step=host.step, call=host.call, context=host.context
            )
            assert partial["accepted"] is False, partial
            assert partial["code"] == "employee_assignment_pending", partial
    assert observed_child.status == "completed", (
        observed_child.error,
        [(step.status, step.error, step.output) for step in observed_child.steps],
    )
    # An idempotent call keeps its original admission receipt. Completion must
    # be read from the original SQL run rather than dispatching another graph.
    replay = AgentToolExecutor().execute(host.step, runtime_context=host.context)
    assert replay == output
    child = case.repository.get(output["data"]["agent_run_id"])
    assert child.status == "completed"
    assert len(child.steps) == 2
    assert len({step.node_id for step in child.steps}) == 2
    assert {step.params["employee_id"] for step in child.steps} == {"clerk"}
    assert sum(tool == "business_db" for tool, _, _ in case.calls) == 2
    host.call.output = copy.deepcopy(output)
    dispatch = Mock(side_effect=AssertionError("independent readback attempted execution"))
    monkeypatch.setattr(EmployeeOrchestrator, "run_with_dependencies", dispatch)
    report = verify_assignment_completion(host.run, host.step, host.call, host.context)
    assert report["status"] == "verified", report
    complete = verify_step_result(
        run=host.run, step=host.step, call=host.call, context=host.context
    )
    assert complete["accepted"] is True, complete
    delivery = verified_step_output(host.run, host.step)
    assert delivery["execution_state"] == "completed"
    assert set(delivery["data"]["assignment_outputs"]) == {"work_0", "work_1"}
    for index, child_step in enumerate(child.steps):
        assert (
            delivery["data"]["assignment_outputs"][f"work_{index}"]
            == (delivery["data"]["node_outputs"][child_step.node_id])
        )
    original_verification = copy.deepcopy(host.call.metadata["verification"])
    host.call.metadata["verification"]["checks"][0]["evidence"]["verified_delivery"] = {
        "assignment_outputs": {"work_0": {"forged": True}}
    }
    rejected = verified_step_output(host.run, host.step)
    assert rejected["success"] is False
    assert rejected.get("data", {}).get("assignment_outputs", {}).get("work_0") != {"forged": True}
    host.call.metadata["verification"] = original_verification
    assert host.call.output == output
    assert sum(tool == "business_db" for tool, _, _ in case.calls) == 2
    host.call.output["data"]["node_outputs"][child.steps[0].node_id] = {"success": True}
    assert (
        verify_assignment_completion(host.run, host.step, host.call, host.context)["code"]
        == "employee_assignment_output_changed"
    )
    host.call.output = copy.deepcopy(output)
    child.metadata["subtask_contract"]["objective"] = "Unapproved new goal"
    with pytest.raises(SubtaskContractError):
        case.repository.save(child)
    current_parent = case.repository.get(host.run.run_id)
    current_parent.message = "Changed parent goal"
    case.repository.save(current_parent)
    assert (
        verify_assignment_completion(host.run, host.step, host.call, host.context)["code"]
        == "employee_assignment_contract_changed"
    )
    host.call.output["data"]["agent_run_id"] = host.run.run_id
    assert (
        verify_assignment_completion(host.run, host.step, host.call, host.context)["status"]
        != "verified"
    )
    dispatch.assert_not_called()


def test_original_pending_group_delivery_is_consumed_by_a_real_dependent_business_read(
    continuity_case, monkeypatch
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.verification_recovery import reverify_run
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.db.models.purchase_unit import PurchaseUnit

    case = continuity_case
    customer = "原合同交付客户"
    with case.actor.factory.begin() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
        db.add(
            PurchaseUnit(id=419, unit_name=customer, tenant_id=case.actor.tenant_id, is_active=True)
        )
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", case.actor.factory
    )
    rows = _assignments()
    for row in rows:
        row["input"] = {
            "continuity_action": "start",
            "steps": [
                {
                    "step_id": "read",
                    "tool_id": "business_db",
                    "action": "read",
                    "params": {"entity": "customers", "keyword": customer},
                }
            ],
        }
    reference = (
        "{{group.data.assignment_outputs.work_0.data.result_payload."
        "node_outputs.read.data[0].customer_name}}"
    )
    plan = PlanGraph(
        plan_id="original-assignment-delivery-consumer",
        intent="读取原客户并交给依赖任务",
        nodes=[
            WorkflowNode(
                node_id="group",
                tool_id="employee",
                action="execute",
                params={
                    "employee_id": "clerk",
                    "task": "读取原客户记录",
                    "input": {"assignments": rows},
                },
            ),
            WorkflowNode(
                node_id="consume",
                tool_id="business_db",
                action="read",
                params={"entity": "customers", "keyword": reference},
                depends_on=["group"],
            ),
        ],
    )
    service = AgentOrchestrator(repository=case.repository)
    parent = service.start_run_from_plan(
        user_id=str(case.actor.user_id),
        message="读取原客户并交给依赖任务",
        plan=plan,
        runtime_context={
            **case.actor.context,
            "workspace_root": str(case.workspace),
            "workspace_path": str(case.workspace),
            "chat_approval_mode": "auto",
        },
    )
    if parent.status == "waiting_user":
        parent = service.continue_run(parent.run_id, approved_by=str(case.actor.user_id))
    assert parent.status == "blocked", (parent.error, parent.final_output)
    original_receipt = copy.deepcopy(parent.tool_calls[0].output)
    group_id = original_receipt["data"]["agent_run_id"]
    assert parent.steps[1].status == "pending"
    assert not any(tool == "business_db" for tool, _, _ in case.calls)
    for _ in rows:
        group = service.continue_run(group_id, approved_by=str(case.actor.user_id))
    assert group.status == "completed", group.error
    observed = reverify_run(case.repository, parent.run_id)
    assert observed.metadata["verification"]["accepted"] is True
    parent = service.retry_run(parent.run_id)
    assert parent.status == "queued"
    queue = SQLAlchemyTaskExecutionRepository(session_factory=case.actor.factory)
    dispatcher = AgentTaskDispatcher(run_repository=case.repository, execution_repository=queue)
    owner = "original-assignment-dependent-worker"
    claim = queue.claim(owner, lease_seconds=60, run_id=parent.run_id)
    assert claim is not None
    dispatcher._execute_claim(claim, owner)
    parent = case.repository.get(parent.run_id)
    assert parent.status == "completed", (parent.error, parent.metadata.get("recovery"))
    assert queue.get(parent.run_id).state == "succeeded"
    assert parent.tool_calls[0].output == original_receipt
    assert parent.steps[1].params["keyword"] == customer
    actual = parent.steps[1].output["data"]
    assert len(actual) == 1 and actual[0]["id"] == 419
    assert sum(tool == "business_db" for tool, _, _ in case.calls) == 3


def test_self_reported_assignment_success_cannot_release_a_dependent_task(
    continuity_case, monkeypatch
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.result_verification import freeze_verification_contract
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.employee_runtime.agent import EmployeeAgent
    from tests.test_application.test_verification_readback import invocation

    case = continuity_case
    claims = []
    original_run = EmployeeAgent.run

    def model_claim(self, task, input_data=None, **kwargs):
        if "assignments" in (input_data or {}):
            return original_run(self, task, input_data, **kwargs)
        claims.append(task)
        # Fault injection occurs only at the producing worker. The original
        # executor, SQL receipts, dependency gate and verifier remain real.
        return {
            "employee_id": self.employee_id,
            "success": True,
            "execution_state": "completed",
            "independent_verified": True,
            "business_effect_verified": True,
            "message": "I checked the original records and completed the report",
        }

    monkeypatch.setattr(EmployeeAgent, "run", model_claim)
    host = invocation(
        case.actor,
        tool="employee",
        action="execute",
        params={
            "employee_id": "clerk",
            "task": "Read both customer subsets",
            "input": {"assignments": _assignments()},
        },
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
    child = case.repository.get(output["data"]["agent_run_id"])
    assert child.status == "waiting_user"
    child = AgentOrchestrator(repository=case.repository).continue_run(
        child.run_id, approved_by=str(case.actor.user_id)
    )
    assert child.status != "completed", child.final_output
    assert claims == [_assignments()[0]["objective"]]
    assert not any(tool == "business_db" for tool, _, _ in case.calls)
    host.call.output = output
    assert (
        verify_assignment_completion(host.run, host.step, host.call, host.context)["status"]
        != "verified"
    )
    report = child.tool_calls[0].metadata["verification"]
    assert report["accepted"] is False
    assert child.steps[1].status != "completed"
