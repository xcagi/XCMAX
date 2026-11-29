"""Independent approval facts after a previous step already executed."""

import copy

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_agent_tool_acceptance_effects import (
    _approved_write,
    _ctx,
    _plan,
    _read_node,
    _rows,
    _write_node,
)
from tests.test_application.test_agent_tool_acceptance_effects import (
    _isolated_claims as _isolated_claims,
)
from tests.test_application.test_agent_tool_acceptance_effects import (
    business as business,
)


@pytest.mark.parametrize("decision", ["reject", "timeout"])
def test_later_approval_cannot_complete_an_unexecuted_part(business, local_tools, decision):
    actor, _other, repo, factory = business
    orchestrator = AgentOrchestrator(repository=repo)
    created = _approved_write(
        orchestrator, actor, "create", {"customer_name": "PARTIAL"}, task_id="partial"
    )
    assert created.status == "completed"
    waiting = orchestrator.start_run_from_plan(
        user_id=str(actor.user_id),
        message="读取后删除",
        plan=_plan(
            [
                _read_node("done", "PARTIAL"),
                _write_node("later", "delete", {"id": _rows(factory, 421)[0][0]}),
            ],
            "partial-approval",
        ),
        runtime_context=_ctx(actor, task_id="partial-approval"),
    )
    original_calls = copy.deepcopy([call.to_dict() for call in waiting.tool_calls])
    assert len(original_calls) == 1 and waiting.steps[-1].status == "waiting_user"
    if decision == "reject":
        settled = orchestrator.reject_waiting_step(
            waiting.run_id, rejector=str(actor.user_id), reason="keep original customer"
        )
    else:
        settled = orchestrator.note_approval_timeout(waiting.run_id)
    payload = settled.to_dict()
    assert payload["execution_status"] == "partial"
    assert payload["approval_status"] == ("rejected" if decision == "reject" else "expired")
    assert [call.to_dict() for call in settled.tool_calls] == original_calls
    assert [item[1] for item in _rows(factory, 421)] == ["PARTIAL"]
