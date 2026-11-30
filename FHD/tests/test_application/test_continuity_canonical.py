"""Canonical employee plans use real SQL, actor sessions, and registered tools.

The deadline executor runs in this test process to observe calls. Registry,
parameter gates, SQL persistence, LangGraph orchestration and receipts remain real.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.employee_runtime.task_continuity import (
    TaskContinuityRuntime,
    audit_employee_task_ledger,
    ledger_path,
    load_employee_task_ledger,
    maybe_continue_employee_task,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def continuity_case(tmp_path, monkeypatch, trusted_actor, local_tools):
    from app.application.agent_orchestrator.run_repository import (
        get_agent_run_repository,
        set_agent_run_repository_for_tests,
    )
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.employee_runtime import agent
    from app.application.employee_runtime.agent_runner import _xiaox_employee_tool_scope

    actor = trusted_actor(role="admin")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    config = {
        "tools": ["business_db.read"],
        "actions": {"handlers": ["agent"]},
        "workspace_policy": {"forbidden_globs": ["private/**"]},
    }
    pack = {"pack_id": "clerk", "pack_dir": str(tmp_path), "manifest": {}}
    monkeypatch.setattr(agent, "load_employee_pack_from_disk", lambda _: pack)
    monkeypatch.setattr(agent, "parse_employee_config_v2", lambda _: config)
    monkeypatch.setattr(agent, "gate_action_or_block", lambda *args: {"ok": True})
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    declared = {
        "type": "function",
        "function": {
            "name": "business_db_read",
            "parameters": copy.deepcopy(get_tool_action_spec("business_db", "read").input_schema),
        },
    }
    monkeypatch.setattr(agent.EmployeeAgent, "_build_agent_tools", lambda *args: [declared])
    employee = agent.EmployeeAgent("clerk")
    tools = employee._build_agent_tools(pack["manifest"], config, actor.context)
    actions, gate = _xiaox_employee_tool_scope(
        tools, employee._build_agent_gate(pack["manifest"], config, str(tmp_path), actor.context)
    )
    assert actions == ["business_db.read"]
    context = {
        **actor.context,
        "employee_id": "clerk",
        "employee_tool_allowlist": actions,
        "_employee_gate_contract": agent._employee_gate_contract(pack["manifest"], config, tools),
        "turn_id": "original-continuity-turn",
        "workspace_root": str(tmp_path),
        "workspace_path": str(tmp_path),
    }
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    previous = get_agent_run_repository()
    set_agent_run_repository_for_tests(repository)
    calls = []
    # The fixture observes the real registered read, without replacing its result.
    from app.application.facades import tools_facade

    execute = tools_facade.execute_registered_workflow_tool

    def observed(tool, action, params):
        calls.append((tool, action, copy.deepcopy(params)))
        return execute(tool, action, params)

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", observed)

    def invoke(operation="start", **payload):
        return maybe_continue_employee_task(
            "clerk",
            "read the original customer records",
            {"continuity_action": operation, **payload},
            user_id=actor.user_id,
            workspace_root=tmp_path,
            runtime_context=context,
            gate=gate,
        )

    try:
        yield SimpleNamespace(
            actor=actor,
            context=context,
            gate=gate,
            invoke=invoke,
            calls=calls,
            repository=repository,
            workspace=tmp_path,
            employee=employee,
            config=config,
        )
    finally:
        set_agent_run_repository_for_tests(previous)


def _steps():
    return [
        {
            "step_id": "original-read",
            "tool_id": "business_db",
            "action": "read",
            "params": {"entity": "customers"},
        }
    ]


def test_registered_plan_persists_one_original_run_without_json_ledger(continuity_case):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    case = continuity_case
    first = case.invoke(steps=_steps())
    assert first["status"] == "completed", json.dumps(first, ensure_ascii=False)
    assert first["business_success"] is True, first
    assert len(case.calls) == 1 and case.calls[0][:2] == ("business_db", "read")
    assert case.calls[0][2]["entity"] == "customers"
    assert case.calls[0][2]["_runtime_context"]["tenant_id"] == str(case.actor.tenant_id)
    original = SQLAlchemyAgentRunRepository(session_factory=case.actor.factory).get(
        first["agent_run_id"]
    )
    assert original is not None and original.metadata["persistence"]["durable"] is True
    assert original.steps[0].node_id == "original-read"
    assert len(original.tool_calls) == 1
    assert first["state_dimensions"] == run_state_dimensions(original)
    assert first["state_dimensions"]["execution_status"] == "completed"
    assert first["state_dimensions"]["verification_status"] == "not_required"
    assert not ledger_path(case.workspace).exists()
    replay = case.invoke(steps=_steps())
    read = case.invoke("read", task_id=first["task_id"])
    resumed = case.invoke("resume", task_id=first["task_id"])
    assert (
        replay["agent_run_id"]
        == read["agent_run_id"]
        == resumed["agent_run_id"]
        == first["agent_run_id"]
    )
    assert len(case.calls) == 1
    assert replay["state_dimensions"] == read["state_dimensions"] == resumed["state_dimensions"]


def test_employee_entry_uses_the_same_authorized_fixed_plan(continuity_case):
    case = continuity_case
    result = case.employee.run(
        "read",
        {"steps": _steps()},
        user_id=case.actor.user_id,
        workspace_root=str(case.workspace),
        runtime_context=case.actor.context,
    )
    assert result.get("status") == "completed", json.dumps(result, ensure_ascii=False)
    assert len(case.calls) == 1 and not ledger_path(case.workspace).exists()


@pytest.mark.parametrize(
    "name", ["local_effect", "../outside", "/absolute", "a\\b", "note", "elt_hold"]
)
def test_local_script_can_never_bypass_registered_tools(continuity_case, name):
    case = continuity_case
    folder = case.workspace / "tools"
    folder.mkdir()
    (folder / "local_effect.py").write_text(
        "from pathlib import Path\nPath('unauthorized-effect').write_text('ran')\nprint('{\"ok\":true}')"
    )
    result = case.invoke(steps=[{"tool": name, "params": {}}])
    assert result["success"] is False
    assert result["error_code"] in {"unregistered_continuity_tool", "unknown_tool_action"}
    assert not (case.workspace / "unauthorized-effect").exists()
    assert case.calls == []
    assert case.repository.list_recent(user_id=str(case.actor.user_id)) == []


@pytest.mark.parametrize(
    "changed",
    [
        "unknown_tool",
        "invalid_schema",
        "other_action",
        "parameter_gate",
        "identity",
        "payload_authority",
    ],
)
def test_plan_preflight_rejects_entire_submission_before_effect(continuity_case, changed):
    case = continuity_case
    steps = _steps() + copy.deepcopy(_steps())
    steps[-1]["step_id"] = "forbidden"
    if changed == "unknown_tool":
        steps[-1]["tool_id"] = "workspace_script"
    elif changed == "invalid_schema":
        steps[-1]["params"] = {"sql": "select 1"}
    elif changed == "other_action":
        steps[-1]["action"] = "write"
        steps[-1]["params"] = {
            "entity": "customers",
            "operation": "create",
            "payload": {"customer_name": "forbidden"},
        }
    elif changed == "parameter_gate":
        steps[-1]["params"] = {"entity": "users"}
    elif changed == "identity":
        case.context["tenant_id"] = "another-owner"
    else:
        case.context.pop("employee_tool_allowlist")
    result = case.invoke(
        steps=steps,
        employee_tool_allowlist=["*"],
        human_approved=True,
        user_id="forged",
        tenant_id="forged",
    )
    assert result["success"] is False, result
    assert case.calls == []
    assert case.repository.list_recent(user_id=str(case.actor.user_id)) == []


@pytest.mark.parametrize("changed", ["owner", "employee", "workspace", "gate", "revoked"])
def test_read_resume_cannot_rebind_original_run(continuity_case, changed):
    from app.db.models.user import Session

    case = continuity_case
    first = case.invoke(steps=_steps())
    assert first["status"] == "completed", first
    if changed == "owner":
        case.context["user_id"] = "another-owner"
    elif changed == "employee":
        case.context["employee_id"] = "another-employee"
    elif changed == "workspace":
        case.context["workspace_path"] = str(case.workspace / "foreign")
        case.context["workspace_root"] = str(case.workspace / "foreign")
    elif changed == "gate":
        case.context["_employee_gate_contract"] = "changed-contract"
    else:
        with case.actor.factory.begin() as db:
            db.delete(db.get(Session, case.actor.session_row_id))
    result = case.invoke("resume", task_id=first["task_id"])
    assert result["success"] is False, result
    assert len(case.calls) == 1


@pytest.mark.parametrize(
    "operation",
    [
        "resume",
        "run_tools",
        "retry_step",
        "handoff",
        "retry_handoff",
        "split",
        "child_return",
        "chain",
        "restart",
        "compress",
        "append_requirements",
    ],
)
def test_historical_unknown_effects_are_never_replayed(continuity_case, operation):
    case = continuity_case
    ledger = ledger_path(case.workspace)
    ledger.parent.mkdir()
    ledger.write_text(
        json.dumps(
            {
                "tasks": {
                    "task_original": {
                        "status": "recovering",
                        "steps": [{"tool": "local_effect", "status": "running"}],
                    }
                },
                "tool_calls": {"old-call": {"status": "unknown"}},
            }
        )
    )
    original = ledger.read_bytes()
    result = case.invoke(operation, task_id="task_original")
    assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert result["requires_reconciliation"] is True and result["business_success"] is False
    assert ledger.read_bytes() == original and case.calls == []


def test_history_read_and_audit_preserve_original_evidence(continuity_case):
    case = continuity_case
    path = ledger_path(case.workspace)
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "tasks": {
                    "task_original": {
                        "task_id": "task_original",
                        "user_id": str(case.actor.user_id),
                        "tenant_id": str(case.actor.tenant_id),
                        "owner_employee": "clerk",
                        "status": "completed",
                        "child_task_ids": ["missing"],
                        "result_payload": {"old": "receipt"},
                    }
                },
                "side_effects": {"original-effect": {"invocations": 2}},
            }
        )
    )
    original = path.read_bytes()
    result = case.invoke("read", task_id="task_original", tenant_id="forged", user_id="forged")
    assert result["success"] is True and result["read_only"] is True
    assert result["business_success"] is False and result["independent_verified"] is False
    assert result["task"]["result_payload"] == {"old": "receipt"}
    assert audit_employee_task_ledger(case.workspace) == {
        "pollution": 0,
        "duplicate_side_effects": 1,
        "orphan_count": 1,
    }
    assert (
        load_employee_task_ledger(case.workspace)["side_effects"]["original-effect"]["invocations"]
        == 2
    )
    assert path.read_bytes() == original
    assert not hasattr(TaskContinuityRuntime, "_write")
    assert not hasattr(TaskContinuityRuntime, "_execute_named_tool")


def test_canonical_pause_resume_keeps_completed_step_and_original_run(continuity_case, monkeypatch):
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.facades import tools_facade

    case = continuity_case
    original = tools_facade.execute_registered_workflow_tool
    paused = []

    def pause_after_first(tool, action, params):
        result = original(tool, action, params)
        if not paused:
            run_id = params["_runtime_context"]["run_id"]
            paused.append(run_id)
            AgentOrchestrator().pause_run(run_id, requested_by=str(case.actor.user_id))
        return result

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", pause_after_first)
    steps = _steps() + [
        {
            **_steps()[0],
            "step_id": "second-read",
            "params": {"entity": "customers", "keyword": "second"},
        }
    ]
    first = case.invoke(steps=steps)
    assert first["status"] == "paused", first
    assert len(case.calls) == 1
    paused_run = case.repository.get(first["task_id"])
    original_call = paused_run.tool_calls[0].call_id
    original_admission = copy.deepcopy(paused_run.metadata["runtime_context"])
    case.context.update(
        run_id="new-transport-request",
        step_id="new-transport-step",
        node_id="new-transport-node",
        idempotency_key="new-transport-key",
        turn_id="new-turn",
    )
    resumed = case.invoke("resume", task_id=first["task_id"])
    assert resumed["agent_run_id"] == first["agent_run_id"] and resumed["status"] == "completed", (
        resumed
    )
    stored = case.repository.get(resumed["task_id"])
    for key in (
        "run_id",
        "step_id",
        "node_id",
        "idempotency_key",
        "turn_id",
        "parent_run_id",
        "task_id",
        "user_id",
        "tenant_id",
        "_actor_authorization",
    ):
        assert stored.metadata["runtime_context"].get(key) == original_admission.get(key)
    assert len(case.calls) == 2 and len(stored.tool_calls) == 2
    assert stored.tool_calls[0].call_id == original_call
    assert [step.status for step in stored.steps] == ["completed", "completed"]
    assert not ledger_path(case.workspace).exists()


@pytest.mark.parametrize(
    "waiting", ["waiting_user", "waiting_approval", "waiting_input", "waiting_auth"]
)
def test_continuity_resume_preserves_wait_without_replaying_tools(
    continuity_case, monkeypatch, waiting
):
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator

    case = continuity_case
    start = AgentOrchestrator.start_run_from_plan

    def admit_only(self, **kwargs):
        return start(self, **{**kwargs, "auto_execute": False})

    monkeypatch.setattr(AgentOrchestrator, "start_run_from_plan", admit_only)
    admitted = case.invoke(steps=_steps())
    run = case.repository.get(admitted["agent_run_id"])
    run.status = waiting
    run.steps[0].status = "waiting_user"
    case.repository.save(run)
    original_step = copy.deepcopy(run.steps[0].to_dict())
    assert case.invoke("read", task_id=run.run_id)["success"] is True
    assert case.invoke("pause", task_id=run.run_id)["status"] == "paused"

    resumed = case.invoke("resume", task_id=run.run_id)

    assert resumed["success"] is True, resumed
    assert resumed["agent_run_id"] == run.run_id and resumed["status"] == waiting
    assert resumed["business_success"] is False
    stored = case.repository.get(run.run_id)
    assert stored.steps[0].to_dict() == original_step
    assert stored.tool_calls == case.calls == []
    assert not stored.metadata.get("approval_receipt")
    assert len(case.repository.list_recent(user_id=str(case.actor.user_id))) == 1


def test_unknown_canonical_receipt_is_not_replayed_by_start_or_retry(continuity_case, monkeypatch):
    from app.application.facades import tools_facade

    case = continuity_case
    attempts = []

    def lose_receipt(tool, action, params):
        attempts.append((tool, action))
        (case.workspace / "submitted-effect").write_text("submitted")
        return {
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
            "retryable": False,
            "error_code": "test_receipt_lost",
            "message": "synthetic lost receipt",
        }

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", lose_receipt)
    first = case.invoke(steps=_steps())
    assert first["success"] is False and first["business_success"] is False, first
    assert (case.workspace / "submitted-effect").read_text() == "submitted"
    repeated = case.invoke(steps=_steps())
    retried = case.invoke("retry_step", task_id=first["task_id"])
    assert repeated["task_id"] == first["task_id"]
    assert retried["error_code"] == "continuity_reconciliation_required", retried
    assert attempts == [("business_db", "read")]


def test_caller_approval_flags_cannot_release_canonical_write(continuity_case, monkeypatch):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.employee_runtime import agent
    from app.application.employee_runtime.agent_runner import _xiaox_employee_tool_scope

    case = continuity_case
    case.config["tools"] = ["business_db.write"]
    declared = [
        {
            "type": "function",
            "function": {
                "name": "business_db_write",
                "parameters": copy.deepcopy(
                    get_tool_action_spec("business_db", "write").input_schema
                ),
            },
        }
    ]
    monkeypatch.setattr(agent.EmployeeAgent, "_build_agent_tools", lambda *args: declared)
    actions, gate = _xiaox_employee_tool_scope(
        declared,
        case.employee._build_agent_gate({}, case.config, str(case.workspace), case.context),
    )
    context = {
        **case.context,
        "employee_tool_allowlist": actions,
        "_employee_gate_contract": agent._employee_gate_contract({}, case.config, declared),
    }
    result = maybe_continue_employee_task(
        "clerk",
        "create a customer",
        {
            "steps": [
                {
                    "tool_id": "business_db",
                    "action": "write",
                    "params": {
                        "entity": "customers",
                        "operation": "create",
                        "payload": {"customer_name": "unapproved"},
                    },
                }
            ],
            "human_approved": True,
            "approved_by": "admin",
            "risk": "low",
            "auto_approve": True,
        },
        user_id=case.actor.user_id,
        workspace_root=case.workspace,
        runtime_context=context,
        gate=gate,
    )
    assert result["status"] == "waiting_user", result
    assert result["business_success"] is False and case.calls == []
    stored = case.repository.get(result["task_id"])
    assert stored.steps[0].risk == get_tool_action_spec("business_db", "write").risk
    assert stored.steps[0].status == "waiting_user"
    assert not stored.metadata.get("approval_receipt")


def test_host_employee_tool_verifies_original_sql_child_without_replay(
    continuity_case, monkeypatch
):
    from app.application.agent_orchestrator.result_verification import freeze_verification_contract
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.agent_orchestrator.verification_readback import verify_independent_result
    from tests.test_application.test_verification_readback import invocation

    case = continuity_case
    host = invocation(
        case.actor,
        tool="employee",
        action="execute",
        params={
            "employee_id": "clerk",
            "task": "read",
            "continuity_action": "start",
            "steps": _steps(),
        },
    )
    host.context.update(
        workspace_root=str(case.workspace),
        workspace_path=str(case.workspace),
        node_id=host.step.node_id,
    )
    host.run.metadata["runtime_context"] = copy.deepcopy(host.context)
    freeze_verification_contract(
        host.run, host.step, host.call, get_tool_action_spec("employee", "execute"), host.context
    )
    case.repository.save(host.run)
    output = AgentToolExecutor().execute(host.step, runtime_context=host.context)
    assert output["success"] is True, output
    child_id = output["data"]["agent_run_id"]
    child = case.repository.get(child_id)
    assert (
        child is not None and child.metadata["runtime_context"]["parent_run_id"] == host.run.run_id
    )
    calls_before = len(case.calls)

    def forbid_execution(*args, **kwargs):
        pytest.fail("verification attempted to execute continuity")

    monkeypatch.setattr(TaskContinuityRuntime, "dispatch", forbid_execution)
    verified = verify_independent_result(
        run=host.run, step=host.step, call=host.call, output=output, context=host.context
    )
    assert verified["status"] == "verified", verified
    assert verified["checks"][0]["source"] == "canonical_employee_run"
    assert len(case.calls) == calls_before
    assert not ledger_path(case.workspace).exists()
    forged = copy.deepcopy(output)
    forged["data"]["agent_run_id"] = host.run.run_id
    rejected = verify_independent_result(
        run=host.run, step=host.step, call=host.call, output=forged, context=host.context
    )
    assert rejected["status"] != "verified"
