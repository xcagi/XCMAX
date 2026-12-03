"""Strict goal review schemas and frozen source identities; no execution authority."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

GOAL_REVIEW_BATCH_SIZE = 64
MAX_GOAL_REVIEW_ITEMS = 4096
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


class GoalInventoryBatchDraft(GoalInventoryDraft):
    obligations: list[GoalRequirement] = Field(max_length=GOAL_REVIEW_BATCH_SIZE)


class GoalInventoryBatchReview(GoalInventoryReview):
    obligations: list[GoalInventoryJudgment] = Field(max_length=GOAL_REVIEW_BATCH_SIZE)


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
    contract: dict[str, Any],
    draft: Any,
    answers: Sequence[dict[str, Any]] = (),
    *,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Bind model meaning to exact original sources and host-generated stable IDs."""
    schema = GoalInventoryDraft if source_batch is None else GoalInventoryBatchDraft
    parsed = schema.model_validate(draft)
    if parsed.unresolved:
        raise ValueError("Goal inventory has unresolved original requirements")
    return _bind_inventory_goals(contract, parsed.obligations, answers, source_batch)


def _bind_inventory_goals(
    contract: dict[str, Any],
    requirements: Sequence[GoalRequirement],
    answers: Sequence[dict[str, Any]],
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    sources = goal_source_catalogue(contract, answers)
    obligations = []
    seen = set()
    for requirement in requirements:
        row = requirement.model_dump()
        source = sources.get(requirement.source_id)
        if (
            source is None
            or requirement.source not in source["text"]
            or requirement.kind not in source["allowed_kinds"]
            or source_batch is not None
            and not any(
                span["source_id"] == requirement.source_id and requirement.source in span["text"]
                for span in source_batch
            )
        ):
            raise ValueError("Goal inventory changes an original source or its authority")
        identity = "goal_" + canonical_digest(row)[:40]
        if identity in seen:
            raise ValueError("Goal inventory repeats an obligation")
        seen.add(identity)
        obligations.append({"goal_id": identity, **row})
    if source_batch is None and not ({"request", "objective"} & sources.keys()) <= {
        row["source_id"] for row in obligations
    }:
        raise ValueError("Goal inventory omits the current request or host objective")
    return obligations


def reviewed_inventory_obligations(
    contract: dict[str, Any],
    draft: Any,
    assessment: Any,
    answers: Sequence[dict[str, Any]] = (),
    *,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    obligations = inventory_obligations(contract, draft, answers, source_batch=source_batch)
    schema = GoalInventoryReview if source_batch is None else GoalInventoryBatchReview
    review = schema.model_validate(assessment)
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


def validate_inventory_goals(
    contract: dict[str, Any], goals: list[dict[str, Any]], answers: Sequence[dict[str, Any]]
) -> None:
    if not 1 <= len(goals) <= MAX_GOAL_REVIEW_ITEMS:
        raise ValueError("Invalid original goal inventory size")
    requirements = [
        GoalRequirement.model_validate(
            {key: value for key, value in row.items() if key != "goal_id"}
        )
        for row in goals
    ]
    if _bind_inventory_goals(contract, requirements, answers) != goals:
        raise ValueError("Goal inventory stable identities changed")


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
    validate_inventory_goals(contract, inventory["goals"], inventory["answers"])


def obligation_review_errors(
    contract: dict[str, Any],
    goals: Sequence[Any],
    answers: Sequence[dict[str, Any]],
    *,
    require_completion: bool,
    source_batch: Sequence[dict[str, Any]] | None = None,
) -> list[str]:
    inventory = contract.get("obligations")
    if not isinstance(inventory, dict) or not isinstance(inventory.get("goals"), list):
        return []  # Legacy fact/provenance diagnostics do not grant global completion.
    expected = {
        row["goal_id"]: row
        for row in review_obligations(contract, answers, source_batch=source_batch)
    }
    seen = set()
    errors = []
    for goal in goals:
        if goal.goal_id.startswith("global:"):
            continue  # Segmented reviews report global constraints, not obligations.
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
    contract: dict[str, Any],
    answers: Sequence[dict[str, Any]] = (),
    *,
    source_batch: Sequence[dict[str, Any]] | None = None,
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
    goals = [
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
    if source_batch is None:
        return goals
    return [
        row
        for row in goals
        if any(
            row["source_id"] == span["source_id"] and row["source"] in span["text"]
            for span in source_batch
        )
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
    source_span_ids: list[str] = Field(default_factory=list, max_length=1)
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
    goals: list[GoalAssessment] = Field(min_length=1, max_length=MAX_GOAL_REVIEW_ITEMS)
    violations: list[str] = Field(max_length=MAX_GOAL_REVIEW_ITEMS)
    uncovered_sources: list[str] = Field(max_length=MAX_GOAL_REVIEW_ITEMS)
    feedback: str = Field(max_length=256000)
    feedback_disposition: Literal["none", "advisory", "blocking"] | None = None
    plan_content: Literal["steps", "narrative"] | None = Field(
        default=None,
        description=(
            "从原始要求与成稿独立识别方案类型。出现或要求具体工具、参数或产品入口时为 steps，"
            "包括尚未核实的具体声明。narrative 仅用于与产品能力无关的文字方案。"
        ),
    )


def _review_result_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Expose original descendants to semantic review without granting fact authority.

    The digest belongs to the full SQL manifest, not to this redacted prompt view.
    Historical attempts and control acknowledgements retain their references,
    but only a current independently verified call supplies inline business facts.
    """
    projected = copy.deepcopy(manifest)
    projected["source_manifest_digest"] = projected.pop("digest", None)
    for source in projected.get("sources") or []:
        verified_source = (
            source.get("verification_status") == "verified"
            and source.get("execution_status") == "completed"
        )
        for item in source.get("evidence") or []:
            verified = (
                verified_source
                and item.get("current_attempt") is True
                and item.get("execution_status") == "completed"
                and item.get("verification_status") == "verified"
            )
            item["independently_verified"] = verified
            if not verified or item.get("inline_complete") is not True:
                item.pop("output", None)
    return projected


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
                    **(
                        {"result_manifest": _review_result_manifest(receipt["result_manifest"])}
                        if isinstance(receipt.get("result_manifest"), dict)
                        else {}
                    ),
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
    constraints = contract["scope"].get("constraints") or {}
    if constraints:
        sources["host:constraints"] = {
            "text": json.dumps(constraints, ensure_ascii=False, sort_keys=True, allow_nan=False),
            "role": "host",
            "allowed_kinds": ["constraint"],
        }
    objective = constraints.get("objective")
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


def goal_review_spans(
    contract: dict[str, Any], answers: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """Cover frozen source positions, without inventing semantic obligations.

    Line/sentence boundaries and bounded verbatim pieces are transport units only. The
    independent reviewer still has to identify every obligation within a piece.
    Empty whitespace carries no obligation; all other original bytes remain.
    """
    spans = []
    for source_id, source in goal_source_catalogue(contract, answers).items():
        if source_id.startswith("history:"):
            continue  # Prior tasks are context; only still-relevant conditions carry forward.
        offset = 0
        for line in re.split(r"(?<=[\n。！？；;])", source["text"]):
            for start in range(0, len(line), 4000):
                text = line[start : start + 4000]
                if text.strip():
                    spans.append(
                        {
                            "span_id": f"{source_id}@{offset + start}:{offset + start + len(text)}",
                            "source_id": source_id,
                            "start": offset + start,
                            "end": offset + start + len(text),
                            "text": text,
                        }
                    )
                    if len(spans) > MAX_GOAL_REVIEW_ITEMS:
                        raise ValueError("Original source exceeds bounded review capacity")
            offset += len(line)
    return spans


def review_judgments(review: dict[str, Any]) -> dict[str, Any]:
    """Only identifiers and verbatim source bindings may change during repair."""
    return {
        **review,
        "goals": [
            {
                key: value
                for key, value in goal.items()
                if key not in {"goal_id", "source_id", "source"}
                and not (key == "source_span_ids" and not value)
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


_REFERENCE_PREFIX = re.compile(r"^\[原文消息 #[^\]]*\]\n?")
_LANGUAGE_MENTION = re.compile(
    r"英文|英语|中文|汉语|简体|繁体|日文|日语|韩文|韩语|德文|德语|法文|法语|"
    r"西班牙文|西班牙语|俄文|俄语|葡萄牙语|English|Chinese|Japanese|Korean|German|"
    r"French|Spanish|Russian|Portuguese",
    re.IGNORECASE,
)
_REVISION_CUE = re.compile(
    r"(?:再|更)(?:正式|简洁|详细|礼貌|专业|口语|生动)"
    r"|(?:润色|重写|改写|缩写|扩写|调整|修改|补充|完善)"
    r"(?:一下|一遍)?(?:这封|该|上述|上一版|这个)?(?:邮件|正文|文案|回复|回答|内容|方案|措辞|语气|格式)",
)


def _dominant_script(text: str) -> str:
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk >= 8 and cjk * 4 >= latin:
        return "zh"
    if latin >= 40 and latin * 4 >= cjk:
        return "en"
    return ""


def _established_language(request: dict[str, Any]) -> str:
    if _LANGUAGE_MENTION.search(str(request.get("text") or "")):
        return ""
    for row in reversed(request.get("history") or []):
        if isinstance(row, dict) and row.get("role") == "assistant":
            content = _REFERENCE_PREFIX.sub("", str(row.get("content") or ""))
            if script := _dominant_script(content):
                return script
    return ""


def language_continuity_feedback(request: dict[str, Any], response: str) -> str:
    """Reject a revised deliverable that silently switches its established language."""
    if not _REVISION_CUE.search(str(request.get("text") or "")):
        return ""
    expected = _established_language(request)
    actual = _dominant_script(response)
    if not expected or not actual or expected == actual:
        return ""
    name = "英文" if expected == "en" else "中文"
    return f"上一版成稿使用{name}，本轮未要求更换成稿语言；请沿用{name}重写完整成稿。"


def plan_navigation_entries(contract: dict[str, Any]) -> list[dict[str, Any]]:
    if contract["scope"].get("requested_deliverable") != "action_plan":
        return []
    return next(
        (
            evidence["entries"]
            for evidence in contract["request"].get("context_evidence") or []
            if evidence.get("source") == "desktop_navigation"
        ),
        [],
    )


def review_schema(
    contract: dict[str, Any],
    *,
    action_catalog: dict[str, list[str]] | None = None,
    file_evidence: dict[str, dict[str, Any]] | None = None,
    receipt_ids: tuple[str, ...] = (),
    source_block_ids: tuple[str, ...] = (),
    response_block_ids: tuple[str, ...] = (),
    answers: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    schema = GoalReview.model_json_schema()
    # A stored aggregate may contain many batches; each model response stays bounded.
    schema["properties"]["goals"]["maxItems"] = GOAL_REVIEW_BATCH_SIZE
    schema["properties"]["violations"]["maxItems"] = GOAL_REVIEW_BATCH_SIZE
    schema["properties"]["uncovered_sources"]["maxItems"] = GOAL_REVIEW_BATCH_SIZE
    schema["properties"]["feedback"]["maxLength"] = 12000
    assessment = schema["$defs"]["GoalAssessment"]
    properties = assessment["properties"]
    properties["evidence_ids"]["items"]["enum"] = ["response", *receipt_ids]
    assessment["allOf"] = [
        {
            "if": {"properties": {"kind": {"enum": ["reply", "planned_action"]}}},
            "then": {
                "properties": {"evidence_ids": {"items": {"const": "response"}, "maxItems": 1}}
            },
        }
    ]
    sources = goal_source_catalogue(contract, answers)
    properties["source_id"]["enum"] = list(sources)
    source_kinds: dict[tuple[str, ...], list[str]] = {}
    for identity, source in sources.items():
        source_kinds.setdefault(tuple(source["allowed_kinds"]), []).append(identity)
    for source_types, identities in source_kinds.items():
        bound: dict[str, Any] = {"properties": {"kind": {"enum": list(source_types)}}}
        if source_types == ("reply", "constraint"):
            bound["properties"].update(
                status={"enum": ["satisfied", "unmet"]},
                evidence_ids={"items": {"const": "response"}, "maxItems": 1},
            )
            bound["if"] = {"properties": {"kind": {"const": "constraint"}}}
            bound["then"] = {"properties": {"evidence_ids": {"minItems": 1}}}
        assessment["allOf"].append(
            {"if": {"properties": {"source_id": {"enum": identities}}}, "then": bound}
        )
    plan_content = schema["properties"]["plan_content"]
    if contract["scope"].get("plan_delivery_version") == 1:
        plan_content.pop("default")
        plan_content.pop("anyOf")
        plan_content["enum"] = ["steps", "narrative"]
        schema["required"].append("plan_content")
    else:
        schema["properties"].pop("plan_content")
    kinds = properties["kind"]["enum"]
    if contract["scope"].get("requested_deliverable") == "action_plan":
        kinds.remove("read")
        kinds.remove("write")
        # Use the same tenant-visible business identities as MCP tools/list.
        # Transport tool names and inaccessible tool/action pairs are not business operations.
        if action_catalog:
            schema["$defs"]["PlannedToolCall"]["oneOf"] = [
                {"properties": {"tool_id": {"const": tool_id}, "action": {"enum": actions}}}
                for tool_id, actions in action_catalog.items()
            ]
        elif action_catalog is not None:
            properties["planned_calls"]["maxItems"] = 0
    else:
        kinds.remove("planned_action")
    if entries := plan_navigation_entries(contract):
        ids = schema["$defs"]["PlannedNavigation"]["properties"]["navigation_id"]
        ids["enum"] = [entry["id"] for entry in entries]
    else:
        properties.pop("planned_navigation")
        schema["$defs"].pop("PlannedNavigation")
    if file_evidence is None:
        properties.pop("file_basis")
        properties.pop("file_citations")
        schema["$defs"].pop("FileCitation")
    else:
        schema["properties"]["feedback_disposition"].pop("default")
        schema["required"].append("feedback_disposition")
        properties["file_basis"].pop("anyOf")
        properties["file_basis"].pop("default")
        properties["file_basis"]["enum"] = ["independent", "passages", "complete"]
        assessment["allOf"].append(
            {
                "if": {"properties": {"kind": {"enum": ["read", "reply"]}}},
                "then": {"required": ["file_basis"]},
            }
        )
        if source_block_ids and response_block_ids:
            schema["$defs"]["FileCitation"] = {
                "type": "object",
                "additionalProperties": False,
                "required": ["source_block_id", "response_block_id"],
                "properties": {
                    "source_block_id": {"type": "string", "enum": list(source_block_ids)},
                    "response_block_id": {"type": "string", "enum": list(response_block_ids)},
                },
            }
        else:
            properties["file_citations"].update(maxItems=0, items=False)
            schema["$defs"].pop("FileCitation")
    return schema
