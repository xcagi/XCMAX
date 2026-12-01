"""Replacement non-blocking contract for retired conversation intent handling."""

from unittest.mock import MagicMock


def test_waiting_approval_reuses_original_run_without_new_queue(monkeypatch):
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
            "execution_state": "waiting_approval",
            "run_id": "original-run",
            "output": "等待原审批",
            "pending_approval": True,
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
    assert request["run_id"] == "original-run"
    assert request["answer_to_waiting_input"] is True
    assert request["start_queued"] is False
    assert result["execution_state"] == "waiting_approval"
    assert result["success"] is False
