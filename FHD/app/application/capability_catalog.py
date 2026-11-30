"""Read-only projections of the execution contract and live account authority.

ToolActionSpecV2 owns the contract. This module never registers another tool,
executes a capability, or treats installation as an account permission.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import fields, replace
from datetime import UTC, datetime
from typing import Any

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, build_tool_specs_v2
from app.application.workflow.tool_profile import RETIRED_PLANNER_TOOLS
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS


@contextmanager
def _discovery_span(kind: str) -> Iterator[Any]:
    """Use the original runtime provider; telemetry cannot change admission."""
    stack, span = ExitStack(), None
    try:
        from app.infrastructure.llm.trace_store import get_runtime_tracer

        span = stack.enter_context(
            get_runtime_tracer(__name__).start_as_current_span(
                "capability.discovery",
                attributes={"xcagi.discovery.kind": kind, "xcagi.discovery.completed": False},
                record_exception=False,
                set_status_on_exception=False,
            )
        )
    except BOUNDARY_ERRORS:
        pass
    try:
        yield span
    finally:
        try:
            stack.close()
        except BOUNDARY_ERRORS:
            pass


def _record_discovery(span: Any, result: dict[str, Any]) -> None:
    """Bounded authority metadata only: no query, credential, task or schema body."""
    if span is None:
        return
    try:
        from app.security.log_redaction import redact_log_text

        def label(value: Any) -> str:
            return redact_log_text(str(value or "unknown"))[:128]

        span.set_attribute("xcagi.discovery.completed", True)
        span.set_attribute("xcagi.discovery.success", result.get("success") is True)
        rows: list[dict[str, Any]] = []
        for key, count in (
            ("capabilities", "capability_count"),
            ("employees", "employee_count"),
            ("skills", "skill_count"),
        ):
            projected = result.get(key) or []
            span.set_attribute(f"xcagi.discovery.{count}", result.get(count, len(projected)))
            rows.extend(projected)
        span.set_attribute("xcagi.discovery.trace_truncated", len(rows) > 64)
        for row in rows[:64]:
            source = row.get("source") or {}
            span.add_event(
                "capability.projected",
                {
                    "capability.id": label(row.get("capability_id") or row.get("employee_id")),
                    "capability.version": label(row.get("version")),
                    "capability.contract_digest": label(row.get("contract_digest")),
                    "capability.source.kind": label(source.get("kind")),
                    "capability.source.authority": label(source.get("authority")),
                    "capability.source.id": label(source.get("id")),
                    "capability.health_status": label(row.get("health_status")),
                    "capability.qualifications.declared_count": len(
                        row.get("qualifications") or []
                    ),
                    "capability.qualifications.verified_count": len(
                        row.get("verified_qualifications") or []
                    ),
                },
            )
    except BOUNDARY_ERRORS:
        pass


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


def _authorized_registry(registry: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.workflow.planning_graph_policy import filter_registry_for_profile
    from app.application.workflow.tool_profile import resolve_tool_execution_profile
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    _bound_actor(context)
    trusted = {key: value for key, value in context.items() if key != "_tool_approval_scope"}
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
                    if actor_tool_denial(tool_id, action, trusted, {"entity": entity}) is None
                ]
                if not entities:
                    continue
                entity_schema["enum"] = entities
                params["entity"] = entities[0]
            if actor_tool_denial(tool_id, action, trusted, params) is None:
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
    registry = _project_registry(include_aiopen=include_aiopen)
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
        return _authorized_registry(registry, dict(runtime_context))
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
            _project_registry(include_aiopen=include_aiopen, specs=specs), context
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
    context: dict[str, Any], *, probe_health: bool = True
) -> list[dict[str, Any]]:
    with _discovery_span("employees") as span:
        employees = _available_employees(context, probe_health=probe_health)
        _record_discovery(span, {"success": True, "employees": employees})
        return employees


def _available_employees(
    context: dict[str, Any], *, probe_health: bool = True
) -> list[dict[str, Any]]:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.employee_runtime.loader import (
        candidate_pack_ids,
        pack_has_direct_python_runtime,
        resolve_pack_dir,
        verify_direct_python_pack_trust,
    )
    from app.application.employee_runtime.tool_scope import host_employee_denial
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.mod_sdk.employee_directory import build_employee_directory

    _bound_actor(context)
    registry = workflow_registry(context)
    external = _external_employees(context, registry, probe_health=probe_health)
    employee_actions = (registry.get("employee") or {}).get("actions") or {}
    if not {"list", "execute"}.issubset(employee_actions):
        return external
    if any(actor_tool_denial("employee", action, context) for action in ("list", "execute")):
        return external
    return external + [
        {
            **row,
            "employee_id": row["pack_id"],
            "authorized": True,
            "executable": True,
            "execution": {"tool_id": "employee", "action": "execute"},
            "risk": employee_actions["execute"]["risk"],
            "authorized_tool_ids": [
                f"{tool_id}.{action}"
                for tool_id, tool in registry.items()
                for action, spec in tool["actions"].items()
                if tool_id != "employee"
                and (not row.get("tool_scope_read_only") or spec.get("read_only") is True)
                and any(
                    allowed in {tool_id, f"{tool_id}.{action}"}
                    for allowed in (row.get("declared_tool_ids") or [])
                )
            ],
        }
        for row in build_employee_directory(include_management=True)
        if row.get("runtime_ok") is True
        and row.get("enabled") is not False
        and (pack_dir := resolve_pack_dir(str(row["pack_id"]))) is not None
        and pack_has_direct_python_runtime(pack_dir)
        and verify_direct_python_pack_trust(pack_dir)[0]
        and host_employee_denial(candidate_pack_ids(str(row["pack_id"])), {}, context) is None
    ]


def _external_employees(
    context: dict[str, Any], registry: dict[str, Any], *, probe_health: bool = True
) -> list[dict[str, Any]]:
    """Project registered external adapters only when their own live gate admits them."""
    spec = (registry.get("super_employee") or {}).get("actions", {}).get("execute")
    if spec is None:
        return []
    try:
        from app.application.super_employee.canonical import execution_denial
    except ImportError:
        return []
    from app.application.super_employee import profiles

    if execution_denial(context) is not None:
        return []
    candidates = {
        profile.employee_id: profile
        for profile in vars(profiles).values()
        if isinstance(profile, profiles.SuperEmployeeToolProfile)
    }
    health = _external_health(context, candidates) if probe_health else {}
    rows = []
    for employee_id, profile in sorted(candidates.items()):
        identity = {
            field.name: getattr(profile, field.name)
            for field in fields(profile)
            if field.name != "cli_command_builder"
        }
        rows.append(
            {
                "employee_id": employee_id,
                "pack_id": employee_id,
                "label": profile.employee_name,
                "description": f"{profile.display_tool} 已授权外部 Agent，实际环境和可用工具由原执行入口核验。",
                "capability_id": f"employee.{employee_id}.execute",
                "version": spec["version"],
                "contract_digest": hashlib.sha256(
                    json.dumps(
                        {"profile": identity, "contract": spec},
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode()
                ).hexdigest(),
                "capabilities": [
                    {
                        "key": profile.capability_key,
                        "label": profile.display_tool,
                        "description": "外部 Agent 执行",
                    }
                ],
                "source": {
                    "kind": "external_agent",
                    "id": profile.tool_name,
                    "version": spec["version"],
                    "authority": "SuperEmployeeToolProfile",
                },
                "execution": {
                    "tool_id": "super_employee",
                    "action": "execute",
                    "tool": profile.tool_name,
                },
                "risk": spec["risk"],
                "authorized": True,
                "executable": True,
                "enabled": True,
                "runtime_kind": "external_agent",
                "health_status": "unknown",
                "capacity": {
                    "remaining_concurrency": None,
                    "queue_depth": None,
                    "estimated_wait_seconds": None,
                },
                "qualifications": [],
                "verified_qualifications": [],
                "execution_environment": [],
                "requirements": {"permissions": [spec["permission"]], "environment": []},
                "limits": {},
                "authorized_tool_ids": ["super_employee.execute"],
                "profile_evidence": "host_adapter_declaration",
                **health.get(employee_id, {}),
            }
        )
    return rows


def _external_health(context: dict[str, Any], profiles: dict[str, Any]) -> dict[str, Any]:
    """Observe existing, authorized transports without pairing, logging in or executing."""
    from app.application.super_employee.devices import DeviceSelection
    from app.application.super_employee.para import ParaClient
    from app.application.super_employee.policy import EmployeePolicy
    from app.domain.shared_services.mobile_relay_service import MobileRelayService

    now = datetime.now(UTC)
    try:
        # The caller has already validated this actor's live canonical admin gate.
        desktops = MobileRelayService().list_desktops(user_id=int(context["user_id"]))
    except RECOVERABLE_ERRORS:
        desktops = []
    snapshots: dict[tuple[str, str], dict[str, Any]] = {}
    result = {}
    for employee_id, profile in profiles.items():
        selection = DeviceSelection(profile)
        observation = ParaClient(profile).observe_devices(snapshots)
        sources = [
            {
                "source": observation["source"],
                "executor_id": str(device.get("id") or ""),
                "observed_at": observation["observed_at"],
                "health_status": selection.observe_health(device),
            }
            for device in observation["devices"]
            if isinstance(device, dict)
            and isinstance(device.get("capabilities", {}), dict)
            and (
                selection.device_tool(device, profile.tool_name) is not None
                or (device.get("capabilities") or {}).get(profile.capability_key) is True
            )
        ]
        para_states = {source["health_status"] for source in sources}
        # A missing or partial device list cannot prove all executors are unavailable.
        if not sources or observation.get("truncated"):
            para_states.add("unknown")
        para_health = next(
            (
                state
                for state in ("available", "unknown", "busy", "degraded", "offline", "disabled")
                if state in para_states
            ),
            "unknown",
        )
        sources.extend(
            selection.relay_health(desktop, observed_at=now)
            for desktop in desktops[:64]
            if isinstance(desktop.get("capabilities"), dict)
            and (
                desktop["capabilities"].get(profile.capability_key) is True
                or desktop["capabilities"].get(profile.tool_name) is True
            )
        )
        # CLI existence and a webhook URL alone do not prove readiness. Negative
        # Para evidence cannot rule out these other execution transports.
        other_transport = bool(
            EmployeePolicy(profile).cli_path()
            or os.environ.get(f"{profile.env_super_prefix}_WEBHOOK")
            or os.environ.get("MODSTORE_PARA_DELEGATE_WEBHOOK")
        )
        status = para_health if para_health == "available" or not other_transport else "unknown"
        result[employee_id] = {
            "health_status": status,
            "remote_health_status": para_health,
            "health_observation": {
                key: value for key, value in observation.items() if key != "devices"
            },
            "health_sources": sources,
            "capacity": {
                "remaining_concurrency": sum(
                    source["health_status"] == "available" for source in sources
                )
                if "unknown" not in para_states and not other_transport
                else None,
                "queue_depth": None,
                "estimated_wait_seconds": None,
            },
        }
    return result


def authorized_employee(
    context: dict[str, Any], employee_id: str, expected_digest: str = ""
) -> dict[str, Any] | None:
    """Recheck one installed employee against live authority and a frozen contract."""
    try:
        return next(
            (
                row
                for row in available_employees(context, probe_health=False)
                if row["employee_id"] == employee_id
                and (not expected_digest or row.get("contract_digest") == expected_digest)
            ),
            None,
        )
    except RECOVERABLE_ERRORS:
        return None


def capability_entries(runtime_context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """AIOPEN and planner views retain the same capability identity and schemas."""
    entries: list[dict[str, Any]] = []
    registry = workflow_registry(runtime_context)
    approvals = _approval_required_actions(registry)
    for tool_id, tool in registry.items():
        for action, spec in tool["actions"].items():
            identity = f"{tool_id}.{action}"
            # Same ToolActionSpecV2 contract after actor-dependent schema narrowing.
            digest = hashlib.sha256(
                json.dumps(
                    {
                        key: value
                        for key, value in spec.items()
                        if key not in {"description", "contract_samples", "test_fixtures"}
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode()
            ).hexdigest()
            entries.append(
                {
                    **spec,
                    "kind": "capability",
                    "capability_id": identity,
                    "schema_digest": digest,
                    "contract_digest": digest,
                    "source": {
                        "kind": "mcp"
                        if tool_id.startswith("mcp__")
                        else ("mod" if spec.get("owner_mod_id") else "tool"),
                        "id": spec.get("owner_mod_id") or tool_id,
                        "version": spec["version"],
                        "authority": "ToolActionSpecV2",
                    },
                    "health_status": "unknown",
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


def _skill_entries() -> list[dict[str, Any]]:
    """Read the two existing skill views; instructions never confer tool authority."""
    from app.application.skills.skill_registry import load_skills
    from app.infrastructure.skills import get_skill_registry

    rows = [
        (
            "runtime",
            str(row["id"]),
            str(row["name"]),
            str(row["description"]),
            row["version"],
            row["content_digest"],
        )
        for row in get_skill_registry().list_all()
    ]
    if os.environ.get("XCAGI_AGENT_SKILLS_ENABLED", "1") != "0":
        rows.extend(
            (
                "instruction",
                skill.name,
                skill.name,
                skill.description,
                skill.version,
                skill.content_digest,
            )
            for skill in load_skills()
        )
    return [
        {
            "capability_id": f"skill.{kind}.{identity}",
            "name": name,
            "description": description,
            "version": version,
            "contract_digest": digest,
            "source": {
                "kind": "skill",
                "id": identity,
                "authority": "SkillRegistry",
                "variant": kind,
            },
            "executable": False,
            "authorization_required": True,
        }
        for kind, identity, name, description, version, digest in rows
    ]


def discover_capabilities(
    context: dict[str, Any], *, query: str = "", limit: int = 200
) -> dict[str, Any]:
    """Discover current account grants; revocation and tenant changes are rechecked."""
    with _discovery_span("catalog") as span:
        result = _discover_capabilities(context, query=query, limit=limit)
        _record_discovery(span, result)
        return result


def _discover_capabilities(
    context: dict[str, Any], *, query: str = "", limit: int = 200
) -> dict[str, Any]:
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    try:
        _bound_actor(context)
        entries = capability_entries(context)
        employees = available_employees(context)
        skills = _skill_entries()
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
                    + " "
                    + " ".join(
                        str(cap.get("key", "")) + " " + str(cap.get("description", ""))
                        for cap in row.get("capabilities", [])
                        if isinstance(cap, dict)
                    )
                ).casefold()
            ]
            skills = [
                row
                for row in skills
                if term in (row["capability_id"] + " " + row["description"]).casefold()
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
            "employee_count": len(employees),
            "employees_truncated": len(employees) > size,
            "skills": skills[:size],
            "skill_count": len(skills),
            "skills_truncated": len(skills) > size,
        }
    except RECOVERABLE_ERRORS:
        return {
            "success": False,
            "error_code": "capability_discovery_denied",
            "message": "无法读取当前账号可用能力，请重新登录或检查授权。",
            "capabilities": [],
            "employees": [],
            "skills": [],
        }
