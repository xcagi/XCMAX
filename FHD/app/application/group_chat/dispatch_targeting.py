"""Bounded, explainable selection policy; execution stays in the original SQL runtime."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.group_chat.constants import (
    _SUPER_EMPLOYEE_IDS,
    _XIAOC_ASSISTANT_ID,
    MAX_RESPONDERS,
)
from app.application.group_chat.employee_registry import _is_required_group_member


class DispatchRequirement(BaseModel):
    """Model interpretation of a task, never an authorization or a health receipt."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    task_id: str = Field(min_length=1, max_length=100)
    goal: str = Field(min_length=1, max_length=12000)
    capability_ids: list[str] = Field(default_factory=list, max_length=64)
    required_tools: list[str] = Field(default_factory=list, max_length=64)
    qualifications: list[str] = Field(default_factory=list, max_length=32)
    environment: list[str] = Field(default_factory=list, max_length=32)
    input_refs: list[str] = Field(default_factory=list, max_length=64)
    outputs: list[str] = Field(min_length=1, max_length=32)
    acceptance: list[str] = Field(min_length=1, max_length=32)
    depends_on: list[str] = Field(default_factory=list, max_length=MAX_RESPONDERS)
    resource_keys: list[str] = Field(default_factory=list, max_length=32)
    estimated_cost_units: int | None = Field(default=None, ge=0)
    estimated_seconds: float | None = Field(default=None, gt=0)
    semantic_scores: dict[str, float] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def validate_scores(self) -> DispatchRequirement:
        if not self.task_id.strip() or not self.goal.strip():
            raise ValueError("task identity and goal cannot be blank")
        if any(not math.isfinite(v) or not 0 <= v <= 1 for v in self.semantic_scores.values()):
            raise ValueError("semantic scores must be finite values in [0, 1]")
        if any(
            not item.strip() or len(item) > 4000
            for values in (
                self.capability_ids,
                self.required_tools,
                self.qualifications,
                self.environment,
                self.input_refs,
                self.outputs,
                self.acceptance,
                self.depends_on,
                self.resource_keys,
            )
            for item in values
        ):
            raise ValueError("requirement entries must contain bounded, nonblank values")
        return self


class DispatchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    tasks: list[DispatchRequirement] = Field(min_length=1, max_length=MAX_RESPONDERS)
    rationale: str = Field(default="", max_length=1000)
    max_cost_units: int | None = Field(default=None, ge=0)
    deadline_seconds: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_graph(self) -> DispatchPlan:
        ids = {task.task_id for task in self.tasks}
        if len(ids) != len(self.tasks) or len({task.goal.strip() for task in self.tasks}) != len(
            ids
        ):
            raise ValueError("duplicate tasks would repeat the original work")
        if any(dep not in ids for task in self.tasks for dep in task.depends_on):
            raise ValueError("unknown dependency")
        try:
            TopologicalSorter({task.task_id: task.depends_on for task in self.tasks}).prepare()
        except CycleError as exc:
            raise ValueError("cyclic task dependencies") from exc
        if self.max_cost_units is not None:
            if any(task.estimated_cost_units is None for task in self.tasks):
                raise ValueError("bounded work requires an explicit budget slice per task")
            if sum(task.estimated_cost_units or 0 for task in self.tasks) > self.max_cost_units:
                raise ValueError("task budget slices exceed the work budget")
        return self


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value) if math.isfinite(value) and value >= 0 else default


def _capability_ids(candidate: dict[str, Any]) -> set[str]:
    return {
        str(item.get("key") or item.get("capability_id") or "")
        for item in candidate.get("capabilities", [])
        if isinstance(item, dict)
    } - {""}


_DEFAULT_WEIGHTS = {"match": 0.55, "verified_quality": 0.25, "capacity": 0.15, "efficiency": 0.05}


def _validated_weights(weights: dict[str, float] | None) -> dict[str, float]:
    values = dict(_DEFAULT_WEIGHTS if weights is None else weights)
    if (
        set(values) != set(_DEFAULT_WEIGHTS)
        or any(
            type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 1
            for value in values.values()
        )
        or not math.isclose(sum(values.values()), 1.0, abs_tol=1e-8)
    ):
        raise ValueError("dispatch weights must be a finite probability simplex")
    return values


def _candidate_score(
    need: DispatchRequirement, row: dict[str, Any], weights: dict[str, float]
) -> dict[str, Any]:
    employee_id = str(row.get("employee_id") or "")
    reasons: list[str] = []
    if row.get("authorized") is not True:
        reasons.append("not_authorized")
    if row.get("enabled") is False or row.get("runtime_ok") is False:
        reasons.append("disabled")
    health = str(row.get("health_status") or "unknown")
    if health in {"offline", "disabled"}:
        reasons.append(health)
    missing = sorted(set(need.capability_ids) - _capability_ids(row))
    if missing:
        reasons.append("capability_gap")
    for requested, available, reason in (
        (need.required_tools, row.get("authorized_tool_ids", []), "tool_permission_missing"),
        (need.qualifications, row.get("verified_qualifications", []), "qualification_unverified"),
        (need.environment, row.get("execution_environment", []), "environment_unavailable"),
    ):
        if set(requested) - set(available):
            reasons.append(reason)
    semantic = need.semantic_scores.get(employee_id)
    if not need.capability_ids and (semantic is None or semantic <= 0):
        reasons.append("semantic_match_missing")
    capacity = row.get("capacity") or {}
    remaining = capacity.get("remaining_concurrency")
    busy = health == "busy" or (remaining is not None and _number(remaining) <= 0)
    performance = (row.get("performance_by_task") or {}).get(
        need.task_id, row.get("performance") or {}
    )
    successes = _number(performance.get("verified_successes"))
    failures = _number(performance.get("verified_failures"))
    samples = successes + failures
    # A new employee starts neutral; uncertain/self-reported results confer no reward.
    quality = (successes + 2) / (samples + 4)
    if performance.get("degraded") is True:
        quality *= 0.5
    wait = _number(capacity.get("estimated_wait_seconds"))
    cost = _number(performance.get("cost_units"))
    duration = _number(performance.get("duration_ms")) / 1000
    match = _number(semantic, 1.0 if need.capability_ids and not missing else 0.0)
    components = {
        "match": match,
        "verified_quality": quality,
        "capacity": 0.0 if busy else 1.0 / (1 + wait),
        "efficiency": 1.0 / (1 + cost + (duration + wait) / 60),
    }
    score = sum(components[key] * weight for key, weight in weights.items())
    return {
        "employee_id": employee_id,
        "score": round(score, 8),
        "components": components,
        "excluded_reasons": reasons,
        "missing_capabilities": missing,
        "busy": busy,
        "health_status": health,
        "sample_size": int(samples),
        "evidence_run_ids": list(performance.get("evidence_run_ids") or [])[:20],
    }


class DispatchTargeting:
    def __init__(self, mode: str = "admin") -> None:
        self.mode = mode

    @staticmethod
    def parse_routing_json(content: str, candidates: list[dict[str, Any]]) -> tuple[list[str], str]:
        # Compatibility projection for old read-only clients. The execution path
        # requires DispatchPlan and never treats these IDs as a permission grant.
        try:
            text = str(content or "").strip()
            data = json.loads(text[text.index("{") : text.rindex("}") + 1])
        except (ValueError, json.JSONDecodeError):
            return [], ""
        if not isinstance(data, dict):
            return [], ""
        valid = {m["employee_id"] for m in DispatchTargeting.unique_dispatch_members(candidates)}
        values = data.get("target_employee_ids", data.get("targets", []))
        ids = (
            list(dict.fromkeys(v.strip() for v in values if type(v) is str and v.strip() in valid))
            if isinstance(values, list)
            else []
        )
        return ids[:MAX_RESPONDERS], str(data.get("rationale") or data.get("reason") or "")[:500]

    @staticmethod
    def unique_dispatch_members(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        for member in members:
            if not isinstance(member, dict) or type(member.get("employee_id")) is not str:
                continue
            employee_id = member["employee_id"].strip()
            if employee_id and employee_id not in seen:
                seen.add(employee_id)
                result.append({**member, "employee_id": employee_id})
        return result

    @staticmethod
    def rank_candidates(
        requirements: dict[str, Any],
        candidates: list[dict[str, Any]],
        *,
        weights: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        need = DispatchRequirement.model_validate(requirements)
        weights = _validated_weights(weights)
        rows = [
            _candidate_score(need, row, weights)
            for row in DispatchTargeting.unique_dispatch_members(candidates)[:64]
        ]
        eligible = sorted(
            (r for r in rows if not r["excluded_reasons"]),
            key=lambda r: (-r["score"], r["employee_id"]),
        )
        ready = [r for r in eligible if not r["busy"]]
        return {
            "status": "selected" if ready else "queued" if eligible else "blocked",
            "selected_employee_ids": [ready[0]["employee_id"]] if ready else [],
            "candidates": eligible,
            "excluded": [r for r in rows if r["excluded_reasons"]],
            "weights": weights,
            "missing_capabilities": sorted(
                set(need.capability_ids) - set().union(*(_capability_ids(r) for r in candidates))
            )
            if candidates
            else need.capability_ids,
        }

    @staticmethod
    def assign_plan(
        plan: DispatchPlan,
        candidates: list[dict[str, Any]],
        *,
        weights: dict[str, float] | None = None,
        policy_receipt: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        weights = _validated_weights(weights)
        candidates = DispatchTargeting.unique_dispatch_members(candidates)[:64]
        by_id = {row["employee_id"]: row for row in candidates}
        rankings = {
            task.task_id: DispatchTargeting.rank_candidates(
                task.model_dump(), candidates, weights=weights
            )
            for task in plan.tasks
        }
        blocked = [key for key, value in rankings.items() if value["status"] == "blocked"]
        if blocked:
            return [], {
                "status": "blocked",
                "reason": "capability_or_capacity_gap",
                "tasks": rankings,
            }
        if len(plan.tasks) == 1:
            task = plan.tasks[0]
            if plan.deadline_seconds is not None and (
                task.estimated_seconds is None or task.estimated_seconds > plan.deadline_seconds
            ):
                return [], {"status": "blocked", "reason": "deadline_unproven", "tasks": rankings}
            # A busy but qualified employee can own a durable queued assignment;
            # the SQL dispatcher, not this advisory score, acquires the slot.
            ranked = rankings[task.task_id]
            if ranked["status"] == "queued" and plan.deadline_seconds is not None:
                return [], {
                    "status": "blocked",
                    "reason": "deadline_wait_unproven",
                    "tasks": rankings,
                }
            selected = {
                task.task_id: (
                    ranked["selected_employee_ids"][0]
                    if ranked["selected_employee_ids"]
                    else ranked["candidates"][0]["employee_id"]
                )
            }
            optimizer = "single_task_score"
        else:
            from app.application.group_chat.assignment_optimizer import optimize_assignments

            if any(ranking["status"] == "queued" for ranking in rankings.values()):
                return [], {
                    "status": "blocked",
                    "reason": "batch_capacity_waiting",
                    "tasks": rankings,
                }
            selected, optimizer = optimize_assignments(plan, candidates, rankings)
            if not selected:
                return [], {"status": "blocked", "reason": optimizer, "tasks": rankings}
        for task_id, employee_id in selected.items():
            rankings[task_id]["selected_employee_ids"] = [employee_id]
        decision = {
            "status": "queued"
            if any(value["status"] == "queued" for value in rankings.values())
            else "selected",
            "execution_mode": "single_employee" if len(selected) == 1 else "collaboration",
            "policy_version": "dispatch.v1",
            "optimizer": optimizer,
            "rationale": plan.rationale,
            "tasks": rankings,
            "policy_receipt": deepcopy(policy_receipt or {}),
            "assignments": dict(selected),
        }
        from opentelemetry import trace

        from app.application.group_chat.dispatch_learning import seal_dispatch_selection

        decision = seal_dispatch_selection(decision)
        span = trace.get_current_span()
        span.set_attribute("dispatch.candidate_count", len(candidates))
        span.set_attribute("dispatch.task_count", len(plan.tasks))
        span.set_attribute("dispatch.selected_employee_ids", sorted(set(selected.values())))
        span.set_attribute("dispatch.optimizer", optimizer)
        span.set_attribute(
            "dispatch.contract_digests",
            [
                str(by_id[key].get("contract_digest") or "")
                for key in sorted(set(selected.values()))
            ],
        )
        assignments = []
        for task in plan.tasks:
            employee = by_id[selected[task.task_id]]
            versions = {key: str(employee.get("version") or "") for key in task.capability_ids}
            if employee.get("capability_id"):
                versions[employee["capability_id"]] = str(employee.get("contract_digest") or "")
            contract = {
                "version": 1,
                "employee_id": employee["employee_id"],
                "employee_digest": str(employee.get("contract_digest") or ""),
                "capability_versions": versions,
                "required_tools": task.required_tools,
                "parent_budget_limit_units": plan.max_cost_units,
                "requirements": task.model_dump(exclude={"semantic_scores"}),
            }
            assignments.append(
                {
                    **deepcopy(employee),
                    "assigned_task": task.goal,
                    "assignment_focus": ", ".join(task.capability_ids) or task.goal,
                    "dispatch_contract": contract,
                    "dispatch_selection": deepcopy(decision),
                }
            )
        return assignments, decision

    @staticmethod
    def heuristic_dispatch_targets(
        candidates: list[dict[str, Any]], task: str
    ) -> list[dict[str, Any]]:
        # No vendor or keyword fallback. An interpretation failure remains visible.
        return []

    @staticmethod
    def dispatch_difficulty(task: str) -> str:
        return "unassessed"

    @staticmethod
    def preferred_single_dispatch_target(
        candidates: list[dict[str, Any]], task: str
    ) -> dict[str, Any] | None:
        assigned = [m for m in candidates if isinstance(m.get("dispatch_contract"), dict)]
        return assigned[0] if len(assigned) == 1 else None

    @staticmethod
    def format_routing_decision_message(target_names: str, rationale: str) -> str:
        if not target_names:
            return f"【小C分工】这单暂时没有找到可执行负责人。\n原因：{rationale or '能力或资源条件尚未满足。'}"
        return f"【小C分工】负责人：{target_names}\n分工依据：{rationale or '按任务合同与当前授权能力选择。'}\n执行结果将由原任务独立核验。"

    @staticmethod
    def build_dispatch_assignments(
        task: str, members: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        # A multi-specialist plan may assign more than one distinct task to an
        # employee. Preserve task IDs rather than dropping work by employee ID.
        result, seen = [], set()
        for member in members[:MAX_RESPONDERS]:
            contract = member.get("dispatch_contract")
            if not isinstance(contract, dict):
                return []
            task_id = (contract.get("requirements") or {}).get("task_id")
            if (
                not task_id
                or task_id in seen
                or contract.get("employee_id") != member.get("employee_id")
            ):
                return []
            seen.add(task_id)
            result.append(deepcopy(member))
        return result

    @staticmethod
    def super_employee_focus(employee_id: str, task: str) -> str:
        return "按已冻结子任务合同执行"

    @staticmethod
    def format_assigned_task(*, original_task: str, employee_id: str, focus: str) -> str:
        return f"子任务：{focus}。\n原始需求：{original_task}\n仅完成本合同范围，交付可独立核验的输出与原始回执。"

    @staticmethod
    def pick_responders(
        members: list[dict[str, Any]], text: str, mentions: list[str] | None
    ) -> list[dict[str, Any]]:
        members = DispatchTargeting.unique_dispatch_members(members)
        if not members:
            return []
        if DispatchTargeting.is_broadcast_mention(text):
            return members[:MAX_RESPONDERS]
        explicit = DispatchTargeting.explicit_member_ids(members, text, mentions)
        if explicit:
            targeted = [m for m in members if str(m.get("employee_id")) in explicit]
            return targeted[:MAX_RESPONDERS]
        xiaoc = next(
            (m for m in members if str(m.get("employee_id") or "") == _XIAOC_ASSISTANT_ID), None
        )
        return [xiaoc or members[0]]

    def pick_dispatch_targets(
        self, members: list[dict[str, Any]], text: str, mentions: list[str] | None
    ) -> list[dict[str, Any]]:
        work_capable = [
            m
            for m in DispatchTargeting.unique_dispatch_members(members)
            if not _is_required_group_member(str(m.get("employee_id") or ""))
        ]
        if self.mode != "admin":
            work_capable = [
                m
                for m in work_capable
                if str(m.get("employee_id") or "") not in _SUPER_EMPLOYEE_IDS
            ]
        if not work_capable:
            return []
        if DispatchTargeting.is_broadcast_mention(text):
            return work_capable[:64]
        explicit = DispatchTargeting.explicit_member_ids(members, text, mentions)
        if explicit:
            targeted = [m for m in work_capable if str(m.get("employee_id")) in explicit]
            return targeted[:MAX_RESPONDERS]
        return work_capable[:64]

    @staticmethod
    def explicit_member_ids(
        members: list[dict[str, Any]], text: str, mentions: list[str] | None
    ) -> set[str]:
        explicit = {str(m).strip() for m in mentions or [] if str(m).strip()}
        for member in members:
            employee_id = str(member.get("employee_id") or "").strip()
            name = str(member.get("name") or "").strip()
            if name and f"@{name}" in text:
                explicit.add(employee_id)
            if employee_id and f"@{employee_id}" in text:
                explicit.add(employee_id)
        return explicit

    @staticmethod
    def is_broadcast_mention(text: str) -> bool:
        lower = (text or "").lower()
        return any(marker in lower for marker in ("@所有人", "@全体", "@全员", "@all", "@everyone"))

    @staticmethod
    def should_run_super_discussion(members: list[dict[str, Any]]) -> bool:
        # Every automatic work assignment uses the same semantic contract path.
        return bool(DispatchTargeting.unique_dispatch_members(members))
