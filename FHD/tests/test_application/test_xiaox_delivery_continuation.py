"""Current host-request delivery identity across synchronous clarification continuations."""

from __future__ import annotations

import copy

import pytest
from sqlalchemy.exc import OperationalError

from app.application.agent_runtime import gateway
from tests.fixtures.backend_ci_isolation import conversation_storage as conversation_storage
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_xiaox_chat_delivery import (
    assert_only_delivery_changed,
    delivery_offline,
    delivery_receipt,
    queue_chat,
)


@pytest.mark.parametrize("lose_delivery_ack", [False, True])
def test_sync_clarification_result_requires_its_own_committed_delivery(
    dynamic_chat_runtime, monkeypatch, lose_delivery_ack
):
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.ai_chat import queued_chat_delivery
    from app.application.ai_chat.conversation_history import (
        persist_chat_turn,
        reconcile_queued_chat_reply,
    )
    from app.application.ai_chat.queued_chat_delivery import queued_delivery_status
    from app.db.models import AIConversation
    from app.domain.shared_services.conversation_service import ConversationService
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers

    state = dynamic_chat_runtime

    def script(binding, _text):
        if not goal_answers(binding.run):
            return state.bridge.invoke(
                state.token, "request_input", {"question": "请确认库存解释采用哪个口径？"}
            )["question"]
        return "可售库存表示当前可以出售的产品数量。"

    state.script = script
    state.review = lambda prompt: fixture_goal_review(prompt, kind="reply")
    context, queued, ack = queue_chat(state, monkeypatch)
    waiting = state.drain(queued["run_id"])
    assert waiting.status == "waiting_user"
    assert queued_delivery_status(waiting) == "delivered"
    original_queue = copy.deepcopy(waiting.metadata["_xiaox_queued_request"])
    original_delivery = copy.deepcopy(delivery_receipt(waiting, context["turn_id"]))
    assert waiting.metadata["runtime_current_request_key"] == original_queue["request_key"]
    legacy_waiting = copy.deepcopy(waiting)
    legacy_waiting.metadata.pop("runtime_current_request_key")
    assert queued_delivery_status(legacy_waiting) == "delivered"

    answer_context = {
        **context,
        "turn_id": "synchronous-clarification-answer",
        "runtime_current_request_key": original_queue["request_key"],
    }
    result = gateway.run_runtime_task(
        run_id=waiting.run_id,
        task="请按可售数量口径解释。",
        system_prompt="回答问题",
        runtime_context=answer_context,
        completion_mode="reply",
        answer_to_waiting_input=True,
    )
    completed = state.repository.get(waiting.run_id)
    assert result["ok"] is True and result["run_id"] == waiting.run_id, result
    assert completed.status == "completed"
    assert run_state_dimensions(completed)["verification_status"] == "passed"
    assert completed.metadata["_xiaox_queued_request"] == original_queue
    answer_key = canonical_digest({"turn_id": answer_context["turn_id"], "owner": waiting.user_id})
    assert completed.metadata["runtime_current_request_key"] == answer_key
    assert completed.metadata["runtime_requests"][answer_key]["state"] == "returned"
    assert delivery_receipt(completed, context["turn_id"]) == original_delivery
    assert answer_key not in completed.metadata["delivery_receipts"]
    with monkeypatch.context() as outage:
        outage.setattr(ConversationService, "save_turn", delivery_offline)
        with pytest.raises(OperationalError):
            persist_chat_turn(
                waiting.user_id,
                "请按可售数量口径解释。",
                answer_context,
                runtime_chat_payload(result),
            )
    with state.actor.factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [row.id for row in rows] == ack["message_ids"]
        assert rows[1].content == "请确认库存解释采用哪个口径？"
    assert len(state.transports) == 2 and len(state.model_requests) == 1
    assert state.queue.get(waiting.run_id).execution_count == 1
    assert queued_delivery_status(completed) == "pending"
    assert run_state_dimensions(completed)["delivery_status"] == "pending"

    # A late whole-run save and a replay of the old request cannot move admission back.
    waiting.add_event("run.observed", "late observer")
    state.repository.save(waiting)
    deduplicated = gateway.run_runtime_task(
        run_id=waiting.run_id,
        task="解释库存含义",
        system_prompt="回答问题",
        runtime_context=context,
        completion_mode="reply",
        start_queued=True,
    )
    assert deduplicated["deduplicated"] is True
    completed = state.repository.get(waiting.run_id)
    assert completed.metadata["runtime_current_request_key"] == answer_key
    assert queued_delivery_status(completed) == "pending"

    # Legacy multi-turn rows remain ambiguous even if both rendered outcomes match.
    legacy = copy.deepcopy(completed)
    legacy.metadata.pop("runtime_current_request_key")
    assert queued_delivery_status(legacy) != "delivered"
    original_result = legacy.metadata["runtime_requests"][original_queue["request_key"]]["result"]
    legacy.metadata["runtime_requests"][answer_key]["result"] = copy.deepcopy(original_result)
    legacy.final_output["xiaox_result"] = copy.deepcopy(original_result)
    assert queued_delivery_status(legacy) != "delivered"
    for key in (None, "missing-request", original_queue["request_key"]):
        invalid = copy.deepcopy(completed)
        invalid.metadata["runtime_current_request_key"] = key
        assert queued_delivery_status(invalid) != "delivered"
    admitted = copy.deepcopy(completed)
    admitted.metadata["runtime_requests"][answer_key]["state"] = "admitted"
    assert queued_delivery_status(admitted) != "delivered"

    with monkeypatch.context() as lost_ack:
        if lose_delivery_ack:
            lost_ack.setattr(
                queued_chat_delivery, "record_queued_chat_delivery", lambda *a, **k: None
            )
        saved = persist_chat_turn(
            waiting.user_id, "请按可售数量口径解释。", answer_context, runtime_chat_payload(result)
        )
    observed = state.repository.get(waiting.run_id)
    assert queued_delivery_status(observed) == ("pending" if lose_delivery_ack else "delivered")
    with state.actor.factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [row.id for row in rows] == ack["message_ids"] + saved["message_ids"]
        assert rows[1].content == "请确认库存解释采用哪个口径？"
        assert rows[3].content == result["output"]
    # The existing recovery path reads the exact digest; no second message is written.
    assert not reconcile_queued_chat_reply(
        answer_context, answer_context["turn_id"], waiting.run_id
    )
    delivered = state.repository.get(waiting.run_id)
    assert_only_delivery_changed(delivered, completed)
    assert queued_delivery_status(delivered) == "delivered"
    assert run_state_dimensions(delivered)["delivery_status"] == "delivered"
    receipt = delivery_receipt(delivered, answer_context["turn_id"])
    assert receipt["result_digest"] == canonical_digest(
        completed.metadata["runtime_requests"][answer_key]["result"]
    )
    assert receipt["message_ids"] == [saved["message_ids"][1]]
    assert delivery_receipt(delivered, context["turn_id"]) == original_delivery
    assert len(state.transports) == 2 and len(state.model_requests) == 1
    assert state.queue.get(waiting.run_id).execution_count == 1


def test_ordinary_save_cannot_inject_or_erase_current_request_identity():
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    repository = InMemoryAgentRunRepository()
    original = repository.save(AgentRun("owner", "original", status="running"))
    forged = copy.deepcopy(original)
    forged.metadata["runtime_current_request_key"] = "unadmitted"
    saved = repository.save(forged)
    assert "runtime_current_request_key" not in saved.metadata
    admitted = copy.deepcopy(saved)
    admitted.metadata["runtime_current_request_key"] = "admitted"
    assert repository.save_if_unchanged(admitted, saved)
    assert repository.save(original).metadata["runtime_current_request_key"] == "admitted"
