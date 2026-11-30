"""Pure review partitions and original SQL response proof; no execution or new ledger."""

from __future__ import annotations

import copy
import re
from typing import Any

from app.application.agent_runtime.verification_budget import (
    JOB_KEY,
    VERIFIER_VERSION,
    verification_reserve,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.goal_review_models import GoalReview
from app.infrastructure.xiaox.binding import XiaoxBindingError


def review_input_identity(source: dict[str, Any]) -> dict[str, Any]:
    """Keep legacy no-tree checkpoints stable; a tree binds its exact plan and calls."""
    keys = ("goal_digest", "evidence_digest", "response_digest")
    return {
        **{key: source.get(key) for key in keys},
        **(
            {"hierarchy_digest": source["hierarchy_digest"]} if "hierarchy_digest" in source else {}
        ),
    }


def review_segment_plan(contract: dict[str, Any], capacity: int) -> dict[str, Any] | None:
    """Partition explicit list items, retaining all continuation text and global context.

    A paragraph without explicit list boundaries remains indivisible. This is
    an output partition, never a summary or permission to drop input evidence.
    """
    text = contract["request"]["text"]
    markers = list(
        re.finditer(
            r"(?m)^[ \t]*(?:[-*][ \t]+|\d+(?:\.\d+)+[.)、:：]?[ \t]+|\d+[.)、:：][ \t]*)", text
        )
    )
    per_segment = min(16, max(1, (capacity - 512) // 384))
    if len(markers) <= per_segment:
        return None
    items = [
        {
            "item_id": f"item{index + 1}",
            "start": marker.start(),
            "end": markers[index + 1].start() if index + 1 < len(markers) else len(text),
        }
        for index, marker in enumerate(markers)
    ]
    plan = {
        "version": 1,
        "goal_digest": contract["digest"],
        "global_required": bool(text[: markers[0].start()].strip()),
        "items": items,
        "groups": [
            items[index : index + per_segment] for index in range(0, len(items), per_segment)
        ],
    }
    return {**plan, "digest": canonical_digest(plan)}


def validate_review_segment(
    review: dict[str, Any], plan: dict[str, Any], index: int, request: str
) -> None:
    """Each explicit item needs its own verbatim goal; no other item can stand in."""
    items = {item["item_id"]: item for item in plan["groups"][index]}
    covered = set()
    preamble = request[: plan["items"][0]["start"]].strip()
    global_covered = not preamble
    for goal in review["goals"]:
        identity = goal["goal_id"].split(":", 1)[0]
        if identity == "global" and index == len(plan["groups"]) - 1:
            global_covered |= goal["source_id"] == "request" and goal["source"] in preamble
            continue
        item = items.get(identity)
        if (
            item is None
            or goal["source_id"] != "request"
            or goal["source"] not in request[item["start"] : item["end"]]
        ):
            raise ValueError("Segment goal does not belong to its original explicit item")
        covered.add(identity)
    if covered != set(items):
        raise ValueError("Segment omitted original explicit items")
    if index == len(plan["groups"]) - 1 and not global_covered:
        raise ValueError("Final segment omitted original global instructions")


def merge_review_segments(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """Union every judgment; negative findings cannot be overwritten by a later part."""
    plans = {review.get("plan_content") for review in reviews}
    if len(plans) != 1:
        raise ValueError("Segments disagree on the delivery type")
    dispositions = ["none", "advisory", "blocking"]
    merged = {
        "goals": [goal for review in reviews for goal in review["goals"]],
        "violations": list(
            dict.fromkeys(item for review in reviews for item in review["violations"])
        ),
        "uncovered_sources": list(
            dict.fromkeys(item for review in reviews for item in review["uncovered_sources"])
        ),
        "feedback": "\n".join(review["feedback"] for review in reviews if review["feedback"]),
        "feedback_disposition": max(
            (review.get("feedback_disposition") or "none" for review in reviews),
            key=dispositions.index,
        ),
        "plan_content": plans.pop(),
    }
    return GoalReview.model_validate(merged).model_dump()


def restore_review_segments(
    binding: Any,
    plan: dict[str, Any],
    input_identity: dict[str, Any],
    replay: dict[str, Any] | None,
    durable: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    checkpoint = (binding.run.metadata.get(JOB_KEY) or {}).get("review_segments")
    responses = []
    if checkpoint is not None:
        if (
            not isinstance(checkpoint, dict)
            or set(checkpoint) != {"input", "plan_digest", "responses", "digest"}
            or checkpoint["input"] != input_identity
            or checkpoint["plan_digest"] != plan["digest"]
            or checkpoint["digest"]
            != canonical_digest(
                {key: value for key, value in checkpoint.items() if key != "digest"}
            )
            or not isinstance(checkpoint["responses"], list)
            or len(checkpoint["responses"]) > len(plan["groups"])
            or any(
                not isinstance(row, dict)
                or set(row) != {"response", "digest"}
                or not isinstance(row["response"], dict)
                or row["digest"] != canonical_digest(row["response"])
                for row in checkpoint["responses"]
            )
        ):
            raise XiaoxBindingError(
                "goal_verification_evidence_changed", "分段核验检查点与原目标或原响应不一致。"
            )
        validate_saved_review_segments(binding.run.metadata[JOB_KEY], binding.metadata, checkpoint)
        responses = copy.deepcopy(checkpoint["responses"])
        if replay and any(row["digest"] == replay["response_digest"] for row in responses):
            replay = None
    remaining = len(plan["groups"]) - len(responses) - int(replay is not None)
    if (
        len(plan["items"]) + int(plan["global_required"]) > 64
        or not durable
        or remaining > verification_reserve(binding.metadata)[0]
    ):
        raise XiaoxBindingError(
            "goal_verification_budget_exhausted",
            "原任务的持久核验授权或剩余调用预算不足以覆盖全部分段；所有条目与已完成回执保留。",
        )
    return responses, replay


def validate_saved_review_segments(
    job: dict[str, Any], metadata: dict[str, Any], checkpoint: dict[str, Any]
) -> None:
    """A checksum is not settlement proof: bind every part to one original SQL call."""
    if (
        set(checkpoint) != {"input", "plan_digest", "responses", "digest"}
        or checkpoint["input"] != review_input_identity(job)
        or checkpoint["digest"]
        != canonical_digest({key: value for key, value in checkpoint.items() if key != "digest"})
        or not isinstance(checkpoint["responses"], list)
        or not isinstance(job.get("input_digest"), str)
        or not job["input_digest"]
        or job.get("version") != VERIFIER_VERSION
    ):
        raise XiaoxBindingError(
            "goal_verification_evidence_changed", "分段核验检查点不属于原核验任务。"
        )
    calls = metadata.get("model_requests") or {}
    seen_calls: set[str] = set()
    seen_responses: set[str] = set()
    for row in checkpoint["responses"]:
        raw = row.get("response") if isinstance(row, dict) else None
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
            raise XiaoxBindingError(
                "goal_verification_evidence_changed", "分段核验缺少原响应身份。"
            )
        digest = canonical_digest(raw)
        matches = [
            request_id
            for request_id, call in calls.items()
            if isinstance(call, dict)
            and call.get("state") == "completed"
            and call.get("purpose") == "verification"
            and call.get("verification_job_id") == job.get("job_id")
            and call.get("verification_input_digest") == job["input_digest"]
            and call.get("verification_version") == VERIFIER_VERSION
            and call.get("verification_response_digest") == digest
            and call.get("verification_response") == raw
        ]
        if (
            row.get("digest") != digest
            or len(matches) != 1
            or matches[0] in seen_calls
            or raw["id"] in seen_responses
        ):
            raise XiaoxBindingError(
                "goal_verification_evidence_changed", "分段核验响应缺少唯一已结算的原请求证明。"
            )
        seen_calls.add(matches[0])
        seen_responses.add(raw["id"])


def review_segment_progress(
    plan: dict[str, Any] | None, identity: dict[str, Any], responses: list[dict[str, Any]]
) -> dict[str, Any]:
    if plan is None:
        return {}
    value = {"input": identity, "plan_digest": plan["digest"], "responses": responses}
    return {"review_segments": {**value, "digest": canonical_digest(value)}}


def review_segment_payload(plan: dict[str, Any], index: int, request: str) -> dict[str, Any]:
    return {
        "index": index,
        "count": len(plan["groups"]),
        "items": [
            {"item_id": item["item_id"], "source": request[item["start"] : item["end"]]}
            for item in plan["groups"][index]
        ],
        "rules": "只核对此段显式条目，但完整原请求、证据和约束仍适用。每个条目至少一个目标，goal_id必须为item_id或item_id:子目标；source_id=request且source逐字来自该条目。不得省略条目、改写已完成动作或执行工具。最后一段同时核对全局约束及其他来源，这些目标的goal_id使用global:前缀；其他段不输出全局目标。任何缺口保持unmet或uncovered_sources。",
    }
