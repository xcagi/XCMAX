"""Read original canonical child receipts; never execute them during verification.

Historical JSON relationships are validated as static evidence. They no longer
serve as a scheduler for split, child_return, or employee-chain commands.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application.employee_runtime.task_continuity import (
    TaskContinuityRuntime,
    _project_run,
    bound_task_children,
    bound_task_parent,
    ledger_path,
    load_employee_task_ledger,
)
from tests.test_application.test_continuity_canonical import _steps
from tests.test_application.test_continuity_canonical import continuity_case as continuity_case
from tests.test_application.test_continuity_canonical import trusted_actor as trusted_actor


def _family(workspace):
    parent = {
        "task_id": "task_archived_parent",
        "parent_task_id": "",
        "root_task_id": "task_archived_parent",
        "user_id": "owner",
        "tenant_id": "tenant",
        "owner_employee": "lead",
        "child_task_ids": [f"task_archived_child_{index}" for index in range(3)],
    }
    tasks = {parent["task_id"]: parent}
    for index, child_id in enumerate(parent["child_task_ids"]):
        tasks[child_id] = {
            "task_id": child_id,
            "parent_task_id": parent["task_id"],
            "root_task_id": parent["task_id"],
            "user_id": "owner",
            "tenant_id": "tenant",
            "owner_employee": f"e{index}",
            "child_task_ids": [],
        }
    path = ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tasks": tasks}))
    return load_employee_task_ledger(workspace), parent["task_id"]


@pytest.mark.parametrize(
    "change",
    ["missing", "tenant_id", "user_id", "parent_task_id", "root_task_id", "task_id", "duplicate"],
)
def test_original_child_set_cannot_shrink_or_change_owner_after_restart(tmp_path, change):
    state, parent_id = _family(tmp_path)
    original = copy.deepcopy(state)
    parent = state["tasks"][parent_id]
    child_id = parent["child_task_ids"][-1]
    assert len(bound_task_children(state, parent)[0]) == 3
    if change == "missing":
        del state["tasks"][child_id]
    elif change == "duplicate":
        parent["child_task_ids"].append(child_id)
    else:
        state["tasks"][child_id][change] = "another-original"
    ledger_path(tmp_path).write_text(json.dumps(state))
    before = ledger_path(tmp_path).read_bytes()
    loaded = load_employee_task_ledger(tmp_path)
    children, unavailable = bound_task_children(loaded, loaded["tasks"][parent_id])
    assert unavailable == 1
    if change != "duplicate":
        assert len(children) == 2
    assert ledger_path(tmp_path).read_bytes() == before
    assert bound_task_children(original, original["tasks"][parent_id])[1] == 0


def _host_case(env, operation="start", **payload):
    from app.application.agent_orchestrator.result_verification import freeze_verification_contract
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from tests.test_application.test_verification_readback import invocation

    case = invocation(
        env.actor,
        tool="employee",
        action="execute",
        params={
            "employee_id": "clerk",
            "task": "read original records",
            "continuity_action": operation,
            **payload,
        },
    )
    case.context.update(
        workspace_root=str(env.workspace),
        workspace_path=str(env.workspace),
        node_id=case.step.node_id,
    )
    case.run.metadata["runtime_context"] = copy.deepcopy(case.context)
    freeze_verification_contract(
        case.run, case.step, case.call, get_tool_action_spec("employee", "execute"), case.context
    )
    env.repository.save(case.run)
    return case


def _execute_case(env, case):
    from app.application.agent_orchestrator.result_verification import bind_execution_receipt
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    output = AgentToolExecutor().execute(case.step, runtime_context=case.context)
    # Persist the original effect before invoking the independent readback, as the host does.
    case.run = env.repository.get(case.run.run_id)
    case.step = case.run.steps[0]
    case.call = case.run.tool_calls[0]
    case.step.output = copy.deepcopy(output)
    case.call.output = copy.deepcopy(output)
    case.step.status = case.call.status = "completed" if output.get("success") else "failed"
    bind_execution_receipt(case.call)
    env.repository.save(case.run)
    return output


def _verify(case, output):
    from app.application.agent_orchestrator.verification_readback import verify_independent_result

    return verify_independent_result(
        run=case.run, step=case.step, call=case.call, output=output, context=case.context
    )


@pytest.fixture
def actual_children(continuity_case):
    env = continuity_case
    case = _host_case(env, steps=_steps())
    output = _execute_case(env, case)
    assert output["success"] is True, output
    report = _verify(case, output)
    assert report["status"] == "verified", report
    return SimpleNamespace(
        env=env,
        case=case,
        output=output,
        child_id=output["data"]["agent_run_id"],
        original_calls=copy.deepcopy(env.calls),
    )


@pytest.mark.parametrize("operation", ["start", "read", "resume"])
def test_original_host_employee_results_verify_from_child_runs_without_replay(
    actual_children, monkeypatch, operation
):
    data = actual_children
    if operation == "start":
        case, output = data.case, data.output
    else:
        case = _host_case(data.env, operation, task_id=data.child_id)
        output = _execute_case(data.env, case)
        assert output["success"] is True, output
    original = data.env.repository.get(data.child_id).to_dict()
    calls_before = len(data.env.calls)

    def no_execution(*args, **kwargs):
        pytest.fail("independent verification replayed employee execution")

    monkeypatch.setattr(TaskContinuityRuntime, "dispatch", no_execution)
    result = _verify(case, output)
    assert result["status"] == "verified", result
    evidence = result["checks"][0]["evidence"]
    assert evidence["scope"] == "original_execution_receipts"
    assert evidence["task_id"] == data.child_id and evidence["business_effect_verified"] is True
    assert data.env.repository.get(data.child_id).to_dict() == original
    assert len(data.env.calls) == calls_before
    assert not ledger_path(data.env.workspace).exists()


@pytest.mark.parametrize(
    "fault",
    [
        "child_missing",
        "child_unknown",
        "child_tenant",
        "child_parent",
        "child_verification",
        "receipt_digest",
        "ledger_only",
        "changed_plan",
        "current_permission",
    ],
)
def test_ledger_success_cannot_replace_original_child_or_current_authority(actual_children, fault):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.db.models.agent import AgentRunRecord
    from app.db.models.user import Session

    data = actual_children
    output = copy.deepcopy(data.output)
    if fault == "ledger_only":
        path = ledger_path(data.env.workspace)
        path.parent.mkdir()
        path.write_text(
            json.dumps(
                {
                    "tasks": {
                        data.child_id: {
                            "status": "completed",
                            "success": True,
                            "result_payload": output,
                        }
                    }
                }
            )
        )
    with data.env.repository.transaction() as db:
        row = db.get(AgentRunRecord, data.child_id)
        if fault in {"child_missing", "ledger_only"}:
            db.delete(row)
        elif fault == "current_permission":
            db.delete(db.get(Session, data.env.actor.session_row_id))
        else:
            payload = json.loads(row.payload_json)
            if fault == "child_unknown":
                payload["status"] = row.status = "running"
            elif fault == "child_tenant":
                payload["metadata"]["runtime_context"]["tenant_id"] = "foreign"
            elif fault == "child_parent":
                payload["metadata"]["runtime_context"]["parent_run_id"] = "foreign-run"
            elif fault == "child_verification":
                payload["tool_calls"][0]["metadata"].pop("verification", None)
            elif fault == "changed_plan":
                plan = payload["metadata"]["plan"]
                plan["nodes"][0]["params"]["keyword"] = "not-the-original-request"
                payload["metadata"]["plan_sha256"] = canonical_hash(plan)
            else:
                payload["tool_calls"][0]["metadata"]["verification_output_sha256"] = "forged"
            row.payload_json = json.dumps(payload)
    # A self-consistent projection of a changed SQL row is still not proof of
    # the host's original request or the original successful receipt.
    changed = data.env.repository.get(data.child_id)
    if changed is not None:
        output["data"] = _project_run(changed, "clerk")
    result = _verify(data.case, output)
    assert result["status"] != "verified", result
    assert data.env.calls == data.original_calls


@pytest.mark.parametrize("fault", ["missing", "user_id", "tenant_id", "root_task_id", "child_list"])
def test_child_return_cannot_write_a_foreign_or_unbound_parent(tmp_path, fault):
    state, parent_id = _family(tmp_path)
    parent = state["tasks"][parent_id]
    child_id = parent["child_task_ids"][0]
    child = state["tasks"][child_id]
    assert bound_task_parent(state, child) is parent
    if fault == "missing":
        del state["tasks"][parent_id]
    elif fault == "child_list":
        parent["child_task_ids"].remove(child_id)
    else:
        parent[fault] = "foreign"
    ledger_path(tmp_path).write_text(json.dumps(state))
    before = ledger_path(tmp_path).read_bytes()
    assert bound_task_parent(state, child) is None
    denied = TaskContinuityRuntime(ledger_path(tmp_path), workspace=tmp_path).dispatch(
        "e0", "", {"op": "child_return", "task_id": child_id}
    )
    assert denied["error_code"] == "legacy_continuity_reconciliation_required"
    assert ledger_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize(
    "fault",
    [
        "parent_run_id",
        "tenant_id",
        "user_id",
        "_mod_authorization",
        "_actor_authorization",
        "employee_id",
        "idempotency_key",
        "step_id",
        "node_id",
        "params",
    ],
)
def test_child_read_requires_original_admission_binding(actual_children, fault):
    from app.db.models.agent import AgentRunRecord

    data = actual_children
    child = data.env.repository.get(data.child_id)
    if fault == "params":
        child.steps[0].params["keyword"] = "different-query"
    else:
        child.metadata["runtime_context"][fault] = (
            {} if fault.startswith("_") else "another-original"
        )
    # Normal repository saves forbid identity drift. Corrupt a stored snapshot
    # directly to test the readback boundary against damaged historical data.
    with data.env.repository.transaction() as db:
        row = db.get(AgentRunRecord, child.run_id)
        row.payload_json = json.dumps(child.to_dict())
    output = copy.deepcopy(data.output)
    output["data"] = _project_run(child, "clerk")
    result = _verify(data.case, output)
    assert result["status"] != "verified", result
    assert data.env.calls == data.original_calls


def test_historical_chain_claim_cannot_replace_sql_receipts(actual_children):
    data = actual_children
    output = copy.deepcopy(data.output)
    output["data"] = {
        "source": "employee_runtime.task_continuity",
        "task_id": "task_archived_chain",
        "business_success": True,
        "task": {"status": "completed", "employees": ["a", "b", "c", "d"]},
    }
    assert _verify(data.case, output)["status"] != "verified"
    assert data.env.calls == data.original_calls
