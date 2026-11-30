"""Host facts gate even simple read graphs through the original LangGraph runtime."""

import copy

import pytest

from app.application.agent_orchestrator.dependency_runtime import (
    dependency_context,
    ready_after_wait,
)
from app.application.agent_orchestrator.result_verification import (
    bind_execution_receipt,
    freeze_verification_contract,
    verify_step_result,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import Branch, PlanGraph, WorkflowNode, plan_to_dict
from app.infrastructure.workflow.langgraph_runtime import XCAGILangGraphRuntime, _ReadersWriterGate


def observed_read(*, verified):
    nodes = [
        WorkflowNode(
            identity,
            "business_db",
            "read",
            params={"entity": "products", "keyword": identity},
            risk="low",
            idempotent=True,
            depends_on=[] if identity == "source" else ["source"],
        )
        for identity in ("source", "consumer")
    ]
    assert all(_ReadersWriterGate.is_reader(node) for node in nodes)
    plan = PlanGraph("read-guard", "read", nodes=nodes)
    steps = [
        AgentStep(
            node.node_id,
            node.tool_id,
            node.action,
            params=copy.deepcopy(node.params),
            status="completed" if node.node_id == "source" else "pending",
        )
        for node in nodes
    ]
    original = {"success": True, "data": [{"id": 7}]}
    steps[0].output = copy.deepcopy(original)
    context = {"tenant_id": "tenant"}
    run = AgentRun(
        "owner",
        "read",
        steps=steps,
        plan_id=plan.plan_id,
        metadata={"plan": plan_to_dict(plan), "runtime_context": context},
    )
    source = steps[0]
    call = ToolCall(
        source.step_id,
        source.node_id,
        source.tool_id,
        source.action,
        params=copy.deepcopy(source.params),
        status="completed",
        output=copy.deepcopy(original),
    )
    run.tool_calls.append(call)
    freeze_verification_contract(
        run, source, call, get_tool_action_spec(source.tool_id, source.action), context
    )
    bind_execution_receipt(call)
    if verified:
        report = verify_step_result(run=run, step=source, call=call, context=context)
        assert report["accepted"] is True, report
    repository = InMemoryAgentRunRepository()
    repository.save(run)
    return plan, run, repository, original


@pytest.mark.parametrize("verified", [False, True])
def test_simple_read_graph_uses_original_verification_not_injected_output(verified):
    plan, run, repository, original = observed_read(verified=verified)
    facts = dependency_context(run, repository)
    assert facts["statuses"]["source"] == ("completed" if verified else "unknown")
    if not verified:
        assert "source" not in facts["outputs"]
    calls = []

    def dispatch(tool, action, params):
        calls.append(params["keyword"])
        return {"success": True, "data": []}

    engine = XCAGILangGraphRuntime(tool_dispatcher=dispatch)
    engine.configure_dependencies(lambda: dependency_context(run, repository))
    result = engine.run(
        plan,
        runtime_context={
            "executed": ["source"],
            # A tool's assertions cannot elevate the independent SQL verdict.
            "node_outputs": {
                "source": {**original, "verification": {"accepted": True}, "approved": True}
            },
            "node_statuses": {"source": "completed"},
            "dependency_decisions": {"consumer": {"state": "ready"}},
        },
        max_retries=0,
    )
    assert calls == (["consumer"] if verified else [])
    assert result.success is verified
    if not verified:
        assert result.final_context["dependency_decisions"]["consumer"]["state"] == "waiting"
    assert run.tool_calls[0].output == original


def test_simple_read_graph_stops_invalidated_original_fact_and_descendant():
    plan, run, repository, original = observed_read(verified=True)
    run.metadata["dependency_invalidations"] = [
        {"status": "invalid", "affected_node_ids": ["source"]}
    ]
    calls = []
    engine = XCAGILangGraphRuntime(
        tool_dispatcher=lambda tool, action, params: calls.append(params) or {"success": True}
    )
    engine.configure_dependencies(lambda: dependency_context(run, repository))
    result = engine.run(
        plan,
        runtime_context={"executed": ["source"], "node_outputs": {"source": original}},
        max_retries=0,
    )
    assert not result.success and not calls
    assert result.final_context["dependency_decisions"]["consumer"]["state"] == "invalid"
    assert run.tool_calls[0].output == original


@pytest.mark.parametrize("legacy", [False, True])
def test_v2_requires_original_receipt_while_v1_retains_explicit_compatibility(legacy):
    plan, run, repository, original = observed_read(verified=True)
    run.tool_calls = []
    plan.protocol_version = 1 if legacy else 2
    run.metadata["plan"] = plan_to_dict(plan)
    facts = dependency_context(run, repository)
    assert facts["statuses"]["source"] == ("completed" if legacy else "unknown")
    assert facts["outputs"].get("source") == (original if legacy else None)
    assert not facts["evidence"]


def test_data_condition_reads_host_output_instead_of_injected_graph_value():
    plan, run, repository, original = observed_read(verified=True)
    plan.nodes[1].condition = {
        "kind": "data",
        "source": "source",
        "path": "data.0.id",
        "equals": 999,
    }
    run.metadata["plan"] = plan_to_dict(plan)
    calls = []
    engine = XCAGILangGraphRuntime(
        tool_dispatcher=lambda tool, action, params: calls.append(params) or {"success": True}
    )
    engine.configure_dependencies(lambda: dependency_context(run, repository))
    result = engine.run(
        plan,
        runtime_context={
            "executed": ["source"],
            "node_outputs": {"source": {"success": True, "data": [{"id": 999}]}},
        },
        max_retries=0,
    )
    assert not result.success and not calls
    assert result.final_context["dependency_decisions"]["consumer"]["state"] == "blocked"
    assert run.tool_calls[0].output == original


@pytest.mark.parametrize("verified", [False, True])
def test_skipped_projection_is_recomputed_from_original_routes_before_wake_and_dispatch(verified):
    plan, run, repository, original = observed_read(verified=verified)
    source, consumer = plan.nodes
    source.branches = [Branch("consumer", {"key": "available", "equals": True})]
    consumer.depends_on = []
    run.steps[1].status = "skipped"
    joined = copy.deepcopy(consumer)
    joined.node_id, joined.params["keyword"] = "joined", "joined"
    joined.depends_on, joined.join = ["consumer"], "all_done"
    plan.nodes.insert(0, joined)
    run.steps.append(
        AgentStep("joined", joined.tool_id, joined.action, params=copy.deepcopy(joined.params))
    )
    run.metadata.update(plan=plan_to_dict(plan), dependency_wait=True)
    run.status = "blocked"
    assert ready_after_wait(run, repository) is verified
    calls = []
    engine = XCAGILangGraphRuntime(
        tool_dispatcher=lambda tool, action, params: (
            calls.append(params["keyword"]) or {"success": True, "data": []}
        )
    )
    engine.configure_dependencies(lambda: dependency_context(run, repository))
    result = engine.run(
        plan,
        runtime_context={
            "executed": ["source"],
            "blocked": ["consumer"],
            "node_outputs": {"source": original},
            "node_statuses": {"consumer": "skipped"},
        },
        max_retries=0,
    )
    assert calls == (["joined"] if verified else [])
    assert result.success is verified
    assert run.steps[1].status == "skipped"  # Pure predicates do not rewrite original ledger rows.
    assert run.tool_calls[0].output == original


@pytest.mark.parametrize("unknown", [False, True])
def test_partial_checkpoint_recovers_only_known_safe_read_failure(unknown):
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    plan, _, _, _ = observed_read(verified=True)
    source, consumer = plan.nodes
    independent = copy.deepcopy(source)
    independent.node_id, independent.params["keyword"] = "independent", "independent"
    plan.nodes.append(independent)
    # Force the shared scheduler while allowing the two original reader roots
    # to share a superstep, the partial-checkpoint crash/recovery risk.
    consumer.condition = {"kind": "status", "source": "source", "is": "completed"}
    checkpoint = WorkflowCheckpointer()
    first_calls = []

    def first_dispatch(tool, action, params):
        identity = params["keyword"]
        first_calls.append(identity)
        if identity == "source":
            return {
                "success": False,
                "error_code": "tool_timeout_unknown" if unknown else "business_rule",
                **({"outcome": "unknown", "reconciliation_required": True} if unknown else {}),
            }
        return {"success": True, "data": []}

    first = XCAGILangGraphRuntime(tool_dispatcher=first_dispatch).run(
        plan,
        checkpointer=checkpoint,
        max_retries=0,
    )
    assert not first.success and set(first_calls) == {"source", "independent"}
    saved = checkpoint.latest_checkpoint(plan.plan_id)
    assert saved["executed_nodes"] == ["independent"]
    failed = [row for row in saved["runtime_context"]["results"] if row["node_id"] == "source"]
    assert failed and failed[-1]["success"] is False
    resumed_calls = []
    resumer = XCAGILangGraphRuntime(
        tool_dispatcher=lambda tool, action, params: (
            resumed_calls.append(params["keyword"]) or {"success": True, "data": []}
        )
    )
    resumed = resumer.resume_run(
        plan,
        saved["checkpoint_id"],
        checkpointer=checkpoint,
        max_retries=0,
    )
    assert resumed_calls == ([] if unknown else ["source", "consumer"])
    assert resumed.success is (not unknown)
    assert any(
        row["node_id"] == "source" and row["success"] is False
        for row in resumed.final_context["results"]
    )
