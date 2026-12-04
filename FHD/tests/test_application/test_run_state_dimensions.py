"""Phase failures preserve original effects, approvals and independent evidence."""

from __future__ import annotations

import copy

import pytest

from app.application.agent_orchestrator.result_verification import verify_step_result
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.agent_runtime.chat import runtime_chat_payload
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_evidence_snapshot,
)
from app.domain.task_lifecycle.agent_runtime_results import withhold_runtime_output
from app.domain.task_lifecycle.results import STATE_DIMENSION_PROTOCOL, execution_result_states
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.goal_verification_task import _review
from tests.fixtures.goal_verification_task import review_task as review_task
from tests.fixtures.result_verification import _adapter, _passed, _receipt


@pytest.mark.parametrize("verdict", ["failed", "inconclusive"])
def test_failed_or_unavailable_readback_cannot_rewrite_original_execution(monkeypatch, verdict):
    run, step, call, context = _receipt()
    report = _passed()
    report.update(status=verdict, code="independent_readback_failed")
    report["checks"][0]["status"] = "failed" if verdict == "failed" else "unavailable"
    _adapter(monkeypatch, lambda **_: report)
    original = copy.deepcopy(call.output)
    verify_step_result(run=run, step=step, call=call, context=context)
    run.status = "blocked"
    phases = run_state_dimensions(run)
    assert phases["execution_status"] == "completed"
    assert phases["verification_status"] == verdict
    assert phases["delivery_status"] == "withheld"
    assert call.output == original


def test_model_metering_unknown_does_not_change_settled_tool_execution(monkeypatch):
    run, step, call, context = _receipt()
    _adapter(monkeypatch, lambda **_: _passed())
    verify_step_result(run=run, step=step, call=call, context=context)
    run.metadata["xiaox_runtime"] = {"model_requests": {"original": {"state": "unknown"}}}
    run.metadata["non_retryable"] = True
    run.status = "blocked"
    phases = run_state_dimensions(run)
    assert phases["execution_status"] == "completed"
    assert phases["verification_status"] == "passed"
    assert phases["delivery_status"] == "withheld"
    assert run.metadata["non_retryable"] is True


def test_original_unknown_write_cannot_become_a_confirmed_execution(monkeypatch):
    run, step, call, context = _receipt(output={"success": True, "outcome": "unknown"})
    _adapter(monkeypatch, lambda **_: _passed())
    verify_step_result(run=run, step=step, call=call, context=context)
    phases = run_state_dimensions(run)
    assert phases["execution_status"] == "unknown"
    assert phases["delivery_status"] != "delivered"


@pytest.mark.parametrize("decision", ["rejected", "expired"])
def test_approval_rejection_or_expiry_is_not_a_tool_execution_failure(decision):
    step = AgentStep("write", "customers", "create", status="failed", risk="high")
    run = AgentRun("owner", "original approval", status="failed", steps=[step])
    run.metadata["approval_decision"] = {"decision": decision, "step_id": step.step_id}
    phases = run_state_dimensions(run)
    assert phases["approval_status"] == decision
    assert phases["execution_status"] == "not_started"
    assert phases["verification_status"] == "not_started"


def test_approved_parameters_cannot_cover_a_different_action():
    step = AgentStep("write", "customers", "create", params={"name": "original"})
    run = AgentRun("owner", "approval", steps=[step])
    run.metadata["approval_receipt"] = {
        "step_id": step.step_id,
        "tool_id": step.tool_id,
        "action": step.action,
        "params_sha256": canonical_digest(step.params),
    }
    assert run_state_dimensions(run)["approval_status"] == "approved"
    step.params["name"] = "different"
    assert run_state_dimensions(run)["approval_status"] == "unknown"


@pytest.mark.parametrize("expired", [False, True])
def test_current_child_approval_phase_precedes_legacy_wait_flag(expired):
    step = AgentStep(
        "wait",
        "customers" if expired else "clarify",
        "create" if expired else "ask",
        status="waiting_user",
        risk="high" if expired else "low",
    )
    child = AgentRun("owner", "original wait", status="waiting_user", steps=[step])
    if expired:
        child.metadata["approval_timeout"] = {"auto_approved": False, "task_id": child.run_id}
    parent = AgentRun("owner", "parent wait", status="waiting_user")
    parent.metadata["xiaox_runtime"] = {
        "calls": {
            "original": {
                "receipt": {
                    "status": "waiting_user",
                    "pending_approval": True,
                    "state_dimensions": run_state_dimensions(child),
                }
            }
        }
    }
    assert run_state_dimensions(parent)["approval_status"] == (
        "expired" if expired else "not_required"
    )


@pytest.mark.parametrize(
    "cancelled,fatal,expected",
    [(False, None, "pending"), (False, "verifier_failed", "blocked"), (True, None, "cancelled")],
)
def test_verifier_interruptions_only_change_the_verification_dimension(
    review_task, cancelled, fatal, expected
):
    from app.application.agent_runtime.goal_verification_task import interrupted_verification

    state = review_task

    def interrupt(run, metadata):
        interrupted_verification(run, metadata, cancelled=cancelled, fatal_error_code=fatal)

    run = state.store.update(state.run_id, interrupt).run
    phases = run_state_dimensions(run)
    assert phases["execution_status"] == "completed"
    assert phases["verification_status"] == expected
    assert phases["delivery_status"] == "withheld"


def test_late_whole_run_save_cannot_erase_a_completed_original_review(review_task):
    from app.application.agent_runtime.goal_verification_task import finish_verification

    state = review_task
    stale = state.repository.get(state.run_id)
    finish_verification(
        state.store,
        state.run_id,
        job_id=state.job["job_id"],
        generation=state.generation,
        review=_review(state),
    )
    assert (
        run_state_dimensions(state.repository.get(state.run_id))["verification_status"] == "passed"
    )
    stale.add_event("run.observed", "late observer")
    state.repository.save(stale)
    restored = state.repository.get(state.run_id)
    assert run_state_dimensions(restored)["execution_status"] == "completed"
    assert run_state_dimensions(restored)["verification_status"] == "passed"


def test_late_ordinary_snapshot_keeps_other_phase_facts():
    repo = InMemoryAgentRunRepository()
    original = repo.save(AgentRun("owner", "original", status="running"))
    stale = copy.deepcopy(original)
    updated = copy.deepcopy(original)
    updated.metadata["delivery_receipts"] = {
        "turn": {
            "state": "delivered",
            "result_digest": "same-result",
            "message_ids": [1, 2],
        }
    }
    updated.metadata["runtime_goal_verification_task"] = {
        "state": "verified",
        "input_digest": "input",
    }
    assert repo.save_if_unchanged(updated, original)
    stale.add_event("run.observed", "late event")
    saved = repo.save(stale)
    assert saved.metadata["delivery_receipts"] == updated.metadata["delivery_receipts"]
    assert (
        saved.metadata["runtime_goal_verification_task"]
        == updated.metadata["runtime_goal_verification_task"]
    )


def test_chat_forwards_phases_without_reclassifying_the_lifecycle_result():
    from app.application.agent_orchestrator.trace_payloads import _payload_status

    phases = {
        "state_protocol": STATE_DIMENSION_PROTOCOL,
        "execution_status": "completed",
        "approval_status": "not_required",
        "verification_status": "blocked",
        "delivery_status": "withheld",
    }
    result = {
        "ok": False,
        "run_id": "original",
        "execution_state": "blocked",
        "output": "核验待恢复",
        "state_dimensions": phases,
    }
    payload = runtime_chat_payload(result)
    for field, value in phases.items():
        if field != "state_protocol":
            assert (
                payload["state_dimensions"][field]
                == payload["data"]["state_dimensions"][field]
                == value
            )
    assert _payload_status(payload) == "blocked"
    assert _payload_status(runtime_chat_payload({"execution_state": "queued"})) == "queued"
    assert execution_result_states({"execution_status": "unknown"}) == {"unknown"}
    assert execution_result_states({"status": "completed", "state_dimensions": phases}) == {
        "completed"
    }
    assert "unknown" in execution_result_states(
        {
            "success": True,
            "status": "completed",
            "execution_status": "unknown",
            "state_protocol": STATE_DIMENSION_PROTOCOL,
        }
    )


def test_withholding_a_response_preserves_executor_and_verifier_facts():
    result = {
        "state_dimensions": {
            "execution_status": "completed",
            "verification_status": "passed",
            "delivery_status": "ready",
        }
    }
    withhold_runtime_output(result, status="blocked", error="delivery unavailable")
    assert result["state_dimensions"]["execution_status"] == "completed"
    assert result["state_dimensions"]["verification_status"] == "passed"
    assert result["state_dimensions"]["delivery_status"] == "withheld"


def test_a_prior_review_checkpoint_does_not_hide_running_compensation():
    run = AgentRun(
        "owner",
        "repair",
        status="running",
        metadata={
            "xiaox_runtime": {
                "coordinator_active": True,
                "active_phase": "execution",
                "runtime_status": "running",
            },
            "runtime_goal_verification_task": {"input_digest": "prior", "state": "needs_work"},
        },
    )
    phases = run_state_dimensions(run)
    assert phases["execution_status"] == "running"
    assert phases["verification_status"] == "failed"


def test_delivery_projection_does_not_rewrite_the_goal_evidence_digest(review_task):
    from tests.test_application.test_xiaox_runtime import receipt

    state = review_task
    contract = state.store.get(state.run_id).run.metadata["runtime_goal_contract"]
    row = receipt()
    before = goal_evidence_snapshot(contract, [row], "original")
    row["receipt"]["state_dimensions"] = {"delivery_status": "delivered"}
    assert goal_evidence_snapshot(contract, [row], "original") == before
    row["receipt"]["status"] = "unknown"
    assert goal_evidence_snapshot(contract, [row], "original")["digest"] != before["digest"]
