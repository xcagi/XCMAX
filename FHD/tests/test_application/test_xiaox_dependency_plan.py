"""Native dependency guards with real SQL identity and synthetic read boundaries."""

import copy

import pytest
from jsonschema import Draft202012Validator

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import _bind_goal, _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def proposal(setup, *, binding=False):
    spec = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "query"}
    )["capability"]
    origin = {
        "kind": "explicit",
        "source_id": "request",
        "source_excerpt": setup.run.message,
        "rationale": "按当前目标先取得可信数据",
    }
    first = {
        "node_id": "first",
        "tool_id": "customers",
        "action": "query",
        "params": {"keyword": "source"},
        "approval_required": False,
        "schema_digest": spec["schema_digest"],
        "provenance": [origin],
    }
    second = {
        **first,
        "node_id": "second",
        "params": {"keyword": "second"},
        "depends_on": ["first"],
        "provenance": [
            {
                **origin,
                "kind": "data" if binding else "implicit",
                "upstream": "first",
                "rationale": "后续动作依赖准备工作真实完成",
            }
        ],
    }
    if binding:
        second["params"] = {}
        second["input_bindings"] = {
            "keyword": {
                "source": "first",
                "path": "/data/0/unit_name",
                "schema": {"type": "string"},
            }
        }
    return [first, second]


def execute(setup, call):
    return _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": call["node_id"],
            **{key: call[key] for key in ("tool_id", "action", "params", "schema_digest")},
        },
    )


def branch_proposal(setup):
    router, selected = proposal(setup)
    router.update(
        next="otherwise",
        branches=[{"target": "second", "condition": {"key": "available", "equals": True}}],
    )
    selected["depends_on"] = []  # The incoming control edge is already a prerequisite.
    spec = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "create"}
    )["capability"]
    otherwise = {
        **copy.deepcopy(selected),
        "node_id": "otherwise",
        "action": "create",
        "params": {"unit_name": "must-not-create"},
        "approval_required": True,
        "schema_digest": spec["schema_digest"],
    }
    joined = {
        **copy.deepcopy(selected),
        "node_id": "joined",
        "params": {"keyword": "joined"},
        "join": "any_success",
        "depends_on": ["second", "otherwise"],
        "provenance": [
            {**selected["provenance"][0], "upstream": source} for source in ("second", "otherwise")
        ],
    }
    return [joined, otherwise, router, selected]


def test_native_branches_use_original_receipts_and_skip_without_fabricating_actions(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    calls = branch_proposal(setup)
    by_id = {call["node_id"]: call for call in calls}
    dispatched = []

    def read_boundary(tool, action, params):
        dispatched.append((action, params["keyword"]))
        return {"success": True, "available": True, "data": []}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read_boundary
    )
    prepared = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert prepared["ready"] == ["first"]
    assert execute(setup, by_id["otherwise"])["dependency_state"] == "waiting"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    source = execute(setup, by_id["first"])
    assert source["verified"] is True
    frozen = setup.store.repository.get(source["run_id"]).to_dict()
    rejected = execute(setup, by_id["otherwise"])
    assert rejected["dependency_state"] == "skipped" and rejected["verified"] is False
    assert rejected["status"] == "not_started"
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"first"}

    # Reopen the original SQL ledger. Skips are recomputed, never read as receipts.
    setup.store = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory)
    )
    setup.bridge = XiaoxToolBridge(setup.store, setup.bridge.orchestrator)
    assert execute(setup, by_id["otherwise"])["dependency_state"] == "skipped"
    assert execute(setup, by_id["second"])["verified"] is True
    assert execute(setup, by_id["joined"])["verified"] is True
    assert dispatched == [("query", "source"), ("query", "second"), ("query", "joined")]
    assert setup.store.repository.get(source["run_id"]).to_dict() == frozen
    binding = setup.store.get(setup.run.run_id)
    assert set(binding.metadata["calls"]) == {"first", "second", "joined"}
    assert len(setup.store.repository.list_recent()) == 4
    events = [event for event in binding.run.events if event.event_type == "workflow.dependencies"]
    assert {row["node_id"]: row["status"] for row in events[-1].data["nodes"]} == {
        "first": "completed",
        "second": "completed",
        "otherwise": "skipped",
        "joined": "completed",
    }
    original = events[-1].data["control_evidence"]["otherwise"]["original_receipts"]["first"]
    assert original["child_run_id"] == source["run_id"] and original["output_version"]
    assert any(
        event.data.get("control_evidence", {}).get("second", {}).get("state") == "selected"
        for event in events
    )


@pytest.mark.parametrize("outcome", ["failed", "unknown", "unverified_after_skip"])
def test_native_route_never_infers_default_from_failed_or_unknown_source(
    bridge_setup, monkeypatch, outcome
):
    from app.application.agent_runtime.dependency_plan import dependency_plan_observations

    setup = bridge_setup
    calls = branch_proposal(setup)
    by_id = {call["node_id"]: call for call in calls}
    outputs = {
        "failed": {"success": False, "error_code": "business_rule", "data": []},
        "unknown": {"success": False, "outcome": "unknown", "reconciliation_required": True},
        "unverified_after_skip": {"success": True, "available": True, "data": []},
    }
    dispatched = []
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        lambda tool, action, params: dispatched.append(action) or copy.deepcopy(outputs[outcome]),
    )
    setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    receipt = execute(setup, by_id["first"])
    if outcome == "unknown":
        assert receipt["status"] == "unknown" and receipt["verified"] is False
        saved = setup.store.get(setup.run.run_id)
        assert saved.metadata["calls"]["first"]["receipt"] == receipt
        assert saved.run.metadata["non_retryable"] is True
    original_child = setup.store.repository.get(receipt["run_id"])
    raw = copy.deepcopy(original_child.tool_calls[0].output)
    if outcome == "unverified_after_skip":
        assert execute(setup, by_id["otherwise"])["dependency_state"] == "skipped"
        original_child.tool_calls[0].metadata["verification"]["accepted"] = False
        setup.store.repository.save(original_child)
    facts = dependency_plan_observations(setup.bridge, setup.store.get(setup.run.run_id))
    assert facts["ready"] == []
    assert all(facts["statuses"][identity] == "pending" for identity in ("second", "otherwise"))
    expected = "blocked" if outcome == "failed" else "waiting"
    assert all(
        facts["decisions"][identity].state == expected for identity in ("second", "otherwise")
    )
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"first"}
    assert dispatched == ["query"]
    assert setup.store.repository.get(receipt["run_id"]).tool_calls[0].output == raw


@pytest.mark.parametrize(
    "failure", ["condition_ast", "foreign_target", "cycle", "unexplained_route"]
)
def test_native_control_proposals_validate_syntax_references_cycles_and_origins(
    bridge_setup, failure
):
    setup = bridge_setup
    calls = branch_proposal(setup)
    by_id = {call["node_id"]: call for call in calls}
    if failure == "condition_ast":
        by_id["first"]["branches"][0]["condition"] = {"kind": "status", "source": "second"}
    elif failure == "foreign_target":
        by_id["first"]["next"] = "other-task"
    elif failure == "cycle":
        by_id["second"]["next"] = "first"
    else:
        by_id["second"]["provenance"][0]["upstream"] = ""
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert "dependency_plan" not in setup.store.get(setup.run.run_id).metadata


@pytest.mark.parametrize("legacy_reference", [False, True])
def test_native_resource_leaf_uses_verified_bound_input_before_original_dispatch(
    bridge_setup, monkeypatch, legacy_reference
):
    setup = bridge_setup
    calls = proposal(setup, binding=True)
    if legacy_reference:
        calls[1].pop("input_bindings")
        calls[1]["params"] = {"keyword": "{{first.data[0].unit_name}}"}
    calls[1]["condition"] = {"kind": "resource", "key": "admission:second"}
    dispatched = []

    def read_boundary(tool, action, params):
        dispatched.append(copy.deepcopy(params))
        return {"success": True, "data": [{"unit_name": "verified-resource-input"}]}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read_boundary
    )
    prepared = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert prepared["ready"] == ["first"]
    assert execute(setup, calls[1])["error_code"] == "dependency_not_ready"
    assert not dispatched
    assert execute(setup, calls[0])["verified"] is True
    assert execute(setup, calls[1])["verified"] is True
    assert len(dispatched) == 2 and dispatched[1]["keyword"] == "verified-resource-input"


@pytest.mark.parametrize("binding_style", ["typed", "mixed", "legacy"])
@pytest.mark.parametrize("consumer_action", ["read", "write"])
def test_native_bound_template_data_never_claims_or_dispatches_a_downstream_action(
    bridge_setup, monkeypatch, binding_style, consumer_action
):
    setup = bridge_setup
    calls = proposal(setup, binding=True)
    consumer = calls[1]
    if consumer_action == "read":
        tool, action, target = "business_db", "read", "keyword"
        consumer["params"] = {"entity": "customers"}
        legacy_key, legacy_path = "entity", "entity"
    else:
        tool, action, target = "customers", "create", "unit_name"
        consumer["params"] = {}
        consumer["approval_required"] = True
        legacy_key, legacy_path = "contact_person", "contact_person"
    spec = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": tool, "action": action}
    )["capability"]
    consumer.update(tool_id=tool, action=action, schema_digest=spec["schema_digest"])
    consumer["input_bindings"] = {target: consumer["input_bindings"]["keyword"]}
    if binding_style == "mixed":
        consumer["params"][legacy_key] = "{{first.data[0]." + legacy_path + "}}"
    elif binding_style == "legacy":
        consumer.pop("input_bindings")
        consumer["params"][target] = "{{first.data[0].unit_name}}"
    dispatched = []

    def read_boundary(tool, action, params):
        dispatched.append((tool, action, copy.deepcopy(params)))
        return {
            "success": True,
            "data": [
                {
                    "unit_name": "{{first.data[0].alias}}",
                    "alias": "must-not-replace-data",
                    "entity": "customers",
                    "contact_person": "original-contact",
                }
            ],
        }

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read_boundary
    )
    prepared = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert prepared["ready"] == ["first"]
    source = execute(setup, calls[0])
    assert source["verified"] is True
    original = setup.store.repository.get(source["run_id"]).to_dict()
    refused = execute(setup, consumer)
    assert refused["status"] == "not_started" and refused["verified"] is False
    assert refused["dependency_state"] == "invalid"
    assert refused["error_code"] == (
        "dependency_binding_invalid" if binding_style == "legacy" else "dependency_not_ready"
    )
    assert len(dispatched) == 1 and dispatched[0][:2] == ("customers", "query")
    assert dispatched[0][2]["keyword"] == "source"
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"first"}
    assert len(setup.store.repository.list_recent()) == 2
    assert setup.store.repository.get(source["run_id"]).to_dict() == original


@pytest.mark.parametrize("resource_condition", [False, True])
def test_native_legacy_reference_missing_field_never_claims_a_downstream_action(
    bridge_setup, monkeypatch, resource_condition
):
    setup = bridge_setup
    calls = proposal(setup)
    calls[1]["params"] = {"keyword": "{{first.data[0].missing_field}}"}
    if resource_condition:
        calls[1]["condition"] = {"kind": "resource", "key": "admission:second"}
    dispatched = []

    def read_boundary(tool, action, params):
        dispatched.append(copy.deepcopy(params))
        return {"success": True, "data": [{"unit_name": "original-source"}]}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read_boundary
    )
    setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    first = execute(setup, calls[0])
    assert first["verified"] is True
    before = setup.store.repository.get(first["run_id"]).to_dict()
    refused = execute(setup, calls[1])
    assert refused["status"] == "not_started"
    assert refused["error_code"] == (
        "dependency_not_ready" if resource_condition else "dependency_binding_invalid"
    )
    assert len(dispatched) == 1
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"first"}
    assert setup.store.repository.get(first["run_id"]).to_dict() == before


@pytest.mark.parametrize("fault", ["undeclared_source", "tenant_id", "permissions"])
def test_native_legacy_references_cannot_supply_foreign_data_or_authority(bridge_setup, fault):
    setup = bridge_setup
    calls = proposal(setup)
    if fault == "undeclared_source":
        calls[1]["params"] = {"keyword": "{{foreign.data[0].unit_name}}"}
    else:
        calls[1]["params"][fault] = "{{first.data[0].unit_name}}"
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1


def test_native_plan_validates_sources_and_uses_original_reopened_child_receipts(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    calls = proposal(setup, binding=True)
    dispatched = []

    def read_boundary(tool, action, params):
        dispatched.append((tool, action, copy.deepcopy(params)))
        return {"success": True, "data": [{"unit_name": "verified-upstream"}]}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", read_boundary
    )
    prepared = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert prepared["prepared"] is True and prepared["verified"] is False
    assert prepared["ready"] == ["first"]
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    blocked = execute(setup, calls[1])
    assert blocked["error_code"] == "dependency_not_ready" and blocked["status"] == "not_started"
    assert dispatched == [] and setup.store.get(setup.run.run_id).metadata["calls"] == {}
    first = execute(setup, calls[0])
    assert first["verified"] is True
    frozen = setup.store.repository.get(first["run_id"]).to_dict()
    setup.store = XiaoxBindingStore(
        SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory)
    )
    setup.bridge = XiaoxToolBridge(setup.store, setup.bridge.orchestrator)
    second = execute(setup, calls[1])
    assert second["verified"] is True
    assert dispatched[1][2]["keyword"] == "verified-upstream"
    assert dispatched[1][2]["_runtime_context"]["tenant_id"] == setup.actor.context["tenant_id"]
    assert setup.store.repository.get(second["run_id"]).steps[0].params == {
        "keyword": "verified-upstream"
    }
    again = execute(setup, calls[1])
    assert again["run_id"] == second["run_id"] and len(dispatched) == 2
    assert setup.store.repository.get(first["run_id"]).to_dict() == frozen
    assert len(setup.store.repository.list_recent()) == 3
    events = [
        event
        for event in setup.store.get(setup.run.run_id).run.events
        if event.event_type == "workflow.dependencies"
    ]
    assert events and [event.data["sequence"] for event in events] == sorted(
        event.data["sequence"] for event in events
    )
    assert {row["node_id"]: row["status"] for row in events[-1].data["nodes"]} == {
        "first": "completed",
        "second": "completed",
    }
    assert all("params" not in row for event in events for row in event.data["nodes"])


@pytest.mark.parametrize(
    "failure", ["source", "rationale", "edge", "schema", "condition_cycle", "type"]
)
def test_native_proposals_fail_closed_before_creating_actions(bridge_setup, failure):
    setup = bridge_setup
    calls = proposal(setup, binding=failure == "type")
    if failure == "source":
        calls[0]["provenance"][0]["source_excerpt"] = "虚构采购政策"
    elif failure == "rationale":
        calls[0]["provenance"][0]["rationale"] = ""
    elif failure == "edge":
        calls[1]["provenance"][0]["upstream"] = ""
    elif failure == "schema":
        calls[0]["schema_digest"] = "0" * 64
    elif failure == "condition_cycle":
        calls[0]["condition"] = {"kind": "status", "source": "second"}
    else:
        calls[1]["input_bindings"]["keyword"]["schema"] = {"type": "integer"}
    with pytest.raises(XiaoxBindingError):
        setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert "dependency_plan" not in setup.store.get(setup.run.run_id).metadata
    assert len(setup.store.repository.list_recent()) == 1


def test_native_graph_cannot_change_or_take_over_an_existing_action(bridge_setup):
    setup = bridge_setup
    calls = proposal(setup)
    prepared = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    replay = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    assert replay["plan_sha256"] == prepared["plan_sha256"]
    changed = copy.deepcopy(calls)
    changed[1]["depends_on"] = []
    changed[1]["provenance"][0]["upstream"] = ""
    with pytest.raises(XiaoxBindingError, match="版本修订"):
        setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": changed})
    with pytest.raises(XiaoxBindingError, match="参数"):
        execute(setup, {**calls[0], "params": {"keyword": "altered"}})
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}


def test_unknown_original_claim_never_releases_a_child_or_creates_a_replacement(bridge_setup):
    setup = bridge_setup
    calls = proposal(setup)
    plan = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    setup.store.claim_call(
        setup.run.run_id,
        "first",
        tool_id="customers",
        action="query",
        params=calls[0]["params"],
        read_only=True,
        generation=setup.grant.binding.metadata["generation"],
        expected_dependency_plan_sha256=plan["plan_sha256"],
    )
    blocked = execute(setup, calls[1])
    assert blocked["dependency_state"] == "waiting"
    assert set(setup.store.get(setup.run.run_id).metadata["calls"]) == {"first"}
    assert len(setup.store.repository.list_recent()) == 1


def test_plan_registration_between_guard_and_claim_is_fenced_inside_sql_cas(bridge_setup):
    setup = bridge_setup
    calls = proposal(setup)
    prepared = setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    generation = setup.grant.binding.metadata["generation"]
    with pytest.raises(XiaoxBindingError, match="派发前"):
        setup.store.claim_call(
            setup.run.run_id,
            "first",
            tool_id="customers",
            action="query",
            params=calls[0]["params"],
            read_only=True,
            generation=generation,
            expected_dependency_plan_sha256="",
        )
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    assert (
        setup.store.get(setup.run.run_id).metadata["dependency_plan_sha256"]
        == prepared["plan_sha256"]
    )


def test_prepared_graph_is_only_a_declaration_and_mcp_schema_is_resolvable(bridge_setup):
    setup = bridge_setup
    calls = proposal(setup)
    tools = setup.bridge.list_tool_definitions(setup.grant.mcp_token)
    schema = next(tool.input_schema for tool in tools if tool.name == "prepare_plan")
    Draft202012Validator.check_schema(schema)
    assert Draft202012Validator(schema).is_valid({"nodes": calls})
    assert not Draft202012Validator(schema).is_valid({"nodes": calls, "approved": True})
    setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": calls})
    # A declaration is not an execution or completion receipt.
    parent = setup.store.get(setup.run.run_id).run
    assert parent.status == "running" and parent.tool_calls == []
    assert setup.store.receipt_snapshot(setup.run.run_id) == []


def test_prepared_graph_cannot_release_business_writes_in_plan_mode(bridge_setup):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY

    setup = bridge_setup
    run = AgentRun(user_id=setup.run.user_id, message="制定客户创建方案", status="running")
    run.metadata["runtime_context"] = {**setup.actor.context, CONTEXT_KEY: "plan"}
    _bind_goal(run)
    setup.store.repository.save(run)
    setup.run, setup.grant = run, setup.store.create(run.run_id)
    call = proposal(setup)[0]
    spec = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "create"}
    )["capability"]
    call.update(
        action="create",
        params={"unit_name": "must-not-create"},
        approval_required=True,
        schema_digest=spec["schema_digest"],
    )
    setup.bridge.invoke(setup.grant.mcp_token, "prepare_plan", {"nodes": [call]})
    result = execute(setup, call)
    assert result["error_code"] == "execution_mode_plan_blocked"
    assert result["status"] == "not_started" and result["verified"] is False
    assert setup.store.get(run.run_id).metadata["calls"] == {}
