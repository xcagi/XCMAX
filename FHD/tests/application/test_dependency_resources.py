"""Resource admission exercises real SQL contention and original receipt retention."""

from __future__ import annotations

import copy
import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.resource_claims import admit_resources, resource_wait_ready
from app.application.agent_orchestrator.result_verification import bind_execution_receipt
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.application.workflow.resource_policy import (
    ResourceDemand,
    critical_path,
    resolve_resources,
    resources_conflict,
    select_ready_batch,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, plan_to_dict


def spec(*, read=False, kind="record", param="id", collection="products"):
    return ToolActionSpecV2(
        "resource_test",
        "read" if read else "write",
        risk="low" if read else "high",
        read_only=read,
        idempotent=read,
        timeout_seconds=1,
        policy={
            "resources": [
                {
                    "kind": kind,
                    "param": param,
                    "collection": collection,
                    "mode": "read" if read else "write",
                }
            ]
        },
    )


def candidate(repo, identity="one", *, tenant="tenant", read=False, mod=""):
    tool = spec(read=read)
    step = AgentStep(identity, tool.tool_id, tool.action, params={"id": 7}, status="running")
    run = AgentRun("owner", "resource contract", steps=[step], status="running")
    run.metadata.update(
        runtime_context={"tenant_id": tenant, "mod_id": mod},
        task_context={"task_id": run.run_id, "mod_id": mod},
    )
    if mod:
        run.metadata["runtime_context"]["_mod_authorization"] = {"mod_id": mod}
    repo.save(run)
    call = ToolCall(step.step_id, step.node_id, step.tool_id, step.action, params={"id": 7})
    run.tool_calls.append(call)
    return run, call, tool


@pytest.fixture
def repositories(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'resource.db'}", connect_args={"timeout": 10})
    factory = sessionmaker(bind=engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    repo._ensure_schema()
    yield (
        repo,
        lambda: SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False),
        str(engine.url),
    )
    engine.dispose()


def acquire(repo, run, call, tool, **kwargs):
    return admit_resources(
        repo,
        run,
        call,
        tool,
        runtime_context={"tenant_id": run.metadata["runtime_context"]["tenant_id"]},
        **kwargs,
    )


def test_resource_identity_is_trusted_scoped_and_type_sensitive(tmp_path):
    node = WorkflowNode(
        "n", "resource_test", "write", params={"id": 7}, risk="low", idempotent=True
    )
    write = resolve_resources(node, spec(), tenant_id="a")[0]
    other = resolve_resources(node, spec(), tenant_id="b")[0]
    readonly = resolve_resources(node, spec(read=True), tenant_id="a")[0]
    assert write.mode == "write"  # The model cannot label a writer as a reader.
    assert not resources_conflict(write, other)
    assert resources_conflict(write, readonly)
    assert not resources_conflict(readonly, readonly)
    invoice = resolve_resources(node, spec(collection="invoices"), tenant_id="a")[0]
    assert not resources_conflict(write, invoice)
    unknown = resolve_resources(node, None, tenant_id="a")[0]
    assert resources_conflict(unknown, other)
    actual = tmp_path / "a.xlsx"
    actual.write_bytes(b"source")
    alias = tmp_path / "alias.xlsx"
    alias.symlink_to(actual)
    node.params = {"path": str(actual)}
    one = resolve_resources(node, spec(kind="file", param="path", collection=""), tenant_id="a")[0]
    node.params = {"path": str(alias)}
    two = resolve_resources(node, spec(kind="file", param="path", collection=""), tenant_id="b")[0]
    assert one == two
    assert resources_conflict(one, two)


@pytest.mark.parametrize("params", [{}, {"id": True}, {"id": [7]}, {"id": "{{source.id}}"}])
def test_missing_or_unresolved_resource_never_becomes_a_fine_grained_claim(params):
    with pytest.raises(ValueError):
        resolve_resources(
            WorkflowNode("n", "resource_test", "write", params=params), spec(), tenant_id="t"
        )


def test_critical_path_and_wave_respect_budget_quota_conflicts_and_aging():
    nodes = [
        WorkflowNode(name, "resource_test", "read") for name in ("old", "new", "tail", "other")
    ]
    nodes[2].depends_on = ["old"]
    plan = PlanGraph("plan", "resources", nodes=nodes)
    timing = {
        "old": {"seconds": 10},
        "new": {"seconds": 15},
        "tail": {"seconds": 20},
        "other": {"seconds": 1},
    }
    path = critical_path(plan, timing)
    assert path["nodes"] == ["old", "tail"] and path["estimated_seconds"] == 30
    unknown = critical_path(plan)
    assert unknown["uncertainty"] == "unknown" and unknown["estimated_seconds"] is None
    assert unknown["remaining_seconds_by_node"]["old"] is None
    assert unknown["ordering_weight_by_node"]["old"] > unknown["ordering_weight_by_node"]["new"]
    demands = {
        name: [ResourceDemand("tenant:t", "record", key, "write")]
        for name, key in (("old", "x"), ("new", "x"), ("other", "y"))
    }
    batch = select_ready_batch(
        plan,
        ["old", "new", "other"],
        demands,
        max_parallel=3,
        budget_units=3,
        costs={"old": 2, "new": 1, "other": 2},
        priorities={"new": 100},
        waiting_since={"old": 0},
        now=7200,
        estimates=timing,
    )
    assert batch["ready"] == ["old"]
    assert batch["blocked"] == {"new": "resource_conflict", "other": "budget"}
    assert batch["reserved_cost_units"] == 2
    parallel = select_ready_batch(plan, ["old", "other"], demands, max_parallel=2, estimates=timing)
    assert parallel["ready"] == ["old", "other"]
    serial = select_ready_batch(plan, ["old", "other"], demands, max_parallel=1, estimates=timing)
    assert serial["blocked"] == {"other": "parallel_quota"}


def test_independent_sql_connections_admit_only_one_writer(repositories):
    repo, fresh, _ = repositories
    first, second = candidate(repo, "a"), candidate(repo, "b")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda value: acquire(fresh(), *value), [first, second]))
    assert sorted(item["admitted"] for item in results) == [False, True]
    winner = first if results[0]["admitted"] else second
    stored = fresh().get(winner[0].run_id)
    assert stored.tool_calls[0].metadata["resource_claim"]["call_id"] == winner[1].call_id
    assert len([event for event in stored.events if event.event_type == "resource.admitted"]) == 1
    assert acquire(fresh(), *winner)["blockers"] == [
        {"code": "call_already_admitted", "call_id": winner[1].call_id}
    ]


def test_expired_or_unknown_writes_remain_quarantined_after_reopen(repositories):
    repo, fresh, _ = repositories
    old = datetime.now(UTC) - timedelta(hours=1)
    run, call, tool = candidate(repo)
    assert acquire(repo, run, call, tool, now=old)["admitted"]
    call.status = "failed"
    call.finished_at = datetime.now(UTC).isoformat()
    call.output = {"success": False, "outcome": "unknown", "reconciliation_required": True}
    bind_execution_receipt(call)
    repo.save(run)
    other = candidate(repo, "other")
    result = acquire(fresh(), *other)
    assert not result["admitted"]
    assert result["blockers"][0]["code"] == "resource_reconciliation_required"
    assert not fresh().get(other[0].run_id).tool_calls


def test_original_read_receipt_releases_resource_but_unbound_result_does_not(repositories):
    repo, fresh, _ = repositories
    run, call, tool = candidate(repo, read=True)
    assert acquire(repo, run, call, tool)["admitted"]
    other = candidate(repo, "writer")
    call.status = "completed"
    call.finished_at = datetime.now(UTC).isoformat()
    call.output = {"success": True, "data": [{"id": 7}]}
    repo.save(run)
    assert not acquire(fresh(), *other)["admitted"]
    bind_execution_receipt(call)
    repo.save(run)
    assert acquire(fresh(), *other)["admitted"]


def test_original_resource_wait_resumes_through_sql_queue_once_after_independent_readback(
    repositories, local_tools, monkeypatch
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.dependency_runtime import (
        ready_after_wait,
        reconcile_dependency_waits,
    )
    from app.application.agent_orchestrator.result_verification import (
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from tests.application.test_dependency_runtime import Executor, node

    repo, fresh, _ = repositories
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor._reviewed_query_tenant",
        lambda *_a, **_kw: (None, None),
    )
    holder, call, tool = candidate(repo, "holder")
    step = holder.steps[0]
    freeze_verification_contract(holder, step, call, tool, holder.metadata["runtime_context"])
    assert acquire(repo, holder, call, tool)["admitted"]
    with repo.transaction() as db:
        db.execute(
            text("CREATE TABLE synthetic_resource_result (id INTEGER PRIMARY KEY, value TEXT)")
        )
        db.execute(text("INSERT INTO synthetic_resource_result VALUES (7, 'confirmed')"))
    executor = Executor()
    runner = AgentOrchestrator(repository=repo, tool_executor=executor)
    blocked = runner.start_run_from_plan(
        user_id="owner",
        message="等待原写入核验后读取",
        runtime_context={"tenant_id": "tenant"},
        plan=PlanGraph("resource-restart", "read", nodes=[node("reader")]),
    )
    assert blocked.status == "blocked" and not executor.calls
    refused = copy.deepcopy(blocked.tool_calls[0].to_dict())
    assert (
        refused["output"]["execution"]["outcome"] == "not_executed" and refused["cost_units"] == 0
    )
    assert not ready_after_wait(blocked, repo)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=repo._session_factory)
    queue.enqueue(blocked)
    original_claim = queue.claim("initial-worker", run_id=blocked.run_id, lease_seconds=30)
    queue.finish(
        blocked.run_id, "initial-worker", "blocked", execution_count=original_claim.execution_count
    )

    def independent_readback(**_kwargs):
        with fresh().transaction(read_only=True) as db:
            observed = db.execute(
                text("SELECT value FROM synthetic_resource_result WHERE id=7")
            ).scalar_one()
        assert observed == "confirmed"
        return {
            "status": "verified",
            "code": "synthetic_sql_readback",
            "checks": [
                {
                    "check_id": "original_record",
                    "status": "passed",
                    "source": "separate_sql_read",
                    "evidence": {"id": 7, "value": observed},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        independent_readback,
    )
    holder.status = step.status = call.status = "completed"
    call.finished_at = datetime.now(UTC).isoformat()
    step.output = call.output = {"success": True, "data": {"id": 7, "value": "confirmed"}}
    bind_execution_receipt(call)
    assert verify_step_result(
        run=holder, step=step, call=call, context=holder.metadata["runtime_context"]
    )["accepted"]
    repo.save(holder)
    assert ready_after_wait(fresh().get(blocked.run_id), fresh())
    assert reconcile_dependency_waits(repository=fresh(), queue=queue, cursor={}) == 1
    assert reconcile_dependency_waits(repository=fresh(), queue=queue, cursor={}) == 0
    execution = queue.claim("resumed-worker", run_id=blocked.run_id, lease_seconds=30)
    assert execution is not None
    AgentTaskDispatcher(
        execution_repository=queue,
        run_repository=repo,
        orchestrator_factory=lambda owned: AgentOrchestrator(
            repository=owned, tool_executor=executor
        ),
    )._execute_claim(execution, "resumed-worker")
    completed = fresh().get(blocked.run_id)
    assert completed.status == "completed", (completed.error, completed.metadata.get("recovery"))
    assert [identity for identity, _ in executor.calls] == ["reader"]
    assert len(completed.tool_calls) == 2 and completed.tool_calls[0].to_dict() == refused
    assert completed.tool_calls[1].step_id == refused["step_id"]
    assert completed.tool_calls[1].metadata["resource_claim"]
    assert "resource_wait" not in completed.metadata
    assert queue.get(completed.run_id).state == "succeeded"
    assert reconcile_dependency_waits(repository=fresh(), queue=queue, cursor={}) == 0


@pytest.mark.parametrize("admission_only", [False, True])
def test_pending_receipt_releases_only_after_bound_business_completion(
    repositories, monkeypatch, admission_only
):
    from app.application.agent_orchestrator.result_verification import (
        freeze_verification_contract,
        verify_step_result,
    )

    repo, fresh, _ = repositories
    run, call, tool = candidate(repo)
    step = run.steps[0]
    if admission_only:
        step.tool_id = call.tool_id = "enterprise_cognition"
        step.action = call.action = "plan"
        tool = replace(tool, tool_id=step.tool_id, action=step.action)
    freeze_verification_contract(run, step, call, tool, run.metadata["runtime_context"])
    assert acquire(repo, run, call, tool)["admitted"]
    step.status = call.status = "completed"
    call.finished_at = datetime.now(UTC).isoformat()
    step.output = call.output = {"success": True, "execution_state": "pending", "data": {"id": 7}}
    bind_execution_receipt(call)
    repo.save(run)
    other = candidate(repo, "other")
    assert not acquire(fresh(), *other)["admitted"]
    # Controlled independent-readback fixture exercises the original contract
    # binding; it does not claim a customer business outcome was observed.
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_: {
            "status": "verified",
            "code": "synthetic_original_readback",
            "checks": [
                {
                    "check_id": "original_effect",
                    "status": "passed",
                    "source": "enterprise_authority"
                    if admission_only
                    else "synthetic_business_source",
                    "evidence": {
                        "call_id": call.call_id,
                        "admission_verified": admission_only,
                        "business_execution_verified": not admission_only,
                    },
                }
            ],
        },
    )
    assert verify_step_result(
        run=run, step=step, call=call, context=run.metadata["runtime_context"]
    )["accepted"]
    repo.save(run)
    assert acquire(fresh(), *other)["admitted"] is not admission_only
    assert fresh().get(run.run_id).tool_calls[0].output["execution_state"] == "pending"


@pytest.mark.parametrize(
    "terminal,outcome", [("cancelled", "unknown"), ("failed", "timeout"), ("completed", "unknown")]
)
def test_legacy_unknown_effect_blocks_after_reopen_and_hides_cross_mod_identity(
    repositories, terminal, outcome
):
    repo, fresh, _ = repositories
    run, call, _ = candidate(repo, mod="legacy-mod")
    run.status, call.status = terminal, "failed"
    call.finished_at = datetime.now(UTC).isoformat()
    call.output = {"success": False, "execution": {"outcome": outcome}}
    bind_execution_receipt(call)
    repo.save(run)
    result = acquire(fresh(), *candidate(repo, "new"))
    assert not result["admitted"]
    assert result["blockers"] == [
        {
            "code": "resource_reconciliation_required",
            "run_id": "",
            "call_id": "",
            "lease_expired": False,
        }
    ]


def test_stale_save_preserves_claim_and_rejects_changed_effect_identity(repositories):
    repo, fresh, _ = repositories
    run, call, tool = candidate(repo)
    stale = copy.deepcopy(run)
    assert acquire(repo, run, call, tool)["admitted"]
    fresh().save(stale)
    persisted = fresh().get(run.run_id)
    assert persisted.tool_calls[0].metadata["resource_claim"] == call.metadata["resource_claim"]
    corrupted = copy.deepcopy(persisted)
    corrupted.tool_calls[0].params["id"] = 8
    with pytest.raises(ValueError, match="resource call identity"):
        fresh().save(corrupted)


def test_tool_asserted_no_effect_cannot_release_without_host_nondispatch_binding(repositories):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    repo, fresh, _ = repositories
    run, call, tool = candidate(repo)
    assert acquire(repo, run, call, tool)["admitted"]
    call.status, call.finished_at = "failed", datetime.now(UTC).isoformat()
    call.output = {"success": False, "execution": {"outcome": "not_executed", "committed": False}}
    bind_execution_receipt(call)
    repo.save(run)
    other = candidate(repo, "other")
    assert not acquire(fresh(), *other)["admitted"]
    # Exercise the exact immutable marker created by the host validation/billing
    # branches, without treating this synthetic fixture as a real permission test.
    call.metadata["resource_not_dispatched"] = {
        "reason": "validation",
        "call_id": call.call_id,
        "claim_sha256": call.metadata["resource_claim"]["claim_sha256"],
        "output_sha256": canonical_hash(call.output),
    }
    repo.save(run)
    assert acquire(fresh(), *other)["admitted"]


def test_tenant_binding_and_cross_account_file_contention_do_not_leak_ids(repositories, tmp_path):
    repo, _, _ = repositories
    run, call, tool = candidate(repo)
    with pytest.raises(PermissionError):
        admit_resources(repo, run, call, tool, runtime_context={"tenant_id": "attacker"})
    physical = str(tmp_path / "shared.xlsx")
    file_spec = spec(kind="file", param="path", collection="")
    run.steps[0].params = call.params = {"path": physical}
    assert acquire(repo, run, call, file_spec)["admitted"]
    other, other_call, _ = candidate(repo, "b", tenant="different")
    other.steps[0].params = other_call.params = {"path": physical}
    result = acquire(repo, other, other_call, file_spec)
    assert not result["admitted"]
    assert result["blockers"][0]["run_id"] == result["blockers"][0]["call_id"] == ""


def _process_claim(url, run_id, barrier, result_queue):
    engine = create_engine(url, connect_args={"timeout": 10})
    repo = SQLAlchemyAgentRunRepository(
        session_factory=sessionmaker(bind=engine), auto_create=False
    )
    run = repo.get(run_id)
    step = run.steps[0]
    call = ToolCall(
        step.step_id, step.node_id, step.tool_id, step.action, params=copy.deepcopy(step.params)
    )
    run.tool_calls.append(call)
    barrier.wait(timeout=20)
    result_queue.put(acquire(repo, run, call, spec())["admitted"])
    engine.dispose()


def test_process_exit_does_not_drop_original_sql_resource_occupation(repositories):
    repo, fresh, url = repositories
    first, second = candidate(repo, "p1"), candidate(repo, "p2")
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(2), context.Queue()
    processes = [
        context.Process(target=_process_claim, args=(url, item[0].run_id, barrier, results))
        for item in (first, second)
    ]
    for process in processes:
        process.start()
    try:
        outcomes = [results.get(timeout=30), results.get(timeout=30)]
        assert sorted(outcomes) == [False, True]
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0
        assert not acquire(fresh(), *candidate(repo, "p3"))["admitted"]
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        results.close()


def test_resource_wait_checks_are_read_only_and_reuse_original_step(repositories, monkeypatch):
    repo, fresh, _ = repositories
    reader, read_call, read_spec = candidate(repo, "reader", read=True)
    assert acquire(repo, reader, read_call, read_spec)["admitted"]
    writer, write_call, write_spec = candidate(repo, "writer")
    writer.tool_calls.clear()
    writer.steps[0].status = "pending"
    writer.status = "blocked"
    writer.metadata["resource_wait"] = {
        "step_id": writer.steps[0].step_id,
        "node_id": writer.steps[0].node_id,
        "call_id": write_call.call_id,
    }
    repo.save(writer)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.get_tool_action_spec", lambda *_: write_spec
    )
    before = fresh().get(writer.run_id).to_dict()
    for _ in range(3):
        assert not resource_wait_ready(fresh(), writer)["ready"]
    assert fresh().get(writer.run_id).to_dict() == before
    read_call.status = "completed"
    read_call.finished_at = datetime.now(UTC).isoformat()
    read_call.output = {"success": True, "data": []}
    bind_execution_receipt(read_call)
    repo.save(reader)
    assert resource_wait_ready(fresh(), writer)["ready"]
    assert fresh().get(writer.run_id).to_dict() == before
    assert not writer.tool_calls


def test_catalog_resource_policy_survives_real_registry_adaptation():
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    for action in ("append_price", "correct_price"):
        trusted = get_tool_action_spec("catalog_products_v1", action)
        node = WorkflowNode("edit", "catalog_products_v1", action, params={"product_id": 7})
        demand = resolve_resources(node, trusted, tenant_id="17")
        assert demand == [
            ResourceDemand("tenant:17", "record", "19:catalog_products_v1:7", "write")
        ]


@pytest.mark.parametrize(
    "same_record,host_authorized,expected_parallel",
    [(False, True, 2), (True, True, 1), (False, False, 1)],
)
def test_native_langgraph_resource_waves_use_original_sql_claims(
    repositories, monkeypatch, same_record, host_authorized, expected_parallel
):
    """Two actual SQL writes/readbacks; synthetic records are not client acceptance."""
    from app.application.agent_orchestrator.result_verification import (
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.workflow.dependency_contracts import DependencyScope
    from app.infrastructure.workflow.langgraph_runtime import XCAGILangGraphRuntime

    repo, _, url = repositories
    engine = create_engine(url, connect_args={"timeout": 10})
    with engine.begin() as db:
        db.execute(
            text("CREATE TABLE synthetic_resource_values (id INTEGER PRIMARY KEY, value TEXT)")
        )
        db.execute(
            text("INSERT INTO synthetic_resource_values VALUES (1, 'before'), (2, 'before')")
        )
    trusted = spec()
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.get_tool_action_spec", lambda *_: trusted
    )
    nodes = [
        WorkflowNode("a", trusted.tool_id, trusted.action, params={"id": 1}, risk="high"),
        WorkflowNode(
            "b",
            trusted.tool_id,
            trusted.action,
            params={"id": 1 if same_record else 2},
            risk="high",
        ),
    ]
    plan = PlanGraph(
        "live-resource-waves",
        "write two synthetic objects",
        nodes=nodes,
        metadata={"resource_parallel_node_ids": ["a", "b"]},
    )
    run = AgentRun(
        "owner",
        "synthetic SQL resource test",
        status="running",
        steps=[AgentStep(n.node_id, n.tool_id, n.action, params=n.params) for n in nodes],
    )
    run.metadata.update(
        runtime_context={"tenant_id": "tenant"}, task_context={"task_id": run.run_id}
    )
    repo.save(run)
    reservation_lock, activity_lock = threading.RLock(), threading.Lock()
    both_started = threading.Barrier(2)
    active, maximum = 0, 0

    def readback(*, call, **_):
        with engine.connect() as db:
            observed = db.execute(
                text("SELECT value FROM synthetic_resource_values WHERE id=:id"),
                {"id": call.params["id"]},
            ).scalar_one()
        return {
            "status": "verified" if observed == "after" else "failed",
            "code": "synthetic_sql_readback",
            "checks": [
                {
                    "check_id": "value",
                    "status": "passed" if observed == "after" else "failed",
                    "source": "separate_sql_read",
                    "evidence": {"id": call.params["id"], "value": observed},
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        readback,
    )

    def dispatch(_tool, _action, params):
        nonlocal active, maximum
        node_id = params["_runtime_context"]["_langgraph_node_id"]
        step = next(item for item in run.steps if item.node_id == node_id)
        with reservation_lock:
            step.status, step.attempt_count = "running", 1
            call = ToolCall(
                step.step_id,
                step.node_id,
                step.tool_id,
                step.action,
                params=copy.deepcopy(step.params),
                metadata={"attempt_count": 1},
            )
            freeze_verification_contract(run, step, call, trusted, run.metadata["runtime_context"])
            run.tool_calls.append(call)
            assert acquire(repo, run, call, trusted)["admitted"]
        with activity_lock:
            active += 1
            maximum = max(maximum, active)
        if expected_parallel == 2:
            both_started.wait(timeout=5)
        time.sleep(0.02)
        with engine.begin() as db:
            db.execute(
                text("UPDATE synthetic_resource_values SET value='after' WHERE id=:id"),
                {"id": params["id"]},
            )
        with reservation_lock:
            output = {"success": True, "data": {"id": params["id"], "value": "after"}}
            call.output, step.output = copy.deepcopy(output), copy.deepcopy(output)
            call.status = step.status = "completed"
            call.finished_at = datetime.now(UTC).isoformat()
            bind_execution_receipt(call)
            assert verify_step_result(
                run=run, step=step, call=call, context=run.metadata["runtime_context"]
            )["accepted"]
            repo.save(run)
        with activity_lock:
            active -= 1
        return output

    runtime = XCAGILangGraphRuntime(tool_dispatcher=dispatch)
    runtime._dependency_provider = lambda: {
        "scope": DependencyScope("owner", "tenant", run.run_id),
        "scheduling": {"max_parallel": 2},
    }
    if host_authorized:
        runtime._resource_parallel_node_ids = frozenset({"a", "b"})
    try:
        result = runtime.run(plan, max_retries=0)
        assert result.success, (result.message, result.node_results)
        assert maximum == expected_parallel
        stored = repo.get(run.run_id)
        assert len(stored.tool_calls) == 2
        assert all(
            call.metadata["resource_claim"] and call.metadata["verification"]["accepted"]
            for call in stored.tool_calls
        )
        assert [call.params["id"] for call in stored.tool_calls] == [1, 1 if same_record else 2]
    finally:
        engine.dispose()


def _admission_leaf(repo, monkeypatch, *, key="admission:consumer", params=None):
    run, call, tool = candidate(repo, "consumer")
    run.tool_calls.clear()
    run.steps[0].status = "pending"
    if params is not None:
        run.steps[0].params = call.params = params
    node = WorkflowNode(
        "consumer",
        tool.tool_id,
        tool.action,
        params=copy.deepcopy(call.params),
        condition={"kind": "resource", "key": key},
    )
    plan = PlanGraph("admission-leaf", "observe resources", nodes=[node])
    run.metadata["plan"] = plan_to_dict(plan)
    repo.save(run)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_spec.get_tool_action_spec", lambda *_: tool
    )
    return run, call, tool, plan, node


def _admission_verdict(repo, run, plan, node):
    from app.application.agent_orchestrator.dependency_runtime import dependency_context
    from app.application.workflow.dependency_contracts import evaluate_node_dependencies

    facts = dependency_context(run, repo)
    return evaluate_node_dependencies(
        plan,
        node,
        facts["statuses"],
        facts["outputs"],
        facts["evidence"],
        scope=facts["scope"],
        output_versions=facts["output_versions"],
    ), facts


def test_resource_leaf_is_read_only_and_racing_admission_remains_authoritative(
    repositories, monkeypatch
):
    repo, fresh, _ = repositories
    run, call, tool, plan, node = _admission_leaf(repo, monkeypatch)
    before = repo.get(run.run_id).to_dict()
    verdict, facts = _admission_verdict(repo, run, plan, node)
    assert verdict.ready and next(iter(facts["evidence"].values())).kind == "resource"
    assert fresh().get(run.run_id).to_dict() == before
    foreign, foreign_call, foreign_tool = candidate(repo, "foreign", tenant="other")
    assert acquire(repo, foreign, foreign_call, foreign_tool)["admitted"]
    assert _admission_verdict(repo, run, plan, node)[0].ready
    holder, held, held_tool = candidate(repo, "holder")
    assert acquire(repo, holder, held, held_tool)["admitted"]
    assert _admission_verdict(fresh(), run, plan, node)[0].state == "waiting"
    run.tool_calls.append(call)
    assert not acquire(repo, run, call, tool)["admitted"]  # The earlier ready hint grants no claim.
    assert "resource_claim" not in call.metadata
    assert fresh().get(run.run_id).to_dict() == before


@pytest.mark.parametrize("case", ["external_key", "unbound", "unknown_holder", "unreadable"])
def test_resource_leaf_does_not_guess_missing_or_unknown_facts(repositories, monkeypatch, case):
    repo, _, _ = repositories
    run, _, _, plan, node = _admission_leaf(
        repo,
        monkeypatch,
        key="inventory:ready" if case == "external_key" else "admission:consumer",
        params={"id": "{{missing.id}}"} if case == "unbound" else None,
    )
    run.metadata["resource_evidence"] = {"satisfied": True}
    if case == "unknown_holder":
        holder, held, tool = candidate(repo, "unknown")
        assert acquire(repo, holder, held, tool)["admitted"]
        held.output = {"execution": {"outcome": "unknown"}}
        repo.save(holder)
    if case == "unreadable":

        def unavailable(*_args, **_kwargs):
            raise ValueError("original ledger cannot be read")

        monkeypatch.setattr(
            "app.application.agent_orchestrator.resource_claims.read_resource_snapshot",
            unavailable,
        )
    verdict, facts = _admission_verdict(repo, run, plan, node)
    assert not verdict.ready
    assert all(record.state == "unknown" for record in facts["evidence"].values())
    node.condition = {"not": node.condition}
    assert _admission_verdict(repo, run, plan, node)[0].state == "waiting"


@pytest.mark.parametrize("reverse", [False, True])
def test_resource_adapter_never_overwrites_a_foreign_admission_reference(
    repositories, monkeypatch, reverse
):
    from app.application.agent_orchestrator.dependency_runtime import resource_dependency_evidence
    from app.application.workflow.dependency_contracts import (
        DependencyScope,
        evaluate_node_dependencies,
    )

    repo, _, _ = repositories
    run, _, tool, plan, owner = _admission_leaf(repo, monkeypatch)
    borrower = WorkflowNode(
        "borrower",
        tool.tool_id,
        tool.action,
        params={"id": 99},
        condition=copy.deepcopy(owner.condition),
    )
    plan.nodes = [owner, borrower] if reverse else [borrower, owner]
    facts = {
        "scope": DependencyScope(run.user_id, "tenant", run.run_id),
        "outputs": {},
        "output_versions": {},
    }
    evidence = resource_dependency_evidence(run, repo, plan, facts)
    assert evidence and all(record.state == "unknown" for record in evidence.values())
    assert (
        evaluate_node_dependencies(
            plan, borrower, {}, {}, evidence, scope=facts["scope"], validate=False
        ).state
        == "waiting"
    )
