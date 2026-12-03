"""Plan takeover validates before dispatch and preserves dependency order."""

from unittest.mock import patch

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.workflow.workflow_types import (
    Branch,
    PlanGraph,
    WorkflowNode,
    step_plan_nodes,
    validate_plan_graph,
)
from app.infrastructure.workflow.langgraph_runtime import XCAGILangGraphRuntime as WorkflowEngine


@pytest.fixture(autouse=True)
def _allow_synthetic_test_actor(monkeypatch):
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_permission.actor_tool_denial",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor._reviewed_query_tenant",
        lambda *_args, **_kwargs: (None, None),
    )
    # Graph-only runs dispatch synthetic results; independent readback is
    # covered by the result-verification suites.
    monkeypatch.setattr(
        "app.application.agent_orchestrator.verification_readback.verify_independent_result",
        lambda **_kwargs: {
            "status": "verified",
            "code": "result_verified",
            "checks": [
                {
                    "check_id": "business_read",
                    "status": "passed",
                    "source": "business_db",
                    "evidence": {"scope": "independent_read"},
                }
            ],
        },
    )
    # These graph-only actors have no live account. Mirror the synthetic
    # permission stub at discovery while retaining the actual digest comparison.
    monkeypatch.setattr(
        "app.application.capability_catalog.authorized_tool_specs",
        lambda _context, *, include_aiopen=False, specs=None: specs or {},
    )


def node(name, deps=()):
    return WorkflowNode(
        node_id=name,
        tool_id="business_db",
        action="read",
        params={"entity": "products", "keyword": name},
        risk="low",
        idempotent=True,
        depends_on=list(deps),
    )


def run_plan(plan, *, tool_executor=None):
    return AgentOrchestrator(
        repository=InMemoryAgentRunRepository(), tool_executor=tool_executor
    ).start_run_from_plan(user_id="test", message="read products", plan=plan)


class _PlanTestExecutor:
    def __init__(self, dispatch):
        self.dispatch = dispatch

    def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
        return self.dispatch(step.tool_id, step.action, dict(step.params or {}))


def test_permuted_dag_executes_dependencies_first(local_tools):
    parent, child = node("parent"), node("child", ["parent"])
    for nodes in ([child, parent], [parent, child]):
        calls = []
        with patch(
            "app.application.facades.tools_facade.execute_registered_workflow_tool",
            side_effect=lambda *a, **kw: (
                calls.append(kw.get("params", a[2] if len(a) > 2 else {}))
                or {"success": True, "data": [{"model_number": "5003"}]}
            ),
        ):
            run = run_plan(PlanGraph(plan_id="dag", intent="test", nodes=nodes))
        assert run.status == "completed", (run.error, [s.error for s in run.steps], calls)
        assert [s.node_id for s in run.steps] == ["parent", "child"]
        assert len(calls) == 2


@pytest.mark.parametrize(
    "nodes",
    [[], [node("a", ["b"]), node("b", ["a"])], [node("a", ["missing"])], [node("a"), node("a")]],
)
def test_invalid_graph_has_zero_side_effects_across_runtimes(nodes):
    plan = PlanGraph(plan_id="invalid", intent="test", nodes=nodes)
    assert validate_plan_graph(plan)
    with patch("app.application.facades.tools_facade.execute_registered_workflow_tool") as dispatch:
        run = run_plan(plan)
    assert run.status == "blocked" and run.error
    dispatch.assert_not_called()
    calls = []
    with pytest.raises(ValueError):
        WorkflowEngine(tool_dispatcher=lambda *a: calls.append(a)).run(plan)
    assert calls == []


@pytest.mark.parametrize("cycle", [False, True])
def test_deep_mixed_dependency_graph_is_checked_without_recursion(cycle):
    # A long deterministic plan must be accepted/rejected before dispatch,
    # rather than crashing the worker inside the former recursive cycle check.
    nodes = [node(f"n{index}") for index in range(6000)]
    for index, current in enumerate(nodes[1:], 1):
        previous = nodes[index - 1]
        if index % 3 == 0:
            current.depends_on = [previous.node_id]
        elif index % 3 == 1:
            previous.next = current.node_id
        else:
            previous.branches = [Branch(current.node_id, {"key": "success", "equals": True})]
    if cycle:
        nodes[0].depends_on = [nodes[-1].node_id]
    plan = PlanGraph(plan_id="deep-plan", intent="read", nodes=nodes[::-1])
    ordered, error = step_plan_nodes(plan)
    if cycle:
        assert error and "形成环" in error
        assert ordered == []
        with patch(
            "app.application.facades.tools_facade.execute_registered_workflow_tool"
        ) as dispatch:
            run = run_plan(plan)
        assert run.status == "blocked"
        dispatch.assert_not_called()
    else:
        assert error is None
        assert [item.node_id for item in ordered] == [item.node_id for item in nodes]


def test_topological_layers_keep_declared_order_and_all_prerequisites():
    first, second, child, final = [node(name) for name in ("first", "second", "child", "final")]
    child.depends_on = ["first"]
    final.depends_on = ["child", "second"]
    first.next = "child"
    plan = PlanGraph(plan_id="layers", intent="read", nodes=[final, second, child, first])
    ordered, error = step_plan_nodes(plan)
    assert error is None
    assert [item.node_id for item in ordered] == ["second", "first", "child", "final"]


@pytest.mark.parametrize("available,chosen", [(True, "yes"), (False, "no")])
@pytest.mark.parametrize("reverse", [False, True])
def test_conditional_plan_executes_only_selected_branch(available, chosen, reverse, local_tools):
    first = node("first")
    first.branches = [Branch(target="yes", condition={"key": "available", "equals": True})]
    first.next = "no"
    nodes = [first, node("yes"), node("no"), node("after_no", ["no"])]
    plan = PlanGraph(plan_id="conditional", intent="test", nodes=nodes[::-1] if reverse else nodes)
    calls = []

    def dispatch(tool, action, params):
        calls.append(params["keyword"])
        return {"success": True, "available": available, "data": [{"model_number": "5003"}]}

    run = AgentOrchestrator(
        repository=InMemoryAgentRunRepository(), tool_executor=_PlanTestExecutor(dispatch)
    ).start_run_from_plan(user_id="test", message="read products", plan=plan)
    assert run.status == "completed", (
        run.error,
        [(s.node_id, s.status, s.error) for s in run.steps],
    )
    assert calls == (["first", "yes"] if chosen == "yes" else ["first", "no", "after_no"]), (
        run.status,
        run.error,
        [(s.node_id, s.status, s.error, s.output) for s in run.steps],
    )
    assert (
        next(s for s in run.steps if s.node_id == ("no" if chosen == "yes" else "yes")).status
        == "skipped"
    )


def test_unmatched_branch_without_default_has_no_side_effects(local_tools):
    first = node("first")
    first.branches = [Branch(target="yes", condition={"key": "available", "equals": True})]
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value={"success": True, "data": [{"model_number": "5003"}], "available": False},
    ) as dispatch:
        run = run_plan(PlanGraph(plan_id="no-match", intent="test", nodes=[node("yes"), first]))
    assert run.status == "completed"
    assert dispatch.call_count == 1


def test_branch_decision_survives_approval_and_repository_round_trip(
    local_tools,
):
    import json

    from app.application.agent_orchestrator.run_models import agent_run_from_dict

    first = node("first")
    first.next = "no"
    first.branches = [Branch(target="yes", condition={"key": "available", "equals": True})]
    yes = node("yes")
    plan = PlanGraph(
        plan_id="approval",
        intent="test",
        nodes=[node("no"), yes, first],
        metadata={"approval_required_node_ids": ["yes"]},
    )
    repo = InMemoryAgentRunRepository()
    calls = []

    def dispatch(tool, action, params):
        calls.append(params["keyword"])
        return {"success": True, "data": [{"model_number": "5003"}], "available": True}

    runner = AgentOrchestrator(repository=repo, tool_executor=_PlanTestExecutor(dispatch))
    run = runner.start_run_from_plan(
        user_id="owner",
        message="test",
        auto_execute=False,
        plan=plan,
    )
    runner._execute_ready_steps(run, runtime_context={})
    assert run.status == "waiting_user", (
        run.error,
        [(s.node_id, s.status, s.error) for s in run.steps],
    )
    repo.save(agent_run_from_dict(json.loads(json.dumps(run.to_dict()))))
    resumed_runner = AgentOrchestrator(repository=repo, tool_executor=_PlanTestExecutor(dispatch))
    with patch(
        "app.application.workflow.approval_persistence.load_workflow_snapshot_for_execution",
        return_value={
            "agent_run_id": run.run_id,
            "approved_step_id": "yes",
            "plan": run.metadata["plan"],
        },
    ):
        restored = resumed_runner.continue_run(
            run.run_id,
            approved_step_id="yes",
            approved_by="owner",
            approval_request_id="approval-request",
        )
    assert restored.status == "completed"
    assert calls == ["first", "yes"]


def test_failed_router_never_dispatches_any_branch(local_tools):
    first = node("first")
    first.next = "next"
    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        return_value={"success": False, "message": "failed"},
    ) as dispatch:
        run = run_plan(
            PlanGraph(plan_id="failed-router", intent="test", nodes=[node("next"), first])
        )
    assert run.status == "failed"
    assert dispatch.call_count == 1


@pytest.mark.parametrize(
    "shape", ["nested", "prerequisite", "descendant", "diamond", "hard_join", "shared"]
)
@pytest.mark.parametrize("runtime", ["agent", "workflow"])
def test_control_and_data_dependency_parity(shape, runtime, local_tools):
    root, yes, no, end = [node(name) for name in ("root", "yes", "no", "end")]
    root.next = "yes"
    root.branches = [Branch("no", {"key": "available", "equals": False})]
    nodes, expected = [root, no, yes], {"root", "yes"}
    if shape == "nested":
        no.next = "end"
    elif shape == "prerequisite":
        root.depends_on = ["end"]
        expected.add("end")
    elif shape in {"descendant", "hard_join"}:
        end.depends_on = ["no"] if shape == "descendant" else ["yes", "no"]
    elif shape == "diamond":
        yes.next = no.next = "end"
        expected.add("end")
    else:
        root.branches = [Branch("end", {"key": "available", "equals": False})]
        no.next = "end"
        expected.update({"no", "end"})
    plan = PlanGraph(plan_id=shape, intent="test", nodes=[end, *nodes])
    calls = []

    def dispatch(tool_id, action, params):
        calls.append(params["keyword"])
        return {"success": True, "available": True, "data": [{"model_number": "5003"}]}

    with patch(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        side_effect=dispatch,
    ):
        result = (
            run_plan(plan)
            if runtime == "agent"
            else WorkflowEngine(dispatch).run(plan, parallel=False)
        )
    assert (result.status == "completed") if runtime == "agent" else result.success
    assert set(calls) == expected and len(calls) == len(expected)
    if shape == "prerequisite":
        assert calls.index("end") < calls.index("root") < calls.index("yes")


def test_conditional_checkpoint_resumes_without_replaying_completed_calls():
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    root, yes, no = [node(name) for name in ("root", "yes", "no")]
    root.next = "yes"
    root.branches = [Branch("no", {"key": "available", "equals": False})]
    calls, cp = [], WorkflowCheckpointer()

    def dispatch(tool_id, action, params):
        calls.append(params["keyword"])
        return {"success": True, "available": True}

    engine = WorkflowEngine(dispatch)
    plan = PlanGraph(plan_id="resume", intent="test", nodes=[root, yes, no])
    assert engine.run(plan, checkpointer=cp, parallel=False).success
    checkpoint = cp.list_checkpoints(plan.plan_id)[-1]
    assert engine.resume_run(
        plan, checkpoint["checkpoint_id"], checkpointer=cp, parallel=False
    ).success
    assert calls == ["root", "yes"]


def test_router_progress_is_checkpointed_before_downstream_failure():
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    root, write, fail = [node(name) for name in ("root", "write", "fail")]
    root.next, write.next = "write", "fail"
    cp = WorkflowCheckpointer()
    engine = WorkflowEngine(
        lambda tool_id, action, params: {"success": params["keyword"] != "fail"}
    )
    plan = PlanGraph(plan_id="failure", intent="test", nodes=[root, write, fail])
    assert not engine.run(plan, checkpointer=cp, max_retries=0, parallel=False).success
    assert cp.list_checkpoints(plan.plan_id)[-1]["executed_nodes"] == ["root", "write"]


@pytest.mark.parametrize("failure", ["read", "write1", "write2"])
def test_batch_failure_stops_writes_and_preserves_successful_progress(failure):
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    names = ["read", "write1", "write2"]
    nodes = [node(name) for name in names]
    for item in nodes[1:]:
        item.risk, item.idempotent = "high", False
    calls, cp = [], WorkflowCheckpointer()

    def dispatch(tool_id, action, params):
        calls.append(params["keyword"])
        return {"success": params["keyword"] != failure}

    plan = PlanGraph(plan_id="batch-failure", intent="test", nodes=nodes)
    result = WorkflowEngine(dispatch).run(plan, checkpointer=cp, max_retries=0, parallel=False)
    assert not result.success
    assert calls == names[: names.index(failure) + 1]
    checkpoints = cp.list_checkpoints(plan.plan_id)
    if failure == "read":
        assert checkpoints == []
    else:
        assert set(checkpoints[-1]["executed_nodes"]) == set(names[: names.index(failure)])


@pytest.mark.parametrize("outputs", [{}, {"root": None}, None])
def test_resume_missing_router_evidence_fails_closed(outputs):
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    root, yes = node("root"), node("yes")
    root.next = "yes"
    plan = PlanGraph(plan_id="missing-evidence", intent="test", nodes=[root, yes])
    cp, calls = WorkflowCheckpointer(), []
    checkpoint = cp.save_checkpoint(plan.plan_id, 1, {"node_outputs": outputs}, ["root"])
    result = WorkflowEngine(lambda *args: calls.append(args)).resume_run(
        plan, checkpoint, checkpointer=cp, parallel=False
    )
    assert not result.success and calls == []


@pytest.mark.parametrize("parallel", [False, True])
def test_partial_read_resume_preserves_each_attempt_output(parallel):
    from app.application.workflow.checkpointer import WorkflowCheckpointer

    # A serial graph executes the successful sibling first; parallel graphs
    # prove that a successful member of a mixed superstep is still checkpointed.
    plan = PlanGraph(plan_id="partial-read", intent="test", nodes=[node("good"), node("bad")])
    cp = WorkflowCheckpointer()
    engine = WorkflowEngine(lambda tool_id, action, params: {"success": params["keyword"] != "bad"})
    assert not engine.run(plan, checkpointer=cp, parallel=parallel, max_retries=0).success
    checkpoint = cp.latest_checkpoint(plan.plan_id)
    assert checkpoint["executed_nodes"] == ["good"]
    calls = []

    def dispatch(tool_id, action, params):
        calls.append(params["keyword"])
        return {"success": True}

    engine = WorkflowEngine(dispatch)
    assert engine.resume_run(
        plan, checkpoint["checkpoint_id"], checkpointer=cp, parallel=parallel
    ).success
    assert calls == ["bad"]
    replay = engine.replay_run(plan.plan_id, checkpointer=cp)
    attempts = [result for result in replay.node_results if result.node_id == "bad"]
    expected = [(False, False), (True, True)] if parallel else [(True, True)]
    assert [(result.success, result.output["success"]) for result in attempts] == expected


@pytest.mark.parametrize("select_shared", [True, False])
def test_local_router_failure_preserves_alternative_route(select_shared):
    bad, good, shared, alternate = [node(name) for name in ("bad", "good", "shared", "alternate")]
    bad.next = "shared"
    good.branches = [Branch(target="shared", condition={"key": "selected", "equals": True})]
    good.next = "alternate"
    mandatory = node("mandatory", ["bad"])
    calls = []

    def dispatch(tool_id, action, params):
        name = params["keyword"]
        calls.append(name)
        if name == "bad":
            return {"success": False, "error_code": "business_rule"}
        return {"success": True, "selected": select_shared}

    plan = PlanGraph(
        plan_id="local-route-failure",
        intent="test",
        nodes=[bad, good, shared, alternate, mandatory],
    )
    result = WorkflowEngine(dispatch).run(plan, max_retries=0)
    assert not result.success
    assert calls == ["bad", "good", "shared" if select_shared else "alternate"]
    status = result.final_context["workflow_status"]
    assert status["failed_nodes"] == ["bad"]
    assert status["completed_nodes"] == sorted(calls[1:])
    assert "mandatory" in status["blocked_nodes"]
    assert "mandatory" not in calls


def test_local_failure_with_multiple_affected_routers_blocks_shared_target():
    root, left, right, shared, independent = [
        node(name) for name in ("root", "left", "right", "shared", "independent")
    ]
    left.depends_on = ["root"]
    right.depends_on = ["root"]
    left.next = right.next = "shared"
    calls = []

    def dispatch(tool_id, action, params):
        name = params["keyword"]
        calls.append(name)
        if name == "root":
            return {"success": False, "error_code": "business_rule"}
        return {"success": True}

    plan = PlanGraph(
        plan_id="all-routes-affected",
        intent="test",
        nodes=[root, left, right, shared, independent],
    )
    result = WorkflowEngine(dispatch).run(plan, max_retries=0)
    assert not result.success
    assert calls == ["root", "independent"]
    assert result.final_context["workflow_status"]["blocked_nodes"] == ["left", "right", "shared"]


def test_unknown_router_failure_does_not_release_independent_work():
    bad, good, shared = [node(name) for name in ("bad", "good", "shared")]
    bad.next = good.next = "shared"
    calls = []

    def dispatch(tool_id, action, params):
        calls.append(params["keyword"])
        return {"success": False, "outcome": "unknown", "reconciliation_required": True}

    plan = PlanGraph(plan_id="unknown-route", intent="test", nodes=[bad, good, shared])
    result = WorkflowEngine(dispatch).run(plan, max_retries=0)
    assert not result.success
    assert calls == ["bad"]
    assert result.final_context["workflow_status"]["reconciliation_required_nodes"] == ["bad"]


@pytest.mark.parametrize(
    "output",
    [
        {"success": True, "requires_confirmation": True},
        {"success": True, "requires_approval": True},
        {"success": True, "requires_user_decision": True},
        {"success": True, "execution_accepted": True},
        {"success": True, "outcome": "unknown"},
    ],
)
def test_unsettled_success_never_counts_as_completed(output):
    assert not WorkflowEngine._settled_node_success(True, output)
    assert WorkflowEngine._settled_node_success(True, {"success": True})


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "flag", ["requires_confirmation", "requires_approval", "requires_user_decision"]
)
def test_interaction_receipt_never_releases_dependent_node(parallel, nested, flag):
    waiting, dependent = node("waiting"), node("dependent", ["waiting"])
    calls = []

    def dispatch(tool_id, action, params):
        calls.append(params["keyword"])
        if params["keyword"] == "waiting":
            receipt = {"success": True, flag: True}
            return {"success": True, "result": receipt} if nested else receipt
        return {"success": True}

    plan = PlanGraph(plan_id="decision-wait", intent="test", nodes=[waiting, dependent])
    result = WorkflowEngine(dispatch).run(plan, max_retries=0, parallel=parallel)
    assert not result.success
    assert calls == ["waiting"]
    expected = "waiting_approval" if flag == "requires_approval" else "waiting_user"
    assert result.final_context["workflow_status"]["state"] == expected
    assert result.final_context["workflow_status"]["waiting_node_ids"] == ["waiting"]


@pytest.mark.parametrize("parallel", [False, True])
def test_local_failure_keeps_user_decision_unsettled(parallel):
    bad, waiting, dependent = node("bad"), node("waiting"), node("dependent", ["waiting"])
    calls = []

    def dispatch(tool_id, action, params):
        name = params["keyword"]
        calls.append(name)
        if name == "bad":
            return {"success": False, "error_code": "business_rule"}
        if name == "waiting":
            return {"success": True, "requires_user_decision": True}
        return {"success": True}

    plan = PlanGraph(plan_id="failure-decision", intent="test", nodes=[bad, waiting, dependent])
    result = WorkflowEngine(dispatch).run(plan, max_retries=0, parallel=parallel)
    assert not result.success
    assert set(calls) == {"bad", "waiting"}
    status = result.final_context["workflow_status"]
    assert status["completed_nodes"] == []
    assert status["failed_nodes"] == ["bad"]
    assert "waiting" in status["remaining_nodes"]
    assert "dependent" in status["remaining_nodes"]
