"""Replan remaining obligations on the original SQL run, queue and claimed worker.

Business tables and their independent verifier are synthetic; production queue,
revision, authorization, execution, receipt, compensation and binding paths are real.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.dependency_recovery import (
    invalidate_dependencies,
    restore_dependency_evidence,
)
from app.application.agent_orchestrator.dependency_runtime import (
    dependency_context,
    reconcile_dependency_waits,
)
from app.application.agent_orchestrator.plan_revision import (
    PlanRevisionError,
    remaining_dependency_recovery,
    revise_plan,
)
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    summarize_verification,
    verify_step_result,
)
from app.application.agent_orchestrator.resume_transaction import retry_and_enqueue
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall, utc_now_iso
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import (
    PlanGraph,
    WorkflowNode,
    plan_from_dict,
    plan_to_dict,
)
from tests.application.test_dependency_compensation import (
    dispatch_original,
    queue_compensation,
)
from tests.application.test_dependency_compensation import (
    original_task as original_task,
)


@pytest.fixture
def remaining_task(original_task, monkeypatch):
    case = original_task
    with case.engine.begin() as db:
        db.exec_driver_sql("UPDATE original_source SET version=1")
    restored = restore_dependency_evidence(
        SimpleNamespace(_repo=case.repository),
        case.run.run_id,
        case.run.metadata["dependency_invalidations"][-1]["invalidation_id"],
        context=case.run.metadata["runtime_context"],
    )
    case.registry = {
        "business_db": {"actions": {"read": get_tool_action_spec("business_db", "read").to_dict()}},
        "products": {"actions": {"create": get_tool_action_spec("products", "create").to_dict()}},
    }
    plan = plan_from_dict(restored.metadata["plan"])
    plan.nodes.append(
        WorkflowNode(
            "goal",
            "business_db",
            "read",
            params={"entity": "products", "keyword": "goal"},
            depends_on=["derived"],
            input_bindings={
                "limit": {"source": "source", "path": "version", "schema": {"type": "integer"}}
            },
        )
    )
    revise_plan(
        case.repository,
        case.run.run_id,
        plan,
        expected_revision=plan.revision,
        actor_id="owner",
        reason="preserve the remaining original business goal",
        runtime_context=restored.metadata["runtime_context"],
        registry=case.registry,
    )
    with case.engine.begin() as db:
        db.exec_driver_sql("UPDATE original_source SET version=2")
    case.run = invalidate_dependencies(
        SimpleNamespace(_repo=case.repository),
        case.run.run_id,
        {"source"},
        reason="the originally verified source changed",
        receipt_id=case.originals[0].call_id,
        context=case.run.metadata["runtime_context"],
    )
    original_verifier = __import__(
        "app.application.agent_orchestrator.verification_readback",
        fromlist=["verify_independent_result"],
    ).verify_independent_result

    def verify_current_goal(**kwargs):
        report = original_verifier(**kwargs)
        call = kwargs["call"]
        if call.params.get("keyword") == "goal":
            with case.engine.connect() as db:
                rows = [
                    row[0]
                    for row in db.exec_driver_sql("SELECT id FROM derived_effect ORDER BY id")
                ]
            good = rows == [11, 12] and call.params["limit"] == 2
            report["checks"].append(
                {
                    "check_id": "current_goal",
                    "source": "synthetic_sql_business_fact",
                    "status": "passed" if good else "failed",
                    "evidence": {"actual_ids": rows, "expected_ids": [11, 12]},
                }
            )
            if not good:
                report["status"] = "failed"
        return report

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        verify_current_goal,
    )
    return case


def replacement_plan(case):
    plan = plan_from_dict(case.repository.get(case.run.run_id).metadata["plan"])
    plan.nodes.extend(
        [
            WorkflowNode(
                "replacement_source",
                "business_db",
                "read",
                params={"entity": "products", "keyword": "replacement"},
            ),
            WorkflowNode(
                "replacement_effect",
                "products",
                "create",
                params={"name_or_model": "derived"},
                depends_on=["replacement_source"],
            ),
        ]
    )
    goal = next(node for node in plan.nodes if node.node_id == "goal")
    goal.depends_on = ["replacement_effect"]
    goal.input_bindings["limit"]["source"] = "replacement_source"
    return plan


def admit_replacement(case, plan=None):
    current = case.repository.get(case.run.run_id)
    proposal = plan or replacement_plan(case)
    return revise_plan(
        case.repository,
        current.run_id,
        proposal,
        expected_revision=current.metadata["plan"]["revision"],
        actor_id="owner",
        reason="replace the invalid source for the remaining unchanged goal",
        runtime_context=current.metadata["runtime_context"],
        registry=case.registry,
    )


def dispatch_remaining(case, *, automatic=True, failed_goal=False, unknown_write=False):
    class Executor:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            case.calls.append((step.tool_id, step.action, copy.deepcopy(step.params)))
            if step.node_id == "replacement_effect":
                with case.engine.begin() as db:
                    db.exec_driver_sql("INSERT INTO derived_effect VALUES (12)")
                if unknown_write:
                    return {
                        "success": False,
                        "outcome": "unknown",
                        "reconciliation_required": True,
                        "error_code": "lost_after_write",
                    }
                return {"success": True, "id": 12}
            assert step.tool_id == "business_db" and step.node_id in {"replacement_source", "goal"}
            with case.engine.connect() as db:
                version = db.exec_driver_sql("SELECT version FROM original_source").scalar_one()
                if step.node_id == "goal" and failed_goal:
                    version -= 1
            return {"success": True, "version": version, "data": []}

    def service(repository):
        host = AgentOrchestrator(repository=repository, tool_executor=Executor())
        host.auto_execution_decision = lambda step, context: (
            {"decision": "allow"}
            if automatic or (step.tool_id, step.action) == ("business_db", "read")
            else None
        )
        return host

    dispatcher = AgentTaskDispatcher(
        execution_repository=case.queue,
        run_repository=case.repository,
        orchestrator_factory=service,
    )
    claim = case.queue.claim("remaining-worker", lease_seconds=30)
    assert claim is not None
    dispatcher._execute_claim(claim, "remaining-worker")
    return case.repository.get(case.run.run_id)


def settle_then_revise(case):
    queue_compensation(case)
    settled = dispatch_original(case, automatic=True)
    assert settled.status == "failed"
    assert settled.metadata["dependency_compensation"]["state"] == "settled"
    old = {call.call_id: canonical_hash(call.to_dict()) for call in settled.tool_calls}
    revised = admit_replacement(case)
    assert remaining_dependency_recovery(revised) is not None
    assert not summarize_verification(revised)["accepted"]
    assert not revised.metadata.get("approval_receipt")
    # The stopped failed queue needs its existing explicit owner retry. Merely
    # changing a graph or running dependency reconciliation cannot revive it.
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
    queued = retry_and_enqueue(
        case.repository,
        run_id=revised.run_id,
        principal_id="owner",
        runtime_context={},
    )
    assert queued.status == "queued"
    return old


def test_original_queue_and_worker_finish_current_goal_without_rewriting_invalid_history(
    remaining_task,
):
    case = remaining_task
    old = settle_then_revise(case)
    result = dispatch_remaining(case)
    assert result.status == "completed", result.error
    assert case.queue.get(result.run_id).state == "succeeded"
    assert {
        call.call_id: canonical_hash(call.to_dict())
        for call in result.tool_calls
        if call.call_id in old
    } == old
    proof = remaining_dependency_recovery(result)
    assert proof is not None
    assert proof["historical_node_ids"] == ["derived", "source"]
    assert dependency_context(result, case.repository)["invalidated"] == {"source", "derived"}
    summary = summarize_verification(result)
    assert summary["accepted"] is True
    assert summary["remaining_recovery"]["verified_goal_node_ids"] == ["goal"]
    assert next(row for row in summary["steps"] if row["node_id"] == "source")["accepted"] is False
    assert (
        next(row for row in summary["steps"] if row["node_id"] == "source")["obligation"]
        == "historical_invalidated"
    )
    assert [call.node_id for call in result.tool_calls if call.call_id not in old] == [
        "replacement_source",
        "replacement_effect",
        "goal",
    ]
    assert case.queue.claim("duplicate", lease_seconds=30) is None


@pytest.mark.parametrize("failure", ["goal", "unknown_write"])
def test_replanned_goal_requires_new_business_evidence_and_unknown_effect_never_replays(
    remaining_task, failure
):
    case = remaining_task
    old = settle_then_revise(case)
    result = dispatch_remaining(
        case, failed_goal=failure == "goal", unknown_write=failure == "unknown_write"
    )
    assert result.status != "completed"
    assert not summarize_verification(result)["accepted"]
    assert {
        call.call_id: canonical_hash(call.to_dict())
        for call in result.tool_calls
        if call.call_id in old
    } == old
    before = len(case.calls)
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
    with pytest.raises(ValueError):
        retry_and_enqueue(
            case.repository, run_id=result.run_id, principal_id="owner", runtime_context={}
        )
    assert len(case.calls) == before
    assert sum(call.node_id == "replacement_effect" for call in result.tool_calls) == 1


def test_replacement_write_obtains_its_own_original_approval_before_dispatch(remaining_task):
    case = remaining_task
    old = settle_then_revise(case)
    waiting = dispatch_remaining(case, automatic=False)
    assert waiting.status == "waiting_user", waiting.error
    assert case.queue.get(waiting.run_id).state == "waiting_approval"
    assert not any(call.node_id == "replacement_effect" for call in waiting.tool_calls)
    grant = issue_approval_grant(waiting, principal_id=waiting.user_id)
    effect = next(step for step in waiting.steps if step.node_id == "replacement_effect")
    assert grant and grant["step_id"] == effect.step_id
    approved = approve_and_enqueue(
        case.repository,
        case.queue,
        run_id=waiting.run_id,
        token=grant["grant"],
        principal_id=waiting.user_id,
        runtime_context=waiting.metadata["runtime_context"],
    )
    assert approved.metadata["approval_receipt"]["step_id"] == effect.step_id
    result = dispatch_remaining(case, automatic=False)
    assert result.status == "completed", result.error
    assert case.queue.get(result.run_id).state == "succeeded"
    assert {
        call.call_id: canonical_hash(call.to_dict())
        for call in result.tool_calls
        if call.call_id in old
    } == old
    assert sum(call.node_id == "replacement_source" for call in result.tool_calls) == 1
    assert sum(call.node_id == "replacement_effect" for call in result.tool_calls) == 1


@pytest.mark.parametrize("denial", ["budget", "permission", "tenant"])
def test_remaining_revision_cannot_increase_the_original_authority(
    remaining_task, monkeypatch, denial
):
    case = remaining_task
    queue_compensation(case)
    settled = dispatch_original(case, automatic=True)
    if denial == "budget":
        settled.metadata["ai_cost_budget_units"] = 0
        case.repository.save(settled)
    if denial == "permission":
        monkeypatch.setattr(
            "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
            lambda tool, action, context, params=None: (
                {"error_code": "permission_denied"}
                if params and params.get("keyword") == "replacement"
                else None
            ),
        )
    original = case.repository.get(case.run.run_id)
    plan = replacement_plan(case)
    context = copy.deepcopy(original.metadata["runtime_context"])
    if denial == "tenant":
        context["tenant_id"] = "another-tenant"
    with pytest.raises(PlanRevisionError):
        revise_plan(
            case.repository,
            original.run_id,
            plan,
            expected_revision=plan.revision,
            actor_id="owner",
            reason="replace invalid source",
            runtime_context=context,
            registry=case.registry,
        )
    assert case.repository.get(original.run_id).to_dict() == original.to_dict()
    assert case.queue.get(original.run_id).state == "failed"
    assert case.calls == [("products", "delete", {"id": 10})]


def test_read_source_replacement_wakes_the_original_blocked_queue_once(original_task):
    case = original_task
    # Stop the fixture's unrelated business branch through its legal queue edge;
    # the read-only task below owns a separate original run/queue identity.
    unrelated_id = case.run.run_id
    assert case.queue.transition(unrelated_id, "cancelled").state == "cancelled"
    spec = get_tool_action_spec("business_db", "read")
    source = WorkflowNode(
        "source", "business_db", "read", params={"entity": "products"}, risk="low", idempotent=True
    )
    goal = WorkflowNode(
        "goal",
        "business_db",
        "read",
        params={"entity": "products", "keyword": "goal"},
        risk="low",
        idempotent=True,
        depends_on=["source"],
        input_bindings={
            "limit": {"source": "source", "path": "version", "schema": {"type": "integer"}}
        },
    )
    plan = PlanGraph(
        "read-recovery", "read the current independently verified version", nodes=[source, goal]
    )
    run = AgentRun("owner", plan.intent, plan_id=plan.plan_id, status="blocked")
    run.metadata.update(
        plan=plan_to_dict(plan),
        runtime_context=copy.deepcopy(case.run.metadata["runtime_context"]),
        task_context={"task_id": run.run_id},
        ai_cost_budget_units=100,
    )
    for node in plan.nodes:
        run.steps.append(
            AgentStep(
                node.node_id,
                node.tool_id,
                node.action,
                params=copy.deepcopy(node.params),
                depends_on=list(node.depends_on),
                risk=node.risk,
                idempotent=node.idempotent,
            )
        )
    original = run.steps[0]
    original.status, original.attempt_count = "completed", 1
    original.output = {"success": True, "version": 2, "data": []}
    call = ToolCall(
        step_id=original.step_id,
        node_id=original.node_id,
        tool_id=original.tool_id,
        action=original.action,
        params=copy.deepcopy(original.params),
        output=copy.deepcopy(original.output),
        status="completed",
        finished_at=utc_now_iso(),
    )
    run.tool_calls.append(call)
    freeze_verification_contract(run, original, call, spec, run.metadata["runtime_context"])
    bind_execution_receipt(call)
    assert verify_step_result(
        run=run, step=original, call=call, context=run.metadata["runtime_context"]
    )["accepted"]
    case.repository.save(run)
    case.queue.enqueue(run)
    claim = case.queue.claim("read-original-worker", run_id=run.run_id, lease_seconds=30)
    case.queue.finish(
        run.run_id, "read-original-worker", "blocked", execution_count=claim.execution_count
    )
    with case.engine.begin() as db:
        db.exec_driver_sql("UPDATE original_source SET version=3")
    case.run = invalidate_dependencies(
        SimpleNamespace(_repo=case.repository),
        run.run_id,
        {"source"},
        reason="read fact changed",
        receipt_id=call.call_id,
        context=run.metadata["runtime_context"],
    )
    original_receipt = canonical_hash(case.run.tool_calls[0].to_dict())
    case.registry = {"business_db": {"actions": {"read": spec.to_dict()}}}
    proposal = plan_from_dict(case.run.metadata["plan"])
    proposal.nodes.append(
        WorkflowNode(
            "replacement_source",
            "business_db",
            "read",
            params={"entity": "products", "keyword": "replacement"},
        )
    )
    goal = next(node for node in proposal.nodes if node.node_id == "goal")
    goal.depends_on, goal.input_bindings["limit"]["source"] = (
        ["replacement_source"],
        "replacement_source",
    )
    admitted = admit_replacement(case, proposal)
    assert admitted.status == "blocked"
    assert remaining_dependency_recovery(admitted) is not None
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 1
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
    assert case.queue.get(run.run_id).state == "queued"
    assert case.queue.get(unrelated_id).state == "cancelled"
    result = dispatch_remaining(case)
    assert result.status == "completed", result.error
    assert case.queue.get(run.run_id).state == "succeeded"
    assert [item.node_id for item in result.tool_calls] == ["source", "replacement_source", "goal"]
    assert canonical_hash(result.tool_calls[0].to_dict()) == original_receipt
    assert next(step for step in result.steps if step.node_id == "goal").params["limit"] == 3
