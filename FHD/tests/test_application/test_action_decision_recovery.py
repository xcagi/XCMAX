"""Original intent checkpoints across SQL recovery, grant handoff and budget stops."""

from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_goal_verification_recovery import (
    _assert_abandoned_recovery_is_atomic,
    _forbid_execution,
    _restore_last_pre_crash_commit,
)


@pytest.fixture
def lost_intent_review(dynamic_chat_runtime, monkeypatch, request):
    """Capture real SQL commits before execution, not a fabricated recovery result."""
    from app.application.agent_runtime import gateway, goal_verifier, xiaox_runtime
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook

    state = dynamic_chat_runtime
    entry, point = request.param
    state.actions, state.reply = [], "库存表示当前持有的货物数量。"
    state.review = lambda prompt: fixture_goal_review(prompt, kind="reply")
    original_finish = xiaox_runtime.finish_verification
    original_clock = goal_verifier.time
    clock = SimpleNamespace(offset=0.0)
    monkeypatch.setattr(
        goal_verifier,
        "time",
        SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + clock.offset),
    )

    def intent(prompt):
        if point == "unknown":
            import httpx

            raise httpx.ReadTimeout("intent response lost after model admission")
        if point == "pending":
            clock.offset = 1000.0
        return fixture_goal_review(prompt, kind="reply")

    def capture(store, run_id):
        state.crash_run = copy.deepcopy(store.get(run_id).run)
        with state.actor.factory() as db:
            row = db.get(AgentTaskExecutionRecord, run_id)
            state.crash_queue = (
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                if row is not None
                else None
            )
            state.crash_control = copy.deepcopy(
                SessionBook(db).get("agent", str(state.actor.tenant_id), run_id)
            )
        raise XiaoxBindingError("injected_intent_process_loss", "fault injection")

    def finish(store, run_id, **kwargs):
        assert store.get(run_id).run.metadata[JOB_KEY]["phase"] == "intent"
        if point != "running":
            original_finish(store, run_id, **kwargs)
        if point != "execution_started":
            capture(store, run_id)
        return store.get(run_id).run.metadata[JOB_KEY]

    state.intent = intent
    state.capture_intent_loss = capture
    monkeypatch.setattr(xiaox_runtime, "finish_verification", finish)
    if point == "execution_started":
        state.on_turn = lambda binding: capture(state.bridge.store, binding.run_id)
    if entry == "queued":
        accepted = state.client.post(
            "/api/agent/runs",
            json={"message": "解释库存的含义", "request_id": "original-intent-before-process-loss"},
        )
        assert accepted.status_code == 202, accepted.text
        state.parent_id = accepted.json()["data"]["run_id"]
        state.drain(state.parent_id)
    else:
        result = asyncio.run(
            gateway.run_runtime_task_async(
                task="解释库存的含义",
                system_prompt="按原请求解释，并独立核验结果。",
                runtime_context={**state.actor.context, "turn_id": "direct-intent-process-loss"},
                completion_mode="auto",
                settings=state.settings,
            )
        )
        state.parent_id = result["run_id"]
    monkeypatch.setattr(xiaox_runtime, "finish_verification", original_finish)
    monkeypatch.setattr(goal_verifier, "time", original_clock)
    state.on_turn = lambda _binding: None
    state.intent = lambda _prompt: pytest.fail("settled original intent must not be billed again")
    assert state.crash_run.metadata[JOB_KEY]["phase"] == "intent"
    assert len(state.intent_requests) == 1 and state.review_requests == state.receipts == []
    return state


@pytest.mark.parametrize(
    "lost_intent_review",
    [
        (entry, point)
        for entry in ("queued", "direct")
        for point in ("running", "pending", "intent_ready")
    ],
    indirect=True,
)
def test_original_intent_process_loss_resumes_with_settled_response_and_frozen_budget(
    lost_intent_review, monkeypatch
):
    from app.application.agent_orchestrator import stale_run_reconciler
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher

    state = lost_intent_review
    original = _restore_last_pre_crash_commit(state)
    runtime = original.metadata["xiaox_runtime"]
    old_requests = copy.deepcopy(runtime["model_requests"])
    old_budget = copy.deepcopy(runtime["verification_budget"])
    assert all(row["state"] == "completed" for row in old_requests.values())
    assert state.transports == []
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    if state.crash_queue is None:
        assert stale_run_reconciler.reconcile_stale_running_runs() == 1
        parked = state.repository.get(state.parent_id)
        assert parked.status == "blocked"
        assert parked.metadata["xiaox_runtime"]["coordinator_active"] is False
        assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 1
    else:
        assert stale_run_reconciler.reconcile_stale_running_runs() == 0
    execution = state.queue.claim("restarted-intent", lease_seconds=120)
    assert execution is not None
    AgentTaskDispatcher(
        execution_repository=state.queue, run_repository=state.repository
    )._execute_claim(execution, "restarted-intent")
    saved = state.repository.get(state.parent_id)
    result = saved.final_output["xiaox_result"]
    assert saved.status == "completed" and result["ok"], result
    assert result["reply_completed"] and not result["business_completed"]
    assert result["output"] == state.reply
    assert saved.metadata["runtime_goal_contract"] == original.metadata["runtime_goal_contract"]
    after = saved.metadata["xiaox_runtime"]
    assert after["runtime_config"] == runtime["runtime_config"]
    assert after["verification_budget"] == old_budget
    assert {key: after["model_requests"][key] for key in old_requests} == old_requests
    assert 0 <= after["active_seconds"] < 120
    assert len(state.intent_requests) == len(state.review_requests) == len(state.transports) == 1
    assert state.receipts == [] and state.queue.get(state.parent_id).state == "succeeded"


@pytest.mark.parametrize(
    "lost_intent_review",
    [("queued", point) for point in ("running", "pending", "intent_ready")],
    indirect=True,
)
def test_intent_owner_transfer_survives_a_second_process_loss(lost_intent_review, monkeypatch):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher

    state = lost_intent_review
    original = _restore_last_pre_crash_commit(state)
    old_runtime = original.metadata["xiaox_runtime"]
    create = XiaoxBindingStore.create

    def crash_after_new_grant(store, *args, **kwargs):
        grant = create(store, *args, **kwargs)
        state.capture_intent_loss(store, grant.binding.run_id)
        return grant

    execution = state.queue.claim("first-intent-recovery", lease_seconds=120)
    assert execution is not None
    with monkeypatch.context() as fault:
        fault.setattr(XiaoxBindingStore, "create", crash_after_new_grant)
        AgentTaskDispatcher(
            execution_repository=state.queue, run_repository=state.repository
        )._execute_claim(execution, "first-intent-recovery")
    # This is the actual grant-creation commit, before active-time admission or SDK I/O.
    interrupted = state.crash_run
    job = interrupted.metadata[JOB_KEY]
    runtime = interrupted.metadata["xiaox_runtime"]
    assert runtime["generation"] == old_runtime["generation"] + 1
    assert job["generation"] == runtime["generation"]
    assert job["state"] in {"pending", "intent_ready"}
    assert job.get("execution_started") is not True
    assert state.transports == state.review_requests == state.receipts == []
    _restore_last_pre_crash_commit(state)
    execution = state.queue.claim("second-intent-recovery", lease_seconds=120)
    assert execution is not None
    AgentTaskDispatcher(
        execution_repository=state.queue, run_repository=state.repository
    )._execute_claim(execution, "second-intent-recovery")
    saved = state.repository.get(state.parent_id)
    assert saved.status == "completed", saved.final_output
    assert saved.final_output["xiaox_result"]["reply_completed"] is True
    from app.domain.task_lifecycle.action_obligations import action_obligations_state

    assert action_obligations_state(saved) == "current"
    assert saved.metadata["runtime_goal_contract"] == original.metadata["runtime_goal_contract"]
    if "runtime_action_obligations" in original.metadata:
        assert (
            saved.metadata["runtime_action_obligations"]
            == original.metadata["runtime_action_obligations"]
        )
    after = saved.metadata["xiaox_runtime"]
    assert after["runtime_config"] == old_runtime["runtime_config"]
    assert after["verification_budget"] == old_runtime["verification_budget"]
    assert {
        key: after["model_requests"][key] for key in old_runtime["model_requests"]
    } == old_runtime["model_requests"]
    assert len(state.intent_requests) == len(state.review_requests) == len(state.transports) == 1
    assert state.receipts == []


@pytest.mark.parametrize("lost_intent_review", [("queued", "execution_started")], indirect=True)
def test_consumed_intent_checkpoint_cannot_authorize_execution_replay(
    lost_intent_review, monkeypatch
):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.infrastructure.xiaox.queued_runtime import recover_abandoned_goal_verification

    state = lost_intent_review
    original = _restore_last_pre_crash_commit(state)
    _forbid_execution(monkeypatch)
    assert (
        recover_abandoned_goal_verification(XiaoxBindingStore(state.repository), state.parent_id)
        is False
    )
    assert state.repository.get(state.parent_id).to_dict() == original.to_dict()
    execution = state.queue.claim("restarted-execution", lease_seconds=120)
    assert execution is not None
    AgentTaskDispatcher(
        execution_repository=state.queue, run_repository=state.repository
    )._execute_claim(execution, "restarted-execution")
    saved = state.repository.get(state.parent_id)
    assert not saved.final_output["xiaox_result"]["ok"]
    assert saved.final_output["xiaox_result"]["reconciliation_required"] is True
    assert saved.metadata["xiaox_runtime"]["react_progress"]["turns"] == 1
    assert len(state.intent_requests) == len(state.transports) == 1
    assert state.review_requests == state.receipts == []


@pytest.mark.parametrize("lost_intent_review", [("queued", "unknown")], indirect=True)
def test_intent_process_loss_keeps_unknown_metering_and_blocks_all_replay(
    lost_intent_review, monkeypatch
):
    from app.application.agent_orchestrator import stale_run_reconciler

    state = lost_intent_review
    original = _restore_last_pre_crash_commit(state)
    ledger = copy.deepcopy(original.metadata["xiaox_runtime"]["model_requests"])
    assert any(row["state"] == "unknown" for row in ledger.values())
    _forbid_execution(monkeypatch)
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    assert stale_run_reconciler.reconcile_stale_running_runs() == 0
    saved = state.drain(state.parent_id)
    assert saved.final_output["xiaox_result"]["reconciliation_required"] is True
    assert not saved.final_output["xiaox_result"]["ok"]
    assert saved.metadata["xiaox_runtime"]["model_requests"] == ledger
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    assert len(state.intent_requests) == 1
    assert state.transports == state.review_requests == state.receipts == []


@pytest.mark.parametrize("lost_intent_review", [("queued", "intent_ready")], indirect=True)
@pytest.mark.parametrize("invalid", ["manifest", "answers", "report", "active_budget"])
def test_ready_intent_recovery_does_not_replace_changed_inputs_or_original_budget(
    lost_intent_review, monkeypatch, invalid
):
    from app.infrastructure.xiaox.queued_runtime import (
        _ClaimedRuntimeRepository,
        recover_abandoned_goal_verification,
    )

    state = lost_intent_review
    original = _restore_last_pre_crash_commit(state)
    _forbid_execution(monkeypatch)
    if invalid == "manifest":
        original.metadata["runtime_action_obligations"]["digest"] = "changed"
        state.repository.save(original)
    elif invalid == "answers":
        XiaoxBindingStore(state.repository).update(
            state.parent_id,
            lambda run, _metadata: run.add_event(
                "runtime.input_answered", "补答", {"answer": "补充另一个目标"}
            ),
        )
    elif invalid == "report":
        XiaoxBindingStore(state.repository).update(
            state.parent_id,
            lambda run, _metadata: run.metadata[JOB_KEY].update(intent_report=None),
        )
    else:
        XiaoxBindingStore(state.repository).update(
            state.parent_id,
            lambda _run, metadata: metadata.update(
                active_seconds=metadata["runtime_config"]["max_active_seconds"]
            ),
        )
    before = state.repository.get(state.parent_id)
    execution = state.queue.claim("guarded-intent-recovery", lease_seconds=120)
    assert execution is not None
    recovered = recover_abandoned_goal_verification(
        XiaoxBindingStore(
            _ClaimedRuntimeRepository(state.repository, execution, "guarded-intent-recovery")
        ),
        state.parent_id,
        claimed=True,
    )
    after = state.repository.get(state.parent_id)
    if invalid == "active_budget":
        assert recovered is True
        assert after.status == "blocked"
        assert after.metadata[JOB_KEY]["terminal_code"] == "runtime_budget_exhausted"
        assert not after.final_output["xiaox_result"]["retryable"]
    else:
        assert recovered is False
        assert after.to_dict() == before.to_dict()
    assert (
        after.metadata["xiaox_runtime"]["model_requests"]
        == before.metadata["xiaox_runtime"]["model_requests"]
    )
    assert len(state.intent_requests) == 1
    assert state.transports == state.review_requests == state.receipts == []


@pytest.mark.parametrize("lost_intent_review", [("direct", "intent_ready")], indirect=True)
def test_ready_intent_does_not_replenish_spent_turns_or_loop_in_recovery(
    lost_intent_review, monkeypatch
):
    from app.application.agent_orchestrator import stale_run_reconciler
    from app.domain.task_lifecycle.react_progress import ensure_control

    state = lost_intent_review
    control = ensure_control(state.crash_run, state.crash_run.metadata["xiaox_runtime"], [])
    control["turns"] = control["max_turns"]
    original = _restore_last_pre_crash_commit(state)
    state.on_turn = lambda _binding: pytest.fail("spent original turns cannot start an SDK turn")
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    assert stale_run_reconciler.reconcile_stale_running_runs() == 1
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 1
    saved = state.drain(state.parent_id)
    assert not saved.final_output["xiaox_result"]["ok"]
    assert saved.metadata[JOB_KEY]["state"] == "blocked"
    assert saved.metadata[JOB_KEY]["terminal_code"] == "action_budget_exhausted"
    assert (
        saved.metadata["xiaox_runtime"]["react_progress"]["turns"]
        == original.metadata["xiaox_runtime"]["react_progress"]["turns"]
    )
    assert checkpoint.enqueue_pending_goal_verifications(repository=state.repository) == 0
    assert len(state.intent_requests) == 1
    assert state.receipts == state.review_requests == []


@pytest.mark.parametrize("lost_intent_review", [("queued", "intent_ready")], indirect=True)
@pytest.mark.parametrize("fault", ["after_parked", "cancel", "replaced_lease"])
def test_ready_intent_recovery_keeps_original_transaction_and_control_fences(
    lost_intent_review, monkeypatch, fault
):
    state = lost_intent_review
    _assert_abandoned_recovery_is_atomic(state, monkeypatch, fault)
    assert len(state.intent_requests) == 1
    assert state.transports == state.review_requests == state.receipts == []
