"""Replacement contract for retired conversation intent handling."""

from unittest.mock import MagicMock


def test_unknown_runtime_result_is_not_promoted_to_success(monkeypatch):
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
            "ok": False,
            "execution_state": "unknown",
            "run_id": "original-run",
            "output": "结果待对账",
            "pending_approval": False,
            "reconciliation_required": True,
        }
    )
    monkeypatch.setattr(gateway, "run_runtime_task", runtime)

    result = chat._run_runtime_chat(
        user_id="conversation-scope",
        message="核对原任务",
        context=context,
        file_context={},
    )

    runtime.assert_called_once()
    assert result["run_id"] == "original-run"
    assert result["execution_state"] == "unknown"
    assert result["success"] is False
