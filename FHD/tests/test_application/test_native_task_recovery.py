"""Process death, durable native checkpoints and safe same-task continuation."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import (
    AgentOrchestrator,
    AgentRun,
    SQLAlchemyAgentRunRepository,
    task_dispatcher,
    tool_permission,
)
from app.application.agent_orchestrator.approval_grant import (
    authorization_scope_hash,
    issue_approval_grant,
)
from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.stale_run_reconciler import reconcile_stale_running_runs
from app.application.agent_orchestrator.task_background import task_execution_context
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.verification_recovery import (
    recover_stopped_verification,
    verification_can_resume_checkpoint,
)
from app.application.workflow.workflow_types import (
    ApprovalRequest,
    ApprovalStatus,
    PlanGraph,
    WorkflowNode,
    plan_from_dict,
    plan_to_dict,
)
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


class _ExitingCheckpointExecutor(AgentToolExecutor):
    def execute(self, step, *, runtime_context):
        from app.application.agent_orchestrator.business_write_guard import (
            capture_worker_claim,
            owns_elt_step,
        )
        from app.application.agent_orchestrator.tool_permission import (
            begin_idempotent_replay,
            finish_idempotent_replay,
        )

        assert owns_elt_step(runtime_context) and runtime_context["durable_elt_batch"] is True
        key, replay = begin_idempotent_replay(
            runtime_context, step.tool_id, step.action, step.params
        )
        assert replay is None, replay
        fixture = os.environ["DATABASE_URL"].removeprefix("sqlite:///")
        if capture_worker_claim()[2] == 1:
            with sqlite3.connect(fixture) as db:
                db.execute("insert into elt_checkpoint_test values (1)")
            os._exit(23)
        with sqlite3.connect(fixture) as db:
            assert db.execute("select file from elt_checkpoint_test").fetchall() == [(1,)]
            db.execute("insert into elt_checkpoint_test values (2)")
        result = {"success": True, "data": {"executed_rows": 2}}
        finish_idempotent_replay(key, result)
        return result


def _run(actor, *, status="queued", completed_write=False):
    first = WorkflowNode(
        node_id="first",
        tool_id="business_db",
        action="read",
        params={"entity": "customers", "id": 1},
        risk="low",
        idempotent=True,
    )
    if completed_write:
        first = WorkflowNode(
            node_id="first",
            tool_id="sales",
            action="quote",
            risk="high",
            idempotent=False,
            params={
                "customer_id": 1,
                "items": [{"product_id": 2, "quantity": 1, "unit_price": 50}],
            },
        )
    plan = PlanGraph(
        plan_id="durable-plan",
        intent="query",
        nodes=[
            first,
            WorkflowNode(
                node_id="second",
                tool_id="business_db",
                action="read",
                params={"entity": "customers", "id": 2},
                risk="low",
                idempotent=True,
                depends_on=["first"],
            ),
        ],
    )
    run = AgentRun(
        user_id=str(actor.user_id),
        message="durable continuation",
        status=status,
        plan_id=plan.plan_id,
    )
    run.steps = [AgentOrchestrator._step_from_node(node) for node in plan.nodes]
    # Persist exactly the normalized, server-owned replay and approval contract.
    for node, step in zip(plan.nodes, run.steps, strict=True):
        node.risk, node.idempotent = step.risk, step.idempotent
    task_id = "task-" + run.run_id
    plan.metadata["source"] = "unified_task_api"
    context = {**actor.context, "conversation_id": task_id, "workspace_id": task_id}
    run.metadata.update(
        runtime_context=context,
        execution_authorization_scope=authorization_scope_hash(context),
        plan=plan_to_dict(plan),
        task_context={"task_id": task_id},
        task_request={"tool_id": first.tool_id, "action": first.action},
    )
    if completed_write:
        # A historical execution receipt is retained, but has no independent
        # business evidence and must never make the resumed task successful.
        run.steps[0].status = "completed"
        run.steps[0].output = {"success": True, "quote_id": 81}
        run.steps[1].status = "failed"
    return run


def _repositories(actor):
    return (
        SQLAlchemyAgentRunRepository(session_factory=actor.factory),
        SQLAlchemyTaskExecutionRepository(session_factory=actor.factory),
    )


def _finish_with_startup(
    monkeypatch,
    repository,
    queue,
    execute,
    run_id,
    *,
    expected_status="completed",
    expected_queue_state=None,
):
    dispatcher = task_dispatcher.AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=2,
        poll_seconds=0.02,
        orchestrator_factory=lambda repo: AgentOrchestrator(
            repository=repo, tool_executor=SimpleNamespace(execute=execute) if execute else None
        ),
    )
    monkeypatch.setattr(task_dispatcher, "get_agent_task_dispatcher", lambda: dispatcher)
    set_agent_run_repository_for_tests(repository)
    try:
        assert task_dispatcher.start_agent_task_dispatcher() is dispatcher
        started = time.monotonic()
        deadline = started + 10
        while time.monotonic() < deadline:
            state = queue.get(run_id).state
            awaiting_readback = (
                expected_status == "completed"
                and state == "blocked"
                and (repository.get(run_id).metadata.get("interrupted") or {}).get("reason")
                == "checkpoint_readback_pending"
            )
            if awaiting_readback:
                # The original dispatcher retries observer CAS conflicts every
                # 30s. Receipt projection can win the first startup observation.
                deadline = started + 40
            if state not in {"queued", "running", "claimed"} and not awaiting_readback:
                break
            time.sleep(0.02)
        stored = repository.get(run_id)
        assert stored.status == expected_status, stored.to_dict()
        assert queue.get(run_id).state == (
            expected_queue_state
            or ("succeeded" if expected_status == "completed" else expected_status)
        )
        return stored
    finally:
        dispatcher.stop()
        set_agent_run_repository_for_tests(None)


def _assert_unverified_not_replayable(repository, queue, run, actor):
    assert run.status == "blocked"
    assert queue.get(run.run_id).state == "unknown"
    assert run.metadata["verification"]["accepted"] is False
    assert not any(event.event_type == "run.completed" for event in run.events)
    before = repository.get(run.run_id).to_dict()
    execution = queue.get(run.run_id).to_dict()
    future = (datetime.now(UTC) + timedelta(seconds=120)).isoformat()
    assert queue.claim("unexpected-replay", lease_seconds=60, now=future) is None
    with pytest.raises(ValueError, match="核对"):
        AgentOrchestrator(repository=repository).retry_run(
            run.run_id,
            requested_by=str(actor.user_id),
            auto_execute=False,
            authenticated_binding=actor.principal.mod_authorization,
        )
    assert repository.get(run.run_id).to_dict() == before
    assert queue.get(run.run_id).to_dict() == execution


def test_real_executor_resumes_crashed_read_claim_under_replacement_queue_lease(
    trusted_actor, tmp_path, monkeypatch
):
    from app.db.models.purchase_unit import PurchaseUnit

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(role="admin")
    with actor.factory.begin() as db:
        db.add_all(
            PurchaseUnit(id=index, tenant_id=actor.tenant_id, unit_name=f"customer-{index}")
            for index in (1, 2)
        )
    repository, queue = _repositories(actor)
    run = repository.save(_run(actor))
    queue.enqueue(run)
    claim_path = tmp_path / "tool-claims.sqlite"
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(claim_path))
    script = tmp_path / "read_worker.py"
    script.write_text("""
import os, sys
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository, tool_permission
from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
from app.application.agent_orchestrator.task_background import task_execution_context
from app.application.agent_orchestrator.task_execution_sql_repository import SQLAlchemyTaskExecutionRepository
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
factory = sessionmaker(bind=create_engine(os.environ["DATABASE_URL"]))
repo = SQLAlchemyAgentRunRepository(session_factory=factory)
queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
execution = queue.claim("crashed-reader", lease_seconds=60)
run = repo.get(sys.argv[1])
run.status = run.steps[0].status = "running"
repo.save(run)
tool_permission.finish_idempotent_replay = lambda *args: os._exit(23)
with worker_claim_scope(repo, execution, execution.lease_owner):
    context = {**run.metadata["runtime_context"], "run_id": run.run_id,
               **task_execution_context(run, run.steps[0])}
    result = AgentToolExecutor().execute(run.steps[0], runtime_context=context)
    raise AssertionError(result)
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(Path(__file__).resolve().parents[2]), env.get("PYTHONPATH", "")))
    )
    child = subprocess.run(
        [sys.executable, str(script), run.run_id], timeout=25, capture_output=True, env=env
    )
    assert child.returncode == 23, (child.stdout.decode(), child.stderr.decode())
    with sqlite3.connect(claim_path) as db:
        old_owner, inflight = db.execute("SELECT owner, inflight FROM tool_idempotency").fetchone()
        assert inflight == 1 and ":read-lease-v1:" in old_owner
    interrupted = repository.get(run.run_id)
    assert interrupted.steps[0].status == "running"
    path = os.environ["DATABASE_URL"].removeprefix("sqlite:///")
    expired = (datetime.now(UTC) - timedelta(seconds=300)).isoformat()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE agent_runs SET updated_at=? WHERE run_id=?", (expired, run.run_id))
        db.execute(
            "UPDATE agent_task_executions SET lease_expires_at=? WHERE run_id=?",
            (expired, run.run_id),
        )
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    try:
        from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

        stored = _finish_with_startup(
            monkeypatch, repository, queue, AgentToolExecutor().execute, run.run_id
        )
        assert all(step.status == "completed" for step in stored.steps)
        assert [step.output["data"][0]["unit_name"] for step in stored.steps] == [
            "customer-1",
            "customer-2",
        ]
        for step in stored.steps:
            row = step.output["data"][0]
            assert row["tenant_id"] == actor.tenant_id
            for field in ("created_at", "updated_at"):
                assert isinstance(row[field], str) and datetime.fromisoformat(row[field])
        assert queue.get(run.run_id).execution_count == 2
        with sqlite3.connect(claim_path) as db:
            receipts = db.execute(
                "SELECT owner, inflight, output_json FROM tool_idempotency"
            ).fetchmany(3)
        assert len(receipts) == 2
        assert all(
            owner != old_owner and flag == 0 and json.loads(body)["success"]
            for owner, flag, body in receipts
        )
    finally:
        tool_permission.clear_idempotent_replay_for_tests()


def test_read_takeover_fences_live_duplicate_and_stale_worker_completion(
    trusted_actor, tmp_path, monkeypatch
):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    actor = trusted_actor(role="admin")
    repository, queue = _repositories(actor)
    run = repository.save(_run(actor))
    queue.enqueue(run)
    first = queue.claim("first", lease_seconds=60)
    path = tmp_path / "claims.sqlite"
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(path))
    context = {**actor.context, "run_id": run.run_id, **task_execution_context(run, run.steps[0])}
    params = run.steps[0].params
    try:
        with worker_claim_scope(repository, first, first.lease_owner):
            key, replay = tool_permission.begin_idempotent_replay(
                context, "business_db", "read", params
            )
            assert replay is None
            assert (
                tool_permission.begin_idempotent_replay(context, "business_db", "read", params)[1][
                    "error_code"
                ]
                == "idempotency_in_progress"
            )
        with actor.factory.begin() as db:
            from app.db.models.agent import AgentTaskExecutionRecord

            db.get(AgentTaskExecutionRecord, run.run_id).lease_expires_at = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
        second = queue.claim("second", lease_seconds=60)
        assert second.execution_count == first.execution_count + 1
        with worker_claim_scope(repository, second, second.lease_owner):
            assert tool_permission.begin_idempotent_replay(
                context, "business_db", "read", params
            ) == (key, None)
        with worker_claim_scope(repository, first, first.lease_owner):
            with pytest.raises(WorkerLeaseLost):
                tool_permission.begin_idempotent_replay(context, "business_db", "read", params)
            with pytest.raises(WorkerLeaseLost):
                tool_permission.finish_idempotent_replay(key, {"success": True, "data": ["late"]})
        with worker_claim_scope(repository, second, second.lease_owner):
            tool_permission.finish_idempotent_replay(key, {"success": True, "data": ["current"]})
        with sqlite3.connect(path) as db:
            assert json.loads(db.execute("SELECT output_json FROM tool_idempotency").fetchone()[0])[
                "data"
            ] == ["current"]
    finally:
        tool_permission.clear_idempotent_replay_for_tests()


@pytest.mark.parametrize("desktop", [False, True])
@pytest.mark.parametrize("crash_at", ["next_tool", "receipt"])
def test_process_exit_real_startup_resumes_native_checkpoint_without_repeating_receipt(
    trusted_actor,
    tmp_path,
    monkeypatch,
    desktop,
    crash_at,
):
    actor = trusted_actor(role="admin")
    repository, queue = _repositories(actor)
    run = repository.save(_run(actor))
    queue.enqueue(run)
    path = os.environ["DATABASE_URL"].removeprefix("sqlite:///")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE recovery_effects(node TEXT, key TEXT)")
    script = tmp_path / "crashing_worker.py"
    script.write_text("""
import os, sqlite3, sys, time
from types import SimpleNamespace
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.application.agent_orchestrator import AgentOrchestrator, SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator import task_dispatcher
from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.task_execution_sql_repository import SQLAlchemyTaskExecutionRepository
factory = sessionmaker(bind=create_engine(os.environ["DATABASE_URL"]))
repo = SQLAlchemyAgentRunRepository(session_factory=factory)
queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
def execute(step, *, runtime_context):
    if step.node_id == "second":
        os._exit(23)
    with sqlite3.connect(sys.argv[1]) as db:
        db.execute("INSERT INTO recovery_effects VALUES (?,?)", (step.node_id, runtime_context["idempotency_key"]))
    return {"success": True, "data": [{"id": 1}]}
def orchestrator(repository):
    service = AgentOrchestrator(repository=repository, tool_executor=SimpleNamespace(execute=execute))
    if sys.argv[2] == "receipt":
        service._step_execution.observe = lambda *a, **kw: os._exit(23)
    return service
dispatcher = task_dispatcher.AgentTaskDispatcher(
    execution_repository=queue, run_repository=repo, max_workers=1, poll_seconds=0.02,
    orchestrator_factory=orchestrator)
set_agent_run_repository_for_tests(repo)
task_dispatcher.set_agent_task_dispatcher_for_tests(dispatcher)
task_dispatcher.start_agent_task_dispatcher()
time.sleep(15)
dispatcher.stop()
raise SystemExit(99)
""")
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = os.pathsep.join(
        filter(
            None,
            (
                str(Path(__file__).resolve().parents[2]),
                child_env.get("PYTHONPATH", ""),
            ),
        )
    )
    child = subprocess.run(
        [sys.executable, str(script), path, crash_at],
        timeout=25,
        capture_output=True,
        env=child_env,
    )
    assert child.returncode == 23, (child.stdout.decode(), child.stderr.decode())
    interrupted = repository.get(run.run_id)
    receipt = copy.deepcopy(interrupted.steps[0].to_dict())
    assert receipt["status"] == "completed"
    assert interrupted.steps[1].status == ("running" if crash_at == "next_tool" else "pending")
    checkpoint_thread = interrupted.metadata["checkpoint"]["thread_id"]
    expired = (datetime.now(UTC) - timedelta(seconds=300)).isoformat()
    with sqlite3.connect(path) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (checkpoint_thread,)
            ).fetchone()[0]
            > 0
        )
        db.execute("UPDATE agent_runs SET updated_at=? WHERE run_id=?", (expired, run.run_id))
        db.execute(
            "UPDATE agent_task_executions SET lease_expires_at=? WHERE run_id=?",
            (expired, run.run_id),
        )
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1" if desktop else "0")

    def execute(step, *, runtime_context):
        with sqlite3.connect(path) as db:
            db.execute(
                "INSERT INTO recovery_effects VALUES (?,?)",
                (step.node_id, runtime_context["idempotency_key"]),
            )
        return {"success": True, "data": [{"id": 2}]}

    stored = _finish_with_startup(monkeypatch, repository, queue, execute, run.run_id)
    original_observations = receipt.pop("observations")
    preserved = stored.steps[0].to_dict()
    observations = preserved.pop("observations")
    assert preserved == receipt
    assert observations[: len(original_observations)] == original_observations
    first_call = stored.tool_calls[0]
    for observation in observations[len(original_observations) :]:
        assert observation["protocol"] == "xcagi.observation.v1"
        assert (observation["run_id"], observation["step_id"], observation["call_id"]) == (
            run.run_id,
            stored.steps[0].step_id,
            first_call.call_id,
        )
        assert {
            "kind": "tool_receipt",
            "run_id": run.run_id,
            "call_id": first_call.call_id,
            "content_sha256": first_call.metadata["verification_output_sha256"],
            "contract_sha256": first_call.metadata["verification_contract"]["contract_sha256"],
        } in observation["evidence_refs"]
    assert stored.metadata["verification"]["accepted"] is True
    assert [step.step_id for step in stored.steps] == [step.step_id for step in run.steps]
    assert stored.metadata["checkpoint"]["thread_id"] == checkpoint_thread
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT node,key FROM recovery_effects ORDER BY node").fetchmany(
            len(run.steps) + 1
        ) == [
            (step.node_id, task_execution_context(run, step)["idempotency_key"])
            for step in run.steps
        ]
    assert queue.get(run.run_id).recovery_count == 1


@pytest.fixture
def pending_read_checkpoint(trusted_actor, monkeypatch):
    """Retain the same pre-readback SQL window as the process-death regression."""
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        project_verification,
    )
    from app.application.agent_orchestrator.run_models import ToolCall
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.infrastructure.workflow.checkpoint_bridge import run_checkpoint_thread

    actor = trusted_actor(role="admin")
    repository, queue = _repositories(actor)
    run = _run(actor, status="running")
    run.metadata.update(
        execution={"state": "active"}, ai_cost_budget_units=10, ai_cost_units_total=1
    )
    run.metadata["checkpoint"] = {
        "backend": "langgraph",
        "schema_version": 1,
        "thread_id": run_checkpoint_thread(
            run, plan_from_dict(run.metadata["plan"]), parallel=False
        ),
    }
    step = run.steps[0]
    step.status, step.attempt_count = "completed", 1
    step.output = {"success": True, "data": [{"id": 1}]}
    call = ToolCall(
        step_id=step.step_id,
        node_id=step.node_id,
        tool_id=step.tool_id,
        action=step.action,
        params=copy.deepcopy(step.params),
        status="completed",
        output=copy.deepcopy(step.output),
        metadata={
            "attempt_count": 1,
            "idempotency_key": task_execution_context(run, step)["idempotency_key"],
        },
    )
    run.tool_calls.append(call)
    freeze_verification_contract(
        run,
        step,
        call,
        get_tool_action_spec(step.tool_id, step.action),
        run.metadata["runtime_context"],
    )
    bind_execution_receipt(call)
    project_verification(run)
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("interrupted-reader", lease_seconds=60)
    assert claim is not None
    expired = (datetime.now(UTC) - timedelta(seconds=300)).isoformat()
    with actor.factory.begin() as db:
        db.get(AgentRunRecord, run.run_id).updated_at = expired
        db.get(AgentTaskExecutionRecord, run.run_id).lease_expires_at = expired
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    return actor, run, repository, queue


def test_checkpoint_readback_keeps_original_identity_when_observation_is_repaired(
    pending_read_checkpoint,
):
    _, run, repository, queue = pending_read_checkpoint
    assert reconcile_stale_running_runs() == 1
    repaired = repository.get(run.run_id)
    from app.application.agent_orchestrator.observation_contract import recover_tool_observations

    assert recover_tool_observations(repaired) == 1
    repository.save(repaired)
    result = recover_stopped_verification(run.run_id, repository=repository)
    after = repository.get(run.run_id)
    assert result == {"status": "queued", "reason_code": "verified_checkpoint_receipts"}
    assert after.status == queue.get(run.run_id).state == "queued"
    assert [step.to_dict() for step in after.steps] == [step.to_dict() for step in repaired.steps]
    assert after.tool_calls[0].call_id == run.tool_calls[0].call_id
    assert after.metadata["checkpoint"] == run.metadata["checkpoint"]
    assert after.metadata["runtime_context"] == run.metadata["runtime_context"]
    assert after.metadata["ai_cost_budget_units"] == 10
    assert after.metadata["ai_cost_units_total"] == 1
    assert queue.get(run.run_id).execution_count == 1
    assert queue.get(run.run_id).recovery_count == 1


@pytest.mark.parametrize(
    "change",
    [
        "failed",
        "inconclusive",
        "source",
        "lease",
        "generation",
        "authorization",
        "budget",
        "task_owner",
    ],
)
def test_checkpoint_readback_fences_verdict_source_authority_and_original_worker(
    pending_read_checkpoint,
    monkeypatch,
    change,
):
    from app.db.models.user import Session as UserSession

    actor, run, repository, queue = pending_read_checkpoint
    observed = []

    def readback(**kwargs):
        observed.append(kwargs["call"].call_id)
        if change in {"failed", "inconclusive"}:
            return {"status": change, "code": "source_mismatch_or_unavailable", "checks": []}
        if change == "lease":
            with actor.factory.begin() as db:
                execution = db.get(AgentTaskExecutionRecord, run.run_id)
                execution.lease_owner = "replacement-owner"
                execution.lease_expires_at = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
        return {
            "status": "verified",
            "code": "independent_source_matched",
            "checks": [
                {
                    "check_id": "readback",
                    "status": "passed",
                    "source": "test_source",
                    "evidence": {"id": 1},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )
    assert reconcile_stale_running_runs() == 1
    before = repository.get(run.run_id)
    assert before.status == queue.get(run.run_id).state == "blocked"
    if change in {"source", "budget"}:
        changed = copy.deepcopy(before)
        if change == "source":
            changed.metadata["plan"]["metadata"]["changed_after_restart"] = True
        else:
            changed.metadata["ai_cost_budget_units"] = 100
        repository.save(changed)
    elif change in {"generation", "authorization", "task_owner"}:
        with actor.factory.begin() as db:
            if change == "generation":
                db.get(AgentTaskExecutionRecord, run.run_id).execution_count += 1
            elif change == "authorization":
                db.delete(db.get(UserSession, actor.session_row_id))
            else:
                task = db.query(AgentTaskRecord).filter_by(active_run_id=run.run_id).one()
                task.active_run_id = "newer-original-task-attempt"
    result = recover_stopped_verification(run.run_id, repository=repository)
    after = repository.get(run.run_id)
    assert result["status"] != "queued", result
    assert after.status == queue.get(run.run_id).state == "blocked"
    assert [step.to_dict() for step in after.steps] == [step.to_dict() for step in before.steps]
    assert len(after.tool_calls) == 1
    assert observed == ([] if change == "authorization" else [run.tool_calls[0].call_id])
    assert queue.claim("must-not-run", lease_seconds=60) is None
    if change in {"failed", "inconclusive"}:
        assert result == {"status": "pending", "reason_code": "evidence_pending"}
        assert after.metadata["verification"]["accepted"] is False
        assert queue.get(run.run_id).execution_count == 1
    if change == "lease":
        assert queue.get(run.run_id).lease_owner == "replacement-owner"
        assert after.metadata["verification"]["accepted"] is False


@pytest.mark.parametrize(
    "unsafe", ["unknown", "write", "approval", "started", "retry_limit", "checkpoint"]
)
def test_checkpoint_readback_cannot_expand_original_retry_eligibility(
    pending_read_checkpoint,
    unsafe,
):
    from app.domain.task_lifecycle.machine import DEFAULT_MAX_ATTEMPTS

    actor, run, repository, queue = pending_read_checkpoint
    if unsafe == "retry_limit":
        with actor.factory.begin() as db:
            db.get(AgentTaskExecutionRecord, run.run_id).execution_count = DEFAULT_MAX_ATTEMPTS
    else:
        changed = repository.get(run.run_id)
        if unsafe == "unknown":
            changed.metadata["non_retryable"] = True
        elif unsafe == "write":
            changed.steps[1].idempotent = False
            changed.metadata["plan"]["nodes"][1]["idempotent"] = False
        elif unsafe == "approval":
            changed.metadata["plan"]["metadata"]["approval_required_node_ids"] = ["second"]
        elif unsafe == "started":
            changed.steps[1].attempt_count = 1
        else:
            changed.metadata["checkpoint"]["thread_id"] = "agent:another-run"
        repository.save(changed)
        with actor.factory.begin() as db:
            db.get(AgentRunRecord, run.run_id).updated_at = (
                datetime.now(UTC) - timedelta(seconds=300)
            ).isoformat()
    assert reconcile_stale_running_runs() == 1
    after = repository.get(run.run_id)
    assert after.status in {"failed", "unknown"}
    assert not (after.metadata.get("interrupted") or {}).get("checkpoint_readback_sha256")
    assert not verification_can_resume_checkpoint(after)
    assert len(after.tool_calls) == 1 and after.steps[1].status == "pending"


@pytest.mark.parametrize("open_effect", [False, True])
@pytest.mark.parametrize("approval_source", ["grant", "workspace", "workspace_legacy"])
def test_restart_preserves_exact_queued_approval_before_first_write(
    trusted_actor, monkeypatch, open_effect, approval_source
):
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.workflow.approval_persistence import (
        claim_agent_approval,
        persist_agent_run_link,
        persist_workflow_approval,
    )
    from app.infrastructure.tenant_scope import tenant_scope

    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    actor = trusted_actor(role="admin")
    repository, queue = _repositories(actor)
    node = WorkflowNode(
        "import",
        "elt_import",
        "execute",
        {"file_paths": ["648777a2-83cb-4b1d-b20f-8370b498032b"]},
        risk="high",
    )
    plan = PlanGraph("queued-import", "导入", nodes=[node])
    plan.metadata["approval_required_node_ids"] = [node.node_id]
    if approval_source != "grant":
        plan.metadata["durable_elt_batch"] = True
    legacy = approval_source == "workspace_legacy"
    parent = None
    if legacy:
        parent = repository.save(AgentRun(str(actor.user_id), "原导入", status="blocked"))
        plan.plan_id = f"continue-{parent.run_id}"
        plan.metadata.update(
            source="elt_batch_continuation",
            continued_from_run_id=parent.run_id,
            legacy_elt_tail_recheck=True,
        )
    step = AgentOrchestrator._step_from_node(node)
    step.status = "waiting_user"
    step.risk = "high"
    node.idempotent = step.idempotent
    run = AgentRun(
        user_id=str(actor.user_id),
        message=plan.intent,
        status="waiting_user",
        plan_id=plan.plan_id,
        steps=[step],
    )
    run.metadata.update(
        plan=plan_to_dict(plan),
        runtime_context=actor.context,
        execution_authorization_scope=authorization_scope_hash(actor.context),
    )
    if parent is not None:
        run.metadata["task_context"] = {
            "task_id": parent.run_id,
            "parent_run_id": parent.run_id,
            "root_run_id": parent.run_id,
            "attempt": 2,
        }
    repository.save(run)
    queue.get(run.run_id)
    if approval_source != "grant":
        request = ApprovalRequest(
            "workspace-task",
            plan.plan_id,
            node.node_id,
            node.tool_id,
            node.action,
            node.params,
            ApprovalStatus.PENDING,
            datetime.now(UTC),
            tenant_id=actor.tenant_id,
        )
        monkeypatch.setattr(
            "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
            lambda: queue,
        )
        notified = []
        monkeypatch.setattr(
            task_dispatcher, "notify_agent_task_dispatcher", lambda: notified.append(1)
        )
        service = AgentOrchestrator(repository=repository)
        args = {
            "approved_by": run.user_id,
            "approved_step_id": step.step_id,
            "approval_request_id": request.request_id,
        }
        with tenant_scope(actor.tenant_id):
            assert persist_workflow_approval(
                request, actor.context, flow_key="import-test", plan=plan
            )
            assert persist_agent_run_link(
                request.request_id, agent_run_id=run.run_id, approved_step_id=step.step_id
            )
            assert service.continue_run(run.run_id, **args) is None
            assert (
                repository.get(run.run_id).status == "waiting_user"
                and queue.get(run.run_id) is None
            )
            assert claim_agent_approval(
                request.request_id, agent_run_id=run.run_id, approved_step_id=step.step_id
            )
            if parent is not None:
                lineage = {
                    "task_id": parent.run_id,
                    "root_run_id": parent.run_id,
                    "task_attempt": 2,
                }
                checked = []
                pinned = copy.deepcopy(plan)

                def readback(source, context):
                    checked.append(source.run_id)
                    assert context["_actor_authorization"] == actor.context["_actor_authorization"]
                    return pinned, lineage

                monkeypatch.setattr(
                    "app.application.elt.batch_continuation.build_legacy_batch_continuation",
                    readback,
                )
                pinned.nodes[0].params["file_paths"] = ["648777a2-83cb-4b1d-b20f-8370b498032c"]
                assert service.continue_run(run.run_id, **args) is None
                assert repository.get(run.run_id).status == "waiting_user"
                assert queue.get(run.run_id) is None and notified == []
                pinned.nodes[0].params["file_paths"] = node.params["file_paths"]
            approved = service.continue_run(run.run_id, **args)
            if parent is not None:
                assert checked == [parent.run_id, parent.run_id]
        assert notified == [1]
        assert approved.metadata["approval_receipt"]["queue_approval"] == "workspace_claim"
    else:
        grant = issue_approval_grant(run, principal_id=run.user_id)
        approved = approve_and_enqueue(
            repository,
            queue,
            run_id=run.run_id,
            token=grant["grant"],
            principal_id=run.user_id,
            runtime_context={},
        )
    assert approved.status == queue.get(run.run_id).state == "queued"
    assert approved.metadata["approval_receipt"]["step_id"] == step.step_id
    assert "grant" not in approved.metadata["approval_receipt"]

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import SQLAlchemyTaskExecutionRepository
factory = sessionmaker(bind=create_engine(os.environ["DATABASE_URL"]))
repo = SQLAlchemyAgentRunRepository(session_factory=factory)
queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
run = repo.get(sys.argv[1])
claim = queue.claim("crashed", lease_seconds=60)
assert claim.run_id == run.run_id
run.status = run.metadata["dispatch"]["state"] = "running"
if sys.argv[2] == "True":
    run.steps[0].status = "running"
    assert queue.mark_open_effect(
        run.run_id, run.steps[0].step_id,
        owner_id=claim.lease_owner, execution_count=claim.execution_count)
repo.save(run)
os._exit(23)
""",
            run.run_id,
            str(open_effect),
        ],
        timeout=25,
        capture_output=True,
    )
    assert child.returncode == 23, child.stderr.decode()

    if open_effect and approval_source == "grant":
        set_agent_run_repository_for_tests(repository)
        try:
            assert reconcile_stale_running_runs() == 1
            stored = repository.get(run.run_id)
            assert stored.metadata["recovery"]["step_ids"] == [step.step_id]
            assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"
            assert queue.claim("replacement", lease_seconds=60) is None
        finally:
            set_agent_run_repository_for_tests(None)
        return

    calls = []

    def execute(resumed_step, *, runtime_context):
        calls.append((resumed_step.step_id, runtime_context["idempotency_key"]))
        if open_effect:
            return {"success": False, "outcome": "unknown", "reconciliation_required": True}
        return {"success": True, "data": {"executed_rows": 1}}

    if open_effect:
        set_agent_run_repository_for_tests(repository)
        try:
            assert reconcile_stale_running_runs() == 1
            claimed = queue.claim("replacement", lease_seconds=60)
            dispatcher = task_dispatcher.AgentTaskDispatcher(
                execution_repository=queue,
                run_repository=repository,
                orchestrator_factory=lambda repo: AgentOrchestrator(
                    repository=repo,
                    tool_executor=SimpleNamespace(execute=execute),
                ),
            )
            dispatcher._execute_claim(claimed, "replacement")
            assert queue.claim("second-replacement", lease_seconds=60) is None
            stored = repository.get(run.run_id)
            assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"
        finally:
            set_agent_run_repository_for_tests(None)
    else:
        stored = _finish_with_startup(
            monkeypatch,
            repository,
            queue,
            execute,
            run.run_id,
            expected_status="blocked",
            expected_queue_state="unknown",
        )
        _assert_unverified_not_replayable(repository, queue, stored, actor)
        assert stored.steps[0].output == {"success": True, "data": {"executed_rows": 1}}
        assert (
            stored.tool_calls[-1].metadata["verification"]["code"] == "result_verifier_unavailable"
        )
        assert stored.tool_calls[-1].output == stored.steps[0].output
        assert queue.get(run.run_id).last_error_code == "needs_verification"
        assert not queue.get(run.run_id).finished_at
        assert queue.claim("another-replacement", lease_seconds=60, run_id=run.run_id) is None
        with pytest.raises(ValueError, match="人工核对"):
            AgentOrchestrator(repository=repository).retry_run(run.run_id)
    assert (
        approved.metadata["approval_receipt"].items() <= stored.metadata["approval_receipt"].items()
    )
    assert calls == [(step.step_id, task_execution_context(run, step)["idempotency_key"])]
    assert queue.get(run.run_id).execution_count == 2
