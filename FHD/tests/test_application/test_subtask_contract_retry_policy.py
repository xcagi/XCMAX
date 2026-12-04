"""First delegation keeps the original parent's no-replay policy and effect fences."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import ToolCall
from app.db.models.agent import AgentRunRecord
from app.domain.task_lifecycle.control import SessionBook
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError
from tests.test_application.test_subtask_contract_admission import (
    CONTRACT_KEY,
    _counts,
    _parent,
    _start,
)
from tests.test_application.test_subtask_contract_admission import (
    admission_env as admission_env,
)
from tests.test_application.test_subtask_contract_admission import (
    trusted_actor as trusted_actor,
)


def _no_replay_parent(env):
    parent = _parent(env)
    parent.status = "running"
    parent.metadata["non_retryable"] = True
    parent.metadata["admin_employee_receipt_deadline"] = (
        datetime.now(UTC) + timedelta(minutes=5)
    ).isoformat()
    return env.repository.save(parent)


def test_first_delegation_preserves_parent_no_replay_policy(admission_env):
    env = admission_env
    parent = _no_replay_parent(env)
    assert requires_retry_reconciliation(parent)
    child = _start(env, "first-delegation", parent=parent)
    replay = _start(env, "first-delegation", parent=parent)
    current = env.repository.get(parent.run_id)
    assert child.run_id == replay.run_id
    assert _counts(env) == (2, 2)
    assert child.metadata[CONTRACT_KEY]["parent_run_id"] == parent.run_id
    assert (
        current.metadata["child_results"][child.run_id]["contract_digest"]
        == (child.metadata[CONTRACT_KEY]["digest"])
    )
    assert current.metadata["non_retryable"] is True
    assert requires_retry_reconciliation(current)
    assert not env.invocations


@pytest.mark.parametrize(
    "damage",
    [
        "manual_recovery",
        "parent_unknown",
        "step_unknown",
        "call_unknown",
        "model_unknown",
        "model_reserved",
        "session_effect",
        "compensation",
        "terminal",
        "trace",
        "expired_deadline",
        "invalid_deadline",
        "naive_deadline",
    ],
)
def test_no_replay_parent_cannot_hide_unsettled_original_effects(admission_env, damage):
    env = admission_env
    parent = _no_replay_parent(env)
    unknown = {"execution": {"outcome": "unknown", "committed": False}}
    if damage == "manual_recovery":
        parent.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    elif damage == "parent_unknown":
        parent.final_output = unknown
    elif damage == "step_unknown":
        parent.steps[0].output = unknown
    elif damage == "call_unknown":
        step = parent.steps[0]
        parent.tool_calls.append(
            ToolCall(step.step_id, step.node_id, step.tool_id, step.action, output=unknown)
        )
    elif damage == "model_unknown":
        parent.metadata["xiaox_runtime"] = {"model_reconciliation_required": True}
    elif damage == "model_reserved":
        parent.metadata["codex_runtime"] = {"model_requests": {"original": {"state": "reserved"}}}
    elif damage == "compensation":
        parent.metadata["compensated_node_ids"] = [parent.steps[0].node_id]
    elif damage == "terminal":
        parent.status = "completed"
    elif damage == "trace":
        parent.metadata["trace_mode"] = "legacy_planner_run"
    elif damage == "expired_deadline":
        parent.metadata["admin_employee_receipt_deadline"] = (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat()
    elif damage == "invalid_deadline":
        parent.metadata["admin_employee_receipt_deadline"] = "invalid"
    elif damage == "naive_deadline":
        parent.metadata["admin_employee_receipt_deadline"] = "2999-01-01T00:00:00"
    # Fault injection follows a legal original admission. It must not rely on
    # the normal repository accepting a forged completion or native binding.
    with env.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, parent.run_id)
        row.status = parent.status
        row.payload_json = json.dumps(parent.to_dict())
        if damage == "session_effect":
            SessionBook(db).put("agent", "7", parent.run_id, {"effects": ["original-effect"]})
    original = env.repository.get(parent.run_id).to_dict()
    with pytest.raises(SubtaskContractError, match="父任务存在未知业务效果"):
        _start(env, "blocked-delegation", parent=parent)
    assert _counts(env) == (1, 1)
    assert env.repository.get(parent.run_id).to_dict() == original
    assert not env.invocations
