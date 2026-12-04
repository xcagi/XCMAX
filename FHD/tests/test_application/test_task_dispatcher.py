from __future__ import annotations

import threading
import time
from collections import OrderedDict

import pytest

from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def actor(trusted_actor, monkeypatch):
    from app.utils.resilience import rate_limiter

    # Fault injections retain the real circuit within a test, without poisoning
    # an unrelated task in the next test's separate host database.
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setattr(rate_limiter, "_tool_breakers", OrderedDict())
    principal = trusted_actor(permissions=["customer.view", "business_db.read"])
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", principal.factory
    )
    return principal


def _queued_run(actor, task_id: str, *, idempotent: bool = True) -> AgentRun:
    run = AgentRun(user_id=str(actor.user_id), message=task_id, status="queued")
    run.metadata["runtime_context"] = dict(actor.context)
    run.metadata["task_context"] = {"task_id": task_id, "attempt": 1}
    run.steps.append(
        AgentStep(
            node_id="query",
            tool_id="business_db",
            action="read",
            params={"entity": "customers"},
            risk="low" if idempotent else "high",
            idempotent=idempotent,
        )
    )
    run.metadata["plan"] = plan_to_dict(
        PlanGraph(
            plan_id=task_id,
            intent="customers_query",
            nodes=[
                WorkflowNode(
                    node_id="query",
                    tool_id="business_db",
                    action="read",
                    params={"entity": "customers"},
                    risk="low",
                    idempotent=True,
                )
            ],
        )
    )
    return run


def _orchestrator_factory(repository, executor):
    orchestrator = AgentOrchestrator(repository=repository, tool_executor=executor)
    orchestrator._record_tool_usage_entry = lambda *_args, **_kwargs: True
    return orchestrator


def test_dispatcher_rejects_missing_persisted_plan(actor):
    repository = InMemoryAgentRunRepository()
    executor = _ConcurrentExecutor()
    run = _queued_run(actor, "missing-plan")
    run.metadata.pop("plan")
    repository.save(run)
    blocked = _orchestrator_factory(repository, executor).execute_dispatched_run(run.run_id)
    assert blocked.status == "blocked"
    assert "计划图缺失" in blocked.error
    assert executor.contexts == []


@pytest.mark.parametrize("status", ["planning", "running", "retrying", "unknown", "paused"])
def test_dispatch_staging_cannot_requeue_an_existing_attempt(actor, status):
    repository = InMemoryAgentRunRepository()
    run = _queued_run(actor, "existing-attempt")
    run.status = status
    previous = repository.save(run)
    service = AgentOrchestrator(repository=repository)
    assert service.stage_run_for_dispatch(run.run_id).to_dict() == previous.to_dict()
    assert repository.get(run.run_id).to_dict() == previous.to_dict()


def test_dispatch_staging_is_idempotent_and_loses_to_concurrent_cancel(actor, monkeypatch):
    repository = InMemoryAgentRunRepository()
    service = AgentOrchestrator(repository=repository)
    queued = repository.save(_queued_run(actor, "stage-once"))
    first = service.stage_run_for_dispatch(queued.run_id)
    assert first.status == "queued"
    assert service.stage_run_for_dispatch(queued.run_id).to_dict() == first.to_dict()
    assert sum(event.event_type == "task.queued" for event in first.events) == 1

    other = repository.save(_queued_run(actor, "cancel-before-stage"))
    save_cas = repository.save_if_unchanged

    def cancel_before_cas(candidate, previous):
        cancelled = repository.get(previous.run_id)
        cancelled.status = "cancelled"
        repository.save(cancelled)
        return save_cas(candidate, previous)

    monkeypatch.setattr(repository, "save_if_unchanged", cancel_before_cas)
    stopped = service.stage_run_for_dispatch(other.run_id)
    assert stopped.status == "cancelled"
    assert "dispatch" not in stopped.metadata
    assert not any(event.event_type == "task.queued" for event in stopped.events)


class _ConcurrentExecutor:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.two_started = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.contexts: list[dict[str, object]] = []

    def execute(self, _step, *, runtime_context):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.contexts.append(dict(runtime_context))
            if self.active == 2:
                self.two_started.set()
        self.release.wait(timeout=3)
        with self._lock:
            self.active -= 1
        raw = {"success": True, "data": [], "total": 0, "page": 1, "per_page": 20}
        return {"success": True, "data": [], "total": 0, "raw": raw}


def _wait_until(predicate, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.parametrize("operation", ["claim", "heartbeat"])
def test_diagnostic_import_does_not_block_claims_or_heartbeats(monkeypatch, operation):
    import builtins

    from app.application.agent_orchestrator import run_diagnostics

    repository, queue = InMemoryAgentRunRepository(), InMemoryTaskExecutionRepository()
    run = repository.save(AgentRun("u", "ordinary queued work"))
    queue.enqueue(run)
    entered, import_release, worker_started, worker_release, renewed = (
        threading.Event() for _ in range(5)
    )
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        heartbeat_seconds=0.5,
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(run_diagnostics, "scan_agent_diagnostics", lambda **_: None)

    def execute(*_):
        worker_started.set()
        worker_release.wait(timeout=10)

    monkeypatch.setattr(dispatcher, "_execute_claim", execute)
    original_heartbeat, original_import = queue.heartbeat, builtins.__import__
    imports = []

    def heartbeat(*args, **kwargs):
        result = original_heartbeat(*args, **kwargs)
        if result:
            renewed.set()
        return result

    def blocked_import(name, *args, **kwargs):
        if name == "app.application.agent_orchestrator.run_diagnostics":
            imports.append(name)
            entered.set()
            assert import_release.wait(timeout=10)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(queue, "heartbeat", heartbeat)
    try:
        if operation == "heartbeat":
            # Establish the original live worker before blocking the next scan.
            dispatcher._last_diagnostic_scan = time.monotonic()
            dispatcher._dispatch_available()
            assert worker_started.wait(timeout=2)
        dispatcher._last_diagnostic_scan = float("-inf")
        monkeypatch.setattr(builtins, "__import__", blocked_import)
        dispatcher.start()
        assert entered.wait(timeout=2)
        if operation == "claim":
            assert worker_started.wait(timeout=2), "diagnostic import blocked the original claim"
            assert queue.get(run.run_id).state == "running"
        else:
            before = queue.get(run.run_id).heartbeat_at
            renewed.clear()
            with dispatcher._active_lock:
                dispatcher._active[run.run_id].last_heartbeat -= 10
            assert renewed.wait(timeout=2), "diagnostic import blocked the original heartbeat"
            assert queue.get(run.run_id).heartbeat_at != before
        assert imports == ["app.application.agent_orchestrator.run_diagnostics"]
        assert dispatcher._diagnostic_worker.is_alive()
    finally:
        import_release.set()
        worker_release.set()
        dispatcher.stop(timeout=2)


def test_stopped_diagnostic_import_cannot_start_scan_after_restart(monkeypatch):
    import builtins

    from app.application.agent_orchestrator import run_diagnostics

    entered, release = threading.Event(), threading.Event()
    scans, imports = [], []
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        poll_seconds=0.02,
    )
    monkeypatch.setattr(dispatcher, "_recover_outcomes", lambda: None)
    monkeypatch.setattr(run_diagnostics, "scan_agent_diagnostics", lambda **kw: scans.append(kw))
    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "app.application.agent_orchestrator.run_diagnostics":
            imports.append(name)
            entered.set()
            assert release.wait(timeout=10)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    try:
        dispatcher.start()
        assert entered.wait(timeout=2)
        stopped, worker = dispatcher._stop, dispatcher._diagnostic_worker
        assert worker is not None and worker.is_alive()
        dispatcher.stop(timeout=0.05)
        assert stopped.is_set()
        dispatcher.start()
        assert dispatcher._stop is not stopped
        assert dispatcher._diagnostic_worker is worker
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert scans == []
        assert imports == ["app.application.agent_orchestrator.run_diagnostics"]
        assert dispatcher._diagnostic_continue is False
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def _stub_recovery_scans(monkeypatch, first, *, real_feedback=False):
    """Keep the real dispatcher and control only external readback latency."""
    delivered = threading.Event()
    counts = dict.fromkeys(("cancel", "goal", "verification", "outcome", "xiaox", "delivery"), 0)
    scans = (
        ("cancel", "agent_orchestrator.run_lifecycle", "reconcile_cancelled_subtasks"),
        ("goal", "agent_runtime.goal_verification_task", "enqueue_pending_goal_verifications"),
        (
            "verification",
            "agent_orchestrator.verification_recovery",
            "reconcile_pending_verifications",
        ),
        ("outcome", "enterprise_cognition.outcomes", "reconcile_pending_outcomes"),
        ("xiaox", None, "resume_ready_xiaox_runs"),
        ("delivery", "ai_chat.queued_chat_delivery", "reconcile_pending_chat_replies"),
    )
    for name, module, function in scans:

        def observe(*, _name=name, **kwargs):
            counts[_name] += 1
            if _name == "goal":
                first(**kwargs)
            if _name == "delivery":
                delivered.set()
            return 0

        prefix = (
            f"app.application.{module}" if module else "app.infrastructure.xiaox.receipt_projection"
        )
        monkeypatch.setattr(f"{prefix}.{function}", observe)
    if not real_feedback:
        monkeypatch.setattr(AgentTaskDispatcher, "_recover_feedback", lambda *_, **__: None)
    monkeypatch.setattr("app.infrastructure.llm.trace_store.maintain_trace_delivery", lambda: {})
    return delivered, counts


def test_stalled_recovery_does_not_block_other_original_receipts(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(**_kwargs):
        entered.set()
        release.wait(timeout=5)

    delivered, counts = _stub_recovery_scans(monkeypatch, blocked)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher._recover_outcomes()
        assert entered.wait(timeout=2)
        assert delivered.wait(timeout=2), "one stalled observer starved independent recovery"
        assert "cancel_propagation" in dispatcher.snapshot()["recovery_observers"]
        for _ in range(5):
            dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1), (
            "a live observer must not be replaced or duplicated"
        )
        before = time.monotonic()
        dispatcher.stop(timeout=0.05)
        assert time.monotonic() - before < 0.5
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_recovery_scan_deadline_requests_cooperative_stop_without_cancelling_peers(monkeypatch):
    observed = threading.Event()

    def cancellable(*, stopped, **_):
        assert _wait_until(stopped, timeout=1), "scan did not receive its deadline cancellation"
        observed.set()

    delivered, counts = _stub_recovery_scans(monkeypatch, cancellable)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        recovery_timeout_seconds=0.03,
    )
    try:
        dispatcher._recover_outcomes()
        assert delivered.wait(timeout=2) and observed.wait(timeout=2)
        worker = dispatcher._outcome_workers["goal_verification"].thread
        worker.join(timeout=2)
        health = dispatcher.snapshot()["recovery_observers"]
        assert health["goal_verification"]["outcome"] == "timeout"
        assert health["goal_verification"]["running"] is False
        assert dispatcher._stop.is_set() is False
        dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1)
    finally:
        dispatcher.stop(timeout=2)


def test_uncancellable_scan_keeps_its_bounded_slot_after_deadline(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def uncancellable(**_):
        entered.set()
        release.wait(timeout=5)

    delivered, counts = _stub_recovery_scans(monkeypatch, uncancellable)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        recovery_timeout_seconds=0.03,
    )
    try:
        dispatcher._recover_outcomes()
        assert entered.wait(timeout=2) and delivered.wait(timeout=2)
        assert _wait_until(
            lambda: dispatcher.snapshot()["recovery_observers"]["goal_verification"][
                "deadline_exceeded"
            ]
        )
        for _ in range(5):
            dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1), "timed-out live scans must retain their slot"
        health = dispatcher.snapshot()["recovery_observers"]["goal_verification"]
        assert health["running"] is True
        assert dispatcher._stop.is_set() is False
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_recovery_defect_is_isolated_and_does_not_spin(monkeypatch):
    def defect(**_kwargs):
        raise TypeError("private upstream detail")

    delivered, counts = _stub_recovery_scans(monkeypatch, defect)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher._recover_outcomes()
        assert delivered.wait(timeout=2), "a faulty observer killed other recovery paths"
        for _ in range(5):
            dispatcher._recover_outcomes()
        assert counts == dict.fromkeys(counts, 1)
    finally:
        dispatcher.stop(timeout=2)


def test_recovery_thread_start_failure_does_not_kill_peer_scans(monkeypatch):
    delivered, counts = _stub_recovery_scans(monkeypatch, lambda **_: None)
    original_start = threading.Thread.start

    def start(thread):
        if thread.name.endswith("-recover-goal_verification"):
            raise RuntimeError("thread capacity unavailable")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher._recover_outcomes()
        assert delivered.wait(timeout=2)
        dispatcher._recover_outcomes()
        assert counts["goal"] == 0
        assert all(counts[key] == 1 for key in counts if key != "goal")
        health = dispatcher.snapshot()["recovery_observers"]["goal_verification"]
        assert health["running"] is False and health["error_type"] == "RuntimeError"
    finally:
        dispatcher.stop(timeout=2)


def test_restart_does_not_revive_or_replace_stopped_inflight_observer(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    captured = []

    def blocked(*, stopped, **_):
        captured.append(stopped)
        entered.set()
        release.wait(timeout=5)

    delivered, counts = _stub_recovery_scans(monkeypatch, blocked)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        poll_seconds=0.02,
    )
    try:
        dispatcher.start()
        assert entered.wait(timeout=2) and delivered.wait(timeout=2)
        dispatcher.stop(timeout=0.1)
        assert captured[0]() is True
        dispatcher.start()
        assert dispatcher.snapshot()["running"] is True
        assert captured[0]() is True, "restart cleared the old scan's stop signal"
        assert counts["goal"] == 1
    finally:
        release.set()
        dispatcher.stop(timeout=2)


@pytest.mark.parametrize("kind", ["verification", "outcome"])
def test_stalled_original_readback_does_not_starve_another_run_of_same_kind(monkeypatch, kind):
    from types import SimpleNamespace

    from app.application.agent_orchestrator import verification_recovery
    from app.application.enterprise_cognition import outcomes

    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        max_workers=1,
    )
    entered, completed, release = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def read(run_id, **_):
        calls.append(run_id)
        if run_id == "slow":
            entered.set()
            release.wait(timeout=5)
        else:
            completed.set()
        return {"status": "observed"}

    module = verification_recovery if kind == "verification" else outcomes
    monkeypatch.setattr(
        module,
        "_candidates",
        lambda *_: [SimpleNamespace(run_id="slow"), SimpleNamespace(run_id="fast")],
    )
    monkeypatch.setattr(
        module,
        "recover_stopped_verification" if kind == "verification" else "recover_terminal_outcome",
        read,
    )
    scan = (
        module.reconcile_pending_verifications
        if kind == "verification"
        else module.reconcile_pending_outcomes
    )
    try:
        assert (
            scan(
                repository=dispatcher._run_repo,
                submit=lambda run_id, operation: dispatcher._submit_recovery_read(
                    kind, run_id, operation, dispatcher._stop
                ),
            )
            == 2
        )
        assert entered.wait(timeout=2) and completed.wait(timeout=2)
        for _ in range(5):
            assert (
                dispatcher._submit_recovery_read(
                    kind, "slow", lambda: pytest.fail("duplicate readback"), dispatcher._stop
                )
                is False
            )
        assert calls.count("slow") == calls.count("fast") == 1
        dispatcher.stop(timeout=0.05)
        assert (
            dispatcher._submit_recovery_read(kind, "after-stop", lambda: None, dispatcher._stop)
            is False
        )
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_stalled_readbacks_keep_a_bounded_number_of_slots():
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
        max_workers=2,
    )
    release = threading.Event()
    try:
        for index in range(2):
            assert dispatcher._submit_recovery_read(
                "verification", str(index), lambda: release.wait(timeout=5), dispatcher._stop
            )
        for index in range(2, 20):
            assert not dispatcher._submit_recovery_read(
                "verification", str(index), lambda: pytest.fail("capacity leak"), dispatcher._stop
            )
        assert dispatcher.snapshot()["recovery_readbacks"] == 2
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def _startup_failure_details(repository, runs):
    import json
    import sys
    import traceback

    frames = sys._current_frames()
    details = {
        "runs": [
            {
                "status": saved.status,
                "error": saved.error,
                "steps": [(step.status, step.error) for step in saved.steps],
            }
            for original in runs
            if (saved := repository.get(original.run_id)) is not None
        ],
        "task_stacks": {
            thread.name: [
                f"{entry.filename}:{entry.lineno} {entry.name}"
                for entry in traceback.extract_stack(frames[thread.ident])[-16:]
            ]
            for thread in threading.enumerate()
            if thread.name.startswith("agent-task-") and thread.ident in frames
        },
    }
    print("TASK_START_DIAGNOSTIC=" + json.dumps(details))
    return details


def test_dispatcher_runs_two_tasks_concurrently_with_stable_idempotency_keys(actor) -> None:
    run_repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    executor = _ConcurrentExecutor()
    runs = [_queued_run(actor, "task-one"), _queued_run(actor, "task-two")]
    for run in runs:
        run_repository.save(run)
        queue.enqueue(run, requested_by=str(actor.user_id))
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=run_repository,
        max_workers=2,
        poll_seconds=0.02,
        orchestrator_factory=lambda repository: _orchestrator_factory(repository, executor),
    )

    dispatcher.start()
    try:
        assert executor.two_started.wait(timeout=3), _startup_failure_details(run_repository, runs)
        assert dispatcher.snapshot()["active_count"] == 2
        executor.release.set()
        assert _wait_until(
            lambda: all(
                (run_repository.get(run.run_id) or run).status == "completed" for run in runs
            )
        )
    finally:
        executor.release.set()
        dispatcher.stop()

    assert executor.max_active == 2
    assert {str(context["task_id"]) for context in executor.contexts} == {
        "task-one",
        "task-two",
    }
    assert all(
        str(context["idempotency_key"]).startswith("agent:run_") for context in executor.contexts
    )
    assert all(queue.get(run.run_id).state == "succeeded" for run in runs)  # type: ignore[union-attr]


def test_expired_idempotent_step_recovers_but_non_idempotent_step_fails_closed(actor) -> None:
    repository = InMemoryAgentRunRepository()
    executor = _ConcurrentExecutor()
    executor.release.set()

    idempotent = _queued_run(actor, "recoverable")
    idempotent.status = "running"
    idempotent.steps[0].status = "running"
    idempotent.tool_calls.append(
        ToolCall(
            step_id=idempotent.steps[0].step_id,
            node_id="query",
            tool_id="business_db",
            action="read",
            status="running",
        )
    )
    repository.save(idempotent)
    recovered = _orchestrator_factory(repository, executor).execute_dispatched_run(
        idempotent.run_id,
        recovered=True,
    )

    assert recovered is not None
    assert recovered.status == "completed", recovered.to_dict()
    assert len(recovered.tool_calls) == 2
    assert recovered.tool_calls[0].status == "failed"
    assert recovered.tool_calls[0].error == "worker_lease_expired"
    assert recovered.tool_calls[1].metadata["idempotency_key"].endswith(recovered.steps[0].step_id)

    unsafe = _queued_run(actor, "unsafe", idempotent=False)
    unsafe.status = "running"
    unsafe.steps[0].status = "running"
    repository.save(unsafe)
    calls_before = len(executor.contexts)
    blocked = _orchestrator_factory(repository, executor).execute_dispatched_run(
        unsafe.run_id,
        recovered=True,
    )

    assert blocked is not None
    assert blocked.status == "blocked"
    assert blocked.error == "non_idempotent_recovery_blocked"
    assert blocked.metadata["non_retryable"] is True
    assert blocked.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert len(executor.contexts) == calls_before


@pytest.mark.parametrize("legacy_claim", [False, True])
def test_quote_recovery_uses_real_registry_and_does_not_replay_unknown_write(legacy_claim, actor):
    from app.application.workflow.workflow_types import WorkflowNode

    repository = InMemoryAgentRunRepository()
    executor = _ConcurrentExecutor()
    executor.release.set()
    orchestrator = _orchestrator_factory(repository, executor)
    run = _queued_run(actor, "unknown-quote")
    run.steps = [
        orchestrator._step_from_node(
            WorkflowNode(
                node_id="quote",
                tool_id="sales",
                action="quote",
                idempotent=True,
                params={
                    "customer_id": 1,
                    "items": [{"product_id": 2, "quantity": 1, "unit_price": 50}],
                },
            )
        )
    ]
    assert run.steps[0].idempotent is False  # Registry overrides planner optimism.
    if legacy_claim:
        run.steps[0].idempotent = True  # Simulate an already persisted pre-fix plan.
    run.status = "running"
    run.steps[0].status = "running"
    repository.save(run)
    recovered = orchestrator.execute_dispatched_run(run.run_id, recovered=True)
    assert recovered.status == "blocked"
    assert recovered.error == "non_idempotent_recovery_blocked"
    assert executor.contexts == []


def test_dispatcher_restart_claims_expired_lease_and_completes_idempotent_task(actor) -> None:
    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    executor = _ConcurrentExecutor()
    executor.release.set()
    run = _queued_run(actor, "restart-recovery")
    run.status = "running"
    run.steps[0].status = "running"
    run.tool_calls.append(
        ToolCall(
            step_id=run.steps[0].step_id,
            node_id="query",
            tool_id="business_db",
            action="read",
            status="running",
        )
    )
    repository.save(run)
    queue.enqueue(run, requested_by=str(actor.user_id))
    assert queue.claim("stopped-process", lease_seconds=0.01) is not None
    time.sleep(1.05)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        orchestrator_factory=lambda run_repository: _orchestrator_factory(
            run_repository,
            executor,
        ),
    )

    dispatcher.start()
    try:
        assert _wait_until(lambda: (repository.get(run.run_id) or run).status == "completed")
    finally:
        dispatcher.stop()

    execution = queue.get(run.run_id)
    recovered = repository.get(run.run_id)
    assert execution is not None and execution.recovery_count == 1
    assert execution.state == "succeeded"
    assert recovered is not None and len(recovered.tool_calls) == 2
    assert recovered.tool_calls[0].error == "worker_lease_expired"


def test_timeout_unknown_releases_worker_slot_and_prevents_repair_replay(monkeypatch, actor):
    monkeypatch.setenv("XCAGI_AGENT_TOOL_HARD_TIMEOUT_REQUIRED", "true")
    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    calls = []

    class DeadlineExecutor:
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            assert deadline_monotonic == runtime_context["deadline_monotonic"]
            calls.append(runtime_context["idempotency_key"])
            raise TimeoutError

    runs = [_queued_run(actor, "timeout-one"), _queued_run(actor, "timeout-two")]
    for run in runs:
        run.metadata["repair_overrides"] = {"query": {"retry": True, "max_attempts": 3}}
        repository.save(run)
        queue.enqueue(run)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        max_workers=1,
        poll_seconds=0.02,
        orchestrator_factory=lambda repo: _orchestrator_factory(repo, DeadlineExecutor()),
    )
    dispatcher.start()
    try:
        assert _wait_until(
            lambda: all(
                queue.get(run.run_id).state == "unknown"
                and queue.get(run.run_id).last_error_code == "needs_verification"
                for run in runs
            )
        )
        assert _wait_until(lambda: dispatcher.snapshot()["active_count"] == 0)
        assert len(calls) == 2 and len(set(calls)) == 2
        for run in runs:
            stored = repository.get(run.run_id)
            assert stored.status == "blocked"
            assert stored.metadata["non_retryable"] is True
            assert stored.metadata["recovery"]["state"] == "manual_reconciliation_required"
            assert stored.steps[0].attempt_count == 1
            with pytest.raises(ValueError):
                _orchestrator_factory(repository, DeadlineExecutor()).retry_run(run.run_id)
    finally:
        dispatcher.stop()


@pytest.mark.parametrize("open_effect", [False, True])
def test_worker_assertion_persists_matching_run_task_and_queue(monkeypatch, actor, open_effect):
    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    run = _queued_run(actor, "worker-assertion")
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)

    def fail_before_tool(*_args, **_kwargs):
        if open_effect:
            assert queue.mark_open_effect(
                run.run_id, "external", owner_id="worker", execution_count=claim.execution_count
            )
        raise AssertionError("workflow initialization failed")

    monkeypatch.setattr(AgentOrchestrator, "_execute_ready_steps", fail_before_tool)
    AgentTaskDispatcher(execution_repository=queue, run_repository=repository)._execute_claim(
        claim, "worker"
    )
    saved = repository.get(run.run_id)
    task = repository.get_task(user_id=run.user_id, task_id="worker-assertion")
    execution = queue.get(run.run_id)
    assert saved.status == task.status == ("blocked" if open_effect else "failed")
    assert execution.state == ("unknown" if open_effect else "failed")
    assert execution.last_error_code == (
        "needs_verification" if open_effect else "worker_execution_failed"
    )
    assert bool(saved.metadata.get("non_retryable")) is open_effect
    assert not saved.tool_calls
    assert queue.claim("another-worker", lease_seconds=30) is None


@pytest.mark.parametrize(
    "status, tool, output, expected",
    [
        ("paused", "products", {}, "paused"),
        ("blocked", "products", {}, "blocked"),
        ("waiting_user", "clarify", {}, "waiting_input"),
        ("waiting_user", "products", {}, "waiting_approval"),
        ("completed", "products", {"success": True, "pending_approval": True}, "waiting_approval"),
        ("completed", "products", {"success": True, "requires_token": True}, "waiting_auth"),
        ("completed", "products", {"success": True, "outcome_unknown": True}, "unknown"),
        ("running", "products", {}, "unknown"),
    ],
)
def test_worker_yield_preserves_unfinished_receipts(actor, status, tool, output, expected):
    from types import SimpleNamespace

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    run = _queued_run(actor, "yield-state")
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)
    run.status = status
    run.steps[0].tool_id = tool
    run.steps[0].status = "waiting_user" if status == "waiting_user" else status
    run.steps[0].output = output
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        orchestrator_factory=lambda _: SimpleNamespace(
            execute_dispatched_run=lambda *_args, **_kwargs: run
        ),
    )
    dispatcher._execute_claim(claim, "worker")
    stored = queue.get(run.run_id)
    assert stored.state == expected
    assert not stored.finished_at
    assert queue.claim("another-worker", lease_seconds=30) is None


@pytest.mark.parametrize(
    "state",
    ["waiting_approval", "waiting_auth", "waiting_input", "unknown", "timeout", "timed_out"],
)
def test_real_step_preserves_accepted_wait_without_inventing_unknown(actor, state):
    from types import SimpleNamespace

    calls = []
    output = {
        "success": False,
        "execution_state": state,
        "execution_accepted": True,
        "retryable": False,
        "task_id": "original-child",
        "approval_request_id": "original-approval",
    }

    def execute(step, *, runtime_context):
        calls.append(runtime_context["idempotency_key"])
        return dict(output)

    repository = InMemoryAgentRunRepository()
    queue = InMemoryTaskExecutionRepository()
    run = _queued_run(actor, f"accepted-{state}")
    repository.save(run)
    queue.enqueue(run)
    claim = queue.claim("worker", lease_seconds=30)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repository,
        orchestrator_factory=lambda repo: _orchestrator_factory(
            repo, SimpleNamespace(execute=execute)
        ),
    )
    dispatcher._execute_claim(claim, "worker")
    saved = repository.get(run.run_id)
    uncertain = state in {"unknown", "timeout", "timed_out"}
    assert queue.get(run.run_id).state == ("unknown" if uncertain else state)
    assert saved.steps[0].output["execution_state"] == state
    assert saved.steps[0].output["approval_request_id"] == "original-approval"
    assert saved.steps[0].output["task_id"] == "original-child"
    assert bool(saved.steps[0].output.get("reconciliation_required")) is uncertain
    assert (
        saved.metadata.get("recovery", {}).get("state") == "manual_reconciliation_required"
    ) is uncertain
    assert len(calls) == 1
    assert queue.claim("another-worker", lease_seconds=30) is None


@pytest.mark.parametrize(
    ("receipt", "expected"),
    [
        ({"execution_state": "paused"}, ("paused", "")),
        ({"execution_state": "blocked"}, ("blocked", "")),
        (
            {"execution_state": "blocked", "error_code": "runtime_policy_blocked"},
            ("blocked", "runtime_policy_blocked"),
        ),
        (
            {"execution_state": "blocked", "error_code": "owner_changed"},
            ("blocked", "owner_changed"),
        ),
        ({"execution_state": "waiting_user", "needs_user_input": True}, ("waiting_input", "")),
        ({"execution_state": "waiting_user", "requires_token": True}, ("waiting_auth", "")),
        ({"execution_state": "waiting_user", "pending_approval": True}, ("waiting_approval", "")),
        ({"execution_state": "waiting_input"}, ("waiting_input", "")),
        ({"execution_state": "waiting_auth"}, ("waiting_auth", "")),
        ({"execution_state": "waiting_approval"}, ("waiting_approval", "")),
        ({"execution_state": "running"}, ("waiting_approval", "")),
        ({"execution_state": "cancelled"}, ("cancelled", "")),
        ({"execution_state": "rejected"}, ("rejected", "")),
        ({"execution_state": "unknown"}, ("unknown", "needs_verification")),
        ({"execution_state": "partial"}, ("unknown", "needs_verification")),
        (
            {"execution_state": "blocked", "reconciliation_required": True},
            ("unknown", "needs_verification"),
        ),
        ({"execution_state": "completed", "ok": False}, ("unknown", "needs_verification")),
        (
            {"execution_state": "completed", "ok": True, "reconciliation_required": True},
            ("unknown", "needs_verification"),
        ),
        ({"execution_state": "completed", "ok": True}, ("succeeded", "")),
        ({"execution_state": "failed", "error_code": "model_error"}, ("failed", "model_error")),
        ({"execution_state": "unexpected"}, ("unknown", "needs_verification")),
    ],
)
def test_xiaox_queue_outcome_preserves_receipt_state(receipt, expected):
    from app.application.agent_orchestrator.task_execution_models import xiaox_queue_outcome

    assert xiaox_queue_outcome(receipt) == expected


def _assert_time_ledger_dialect(setup, request):
    selected = request.node.callspec.params["admission_sessions"]
    expected = "postgresql" if selected == "postgres" else "sqlite"
    with setup.store.repository.transaction(read_only=True) as db:
        assert db.get_bind().dialect.name == expected
    # The authenticated actor and its real host permissions keep their original
    # SQLite isolation even while task/queue transactions exercise PostgreSQL.
    with setup.actor.factory() as db:
        assert db.get_bind().dialect.name == "sqlite"


def _admit_deferred_timed_child(setup, monkeypatch, *, call_id="deferred-read"):
    from tests.fixtures.xiaox_goal_review import freeze_inventory
    from tests.test_application.test_xiaox_tools import _invoke

    if not setup.store.get(setup.run.run_id).run.metadata.get("runtime_goal_inventory_task"):
        setup.store.update(
            setup.run.run_id,
            lambda parent, _metadata: freeze_inventory(
                parent, [{"source": parent.message, "kind": "read"}]
            ),
        )
    # Defer the synchronous dispatch only. Admission, frozen plan, call identity
    # and queue are the original product paths; no business result is fabricated.
    with monkeypatch.context() as pending:
        pending.setattr(
            setup.bridge.orchestrator,
            "execute_dispatched_run",
            setup.store.repository.get,
        )
        receipt = _invoke(
            setup.bridge,
            setup.grant.mcp_token,
            "execute_action",
            {
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": call_id},
                "call_id": call_id,
            },
        )
    child = setup.store.repository.get(receipt["run_id"])
    assert child.tool_calls == []
    assert not ((child.metadata.get("execution") or {}).get("active_time") or {}).get("segments")
    return child


def _start_original_timed_attempt(repository, queue, child, *, owner, lease_seconds=6.0):
    import copy

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
    from app.application.agent_runtime.verification_budget import (
        start_child_time,
        time_budget_write,
    )

    queue.enqueue(child, requested_by=child.user_id)
    claim = queue.claim(owner, lease_seconds=lease_seconds, run_id=child.run_id)
    assert claim is not None
    candidate = copy.deepcopy(repository.get(child.run_id))
    previous = copy.deepcopy(candidate)
    candidate.status = "running"
    candidate.metadata.setdefault("execution", {}).update(state="active", started_at=utc_now_iso())
    guarded = ClaimedRunRepository(repository, claim, owner)
    with worker_claim_scope(repository, claim, owner), time_budget_write(child.run_id):
        deadline = start_child_time(guarded, candidate)
        assert guarded.save_if_unchanged(candidate, previous)
    return claim, deadline


def test_restart_retains_measured_child_time_and_reserves_unconfirmed_lease_tail(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    import copy

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        WorkerLeaseLost,
    )
    from app.application.agent_runtime.verification_budget import (
        finish_child_time,
        runtime_time_remaining,
        start_child_time,
        time_budget_write,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    started = clock[0]
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    repository = setup.store.repository
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    first, deadline = _start_original_timed_attempt(
        repository, queue, child, owner="crashed-worker"
    )
    assert deadline == started + 30.0
    stale = repository.get(child.run_id)
    clock[0] += 4.0
    assert queue.heartbeat(
        child.run_id, "crashed-worker", execution_count=first.execution_count, lease_seconds=4.0
    )
    observed = setup.store.reconcile_active_time(setup.run.run_id)
    assert observed.metadata["active_seconds"] == 4.0
    assert observed.metadata["active_reserved_seconds"] == 0.0

    # The process does not report a finish. Reclaiming a lease cannot prove the
    # already-started invocation stopped at lease expiry rather than its deadline.
    clock[0] = started + 10.0
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    recovered_queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    replacement = recovered_queue.claim(
        "replacement-worker", lease_seconds=90.0, run_id=child.run_id
    )
    assert replacement is not None and replacement.execution_count == first.execution_count + 1
    store = XiaoxBindingStore(reopened)
    frozen = store.reconcile_active_time(setup.run.run_id)
    assert frozen.metadata["active_seconds"] == 4.0
    assert frozen.metadata["active_reserved_seconds"] == 26.0
    assert runtime_time_remaining(frozen.run, frozen.metadata) == 0.0
    assert runtime_time_remaining(frozen.run, frozen.metadata, verification=True) == 10.0
    pending = frozen.metadata["active_budget"]["unconfirmed"]
    assert list(pending) == [f"{child.run_id}:1"]
    assert pending[f"{child.run_id}:1"] == {
        "start": started + 4.0,
        "end": deadline,
        "state": "lease_tail_unknown",
    }
    current = reopened.get(child.run_id)
    assert current.tool_calls == []
    with worker_claim_scope(reopened, replacement, "replacement-worker"):
        with time_budget_write(child.run_id), pytest.raises(XiaoxBindingError) as error:
            start_child_time(
                ClaimedRunRepository(reopened, replacement, "replacement-worker"),
                copy.deepcopy(current),
            )
    assert error.value.code == "runtime_budget_exhausted"
    assert reopened.get(child.run_id).to_dict() == current.to_dict()

    assert not recovered_queue.heartbeat(
        child.run_id, "crashed-worker", execution_count=first.execution_count, lease_seconds=90.0
    )
    assert (
        recovered_queue.finish(
            child.run_id, "crashed-worker", "failed", execution_count=first.execution_count
        )
        is None
    )
    with worker_claim_scope(reopened, first, "crashed-worker"), time_budget_write(child.run_id):
        with pytest.raises(WorkerLeaseLost):
            finish_child_time(stale)
            ClaimedRunRepository(reopened, first, "crashed-worker").save(stale)

    changed = copy.deepcopy(frozen.run)
    changed.metadata["xiaox_runtime"]["active_budget"]["unconfirmed"] = {}
    with pytest.raises(ValueError):
        reopened.save(changed)
    for _ in range(2):
        durable = store.reconcile_active_time(setup.run.run_id)
        assert durable.metadata["active_seconds"] == 4.0
        assert durable.metadata["active_reserved_seconds"] == 26.0
        assert durable.metadata["active_budget"]["unconfirmed"] == pending
    assert reopened.get(child.run_id).tool_calls == []


def test_unrelated_live_worker_cannot_supply_child_time_authority(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    import copy

    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_budget import (
        start_child_time,
        time_budget_write,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    original = setup.store.repository.get(child.run_id).to_dict()
    unrelated = _queued_run(setup.actor, "different-root-same-owner")
    setup.store.repository.save(unrelated)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    queue.enqueue(unrelated, requested_by=unrelated.user_id)
    claim = queue.claim("other-root-worker", lease_seconds=60.0, run_id=unrelated.run_id)
    assert claim is not None
    with worker_claim_scope(setup.store.repository, claim, "other-root-worker"):
        with time_budget_write(child.run_id), pytest.raises(XiaoxBindingError) as error:
            start_child_time(setup.store.repository, copy.deepcopy(child))
    assert error.value.code == "evidence_mismatch"
    assert setup.store.repository.get(child.run_id).to_dict() == original
    parent = setup.store.get(setup.run.run_id)
    assert parent.metadata["active_seconds"] == 0.0
    assert parent.metadata["active_reserved_seconds"] == 0.0


def test_parent_time_fold_retries_a_child_finish_between_snapshot_and_queue_read(
    trusted_actor, monkeypatch, tmp_path, admission_sessions, request
):
    from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository
    from app.application.agent_runtime.verification_budget import (
        finish_child_time,
        time_budget_write,
    )
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    started = clock[0]
    setup = _time_budget_bridge(
        trusted_actor, monkeypatch, tmp_path, ledger_factory=admission_sessions
    )
    _assert_time_ledger_dialect(setup, request)
    child = _admit_deferred_timed_child(setup, monkeypatch)
    repository = setup.store.repository
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    claim, _deadline = _start_original_timed_attempt(
        repository, queue, child, owner="finishing-worker", lease_seconds=60.0
    )
    original_get = repository.get
    interleaved = []

    def get_then_finish(run_id):
        snapshot = original_get(run_id)
        if run_id == child.run_id and not interleaved:
            interleaved.append(True)
            fresh = SQLAlchemyAgentRunRepository(
                session_factory=admission_sessions, auto_create=False
            )
            finished = fresh.get(child.run_id)
            clock[0] = started + 5.0
            finished.metadata["execution"].update(state="idle", finished_at=utc_now_iso())
            with worker_claim_scope(fresh, claim, "finishing-worker"):
                with time_budget_write(child.run_id):
                    finish_child_time(finished)
                    ClaimedRunRepository(fresh, claim, "finishing-worker").save(finished)
            # The queue can heartbeat while the worker settles its ended attempt.
            # That later heartbeat must not lengthen the already-finished child.
            clock[0] = started + 8.0
            assert queue.heartbeat(
                child.run_id,
                "finishing-worker",
                execution_count=claim.execution_count,
                lease_seconds=60.0,
            )
        return snapshot

    monkeypatch.setattr(repository, "get", get_then_finish)
    settled = setup.store.reconcile_active_time(setup.run.run_id)
    assert interleaved == [True]
    assert settled.metadata["active_seconds"] == 5.0
    assert settled.metadata["active_reserved_seconds"] == 0.0
    assert settled.metadata["active_budget"]["measured"] == [[started, started + 5.0]]
    assert settled.metadata["active_budget"]["unconfirmed"] == {}
    saved = original_get(child.run_id)
    assert saved.metadata["execution"]["active_time"]["segments"][0]["finished_at"] == started + 5.0


@pytest.mark.parametrize("old_evidence", ["started_attempt", "completed_call"])
def test_used_legacy_child_without_intervals_cannot_refill_or_double_charge_parent(
    trusted_actor, monkeypatch, tmp_path, old_evidence, admission_sessions, request
):
    import copy
    import json

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_runtime.verification_budget import (
        record_runtime_time,
        runtime_time_remaining,
    )
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from tests.test_application.test_xiaox_plan_revisions import (
        _controlled_runtime_clock,
        _time_budget_bridge,
    )

    clock = _controlled_runtime_clock(monkeypatch)
    setup = _time_budget_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        ledger_factory=admission_sessions,
        runtime_config={},
    )
    _assert_time_ledger_dialect(setup, request)
    # The old scalar can include the synchronous child's time already. Missing
    # interval provenance cannot establish which part of this seven seconds did.
    # Freeze the pre-interval representation before any timed child is admitted;
    # an already-initialized ledger must never be erased to recreate an old run.
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            runtime_config={"max_active_seconds": 40.0}, active_seconds=7.0
        ),
    )
    child = _admit_deferred_timed_child(setup, monkeypatch)
    if old_evidence == "started_attempt":
        queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
        _start_original_timed_attempt(
            setup.store.repository, queue, child, owner="pre-upgrade-worker"
        )
    else:
        from app.application import get_customer_app_service

        monkeypatch.setattr(
            "app.application.customer_app_service.get_customers_session", setup.actor.factory
        )

        def dispatch(tool, action, params):
            clock[0] += 5.0
            raw = get_customer_app_service().get_all(keyword=params["keyword"], page=1, per_page=20)
            return {
                "success": bool(raw.get("success")),
                "data": raw.get("data", []),
                "total": raw.get("total"),
                "raw": raw,
            }

        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
        )
        completed = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
        assert completed.status == "completed", completed.to_dict()
        assert completed.tool_calls[0].status == "completed"
        assert completed.tool_calls[0].metadata["verification"]["status"] in {
            "verified",
            "not_required",
        }
    before = setup.store.repository.get(child.run_id)
    calls = [call.to_dict() for call in before.tool_calls]
    assert before.metadata["execution"]["active_time"]["segments"]
    assert setup.store.get(setup.run.run_id).metadata["active_seconds"] == 7.0

    # Represent the historical SQL shape at the upgrade boundary, retaining
    # actual execution and QC evidence. Ordinary save is separately forbidden
    # from removing this host-owned field on a newly measured task.
    with setup.store.repository.transaction() as db:
        row = db.get(AgentRunRecord, child.run_id)
        payload = json.loads(row.payload_json)
        payload["metadata"]["execution"].pop("active_time")
        row.payload_json = json.dumps(payload, ensure_ascii=False)
    reopened = SQLAlchemyAgentRunRepository(session_factory=admission_sessions, auto_create=False)
    store = XiaoxBindingStore(reopened)
    settled = store.reconcile_active_time(setup.run.run_id)
    accounting = settled.metadata["active_budget"]
    assert settled.metadata["active_seconds"] == accounting["initial_seconds"] == 7.0
    assert accounting["measured"] == []
    assert accounting["legacy_unresolved"] == {
        child.run_id: {
            "reason": "missing_execution_intervals",
            "parent_call_id": "deferred-read",
        }
    }
    assert accounting["legacy_reserved_seconds"] == 23.0
    assert settled.metadata["active_reserved_seconds"] == 23.0
    assert runtime_time_remaining(settled.run, settled.metadata) == 0.0
    assert runtime_time_remaining(settled.run, settled.metadata, verification=True) == 10.0
    with pytest.raises(XiaoxBindingError) as error:
        store.check_current(setup.run.run_id)
    assert error.value.code == "time_reconciliation_required"
    assert [call.to_dict() for call in reopened.get(child.run_id).tool_calls] == calls

    changed = copy.deepcopy(settled.run)
    changed.metadata["xiaox_runtime"]["active_budget"]["legacy_unresolved"] = {}
    changed.metadata["xiaox_runtime"]["active_budget"]["legacy_reserved_seconds"] = 0.0
    with pytest.raises(ValueError):
        reopened.save(changed)
    clock[0] += 20.0
    started = clock[0]
    clock[0] += 4.0
    store.update(
        setup.run.run_id, lambda _run, metadata: record_runtime_time(metadata, started, clock[0])
    )
    again = store.reconcile_active_time(setup.run.run_id)
    assert again.metadata["active_seconds"] == 11.0
    assert again.metadata["active_budget"]["initial_seconds"] == 7.0
    assert again.metadata["active_budget"]["legacy_reserved_seconds"] == 23.0
    assert runtime_time_remaining(again.run, again.metadata, verification=True) == 6.0
    assert [call.to_dict() for call in reopened.get(child.run_id).tool_calls] == calls
