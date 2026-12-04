"""Forward repair keeps original failed SQL evidence and creates only proved safe work."""

from __future__ import annotations

import copy
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.xiaox_goal_review import goal as reviewed_goal
from tests.fixtures.xiaox_goal_review import response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_agent_user_decision_pause import _approve_and_execute
from tests.test_application.test_xiaox_tools import _make_bridge
from tests.test_application.test_xiaox_tools import trusted_actor as trusted_actor

_WRITE_GOAL = "登记客户"
_READBACK_GOAL = "从业务库读取登记结果"


@pytest.fixture
def repair_state(trusted_actor, local_tools, monkeypatch, tmp_path):
    from sqlalchemy import select

    from app.application.agent_orchestrator.approval_consumption_repository import (
        SQLAlchemyApprovalConsumptionRepository,
    )
    from app.application.facades.tools_facade import execute_registered_workflow_tool
    from app.db.models.purchase_unit import PurchaseUnit
    from app.infrastructure.tenant_scope import tenant_scope
    from app.utils.resilience import rate_limiter

    state = _make_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        kind="read",
        customer_names=(),
        message=f"{_WRITE_GOAL}，并{_READBACK_GOAL}。",
        requirements=[
            {"source_id": "request", "source": source, "kind": kind, "acceptance": source}
            for source, kind in ((_WRITE_GOAL, "write"), (_READBACK_GOAL, "read"))
        ],
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.approval_grant._consumption_repository",
        lambda: SQLAlchemyApprovalConsumptionRepository(state.actor.factory),
    )
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "repair-idempotency.sqlite"))
    endpoint = "agent-tool:customers.create"

    def window(*, exhausted=False):
        limiter = rate_limiter._InMemoryRateLimiter(max_requests=120)
        monkeypatch.setitem(rate_limiter._rate_limiters, endpoint, limiter)
        for _ in range(120 if exhausted else 0):
            assert rate_limiter.check_rate_limit(str(state.actor.tenant_id), endpoint)["allowed"]

    def names():
        with tenant_scope(state.actor.tenant_id), state.actor.factory() as db:
            return list(
                db.scalars(
                    select(PurchaseUnit.unit_name).where(
                        PurchaseUnit.tenant_id == state.actor.tenant_id
                    )
                )
            )

    state.window, state.names = window, names
    state.mode, state.dispatched = "normal", []
    state.started, state.release = Event(), Event()
    state.params = {"unit_name": "original-forward-repair-customer"}

    def dispatch(tool, action, params):
        if (tool, action) == ("customers", "create"):
            state.dispatched.append(copy.deepcopy(params))
            if state.mode == "running":
                state.started.set()
                assert state.release.wait(10), "test did not release the original dispatched write"
        result = execute_registered_workflow_tool(tool, action, params)
        if (tool, action, state.mode) == ("customers", "create", "unknown"):
            assert result["success"] is True, result
            # The actual source committed. Lose only the adapter response to
            # prove a cached no-effect assertion cannot authorize another write.
            return {
                "success": False,
                "error_code": "fixture_response_lost_after_commit",
                "execution": {"outcome": "unknown", "committed": False},
            }
        return result

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    window()
    capabilities = {}
    for action in ("create", "query"):
        row = state.bridge.invoke(
            state.grant.mcp_token,
            "capability_describe",
            {"tool_id": "customers", "action": action},
        )["capability"]
        capabilities[action] = {key: row[key] for key in ("tool_id", "action", "schema_digest")}
    state.capabilities = capabilities
    state.nodes = [
        {
            "node_id": "write",
            "goal": _WRITE_GOAL,
            "kind": "atomic",
            "covers": ["original"],
            "capability": capabilities["create"],
        },
        {
            "node_id": "readback",
            "goal": _READBACK_GOAL,
            "kind": "atomic",
            "covers": ["original"],
            "capability": capabilities["query"],
            "depends_on": ["write"],
        },
    ]
    state.bridge.invoke(
        state.grant.mcp_token,
        "task_plan_revise",
        {
            "expected_version": 0,
            "parent_node_id": "root",
            "reason": "登记客户后读取实际业务结果",
            "nodes": state.nodes,
        },
    )
    try:
        yield state
    finally:
        state.release.set()


def _execute(state, node_id, call_id, *, action="create", params=None):
    return state.bridge.invoke(
        state.grant.mcp_token,
        "execute_action",
        {
            **state.capabilities[action],
            "goal_node_id": node_id,
            "call_id": call_id,
            "params": copy.deepcopy(state.params if params is None else params),
        },
    )


def _approved_write(
    state, node_id="write", call_id="original-write", *, params=None, read_receipt=True
):
    pending = _execute(state, node_id, call_id, params=params)
    assert pending["pending_approval"] is True
    _approve_and_execute(
        state.bridge.orchestrator, state.store.repository.get(pending["run_id"]), state.actor
    )
    if read_receipt:
        return state.bridge.invoke(state.grant.mcp_token, "task_evidence", {"call_id": call_id})
    return pending


def _replacement(state):
    return {
        "expected_version": 1,
        "parent_node_id": "root",
        "reason": "原登记被宿主拒绝且未执行，保留失败后以新审批尝试完成剩余目标",
        "nodes": [
            *copy.deepcopy(state.nodes),
            {
                **copy.deepcopy(state.nodes[0]),
                "node_id": "repair",
                "goal": "在可执行条件恢复后登记同一客户",
            },
        ],
        "replacements": {"write": "repair"},
    }


def test_proved_no_effect_repair_preserves_original_attempt_and_runs_remaining_dependency(
    repair_state,
    request,
):
    state = repair_state
    state.window(exhausted=True)
    failed = _approved_write(state)
    assert failed["status"] == "failed" and failed["verified"] is False
    assert failed["execution"] == {
        "outcome": "not_executed",
        "committed": False,
    }
    assert failed["definitive_failure"] is True
    assert state.dispatched == [] and state.names() == []
    original = state.store.get(state.run.run_id)
    old_call = copy.deepcopy(original.metadata["calls"]["original-write"])
    old_child = state.store.repository.get(failed["run_id"]).to_dict()
    goal = copy.deepcopy(original.run.metadata["runtime_goal_contract"])
    state.window()

    planned = state.bridge.invoke(state.grant.mcp_token, "task_plan_revise", _replacement(state))

    assert planned["planning_only"] is True and planned["verified"] is False
    assert planned["hierarchy"]["nodes"]["write"]["state"] == "failed"
    assert planned["hierarchy"]["execution_dependencies"]["readback"] == ["repair"]
    with pytest.raises(XiaoxBindingError) as blocked:
        _execute(
            state,
            "readback",
            "too-early",
            action="query",
            params={"keyword": state.params["unit_name"]},
        )
    assert blocked.value.code == "hierarchy_dependency_pending"

    repaired = _approved_write(state, "repair", "replacement-write")
    assert repaired["status"] == "completed" and repaired["verified"] is True
    assert state.names() == [state.params["unit_name"]]
    current = state.store.get(state.run.run_id)
    replacement = current.metadata["calls"]["replacement-write"]
    assert replacement["fingerprint"] == old_call["fingerprint"]
    assert replacement["child_task_id"] != old_call["child_task_id"]
    assert repaired["run_id"] != failed["run_id"]
    assert current.metadata["calls"]["original-write"] == old_call
    assert state.store.repository.get(failed["run_id"]).to_dict() == old_child
    replay = _execute(state, "repair", "replacement-write")
    assert replay["run_id"] == repaired["run_id"] and replay["verified"] is True
    assert len(state.dispatched) == 1

    readback = _execute(
        state,
        "readback",
        "remaining-readback",
        action="query",
        params={"keyword": state.params["unit_name"]},
    )
    assert readback["status"] == "completed" and readback["verified"] is True
    final = state.bridge.invoke(state.grant.mcp_token, "task_plan_read", {})
    parent = state.store.get(state.run.run_id)
    assert final["hierarchy"]["nodes"]["write"]["state"] == "failed"
    assert final["hierarchy"]["nodes"]["repair"]["state"] == "verified"
    assert final["hierarchy"]["nodes"]["readback"]["state"] == "verified"
    assert final["hierarchy"]["all_business_verified"] is True
    assert final["hierarchy"]["original_goal_verification_required"] is True
    assert final["verified"] is False and parent.run.status != "completed"
    assert not parent.run.metadata.get("runtime_goal_verification")
    assert parent.run.metadata["runtime_goal_contract"] == goal
    assert parent.metadata["calls"]["original-write"] == old_call
    assert state.store.repository.get(failed["run_id"]).to_dict() == old_child
    assert len(state.dispatched) == 1 and state.names() == [state.params["unit_name"]]

    from app.domain.task_lifecycle.agent_runtime_contract import (
        goal_answers,
        goal_evidence_snapshot,
    )
    from app.domain.task_lifecycle.agent_runtime_results import (
        base_runtime_result,
        classification_metadata,
        classify_runtime_result,
    )

    output = "客户已登记，并已从业务库读取登记结果。"
    rows = state.store.receipt_snapshot(state.run.run_id)
    snapshot = goal_evidence_snapshot(goal, rows, output, goal_answers(parent.run))
    assert snapshot["conflicts"] == []
    assert {row["evidence_id"] for row in snapshot["evidence"]} == {
        failed["run_id"],
        repaired["run_id"],
        readback["run_id"],
    }

    def classify(report=None):
        result = base_runtime_result(state.run.run_id)
        result["output"] = output
        metadata = {**classification_metadata(parent.run), "goal_verification": report}
        status = classify_runtime_result(result, rows, metadata, "business", "completed")
        return status, result

    assert classify()[1]["business_completed"] is False
    # Load the existing controlled external-review fixture only after all real
    # SQL actions. Its no-execution guard then also prevents verifier-side tools.
    external = request.getfixturevalue("verifier")
    state.store.update(
        state.run.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 30)
    )
    parent = state.store.get(state.run.run_id)
    external.run, external.rows, external.output = parent.run, rows, output
    write_goal = reviewed_goal(
        _WRITE_GOAL, goal_id="write", kind="write", evidence_ids=[repaired["run_id"]]
    )
    read_goal = reviewed_goal(
        _READBACK_GOAL, goal_id="readback", kind="read", evidence_ids=[readback["run_id"]]
    )
    external.replies = [
        response(review(write_goal, {**read_goal, "status": "unmet", "evidence_ids": []})),
        response(review(write_goal, read_goal)),
    ]
    incomplete = external.verify()
    assert incomplete["accepted"] is False
    assert classify(incomplete)[1]["business_completed"] is False
    complete = external.verify()
    assert complete["accepted"] is True and complete["status"] == "verified"
    assert len(external.requests) == 2 and external.replies == []
    status, result = classify(complete)
    assert status == "completed" and result["business_completed"] is True
    assert complete["hierarchy_digest"] == final["hierarchy"]["hierarchy_digest"]
    # Verification and classification inspect the root; only its original
    # runtime finalizer may publish a durable completion transition.
    assert state.store.get(state.run.run_id).run.status != "completed"
    assert state.store.repository.get(failed["run_id"]).to_dict() == old_child
    assert len(state.dispatched) == 1 and state.names() == [state.params["unit_name"]]


@pytest.mark.parametrize("actual_state", ["running", "unknown", "completed"])
def test_forged_cached_no_effect_receipt_cannot_replace_original_sql_action(
    repair_state, actual_state
):
    state = repair_state
    pending = _execute(state, "write", "original-write")
    assert pending["pending_approval"] is True
    state.mode = actual_state
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = None
        try:
            if actual_state == "running":
                future = pool.submit(
                    _approve_and_execute,
                    state.bridge.orchestrator,
                    state.store.repository.get(pending["run_id"]),
                    state.actor,
                )
                assert state.started.wait(5)
                assert state.store.repository.get(pending["run_id"]).status == "running"
                assert state.names() == []
            else:
                _approve_and_execute(
                    state.bridge.orchestrator,
                    state.store.repository.get(pending["run_id"]),
                    state.actor,
                )
                assert state.names() == [state.params["unit_name"]]

            def forge(_run, metadata):
                call = metadata["calls"]["original-write"]
                call.update(
                    state="failed",
                    receipt={
                        "task_id": call["child_task_id"],
                        "run_id": call["child_run_id"],
                        "status": "failed",
                        "success": False,
                        "verified": False,
                        "definitive_failure": True,
                        "execution": {
                            "outcome": "not_executed",
                            "committed": False,
                            "effect": "none",
                        },
                    },
                )

            state.store.update(state.run.run_id, forge)
            before = state.store.get(state.run.run_id)
            with pytest.raises(XiaoxBindingError) as refused:
                state.store.revise_hierarchy(
                    state.run.run_id,
                    _replacement(state),
                    generation=state.grant.binding.metadata["generation"],
                )
            assert refused.value.code == "migration_receipt_changed"
            with pytest.raises(XiaoxBindingError) as live_refused:
                state.bridge.invoke(state.grant.mcp_token, "task_plan_revise", _replacement(state))
            assert live_refused.value.code == (
                "reconciliation_required"
                if actual_state == "unknown"
                else "hierarchy_replacement_unsafe"
            )
            current = state.store.get(state.run.run_id)
            assert (
                current.run.metadata["runtime_hierarchy"]
                == before.run.metadata["runtime_hierarchy"]
            )
            assert set(current.metadata["calls"]) == {"original-write"}
            assert len(state.store.repository.list_recent()) == 2
            assert len(state.dispatched) == 1
        finally:
            state.release.set()
        if future is not None:
            future.result(timeout=10)

    assert len(state.dispatched) == 1 and state.names() == [state.params["unit_name"]]
    receipt = state.store.receipt_snapshot(state.run.run_id)[0]["receipt"]
    assert receipt["status"] == ("unknown" if actual_state == "unknown" else "completed")
    assert receipt.get("definitive_failure") is not True


def test_repair_lineage_cannot_repeat_an_unrelated_successful_write(repair_state):
    state = repair_state
    state.nodes.append(
        {
            **copy.deepcopy(state.nodes[0]),
            "node_id": "already-complete",
            "goal": "登记另一个已授权客户",
        }
    )
    state.bridge.invoke(
        state.grant.mcp_token,
        "task_plan_revise",
        {
            "expected_version": 1,
            "parent_node_id": "root",
            "reason": "保留原工作并列明另一项已授权登记",
            "nodes": state.nodes,
        },
    )
    state.window(exhausted=True)
    failed = _approved_write(state)
    assert failed["definitive_failure"] is True and state.names() == []
    state.window()
    other_params = {"unit_name": "already-created-independent-customer"}
    completed = _approved_write(state, "already-complete", "unrelated-success", params=other_params)
    assert completed["verified"] is True and state.names() == [other_params["unit_name"]]
    state.bridge.invoke(
        state.grant.mcp_token,
        "task_plan_revise",
        {**_replacement(state), "expected_version": 2},
    )
    before = state.store.get(state.run.run_id)
    before_children = {row.run_id for row in state.store.repository.list_recent()}
    successful_child = state.store.repository.get(completed["run_id"]).to_dict()

    with pytest.raises(XiaoxBindingError) as conflict:
        _execute(state, "repair", "repair-stealing-success", params=other_params)

    assert conflict.value.code == "hierarchy_call_conflict"
    current = state.store.get(state.run.run_id)
    assert current.metadata["calls"] == before.metadata["calls"]
    assert {row.run_id for row in state.store.repository.list_recent()} == before_children
    assert state.store.repository.get(completed["run_id"]).to_dict() == successful_child
    assert state.names() == [other_params["unit_name"]]
    assert len(state.dispatched) == 1
