"""SQL-backed delegated authority; model transport alone is replaced by fixtures."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime.agent_runner import _employee_runtime_context
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.hierarchy_tools import narrow_hierarchy_actions
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_employee_entry import (
    _excel_read_tool,
)
from tests.test_application.test_xiaox_employee_entry import (
    employee as employee,
)
from tests.test_application.test_xiaox_employee_entry import (
    runtime_boundary as runtime_boundary,
)
from tests.test_application.test_xiaox_gateway import setup_gateway as setup_gateway

SCHEMA = "a" * 64


def delegation(actor, *, context_keys=None, actions=None):
    store, root, grant = make_binding(
        actor,
        history=[{"role": "user", "content": "excluded root history"}],
        attachments=[{"name": "excluded root attachment"}],
        task_facts={"inventory": 7},
    )
    actions = ["employee.execute", "inventory.read"] if actions is None else actions
    generation = grant.binding.metadata["generation"]
    store.revise_hierarchy(
        root.run_id,
        {
            "expected_version": 0,
            "reason": "仅委派必要查询，逐层收窄权限和上下文",
            "nodes": [
                {
                    "node_id": "delegated",
                    "goal": "让员工查询当前库存",
                    "kind": "atomic",
                    "covers": ["original"],
                    "capability": {
                        "tool_id": "employee",
                        "action": "execute",
                        "schema_digest": SCHEMA,
                    },
                    "allowed_actions": actions,
                    "context_keys": context_keys,
                }
            ],
        },
        generation=generation,
    )
    params = {"employee_id": "clerk", "task": "查询当前库存"}
    call, created = store.claim_call(
        root.run_id,
        "delegate",
        tool_id="employee",
        action="execute",
        params=params,
        read_only=False,
        generation=generation,
        goal_node_id="delegated",
        schema_digest=SCHEMA,
    )
    assert created
    child = AgentOrchestrator(repository=store.repository).start_run_from_plan(
        user_id=root.user_id,
        message="执行已登记能力 employee.execute",
        plan=PlanGraph(
            plan_id=f"plan_{call['child_task_id']}",
            intent="employee.execute",
            nodes=[WorkflowNode("action", "employee", "execute", params=params)],
        ),
        runtime_context=XiaoxToolBridge._child_context(store.get(root.run_id), call),
        auto_execute=False,
    )
    assert len(child.steps) == 1
    store.record_call(root.run_id, "delegate", child_run_id=child.run_id)
    context = _employee_runtime_context(
        "clerk",
        {**child.metadata["runtime_context"], "run_id": child.run_id, "node_id": "action"},
        None,
    )
    return SimpleNamespace(
        store=store, root=root, grant=grant, call=call, child=child, context=context
    )


def test_actual_sql_action_scope_intersects_pack_and_preserves_original_gate(trusted_actor):
    state = delegation(trusted_actor())
    checked = []

    def gate(tool_id, action, params):
        checked.append((tool_id, action, params))
        return {"ok": params.get("warehouse") == "authorized"}

    actions, check, keys = narrow_hierarchy_actions(
        state.context,
        ["inventory.read", "inventory.write"],
        gate,
        repository=state.store.repository,
    )
    assert actions == ["inventory.read"] and keys is None
    assert check("inventory", "write", {})["ok"] is False
    assert checked == []
    assert check("inventory", "read", {"warehouse": "other"})["ok"] is False
    assert check("inventory", "read", {"warehouse": "authorized"})["ok"] is True
    assert len(checked) == 2


def test_reopen_inherits_from_original_call_not_model_supplied_flags(trusted_actor):
    actor = trusted_actor()
    state = delegation(actor, context_keys=["task_facts"])
    context = {
        **state.context,
        "narrowed_allowed_actions": ["inventory.write"],
        "context_keys": ["history", "attachments"],
        "goal_node_id": "invented",
    }
    actions, gate, keys = narrow_hierarchy_actions(
        context,
        None,
        None,
        repository=SQLAlchemyAgentRunRepository(session_factory=actor.factory),
    )
    assert actions == ["employee.execute", "inventory.read"]
    assert gate is None and keys == ["task_facts"]


@pytest.mark.parametrize("change", ["task", "action", "params"])
def test_changed_original_action_child_cannot_regain_pack_authority(trusted_actor, change):
    state = delegation(trusted_actor())
    child = state.store.repository.get(state.child.run_id)
    if change == "task":
        child.metadata["task_context"]["task_id"] = "different-task"
        from app.domain.task_lifecycle.adapters import LegacyTransitionError

        with pytest.raises(LegacyTransitionError, match="task identity"):
            state.store.repository.save(child)
        return
    else:
        child.metadata["plan"]["nodes"][0][change] = (
            "context" if change == "action" else {"employee_id": "other", "task": "other"}
        )
    state.store.repository.save(child)
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(state.context, None, None, repository=state.store.repository)
    assert error.value.code == "hierarchy_authority_changed"


def test_direct_hierarchy_parent_without_registered_action_is_rejected(trusted_actor):
    state = delegation(trusted_actor())
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(
            {**state.context, "parent_run_id": state.root.run_id},
            ["inventory.write"],
            None,
            repository=state.store.repository,
        )
    assert error.value.code == "hierarchy_authority_changed"


def test_deeper_original_parent_chain_retains_scope_and_checks_owner(trusted_actor):
    actor = trusted_actor()
    state = delegation(actor, context_keys=[])
    nested = AgentRun(user_id=str(actor.user_id), message="nested employee", status="running")
    nested.metadata["runtime_context"] = dict(state.context)
    state.store.repository.save(nested)
    context = {**state.context, "parent_run_id": nested.run_id}
    actions, _, keys = narrow_hierarchy_actions(
        context, ["inventory.read", "inventory.write"], None, repository=state.store.repository
    )
    assert actions == ["inventory.read"] and keys == []
    foreign = trusted_actor()
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(
            {**context, **foreign.context}, None, None, repository=state.store.repository
        )
    assert error.value.code == "owner_changed"


def test_gateway_new_and_resume_keep_narrowed_scope_and_optional_data(setup_gateway):
    boundary = setup_gateway
    state = delegation(boundary.actor, context_keys=["task_facts"])
    incoming = {
        **state.context,
        "history": ["reinjected context history"],
        "attachments": ["reinjected context attachment"],
    }
    gate = lambda *_args: {"ok": True}
    first = asyncio.run(
        boundary.invoke(
            runtime_context=incoming,
            completion_mode="auto",
            allowed_actions=["inventory.read", "inventory.write"],
            gate=gate,
            history=[{"role": "user", "content": "reinjected history"}],
            input_data={"attachments": ["reinjected input attachment"], "task_facts": {"n": 3}},
        )
    )
    assert first["exit_status"] == "waiting_user", first
    submitted = boundary.calls[-1]
    assert submitted["allowed_actions"] == ["inventory.read"]
    assert submitted["history"] is None
    assert submitted["input_data"] == {"task_facts": {"n": 3}}
    saved = boundary.repository.get(first["run_id"])
    assert "history" not in saved.metadata["runtime_context"]
    assert "attachments" not in saved.metadata["runtime_context"]
    assert saved.metadata["runtime_allowed_actions"] == ["inventory.read"]
    assert saved.metadata["_xiaox_history"] is None
    assert submitted["tool_bridge"].gate("inventory", "write", {})["ok"] is False
    resumed = asyncio.run(
        boundary.invoke(
            run_id=first["run_id"],
            runtime_context={**incoming, "turn_id": "resume-two", "parent_run_id": "fake"},
            completion_mode="auto",
            gate=gate,
            history=[{"role": "user", "content": "resume reinjection"}],
        )
    )
    assert resumed["exit_status"] == "waiting_user", resumed
    assert boundary.calls[-1]["allowed_actions"] == ["inventory.read"]
    assert boundary.calls[-1]["history"] is None


def test_restored_employee_gate_uses_sql_scope_without_losing_workspace_rules(
    trusted_actor, employee, tmp_path, monkeypatch
):
    from app.application.employee_runtime.agent import (
        _employee_gate_contract,
        restore_xiaox_employee_gate,
    )

    state = delegation(trusted_actor(), actions=["employee.execute", "excel_analysis.read"])
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: state.store.repository,
    )
    _, config = employee
    context = {
        **state.context,
        "workspace_root": str(tmp_path),
        "_employee_gate_contract": _employee_gate_contract({}, config, [_excel_read_tool()]),
    }
    actions, gate = restore_xiaox_employee_gate("clerk", context)
    assert actions == ["excel_analysis.read"]
    assert gate("excel_analysis", "read", {"file_path": "public/data.xlsx"})["ok"] is True
    assert gate("excel_analysis", "read", {"file_path": "secret/passwords.xlsx"})["ok"] is False
    assert gate("excel_analysis", "write", {"file_path": "public/data.xlsx"})["ok"] is False


def test_employee_cognition_does_not_reinject_excluded_memory_or_attachments(
    trusted_actor, employee, runtime_boundary, monkeypatch
):
    actor = trusted_actor()
    state = delegation(actor, context_keys=["task_facts"])
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: state.store.repository,
    )
    worker, _ = employee
    context = deepcopy(state.child.metadata["runtime_context"])
    context.update(run_id=state.child.run_id, node_id="action")
    result = worker.run(
        "查询当前库存",
        {"attachments": ["reinjected"], "history": ["reinjected"], "task_facts": {"n": 3}},
        user_id=actor.user_id,
        runtime_context=context,
    )
    assert result["success"] is True, result
    submitted = runtime_boundary[-1]
    assert "trusted memory context" not in submitted["system_prompt"]
    assert "attachments" not in submitted["input_data"]
    assert "history" not in submitted["input_data"]
    assert submitted["input_data"]["task_facts"] == {"n": 3}
    assert result["memory_used"] is False


def test_explicit_employee_continuation_cannot_bypass_the_original_scope(
    trusted_actor, employee, tmp_path, monkeypatch
):
    from app.application.employee_runtime import task_continuity

    actor = trusted_actor()
    state = delegation(actor, context_keys=[])
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: state.store.repository,
    )
    observed = []

    def continue_original(_employee, _task, payload, **kwargs):
        observed.append((payload, kwargs))
        return {"success": False, "error_code": "original_task_waiting"}

    monkeypatch.setattr(task_continuity, "maybe_continue_employee_task", continue_original)
    worker, _ = employee
    result = worker.run(
        "继续原任务",
        {"continuity_action": "resume", "attachments": ["excluded"]},
        user_id=actor.user_id,
        workspace_root=str(tmp_path),
        runtime_context={
            **state.child.metadata["runtime_context"],
            "run_id": state.child.run_id,
            "node_id": "action",
        },
    )
    assert result["error_code"] == "original_task_waiting"
    payload, submitted = observed[0]
    assert "attachments" not in payload
    assert submitted["runtime_context"]["employee_tool_allowlist"] == []
    assert submitted["gate"]("excel_analysis", "read", {"file_path": "public.xlsx"})["ok"] is False


@pytest.mark.parametrize(
    "selected,expected",
    [
        ([], []),
        (["memory_context"], ["memory_v2"]),
        (["knowledge_context"], ["dataset_rag"]),
        (["attachments"], ["conversation_upload_directory"]),
    ],
)
def test_goal_readmission_respects_each_sql_context_category(
    trusted_actor, monkeypatch, selected, expected
):
    from app.application.agent_runtime import conversation_attachments, goal_admission
    from app.infrastructure.xiaox.binding import XiaoxBinding

    state = delegation(trusted_actor(), context_keys=selected)
    run = AgentRun(user_id=state.root.user_id, message="仅解释当前库存")
    run.metadata.update(
        runtime_context={**state.context, "dataset_id": "inventory-knowledge"},
        _xiaox_history=None,
        xiaox_runtime={},
    )
    observed = []

    def recall(**_kwargs):
        observed.append("memory_v2")
        return "已确认的记忆"

    def directory(*_args):
        observed.append("conversation_upload_directory")
        return [{"name": "prior owned file"}]

    def knowledge(**_kwargs):
        observed.append("dataset_rag")
        return {"success": True, "chunks": [], "citations": []}

    monkeypatch.setattr(
        "app.domain.shared_services.user_memory_service.get_user_memory_service",
        lambda: SimpleNamespace(format_memory_v2_for_prompt=recall),
    )
    monkeypatch.setattr(
        "app.application.user_memory_vector_app_service.get_user_memory_rag_app_service",
        lambda: SimpleNamespace(query=lambda **_kwargs: {"hits": []}),
    )
    monkeypatch.setattr(conversation_attachments, "conversation_upload_directory", directory)
    monkeypatch.setattr(conversation_attachments, "conversation_upload_context", lambda *_: None)
    monkeypatch.setattr(
        "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
        lambda: SimpleNamespace(query=knowledge),
    )
    goal = goal_admission.prepare_runtime_goal(
        XiaoxBinding(run),
        repository=state.store.repository,
        history=[{"role": "user", "content": "excluded history"}],
    )
    assert observed == expected
    assert goal.contract["request"]["history"] == []
    run.metadata.update(runtime_goal_contract=goal.contract)
    observed.clear()
    assert (
        goal_admission.prepare_runtime_goal(
            XiaoxBinding(run), repository=state.store.repository
        ).contract
        == goal.contract
    )
    assert observed == []
