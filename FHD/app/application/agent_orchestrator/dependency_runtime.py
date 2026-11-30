"""Read dependency evidence from the existing run ledger, never from model flags."""

from __future__ import annotations

import copy
import math
import os
from datetime import UTC, datetime
from typing import Any

from app.application.workflow.dependency_contracts import (
    DependencyEvidence,
    DependencyScope,
    dependency_evidence_key,
    evaluate_control_dependencies,
    evaluate_node_dependencies,
    node_dependency_sources,
)
from app.application.workflow.workflow_types import (
    plan_fingerprint,
    plan_from_dict,
    validate_plan_graph,
)


def dependency_scheduling(run: Any, plan: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Order eligible work using original observations and bounded planner hints.

    Hints can change preference, never authorization, resource identity, budget
    or the host concurrency ceiling. Actual admission reserves the original
    cost ledger again under its lock before invoking a tool.
    """
    from app.application.agent_orchestrator.budget import extract_ai_cost_budget_units

    clock = now or datetime.now(UTC)
    try:
        quota = min(32, max(1, int(os.environ.get("XCAGI_PLAN_PARALLEL_MAX") or "4")))
    except ValueError:
        quota = 1
    budget = extract_ai_cost_budget_units(run.metadata)
    spent = max(0, int(run.metadata.get("ai_cost_units_total") or 0))
    samples: dict[tuple[str, str], list[float]] = {}
    for call in run.tool_calls:
        if call.status == "completed" and call.duration_ms and call.duration_ms > 0:
            samples.setdefault((call.tool_id, call.action), []).append(call.duration_ms / 1000)
    estimates = {
        node.node_id: {
            "seconds": sum(values) / len(values),
            "samples": len(values),
            "source": "original_call_durations",
        }
        for node in plan.nodes
        if (values := samples.get((node.tool_id, node.action)))
    }
    hints = (plan.metadata or {}).get("scheduling") or {}
    hints = hints if isinstance(hints, dict) else {}

    def numbers(key: str) -> dict[str, float]:
        source = hints.get(key)
        if not isinstance(source, dict):
            return {}
        return {
            node.node_id: float(source[node.node_id])
            for node in plan.nodes
            if type(source.get(node.node_id)) in {int, float}
            and math.isfinite(source[node.node_id])
        }

    try:
        created = datetime.fromisoformat(run.created_at.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        created = clock.timestamp()
    first_seen: dict[str, float] = {}
    for event in run.events:
        if event.event_type != "workflow.dependencies":
            continue
        try:
            observed_at = datetime.fromisoformat(
                event.created_at.replace("Z", "+00:00")
            ).timestamp()
        except (ValueError, AttributeError):
            continue
        for item in event.data.get("nodes") or []:
            first_seen.setdefault(str(item.get("node_id") or ""), observed_at)
    return {
        "max_parallel": quota,
        "optimizer_enabled": os.environ.get("XCAGI_PLAN_OPTIMIZER", "1").lower()
        not in {"0", "false", "off"},
        "budget_units": None if budget is None else max(0, budget - spent),
        "estimates": estimates,
        "priorities": numbers("priorities"),
        "deadlines": numbers("deadlines"),
        "waiting_since": {
            node.node_id: first_seen.get(node.node_id, created) for node in plan.nodes
        },
        "now": clock.timestamp(),
    }


def bind_dependency_inputs(node: Any, facts: dict[str, Any], spec: Any) -> dict[str, Any]:
    """Resolve declared references from host-verified facts using the original binder."""
    from app.application.agent_orchestrator.param_references import (
        host_reference_params,
        resolve_references,
        unresolved_placeholders,
        validate_plan_references,
    )
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.workflow.dependency_contracts import (
        _AUTHORITY_FIELDS,
        DependencyBindingError,
        bind_inputs,
    )

    params = bind_inputs(node, facts["outputs"], output_versions=facts["output_versions"])
    protected = _AUTHORITY_FIELDS | {"permission", "permissions"}
    if any(
        (str(key).startswith("_") or key in protected)
        and (key in node.input_bindings or unresolved_placeholders(value))
        for key, value in params.items()
    ):
        raise DependencyBindingError("输入引用不能改变原任务身份或权限")
    # Only original plan templates are executable syntax. Typed upstream values
    # are overlaid afterwards and must never be fed through the legacy resolver.
    legacy = {key: value for key, value in node.params.items() if key not in node.input_bindings}
    host, deferred = host_reference_params(node.tool_id, node.action, legacy)
    sources = node_dependency_sources(node)
    if error := validate_plan_references(host, sources):
        raise DependencyBindingError(error)
    problems: list[str] = []
    resolved: dict[str, Any] = resolve_references(
        host, facts["outputs"], problems, spec.input_schema
    )
    if problems or unresolved_placeholders(resolved):
        raise DependencyBindingError("缺少合法且完整的原始上游输入")
    for path, original in deferred:
        target = resolved
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = original
    resolved.update({target: params[target] for target in node.input_bindings})
    validation = validate_tool_call(
        node.tool_id, node.action, resolved, allow_references_from=sources, resolved_spec=spec
    )
    if not validation.ok:
        raise DependencyBindingError(validation.message)
    return resolved


def resource_dependency_evidence(
    run: Any,
    repository: Any,
    plan: Any,
    facts: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, DependencyEvidence]:
    """Observe a node's own trusted admission requirements without reserving them.

    ``admission:<node_id>`` is a host observation, never an allocation or a
    business receipt. Actual dispatch must repeat the existing atomic admission
    under its current permission, approval, budget and queue fences. Missing
    inputs, unreadable occupation or unknown effects remain unknown under NOT.
    """
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.resource_claims import (
        _blockers,
        _scope_matches,
        read_resource_snapshot,
    )
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.workflow.resource_policy import resolve_resources
    from app.utils.operational_errors import BOUNDARY_ERRORS

    leaves: list[tuple[Any, dict[str, Any]]] = []
    for node in plan.nodes if plan is not None else []:
        pending = [node.condition]
        while pending:
            condition = pending.pop()
            if isinstance(condition, list):
                pending.extend(condition)
            elif isinstance(condition, dict):
                for operator in ("all", "any", "not"):
                    if operator in condition:
                        pending.append(condition[operator])
                if isinstance(condition.get("at_least"), dict):
                    pending.append(condition["at_least"].get("of"))
                if condition.get("kind") == "resource":
                    leaves.append((node, condition))
    if not leaves:
        return {}
    scope = facts["scope"]
    clock = (now or datetime.now(UTC)).isoformat()
    try:
        snapshot = read_resource_snapshot(repository, run)
        original = next((item for item in snapshot if item.run_id == run.run_id), None)
        valid_origin = bool(
            validate_plan_graph(plan) is None
            and original is not None
            and _scope_matches(original, run)
            and scope
            == DependencyScope(
                original.user_id,
                tenant_id_of_run(original),
                str(
                    (original.metadata.get("task_context") or {}).get("task_id") or original.run_id
                ),
                mod_id_of_run(original),
                str((original.metadata.get("runtime_context") or {}).get("parent_task_id") or ""),
            )
            and scope.tenant_id
        )
    except BOUNDARY_ERRORS:
        snapshot, valid_origin = [], False
    evidence: dict[str, DependencyEvidence] = {}
    for node, condition in leaves:
        key, source = str(condition.get("key") or ""), str(condition.get("source") or "")
        state = "unknown"
        observation: dict[str, Any] = {"code": "resource_observation_unavailable"}
        if valid_origin and not source and key == f"admission:{node.node_id}":
            try:
                spec = get_tool_action_spec(node.tool_id, node.action)
                if spec is not None:
                    observed = copy.deepcopy(node)
                    observed.params = bind_dependency_inputs(node, facts, spec)
                    demands = resolve_resources(observed, spec, tenant_id=scope.tenant_id)
                    blockers = _blockers(snapshot, run, "", demands, clock)
                    state = (
                        "satisfied"
                        if not blockers
                        else "waiting"
                        if all(item.get("code") == "resource_busy" for item in blockers)
                        else "unknown"
                    )
                    observation = {
                        "run_id": run.run_id,
                        "node_id": node.node_id,
                        "input_sha256": canonical_hash(observed.params),
                        "resources": [item.to_dict() for item in demands],
                        "blockers": blockers,
                        "observed_at": clock,
                    }
            except BOUNDARY_ERRORS:
                # An observation is optional evidence, never permission to bypass
                # the authoritative admission if the ledger or binding is unreadable.
                state = "unknown"
        evidence[dependency_evidence_key("resource", source, key)] = DependencyEvidence(
            "resource", key, scope, canonical_hash(observation), source, "", state
        )
    return evidence


def dependency_context(
    run: Any,
    repository: Any,
    *,
    now: datetime | None = None,
    include_resources: bool = True,
) -> dict[str, Any]:
    """Bind current original receipts to this owner, tenant, task and Mod.

    Stable keys: verification/approval ``result``; artifact ``artifact_id``;
    event ``child:<run_id>`` or ``after:<ISO-8601>``. Other event producers need
    an authenticated adapter; arbitrary run metadata never satisfies a leaf.
    """
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.plan_revision import frozen_node_ids
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        verified_step_output,
    )
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    runtime = run.metadata.get("runtime_context") or {}
    task = run.metadata.get("task_context") or {}
    scope = DependencyScope(
        run.user_id,
        tenant_id_of_run(run),
        str(task.get("task_id") or run.run_id),
        mod_id_of_run(run),
        str(runtime.get("parent_task_id") or ""),
    )
    plan = plan_from_dict(run.metadata.get("plan"))
    outputs, versions, evidence = {}, {}, {}
    statuses = {step.node_id: step.status for step in run.steps}

    def add(
        kind: str,
        key: str,
        receipt_id: str,
        *,
        source: str = "",
        version: str = "",
        state: str = "satisfied",
    ) -> None:
        evidence[dependency_evidence_key(kind, source, key)] = DependencyEvidence(
            kind,
            key,
            scope,
            receipt_id,
            source,
            version,
            state,
        )

    for step in run.steps:
        call = latest_step_call(run, step)
        if step.status == "completed":
            output = verified_step_output(run, step)
            from app.application.agent_orchestrator.clarification import control_verification_report

            original_verification = bool(
                call is not None
                and call.metadata.get("verification_contract")
                and (call.metadata.get("verification") or {}).get("accepted") is True
            )
            authenticated_control = control_verification_report(run, step) is not None
            source_accepted = (
                original_verification
                or authenticated_control
                or plan is None
                or plan.protocol_version == 1
            )
            if (
                source_accepted
                and output.get("success") is True
                and not output.get("reconciliation_required")
            ):
                outputs[step.node_id] = output
                versions[step.node_id] = canonical_hash(output)
                if (
                    call is not None
                    and (call.metadata.get("verification") or {}).get("accepted") is True
                ):
                    add(
                        "verification",
                        "result",
                        call.call_id,
                        source=step.node_id,
                        version=versions[step.node_id],
                    )
                    for artifact in run.artifacts:
                        if artifact.metadata.get(
                            "step_id"
                        ) == step.step_id and artifact.metadata.get("sha256"):
                            add(
                                "artifact",
                                artifact.artifact_id,
                                call.call_id,
                                source=step.node_id,
                                version=str(artifact.metadata["sha256"]),
                            )
            else:
                statuses[step.node_id] = "unknown"
        receipt = run.metadata.get("approval_receipt") or {}
        if receipt.get("step_id") == step.step_id and approval_scope_matches(run, step):
            add(
                "approval",
                "result",
                canonical_hash(receipt),
                source=step.node_id,
                version=str(run.metadata.get("plan_sha256") or ""),
            )
    pending = [node.condition for node in plan.nodes] if plan else []
    clock = now or datetime.now(UTC)
    children = None
    while pending:
        condition = pending.pop()
        if isinstance(condition, list):
            pending.extend(condition)
            continue
        if not isinstance(condition, dict):
            continue
        for operator in ("all", "any", "not"):
            if operator in condition:
                pending.append(condition[operator])
        if isinstance(condition.get("at_least"), dict):
            pending.append(condition["at_least"].get("of"))
        if condition.get("kind") != "event":
            continue
        key, source = str(condition.get("key") or ""), str(condition.get("source") or "")
        if key.startswith("after:"):
            try:
                due = datetime.fromisoformat(key[6:].replace("Z", "+00:00"))
                if due.tzinfo is None:
                    raise ValueError("durable wake time requires a timezone")
                add(
                    "event",
                    key,
                    key,
                    source=source,
                    state="satisfied" if clock >= due else "waiting",
                )
            except ValueError:
                add("event", key, key, source=source, state="invalid")
        elif key.startswith("child:"):
            from app.application.agent_orchestrator.run_audit_scope import project_child_results

            if children is None:
                children = project_child_results(
                    run, repository.get, require_verified_completion=True
                )
            child_id = key[6:]
            observed = children.get(child_id)
            if observed is not None:
                state = observed.get("status")
                add(
                    "event",
                    key,
                    child_id,
                    source=source,
                    version=canonical_hash(observed),
                    state="satisfied"
                    if observed.get("success") is True
                    else "failed"
                    if state in {"failed", "cancelled", "rejected"}
                    else "unknown",
                )
    invalidated = {
        node_id
        for record in run.metadata.get("dependency_invalidations") or []
        if record.get("status") == "invalid"
        for node_id in record.get("affected_node_ids") or []
    }
    if plan and invalidated:
        from app.application.agent_orchestrator.plan_revision import (
            affected_node_ids,
            remaining_dependency_recovery,
        )

        if recovery := remaining_dependency_recovery(run):
            invalidated = set(recovery["historical_node_ids"])
        invalidated = affected_node_ids(plan, invalidated)
    facts: dict[str, Any] = {
        "scope": scope,
        "evidence": evidence,
        "output_versions": versions,
        "statuses": statuses,
        "frozen_node_ids": sorted(frozen_node_ids(run)),
        "outputs": outputs,
        "invalidated": invalidated,
        "scheduling": dependency_scheduling(run, plan, now=now) if plan else {},
    }
    if include_resources:
        evidence.update(resource_dependency_evidence(run, repository, plan, facts, now=now))
    return facts


def dependency_projection(run: Any, decisions: dict[str, Any] | None = None) -> dict[str, Any]:
    """Safe UI projection of the graph; parameters and business data stay in SQL."""
    from app.application.workflow.resource_policy import critical_path

    plan = plan_from_dict(run.metadata.get("plan"))
    if plan is None:
        return {}
    states = {step.node_id: step.status for step in run.steps}
    edges: list[dict[str, str]] = []
    for node in plan.nodes:
        edges.extend(
            {"source": source, "target": node.node_id, "kind": "dependency"}
            for source in sorted(node_dependency_sources(node))
        )
        if node.parent_node_id:
            edges.append(
                {"source": node.parent_node_id, "target": node.node_id, "kind": "contains"}
            )
        edges.extend(
            {"source": node.node_id, "target": branch.target, "kind": "condition"}
            for branch in node.branches
        )
        if node.next:
            edges.append({"source": node.node_id, "target": node.next, "kind": "default"})
    return {
        "plan_id": plan.plan_id,
        "revision": plan.revision,
        "plan_sha256": plan_fingerprint(plan),
        "nodes": [
            {
                "node_id": node.node_id,
                "label": node.description or f"{node.tool_id}.{node.action}",
                "status": states.get(node.node_id, "pending"),
                "join": node.join,
            }
            for node in plan.nodes
        ],
        "edges": edges,
        "decisions": copy.deepcopy(decisions or {}),
        "critical_path": critical_path(
            plan,
            dependency_scheduling(run, plan)["estimates"],
            completed=[key for key, state in states.items() if state in {"completed", "skipped"}],
        ),
    }


def record_dependency_decisions(run: Any, decisions: dict[str, Any]) -> None:
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    projection = dependency_projection(run, decisions)
    digest = canonical_hash(projection)
    if run.metadata.get("dependency_projection_sha256") != digest:
        run.metadata["dependency_projection_sha256"] = digest
        run.add_event(
            "workflow.dependencies",
            "任务依赖已重新判定",
            {**projection, "sequence": len(run.events) + 1},
        )


def dependency_wait_expired(run: Any, *, now: datetime | None = None) -> bool:
    """Use the original host deadline; graph hints cannot extend a wait."""
    if not run.metadata.get("dependency_wait"):
        return False
    value = (run.metadata.get("runtime_context") or {}).get("dependency_wait_deadline_at")
    if not value:
        return False
    try:
        deadline = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            return True  # An invalid original deadline never opens a dispatch window.
        return (now or datetime.now(UTC)) >= deadline
    except ValueError:
        return True


def ready_after_wait(run: Any, repository: Any, *, now: datetime | None = None) -> bool:
    """A queue wake hint, with original authorization rechecked at dispatch."""
    if (
        run.status != "blocked"
        or not run.metadata.get("dependency_wait")
        or dependency_wait_expired(run, now=now)
    ):
        return False
    if (
        run.metadata.get("non_retryable")
        or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
    ):
        return False
    plan = plan_from_dict(run.metadata.get("plan"))
    if plan is None or validate_plan_graph(plan):
        return False
    if run.metadata.get("resource_wait"):
        from app.application.agent_orchestrator.resource_claims import resource_wait_ready

        if not resource_wait_ready(repository, run)["ready"]:
            return False
    facts = dependency_context(run, repository, now=now)
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    # A prior derived skip is not independent evidence. Rebuild unstarted
    # routing from the current original calls before deciding whether to wake.
    frozen = set(facts["frozen_node_ids"])
    for node_id, status in facts["statuses"].items():
        if status == "skipped" and node_id not in frozen:
            facts["statuses"][node_id] = "pending"
    controls = {}
    for _ in range(len(plan.nodes) + 1):
        changed = False
        for node in plan.nodes:
            if facts["statuses"].get(node.node_id, "pending") != "pending":
                continue
            control = evaluate_control_dependencies(plan, node, facts["statuses"], facts["outputs"])
            controls[node.node_id] = control
            if control is not None and control.state == "skipped":
                facts["statuses"][node.node_id] = "skipped"
                changed = True
        if not changed:
            break
    budgets = facts["scheduling"].get("budget_units")
    for node in plan.nodes:
        if node.node_id in facts["invalidated"]:
            continue
        if controls.get(node.node_id) is not None:
            continue
        spec = get_tool_action_spec(node.tool_id, node.action)
        if budgets is not None and int(getattr(spec, "cost_units", 0) or 0) > budgets:
            continue
        if evaluate_node_dependencies(
            plan,
            node,
            facts["statuses"],
            facts["outputs"],
            facts["evidence"],
            scope=facts["scope"],
            output_versions=facts["output_versions"],
            validate=False,
        ).ready:
            return True
    return False


def reconcile_dependency_waits(
    *,
    repository: Any,
    queue: Any,
    cursor: dict[str, str],
    stopped=lambda: False,
    limit: int = 30,
    now: datetime | None = None,
) -> int:
    """Reconcile bounded SQL waits into the original queue in one transaction.

    Events are wake hints, so lost, duplicated or out-of-order notifications do
    not change truth. The periodic existing dispatcher re-reads original rows;
    exact run CAS and the queue lease prevent duplicate dispatch after restart.
    """
    from app.application.agent_orchestrator.dependency_recovery import (
        dependency_compensation_checkpoint,
    )
    from app.application.agent_orchestrator.plan_revision import remaining_dependency_recovery
    from app.application.agent_orchestrator.resume_transaction import unresolved_effects
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord, AgentTaskExecutionRecord

    if (
        not isinstance(repository, SQLAlchemyAgentRunRepository)
        or not isinstance(queue, SQLAlchemyTaskExecutionRepository)
        or stopped()
    ):
        return 0
    queue._ensure_schema()
    with repository.transaction(read_only=True) as db:
        rows = (
            db.query(AgentRunRecord)
            .filter(
                AgentRunRecord.status == "blocked",
                AgentRunRecord.run_id > cursor.get("after", ""),
            )
            .order_by(AgentRunRecord.run_id)
            .limit(max(1, min(200, limit)))
            .all()
        )
        candidates = [run for row in rows if (run := repository._record_to_run(row)) is not None]
    resumed = 0
    for previous in candidates:
        if stopped():
            break
        cursor["after"] = previous.run_id
        compensation = (
            None
            if remaining_dependency_recovery(previous)
            else dependency_compensation_checkpoint(previous)
        )
        expired = False
        if compensation is None:
            if requires_retry_reconciliation(previous) or not previous.metadata.get(
                "dependency_wait"
            ):
                continue
            expired = dependency_wait_expired(previous, now=now)
            if not expired and not ready_after_wait(previous, repository, now=now):
                continue
        candidate = copy.deepcopy(previous)
        candidate.status, candidate.error = "queued", ""
        candidate.metadata["dispatch"] = {"state": "queued", "requested_by": previous.user_id}
        if compensation is not None:
            candidate.metadata["dependency_compensation"] = compensation
            candidate.add_event(
                "workflow.compensation_queued",
                "独立证据已确认依赖失效，原队列仅处理受影响动作的补偿",
                {
                    "intent_id": compensation["intent_id"],
                    "plan_revision": compensation["plan_revision"],
                },
            )
        else:
            candidate.add_event(
                "workflow.dependency_deadline_reached"
                if expired
                else "workflow.dependencies_released",
                "原等待期限已到，交由原执行者结算超时"
                if expired
                else "原始依赖条件已满足，原任务等待恢复",
                {"plan_revision": (candidate.metadata.get("plan") or {}).get("revision", 1)},
            )
        with repository.transaction() as db:
            # Use the same run lock as lifecycle commands. The second read is
            # authoritative even when notification ordering or observation raced.
            fenced = (
                db.query(AgentRunRecord)
                .filter_by(run_id=previous.run_id, status="blocked")
                .update(
                    {AgentRunRecord.status: AgentRunRecord.status},
                    synchronize_session=False,
                )
            )
            if fenced != 1:
                continue
            if (
                db.query(AgentTaskCommandRecord.command_id)
                .filter(
                    AgentTaskCommandRecord.run_id == previous.run_id,
                    AgentTaskCommandRecord.status == "requested",
                    AgentTaskCommandRecord.action.in_(("pause", "cancel")),
                )
                .first()
            ):
                continue
            effects = unresolved_effects(db, previous)
            if compensation is not None:
                if (
                    dependency_compensation_checkpoint(previous, open_effects=effects)
                    != compensation
                ):
                    continue
            elif effects:
                continue
            # This conditional write serializes against claim/cancel and avoids
            # reviving paused or cancelled queues with a stale observation.
            owned = (
                db.query(AgentTaskExecutionRecord)
                .filter(
                    AgentTaskExecutionRecord.run_id == previous.run_id,
                    AgentTaskExecutionRecord.state == "blocked",
                    AgentTaskExecutionRecord.lease_owner.is_(None),
                    AgentTaskExecutionRecord.user_id == previous.user_id,
                    AgentTaskExecutionRecord.tenant_id == tenant_id_of_run(previous),
                    AgentTaskExecutionRecord.task_id
                    == str(
                        (previous.metadata.get("task_context") or {}).get("task_id")
                        or previous.run_id
                    ),
                )
                .update({AgentTaskExecutionRecord.state: "blocked"}, synchronize_session=False)
            )
            if owned != 1 or not repository.save_if_unchanged_in_session(db, candidate, previous):
                continue
            row = db.get(AgentTaskExecutionRecord, previous.run_id)
            if row is None:
                raise ValueError("已锁定的原执行队列记录丢失")
            queue.enqueue_in_session(
                db, candidate, requested_by=previous.user_id, priority=row.priority
            )
            resumed += 1
    if len(candidates) < max(1, min(200, limit)):
        cursor.clear()
    return resumed
