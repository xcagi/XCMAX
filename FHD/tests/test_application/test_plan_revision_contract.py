"""Local failure contracts and replacement graphs reject unsafe plan evolution."""

from __future__ import annotations

import copy
from dataclasses import asdict

import pytest
from pydantic import ValidationError

from app.application.agent_orchestrator.plan_revision import (
    PlanRevision,
    PlanRevisionError,
    classify_local_failure,
    failure_impact,
    frozen_verified_results,
    goal_digest,
    plan_fingerprint,
    validate_and_apply_revision,
)
from app.application.agent_orchestrator.run_models import (
    AgentArtifact,
    AgentRun,
    AgentStep,
    ToolCall,
)
from app.application.workflow.workflow_types import Branch, PlanGraph, WorkflowNode

SCHEMA = {"type": "object", "required": ["result"], "properties": {"result": {"type": "string"}}}


def _node(identity, dependencies=(), **kwargs):
    return WorkflowNode(
        identity, "products", "query", depends_on=list(dependencies), idempotent=True, **kwargs
    )


def _fixture():
    plan = PlanGraph(
        "same-parent-plan",
        "prepare and export verified products",
        nodes=[
            _node("done"),
            _node("broken", ["done"]),
            _node("consumer", ["broken"], params={"value": "{{broken.result}}"}),
            _node("independent"),
        ],
        metadata={
            "node_contracts": {
                "broken": {
                    "goal_refs": ["broken"],
                    "acceptance": ["original required outcome"],
                    "output_schema": copy.deepcopy(SCHEMA),
                }
            }
        },
    )
    run = AgentRun(
        user_id="owner",
        message="original unchanged business goal",
        steps=[
            AgentStep(
                **{
                    key: value
                    for key, value in asdict(node).items()
                    if key not in {"next", "branches"}
                },
                status="failed"
                if node.node_id == "broken"
                else "completed"
                if node.node_id == "done"
                else "pending",
            )
            for node in plan.nodes
        ],
    )
    proposal = {
        "base_version": 0,
        "goal_digest": goal_digest(run),
        "reason": "Original capability is unavailable",
        "replacements": {"broken": ["lookup", "assemble"]},
        "output_sources": {"broken": "assemble"},
        "nodes": [
            {
                "node_id": "lookup",
                "tool_id": "products",
                "action": "lookup",
                "idempotent": True,
                "risk": "low",
            },
            {
                "node_id": "assemble",
                "tool_id": "products",
                "action": "assemble",
                "depends_on": ["lookup"],
                "idempotent": True,
                "risk": "low",
            },
        ],
        "contracts": {
            identity: {
                "goal_refs": ["broken"],
                "acceptance": ["original required outcome"],
                "output_schema": copy.deepcopy(SCHEMA),
            }
            for identity in ("lookup", "assemble")
        },
    }
    return plan, run, proposal


def _reject(plan, run, proposal, code):
    before = copy.deepcopy(run.to_dict())
    with pytest.raises(PlanRevisionError) as raised:
        validate_and_apply_revision(plan, PlanRevision.model_validate(proposal), run)
    assert raised.value.code == code
    assert run.to_dict() == before


def test_failed_subgraph_is_replaced_and_downstream_refs_follow_output_without_mutation():
    plan, run, proposal = _fixture()
    before_plan, before_run = asdict(plan), copy.deepcopy(run.to_dict())
    result = validate_and_apply_revision(plan, PlanRevision.model_validate(proposal), run)
    nodes = {node.node_id: node for node in result.nodes}
    assert set(nodes) == {"done", "consumer", "independent", "lookup", "assemble"}
    assert nodes["lookup"].depends_on == ["done"]
    assert nodes["consumer"].depends_on == ["assemble"]
    assert nodes["consumer"].params == {"value": "{{assemble.result}}"}
    assert nodes["independent"] == plan.nodes[3]
    assert result.plan_id == plan.plan_id and result.intent == plan.intent
    assert result.metadata["output_sources"] == {"broken": "assemble"}
    assert result.metadata["node_contracts"]["assemble"]["goal_refs"] == ["broken"]
    assert asdict(plan) == before_plan and run.to_dict() == before_run


def test_implicit_data_resource_and_consistency_dependencies_are_local_and_transitive():
    nodes = [
        _node("source"),
        _node("reader"),
        _node("descendant", ["reader"]),
        _node("same_group"),
        _node("resource"),
        _node("unrelated"),
    ]
    contracts = {
        "source": {
            "writes": ["invoice:7"],
            "consistency_group": "tx7",
            "exclusive_resources": ["workbook:9"],
        },
        "reader": {"reads": ["invoice:7"]},
        "same_group": {"consistency_group": "tx7"},
        "resource": {"exclusive_resources": ["workbook:9"]},
        "descendant": {},
        "unrelated": {},
    }
    for contract in contracts.values():
        contract["dependency_facts_complete"] = True
    impact = failure_impact(
        PlanGraph("p", "goal", nodes=nodes, metadata={"node_contracts": contracts}), {"source"}
    )
    assert impact.affected_node_ids == ["descendant", "reader", "resource", "same_group", "source"]
    assert impact.independent_node_ids == ["unrelated"]
    assert ("source", "reader") in impact.implicit_edges
    assert impact.unknown_dependencies is False


def test_undeclared_resource_knowledge_is_explicitly_unknown_and_parameter_refs_are_dependencies():
    plan = PlanGraph(
        "p",
        "g",
        nodes=[_node("a"), _node("b", params={"value": "{{outputs.a.result}}"}), _node("c")],
    )
    impact = failure_impact(plan, {"a"})
    assert impact.affected_node_ids == ["a", "b"]
    assert impact.unknown_dependencies is True
    assert impact.implicit_edges == [("a", "b")]


def test_alternative_route_remains_usable_until_every_router_is_affected():
    from app.application.agent_orchestrator.plan_revision_execution import local_dependency_block

    plan = PlanGraph(
        "p",
        "g",
        nodes=[
            _node("bad", next="shared"),
            _node("good", next="shared"),
            _node("shared"),
            _node("descendant", ["shared"]),
            _node("required", ["bad"]),
            _node("unrelated"),
        ],
    )
    run = AgentRun(
        "u",
        "g",
        steps=[
            AgentStep(
                node.node_id,
                node.tool_id,
                node.action,
                depends_on=node.depends_on,
                status="failed" if node.node_id == "bad" else "pending",
            )
            for node in plan.nodes
        ],
    )
    impact = failure_impact(plan, {"bad"})
    assert impact.affected_node_ids == ["bad", "required"]
    assert impact.independent_node_ids == ["descendant", "good", "shared", "unrelated"]
    assert local_dependency_block(run, plan, run.steps[2]) is None
    assert run.steps[2].status == "pending"

    run.steps[1].status = "failed"
    impact = failure_impact(plan, {"bad", "good"})
    assert impact.root_node_ids == ["bad", "good"]
    assert impact.affected_node_ids == ["bad", "descendant", "good", "required", "shared"]
    assert local_dependency_block(run, plan, run.steps[2])["error_code"] == "dependency_failed"
    assert run.steps[2].status == "skipped"


@pytest.mark.parametrize("dependency", ["data", "reference", "resource", "consistency"])
def test_alternative_route_cannot_hide_real_data_or_resource_dependency(dependency):
    shared = _node("shared", ["bad"] if dependency == "data" else [])
    contracts = {}
    if dependency == "reference":
        shared.params = {"value": "{{bad.result}}"}
    elif dependency == "resource":
        contracts = {key: {"exclusive_resources": ["workbook:1"]} for key in ("bad", "shared")}
    elif dependency == "consistency":
        contracts = {key: {"consistency_group": "invoice:1"} for key in ("bad", "shared")}
    plan = PlanGraph(
        "p",
        "g",
        nodes=[_node("bad", next="shared"), _node("good", next="shared"), shared],
        metadata={"node_contracts": contracts},
    )
    impact = failure_impact(plan, {"bad"})
    assert impact.affected_node_ids == ["bad", "shared"]
    assert impact.independent_node_ids == ["good"]


def test_root_cause_does_not_confuse_indirect_downstream_failure_with_root():
    plan = PlanGraph("p", "g", nodes=[_node("a"), _node("b", ["a"]), _node("c", ["b"]), _node("d")])
    assert failure_impact(plan, {"a", "c"}).root_node_ids == ["a"]
    run = AgentRun(
        user_id="u",
        message="g",
        steps=[
            AgentStep(
                node_id=node.node_id,
                tool_id=node.tool_id,
                action=node.action,
                depends_on=node.depends_on,
                status="failed" if node.node_id in {"a", "c"} else "pending",
            )
            for node in plan.nodes
        ],
    )
    assert classify_local_failure(run, run.steps[2]).root_node_ids == ["a"]


@pytest.mark.parametrize(
    ("code", "kind", "strategy"),
    [
        ("service_unavailable", "transient", "retry"),
        ("unsupported_operation", "permanent", "redecompose"),
        ("permission_denied", "permission", "wait"),
        ("invalid_params", "parameter", "repair"),
        ("budget_exceeded", "resource", "wait"),
        ("unexpected_new_code", "unknown", "wait"),
    ],
)
def test_failure_classification_uses_structured_result_not_error_prose(code, kind, strategy):
    step = AgentStep(
        "bad",
        "products",
        "query",
        idempotent=True,
        status="failed",
        error="temporarily unavailable permission denied",
        output={"success": False, "error_code": code},
    )
    run = AgentRun(user_id="u", message="g", steps=[step])
    result = classify_local_failure(run, step)
    assert (result.kind, result.strategy, result.outcome) == (kind, strategy, "failed")
    assert result.completed_node_ids == []


@pytest.mark.parametrize(
    "evidence",
    [
        {"outcome": "unknown"},
        {"reconciliation_required": True},
        {"execution": {"outcome": "unknown"}},
    ],
)
def test_unknown_receipt_never_becomes_retry_or_permanent_failure(evidence):
    step = AgentStep(
        "bad",
        "finance",
        "pay",
        idempotent=True,
        status="failed",
        output={"success": False, "error_code": "unsupported_operation", **evidence},
    )
    result = classify_local_failure(AgentRun(user_id="u", message="g", steps=[step]), step)
    assert (result.kind, result.strategy, result.outcome) == ("unknown", "reconcile", "unknown")


def test_failed_write_with_no_absence_proof_remains_unknown_even_if_tool_says_failed():
    step = AgentStep(
        "pay",
        "finance",
        "pay",
        status="failed",
        output={"success": False, "error_code": "service_unavailable"},
    )
    call = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        status="failed",
        output=copy.deepcopy(step.output),
    )
    run = AgentRun(user_id="u", message="g", steps=[step], tool_calls=[call])
    result = classify_local_failure(run, step)
    assert result.strategy == "reconcile" and result.evidence_call_ids == [call.call_id]


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("base_version", 1, "stale_plan_version"),
        ("goal_digest", "a" * 64, "goal_changed"),
        ("output_sources", {"broken": "independent"}, "invalid_output_source"),
        ("replacements", {"missing": ["lookup", "assemble"]}, "invalid_replacement"),
        ("replacements", {"broken": ["lookup"]}, "invalid_replacement"),
    ],
)
def test_invalid_revision_identity_is_rejected(field, value, error):
    plan, run, proposal = _fixture()
    proposal[field] = value
    _reject(plan, run, proposal, error)


@pytest.mark.parametrize(
    "which", ["coverage", "acceptance", "output", "remote_schema", "malformed_schema"]
)
def test_original_business_contract_cannot_be_weakened(which):
    plan, run, proposal = _fixture()
    contracts = proposal["contracts"]
    code = "goal_coverage_lost"
    if which in {"coverage", "acceptance"}:
        key = "goal_refs" if which == "coverage" else "acceptance"
        for contract in contracts.values():
            contract[key] = ["unrelated"]
    elif which == "output":
        contracts["assemble"]["output_schema"] = {"type": "object"}
        code = "incompatible_output"
    elif which == "remote_schema":
        contracts["lookup"]["output_schema"] = {"$ref": "https://untrusted.invalid/schema"}
        code = "unresolved_output_schema"
    else:
        contracts["lookup"]["output_schema"] = {"type": "not-a-type"}
        code = "invalid_output_schema"
    _reject(plan, run, proposal, code)


@pytest.mark.parametrize("condition", ["cycle", "dangling", "undeclared_ref", "output_not_joined"])
def test_invalid_new_subgraphs_are_rejected_before_execution(condition):
    plan, run, proposal = _fixture()
    if condition == "cycle":
        proposal["nodes"][0]["depends_on"] = ["assemble"]
        code = "invalid_replacement"
    elif condition == "dangling":
        proposal["nodes"][0]["depends_on"] = ["missing"]
        code = "invalid_plan"
    elif condition == "undeclared_ref":
        proposal["nodes"][0]["params"] = {"value": "{{independent.result}}"}
        code = "invalid_reference"
    else:
        proposal["nodes"][1]["depends_on"] = []
        code = "uncovered_replacement_output"
    _reject(plan, run, proposal, code)


@pytest.mark.parametrize("status", ["completed", "running", "waiting_user"])
def test_active_completed_and_approval_steps_cannot_be_replaced(status):
    plan, run, proposal = _fixture()
    run.steps[1].status = status
    _reject(plan, run, proposal, "active_or_completed_step")


@pytest.mark.parametrize("status", ["completed", "running"])
def test_changed_input_cannot_reuse_downstream_results_or_running_claim(status):
    plan, run, proposal = _fixture()
    run.steps[2].status = status
    _reject(plan, run, proposal, "affected_result_requires_reverification")


def test_non_idempotent_unknown_effect_and_late_running_call_block_replacement():
    plan, run, proposal = _fixture()
    step = run.steps[1]
    step.idempotent = False
    step.output = {"success": False}
    run.tool_calls.append(
        ToolCall(step.step_id, step.node_id, step.tool_id, step.action, status="failed")
    )
    _reject(plan, run, proposal, "reconciliation_required")
    step.idempotent = True
    run.tool_calls[0].status = "running"
    _reject(plan, run, proposal, "reconciliation_required")


def _bound_failure(run, *, read_only=False, absent=True):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
    )
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    step = run.steps[1]
    step.attempt_count = 1
    step.output = {"success": False, "error_code": "unsupported_operation"}
    if absent:
        step.output["execution"] = {"outcome": "not_executed", "committed": False}
    call = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        params=copy.deepcopy(step.params),
        output=copy.deepcopy(step.output),
        status="failed",
        metadata={"attempt_count": 1},
    )
    run.tool_calls.append(call)
    spec = ToolActionSpecV2(step.tool_id, step.action, read_only=read_only, idempotent=True)
    freeze_verification_contract(run, step, call, spec, {})
    bind_execution_receipt(call)
    return call


@pytest.mark.parametrize("read_only", [False, True])
def test_bound_no_effect_write_or_bound_read_can_be_replaced(read_only):
    plan, run, proposal = _fixture()
    _bound_failure(run, read_only=read_only, absent=not read_only)
    assert classify_local_failure(run, run.steps[1]).strategy == "redecompose"
    assert validate_and_apply_revision(plan, PlanRevision.model_validate(proposal), run).nodes


@pytest.mark.parametrize(
    "tamper", ["receipt", "contract", "prior_unknown", "unbound", "idempotence_only"]
)
def test_attempted_writes_require_all_original_bound_no_effect_receipts(tamper):
    plan, run, proposal = _fixture()
    call = _bound_failure(run, absent=tamper != "idempotence_only")
    if tamper == "receipt":
        call.output["execution"]["committed"] = True
    elif tamper == "contract":
        call.metadata["verification_contract"]["read_only"] = True
    elif tamper == "unbound":
        call.metadata.pop("verification_output_sha256")
    elif tamper == "prior_unknown":
        earlier = copy.deepcopy(call)
        earlier.call_id = "prior-attempt"
        earlier.output = {"outcome": "unknown"}
        run.tool_calls.insert(0, earlier)
    _reject(plan, run, proposal, "reconciliation_required")
    assert classify_local_failure(run, run.steps[1]).strategy == "reconcile"


def test_missing_receipt_after_started_attempt_is_unknown_even_if_step_is_idempotent():
    plan, run, proposal = _fixture()
    run.steps[1].attempt_count = 1
    _reject(plan, run, proposal, "reconciliation_required")


def test_revision_cannot_rename_unrelated_pending_work_or_persist_nonfinite_json():
    plan, run, proposal = _fixture()
    proposal["replacements"] = {"independent": ["lookup", "assemble"]}
    proposal["output_sources"] = {"independent": "assemble"}
    _reject(plan, run, proposal, "unrelated_replacement")
    plan, run, proposal = _fixture()
    proposal["nodes"][0]["params"] = {"amount": float("inf")}
    _reject(plan, run, proposal, "invalid_revision_payload")


def test_retired_node_identity_cannot_be_recycled():
    plan, run, proposal = _fixture()
    run.steps.append(AgentStep("lookup", "old", "write", status="skipped"))
    _reject(plan, run, proposal, "node_identity_reused")


def test_missing_required_downstream_output_field_fails_even_for_legacy_schema():
    plan, run, proposal = _fixture()
    plan.metadata.clear()
    proposal["contracts"]["assemble"]["output_schema"] = {
        "type": "object",
        "properties": {"result": {"type": "string"}},
    }
    _reject(plan, run, proposal, "incompatible_output")


def test_branch_routing_moves_to_one_entry_and_replacement_output():
    plan, run, proposal = _fixture()
    plan.nodes[0].branches = [Branch("broken", {"key": "found", "equals": True})]
    plan.nodes[1].next = "consumer"
    result = validate_and_apply_revision(plan, PlanRevision.model_validate(proposal), run)
    nodes = {node.node_id: node for node in result.nodes}
    assert nodes["done"].branches[0].target == "lookup"
    assert nodes["done"].branches[0].condition == {"key": "found", "equals": True}
    assert nodes["assemble"].next == "consumer"


def test_original_approval_obligations_follow_all_replacements_and_other_high_risk_nodes():
    plan, run, proposal = _fixture()
    plan.metadata["approval_required_node_ids"] = ["broken", "independent"]
    plan.nodes[1].risk = plan.nodes[3].risk = "high"
    run.steps[1].risk = run.steps[3].risk = "high"
    revision = PlanRevision.model_validate(proposal)
    candidate = validate_and_apply_revision(plan, revision, run)
    assert candidate.metadata["approval_required_node_ids"] == ["lookup", "assemble", "independent"]
    assert {node.node_id: node.risk for node in candidate.nodes} == {
        "done": "low",
        "consumer": "low",
        "independent": "high",
        "lookup": "high",
        "assemble": "high",
    }
    assert all(node.risk == "low" for node in revision.nodes)
    assert plan.metadata["approval_required_node_ids"] == ["broken", "independent"]


def test_branch_entry_ambiguity_and_overridden_routes_are_rejected():
    plan, run, proposal = _fixture()
    plan.nodes[0].next = "broken"
    proposal["nodes"][1]["depends_on"] = []
    _reject(plan, run, proposal, "ambiguous_branch_entry")
    plan, run, proposal = _fixture()
    plan.nodes[1].next = "consumer"
    proposal["nodes"][1]["next"] = "independent"
    _reject(plan, run, proposal, "routing_contract_changed")


def test_fingerprint_rejects_renamed_cosmetic_plans_but_distinguishes_actual_new_work():
    plan = PlanGraph(
        "p1",
        "goal",
        nodes=[
            _node("a", params={"sku": "x"}),
            _node("b", ["a"], params={"value": "{{a.result}}"}),
        ],
    )
    same = PlanGraph(
        "p2",
        "rephrased",
        nodes=[
            _node(
                "second", ["first"], params={"value": "{{first.result}}"}, description="cosmetic"
            ),
            _node("first", params={"sku": "x"}),
        ],
    )
    assert plan_fingerprint(plan) == plan_fingerprint(same)
    same.metadata["node_contracts"] = {
        "second": {"acceptance": ["Better wording without new work"], "output_schema": SCHEMA}
    }
    assert plan_fingerprint(plan) == plan_fingerprint(same)
    same.nodes[0].params["value"] = "{{ outputs.steps.first.result }}"
    same.nodes[0].depends_on.append("first")
    assert plan_fingerprint(plan) == plan_fingerprint(same)
    same.nodes[1].params["sku"] = "y"
    assert plan_fingerprint(plan) != plan_fingerprint(same)
    same.nodes[1].params["sku"] = "x"
    same.nodes[1].branches = [Branch("second", {"key": "found", "equals": True})]
    assert plan_fingerprint(plan) != plan_fingerprint(same)


def test_model_cannot_gate_unrelated_nodes_or_skip_new_required_nodes():
    plan, run, proposal = _fixture()
    proposal["nodes"][0]["branches"] = [
        {"target": "independent", "condition": {"key": "never", "equals": True}}
    ]
    _reject(plan, run, proposal, "routing_contract_changed")


def test_schema_dtos_reject_authority_injection_and_cost_coercion():
    _plan, _run, proposal = _fixture()
    for patch in ({"tenant_id": "another"}, {"estimated_cost_units": True}, {"base_version": "0"}):
        with pytest.raises(ValidationError):
            PlanRevision.model_validate({**proposal, **patch})


def test_verified_results_are_bound_to_original_input_and_receipt(monkeypatch):
    from app.application.agent_orchestrator.result_verification import (
        bind_execution_receipt,
        freeze_verification_contract,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2

    step = AgentStep(
        "read",
        "sample",
        "query",
        idempotent=True,
        status="completed",
        params={"key": "x"},
        output={"success": True, "result": "x"},
    )
    call = ToolCall(
        step.step_id,
        step.node_id,
        step.tool_id,
        step.action,
        params=copy.deepcopy(step.params),
        output=copy.deepcopy(step.output),
        status="completed",
    )
    context = {"user_id": "u", "actor_id": "u", "tenant_id": "t"}
    run = AgentRun(
        user_id="u",
        message="g",
        steps=[step],
        tool_calls=[call],
        metadata={"runtime_context": context},
        artifacts=[AgentArtifact("table", metadata={"call_id": call.call_id, "sha256": "a" * 64})],
    )
    assert frozen_verified_results(run) == []
    spec = ToolActionSpecV2(
        "sample", "query", read_only=True, idempotent=True, output_schema=SCHEMA
    )
    freeze_verification_contract(run, step, call, spec, context)
    bind_execution_receipt(call)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **kwargs: {
            "status": "verified",
            "code": "fixture_source_matched",
            "checks": [
                {
                    "check_id": "source",
                    "status": "passed",
                    "source": "independent_fixture",
                    "evidence": {"record": "x"},
                }
            ],
        },
    )
    assert (
        verify_step_result(run=run, step=step, call=call, context=context)["status"] == "verified"
    )
    frozen = frozen_verified_results(run)
    assert len(frozen) == 1 and frozen[0]["call_id"] == call.call_id
    assert frozen[0]["artifacts"][0]["metadata"]["sha256"] == "a" * 64
    run.metadata["compensated_node_ids"] = [step.node_id]
    assert frozen_verified_results(run) == []
    run.metadata.pop("compensated_node_ids")
    step.params["key"] = "changed"
    assert frozen_verified_results(run) == []
    assert frozen[0]["input_digest"] != ""
