"""Actual child contracts reach original inventory transactions and tool spawn.

The transport probe uses the shipped process adapter and real inventory service;
the separate orchestration case exercises the actual AgentToolExecutor hook.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.business_write_guard import (
    capture_subtask_write_scope,
    subtask_write_scope,
    worker_claim_scope,
)
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_context import apply_task_context, task_context_of
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.db.db_base import Base
from app.db.models import InventoryLedger, InventoryTransaction, Product, Warehouse
from app.db.models.agent import AgentTaskExecutionRecord
from app.db.models.permission import Role
from app.domain.shared_services.inventory_service import InventoryService
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from app.domain.task_lifecycle.write_authority import write_transaction_guard
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def write_fence_env(trusted_actor, monkeypatch):
    actor = trusted_actor(user_id=73, tenant_id=7, permissions=["tool.inventory.stock_in"])
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    set_agent_run_repository_for_tests(repository)
    context = {**actor.context, "task_id": "native-write-parent"}
    root = AgentRun(
        user_id=str(actor.user_id),
        message="将原型号五件入库",
        status="running",
        intent="xiaox.runtime",
        metadata={"runtime_type": "xiaox", "runtime_context": context},
    )
    apply_task_context(root, context)
    root.metadata["runtime_goal_contract"] = build_goal_contract(root)
    repository.save(root)
    store = XiaoxBindingStore(repository)
    grant = store.create(root.run_id, allowed_actions=["inventory.stock_in"])
    params = {"model_number": "FENCE-003", "warehouse_name": "原仓库", "quantity": 5}
    call, created = store.claim_call(
        root.run_id,
        "original-inventory-write",
        tool_id="inventory",
        action="stock_in",
        params=params,
        read_only=False,
        generation=grant.binding.metadata["generation"],
    )
    assert created
    root = repository.get(root.run_id)
    spec = get_tool_action_spec("inventory", "stock_in")
    runner = AgentOrchestrator(repository=repository)
    child = runner.start_run_from_plan(
        user_id=str(actor.user_id),
        message="把FENCE-003五件登记到原仓库",
        plan=PlanGraph(
            plan_id="original-inventory-child",
            intent="原库存入库",
            nodes=[
                WorkflowNode(
                    node_id="stock",
                    tool_id="inventory",
                    action="stock_in",
                    params=params,
                    risk=spec.risk,
                    idempotent=spec.idempotent,
                )
            ],
        ),
        runtime_context={
            **actor.context,
            "task_id": call["child_task_id"],
            "parent_task_id": task_context_of(root)["task_id"],
            "parent_run_id": root.run_id,
            "root_run_id": root.run_id,
            "employee_id": "inventory-employee",
            "employee_tool_allowlist": ["inventory.stock_in"],
        },
        auto_execute=False,
    )
    assert child.status == "queued", child.error
    store.record_call(root.run_id, "original-inventory-write", child_run_id=child.run_id)
    queue.enqueue(repository.get(root.run_id))
    claim = queue.claim("native-root-worker", lease_seconds=120)
    assert claim is not None and claim.run_id == root.run_id
    try:
        yield SimpleNamespace(
            actor=actor,
            repository=repository,
            queue=queue,
            root=root,
            child=child,
            claim=claim,
            runner=runner,
        )
    finally:
        set_agent_run_repository_for_tests(None)


def _business_store(env, monkeypatch, tmp_path, storage):
    engine = (
        env.actor.factory.kw["bind"]
        if storage == "same"
        else create_engine(
            env.actor.factory.kw["bind"].url
            if storage == "same_file_engine"
            else f"sqlite:///{tmp_path / 'original-mod.sqlite'}",
            connect_args={"timeout": 0.2},
        )
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with tenant_scope(env.actor.tenant_id), factory.begin() as db:
        db.add_all(
            [
                Product(name="原产品", model_number="FENCE-003"),
                Warehouse(code="ORIGINAL", name="原仓库", status="active"),
            ]
        )

    @contextmanager
    def business_session():
        with tenant_scope(env.actor.tenant_id), factory() as db:
            committed = False
            try:
                yield db
                db.commit()
                committed = True
            finally:
                if not committed:
                    db.rollback()

    monkeypatch.setattr("app.domain.shared_services.inventory_service.get_db", business_session)
    return factory


def _fault(env, kind):
    if kind == "child_cancel":
        env.repository.request_task_control(env.child.run_id, "cancel")
    elif kind == "ancestor_pause":
        env.repository.request_task_control(env.root.run_id, "pause")
    elif kind == "goal":
        root = env.repository.get(env.root.run_id)
        root.message = "替换已经冻结的原目标"
        env.repository.save(root)
    elif kind == "permission":
        with env.actor.factory.begin() as db:
            db.query(Role).filter_by(name="user").one().permissions = []
    elif kind == "step":
        changed = env.repository.get(env.child.run_id)
        changed.steps[0].params["quantity"] = 99
        env.repository.save(changed)
    elif kind == "lease":
        with env.actor.factory.begin() as db:
            db.query(AgentTaskExecutionRecord).filter_by(run_id=env.root.run_id).update(
                {"lease_expires_at": "2000-01-01T00:00:00+00:00"}
            )


@pytest.mark.parametrize("storage", ["same", "same_file_engine", "mod"])
@pytest.mark.parametrize(
    "fault", ["none", "child_cancel", "ancestor_pause", "goal", "permission", "step", "lease"]
)
def test_native_root_claim_rechecks_actual_child_at_inventory_commit(
    write_fence_env, monkeypatch, tmp_path, storage, fault
):
    env = write_fence_env
    factory = _business_store(env, monkeypatch, tmp_path, storage)
    try:
        with (
            tenant_scope(env.actor.tenant_id),
            worker_claim_scope(env.repository, env.claim, "native-root-worker"),
            subtask_write_scope(env.repository, env.child, step=env.child.steps[0]),
        ):
            _fault(env, fault)

            def write():
                return InventoryService().inventory_in(
                    product_id=None, warehouse_id=None, **env.child.steps[0].params
                )

            if fault == "none":
                assert write()["success"] is True
            else:
                with pytest.raises((SubtaskContractError, WorkerLeaseLost)) as denied:
                    write()
                if fault == "lease":
                    assert isinstance(denied.value, WorkerLeaseLost)
                else:
                    assert isinstance(denied.value, SubtaskContractError)
                    assert (
                        denied.value.code
                        in {
                            "child_cancel": {"subtask_parent_stopped"},
                            "ancestor_pause": {"subtask_parent_stopped"},
                            "goal": {"parent_goal_changed", "subtask_binding_changed"},
                            "permission": {"subtask_authority_revoked"},
                            "step": {"subtask_input_changed"},
                        }[fault]
                    )
        with tenant_scope(env.actor.tenant_id), factory() as db:
            assert db.query(InventoryTransaction).count() == (1 if fault == "none" else 0)
            assert [float(row.quantity) for row in db.query(InventoryLedger)] == (
                [5.0] if fault == "none" else []
            )
        if storage == "mod":
            with tenant_scope(env.actor.tenant_id), env.actor.factory() as db:
                assert db.query(InventoryTransaction).count() == 0
    finally:
        if factory.kw["bind"] is not env.actor.factory.kw["bind"]:
            factory.kw["bind"].dispose()
    assert capture_subtask_write_scope() is None


def test_lease_expiry_after_inventory_flush_rolls_back_before_sql_commit(
    write_fence_env, monkeypatch, tmp_path
):
    import app.domain.shared_services.inventory_service as inventory

    env = write_fence_env
    factory = _business_store(env, monkeypatch, tmp_path, "same")
    original_session = inventory.get_db
    reached = []

    @contextmanager
    def expire_during_business_transaction():
        with original_session() as db:

            def expire_after_flush(session):
                session.flush()
                assert session.query(InventoryTransaction).count() == 1
                assert float(session.query(InventoryLedger).one().quantity) == 5.0
                reached.append(True)
                monkeypatch.setattr(
                    "app.application.agent_orchestrator.run_models.utc_now_iso",
                    lambda: "2100-01-01T00:00:00+00:00",
                )

            event.listen(db, "before_commit", expire_after_flush, once=True)
            yield db

    monkeypatch.setattr(inventory, "get_db", expire_during_business_transaction)
    with (
        tenant_scope(env.actor.tenant_id),
        worker_claim_scope(env.repository, env.claim, "native-root-worker"),
        subtask_write_scope(env.repository, env.child, step=env.child.steps[0]),
        pytest.raises(WorkerLeaseLost),
    ):
        InventoryService().inventory_in(
            product_id=None, warehouse_id=None, **env.child.steps[0].params
        )
    assert reached == [True]
    with tenant_scope(env.actor.tenant_id), factory() as db:
        assert db.query(InventoryTransaction).count() == 0
        assert db.query(InventoryLedger).count() == 0


@pytest.mark.parametrize("storage", ["same", "mod"])
@pytest.mark.parametrize("expire_at_commit", [False, True])
def test_outer_get_db_commit_retains_fence_and_mod_ownership_after_guard_exit(
    write_fence_env, monkeypatch, tmp_path, storage, expire_at_commit
):
    env = write_fence_env
    factory = _business_store(env, monkeypatch, tmp_path, storage)
    competing_engine = create_engine(
        env.actor.factory.kw["bind"].url, connect_args={"timeout": 0.05}
    )
    competitor = SQLAlchemyTaskExecutionRepository(
        session_factory=sessionmaker(bind=competing_engine), auto_create=False
    )
    observed = []

    @contextmanager
    def get_db_committing_after_guard():
        with factory() as db:
            try:
                yield db
                assert capture_subtask_write_scope() is None
                assert db.query(InventoryTransaction).count() == 1
                # Even the Mod case retains the original HOST queue fence after
                # the inner guard and worker scopes have both exited.
                later = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
                with pytest.raises(OperationalError, match="locked"):
                    competitor.claim("replacement", now=later, lease_seconds=60)
                observed.append(True)
                if expire_at_commit:
                    monkeypatch.setattr(
                        "app.application.agent_orchestrator.run_models.utc_now_iso",
                        lambda: "2100-01-01T00:00:00+00:00",
                    )
                db.commit()
            finally:
                db.rollback()

    def write():
        with tenant_scope(env.actor.tenant_id), get_db_committing_after_guard() as db:
            with (
                worker_claim_scope(env.repository, env.claim, "native-root-worker"),
                subtask_write_scope(env.repository, env.child, step=env.child.steps[0]),
                write_transaction_guard.get()(db),
            ):
                assert (
                    InventoryService().inventory_in(
                        product_id=None, warehouse_id=None, session=db, **env.child.steps[0].params
                    )["success"]
                    is True
                )

    try:
        if expire_at_commit:
            with pytest.raises(WorkerLeaseLost):
                write()
        else:
            write()
        assert observed == [True]
        with tenant_scope(env.actor.tenant_id), factory() as db:
            assert db.query(InventoryTransaction).count() == (0 if expire_at_commit else 1)
        assert env.queue.get(env.root.run_id).lease_owner == "native-root-worker"
    finally:
        competing_engine.dispose()
        if factory.kw["bind"] is not env.actor.factory.kw["bind"]:
            factory.kw["bind"].dispose()


class InventoryWriteProbeExecutor(AgentToolExecutor):
    """Transport fixture; the original inventory transaction performs the write."""

    def execute(self, step, *, runtime_context):
        with tenant_scope(int(runtime_context["tenant_id"])):
            result = InventoryService().inventory_in(
                product_id=None, warehouse_id=None, **step.params
            )
        return {**result, "pid": os.getpid(), "scope": capture_subtask_write_scope()}


@pytest.mark.parametrize("cancelled", [False, True])
def test_tool_spawn_restores_host_child_scope_separately_from_untrusted_payload(
    write_fence_env, monkeypatch, tmp_path, cancelled
):
    from app.application.agent_orchestrator.tool_process import execute_isolated

    env = write_fence_env
    factory = _business_store(env, monkeypatch, tmp_path, "same")
    if cancelled:
        _fault(env, "child_cancel")
    context = {
        **env.actor.context,
        "run_id": env.root.run_id,
        "_subtask_write_scope": [env.root.run_id, "forged"],
    }
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_process._caller_business_db_url",
        lambda: str(env.actor.factory.kw["bind"].url),
    )
    with (
        worker_claim_scope(env.repository, env.claim, "native-root-worker"),
        subtask_write_scope(env.repository, env.child, step=env.child.steps[0]),
    ):
        reference = capture_subtask_write_scope()
        result = execute_isolated(
            InventoryWriteProbeExecutor(), env.child.steps[0], context, time.monotonic() + 25
        )
    assert result["success"] is (not cancelled), result
    if not cancelled:
        assert result["pid"] != os.getpid()
        assert result["scope"] == list(reference)
    else:
        assert result.get("exception_type") == "SubtaskContractError", result
        assert result.get("failure_stage") == "tool_execution", result
    with tenant_scope(env.actor.tenant_id), factory() as db:
        assert db.query(InventoryTransaction).count() == (0 if cancelled else 1)


def test_real_orchestrator_binds_child_before_executor_and_commit_fault(
    write_fence_env, monkeypatch, tmp_path
):
    env = write_fence_env
    factory = _business_store(env, monkeypatch, tmp_path, "same")
    seen = []
    business_calls = []
    original_inventory_in = InventoryService.inventory_in

    def entered_inventory(self, *args, **kwargs):
        business_calls.append(True)
        return original_inventory_in(self, *args, **kwargs)

    monkeypatch.setattr(InventoryService, "inventory_in", entered_inventory)

    def execute_in_process(self, step, *, runtime_context, deadline_monotonic):
        seen.append(capture_subtask_write_scope())
        assert seen[-1][0] == env.child.run_id
        # Revoke after the orchestration admission but before the business transaction.
        env.repository.request_task_control(env.child.run_id, "cancel")
        return self.execute(step, runtime_context=runtime_context)

    monkeypatch.setattr(AgentToolExecutor, "execute_with_deadline", execute_in_process)
    with tenant_scope(env.actor.tenant_id):
        waiting = env.runner.execute_dispatched_run(env.child.run_id)
    assert waiting.status == "waiting_user", waiting.error
    approved = env.runner.stage_approved_run(
        env.child.run_id,
        approved_by=str(env.actor.user_id),
        approved_step_id=waiting.steps[0].step_id,
    )
    assert approved is not None
    with (
        tenant_scope(env.actor.tenant_id),
        worker_claim_scope(env.repository, env.claim, "native-root-worker"),
    ):
        result = env.runner.execute_dispatched_run(env.child.run_id)
    assert seen and result.status != "completed", (seen, result.status, result.error)
    assert business_calls == [True], (result.error, [step.output for step in result.steps])
    with tenant_scope(env.actor.tenant_id), factory() as db:
        assert db.query(InventoryTransaction).count() == 0
