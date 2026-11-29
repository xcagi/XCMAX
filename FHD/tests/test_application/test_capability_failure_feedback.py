"""Catalog outages must remain observable, without granting or replaying work."""

import json

import pytest

from app.application import capability_catalog as catalog
from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _fail(error):
    def fail(*args, **kwargs):
        raise error

    return fail


@pytest.mark.parametrize("stage", ["capability_catalog", "tool_authorization", "tool_gate"])
@pytest.mark.parametrize("model_unknown", [False, True])
def test_unknown_result_takes_precedence_over_discovery_failure(stage, model_unknown):
    from types import SimpleNamespace

    from app.domain.task_lifecycle.agent_runtime_results import failure_diagnostics

    run = SimpleNamespace(
        metadata={"xiaox_runtime": {"model_reconciliation_required": model_unknown}}
    )
    result = {
        "ok": False,
        "execution_state": "unknown",
        "failure_stage": stage,
        "error_code": f"{stage}_unavailable",
        "error": "原结果仍待对账，同时能力检查暂不可用",
    }
    diagnostic = failure_diagnostics(run, result)
    assert diagnostic["failure_stage"] == ("model" if model_unknown else "business")
    assert diagnostic["failure_kind"] == (
        "model_usage_unknown" if model_unknown else "business_outcome_unknown"
    )
    assert result["error_code"] == f"{stage}_unavailable"
    assert result["execution_state"] == "unknown"


@pytest.mark.parametrize(
    "error,code",
    [
        (TimeoutError("private backend URL and credential"), "capability_catalog_unavailable"),
        (ValueError("private invalid policy contents"), "capability_catalog_invalid"),
    ],
)
def test_discovery_outage_is_not_an_empty_success_or_authority_denial(
    trusted_actor, monkeypatch, error, code
):
    actor = trusted_actor(permissions=["customer.view"])
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(error))
    result = catalog.discover_capabilities(actor.context)
    assert result["success"] is False
    assert result["error_code"] == code
    assert result["cause_type"] == type(error).__name__
    assert result["capabilities"] == result["employees"] == []
    assert "private" not in json.dumps(result)


def test_bridge_feedback_keeps_catalog_failure_without_claiming_business_work(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    original = catalog._authorized_registry
    failure = TimeoutError("backend with private account data")
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(failure))
    for name, arguments in (
        ("capability_search", {}),
        ("capability_describe", {"tool_id": "customers", "action": "query"}),
        (
            "execute_action",
            {
                "tool_id": "customers",
                "action": "query",
                "params": {},
                "call_id": "original",
                "schema_digest": "a" * 64,
            },
        ),
    ):
        result = setup.bridge.invoke(setup.grant.mcp_token, name, arguments)
        assert result["success"] is False
        assert result["error_code"] == "capability_catalog_unavailable"
        assert result["cause_type"] == "TimeoutError"
        assert result["retry_scope"] == "capability_discovery"
        assert "private" not in json.dumps(result)
    saved = setup.store.get(setup.run.run_id)
    assert saved.metadata["tool_invocation_count"] == 3
    assert saved.metadata["calls"] == {}
    assert len(setup.store.repository.list_recent()) == 1
    monkeypatch.setattr(catalog, "_authorized_registry", original)
    recovered = setup.bridge.invoke(
        setup.grant.mcp_token,
        "capability_describe",
        {
            "tool_id": "customers",
            "action": "query",
        },
    )
    assert recovered["success"] is True
    with pytest.raises(XiaoxBindingError) as denied:
        setup.bridge.invoke(
            setup.grant.mcp_token,
            "capability_describe",
            {
                "tool_id": "fixture_missing",
                "action": "missing",
            },
        )
    assert denied.value.code == "permission_denied"


def test_permission_backend_outage_is_distinct_from_a_real_denial(trusted_actor, monkeypatch):
    from app.domain.shared_services.auth_service import get_auth_service

    actor = trusted_actor(permissions=["customer.view"])
    assert actor_tool_denial("customers", "query", actor.context) is None
    real_denial = actor_tool_denial("customers", "create", actor.context)
    assert real_denial["error_code"] == "tool_permission_denied"
    monkeypatch.setattr(get_auth_service(), "has_permission", _fail(ConnectionError("private")))
    failure = actor_tool_denial("customers", "query", actor.context)
    assert failure["error_code"] == "tool_authorization_unavailable"
    assert failure["cause_type"] == "ConnectionError"
    assert failure["outcome"] != "denied"
    assert "private" not in json.dumps(failure)
    result = catalog.discover_capabilities(actor.context)
    assert result["success"] is False
    assert result["error_code"] == "tool_authorization_unavailable"


def test_catalog_contract_failure_keeps_original_exception_chain(trusted_actor, monkeypatch):
    actor = trusted_actor(permissions=["customer.view"])
    original = ValueError("private malformed capability contract")
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(original))
    with pytest.raises(ValueError) as failed:
        catalog.authorized_tool_specs(actor.context)
    assert failed.value.__cause__ is original
    assert failed.value.code == "capability_catalog_invalid"


@pytest.mark.parametrize("prior_call", [False, True])
def test_schema_preflight_proof_cannot_erase_an_original_call(
    bridge_setup, monkeypatch, prior_call
):
    from app.domain.task_lifecycle.results import execution_result_proven_not_executed
    from app.infrastructure.xiaox import tools
    from tests.test_application.test_xiaox_tools import _invoke

    setup = bridge_setup
    arguments = {
        "tool_id": "customers",
        "action": "create",
        "call_id": "original",
        "params": {"unit_name": "fixture"},
    }
    if prior_call:
        first = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", arguments)
        assert first["pending_approval"] is True
    original = setup.store.get(setup.run.run_id).metadata
    monkeypatch.setattr(tools, "validate_schema_object", lambda *args: (False, "invalid"))
    result = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", arguments)
    assert execution_result_proven_not_executed(result) is not prior_call
    current = setup.store.get(setup.run.run_id).metadata
    assert current["calls"] == original["calls"]
    assert current.get("reserved_cost_units") == original.get("reserved_cost_units")


def test_official_mcp_reports_catalog_outage_as_protocol_and_tool_error(bridge_setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router

    setup = bridge_setup
    app = FastAPI()
    app.include_router(router)
    setup.bridge.run_id = setup.run.run_id
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = setup.bridge
    app.state.xiaox_run_id = setup.run.run_id
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(TimeoutError("private")))
    headers = {
        "Authorization": f"Bearer {setup.grant.mcp_token}",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app) as client:
        listed = client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            },
        ).json()
        assert listed["error"]["data"]["error_code"] == "capability_catalog_unavailable"
        response = client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "capability_describe",
                    "arguments": {
                        "tool_id": "customers",
                        "action": "query",
                    },
                },
            },
        ).json()["result"]
        assert response["isError"] is True
        assert response["structuredContent"]["error_code"] == "capability_catalog_unavailable"
        assert "private" not in json.dumps([listed, response])


def test_catalog_retries_use_original_no_progress_budget(bridge_setup, monkeypatch):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    setup = bridge_setup
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(TimeoutError("outage")))
    for _ in range(8):
        result = setup.bridge.invoke(setup.grant.mcp_token, "capability_search", {})
        assert result["error_code"] == "capability_catalog_unavailable"
    saved = setup.store.get(setup.run.run_id)
    assert saved.metadata["tool_invocation_count"] == 8
    assert saved.metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert saved.metadata["calls"] == {}
    assert saved.run.status == "running"
    reopened = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory).get(
        setup.run.run_id
    )
    failures = [
        event for event in reopened.events if event.event_type == "runtime.capability.failed"
    ]
    assert len(failures) == 1
    expected = {
        "error_code": "capability_catalog_unavailable",
        "cause_type": "TimeoutError",
        "failure_stage": "capability_catalog",
        "retry_scope": "capability_discovery",
    }
    assert {key: failures[0].data[key] for key in expected} == expected
    assert failures[0].data["harness"]["run_id"] == setup.run.run_id
    with pytest.raises(XiaoxBindingError) as stopped:
        setup.bridge.invoke(setup.grant.mcp_token, "capability_search", {})
    assert stopped.value.code == "tool_loop_detected"


def test_catalog_outage_preserves_approval_and_unknown_original_receipts(bridge_setup, monkeypatch):
    from app.db.models.agent import AgentRunRecord
    from tests.test_application.test_xiaox_tools import _invoke

    setup = bridge_setup
    args = {
        "tool_id": "customers",
        "action": "create",
        "params": {
            "unit_name": "one original request",
        },
        "call_id": "original",
    }
    receipt = _invoke(setup.bridge, setup.grant.mcp_token, "execute_action", args)
    assert receipt["pending_approval"] is True
    before = setup.store.get(setup.run.run_id)
    original = catalog._authorized_registry
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(TimeoutError("outage")))
    failed_read = setup.bridge.invoke(
        setup.grant.mcp_token, "task_evidence", {"call_id": "original"}
    )
    assert failed_read["error_code"] == "capability_catalog_unavailable"
    assert failed_read["prior_receipts_preserved"] is True
    after = setup.store.get(setup.run.run_id)
    assert after.metadata["calls"] == before.metadata["calls"]
    assert after.run.metadata["reserved_cost_units"] == before.run.metadata["reserved_cost_units"]
    assert len(setup.store.repository.list_recent()) == 2
    monkeypatch.setattr(catalog, "_authorized_registry", original)
    restored = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert restored["run_id"] == receipt["run_id"]
    assert restored["pending_approval"] is True
    with setup.actor.factory.begin() as db:
        db.query(AgentRunRecord).filter_by(run_id=receipt["run_id"]).delete()
    setup.store.receipt_snapshot(setup.run.run_id)
    unknown = setup.store.get(setup.run.run_id)
    assert unknown.metadata["calls"]["original"]["receipt"]["status"] == "unknown"
    monkeypatch.setattr(catalog, "_authorized_registry", _fail(TimeoutError("outage")))
    with pytest.raises(XiaoxBindingError) as stopped:
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert stopped.value.code == "reconciliation_required"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == unknown.metadata["calls"]


def test_plan_preflight_retains_dependency_fault_and_dispatches_nothing(trusted_actor, monkeypatch):
    from unittest.mock import Mock

    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.workflow.workflow_types import PlanGraph
    from app.domain.shared_services.auth_service import get_auth_service
    from tests.test_application.test_plan_live_preflight import _node

    actor = trusted_actor(permissions=["customer.view"])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    dispatcher = Mock()
    runner = AgentOrchestrator(repository=repository, tool_executor=dispatcher)
    run = runner.start_run_from_plan(
        user_id=str(actor.user_id),
        message="read original customer",
        runtime_context=actor.context,
        plan=PlanGraph("original", "read customer", nodes=[_node("read", "customers", "query")]),
        auto_execute=False,
    )
    monkeypatch.setattr(get_auth_service(), "has_permission", _fail(ConnectionError("private")))
    assert "暂不可用" in runner._preflight_resume_plan(run, actor.context)
    runner._execute_ready_steps(run, runtime_context=actor.context)
    saved = repository.get(run.run_id)
    assert saved.status == "blocked"
    assert saved.steps[0].output["error_code"] == "tool_authorization_unavailable"
    assert saved.steps[0].output["cause_type"] == "ConnectionError"
    failure = next(
        event for event in saved.events if event.event_type == "tool.authority_check_failed"
    )
    assert failure.data["cause_type"] == "ConnectionError"
    assert failure.data["execution_started"] is False
    assert not any(event.event_type == "tool.permission_denied" for event in saved.events)
    assert saved.tool_calls == []
    dispatcher.execute_with_deadline.assert_not_called()


def test_employee_gate_outage_does_not_become_a_denial(bridge_setup):
    setup = bridge_setup
    args = {"tool_id": "customers", "action": "query", "params": {}, "call_id": "original"}
    schema = setup.bridge.invoke(setup.grant.mcp_token, "capability_describe", args)["capability"]
    args["schema_digest"] = schema["schema_digest"]
    setup.bridge.gate = _fail(TimeoutError("private"))
    result = setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert result["error_code"] == "tool_gate_unavailable"
    assert result["cause_type"] == "TimeoutError"
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
    setup.bridge.gate = lambda *args: {"ok": False, "reason": "not granted"}
    with pytest.raises(XiaoxBindingError) as denied:
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", args)
    assert denied.value.code == "gate_denied"
