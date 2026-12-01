"""Candidate comparison on the original SDK, run snapshot and revision transaction.

The model supplies alternative revisions, never host scores, a policy or a
winner. Evaluation has no business side effects. Activation remains exclusively
in ``submit_revision`` and the existing SQL parent/child/queue CAS.
"""

from __future__ import annotations

import copy
import math
import time
from typing import Any

from pydantic import ValidationError

from app.application.agent_orchestrator.plan_revision import (
    PlanRevision,
    PlanRevisionError,
    frozen_verified_results,
    goal_digest,
    plan_fingerprint,
)
from app.application.agent_orchestrator.redecomposition import RedecompositionBlocked
from app.application.agent_orchestrator.run_models import utc_now_iso
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.workflow.workflow_types import plan_to_dict, step_plan_nodes
from app.domain.neuro.cognition.plan_constraints import load_soft_constraints
from app.domain.task_lifecycle.agent_runtime_contract import goal_answers
from app.domain.task_lifecycle.plan_selection import (
    CandidateEvaluation,
    CandidatePlan,
    CandidateSet,
    ScheduleNode,
    SelectionPolicy,
    Signal,
    select_candidates,
    selection_digest,
    simulate_scenarios,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError

_KEY = "plan_selection"
_MAX_ROUNDS = 4
_MAX_UNITS = 2_000_000_000


def _snapshot(binding: Any, call: dict, child: Any) -> dict[str, Any]:
    """Bind execution facts; exclude only our read-only annotations and events.

    Independent review uses the original metered model route, so parent spend
    may increase during review. It is checked again by the original reservation
    gate, not excused or reset by this snapshot.
    """
    metadata = copy.deepcopy(child.metadata)
    for key in (_KEY, "plan_candidate_review"):
        metadata.pop(key, None)
    source = child.to_dict()
    source.pop("events", None)
    source.pop("updated_at", None)
    source["metadata"] = metadata
    return {
        "child": source,
        "parent_run_id": binding.run_id,
        "parent_goal_digest": goal_digest(binding.run),
        "parent_calls_digest": selection_digest(binding.metadata.get("calls") or {}),
        "parent_answers_digest": selection_digest(goal_answers(binding.run)),
        "authority": binding.context,
        "generation": binding.metadata.get("generation"),
        "model_route": binding.metadata.get("runtime_config") or {},
        "deadline": binding.metadata.get(
            "execution_deadline_at", binding.metadata.get("deadline_at")
        ),
        "parent_budget": binding.run.metadata.get("ai_cost_budget_units"),
        "original_call": {
            key: call.get(key)
            for key in (
                "fingerprint",
                "child_run_id",
                "child_task_id",
                "tool_id",
                "action",
                "params",
            )
        },
    }


def selection_context(bridge: Any, binding: Any, call_id: str) -> dict[str, Any]:
    from app.application.agent_orchestrator.plan_selection_feedback import selection_history
    from app.infrastructure.xiaox.plan_revisions import bound_revision_child

    binding, call, child = bound_revision_child(bridge, binding, call_id)
    context = _snapshot(binding, call, child)
    return {
        "context_digest": selection_digest(context),
        "candidate_schema": CandidateSet.model_json_schema(),
        "evaluation_tool": "evaluate_task_plans",
        "source_tool": "propose_task_strategies",
        "source_rule": "Use original registered candidate IDs, revisions and schemas; refresh this context after registration.",
        "submission_tool": "revise_task_plan",
        "maximum_candidates": 8,
        "maximum_evaluation_rounds": _MAX_ROUNDS,
        "policy_version": "wg06.lower-bound.v1",
        "current_decision": copy.deepcopy((child.metadata.get(_KEY) or {}).get("decision")),
        "activation_boundary": "stopped_original_run_with_settled_effects",
        "verified": False,
        "history": selection_history(bridge.store.repository, child),
    }


def _budget(binding: Any, child: Any) -> int:
    from app.application.agent_orchestrator.budget import (
        budget_exceeded_payload,
        extract_ai_cost_budget_units,
    )
    from app.application.agent_runtime.verification_budget import verification_reserve

    values = []
    for run, runtime in (
        (child, child.metadata.get("xiaox_runtime") or {}),
        (binding.run, binding.metadata),
    ):
        if budget_exceeded_payload(run, scope="candidate_selection"):
            raise XiaoxBindingError("selection_budget_invalid", "原任务预算已耗尽或无效")
        ceiling = extract_ai_cost_budget_units(run.metadata)
        if ceiling is not None:
            if type(ceiling) is not int or ceiling < 0:
                raise XiaoxBindingError("selection_budget_invalid", "原任务预算无效")
            reserve = verification_reserve(runtime)[1]
            spent = int(run.metadata.get("ai_cost_units_total") or 0)
            held = int(run.metadata.get("reserved_cost_units") or 0)
            if run.run_id == binding.run_id:
                target = (child.metadata.get("task_context") or {}).get("task_id")
                own = max(
                    (
                        int(row.get("reservation_units") or 0)
                        for row in (runtime.get("calls") or {}).values()
                        if row.get("child_task_id") == target
                    ),
                    default=0,
                )
                held = max(0, held - own)
            values.append(max(0, ceiling - spent - reserve - held))
    return min(values, default=_MAX_UNITS)


def _policy(binding: Any, child: Any) -> SelectionPolicy:
    # The existing host SoftConstraints policy is the only configuration source.
    # MCP arguments cannot set weights, budgets, deadlines or confidence gates.
    config = copy.deepcopy(load_soft_constraints().plan_selection)
    config["budget_units"] = min(_budget(binding, child), _MAX_UNITS)
    deadlines = [
        value
        for runtime in (binding.metadata, child.metadata.get("xiaox_runtime") or {})
        if (value := runtime.get("execution_deadline_at", runtime.get("deadline_at"))) is not None
    ]
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in deadlines):
        raise XiaoxBindingError("selection_deadline_invalid", "原任务时限无效")
    deadline = min(deadlines) if deadlines else None
    config["deadline_ms"] = (
        min(_MAX_UNITS, max(0, int((deadline - time.time()) * 1000)))
        if deadline is not None
        else _MAX_UNITS
    )
    return SelectionPolicy.model_validate(config)


def _freeze(bridge: Any, previous: Any, record: dict[str, Any]) -> Any:
    current = copy.deepcopy(previous)
    current.metadata[_KEY] = copy.deepcopy(record)
    current.add_event(
        "plan.candidates.evaluated",
        "原任务候选计划评估证据已冻结",
        {
            "decision_id": record["decision_id"],
            "candidate_set_digest": record["candidate_set_digest"],
            "status": record["decision"]["status"],
            "selected_candidate_id": record.get("selected_candidate_id"),
        },
    )
    if not bridge.store.repository.save_if_unchanged(current, previous):
        raise XiaoxBindingError("selection_conflict", "原任务进展变化，未保存过期评估")
    return bridge.store.repository.get(previous.run_id)


def _record_valid(record: dict[str, Any]) -> bool:
    history = record.get("history") or []
    if (
        not isinstance(history, list)
        or len(history) >= _MAX_ROUNDS
        or any(not isinstance(row, dict) for row in history)
    ):
        return False
    # Each flat entry retains the digest of its original complete record.
    # Reconstruct its preceding history to verify every bounded prior round.
    return all(
        isinstance(row, dict)
        and bool(row.get("record_digest"))
        and row["record_digest"]
        == selection_digest({key: value for key, value in row.items() if key != "record_digest"})
        for row in [
            *({**row, "history": history[:index]} for index, row in enumerate(history)),
            record,
        ]
    )


def selection_receipt(binding: Any, child: Any) -> dict[str, Any] | None:
    """Project independently frozen obligations from the original SQL child.

    Parent verification must consume every original obligation, including those
    outside this local replacement. Local selection never proves completion.
    """
    record = child.metadata.get(_KEY) or {}
    if not record:
        return None
    if not _record_valid(record):
        raise XiaoxBindingError("selection_record_invalid", "原选优回执摘要无效")
    review = record.get("review") or {}
    inventory = review.get("inventory")
    if inventory is None:
        return None
    if (
        record.get("run_id") != child.run_id
        or record.get("owner_id") != child.user_id
        or record.get("tenant_id") != tenant_id_of_run(child)
        or record.get("mod_id") != mod_id_of_run(child)
        or record.get("original_goal_digest") != goal_digest(binding.run)
        or record.get("child_goal_digest") != goal_digest(child)
        or review.get("inventory_digest") != selection_digest(inventory)
        or review.get("report_digest")
        != selection_digest({key: value for key, value in review.items() if key != "report_digest"})
    ):
        raise XiaoxBindingError("selection_evidence_changed", "原目标义务来源或作用域无法核对")
    projected = {
        "parent_goal_digest": record["original_goal_digest"],
        "child_run_id": child.run_id,
        "decision_id": record["decision_id"],
        "plan_version": int((child.metadata.get("plan_revision") or {}).get("version", 0)),
        "inventory_digest": review["inventory_digest"],
        "inventory": copy.deepcopy(inventory),
    }
    return {**projected, "digest": selection_digest(projected)}


def _schedule(
    bridge: Any, binding: Any, child: Any, graph: Any, revision: PlanRevision
) -> tuple[list[ScheduleNode], int, list[Any]]:
    # The current original per-run executor is serial. Never assume extra worker
    # slots just because the generator labels a plan "parallel".
    completed = {step.node_id for step in child.steps if step.status == "completed"}
    ordered, error = step_plan_nodes(graph)
    if error:
        raise XiaoxBindingError("selection_dependency_invalid", error)
    pending = [node for node in ordered if node.node_id not in completed]
    identities = {node.node_id for node in pending}
    parents = {node.node_id: set(node.depends_on) & identities for node in pending}
    for source in pending:
        for target in [source.next, *(branch.target for branch in source.branches)]:
            if target in parents:
                parents[target].add(source.node_id)
    specs, schedule = [], []
    for node in pending:
        parameters = bridge.action_parameters(
            {"tool_id": node.tool_id, "action": node.action, "params": node.params}
        )
        spec = bridge.authorized_action_spec(
            binding, {"tool_id": node.tool_id, "action": node.action, "params": parameters}
        )
        specs.append(spec)
        timeout = float(spec.timeout_seconds or 0)
        if not math.isfinite(timeout) or timeout <= 0 or timeout * 1000 > _MAX_UNITS:
            raise XiaoxBindingError(
                "selection_duration_unknown", "宿主工具缺少有效时限，不能声称可按时完成"
            )
        resources = {"original_worker": 1}
        contract = revision.contracts.get(node.node_id)
        for key in contract.exclusive_resources if contract else ():
            resources["exclusive:" + key] = 1
        # This is a catalogue timeout bound, not an observed expected duration.
        schedule.append(
            ScheduleNode(
                node_id=node.node_id,
                duration_ms=math.ceil(timeout * 1000),
                depends_on=sorted(parents[node.node_id]),
                resources=resources,
            )
        )
    duration = sum(node.duration_ms for node in schedule)
    if duration > _MAX_UNITS:
        raise XiaoxBindingError("selection_duration_invalid", "候选计划时间上界过大")
    return schedule, max(duration, revision.estimated_duration_ms), specs


def _signals(
    candidate: Any,
    review: dict,
    specs: list[Any],
    graph: Any,
    child: Any,
    cost: int,
    duration: int,
    policy: SelectionPolicy,
    evidence: dict,
) -> dict[str, Signal]:
    digest = selection_digest(evidence)

    from typing import Literal

    def signal(
        value: float,
        source: Literal[
            "measured", "independent_review", "catalog", "simulation", "model_estimate", "unknown"
        ],
        confidence: float,
    ) -> Signal:
        return Signal(
            value=float(value), source=source, confidence=confidence, evidence_digest=digest
        )

    risk = max(({"low": 0.2, "medium": 0.6, "high": 1.0}[spec.risk] for spec in specs), default=1.0)
    preserved = frozen_verified_results(child)
    result = {
        "quality": signal(review["quality"], "independent_review", min(review["confidence"], 0.8))
        if review.get("quality") is not None
        else Signal(),
        "risk": signal(1 - risk, "catalog", 1.0),
        "cost": signal(1 - min(1, cost / max(1, policy.budget_units)), "catalog", 0.5),
        "time": signal(1 - min(1, duration / max(1, policy.deadline_ms)), "catalog", 0.5),
        "recovery": signal(
            # Extra reads cannot dilute a non-replayable write's recovery risk.
            min((int(spec.read_only or spec.idempotent) for spec in specs), default=0),
            "catalog",
            0.9,
        ),
        "resource": signal(1.0 / max(1, len(specs)), "catalog", 0.5),
        "reuse": signal(len(preserved) / max(1, len(graph.nodes)), "measured", 1.0),
    }
    for metric in ("success", "adaptability"):
        estimate = candidate.predictions.get(metric)
        result[metric] = (
            signal(estimate.value, "model_estimate", min(0.35, estimate.confidence))
            if estimate and estimate.value is not None
            else Signal()
        )
    return result


def _comparison_context(binding: Any, candidates: CandidateSet) -> dict[str, Any]:
    schemas = set()
    for candidate in candidates.candidates:
        nodes = candidate.revision.get("nodes")
        for node in nodes if isinstance(nodes, list) else ():
            if isinstance(node, dict) and all(
                isinstance(node.get(key), str) for key in ("node_id", "tool_id", "action")
            ):
                schemas.add(
                    (
                        node["tool_id"],
                        node["action"],
                        candidate.schema_digests.get(node["node_id"], ""),
                    )
                )
    return {
        "model_version": selection_digest(binding.metadata.get("runtime_config") or {}),
        "environment_version": selection_digest({"schemas": sorted(schemas), "worker_capacity": 1}),
        "budget_digest": selection_digest(
            {
                "cost_limit": binding.run.metadata.get("ai_cost_budget_units"),
                "max_active_seconds": (binding.metadata.get("runtime_config") or {}).get(
                    "max_active_seconds"
                ),
                "review_reserve": binding.metadata.get("verification_budget") or {},
            }
        ),
        "judge_version": "wg06.independent-obligations.v1",
        "dataset_digest": None,
        "case_id": None,
    }


def _origin(bridge: Any, binding: Any, child: Any, candidate: CandidatePlan) -> dict[str, Any]:
    from app.infrastructure.xiaox.strategy_proposals import selection_evidence

    evidence = selection_evidence(
        bridge,
        binding,
        child,
        {
            "strategy_candidate_id": candidate.candidate_id,
            "schema_digests": candidate.schema_digests,
            "selection_reason": "WG06 independent evaluation of the original registered candidate",
        },
        PlanRevision.model_validate(candidate.revision).model_dump(mode="json"),
    )
    if evidence is None:
        raise XiaoxBindingError("strategy_candidate_missing", "候选必须先在原任务登记")
    return {
        key: evidence[key]
        for key in (
            "candidate_id",
            "batch_id",
            "candidate_digest",
            "context_digest",
            "revision_digest",
        )
    }


def recheck_selection_publication(binding: Any, call: dict, child: Any, args: dict) -> None:
    """Fence parent progress again after admission and before the original SQL CAS."""
    record = child.metadata.get(_KEY) or {}
    if not args.get("selection_id"):
        return
    parent = _snapshot(binding, call, child)
    parent.pop("child")
    if (
        not _record_valid(record)
        or args["selection_id"] != record.get("decision_id")
        or selection_digest(parent) != record.get("parent_context_digest")
    ):
        raise XiaoxBindingError("selection_context_changed", "原父任务在准入期间变化")
    _current_policy(record, binding, child)


def evaluate_task_plans(bridge: Any, binding: Any, args: dict[str, Any]) -> dict[str, Any]:
    from app.application.agent_orchestrator.plan_selection_feedback import (
        goal_comparison_digest,
        selection_history,
    )
    from app.application.agent_orchestrator.strategy_candidates import StrategyCandidateError
    from app.application.agent_runtime.plan_candidate_review import review_plan_candidates
    from app.infrastructure.xiaox.plan_revisions import (
        bound_revision_child,
        preflight_revision,
    )

    call_id = str(args.get("call_id") or "")
    binding, call, child = bound_revision_child(bridge, binding, call_id)
    try:
        candidates = CandidateSet.model_validate(args.get("candidate_set"))
        policy = _policy(binding, child)
    except (ValidationError, ValueError) as exc:
        raise XiaoxBindingError(
            "selection_contract_invalid", "候选集或宿主策略不符合严格合同"
        ) from exc
    context_digest = selection_digest(_snapshot(binding, call, child))
    if candidates.context_digest != context_digest:
        raise XiaoxBindingError("selection_context_changed", "原上下文已变化，请读取当前恢复上下文")
    candidate_set_digest = selection_digest(candidates.model_dump(mode="json"))
    previous = child.metadata.get(_KEY) or {}
    if previous and not _record_valid(previous):
        raise XiaoxBindingError("selection_record_invalid", "原选优证据摘要无效")
    same_input = (
        previous.get("context_digest") == context_digest
        and previous.get("candidate_set_digest") == candidate_set_digest
        and SelectionPolicy.model_validate(previous["policy"]).model_dump(
            exclude={"budget_units", "deadline_ms"}
        )
        == policy.model_dump(exclude={"budget_units", "deadline_ms"})
    )
    if same_input and previous.get("phase") != "evaluating":
        return {
            "success": True,
            "replayed": True,
            "selection_id": previous["decision_id"],
            "decision": copy.deepcopy(previous["decision"]),
            "verified": False,
        }
    round_number = int(previous.get("round", 0)) + (0 if same_input else 1)
    if round_number > _MAX_ROUNDS:
        raise XiaoxBindingError("selection_limit_reached", "原任务候选评估次数已耗尽")
    history = copy.deepcopy(previous.get("history") or [])
    if previous and not same_input:
        # Preserve complete prior comparison evidence in the original run. The
        # bounded flat history avoids recursive copies and a second fact store.
        history.append(
            {key: copy.deepcopy(value) for key, value in previous.items() if key != "history"}
        )
    if same_input:
        policy = SelectionPolicy.model_validate(previous["policy"])
        pending = previous
    else:
        pending = {
            "schema": "plan_selection.v1",
            "phase": "evaluating",
            "round": round_number,
            "context_digest": context_digest,
            "candidate_set_digest": candidate_set_digest,
            "candidate_set": candidates.model_dump(mode="json"),
            "policy": policy.model_dump(mode="json"),
            "plan_version": int((child.metadata.get("plan_revision") or {}).get("version", 0)),
            "selected_candidate_id": None,
            "activated_version": None,
            "created_at": utc_now_iso(),
            "history": history,
            "decision": {
                "status": "UNKNOWN",
                "reason": "evaluation_in_progress",
                "selected_candidate_id": None,
            },
        }
        pending["decision_id"] = selection_digest(
            {
                "run_id": child.run_id,
                "context_digest": context_digest,
                "candidate_set_digest": candidate_set_digest,
                "round": round_number,
                "policy": pending["policy"],
            }
        )
        pending["record_digest"] = selection_digest(pending)
        child = _freeze(bridge, child, pending)
    prepared, assessments, revisions, costs, schedules, origins = {}, {}, {}, {}, {}, {}
    for candidate in candidates.candidates:
        identity = candidate.candidate_id
        try:
            revision = PlanRevision.model_validate(candidate.revision)
            origins[identity] = _origin(bridge, binding, child, candidate)
            _run, graph, cost, _specs = preflight_revision(
                bridge, binding, child, revision, candidate.schema_digests
            )
            schedule, duration, specs = _schedule(bridge, binding, child, graph, revision)
            if (
                max(cost, revision.estimated_cost_units) > policy.budget_units
                or duration > policy.deadline_ms
            ):
                raise XiaoxBindingError(
                    "selection_budget_exceeded", "候选计划超过当前原任务费用或单次执行时间上界"
                )
            prepared[identity], revisions[identity] = graph, revision
            costs[identity], schedules[identity] = (
                max(cost, revision.estimated_cost_units),
                (schedule, duration, specs),
            )
            assessments[identity] = CandidateEvaluation(
                candidate_id=identity,
                fingerprint=plan_fingerprint(graph),
                constraint_status="UNKNOWN",
                cost_units=costs[identity],
                duration_ms=duration,
                schedule_nodes=schedule,
                resource_capacities={key: 1 for node in schedule for key in node.resources},
            )
        except (
            PlanRevisionError,
            StrategyCandidateError,
            RedecompositionBlocked,
            XiaoxBindingError,
            ValidationError,
            ValueError,
        ) as exc:
            assessments[identity] = CandidateEvaluation(
                candidate_id=identity,
                fingerprint=selection_digest(candidate.revision),
                constraint_status="INFEASIBLE",
                rejection_reasons=[getattr(exc, "code", "revision_contract_invalid")],
                cost_units=0,
                duration_ms=0,
            )
    review: dict[str, Any] = (
        review_plan_candidates(
            bridge,
            binding,
            child,
            candidates,
            {key: plan_to_dict(graph) for key, graph in prepared.items()},
        )
        if prepared
        else {"status": "BLOCKED", "error_code": "no_admissible_graph"}
    )
    # Review is a distinct, metered read-only call. Re-read all authority and
    # child facts afterwards; its own annotations never change this identity.
    binding, call, child = bound_revision_child(bridge, binding, call_id)
    if selection_digest(_snapshot(binding, call, child)) != context_digest:
        raise XiaoxBindingError("selection_context_changed", "独立审查期间原任务或授权变化")
    current_policy = _policy(binding, child)
    if current_policy.model_dump(exclude={"budget_units", "deadline_ms"}) != policy.model_dump(
        exclude={"budget_units", "deadline_ms"}
    ):
        raise XiaoxBindingError("selection_policy_changed", "独立审查期间宿主选优策略变化")
    policy = policy.model_copy(
        update={
            "budget_units": min(policy.budget_units, current_policy.budget_units),
            "deadline_ms": min(policy.deadline_ms, current_policy.deadline_ms),
        }
    )
    for candidate in candidates.candidates:
        if candidate.candidate_id in prepared:
            if _origin(bridge, binding, child, candidate) != origins[candidate.candidate_id]:
                raise XiaoxBindingError("strategy_context_stale", "独立审查期间原候选来源变化")
    comparison_context = _comparison_context(binding, candidates)
    policy_version = selection_digest(
        policy.model_dump(
            mode="json", exclude={"budget_units", "deadline_ms", "current_candidate_id"}
        )
    )
    original_contract = copy.deepcopy(binding.run.metadata["runtime_goal_contract"])
    comparison_digest = goal_comparison_digest(original_contract)
    reference = copy.deepcopy(child)
    reference.metadata[_KEY] = {
        "evaluation_context": comparison_context,
        "policy_version": policy_version,
        "original_goal_digest": goal_digest(binding.run),
        "original_goal_contract": original_contract,
        "goal_comparison_digest": comparison_digest,
    }
    history_projection = selection_history(bridge.store.repository, reference)
    for candidate in candidates.candidates:
        identity = candidate.candidate_id
        if identity not in prepared:
            continue
        verdict = (review.get("candidates") or {}).get(identity) or {}
        rows = verdict.get("coverage") or []
        if verdict.get("violations") or any(row.get("status") == "uncovered" for row in rows):
            assessments[identity] = assessments[identity].model_copy(
                update={
                    "constraint_status": "INFEASIBLE",
                    "rejection_reasons": ["independent_goal_review_rejected"],
                }
            )
            continue
        if (
            review.get("status") != "REVIEWED"
            or not rows
            or verdict.get("quality") is None
            or verdict.get("confidence", 0) < policy.minimum_confidence
            or any(row.get("status") not in {"covered", "not_applicable"} for row in rows)
        ):
            assessments[identity] = assessments[identity].model_copy(
                update={"rejection_reasons": [review.get("error_code") or "goal_coverage_unknown"]}
            )
            continue
        schedule, duration, specs = schedules[identity]
        signals = _signals(
            candidate,
            verdict,
            specs,
            prepared[identity],
            child,
            costs[identity],
            duration,
            policy,
            {
                "review": review,
                "revision": revisions[identity].model_dump(mode="json"),
                "schema_digests": candidate.schema_digests,
            },
        )
        observations = [
            row
            for row in history_projection["outcomes"]
            if row.get("selected_strategy") == candidate.strategy
            and row.get("plan_fingerprint") == assessments[identity].fingerprint
            and type(row.get("success")) is bool
        ]
        if len(observations) >= 5:
            signals["success"] = Signal(
                value=sum(row["success"] for row in observations) / len(observations),
                source="measured",
                confidence=min(0.8, len(observations) / (len(observations) + 5)),
                evidence_digest=selection_digest([row["observation_id"] for row in observations]),
            )
        assessments[identity] = assessments[identity].model_copy(
            update={"constraint_status": "FEASIBLE", "signals": signals}
        )
    evaluations = list(assessments.values())
    # Semantic similarity is advisory evidence; only canonical structural
    # identity may eliminate a candidate without independent execution data.
    decision = select_candidates(candidates, evaluations, policy)
    scenarios = simulate_scenarios(
        candidates,
        evaluations,
        policy,
        [
            {"name": "duration_x2", "duration_multiplier": 2.0},
            {"name": "cost_x2", "cost_multiplier": 2.0},
            {"name": "original_worker_unavailable", "unavailable_resources": ["original_worker"]},
            {
                "name": "selected_candidate_failure",
                "failed_candidates": [decision["selected_candidate_id"]]
                if decision["selected_candidate_id"]
                else [],
            },
            {
                "name": "time_priority_sensitivity",
                "weights": {
                    "quality": 0.20,
                    "success": 0.20,
                    "risk": 0.15,
                    "cost": 0.10,
                    "time": 0.15,
                    "recovery": 0.05,
                    "resource": 0.05,
                    "reuse": 0.05,
                    "adaptability": 0.05,
                },
            },
        ],
    )
    selected = next(
        (
            row
            for row in candidates.candidates
            if row.candidate_id == decision["selected_candidate_id"]
        ),
        None,
    )
    decision_id = pending["decision_id"]
    record = {
        "schema": "plan_selection.v1",
        "phase": "evaluated",
        "decision_id": decision_id,
        "round": round_number,
        "run_id": child.run_id,
        "owner_id": child.user_id,
        "tenant_id": tenant_id_of_run(child),
        "mod_id": mod_id_of_run(child),
        "parent_run_id": binding.run_id,
        "call_id": call_id,
        "original_goal_digest": goal_digest(binding.run),
        "original_goal_contract": original_contract,
        "goal_comparison_digest": comparison_digest,
        "child_goal_digest": goal_digest(child),
        "context_digest": context_digest,
        "parent_context_digest": selection_digest(
            {key: value for key, value in _snapshot(binding, call, child).items() if key != "child"}
        ),
        "candidate_set_digest": candidate_set_digest,
        "plan_version": int((child.metadata.get("plan_revision") or {}).get("version", 0)),
        "candidate_set": candidates.model_dump(mode="json"),
        "origins": origins,
        "policy": policy.model_dump(mode="json"),
        "policy_version": policy_version,
        "evaluations": [row.model_dump(mode="json") for row in evaluations],
        "forecasts": {
            row.candidate_id: {
                "success_probability": {
                    "value": row.signals.get("success", Signal()).value,
                    "source": "model"
                    if row.signals.get("success", Signal()).source == "model_estimate"
                    else "historical"
                    if row.signals.get("success", Signal()).source == "measured"
                    else "unknown",
                    "scope": "verified_selected_revision_effects",
                },
                "cost_units": {
                    "value": row.cost_units,
                    "source": "host",
                    "scope": "selected_revision_tool_calls",
                    "bound": "catalogue_floor_or_model_estimate",
                },
                "duration_ms": {
                    "value": row.duration_ms,
                    "source": "host",
                    "scope": "selected_revision_call_makespan",
                    "bound": "single_attempt_catalogue_bound_excluding_queue_and_retries",
                },
            }
            for row in evaluations
        },
        "decision": decision,
        "selected_candidate_id": decision["selected_candidate_id"],
        "selected_revision_digest": selection_digest(
            PlanRevision.model_validate(selected.revision).model_dump(mode="json")
        )
        if selected
        else None,
        "review": review,
        "scenarios": scenarios,
        "baseline_call_ids": [row.call_id for row in child.tool_calls],
        "evaluation_context": comparison_context,
        "history_evidence": history_projection,
        "history": history,
        "created_at": pending["created_at"],
        "activated_version": None,
        "activated_at": None,
    }
    record["record_digest"] = selection_digest(record)
    _freeze(bridge, child, record)
    return {
        "success": True,
        "selection_id": decision_id,
        "decision": decision,
        "scenarios": scenarios,
        "review_status": review.get("status"),
        "verified": False,
    }


def _current_policy(record: dict[str, Any], binding: Any, child: Any) -> None:
    current = _policy(binding, child)
    chosen = next(
        row
        for row in record["evaluations"]
        if row["candidate_id"] == record["selected_candidate_id"]
    )
    if chosen["cost_units"] > current.budget_units or chosen["duration_ms"] > current.deadline_ms:
        raise XiaoxBindingError(
            "selection_budget_changed", "原任务剩余预算或时长不足以执行选中计划"
        )
    frozen = SelectionPolicy.model_validate(record["policy"])
    if current.model_dump(exclude={"budget_units", "deadline_ms"}) != frozen.model_dump(
        exclude={"budget_units", "deadline_ms"}
    ):
        raise XiaoxBindingError("selection_policy_changed", "宿主选优策略已变化，需要重新评估")


def resolve_selected_revision(
    bridge: Any, binding: Any, child: Any, call: dict, args: dict[str, Any]
) -> dict[str, Any]:
    """Read the winner from original SQL; never honor a caller-supplied winner."""
    record = child.metadata.get(_KEY) or {}
    supplied = args.get("selection_id")
    if not record:
        if supplied:
            raise XiaoxBindingError("selection_missing", "原任务没有该候选评估")
        return args
    if not _record_valid(record):
        raise XiaoxBindingError("selection_record_invalid", "原候选证据已改变")
    version = int((child.metadata.get("plan_revision") or {}).get("version", 0))
    if record.get("activated_version") == version and version > record["plan_version"]:
        if supplied != record["decision_id"]:
            return args  # A later, different single revision still uses its own original gate.
        # The original revision ACK replay below proves the exact proposal and
        # attempt. It does not re-run selection or submit another version.
    elif (
        supplied != record["decision_id"]
        or selection_digest(_snapshot(binding, call, child)) != record["context_digest"]
    ):
        raise XiaoxBindingError("selection_context_changed", "必须使用当前原任务冻结的选优结果")
    selected_id = record.get("selected_candidate_id")
    if record["decision"].get("status") not in {"OPTIMAL", "FEASIBLE"} or not selected_id:
        raise XiaoxBindingError(
            "selection_not_feasible", "没有通过独立审查和约束的候选，原任务保持不变"
        )
    candidates = CandidateSet.model_validate(record["candidate_set"])
    evaluations = [CandidateEvaluation.model_validate(row) for row in record["evaluations"]]
    recomputed = select_candidates(
        candidates, evaluations, SelectionPolicy.model_validate(record["policy"])
    )
    # CP-SAT schedules may differ while objective and winner remain identical.
    if recomputed.get("selected_candidate_id") != selected_id or recomputed.get("status") not in {
        "OPTIMAL",
        "FEASIBLE",
    }:
        raise XiaoxBindingError("selection_recheck_failed", "宿主独立重算未确认原选优结果")
    if record.get("activated_version") != version:
        _current_policy(record, binding, child)
    selected = next(row for row in candidates.candidates if row.candidate_id == selected_id)
    if record.get("activated_version") != version and _origin(bridge, binding, child, selected) != (
        record.get("origins") or {}
    ).get(selected_id):
        raise XiaoxBindingError("strategy_context_stale", "原候选来源已变化，需要重新评估")
    reason = "WG06 host decision: " + record["decision_id"]
    if ("strategy_candidate_id" in args and args["strategy_candidate_id"] != selected_id) or (
        "selection_reason" in args and args["selection_reason"] != reason
    ):
        raise XiaoxBindingError(
            "selection_winner_mismatch", "提交候选身份或选择依据与宿主决定不一致"
        )
    proposal = PlanRevision.model_validate(selected.revision).model_dump(mode="json")
    if (
        "revision" in args
        and PlanRevision.model_validate(args["revision"]).model_dump(mode="json") != proposal
    ):
        raise XiaoxBindingError("selection_winner_mismatch", "提交方案与宿主选中候选不一致")
    if "schema_digests" in args and args["schema_digests"] != selected.schema_digests:
        raise XiaoxBindingError("selection_winner_mismatch", "提交能力摘要与冻结候选不一致")
    return {
        **args,
        "revision": proposal,
        "schema_digests": selected.schema_digests,
        "strategy_candidate_id": selected_id,
        "selection_reason": reason,
    }
