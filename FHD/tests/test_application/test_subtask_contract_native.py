"""Native child contracts reuse original SQL calls and the real goal verifier.

Only external SDK/model transport is a local fixture. Business reads, model
settlement, goal reports and child admission use production code with SQLite;
these cases are not production qualification or acceptance evidence.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.application.agent_orchestrator.run_audit_scope import project_child_results
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.subtask_contracts import (
    check_subtask_execution,
    native_child_result_verified,
    prepare_subtask_contract,
)
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_runtime import gateway
from app.db.models.purchase_unit import PurchaseUnit
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def completed_native_child(dynamic_chat_runtime, local_tools, monkeypatch, request):
    state = dynamic_chat_runtime
    options = getattr(request, "param", {})
    name = "原合同客户"
    task = f"创建{name}的新客户记录" if options.get("await_approval") else f"查询{name}的原业务记录"
    with state.actor.factory.begin() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
        db.add(
            PurchaseUnit(id=410, unit_name=name, tenant_id=state.actor.tenant_id, is_active=True)
        )
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", state.actor.factory
    )
    root = AgentRun(
        user_id=str(state.actor.user_id),
        message=task if options.get("await_approval") else "独立查询原合同客户并交付原始记录",
        status="running",
        metadata={"runtime_context": copy.deepcopy(state.actor.context)},
    )
    apply_task_context(root, root.metadata["runtime_context"])
    if options.get("assignment"):
        root.metadata["plan"] = {
            "metadata": {
                "assignment_contracts": {
                    "original-assignment": {
                        "task_id": "task_original_customer_assignment",
                        "employee_id": "customer-reviewer",
                        "objective": task,
                        "required_capabilities": [
                            "business_db.write"
                            if options.get("await_approval")
                            else "business_db.read"
                        ],
                    }
                }
            }
        }
    if options.get("parent_call"):
        from app.application.agent_orchestrator.result_verification import (
            freeze_verification_contract,
        )
        from app.application.agent_orchestrator.run_models import AgentStep, ToolCall
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        step = AgentStep(
            node_id="original-assignment",
            tool_id="employee",
            action="execute",
            params={"employee_id": "customer-reviewer", "task": task, "input": {}},
            status="running",
            attempt_count=1,
        )
        call = ToolCall(
            step_id=step.step_id,
            node_id=step.node_id,
            tool_id="employee",
            action="execute",
            params=copy.deepcopy(step.params),
        )
        root.steps, root.tool_calls = [step], [call]
        state.parent_context = {
            **state.actor.context,
            "run_id": root.run_id,
            "step_id": step.step_id,
            "node_id": step.node_id,
            "task_id": root.metadata["task_context"]["task_id"],
        }
        freeze_verification_contract(
            root, step, call, get_tool_action_spec("employee", "execute"), state.parent_context
        )
    state.repository.save(root)
    state.actions = [
        {
            "tool_id": "business_db",
            "action": "read",
            "params": {"entity": "customers", "keyword": name},
            "call_id": "original-customer-read",
        }
    ]
    if options.get("await_approval"):
        state.actions = [
            {
                "tool_id": "business_db",
                "action": "write",
                "call_id": "awaited-customer-write",
                "params": {
                    "entity": "customers",
                    "operation": "create",
                    "payload": {"customer_name": "等待原审批的新客户"},
                },
            }
        ]
    state.reply = f"已读取{name}的原业务记录，客户编号为410。"
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    arguments = {
        "task": task,
        "system_prompt": "通过原工具读取客户，然后用独立证据核验结果。",
        "runtime_context": {
            **state.actor.context,
            "turn_id": "contract-native-child",
            "parent_run_id": root.run_id,
            "employee_id": "customer-reviewer",
            **({"node_id": "original-assignment"} if options.get("assignment") else {}),
            **(
                {"run_id": root.run_id, "step_id": root.steps[0].step_id}
                if options.get("parent_call")
                else {}
            ),
        },
        "completion_mode": "business",
        "allowed_actions": ["business_db.read", "business_db.write"]
        if options.get("assignment")
        else ["business_db.read"],
        "settings": state.settings,
    }
    if options.get("discover_actions"):
        arguments.pop("allowed_actions")
    if options.get("staged"):
        from app.infrastructure.xiaox.binding import XiaoxBindingStore, prepare_xiaox_resume

        paused = asyncio.run(gateway.run_runtime_task_async(**arguments, start_paused=True))
        assert paused["exit_status"] == "paused", paused
        assert not state.model_requests and not state.transports
        # Use the authenticated control route's original SQL control transition;
        # direct invocation of a still-paused run must remain forbidden.
        store = XiaoxBindingStore(state.repository)
        command = state.repository.request_task_control(
            paused["run_id"], "resume", requested_by=str(state.actor.user_id)
        )
        store.update(
            paused["run_id"],
            lambda run, _metadata: prepare_xiaox_resume(
                run, requested_by=run.user_id, command_id=command.command_id
            ),
        )
        state.repository.mark_task_control(command.command_id, "applied")
        assert state.repository.get(paused["run_id"]).status == "queued"
        arguments["run_id"] = paused["run_id"]
        arguments["runtime_context"]["turn_id"] = "contract-native-child-resume"
    result = asyncio.run(gateway.run_runtime_task_async(**arguments))
    assert result["business_completed"] is (not options.get("await_approval", False)), {
        key: result.get(key) for key in ("error_code", "exit_status", "error", "execution_state")
    }
    child = state.repository.get(result["run_id"])
    root = state.repository.get(root.run_id)
    if options.get("parent_call"):
        from app.application.agent_orchestrator.business_action_ledger import canonical_hash

        state.employee_output = {
            "success": child.status == "completed",
            "message": "员工执行完成",
            "artifacts": [],
            "employee_id": "customer-reviewer",
            "data": {
                "employee_id": "customer-reviewer",
                "success": child.status == "completed",
                "result": {"outputs": [gateway.public_runtime_result(result)]},
            },
        }
        if options.get("await_approval"):
            from app.application.employee_runtime.result_verifier import pending_employee_result

            state.employee_output.update(pending_employee_result(state.employee_output))
        root.tool_calls[0].output = copy.deepcopy(state.employee_output)
        root.tool_calls[0].status = "completed"
        root.tool_calls[0].metadata["verification_output_sha256"] = canonical_hash(
            state.employee_output
        )
        root.steps[0].output = copy.deepcopy(state.employee_output)
        state.repository.save(root)
    if options.get("await_approval"):
        assert result["execution_state"] == "waiting_user", (
            result.get("error_code"),
            result.get("error"),
            child.error,
            [
                (receipt.get("status"), receipt.get("error_code"), receipt.get("error"))
                for receipt in state.receipts
            ],
        )
        assert child.status == "waiting_user"
        state.root, state.child = root, child
        return state
    assert child.status == "completed" and child.metadata["subtask_contract"]
    assert root.metadata["child_results"][child.run_id]["contract_digest"]
    report = child.metadata["runtime_goal_verification"]
    assert report["accepted"] is True and report["status"] == "verified"
    assert len(state.model_requests) == 1
    model_requests = child.metadata["xiaox_runtime"]["model_requests"]
    assert model_requests and all(row["state"] == "completed" for row in model_requests.values())
    assert not model_unsettled(child.metadata["xiaox_runtime"])
    calls = child.metadata["xiaox_runtime"]["calls"]
    assert len(calls) == 1
    operation_id = next(iter(calls.values()))["child_run_id"]
    operation = state.repository.get(operation_id)
    assert operation.status == "completed" and len(operation.tool_calls) == 1
    observed = operation.tool_calls[0].output["data"]
    assert any(row["id"] == 410 and row["customer_name"] == name for row in observed), observed

    def forbidden(*_args, **_kwargs):
        pytest.fail("native receipt verification replayed a tool or model review")

    monkeypatch.setattr(AgentToolExecutor, "execute", forbidden)
    monkeypatch.setattr(
        "app.application.agent_runtime.goal_verifier.verify_runtime_goal", forbidden
    )
    state.root, state.child, state.operation = root, child, operation
    return state


@pytest.mark.parametrize(
    "completed_native_child",
    [{"assignment": True, "parent_call": True, "await_approval": True}],
    indirect=True,
)
def test_native_employee_admission_cannot_release_business_dependents(completed_native_child):
    from app.application.agent_orchestrator.result_verification import verify_step_result

    state = completed_native_child
    root = state.repository.get(state.root.run_id)
    report = verify_step_result(
        run=root,
        step=root.steps[0],
        call=root.tool_calls[0],
        context=state.parent_context,
    )
    assert report["accepted"] is False and report["code"] == "employee_assignment_pending", report
    [evidence] = [
        check["evidence"]
        for check in report["checks"]
        if check.get("source") == "native_employee_run"
    ]
    assert evidence["scope"] == "task_admission" and evidence["business_effect_verified"] is False
    with state.actor.factory() as db:
        assert db.query(PurchaseUnit).filter_by(unit_name="等待原审批的新客户").count() == 0


@pytest.mark.parametrize(
    "completed_native_child", [{"assignment": True, "parent_call": True}], indirect=True
)
def test_native_employee_completion_consumes_original_step_bound_delivery(completed_native_child):
    from app.application.agent_orchestrator.result_verification import (
        verified_step_output,
        verify_step_result,
    )

    state = completed_native_child
    root = state.repository.get(state.root.run_id)
    report = verify_step_result(
        run=root,
        step=root.steps[0],
        call=root.tool_calls[0],
        context=state.parent_context,
    )
    assert report["accepted"] is True, report
    [evidence] = [
        check["evidence"]
        for check in report["checks"]
        if check.get("source") == "native_employee_run"
    ]
    assert evidence["business_effect_verified"] is True
    assert evidence["task_id"] == state.child.run_id
    root.steps[0].status = "completed"
    delivery = verified_step_output(root, root.steps[0])
    assert delivery["data"]["agent_run_id"] == state.child.run_id
    assert delivery["data"]["output"] == state.child.final_output["xiaox_result"]["output"]
    assert len(state.model_requests) == len(state.receipts) == 1


@pytest.mark.parametrize(
    "damage",
    [
        "output",
        "run_id",
        "run_events",
        "parent_step",
        "original_receipt",
        "sql_step_action",
        "sql_call_action",
        "sql_call_step",
        "sql_call_node",
        "sql_call_output",
        "sql_call_contract",
        "sql_call_hash",
        "sql_call_status",
    ],
)
@pytest.mark.parametrize(
    "completed_native_child", [{"assignment": True, "parent_call": True}], indirect=True
)
def test_native_employee_self_report_cannot_replace_original_sql_evidence(
    completed_native_child, damage
):
    from app.application.agent_orchestrator.subtask_contracts import (
        verify_native_employee_completion,
    )

    state = completed_native_child
    root = state.repository.get(state.root.run_id)
    output = copy.deepcopy(state.employee_output)
    step = copy.deepcopy(root.steps[0])
    if damage == "output":
        output["data"]["result"]["outputs"][0]["output"] = "虚报不同业务成功"
    elif damage == "run_id":
        output["data"]["result"]["outputs"][0]["run_id"] = root.run_id
    elif damage == "run_events":
        output["data"]["result"]["outputs"][0]["run_events"][0]["message"] = "虚假宿主事件"
    elif damage == "parent_step":
        step.params["task"] = "不同父任务目标"
    else:
        import json

        from app.db.models.agent import AgentRunRecord

        with state.actor.factory.begin() as db:
            record = db.get(
                AgentRunRecord,
                state.operation.run_id if damage == "original_receipt" else root.run_id,
            )
            payload = json.loads(record.payload_json)
            if damage == "original_receipt":
                payload["tool_calls"][0]["output"]["data"] = [
                    {"id": 99999, "unit_name": "虚假原回执"}
                ]
            elif damage == "sql_step_action":
                payload["steps"][0]["action"] = "describe"
            else:
                saved_call = payload["tool_calls"][0]
                if damage == "sql_call_action":
                    saved_call["action"] = "describe"
                elif damage == "sql_call_step":
                    saved_call["step_id"] = "different-original-step"
                elif damage == "sql_call_node":
                    saved_call["node_id"] = "different-original-node"
                elif damage == "sql_call_output":
                    saved_call["output"]["data"]["result"]["outputs"][0]["output"] = "替换原回执"
                elif damage == "sql_call_contract":
                    saved_call["metadata"]["verification_contract"]["action"] = "describe"
                elif damage == "sql_call_hash":
                    saved_call["metadata"]["verification_output_sha256"] = "0" * 64
                elif damage == "sql_call_status":
                    saved_call["status"] = "unknown"
            record.payload_json = json.dumps(payload, ensure_ascii=False)
    report = verify_native_employee_completion(
        root, step, root.tool_calls[0], output, state.parent_context
    )
    assert report is not None and report["status"] != "verified", report
    assert len(state.model_requests) == len(state.receipts) == 1


def test_native_child_verification_reads_original_sql_goal_and_calls_without_reexecution(
    completed_native_child,
):
    state = completed_native_child
    originals = {
        run.run_id: state.repository.get(run.run_id).to_dict()
        for run in (state.root, state.child, state.operation)
    }
    assert native_child_result_verified(state.child, state.repository.get) is True
    receipt = project_child_results(state.root, state.repository.get)[state.child.run_id]
    assert receipt["success"] is True and receipt["source"] == "child_run"
    assert receipt["task_id"] == state.child.metadata["subtask_contract"]["task_id"]
    assert originals == {
        identity: state.repository.get(identity).to_dict() for identity in originals
    }
    assert len(state.model_requests) == len(state.receipts) == 1


@pytest.mark.parametrize(
    "completed_native_child",
    [{"assignment": True}, {"assignment": True, "staged": True}],
    indirect=True,
    ids=["initial-admission", "restore-original-employee-scope"],
)
def test_assignment_capabilities_narrow_native_grants_and_survive_restore(completed_native_child):
    state = completed_native_child
    contract = state.child.metadata["subtask_contract"]
    assert contract["required_capabilities"] == contract["allowed_actions"] == ["business_db.read"]
    assert "business_db.write" in contract["forbidden_actions"]
    assert "business_db.read" not in contract["forbidden_actions"]
    assert state.child.metadata["xiaox_runtime"]["allowed_actions"] == ["business_db.read"]
    assert state.child.metadata["runtime_allowed_actions"] == [
        "business_db.read",
        "business_db.write",
    ]
    assert (
        state.child.metadata["runtime_goal_contract"]["scope"]["allowed_actions"]
        == state.child.metadata["runtime_allowed_actions"]
    )
    with pytest.raises(SubtaskContractError, match="动作不在冻结子任务合同范围内"):
        check_subtask_execution(state.child, state.repository.get, action="business_db.write")
    assert native_child_result_verified(state.child, state.repository.get) is True


@pytest.mark.parametrize("completed_native_child", [{"discover_actions": True}], indirect=True)
def test_native_child_discovers_catalogue_without_expanding_scope_text(completed_native_child):
    from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2

    state = completed_native_child
    contract = state.child.metadata["subtask_contract"]
    catalogue = sorted(f"{tool}.{action}" for tool, action in build_tool_specs_v2())
    assert len(catalogue) > 128
    assert contract["allowed_actions"] == catalogue
    assert len(contract["in_scope"]) == 1
    assert contract["objective"] == state.child.message
    assert native_child_result_verified(state.child, state.repository.get) is True


@pytest.mark.parametrize(
    "required,available,code",
    [
        (["business_db.write"], ["business_db.read"], "subtask_capability_missing"),
        (["unregistered.action"], ["business_db.read"], "subtask_capability_missing"),
        (["business_db.read"], [], "subtask_capability_missing"),
        (["business_db.read"], None, "subtask_capabilities_unbound"),
    ],
)
def test_assignment_cannot_claim_capabilities_absent_from_the_selected_employee(
    required, available, code
):
    from tests.test_application.test_subtask_contract_lifecycle import _run

    parent = _run("assigned-parent")
    child = _run("assigned-child", parent=parent, context={"node_id": "work"}, prepare=False)
    parent.metadata["plan"] = {
        "metadata": {
            "assignment_contracts": {
                "work": {
                    "task_id": "task_checked_assignment",
                    "employee_id": "finance-employee",
                    "objective": child.message,
                    "required_capabilities": required,
                }
            }
        }
    }
    child.metadata.update(runtime_type="xiaox", runtime_allowed_actions=available)
    with pytest.raises(SubtaskContractError) as error:
        prepare_subtask_contract(child, lambda _identity: parent)
    assert error.value.code == code
    assert "subtask_contract" not in child.metadata
    assert not parent.metadata.get("child_results")


@pytest.mark.parametrize(
    "damage",
    [
        "missing_goal_report",
        "rejected_goal_report",
        "false_positive_report",
        "report_digest",
        "response",
        "unsettled_model",
        "missing_original_call",
        "raw_call_digest",
        "raw_call_output",
        "unbound_child_summary",
    ],
)
def test_native_child_never_accepts_incomplete_or_damaged_original_evidence(
    completed_native_child, damage
):
    state = completed_native_child
    child, operation = copy.deepcopy(state.child), copy.deepcopy(state.operation)
    if damage == "missing_goal_report":
        child.metadata.pop("runtime_goal_verification")
    elif damage in {"rejected_goal_report", "false_positive_report"}:
        report = child.metadata["runtime_goal_verification"]
        if damage == "rejected_goal_report":
            report.update(status="rejected", accepted=False)
        else:
            # Even a self-consistent success claim needs a real bound source.
            report["review"]["goals"][0]["evidence_ids"] = ["unbound-business-proof"]
        report["report_digest"] = canonical_digest(
            {key: value for key, value in report.items() if key != "report_digest"}
        )
    elif damage == "report_digest":
        child.metadata["runtime_goal_verification"]["report_digest"] = "0" * 64
    elif damage == "response":
        child.final_output["xiaox_result"].update(
            output="另一个未经核验的答复", goal_response="另一个未经核验的答复"
        )
    elif damage == "unsettled_model":
        next(iter(child.metadata["xiaox_runtime"]["model_requests"].values()))["state"] = "unknown"
    elif damage == "raw_call_digest":
        operation.tool_calls[0].metadata["verification_output_sha256"] = "0" * 64
    elif damage == "raw_call_output":
        operation.tool_calls[0].output["data"] = [{"id": 99999, "unit_name": "fabricated"}]
    elif damage == "unbound_child_summary":
        output = next(iter(operation.final_output["node_outputs"].values()))
        output["data"] = [{"id": 99999, "unit_name": "fabricated"}]

    def read(identity):
        if identity == child.run_id:
            return copy.deepcopy(child)
        if identity == operation.run_id:
            return None if damage == "missing_original_call" else copy.deepcopy(operation)
        return state.repository.get(identity)

    assert native_child_result_verified(child, read) is False
    receipt = project_child_results(state.root, read)[child.run_id]
    assert receipt["success"] is False and receipt["execution_state"] == "unknown"
    assert receipt["final_output"] == {} and receipt["requires_reconciliation"] is True
    assert len(state.model_requests) == len(state.receipts) == 1
