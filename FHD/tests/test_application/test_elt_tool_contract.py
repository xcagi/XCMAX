"""ELT aliases retain the same reviewed-input, authorization and evidence contract."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import (
    execution_tool_identity,
    get_tool_action_spec,
    validate_tool_call,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

_NATIVE = ("elt_import", "execute")
_ALIAS = ("excel_import", "execute_import")
_REVIEWED = {"run_id": "original-preview", "preview_revision": "a" * 64}


def _refuse_before_dispatch(monkeypatch, identity, params):
    original = deepcopy(params)
    validation = validate_tool_call(*identity, params)
    assert not validation.ok and validation.error_code == "schema_validation_failed"
    dispatch = Mock(side_effect=AssertionError("invalid import must not reach a business adapter"))
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    result = AgentToolExecutor().execute(
        AgentStep("import", *identity, params=params), runtime_context={}
    )
    assert result["success"] is False
    assert result["error_code"] == "schema_validation_failed"
    assert result["execution"] == {"outcome": "not_executed", "committed": False}
    assert params == original
    dispatch.assert_not_called()


@pytest.mark.parametrize("identity", [_NATIVE, _ALIAS], ids=["native", "alias"])
@pytest.mark.parametrize(
    "revision",
    [None, "", "a" * 63, "a" * 65, "A" * 64, "g" * 64, 17],
    ids=["missing", "empty", "short", "long", "uppercase", "nonhex", "number"],
)
def test_unreviewed_or_malformed_version_never_dispatches(monkeypatch, identity, revision):
    params = {"run_id": _REVIEWED["run_id"]}
    if revision is not None:
        params["preview_revision"] = revision
    _refuse_before_dispatch(monkeypatch, identity, params)


@pytest.mark.parametrize(
    "extra",
    [
        {"pending_import_id": "legacy"},
        {"run_ids": ["another-preview"], "preview_revisions": {"another-preview": "b" * 64}},
        {"run_ids": []},
        {"file_paths": ["another-upload"]},
        {"file_paths": []},
        {"preview_revisions": {"original-preview": "a" * 64, "another-preview": "b" * 64}},
    ],
    ids=[
        "legacy-and-native",
        "another-preview",
        "empty-run-list",
        "another-file",
        "empty-files",
        "batch-revisions",
    ],
)
def test_single_preview_alias_cannot_expand_its_reviewed_target(monkeypatch, extra):
    _refuse_before_dispatch(monkeypatch, _ALIAS, {**_REVIEWED, **extra})


@pytest.mark.parametrize(
    "separator",
    [",", ";", "，", "；", " ", "\t", "\n"],
    ids=["comma", "semicolon", "chinese-comma", "chinese-semicolon", "space", "tab", "newline"],
)
def test_alias_scalar_run_id_cannot_hide_a_second_preview(monkeypatch, separator):
    _refuse_before_dispatch(
        monkeypatch, _ALIAS, {**_REVIEWED, "run_id": f"original-preview{separator}another-preview"}
    )


@pytest.mark.parametrize("run_id", ["", " \t ", None, ["original-preview"]])
def test_alias_rejects_an_empty_or_non_scalar_preview(monkeypatch, run_id):
    _refuse_before_dispatch(monkeypatch, _ALIAS, {**_REVIEWED, "run_id": run_id})


@pytest.mark.parametrize(
    "params",
    [
        {"run_ids": ["original-preview"]},
        {"run_ids": ["original-preview"], "preview_revisions": {}},
        {"run_ids": ["original-preview"], "preview_revisions": {"original-preview": "stale"}},
    ],
    ids=["missing-revisions", "empty-revisions", "malformed-revision"],
)
def test_native_batch_keeps_exact_preview_revision_requirements(monkeypatch, params):
    _refuse_before_dispatch(monkeypatch, _NATIVE, params)


@pytest.mark.parametrize("identity", [_NATIVE, _ALIAS], ids=["native", "alias"])
def test_reviewed_input_keeps_original_identity_and_shared_write_policy(identity):
    params = deepcopy(_REVIEWED)
    validated = validate_tool_call(*identity, params)
    assert validated.ok, validated.message
    assert (validated.tool_id, validated.action) == identity
    assert execution_tool_identity(*identity, validated.normalized_params) == _NATIVE
    assert params == validated.normalized_params == _REVIEWED
    spec = validated.spec
    assert spec.risk == "high" and spec.permission == "elt.execute"
    assert spec.timeout_seconds == 300
    assert spec.idempotent is False and spec.is_read_only_call(params) is False


@pytest.mark.parametrize("identity", [_NATIVE, _ALIAS], ids=["native", "alias"])
def test_planner_low_risk_and_medium_approval_cannot_downgrade_import(identity):
    from app.application.workflow.planning_graph_policy import validate_required_params
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.domain.autonomy.autonomy_guard import AutonomyGuard

    spec = get_tool_action_spec(*identity)
    plan = PlanGraph(
        "import-policy",
        "import reviewed preview",
        nodes=[WorkflowNode("import", *identity, params=deepcopy(_REVIEWED), risk="low")],
    )
    registry = {identity[0]: {"actions": {identity[1]: spec.to_dict()}}}
    assert validate_required_params(plan, registry) is None
    assert plan.nodes[0].risk == "high" and plan.nodes[0].idempotent is False
    guard = AutonomyGuard(audit_sink=lambda record: record)
    decision = guard.evaluate(
        {"tool_id": identity[0], "operation": identity[1], "risk_level": "low"},
        {"allow_medium_risk": True, "chat_approval_mode": "auto"},
    )
    assert decision.risk_level.value == "high"
    assert decision.allowed is False and decision.requires_confirmation is True


@pytest.mark.parametrize("identity", [_NATIVE, _ALIAS], ids=["native", "alias"])
def test_receipt_permission_does_not_keep_execution_authorized_after_revoke(
    trusted_actor, monkeypatch, identity
):
    from app.db.models.permission import Role

    actor = trusted_actor(
        role="elt-contract-operator",
        permissions=["elt.execute", "tool.elt_import.execute", "tool.excel_import.execute_import"],
    )
    assert actor_tool_denial(*identity, actor.context, _REVIEWED) is None
    with actor.factory.begin() as db:
        role = db.query(Role).filter_by(name="elt-contract-operator").one()
        role.permissions = [grant for grant in role.permissions if grant.code != "elt.execute"]
    denied = actor_tool_denial(*identity, actor.context, _REVIEWED)
    assert denied["error_code"] == "tool_permission_denied"
    assert denied["reason"] == "permission_denied"
    dispatch = Mock(side_effect=AssertionError("revoked import must not dispatch"))
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    result = AgentToolExecutor().execute(
        AgentStep("import", *identity, params={**_REVIEWED, "approved": True}),
        runtime_context=actor.context,
    )
    assert result["error_code"] == "tool_permission_denied"
    dispatch.assert_not_called()


def _freeze_claim(identity, params, context):
    output = {
        "success": True,
        "data": {"run_id": "original-preview", "status": "completed"},
        "verification": {"status": "verified", "accepted": True},
        "verifier": "read_only_output_contract_checked",
    }
    step = AgentStep(
        "import",
        *identity,
        params=deepcopy(params),
        attempt_count=1,
        status="completed",
        output=deepcopy(output),
    )
    run = AgentRun(user_id=str(context["user_id"]), message="import", steps=[step])
    context = {**context, "run_id": run.run_id, "step_id": step.step_id, "node_id": step.node_id}
    run.metadata["runtime_context"] = deepcopy(context)
    call = ToolCall(
        step.step_id,
        step.node_id,
        *identity,
        params=deepcopy(params),
        status="completed",
        output=deepcopy(output),
        metadata={"attempt_count": 1},
    )
    run.tool_calls.append(call)
    freeze_verification_contract(run, step, call, get_tool_action_spec(*identity), context)
    bind_execution_receipt(call)
    return run, step, call, context


@pytest.mark.parametrize("identity", [_NATIVE, _ALIAS], ids=["native", "alias"])
def test_caller_cannot_select_read_only_verifier_or_assert_import_verified(
    trusted_actor, monkeypatch, identity
):
    actor = trusted_actor(permissions=["elt.execute"])
    capture = Mock(return_value={})
    monkeypatch.setattr("app.application.elt.preview_confirmation.capture_agent_execution", capture)
    params = {
        **_REVIEWED,
        "read_only": True,
        "verifier": "read_only_output_contract_checked",
        "execution_alias": {"tool_id": "customers", "action": "query", "when_param": "run_id"},
    }
    run, step, call, context = _freeze_claim(identity, params, actor.context)
    original_output = deepcopy(call.output)
    contract = deepcopy(call.metadata["verification_contract"])
    assert (contract["tool_id"], contract["action"]) == identity
    assert contract["read_only"] is False and contract["elt_execution_baseline"] == {}
    assert capture.call_count == 1
    report = verify_step_result(run=run, step=step, call=call, context=context)
    assert report["accepted"] is False and report["status"] == "inconclusive"
    assert report["code"] == "result_verifier_unavailable"
    assert report["checks"][0]["source"] == "elt_execution"
    assert call.metadata["verification_contract"] == contract
    assert step.output == call.output == original_output
    assert step.params == call.params == params


def test_legacy_pending_cache_is_not_relabelled_as_native_elt(monkeypatch):
    capture = Mock(side_effect=AssertionError("legacy cache must not acquire an ELT baseline"))
    monkeypatch.setattr("app.application.elt.preview_confirmation.capture_agent_execution", capture)
    params = {
        "pending_import_id": "legacy-cache",
        "execution_alias": {"tool_id": "elt_import", "action": "execute"},
        "verifier": "elt_execution",
    }
    assert validate_tool_call(*_ALIAS, params).ok
    assert execution_tool_identity(*_ALIAS, params) == _ALIAS
    run, step, call, context = _freeze_claim(_ALIAS, params, {"user_id": "9", "tenant_id": "7"})
    assert "elt_execution_baseline" not in call.metadata["verification_contract"]
    report = verify_step_result(run=run, step=step, call=call, context=context)
    assert report["accepted"] is False and report["code"] == "result_verifier_unavailable"
    assert report["checks"][0]["source"] == "host_registry"
    capture.assert_not_called()
