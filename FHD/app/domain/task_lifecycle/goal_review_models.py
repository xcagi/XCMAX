"""Strict goal review schemas and frozen source identities; no execution authority."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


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
    from app.domain.task_lifecycle.agent_runtime_contract import plan_navigation_entries

    schema = GoalReview.model_json_schema()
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


def _review_evidence_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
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


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key in goal review JSON")
    return result


def _review_json_text(value: str) -> str:
    """Unwrap one presentation fence; all JSON and host checks still apply."""
    text = value.strip()
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].lower() in {"```", "```json"} and lines[-1] == "```":
        return "\n".join(lines[1:-1]).strip()
    return text


def _verbatim_blocks(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    stride = max(1, math.ceil(len(lines) / 128))
    blocks = []
    for start in range(0, len(lines), stride):
        block = "".join(lines[start : start + stride]).strip()
        for offset in range(0, len(block), 4000):
            if bounded := block[offset : offset + 4000].strip():
                blocks.append(bounded)
    return blocks


def _file_citation_catalogue(
    file_evidence: dict[str, dict[str, Any]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, tuple[str, str]],
]:
    documents = {}
    sources: dict[str, tuple[str, str]] = {}
    for identity, source in file_evidence.items():
        blocks = {}
        for block in _verbatim_blocks(source["text"]):
            block_id = f"s{len(sources) + 1}"
            sources[block_id] = (identity, block)
            blocks[block_id] = block
        documents[identity] = {key: value for key, value in source.items() if key != "text"}
        documents[identity]["blocks"] = blocks
    return documents, sources


def _resolve_file_citations(
    review: dict[str, Any],
    sources: dict[str, tuple[str, str]],
    responses: dict[str, str],
) -> None:
    for goal in review["goals"]:
        if "file_citations" in goal:
            for cite in goal["file_citations"]:
                identity, source = sources[cite.pop("source_block_id")]
                cite.update(
                    evidence_id=identity,
                    source_excerpt=source,
                    response_excerpt=responses[cite.pop("response_block_id")],
                )
