"""Replacement contract for the retired conversation API."""

from unittest.mock import MagicMock


def test_conversation_api_uses_shared_runtime_receipt(monkeypatch):
    from app.application.agent_runtime import chat, gateway

    context = {
        "local_user_id": 17,
        "tenant_id": "owner-tenant",
        "mod_id": "employee-mod",
        "session_id": "original-conversation",
        "turn_id": "original-turn",
        "agent_runtime_run_id": "original-run",
        "_chat_history_messages": [{"role": "user", "content": "original-context"}],
    }
    runtime = MagicMock(
        return_value={
            "ok": True,
            "execution_state": "completed",
            "run_id": "original-run",
            "output": "原任务回执",
            "pending_approval": False,
            "reconciliation_required": False,
        }
    )
    monkeypatch.setattr(gateway, "run_runtime_task", runtime)

    result = chat._run_runtime_chat(
        user_id="conversation-scope",
        message="继续原任务",
        context=context,
        file_context={},
    )

    runtime.assert_called_once()
    request = runtime.call_args.kwargs
    assert request["runtime_context"] is context
    assert request["history"] is context["_chat_history_messages"]
    assert request["run_id"] == "original-run"
    assert request["start_queued"] is False
    assert result["run_id"] == "original-run"
    assert result["execution_state"] == "completed"
    assert result["success"] is True
