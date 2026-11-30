"""Original parent/child registration breaks delegation waits without releasing locks."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.resource_claims import register_resource_child
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, ToolValidationResult
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from tests.application.test_dependency_resources import acquire, candidate, spec
from tests.application.test_dependency_resources import repositories as repositories
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_enterprise_verification_readback import cognition as cognition


def _wrapper(repo, *, enterprise=False):
    parent, call, _ = candidate(repo, "parent")
    step = parent.steps[0]
    step.tool_id = call.tool_id = "enterprise_cognition" if enterprise else "employee"
    step.action = call.action = "plan" if enterprise else "execute"
    step.params = call.params = {"employee_id": "nested", "task": "读取受托记录"}
    tool = ToolActionSpecV2(step.tool_id, step.action, risk="high", timeout_seconds=120)
    freeze_verification_contract(parent, step, call, tool, parent.metadata["runtime_context"])
    assert acquire(repo, parent, call, tool)["admitted"]
    return parent, call


def _context(parent, call, *, task_id):
    return {
        **copy.deepcopy(parent.metadata["runtime_context"]),
        "parent_run_id": parent.run_id,
        "parent_task_id": parent.metadata["task_context"]["task_id"],
        "task_id": task_id,
        "call_id": call.call_id,
        "step_id": call.step_id,
        "node_id": call.node_id,
        "input_sha256": canonical_hash(call.params),
    }


def _child(repo, parent, call, name, *, key=7, register=True, **scope):
    step = AgentStep(name, "resource_test", "write", params={"id": key}, status="running")
    child = AgentRun(parent.user_id, "受托执行", steps=[step], status="running")
    child.metadata.update(
        runtime_context={**_context(parent, call, task_id=child.run_id), **scope},
        task_context={"task_id": child.run_id},
    )
    repo.save(child)
    if register:
        register_resource_child(repo, child)
    child_call = ToolCall(
        step.step_id, name, step.tool_id, step.action, params=copy.deepcopy(step.params)
    )
    child.tool_calls.append(child_call)
    return child, child_call, spec()


def test_host_registered_children_inherit_only_parent_barrier_and_retain_sibling_conflicts(
    repositories,
):
    repo, fresh, _ = repositories
    parent, call = _wrapper(repo)
    original_claim = copy.deepcopy(call.metadata["resource_claim"])
    first = _child(repo, parent, call, "first")
    assert acquire(fresh(), *first)["admitted"]
    sibling = _child(repo, parent, call, "sibling")
    blocked = acquire(fresh(), *sibling)
    assert not blocked["admitted"] and blocked["blockers"][0]["run_id"] == first[0].run_id
    independent = _child(repo, parent, call, "different", key=8)
    assert acquire(fresh(), *independent)["admitted"]
    outsider = candidate(repo, "unrelated")
    assert any(row["run_id"] == parent.run_id for row in acquire(fresh(), *outsider)["blockers"])
    assert fresh().get(parent.run_id).tool_calls[0].metadata["resource_claim"] == original_claim


def test_context_parent_cannot_lend_an_unknown_claim_through_supplied_call_fields(repositories):
    repo, fresh, _ = repositories
    parent, call, _ = candidate(repo, "context")
    unscoped = ToolActionSpecV2(call.tool_id, call.action, risk="high")
    assert acquire(repo, parent, call, unscoped)["admitted"]
    parent.status, call.status = "completed", "failed"
    call.finished_at = datetime.now(UTC).isoformat()
    call.output = {"success": False, "outcome": "unknown"}
    bind_execution_receipt(call)
    repo.save(parent)
    # These asserted call/step/input fields cannot turn an ordinary predecessor
    # into a delegating action, even when its run advertises completion.
    child, child_call, tool = _child(repo, parent, call, "context-child")
    assert "resource_parent" not in fresh().get(child.run_id).metadata
    assert "resource_children" not in fresh().get(parent.run_id).tool_calls[0].metadata
    result = acquire(fresh(), child, child_call, tool)
    assert not result["admitted"]
    assert result["blockers"][0]["code"] == "resource_reconciliation_required"


def _verify_fixture_call(repo, run, call, monkeypatch, *, admission=False):
    """Bound synthetic verifier result; this is not a customer business acceptance."""
    step = next(step for step in run.steps if step.step_id == call.step_id)
    step.status = call.status = "completed"
    call.finished_at = datetime.now(UTC).isoformat()
    step.output = call.output = {
        "success": True,
        "execution_state": "pending" if admission else "completed",
        "data": {"id": 7},
    }
    bind_execution_receipt(call)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: {
            "status": "verified",
            "code": "synthetic_original_readback",
            "checks": [
                {
                    "check_id": "original_effect",
                    "status": "passed",
                    "source": "enterprise_authority" if admission else "synthetic_business_source",
                    "evidence": {
                        "call_id": call.call_id,
                        "admission_verified": admission,
                        "business_execution_verified": not admission,
                    },
                }
            ],
        },
    )
    assert verify_step_result(
        run=run, step=step, call=call, context=run.metadata["runtime_context"]
    )["accepted"]
    run.status = "blocked" if admission else "completed"
    repo.save(run)


def test_admission_parent_waits_for_every_registered_child_and_preserves_original_receipt(
    repositories, monkeypatch
):
    repo, fresh, _ = repositories
    parent, call = _wrapper(repo, enterprise=True)
    children = [_child(repo, parent, call, name) for name in ("first", "second")]
    _verify_fixture_call(repo, parent, call, monkeypatch, admission=True)
    original = copy.deepcopy(fresh().get(parent.run_id).tool_calls[0].to_dict())
    outsider = candidate(repo, "outsider")
    assert not acquire(fresh(), *outsider)["admitted"], "registration is not completion"
    for index, (child, child_call, tool) in enumerate(children):
        freeze_verification_contract(
            child, child.steps[0], child_call, tool, child.metadata["runtime_context"]
        )
        assert acquire(fresh(), child, child_call, tool)["admitted"]
        _verify_fixture_call(repo, child, child_call, monkeypatch)
        if index == 0:
            blocked = acquire(fresh(), *outsider)
            assert not blocked["admitted"] and any(
                item["run_id"] == parent.run_id for item in blocked["blockers"]
            ), "one accepted child cannot settle its waiting sibling"
    assert acquire(fresh(), *outsider)["admitted"]
    assert fresh().get(parent.run_id).tool_calls[0].to_dict() == original


@pytest.mark.parametrize(
    "blocked",
    [
        "pause",
        "cancel",
        "other_wait",
        "changed_report",
        "missing_reverse",
        "unknown",
        "command",
        "child",
    ],
)
def test_delegated_wait_never_bypasses_other_original_controls(repositories, monkeypatch, blocked):
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore

    repo, fresh, _ = repositories
    parent, call = _wrapper(repo, enterprise=True)
    child, _, _ = _child(repo, parent, call, "child")
    _verify_fixture_call(repo, parent, call, monkeypatch, admission=True)
    parent = fresh().get(parent.run_id)
    call = parent.tool_calls[0]
    parent.metadata["child_result_wait"] = {
        "calls": [
            {
                "call_id": call.call_id,
                "report_sha256": call.metadata["verification"]["report_sha256"],
                "child_run_ids": sorted(call.metadata["resource_children"]),
            }
        ]
    }
    store = XiaoxBindingStore(repo)
    store._validate_run_control(parent, delegated_child=child)
    if blocked in {"pause", "cancel"}:
        parent.status = "paused" if blocked == "pause" else "cancelled"
    elif blocked == "other_wait":
        parent.metadata.pop("child_result_wait")
    elif blocked == "changed_report":
        parent.metadata["child_result_wait"]["calls"][0]["report_sha256"] = "stale"
    elif blocked == "missing_reverse":
        child.metadata.pop("resource_parent")
    elif blocked == "unknown":
        parent.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    elif blocked == "command":
        repo.request_task_control(parent.run_id, "pause", requested_by=parent.user_id)
    else:
        parent = child
        parent.status = "paused"
        child = None
    with pytest.raises(XiaoxBindingError):
        store._validate_run_control(parent, delegated_child=child)


@pytest.mark.parametrize("accepted", [True, False])
def test_enterprise_plan_registered_runtime_releases_only_after_original_goal_review(
    cognition, dynamic_chat_runtime, monkeypatch, accepted
):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.tools.enterprise_cognition import execute_enterprise_cognition
    from app.db.models import InventoryLedger, SalesOrderItem
    from app.infrastructure.tenant_scope import tenant_scope
    from tests.test_application.test_enterprise_acceptance import _approve_and_execute

    actor, repo, definition = cognition
    state = dynamic_chat_runtime
    order_id = int(definition["entity_id"])
    with tenant_scope(actor.tenant_id), actor.factory() as db:
        item = db.query(SalesOrderItem).filter_by(order_id=order_id).one()
        stock = db.query(InventoryLedger).filter_by(product_id=item.product_id).one()
        delivery = {
            "order_id": order_id,
            "item_id": item.id,
            "quantity": 10,
            "warehouse_id": stock.warehouse_id,
        }
    state.actions.append(
        {"tool_id": "sales", "action": "deliver", "params": delivery, "call_id": "deliver"}
    )

    def review(prompt):
        status = "satisfied" if accepted else "unmet"
        verified = {
            row["action"]: row["evidence_id"]
            for row in prompt["evidence"]
            if row["receipt"].get("verified")
        }
        result = fixture_goal_review(
            prompt,
            kind="write",
            status=status,
            source="先审批确认订单",
            evidence_ids=[verified["confirm"]],
        )
        result["goals"].append(
            {
                **result["goals"][0],
                "goal_id": "original-business-objective",
                "source_id": "objective",
                "source": prompt["host_constraints"]["objective"],
                "evidence_ids": [verified["deliver"]],
            }
        )
        return result

    state.review = review
    state.reply = "原订单经过原审批完成确认与全量交付。"
    assert execute_enterprise_cognition("bind_goal", definition, actor.context)["success"]
    parent = AgentOrchestrator(
        repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
    ).start_run_from_plan(
        user_id=str(actor.user_id),
        message="审批确认原订单并交付全部数量",
        plan=PlanGraph(
            "resource-admission-goal",
            "propose_operating_plan",
            nodes=[
                WorkflowNode(
                    "propose",
                    "enterprise_cognition",
                    "plan",
                    {
                        "goal_id": definition["goal_id"],
                        "request_id": "resource-admission-goal",
                        "message": "先审批确认订单，再审批交付全部数量",
                    },
                    risk="low",
                    idempotent=True,
                )
            ],
        ),
        runtime_context=actor.context,
    )
    call = parent.tool_calls[0]
    assert call.output["execution_state"] == "queued", call.output
    child_id = call.output["data"]["run_id"]
    assert child_id in repo.get(parent.run_id).tool_calls[0].metadata["resource_children"]
    raw_receipt = copy.deepcopy(call.output)
    original_claim = copy.deepcopy(call.metadata["resource_claim"])
    outsider = candidate(repo, "external-original-task")
    assert not acquire(repo, *outsider)["admitted"]
    executor = SimpleNamespace(execute=AgentToolExecutor().execute)
    dispatcher = AgentTaskDispatcher(
        execution_repository=state.queue,
        run_repository=repo,
        orchestrator_factory=lambda repository: AgentOrchestrator(
            repository=repository, tool_executor=executor
        ),
    )
    for action in ("confirm", "deliver"):
        waiting = state.drain(child_id)
        assert waiting.status == "waiting_user", waiting.to_dict()
        assert not acquire(repo, *outsider)["admitted"]
        leaf_id = waiting.metadata["xiaox_runtime"]["calls"][action]["child_run_id"]
        leaf, _ = _approve_and_execute(actor, repo, state.queue, dispatcher, repo.get(leaf_id))
        assert leaf.status == "completed", leaf.to_dict()
    child = state.drain(child_id)
    assert "runtime_goal_verification" in child.metadata, (
        child.status,
        child.error,
        child.final_output,
        child.metadata.get("xiaox_runtime"),
    )
    assert child.metadata["runtime_goal_verification"]["accepted"] is accepted, (
        child.metadata["runtime_goal_verification"].get("error_code"),
        child.metadata["runtime_goal_verification"].get("feedback"),
    )
    assert (child.status == "completed") is accepted, child.to_dict()
    requests = len(state.model_requests)

    def no_verifier(*_args, **_kwargs):
        pytest.fail("resource admission invoked a new goal verification")

    monkeypatch.setattr(
        "app.application.agent_runtime.goal_verifier.verify_runtime_goal", no_verifier
    )
    # SQL admission must re-read current original child evidence; it cannot use
    # the parent's queued ACK or start a new model/business invocation.
    result = acquire(repo, *outsider)
    assert result["admitted"] is accepted, result
    assert len(state.model_requests) == requests
    stored = repo.get(parent.run_id).tool_calls[0]
    assert stored.output == raw_receipt and stored.metadata["resource_claim"] == original_claim


@pytest.mark.parametrize(
    "forgery", ["parent_only", "wrong_call", "copied_reverse", "tenant", "mod", "owner"]
)
def test_forged_or_cross_scope_parent_cannot_borrow_resource_occupation(repositories, forgery):
    repo, fresh, _ = repositories
    parent, call = _wrapper(repo)
    valid = _child(repo, parent, call, "legitimate")
    child, child_call, tool = _child(repo, parent, call, "forged", register=False)
    context = child.metadata["runtime_context"]
    if forgery == "parent_only":
        for field in ("call_id", "step_id", "node_id", "input_sha256"):
            context.pop(field)
    elif forgery == "wrong_call":
        context["call_id"] = "call_" + "f" * 32
    elif forgery == "copied_reverse":
        child.metadata["resource_parent"] = copy.deepcopy(valid[0].metadata["resource_parent"])
    elif forgery == "tenant":
        context["tenant_id"] = "foreign"
    elif forgery == "mod":
        context["_mod_authorization"] = {"mod_id": "foreign"}
    else:
        child.user_id = "foreign"
    # The host rejects before it can produce the bilateral delegation. Direct
    # admission also fails when an untrusted origin has no matching parent row.
    with pytest.raises(PermissionError):
        register_resource_child(fresh(), child)
    assert not acquire(fresh(), child, child_call, tool)["admitted"]


def test_stale_parent_and_child_saves_preserve_delegation_and_unknown_parent_stays_blocked(
    repositories,
):
    repo, fresh, _ = repositories
    parent, call = _wrapper(repo)
    stale_parent = copy.deepcopy(parent)
    child, child_call, tool = _child(repo, parent, call, "child", register=False)
    stale_child = copy.deepcopy(child)
    register_resource_child(repo, child)
    repo.save(stale_parent)
    repo.save(stale_child)
    stored = fresh().get(child.run_id)
    assert stored.metadata["resource_parent"] == child.metadata["resource_parent"]
    assert (
        fresh().get(parent.run_id).tool_calls[0].metadata["resource_children"][child.run_id]
        == stored.metadata["resource_parent"]
    )
    changed = copy.deepcopy(stored)
    changed.metadata["runtime_context"]["call_id"] = "changed"
    with pytest.raises(ValueError, match="delegation identity"):
        repo.save(changed)
    parent = fresh().get(parent.run_id)
    call = parent.tool_calls[0]
    call.status, call.finished_at = "failed", datetime.now(UTC).isoformat()
    call.output = {"success": False, "outcome": "unknown"}
    bind_execution_receipt(call)
    repo.save(parent)
    assert not acquire(fresh(), child, child_call, tool)["admitted"]


@pytest.mark.parametrize("state", ["cancelled", "paused", "unknown", "manual"])
@pytest.mark.parametrize("stopped", ["parent", "child"])
def test_static_binding_cannot_lend_occupation_to_a_stopped_run(repositories, state, stopped):
    from app.application.agent_orchestrator.resource_claims import _inherited_claims

    repo, fresh, _ = repositories
    parent, call = _wrapper(repo)
    child, child_call, tool = _child(repo, parent, call, "registered")
    original_claim = copy.deepcopy(call.metadata["resource_claim"])
    current = fresh().get(parent.run_id if stopped == "parent" else child.run_id)
    if state == "manual":
        current.status = "blocked"
        current.metadata["recovery"] = {
            "state": "manual_reconciliation_required",
            "error_code": "result_verification_required",
        }
    else:
        current.status = state
    repo.save(current)
    snapshot = [fresh().get(parent.run_id), fresh().get(child.run_id)]
    assert not _inherited_claims(snapshot, child)
    denied = acquire(fresh(), child, child_call, tool)
    assert not denied["admitted"]
    assert fresh().get(parent.run_id).tool_calls[0].metadata["resource_claim"] == original_claim
    assert not fresh().get(child.run_id).tool_calls


def test_xiaox_original_action_binding_inherits_registered_ancestor_without_trusting_parent_id(
    repositories,
):
    from app.domain.task_lifecycle.agent_runtime_contract import (
        build_goal_contract,
        canonical_digest,
    )

    repo, fresh, _ = repositories
    parent, call = _wrapper(repo)
    runtime, _, _ = _child(repo, parent, call, "runtime")
    runtime.steps, runtime.tool_calls = [], []
    runtime.intent = "xiaox.runtime"
    runtime.metadata["runtime_type"] = "xiaox"
    contract = build_goal_contract(runtime)
    runtime.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    runtime.metadata["xiaox_runtime"] = {
        "version": 1,
        "goal_digest": contract["digest"],
        "calls": {},
    }
    repo.save(runtime)
    child, child_call, tool = _child(
        repo, runtime, call, "action", register=False, source="xiaox_runtime"
    )
    # Parent ID alone is insufficient for a Xiaox action child.
    assert not acquire(fresh(), child, child_call, tool)["admitted"]
    body = {
        "tool_id": child.steps[0].tool_id,
        "action": child.steps[0].action,
        "params": child.steps[0].params,
    }
    runtime.metadata["xiaox_runtime"]["calls"]["original-call"] = {
        **body,
        "fingerprint": canonical_digest(body),
        "child_run_id": child.run_id,
        "child_task_id": child.run_id,
    }
    repo.save(runtime)
    assert acquire(fresh(), child, child_call, tool)["admitted"]


def test_gateway_creation_commits_delegation_with_original_child_queue(repositories):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.gateway import _insert_parent

    repo, fresh, _ = repositories
    parent, call = _wrapper(repo)
    child = AgentRun(parent.user_id, "新员工运行", status="queued", intent="xiaox.runtime")
    child.metadata.update(
        runtime_type="xiaox",
        runtime_context=_context(parent, call, task_id=child.run_id),
        task_context={"task_id": child.run_id},
    )
    queue = SQLAlchemyTaskExecutionRepository(session_factory=repo._session_factory)
    queue._ensure_schema()
    stored, created = _insert_parent(repo, child, queue=queue)
    assert created and stored.metadata["resource_parent"]["parent_call_id"] == call.call_id
    assert queue.get(child.run_id).state == "queued"
    assert (
        fresh().get(parent.run_id).tool_calls[0].metadata["resource_children"][child.run_id]
        == stored.metadata["resource_parent"]
    )
    refused = AgentRun("foreign", "拒绝冒领", status="queued", intent="xiaox.runtime")
    refused.metadata.update(
        runtime_type="xiaox",
        runtime_context=_context(parent, call, task_id=refused.run_id),
        task_context={"task_id": refused.run_id},
    )
    with pytest.raises(PermissionError):
        _insert_parent(repo, refused, queue=queue)
    assert fresh().get(refused.run_id) is queue.get(refused.run_id) is None


def test_synchronous_parent_step_dispatches_registered_child_through_original_agent_chain(
    repositories, monkeypatch
):
    repo, fresh, _ = repositories
    leaf_tool = ToolActionSpecV2("business_db", "read", risk="low", read_only=True, idempotent=True)
    parent_tool = ToolActionSpecV2("employee", "execute", risk="high")
    dependencies = RuntimeDependencies(
        action_spec=lambda tool, _action: parent_tool if tool == "employee" else leaf_tool,
        validate=lambda tool, action, params: ToolValidationResult(True, tool, action),
        refresh_budget=lambda _run: None,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor._reviewed_query_tenant",
        lambda *_a, **_kw: (None, None),
    )
    executed, children = [], []

    class Leaf:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            executed.append(step.node_id)
            child = fresh().get(runtime_context["run_id"])
            assert child.metadata["resource_parent"]["parent_call_id"]
            assert child.tool_calls[-1].metadata["resource_claim"]
            return {"success": True, "data": [{"id": 7}]}

    class Parent:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            nested = AgentOrchestrator(
                repository=repo, tool_executor=Leaf(), dependencies=dependencies
            )
            context = {
                **runtime_context,
                "parent_run_id": runtime_context["run_id"],
                "parent_task_id": runtime_context["task_id"],
                "task_id": "delegated-read",
            }
            child = nested.start_run_from_plan(
                user_id="owner",
                message="读取产品",
                plan=PlanGraph(
                    "nested-read",
                    "read",
                    nodes=[
                        WorkflowNode(
                            "read",
                            "business_db",
                            "read",
                            params={"entity": "products"},
                            risk="low",
                            idempotent=True,
                        )
                    ],
                ),
                runtime_context=context,
            )
            children.append(child)
            assert executed == ["read"], (child.status, child.error)
            assert not acquire(fresh(), *candidate(repo, "outsider"))["admitted"]
            return {
                "success": True,
                "execution_state": "pending",
                "data": {"child_run_id": child.run_id},
            }

    orchestrator = AgentOrchestrator(
        repository=repo, tool_executor=Parent(), dependencies=dependencies
    )
    step = AgentStep(
        "employee", "employee", "execute", params={"employee_id": "nested", "task": "读取产品"}
    )
    parent = AgentRun(
        "owner",
        "同步员工委派",
        status="running",
        steps=[step],
        metadata={
            "runtime_context": {"tenant_id": "tenant"},
            "task_context": {"task_id": "parent-task"},
        },
    )
    repo.save(parent)
    # A controlled executor supplies the employee boundary; the original host
    # call, nested Agent, SQL claim and child dispatch all execute normally.
    orchestrator._step_execution.execute_step(
        parent, step, runtime_context=parent.metadata["runtime_context"], node_outputs={}
    )
    assert executed == ["read"] and len(children) == 1
    assert (
        fresh().get(parent.run_id).tool_calls[0].metadata["resource_children"][children[0].run_id]
    )


def test_display_projection_keeps_provenance_without_copying_resource_authority(repositories):
    from app.infrastructure.xiaox.receipts import project_child_calls

    repo, _, _ = repositories
    child, call, tool = candidate(repo, "source", read=True)
    assert acquire(repo, child, call, tool)["admitted"]
    parent = AgentRun(
        "owner", "receipt display", metadata={"runtime_context": {"tenant_id": "tenant"}}
    )
    project_child_calls(
        parent, [{"child_run_id": child.run_id, "receipt": {"tool_calls": [call.to_dict()]}}]
    )
    assert parent.tool_calls[0].metadata["child_call_id"] == call.call_id
    assert (
        not {"resource_claim", "resource_children", "resource_not_dispatched"}
        & parent.tool_calls[0].metadata.keys()
    )
