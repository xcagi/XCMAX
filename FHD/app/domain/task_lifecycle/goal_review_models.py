"""Strict goal review schemas and frozen source identities; no execution authority."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

VERIFIER_VERSION = 2
INVENTORY_VERSION = 1
INVENTORY_PROTOCOL = "xcmax.agent-goal-obligations.v1"
REPAIRABLE_GOAL_REVIEW_ERRORS = (
    "goal_id_duplicate:",
    "goal_source_unknown:",
    "goal_source_mismatch:",
    "goal_obligation_unknown:",
    "goal_obligation_changed:",
)


class GoalRequirement(BaseModel):
    """An independently extracted obligation, never a plan or execution claim."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    source_id: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=4000)
    kind: Literal["reply", "read", "write", "constraint", "planned_action"]
    acceptance: str = Field(min_length=1, max_length=4000)


class GoalInventoryDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    obligations: list[GoalRequirement] = Field(min_length=1, max_length=64)
    unresolved: list[str] = Field(max_length=64)


class GoalInventoryJudgment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goal_id: str = Field(min_length=1, max_length=80)
    verdict: Literal["supported", "unsupported"]
    reason: str = Field(min_length=1, max_length=4000)


class GoalInventoryReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    obligations: list[GoalInventoryJudgment] = Field(min_length=1, max_length=64)
    omissions: list[GoalRequirement] = Field(max_length=64)
    unresolved: list[str] = Field(max_length=64)


def unique_goal_json(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key in goal review JSON")
    return result


def goal_json_text(value: str) -> str:
    text = value.strip()
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].lower() in {"```", "```json"} and lines[-1] == "```":
        return "\n".join(lines[1:-1]).strip()
    return text


def readonly_goal_response_text(raw: dict[str, Any]) -> str:
    """The shared goal adapter accepts text/reasoning, never executable calls."""
    items = raw.get("output")
    if not isinstance(items, list) or any(
        not isinstance(item, dict)
        or item.get("type") not in {"message", "reasoning"}
        or item.get("status") not in (None, "completed")
        or (
            item.get("type") == "message"
            and (
                not isinstance(item.get("content"), list)
                or any(
                    not isinstance(part, dict)
                    or part.get("type") != "output_text"
                    or not isinstance(part.get("text"), str)
                    for part in item["content"]
                )
            )
        )
        for item in items
    ):
        raise ValueError("Goal response contains a tool request, refusal or invalid content")
    return "".join(
        part["text"] for item in items if item["type"] == "message" for part in item["content"]
    )


def goal_inventory_response(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("status") != "completed":
        raise ValueError("Goal inventory response is incomplete")
    value = json.loads(
        goal_json_text(readonly_goal_response_text(raw)), object_pairs_hook=unique_goal_json
    )
    json.dumps(value, allow_nan=False)
    if not isinstance(value, dict):
        raise ValueError("Goal inventory response must be an object")
    return value


def inventory_obligations(
    contract: dict[str, Any], draft: Any, answers: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """Bind model meaning to exact original sources and host-generated stable IDs."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    parsed = GoalInventoryDraft.model_validate(draft)
    if parsed.unresolved:
        raise ValueError("Goal inventory has unresolved original requirements")
    sources = goal_source_catalogue(contract, answers)
    obligations = []
    seen = set()
    for requirement in parsed.obligations:
        row = requirement.model_dump()
        source = sources.get(requirement.source_id)
        if (
            source is None
            or requirement.source not in source["text"]
            or requirement.kind not in source["allowed_kinds"]
        ):
            raise ValueError("Goal inventory changes an original source or its authority")
        identity = "goal_" + canonical_digest(row)[:40]
        if identity in seen:
            raise ValueError("Goal inventory repeats an obligation")
        seen.add(identity)
        obligations.append({"goal_id": identity, **row})
    if not any(row["source_id"] == "request" for row in obligations) or (
        "objective" in sources and not any(row["source_id"] == "objective" for row in obligations)
    ):
        raise ValueError("Goal inventory omits the current request or host objective")
    return obligations


def reviewed_inventory_obligations(
    contract: dict[str, Any], draft: Any, assessment: Any, answers: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    obligations = inventory_obligations(contract, draft, answers)
    review = GoalInventoryReview.model_validate(assessment)
    identities = [row.goal_id for row in review.obligations]
    if (
        len(identities) != len(set(identities))
        or set(identities) != {row["goal_id"] for row in obligations}
        or review.omissions
        or review.unresolved
        or any(row.verdict != "supported" for row in review.obligations)
    ):
        raise ValueError(
            "Independent goal inventory review found omitted or unsupported obligations"
        )
    return obligations


def validate_inventory_contract(contract: dict[str, Any]) -> None:
    """Validate the embedded commitment; live use additionally reads original SQL calls."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    inventory = contract.get("obligations")
    if inventory is None:
        return  # Legacy raw contracts remain readable, never sufficient for completion.
    if (
        not isinstance(inventory, dict)
        or set(inventory)
        != {"protocol", "goal_digest", "answers", "goals", "sources", "evidence_level", "digest"}
        or inventory.get("protocol") != INVENTORY_PROTOCOL
        or inventory.get("evidence_level") != "model_inference"
        or not isinstance(inventory.get("answers"), list)
        or not isinstance(inventory.get("goals"), list)
        or not isinstance(inventory.get("sources"), dict)
        or set(inventory["sources"]) != {"extract", "review"}
        or inventory.get("digest")
        != canonical_digest({key: value for key, value in inventory.items() if key != "digest"})
    ):
        raise ValueError("Invalid original goal inventory commitment")
    raw = {key: value for key, value in contract.items() if key not in {"obligations", "digest"}}
    if inventory["goal_digest"] != canonical_digest(raw):
        raise ValueError("Goal inventory belongs to another original request")
    expected = inventory_obligations(
        contract,
        {
            "obligations": [
                {key: value for key, value in row.items() if key != "goal_id"}
                for row in inventory["goals"]
            ],
            "unresolved": [],
        },
        inventory["answers"],
    )
    if expected != inventory["goals"]:
        raise ValueError("Goal inventory stable identities changed")


def obligation_review_errors(
    contract: dict[str, Any],
    goals: Sequence[Any],
    answers: Sequence[dict[str, Any]],
    *,
    require_completion: bool,
) -> list[str]:
    inventory = contract.get("obligations")
    if not isinstance(inventory, dict) or not isinstance(inventory.get("goals"), list):
        return []  # Legacy fact/provenance diagnostics do not grant global completion.
    expected = {row["goal_id"]: row for row in review_obligations(contract, answers)}
    seen = set()
    errors = []
    for goal in goals:
        original = expected.get(goal.goal_id)
        same_source = [
            row
            for row in expected.values()
            if row["source_id"] == goal.source_id and row["source"] == goal.source
        ]
        # A wrong ID may point to another kind. Repair only the ID when the
        # unchanged source and kind already match an original frozen obligation.
        kind_matches_source = any(goal.kind == row["kind"] for row in same_source)
        if not kind_matches_source and (
            (original and goal.kind != original["kind"]) or same_source
        ):
            errors.append(f"goal_obligation_kind_changed: 目标 {goal.goal_id} 改变了原业务交付类型")
        elif original is None:
            errors.append(f"goal_obligation_unknown: 目标 {goal.goal_id} 不属于原冻结清单")
        elif any(getattr(goal, key) != original[key] for key in ("source_id", "source", "kind")):
            errors.append(f"goal_obligation_changed: 目标 {goal.goal_id} 改变了原义务或交付类型")
        seen.add(goal.goal_id)
    if require_completion:
        errors.extend(
            f"goal_obligation_missing: 原冻结目标 {identity} 未提供逐项核验"
            for identity in expected.keys() - seen
        )
    return errors


def review_obligations(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """Later host answers add full-source constraints without replacing original IDs."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    inventory = contract.get("obligations") or {}
    if not inventory:
        raise ValueError(
            "goal_inventory_missing: original obligations were not frozen before execution"
        )
    original = inventory.get("answers") or []
    if list(answers[: len(original)]) != original:
        raise ValueError("Original goal clarification sources changed")
    return [
        *(inventory.get("goals") or []),
        *[
            {
                "goal_id": "answer_" + canonical_digest(answer)[:40],
                "source_id": answer["source_id"],
                "source": answer["answer"].strip(),
                "kind": "constraint",
                "acceptance": "核对该宿主补答对原目标的澄清、否定和限制；不得替换原目标或授予新的业务权限",
            }
            for answer in answers[len(original) :]
        ],
    ]


class PlanToolAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    node_id: str = Field(min_length=1, max_length=80)
    tool_id: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=200)
    params: dict[str, Any]
    depends_on: list[str] = Field(default_factory=list, max_length=64)
    approval_required: bool


class PlannedToolCall(PlanToolAction):
    response_excerpt: str = Field(
        min_length=1, max_length=4000, description="当前成稿中包含该动作的原文"
    )


class PlannedNavigation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    navigation_id: str = Field(min_length=1, max_length=80)
    response_excerpt: str = Field(min_length=1, max_length=4000)


class FileCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    evidence_id: str = Field(min_length=1, max_length=200)
    source_excerpt: str = Field(
        min_length=1, max_length=4000, description="宿主文件证据中的连续原文"
    )
    response_excerpt: str = Field(
        min_length=1, max_length=4000, description="由该文件证据支撑的当前成稿原文"
    )


class GoalAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goal_id: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=4000)
    kind: Literal["reply", "read", "write", "constraint", "planned_action"]
    status: Literal["satisfied", "unmet", "not_applicable"]
    evidence_ids: list[str] = Field(max_length=256)
    reason: str = Field(min_length=1, max_length=4000)
    planned_calls: list[PlannedToolCall] = Field(
        default_factory=list,
        max_length=64,
        description="planned_action 的业务动作契约。纯文字方案使用 reply。",
    )
    planned_navigation: list[PlannedNavigation] = Field(
        default_factory=list,
        max_length=20,
        description="planned_action 的人工页面入口和成稿原文。",
    )
    file_basis: Literal["independent", "passages", "complete"] | None = Field(
        default=None,
        description=(
            "independent：目标与成稿均不依赖附件事实；passages：依赖附件局部内容；"
            "complete：汇总、比较或完整性声明需要完整范围。历史助手答复不属于文件证据。"
        ),
    )
    file_citations: list[FileCitation] = Field(
        default_factory=list,
        max_length=64,
        description="逐项关联成稿事实与实际文件引文。缺少所需来源时目标为 unmet。",
    )


class GoalReview(BaseModel):
    """A non-executing semantic assessment, constrained by host receipt validation."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goals: list[GoalAssessment] = Field(min_length=1, max_length=64)
    violations: list[str] = Field(max_length=64)
    uncovered_sources: list[str] = Field(max_length=64)
    feedback: str = Field(max_length=12000)
    feedback_disposition: Literal["none", "advisory", "blocking"] | None = None
    plan_content: Literal["steps", "narrative"] | None = Field(
        default=None,
        description=(
            "从原始要求与成稿独立识别方案类型。出现或要求具体工具、参数或产品入口时为 steps，"
            "包括尚未核实的具体声明。narrative 仅用于与产品能力无关的文字方案。"
        ),
    )


def review_evidence_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send outcome facts once; keep full receipts for host-side verification."""
    view = []
    for row in rows:
        receipt = row["receipt"]
        verification = receipt.get("verification") or {}
        calls = []
        for call in receipt.get("tool_calls") or []:
            item = {
                key: call.get(key) for key in ("tool_id", "action", "status", "output", "error")
            }
            if call.get("params") != row.get("params"):
                item["params"] = call.get("params")
            calls.append(item)
        view.append(
            {
                "evidence_id": row["evidence_id"],
                "tool_id": row["tool_id"],
                "action": row["action"],
                "params": row["params"],
                "read_only": row["read_only"],
                "state": row["state"],
                "receipt": {
                    key: receipt.get(key)
                    for key in (
                        "success",
                        "verified",
                        "status",
                        "message",
                        "pending_approval",
                        "needs_user_input",
                        "reconciliation_required",
                    )
                }
                | {
                    "verification": {
                        "status": verification.get("status"),
                        "accepted": verification.get("accepted"),
                        "steps": [
                            {key: step.get(key) for key in ("status", "accepted", "code", "checks")}
                            for step in verification.get("steps") or []
                        ],
                    },
                    "tool_calls": calls,
                    "artifacts": [
                        {
                            key: artifact.get(key)
                            for key in (
                                "artifact_id",
                                "artifact_type",
                                "name",
                                "uri",
                                "mime_type",
                            )
                        }
                        | {"sha256": (artifact.get("metadata") or {}).get("sha256")}
                        for artifact in receipt.get("artifacts") or []
                    ],
                },
            }
        )
    return view


def goal_source_catalogue(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]] = ()
) -> dict[str, dict[str, Any]]:
    """Derive locatable obligations from frozen user input, never assistant/tool claims."""
    kinds = ["reply", "constraint"] + (
        ["planned_action"]
        if contract["scope"].get("requested_deliverable") == "action_plan"
        else ["read", "write"]
    )
    sources = {
        "request": {"text": contract["request"]["text"], "role": "user", "allowed_kinds": kinds}
    }
    for row in answers:
        identity, text = row.get("source_id"), row.get("answer")
        if (
            isinstance(identity, str)
            and identity.startswith("answer:")
            and identity != "answer:"
            and identity not in sources
            and isinstance(text, str)
            and text.strip()
        ):
            sources[identity] = {"text": text, "role": "user", "allowed_kinds": kinds}
    objective = (contract["scope"].get("constraints") or {}).get("objective")
    if isinstance(objective, str) and objective.strip():
        sources["objective"] = {
            "text": objective,
            "role": "host",
            "allowed_kinds": ["read", "write"],
        }
    for index, row in enumerate(contract["request"].get("history") or []):
        if (
            isinstance(row, dict)
            and row.get("role") == "user"
            and isinstance(row.get("content"), str)
            and row["content"].strip()
        ):
            sources[f"history:{index}:user"] = {
                "text": row["content"],
                "role": "user",
                "allowed_kinds": ["reply", "constraint"],
            }
    return sources


def normalize_review_provenance(raw: Any, contract: dict[str, Any]) -> Any:
    """Normalize current-request aliases only for verbatim frozen request text."""
    if not isinstance(raw, dict) or not isinstance(raw.get("goals"), list):
        return raw
    request = contract["request"]["text"]
    for goal in raw["goals"]:
        if (
            isinstance(goal, dict)
            and goal.get("source_id") in {"original_request", "input", "user_request"}
            and isinstance(goal.get("source"), str)
            and goal["source"] in request
        ):
            goal["source_id"] = "request"
        elif isinstance(goal, dict) and goal.get("source_id") == "history":
            matches = [
                key
                for key, value in goal_source_catalogue(contract).items()
                if key.startswith("history:")
                and isinstance(goal.get("source"), str)
                and goal["source"] in value["text"]
            ]
            if len(matches) == 1:
                goal["source_id"] = matches[0]
    return raw


def review_judgments(review: dict[str, Any]) -> dict[str, Any]:
    """Only identifiers and verbatim source bindings may change during repair."""
    return {
        **review,
        "goals": [
            {
                key: value
                for key, value in goal.items()
                if key not in {"goal_id", "source_id", "source"}
            }
            for goal in review["goals"]
        ],
    }


def preserves_source_bindings(
    previous: dict[str, Any],
    review: dict[str, Any],
    sources: dict[str, dict[str, Any]],
) -> bool:
    for before, after in zip(previous["goals"], review["goals"], strict=True):
        quote = before["source"]
        if quote in sources.get(before["source_id"], {}).get("text", ""):
            if (before["source_id"], quote) != (after["source_id"], after["source"]):
                return False
        elif (
            any(quote in source["text"] for source in sources.values()) and quote != after["source"]
        ):
            return False
    return True
