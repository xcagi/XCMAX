"""002 goal-tree evidence and 003 contracts share original SQL and native gates.

Only the external SDK and model provider are fixtures. These cases do not
qualify a live model or constitute production business acceptance.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_audit_scope import project_child_results
from app.application.agent_orchestrator.subtask_contracts import native_child_result_verified
from app.application.agent_orchestrator.task_context import task_context_of
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_runtime import gateway
from app.application.employee_runtime.orchestrator import EmployeeOrchestrator
from app.db.models.purchase_unit import PurchaseUnit
from app.domain.employee.collaboration_graph import CollaborationGraph
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_report_coverage,
)
from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot, revise_hierarchy
from app.domain.task_lifecycle.replanning import record_replanning_decision
from app.infrastructure.xiaox.binding import XiaoxBindingStore, prepare_xiaox_resume
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_xiaox_hierarchy_authority import delegation


def _assignment_parent(state, task, *, parent=None, required=None):
    context = copy.deepcopy(state.actor.context)
    if parent is not None:
        identity = task_context_of(parent)
        context.update(
            parent_run_id=parent.run_id,
            parent_task_id=identity["task_id"],
            root_run_id=identity["root_run_id"],
        )
    plan = EmployeeOrchestrator(CollaborationGraph()).build_plan(
        "lead",
        task,
        assignments=[
            {
                "task_id": "read",
                "employee_id": "clerk",
                "objective": task,
                "required_capabilities": required or ["business_db.read"],
            }
        ],
        runtime_context=context,
    )
    parent = AgentOrchestrator(repository=state.repository).start_run_from_plan(
        user_id=str(state.actor.user_id),
        message=task,
        plan=plan,
        runtime_context=context,
        auto_execute=False,
    )
    assert len(parent.steps) == 1, parent.error
    return parent


def _arguments(state, parent):
    return {
        "task": parent.message,
        "system_prompt": "通过原工具读取客户记录，再独立核验原目标。",
        "runtime_context": {
            **state.actor.context,
            "parent_run_id": parent.run_id,
            "run_id": parent.run_id,
            "node_id": parent.steps[0].node_id,
            "step_id": parent.steps[0].step_id,
            "employee_id": "clerk",
            "turn_id": "hierarchy-contract-child",
        },
        "allowed_actions": ["business_db.read", "business_db.write"],
        "completion_mode": "business",
        "settings": state.settings,
    }


def _customer(state, monkeypatch):
    name = "层级合同原客户"
    with state.actor.factory.begin() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
        db.add(
            PurchaseUnit(id=421, unit_name=name, tenant_id=state.actor.tenant_id, is_active=True)
        )
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", state.actor.factory
    )
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    state.reply = f"已查询{name}，原客户编号为421。"
    return name


@pytest.fixture
def hierarchical_native_child(dynamic_chat_runtime, local_tools, monkeypatch):
    state = dynamic_chat_runtime
    name = _customer(state, monkeypatch)
    parent = _assignment_parent(state, f"查询{name}的原始客户记录")

    def script(binding, _text):
        capability = state.bridge.invoke(
            state.token, "capability_describe", {"tool_id": "business_db", "action": "read"}
        )["capability"]
        identity = {key: capability[key] for key in ("tool_id", "action", "schema_digest")}
        state.bridge.invoke(
            state.token,
            "task_plan_revise",
            {
                "expected_version": 0,
                "reason": "将原客户查询绑定唯一业务动作",
                "nodes": [
                    {
                        "node_id": "original-read",
                        "goal": "读取原客户记录",
                        "kind": "atomic",
                        "covers": ["original"],
                        "capability": identity,
                    }
                ],
            },
        )
        arguments = {
            **identity,
            "goal_node_id": "original-read",
            "params": {"entity": "customers", "keyword": name},
        }
        for call_id in ("original-call", "same-effect-alias"):
            receipt = state.bridge.invoke(
                state.token, "execute_action", {**arguments, "call_id": call_id}
            )
            assert receipt["success"] is True and receipt["verified"] is True, receipt
            state.receipts.append(receipt)
        return state.reply

    state.script = script
    result = asyncio.run(gateway.run_runtime_task_async(**_arguments(state, parent)))
    assert result["ok"] is True and result["business_completed"] is True, result
    state.child = state.repository.get(result["run_id"])
    state.parent = state.repository.get(parent.run_id)
    calls = state.child.metadata["xiaox_runtime"]["calls"]
    assert set(calls) == {"original-call", "same-effect-alias"}
    assert len({call["child_run_id"] for call in calls.values()}) == 1
    operation = state.repository.get(next(iter(calls.values()))["child_run_id"])
    assert len(operation.tool_calls) == 1
    assert operation.tool_calls[0].output["data"][0]["id"] == 421
    original, alias = state.receipts
    assert {
        key: value for key, value in original.items() if key not in {"feedback", "complexity"}
    } == {key: value for key, value in alias.items() if key not in {"feedback", "complexity"}}
    assert original["feedback"]["call_id"] == "original-call"
    assert alias["feedback"] == {**original["feedback"], "call_id": "same-effect-alias"}
    if "complexity" in original:
        assert (
            original["complexity"]["observation_digest"]
            != alias["complexity"]["observation_digest"]
        )
        assert alias["complexity"] == {
            **original["complexity"],
            "observation_digest": alias["complexity"]["observation_digest"],
        }
    state.operation = operation

    def forbidden(*_args, **_kwargs):
        pytest.fail("hierarchy receipt readback replayed original execution or model review")

    monkeypatch.setattr(AgentToolExecutor, "execute", forbidden)
    monkeypatch.setattr(
        "app.application.agent_runtime.goal_verifier.verify_runtime_goal", forbidden
    )
    return state


def test_native_assignment_reads_exact_hierarchy_call_aliases_without_reexecution(
    hierarchical_native_child,
):
    state = hierarchical_native_child
    before = {
        run.run_id: state.repository.get(run.run_id).to_dict()
        for run in (state.parent, state.child, state.operation)
    }
    assert native_child_result_verified(state.child, state.repository.get) is True
    report = state.child.metadata["runtime_goal_verification"]
    snapshot = hierarchy_snapshot(
        state.child.metadata["runtime_hierarchy"], state.child.metadata["xiaox_runtime"]["calls"]
    )
    assert report["hierarchy_digest"] == snapshot["hierarchy_digest"]
    assert project_child_results(state.parent, state.repository.get)[state.child.run_id]["success"]
    assert before == {identity: state.repository.get(identity).to_dict() for identity in before}
    assert len(state.transports) == len(state.model_requests) == 1


def test_native_assignment_rejects_old_valid_review_after_original_tree_revision(
    hierarchical_native_child,
):
    state = hierarchical_native_child
    previous = state.repository.get(state.child.run_id)
    changed = copy.deepcopy(previous)
    plan = previous.metadata["runtime_hierarchy"]
    proposal = {
        "expected_version": plan["version"],
        "parent_node_id": "root",
        "reason": "原目标增加尚未完成的独立核对分支",
        "nodes": [
            *plan["revisions"][0]["proposal"]["nodes"],
            {
                "node_id": "remaining",
                "goal": "核对原客户交付的剩余条件",
                "kind": "composite",
                "covers": ["original"],
            },
        ],
    }
    revised = revise_hierarchy(
        plan,
        proposal,
        original_goal=changed.message,
        calls=changed.metadata["xiaox_runtime"]["calls"],
        allowed_actions=changed.metadata["xiaox_runtime"]["allowed_actions"],
        budget_units=changed.metadata.get("ai_cost_budget_units"),
    )
    changed.metadata["runtime_hierarchy"] = revised
    event = changed.add_event(
        "runtime.hierarchy.revised",
        data={
            "version": revised["version"],
            "proposal": revised["revisions"][-1]["proposal"],
            "previous_digest": canonical_digest(plan),
            "plan_digest": canonical_digest(revised),
        },
    )
    record_replanning_decision(changed, plan, revised, event.data["proposal"], event)
    # The live SQL fence rejects activation without the original migration.
    with pytest.raises(ValueError, match="original migration"):
        state.repository.save_if_unchanged(changed, previous)
    assert state.repository.get(changed.run_id).to_dict() == previous.to_dict()
    current = changed

    def read_child(run_id):
        return current if run_id == current.run_id else state.repository.get(run_id)

    assert (
        current.metadata["runtime_goal_verification"]
        == previous.metadata["runtime_goal_verification"]
    )
    assert current.metadata["runtime_goal_verification"]["accepted"] is True
    assert current.metadata["subtask_contract"] == previous.metadata["subtask_contract"]
    assert (
        goal_report_coverage(
            current.metadata["runtime_goal_contract"],
            [
                {"call_id": call_id, **call}
                for call_id, call in current.metadata["xiaox_runtime"]["calls"].items()
            ],
            current.final_output["xiaox_result"]["output"],
            goal_answers(current),
            current.metadata["runtime_goal_verification"],
        )["completed"]
        is True
    )
    assert native_child_result_verified(current, read_child) is False
    assert project_child_results(state.parent, read_child)[current.run_id]["success"] is False
    assert len(state.transports) == len(state.model_requests) == 1


@pytest.mark.parametrize("staged", [False, True], ids=["initial", "original-resume"])
def test_hierarchy_and_assignment_required_capabilities_intersect_before_native_grant(
    dynamic_chat_runtime, local_tools, monkeypatch, staged
):
    state = dynamic_chat_runtime
    name = _customer(state, monkeypatch)
    delegated = delegation(
        state.actor, actions=["employee.execute", "business_db.read", "products.query"]
    )
    parent = _assignment_parent(state, f"查询{name}的原始客户记录", parent=delegated.child)
    args = _arguments(state, parent)
    args["allowed_actions"].append("products.query")
    state.actions = [
        {
            "tool_id": "business_db",
            "action": "read",
            "call_id": "delegated-original-read",
            "params": {"entity": "customers", "keyword": name},
        }
    ]
    if staged:
        paused = asyncio.run(gateway.run_runtime_task_async(**args, start_paused=True))
        assert paused["exit_status"] == "paused", paused
        command = state.repository.request_task_control(
            paused["run_id"], "resume", requested_by=str(state.actor.user_id)
        )
        XiaoxBindingStore(state.repository).update(
            paused["run_id"],
            lambda run, _metadata: prepare_xiaox_resume(
                run, requested_by=run.user_id, command_id=command.command_id
            ),
        )
        state.repository.mark_task_control(command.command_id, "applied")
        args["run_id"] = paused["run_id"]
        args["runtime_context"]["turn_id"] = "hierarchy-contract-resume"
    result = asyncio.run(gateway.run_runtime_task_async(**args))
    assert result["ok"] is True and result["business_completed"] is True, result
    child = state.repository.get(result["run_id"])
    assert child.metadata["runtime_allowed_actions"] == ["business_db.read", "products.query"]
    assert child.metadata["xiaox_runtime"]["allowed_actions"] == ["business_db.read"]
    assert child.metadata["subtask_contract"]["required_capabilities"] == ["business_db.read"]
    assert child.metadata["subtask_contract"]["allowed_actions"] == ["business_db.read"]
    assert native_child_result_verified(child, state.repository.get) is True


@pytest.mark.parametrize("missing", ["catalogue", "required"])
def test_ancestor_authority_cannot_replace_missing_employee_capabilities(
    dynamic_chat_runtime, missing
):
    state = dynamic_chat_runtime
    delegated = delegation(state.actor, actions=["employee.execute", "business_db.read"])
    parent = _assignment_parent(
        state,
        "核对原业务记录",
        parent=delegated.child,
        required=["business_db.write"] if missing == "required" else ["business_db.read"],
    )
    args = _arguments(state, parent)
    if missing == "catalogue":
        args.pop("allowed_actions")
        args["runtime_context"]["runtime_employee_catalogue_bound"] = True
    original_links = copy.deepcopy(parent.metadata.get("child_results") or {})
    result = asyncio.run(gateway.run_runtime_task_async(**args))
    assert result["ok"] is False, result
    assert not state.transports and not state.model_requests
    assert state.repository.get(result["run_id"]) is None
    assert (
        state.repository.get(parent.run_id).metadata.get("child_results") or {}
    ) == original_links
    assert result["error_code"] == (
        "subtask_capabilities_unbound" if missing == "catalogue" else "subtask_capability_missing"
    )
