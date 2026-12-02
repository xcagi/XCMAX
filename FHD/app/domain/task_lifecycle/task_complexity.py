"""Source-bound SDK recognition and host strategy advice; never execution authority.

C0–C5 are XCMAX product policy, not an SDK standard. Pydantic validates the
native SDK's report; existing GoalContract and host facts retain all authority.
No model invocation, dispatch, persistence or business callback occurs here.
"""

from __future__ import annotations

from collections.abc import Sequence
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_source_catalogue,
    validate_goal_contract,
)

TASK_COMPLEXITY_PROTOCOL = "xcmax.task-complexity.v1"
POLICY_VERSION = "001.1"
DIMENSIONS = (
    "goal",
    "semantic",
    "planning",
    "dependency",
    "data",
    "tool",
    "domain",
    "collaboration",
    "time",
    "resource",
    "risk",
    "uncertainty",
)
STRATEGIES = (
    "direct_answer",
    "single_tool",
    "single_agent",
    "plan_graph",
    "multi_agent",
    "persistent_goal",
)
Text = Annotated[str, Field(min_length=1, max_length=1200)]
Identity = Annotated[str, Field(min_length=1, max_length=160)]
Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=1_000_000_000)]
Seconds = Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ComplexityDimension(_StrictModel):
    score: Annotated[int, Field(ge=0, le=5)] | None
    confidence: Probability
    evidence: list[Text] = Field(min_length=1, max_length=4)


class ComplexityDimensions(_StrictModel):
    goal: ComplexityDimension
    semantic: ComplexityDimension
    planning: ComplexityDimension
    dependency: ComplexityDimension
    data: ComplexityDimension
    tool: ComplexityDimension
    domain: ComplexityDimension
    collaboration: ComplexityDimension
    time: ComplexityDimension
    resource: ComplexityDimension
    risk: ComplexityDimension
    uncertainty: ComplexityDimension


class SourceConstraint(_StrictModel):
    source_id: Identity
    source_excerpt: Text
    text: Text


class ExplicitGoal(SourceConstraint):
    goal_id: Identity


class ImplicitPrerequisite(SourceConstraint):
    goal_id: Identity
    reason: Text


class GoalConflict(_StrictModel):
    goal_ids: list[Identity] = Field(min_length=1, max_length=8)
    reason: Text


class GoalDependency(_StrictModel):
    before: Identity
    after: Identity


class CollaborationEstimate(_StrictModel):
    needed: bool
    benefit: Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]
    cost: Annotated[float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False)]
    reason: Text


class PersistentGoalAssessment(_StrictModel):
    requested: bool
    evidence: list[Text] = Field(max_length=4)


class ResourceEstimate(_StrictModel):
    """SDK estimates of upcoming work, never billed usage or granted budget."""

    input_tokens: Count | None = Field(default=None, description="预计后续单次请求的最大输入Token")
    output_tokens: Count | None = Field(default=None, description="预计后续单次请求的最大输出Token")
    tool_calls: Count | None = Field(default=None, description="预计原任务剩余工具调用次数")
    compute_seconds: Seconds | None = Field(default=None, description="预计原任务剩余活跃执行秒数")
    cost_units: Count | None = Field(default=None, description="预计原任务剩余费用单位，不是账单")
    confidence: Probability
    evidence: list[Text] = Field(min_length=1, max_length=4)


class ComplexityAssessment(_StrictModel):
    """Semantic claims only; quotes bind claims to the original frozen request."""

    intent: Literal["consultation", "execution", "planning", "persistent_goal"]
    explicit_goals: list[ExplicitGoal] = Field(min_length=1, max_length=64)
    implicit_prerequisites: list[ImplicitPrerequisite] = Field(max_length=32)
    constraints: list[SourceConstraint] = Field(max_length=32)
    conflicts: list[GoalConflict] = Field(max_length=16)
    dimensions: ComplexityDimensions
    required_tools: list[Identity] = Field(max_length=32)
    dependency_edges: list[GoalDependency] = Field(max_length=64)
    collaboration: CollaborationEstimate
    persistent_goal: PersistentGoalAssessment
    confidence: Probability
    resources: ResourceEstimate | None = None

    @model_validator(mode="after")
    def bind_references(self) -> ComplexityAssessment:
        identities = {goal.goal_id for goal in self.explicit_goals}
        if len(identities) != len(self.explicit_goals):
            raise ValueError("duplicate goal identity")
        if any(item.goal_id not in identities for item in self.implicit_prerequisites):
            raise ValueError("prerequisite expands original goals")
        if any(set(conflict.goal_ids) - identities for conflict in self.conflicts):
            raise ValueError("unknown conflict goal")
        for edge in self.dependency_edges:
            if (
                edge.before not in identities
                or edge.after not in identities
                or edge.before == edge.after
            ):
                raise ValueError("invalid goal dependency")
        dependencies: dict[str, set[str]] = {identity: set() for identity in identities}
        for edge in self.dependency_edges:
            dependencies[edge.after].add(edge.before)
        try:
            TopologicalSorter(dependencies).prepare()
        except CycleError as exc:
            raise ValueError("conflicting cyclic goal dependencies") from exc
        if len(set(self.required_tools)) != len(self.required_tools):
            raise ValueError("duplicate required capability")
        if self.persistent_goal.requested and not self.persistent_goal.evidence:
            raise ValueError("persistent goal requires original source evidence")
        return self


class HostComplexityFacts(_StrictModel):
    """Only the host constructs this snapshot; it is never part of the MCP input."""

    available_tools: list[Identity] = Field(default_factory=list, max_length=8192)
    catalogue_complete: bool = False
    plan_nodes: Count = 0
    plan_edges: Count = 0
    critical_path: Count = 0
    observed_tool_calls: Count = 0
    completed_tool_calls: Count = 0
    unknown_effects: bool = False
    external_wait: bool = False
    can_delegate: bool = False
    can_plan_graph: bool = False
    can_persist_goal: bool = False
    remaining_tokens: Count | None = None
    remaining_cost_units: Count | None = None
    max_context_tokens: Count | None = None
    max_output_tokens: Count | None = None
    remaining_active_seconds: Seconds | None = None
    model_available: bool = True
    data_bytes: Annotated[int, Field(ge=0, le=1_000_000_000_000_000)] = 0
    data_sources: Count = 0
    data_formats: list[Identity] = Field(default_factory=list, max_length=128)
    data_coverage_complete: bool = True
    tool_risks: dict[Identity, Literal["low", "medium", "high", "critical", "unknown"]] = Field(
        default_factory=dict, max_length=8192
    )
    irrevocable_tools: list[Identity] = Field(default_factory=list, max_length=8192)
    non_idempotent_tools: list[Identity] = Field(default_factory=list, max_length=8192)
    unknown_reversibility_tools: list[Identity] = Field(default_factory=list, max_length=8192)


def _resource_check(
    estimate: ResourceEstimate | None, host: HostComplexityFacts
) -> tuple[dict, list[str]]:
    values = estimate.model_dump(mode="json") if estimate is not None else {}
    tokens = (
        values["input_tokens"] + values["output_tokens"]
        if values.get("input_tokens") is not None and values.get("output_tokens") is not None
        else None
    )
    checks = {
        "context_tokens": (tokens, host.max_context_tokens),
        "output_tokens": (values.get("output_tokens"), host.max_output_tokens),
        "tokens": (tokens, host.remaining_tokens),
        "cost_units": (values.get("cost_units"), host.remaining_cost_units),
        "active_seconds": (values.get("compute_seconds"), host.remaining_active_seconds),
    }
    reasons = [
        f"estimated_{name}_exceeds_original_limit"
        for name, (amount, limit) in checks.items()
        if amount is not None and limit is not None and amount > limit
    ]
    unknown = (
        estimate is None
        or estimate.confidence < 0.6
        or any(
            values.get(key) is None
            for key in (
                "input_tokens",
                "output_tokens",
                "tool_calls",
                "compute_seconds",
                "cost_units",
            )
        )
        or any(amount is None or limit is None for amount, limit in checks.values())
    )
    return {
        "kind": "estimate",
        "estimate": values or None,
        "budget_status": "exceeded" if reasons else "unknown" if unknown else "within_known_limits",
        "limits": {
            key: getattr(host, key)
            for key in (
                "remaining_tokens",
                "remaining_cost_units",
                "max_context_tokens",
                "max_output_tokens",
                "remaining_active_seconds",
            )
        },
        "checks": {
            name: {
                "estimate": amount,
                "limit": limit,
                "status": "unknown"
                if amount is None or limit is None
                else "exceeded"
                if amount > limit
                else "within_limit",
            }
            for name, (amount, limit) in checks.items()
        },
    }, reasons


def validated_complexity_level(assessment: Any) -> int | None:
    """Read an internal host result for existing routers, never grant authority."""
    if not isinstance(assessment, dict):
        return None
    level, confidence = assessment.get("level"), assessment.get("confidence")
    run_id, digest = assessment.get("run_id"), assessment.get("goal_digest")
    if (
        assessment.get("protocol") != TASK_COMPLEXITY_PROTOCOL
        or assessment.get("policy_version") != POLICY_VERSION
        or assessment.get("status") != "assessed"
        or not isinstance(run_id, str)
        or not run_id.strip()
        or len(run_id) > 160
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
        or level not in tuple(f"C{index}" for index in range(6))
        or assessment.get("minimum_level") != level
        or isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.6 <= confidence <= 1
    ):
        return None
    return int(level[1])


def _previous_level(previous: dict[str, Any] | None, contract: dict[str, Any]) -> int | None:
    if not previous:
        return None
    level = previous.get("level") or previous.get("minimum_level")
    if level not in tuple(f"C{index}" for index in range(6)):
        raise ValueError("previous_assessment_level_invalid")
    if previous.get("source") == "awaiting_sdk_semantics" and previous.get("level") is None:
        # Goal inventory freezes further obligations after this placeholder was
        # created, changing the contract digest. It is not an observed assessment.
        return None
    if (
        previous.get("protocol") != TASK_COMPLEXITY_PROTOCOL
        or previous.get("goal_digest") != contract["digest"]
        or previous.get("run_id") != contract["scope"].get("run_id")
    ):
        raise ValueError("previous_assessment_identity_mismatch")
    # An unknown report's conservative floor is not an observed prior level.
    return int(level[1]) if previous.get("level") is not None else None


def _source_errors(
    assessment: ComplexityAssessment,
    contract: dict[str, Any],
    answers: Sequence[dict[str, Any]],
) -> list[str]:
    sources = goal_source_catalogue(contract, answers)
    errors = []
    for item in [
        *assessment.explicit_goals,
        *assessment.constraints,
        *assessment.implicit_prerequisites,
    ]:
        if item.source_excerpt not in sources.get(item.source_id, {}).get("text", ""):
            errors.append("source_excerpt_not_in_original_goal")
    if assessment.intent in {"execution", "persistent_goal"} and any(
        item.source_id.startswith("history:")
        for item in [*assessment.explicit_goals, *assessment.implicit_prerequisites]
    ):
        errors.append("historical_context_cannot_authorize_new_actions")
    if not any(goal.source_id == "request" for goal in assessment.explicit_goals):
        errors.append("original_request_not_represented")
    # Historical text may resolve references; it cannot create a fresh open goal.
    current = [source["text"] for key, source in sources.items() if not key.startswith("history:")]
    if any(
        not any(quote in text for text in current) for quote in assessment.persistent_goal.evidence
    ):
        errors.append("persistent_goal_not_in_current_authority")
    if assessment.intent == "persistent_goal" and not assessment.persistent_goal.requested:
        errors.append("persistent_goal_evidence_missing")
    if assessment.intent != "persistent_goal" and assessment.persistent_goal.requested:
        errors.append("persistent_goal_intent_conflict")
    return list(dict.fromkeys(errors))


def _classify(assessment: ComplexityAssessment, facts: HostComplexityFacts, plan_only: bool) -> int:
    scores = {key: item.score or 0 for key, item in assessment.dimensions}
    # Pure consultation/text-plan output uses the original SDK response. Message
    # length, history count, semantic difficulty and risk never create a workflow.
    data_work = (
        facts.data_sources > 1 or len(set(facts.data_formats)) > 1 or facts.data_bytes > 10_000_000
    )
    if (
        not assessment.required_tools
        and not facts.observed_tool_calls
        and not data_work
        and (assessment.intent == "consultation" or plan_only)
    ):
        return 0
    if assessment.intent == "persistent_goal" and assessment.persistent_goal.requested:
        return 5
    if scores["domain"] >= 3 and scores["collaboration"] >= 3:
        return 4
    if (
        facts.plan_edges > 1
        or facts.critical_path > 2
        or len(assessment.dependency_edges) > 1
        or scores["dependency"] >= 3
        or scores["planning"] >= 4
    ):
        return 3
    if (
        facts.observed_tool_calls > 1
        or facts.plan_nodes > 1
        or len(assessment.required_tools) > 1
        or len(assessment.explicit_goals) > 1
        or assessment.implicit_prerequisites
        or assessment.dependency_edges
        or facts.external_wait
        or data_work
        or any(scores[key] >= 2 for key in DIMENSIONS if key != "risk")
    ):
        return 2
    return 1 if assessment.intent == "execution" or assessment.required_tools else 0


def evaluate_complexity(
    raw: Any,
    contract: dict[str, Any],
    *,
    facts: dict[str, Any] | HostComplexityFacts | None = None,
    previous: dict[str, Any] | None = None,
    answers: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Validate semantic claims and return advice for existing execution components.

    Unknown reports have no asserted C level. Their conservative minimum is C2;
    callers keep the same run/checkpoints and may gather evidence or safely pause.
    A valid report does not prove complete semantic coverage or grant an action.
    """
    goal = validate_goal_contract(contract)
    result: dict[str, Any] = {
        "protocol": TASK_COMPLEXITY_PROTOCOL,
        "policy_version": POLICY_VERSION,
        "run_id": goal["scope"].get("run_id"),
        "goal_digest": goal["digest"],
        "level": None,
        "minimum_level": "C2",
        "strategy": "safe_pause",
        "preferred_strategy": "safe_pause",
        "status": "unknown",
        "confidence": 0.0,
        "confidence_provenance": "model_reported_uncalibrated",
        "reasons": [],
        "risks": {"model_score": None, "model_confidence": 0.0, "host_authorization": "required"},
        "constraints": [],
        "host_constraints": goal["scope"].get("constraints") or {},
        "assessment": None,
        "assessment_digest": None,
        "resources": {
            "kind": "estimate",
            "estimate": None,
            "budget_status": "unknown",
            "limits": {},
            "checks": {},
        },
        "evidence_digest": canonical_digest({"goal": goal["digest"], "answers": answers}),
    }
    try:
        host = (
            facts
            if isinstance(facts, HostComplexityFacts)
            else HostComplexityFacts.model_validate(facts or {})
        )
        result["resources"], _ = _resource_check(None, host)
        old_level = _previous_level(previous, goal)
        if previous:
            minimum = previous.get("level") or previous["minimum_level"]
            result["minimum_level"] = f"C{max(2, int(minimum[1]))}"
        result["evidence_digest"] = canonical_digest(
            {
                "goal": goal["digest"],
                "answers": answers,
                "host": host.model_dump(mode="json"),
            }
        )
        if not host.model_available:
            result["reasons"] = ["semantic_model_unavailable"]
            return result
        assessment = ComplexityAssessment.model_validate(raw)
    except (ValidationError, TypeError, ValueError):
        result["reasons"] = ["invalid_assessment_or_host_facts"]
        return result
    report = assessment.model_dump(mode="json")
    result.update(
        assessment=report,
        assessment_digest=canonical_digest(report),
        constraints=report["constraints"],
    )
    result["resources"], resource_errors = _resource_check(assessment.resources, host)
    risk = assessment.dimensions.risk
    result["risks"].update(model_score=risk.score, model_confidence=risk.confidence)
    ranked_risk = {"low": 0, "medium": 1, "high": 2, "critical": 3, "unknown": 4}
    required_risks = [host.tool_risks.get(tool, "unknown") for tool in assessment.required_tools]
    result["risks"].update(
        host_risk=max(required_risks, key=ranked_risk.__getitem__)
        if required_risks
        else "not_applicable",
        irrevocable_tools=sorted(set(assessment.required_tools) & set(host.irrevocable_tools)),
        non_idempotent_tools=sorted(
            set(assessment.required_tools) & set(host.non_idempotent_tools)
        ),
        unknown_reversibility_tools=sorted(
            set(assessment.required_tools) & set(host.unknown_reversibility_tools)
        ),
    )
    minimum_risk = {"low": 0, "medium": 1, "high": 3, "critical": 5, "unknown": 0}
    result["risks"].update(
        minimum_score=max(
            risk.score or 0,
            *(minimum_risk[value] for value in required_risks),
            5 if result["risks"]["irrevocable_tools"] else 0,
        ),
        unknown=risk.score is None
        or "unknown" in required_risks
        or bool(result["risks"]["unknown_reversibility_tools"]),
    )
    errors = _source_errors(assessment, goal, answers)
    dimensions = [item for key, item in assessment.dimensions if key != "risk"]
    confidence = min(assessment.confidence, *(item.confidence for item in dimensions))
    result["confidence"] = confidence
    if (
        errors
        or any(item.score is None for item in dimensions)
        or confidence < 0.6
        or not host.data_coverage_complete
    ):
        result["reasons"] = [
            *(errors or ["complexity_evidence_incomplete_or_low_confidence"]),
            *resource_errors,
        ]
        if resource_errors:
            result["status"] = "blocked"
        return result
    plan_only = goal["scope"].get("requested_deliverable") == "action_plan"
    level = _classify(assessment, host, plan_only)
    reasons = ["source_bound_sdk_assessment"]
    if old_level is not None and level < old_level:
        if host.unknown_effects or host.completed_tool_calls:
            level = old_level
            reasons.append("progress_or_unknown_effects_prevent_downgrade")
        else:
            reasons.append("reassessment_reduces_unneeded_orchestration")
    elif old_level is not None and level > old_level:
        reasons.append("new_evidence_raises_complexity")
    strategy, status = STRATEGIES[level], "assessed"
    if plan_only:
        strategy = "single_agent" if assessment.required_tools else "direct_answer"
        reasons.append("plan_deliverable_does_not_authorize_execution")
    preferred = strategy
    missing = set(assessment.required_tools) - set(host.available_tools)
    if assessment.conflicts:
        strategy, status = "safe_pause", "blocked"
        reasons.append("conflicting_goal_constraints")
    elif host.unknown_effects:
        strategy, status = "safe_pause", "blocked"
        reasons.append("reconcile_existing_effects_before_strategy_change")
    elif host.remaining_tokens == 0:
        strategy, status = "safe_pause", "blocked"
        reasons.append("original_budget_exhausted")
    elif missing and host.catalogue_complete:
        strategy, status = "safe_pause", "blocked"
        reasons.append("required_capabilities_unavailable")
    elif missing:
        strategy, status = "single_agent", "degraded"
        reasons.append("discover_capabilities_before_execution")
    elif strategy == "persistent_goal" and not host.can_persist_goal:
        strategy, status = "safe_pause", "blocked"
        reasons.append("persistent_goal_binding_required")
    elif strategy == "plan_graph" and not host.can_plan_graph:
        strategy, status = "safe_pause", "blocked"
        reasons.append("existing_plan_graph_unavailable")
    elif strategy == "multi_agent" and not (
        host.can_delegate
        and assessment.collaboration.needed
        and assessment.collaboration.benefit > assessment.collaboration.cost
    ):
        strategy, status = "single_agent", "degraded"
        reasons.append("delegation_capability_or_positive_benefit_missing")
    if resource_errors:
        strategy, status = "safe_pause", "blocked"
        reasons.extend(resource_errors)
    result.update(
        level=f"C{level}",
        minimum_level=f"C{level}",
        strategy=strategy,
        preferred_strategy=preferred,
        status=status,
        reasons=reasons,
    )
    return result
