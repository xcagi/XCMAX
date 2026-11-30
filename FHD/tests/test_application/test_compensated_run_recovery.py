"""A compensated effect cannot remain a completed prerequisite on retry."""

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_lifecycle import (
    requires_retry_reconciliation,
    safe_continuation_error,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository


@pytest.mark.parametrize("entry,status", [("retry_run", "failed"), ("resume_run", "paused")])
@pytest.mark.parametrize(
    "metadata",
    [
        {"compensated_node_ids": ["created"]},
        {"compensation_results": [{"node_id": "created", "success": False, "outcome": "unknown"}]},
        {"compensation_failure": {"outcome": "unknown", "recovery_action": "reconcile"}},
    ],
)
def test_compensated_prerequisite_stops_existing_recovery_entry(
    entry, status, metadata, monkeypatch
):
    repository = InMemoryAgentRunRepository()
    run = AgentRun(
        user_id="7",
        message="finish a partially compensated task",
        status=status,
        error="original failure",
        steps=[
            AgentStep(
                node_id="created",
                tool_id="products",
                action="create",
                status="completed",
                output={"success": True},
            )
        ],
        metadata=metadata,
    )
    repository.save(run)
    orchestrator = AgentOrchestrator(repository=repository)
    dispatched = []
    monkeypatch.setattr(
        orchestrator, "_execute_with_durable_lease", lambda *a, **k: dispatched.append(a)
    )

    with pytest.raises(ValueError, match="不能恢复执行"):
        getattr(orchestrator, entry)(run.run_id, requested_by="7")

    restored = repository.get(run.run_id)
    assert restored.status == status and restored.error == "original failure"
    assert restored.metadata == metadata
    assert "不能" in safe_continuation_error(restored)
    assert dispatched == []


@pytest.mark.parametrize("action", ["wait_approval", "wait_authorization", "stop"])
def test_unstarted_compensation_does_not_fence_ordinary_recovery(action):
    run = AgentRun(
        user_id="7",
        message="retry an original read after undo was not admitted",
        status="failed",
        metadata={
            "compensation_results": [
                {
                    "node_id": "created",
                    "success": False,
                    "outcome": "not_started",
                    "recovery_action": action,
                    "retryable": False,
                    "reconciliation_required": False,
                }
            ]
        },
    )
    assert requires_retry_reconciliation(run) is False
