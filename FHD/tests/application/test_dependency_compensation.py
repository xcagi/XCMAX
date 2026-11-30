"""Original SQL queue, claimed worker and approval continue only the bound undo."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.dependency_recovery import (
    dependency_compensation_checkpoint,
    invalidate_dependencies,
)
from app.application.agent_orchestrator.dependency_runtime import reconcile_dependency_waits
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict


@pytest.fixture
def original_task(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
        lambda *args, **kwargs: None,
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'original-task.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    from app.db.models.agent_approval import AgentApprovalConsumption

    AgentApprovalConsumption.__table__.create(engine, checkfirst=True)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE original_source(version INTEGER)")
        db.exec_driver_sql("INSERT INTO original_source VALUES (1)")
        db.exec_driver_sql("CREATE TABLE derived_effect(id INTEGER PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO derived_effect VALUES (10), (11)")

    def readback(**kwargs):
        call = kwargs["call"]
        with engine.connect() as db:
            if call.tool_id == "business_db":
                actual = db.exec_driver_sql("SELECT version FROM original_source").scalar_one()
                expected = call.output["version"]
                good = actual == expected
            else:
                identity = call.params.get("id") if call.action == "delete" else call.output["id"]
                actual = db.exec_driver_sql(
                    "SELECT count(*) FROM derived_effect WHERE id=?", (identity,)
                ).scalar_one()
                expected = 0 if call.action == "delete" else 1
                good = actual == expected
        return {
            "status": "verified" if good else "failed",
            "code": "original_sql_readback",
            "checks": [
                {
                    "check_id": "original_fact",
                    "status": "passed" if good else "failed",
                    "source": "synthetic_sql_business_fact",
                    "evidence": {"expected": expected, "actual": actual},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )
    run = AgentRun(
        "owner",
        "create a derived object only while source remains valid",
        status="blocked",
        plan_id="business-plan",
    )
    run.metadata.update(
        runtime_context={"user_id": "owner", "tenant_id": "7"},
        task_context={"task_id": "original-task"},
        ai_cost_budget_units=100,
        ai_cost_units_total=0,
    )
    definitions = [
        (
            "source",
            "business_db",
            "read",
            {"entity": "products"},
            {"success": True, "version": 1, "data": []},
            [],
        ),
        (
            "derived",
            "products",
            "create",
            {"name_or_model": "derived"},
            {"success": True, "id": 10},
            ["source"],
        ),
        (
            "independent",
            "products",
            "create",
            {"name_or_model": "independent"},
            {"success": True, "id": 11},
            [],
        ),
    ]
    nodes = []
    for identity, tool_id, action, params, output, dependencies in definitions:
        spec = get_tool_action_spec(tool_id, action)
        assert spec is not None
        step = AgentStep(
            identity,
            tool_id,
            action,
            params=copy.deepcopy(params),
            output=copy.deepcopy(output),
            depends_on=dependencies,
            risk=spec.risk,
            idempotent=spec.idempotent,
            status="completed",
            attempt_count=1,
        )
        call = ToolCall(
            step_id=step.step_id,
            node_id=identity,
            tool_id=tool_id,
            action=action,
            params=copy.deepcopy(params),
            output=copy.deepcopy(output),
            status="completed",
        )
        run.steps.append(step)
        run.tool_calls.append(call)
        freeze_verification_contract(run, step, call, spec, run.metadata["runtime_context"])
        bind_execution_receipt(call)
        report = verify_step_result(
            run=run, step=step, call=call, context=run.metadata["runtime_context"]
        )
        assert report["accepted"], (identity, report)
        nodes.append(
            WorkflowNode(
                identity,
                tool_id,
                action,
                params=copy.deepcopy(params),
                risk=spec.risk,
                idempotent=spec.idempotent,
                depends_on=dependencies,
            )
        )
    run.metadata["plan"] = plan_to_dict(PlanGraph(run.plan_id, run.message, nodes=nodes))
    repository.save(run)
    queue.enqueue(run)
    setup = queue.claim("original-worker", lease_seconds=30)
    queue.finish(run.run_id, "original-worker", "blocked", execution_count=setup.execution_count)
    originals = copy.deepcopy(run.tool_calls)
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE original_source SET version=2")
    invalidated = invalidate_dependencies(
        SimpleNamespace(_repo=repository),
        run.run_id,
        {"source"},
        reason="source business fact changed",
        receipt_id=run.tool_calls[0].call_id,
        context=run.metadata["runtime_context"],
    )
    try:
        yield SimpleNamespace(
            engine=engine,
            repository=repository,
            queue=queue,
            run=invalidated,
            originals=originals,
            calls=[],
        )
    finally:
        engine.dispose()


def dispatch_original(case, *, automatic: bool, unknown: bool = False):
    class Executor:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            case.calls.append((step.tool_id, step.action, copy.deepcopy(step.params)))
            assert (step.tool_id, step.action, step.params) == ("products", "delete", {"id": 10})
            with case.engine.begin() as db:
                db.exec_driver_sql("DELETE FROM derived_effect WHERE id=?", (step.params["id"],))
            if unknown:
                return {
                    "success": False,
                    "outcome": "unknown",
                    "reconciliation_required": True,
                    "error_code": "connection_lost",
                }
            return {"success": True, "deleted_id": 10}

    def orchestrator(repository):
        service = AgentOrchestrator(repository=repository, tool_executor=Executor())
        service.auto_execution_decision = lambda step, context: (
            {"decision": "allow"} if automatic else None
        )
        return service

    dispatcher = AgentTaskDispatcher(
        execution_repository=case.queue,
        run_repository=case.repository,
        orchestrator_factory=orchestrator,
    )
    claim = case.queue.claim("compensation-worker", lease_seconds=30)
    assert claim is not None
    # The actual dispatcher supplies worker_claim_scope, the effect fence,
    # execute_dispatched_run, projection, and queue.finish in its normal path.
    dispatcher._execute_claim(claim, "compensation-worker")
    return case.repository.get(case.run.run_id)


def queue_compensation(case):
    assert dependency_compensation_checkpoint(case.run) is not None
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 1
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0


def test_original_queue_executes_only_affected_authorized_undo(original_task):
    case = original_task
    stale = copy.deepcopy(case.run)
    queue_compensation(case)
    result = dispatch_original(case, automatic=True)
    assert result.status == "failed", result.error
    assert case.queue.get(result.run_id).state == "failed", (
        result.metadata.get("dependency_compensation"),
        result.metadata.get("compensation_results"),
        case.queue.lifecycle(result.run_id),
    )
    assert case.calls == [("products", "delete", {"id": 10})]
    assert result.metadata["dependency_compensation"]["state"] == "settled"
    assert result.metadata["compensated_node_ids"] == ["derived"]
    assert result.tool_calls[:3][1].to_dict() == case.originals[1].to_dict()
    assert result.tool_calls[:3][2].to_dict() == case.originals[2].to_dict()
    with case.engine.connect() as db:
        assert db.exec_driver_sql("SELECT id FROM derived_effect").scalars().all() == [11]
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
    assert case.queue.claim("duplicate", lease_seconds=30) is None
    stale.status = result.status
    case.repository.save(stale)
    retained = case.repository.get(result.run_id)
    assert (
        retained.metadata["dependency_compensation"] == result.metadata["dependency_compensation"]
    )
    assert retained.metadata["compensation_results"] == result.metadata["compensation_results"]
    assert retained.metadata["compensated_node_ids"] == ["derived"]
    assert [call.to_dict() for call in retained.tool_calls] == [
        call.to_dict() for call in result.tool_calls
    ]


def test_original_approval_continues_same_undo_and_intent(original_task):
    case = original_task
    queue_compensation(case)
    waiting = dispatch_original(case, automatic=False)
    assert waiting.status == "waiting_user", waiting.error
    assert case.queue.get(waiting.run_id).state == "waiting_approval"
    assert case.calls == []
    intent = copy.deepcopy(waiting.metadata["dependency_compensation"])
    grant = issue_approval_grant(waiting, principal_id=waiting.user_id)
    assert grant and grant["step_id"] == intent["approval_step_id"]
    approved = approve_and_enqueue(
        case.repository,
        case.queue,
        run_id=waiting.run_id,
        token=grant["grant"],
        principal_id=waiting.user_id,
        runtime_context=waiting.metadata["runtime_context"],
    )
    assert approved.metadata["dependency_compensation"]["intent_id"] == intent["intent_id"]
    result = dispatch_original(case, automatic=False)
    assert result.status == "failed", result.error
    assert case.queue.get(result.run_id).state == "failed"
    assert case.calls == [("products", "delete", {"id": 10})]
    undo = next(step for step in result.steps if step.node_id.startswith("compensation_"))
    assert undo.step_id == intent["approval_step_id"]
    assert undo.attempt_count == 1


@pytest.mark.parametrize("fault", ["source_unknown", "open_effect", "revoked", "unknown_undo"])
def test_original_compensation_never_replays_unknown_or_unpermitted_work(
    original_task, monkeypatch, fault
):
    case = original_task
    if fault == "source_unknown":
        run = case.repository.get(case.run.run_id)
        pending = AgentStep("unsettled", "products", "create", status="failed", attempt_count=1)
        unknown = copy.deepcopy(run.tool_calls[-1])
        unknown.call_id = "unknown-original-receipt"
        unknown.step_id, unknown.node_id = pending.step_id, pending.node_id
        unknown.status = "failed"
        unknown.output = {
            "success": False,
            "outcome": "unknown",
            "reconciliation_required": True,
        }
        unknown.metadata = {}
        pending.output = copy.deepcopy(unknown.output)
        run.steps.append(pending)
        run.tool_calls.append(unknown)
        case.repository.save(run)
        assert (
            reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
        )
        assert case.calls == []
        return
    if fault == "open_effect":
        from app.domain.task_lifecycle.control import SessionBook

        with case.repository.transaction() as db:
            book = SessionBook(db)
            body = book.get("agent", "7", case.run.run_id)
            body["effects"] = ["unsettled-original-effect"]
            book.put("agent", "7", case.run.run_id, body)
        assert (
            reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
        )
        with case.repository.transaction() as db:
            assert SessionBook(db).get("agent", "7", case.run.run_id)["effects"] == [
                "unsettled-original-effect"
            ]
        assert case.calls == []
        return
    queue_compensation(case)
    if fault == "revoked":
        monkeypatch.setattr(
            "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
            lambda *args, **kwargs: {"success": False, "error_code": "permission_revoked"},
        )
    result = dispatch_original(case, automatic=True, unknown=fault == "unknown_undo")
    assert result.status == "blocked"
    assert len(case.calls) == (1 if fault == "unknown_undo" else 0)
    assert reconcile_dependency_waits(repository=case.repository, queue=case.queue, cursor={}) == 0
    if fault == "unknown_undo":
        from app.domain.task_lifecycle.control import SessionBook

        assert case.queue.get(result.run_id).state == "unknown"
        assert result.metadata["dependency_compensation"]["state"] == "unknown"
        with case.repository.transaction() as db:
            assert SessionBook(db).get("agent", "7", case.run.run_id)["effects"]
        assert case.queue.claim("do-not-repeat", lease_seconds=30) is None
