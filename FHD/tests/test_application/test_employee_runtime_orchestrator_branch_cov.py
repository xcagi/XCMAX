"""Employee dependency graphs execute through the single AgentRun runtime."""

from unittest.mock import MagicMock, patch

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.employee_runtime.orchestrator import (
    EmployeeOrchestrator,
    _resolve_depends_on,
    build_global_collaboration_graph,
)
from app.domain.employee.collaboration_graph import CollaborationGraph


def test_resolve_depends_on_prefers_config_and_deduplicates():
    assert _resolve_depends_on(
        {"depends_on": ["manifest"]},
        {"collaboration": {"depends_on": [" dep-a ", "dep-a", "dep-b", None]}},
    ) == ["dep-a", "dep-b"]


def test_resolve_depends_on_falls_back_to_manifest():
    assert _resolve_depends_on({"depends_on": ["m1", "m2"]}, {}) == ["m1", "m2"]


def test_build_global_graph_uses_installed_employee_packs():
    with (
        patch(
            "app.application.employee_runtime.orchestrator.list_installed_pack_records",
            return_value=[{"pack_id": "root", "manifest": {"depends_on": ["worker"]}}],
        ),
        patch(
            "app.application.employee_runtime.orchestrator.parse_employee_config_v2",
            return_value={},
        ),
    ):
        graph = build_global_collaboration_graph()
    assert graph.edges == {"root": ["worker"]}


def test_plan_uses_registered_employee_context_action_and_dependency_edges():
    graph = CollaborationGraph()
    graph.add("root", ["worker"])
    graph.add("worker", [])

    plan = EmployeeOrchestrator(graph).build_plan("root", "check inventory")

    assert plan is not None
    assert [(n.tool_id, n.action) for n in plan.nodes] == [
        ("employee", "context"),
        ("employee", "context"),
    ]
    assert plan.nodes[1].depends_on == [plan.nodes[0].node_id]
    assert plan.nodes[0].params["employee_id"] == "worker"
    assert plan.nodes[1].params["task"] == "check inventory"


def test_run_without_dependencies_skips():
    result = EmployeeOrchestrator(CollaborationGraph()).run_with_dependencies("root", "task")
    assert result == {"skipped": True, "reason": "no depends_on", "employee_id": "root"}


def test_run_requires_authenticated_actor_before_creating_agent_run():
    graph = CollaborationGraph()
    graph.add("root", ["worker"])
    graph.add("worker", [])
    result = EmployeeOrchestrator(graph).run_with_dependencies("root", "task")
    assert result["success"] is False
    assert result["error_code"] == "employee_actor_required"


def _collaboration_run(*, status="completed", omit_root=False):
    orchestrator = MagicMock()

    def start(*, user_id, message, plan, runtime_context, auto_execute):
        assert auto_execute is True
        steps = [
            AgentOrchestrator._step_from_node(node)
            for node in plan.nodes
            if not (omit_root and node.params["employee_id"] == "root")
        ]
        for step in steps:
            step.status = status
            if status == "completed":
                step.output = {"success": True, "employee_id": step.params["employee_id"]}
        return AgentRun(
            user_id=user_id,
            message=message,
            status=status,
            plan_id=plan.plan_id,
            error="tool failure" if status == "failed" else None,
            steps=steps,
            final_output={"node_outputs": {step.node_id: dict(step.output) for step in steps}},
            metadata={"runtime_context": runtime_context},
        )

    orchestrator.start_run_from_plan.side_effect = start
    return orchestrator


def test_run_with_dependencies_uses_agent_run_and_returns_receipts():
    graph = CollaborationGraph({"root": ["worker"], "worker": []})
    orchestrator = _collaboration_run()
    with patch("app.application.agent_orchestrator.AgentOrchestrator", return_value=orchestrator):
        result = EmployeeOrchestrator(graph).run_with_dependencies(
            "root",
            "task",
            include_root=False,
            runtime_context={
                "user_id": 7,
                "tenant_id": 1,
                "run_id": "parent-1",
                "task_id": "task-1",
            },
        )
    assert result["success"] is True
    orchestrator.start_run_from_plan.assert_called_once()
    original = orchestrator.start_run_from_plan.call_args.kwargs
    [worker] = original["plan"].nodes
    assert result["node_outputs"] == {worker.node_id: {"success": True, "employee_id": "worker"}}
    assert original["runtime_context"]["parent_run_id"] == "parent-1"
    parent_id, child = orchestrator.attach_child_run.call_args.args
    assert parent_id == "parent-1" and child.run_id == result["agent_run_id"]


def test_failed_agent_run_is_not_reported_as_success():
    graph = CollaborationGraph({"root": ["worker"], "worker": []})
    orchestrator = _collaboration_run(status="failed")
    with patch("app.application.agent_orchestrator.AgentOrchestrator", return_value=orchestrator):
        result = EmployeeOrchestrator(graph).run_with_dependencies(
            "root", "task", runtime_context={"user_id": 7, "tenant_id": 1}
        )
    assert result["success"] is False
    assert result["message"] == "tool failure"
    assert result["node_results"][0]["success"] is False


def test_default_collaboration_requires_complete_root_and_worker_receipts():
    graph = CollaborationGraph({"root": ["worker"], "worker": []})
    runtime = EmployeeOrchestrator(graph)
    context = {"user_id": 7, "tenant_id": 1}
    orchestrator = _collaboration_run()
    with patch("app.application.agent_orchestrator.AgentOrchestrator", return_value=orchestrator):
        result = runtime.run_with_dependencies("root", "task", runtime_context=context)
    plan = orchestrator.start_run_from_plan.call_args.kwargs["plan"]
    assert [node.params["employee_id"] for node in plan.nodes] == ["worker", "root"]
    assert set(result["node_outputs"]) == {node.node_id for node in plan.nodes}
    assert result["success"] is True

    with patch(
        "app.application.agent_orchestrator.AgentOrchestrator",
        return_value=_collaboration_run(omit_root=True),
    ):
        missing_root = runtime.run_with_dependencies("root", "task", runtime_context=context)
    assert missing_root["success"] is False
    assert missing_root["error_code"] == "employee_collaboration_incomplete"
    assert missing_root["node_outputs"] == {}
