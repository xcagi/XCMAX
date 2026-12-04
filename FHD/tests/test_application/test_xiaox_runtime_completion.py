"""Xiaox completion, cancellation and task budgets."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import run_lifecycle
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_runtime import xiaox_runtime as runtime
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    build_goal_contract,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    validate_goal_review,
    validate_runtime_goal,
)
from app.infrastructure.xiaox import XiaoxTransportConfig, XiaoxTransportError
from app.infrastructure.xiaox.binding import (
    XiaoxBinding,
    XiaoxBindingError,
    XiaoxGrant,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_goal_verifier import goal, response, review
from tests.test_application.test_xiaox_goal_verifier import verifier as verifier
from tests.test_application.test_xiaox_runtime import (
    Store,
    Transport,
    completed,
    event,
    receipt,
)
from tests.test_application.test_xiaox_runtime import (
    setup_runtime as setup_runtime,
)


def test_reply_with_verified_actions_never_claims_business_completion(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply", rows=[receipt()])
    result = asyncio.run(invoke(store, Transport(store), completion_mode="reply"))
    assert result["ok"] is True and result["verified_operations"] is True
    assert result["exit_status"] == "reply_completed" and result["business_completed"] is False
    stored = store.run.final_output["xiaox_result"]
    assert stored["verified_operations"] is True and stored["business_completed"] is False
    assert stored["exit_status"] == "reply_completed"


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("envelope", ["xiaox_result", "chat_payload"])
def test_sql_business_harness_preserves_reply_success_without_inventing_business_success(
    trusted_actor, verified, envelope
):
    from app.application.agent_orchestrator.business_harness import ensure_terminal_business_result
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.chat import runtime_chat_payload

    actor = trusted_actor()
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="创建销售订单", status="completed")
    result = {
        "runtime": "xiaox",
        "run_id": run.run_id,
        "ok": True,
        "exit_status": "reply_completed",
        "execution_state": "completed",
        "output": "模型自行声称业务全部完成",
        "business_completed": False,
        "verified_operations": verified,
        "reply_completed": True,
    }
    run.final_output[envelope] = (
        result if envelope == "xiaox_result" else runtime_chat_payload(result)
    )
    repository.save(run)  # Run the actual save-time Business Harness, not a stub.
    saved = repository.get(run.run_id)
    business = ensure_terminal_business_result(saved)
    assert saved.status == "completed"
    assert business["status"] == "reply_completed" and business["success"] is False
    assert business["business_completed"] is False and business["verified_operations"] is verified
    assert "业务全部完成" not in business["summary"] and business["summary"] != "已完成"
    assert (
        saved.final_output[envelope].get("ok", saved.final_output[envelope].get("success")) is True
    )


def test_business_harness_honors_a_verified_complete_workflow_but_not_stale_reply_projection(
    setup_runtime,
):
    from app.application.agent_orchestrator.business_harness import ensure_terminal_business_result

    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])
    result = asyncio.run(invoke(store, Transport(store)))
    business = ensure_terminal_business_result(store.run)
    assert result["business_completed"] is True and business["success"] is True
    assert business["summary"] == result["output"]
    store.run.final_output["xiaox_result"].update(
        business_completed=False, exit_status="reply_completed"
    )
    corrected = ensure_terminal_business_result(store.run)
    assert corrected["status"] == "reply_completed" and corrected["success"] is False


@pytest.mark.parametrize("state", ["reserved", "unknown"])
def test_unsettled_model_request_blocks_resume_before_proxy_marks_reconciliation(
    setup_runtime, state
):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply", metadata={"model_requests": {"request-one": {"state": state}}})
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    assert result["reconciliation_required"] is True and transport.inputs == []
    assert "create" not in store.log


def test_active_time_budget_is_shared_across_turns_but_excludes_approval_wait(
    setup_runtime, monkeypatch
):
    invoke, _ = setup_runtime
    now = [100.0]
    monkeypatch.setattr(runtime.time, "time", lambda: now[0])
    store = Store(
        goal_kind="reply", rows=[receipt(status="waiting_approval", verified=False, success=False)]
    )

    def elapsed(event):
        if event["method"] == "turn/completed":
            now[0] += 7

    first = Transport(store)
    result = asyncio.run(invoke(store, first, completion_mode="reply", on_event=elapsed))
    assert result["execution_state"] == store.run.status == "waiting_user"
    assert len(first.inputs) == 1
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 7
    now[0] += 1000  # Time spent waiting for a user does not consume active time.
    # The original approved call settles under its original identity. A
    # completed task is not artificially reopened as a new approval wait.
    original_identity = store.rows[0]["call_id"]
    store.rows = [receipt()]
    assert store.rows[0]["call_id"] == original_identity
    resumed = Transport(store)
    # A new native SDK turn has a new identity; replaying turn-one is deduplicated.
    for notification in resumed.events:
        notification["turn_id"] = "turn-two"
        if "turn" in notification["payload"]:
            notification["payload"]["turn"]["id"] = "turn-two"
    result = asyncio.run(invoke(store, resumed, completion_mode="reply", on_event=elapsed))
    assert result["ok"] and len(resumed.inputs) == 1
    assert resumed.config.turn_timeout_seconds == 23
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 14
    from app.application.agent_runtime.verification_budget import record_runtime_time

    started = now[0]
    now[0] += 16
    store.update(
        store.run.run_id,
        lambda _run, metadata: record_runtime_time(metadata, started, now[0]),
    )
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 30
    exhausted = Transport(store)
    result = asyncio.run(invoke(store, exhausted, completion_mode="reply"))
    assert result["exit_status"] == "runtime_budget_exhausted" and exhausted.inputs == []


@pytest.mark.parametrize(
    "reason", ["tool_loop_detected", "tool_call_budget_exhausted", "model_call_budget_exhausted"]
)
@pytest.mark.parametrize(
    "business_state,parent_state,execution_state",
    [
        ("running", "running", "running"),
        ("queued", "running", "running"),
        ("waiting_user", "waiting_user", "waiting_user"),
        ("waiting_approval", "waiting_user", "waiting_user"),
        ("waiting_input", "waiting_user", "waiting_user"),
        ("unknown", "blocked", "unknown"),
        ("cancelled", "cancelled", "cancelled"),
        ("completed", "failed", "failed"),
    ],
)
def test_planning_stops_preserve_business_receipts_and_control_state(
    setup_runtime, reason, business_state, parent_state, execution_state
):
    invoke, _ = setup_runtime
    store = Store()
    transport = Transport(store)

    def stop_after_admission(notification):
        if notification["method"] != "turn/started":
            return
        metadata = store.run.metadata["xiaox_runtime"]
        key = "model_call_limit" if reason.startswith("model_") else "tool_call_limit"
        metadata[key] = {"reason": reason}
        if business_state == "cancelled":
            store.auth_error = "cancelled"
        elif business_state == "waiting_input":
            metadata["waiting_input"] = {"question": "哪个月份？"}
        else:
            store.rows = [
                receipt(
                    status=business_state,
                    success=business_state == "completed",
                    verified=business_state == "completed",
                )
            ]

    result = asyncio.run(invoke(store, transport, on_event=stop_after_admission))
    assert result["planning_stop_reason"] == reason
    assert result["execution_state"] == execution_state
    assert store.run.status == parent_state
    assert result["business_receipts"] == store.rows
    assert result["ok"] is False and result["business_completed"] is False
    assert len(transport.inputs) == 1
    assert store.run.final_output["xiaox_result"]["execution_state"] == execution_state
    if business_state == "unknown":
        assert result["reconciliation_required"] is True
        assert store.run.metadata["non_retryable"] is True
    elif business_state == "completed":
        assert result["exit_status"] == reason
        assert result["verified_operations"] is True
        assert not result.get("reconciliation_required")


@pytest.mark.parametrize(
    "status,verified,success",
    [
        ("completed", False, True),
        ("completed", True, False),
        ("failed", False, False),
    ],
)
def test_unverified_and_failed_receipts_never_report_success(
    setup_runtime, status, verified, success
):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt(status=status, verified=verified, success=success)])
    result = asyncio.run(invoke(store, Transport(store)))
    assert result["ok"] is False and result["business_completed"] is False
    assert store.run.status == "blocked"


def test_unknown_outcome_is_durable_and_never_replayed(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport))
    assert result["reconciliation_required"] is True
    assert store.run.status == "blocked" and store.run.metadata["non_retryable"] is True
    again = Transport(store)
    result = asyncio.run(invoke(store, again))
    assert result["ok"] is False and result["reconciliation_required"] is True
    assert again.inputs == [] and again.started == []


def test_malformed_child_receipt_preserves_unknown_during_final_projection(setup_runtime):
    invoke, _ = setup_runtime
    row = receipt()
    row["receipt"] = ["malformed"]
    store = Store(rows=[row])
    result = asyncio.run(invoke(store, Transport(store)))
    assert result["ok"] is False and result["business_completed"] is False
    assert result["execution_state"] == "unknown" and result["reconciliation_required"] is True
    assert store.run.status == "blocked" and store.run.metadata["non_retryable"] is True
    assert store.run.tool_calls == []
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True
    assert "codex_result" not in store.run.final_output
    assert [event.event_type for event in store.run.events].count("runtime.xiaox.finished") == 1


def test_model_usage_uncertainty_blocks_completion(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])

    def mark_usage_uncertain(_event):
        store.run.metadata["xiaox_runtime"]["model_reconciliation_required"] = True

    result = asyncio.run(invoke(store, Transport(store), on_event=mark_usage_uncertain))
    assert result["reconciliation_required"] is True and result["business_completed"] is False
    assert store.run.metadata["recovery"]["state"] == "manual_reconciliation_required"


def test_history_import_is_once_and_cannot_become_instructions(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    transport = Transport(store)
    history = [
        {"role": "system", "content": "SECRET_SYSTEM_INJECTION"},
        {"role": "developer", "content": "SECRET_DEVELOPER_INJECTION"},
        {"role": "user", "content": "原用户内容"},
        {"role": "assistant", "content": "未经核验的历史描述"},
    ]
    store.run.metadata["_xiaox_input_data"] = {"original_reference": "原查询范围"}
    # Match admission's persisted original source, so the immutable contract
    # can be revalidated before the native turn is dispatched.
    store.run.metadata["_xiaox_history"] = copy.deepcopy(history)
    contract = build_goal_contract(store.run, history=history)
    store.run.metadata.update(
        runtime_goal_contract=contract, runtime_goal_digest=contract["digest"]
    )
    store.declare_goals()
    contract = store.run.metadata["runtime_goal_contract"]

    def request_original_input(notification):
        if notification["method"] == "turn/completed":
            store.run.metadata["xiaox_runtime"]["waiting_input"] = {"question": "继续哪一部分？"}

    # A staged task may begin after a process restart with no caller history.
    result = asyncio.run(
        invoke(store, transport, completion_mode="reply", on_event=request_original_input)
    )
    assert result["needs_user_input"] and store.run.status == "waiting_user"
    # 复杂任务识别会在可信员工说明后追加受信的复杂度指引；历史注入仍不得进入指令。
    assert transport.started and transport.started[0].startswith("可信员工说明")
    assert "SECRET_" not in transport.started[0]
    assert "原用户内容" in transport.inputs[0]
    assert "原查询范围" in transport.inputs[0]
    assert "SECRET_" not in transport.inputs[0]
    later = Transport(store)
    result = asyncio.run(
        invoke(
            store,
            later,
            completion_mode="reply",
            history=history,
            answer_to_waiting_input=True,
        )
    )
    assert result["ok"], result
    assert later.resumed == ["thread-one"] and later.started == []
    assert "原用户内容" not in later.inputs[0]
    turns = store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]
    assert len(turns) == 2
    started = [item for item in store.run.events if item.event_type == "runtime.xiaox.turn.started"]
    assert len(started) == 2 and len({item.data["turn_id"] for item in started}) == 2
    assert len({item.event_id for item in store.run.events}) == len(store.run.events)


def test_business_unknown_is_not_classified_as_a_recovered_model_failure(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt(status="unknown", success=False, verified=False)])
    store.run.metadata.update(
        runtime_failure_kind="rate_limited",
        runtime_failure_reason="已恢复的旧模型限流",
        runtime_failure_stage="model",
    )
    result = asyncio.run(invoke(store, Transport(store)))
    assert result["failure_stage"] == "business"
    assert result["failure_kind"] == "business_outcome_unknown"
    assert "旧模型限流" not in result["failure_reason"]


def test_waiting_input_requires_explicit_new_user_answer(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(
        goal_kind="reply",
        metadata={"thread_id": "thread-one", "waiting_input": {"question": "哪个月份？"}},
    )
    transport = Transport(store)
    waiting = asyncio.run(invoke(store, transport))
    assert waiting["needs_user_input"] is True and waiting["output"] == "哪个月份？"
    assert transport.inputs == [] and "create" not in store.log
    result = asyncio.run(
        invoke(store, transport, completion_mode="reply", answer_to_waiting_input=True)
    )
    assert result["ok"] is True
    assert "waiting_input" not in store.run.metadata["xiaox_runtime"]
    answer = next(e for e in store.run.events if e.event_type == "runtime.input_answered")
    observations = [e.data for e in store.run.events if e.event_type == "observation.recorded"]
    user_feedback = [item for item in observations if item["source"] == "user"]
    assert len(user_feedback) == 1
    observation = user_feedback[0]
    assert observation["run_id"] == store.run.run_id
    assert observation["owner_id"] == store.run.user_id
    assert observation["source_id"] == answer.event_id
    assert observation["knowledge_kind"] == "fact"
    assert observation["payload"]["business_effect_verified"] is False
    assert "answer" not in observation["payload"] and "input_data" not in observation["payload"]


def test_resume_waits_for_authoritative_child_approval_without_starting_model(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(
        rows=[receipt(status="waiting_user", verified=False, success=False)],
        metadata={"thread_id": "thread-one"},
    )
    transport = Transport(store)
    waiting = asyncio.run(invoke(store, transport, answer_to_waiting_input=True))
    assert waiting["pending_approval"] is True and waiting["ok"] is False
    assert transport.inputs == [] and "create" not in store.log
    store.rows = [receipt()]
    resumed = asyncio.run(invoke(store, transport))
    assert resumed["ok"] is True and transport.resumed == ["thread-one"]


def test_changed_conversation_stops_before_native_thread_resume(setup_runtime, monkeypatch):
    invoke, _ = setup_runtime
    store = Store(metadata={"thread_id": "thread-one"})
    monkeypatch.setattr(
        run_lifecycle, "continuation_conversation_error", lambda *_args: "conversation cleared"
    )
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport))
    assert result["ok"] is False and transport.resumed == []
    assert "create" not in store.log


def test_route_change_and_concurrent_owner_do_not_revoke_other_grants(setup_runtime):
    invoke, _ = setup_runtime
    for metadata in (
        {"runtime_config": {"provider_id": "another-provider"}},
        {"coordinator_active": True},
    ):
        store = Store(metadata=metadata)
        result = asyncio.run(invoke(store, Transport(store)))
        assert result["ok"] is False
        assert "revoke" not in store.log and "enter" not in store.log


def test_coordinator_lease_is_held_until_authoritative_terminal_projection(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    snapshots = []
    original = store.receipt_snapshot

    def snapshot(run_id):
        metadata = store.run.metadata["xiaox_runtime"]
        if metadata.get("revoked"):
            with pytest.raises(XiaoxBindingError) as caught:
                store.create(run_id, runtime_config=metadata["runtime_config"])
            assert caught.value.code == "binding_conflict"
            snapshots.append(True)
        return original(run_id)

    store.receipt_snapshot = snapshot
    result = asyncio.run(invoke(store, Transport(store), completion_mode="reply"))
    assert result["ok"] is True and snapshots and all(snapshots)
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False


def test_transport_loss_does_not_restart_or_fallback(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])
    transport = Transport(
        store,
        events=completed()[:1],
        error=XiaoxTransportError("xiaox_connection_lost", "lost", outcome_unknown=True),
    )
    result = asyncio.run(invoke(store, transport))
    assert result["ok"] is False and result["reconciliation_required"] is True
    assert len(transport.inputs) == 1 and len(transport.started) == 1
    assert store.log.index("revoke") < store.log.index("interrupt") < store.log.index("exit")


def test_verified_child_cannot_complete_task_without_independent_goal_review(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])
    transport = Transport(
        store,
        events=completed("未核验的断线候选正文")[:2],
        error=XiaoxTransportError("xiaox_connection_lost", "lost", outcome_unknown=True),
    )
    result = asyncio.run(invoke(store, transport))
    assert result["ok"] is False and result["business_completed"] is False
    assert result["runtime_completed"] is False
    assert result["goal_coverage"]["completed"] is False
    assert store.run.status == "failed" and len(transport.started) == 1
    for payload in (result, store.run.final_output["xiaox_result"]):
        assert "未核验的断线候选正文" not in payload["output"]
        assert all(message["role"] == "user" for message in payload["session_messages"])


def test_cancellation_is_not_overridden_by_already_verified_business_receipts(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])

    def cancel(_event):
        store.auth_error = "cancelled"

    result = asyncio.run(invoke(store, Transport(store), on_event=cancel))
    assert result["ok"] is False and result["business_completed"] is False
    assert result["exit_status"] == "cancelled"
    assert "业务任务已完成" not in result["output"]


def test_cancel_revokes_before_interrupt_and_preserves_child_uncertainty(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])
    transport = Transport(store, events=completed()[:1], hang=True)

    async def scenario():
        running = asyncio.create_task(invoke(store, transport))
        await transport.active.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    asyncio.run(scenario())
    assert store.log.index("revoke") < store.log.index("interrupt") < store.log.index("exit")
    assert store.run.status == "cancelled" and store.run.metadata["non_retryable"] is True
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True


def test_controlled_cancellation_preserves_new_unknown_receipts_on_already_cancelled_parent(
    setup_runtime,
):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])

    def cancelled_by_control(_event):
        store.run.status = "cancelled"
        store.auth_error = "cancelled"

    result = asyncio.run(invoke(store, Transport(store), on_event=cancelled_by_control))
    assert result["ok"] is False and result["exit_status"] == "cancelled"
    assert result["execution_state"] == "unknown" and result["reconciliation_required"] is True
    assert store.run.status == "cancelled" and store.run.metadata["non_retryable"] is True
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True


def test_authority_revocation_is_observed_even_when_stream_is_idle(setup_runtime, monkeypatch):
    invoke, _ = setup_runtime
    monkeypatch.setattr(runtime, "_CONTROL_POLL_SECONDS", 0.001)
    store = Store()
    transport = Transport(store, events=completed()[:1], hang=True)

    async def scenario():
        running = asyncio.create_task(invoke(store, transport))
        await transport.active.wait()
        store.auth_error = "owner_changed"
        return await asyncio.wait_for(running, 1)

    result = asyncio.run(scenario())
    assert result["ok"] is False and result["error_code"] == "owner_changed"
    assert store.log.index("revoke") < store.log.index("interrupt")


def test_foreign_thread_event_cannot_complete_this_run(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])
    transport = Transport(
        store,
        events=[event("turn/completed", {"turn": {"status": "completed"}}, thread_id="foreign")],
    )
    result = asyncio.run(invoke(store, transport))
    assert result["ok"] is False and result["business_completed"] is False
    assert result["error_code"] == "binding_conflict"


def test_final_message_replaces_delta_and_requires_terminal_event(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    events = [
        completed()[0],
        event("item/agentMessage/delta", {"delta": "收"}, item_id="message-one"),
        *completed("收到")[1:],
    ]
    result = asyncio.run(invoke(store, Transport(store, events), completion_mode="reply"))
    assert result["output"] == "收到"
    incomplete = Store(goal_kind="reply")
    result = asyncio.run(
        invoke(incomplete, Transport(incomplete, completed("收到")[:-1]), completion_mode="reply")
    )
    assert result["ok"] is False
