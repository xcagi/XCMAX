"""A settled admission failure must return control to the original decision thread."""

import pytest

from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from app.infrastructure.xiaox.receipt_projection import resume_ready_xiaox_runs
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_tool_execution_deadline import (
    isolated_circuit_state as isolated_circuit_state,
)
from tests.test_routes.test_xiaox_receipt_projection import receipt_task as receipt_task


@pytest.mark.parametrize(
    ("receipt_task", "unbound_marker"),
    [
        pytest.param({"queued_parent": False}, False, id="first-background-admission"),
        pytest.param({"queued_parent": True}, False, id="existing-background-admission"),
        pytest.param({"queued_parent": False}, True, id="unbound-effect-stays-blocked"),
        pytest.param(
            {"queued_parent": True}, True, id="queued-parent-unbound-effect-stays-blocked"
        ),
    ],
    indirect=["receipt_task"],
)
def test_approved_no_effect_failure_wakes_original_decision_thread(
    receipt_task, monkeypatch, unbound_marker
):
    from app.application.agent_orchestrator import tool_executor
    from app.application.agent_orchestrator.task_dispatcher import note_open_effect
    from app.domain.task_lifecycle.control import SessionBook

    state = receipt_task
    original_parent_queue = state.queue.get(state.parent_id)
    guard = tool_executor._validate_local_mutation_input

    def reject(tool, action, params):
        if (tool, action) == ("customers", "create"):
            if unbound_marker:
                note_open_effect(state.child_id, "unbound-effect")
            return {"success": False, "error_code": "tool_unavailable", "message": "Safe rejection"}
        return guard(tool, action, params)

    with monkeypatch.context() as injection:
        injection.setattr(tool_executor, "_validate_local_mutation_input", reject)
        state.complete_child()
    child = state.repository.get(state.child_id)
    assert child.status == "failed"
    assert execution_result_proven_not_executed(child.steps[0].output)
    assert state.effect_count() == 0
    [row] = state.store.receipt_snapshot(state.parent_id)
    assert row["receipt"]["status"] == "failed"
    assert row["receipt"]["reconciliation_required"] is False
    if unbound_marker:

        def effects():
            with state.repository.transaction(read_only=True) as db:
                return SessionBook(db).get("agent", str(state.actor.tenant_id), state.child_id)[
                    "effects"
                ]

        original_effects = effects()
        assert set(original_effects) == {child.steps[0].step_id, "unbound-effect"}
        assert resume_ready_xiaox_runs(repository=state.repository) == 0
        assert effects() == original_effects
        parent_queue = state.queue.get(state.parent_id)
        assert (
            parent_queue is None
            if original_parent_queue is None
            else (parent_queue.state == original_parent_queue.state)
        )
        assert state.effect_count() == 0 and state.resume_count == 0
        return
    assert resume_ready_xiaox_runs(repository=state.repository) == 1
    assert resume_ready_xiaox_runs(repository=state.repository) == 0
    assert state.queue.get(state.parent_id).state == "queued"
    parent = state.repository.get(state.parent_id)
    assert parent.metadata["xiaox_runtime"]["thread_id"] == "original-thread"
    assert len(parent.metadata["runtime_requests"]) == 1
    assert state.effect_count() == 0 and state.resume_count == 0
