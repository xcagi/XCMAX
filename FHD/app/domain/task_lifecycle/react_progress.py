"""Bound SDK continuation by original SQL budgets and verified business progress.

Receipt facts follow the existing progress work in #3737. This is a host guard
around the existing SDK loop, with no executor, scheduler, or model routing.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers
from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

CONTROL_KEY = "react_progress"


class DecisionProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    protocol: Literal["xcmax.action-progress.v1"] = "xcmax.action-progress.v1"
    goal_digest: str
    input_revision: str
    max_turns: int = Field(ge=1, le=1000)
    turns: int = Field(ge=0)
    stagnant: int = Field(default=0, ge=0, le=3)
    facts: list[str] = Field(default_factory=list, max_length=256)
    remaining_goals: list[str] | None = Field(default=None, max_length=64)
    signature: str = ""
    stop_reason: Literal["", "action_no_progress", "action_budget_exhausted"] = ""


def receipt_facts(rows: list[dict[str, Any]]) -> list[str]:
    """Changing call IDs or narration cannot manufacture a new verified effect."""
    facts = set()
    for row in rows:
        if row.get("tool_id") in {
            "memory_v2",
            "user_memory",
            "user_memory_rag",
            "planner",
            "task_planner",
        } or not receipt_verified(row):
            continue
        receipt = row["receipt"]
        facts.add(
            canonical_digest(
                {
                    "tool": row.get("tool_id"),
                    "action": row.get("action"),
                    "params": row.get("params"),
                    "outputs": [call.get("output") for call in receipt.get("tool_calls") or []],
                    "artifacts": sorted(
                        str((item.get("metadata") or {}).get("sha256"))
                        for item in receipt.get("artifacts") or []
                        if (item.get("metadata") or {}).get("sha256")
                    ),
                }
            )
        )
    return sorted(facts)


def ensure_control(
    run: Any, metadata: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """Only new original answers or verified results reset stagnation, never spend."""
    maximum = (metadata.get("runtime_config") or {}).get("max_model_calls", 24)
    revision = canonical_digest(goal_answers(run))
    facts = receipt_facts(rows)
    if CONTROL_KEY not in metadata:
        # Existing in-flight tasks retain previously observed turns on upgrade.
        turns = sum(event.event_type == "runtime.xiaox.turn.started" for event in run.events)
        state = DecisionProgress(
            goal_digest=run.metadata["runtime_goal_digest"],
            input_revision=revision,
            max_turns=maximum,
            turns=turns,
            facts=facts,
        )
    else:
        state = DecisionProgress.model_validate(metadata[CONTROL_KEY])
        if state.goal_digest != run.metadata["runtime_goal_digest"] or state.max_turns != maximum:
            raise ValueError("Original decision goal or budget changed")
    if state.turns > state.max_turns:
        raise ValueError("Original decision budget exceeded")
    if state.input_revision != revision or set(facts) - set(state.facts):
        state.input_revision = revision
        state.facts = facts
        state.stagnant = 0
        state.signature = ""
        state.remaining_goals = None
        if state.stop_reason == "action_no_progress":
            state.stop_reason = ""
    serialized = state.model_dump()
    metadata[CONTROL_KEY] = serialized
    return serialized


def admit_turn(run: Any, metadata: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """Persist admission before streaming; crash recovery cannot replenish turns."""
    state = ensure_control(run, metadata, rows)
    if not state["stop_reason"] and state["turns"] >= state["max_turns"]:
        state["stop_reason"] = "action_budget_exhausted"
    if state["stop_reason"]:
        return str(state["stop_reason"])
    state["turns"] += 1
    run.add_event(
        "runtime.action.turn_admitted", data={"turn": state["turns"], "limit": state["max_turns"]}
    )
    return ""


def observe_review(
    run: Any, metadata: dict[str, Any], rows: list[dict[str, Any]], output: str
) -> str:
    """Persist stalled reviews so identical missing work cannot loop across restarts."""
    old_facts = set((metadata.get(CONTROL_KEY) or {}).get("facts") or [])
    state = ensure_control(run, metadata, rows)
    report = run.metadata.get("runtime_goal_verification") or {}
    if report.get("status") != "needs_work":
        return ""
    goals = (report.get("review") or {}).get("goals") or []
    missing = [
        (goal["goal_id"], goal["source_id"], goal["source"], goal["kind"])
        for goal in goals
        if goal.get("status") == "unmet"
    ]
    signature = canonical_digest(
        {
            "missing": sorted(missing),
            "facts": state["facts"],
        }
    )
    missing_ids = sorted(canonical_digest(item) for item in missing)
    prior_missing = state["remaining_goals"]
    # Oscillating goal judgments cannot manufacture progress from the same
    # business facts. Only a strict reduction can improve the recorded best set.
    reduced = prior_missing is not None and set(missing_ids) < set(prior_missing)
    progressed = bool(set(state["facts"]) - old_facts) or reduced
    if prior_missing is None or reduced:
        state["remaining_goals"] = missing_ids
    state["stagnant"] = 0 if progressed else min(3, state["stagnant"] + 1)
    state["signature"] = signature
    if state["stagnant"] >= 3:
        state["stop_reason"] = "action_no_progress"
    run.add_event(
        "runtime.action.progress",
        data={
            "progressed": progressed,
            "stagnant": state["stagnant"],
            "remaining_goals": len(missing),
            "stop_reason": state["stop_reason"],
        },
    )
    return str(state["stop_reason"])
