"""Frozen input-only intent on the original run; never tool or approval authority."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

from app.domain.task_lifecycle.goal_review_models import GoalReview, goal_source_catalogue

ACTION_OBLIGATIONS_KEY = "runtime_action_obligations"
ACTION_OBLIGATIONS_VERSION = 1
_FIELDS = ("goal_id", "source_id", "source", "kind")


def action_obligations_state(run: Any) -> str:
    """Missing/stale input needs assessment; malformed stored intent never permits it."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers

    value = run.metadata.get(ACTION_OBLIGATIONS_KEY)
    if value is None:
        return "missing"
    answers = goal_answers(run)
    current = canonical_digest(answers)
    # Validate every bound field first. A later accepted answer can extend the
    # original source catalogue, but cannot bless corrupted stored obligations.
    _validate_previous(run.metadata["runtime_goal_contract"], answers, value)
    return "current" if value["answers_digest"] == current else "stale"


def needs_intent_review(run: Any) -> bool:
    return action_obligations_state(run) != "current"


def validate_run_action_obligations(run: Any) -> dict[str, Any]:
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    return validate_action_obligations(
        run.metadata["runtime_goal_contract"],
        goal_answers(run),
        run.metadata.get(ACTION_OBLIGATIONS_KEY),
    )


def _validate_previous(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]], value: Any
) -> None:
    from app.domain.task_lifecycle.agent_runtime_contract import (
        AgentRuntimeContractError,
        canonical_digest,
    )

    if not isinstance(value, dict) or value.get("digest") != canonical_digest(
        {key: item for key, item in value.items() if key != "digest"}
    ):
        raise AgentRuntimeContractError("action_obligations_changed", "原行动义务记录不可替换")
    projected = {**value, "answers_digest": canonical_digest(list(answers))}
    projected["digest"] = canonical_digest(
        {key: item for key, item in projected.items() if key != "digest"}
    )
    validate_action_obligations(contract, answers, projected)


def validate_action_obligations(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]], value: Any
) -> dict[str, Any]:
    """Bind the frozen obligations to the original request and current accepted answers."""
    from app.domain.task_lifecycle.agent_runtime_contract import (
        AgentRuntimeContractError,
        canonical_digest,
    )

    if (
        not isinstance(value, dict)
        or set(value)
        != {"version", "goal_digest", "answers_digest", "goals", "report_digest", "digest"}
        or value.get("version") != ACTION_OBLIGATIONS_VERSION
        or value.get("goal_digest") != contract["digest"]
        or value.get("answers_digest") != canonical_digest(list(answers))
        or not isinstance(value.get("report_digest"), str)
        or len(value["report_digest"]) != 64
        or value.get("digest")
        != canonical_digest({key: item for key, item in value.items() if key != "digest"})
        or not isinstance(value.get("goals"), list)
        or not 1 <= len(value["goals"]) <= 64
    ):
        raise AgentRuntimeContractError(
            "action_obligations_changed", "原任务的行动义务缺失或已变化"
        )
    sources = goal_source_catalogue(contract, answers)
    seen: set[str] = set()
    for goal in value["goals"]:
        if (
            not isinstance(goal, dict)
            or set(goal) != set(_FIELDS)
            or any(not isinstance(goal.get(key), str) or not goal[key].strip() for key in _FIELDS)
            or len(goal["goal_id"]) > 80
            or goal["goal_id"] in seen
            or goal["source_id"] not in sources
            or goal["source"] not in sources[goal["source_id"]]["text"]
            or goal["kind"] not in sources[goal["source_id"]]["allowed_kinds"]
        ):
            raise AgentRuntimeContractError(
                "action_obligations_changed", "行动义务不属于原任务来源"
            )
        seen.add(goal["goal_id"])
    if not any(goal["source_id"] == "request" for goal in value["goals"]):
        raise AgentRuntimeContractError(
            "action_obligations_incomplete", "行动义务遗漏了本轮原始请求"
        )
    if "objective" in sources and not any(
        goal["source_id"] == "objective" for goal in value["goals"]
    ):
        raise AgentRuntimeContractError(
            "action_obligations_incomplete", "行动义务遗漏了宿主绑定目标"
        )
    return copy.deepcopy(value)


def obligation_review_errors(
    review: dict[str, Any], manifest: dict[str, Any], *, allow_extensions: bool = False
) -> list[str]:
    """A later assessment cannot remove, relabel or merge a necessary action."""
    frozen = {goal["goal_id"]: goal for goal in manifest["goals"]}
    current = {goal["goal_id"]: goal for goal in review["goals"]}
    errors = []
    for identity, before in frozen.items():
        after = current.get(identity)
        if after is None:
            errors.append(f"action_obligation_missing: 必要目标 {identity} 尚未核对")
        elif any(after.get(key) != before[key] for key in _FIELDS):
            errors.append(
                f"action_obligation_changed: 必要目标 {identity} 的来源或行动类型不可降级"
            )
    for identity, goal in current.items():
        if (
            not allow_extensions
            and identity not in frozen
            and goal.get("kind") in {"read", "write", "planned_action"}
        ):
            errors.append(f"action_obligation_unbound: 行动目标 {identity} 未绑定原始意图")
    return errors


def build_action_obligations(
    contract: dict[str, Any],
    answers: Sequence[dict[str, Any]],
    review: Any,
    *,
    report_digest: str,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Freeze a validated input-only review; clarification can extend, never erase it."""
    from app.domain.task_lifecycle.agent_runtime_contract import (
        AgentRuntimeContractError,
        canonical_digest,
    )

    review = GoalReview.model_validate(review).model_dump()
    if (
        review["violations"]
        or review["uncovered_sources"]
        or any(
            goal["status"] != "unmet"
            or goal["evidence_ids"]
            or goal["planned_calls"]
            or goal["planned_navigation"]
            or goal["file_citations"]
            or goal["file_basis"] is not None
            for goal in review["goals"]
        )
    ):
        raise AgentRuntimeContractError(
            "action_intent_unresolved", "原始意图仍有冲突或未明确的目标"
        )
    if previous is not None:
        # Old answers are not reconstructed from arbitrary model text. The saved
        # snapshot's digest and original goal bind it; source validation below
        # also requires every old source still to exist in accepted input.
        _validate_previous(contract, answers, previous)
        if conflicts := obligation_review_errors(review, previous, allow_extensions=True):
            raise AgentRuntimeContractError("action_intent_conflict", "\n".join(conflicts))
    body = {
        "version": ACTION_OBLIGATIONS_VERSION,
        "goal_digest": contract["digest"],
        "answers_digest": canonical_digest(list(answers)),
        "goals": [{key: goal[key] for key in _FIELDS} for goal in review["goals"]],
        "report_digest": report_digest,
    }
    return validate_action_obligations(
        contract, answers, {**body, "digest": canonical_digest(body)}
    )
