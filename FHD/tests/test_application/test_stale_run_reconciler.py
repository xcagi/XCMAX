"""启动对账收敛中断任务，保留持久队列、有效租约和恢复前的真实回执。"""

from __future__ import annotations

import importlib
import json
import sqlite3
import subprocess
import sys
import threading
import types
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentRun, SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.run_repository import (
    set_agent_run_repository_for_tests,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.db_base import Base
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import receipt_task as receipt_task
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)

reconciler = importlib.import_module("app.application.agent_orchestrator.stale_run_reconciler")
task_dispatcher = importlib.import_module("app.application.agent_orchestrator.task_dispatcher")


@pytest.fixture(autouse=True)
def _offline_recovery(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("restart recovery tests prohibit network/model access")

    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)


def _iso(offset_seconds: float = 0.0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=offset_seconds)).isoformat()


def _backdate_run(factory, run_id: str, *, status: str, updated_at: str) -> None:
    from app.db.models.agent import AgentRunRecord

    with factory.begin() as db:
        record = db.get(AgentRunRecord, run_id)
        payload = json.loads(record.payload_json or "{}")
        payload["status"] = status
        payload["updated_at"] = updated_at
        record.status = status
        record.payload_json = json.dumps(payload, ensure_ascii=False, default=str)
        record.updated_at = updated_at


def _make_repo(tmp_path, name: str):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    # 显式注册模型，并补齐启动对账所需的队列租约表。
    import app.db.models.agent

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    return engine, factory, SQLAlchemyAgentRunRepository(session_factory=factory)


@pytest.fixture
def safe_checkpoint(tmp_path, monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
    from app.db.models.agent import AgentTaskExecutionRecord

    monkeypatch.delenv("XCAGI_DESKTOP_MODE", raising=False)
    engine, factory, repo = _make_repo(tmp_path, "safe-checkpoint.db")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    plan = PlanGraph(
        plan_id="original-plan",
        intent="query",
        nodes=[
            WorkflowNode(
                node_id=f"read-{index}",
                tool_id="business_db",
                action="read",
                params={"entity": "customers", "id": index},
                risk="low",
                idempotent=True,
            )
            for index in (1, 2)
        ],
    )
    run = AgentRun(
        user_id="owner", message="resume original reads", status="running", plan_id=plan.plan_id
    )
    run.steps = [AgentOrchestrator._step_from_node(node) for node in plan.nodes]
    run.steps[0].status, run.steps[0].output = "completed", {"success": True, "count": 7}
    run.steps[1].status = "running"
    run.metadata.update(
        plan=plan_to_dict(plan),
        runtime_context={"tenant_id": "7"},
        task_context={"task_id": "original-task"},
        ai_budget={"used": 2, "maximum": 3},
    )
    repo.save(run)
    queue.enqueue(run)
    assert queue.claim("old-worker", lease_seconds=30) is not None
    with factory.begin() as db:
        db.get(AgentTaskExecutionRecord, run.run_id).lease_expires_at = _iso(-300)
    _backdate_run(factory, run.run_id, status="running", updated_at=_iso(-300))
    set_agent_run_repository_for_tests(repo)
    try:
        yield types.SimpleNamespace(repo=repo, queue=queue, factory=factory, run_id=run.run_id)
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_safe_checkpoint_validates_original_lease_before_requeue(safe_checkpoint, monkeypatch):
    from app.db.models.agent import AgentTaskExecutionRecord

    state = safe_checkpoint
    before = state.repo.get(state.run_id)
    validate = reconciler.validate_checkpoint_recovery
    observations = []

    def verify_before_reset(db, candidate, previous, *, now):
        lease = db.get(AgentTaskExecutionRecord, state.run_id)
        observations.append((lease.state, lease.lease_owner, previous.status))
        assert lease.lease_expires_at <= now
        validate(db, candidate, previous, now=now)

    monkeypatch.setattr(reconciler, "validate_checkpoint_recovery", verify_before_reset)
    assert reconciler.reconcile_stale_running_runs() == 1
    recovered = state.repo.get(state.run_id)
    assert observations == [("running", "old-worker", "running")]
    assert recovered.status == "queued"
    assert recovered.steps[0].to_dict() == before.steps[0].to_dict()
    assert recovered.steps[1].status == "pending"
    assert recovered.metadata["ai_budget"] == before.metadata["ai_budget"]
    assert recovered.metadata["plan"] == before.metadata["plan"]
    queued = state.queue.get(state.run_id)
    assert queued.state == "queued" and queued.recovery_count == 1
    assert not queued.lease_owner
    assert state.queue.claim("new-worker", run_id=state.run_id, lease_seconds=30) is not None


def test_checkpoint_run_and_queue_roll_back_together(safe_checkpoint, monkeypatch):
    state = safe_checkpoint
    run_before = state.repo.get(state.run_id).to_dict()
    queue_before, history = (
        state.queue.get(state.run_id).to_dict(),
        state.queue.lifecycle(state.run_id),
    )
    enqueue = SQLAlchemyTaskExecutionRepository.enqueue_in_session

    def interrupted_enqueue(self, db, run, **kwargs):
        enqueue(self, db, run, **kwargs)
        raise RuntimeError("injected interruption after queue staging")

    monkeypatch.setattr(
        SQLAlchemyTaskExecutionRepository, "enqueue_in_session", interrupted_enqueue
    )
    with pytest.raises(RuntimeError, match="injected interruption"):
        reconciler.reconcile_stale_running_runs()
    assert state.repo.get(state.run_id).to_dict() == run_before
    assert state.queue.get(state.run_id).to_dict() == queue_before
    assert state.queue.lifecycle(state.run_id) == history


@pytest.mark.parametrize(
    "fault",
    ["ordinary_save", "live_lease", "unknown_effect", "receipt", "approval", "budget", "cancel"],
)
def test_checkpoint_recovery_seam_rejects_missing_or_changed_evidence(safe_checkpoint, fault):
    import copy

    from app.application.agent_orchestrator.run_lifecycle import prepare_safe_continuation
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook

    state = safe_checkpoint
    if fault == "live_lease":
        with state.factory.begin() as db:
            db.get(AgentTaskExecutionRecord, state.run_id).lease_expires_at = _iso(300)
    elif fault == "unknown_effect":
        with state.factory.begin() as db:
            book = SessionBook(db)
            body = book.get("agent", "7", state.run_id)
            body["effects"] = ["unconfirmed-write"]
            book.put("agent", "7", state.run_id, body)
    elif fault == "cancel":
        state.repo.request_task_control(state.run_id, "cancel", requested_by="owner")
    before = state.repo.get(state.run_id)
    queue_before, history = (
        state.queue.get(state.run_id).to_dict(),
        state.queue.lifecycle(state.run_id),
    )
    candidate = copy.deepcopy(before)
    prepare_safe_continuation(candidate, requested_by="startup", reason="process_restart")
    if fault == "receipt":
        candidate.steps[0].output["count"] = 99
    elif fault == "approval":
        candidate.metadata["approval_receipt"] = {"approved_by": "invented"}
    elif fault == "budget":
        candidate.metadata["ai_budget"]["used"] = 0
    with pytest.raises(ValueError):
        with state.repo.transaction() as db:
            state.repo.save_in_session(
                db,
                candidate,
                **({} if fault == "ordinary_save" else {"checkpoint_recovery_at": _iso()}),
            )
    assert state.repo.get(state.run_id).to_dict() == before.to_dict()
    assert state.queue.get(state.run_id).to_dict() == queue_before
    assert state.queue.lifecycle(state.run_id) == history


def test_interrupted_running_run_and_task_are_converged(tmp_path, monkeypatch) -> None:
    from app.application.agent_orchestrator import run_terminal_metrics

    terminal = []
    monkeypatch.setattr(
        run_terminal_metrics, "observe_run_terminal", lambda **kw: terminal.append(kw)
    )
    engine, factory, repo = _make_repo(tmp_path, "stale.db")
    try:
        set_agent_run_repository_for_tests(repo)
        run = AgentRun(
            user_id="u1",
            message="给 R2验收客户有限公司 生成送货单",
            status="running",
            intent="shipment_orders_generate",
        )
        run.metadata["task_context"] = {"task_id": "task-stale"}
        repo.save(run)
        stale_at = _iso(-300)
        _backdate_run(factory, run.run_id, status="running", updated_at=stale_at)

        reconciled = reconciler.reconcile_stale_running_runs(stale_after_seconds=60, now=_iso())

        assert reconciled == 1
        stored = repo.get(run.run_id)
        assert stored is not None
        assert stored.status == "failed"
        assert stored.metadata["interrupted"]["error_code"] == "interrupted_by_restart"
        assert stored.metadata["interrupted"]["previous_status"] == "running"
        transition = stored.events[-1]
        assert transition.event_type == "run.state_changed"
        assert (transition.data["from_status"], transition.data["to_status"]) == (
            "running",
            "failed",
        )
        assert transition.data["reason_code"] == "interrupted_by_restart"
        assert transition.data["reason_event_id"] == stored.events[-2].event_id
        assert stored.events[-2].event_type == "run.interrupted"
        assert terminal == [{"status": "failed"}]
        assert reconciler.reconcile_stale_running_runs(stale_after_seconds=60, now=_iso()) == 0
        assert terminal == [{"status": "failed"}]
        task = repo.get_task(user_id="u1", task_id="task-stale", tenant_id="")
        assert task is not None
        assert task.status == "failed"
        assert task.attention_state == "failed"
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_restore_keeps_completed_backup_receipt_and_later_tasks(tmp_path, monkeypatch):
    import sqlite3

    from app.application.agent_orchestrator.run_models import AgentStep, ToolCall
    from app.domain.shared_services.database_service import DatabaseService

    engine, factory, repo = _make_repo(tmp_path, "restore-audit.db")
    service = DatabaseService()
    live = tmp_path / "restore-audit.db"
    monkeypatch.setattr(service, "_get_db_path", lambda: str(live))
    monkeypatch.setattr(service, "_get_backup_dir", lambda: str(tmp_path))
    try:
        set_agent_run_repository_for_tests(repo)
        with engine.begin() as db:
            db.exec_driver_sql("pragma journal_mode=wal")
            db.exec_driver_sql("create table restore_probe(price real)")
            db.exec_driver_sql("insert into restore_probe values(12.5)")
        step = AgentStep("backup", "system_maintenance", "backup_database", status="running")
        run = AgentRun(
            user_id="2",
            message="备份数据库",
            intent="database_backup",
            status="running",
        )
        run.steps = [step]
        repo.save(run)
        snapshot = service.backup_database()
        assert snapshot["success"] is True
        step.status = "completed"
        step.output = {"success": True, "filename": snapshot["filename"]}
        run.tool_calls = [
            ToolCall(
                step.step_id,
                "backup",
                "system_maintenance",
                "backup_database",
                status="completed",
                output=step.output,
            )
        ]
        run.status = "completed"
        repo.save(run)
        queued = AgentRun(user_id="other", message="稍后执行", status="queued")
        repo.save(queued)
        failed = AgentRun(
            user_id="2", message="原始失败", status="failed", error="审批请求创建失败"
        )
        repo.save(failed)
        receipts = {item.run_id: repo.get(item.run_id).to_dict() for item in (run, queued, failed)}
        with engine.begin() as db:
            db.exec_driver_sql("update restore_probe set price=13.75")
        assert service.restore_database(snapshot["file_path"])["success"] is True
        assert reconciler.reconcile_stale_running_runs(now=_iso(300)) == 0
        for item in (run, queued, failed):
            assert repo.get(item.run_id).to_dict() == receipts[item.run_id]
            assert (
                repo.get_task(user_id=item.user_id, task_id=item.run_id, tenant_id="").status
                == item.status
            )
        with sqlite3.connect(live) as reopened:
            assert reopened.execute("select price from restore_probe").fetchone()[0] == 12.5
            assert reopened.execute("pragma integrity_check").fetchone()[0] == "ok"
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_recoverable_queue_and_live_lease_are_left_alone(tmp_path) -> None:
    engine, factory, repo = _make_repo(tmp_path, "keep.db")
    try:
        set_agent_run_repository_for_tests(repo)
        queued = AgentRun(user_id="u1", message="排队中的任务", status="queued")
        repo.save(queued)
        _backdate_run(factory, queued.run_id, status="queued", updated_at=_iso(-600))

        leased = AgentRun(user_id="u1", message="租约仍有效", status="running")
        from app.application.agent_orchestrator.run_models import AgentStep

        leased.steps = [AgentStep("write", "sales", "quote", status="running")]
        repo.save(leased)
        executions = SQLAlchemyTaskExecutionRepository(session_factory=factory)
        executions.enqueue(leased)
        assert executions.claim("owner-1", lease_seconds=600) is not None
        _backdate_run(factory, leased.run_id, status="running", updated_at=_iso(-600))

        fresh = AgentRun(user_id="u1", message="刚开始运行", status="running")
        repo.save(fresh)

        assert reconciler.reconcile_stale_running_runs(stale_after_seconds=60, now=_iso()) == 0
        assert repo.get(queued.run_id).status == "queued"
        assert repo.get(leased.run_id).status == "running"
        assert "non_retryable" not in repo.get(leased.run_id).metadata
        assert repo.get(fresh.run_id).status == "running"
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


@pytest.mark.parametrize("runtime_type", ["", "xiaox"])
def test_desktop_restart_interrupts_fresh_lease_without_reclaim(
    tmp_path, monkeypatch, runtime_type
) -> None:
    """桌面进程重启不得把仍标着有效租约的在途任务自动重放。"""
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    engine, factory, repo = _make_repo(tmp_path, "desktop-restart.db")
    try:
        set_agent_run_repository_for_tests(repo)
        from app.application.agent_orchestrator.run_models import AgentStep

        run = AgentRun(user_id="u1", message="生成送货单", status="running")
        run.metadata["runtime_type"] = runtime_type
        run.steps = [AgentStep("write", "sales", "shipment", status="running", idempotent=True)]
        run.metadata["task_context"] = {"task_id": "task-live"}
        repo.save(run)
        executions = SQLAlchemyTaskExecutionRepository(session_factory=factory)
        executions.enqueue(run)
        claimed = executions.claim("owner-dead", lease_seconds=600)
        assert claimed is not None and claimed.recovery_count == 0

        assert reconciler.reconcile_stale_running_runs(stale_after_seconds=60, now=_iso()) == 1
        stored = repo.get(run.run_id)
        assert stored is not None
        assert stored.status == "unknown"
        assert stored.metadata["interrupted"]["error_code"] == "interrupted_by_restart"
        assert repo.get_task(user_id="u1", task_id="task-live", tenant_id="").status == "unknown"
        again = executions.claim("owner-new", lease_seconds=30)
        assert again is None
        parked = executions.get(run.run_id)
        assert parked is not None
        assert parked.state == "unknown"
        assert parked.last_error_code == "needs_verification"
        assert parked.recovery_count == 0
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_desktop_restart_preserves_xiaox_parent_parked_on_child_receipt(
    receipt_task, monkeypatch
) -> None:
    from app.infrastructure.xiaox.receipt_projection import refresh_xiaox_receipts

    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    state = receipt_task
    state.complete_child()
    parent = refresh_xiaox_receipts(
        state.repository.get(state.parent_id), repository=state.repository
    )
    assert parent.status == "running"
    assert parent.final_output["xiaox_result"]["exit_status"] == "continuation_pending"
    _backdate_run(state.actor.factory, parent.run_id, status="running", updated_at=_iso(-300))
    before = state.repository.get(parent.run_id).to_dict()
    journal = state.queue.lifecycle(parent.run_id)

    assert reconciler.reconcile_stale_running_runs(now=_iso()) == 0
    assert state.repository.get(parent.run_id).to_dict() == before
    assert state.queue.get(parent.run_id).state == "waiting_approval"
    assert state.queue.lifecycle(parent.run_id) == journal
    assert state.queue.claim("must-not-replay", lease_seconds=30) is None
    assert state.effect_count() == 1 and state.resume_count == 0


@pytest.mark.parametrize("new_status", ["running", "waiting_user", "paused"])
def test_old_attempt_reconciliation_preserves_current_task_projection(tmp_path, new_status):
    engine, factory, repo = _make_repo(tmp_path, "old-attempt.db")
    try:
        set_agent_run_repository_for_tests(repo)
        old = AgentRun(user_id="owner", message="original attempt", status="running")
        old.metadata["task_context"] = {"task_id": "same-task", "attempt": 1}
        old.add_event("run.created", "original attempt")
        repo.save(old)
        _backdate_run(factory, old.run_id, status="running", updated_at=_iso(-300))
        current = AgentRun(user_id="owner", message="current attempt", status=new_status)
        current.metadata["task_context"] = {"task_id": "same-task", "attempt": 2}
        repo.save(current)
        before = repo.get_task(user_id="owner", task_id="same-task", tenant_id="").to_dict()

        assert reconciler.reconcile_stale_running_runs() == 1
        assert repo.get(old.run_id).status == "failed"
        assert repo.get(current.run_id).status == new_status
        assert repo.get_task(user_id="owner", task_id="same-task", tenant_id="").to_dict() == before
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_restart_event_and_task_commit_atomically_and_survive_reopen(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError

    path = tmp_path / "restart-event.db"
    engine, factory, repo = _make_repo(tmp_path, path.name)
    try:
        set_agent_run_repository_for_tests(repo)
        run = AgentRun(user_id="owner", message="interrupted before planning", status="running")
        run.add_event("run.created", "original request")
        repo.save(run)
        _backdate_run(factory, run.run_id, status="running", updated_at=_iso(-300))
        before = repo.get(run.run_id).to_dict()
        original_save = repo.save_in_session

        def interrupt_commit(db, candidate, **kwargs):
            original_save(db, candidate, **kwargs)
            if any(event.event_type == "run.interrupted" for event in candidate.events):
                raise OperationalError("injected commit interruption", {}, RuntimeError("lost"))

        with monkeypatch.context() as context:
            context.setattr(repo, "save_in_session", interrupt_commit)
            with pytest.raises(OperationalError, match="injected commit interruption"):
                reconciler.reconcile_stale_running_runs()
        assert repo.get(run.run_id).to_dict() == before
        assert repo.get_task(user_id="owner", task_id=run.run_id, tenant_id="").status == "running"

        assert reconciler.reconcile_stale_running_runs() == 1
        assert reconciler.reconcile_stale_running_runs() == 0
        reopened = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
        stored = reopened.get(run.run_id)
        assert stored.status == "failed"
        original_events = before["events"]
        assert [
            event.to_dict() for event in stored.events[: len(original_events)]
        ] == original_events
        assert [event.event_type for event in stored.events[len(original_events) :]] == [
            "run.interrupted",
            "run.state_changed",
        ]
        interruption, transition = stored.events[-2:]
        assert transition.data["reason_event_id"] == interruption.event_id
        assert transition.data["reason_code"] == "interrupted_by_restart"
        assert (transition.data["from_status"], transition.data["to_status"]) == (
            "running",
            "failed",
        )
        assert transition.data["sequence"] == 2
        assert interruption.data["error_code"] == "interrupted_by_restart"
        assert (interruption.data["previous_status"], interruption.data["status"]) == (
            "running",
            "failed",
        )
        assert interruption.data["reconciled_at"] == stored.metadata["interrupted"]["reconciled_at"]
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_long_xiaox_child_wait_is_not_an_expired_human_approval(tmp_path):
    from app.application.agent_orchestrator.task_context import apply_task_context, task_context_of

    engine, factory, repo = _make_repo(tmp_path, "waiting-dependency.db")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory, approval_timeout_seconds=1)
    try:
        parent = AgentRun(user_id="owner", message="original delegated task", status="running")
        parent.metadata["runtime_type"] = "xiaox"
        parent.metadata["runtime_context"] = {"tenant_id": "7", "user_id": "owner"}
        apply_task_context(parent, parent.metadata["runtime_context"])
        repo.save(parent)
        queue.enqueue(parent)
        claim = queue.claim("parent-worker", lease_seconds=60)
        parked = queue.finish(
            parent.run_id,
            claim.lease_owner,
            "waiting_approval",
            execution_count=claim.execution_count,
        )
        child = AgentRun(user_id="owner", message="human approval", status="waiting_user")
        child.metadata["runtime_context"] = {
            **parent.metadata["runtime_context"],
            "parent_run_id": parent.run_id,
            "parent_task_id": task_context_of(parent)["task_id"],
        }
        apply_task_context(child, child.metadata["runtime_context"])
        repo.save(child)
        assert repo.get(child.run_id).metadata["subtask_contract"]["parent_run_id"] == parent.run_id
        assert child.run_id in repo.get(parent.run_id).metadata["child_results"]
        queue.enqueue_waiting_approval(child, approver="owner")
        future = (datetime.fromisoformat(parked.updated_at) + timedelta(days=2)).isoformat()

        assert queue.claim("next-worker", lease_seconds=30, now=future) is None
        assert queue.get(parent.run_id).state == "waiting_approval"
        assert not queue.get(parent.run_id).finished_at
        assert queue.get(child.run_id).state == "rejected"
        assert queue.get(child.run_id).last_error_code == "approval_timeout"
        assert repo.get(parent.run_id).status == "running"
    finally:
        engine.dispose()


def test_dispatcher_reconciles_before_it_starts_dispatching(monkeypatch) -> None:
    """对账必须发生在 dispatcher 开始认领执行之前，否则中断任务会被并发改写。"""
    calls: list[str] = []
    monkeypatch.setattr(
        reconciler,
        "reconcile_stale_running_runs",
        lambda **kwargs: calls.append("reconcile") or 2,
    )
    monkeypatch.setattr(
        task_dispatcher,
        "get_agent_task_dispatcher",
        lambda: types.SimpleNamespace(start=lambda: calls.append("start")),
    )

    task_dispatcher.start_agent_task_dispatcher()

    assert calls == ["reconcile", "start"]


def test_reconcile_failure_does_not_block_dispatcher_start(monkeypatch) -> None:
    """对账本身出错时只告警，不得让 dispatcher 起不来。"""
    calls: list[str] = []

    def _boom(**kwargs):
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(reconciler, "reconcile_stale_running_runs", _boom)
    monkeypatch.setattr(
        task_dispatcher,
        "get_agent_task_dispatcher",
        lambda: types.SimpleNamespace(start=lambda: calls.append("start")),
    )

    task_dispatcher.start_agent_task_dispatcher()

    assert calls == ["start"]


@pytest.mark.parametrize(
    "tool,action,persisted_idempotent,step_status,trace_mode,unsafe",
    [
        ("sales", "quote", True, "running", "", True),
        ("business_db", "read", False, "running", "", True),
        ("unregistered", "write", True, "running", "", True),
        ("business_db", "read", True, "running", "", False),
        ("sales", "quote", False, "completed", "", False),
        ("business_db", "read", True, "completed", "legacy_planner_run", True),
        (
            "business_db",
            "read",
            True,
            "completed",
            "legacy_planner_run_with_tools",
            True,
        ),
    ],
)
def test_startup_recovery_requires_both_persisted_and_current_replay_safety(
    tmp_path, tool, action, persisted_idempotent, step_status, trace_mode, unsafe
):
    from app.application.agent_orchestrator.run_models import AgentStep

    engine, factory, repo = _make_repo(tmp_path, "replay-safety.db")
    try:
        set_agent_run_repository_for_tests(repo)
        step = AgentStep(
            "original",
            tool,
            action,
            idempotent=persisted_idempotent,
            status=step_status,
            output={"success": True} if step_status == "completed" else {},
        )
        run = AgentRun(
            user_id="synthetic",
            message="restart boundary",
            status="running",
            steps=[step],
        )
        if trace_mode:
            run.metadata["trace_mode"] = trace_mode
        repo.save(run)
        _backdate_run(factory, run.run_id, status="running", updated_at=_iso(-300))

        assert reconciler.reconcile_stale_running_runs() == 1
        with sqlite3.connect(tmp_path / "replay-safety.db") as reopened:
            stored = json.loads(
                reopened.execute(
                    "SELECT payload_json FROM agent_runs WHERE run_id=?", (run.run_id,)
                ).fetchone()[0]
            )
        assert stored["status"] == ("unknown" if unsafe else "failed")
        assert stored["steps"] == [step.to_dict()]
        assert bool(stored["metadata"].get("non_retryable")) is unsafe
        if unsafe:
            assert stored["metadata"]["recovery"]["state"] == "manual_reconciliation_required"
            assert stored["metadata"]["recovery"]["step_ids"] == (
                [step.step_id] if step_status == "running" else []
            )
        else:
            assert "recovery" not in stored["metadata"]
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


@pytest.mark.parametrize("previous_recovery", [None, {"state": "waiting", "original": "keep"}])
def test_committed_write_process_exit_startup_dispatch_and_retry_never_reexecute(
    tmp_path, monkeypatch, previous_recovery
):
    monkeypatch.delenv("XCAGI_DESKTOP_MODE", raising=False)
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_models import AgentStep, ToolCall

    path = tmp_path / "crashed-writer.db"
    engine, factory, repo = _make_repo(tmp_path, path.name)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    step = AgentStep("quote", "sales", "quote", status="running", idempotent=True)
    run = AgentRun(
        user_id="synthetic",
        message="original committed write",
        status="running",
        steps=[step],
    )
    run.tool_calls = [
        ToolCall(step.step_id, step.node_id, step.tool_id, step.action, status="running")
    ]
    if previous_recovery:
        run.metadata["recovery"] = dict(previous_recovery)
    repo.save(run)
    queue.enqueue(run)
    assert queue.claim("exited-process", lease_seconds=60) is not None
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE synthetic_effects(id INTEGER PRIMARY KEY, run_id TEXT)")
        db.exec_driver_sql(
            "UPDATE agent_task_executions SET lease_expires_at=? WHERE run_id=?",
            (_iso(-300), run.run_id),
        )
    _backdate_run(factory, run.run_id, status="running", updated_at=_iso(-300))
    # The child commits its effect, then exits without returning a tool receipt.
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sqlite3,sys; db=sqlite3.connect(sys.argv[1]); "
            "db.execute('INSERT INTO synthetic_effects(run_id) VALUES(?)',(sys.argv[2],)); "
            "db.commit(); os._exit(23)",
            str(path),
            run.run_id,
        ],
        check=False,
        timeout=10,
        capture_output=True,
    )
    assert child.returncode == 23, child.stderr

    unexpected_dispatches = []

    def forbidden(*args, **kwargs):
        unexpected_dispatches.append((args, kwargs))
        raise AssertionError("an unknown original write must never reach planning or tool dispatch")

    monkeypatch.setattr(AgentOrchestrator, "_execute_with_durable_lease", forbidden)
    finished = threading.Event()
    original_finish = queue.finish

    def finish(*args, **kwargs):
        result = original_finish(*args, **kwargs)
        finished.set()
        return result

    monkeypatch.setattr(queue, "finish", finish)
    dispatcher = task_dispatcher.AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repo,
        max_workers=1,
        poll_seconds=0.02,
        orchestrator_factory=lambda repository: AgentOrchestrator(
            repository=repository,
            tool_executor=types.SimpleNamespace(execute=forbidden),
        ),
    )
    monkeypatch.setattr(task_dispatcher, "get_agent_task_dispatcher", lambda: dispatcher)
    set_agent_run_repository_for_tests(repo)
    try:
        assert task_dispatcher.start_agent_task_dispatcher() is dispatcher
        assert finished.wait(5), "real dispatcher did not settle the expired original claim"
        dispatcher.stop()
        stored = repo.get(run.run_id)
        assert stored.status == "unknown" and stored.metadata["non_retryable"] is True
        assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"
        if previous_recovery:
            assert stored.metadata["recovery"]["original"] == "keep"
        with pytest.raises(ValueError, match="人工核对"):
            AgentOrchestrator(repository=repo).retry_run(run.run_id)
        assert unexpected_dispatches == []
        with sqlite3.connect(path) as reopened:
            assert reopened.execute("SELECT run_id FROM synthetic_effects").fetchall() == [
                (run.run_id,)
            ]
            rows = reopened.execute("SELECT status,payload_json FROM agent_runs").fetchall()
            assert len(rows) == 1 and rows[0][0] == "unknown"
            payload = json.loads(rows[0][1])
            assert payload["steps"][0]["status"] == "running"
            assert payload["steps"][0]["output"] == {}
            assert len(payload["tool_calls"]) == 1
            assert reopened.execute("SELECT status FROM agent_tasks").fetchall() == [("unknown",)]
        execution = queue.get(run.run_id)
        assert execution.state == "unknown"
        assert execution.last_error_code == "needs_verification"
        assert not execution.finished_at and not execution.lease_owner
        assert execution.execution_count == 2 and execution.recovery_count == 1
    finally:
        dispatcher.stop()
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_safe_old_attempt_cannot_requeue_beside_the_current_task_worker(tmp_path):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_lifecycle import safe_continuation_error
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict

    engine, factory, repo = _make_repo(tmp_path, "superseded-safe-attempt.db")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    try:
        set_agent_run_repository_for_tests(repo)
        plan = PlanGraph(
            plan_id="original-safe-plan",
            intent="query",
            nodes=[
                WorkflowNode(
                    node_id="read-customers",
                    tool_id="business_db",
                    action="read",
                    params={"entity": "customers"},
                    risk="low",
                    idempotent=True,
                )
            ],
        )
        old = AgentRun(
            user_id="owner", message="original read", status="running", plan_id=plan.plan_id
        )
        old.steps = [AgentOrchestrator._step_from_node(node) for node in plan.nodes]
        old.metadata.update(
            plan=plan_to_dict(plan),
            runtime_context={"tenant_id": "7"},
            task_context={"task_id": "same-task", "attempt": 1},
        )
        assert safe_continuation_error(old) == ""
        repo.save(old)
        _backdate_run(factory, old.run_id, status="running", updated_at=_iso(-300))
        current = AgentRun(user_id="owner", message="replacement", status="running")
        current.metadata.update(
            runtime_context={"tenant_id": "7"},
            task_context={"task_id": "same-task", "attempt": 2},
        )
        repo.save(current)
        queue.enqueue(current)
        claim = queue.claim("current-worker", run_id=current.run_id, lease_seconds=300)
        assert claim is not None
        task_before = repo.get_task(user_id="owner", tenant_id="7", task_id="same-task").to_dict()

        assert reconciler.reconcile_stale_running_runs() == 1
        assert queue.claim("obsolete-worker", run_id=old.run_id, lease_seconds=300) is None
        assert repo.get(old.run_id).status != "queued"
        assert queue.get(current.run_id).to_dict() == claim.to_dict()
        assert (
            repo.get_task(user_id="owner", tenant_id="7", task_id="same-task").to_dict()
            == task_before
        )
        assert not any(
            event.event_type == "run.continuation_queued" for event in repo.get(old.run_id).events
        )
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_expiry_snapshot_cannot_overwrite_a_concurrent_approval_and_claim(tmp_path, monkeypatch):
    from sqlalchemy.orm import Query

    from app.db.models.agent import AgentTaskExecutionRecord

    engine, factory, repo = _make_repo(tmp_path, "approval-expiry-race.db")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory, approval_timeout_seconds=1)
    try:
        run = AgentRun(user_id="owner", message="original approval", status="waiting_user")
        repo.save(run)
        queue.enqueue_waiting_approval(run, approver="owner")
        original_all = Query.all
        raced = False
        approved_execution = None
        approved_history = None

        def after_waiting_snapshot(query):
            nonlocal raced, approved_execution, approved_history
            rows = original_all(query)
            if not raced and any(
                isinstance(row, AgentTaskExecutionRecord)
                and row.run_id == run.run_id
                and row.state == "waiting_approval"
                for row in rows
            ):
                raced = True
                # SQLite ignores FOR UPDATE. A second connection commits the
                # approval and obtains its lease after the sweeper's SELECT.
                assert queue.resolve_approval(run.run_id, "approve", "owner").state == "queued"
                claim = queue.claim("approved-worker", run_id=run.run_id, lease_seconds=300)
                assert claim is not None
                approved_execution = claim.to_dict()
                approved_history = queue.lifecycle(run.run_id)
            return rows

        monkeypatch.setattr(Query, "all", after_waiting_snapshot)
        assert queue.claim("expiry-sweeper", now=_iso(3), lease_seconds=30) is None
        assert raced
        assert queue.get(run.run_id).to_dict() == approved_execution
        assert queue.lifecycle(run.run_id) == approved_history
    finally:
        engine.dispose()
