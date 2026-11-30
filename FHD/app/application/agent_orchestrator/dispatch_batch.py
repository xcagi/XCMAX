"""Publish independent employee subplans through the existing task ledger and queue."""

from __future__ import annotations

import copy
import hashlib
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.dispatch_admission import EmployeeDispatchError
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run


def _scope(run: AgentRun) -> tuple[str, str, str]:
    return run.user_id, tenant_id_of_run(run), mod_id_of_run(run)


def _params(row: dict, context: dict, request_id: str, task: str, work_order_id: str) -> dict:
    execution = row.get("execution") or {}
    goal = str(row.get("assigned_task") or row["dispatch_contract"]["requirements"]["goal"])
    if (execution.get("tool_id"), execution.get("action")) == ("employee", "execute"):
        return {
            "employee_id": row["employee_id"],
            "task": goal,
            "input": {
                "source": "ai_group_chat",
                "original_task": task,
                "work_order_id": work_order_id,
                "dispatch_contract": copy.deepcopy(row["dispatch_contract"]),
                "dispatch_selection": copy.deepcopy(row.get("dispatch_selection") or {}),
            },
        }
    if (execution.get("tool_id"), execution.get("action")) == ("super_employee", "execute"):
        from app.domain.app_pure.execution_scope import CONTEXT_TOKEN_KEY, CapabilityGrant

        grant = CapabilityGrant.resolve(context)
        result = {
            "tool": execution.get("tool"),
            "message": goal,
            "request_id": request_id,
            "scope": grant.scope.value,
            "workspace_id": grant.workspace_id or "",
            "transport": "dispatch",
            "options": {
                "source": "ai_group_chat",
                "work_order_id": work_order_id,
                "original_task": task,
                "assigned_task": goal,
                "assignment_focus": str(row.get("assignment_focus") or ""),
            },
        }
        if grant.is_factory:
            result["capability_fingerprint"] = hashlib.sha256(
                str(context[CONTEXT_TOKEN_KEY]).strip().encode()
            ).hexdigest()
        return result
    raise EmployeeDispatchError("employee_execution_unsupported", "员工缺少现有统一执行入口")


def submit_dispatch_batch(
    *, runtime_context: dict[str, Any], task: str, work_order_id: str, assignments: list[dict]
) -> dict[str, Any]:
    from app.application.agent_orchestrator.dispatch_resources import (
        validate_dispatch_dependencies,
    )
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import task_from_run
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.agent_orchestrator.worker_repository import assert_shared_task_storage
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.budget import apply_ai_budget_metadata, budget_exceeded_payload
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.xiaox.binding import XiaoxBindingError, reserve_dispatch_budget

    context = copy.deepcopy(runtime_context)
    actor = _bound_actor(context)
    if not str(task).strip() or not str(work_order_id).strip() or not 1 <= len(assignments) <= 16:
        raise EmployeeDispatchError("employee_dispatch_invalid", "派工需要原任务、工单和有限子任务")
    context["user_id"] = str(actor.id)
    validate_dispatch_dependencies(assignments)
    budget_limit = assignments[0]["dispatch_contract"].get("parent_budget_limit_units")
    for row in assignments:
        contract = row.get("dispatch_contract") or {}
        limit = contract.get("parent_budget_limit_units")
        if (limit is not None and (type(limit) is not int or limit < 0)) or limit != budget_limit:
            raise EmployeeDispatchError(
                "employee_budget_invalid", "子任务必须绑定同一有效的父任务预算上限"
            )
        if contract.get("parent_goal_sha256") != hashlib.sha256(task.encode()).hexdigest():
            raise EmployeeDispatchError(
                "employee_dispatch_goal_changed", "派工合同不属于原始父任务目标"
            )
    repository, queue = get_agent_run_repository(), get_task_execution_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository) or not isinstance(
        queue, SQLAlchemyTaskExecutionRepository
    ):
        raise EmployeeDispatchError("durable_dispatch_required", "派工需要原持久化任务队列")
    bind = assert_shared_task_storage(repository, queue)
    task_id = (
        "dispatch_"
        + canonical_hash(
            [
                context["user_id"],
                context.get("tenant_id", ""),
                context.get("_mod_authorization"),
                work_order_id,
            ]
        )[:40]
    )
    context.update(task_id=task_id, source="autonomous_employee_dispatch")
    request_digest = canonical_hash({"task": task, "assignments": assignments})
    orchestrator = AgentOrchestrator(repository=repository)
    parent = orchestrator.start_run_from_plan(
        user_id=context["user_id"],
        message=task,
        runtime_context=context,
        plan=PlanGraph(
            plan_id=task_id,
            intent=task,
            nodes=[
                WorkflowNode(
                    node_id="verify_children",
                    tool_id="tasks",
                    action="query",
                    params={"task_id": task_id},
                    idempotent=True,
                )
            ],
        ),
        auto_execute=False,
        persist=False,
    )
    apply_ai_budget_metadata(parent, {"ai_cost_budget_units": budget_limit})
    if parent.status != "queued" or actor_tool_denial(
        "tasks", "query", context, {"task_id": task_id}
    ):
        raise EmployeeDispatchError("employee_dispatch_invalid", "原父任务无法取得任务回执")
    children = []
    bindings = {}
    for row in assignments:
        contract = row["dispatch_contract"]
        identifier = contract["requirements"]["task_id"]
        child_task = "dispatch_" + canonical_hash([task_id, identifier])[:40]
        child_context = {
            **context,
            "task_id": child_task,
            "parent_task_id": task_id,
            "parent_run_id": parent.run_id,
            "root_run_id": parent.run_id,
            "employee_id": row["employee_id"],
            "dispatch_contract": copy.deepcopy(contract),
            "dispatch_selection": copy.deepcopy(row.get("dispatch_selection") or {}),
        }
        execution = row.get("execution") or {}
        params = _params(row, child_context, child_task, task, work_order_id)
        validation = validate_tool_call(execution["tool_id"], execution["action"], params)
        if not validation.ok or actor_tool_denial(
            execution["tool_id"], execution["action"], child_context, params
        ):
            raise EmployeeDispatchError("employee_tool_revoked", "原员工执行参数或工具权限无效")
        child = orchestrator.start_run_from_plan(
            user_id=parent.user_id,
            message=str(row.get("assigned_task") or contract["requirements"]["goal"]),
            runtime_context=child_context,
            plan=PlanGraph(
                plan_id=child_task,
                intent=contract["requirements"]["goal"],
                nodes=[
                    WorkflowNode(
                        node_id="employee_work",
                        tool_id=execution["tool_id"],
                        action=execution["action"],
                        params=params,
                    )
                ],
            ),
            auto_execute=False,
            persist=False,
        )
        if child.status != "queued" or not child.metadata.get("dispatch_decision"):
            raise EmployeeDispatchError("employee_dispatch_invalid", "原子任务未通过员工合同准入")
        children.append(child)
        bindings[identifier] = {
            "run_id": child.run_id,
            "task_id": child_task,
            "employee_id": contract["employee_id"],
            "plan_sha256": child.metadata["plan_sha256"],
            "contract_sha256": canonical_hash(child.metadata["dispatch_contract"]),
        }
    parent.metadata["dispatch_batch"] = {
        "version": 1,
        "work_order_id": work_order_id,
        "request_sha256": request_digest,
        "children": bindings,
        "verification_cost_units": 1,
    }
    parent.add_event(
        "dispatch.batch_bound",
        "原任务已绑定独立员工子任务，等待原队列执行和核验",
        {"children": bindings},
    )

    def receipt(saved: AgentRun) -> dict:
        batch = saved.metadata.get("dispatch_batch") or {}
        if batch.get("request_sha256") != request_digest:
            raise EmployeeDispatchError("employee_dispatch_conflict", "原工单已绑定其他派工合同")
        return {
            "parent_run_id": saved.run_id,
            "child_run_ids": {key: value["run_id"] for key, value in batch["children"].items()},
            "execution_state": saved.status,
            "error_code": "",
        }

    try:
        with repository.transaction() as db:
            if db.get_bind() is not bind:
                raise EmployeeDispatchError("durable_dispatch_required", "原任务数据库已变化")
            task_record = repository._lock_task_record(db, task_from_run(parent))
            original = (
                db.get(AgentRunRecord, task_record.active_run_id)
                if task_record.active_run_id
                else None
            )
            if original is not None:
                saved = repository._record_to_run(original)
                if saved is None:
                    raise EmployeeDispatchError(
                        "employee_dispatch_invalid", "原任务账本缺少有效运行"
                    )
                return receipt(saved)
            reserve_dispatch_budget(parent, children)
            from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

            verification_spec = get_tool_action_spec("tasks", "query")
            if verification_spec is None:
                raise EmployeeDispatchError("employee_dispatch_invalid", "原任务查询契约不可用")
            verification_units = verification_spec.cost_units
            parent.metadata["dispatch_batch"]["verification_cost_units"] = verification_units
            if budget_exceeded_payload(
                parent,
                additional_cost_units=parent.metadata["reserved_cost_units"] + verification_units,
                scope="dispatch_verification",
            ):
                raise EmployeeDispatchError(
                    "employee_verification_budget_insufficient",
                    "原父任务预算不足以保留子任务与独立核验",
                )
            for binding in bindings.values():
                child = next(item for item in children if item.run_id == binding["run_id"])
                binding["budget_units"] = child.metadata["parent_budget_reservation"][
                    "budget_units"
                ]
            repository.save_in_session(db, parent)
            for child in children:
                repository.save_in_session(db, child)
                queue.enqueue_in_session(db, child, requested_by=parent.user_id, require_new=True)
            queue.enqueue_in_session(db, parent, requested_by=parent.user_id, require_new=True)
    except XiaoxBindingError as exc:
        raise EmployeeDispatchError(exc.code, str(exc)) from exc
    except IntegrityError:
        original_task = repository.get_task(
            user_id=parent.user_id, tenant_id=tenant_id_of_run(parent), task_id=task_id
        )
        winner = repository.get(original_task.active_run_id) if original_task else None
        if winner is None:
            raise
        return receipt(winner)
    from app.application.agent_orchestrator.task_dispatcher import notify_agent_task_dispatcher

    notify_agent_task_dispatcher()
    return receipt(repository.get(parent.run_id) or parent)


def dispatch_binding_matches(child: AgentRun, binding: dict) -> bool:
    """A safe same-run transfer retains the immutable initial assignment receipt."""
    current = child.metadata.get("dispatch_contract")
    expected = binding.get("contract_sha256")
    if expected and canonical_hash(current) == expected:
        return True
    identity_fields = {"employee_id", "employee_digest", "capability_versions"}
    for epoch in child.metadata.get("dispatch_history") or []:
        contract, decision = epoch.get("contract"), epoch.get("decision")
        if (
            isinstance(contract, dict)
            and isinstance(current, dict)
            and isinstance(decision, dict)
            and canonical_hash(contract) == expected
            and decision.get("contract_digest") == expected
            and decision.get("run_id") == child.run_id
            and decision.get("employee_id") == binding.get("employee_id")
            and {key: value for key, value in contract.items() if key not in identity_fields}
            == {key: value for key, value in current.items() if key not in identity_fields}
        ):
            return True
    return False


def admit_runtime_child_budget(db, repository, child) -> None:
    from app.application.agent_orchestrator.dispatch_budget_projection import (
        admit_runtime_child_budget as admit,
    )

    admit(db, repository, child)


def verify_dispatch_batch(run, step, output, context):
    """The original tasks.query step completes only after every bound child is verified."""
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        verify_step_result,
    )
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.verification_readback import _report

    batch = run.metadata.get("dispatch_batch")
    if not batch:
        return None
    source = "original_employee_dispatch_children"
    repository = get_agent_run_repository()
    original = repository.get(run.run_id)
    if (
        original is None
        or original.metadata.get("dispatch_batch") != batch
        or _scope(original) != _scope(run)
        or (step.tool_id, step.action, step.node_id) != ("tasks", "query", "verify_children")
        or len(run.steps) != 1
        or step.params != {"task_id": (run.metadata.get("task_context") or {}).get("task_id")}
        or context.get("run_id") != run.run_id
        or str(context.get("user_id")) != run.user_id
        or str(context.get("tenant_id") or "") != tenant_id_of_run(run)
        or actor_tool_denial(step.tool_id, step.action, context, step.params)
        or output.get("success") is not True
        or output.get("count") != 1
        or not isinstance(output.get("data"), list)
        or len(output["data"]) != 1
        or output["data"][0].get("task_id") != step.params["task_id"]
    ):
        return _report("inconclusive", "dispatch_parent_binding_changed", source)
    evidence = []
    for binding in batch["children"].values():
        child = repository.get(binding["run_id"])
        runtime = child.metadata.get("runtime_context") or {} if child else {}
        if (
            child is None
            or child.run_id == run.run_id
            or _scope(child) != _scope(run)
            or runtime.get("parent_run_id") != run.run_id
            or runtime.get("parent_task_id") != step.params["task_id"]
            or (child.metadata.get("task_context") or {}).get("task_id") != binding["task_id"]
            or child.metadata.get("plan_sha256") != binding["plan_sha256"]
            or not dispatch_binding_matches(child, binding)
            or child.status != "completed"
            or not child.steps
        ):
            return _report("inconclusive", "dispatch_child_pending_or_changed", source)
        for child_step in child.steps:
            call = latest_step_call(child, child_step)
            current = {
                **runtime,
                **task_execution_context(child, child_step),
                "run_id": child.run_id,
                "step_id": child_step.step_id,
                "node_id": child_step.node_id,
            }
            if (
                call is None
                or child_step.status != "completed"
                or actor_tool_denial(
                    child_step.tool_id, child_step.action, current, child_step.params
                )
            ):
                return _report("inconclusive", "dispatch_child_receipt_unverified", source)
            report = verify_step_result(run=child, step=child_step, call=call, context=current)
            if report.get("accepted") is not True:
                return _report("inconclusive", "dispatch_child_receipt_unverified", source)
            evidence.append(
                {
                    "run_id": child.run_id,
                    "call_id": call.call_id,
                    "report_sha256": report["report_sha256"],
                }
            )
    return _report(
        "verified", "result_verified", source, parent_run_id=run.run_id, children=evidence
    )


def verify_dispatched_sdk(run, step, output, context):
    """Read an employee's original SDK child, retaining its goal and receipt verifier."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.verification_readback import _report
    from app.application.agent_runtime.goal_verification_task import verify_artifact_bytes
    from app.application.employee_runtime.agent import restore_xiaox_employee_gate
    from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
    from app.domain.task_lifecycle.agent_runtime_results import (
        classification_metadata,
        classify_runtime_result,
    )
    from app.domain.task_lifecycle.results import execution_result_envelopes
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    contract = run.metadata.get("dispatch_contract")
    if not contract or (step.tool_id, step.action) != ("employee", "execute"):
        return None
    repository = get_agent_run_repository()
    identifiers = {
        str(row[key])
        for row in execution_result_envelopes(output)
        for key in ("agent_run_id", "run_id")
        if row.get(key) and row[key] != run.run_id
    }
    children = [
        child
        for identifier in identifiers
        if (child := repository.get(identifier)) is not None
        and child.metadata.get("runtime_type") == "xiaox"
        and (child.metadata.get("runtime_context") or {}).get("parent_run_id") == run.run_id
    ]
    if not children:
        return None  # Native employee adapters retain their original independent verifiers.
    source = "original_employee_sdk_run"
    if len(children) != 1:
        return _report("inconclusive", "dispatch_sdk_child_ambiguous", source)
    child = children[0]
    original = child.metadata.get("runtime_context") or {}
    if (
        _scope(child) != _scope(run)
        or original.get("employee_id") != contract.get("employee_id")
        or child.metadata.get("dispatch_contract") != contract
        or step.params.get("employee_id") != contract.get("employee_id")
        or str(context.get("user_id")) != run.user_id
        or str(context.get("tenant_id") or "") != tenant_id_of_run(run)
        or actor_tool_denial(step.tool_id, step.action, context, step.params)
        or child.status != "completed"
    ):
        return _report("inconclusive", "dispatch_sdk_child_pending_or_changed", source)
    goal_digest = validate_runtime_goal(child)
    actions, _ = restore_xiaox_employee_gate(
        contract["employee_id"], original, input_data=child.metadata.get("_xiaox_input_data")
    )
    if actions != child.metadata.get("runtime_allowed_actions"):
        return _report("inconclusive", "dispatch_sdk_authority_changed", source)
    store = XiaoxBindingStore(repository)
    binding = store.get(child.run_id)
    rows = [
        {
            "call_id": call_id,
            **copy.deepcopy(call),
            "receipt": read_call_receipt(store, binding, call),
        }
        for call_id, call in binding.metadata.get("calls", {}).items()
    ]
    verify_artifact_bytes(rows)
    result = copy.deepcopy(child.final_output.get("xiaox_result") or {})
    status = classify_runtime_result(
        result,
        rows,
        classification_metadata(child),
        str(child.metadata.get("runtime_completion_mode") or "auto"),
        str(binding.metadata.get("runtime_status") or "interrupted"),
    )
    if status != "completed" or result.get("ok") is not True:
        return _report("inconclusive", "dispatch_sdk_goal_unverified", source)
    return _report(
        "verified",
        "result_verified",
        source,
        run_id=child.run_id,
        parent_run_id=run.run_id,
        goal_sha256=goal_digest,
        report_sha256=canonical_hash(child.metadata["runtime_goal_verification"]),
    )
