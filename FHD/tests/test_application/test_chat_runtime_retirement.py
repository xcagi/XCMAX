"""Retired chat decision paths cannot return beside the shared execution kernel."""

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest


def test_production_cannot_import_retired_conversation_engines():
    root = Path(__file__).resolve().parents[2]
    retired = {
        "app.domain.shared_services.conversation." + name
        for name in ("api", "api_llm", "intent", "handlers")
    } | {"app.application.ai_chat.conversation_llm"}
    for module in retired:
        assert not root.joinpath(*module.split(".")).with_suffix(".py").exists()
    violations = []
    for path in (root / "app").rglob("*.py"):
        package = ".".join(path.relative_to(root).parts[:-1])
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                prefix = (
                    package.split(".")[: 1 - node.level] if node.level > 1 else package.split(".")
                )
                base = (
                    ".".join([*prefix, node.module or ""]).rstrip(".")
                    if node.level
                    else node.module or ""
                )
                imports = [base, *(base + "." + alias.name for alias in node.names)]
            else:
                continue
            if retired.intersection(imports):
                violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, violations


@pytest.mark.parametrize("state", ["completed", "waiting_approval", "unknown", "blocked"])
def test_chat_surface_delegates_once_and_preserves_original_runtime_receipt(monkeypatch, state):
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
            "ok": state == "completed",
            "execution_state": state,
            "run_id": "original-run",
            "output": "原任务回执",
            "pending_approval": state == "waiting_approval",
            "reconciliation_required": state == "unknown",
        }
    )
    monkeypatch.setattr(gateway, "run_runtime_task", runtime)
    result = chat._run_runtime_chat(
        user_id="conversation-scope", message="继续原任务", context=context, file_context={}
    )
    runtime.assert_called_once()
    request = runtime.call_args.kwargs
    assert request["runtime_context"] is context
    assert request["history"] is context["_chat_history_messages"]
    assert request["run_id"] == "original-run"
    assert request["answer_to_waiting_input"] is True
    assert request["start_queued"] is False
    assert result["run_id"] == "original-run"
    assert result["execution_state"] == state
    assert result["success"] is (state == "completed")
