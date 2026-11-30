"""Exercise dependency release in the original LangGraph, Agent and SQL queue."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.dependency_runtime import (
    dependency_context,
    ready_after_wait,
    reconcile_dependency_waits,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.workflow.workflow_types import Branch, PlanGraph, WorkflowNode, plan_to_dict
from app.infrastructure.workflow.langgraph_runtime import XCAGILangGraphRuntime


@pytest.fixture(autouse=True)
def synthetic_actor(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor._reviewed_query_tenant",
        lambda *args, **kwargs: (None, None),
    )


def node(identity, dependencies=(), **kwargs):
    return WorkflowNode(
        identity,
        "business_db",
        "read",
        params={"entity": "products", "keyword": identity},
        risk="low",
        idempotent=True,
        depends_on=list(dependencies),
        **kwargs,
    )


class Executor:
    def __init__(self):
        self.calls = []

    def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
        self.calls.append((step.node_id, copy.deepcopy(step.params)))
        return {"success": True, "available": True, "data": [{"model_number": "5003"}]}


def execute(plan):
    executor, repository = Executor(), InMemoryAgentRunRepository()
    orchestrator = AgentOrchestrator(repository=repository, tool_executor=executor)
    run = orchestrator.start_run_from_plan(
        user_id="owner", message="核对产品", plan=plan, runtime_context={"tenant_id": "tenant"}
    )
    return run, orchestrator, executor, repository


def test_typed_binding_reaches_actual_tool_and_retains_source_receipt(local_tools):
    first, second = node("source"), node("consumer")
    second.params.pop("keyword")
    second.input_bindings = {
        "keyword": {"source": "source", "path": "data.0.model_number", "schema": {"type": "string"}}
    }
    run, _, executor, _ = execute(PlanGraph("bindings", "read", nodes=[second, first]))
    assert run.status == "completed", (
        run.error,
        [(step.node_id, step.error) for step in run.steps],
    )
    assert [identity for identity, _ in executor.calls] == ["source", "consumer"]
    assert executor.calls[1][1]["keyword"] == "5003"
    assert run.tool_calls[0].output["data"][0]["model_number"] == "5003"
    assert run.metadata["plan"]["nodes"][0]["input_bindings"] == second.input_bindings


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("template_data", [False, True])
def test_original_agent_keeps_bound_data_separate_from_plan_templates(
    local_tools, monkeypatch, mixed, template_data
):
    first, second = node("source"), node("consumer")
    second.params.pop("keyword")
    second.input_bindings = {
        "keyword": {"source": "source", "path": "data.0.model_number", "schema": {"type": "string"}}
    }
    if mixed:
        second.params["entity"] = "{{source.data[0].entity}}"
    value = "{{source.data[0].alias}}" if template_data else "5003"
    original_row = {"model_number": value, "entity": "products", "alias": "must-not-replace-data"}

    def read_boundary(self, step, *, runtime_context, deadline_monotonic):
        self.calls.append((step.node_id, copy.deepcopy(step.params)))
        return {"success": True, "data": [copy.deepcopy(original_row)]}

    monkeypatch.setattr(Executor, "execute_with_deadline", read_boundary)
    run, _, executor, repository = execute(PlanGraph("bound-data", "read", nodes=[second, first]))
    if template_data:
        assert run.status == "blocked", run.error
        assert [identity for identity, _ in executor.calls] == ["source"]
        assert len(run.tool_calls) == 1
        assert next(step for step in run.steps if step.node_id == "consumer").attempt_count == 0
    else:
        assert run.status == "completed", run.error
        assert [identity for identity, _ in executor.calls] == ["source", "consumer"]
        assert executor.calls[1][1] == {"entity": "products", "keyword": "5003"}
    assert repository.get(run.run_id).tool_calls[0].output["data"][0] == original_row


def test_any_success_join_runs_after_only_selected_branch(local_tools):
    first = node(
        "router", branches=[Branch("yes", {"key": "available", "equals": True})], next="no"
    )
    final = node("join", ["yes", "no"], join="any_success")
    run, _, executor, _ = execute(
        PlanGraph("branches", "read", nodes=[final, node("no"), first, node("yes")])
    )
    assert run.status == "completed", run.error
    assert [identity for identity, _ in executor.calls] == ["router", "yes", "join"]
    assert next(step for step in run.steps if step.node_id == "no").status == "skipped"


def test_verified_result_releases_downstream_on_original_agent_chain(local_tools):
    first = node("source")
    second = node(
        "consumer", condition={"kind": "verification", "source": "source", "key": "result"}
    )
    run, _, executor, _ = execute(PlanGraph("verified", "read", nodes=[second, first]))
    assert run.status == "completed", run.error
    assert [identity for identity, _ in executor.calls] == ["source", "consumer"]
    records = [event for event in run.events if event.event_type == "workflow.dependencies"]
    assert records and records[-1].data["edges"] == [
        {"source": "source", "target": "consumer", "kind": "dependency"}
    ]


def test_unknown_negated_approval_never_runs_a_tool(local_tools):
    guarded = node("consumer", condition={"not": {"kind": "approval", "key": "unknown"}})
    run, _, executor, _ = execute(PlanGraph("unknown", "read", nodes=[guarded]))
    assert run.status == "blocked"
    assert run.metadata["dependency_wait"] is True
    assert not executor.calls and not run.tool_calls


def test_untouched_binding_contract_is_rejected_before_any_dispatch(local_tools):
    first, second = node("source"), node("consumer")
    second.input_bindings = {
        "keyword": {
            "source": "source",
            "path": "data.0.model_number",
            "schema": {"type": "integer"},
        }
    }
    run, _, executor, _ = execute(PlanGraph("wrong-type", "read", nodes=[first, second]))
    assert run.status == "blocked" and not executor.calls


def test_wait_reopens_original_graph_without_replaying_completed_nodes(local_tools, monkeypatch):
    first = node("source")
    second = node(
        "consumer", ["source"], condition={"kind": "event", "key": "after:2030-01-01T00:00:00Z"}
    )
    run, runner, executor, repository = execute(
        PlanGraph("long-wait", "read", nodes=[first, second])
    )
    assert run.status == "blocked" and len(executor.calls) == 1
    original = copy.deepcopy(run.tool_calls[0].to_dict())
    assert not ready_after_wait(run, repository, now=datetime(2029, 1, 1, tzinfo=UTC))
    assert ready_after_wait(run, repository, now=datetime(2031, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(
        "app.application.agent_orchestrator.dependency_runtime.dependency_context",
        lambda run, repository: dependency_context(
            run, repository, now=datetime(2031, 1, 1, tzinfo=UTC)
        ),
    )
    resumed = repository.get(run.run_id)
    resumed.status, resumed.error = "queued", ""
    assert repository.save_if_unchanged(resumed, run)
    runner._execute_ready_steps(resumed, runtime_context={"tenant_id": "tenant"})
    assert resumed.status == "completed", resumed.error
    assert [identity for identity, _ in executor.calls] == ["source", "consumer"]
    assert resumed.tool_calls[0].to_dict() == original


@pytest.mark.parametrize(
    "join,expected", [("all_done", ["failed", "join"]), ("all_success", ["failed"])]
)
def test_join_distinguishes_settled_failure_from_success(join, expected, local_tools):
    calls = []

    def dispatch(tool, action, params):
        identity = params["keyword"]
        calls.append(identity)
        return {
            "success": identity != "failed",
            "error_code": "business_rule" if identity == "failed" else "",
            "data": [],
        }

    result = XCAGILangGraphRuntime(tool_dispatcher=dispatch).run(
        PlanGraph(
            "failure-join", "read", nodes=[node("failed"), node("join", ["failed"], join=join)]
        )
    )
    assert calls == expected
    assert not result.success  # Handled execution does not prove the original business goal.


def test_sql_wait_reconciliation_is_atomic_idempotent_and_cancel_safe(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'wait.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    guarded = node("future", condition={"kind": "event", "key": "after:2030-01-01T00:00:00Z"})
    plan = PlanGraph("clock", "read", nodes=[guarded])
    run = AgentRun(
        "owner",
        "wait",
        status="blocked",
        plan_id=plan.plan_id,
        steps=[AgentStep("future", "business_db", "read", params=guarded.params)],
    )
    run.metadata.update(
        plan=plan_to_dict(plan),
        runtime_context={"tenant_id": "tenant"},
        task_context={"task_id": "clock-task"},
        dependency_wait=True,
    )
    repository.save(run)
    queue.enqueue(run, priority=7)
    claim = queue.claim("worker", lease_seconds=30)
    queue.finish(run.run_id, "worker", "blocked", execution_count=claim.execution_count)
    now = datetime(2031, 1, 1, tzinfo=UTC)
    assert (
        reconcile_dependency_waits(
            repository=repository, queue=queue, cursor={}, now=datetime(2029, 1, 1, tzinfo=UTC)
        )
        == 0
    )
    assert reconcile_dependency_waits(repository=repository, queue=queue, cursor={}, now=now) == 1
    assert reconcile_dependency_waits(repository=repository, queue=queue, cursor={}, now=now) == 0
    restored = SQLAlchemyAgentRunRepository(session_factory=factory).get(run.run_id)
    assert restored.status == "queued" and queue.get(run.run_id).state == "queued"
    assert not restored.tool_calls
    assert queue.get(run.run_id).priority == 7
    assert (
        len(
            [
                event
                for event in restored.events
                if event.event_type == "workflow.dependencies_released"
            ]
        )
        == 1
    )
    engine.dispose()


@pytest.mark.parametrize("reason", ["cancel", "pause", "open_effect", "cancelled_queue"])
def test_wait_reconciliation_never_revives_control_or_unknown_effect(tmp_path, reason):
    from app.domain.task_lifecycle.control import SessionBook

    engine = create_engine(f"sqlite:///{tmp_path / 'guard.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    guarded = node("future", condition={"kind": "event", "key": "after:2020-01-01T00:00:00Z"})
    plan = PlanGraph("guard", "read", nodes=[guarded])
    run = AgentRun(
        "owner",
        "wait",
        status="blocked",
        plan_id=plan.plan_id,
        steps=[AgentStep("future", "business_db", "read", params=guarded.params)],
    )
    run.metadata.update(
        plan=plan_to_dict(plan), runtime_context={"tenant_id": "tenant"}, dependency_wait=True
    )
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)
    queue.finish(run.run_id, "worker", "blocked", execution_count=claim.execution_count)
    if reason in {"cancel", "pause"}:
        repository.request_task_control(run.run_id, reason, requested_by="owner")
    elif reason == "open_effect":
        with repository.transaction() as db:
            book = SessionBook(db)
            body = book.get("agent", "tenant", run.run_id)
            body["effects"] = ["unresolved-original-write"]
            book.put("agent", "tenant", run.run_id, body)
    else:
        queue.transition(run.run_id, "cancelled")
    assert reconcile_dependency_waits(repository=repository, queue=queue, cursor={}) == 0
    assert repository.get(run.run_id).status == "blocked"
    assert queue.get(run.run_id).state == (
        "cancelled" if reason == "cancelled_queue" else "blocked"
    )
    assert not repository.get(run.run_id).tool_calls
    engine.dispose()


def test_original_wait_deadline_closes_without_invoking_tool(local_tools):
    first = node("future", condition={"kind": "event", "key": "after:2030-01-01T00:00:00Z"})
    run, runner, executor, repository = execute(PlanGraph("deadline", "read", nodes=[first]))
    assert run.status == "blocked" and not executor.calls
    previous = repository.get(run.run_id)
    updated = copy.deepcopy(previous)
    updated.metadata["runtime_context"]["dependency_wait_deadline_at"] = "2020-01-01T00:00:00Z"
    updated.status = "queued"
    assert repository.save_if_unchanged(updated, previous)
    runner._execute_ready_steps(updated, runtime_context={"tenant_id": "tenant"})
    assert repository.get(run.run_id).status == "timed_out"
    assert not executor.calls and not updated.tool_calls
    assert any(event.event_type == "workflow.dependency_wait_timed_out" for event in updated.events)


def test_resource_conflict_blocks_real_agent_before_executor_and_preserves_receipt(local_tools):
    from app.application.agent_orchestrator.resource_claims import admit_resources
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    repository, executor = InMemoryAgentRunRepository(), Executor()
    spec = ToolActionSpecV2("unknown_writer", "write", risk="high", idempotent=False)
    step = AgentStep("writer", spec.tool_id, spec.action, status="running")
    holder = AgentRun("owner", "existing write", status="running", steps=[step])
    holder.metadata["runtime_context"] = {"tenant_id": "tenant"}
    repository.save(holder)
    call = ToolCall(step.step_id, step.node_id, step.tool_id, step.action)
    holder.tool_calls.append(call)
    assert admit_resources(repository, holder, call, spec, runtime_context={"tenant_id": "tenant"})[
        "admitted"
    ]
    original = copy.deepcopy(call.to_dict())
    runner = AgentOrchestrator(repository=repository, tool_executor=executor)
    run = runner.start_run_from_plan(
        user_id="owner",
        message="read while write unresolved",
        plan=PlanGraph("resource-wait", "read", nodes=[node("reader")]),
        runtime_context={"tenant_id": "tenant"},
    )
    assert run.status == "blocked" and run.metadata["resource_wait"]["node_id"] == "reader"
    assert not executor.calls
    assert run.tool_calls[-1].output["execution"]["outcome"] == "not_executed"
    assert run.tool_calls[-1].cost_units == 0
    assert repository.get(holder.run_id).tool_calls[0].to_dict() == original
    assert not ready_after_wait(run, repository)


@pytest.mark.parametrize("legacy_reference", [False, True])
def test_registered_resource_leaf_releases_the_original_agent_step(local_tools, legacy_reference):
    reader = node("reader", condition={"kind": "resource", "key": "admission:reader"})
    nodes = [reader]
    if legacy_reference:
        reader.depends_on = ["source"]
        reader.params["keyword"] = "{{source.data[0].model_number}}"
        nodes.insert(0, node("source"))
    run, _, executor, _ = execute(
        PlanGraph(
            "resource-leaf",
            "read",
            nodes=nodes,
        )
    )
    assert run.status == "completed", run.error
    assert [identity for identity, _ in executor.calls] == [item.node_id for item in nodes]
    assert len(run.tool_calls) == len(nodes) and run.tool_calls[-1].metadata["resource_claim"]
    if legacy_reference:
        assert executor.calls[-1][1]["keyword"] == "5003"


def test_optimizer_is_used_by_original_langgraph_ready_scheduler(local_tools, monkeypatch):
    pytest.importorskip("scipy.optimize")
    from app.application.workflow import ready_batch_optimizer

    observed = []
    original = ready_batch_optimizer.select_optimized_ready_batch

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        observed.append(copy.deepcopy(result))
        return result

    monkeypatch.setattr(ready_batch_optimizer, "select_optimized_ready_batch", capture)
    runtime = XCAGILangGraphRuntime(
        tool_dispatcher=lambda tool, action, params: {"success": True, "data": []}
    )
    runtime.configure_dependencies(
        lambda: {"scheduling": {"max_parallel": 2, "budget_units": 100, "optimizer_enabled": True}},
        parallel_writers=frozenset(),
    )
    result = runtime.run(PlanGraph("solver-wiring", "read", nodes=[node(str(i)) for i in range(3)]))
    assert result.success
    assert observed[0]["optimization"]["used"] == "solver"
    assert observed[0]["optimization"]["scope"] == "ready_batch_only"
    assert len(observed[0]["ready"]) == 2
    assert len({identity for batch in observed for identity in batch["ready"]}) == 3
