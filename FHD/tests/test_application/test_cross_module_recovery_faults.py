"""Cross-module commit boundaries on real SQL state and business receipts.

External model responses are existing deterministic fixtures. These tests prove
transaction, authority and recovery contracts, not live-model acceptance.
"""

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.approval_grant import (
    ApprovalGrantError,
    ApprovalGrantStorageError,
)
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.db.models.agent_approval import AgentApprovalConsumption
from app.db.models.purchase_unit import PurchaseUnit
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_approval_session_renewal import approve
from tests.test_application.test_approval_session_renewal import waiting_task as waiting_task
from tests.test_application.test_goal_verification_recovery import _forbid_execution, _make_due
from tests.test_application.test_goal_verification_recovery import (
    pending_business_review as pending_business_review,
)


@pytest.fixture
def renewal_engine(tmp_path):
    """Keep this small matrix unconditional and reopenable without a PG service."""
    engine = create_engine(f"sqlite:///{tmp_path / 'contract-approval.sqlite'}")
    try:
        yield engine
    finally:
        engine.dispose()


def _disconnect():
    return OperationalError("COMMIT", {}, ConnectionError("injected lost acknowledgement"))


def _customer_identity(state):
    with tenant_scope(state.actor.tenant_id), state.actor.factory() as db:
        return [
            tuple(row)
            for row in db.execute(
                select(PurchaseUnit.id, PurchaseUnit.tenant_id, PurchaseUnit.unit_name)
                .where(PurchaseUnit.tenant_id == state.actor.tenant_id)
                .order_by(PurchaseUnit.id)
            )
        ]


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_approval_ack_loss_reopens_one_consumption_and_one_queue_claim(
    waiting_task, monkeypatch, phase
):
    runs, queue, factory, original, binding, token = waiting_task
    before = runs.get(original.run_id).to_dict()
    transaction = runs.transaction
    replacement = {**binding, "session_row_id": 2}

    @contextmanager
    def interrupted_transaction(*, read_only=False):
        with transaction(read_only=read_only) as db:
            yield db
            if not read_only and phase == "before_commit":
                db.flush()
                raise _disconnect()
        if not read_only and phase == "after_commit":
            # The SQL transaction really committed; only its caller lost the ACK.
            raise _disconnect()

    with monkeypatch.context() as fault:
        fault.setattr(runs, "transaction", interrupted_transaction)
        with pytest.raises(ApprovalGrantStorageError):
            approve(waiting_task, replacement)

    engine = factory.kw["bind"]
    engine.dispose()
    reopened = create_engine(engine.url)
    fresh_factory = sessionmaker(bind=reopened)
    restored = SQLAlchemyAgentRunRepository(session_factory=fresh_factory, auto_create=False)
    restored_queue = SQLAlchemyTaskExecutionRepository(
        session_factory=fresh_factory, auto_create=False
    )

    def retry_original():
        return approve_and_enqueue(
            restored,
            restored_queue,
            run_id=original.run_id,
            token=token,
            principal_id=original.user_id,
            runtime_context={},
            authenticated_binding=replacement,
        )

    try:
        with fresh_factory() as db:
            assert db.query(AgentApprovalConsumption).count() == int(phase == "after_commit")
        if phase == "before_commit":
            assert restored.get(original.run_id).to_dict() == before
            assert restored_queue.get(original.run_id) is None
            assert retry_original().run_id == original.run_id
        else:
            acknowledged = restored.get(original.run_id).to_dict()
            queued = restored_queue.get(original.run_id).to_dict()
            with pytest.raises(ApprovalGrantError):
                retry_original()
            assert restored.get(original.run_id).to_dict() == acknowledged
            assert restored_queue.get(original.run_id).to_dict() == queued
        saved = restored.get(original.run_id)
        assert saved.status == "queued"
        assert saved.metadata["runtime_context"]["_mod_authorization"] == replacement
        assert (
            len([event for event in saved.events if event.event_type == "task.session_renewed"])
            == 1
        )
        with fresh_factory() as db:
            assert db.query(AgentApprovalConsumption).count() == 1
        claim = restored_queue.claim("replacement", lease_seconds=60, run_id=original.run_id)
        assert claim is not None and claim.execution_count == 1
        assert restored_queue.claim("duplicate", lease_seconds=60, run_id=original.run_id) is None
    finally:
        reopened.dispose()


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_verification_queue_fault_recovers_original_business_without_reexecution(
    pending_business_review, monkeypatch, phase
):
    from app.application.agent_runtime import xiaox_runtime
    from app.infrastructure.xiaox import queued_runtime

    state = pending_business_review
    original_customer = _customer_identity(state)
    _forbid_execution(monkeypatch)
    _make_due(state)
    transaction_inputs = []
    original_queue = state.queue.get(state.parent_id)
    before_queue = original_queue.to_dict() if original_queue else None
    enqueue_row = state.queue.enqueue_in_session
    enqueue_resume = queued_runtime.enqueue_resume

    def fail_before_commit(db, run, **kwargs):
        assert run.run_id == state.parent_id
        enqueue_row(db, run, **kwargs)
        db.flush()
        raise _disconnect()

    def interrupt_enqueue(store, parent, mutation):
        # Receipt readback before this boundary refreshes observation timestamps;
        # rollback must preserve the exact input of the failed transaction.
        transaction_inputs.append(parent.to_dict())
        result = enqueue_resume(store, parent, mutation)
        if phase == "after_commit":
            raise _disconnect()
        return result

    with monkeypatch.context() as fault:
        if phase == "before_commit":
            fault.setattr(state.queue, "enqueue_in_session", fail_before_commit)
        fault.setattr(queued_runtime, "enqueue_resume", interrupt_enqueue)
        with pytest.raises(OperationalError):
            checkpoint.enqueue_pending_goal_verifications(repository=state.repository)

    # Reconnect the common host engine: run and queue must still share one UoW.
    state.actor.factory.kw["bind"].dispose()
    restored = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    assert len(transaction_inputs) == 1
    if phase == "before_commit":
        assert restored.get(state.parent_id).to_dict() == transaction_inputs[0]
        current = state.queue.get(state.parent_id)
        assert (current.to_dict() if current else None) == before_queue
    assert XiaoxBindingStore(restored).receipt_snapshot(state.parent_id) == state.original_rows
    assert state.names() == ["verification-only-customer"]
    assert checkpoint.enqueue_pending_goal_verifications(repository=restored) == int(
        phase == "before_commit"
    )
    assert checkpoint.enqueue_pending_goal_verifications(repository=restored) == 0
    queued = restored.get(state.parent_id)
    assert (
        sum(
            request.get("source") == "independent_goal_verification"
            for request in queued.metadata["runtime_requests"].values()
        )
        == 1
    )
    assert queued.status == "queued"
    begin = checkpoint.begin_verification
    starts = []

    def observe_begin(store, run_id, **kwargs):
        job = begin(store, run_id, **kwargs)
        current = store.get(run_id)
        assert run_id == state.parent_id and current.run.status == "running"
        assert current.metadata["active_phase"] == "verification"
        starts.append(job["job_id"])
        return job

    monkeypatch.setattr(xiaox_runtime, "begin_verification", observe_begin)
    saved = state.drain(state.parent_id)
    result = saved.final_output["xiaox_result"]
    assert result["business_completed"] is True, {
        key: result.get(key)
        for key in ("error_code", "message", "execution_state", "exit_status", "exit_reason")
    }
    assert starts == [queued.metadata[checkpoint.JOB_KEY]["job_id"]]
    assert state.queue.get(state.parent_id).state == "succeeded"
    assert XiaoxBindingStore(restored).receipt_snapshot(state.parent_id) == state.original_rows
    assert state.names() == ["verification-only-customer"]
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1
    assert _customer_identity(state) == original_customer


def test_queued_verification_rechecks_revocation_before_consuming_the_original_receipt(
    pending_business_review, monkeypatch
):
    from app.db.models.user import User
    from app.infrastructure.xiaox.receipts import read_call_receipt

    state = pending_business_review
    original_customer = _customer_identity(state)
    _forbid_execution(monkeypatch)
    _make_due(state)
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 1
    assert state.queue.get(state.parent_id).state == "queued"
    with state.actor.factory.begin() as db:
        db.get(User, state.actor.user_id).is_active = False
    saved = state.drain(state.parent_id)
    result = saved.final_output["xiaox_result"]
    assert result["ok"] is False and result["business_completed"] is False
    settled = state.queue.get(state.parent_id)
    assert settled.state != "succeeded" and not settled.lease_owner
    assert not settled.lease_expires_at
    assert state.queue.claim("unauthorized-retry", lease_seconds=60, run_id=state.parent_id) is None
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    # Historical facts come from the original SQL row, not a fresh readback that
    # now lacks authority. Preserve the full original receipt, including hashes.
    before = state.repository.get(state.parent_id).to_dict()
    original_calls = before["metadata"]["xiaox_runtime"]["calls"]
    assert [
        {"call_id": call_id, **call} for call_id, call in original_calls.items()
    ] == state.original_rows
    before_children = {
        call["child_run_id"]: state.repository.get(call["child_run_id"]).to_dict()
        for call in original_calls.values()
    }
    store = XiaoxBindingStore(state.repository)
    binding = store.get(state.parent_id)
    for call in original_calls.values():
        with pytest.raises(XiaoxBindingError) as denied:
            read_call_receipt(store, binding, call)
        assert denied.value.code == "result_read_permission_unavailable"
    with pytest.raises(XiaoxBindingError) as denied:
        store.receipt_snapshot(state.parent_id)
    assert denied.value.code == "result_read_permission_unavailable"
    assert state.repository.get(state.parent_id).to_dict() == before
    assert {
        child_id: state.repository.get(child_id).to_dict() for child_id in before_children
    } == before_children
    assert state.names() == ["verification-only-customer"]
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1
    assert _customer_identity(state) == original_customer
