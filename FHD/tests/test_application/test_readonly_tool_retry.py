"""Audited reads retry through the original repair owner and durable identity."""

from __future__ import annotations

import copy
import errno
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repair import RunRepair
from app.application.agent_orchestrator.run_usage import RunUsageLedger
from app.application.agent_orchestrator.runtime_dependencies import RuntimeDependencies
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_permission import clear_idempotent_replay_for_tests
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec, validate_tool_call
from app.application.tool_execution_deadline import invocation_deadline
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


class _InProcessExecutor(AgentToolExecutor):
    """Keep SQL fault injection in-process; use the real permission/receipt executor."""

    def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
        return self.execute(step, runtime_context=runtime_context)


@pytest.fixture(autouse=True)
def isolated_receipts(tmp_path, monkeypatch):
    path = tmp_path / "claims.sqlite"
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(path))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.delenv("MODEL_USAGE_WALLET_REQUIRED", raising=False)
    clear_idempotent_replay_for_tests()
    yield path
    clear_idempotent_replay_for_tests()


@pytest.mark.parametrize(
    "tool_id,action,table",
    [
        ("sales", "query", "sales_orders"),
        ("reports", "sales_summary", "sales_order_items"),
        ("reports", "inventory_summary", "inventory_ledger"),
        ("reports", "purchase_summary", "purchase_orders"),
        ("reports", "dashboard", "products"),
    ],
)
@pytest.mark.parametrize("automatic", [False, True])
def test_real_database_reads_retry_once_and_accept_empty_results(
    tool_id, action, table, trusted_actor, monkeypatch, isolated_receipts, automatic
):
    from app.application.facades import tools_facade

    spec = get_tool_action_spec(tool_id, action)
    assert spec is not None and spec.read_only and spec.idempotent
    actor = trusted_actor(user_id=771, role="read-retry", permissions=[spec.permission])
    engine = actor.factory.kw["bind"]
    faults, mutations, keys, timeouts = [], [], [], []

    def intercept(_conn, _cursor, statement, _parameters, _context, _many):
        sql = statement.lower().lstrip()
        if table not in sql:
            return
        if sql.startswith(("insert", "update", "delete")):
            mutations.append(sql)
        if sql.startswith("select") and not faults:
            faults.append(sql)
            raise ConnectionError("read transport interrupted")

    dispatch = tools_facade.execute_registered_workflow_tool

    def record_identity(tool, verb, params):
        keys.append(params["_runtime_context"]["idempotency_key"])
        timeouts.append(params["_runtime_context"]["timeout_seconds"])
        return dispatch(tool, verb, params)

    monkeypatch.setattr(tools_facade, "execute_registered_workflow_tool", record_identity)
    event.listen(engine, "before_cursor_execute", intercept)
    try:
        run = AgentOrchestrator(
            repository=InMemoryAgentRunRepository(), tool_executor=_InProcessExecutor()
        ).start_run_from_plan(
            user_id=str(actor.user_id),
            message="查询只读业务数据",
            plan=PlanGraph(
                plan_id=f"read-{tool_id}-{action}",
                intent="query",
                nodes=[WorkflowNode(node_id="read", tool_id=tool_id, action=action, params={})],
                metadata={}
                if automatic
                else {"repair_overrides": {"read": {"retry": True, "max_attempts": 1}}},
            ),
            runtime_context=actor.context,
        )
    finally:
        event.remove(engine, "before_cursor_execute", intercept)
    assert run.status == "completed", (run.error, run.steps[0].output)
    assert run.steps[0].attempt_count == 2
    assert len(run.steps[0].repair_history) == 1
    if automatic:
        assert run.steps[0].repair_history[0]["source"] == "tool_spec.automatic_retry"
        assert timeouts[1] < timeouts[0]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert run.tool_calls[0].output["retryable"] is True
    assert run.tool_calls[0].output.get("outcome") != "unknown"
    assert run.tool_calls[1].output["success"] is True
    if action != "dashboard":
        assert run.tool_calls[1].output["data"] == []
    assert len(faults) == 1 and mutations == []
    with sqlite3.connect(isolated_receipts) as db:
        assert db.execute("select count(*) from tool_idempotency").fetchone()[0] == 1


def test_employee_listing_reads_directory_without_executing_employees(trusted_actor, monkeypatch):
    from app.application import capability_catalog
    from app.application.employee_runtime import executor as employee_executor

    spec = get_tool_action_spec("employee", "list")
    assert spec is not None and spec.read_only
    actor = trusted_actor(user_id=772, role="directory-reader", permissions=[spec.permission])
    called = []
    original = capability_catalog.available_employees

    def flaky_directory(context):
        called.append(context)
        if len(called) == 1:
            raise ConnectionError("directory read interrupted")
        return original(context)

    def cannot_execute(*args, **kwargs):
        raise AssertionError("a directory read must not execute an employee")

    monkeypatch.setattr(capability_catalog, "available_employees", flaky_directory)
    monkeypatch.setattr(employee_executor, "execute_employee_task_local", cannot_execute)
    executor = AgentToolExecutor()
    step = AgentStep(node_id="read", tool_id="employee", action="list")
    context = {**actor.context, "idempotency_key": "directory-read"}
    first = executor.execute(step, runtime_context=context)
    second = executor.execute(step, runtime_context=context)
    assert first["success"] is False and first["retryable"] is True
    assert second["success"] is True and isinstance(second["data"], list)
    assert len(called) == 2


@pytest.mark.parametrize(
    "error_type",
    [RuntimeError, TypeError, KeyError, ValueError, FileNotFoundError, PermissionError],
)
def test_read_failure_releases_false_unknown_claim_without_replaying_programming_faults(
    error_type, trusted_actor, monkeypatch, isolated_receipts
):
    spec = get_tool_action_spec("reports", "sales_summary")
    actor = trusted_actor(user_id=779, role="failure-reader", permissions=[spec.permission])
    calls = []

    def fail(*args):
        calls.append(True)
        raise error_type("private failure detail")

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", fail
    )
    run = AgentOrchestrator(
        repository=InMemoryAgentRunRepository(), tool_executor=_InProcessExecutor()
    ).start_run_from_plan(
        user_id=str(actor.user_id),
        message="读取业务数据",
        plan=PlanGraph(
            plan_id="known-read-failure",
            intent="query",
            nodes=[
                WorkflowNode(node_id="read", tool_id="reports", action="sales_summary", params={})
            ],
            metadata={"repair_overrides": {"read": {"retry": True, "max_attempts": 4}}},
        ),
        runtime_context=actor.context,
    )
    assert calls == [True] and run.steps[0].attempt_count == 1
    output = run.steps[0].output
    assert output["outcome"] == "failed" and output["retryable"] is False
    assert not output["reconciliation_required"]
    with sqlite3.connect(isolated_receipts) as db:
        records = db.execute("select inflight, output_json from tool_idempotency").fetchall()
    # The existing claim owner releases confirmed failures, retaining the
    # original failed call in the run ledger rather than a false unknown effect.
    assert records == []
    receipt = run.tool_calls[0].output
    for key in (
        "failure_kind",
        "recovery_action",
        "outcome",
        "retryable",
        "reconciliation_required",
    ):
        assert receipt[key] == output[key]


@pytest.mark.parametrize("status", [429, 503])
def test_http_status_cannot_erase_original_no_retry(trusted_actor, monkeypatch, status):
    spec = get_tool_action_spec("reports", "sales_summary")
    actor = trusted_actor(user_id=780, role="http-reader", permissions=[spec.permission])
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        lambda *_: {"success": False, "status_code": status, "retryable": False},
    )
    output = AgentToolExecutor().execute(
        AgentStep(node_id="read", tool_id="reports", action="sales_summary"),
        runtime_context=actor.context,
    )
    assert output["retryable"] is False and output["recovery_action"] == "stop"


@pytest.mark.parametrize("uncertain_read", [False, True])
def test_read_metadata_never_overrides_a_write_or_trusted_uncertainty(
    uncertain_read, trusted_actor, monkeypatch, tmp_path
):
    tool_id, action = ("reports", "sales_summary" if uncertain_read else "export")
    spec = get_tool_action_spec(tool_id, action)
    assert spec is not None and spec.read_only is uncertain_read
    actor = trusted_actor(user_id=773, role="receipt-checker", permissions=[spec.permission])
    context = {**actor.context, "idempotency_key": "ambiguous-effect"}
    step = AgentStep(node_id="effect", tool_id=tool_id, action=action, risk="low", idempotent=True)
    effect = tmp_path / "effect.txt"
    with invocation_deadline(time.monotonic() + 30) as budget:

        def dispatch(*args, **kwargs):
            effect.write_text(effect.read_text() + "x" if effect.exists() else "x")
            if uncertain_read:
                budget.uncertain.append({"kind": "http_transport_error", "method": "POST"})
            raise ConnectionError("response lost after effect")

        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
        )
        executor = AgentToolExecutor()
        first = executor.execute(step, runtime_context=context)
    step.output = first
    repair, run, _requests = _repair_owner(step, {"max_attempts": 99999})
    assert first["outcome"] == "unknown" and first["retryable"] is False
    assert not repair.prepare_repair_or_retry(
        run, step, runtime_context={"repair_overrides": {"effect": {"retry": True}}}
    )
    assert executor.execute(step, runtime_context=context)["outcome"] == "unknown"
    assert effect.read_text() == "x"


def _repair_owner(step, policy, legacy_limit=4):
    spec = get_tool_action_spec(step.tool_id, step.action)
    assert spec is not None
    spec = replace(spec, retry=policy)
    requests = []

    dependencies = RuntimeDependencies(
        action_spec=lambda *_: spec,
        validate=validate_tool_call,
        refresh_budget=lambda _: None,
    )
    repository = InMemoryAgentRunRepository()
    run = AgentRun(user_id="retry-policy", message="query", steps=[step])
    return RunRepair(repository, RunUsageLedger(dependencies), dependencies), run, requests


@pytest.mark.parametrize("entry", ["prepare_repair_or_retry"])
@pytest.mark.parametrize(
    "total,expected_repairs",
    [
        (0, 4),
        (1, 0),
        (3, 2),
        (99999, 4),
        (-1, 0),
        (None, 0),
        (True, 0),
        ("3", 0),
        (1.5, 0),
        ({}, 0),
    ],
)
def test_tool_spec_bounds_existing_repair_owner_without_reinterpreting_legacy_zero(
    entry, total, expected_repairs
):
    step = AgentStep(
        node_id="read",
        tool_id="reports",
        action="sales_summary",
        risk="low",
        idempotent=True,
        attempt_count=1,
        output={"success": False, "retryable": True},
    )
    repair, run, requests = _repair_owner(step, {"max_attempts": total}, legacy_limit=99999)
    context = {"repair_overrides": {"read": {"retry": True, "max_attempts": 99999}}}
    for _ in range(8):
        if not getattr(repair, entry)(run, step, runtime_context=context):
            break
        step.attempt_count += 1
        step.output = {"success": False, "retryable": True}
    assert len(step.repair_history) == expected_repairs
    assert step.attempt_count == expected_repairs + 1
    assert requests == []
    assert not hasattr(repair, "prepare_llm_repair_or_retry")


@pytest.mark.parametrize("unknown", [False, True])
def test_persisted_attempt_count_and_unknown_receipts_cannot_be_reset_by_large_policy(unknown):
    step = AgentStep(
        node_id="read",
        tool_id="reports",
        action="sales_summary",
        risk="low",
        idempotent=True,
        attempt_count=3,
        output={"success": False, "retryable": True},
    )
    if unknown:
        step.output["outcome"] = "unknown"
    repair, run, requests = _repair_owner(step, {"max_attempts": 99999 if unknown else 3})
    assert not repair.prepare_repair_or_retry(
        run,
        step,
        runtime_context={"repair_overrides": {"read": {"retry": True, "max_attempts": 99999}}},
    )
    assert step.repair_history == requests == []


@pytest.mark.asyncio
async def test_aiopen_catalog_is_read_only_but_requires_its_original_runtime(
    monkeypatch, trusted_actor
):
    from fastapi import FastAPI

    from app.application.aiopen import service
    from app.infrastructure.aiopen.principal_context import execution_context_scope

    spec = get_tool_action_spec("aiopen", "api_catalog")
    assert spec is not None and spec.read_only
    before = copy.deepcopy(service.AIOPEN_STATE)
    anonymous = await service.invoke_tool("api_catalog", {}, FastAPI())
    assert anonymous["error_code"] == "capability_discovery_denied"
    from app.application.agent_orchestrator import run_models

    observed_at = run_models.utc_now_iso()
    monkeypatch.setattr(run_models, "utc_now_iso", lambda: observed_at)
    with execution_context_scope(trusted_actor().context):
        first = await service.invoke_tool("api_catalog", {}, FastAPI())
        second = await service.invoke_tool("api_catalog", {}, FastAPI())
    assert first == second and first["success"] is True
    assert before == service.AIOPEN_STATE
    calls = []
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        lambda *args: calls.append(args),
    )
    result = AgentToolExecutor().execute(
        AgentStep(node_id="catalog", tool_id="aiopen", action="api_catalog"), runtime_context={}
    )
    assert result["error_code"] == "tool_entry_unsupported"
    assert result["execution_status"] == "not_started" and result["retryable"] is False
    assert calls == []


def _automatic_sql_owner(trusted_actor):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    spec = get_tool_action_spec("reports", "sales_summary")
    actor = trusted_actor(user_id=776, role="automatic-read", permissions=[spec.permission])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    step = AgentStep(
        node_id="read",
        tool_id="reports",
        action="sales_summary",
        risk="low",
        idempotent=True,
        status="failed",
        attempt_count=1,
        output={
            "success": False,
            "retryable": True,
            "failure_category": "transient",
            "error_code": "tool_unavailable",
        },
    )
    run = AgentRun(
        str(actor.user_id),
        "original read",
        status="running",
        steps=[step],
        metadata={"runtime_context": actor.context},
    )
    run.tool_calls.append(
        ToolCall(
            step_id=step.step_id,
            node_id=step.node_id,
            tool_id=step.tool_id,
            action=step.action,
            status="failed",
            output=copy.deepcopy(step.output),
            metadata={"timeout_seconds": 60},
        )
    )
    repository.save(run)
    dependencies = RuntimeDependencies(
        action_spec=get_tool_action_spec, validate=validate_tool_call, refresh_budget=lambda _: None
    )
    repair = RunRepair(repository, RunUsageLedger(dependencies), dependencies)
    return repair, run, step, actor


def test_automatic_retry_budget_and_original_deadline_survive_sql_reopen(
    trusted_actor, monkeypatch
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    monkeypatch.setattr("app.infrastructure.llm.retry_policy.retry_delay", lambda *_: 0)
    repair, run, step, actor = _automatic_sql_owner(trusted_actor)
    first_call = run.tool_calls[0].to_dict()
    identity = run.run_id, step.step_id
    for attempt in (1, 2):
        assert step.attempt_count == attempt
        assert repair.prepare_repair_or_retry(run, step, runtime_context=actor.context)
        repair.repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        run = repair.repository.get(identity[0])
        step = run.steps[0]
        assert (run.run_id, step.step_id) == identity
        assert run.tool_calls[0].to_dict() == first_call
        assert all(
            item["deadline_at"] == run.steps[0].repair_history[0]["deadline_at"]
            for item in run.steps[0].repair_history
        )
        step.attempt_count += 1
        step.status = "failed"
        step.output = copy.deepcopy(run.tool_calls[0].output)
        run.status = "running"
        run.tool_calls.append(
            ToolCall(
                step_id=step.step_id,
                node_id=step.node_id,
                tool_id=step.tool_id,
                action=step.action,
                status="failed",
                output=copy.deepcopy(step.output),
                metadata={"timeout_seconds": 60},
            )
        )
        repair.repository.save(run)
    assert not repair.prepare_repair_or_retry(run, step, runtime_context=actor.context)
    assert step.attempt_count == 3 and len(step.repair_history) == 2
    assert run.tool_calls[0].to_dict() == first_call


@pytest.mark.parametrize(
    "reason",
    [
        "expired",
        "long_cooldown",
        "budget",
        "opt_out",
        "unknown",
        "approval",
        "policy_once",
        "terminal_failed",
    ],
)
def test_automatic_retry_retains_existing_safety_and_budget_boundaries(
    reason, trusted_actor, monkeypatch
):
    repair, run, step, actor = _automatic_sql_owner(trusted_actor)
    if reason == "expired":
        run.tool_calls[0].started_at = "2000-01-01T00:00:00+00:00"
    elif reason == "long_cooldown":
        step.output["retry_after_seconds"] = 120
        run.tool_calls[0].output = copy.deepcopy(step.output)
    elif reason == "budget":
        run.metadata["ai_cost_budget_units"] = 0
    elif reason == "opt_out":
        run.metadata["plan"] = {"metadata": {"repair_overrides": {"read": {"retry": False}}}}
    elif reason == "unknown":
        step.output.update(outcome="unknown", reconciliation_required=True)
    elif reason == "approval":
        step.output.update(requires_approval=True, execution_state="waiting_approval")
    elif reason == "policy_once":
        spec = replace(get_tool_action_spec(step.tool_id, step.action), retry={"max_attempts": 1})
        repair.dependencies = replace(repair.dependencies, action_spec=lambda *_: spec)
    elif reason == "terminal_failed":
        run.status = "failed"
    repair.repository.save(run)
    slept = []
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repair.Event",
        lambda: SimpleNamespace(wait=slept.append),
    )
    before = repair.repository.get(run.run_id).to_dict()
    assert not repair.prepare_repair_or_retry(run, step, runtime_context=actor.context)
    assert slept == [] and step.repair_history == []
    assert repair.repository.get(run.run_id).to_dict() == before


@pytest.mark.parametrize("reason", ["cancel", "permission"])
def test_automatic_retry_rechecks_authority_after_backoff(reason, trusted_actor, monkeypatch):
    repair, run, step, actor = _automatic_sql_owner(trusted_actor)

    def revoke(_delay):
        if reason == "cancel":
            repair.repository.request_task_control(run.run_id, "cancel", requested_by=run.user_id)
        else:
            from app.db.models.permission import Role

            with actor.factory.begin() as db:
                role = db.query(Role).filter_by(name="automatic-read").one()
                role.permissions.clear()

    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repair.Event",
        lambda: SimpleNamespace(wait=revoke),
    )
    assert not repair.prepare_repair_or_retry(run, step, runtime_context=actor.context)
    assert step.repair_history == [] and step.attempt_count == 1


def test_stopped_stream_does_not_schedule_automatic_retry(trusted_actor):
    from app.infrastructure.chat_stream_lifetime import StreamLifetime, current_lifetime

    repair, run, step, actor = _automatic_sql_owner(trusted_actor)
    lifetime = StreamLifetime()
    lifetime.stopped.set()
    token = current_lifetime.set(lifetime)
    try:
        assert not repair.prepare_repair_or_retry(run, step, runtime_context=actor.context)
    finally:
        current_lifetime.reset(token)
    assert step.repair_history == [] and step.attempt_count == 1


def test_cancellation_during_automatic_backoff_keeps_original_task_and_never_redispatches(
    trusted_actor, monkeypatch
):
    spec = get_tool_action_spec("reports", "sales_summary")
    actor = trusted_actor(user_id=777, role="cancel-read", permissions=[spec.permission])
    repository = InMemoryAgentRunRepository()
    calls = []

    def dispatch(tool, action, params):
        calls.append(params["_runtime_context"]["run_id"])
        raise ConnectionError("read connection unavailable")

    def cancel(_delay):
        repository.request_task_control(calls[0], "cancel", requested_by=str(actor.user_id))

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repair.Event",
        lambda: SimpleNamespace(wait=cancel),
    )
    run = AgentOrchestrator(
        repository=repository, tool_executor=_InProcessExecutor()
    ).start_run_from_plan(
        user_id=str(actor.user_id),
        message="read and cancel during backoff",
        plan=PlanGraph(
            plan_id="read-cancel",
            intent="query",
            nodes=[
                WorkflowNode(node_id="read", tool_id="reports", action="sales_summary", params={})
            ],
        ),
        runtime_context=actor.context,
    )
    assert calls == [run.run_id]
    assert run.status == repository.get(run.run_id).status == "cancelled"
    assert len(run.tool_calls) == 1 and run.steps[0].repair_history == []


def test_automatic_retry_cas_loss_preserves_latest_cancelled_snapshot(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    repair, run, step, actor = _automatic_sql_owner(trusted_actor)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repair.Event",
        lambda: SimpleNamespace(wait=lambda _: None),
    )

    def cancel_before_cas(candidate, previous):
        current = repair.repository.get(run.run_id)
        current.status = "cancelled"
        repair.repository.save(current)
        return False

    monkeypatch.setattr(repair.repository, "save_if_unchanged", cancel_before_cas)
    with pytest.raises(WorkerLeaseLost):
        repair.prepare_repair_or_retry(run, step, runtime_context=actor.context)
    current = repair.repository.get(run.run_id)
    assert run.to_dict() == current.to_dict()
    assert current.status == "cancelled" and current.steps[0].repair_history == []


@pytest.mark.parametrize(
    "error,category,retryable",
    [
        (OSError(errno.ENOSPC, "disk full"), "permanent", False),
        (sqlite3.OperationalError("no such table: locked"), "permanent", False),
        (sqlite3.OperationalError("database is locked"), "transient", True),
    ],
)
def test_active_read_executor_uses_shared_cause_classification(
    error, category, retryable, trusted_actor, monkeypatch
):
    spec = get_tool_action_spec("reports", "sales_summary")
    assert spec is not None and spec.read_only
    actor = trusted_actor(user_id=775, role="read-classifier", permissions=[spec.permission])
    calls = []

    def dispatch(*args, **kwargs):
        calls.append(True)
        raise error

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    result = AgentToolExecutor().execute(
        AgentStep(node_id="read", tool_id="reports", action="sales_summary"),
        runtime_context={**actor.context, "idempotency_key": "classified-read"},
    )
    assert calls == [True]
    assert result["failure_category"] == category and result["retryable"] is retryable
    assert result.get("outcome") != "unknown"
    assert result["recovery_strategy"] == ("retry" if retryable else "stop")
