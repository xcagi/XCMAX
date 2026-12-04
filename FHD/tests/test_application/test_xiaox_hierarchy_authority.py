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
from tests.application.test_employee_runtime_scheduler import canonical_cron as canonical_cron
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


@pytest.fixture
def cron_ancestor(canonical_cron, monkeypatch, local_tools):
    case = canonical_cron
    observed = {}

    def original_action(*args, runtime_context, **kwargs):
        observed["context"] = _employee_runtime_context("daily-orchestrator", runtime_context, None)
        return {
            "success": False,
            "error": "synthetic no-effect fixture",
            "execution": {"outcome": "not_executed", "committed": False},
        }

    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", original_action
    )
    initial = case.invoke()["result"]
    case.queue.resolve_approval(initial["run_id"], "approve", str(case.actor.user_id))
    AgentOrchestrator(repository=case.repository).continue_run(
        initial["run_id"], approved_by=str(case.actor.user_id), runtime_context=case.actor.context
    )
    assert observed
    original = case.repository.get(initial["run_id"])
    assert original.metadata.get("checkpoint")
    return SimpleNamespace(case=case, run=original, context=observed["context"])


def test_original_sql_cron_identity_is_not_an_unversioned_chat(cron_ancestor):
    from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error

    state = cron_ancestor
    assert continuation_conversation_error(state.run, state.run.metadata["runtime_context"]) == ""
    original_gate = lambda *_args: {"ok": True}
    actions, gate, keys = narrow_hierarchy_actions(
        state.context, ["inventory.read"], original_gate, repository=state.case.repository
    )
    assert actions == ["inventory.read"] and keys is None
    assert gate("inventory", "read", {}) == {"ok": True}
    assert gate("inventory", "write", {})["ok"] is False


@pytest.mark.parametrize(
    "damage",
    [
        "revision",
        "chat_identity",
        "source",
        "fingerprint",
        "node",
        "occurrence",
        "history",
        "incoming_history",
    ],
)
def test_cron_identity_proof_cannot_disable_real_chat_or_changed_sql_checks(cron_ancestor, damage):
    state = cron_ancestor
    original = deepcopy(state.run)
    context = deepcopy(state.context)
    saved = original.metadata["runtime_context"]
    if damage == "revision":
        saved["_conversation_revision"] = context["_conversation_revision"] = 0
    elif damage == "chat_identity":
        for field in ("session_id", "conversation_id"):
            saved[field] = context[field] = "real-unversioned-chat"
    elif damage == "source":
        original.metadata["plan"]["metadata"]["source"] = "untrusted-cron"
    elif damage == "fingerprint":
        original.metadata["task_request_fingerprint"] = "changed"
    elif damage == "node":
        original.metadata["plan"]["nodes"][0]["params"]["task"] = "changed"
    elif damage == "occurrence":
        original.metadata["cron_occurrence"]["employee_id"] = "other-employee"
    elif damage == "history":
        saved["history"] = [{"role": "user", "content": "chat history needs its original revision"}]
    else:
        context["history"] = [
            {"role": "user", "content": "incoming chat history needs its revision"}
        ]
    repository = SimpleNamespace(get=lambda run_id: original if run_id == original.run_id else None)
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(context, None, None, repository=repository)
    assert error.value.code == "conversation_changed"


@pytest.mark.parametrize("field", ["session_id", "conversation_id", "workspace_id"])
def test_original_cron_still_requires_exact_incoming_identity(cron_ancestor, field):
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(
            {**cron_ancestor.context, field: "borrowed-scope"},
            None,
            None,
            repository=cron_ancestor.case.repository,
        )
    assert error.value.code == "owner_changed"


def test_retired_continuity_rejection_does_not_open_parent_or_historical_data(
    tmp_path, monkeypatch
):
    from app.application.employee_runtime.agent import EmployeeAgent
    from app.application.employee_runtime.task_continuity import (
        continuity_command,
        retired_continuity_command,
    )

    def forbidden(*_args, **_kwargs):
        pytest.fail("retired commands must only return their original pure rejection")

    monkeypatch.setattr(
        "app.infrastructure.xiaox.hierarchy_tools.narrow_hierarchy_actions", forbidden
    )
    monkeypatch.setattr(
        "app.application.employee_runtime.task_continuity.TaskContinuityRuntime._read", forbidden
    )
    payload = {"continuity_action": "resume", "task_id": "task_retired"}
    result = EmployeeAgent("clerk").run(
        "resume old task",
        payload,
        workspace_root=str(tmp_path),
        runtime_context={"parent_run_id": "unavailable"},
    )
    command = continuity_command("resume old task", payload)
    assert command is not None
    assert result == retired_continuity_command(command)
    assert result["success"] is False and result["requires_reconciliation"] is True
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"continuity_action": "resume", "agent_run_id": "run_forged"},
        {"continuity_action": "read", "task_id": "task_retired"},
        {"continuity_action": "start", "steps": []},
        {},
    ],
)
def test_active_continuity_and_reads_cannot_skip_hierarchy_authority(
    trusted_actor, tmp_path, monkeypatch, payload
):
    from app.application.employee_runtime.agent import EmployeeAgent

    state = delegation(trusted_actor())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: state.store.repository,
    )
    checked = []

    def observe(*args, **kwargs):
        try:
            return narrow_hierarchy_actions(*args, **kwargs)
        except XiaoxBindingError as error:
            checked.append(error.code)
            raise

    monkeypatch.setattr(
        "app.infrastructure.xiaox.hierarchy_tools.narrow_hierarchy_actions", observe
    )
    context = {**state.context, "run_id": "missing-original-sql-run", "node_id": "action"}
    result = EmployeeAgent("clerk").run(
        "explicit request", payload, workspace_root=str(workspace), runtime_context=context
    )
    assert result["success"] is False
    assert checked == ["parent_missing"]
    assert list(workspace.iterdir()) == []


def delegation(actor, *, context_keys=None, actions=None, unified_task=False, root_context=None):
    store, root, grant = make_binding(
        actor,
        **{
            "history": []
            if unified_task
            else [{"role": "user", "content": "excluded root history"}],
            "attachments": [{"name": "excluded root attachment"}],
            "task_facts": {"inventory": 7},
            **(root_context or {}),
        },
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
    orchestrator = AgentOrchestrator(repository=store.repository)
    runtime_context = XiaoxToolBridge._child_context(store.get(root.run_id), call)
    if unified_task:
        from app.application.agent_orchestrator.unified_task import create_unified_task

        child = create_unified_task(
            orchestrator=orchestrator,
            user_id=root.user_id,
            task_id=call["child_task_id"],
            title="员工库存查询",
            message="执行已登记能力 employee.execute",
            tool_id="employee",
            action="execute",
            params=params,
            runtime_context=runtime_context,
        ).run
    else:
        child = orchestrator.start_run_from_plan(
            user_id=root.user_id,
            message="执行已登记能力 employee.execute",
            plan=PlanGraph(
                plan_id=f"plan_{call['child_task_id']}",
                intent="employee.execute",
                nodes=[WorkflowNode("action", "employee", "execute", params=params)],
            ),
            runtime_context=runtime_context,
            auto_execute=False,
        )
    assert len(child.steps) == 1
    store.record_call(root.run_id, "delegate", child_run_id=child.run_id)
    context = _employee_runtime_context(
        "clerk",
        {
            **child.metadata["runtime_context"],
            "run_id": child.run_id,
            "node_id": child.steps[0].node_id,
        },
        None,
    )
    return SimpleNamespace(
        store=store, root=root, grant=grant, call=call, child=child, context=context
    )


@pytest.mark.parametrize("root_context", [{}, {"workspace_id": "original-workspace"}])
def test_unified_task_generated_workspace_preserves_original_ancestor_authority(
    trusted_actor, root_context
):
    state = delegation(trusted_actor(), unified_task=True, root_context=root_context)
    before_context = deepcopy(state.context)
    before_root = state.store.repository.get(state.root.run_id).to_dict()
    before_child = state.store.repository.get(state.child.run_id).to_dict()
    assert state.context["conversation_id"] == state.call["child_task_id"]
    assert state.context["workspace_id"] == root_context.get(
        "workspace_id", state.call["child_task_id"]
    )
    actions, _, _ = narrow_hierarchy_actions(
        state.context,
        ["inventory.read", "inventory.write"],
        None,
        repository=state.store.repository,
    )
    assert actions == ["inventory.read"]
    assert state.context == before_context
    assert state.store.repository.get(state.root.run_id).to_dict() == before_root
    assert state.store.repository.get(state.child.run_id).to_dict() == before_child


@pytest.mark.parametrize("fault", [None, "session", "revision", "stored_revision"])
def test_generated_task_workspace_does_not_replace_real_conversation_authority(
    trusted_actor, fault
):
    from app.application.task_conversation_store import TaskConversationStore
    from app.db.models.ai import AIConversationSession
    from app.infrastructure.tenant_scope import tenant_scope

    actor = trusted_actor()
    conversation = "original-authorized-conversation"
    with tenant_scope(actor.tenant_id):
        TaskConversationStore().save_message(
            session_id=conversation, user_id=actor.user_id, role="user", content="Original turn"
        )
    chat = {
        "session_id": conversation,
        "conversation_id": conversation,
        "_conversation_revision": 0,
        "history": [{"role": "user", "content": "Original turn"}],
    }
    state = delegation(actor, unified_task=True, root_context=chat)
    incoming = deepcopy(state.context)
    assert incoming["workspace_id"] == state.call["child_task_id"]
    if fault == "session":
        incoming["session_id"] = "different-session"
    elif fault == "revision":
        incoming["_conversation_revision"] = 1
    elif fault == "stored_revision":
        with actor.factory.begin() as db:
            db.query(AIConversationSession).filter_by(session_id=conversation).one().revision = 1
    if fault:
        with pytest.raises(XiaoxBindingError) as denied:
            narrow_hierarchy_actions(incoming, None, None, repository=state.store.repository)
        assert denied.value.code == (
            "conversation_changed" if fault == "stored_revision" else "owner_changed"
        )
    else:
        actions, _, _ = narrow_hierarchy_actions(
            incoming, ["inventory.read", "inventory.write"], None, repository=state.store.repository
        )
        assert actions == ["inventory.read"]
        assert {key: incoming[key] for key in chat} == chat
        assert incoming == state.context


@pytest.mark.parametrize(
    "fault, code",
    [
        ("source", "owner_changed"),
        ("request", "owner_changed"),
        ("fingerprint", "owner_changed"),
        ("correlation", "owner_changed"),
        ("incoming_workspace", "owner_changed"),
        ("history", "conversation_changed"),
        ("session", "conversation_changed"),
        ("revision", "conversation_changed"),
    ],
)
def test_task_workspace_projection_cannot_hide_changed_original_scope(trusted_actor, fault, code):
    import json

    from app.db.models.agent import AgentRunRecord

    state = delegation(trusted_actor(), unified_task=True)
    child = state.store.repository.get(state.child.run_id)
    original = child.metadata["runtime_context"]
    incoming = deepcopy(state.context)
    if fault == "source":
        child.metadata["plan"]["metadata"]["source"] = "caller_claimed_source"
        incoming["source"] = "unified_task_api"
    elif fault == "request":
        incoming["task_request"] = child.metadata.pop("task_request")
    elif fault == "fingerprint":
        child.metadata["task_request_fingerprint"] = "not-the-original-request"
    elif fault == "correlation":
        original.update(conversation_id="different-task", workspace_id="different-task")
        incoming.update(conversation_id="different-task", workspace_id="different-task")
    elif fault == "incoming_workspace":
        incoming["workspace_id"] = "other-workspace"
    elif fault == "history":
        original["history"] = incoming["history"] = [
            {"role": "user", "content": "real prior context"}
        ]
    elif fault == "session":
        original["session_id"] = incoming["session_id"] = "real-conversation-session"
    else:
        original["_conversation_revision"] = incoming["_conversation_revision"] = 1
    # Exercise readback of contradictory stored evidence without weakening its
    # normal frozen-contract write guard to set up this fault.
    with state.store.repository.transaction() as db:
        db.get(AgentRunRecord, child.run_id).payload_json = json.dumps(child.to_dict())
    before = state.store.repository.get(child.run_id).to_dict()
    with pytest.raises(XiaoxBindingError) as denied:
        narrow_hierarchy_actions(incoming, None, None, repository=state.store.repository)
    assert denied.value.code == code
    assert state.store.repository.get(child.run_id).to_dict() == before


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


def test_canonical_child_workspace_defaults_preserve_hierarchy_scope(trusted_actor):
    state = delegation(trusted_actor(), context_keys=[], unified_task=True)
    assert (
        state.context["conversation_id"]
        == state.context["workspace_id"]
        == state.call["child_task_id"]
    )
    assert "conversation_id" not in state.root.metadata["runtime_context"]
    actions, _, keys = narrow_hierarchy_actions(
        state.context,
        ["inventory.read", "inventory.write"],
        None,
        repository=state.store.repository,
    )
    assert actions == ["inventory.read"] and keys == []


@pytest.mark.parametrize("field", ["conversation_id", "workspace_id"])
def test_canonical_child_workspace_defaults_do_not_accept_caller_scope_changes(
    trusted_actor, field
):
    state = delegation(trusted_actor(), unified_task=True)
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(
            {**state.context, field: "unrelated-scope"},
            None,
            None,
            repository=state.store.repository,
        )
    assert error.value.code == "owner_changed"


@pytest.mark.parametrize("field", ["conversation_id", "workspace_id"])
def test_canonical_child_defaults_cannot_override_a_real_parent_scope(trusted_actor, field):
    state = delegation(trusted_actor(), unified_task=True)
    parent = AgentRun(
        user_id=state.root.user_id, message="existing scoped parent", status="running"
    )
    parent.metadata["runtime_context"] = {
        **state.root.metadata["runtime_context"],
        field: "existing-parent-scope",
    }
    state.store.repository.save(parent)
    child = deepcopy(state.child)
    child.metadata["runtime_context"]["parent_run_id"] = parent.run_id
    # A read-only corruption fixture makes the real SQL child point at a
    # different scoped ancestor; neither persisted identity nor the gate changes.
    repository = SimpleNamespace(
        get=lambda run_id: child if run_id == child.run_id else state.store.repository.get(run_id)
    )
    with pytest.raises(XiaoxBindingError) as error:
        narrow_hierarchy_actions(state.context, None, None, repository=repository)
    assert error.value.code == "owner_changed"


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
    from app.application.agent_orchestrator.task_context import task_context_of

    actor = trusted_actor()
    state = delegation(actor, context_keys=[])
    nested = AgentRun(user_id=str(actor.user_id), message="nested employee", status="running")
    immediate = task_context_of(state.child)
    nested.metadata["runtime_context"] = {
        **state.context,
        "parent_task_id": immediate["task_id"],
        "root_run_id": immediate["root_run_id"],
    }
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
