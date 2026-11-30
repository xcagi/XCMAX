"""Replacement actions retain the original native admission boundaries."""

from __future__ import annotations

import copy

import pytest

from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY
from app.domain.workbook_write_contract import WORKBOOK_READER
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.tools import NativeActionAdmission
from tests.fixtures.xiaox_workbook_runtime import workbook_runtime as workbook_runtime
from tests.test_application.test_xiaox_screen_actions import (
    dynamic_screen as dynamic_screen,
)
from tests.test_application.test_xiaox_screen_actions import screen_bridge as screen_bridge
from tests.test_application.test_xiaox_screen_actions import sessions as sessions
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup
from tests.test_application.test_xiaox_tools import trusted_actor as trusted_actor


def _admit(state, tool_id, action, params, *, dependencies=()):
    description = state.bridge.invoke(
        state.grant.mcp_token,
        "capability_describe",
        {"tool_id": tool_id, "action": action},
    )["capability"]
    with state.store.scope(state.grant.mcp_token, "mcp") as binding:
        return state.bridge.preflight_action(
            binding,
            {
                "tool_id": tool_id,
                "action": action,
                "params": params,
                "schema_digest": description["schema_digest"],
            },
            for_revision=True,
            allow_references_from=set(dependencies),
        )


def _unclaimed(state):
    run_id = state.run.run_id if hasattr(state, "run") else state.parent.run_id
    assert state.store.get(run_id).metadata["calls"] == {}
    assert len(state.store.repository.list_recent()) == 1


def test_replacement_write_cannot_escape_reply_completion_mode(bridge_setup):
    state = bridge_setup
    parent = state.store.repository.get(state.run.run_id)
    parent.metadata["runtime_completion_mode"] = "reply"
    state.store.repository.save(parent)

    with pytest.raises(XiaoxBindingError) as error:
        _admit(state, "customers", "create", {"unit_name": "proposed write"})
    assert error.value.code == "goal_mismatch"
    _unclaimed(state)


def test_replacement_write_cannot_escape_plan_mode(bridge_setup):
    state = bridge_setup
    parent = state.store.repository.get(state.run.run_id)
    parent.metadata["runtime_context"][CONTEXT_KEY] = "plan"
    state.store.repository.save(parent)

    denied = _admit(state, "customers", "create", {"unit_name": "proposed write"})
    assert denied["error_code"] == "execution_mode_plan_blocked"
    assert denied["verified"] is False and denied["status"] == "not_started"
    admitted = _admit(state, "customers", "query", {})
    assert isinstance(admitted, NativeActionAdmission) and admitted.safe_read
    _unclaimed(state)


def test_replacement_action_rechecks_original_employee_gate(bridge_setup):
    state = bridge_setup
    checked = []

    def reject(tool, action, params):
        checked.append((tool, action, params))
        return {"ok": False, "reason": "original workspace revoked this action"}

    state.bridge.gate = reject
    with pytest.raises(XiaoxBindingError) as error:
        _admit(state, "customers", "query", {})
    assert error.value.code == "gate_denied"
    assert checked == [("customers", "query", {})]
    _unclaimed(state)


def test_declared_input_reference_does_not_waive_other_parameter_validation(bridge_setup):
    state = bridge_setup
    params = {"keyword": "{{source.data.name}}"}
    undeclared = _admit(state, "customers", "query", params)
    assert undeclared["error_code"] == "schema_validation_failed"
    admitted = _admit(state, "customers", "query", params, dependencies={"source"})
    assert isinstance(admitted, NativeActionAdmission)
    assert admitted.params == params and admitted.params is not params
    invalid = _admit(
        state, "customers", "query", {**params, "customer_id": {}}, dependencies={"source"}
    )
    assert invalid["error_code"] == "schema_validation_failed"
    _unclaimed(state)


def test_replacement_screen_write_requires_same_session_postcondition(dynamic_screen):
    state = dynamic_screen
    params = {"session_id": "owned", "selector": "#name", "text": "proposed value"}
    denied = _admit(state, "aiopen", "ui_type", params)
    assert denied["error_code"] == "verification_required"
    assert not state.screen.own.sent and not state.screen.foreign.sent
    _unclaimed(state)


def test_replacement_workbook_writer_cannot_bypass_original_data_review(workbook_runtime):
    state = workbook_runtime
    denied = _admit(state, "employee", "execute", state.params)
    assert denied["error_code"] == "revision_workbook_review_required"
    assert state.workspace_copy.read_bytes() == state.original
    _unclaimed(state)


def test_replacement_cannot_hide_workbook_writer_behind_dynamic_employee(workbook_runtime):
    state = workbook_runtime
    params = copy.deepcopy(state.params)
    params["employee_id"] = "{{discovery.data.employee_id}}"
    denied = _admit(state, "employee", "execute", params, dependencies={"discovery"})
    assert denied["error_code"] == "revision_employee_identity_required"
    assert state.workspace_copy.read_bytes() == state.original
    _unclaimed(state)


def test_signed_workbook_reader_keeps_existing_native_isolation(workbook_runtime):
    state = workbook_runtime
    params = {
        "employee_id": WORKBOOK_READER,
        "task": "读取原工作簿",
        "input": {"upload_id": state.upload["upload_id"]},
    }
    admitted = _admit(state, "employee", "execute", params)
    assert isinstance(admitted, NativeActionAdmission)
    assert admitted.safe_read and admitted.isolated_artifact
    assert admitted.review_context == {} and admitted.approval_preview == ""
    assert state.workspace_copy.read_bytes() == state.original
    _unclaimed(state)
