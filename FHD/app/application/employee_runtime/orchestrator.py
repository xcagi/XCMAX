"""员工协作编排：``collaboration.depends_on`` 本地依赖图执行。

把 manifest 声明的上游依赖建模为 LangGraph DAG；上游 ``node_outputs``
注入下游 ``EmployeeAgent.run`` 输入。

仅用于 FHD 本地/桌面单机场景，不回写 MODstore duty_graph。
"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from typing import Any

from pydantic import ValidationError

from app.application.employee_runtime.loader import (
    list_installed_pack_records,
    parse_employee_config_v2,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, validate_plan_graph
from app.domain.employee.collaboration_graph import CollaborationGraph
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.subtask_contract import EmployeeAssignment, SubtaskContractError

logger = logging.getLogger(__name__)
ASSIGNMENT_PROTOCOL = "employee.assignments.v1"
_REFERENCE = re.compile(r"\{\{([^{}]+)\}\}")
_ASSIGNMENT_CONTROL_KEYS = frozenset(
    {
        "assignments",
        "children",
        "chain",
        "execute_limit",
        "runtime_context",
        "user_id",
        "tenant_id",
        "owner_id",
        "mod_id",
        "active_mod_id",
        "task_id",
        "run_id",
        "agent_run_id",
        "step_id",
        "node_id",
        "parent_task_id",
        "parent_run_id",
        "root_task_id",
        "root_run_id",
        "contract_digest",
        "contract_sha256",
        "permissions",
    }
)


class CollaborationPlanError(ValueError):
    """A declared dependency graph cannot safely be admitted."""

    def __init__(self, message: str, code: str = "employee_assignment_invalid") -> None:
        super().__init__(message)
        self.code = code


def _proposal_references(value: Any, task_ids: dict[str, str]) -> Any:
    """Map already validated local references to host task identities."""
    if isinstance(value, dict):
        return {key: _proposal_references(item, task_ids) for key, item in value.items()}
    if isinstance(value, list):
        return [_proposal_references(item, task_ids) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        path = match.group(1).strip()
        while path.startswith(("node_outputs.", "outputs.", "steps.", "nodes.")):
            path = path.split(".", 1)[1]
        source = re.split(r"[.\[]", path, maxsplit=1)[0]
        return "{{" + task_ids[source] + path[len(source) :] + "}}"

    return _REFERENCE.sub(replace, value)


def _request_scope(employee_id: str, task: str, context: dict[str, Any]) -> dict[str, Any]:
    """Only host execution fields scope proposal-local task IDs."""
    return {
        "employee_id": employee_id,
        "task": task,
        **{
            key: str(context.get(key) or "")
            for key in (
                "user_id",
                "tenant_id",
                "mod_id",
                "session_id",
                "conversation_id",
                "task_id",
                "run_id",
                "agent_run_id",
                "step_id",
                "node_id",
            )
        },
    }


def _bound_plan_id(plan: PlanGraph, context: dict[str, Any]) -> str:
    return (
        "emp-collab-"
        + canonical_digest(
            {
                "scope": _request_scope(
                    str(plan.metadata["root_employee_id"]), str(plan.metadata["objective"]), context
                ),
                "include_root": plan.metadata["include_root"],
                "nodes": [
                    {
                        "node_id": node.node_id,
                        "depends_on": node.depends_on,
                        "tool_id": node.tool_id,
                        "action": node.action,
                    }
                    for node in plan.nodes
                ],
            }
        )[:32]
    )


def _collaboration_failure(employee_id: str, code: str, message: str) -> dict[str, Any]:
    return {
        "skipped": False,
        "employee_id": employee_id,
        "success": False,
        "error_code": code,
        "message": message,
        "node_outputs": {},
        "node_results": [],
    }


def _resolve_depends_on(manifest: dict[str, Any], config: dict[str, Any]) -> list[str]:
    deps: list[str] = []
    collab = config.get("collaboration") if isinstance(config.get("collaboration"), dict) else {}
    if not isinstance(collab, dict):
        collab = {}
    for item in collab.get("depends_on") or []:
        s = str(item or "").strip()
        if s:
            deps.append(s)
    if not deps:
        for item in manifest.get("depends_on") or []:
            s = str(item or "").strip()
            if s:
                deps.append(s)
    return list(dict.fromkeys(deps))


def build_global_collaboration_graph() -> CollaborationGraph:
    """从已安装员工包构建全局 depends_on 图。"""
    graph = CollaborationGraph()
    for pack in list_installed_pack_records():
        manifest = pack.get("manifest") or {}
        pid = str(pack.get("pack_id") or manifest.get("id") or "").strip()
        if not pid:
            continue
        cfg = parse_employee_config_v2(manifest)
        graph.add(pid, _resolve_depends_on(manifest, cfg))
    return graph


class EmployeeOrchestrator:
    """本地员工依赖图编排器。"""

    def __init__(self, graph: CollaborationGraph | None = None) -> None:
        self.graph = graph or build_global_collaboration_graph()

    def depends_on(
        self, employee_id: str, manifest: dict[str, Any], config: dict[str, Any]
    ) -> list[str]:
        eid = str(employee_id or "").strip()
        local = _resolve_depends_on(manifest, config)
        if local:
            self.graph.add(eid, local)
        return self.graph.edges.get(eid, local)

    def build_plan(
        self,
        employee_id: str,
        task: str,
        *,
        include_root: bool = True,
        assignments: list[dict[str, Any]] | None = None,
        runtime_context: dict[str, Any] | None = None,
    ) -> PlanGraph | None:
        eid = str(employee_id or "").strip()
        scope = _request_scope(eid, task, dict(runtime_context or {}))
        if assignments is not None:
            return self._assignment_plan(eid, task, assignments, scope)
        cycle = self.graph.execution_cycle(eid)
        if cycle:
            logger.warning("employee collaboration cycle rejected")
            raise CollaborationPlanError(
                "员工协作依赖存在环，未执行任何节点", "employee_dependency_cycle"
            )
        order = self.graph.execution_order(eid)
        if len(order) <= 1:
            return None
        if any(worker not in self.graph.edges for worker in order):
            raise CollaborationPlanError(
                "员工协作依赖的员工包不存在，未执行任何节点", "employee_dependency_missing"
            )

        exec_order = order if include_root else [n for n in order if n != eid]
        if not exec_order:
            return None

        task_ids = {
            worker: "task_" + canonical_digest([scope, "context", worker])[:32]
            for worker in exec_order
        }
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        context_spec = get_tool_action_spec("employee", "context")
        if context_spec is None:
            raise CollaborationPlanError("员工上下文能力未注册")
        nodes: list[WorkflowNode] = []
        for node_eid in exec_order:
            direct_deps = [
                d for d in self.graph.edges.get(node_eid, []) if d in exec_order and d != node_eid
            ]
            nodes.append(
                WorkflowNode(
                    node_id=task_ids[node_eid],
                    tool_id="employee",
                    action="context",
                    risk=context_spec.risk,
                    idempotent=context_spec.idempotent,
                    params={
                        "employee_id": node_eid,
                        "task": (
                            task if include_root and node_eid == eid else f"上游协作：{node_eid}"
                        ),
                        "input": {
                            "invoke_mode": "collaboration_context",
                            "source": "employee_collaboration",
                            "client_surface": "employee_runtime",
                            "root_employee_id": eid,
                        },
                    },
                    depends_on=[task_ids[dependency] for dependency in direct_deps],
                    description=f"员工协作节点 {node_eid}",
                )
            )
        return PlanGraph(
            plan_id=f"emp-collab-{eid}",
            intent=f"员工 {eid} 协作编排",
            todo_steps=[f"执行 {n}" for n in exec_order],
            nodes=nodes,
            metadata={
                "root_employee_id": eid,
                "include_root": include_root,
                "objective": task,
                "employee_task_ids": task_ids,
            },
        )

    @staticmethod
    def _assignment_plan(
        employee_id: str, task: str, assignments: list[dict[str, Any]], scope: dict[str, Any]
    ) -> PlanGraph:
        from app.application.agent_orchestrator.param_references import validate_plan_references
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        if not isinstance(assignments, list) or not 1 <= len(assignments) <= 256:
            raise CollaborationPlanError("拆分提案须包含 1 至 256 个独立任务")
        try:
            proposals = [EmployeeAssignment.model_validate(item) for item in assignments]
        except (ValidationError, SubtaskContractError) as exc:
            raise CollaborationPlanError("拆分提案字段无效；未执行任何节点") from exc
        local_ids = [item.task_id for item in proposals]
        if len(set(local_ids)) != len(local_ids):
            raise CollaborationPlanError("拆分提案 task_id 不能重复")
        task_ids = {
            local_id: "task_" + canonical_digest([scope, ASSIGNMENT_PROTOCOL, local_id])[:32]
            for local_id in local_ids
        }
        spec = get_tool_action_spec("employee", "execute")
        if spec is None:
            raise CollaborationPlanError("员工执行能力未注册")
        nodes = []
        contracts = {}
        for proposal in proposals:
            if any(dependency not in task_ids for dependency in proposal.depends_on):
                raise CollaborationPlanError("拆分提案依赖的 task_id 不存在")
            if any(
                key.startswith("_") or key in _ASSIGNMENT_CONTROL_KEYS for key in proposal.input
            ):
                raise CollaborationPlanError("拆分输入不能覆盖执行身份、权限或再次提交拆分")
            params = {
                "employee_id": proposal.employee_id,
                "task": proposal.objective,
                "input": deepcopy(proposal.input),
            }
            if error := validate_plan_references(params, set(proposal.depends_on)):
                raise CollaborationPlanError(error)
            task_id = task_ids[proposal.task_id]
            nodes.append(
                WorkflowNode(
                    node_id=task_id,
                    tool_id="employee",
                    action="execute",
                    risk=spec.risk,
                    idempotent=spec.idempotent,
                    params=_proposal_references(params, task_ids),
                    depends_on=[task_ids[dependency] for dependency in proposal.depends_on],
                    description=proposal.objective,
                )
            )
            contracts[task_id] = {
                **proposal.model_dump(mode="json", exclude={"task_id", "depends_on", "input"}),
                "task_id": task_id,
                "dependency_task_ids": [task_ids[dependency] for dependency in proposal.depends_on],
            }
        plan = PlanGraph(
            plan_id="employee-assignments-" + canonical_digest(scope)[:32],
            intent=task,
            nodes=nodes,
            todo_steps=[proposal.objective for proposal in proposals],
            metadata={
                "root_employee_id": employee_id,
                "include_root": True,
                "objective": task,
                "assignment_protocol": ASSIGNMENT_PROTOCOL,
                "assignment_task_ids": task_ids,
                "assignment_contracts": contracts,
            },
        )
        if error := validate_plan_graph(plan):
            raise CollaborationPlanError(error)
        return plan

    def run_upstream(
        self,
        employee_id: str,
        task: str,
        *,
        manifest: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        runtime_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """仅执行 root 的 depends_on 上游链（不含 root 自身），供 EmployeeAgent 注入 context。"""
        return self.run_with_dependencies(
            employee_id,
            task,
            manifest=manifest,
            config=config,
            runtime_context=runtime_context,
            include_root=False,
        )

    def run_with_dependencies(
        self,
        employee_id: str,
        task: str,
        *,
        manifest: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        runtime_context: dict[str, Any] | None = None,
        include_root: bool = True,
        assignments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """执行 depends_on 链并返回 WorkflowRunResult 摘要。"""
        manifest = manifest or {}
        config = config or {}
        if assignments is None:
            self.depends_on(employee_id, manifest, config)
        try:
            plan = self.build_plan(
                employee_id,
                task,
                include_root=include_root,
                assignments=assignments,
                runtime_context=runtime_context,
            )
        except CollaborationPlanError as exc:
            return _collaboration_failure(
                employee_id,
                exc.code,
                str(exc),
            )
        if plan is None:
            return {"skipped": True, "reason": "no depends_on", "employee_id": employee_id}

        ctx = dict(runtime_context or {})
        # The parent operation's approval never authorizes a different task.
        ctx.pop("_tool_approval_scope", None)
        ctx.setdefault("task", task)
        ctx["employee_id"] = employee_id
        raw_user_id = ctx.get("user_id")
        try:
            user_id = int(raw_user_id) if raw_user_id is not None else 0
        except (TypeError, ValueError):
            user_id = 0
        if user_id <= 0:
            return _collaboration_failure(
                employee_id, "employee_actor_required", "员工协作缺少已认证的账号，已阻止执行"
            )
        from app.application.agent_orchestrator import AgentOrchestrator
        from app.infrastructure.tenant_scope import current_tenant_id

        # Inherit the server's tenant scope, never infer it from node inputs.
        current_tenant = current_tenant_id()
        declared_tenant = ctx.get("tenant_id")
        if (
            isinstance(declared_tenant, bool)
            or (current_tenant is None and not declared_tenant)
            or (
                current_tenant is not None
                and declared_tenant is not None
                and str(declared_tenant) != str(current_tenant)
            )
        ):
            return _collaboration_failure(
                employee_id, "employee_tenant_scope_invalid", "员工协作租户范围缺失或不一致"
            )
        if current_tenant is not None:
            ctx["tenant_id"] = current_tenant
        plan.plan_id = _bound_plan_id(plan, ctx)
        if assignments is None:
            ctx["employee_collaboration_run"] = True
        else:
            ctx.pop("employee_collaboration_run", None)
            ctx["_employee_assignment_plan"] = True
            ctx["employee_collaboration_skip"] = True
        parent_run_id = str(ctx.get("run_id") or ctx.get("agent_run_id") or "").strip()
        if parent_run_id:
            ctx["parent_run_id"] = parent_run_id
            ctx["parent_task_id"] = str(ctx.get("task_id") or parent_run_id)
            ctx["root_run_id"] = str(ctx.get("root_run_id") or parent_run_id)
            ctx["root_task_id"] = str(ctx.get("root_task_id") or ctx["parent_task_id"])
        ctx["task_id"] = "task_" + plan.plan_id
        orchestrator = AgentOrchestrator()
        run = orchestrator.start_run_from_plan(
            user_id=str(user_id),
            message=str(task),
            plan=plan,
            runtime_context=ctx,
            auto_execute=True,
        )
        run_context = run.metadata.get("runtime_context") or {}
        if (
            str(run.user_id) != str(user_id)
            or str(run_context.get("tenant_id") or "") != str(ctx["tenant_id"])
            or str(run_context.get("mod_id") or "") != str(ctx.get("mod_id") or "")
        ):
            return _collaboration_failure(
                employee_id, "employee_collaboration_scope_changed", "协作回执不属于当前授权范围"
            )
        if parent_run_id and not orchestrator.attach_child_run(parent_run_id, run):
            return {
                **_collaboration_failure(
                    employee_id,
                    "employee_child_receipt_unbound",
                    "协作回执未能绑定原父任务，须核对后恢复；未放行下游",
                ),
                "agent_run_id": run.run_id,
                "status": "recovering",
                "requires_reconciliation": True,
                "retryable": False,
            }
        return _project_collaboration_result(employee_id, plan, run)


def _project_collaboration_result(employee_id: str, plan: PlanGraph, run: Any) -> dict[str, Any]:
    """The original AgentRun steps, not a group status or model text, decide completion."""
    from app.application.agent_orchestrator.result_verification import verified_step_output
    from app.application.agent_orchestrator.run_audit_scope import child_result_state
    from app.domain.task_lifecycle.results import (
        execution_result_error,
        execution_result_pending_state,
    )

    expected = {node.node_id: node for node in plan.nodes}
    seen: set[str] = set()
    exact = run.plan_id == plan.plan_id and len(run.steps) == len(expected)
    node_results = []
    completed_outputs = {}
    assignment = plan.metadata.get("assignment_protocol") == ASSIGNMENT_PROTOCOL
    step_outputs = (
        {step.node_id: verified_step_output(run, step) for step in run.steps} if assignment else {}
    )
    outputs = (run.final_output or {}).get("node_outputs")
    outputs = outputs if isinstance(outputs, dict) else {}
    if assignment and run.status == "waiting_user":
        # A waiting graph has not published final_output yet. Project only the
        # original SQL steps and their bound verifier; admission is not completion.
        outputs = {
            step.node_id: step_outputs[step.node_id]
            for step in run.steps
            if step.status == "completed"
        }
    for step in run.steps:
        node = expected.get(step.node_id)
        bound = (
            node is not None
            and step.node_id not in seen
            and step.tool_id == node.tool_id
            and step.action == node.action
            and list(step.depends_on) == list(node.depends_on)
            and step.params.get("employee_id") == node.params.get("employee_id")
        )
        exact = exact and bound
        seen.add(step.node_id)
        output = step_outputs.get(step.node_id, step.output)
        published = outputs.get(step.node_id)
        # AgentOrchestrator unwraps a business_outcome when collecting graph results.
        outcome = output.get("business_outcome") if isinstance(output, dict) else None
        projected = outcome if isinstance(outcome, dict) else output
        completed = bool(
            bound
            and step.status == "completed"
            and isinstance(output, dict)
            and isinstance(published, dict)
            and projected == published
            and all(
                receipt.get("employee_id", step.params.get("employee_id"))
                == step.params.get("employee_id")
                for receipt in (output, published)
            )
            and not execution_result_error(output)
            and not execution_result_pending_state(output)
            and not execution_result_error(published)
            and not execution_result_pending_state(published)
        )
        if completed:
            completed_outputs[step.node_id] = published
        node_results.append(
            {
                "node_id": step.node_id,
                "task_id": step.node_id,
                "employee_id": step.params.get("employee_id"),
                "step_id": step.step_id,
                "status": step.status,
                "success": completed,
                "tool_id": step.tool_id,
                "error": step.error,
            }
        )
    success = bool(
        run.status == "completed"
        and exact
        and set(expected) == seen == set(outputs)
        and node_results
        and all(row["success"] for row in node_results)
    )
    admission = bool(
        not success
        and exact
        and set(expected) == seen
        and assignment
        and run.status == "waiting_user"
        and child_result_state(run) == "waiting_approval"
        and not run.error
        and all(row.status in {"pending", "waiting_user", "completed"} for row in run.steps)
        and all(row["success"] for row in node_results if row["status"] == "completed")
    )
    # Retain only individually matching receipts under the complete original
    # plan/roster. A partial projection is never permission to release dependents.
    if not exact or set(expected) != seen or set(outputs) - set(expected):
        completed_outputs = {}
    completed_ids = sorted(completed_outputs)
    result = {
        "skipped": False,
        "employee_id": employee_id,
        "plan_id": run.plan_id,
        "agent_run_id": run.run_id,
        "task_id": (run.metadata.get("task_context") or {}).get("task_id", run.run_id),
        "status": run.status if success or run.status != "completed" else "incomplete",
        "success": success or admission,
        # This is a context execution receipt, not independent business acceptance.
        "validation_scope": "agent_run_execution_receipt",
        "independent_verified": False,
        "message": run.error
        or (
            str((run.final_output or {}).get("message") or run.status)
            if success
            else "协作节点未全部完成或回执不一致，未放行下游"
        ),
        "node_outputs": completed_outputs,
        "node_results": node_results,
        "partial_completion": bool(completed_outputs) and not success,
        "completed_node_ids": completed_ids,
        "remaining_node_ids": sorted(set(expected) - set(completed_ids)),
    }
    if assignment:
        result.update(
            assignment_protocol=ASSIGNMENT_PROTOCOL,
            business_success=success,
            assignment_outputs={
                local: completed_outputs[identity]
                for local, identity in plan.metadata["assignment_task_ids"].items()
                if identity in completed_outputs
            },
        )
    if admission:
        result.update(
            execution_state="waiting_approval",
            validation_scope="agent_run_admission_receipt",
            message="拆分任务已准入；仍须原审批与独立业务验收",
        )
    elif not success:
        result["error_code"] = "employee_collaboration_incomplete"
    return result


def verify_assignment_completion(
    run, step, call, context, *, output: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Read the original assignment graph and business proofs; never dispatch it."""
    from app.application.agent_orchestrator.param_references import resolve_references
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        summarize_verification,
        verify_step_result,
    )
    from app.application.agent_orchestrator.run_audit_scope import child_result_state
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.agent_orchestrator.verification_readback import _report, _scope_matches

    payload = step.params.get("input")
    if (step.tool_id, step.action) != ("employee", "execute") or not (
        isinstance(payload, dict) and "assignments" in payload
    ):
        return None
    source = "employee_assignment_run"
    if not _scope_matches(run, step, call, context):
        return _report("failed", "employee_assignment_scope_changed", source)
    repository = get_agent_run_repository()
    if output is None:
        output = call.output if isinstance(call.output, dict) else {}
    data = output.get("data")
    if not isinstance(repository, SQLAlchemyAgentRunRepository) or not isinstance(data, dict):
        return _report("inconclusive", "employee_original_run_unavailable", source)
    child = repository.get(str(data.get("agent_run_id") or ""))
    if child is None or child.run_id == run.run_id:
        return _report("inconclusive", "employee_original_run_unavailable", source)
    parent = repository.get(run.run_id)
    if parent is None:
        return _report("inconclusive", "employee_original_run_unavailable", source)
    try:
        validate_subtask_binding(child, parent)
    except SubtaskContractError:
        return _report("failed", "employee_assignment_contract_changed", source)
    employee = str(step.params.get("employee_id") or step.params.get("pack_id") or "")
    try:
        plan = EmployeeOrchestrator(CollaborationGraph()).build_plan(
            employee,
            str(step.params.get("task") or ""),
            assignments=payload["assignments"],
            runtime_context=context,
        )
    except CollaborationPlanError:
        return _report("failed", "employee_assignment_invalid", source)
    if plan is None:
        return _report("failed", "employee_assignment_invalid", source)
    plan.plan_id = _bound_plan_id(plan, context)
    saved = child.metadata.get("runtime_context") or {}
    frozen = (child.metadata.get("plan") or {}).get("metadata") or {}
    if (
        child.user_id != run.user_id
        or child.plan_id != plan.plan_id
        or data.get("plan_id") != plan.plan_id
        or data.get("employee_id") != employee
        or saved.get("employee_id") != employee
        or saved.get("_employee_assignment_plan") is not True
        or saved.get("parent_run_id") != run.run_id
        or saved.get("parent_task_id") != str(context.get("task_id") or run.run_id)
        or saved.get("root_run_id") != str(context.get("root_run_id") or run.run_id)
        or saved.get("root_task_id")
        != str(context.get("root_task_id") or context.get("task_id") or run.run_id)
        or saved.get("task_id") != "task_" + plan.plan_id
        or data.get("task_id") != saved.get("task_id")
        or any(
            str(saved.get(key) or "") != str(context.get(key) or "")
            for key in ("user_id", "tenant_id")
        )
        or any(
            saved.get(key) != context.get(key)
            for key in (
                "mod_id",
                "active_mod_id",
                "session_id",
                "conversation_id",
                "_actor_authorization",
                "_mod_authorization",
                "_credential_authorization",
                "workspace_root",
                "workspace_path",
                "run_id",
                "step_id",
                "node_id",
            )
        )
        or any(frozen.get(key) != value for key, value in plan.metadata.items())
    ):
        return _report("failed", "employee_assignment_scope_changed", source)
    projected = _project_collaboration_result(employee, plan, child)
    admission = child_result_state(child) == "waiting_approval" and projected["success"]
    if child.status != "completed" and not admission:
        return _report("inconclusive", "employee_assignment_incomplete", source)
    if not admission and (
        not projected["business_success"] or not summarize_verification(child).get("accepted")
    ):
        return _report("inconclusive", "employee_assignment_unverified", source)
    outputs = projected["node_outputs"]
    expected = {node.node_id: node for node in plan.nodes}
    for original in child.steps:
        node = expected[original.node_id]
        spec = get_tool_action_spec(node.tool_id, node.action)
        problems: list[str] = []
        params = (
            node.params
            if admission and original.status != "completed" and original.params == node.params
            else resolve_references(
                node.params, outputs, problems, spec.input_schema if spec else {}
            )
        )
        if problems or original.params != params:
            return _report("failed", "employee_assignment_parameters_changed", source)
        receipt = latest_step_call(child, original)
        observed = {
            **saved,
            **task_execution_context(child, original),
            "run_id": child.run_id,
            "step_id": original.step_id,
            "node_id": original.node_id,
        }
        if actor_tool_denial(original.tool_id, original.action, observed, original.params):
            return _report("inconclusive", "result_read_permission_unavailable", source)
        if admission and original.status != "completed":
            if receipt is not None or original.status not in {"pending", "waiting_user"}:
                return _report("inconclusive", "employee_assignment_unverified", source)
            continue
        if receipt is None or not verify_step_result(
            run=child,
            step=original,
            call=receipt,
            context=observed,
        ).get("accepted"):
            return _report("inconclusive", "employee_assignment_unverified", source)
    claimed = data.get("node_outputs")
    if (
        not isinstance(claimed, dict)
        or any(
            key not in projected["node_outputs"] or value != projected["node_outputs"][key]
            for key, value in claimed.items()
        )
        or (data.get("status") == "completed" and claimed != projected["node_outputs"])
    ):
        return _report("failed", "employee_assignment_output_changed", source)
    if admission:
        return _report(
            "verified",
            "result_verified",
            source,
            scope="task_admission",
            admission_verified=True,
            business_effect_verified=False,
            current_child_status="waiting_approval",
            task_id=child.run_id,
            contracted_task_id=saved["task_id"],
            parent_run_id=run.run_id,
        )
    return _report(
        "verified",
        "result_verified",
        source,
        child_run_id=child.run_id,
        task_id=saved["task_id"],
        required_task_ids=sorted(expected),
        business_effect_verified=True,
        execution_state="completed",
        assignment_sha256=canonical_digest(plan.metadata["assignment_contracts"]),
        verified_delivery=deepcopy(projected),
    )


__all__ = [
    "CollaborationPlanError",
    "EmployeeOrchestrator",
    "build_global_collaboration_graph",
]
