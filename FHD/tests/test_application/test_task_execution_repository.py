from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.resume_transaction import unresolved_effects
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
    SQLAlchemyTaskExecutionRepository,
)
from app.domain.task_lifecycle.control import SessionBook
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture(params=["memory", "sql"])
def lifecycle_queue(request, tmp_path):
    if request.param == "memory":
        yield InMemoryTaskExecutionRepository(approval_timeout_seconds=1)
        return
    engine = create_engine(f"sqlite:///{tmp_path / 'lifecycle.db'}")
    repository = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), approval_timeout_seconds=1
    )
    yield repository
    engine.dispose()


@pytest.mark.parametrize(
    "state,repeated",
    [
        ("running", "running"),
        ("running", "claimed"),
        ("waiting_approval", "waiting_approval"),
        ("waiting_input", "waiting_input"),
        ("waiting_auth", "waiting_auth"),
        ("paused", "paused"),
        ("blocked", "blocked"),
        ("unknown", "outcome_unknown"),
        ("succeeded", "completed"),
        ("failed", "failed"),
        ("timed_out", "timed_out"),
        ("cancelled", "cancelled"),
    ],
)
def test_repeated_queue_state_preserves_lease_receipts_and_history(
    lifecycle_queue, state, repeated
):
    queue = lifecycle_queue
    run = AgentRun(user_id="owner", message="repeat the original observation", status="queued")
    queue.enqueue(run)
    claimed = queue.claim("worker", lease_seconds=30)
    assert claimed is not None
    if state in {"running", "unknown"}:
        assert queue.mark_open_effect(
            run.run_id,
            "original-effect",
            owner_id="worker",
            execution_count=claimed.execution_count,
        )
    if state != "running":
        assert (
            queue.finish(
                run.run_id,
                "worker",
                state,
                execution_count=claimed.execution_count,
                error_code="permission_denied",
            )
            is not None
        )
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    repeated_row = queue.transition(run.run_id, repeated, error_code="timeout")
    assert repeated_row is not None and repeated_row.to_dict() == before
    assert queue.lifecycle(run.run_id) == history
    if state == "running":
        assert queue.heartbeat(
            run.run_id, "worker", execution_count=claimed.execution_count, lease_seconds=30
        )


def test_same_state_finish_still_requires_current_unexpired_owner(lifecycle_queue, monkeypatch):
    from app.application.agent_orchestrator import task_execution_repository as memory
    from app.application.agent_orchestrator import task_execution_sql_repository as sql

    queue = lifecycle_queue
    run = AgentRun(user_id="owner", message="no-op cannot bypass worker authority", status="queued")
    queue.enqueue(run)
    claimed = queue.claim("worker", lease_seconds=30)
    assert claimed is not None
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    for owner, generation in [("stale-worker", claimed.execution_count), ("worker", 99)]:
        assert queue.finish(run.run_id, owner, "claimed", execution_count=generation) is None
    unchanged = queue.finish(
        run.run_id,
        "worker",
        "claimed",
        execution_count=claimed.execution_count,
        error_code="timeout",
    )
    assert unchanged is not None and unchanged.to_dict() == before
    expired = (datetime.fromisoformat(claimed.lease_expires_at) + timedelta(seconds=1)).isoformat()
    monkeypatch.setattr(memory, "utc_now_iso", lambda: expired)
    monkeypatch.setattr(sql, "utc_now_iso", lambda: expired)
    assert (
        queue.finish(run.run_id, "worker", "running", execution_count=claimed.execution_count)
        is None
    )
    assert queue.get(run.run_id).to_dict() == before
    assert queue.lifecycle(run.run_id) == history


def test_repeated_approval_request_keeps_original_approver_and_deadline(lifecycle_queue):
    queue = lifecycle_queue
    run = AgentRun(user_id="owner", message="one approval request", status="queued")
    queue.enqueue(run)
    assert queue.request_approval(run.run_id, "original-approver") is not None
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    repeated = queue.request_approval(run.run_id, "replacement-approver")
    assert repeated is not None and repeated.to_dict() == before
    assert queue.lifecycle(run.run_id) == history


@pytest.mark.parametrize("state", ["paused", "blocked", "waiting_input", "waiting_auth"])
def test_nonapproval_wait_keeps_identity_and_never_expires_as_rejection(lifecycle_queue, state):
    repo = lifecycle_queue
    run = AgentRun(user_id="owner", message="original task", status="queued")
    repo.enqueue(run)
    claimed = repo.claim("worker", lease_seconds=30)
    assert claimed is not None
    waiting = repo.finish(run.run_id, "worker", state, execution_count=claimed.execution_count)
    assert waiting is not None and waiting.state == state
    assert not waiting.finished_at
    assert repo.resolve_approval(run.run_id, "approve", "owner") is None
    future = (datetime.fromisoformat(waiting.updated_at) + timedelta(days=2)).isoformat()
    assert repo.claim("another-worker", lease_seconds=30, now=future) is None
    assert repo.get(run.run_id).state == state
    assert not repo.lifecycle(run.run_id)["approval_requested_at"]


@pytest.mark.parametrize("run_state", ["failed", "blocked"])
def test_lost_completion_is_unknown_and_cannot_be_approved_or_requeued(lifecycle_queue, run_state):
    from app.application.agent_orchestrator.task_execution_models import dispatched_run_state

    repo = lifecycle_queue
    run = AgentRun(user_id="owner", message="write once", status="queued")
    repo.enqueue(run)
    assert (claim := repo.claim("worker", lease_seconds=30)) is not None
    repo.mark_open_effect(
        run.run_id, "original-write", execution_count=claim.execution_count, owner_id="worker"
    )
    run.status = run_state
    state, code = dispatched_run_state(run)
    uncertain = repo.finish(
        run.run_id,
        "worker",
        state,
        error_code=code or "timeout",
        execution_count=claim.execution_count,
    )
    assert uncertain is not None and uncertain.state == "unknown"
    assert uncertain.last_error_code == "needs_verification"
    assert not uncertain.finished_at
    assert repo.lifecycle(run.run_id)["effects"] == ["original-write"]
    assert repo.enqueue(run).state == "unknown"
    assert repo.resolve_approval(run.run_id, "approve", "owner") is None
    assert repo.transition(run.run_id, "completed") is None
    assert repo.claim("another-worker", lease_seconds=30) is None


@pytest.mark.parametrize(
    "interrupted_state",
    ["timed_out", "cancelled", "paused", "waiting_input", "waiting_auth", "waiting_approval"],
)
def test_unconfirmed_effect_stays_unknown_on_interruption(lifecycle_queue, interrupted_state):
    repo = lifecycle_queue
    run = AgentRun(user_id="owner", message="external write with missing receipt", status="queued")
    repo.enqueue(run)
    assert (claim := repo.claim("original-worker", lease_seconds=30)) is not None
    assert repo.mark_open_effect(
        run.run_id,
        "external-write",
        owner_id="original-worker",
        execution_count=claim.execution_count,
    )

    interrupted = repo.finish(
        run.run_id,
        "original-worker",
        interrupted_state,
        error_code="timeout",
        execution_count=claim.execution_count,
    )
    assert interrupted is not None
    assert (interrupted.state, interrupted.last_error_code) == ("unknown", "needs_verification")
    assert not interrupted.lease_owner and not interrupted.finished_at
    assert repo.lifecycle(run.run_id)["effects"] == ["external-write"]
    assert repo.enqueue(run).state == "unknown"
    assert repo.claim("replacement-worker", lease_seconds=30) is None
    assert (
        repo.finish(
            run.run_id, "original-worker", "completed", execution_count=claim.execution_count
        )
        is None
    )
    assert repo.transition(run.run_id, "completed") is None


def test_missing_receipt_survives_sql_restart_and_duplicate_submission(tmp_path):
    db_path = tmp_path / "unconfirmed-effect.db"
    engine = create_engine(f"sqlite:///{db_path}")
    original = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="external write", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    original.enqueue(run, idempotency_key="request-1", fingerprint="same-body")
    assert (claim := original.claim("first-worker", lease_seconds=30)) is not None
    assert original.mark_open_effect(
        run.run_id, "business-write", owner_id="first-worker", execution_count=claim.execution_count
    )
    assert (
        original.finish(
            run.run_id, "first-worker", "timed_out", execution_count=claim.execution_count
        ).state
        == "unknown"
    )
    engine.dispose()

    recovered_engine = create_engine(f"sqlite:///{db_path}")
    recovered = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=recovered_engine)
    )
    duplicate = AgentRun(user_id="owner", message="external write", status="queued")
    duplicate.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    result = recovered.enqueue(duplicate, idempotency_key="request-1", fingerprint="same-body")
    assert (result.run_id, result.state) == (run.run_id, "unknown")
    assert recovered.lifecycle(run.run_id)["effects"] == ["business-write"]
    assert recovered.claim("second-worker", lease_seconds=30) is None
    assert (
        recovered.finish(
            run.run_id, "first-worker", "completed", execution_count=claim.execution_count
        )
        is None
    )
    recovered_engine.dispose()


@pytest.mark.parametrize("receipt_variant", ["pending", "legacy", "missing", "contradictory"])
def test_raw_success_without_independent_receipt_never_clears_open_effect(
    tmp_path, receipt_variant
):
    engine = create_engine(f"sqlite:///{tmp_path / 'unverified-receipt.db'}")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="write completed before verification")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    step = AgentStep(
        node_id="write",
        tool_id="sales",
        action="create",
        status="completed",
        output={"success": True},
    )
    run.steps.append(step)
    if receipt_variant != "missing":
        run.tool_calls.append(
            ToolCall(
                step_id=step.step_id,
                node_id=step.node_id,
                tool_id=step.tool_id,
                action=step.action,
                status="completed",
                output={"success": receipt_variant != "contradictory"},
                metadata={
                    "verification_contract": {"protocol": "xcagi.result-verification.v1"},
                    "verification": {"status": "pending", "accepted": False},
                }
                if receipt_variant in {"pending", "contradictory"}
                else {},
            )
        )
    queue.enqueue(run)
    with queue.transaction() as db:
        book = SessionBook(db)
        body = book.get("agent", "tenant-a", run.run_id)
        body["effects"] = [step.step_id]
        book.put("agent", "tenant-a", run.run_id, body)
    with queue.transaction() as db:
        assert unresolved_effects(db, run, clear_confirmed=True) == [step.step_id]
        assert SessionBook(db).get("agent", "tenant-a", run.run_id)["effects"] == [step.step_id]
    engine.dispose()


def test_stale_worker_cannot_clear_effects_or_append_lifecycle_history(lifecycle_queue):
    repo = lifecycle_queue
    run = AgentRun(user_id="owner", message="late receipt", status="queued")
    repo.enqueue(run)
    assert (claim := repo.claim("current-worker", lease_seconds=30)) is not None
    repo.mark_open_effect(
        run.run_id,
        "original-write",
        execution_count=claim.execution_count,
        owner_id="current-worker",
    )
    before = repo.lifecycle(run.run_id)
    assert (
        repo.finish(run.run_id, "stale-worker", "completed", execution_count=claim.execution_count)
        is None
    )
    assert repo.lifecycle(run.run_id) == before
    assert repo.get(run.run_id).lease_owner == "current-worker"


def test_stale_worker_cannot_open_effect_or_poison_current_claim(lifecycle_queue):
    from app.application.agent_orchestrator import task_dispatcher
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    repo = lifecycle_queue
    run = AgentRun(user_id="owner", message="late dispatch", status="queued")
    repo.enqueue(run)
    assert (claim := repo.claim("current-worker", lease_seconds=30)) is not None
    before = repo.lifecycle(run.run_id)
    token = task_dispatcher._open_effect.set(
        (repo, run.run_id, "stale-worker", claim.execution_count)
    )
    try:
        with pytest.raises(WorkerLeaseLost):
            task_dispatcher.note_open_effect(run.run_id, "must-not-write")
    finally:
        task_dispatcher._open_effect.reset(token)
    assert repo.lifecycle(run.run_id) == before
    assert (
        repo.mark_open_effect(
            run.run_id,
            "owned-write",
            owner_id="current-worker",
            execution_count=claim.execution_count,
        )
        is True
    )
    assert repo.lifecycle(run.run_id)["effects"] == ["owned-write"]


def test_reused_owner_cannot_publish_from_an_older_claim(lifecycle_queue, monkeypatch):
    from app.application.agent_orchestrator import task_dispatcher
    from app.application.agent_orchestrator import task_execution_repository as memory
    from app.application.agent_orchestrator import task_execution_sql_repository as sql
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

    queue = lifecycle_queue
    run = AgentRun(user_id="owner", message="same worker name after restart")
    queued = queue.enqueue(run)
    first = queue.claim("same-owner", lease_seconds=5, now=queued.available_at)
    assert first is not None
    now = (datetime.fromisoformat(first.lease_expires_at) + timedelta(seconds=1)).isoformat()
    monkeypatch.setattr(memory, "utc_now_iso", lambda: now)
    monkeypatch.setattr(sql, "utc_now_iso", lambda: now)
    second = queue.claim("same-owner", lease_seconds=60)
    assert second is not None and second.execution_count == first.execution_count + 1
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    assert [event["code"] for event in history["history"]] == [
        "task_enqueued",
        "worker_claimed",
        "worker_reclaimed",
    ]
    assert [event["execution_count"] for event in history["history"][1:]] == [1, 2]

    assert not queue.heartbeat(
        run.run_id, first.lease_owner, execution_count=first.execution_count, lease_seconds=600
    )
    assert not queue.mark_open_effect(
        run.run_id, "old-effect", owner_id=first.lease_owner, execution_count=first.execution_count
    )
    assert (
        queue.finish(
            run.run_id, first.lease_owner, "succeeded", execution_count=first.execution_count
        )
        is None
    )
    token = task_dispatcher._open_effect.set(
        (queue, run.run_id, first.lease_owner, first.execution_count)
    )
    try:
        with pytest.raises(WorkerLeaseLost):
            task_dispatcher.note_open_effect(run.run_id, "old-tool-dispatch")
    finally:
        task_dispatcher._open_effect.reset(token)
    assert queue.get(run.run_id).to_dict() == before
    assert queue.lifecycle(run.run_id) == history
    assert queue.heartbeat(
        run.run_id, second.lease_owner, execution_count=second.execution_count, lease_seconds=600
    )
    assert (
        queue.finish(
            run.run_id, second.lease_owner, "succeeded", execution_count=second.execution_count
        ).state
        == "succeeded"
    )


@pytest.mark.parametrize("generation", [None, 0, -1, True, "1"])
def test_invalid_claim_generation_cannot_mutate_queue(lifecycle_queue, generation):
    queue = lifecycle_queue
    run = AgentRun(user_id="owner", message="authority is mandatory")
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=60)
    assert claim is not None
    before, history = queue.get(run.run_id).to_dict(), queue.lifecycle(run.run_id)
    assert not queue.heartbeat(run.run_id, "worker", execution_count=generation, lease_seconds=60)
    assert not queue.mark_open_effect(run.run_id, owner_id="worker", execution_count=generation)
    assert queue.finish(run.run_id, "worker", "succeeded", execution_count=generation) is None
    assert not queue.mark_open_effect(
        run.run_id, owner_id="", execution_count=claim.execution_count
    )
    with pytest.raises(TypeError):
        queue.mark_open_effect(run.run_id)
    with pytest.raises(TypeError):
        queue.heartbeat(run.run_id, "worker", lease_seconds=60)
    with pytest.raises(TypeError):
        queue.finish(run.run_id, "worker", "succeeded")
    assert queue.get(run.run_id).to_dict() == before
    assert queue.lifecycle(run.run_id) == history


def test_sql_queue_claim_is_atomic_renewable_and_recoverable(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'task-execution.db'}")
    session_factory = sessionmaker(bind=engine)
    first = SQLAlchemyTaskExecutionRepository(session_factory=session_factory)
    second = SQLAlchemyTaskExecutionRepository(session_factory=session_factory)
    run = AgentRun(user_id="owner", message="并发任务", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    run.metadata["task_context"] = {"task_id": "task-atomic"}

    queued = first.enqueue(run, requested_by="owner", priority=10)
    assert set(second.list_for_run_ids([run.run_id, "missing"])) == {run.run_id}
    claim_time = datetime.fromisoformat(queued.available_at.replace("Z", "+00:00"))
    claimed = first.claim("worker-1", lease_seconds=10, now=claim_time.isoformat())

    assert claimed is not None
    assert claimed.state == "running"
    assert claimed.lease_owner == "worker-1"
    assert claimed.execution_count == 1
    assert second.claim("worker-2", lease_seconds=10, now=claim_time.isoformat()) is None
    assert (
        second.heartbeat(
            run.run_id, "wrong-worker", lease_seconds=10, execution_count=claimed.execution_count
        )
        is False
    )
    assert (
        first.heartbeat(
            run.run_id, "worker-1", lease_seconds=10, execution_count=claimed.execution_count
        )
        is True
    )
    assert (
        second.finish(
            run.run_id, "wrong-worker", "completed", execution_count=claimed.execution_count
        )
        is None
    )

    recovered = second.claim(
        "worker-2",
        lease_seconds=10,
        now=(claim_time + timedelta(seconds=30)).isoformat(),
    )
    assert recovered is not None
    assert recovered.lease_owner == "worker-2"
    assert recovered.execution_count == 2
    assert recovered.recovery_count == 1

    completed = first.finish(
        run.run_id, "worker-2", "completed", execution_count=recovered.execution_count
    )
    assert completed is not None
    assert completed.state == "succeeded"
    assert completed.tenant_id == "tenant-a"
    assert completed.task_id == "task-atomic"
    assert completed.finished_at


def _claim_in_process(url, owner, ready, start, results):
    engine = create_engine(url)
    repository = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), auto_create=False
    )
    ready.put(owner)
    if not start.wait(15):
        raise RuntimeError("claim barrier timed out")
    claimed = repository.claim(owner, lease_seconds=60)
    results.put(claimed.lease_owner if claimed else None)
    engine.dispose()


def test_independent_processes_cannot_claim_the_same_run(tmp_path):
    import multiprocessing

    url = f"sqlite:///{tmp_path / 'process-queue.db'}"
    engine = create_engine(url)
    repository = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="race", status="queued")
    repository.enqueue(run)
    ctx = multiprocessing.get_context("spawn")
    ready, results = ctx.Queue(), ctx.Queue()
    start = ctx.Event()
    processes = [
        ctx.Process(target=_claim_in_process, args=(url, owner, ready, start, results))
        for owner in ("one", "two")
    ]
    try:
        for process in processes:
            process.start()
        assert {ready.get(timeout=15), ready.get(timeout=15)} == {"one", "two"}
        start.set()
        claims = [results.get(timeout=15), results.get(timeout=15)]
        assert sum(claim is not None for claim in claims) == 1
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0
        assert repository.get(run.run_id).lease_owner == next(claim for claim in claims if claim)
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        engine.dispose()


def _enqueue_in_process(url, connect_args, run_id, fingerprint, barrier, results):
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError

    from app.domain.task_lifecycle.control import TaskLifecycleError

    engine = create_engine(url, connect_args=connect_args)
    repository = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=engine), auto_create=False
    )

    @event.listens_for(engine, "before_cursor_execute")
    def race_insert(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("INSERT INTO task_lifecycle_idempotency"):
            barrier.wait(timeout=15)

    run = AgentRun(run_id=run_id, user_id="owner", message="same task", status="queued")
    run.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    try:
        stored = repository.enqueue(run, idempotency_key="request-1", fingerprint=fingerprint)
        results.put(("queued", stored.run_id))
    except (TaskLifecycleError, IntegrityError) as error:
        results.put((type(error).__name__, run_id))
    finally:
        engine.dispose()


@pytest.mark.parametrize("fingerprint", ["same-body", "changed-body"])
def test_processes_share_idempotent_admission_or_report_conflicting_body(
    admission_sessions, fingerprint
):
    import multiprocessing

    factory = admission_sessions
    with factory() as db:
        engine = db.get_bind()
        connect_args = (
            {
                "options": "-csearch_path="
                + db.connection().exec_driver_sql("SHOW search_path").scalar_one()
            }
            if engine.dialect.name == "postgresql"
            else {}
        )
    repository = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    assert repository.get("schema-setup") is None
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    processes = [
        ctx.Process(
            target=_enqueue_in_process,
            args=(engine.url, connect_args, run_id, body, barrier, results),
        )
        for run_id, body in (("first", "same-body"), ("second", fingerprint))
    ]
    try:
        for process in processes:
            process.start()
        outcomes = [results.get(timeout=20), results.get(timeout=20)]
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0
        expected = (
            ["queued", "queued"] if fingerprint == "same-body" else ["TaskLifecycleError", "queued"]
        )
        assert sorted(status for status, _ in outcomes) == sorted(expected)
        queued = [run_id for status, run_id in outcomes if status == "queued"]
        assert len(set(queued)) == 1
        reopened = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
        assert list(reopened.list_for_run_ids(["first", "second"])) == [queued[0]]
        claim = reopened.claim("one-worker", lease_seconds=60)
        assert claim is not None and claim.run_id == queued[0]
        assert reopened.claim("duplicate-worker", lease_seconds=60) is None
        assert reopened.mark_open_effect(
            queued[0], "write", owner_id="one-worker", execution_count=claim.execution_count
        )
        assert reopened.finish(
            queued[0],
            "one-worker",
            "failed",
            error_code="timeout",
            execution_count=claim.execution_count,
        ).state == ("unknown")
        retry = AgentRun(user_id="owner", message="same task", status="queued")
        retry.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
        original_body = "same-body" if queued[0] == "first" else fingerprint
        retained = reopened.enqueue(retry, idempotency_key="request-1", fingerprint=original_body)
        assert (retained.run_id, retained.state) == (queued[0], "unknown")
        assert reopened.get(retry.run_id) is None
        assert reopened.claim("replay-worker", lease_seconds=60) is None
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)


def test_failed_queue_insert_rolls_back_idempotency_claim(admission_sessions, monkeypatch):
    factory = admission_sessions
    repository = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = AgentRun(user_id="owner", message="admit once", status="queued")

    def fail_after_claim(*_args, **_kwargs):
        raise RuntimeError("queue persistence interrupted")

    monkeypatch.setattr(repository, "enqueue_in_session", fail_after_claim)
    with pytest.raises(RuntimeError, match="queue persistence interrupted"):
        repository.enqueue(run, idempotency_key="request-1", fingerprint="body")
    reopened = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
    assert reopened.get(run.run_id) is None
    accepted = reopened.enqueue(run, idempotency_key="request-1", fingerprint="body")
    assert accepted.run_id == run.run_id and accepted.state == "queued"


def test_plan_revision_cas_has_one_winner_on_admission_backend(admission_sessions):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from tests.test_application.test_plan_revision_storage import _failed_run, _proposal

    factory = admission_sessions
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    original = _failed_run(repository, new_ids=("new_0", "new_1"))
    queue._ensure_schema()
    candidates = [
        prepare_plan_revision(original, _proposal(original, new_id=f"new_{index}"))
        for index in range(2)
    ]
    barrier = threading.Barrier(2)

    def publish(candidate):
        barrier.wait(timeout=15)
        return repository.commit_plan_revision(candidate, original)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(publish, candidates))
    assert sorted(outcomes) == [False, True]
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    current = reopened.get(original.run_id)
    assert current.metadata["plan_revision"]["version"] == 1
    assert len(current.metadata["plan_revision"]["history"]) == 1
    assert current.metadata["ai_cost_units_total"] == original.metadata["ai_cost_units_total"]
    assert queue.get(original.run_id).state == "queued"
    assert queue.claim("revision-worker", run_id=original.run_id, lease_seconds=60) is not None
    assert queue.claim("duplicate-worker", run_id=original.run_id, lease_seconds=60) is None


def test_plan_revision_commit_failure_restores_admission_backend(admission_sessions, monkeypatch):
    from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from tests.test_application.test_plan_revision_storage import _failed_run, _proposal

    factory = admission_sessions
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    original = _failed_run(repository)
    queue.enqueue(original)
    queue.transition(original.run_id, "failed", error_code="permanent_failure")
    before_queue = queue.get(original.run_id).to_dict()
    candidate = prepare_plan_revision(original, _proposal(original))

    def fail_after_flush(session):
        session.flush()
        raise RuntimeError("revision commit interrupted")

    with monkeypatch.context() as commit_patch:
        commit_patch.setattr(factory.class_, "commit", fail_after_flush)
        with pytest.raises(RuntimeError, match="revision commit interrupted"):
            repository.commit_plan_revision(candidate, original)
    reopened = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    assert reopened.get(original.run_id).to_dict() == original.to_dict()
    assert queue.get(original.run_id).to_dict() == before_queue
    # Restart reconstructs from the committed snapshot, never a mutated in-flight object.
    recovered = reopened.get(original.run_id)
    retry = prepare_plan_revision(recovered, _proposal(recovered))
    assert reopened.commit_plan_revision(retry, recovered)
    assert queue.get(original.run_id).state == "queued"


def test_expired_owner_cannot_renew_or_finish_before_replacement(tmp_path, monkeypatch):
    from app.application.agent_orchestrator import task_execution_sql_repository as sql_repo

    engine = create_engine(f"sqlite:///{tmp_path / 'expired.db'}")
    repository = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="expired", status="queued")
    queued = repository.enqueue(run)
    now = datetime.fromisoformat(queued.available_at.replace("Z", "+00:00"))
    claimed = repository.claim("old", lease_seconds=10, now=now.isoformat())
    assert claimed is not None
    expired = (now + timedelta(seconds=10)).isoformat()
    monkeypatch.setattr(sql_repo, "utc_now_iso", lambda: expired)
    assert not repository.heartbeat(
        run.run_id, "old", lease_seconds=60, execution_count=claimed.execution_count
    )
    assert (
        repository.finish(run.run_id, "old", "completed", execution_count=claimed.execution_count)
        is None
    )
    assert repository.get(run.run_id).state == "running"
    replacement = repository.claim("new", lease_seconds=60)
    assert replacement and replacement.lease_owner == "new"
    assert (
        repository.finish(run.run_id, "old", "failed", execution_count=claimed.execution_count)
        is None
    )
    assert repository.get(run.run_id).lease_owner == "new"
    assert (
        repository.finish(
            run.run_id, "new", "completed", execution_count=replacement.execution_count
        ).state
        == "succeeded"
    )
    engine.dispose()


def test_rejected_worker_finish_preserves_recovery_evidence(tmp_path, monkeypatch):
    from app.application.agent_orchestrator import task_execution_sql_repository as sql_repo
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'receipt-fence.db'}")
    factory = sessionmaker(bind=engine)
    repository = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = AgentRun(user_id="owner", message="receipt fence", status="queued")
    SQLAlchemyAgentRunRepository(session_factory=factory).save(run)
    queued = repository.enqueue(run)
    now = datetime.fromisoformat(queued.available_at.replace("Z", "+00:00"))
    assert (claim := repository.claim("old", lease_seconds=10, now=now.isoformat())) is not None
    expired = (now + timedelta(seconds=10)).isoformat()
    monkeypatch.setattr(sql_repo, "utc_now_iso", lambda: expired)

    # An expired callback must not publish a transition even before replacement.
    before = repository.lifecycle(run.run_id)
    assert (
        repository.finish(run.run_id, "old", "completed", execution_count=claim.execution_count)
        is None
    )
    assert repository.lifecycle(run.run_id) == before

    assert (replacement_claim := repository.claim("replacement", lease_seconds=60)) is not None
    repository.mark_open_effect(
        run.run_id,
        "unconfirmed-business-write",
        execution_count=replacement_claim.execution_count,
        owner_id="replacement",
    )
    before = repository.lifecycle(run.run_id)
    assert (
        repository.finish(run.run_id, "old", "completed", execution_count=claim.execution_count)
        is None
    )
    assert repository.lifecycle(run.run_id) == before
    assert repository.get(run.run_id).lease_owner == "replacement"
    # Losing the new worker must still require reconciliation, never a new call.
    monkeypatch.setattr(sql_repo, "utc_now_iso", lambda: (now + timedelta(seconds=70)).isoformat())
    assert repository.claim("third", lease_seconds=60) is None
    assert repository.get(run.run_id).last_error_code == "needs_verification"
    assert repository.lifecycle(run.run_id)["effects"] == ["unconfirmed-business-write"]
    engine.dispose()


def test_repository_initialization_failure_never_silently_accepts_volatile_runs(monkeypatch):
    import pytest

    from app.application.agent_orchestrator import run_repository as runs
    from app.application.agent_orchestrator import task_execution_repository as queue

    monkeypatch.delenv("FHD_ENV", raising=False)
    monkeypatch.delenv("XCAGI_AGENT_RUN_REQUIRE_DURABLE", raising=False)
    monkeypatch.setattr(runs, "_agent_run_repository", None)
    monkeypatch.setattr(queue, "_task_execution_repository", None)

    class BrokenStore:
        def __init__(self):
            raise OSError("database unavailable")

    monkeypatch.setattr(runs, "SQLAlchemyAgentRunRepository", BrokenStore)
    monkeypatch.setattr(queue, "SQLAlchemyTaskExecutionRepository", BrokenStore)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="durable AgentRun"):
            runs.get_agent_run_repository()
        with pytest.raises(RuntimeError, match="durable task execution"):
            queue.get_task_execution_repository()
    assert runs._agent_run_repository is None
    assert queue._task_execution_repository is None


def test_reset_retires_disposed_queues_retained_by_failed_tests(monkeypatch):
    import weakref

    from sqlalchemy.pool import StaticPool

    from app.application.agent_orchestrator import task_execution_repository as queue

    monkeypatch.setattr(queue, "_task_execution_repository", None)
    monkeypatch.setattr(queue, "_OPEN_REPOSITORIES", weakref.WeakSet())
    engine = create_engine("sqlite://", poolclass=StaticPool)
    retired = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="retired database", status="queued")
    retired.enqueue(run)
    queue.set_task_execution_repository_for_tests(retired)
    assert queue.locate_task_execution(run.run_id)[0] is retired
    engine.dispose()

    # A failed test's traceback retains its repositories after fixture teardown.
    # Looking up a different task must not reconnect to that discarded in-memory DB.
    queue.set_task_execution_repository_for_tests(None)
    assert queue.locate_task_execution("next-test-task") == (None, None)
    current = queue.InMemoryTaskExecutionRepository()
    queue.set_task_execution_repository_for_tests(current)
    current.enqueue(run)
    assert queue.locate_task_execution(run.run_id)[0] is current


def test_memory_mode_is_explicit_development_only_and_shared_by_run_and_queue(monkeypatch):
    import pytest

    from app.application.agent_orchestrator import run_repository as runs
    from app.application.agent_orchestrator import task_execution_repository as queue

    monkeypatch.setenv("XCAGI_AGENT_RUN_REQUIRE_DURABLE", "false")

    class UnexpectedSQL:
        def __init__(self):
            raise OSError("offline development mode")

    monkeypatch.setattr(runs, "SQLAlchemyAgentRunRepository", UnexpectedSQL)
    monkeypatch.setattr(queue, "SQLAlchemyTaskExecutionRepository", UnexpectedSQL)
    for environment in ("", "production", "prod", "staging", "development", "dev", "test"):
        monkeypatch.setenv("FHD_ENV", environment)
        monkeypatch.setattr(runs, "_agent_run_repository", None)
        monkeypatch.setattr(queue, "_task_execution_repository", None)
        monkeypatch.setattr(runs, "_agent_run_repository_status", {})
        if environment not in {"development", "dev", "test"}:
            with pytest.raises(RuntimeError):
                runs.get_agent_run_repository()
            with pytest.raises(RuntimeError):
                queue.get_task_execution_repository()
            continue
        assert isinstance(runs.get_agent_run_repository(), runs.InMemoryAgentRunRepository)
        assert isinstance(
            queue.get_task_execution_repository(), queue.InMemoryTaskExecutionRepository
        )
        assert (
            runs.get_agent_run_repository_status()["degraded_reason"] == "explicit development mode"
        )
