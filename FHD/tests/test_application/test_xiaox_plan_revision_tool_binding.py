"""Revised heterogeneous actions retain their independently frozen ToolSpec bindings."""

from copy import deepcopy

import pytest

from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup
from tests.test_application.test_xiaox_tools import official_customers_output


def test_cross_tool_revision_cannot_expand_frozen_child_scope(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    described = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "business_db", "action": "read"}
    )["capability"]
    args["revision"]["nodes"][0].update(
        tool_id="business_db",
        action="read",
        params={"entity": "customers", "keyword": "lookup"},
        risk=described["risk"],
        idempotent=described["idempotent"],
    )
    args["revision"]["contracts"]["lookup"]["output_schema"] = deepcopy(described["output_schema"])
    args["schema_digests"]["lookup"] = described["schema_digest"]
    with pytest.raises(XiaoxBindingError) as error:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert error.value.code == "subtask_action_denied"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and not notifications


def test_initial_scoped_tool_keeps_its_authorized_schema_binding(bridge_setup, monkeypatch):
    setup = bridge_setup
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append((tool, action, params["entity"]))
        return official_customers_output(setup.actor, params["keyword"])

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    described = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "business_db", "action": "read"}
    )["capability"]
    result = setup.bridge.invoke(
        setup.grant.mcp_token,
        "execute_action",
        {
            "tool_id": "business_db",
            "action": "read",
            "call_id": "original-scoped-query",
            "params": {"entity": "customers", "keyword": "lookup"},
            "schema_digest": described["schema_digest"],
        },
    )
    assert result["status"] == "completed", result.get("message")
    assert dispatched == [("business_db", "read", "customers")]
