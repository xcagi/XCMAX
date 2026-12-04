"""Read-only projections of the execution contract and live account authority.

ToolActionSpecV2 owns the contract. This module never registers another tool,
executes a capability, or treats installation as an account permission.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, build_tool_specs_v2
from app.application.workflow.tool_profile import RETIRED_PLANNER_TOOLS
from app.utils.operational_errors import RECOVERABLE_ERRORS

_EMPLOYEE_OBSERVATION_LIMIT = 100


def _project_registry(
    *, include_aiopen: bool = False, specs: dict[tuple[str, str], ToolActionSpecV2] | None = None
) -> dict[str, Any]:
    if specs is None:
        specs = build_tool_specs_v2()
    result: dict[str, Any] = {}
    for (tool_id, action), spec in sorted(specs.items()):
        if tool_id in RETIRED_PLANNER_TOOLS or (
            spec.availability == "aiopen" and not include_aiopen
        ):
            continue
        tool = result.setdefault(
            tool_id,
            {"description": spec.description, "availability": "shared", "actions": {}},
        )
        tool["actions"][action] = deepcopy(spec.to_dict())
    return result


def _approval_required_actions(registry: dict[str, Any]) -> set[tuple[str, str]]:
    from app.application.tools.registered_capabilities import capability_approval_node_ids
    from app.application.workflow.workflow_types import (
        PlanGraph,
        WorkflowNode,
        normalize_workflow_risk,
    )

    nodes = [
        WorkflowNode(
            node_id=f"{tool_id}.{action}",
            tool_id=tool_id,
            action=action,
            risk=normalize_workflow_risk(spec["risk"]),
            idempotent=spec["idempotent"],
        )
        for tool_id, tool in registry.items()
        for action, spec in tool["actions"].items()
    ]
    approvals = set(
        capability_approval_node_ids(
            PlanGraph(
                plan_id="capability_discovery",
                intent="Read current capability admission policy",
                nodes=nodes,
            )
        )
    )
    return {(node.tool_id, node.action) for node in nodes if node.node_id in approvals}


def _authorized_registry(
    registry: dict[str, Any], context: dict[str, Any], *, specs=None
) -> dict[str, Any]:
    from app.application.agent_orchestrator.tool_permission import (
        actor_tool_denial,
        catalog_listing,
    )
    from app.application.workflow.planning_graph_policy import filter_registry_for_profile
    from app.application.workflow.tool_profile import resolve_tool_execution_profile
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    actor = _bound_actor(context)
    specs = build_tool_specs_v2() if specs is None else specs
    trusted = {key: value for key, value in context.items() if key != "_tool_approval_scope"}

    def denied(tool_id, action, params):
        with catalog_listing():
            return actor_tool_denial(
                tool_id,
                action,
                trusted,
                params,
                resolved_actor=actor,
                resolved_spec=specs.get((tool_id, action)),
            )

    visible: dict[str, Any] = {}
    for tool_id, tool in filter_registry_for_profile(
        registry, resolve_tool_execution_profile(context)
    ).items():
        actions: dict[str, Any] = {}
        for action, metadata in tool["actions"].items():
            if tool_id == "kellai":
                from app.application.tools.kellai import connection_scope

                if connection_scope(trusted, action).get("available") is not True:
                    continue
            owner_mod = metadata.get("owner_mod_id")
            if owner_mod and owner_mod != (context.get("_mod_authorization") or {}).get("mod_id"):
                continue
            params: dict[str, Any] = {}
            projected = deepcopy(metadata)
            if (tool_id, action) == ("business_db", "read"):
                entity_schema = projected["input_schema"].get("properties", {}).get("entity", {})
                entities = [
                    str(entity)
                    for entity in entity_schema.get("enum", [])
                    if denied(tool_id, action, {"entity": entity}) is None
                ]
                if not entities:
                    continue
                entity_schema["enum"] = entities
                params["entity"] = entities[0]
            if denied(tool_id, action, params) is None:
                actions[action] = projected
        if actions:
            visible[tool_id] = {**tool, "actions": actions}
    if not trusted.get("tenant_id"):
        approvals = _approval_required_actions(visible)
        for tool_id in list(visible):
            visible[tool_id]["actions"] = {
                action: spec
                for action, spec in visible[tool_id]["actions"].items()
                if (tool_id, action) not in approvals
                # Platform external tools retain their live admin gate and core
                # approval without inventing a business tenant for the operator.
                or (tool_id, action) == ("super_employee", "execute")
            }
            if not visible[tool_id]["actions"]:
                del visible[tool_id]
    return visible


def workflow_registry(
    runtime_context: dict[str, Any] | None = None, *, include_aiopen: bool = False
) -> dict[str, Any]:
    """Internal metadata without context; live authorized projection with context."""
    specs = build_tool_specs_v2()
    registry = _project_registry(include_aiopen=include_aiopen, specs=specs)
    if include_aiopen and "aiopen" in registry:
        from app.application.aiopen.agent_bridge import supports_aiopen_step

        # Execution preflight may include the existing screen adapter, never
        # recursive chat/API transports that bypass its bound-step authority.
        registry["aiopen"]["actions"] = {
            action: metadata
            for action, metadata in registry["aiopen"]["actions"].items()
            if supports_aiopen_step(action)
        }
    if runtime_context is None:
        return registry
    try:
        return _authorized_registry(registry, dict(runtime_context), specs=specs)
    except RECOVERABLE_ERRORS:
        return {}


def authorized_tool_specs(
    context: dict[str, Any],
    *,
    include_aiopen: bool = False,
    specs: dict[tuple[str, str], ToolActionSpecV2] | None = None,
) -> dict[tuple[str, str], ToolActionSpecV2]:
    """Use the same live authority projection for Codex discovery and dispatch.

    Actor-dependent schema restrictions, such as readable business entities,
    are part of the described digest and are rechecked before every dispatch.
    A worker passes the exact contract it validated for the current action.
    """
    if specs is None:
        specs = build_tool_specs_v2()
    try:
        registry = _authorized_registry(
            _project_registry(include_aiopen=include_aiopen, specs=specs), context, specs=specs
        )
    except RECOVERABLE_ERRORS:
        return {}
    return {
        (tool_id, action): replace(
            specs[(tool_id, action)], input_schema=deepcopy(metadata["input_schema"])
        )
        for tool_id, tool in registry.items()
        for action, metadata in tool["actions"].items()
    }


def available_employees(
    context: dict[str, Any], *, include_execution_facts: bool = True
) -> list[dict[str, Any]]:
    from pathlib import Path

    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.employee_runtime.loader import (
        candidate_pack_ids,
        load_employee_pack_from_disk,
        pack_has_direct_python_runtime,
        parse_employee_config_v2,
        resolve_pack_dir,
        verify_direct_python_pack_trust,
    )
    from app.application.employee_runtime.tool_scope import (
        employee_tool_names,
        host_employee_denial,
    )
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.mod_sdk.employee_directory import build_employee_directory

    _bound_actor(context)
    employee_actions = (workflow_registry(context).get("employee") or {}).get("actions") or {}
    if "list" not in employee_actions or actor_tool_denial("employee", "list", context):
        return []
    directory = build_employee_directory(include_management=True)
    if "execute" not in employee_actions or actor_tool_denial("employee", "execute", context):
        return []
    employees = [
        {"employee_id": row["pack_id"], **row}
        for row in directory
        if row.get("runtime_ok") is True
        and row.get("enabled") is not False
        and (pack_dir := resolve_pack_dir(str(row["pack_id"]))) is not None
        and pack_has_direct_python_runtime(pack_dir)
        and verify_direct_python_pack_trust(pack_dir)[0]
        and host_employee_denial(candidate_pack_ids(str(row["pack_id"])), {}, context) is None
    ]
    for row in employees:
        row.update(allowed_actions=[], actions_status="unknown")
        try:
            # Optional installed metadata never expands the live account gate.
            # A missing/corrupt pack observation remains explicit, not a grant.
            if not isinstance(resolve_pack_dir(row["employee_id"]), Path):
                continue
            manifest = load_employee_pack_from_disk(row["employee_id"])["manifest"]
            row["allowed_actions"] = sorted(
                set(
                    employee_tool_names(
                        row["employee_id"], manifest, parse_employee_config_v2(manifest), context
                    )
                )
            )
            row["actions_status"] = "observed"
        except RECOVERABLE_ERRORS:
            pass
    if not include_execution_facts:
        return employees
    facts = _employee_execution_facts(context, {row["employee_id"] for row in employees})
    return [{**row, "execution_facts": facts[row["employee_id"]]} for row in employees]


def _employee_execution_facts(
    context: dict[str, Any], employees: set[str]
) -> dict[str, dict[str, Any]]:
    """Observe bounded original task evidence; never select, reserve, or execute.

    Counts describe distinct tasks in a recent scoped sample. Verification is
    the integrity of their historical host reports, not a fresh business audit
    or a capacity promise. The original dispatcher remains the resource owner.
    """
    from datetime import UTC, datetime

    from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.application.agent_orchestrator.task_execution_models import _same_execution_run
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.agent_orchestrator.worker_repository import (
        TaskStorageMismatch,
        assert_shared_task_storage,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.domain.task_lifecycle.subtask_contract import validate_contract

    if not employees:
        return {}
    observed_at = utc_now_iso()
    unknown: dict[str, Any] = {
        "source": "original_agent_sql",
        "scope": "owner_tenant_mod",
        "observed_at": observed_at,
        "status": "unknown",
        "sample": {
            "unit": "recent_scoped_runs",
            "limit": _EMPLOYEE_OBSERVATION_LIMIT,
            "task_count": 0,
            "truncated": False,
        },
        "workload": dict.fromkeys(("active", "queued", "waiting", "unknown", "leased")),
        "history": {
            "status": "unknown",
            "verified_completed": None,
            "unverified_completed": None,
            "failed": None,
        },
        "capacity": {"status": "unknown", "limit": None, "available_slots": None},
    }
    unavailable = {employee: deepcopy(unknown) for employee in employees}
    scope = (
        str(context.get("user_id") or ""),
        str(context.get("tenant_id") or ""),
        str((context.get("_mod_authorization") or {}).get("mod_id") or ""),
    )
    if not all(scope[:2]) or any(
        context.get(key) not in (None, "") and str(context[key]) != scope[2]
        for key in ("mod_id", "active_mod_id")
    ):
        return unavailable
    try:
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return unavailable
        candidates = repository.list_recent(
            user_id=scope[0],
            tenant_id=scope[1],
            mod_id=scope[2],
            limit=_EMPLOYEE_OBSERVATION_LIMIT + 1,
        )
        partial = len(candidates) > _EMPLOYEE_OBSERVATION_LIMIT
        runs: list[tuple[str, AgentRun]] = []
        seen: set[str] = set()
        for candidate in candidates[:_EMPLOYEE_OBSERVATION_LIMIT]:
            identity = str((candidate.metadata.get("task_context") or {}).get("task_id") or "")
            if not identity or identity in seen:
                partial = partial or not identity
                continue
            seen.add(identity)
            task = repository.get_task(user_id=scope[0], tenant_id=scope[1], task_id=identity)
            run = repository.get(task.active_run_id) if task is not None else None
            if (
                run is None
                or (run.user_id, tenant_id_of_run(run), mod_id_of_run(run)) != scope
                or (run.metadata.get("task_context") or {}).get("task_id") != identity
            ):
                partial = True
                continue
            employee = str((run.metadata.get("runtime_context") or {}).get("employee_id") or "")
            if employee not in employees:
                continue
            if "subtask_contract" in run.metadata:
                try:
                    contract = validate_contract(run.metadata["subtask_contract"])
                    if (contract.run_id, contract.task_id, contract.employee_id) != (
                        run.run_id,
                        identity,
                        employee,
                    ) or (contract.owner_id, contract.tenant_id, contract.mod_id) != scope:
                        partial = True
                        continue
                except ValueError:
                    partial = True
                    continue
            runs.append((employee, run))
    except RuntimeError as exc:
        if str(exc) != "durable AgentRun repository unavailable":
            raise
        return unavailable
    except RECOVERABLE_ERRORS:
        return unavailable
    facts = deepcopy(unavailable)
    for item in facts.values():
        item["status"] = "partial" if partial else "observed"
        item["sample"]["truncated"] = len(candidates) > _EMPLOYEE_OBSERVATION_LIMIT
        item["workload"] = dict.fromkeys(item["workload"], 0)
        item["history"].update(verified_completed=0, unverified_completed=0, failed=0)
    leases = None
    try:
        queue = get_task_execution_repository()
        if isinstance(queue, SQLAlchemyTaskExecutionRepository):
            assert_shared_task_storage(repository, queue)
            leases = queue.list_for_run_ids([run.run_id for _, run in runs])
    except TaskStorageMismatch:
        pass
    except RuntimeError as exc:
        if str(exc) != "durable task execution queue unavailable":
            raise
    except RECOVERABLE_ERRORS:
        pass
    if leases is None:
        for item in facts.values():
            item["status"], item["workload"]["leased"] = "partial", None
    now = datetime.fromisoformat(observed_at)
    for employee, run in runs:
        item = facts[employee]
        item["sample"]["task_count"] += 1
        try:
            phases = run_state_dimensions(run)
            execution = leases.get(run.run_id) if leases is not None else None
            if execution is not None and not _same_execution_run(run, execution):
                item["status"], item["workload"]["leased"] = "partial", None
                execution = None
            if execution is not None and execution.state in {"claimed", "running"}:
                expires = datetime.fromisoformat(execution.lease_expires_at or "")
                if execution.lease_owner and expires.replace(tzinfo=expires.tzinfo or UTC) > now:
                    if item["workload"]["leased"] is not None:
                        item["workload"]["leased"] += 1
            uncertain = (
                phases["execution_status"] in {"unknown", "partial"}
                or (run.metadata.get("recovery") or {}).get("state")
                == "manual_reconciliation_required"
                or (execution is not None and execution.state == "unknown")
            )
            verified = phases["verification_status"] == "passed" and not uncertain
            if run.metadata.get("runtime_type") == "xiaox":
                uncertain = uncertain or model_unsettled(run.metadata.get("xiaox_runtime") or {})
                try:
                    validate_runtime_goal(run)
                except ValueError:
                    verified = False
            if run.status == "completed":
                verified = (
                    verified
                    and not uncertain
                    and phases["execution_status"] == "completed"
                    and all(step.status in {"completed", "skipped"} for step in run.steps)
                    and not _limited_completion_reports(run)
                )
                item["history"]["verified_completed" if verified else "unverified_completed"] += 1
                if verified:
                    item["history"]["status"] = "observed"
            elif run.status in {"failed", "rejected", "timed_out"}:
                item["history"]["failed"] += 1
            if uncertain:
                item["workload"]["unknown"] += 1
            elif run.status in {"running", "retrying", "claimed"}:
                item["workload"]["active"] += 1
            elif run.status in {"queued", "planning"}:
                item["workload"]["queued"] += 1
            elif run.status in {"waiting_user", "paused", "blocked"}:
                item["workload"]["waiting"] += 1
        except (KeyError, TypeError, ValueError):
            # A malformed historical observation cannot become a zero-risk
            # worker or a fabricated successful outcome.
            item["status"] = "partial"
            item["workload"]["unknown"] += 1
    return facts


def _limited_completion_reports(run: Any) -> bool:
    """An intact admission/transport report is not verified business history."""
    from app.application.agent_orchestrator.run_state_dimensions import _child_receipts
    from app.domain.task_lifecycle.results import verification_supports_business_completion

    latest = {call.step_id: call for call in run.tool_calls}
    reports = [
        call.metadata["verification"]
        for call in latest.values()
        if isinstance(call.metadata.get("verification"), dict)
    ]
    reports.extend(
        report
        for row in _child_receipts(run)
        for report in ((row.get("receipt") or {}).get("verification") or {}).get("steps", [])
    )
    return bool(reports) and not verification_supports_business_completion(
        {"status": "verified", "steps": reports}
    )


def capability_entries(runtime_context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """AIOPEN and planner views retain the same capability identity and schemas."""
    entries: list[dict[str, Any]] = []
    registry = workflow_registry(runtime_context)
    approvals = _approval_required_actions(registry)
    for tool_id, tool in registry.items():
        for action, spec in tool["actions"].items():
            identity = f"{tool_id}.{action}"
            entries.append(
                {
                    **spec,
                    "kind": "capability",
                    "capability_id": identity,
                    "operation_id": f"capability.{identity}",
                    "scope": f"capability.{identity}",
                    "method": "CAPABILITY",
                    "path": "",
                    "domain": tool_id,
                    "toolset": tool_id,
                    "summary": spec["description"],
                    "executable": True,
                    "approval_required": (tool_id, action) in approvals,
                }
            )
    return entries


def discover_capabilities(
    context: dict[str, Any],
    *,
    query: str = "",
    limit: int = 200,
    include_execution_facts: bool = True,
) -> dict[str, Any]:
    """Discover current account grants; revocation and tenant changes are rechecked."""
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    try:
        _bound_actor(context)
        entries = capability_entries(context)
        employees = available_employees(context, include_execution_facts=include_execution_facts)
        term = str(query or "").strip().casefold()
        if term:
            entries = [
                entry
                for entry in entries
                if term in (entry["capability_id"] + " " + entry["description"]).casefold()
            ]
            employees = [
                row
                for row in employees
                if term
                in (
                    str(row["employee_id"])
                    + " "
                    + str(row.get("label", ""))
                    + " "
                    + str(row.get("description", ""))
                ).casefold()
            ]
        size = min(500, max(1, int(limit)))
        return {
            "success": True,
            "authority": "ToolActionSpecV2",
            "version": "2",
            "capability_count": len(entries),
            "capabilities": entries[:size],
            "truncated": len(entries) > size,
            "employees": employees[:size],
        }
    except RECOVERABLE_ERRORS:
        return {
            "success": False,
            "error_code": "capability_discovery_denied",
            "message": "无法读取当前账号可用能力，请重新登录或检查授权。",
            "capabilities": [],
            "employees": [],
        }
