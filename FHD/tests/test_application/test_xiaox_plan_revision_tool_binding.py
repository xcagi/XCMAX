"""Revised heterogeneous actions retain their independently frozen ToolSpec bindings."""

from copy import deepcopy

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def test_cross_tool_revision_reaches_new_registered_tool(bridge_setup, monkeypatch):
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
    setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    result = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    assert result.status == "completed", [
        (s.node_id, s.status, s.output.get("error_code"), s.error) for s in result.steps
    ]
    assert dispatched == ["unavailable", "lookup", "refine"]


def test_initial_scoped_tool_keeps_its_authorized_schema_binding(bridge_setup, monkeypatch):
    setup = bridge_setup
    dispatched = []

    def dispatch(tool, action, params):
        dispatched.append((tool, action, params["entity"]))
        return {"success": True, "data": [{"unit_name": "existing-customer"}]}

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
            "params": {"entity": "customers"},
            "schema_digest": described["schema_digest"],
        },
    )
    assert result["status"] == "completed", result.get("message")
    assert dispatched == [("business_db", "read", "customers")]
