"""Retired response-cache contracts at the active, durable chat-turn boundary.

Replies are replayed by owned turn identity, never by lower-casing user input.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.application.ai_chat import dialogue_memory as memory
from tests.fixtures.backend_ci_isolation import dialogue_db as dialogue_db


@pytest.fixture
def turn_context(monkeypatch, tmp_path: Path, dialogue_db):
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path))
    return {
        "local_user_id": 1,
        "tenant_id": 1,
        "mod_id": "erp",
        "conversation_id": "cache-contract",
        "turn_id": "original-turn",
    }


def _complete(context, message=" Hello "):
    assert memory.prepare_chat_turn(message, context) is None
    payload = {
        "success": True,
        "response": "original answer",
        "run_id": "original-run",
        "execution_state": "completed",
        "data": {"action": "runtime_reply"},
    }
    memory.settle_chat_turn(message, context, payload, "completed")
    return payload


def test_identical_owned_turn_replays_original_receipt(turn_context):
    payload = _complete(turn_context)
    replay = memory.prepare_chat_turn(" Hello ", dict(turn_context))
    assert replay == {**payload, "data": {**payload["data"], "status": "completed", "replay": True}}
    assert memory.turn_status(memory.conversation_key(turn_context), "original-turn") == "completed"


@pytest.mark.parametrize("changed_message", ["Hello", " hello ", "Hello "])
def test_case_or_whitespace_change_cannot_reuse_another_inputs_receipt(
    turn_context, changed_message
):
    _complete(turn_context)
    conflict = memory.prepare_chat_turn(changed_message, dict(turn_context))
    assert conflict["error_code"] == "TURN_INPUT_CONFLICT"
    assert conflict["success"] is False
    assert conflict["response"] != "original answer"
    assert memory.prepare_chat_turn(" Hello ", dict(turn_context))["run_id"] == "original-run"


def test_same_text_in_a_new_turn_requires_new_execution(turn_context):
    _complete(turn_context)
    new_turn = {**turn_context, "turn_id": "new-turn"}
    assert memory.prepare_chat_turn(" Hello ", new_turn) is None
    assert memory.turn_status(memory.conversation_key(new_turn), "new-turn") == "processing"
    memory.settle_chat_turn(" Hello ", new_turn, {"response": "fresh answer"}, "completed")
    assert memory.prepare_chat_turn(" Hello ", turn_context)["response"] == "original answer"
    assert memory.prepare_chat_turn(" Hello ", new_turn)["response"] == "fresh answer"


@pytest.mark.parametrize(
    "changed",
    [{"local_user_id": 2}, {"tenant_id": 2}, {"mod_id": "other"}, {"conversation_id": "other"}],
)
def test_other_context_cannot_replay_original_turn(turn_context, changed):
    _complete(turn_context)
    other = {**turn_context, **changed}
    assert memory.conversation_key(other) != memory.conversation_key(turn_context)
    if "local_user_id" in changed:
        # Reusing another owner's session is rejected by the SQL ownership check.
        with pytest.raises(PermissionError, match="belongs to another user"):
            memory.prepare_chat_turn(" Hello ", other)
    else:
        assert memory.prepare_chat_turn(" Hello ", other) is None
        memory.settle_chat_turn(" Hello ", other, {"response": "separate answer"}, "completed")
        assert memory.prepare_chat_turn(" Hello ", other)["response"] == "separate answer"
    assert memory.prepare_chat_turn(" Hello ", turn_context)["response"] == "original answer"
