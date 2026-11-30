"""Original SQL receipt recovery and automatic consumer lifecycle fault probes."""

from __future__ import annotations

import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import InMemoryAgentRunRepository
from app.application.agent_orchestrator import observation_recovery as recovery
from app.application.agent_orchestrator.observation_contract import list_observations
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_repository import (
    InMemoryTaskExecutionRepository,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from tests.test_application.test_task_dispatcher import _stub_recovery_scans
from tests.test_application.test_verification_recovery import _run


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    url = f"sqlite:///{tmp_path / 'observations.sqlite'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = _run(status=getattr(request, "param", "blocked"))
    run.metadata[recovery.PENDING] = True
    run.tool_calls[0].metadata["observation_pending"] = True
    repo.save(run)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor.AgentToolExecutor.execute",
        lambda *args, **kwargs: pytest.fail("observation recovery cannot execute a tool"),
    )
    yield SimpleNamespace(url=url, engine=engine, factory=factory, repo=repo, queue=queue, run=run)
    engine.dispose()


def test_reopen_original_pending_receipt_acknowledges_once_without_business_success(world):
    before = world.repo.get(world.run.run_id)
    world.engine.dispose()
    fresh_engine = create_engine(world.url)
    fresh = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=fresh_engine))
    try:
        assert recovery.reconcile_pending_observations(repository=fresh)["recovered"] == 1
        assert recovery.reconcile_pending_observations(repository=fresh)["recovered"] == 0
        after = fresh.get(before.run_id)
        assert after.status == before.status
        assert after.tool_calls[0].output == before.tool_calls[0].output
        assert after.tool_calls[0].cost_units == before.tool_calls[0].cost_units
        assert "observation_pending" not in after.tool_calls[0].metadata
        assert recovery.PENDING not in after.metadata
        observations = list_observations(after)
        assert len(observations) == 1
        assert observations[0]["knowledge_kind"] == "unknown"
        assert observations[0]["success"] is False
        assert world.queue.get(before.run_id) is None
    finally:
        fresh_engine.dispose()


@pytest.mark.parametrize("world", ["succeeded", "timed_out", "unknown"], indirect=True)
def test_observation_ack_preserves_canonical_run_and_task_state(world, request):
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import tenant_id_of_run

    before = world.repo.get(world.run.run_id)
    assert before.status == request.node.callspec.params["world"]
    identity = {
        "user_id": before.user_id,
        "task_id": task_context_of(before)["task_id"],
        "tenant_id": tenant_id_of_run(before),
    }
    before_task = world.repo.get_task(**identity)
    transitions = [
        event.to_dict() for event in before.events if event.event_type == "run.state_changed"
    ]

    assert recovery.reconcile_pending_observations(repository=world.repo)["recovered"] == 1
    after = world.repo.get(before.run_id)
    after_task = world.repo.get_task(**identity)
    assert after.status == before.status
    assert after.error == before.error
    assert (after_task.status, after_task.active_run_id) == (
        before_task.status,
        before_task.active_run_id,
    )
    assert after.tool_calls[0].output == before.tool_calls[0].output
    assert after.tool_calls[0].cost_units == before.tool_calls[0].cost_units
    assert [
        event.to_dict() for event in after.events if event.event_type == "run.state_changed"
    ] == transitions
    assert recovery.PENDING not in after.metadata
    assert "observation_pending" not in after.tool_calls[0].metadata
    assert list_observations(after)[0]["knowledge_kind"] == "unknown"
    assert recovery.reconcile_pending_observations(repository=world.repo)["recovered"] == 0
    assert world.queue.get(before.run_id) is None


def test_database_failure_does_not_acknowledge_pending_receipt(world, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(
            world.repo, "save_if_unchanged", lambda *args: (_ for _ in ()).throw(OSError())
        )
        report = recovery.reconcile_pending_observations(repository=world.repo)
    assert report["errors"] == 1
    assert world.repo.get(world.run.run_id).metadata[recovery.PENDING] is True
    assert not list_observations(world.repo.get(world.run.run_id))
    assert recovery.reconcile_pending_observations(repository=world.repo)["recovered"] == 1


def test_missing_frozen_receipt_retains_durable_retry_window(world):
    run = world.repo.get(world.run.run_id)
    run.tool_calls[0].metadata.pop("verification_contract")
    # Represent an actual legacy persisted row, not a concurrent evidence overwrite.
    import json

    from app.db.models.agent import AgentRunRecord

    with world.repo.transaction() as db:
        db.get(AgentRunRecord, run.run_id).payload_json = json.dumps(run.to_dict())
    report = recovery.reconcile_pending_observations(repository=world.repo, now=100)
    stored = world.repo.get(run.run_id)
    assert report["recovered"] == 0
    assert stored.metadata[recovery.PENDING] is True
    assert stored.metadata[recovery.RECOVERY]["error"] == "original_receipt_unavailable"
    next_at = stored.metadata[recovery.RECOVERY]["next_attempt_at"]
    assert next_at > 100
    assert recovery.reconcile_pending_observations(repository=world.repo, now=101)["recovered"] == 0
    assert world.repo.get(run.run_id).metadata[recovery.RECOVERY]["attempts"] == 1
    recovery.reconcile_pending_observations(repository=world.repo, now=next_at)
    assert world.repo.get(run.run_id).metadata[recovery.RECOVERY]["attempts"] == 2


def test_live_execution_lease_is_not_touched_by_receipt_recovery(world):
    world.queue.enqueue(world.run)
    claim = world.queue.claim("worker", lease_seconds=60)
    before = world.queue.get(world.run.run_id)
    result = recovery.reconcile_pending_observations(repository=world.repo)
    assert result["pending"] == 1 and result["recovered"] == 0
    assert world.queue.get(world.run.run_id) == before
    world.queue.finish(world.run.run_id, "worker", "blocked", execution_count=claim.execution_count)
    assert recovery.reconcile_pending_observations(repository=world.repo)["recovered"] == 1


def test_concurrent_observers_commit_one_projection_and_no_tool_replay(world, monkeypatch):
    from app.application.agent_orchestrator import observation_contract

    barrier = Barrier(2)
    original = observation_contract.recover_tool_observations

    def synchronize(run):
        barrier.wait(timeout=5)
        return original(run)

    monkeypatch.setattr(observation_contract, "recover_tool_observations", synchronize)
    # Initialize all DDL before opening two concurrent reader/writer connections.
    world.queue.get(world.run.run_id)
    repos = [SQLAlchemyAgentRunRepository(session_factory=world.factory) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        reports = list(
            executor.map(
                lambda repo: recovery.reconcile_pending_observations(repository=repo), repos
            )
        )
    assert sum(report["recovered"] for report in reports) == 1
    assert sum(report["conflicts"] for report in reports) == 1
    assert len(list_observations(world.repo.get(world.run.run_id))) == 1


def test_late_observer_cannot_overwrite_user_cancellation(world, monkeypatch):
    original = world.repo.save_if_unchanged

    def cancel_first(run, previous):
        changed = world.repo.get(run.run_id)
        changed.status = "cancelled"
        world.repo.save(changed)
        return original(run, previous)

    with monkeypatch.context() as patch:
        patch.setattr(world.repo, "save_if_unchanged", cancel_first)
        assert recovery.reconcile_pending_observations(repository=world.repo)["conflicts"] == 1
    stored = world.repo.get(world.run.run_id)
    assert stored.status == "cancelled"
    assert stored.metadata[recovery.PENDING] is True
    recovery.reconcile_pending_observations(repository=world.repo)
    assert world.repo.get(world.run.run_id).status == "cancelled"


def test_existing_dispatcher_tick_recovers_feedback_after_consumer_exception(world, monkeypatch):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.domain.neuro.evolution import learning_feedback

    calls = []

    def learn():
        calls.append(True)
        if len(calls) == 1:
            raise OSError("injected disconnect")
        return {"updated": True, "backlog": 0, "window_size": 50}

    monkeypatch.setattr(learning_feedback, "maybe_trigger_online_learner", learn)
    monkeypatch.setattr(
        "app.application.dataset_rag.auto_sync_scheduler.ensure_source_observer",
        lambda: {"status": "ok"},
    )
    monkeypatch.setattr(
        "app.neuro_bus.bus.get_neuro_bus", lambda: SimpleNamespace(is_running=False)
    )
    dispatcher = AgentTaskDispatcher(run_repository=world.repo, execution_repository=world.queue)
    dispatcher._recover_feedback()
    first = dispatcher.snapshot()["feedback"]
    assert first["observations"]["recovered"] == 1
    assert first["learning"]["error"] == "OSError"
    dispatcher._recover_feedback()
    second = dispatcher.snapshot()["feedback"]
    assert second["learning"]["updated"] is True
    assert second["observations"]["recovered"] == 0
    assert second["completed_at"] >= first["completed_at"]


def test_feedback_health_distinguishes_normal_silence_from_stalled_consumer(monkeypatch):
    from app.application.agent_orchestrator import task_dispatcher
    from app.neuro_bus.health_monitor import HealthMonitor
    from app.neuro_bus.health_monitor_types import HealthStatus

    snapshot = {
        "running": True,
        "feedback": {"completed_at": time.time(), "learning": {"backlog": 0}},
    }
    monkeypatch.setattr(task_dispatcher, "agent_feedback_status", lambda: copy.deepcopy(snapshot))
    monitor = HealthMonitor()
    assert monitor._check_feedback_consumers().status == HealthStatus.HEALTHY
    snapshot["feedback"]["completed_at"] -= 120
    assert "consumer_stalled" in monitor._check_feedback_consumers().details["reasons"]


def test_feedback_health_reports_blocked_learning_and_source_workers(monkeypatch):
    from app.application.agent_orchestrator import task_dispatcher
    from app.neuro_bus.health_monitor import HealthMonitor
    from app.neuro_bus.health_monitor_types import HealthStatus

    snapshot = {
        "running": True,
        "feedback": {
            "completed_at": time.time(),
            "learning": {
                "status": "blocked",
                "reason": "missing_routing_decision",
                "blocked_missing_routing_decision": 1,
                "scope_issues": ["torch_unavailable"],
            },
            "external": {"status": "stalled", "running": True},
        },
    }
    monkeypatch.setattr(task_dispatcher, "agent_feedback_status", lambda: snapshot)
    result = HealthMonitor()._check_feedback_consumers()
    assert result.status == HealthStatus.DEGRADED
    assert set(result.details["reasons"]) == {
        "learning_blocked",
        "learning_dependency_unavailable",
        "learning_evidence_gap",
        "external_stalled",
    }


def test_installed_subscription_catalog_refreshes_additions_and_removals(monkeypatch):
    from app.application.enterprise_cognition import projection
    from app.neuro_bus.bus import NeuroBus

    bus = NeuroBus()
    catalog = [{"event_type": "enterprise.first"}]
    monkeypatch.setattr(projection, "subscription_catalog", lambda: tuple(catalog))
    monkeypatch.setattr(
        "app.infrastructure.enterprise_cognition_events.install_source_observer", lambda: None
    )
    try:
        assert projection.register_enterprise_subscriptions(bus) == 1
        assert projection.register_enterprise_subscriptions(bus) == 1
        original = bus._enterprise_projection_subscriptions[0]
        catalog.append({"event_type": "enterprise.second"})
        assert projection.register_enterprise_subscriptions(bus) == 2
        assert bus._enterprise_projection_subscriptions[0] is original
        catalog.pop(0)
        assert projection.register_enterprise_subscriptions(bus) == 1
        assert not bus._handlers["enterprise.first"]
        assert len(bus._handlers["enterprise.second"]) == 1
        handle = bus._enterprise_projection_subscriptions[0]
        bus.unsubscribe(handle)
        assert projection.register_enterprise_subscriptions(bus) == 1
        assert len(bus._handlers["enterprise.second"]) == 1
        assert bus._enterprise_projection_subscriptions[0] is not handle
    finally:
        bus._executor.shutdown(wait=False)


@pytest.mark.asyncio
async def test_neuro_manager_restarts_same_bus_without_duplicate_handlers(monkeypatch):
    from app.neuro_bus import bus_setup
    from app.neuro_bus.bus import NeuroBus

    bus = NeuroBus()
    monkeypatch.setattr(bus_setup, "get_neuro_bus", lambda: bus)
    manager = bus_setup.NeuroBusManager()
    try:
        await manager.start()
        await bus.stop()  # Simulate a component failure outside manager teardown.
        await manager.start()
        assert bus.is_running
        assert len(bus._handlers["system.*"]) == 1
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_neuro_runtime_registers_actual_replacement_bus(monkeypatch):
    from app.neuro_bus import register_runtime
    from app.neuro_bus.bus import NeuroBus

    buses = [NeuroBus(), NeuroBus()]
    current = [buses[0]]
    registered = []

    async def setup():
        await current[0].start()

    async def register(bus):
        registered.append(bus)
        return {}

    monkeypatch.setattr(register_runtime, "_registered_bus", None)
    monkeypatch.setattr(register_runtime, "get_neuro_bus", lambda: current[0])
    monkeypatch.setattr(register_runtime, "setup_neuro_bus", setup)
    monkeypatch.setattr(register_runtime, "register_all_neuro_domains", lambda: None)
    monkeypatch.setattr(register_runtime, "log_subscription_snapshot", lambda bus: None)
    monkeypatch.setattr(
        "app.mod_sdk.neuro_bus_handler_registry.register_domain_handlers_for_runtime", register
    )
    monkeypatch.setattr(
        "app.application.enterprise_cognition.projection.register_enterprise_subscriptions",
        lambda bus: 0,
    )
    try:
        await register_runtime.register_neuro_runtime()
        await register_runtime.register_neuro_runtime()
        current[0] = buses[1]
        await register_runtime.register_neuro_runtime()
        assert registered == buses
    finally:
        for bus in buses:
            await bus.stop()


def _stub_feedback_sources(monkeypatch, observe):
    from types import SimpleNamespace

    calls = []
    monkeypatch.setattr(
        "app.application.agent_orchestrator.observation_recovery.reconcile_pending_observations",
        observe,
    )
    for name, path in (
        ("learning", "app.domain.neuro.evolution.learning_feedback.maybe_trigger_online_learner"),
        ("files", "app.application.local_file_access.indexer.schedule_local_file_observations"),
        ("external", "app.application.dataset_rag.auto_sync_scheduler.ensure_source_observer"),
    ):

        def scan(*, _name=name):
            calls.append(_name)
            return {"status": "ok", "backlog": 0}

        monkeypatch.setattr(path, scan)
    monkeypatch.setattr(
        "app.neuro_bus.bus.get_neuro_bus", lambda: SimpleNamespace(is_running=False)
    )
    monkeypatch.setattr("app.infrastructure.observability.genai_spans.get_tracer", lambda: None)
    return calls


@pytest.mark.parametrize("blocked_kind", ["feedback", "telemetry", "diagnostics", "all"])
def test_feedback_telemetry_and_diagnostics_remain_independent_and_bounded(
    monkeypatch, blocked_kind
):
    _stub_recovery_scans(monkeypatch, lambda **_: None, real_feedback=True)
    entered = {name: threading.Event() for name in ("feedback", "telemetry", "diagnostics")}
    release = threading.Event()
    counts = dict.fromkeys(entered, 0)

    def observe(name):
        counts[name] += 1
        entered[name].set()
        if blocked_kind in {name, "all"}:
            release.wait(timeout=5)
        return {"recovered": 0}

    _stub_feedback_sources(monkeypatch, lambda **_: observe("feedback"))
    monkeypatch.setattr(
        "app.infrastructure.llm.trace_store.maintain_trace_delivery",
        lambda: observe("telemetry"),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_diagnostics.scan_agent_diagnostics",
        lambda **_: observe("diagnostics"),
    )
    queue = InMemoryTaskExecutionRepository()
    claims = []
    claim = queue.claim

    def claim_original(*args, **kwargs):
        claims.append(True)
        return claim(*args, **kwargs)

    monkeypatch.setattr(queue, "claim", claim_original)
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue, run_repository=InMemoryAgentRunRepository()
    )
    try:
        dispatcher._dispatch_available()
        assert all(event.wait(timeout=2) for event in entered.values())
        assert claims, "observer blocking prevented the original task claim"
        workers = dict(dispatcher._outcome_workers)
        for _ in range(5):
            dispatcher._dispatch_available()
        assert counts == dict.fromkeys(entered, 1)
        assert dispatcher._outcome_workers == workers
        assert len(workers) == 7
        health = dispatcher.snapshot()
        assert health["feedback"]["started_at"] > 0
        if blocked_kind in {"feedback", "all"}:
            assert health["feedback"]["worker_running"] is True
            assert health["feedback"]["completed_at"] == 0
        assert len(claims) == 6
        before = time.monotonic()
        dispatcher.stop(timeout=0.05)
        assert time.monotonic() - before < 0.5
        if blocked_kind == "all":
            assert all(workers[name].thread.is_alive() for name in ("feedback", "telemetry"))
            assert dispatcher._diagnostic_worker.is_alive()
    finally:
        release.set()
        dispatcher.stop(timeout=2)
    health = dispatcher.snapshot()
    assert health["feedback"]["worker_running"] is False
    assert health["feedback"]["observations"]["recovered"] == 0


def test_restart_keeps_old_feedback_stopped_and_does_not_start_later_sources(monkeypatch):
    _stub_recovery_scans(monkeypatch, lambda **_: None, real_feedback=True)
    entered, release = threading.Event(), threading.Event()
    captured = []

    def observe(*, stopped, **_):
        captured.append(stopped)
        entered.set()
        release.wait(timeout=5)
        return {"recovered": 0}

    later_sources = _stub_feedback_sources(monkeypatch, observe)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_diagnostics.scan_agent_diagnostics",
        lambda **_: None,
    )
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher.start()
        assert entered.wait(timeout=2)
        old_stop = dispatcher._stop
        worker = dispatcher._outcome_workers["feedback"].thread
        dispatcher.stop(timeout=0.05)
        dispatcher.start()
        assert dispatcher._stop is not old_stop
        assert captured[0]() is True
        assert dispatcher._outcome_workers["feedback"].thread is worker
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert len(captured) == 1 and later_sources == []
        health = dispatcher.snapshot()
        assert health["feedback"]["completed_at"] == 0
        assert health["recovery_observers"]["feedback"]["outcome"] == "stopped"
    finally:
        release.set()
        dispatcher.stop(timeout=2)


def test_telemetry_import_finishing_after_restart_cannot_flush_old_observer(monkeypatch):
    from app.application.agent_orchestrator import task_dispatcher

    _stub_recovery_scans(monkeypatch, lambda **_: None)
    entered, release = threading.Event(), threading.Event()
    calls = []
    monkeypatch.setattr(
        "app.infrastructure.llm.trace_store.maintain_trace_delivery", lambda: calls.append(True)
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_diagnostics.scan_agent_diagnostics",
        lambda **_: None,
    )
    import_module = task_dispatcher.importlib.import_module

    def import_after_stop(name):
        if name == "app.infrastructure.llm.trace_store":
            entered.set()
            release.wait(timeout=5)
        return import_module(name)

    monkeypatch.setattr(task_dispatcher.importlib, "import_module", import_after_stop)
    dispatcher = AgentTaskDispatcher(
        execution_repository=InMemoryTaskExecutionRepository(),
        run_repository=InMemoryAgentRunRepository(),
    )
    try:
        dispatcher.start()
        assert entered.wait(timeout=2)
        worker = dispatcher._outcome_workers["telemetry"].thread
        dispatcher.stop(timeout=0.05)
        dispatcher.start()
        assert dispatcher._outcome_workers["telemetry"].thread is worker
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive() and calls == []
        assert dispatcher.snapshot()["recovery_observers"]["telemetry"]["outcome"] == "stopped"
    finally:
        release.set()
        dispatcher.stop(timeout=2)
