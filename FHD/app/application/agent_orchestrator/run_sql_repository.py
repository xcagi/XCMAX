"""SQLAlchemy persistence for Agent runs, tasks, events, and controls."""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
from typing import cast

from sqlalchemy import JSON, String, Table, and_, case, func, literal, or_
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.agent_orchestrator import run_terminal_metrics
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    LLMCall,
    RunContextScope,
    RunEvent,
    utc_now_iso,
)
from app.application.agent_orchestrator.run_record_mapping import (
    _command_record_to_model,
    _record_to_run,
    _task_record_to_model,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    _run_evidence_snapshot as _run_evidence_snapshot,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    valid_control_update as valid_control_update,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    valid_stream_interruption_update as valid_stream_interruption_update,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    valid_stream_tool_audit_update as valid_stream_tool_audit_update,
)
from app.application.agent_orchestrator.task_models import (
    AgentTask,
    TaskControlAction,
    TaskControlCommand,
    mod_id_of_run,
    task_from_run,
    tenant_id_of_run,
)
from app.domain.task_lifecycle.adapters import (
    AGENT_TERMINAL_STATES,
    LegacyTransitionError,
    assert_legacy_transition,
    canonicalize,
)

_TASK_ID_PATH = "$.metadata.task_context.task_id"
_TENANT_PATH = "$.metadata.runtime_context.tenant_id"
_MOD_PATH = "$.metadata.runtime_context._mod_authorization.mod_id"


def _validate_run_status(status: str) -> None:
    if not isinstance(status, str) or status != status.strip().lower():
        raise LegacyTransitionError(f"AgentRun 状态必须使用标准拼写: {status!r}")
    canonicalize("agent", status)


def _sqlite_identity_columns(column, *paths: str):
    strict_json = func.json_valid(column) == 1
    # Multi-path JSON1 extraction preserves scalar types. Non-strict rows use
    # the existing mapper, which accepts Python JSON values such as NaN.
    return (
        case((strict_json, func.json_extract(column, *paths))).label("identity_json"),
        case((~strict_json, column)).label("payload_json"),
    )


def _sqlite_identity_candidates(column, path: str, expected: str):
    # Only reject definite mismatches in SQL. The mapper compares uncommon
    # non-string identities using the same conversion as existing task records.
    return case(
        (
            func.json_valid(column) == 1,
            or_(
                func.coalesce(func.json_extract(column, path), "") == expected,
                func.json_type(column, path).not_in(("text", "null")),
            ),
        ),
        else_=True,
    )


def _runtime_scope_candidates(column, scope: RunContextScope, dialect: str):
    """Reject definite scope mismatches before transferring/hydrating full runs.

    Keep nonstandard legacy payloads and ambiguous scalar conversions for the
    ordinary mapper and Python predicates; no recent-history window is imposed.
    PostgreSQL 16 is the supported server image in docker-compose.yml.
    """
    if dialect == "sqlite":
        valid = func.json_valid(column) == 1
        sqlite_payload = case((valid, column), else_="{}")

        def field(key):
            path = f"$.metadata.runtime_context.{key}"
            value = func.json_extract(sqlite_payload, path)
            kind = func.json_type(sqlite_payload, path)
            kind = case(
                (and_(kind == "integer", func.typeof(value) != "integer"), "real"),
                else_=kind,
            )
            return value, kind

        revision = field("_conversation_revision")[0] == scope.revision
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB

        valid = func.pg_input_is_valid(column, "jsonb")
        # Guard the cast itself: SQL planners may reorder WHERE expressions.
        postgres_payload = sql_cast(case((valid, column), else_="{}"), JSON)

        def field(key):
            path = ("metadata", "runtime_context", key)
            value = func.json_extract_path_text(postgres_payload, *path)
            kind = func.json_typeof(func.json_extract_path(postgres_payload, *path))
            return value, case(
                (kind == "string", "text"),
                (
                    and_(kind == "number", value.op("~")(r"^(0|-?[1-9][0-9]*)$")),
                    "integer",
                ),
                (kind == "boolean", value),
                else_=kind,
            )

        raw_revision = func.json_extract_path(
            postgres_payload, "metadata", "runtime_context", "_conversation_revision"
        )
        revision = sql_cast(raw_revision, JSONB) == sql_cast(
            literal(str(int(scope.revision))), JSONB
        )
        if scope.revision in (0, 1):
            revision = or_(
                revision,
                sql_cast(raw_revision, JSONB)
                == sql_cast(literal("true" if scope.revision else "false"), JSONB),
            )
    else:
        return True

    predicates = [revision]
    for keys, expected in (
        (("tenant_id",), scope.tenant_id),
        (("mod_id", "active_mod_id"), scope.mod_id),
        (("session_id", "conversation_id"), scope.session_id),
    ):
        fields = [field(key) for key in keys]
        values = [
            case(
                (kind == "text", func.nullif(value, "")),
                (kind == "integer", func.nullif(sql_cast(value, String), "0")),
                (kind == "true", "True"),
            )
            for value, kind in fields
        ]
        if keys == ("tenant_id",):
            # Continuation uses str(saved.get("tenant_id")), without the
            # truthy fallback used by Mod/session aliases and active views.
            value, kind = fields[0]
            values = [
                case(
                    (kind == "text", value),
                    (kind == "integer", sql_cast(value, String)),
                    (kind == "true", "True"),
                    (kind == "false", "False"),
                    else_="None",
                )
            ]
        predicates.append(
            or_(
                func.coalesce(*values, "") == expected,
                *(kind.not_in(("text", "integer", "true", "false", "null")) for _, kind in fields),
            )
        )
    return case((valid, and_(*predicates)), else_=True)


def _explicit_task_id(run: AgentRun) -> str:
    context = run.metadata.get("task_context")
    return str(context.get("task_id") or "") if isinstance(context, dict) else ""


def same_run_generation(run: AgentRun, previous: AgentRun) -> bool:
    def context(value):
        return {
            key: item
            for key, item in (value.metadata.get("runtime_context") or {}).items()
            # Tool observations are appended while registered child runs write
            # their original parent links. They do not create a new authority
            # generation or authorize discarding those concurrent receipts.
            if key not in {"run_id", "agent_run_id", "untrusted_sources", "context_summary"}
        }

    return (run.run_id, run.user_id, run.created_at, context(run)) == (
        previous.run_id,
        previous.user_id,
        previous.created_at,
        context(previous),
    )


def _planning_generation(run: AgentRun) -> str:
    context = run.metadata.get("runtime_context") or {}
    return str(context.get("_planning_clarification_snapshot") or "") or next(
        (
            event.event_id
            for event in reversed(run.events)
            if event.event_type == "run.clarification_resumed"
            and event.data.get("kind") == "planning_scope"
        ),
        "",
    )


def _valid_planning_replacement(run: AgentRun, previous: AgentRun) -> bool:
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.clarification import (
        find_waiting_step,
        is_planning_clarification,
    )

    waiting = find_waiting_step(previous)
    event = run.events[-1] if run.events else None
    return bool(
        waiting is not None
        and is_planning_clarification(previous, waiting)
        and run.plan_id == previous.plan_id
        and not run.tool_calls
        and (run.metadata.get("runtime_context") or {}).get("_planning_clarification_snapshot")
        == canonical_hash(previous.to_dict())
        and event is not None
        and event.event_type == "run.clarification_resumed"
        and event.data.get("kind") == "planning_scope"
        and event.data.get("step_id") == waiting.step_id
    )


def _preserve_llm_receipts(run: AgentRun, previous: AgentRun | None) -> None:
    from app.application.agent_orchestrator.run_model_support import (
        merge_llm_call,
        refresh_llm_totals,
    )
    from app.domain.task_lifecycle.budget import refresh_ai_budget_metadata

    snapshots = [run, *([previous] if previous else [])]
    total_floor = max(
        int(snapshot.metadata.get("ai_cost_units_total") or 0) for snapshot in snapshots
    )
    non_model_cost = max(
        int(snapshot.metadata.get("ai_cost_units_total") or 0)
        - sum(
            int(call.cost_units or 0)
            for call in {call.call_id: call for call in snapshot.llm_calls}.values()
        )
        for snapshot in snapshots
    )
    calls: dict[str, LLMCall] = {}
    for call in [*(previous.llm_calls if previous else []), *run.llm_calls]:
        prior = calls.get(call.call_id)
        calls[call.call_id] = merge_llm_call(prior, call) if prior else copy.deepcopy(call)
    run.llm_calls = list(calls.values())
    if run.llm_calls:
        # Child accounting can precede display projections of its tool calls.
        # Retain that original amount while adding newly observed model costs.
        run.metadata["cost_units_total"] = max(
            sum(int(call.cost_units or 0) for call in run.tool_calls),
            *(int(snapshot.metadata.get("cost_units_total") or 0) for snapshot in snapshots),
        )
        refresh_llm_totals(run)
        run.metadata["ai_cost_units_total"] = max(
            total_floor,
            run.metadata["ai_cost_units_total"],
            non_model_cost + run.metadata["llm_cost_units_total"],
        )
        refresh_ai_budget_metadata(run)
        # Refresh projections after terminal-output preservation. They are
        # derived from the retained receipts, never independent state writers.
        previous_output = previous.final_output if previous is not None else {}
        if "llm_calls" in run.final_output or "llm_calls" in previous_output:
            run.final_output["llm_calls"] = [call.to_dict() for call in run.llm_calls]
        for key in ("llm_token_total", "llm_cost_units_total", "ai_cost_units_total"):
            if key in run.final_output or key in previous_output:
                run.final_output[key] = run.metadata[key]


def _preserve_hierarchy_evidence(run: AgentRun, previous: AgentRun | None, *, cas: bool) -> None:
    """A hierarchy is an original-run plan, not a replaceable display projection."""
    key, event_type = "runtime_hierarchy", "runtime.hierarchy.revised"
    prior = previous.metadata.get(key) if previous else None
    current = run.metadata.get(key)
    old_events = {
        event.event_id: event
        for event in (previous.events if previous else [])
        if event.event_type == event_type
    }
    incoming = [event for event in run.events if event.event_type == event_type]
    owner_key, owner_event = "runtime_hierarchy_owner_run_id", "runtime.hierarchy.owner"
    old_owner = previous.metadata.get(owner_key) if previous else None
    owner_events = {
        event.event_id: event
        for event in (previous.events if previous else [])
        if event.event_type == owner_event
    }
    if not cas:
        if old_owner is None:
            run.metadata.pop(owner_key, None)
        else:
            run.metadata[owner_key] = old_owner
        if prior is None:
            run.metadata.pop(key, None)
        else:
            run.metadata[key] = copy.deepcopy(prior)
        if previous is not None and (prior is not None or old_owner is not None):
            # All hierarchy actions publish through the binding CAS; ordinary
            # stale saves cannot erase their calls or free their reservations.
            previous_runtime = previous.metadata.get("xiaox_runtime") or {}
            runtime = run.metadata.setdefault("xiaox_runtime", {})
            runtime["calls"] = copy.deepcopy(previous_runtime.get("calls") or {})
            run.metadata["reserved_cost_units"] = previous.metadata.get("reserved_cost_units", 0)
        run.events = [
            event
            for event in run.events
            if (event.event_type != event_type or event.event_id in old_events)
            and (event.event_type != owner_event or event.event_id in owner_events)
        ]
        return
    new_owner = run.metadata.get(owner_key)
    new_owner_events = [
        event
        for event in run.events
        if event.event_type == owner_event and event.event_id not in owner_events
    ]
    for event in run.events:
        if (
            event.event_id in owner_events
            and event.to_dict() != owner_events[event.event_id].to_dict()
        ):
            raise ValueError("persisted hierarchy owner event cannot change")
    if old_owner is not None and new_owner != old_owner:
        raise ValueError("original hierarchy owner cannot change")
    if new_owner != old_owner:
        if len(new_owner_events) != 1 or any(
            new_owner_events[0].data.get(field) != expected
            for field, expected in (("root_run_id", run.run_id), ("owner_run_id", new_owner))
        ):
            raise ValueError("hierarchy owner requires original root SQL event")
    elif new_owner_events:
        raise ValueError("duplicate hierarchy owner event")
    for event in incoming:
        if event.event_id in old_events and event.to_dict() != old_events[event.event_id].to_dict():
            raise ValueError("persisted hierarchy revision cannot change")
    new_events = [event for event in incoming if event.event_id not in old_events]
    if previous and prior:
        calls = (run.metadata.get("xiaox_runtime") or {}).get("calls") or {}
        for call_id, original in (
            (previous.metadata.get("xiaox_runtime") or {}).get("calls", {}).items()
        ):
            if original.get("goal_node_id") and any(
                calls.get(call_id, {}).get(field) != original.get(field)
                for field in (
                    "goal_node_id",
                    "hierarchy_plan_version",
                    "hierarchy_parent_node_id",
                    "narrowed_allowed_actions",
                    "context_keys",
                    "fingerprint",
                    "child_task_id",
                )
            ):
                raise ValueError("issued hierarchy action identity cannot change")
    if current == prior:
        if new_events:
            raise ValueError("hierarchy revision event requires a committed plan change")
        return
    if previous is None or current is None or len(new_events) != 1:
        raise ValueError("hierarchy revision requires the original snapshot CAS and event")
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        validate_runtime_goal,
    )
    from app.domain.task_lifecycle.hierarchy import revise_hierarchy

    validate_runtime_goal(previous)
    event = new_events[0]
    contract = previous.metadata["runtime_goal_contract"]
    runtime = previous.metadata.get("xiaox_runtime") or {}
    proposal = event.data.get("proposal")
    if not isinstance(proposal, dict):
        raise ValueError("hierarchy revision requires a proposal mapping")
    expected = revise_hierarchy(
        prior,
        proposal,
        original_goal=contract["request"]["text"],
        calls=runtime.get("calls") or {},
        allowed_actions=runtime.get("allowed_actions"),
        budget_units=previous.metadata.get("ai_cost_budget_units"),
    )
    expected.update(
        owner_run_id=previous.run_id,
        root_run_id=(previous.metadata.get("task_context") or {}).get("root_run_id")
        or (previous.metadata.get("runtime_context") or {}).get("root_run_id")
        or previous.run_id,
        goal_contract_digest=contract["digest"],
    )
    if (
        expected != current
        or event.run_id != run.run_id
        or event.data.get("version") != expected["version"]
        or event.data.get("previous_digest") != canonical_digest(prior)
        or event.data.get("plan_digest") != canonical_digest(expected)
    ):
        raise ValueError("hierarchy plan must derive from its original revision and goal")


def preserve_run_evidence(
    run: AgentRun,
    previous: AgentRun | None,
    *,
    allow_safe_retry: bool = False,
    allow_planning_replacement: bool = False,
    allow_verified_xiaox_recovery: bool = False,
    allow_checkpoint_recovery: bool = False,
    allow_dispatch_reassignment: bool = False,
) -> None:
    """Keep receipts across mutable context updates; only a verified CAS replaces a plan."""
    _validate_run_status(run.status)
    _preserve_hierarchy_evidence(run, previous, cas=allow_planning_replacement)
    if previous is None:
        if allow_verified_xiaox_recovery or allow_checkpoint_recovery:
            raise ValueError("恢复投影必须绑定已存在的原任务")
        _preserve_llm_receipts(run, None)
        return
    _validate_run_status(previous.status)
    old = previous.metadata
    if run.metadata.get("dispatch_batch") != old.get("dispatch_batch"):
        raise LegacyTransitionError("the original dispatch child bindings are immutable")
    for field in ("dispatch_contract", "dispatch_decision", "dispatch_history"):
        if run.metadata.get(field) != old.get(field):
            if not allow_dispatch_reassignment:
                raise LegacyTransitionError(
                    "the original dispatch contract and decision are immutable"
                )
    if (
        not allow_dispatch_reassignment
        and old.get("dispatch_decision")
        and (
            (run.metadata.get("runtime_context") or {}).get("employee_id")
            != (old.get("runtime_context") or {}).get("employee_id")
        )
    ):
        raise LegacyTransitionError("the original dispatch employee cannot change")
    settled_xiaox = bool(
        allow_verified_xiaox_recovery
        and previous.metadata.get("runtime_type") == "xiaox"
        and previous.status in {"running", "waiting_user", "unknown"}
        and (old.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        and not old.get("stream_interruption")
        and not run.metadata.get("recovery")
        and not run.metadata.get("non_retryable")
        and (run.final_output.get("xiaox_result") or {}).get("exit_status")
        == "continuation_pending"
        and any(event.event_type == "runtime.reconciliation.verified" for event in run.events)
    )
    projected_xiaox = False
    if allow_verified_xiaox_recovery:
        from app.infrastructure.xiaox.receipt_projection import valid_receipt_projection_update

        # The paired SQL boundary has fenced the original queue and child rows.
        # Recompute its precise projection before any receipt merge changes it.
        projected_xiaox = valid_receipt_projection_update(
            run, previous, verified_child_recovery=settled_xiaox
        )
        if not projected_xiaox:
            raise LegacyTransitionError(
                "Xiaox recovery requires the verified original receipt projection"
            )
    from app.application.agent_orchestrator.verification_integrity import (
        preserve_verification_receipts,
        unchanged_receipt_observation,
        verified_pending_settlement,
    )

    preserve_verification_receipts(run, previous)
    if (run.run_id, run.user_id, run.created_at, tenant_id_of_run(run), mod_id_of_run(run)) != (
        previous.run_id,
        previous.user_id,
        previous.created_at,
        tenant_id_of_run(previous),
        mod_id_of_run(previous),
    ):
        raise ValueError("run identity cannot change")
    if (task_id := _explicit_task_id(previous)) and _explicit_task_id(run) != task_id:
        raise LegacyTransitionError("run task identity cannot change")
    from app.application.agent_orchestrator.run_model_support import preserve_model_requests

    preserve_model_requests(run, previous, compare_and_swap=allow_planning_replacement)
    from app.application.agent_orchestrator.run_state_dimensions import preserve_phase_evidence

    preserve_phase_evidence(
        run, previous, cas=allow_planning_replacement or allow_verified_xiaox_recovery
    )
    from app.infrastructure.xiaox.lifecycle import preserve_lifecycle_evidence

    preserve_lifecycle_evidence(run, previous, cas=allow_planning_replacement)
    generation, prior_generation = _planning_generation(run), _planning_generation(previous)
    if generation or prior_generation:
        if generation != prior_generation:
            if not allow_planning_replacement or not _valid_planning_replacement(run, previous):
                raise ValueError(
                    "planning generation replacement requires the original snapshot CAS"
                )
            assert_legacy_transition("agent", previous.status, run.status)
            _preserve_llm_receipts(run, previous)
            return
    settled_pending = allow_planning_replacement and verified_pending_settlement(run, previous)
    if old.get("non_retryable") and not (settled_pending or settled_xiaox):
        run.metadata["non_retryable"] = True
    recovery = {
        **({} if settled_pending or settled_xiaox else copy.deepcopy(old.get("recovery") or {})),
        **(run.metadata.get("recovery") or {}),
    }
    if (old.get("recovery") or {}).get(
        "state"
    ) == "manual_reconciliation_required" and not settled_xiaox:
        recovery["state"] = "manual_reconciliation_required"
    if recovery:
        run.metadata["recovery"] = recovery
    interruption = old.get("stream_interruption")
    if interruption:
        incoming = run.metadata.get("stream_interruption") or interruption
        state = copy.deepcopy(interruption if not interruption.get("worker_pending") else incoming)
        state.update(business_outcome="unknown", replay_allowed=False)
        run.metadata["stream_interruption"] = state
        run.metadata["non_retryable"] = True
        run.metadata.setdefault("recovery", {}).update(
            state="manual_reconciliation_required", stream_interruption=copy.deepcopy(state)
        )
        run.final_output["stream_interruption"] = copy.deepcopy(state)
    audit = {item["sequence"]: copy.deepcopy(item) for item in old.get("stream_tool_audit", [])}
    for item in run.metadata.get("stream_tool_audit", []):
        if item["sequence"] in audit and audit[item["sequence"]] != item:
            raise ValueError("stream tool receipt sequence already has different evidence")
        audit[item["sequence"]] = item
    if audit:
        run.metadata["stream_tool_audit"] = [audit[key] for key in sorted(audit)]
    if "receipt" in previous.final_output:
        run.final_output.setdefault("receipt", copy.deepcopy(previous.final_output["receipt"]))
    children = copy.deepcopy(old.get("child_results") or {})
    terminal = AGENT_TERMINAL_STATES
    for child_id, receipt in (run.metadata.get("child_results") or {}).items():
        if (
            not isinstance(receipt, dict)
            or receipt.get("parent_run_id") != run.run_id
            or receipt.get("tenant_id") != tenant_id_of_run(run)
        ):
            raise ValueError("child result does not belong to this parent run")
        prior = children.get(child_id)
        if prior is not None:
            if any(
                prior.get(key) != receipt.get(key)
                for key in (
                    "parent_task_id",
                    "parent_run_id",
                    "tenant_id",
                    "employee_id",
                    "budget_units",
                    "contract_sha256",
                )
            ):
                raise ValueError("child result identity cannot change")
            if prior.get("status") in terminal:
                if receipt.get("status") not in terminal:
                    continue
                if prior != receipt:
                    raise ValueError("terminal child result cannot change")
        children[child_id] = receipt
    if children:
        run.metadata["child_results"] = children
    if not allow_safe_retry and previous.status in terminal and "control" in old:
        # A delayed whole-run save may contribute receipts, but it cannot erase
        # or replace the command that permanently stopped the original run.
        run.metadata["control"] = copy.deepcopy(old["control"])
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        preview_continuation_params,
    )

    for field, identity in (("steps", "step_id"), ("tool_calls", "call_id")):
        incoming = {getattr(item, identity): item for item in getattr(run, field)}
        combined = {}
        for item in getattr(previous, field):
            key = getattr(item, identity)
            replacement = incoming.pop(key, None)
            resolved_approval = item.output.get("pending_approval") is True and any(
                event.event_type == "approval.resolved"
                and event.data.get("approval_request_id")
                in (item.output.get("approval") or {}).get("approval_request_ids", [])
                for event in run.events
            )
            preview_call = latest_step_call(previous, item) if field == "steps" else None
            preview_pause = bool(
                preview_call is not None
                and replacement is not None
                and replacement.status == "waiting_user"
                and replacement.output == preview_call.output
                and replacement.params == preview_continuation_params(previous, item, preview_call)
            )
            if replacement is None:
                replacement = copy.deepcopy(item)
            elif (
                (
                    item.status == "failed"
                    and (
                        old.get("non_retryable")
                        or (old.get("recovery") or {}).get("state")
                        == "manual_reconciliation_required"
                        or item.output.get("outcome") == "unknown"
                        or item.output.get("reconciliation_required")
                    )
                )
                or (
                    (
                        item.status == "completed"
                        or (field == "tool_calls" and item.status == "failed")
                    )
                    and replacement.status != item.status
                    and not resolved_approval
                    and not preview_pause
                )
            ) and getattr(replacement, "attempt_count", 0) <= getattr(item, "attempt_count", 0):
                # Keep the executor's step/call object alive: repair and result
                # processing retain this reference across repository checkpoints.
                observation = (
                    unchanged_receipt_observation(item, replacement)
                    if field == "tool_calls"
                    else None
                )
                replacement.__dict__.update(copy.deepcopy(item.__dict__))
                if observation is not None:
                    replacement.metadata["verification"] = observation
            combined[key] = replacement
        combined.update(incoming)
        setattr(run, field, list(combined.values()))
    events = {event.event_id: copy.deepcopy(event) for event in previous.events}
    for event in run.events:
        events.setdefault(event.event_id, event)
    run.events = list(events.values())
    if not (allow_safe_retry or settled_xiaox) and (
        (previous.status in terminal and run.status != previous.status)
        or (previous.status == "unknown" and run.status != previous.status)
        or (
            previous.status in {"paused", "blocked"}
            and run.status in {"queued", "planning", "running", "retrying"}
            and (
                old.get("stream_interruption")
                or old.get("non_retryable")
                or (old.get("recovery") or {}).get("state") == "manual_reconciliation_required"
            )
        )
    ):
        run.status, run.error = previous.status, previous.error
        run.final_output = {**run.final_output, **copy.deepcopy(previous.final_output)}
    if run.status == "cancelled" and (
        run.metadata.get("non_retryable")
        or recovery.get("state") == "manual_reconciliation_required"
    ):
        run.error = "任务已停止继续执行；已有调用结果仍需人工核对"
    if any(call.metadata.get("verification_contract") for call in run.tool_calls):
        from app.application.agent_orchestrator.result_verification import project_verification

        # The visible verdict follows the receipts actually retained above,
        # including rejected attempts to rewrite an unknown execution.
        project_verification(run)
    if allow_checkpoint_recovery:
        if canonicalize("agent", previous.status) != "running" or run.status != "queued":
            raise LegacyTransitionError("安全检查点恢复仅允许原在途任务重新入队")
    elif not (
        projected_xiaox
        or (
            settled_pending
            and previous.status == "blocked"
            and canonicalize("agent", run.status) == "succeeded"
        )
    ):
        assert_legacy_transition("agent", previous.status, run.status, retryable=allow_safe_retry)
    _preserve_llm_receipts(run, previous)


class SQLAlchemyAgentRunRepository:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        auto_create: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._auto_create = auto_create
        self._schema_ready = False
        self._schema_bind: object | None = None
        self._schema_lock = threading.RLock()

    @property
    def allows_schema_setup(self) -> bool:
        """Native checkpoints share the repository's explicit provisioning policy."""
        return self._auto_create

    def save(self, run: AgentRun) -> AgentRun:
        self._ensure_schema()
        with self._session_scope() as db:
            self.save_in_session(db, run)
        return self.get(run.run_id) or copy.deepcopy(run)

    def create_task_run(self, run: AgentRun, *, initial_only: bool = True) -> tuple[AgentRun, bool]:
        """Publish once; False admits an exact attempt/child under its existing task."""
        if not initial_only:
            from app.db.models.agent import AgentRunRecord

            try:
                with self.transaction() as db:
                    self._lock_task_record(db, task_from_run(run))
                    record = db.get(AgentRunRecord, run.run_id)
                    if record is not None:
                        current = self._record_to_run(record)
                        # The run may already belong to another task. Do not leave
                        # an admission-only task row or save a losing snapshot.
                        db.rollback()
                        if current is None:
                            raise ValueError("任务账本缺少执行记录")
                        return current, False
                    self.save_in_session(db, run)
            except IntegrityError:
                # Distinct task scopes can race on the same deterministic run ID.
                # The unique run row wins; the losing transaction creates nothing.
                current = self.get(run.run_id)
                if current is None:
                    raise
                return current, False
            return copy.deepcopy(run), True
        with self.transaction() as db:
            created = self._insert_task_record(db, task_from_run(run))
            if not created:
                from app.db.models.agent import AgentRunRecord, AgentTaskRecord

                task = (
                    db.query(AgentTaskRecord)
                    .filter_by(
                        tenant_id=tenant_id_of_run(run),
                        user_id=run.user_id,
                        task_id=self._run_task_id(run),
                    )
                    .one()
                )
                record = db.get(AgentRunRecord, task.active_run_id) if task.active_run_id else None
                current = self._record_to_run(record) if record is not None else None
                if current is None:
                    raise ValueError("任务账本缺少执行记录")
                return current, False
            self.save_in_session(db, run)
        return copy.deepcopy(run), True

    def save_stream_interruption_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        return valid_stream_interruption_update(run, previous) and self.save_if_unchanged(
            run, previous
        )

    def save_if_unchanged(
        self, run: AgentRun, previous: AgentRun, *, allow_safe_retry: bool = False
    ) -> bool:
        """CAS the complete snapshot, retaining the row lock through task persistence."""
        with self.transaction() as db:
            return self.save_if_unchanged_in_session(
                db, run, previous, allow_safe_retry=allow_safe_retry
            )

    def save_control_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        return valid_control_update(run, previous) and self.save_if_unchanged(run, previous)

    def save_stream_tool_audit_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        return valid_stream_tool_audit_update(run, previous) and self.save_if_unchanged(
            run, previous
        )

    def save_if_unchanged_in_session(
        self,
        db: Session,
        run: AgentRun,
        previous: AgentRun,
        *,
        allow_safe_retry: bool = False,
        allow_verified_xiaox_recovery: bool = False,
        checkpoint_recovery_at: str | None = None,
        allow_dispatch_reassignment: bool = False,
    ) -> bool:
        from app.db.models.agent import AgentRunRecord

        if run.run_id != previous.run_id:
            return False
        record = db.get(AgentRunRecord, previous.run_id)
        if record is None:
            return False
        current = self._record_to_run(record)
        if current is None or current.to_dict() != previous.to_dict():
            return False
        matched = (
            db.query(AgentRunRecord)
            .filter(
                AgentRunRecord.run_id == previous.run_id,
                AgentRunRecord.payload_json == record.payload_json,
            )
            .update({AgentRunRecord.status: record.status}, synchronize_session=False)
        )
        if matched != 1:
            return False
        try:
            self.save_in_session(
                db,
                run,
                allow_safe_retry=allow_safe_retry,
                allow_planning_replacement=True,
                allow_verified_xiaox_recovery=allow_verified_xiaox_recovery,
                checkpoint_recovery_at=checkpoint_recovery_at,
                require_requested_status=True,
                allow_dispatch_reassignment=allow_dispatch_reassignment,
            )
        except LegacyTransitionError:
            return False
        return True

    def save_in_session(
        self,
        db: Session,
        run: AgentRun,
        *,
        allow_safe_retry: bool = False,
        allow_planning_replacement: bool = False,
        allow_verified_xiaox_recovery: bool = False,
        checkpoint_recovery_at: str | None = None,
        require_requested_status: bool = False,
        allow_dispatch_reassignment: bool = False,
    ) -> None:
        """Lock then persist in the caller's transaction, preserving concurrent receipts."""
        from app.application.agent_orchestrator.business_harness import (
            ensure_terminal_business_result,
        )
        from app.db.models.agent import AgentRunRecord

        db.query(AgentRunRecord).filter(AgentRunRecord.run_id == run.run_id).update(
            {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
        )
        record = db.get(AgentRunRecord, run.run_id, populate_existing=True)
        previous = self._record_to_run(record) if record is not None else None
        if allow_dispatch_reassignment:
            from app.application.agent_orchestrator.employee_reassignment import (
                validate_dispatch_reassignment,
            )

            validate_dispatch_reassignment(db, run, previous)
        if checkpoint_recovery_at is not None:
            from app.application.agent_orchestrator.stale_run_reconciler import (
                validate_checkpoint_recovery,
            )

            if previous is None:
                raise ValueError("原任务不存在，不能恢复检查点")
            validate_checkpoint_recovery(db, run, previous, now=checkpoint_recovery_at)
        if allow_safe_retry:
            from app.application.agent_orchestrator.run_lifecycle import validate_safe_retry_update

            if previous is None:
                raise ValueError("原任务不存在，不能续跑")
            if previous.metadata.get("runtime_type") == "xiaox":
                from app.infrastructure.xiaox.receipt_projection import (
                    validate_failed_retry_update,
                )

                validate_failed_retry_update(db, run, previous)
            else:
                validate_safe_retry_update(run, previous)
        from app.application.agent_orchestrator.catalog_authority_retention import (
            preserve_catalog_run_authority,
        )

        requested_status = run.status
        _validate_run_status(requested_status)
        catalog_fenced = preserve_catalog_run_authority(db, run, previous)
        preserve_run_evidence(
            run,
            previous,
            allow_safe_retry=allow_safe_retry,
            allow_planning_replacement=allow_planning_replacement,
            allow_verified_xiaox_recovery=allow_verified_xiaox_recovery,
            allow_checkpoint_recovery=checkpoint_recovery_at is not None,
            allow_dispatch_reassignment=allow_dispatch_reassignment,
        )
        if catalog_fenced:
            # A signed permanent dispatch fence supersedes a previous failure;
            # the generic terminal-state guard still retains its original receipt.
            run.status = "cancelled"
        original_output = copy.deepcopy(run.final_output)
        preserved_status = run.status
        ensure_terminal_business_result(run)
        if previous is not None and run.status != preserved_status:
            assert_legacy_transition("agent", previous.status, run.status)
        if require_requested_status and run.status != requested_status:
            raise LegacyTransitionError("权威回执未接受请求的任务状态")
        run_terminal_metrics.record_state_transition(
            run,
            previous,
            requested_status=requested_status,
            session=db,
            original_output=original_output,
        )
        run_terminal_metrics.record_terminal_transition(run, previous, db)
        from app.application.agent_orchestrator.dispatch_budget_projection import (
            prepare_child_settlement,
            project_dispatch_budget,
        )

        project_dispatch_budget(db, self, run, previous)
        budget_parent = prepare_child_settlement(db, self, run, previous)
        run.touch()
        payload = json.dumps(run.to_dict(), ensure_ascii=False, default=str)
        if record is None:
            record = AgentRunRecord(
                run_id=run.run_id,
                user_id=run.user_id,
                status=run.status,
                intent=run.intent or None,
                plan_id=run.plan_id or None,
                message=run.message,
                payload_json=payload,
                created_at=run.created_at,
                updated_at=run.updated_at,
            )
            db.add(record)
        else:
            record.user_id = run.user_id
            record.status = run.status
            record.intent = run.intent or None
            record.plan_id = run.plan_id or None
            record.message = run.message
            record.payload_json = payload
            record.created_at = run.created_at
            record.updated_at = run.updated_at
        # Different run rows can belong to one task. Serialize the shared
        # projection as well as the run so an older attempt cannot win last.
        existing_task = self._task_record_to_model(self._lock_task_record(db, task_from_run(run)))
        self._save_task_record(db, task_from_run(run, existing=existing_task))
        if budget_parent is not None:
            db.flush()
            self.save_in_session(db, budget_parent)

    def get(self, run_id: str) -> AgentRun | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            record = db.get(AgentRunRecord, str(run_id or ""))
            return self._record_to_run(record) if record is not None else None

    def list_recent(
        self,
        *,
        user_id: str | None = None,
        limit: int = 50,
        tenant_id: str | None = None,
        mod_id: str | None = None,
        matches: Callable[[AgentRun], bool] | None = None,
        runtime_scope: RunContextScope | None = None,
        status: str | None = None,
    ) -> list[AgentRun]:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            query = db.query(AgentRunRecord)
            if user_id is not None:
                query = query.filter(AgentRunRecord.user_id == str(user_id))
            if status is not None:
                query = query.filter(AgentRunRecord.status == status)
            if runtime_scope is not None:
                query = query.filter(
                    _runtime_scope_candidates(
                        AgentRunRecord.payload_json, runtime_scope, db.get_bind().dialect.name
                    )
                )
            query = query.order_by(AgentRunRecord.updated_at.desc())
            if tenant_id is None and mod_id is None and matches is None and runtime_scope is None:
                records = query.limit(max(0, int(limit))).all()
                return [
                    run for record in records if (run := self._record_to_run(record)) is not None
                ]
            result: list[AgentRun] = []
            if limit <= 0:
                return result
            # Older rows store tenant only in their JSON payload. Filter before
            # applying the public limit, without loading all rows at once.
            for record in query.yield_per(100):
                run = self._record_to_run(record)
                if (
                    run is not None
                    and (tenant_id is None or tenant_id_of_run(run) == tenant_id)
                    and (mod_id is None or mod_id_of_run(run) == mod_id)
                    and (runtime_scope is None or runtime_scope.matches(run))
                    and (matches is None or matches(run))
                ):
                    result.append(run)
                    if len(result) >= limit:
                        break
            return result

    def list_task_runs(self, *, user_id: str, task_id: str) -> list[AgentRun]:
        """Resolve a durable task without relying on a recent-run window.

        ``task_id`` currently lives in the versioned AgentRun payload. SQLite
        preselects candidate runs before the mapper compares task identities.
        """
        self._ensure_schema()
        wanted_task = str(task_id or "")
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            query = db.query(AgentRunRecord).filter(AgentRunRecord.user_id == str(user_id or ""))
            if db.get_bind().dialect.name == "sqlite":
                query = query.filter(
                    _sqlite_identity_candidates(
                        AgentRunRecord.payload_json, _TASK_ID_PATH, wanted_task
                    )
                )
            records = query.order_by(
                AgentRunRecord.created_at.asc(), AgentRunRecord.run_id.asc()
            ).all()
            runs: list[AgentRun] = []
            for record in records:
                run = self._record_to_run(record)
                if run is None:
                    continue
                context = run.metadata.get("task_context")
                if isinstance(context, dict) and str(context.get("task_id") or "") == wanted_task:
                    runs.append(run)
            return runs

    def list_dispatch_history(
        self,
        *,
        user_id: str,
        tenant_id: str,
        mod_id: str,
        employee_ids: set[str],
        limit: int = 100,
        before: tuple[str, str] | None = None,
    ) -> list[AgentRun]:
        """SQL scopes precede the bounded cursor; another tenant cannot evict evidence."""
        from app.application.agent_orchestrator.run_knowledge import DISPATCH_PROTOCOL
        from app.db.models.agent import AgentRunRecord

        if not user_id or not employee_ids or limit <= 0:
            return []
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            column = AgentRunRecord.payload_json
            dialect = db.get_bind().dialect.name
            if dialect == "sqlite":
                payload = case((func.json_valid(column) == 1, column), else_="{}")

                def field(key):
                    return func.json_extract(payload, f"$.metadata.dispatch_decision.{key}")

            elif dialect == "postgresql":
                postgres_payload = sql_cast(
                    case((func.pg_input_is_valid(column, "jsonb"), column), else_="{}"), JSON
                )

                def field(key):
                    return func.json_extract_path_text(
                        postgres_payload, "metadata", "dispatch_decision", key
                    )

            else:
                raise ValueError(
                    "dispatch history requires the supported SQLite or PostgreSQL store"
                )
            query = db.query(AgentRunRecord).filter(
                AgentRunRecord.user_id == user_id,
                field("protocol") == DISPATCH_PROTOCOL,
                field("tenant_id") == tenant_id,
                field("mod_id") == mod_id,
                field("employee_id").in_(sorted(employee_ids)),
            )
            if before is not None:
                query = query.filter(
                    or_(
                        AgentRunRecord.updated_at < before[0],
                        and_(
                            AgentRunRecord.updated_at == before[0],
                            AgentRunRecord.run_id < before[1],
                        ),
                    )
                )
            records = (
                query.order_by(AgentRunRecord.updated_at.desc(), AgentRunRecord.run_id.desc())
                .limit(min(limit, 200))
                .all()
            )
            return [run for row in records if (run := self._record_to_run(row)) is not None]

    def storage_identity(self) -> object:
        """Bind view caches to the actual database, including desktop DB switches."""
        with self._session_scope(read_only=True) as db:
            return db.get_bind()

    def list_run_scopes(self, *, user_id: str) -> dict[str, list[tuple[str, str, str]]]:
        """Read current authorization scopes without hydrating unrelated payload fields."""
        user_id = str(user_id or "")
        self._ensure_schema()
        scopes: dict[str, list[tuple[str, str, str]]] = {}
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            if db.get_bind().dialect.name == "sqlite":
                # 只解析任务归属字段，避免构建每条运行的完整对象。
                rows = (
                    db.query(
                        *_sqlite_identity_columns(
                            AgentRunRecord.payload_json,
                            "$.user_id",
                            _TASK_ID_PATH,
                            _TENANT_PATH,
                            _MOD_PATH,
                        )
                    )
                    .filter(AgentRunRecord.user_id == user_id)
                    .all()
                )
                for row in rows:
                    if row.identity_json is None:
                        run = self._record_to_run(row)
                        if run is None or not (task_id := _explicit_task_id(run)):
                            continue
                        scope = (run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
                    else:
                        raw_user, raw_task, raw_tenant, raw_mod = json.loads(row.identity_json)
                        task_id = str(raw_task or "")
                        scope = (str(raw_user or ""), str(raw_tenant or ""), str(raw_mod or ""))
                    if task_id:
                        scopes.setdefault(task_id, []).append(scope)
                return scopes
        for run in self.list_task_runs_for_user(user_id=user_id):
            if task_id := _explicit_task_id(run):
                scopes.setdefault(task_id, []).append(
                    (run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
                )
        return scopes

    def recent_task_refs(
        self, *, user_id: str | None = None, tenant_id: str | None = None, limit: int = 200
    ) -> list[tuple[str, str, str]]:
        """Read recent (run_id, task_id, tenant_id) with SQLite projections."""
        limit = max(0, int(limit))
        if not limit:
            return []
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            if db.get_bind().dialect.name == "sqlite":
                query = db.query(
                    AgentRunRecord.run_id,
                    *_sqlite_identity_columns(
                        AgentRunRecord.payload_json, _TASK_ID_PATH, _TENANT_PATH
                    ),
                )
                if user_id is not None:
                    query = query.filter(AgentRunRecord.user_id == str(user_id))
                query = query.order_by(AgentRunRecord.updated_at.desc())
                if tenant_id is not None:
                    query = query.filter(
                        _sqlite_identity_candidates(
                            AgentRunRecord.payload_json, _TENANT_PATH, tenant_id
                        )
                    )
                else:
                    query = query.limit(limit)
                refs: list[tuple[str, str, str]] = []
                matched = 0
                for row in query.yield_per(100):
                    if row.identity_json is None:
                        run = self._record_to_run(row)
                        if run is None:
                            continue
                        task_id, run_tenant = _explicit_task_id(run), tenant_id_of_run(run)
                    else:
                        raw_task, raw_tenant = json.loads(row.identity_json)
                        task_id, run_tenant = str(raw_task or ""), str(raw_tenant or "")
                    if tenant_id is not None and run_tenant != tenant_id:
                        continue
                    if task_id:
                        refs.append((row.run_id, task_id, run_tenant))
                    matched += 1
                    if matched >= limit:
                        break
                return refs
        return [
            (run.run_id, task_id, tenant_id_of_run(run))
            for run in self.list_recent(user_id=user_id, tenant_id=tenant_id, limit=limit)
            if (task_id := _explicit_task_id(run))
        ]

    def task_keys(self, *, user_id: str) -> set[tuple[str, str]]:
        """Existing (tenant_id, task_id) pairs so callers need no per-run lookup."""
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskRecord

            rows = (
                db.query(AgentTaskRecord.tenant_id, AgentTaskRecord.task_id)
                .filter(AgentTaskRecord.user_id == str(user_id or ""))
                .all()
            )
            return {(str(tenant or ""), str(task_id or "")) for tenant, task_id in rows}

    def list_task_runs_for_user(self, *, user_id: str) -> list[AgentRun]:
        """All runs of one principal, hydrated once (used by scope filtering)."""
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            records = (
                db.query(AgentRunRecord).filter(AgentRunRecord.user_id == str(user_id or "")).all()
            )
            return [
                run
                for run in (self._record_to_run(record) for record in records)
                if run is not None
            ]

    def save_task(self, task: AgentTask) -> AgentTask:
        """Backfill the run projection or acknowledge its result; never write execution facts."""
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentRunRecord, AgentTaskRecord

            # Keep the run -> task lock order used by save_in_session. A late
            # acknowledgement cannot publish an older projection over a new run.
            run = None
            if task.active_run_id:
                db.query(AgentRunRecord).filter_by(run_id=task.active_run_id).update(
                    {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
                )
                run_record = db.get(AgentRunRecord, task.active_run_id, populate_existing=True)
                run = self._record_to_run(run_record) if run_record is not None else None
                if run is None:
                    raise ValueError("任务账本缺少执行记录")
                projection = task_from_run(run)
                if (projection.tenant_id, projection.user_id, projection.task_id) != (
                    task.tenant_id,
                    task.user_id,
                    task.task_id,
                ):
                    raise ValueError("任务投影与原执行记录身份不一致")
                current = self._task_record_to_model(self._lock_task_record(db, projection))
            else:
                # Historical task-only rows remain readable/acknowledgeable;
                # this presentation API cannot create a new execution authority.
                query = db.query(AgentTaskRecord).filter_by(
                    tenant_id=task.tenant_id, user_id=task.user_id, task_id=task.task_id
                )
                query.update(
                    {AgentTaskRecord.updated_at: AgentTaskRecord.updated_at},
                    synchronize_session=False,
                )
                task_record = query.populate_existing().one_or_none()
                if task_record is None:
                    raise ValueError("任务账本缺少执行记录")
                current = self._task_record_to_model(task_record)
            if (current.active_run_id, current.attempt, current.updated_at) != (
                task.active_run_id,
                task.attempt,
                task.updated_at,
            ):
                return current
            saved = copy.deepcopy(current)
            if run is not None:
                saved = task_from_run(run, existing=saved)
            saved.updated_at = current.updated_at
            read_at = task.metadata.get("read_at")
            if saved.status == current.status == "completed" and (
                current.attention_state == ""
                or (
                    current.attention_state == "result_unread"
                    and task.attention_state == ""
                    and isinstance(read_at, str)
                    and read_at
                )
            ):
                saved.attention_state = ""
                if current.attention_state == "result_unread":
                    saved.metadata["read_at"] = read_at
            self._save_task_record(db, saved)
        return copy.deepcopy(saved)

    def get_task(
        self, *, user_id: str, task_id: str, tenant_id: str | None = None
    ) -> AgentTask | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskRecord

            query = db.query(AgentTaskRecord).filter(
                AgentTaskRecord.user_id == str(user_id or ""),
                AgentTaskRecord.task_id == str(task_id or ""),
            )
            if tenant_id is not None:
                query = query.filter(AgentTaskRecord.tenant_id == str(tenant_id))
            records = query.limit(2).all()
            if len(records) != 1:
                return None
            return self._task_record_to_model(records[0])

    def list_tasks(
        self,
        *,
        user_id: str,
        tenant_id: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
        offset: int = 0,
    ) -> list[AgentTask]:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskRecord

            query = db.query(AgentTaskRecord).filter(AgentTaskRecord.user_id == str(user_id or ""))
            if tenant_id is not None:
                query = query.filter(AgentTaskRecord.tenant_id == str(tenant_id))
            if not include_archived:
                query = query.filter(
                    (AgentTaskRecord.archived_at.is_(None)) | (AgentTaskRecord.archived_at == "")
                )
            records = (
                query.order_by(AgentTaskRecord.updated_at.desc(), AgentTaskRecord.task_id.desc())
                .offset(max(0, int(offset)))
                .limit(max(0, int(limit)))
                .all()
            )
            return [self._task_record_to_model(record) for record in records]

    def archive_task(
        self,
        *,
        user_id: str,
        task_id: str,
        archived_at: str,
        tenant_id: str | None = None,
    ) -> AgentTask | None:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskRecord

            query = db.query(AgentTaskRecord).filter(
                AgentTaskRecord.user_id == str(user_id or ""),
                AgentTaskRecord.task_id == str(task_id or ""),
            )
            if tenant_id is not None:
                query = query.filter(AgentTaskRecord.tenant_id == str(tenant_id))
            records = query.limit(2).all()
            if len(records) != 1:
                return None
            record = records[0]
            record.archived_at = str(archived_at or "") or None
            record.updated_at = str(archived_at or record.updated_at)
        return self.get_task(user_id=user_id, task_id=task_id, tenant_id=tenant_id)

    def request_task_control(
        self, run_id: str, action: str, *, requested_by: str = ""
    ) -> TaskControlCommand:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord

            # Share the run fence used by recovery and control-state CAS. A
            # command cannot appear after recovery has inspected this run but
            # before that transaction commits. SQLite needs a real write here.
            db.query(AgentRunRecord).filter_by(run_id=str(run_id or "")).update(
                {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
            )
            record = db.get(AgentRunRecord, str(run_id or ""), populate_existing=True)
            run = self._record_to_run(record) if record is not None else None
            # Timestamp and supersession follow lock acquisition, so a waiter
            # cannot publish an older intent after a newer command has committed.
            command = TaskControlCommand(
                task_id=self._run_task_id(run),
                run_id=str(run_id or ""),
                action=cast(TaskControlAction, str(action)),
                requested_by=str(requested_by or ""),
            )
            superseded_at = utc_now_iso()
            requested = (
                db.query(AgentTaskCommandRecord)
                .filter(
                    AgentTaskCommandRecord.run_id == str(run_id or ""),
                    AgentTaskCommandRecord.status == "requested",
                )
                .all()
            )
            for previous in requested:
                previous.status = "superseded"
                previous.applied_at = superseded_at
            db.add(
                AgentTaskCommandRecord(
                    command_id=command.command_id,
                    task_id=command.task_id,
                    run_id=command.run_id,
                    action=command.action,
                    status=command.status,
                    requested_by=command.requested_by or None,
                    metadata_json=json.dumps(command.metadata, ensure_ascii=False, default=str),
                    created_at=command.created_at,
                    applied_at=command.applied_at or None,
                )
            )
        return command

    def latest_task_control(self, run_id: str) -> TaskControlCommand | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskCommandRecord

            record = (
                db.query(AgentTaskCommandRecord)
                .filter(AgentTaskCommandRecord.run_id == str(run_id or ""))
                .order_by(
                    AgentTaskCommandRecord.created_at.desc(),
                    AgentTaskCommandRecord.command_id.desc(),
                )
                .first()
            )
            return self._command_record_to_model(record) if record is not None else None

    def mark_task_control(
        self, command_id: str, status: str, *, applied_at: str = ""
    ) -> TaskControlCommand | None:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskCommandRecord

            record = db.get(AgentTaskCommandRecord, str(command_id or ""))
            if record is None:
                return None
            record.status = str(status or "requested")
            record.applied_at = str(applied_at or "") or None
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskCommandRecord

            updated = db.get(AgentTaskCommandRecord, str(command_id or ""))
            return self._command_record_to_model(updated) if updated is not None else None

    def list_events(self, run_id: str, *, after_event_id: str | None = None) -> list[RunEvent]:
        run = self.get(run_id)
        if run is None:
            return []
        events = run.events
        if after_event_id:
            for idx, event in enumerate(events):
                if event.event_id == after_event_id:
                    events = events[idx + 1 :]
                    break
        return events

    def clear(self) -> None:
        self._ensure_schema()
        with self._session_scope() as db:
            from sqlalchemy import or_, tuple_

            from app.application.agent_orchestrator.catalog_authority_retention import (
                catalog_retention,
                lock_catalog_cleanup,
            )
            from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord, AgentTaskRecord

            lock_catalog_cleanup(db)
            retained = catalog_retention(db)
            protected_tasks = (
                db.query(AgentTaskRecord.id)
                .filter(
                    or_(
                        tuple_(
                            AgentTaskRecord.tenant_id,
                            AgentTaskRecord.user_id,
                            AgentTaskRecord.task_id,
                        ).in_(retained.task_keys),
                        AgentTaskRecord.active_run_id.in_(retained.run_ids),
                        AgentTaskRecord.root_run_id.in_(retained.run_ids),
                    )
                )
                .all()
            )
            db.query(AgentTaskCommandRecord).filter(
                AgentTaskCommandRecord.run_id.not_in(retained.run_ids)
            ).delete(synchronize_session=False)
            db.query(AgentTaskRecord).filter(
                AgentTaskRecord.id.not_in([row.id for row in protected_tasks])
            ).delete(synchronize_session=False)
            db.query(AgentRunRecord).filter(AgentRunRecord.run_id.not_in(retained.run_ids)).delete(
                synchronize_session=False
            )

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[Session]:
        """Own one initialized storage transaction for cross-repository operations.

        The caller may use session-bound writes but must not commit or close the
        session. Successful writes commit once on exit; failures roll back.
        """
        self._ensure_schema()
        with self._session_scope(read_only=read_only) as db:
            yield db

    @contextmanager
    def _session_scope(self, *, read_only: bool = False) -> Iterator[Session]:
        session_factory = self._session_factory
        if session_factory is None:
            from app.db import HostSessionLocal

            # Scheduling state must be visible outside the originating Mod request.
            session_factory = HostSessionLocal
        with closing(session_factory()) as db, ExitStack() as rollback:
            # Failed reads also roll back; inactive sessions only need closing.
            rollback.callback(lambda: db.rollback() if db.is_active else None)
            yield db
            if not read_only:
                db.commit()
            rollback.pop_all()

    def _ensure_schema(self) -> None:
        # 就绪状态按 bind（引擎实例）键控：引擎缓存按 URL 解析，测试/多库环境下
        # DATABASE_URL 可能被切换（如桌面 runtime 直接改写 env），裸布尔会把
        # "A 库已建表"错误外推到 B 库（no such table: agent_runs）。
        # 与 task_execution_sql_repository._ensure_schema 的 bind-identity 模式一致。
        if not self._auto_create:
            return
        with self._schema_lock:
            with self._session_scope(read_only=True) as db:
                from app.db.bootstrap.orm_tables import _serialized_schema_bind
                from app.db.db_base import Base
                from app.db.models.agent import (
                    AgentRunRecord,
                    AgentTaskCommandRecord,
                    AgentTaskRecord,
                )

                bind = db.get_bind()
                if self._schema_ready and self._schema_bind is bind:
                    return
                with _serialized_schema_bind(bind) as schema_bind:
                    Base.metadata.create_all(
                        bind=schema_bind,
                        tables=[
                            cast(Table, AgentRunRecord.__table__),
                            cast(Table, AgentTaskRecord.__table__),
                            cast(Table, AgentTaskCommandRecord.__table__),
                        ],
                        checkfirst=True,
                    )
                self._schema_bind = bind
            # DDL on a caller-owned Connection can still be rolled back later.
            self._schema_ready = isinstance(bind, Engine)

    @staticmethod
    def _run_task_id(run: AgentRun | None) -> str:
        if run is None:
            return ""
        context = run.metadata.get("task_context")
        if isinstance(context, dict):
            return str(context.get("task_id") or run.run_id)
        return run.run_id

    @staticmethod
    def _task_record_values(task: AgentTask) -> dict:
        values = asdict(task)
        values["metadata_json"] = json.dumps(
            values.pop("metadata"), ensure_ascii=False, default=str
        )
        for key in (
            "active_run_id",
            "root_run_id",
            "conversation_id",
            "workspace_id",
            "workspace_path",
            "archived_at",
        ):
            values[key] = values[key] or None
        return values

    @classmethod
    def _insert_task_record(cls, db: Session, task: AgentTask) -> bool:
        from app.db.models.agent import AgentTaskRecord

        values = cls._task_record_values(task)
        dialect = db.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise ValueError(f"Unsupported task repository dialect: {dialect}")
        insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
        statement = (
            insert(AgentTaskRecord)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["tenant_id", "user_id", "task_id"])
        )
        if dialect == "postgresql":
            # psycopg resets rowcount when implicit RETURNING closes its cursor.
            return (
                db.execute(statement.returning(AgentTaskRecord.id)).scalar_one_or_none() is not None
            )
        return cast(CursorResult, db.execute(statement)).rowcount == 1

    @classmethod
    def _lock_task_record(cls, db: Session, task: AgentTask):
        from app.db.models.agent import AgentTaskRecord

        cls._insert_task_record(db, task)
        query = db.query(AgentTaskRecord).filter_by(
            tenant_id=task.tenant_id, user_id=task.user_id, task_id=task.task_id
        )
        query.update(
            {AgentTaskRecord.updated_at: AgentTaskRecord.updated_at}, synchronize_session=False
        )
        return query.populate_existing().one()

    @classmethod
    def _save_task_record(cls, db: Session, task: AgentTask) -> None:
        from app.db.models.agent import AgentTaskRecord

        record = (
            db.query(AgentTaskRecord)
            .filter(
                AgentTaskRecord.tenant_id == task.tenant_id,
                AgentTaskRecord.user_id == task.user_id,
                AgentTaskRecord.task_id == task.task_id,
            )
            .one_or_none()
        )
        values = cls._task_record_values(task)
        if record is None:
            db.add(AgentTaskRecord(**values))
        else:
            for key, value in values.items():
                setattr(record, key, value)

    _task_record_to_model = staticmethod(_task_record_to_model)
    _command_record_to_model = staticmethod(_command_record_to_model)
    _record_to_run = staticmethod(_record_to_run)


__all__ = ["SQLAlchemyAgentRunRepository"]
