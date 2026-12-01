"""Bind original host-owned task evidence without planning or model calls."""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Any

from app.domain.task_lifecycle.agent_runtime_contract import (
    AgentRuntimeContractError,
    build_goal_contract,
    validate_runtime_goal,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

RUNTIME_PRIVATE_KEYS = frozenset(
    {
        "runtime_context",
        "runtime_current_request_key",
        "goal_response",
        "verification_feedback",
        "runtime_goal_verification",
        "runtime_goal_verification_task",
        "verification_budget",
        "verification_response",
        "active_phase",
        "execution_deadline_at",
        "failure_reason",
        "runtime_failure_reason",
        "runtime_error",
        "upstream_error",
        "token_hashes",
        "model_token",
        "mcp_token",
        "provider_token",
        "route_token",
        "credential",
        "auth_token",
        "api_key",
        "access_token",
        "refresh_token",
        "authorization",
        "proof",
        "secret",
        "password",
    }
)


def trusted_runtime_context(raw: dict[str, Any]) -> tuple[dict[str, Any], str]:
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    if not isinstance(raw, dict):
        raise XiaoxBindingError("runtime_identity_required", "运行需要可信登录身份")
    context = copy.deepcopy(raw)
    actor = _bound_actor(context)
    owner = str(actor.id)
    if context.get("local_user_id") not in (None, "", actor.id, owner):
        raise XiaoxBindingError("owner_changed", "会话持久用户与登录身份不一致")
    conversation = str(context.get("conversation_id") or "")
    session = str(context.get("session_id") or "")
    if conversation and session and conversation != session:
        raise XiaoxBindingError("conversation_changed", "会话标识不一致")
    if (conversation or session) and (
        type(context.get("_conversation_revision")) is not int
        or context["_conversation_revision"] < 0
    ):
        raise XiaoxBindingError("conversation_changed", "会话缺少可信历史版本")
    turn = context.get("turn_id")
    if not isinstance(turn, str) or not turn.strip() or len(turn) > 160:
        raise XiaoxBindingError("runtime_request_identity_required", "运行需要稳定的服务端请求标识")
    # These are always supplied by the host's explicit factory arguments or
    # qualified deployment configuration, never copied from request metadata.
    for key in (
        *(RUNTIME_PRIVATE_KEYS - {"runtime_context"}),
        "expected_operations",
        "runtime_expected_operations",
        "frozen_plan",
        "runtime_frozen_plan",
        "runtime_goal_digest",
        "runtime_goal_contract",
        "runtime_hierarchy",
        "goal_node_id",
        "hierarchy_parent_node_id",
        "hierarchy_plan_version",
        "narrowed_allowed_actions",
        "task_complexity",
        "task_complexity_config",
        "task_complexity_feedback",
        "task_complexity_reassessment",
        "runtime_goal_verification",
        "runtime_task_id",
        "deadline_at",
        "model_requests",
        "admit_goal",
        "runtime_goal_admission",
        "start_paused",
        "start_queued",
        "runtime_config",
        "runtime_authorized_model_routes",
        "runtime_effective_model_route",
        "authorized_model_routes",
        "runtime_type",
        "runtime_employee_catalogue_bound",
    ):
        context.pop(key, None)
    if "desktop_navigation" in context:
        from app.infrastructure.xiaox.tools import desktop_navigation_items

        context["desktop_navigation"] = desktop_navigation_items(context["desktop_navigation"])
    return context, owner


@dataclass(frozen=True)
class RuntimeGoal:
    contract: dict[str, Any]
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    question: str = ""


def attach_context_evidence(run: Any, contract: dict[str, Any]) -> None:
    """Project actual admission evidence inside the original goal-freeze SQL CAS.

    This only constructs ledger records; it performs no retrieval or business I/O.
    """
    from app.application.agent_orchestrator.run_models import (
        memory_reference_from_dict,
        retrieval_call_from_dict,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    for evidence in contract["request"].get("context_evidence") or []:
        reference = "goal_context_" + canonical_digest([contract["digest"], evidence])[:40]
        common = {
            "query": contract["request"]["text"],
            "status": "completed" if evidence.get("status") == "completed" else "failed",
            "error": "" if evidence.get("status") == "completed" else "recall_unavailable",
            "metadata": {
                "origin": "xiaox.goal_admission",
                "goal_digest": contract["digest"],
                "owner_id": evidence.get("owner_id"),
                "tenant_id": contract["scope"].get("tenant_id"),
                "mod_id": contract["scope"].get("mod_id"),
                "authority": "context_only",
            },
        }
        if evidence.get("source") == "dataset_rag":
            if any(call.call_id == reference for call in run.retrieval_calls):
                continue
            run.retrieval_calls.append(
                retrieval_call_from_dict(
                    {
                        **common,
                        "call_id": reference,
                        "retriever": "dataset_rag",
                        "source": evidence["dataset_id"],
                        "top_k": 5,
                        "chunks": evidence.get("chunks") or [],
                        "citations": evidence.get("citations") or [],
                    }
                )
            )
        elif evidence.get("source") in {"memory_v2", "user_memory_rag"}:
            if any(item.reference_id == reference for item in run.memory_references):
                continue
            run.memory_references.append(
                memory_reference_from_dict(
                    {
                        **common,
                        "reference_id": reference,
                        "source": evidence["source"],
                        "memory_type": evidence["source"],
                        "summary": evidence.get("summary") or "",
                        "hits": evidence.get("hits") or [],
                    }
                )
            )


def _context_evidence(
    run: Any, context: dict[str, Any], context_keys: list[str] | None = None
) -> list[dict[str, Any]]:
    """Recall from the current actor's authority, never from caller memory fields."""
    from app.application.agent_task_context import scoped_conversation_user_id
    from app.application.ai_chat.conversation_history import authorized_memory_context
    from app.infrastructure.auth.agent_mod_scope import (
        agent_dataset_access_context,
        validate_actor_context,
    )

    if validate_actor_context(context) is not None:
        return []
    context = {**context, "conversation_id": context.get("conversation_id") or run.run_id}
    authorized = (
        authorized_memory_context(scoped_conversation_user_id(run.user_id, context), context)
        if context_keys is None or "memory_context" in context_keys
        else None
    )
    evidence: list[dict[str, Any]] = []
    if authorized is not None:
        owner, _access = authorized
        try:
            from app.domain.shared_services.user_memory_service import get_user_memory_service

            summary = get_user_memory_service().format_memory_v2_for_prompt(
                user_id=owner, max_items=6
            )
            if summary and "无已确认记忆" not in summary:
                evidence.append(
                    {
                        "source": "memory_v2",
                        "owner_id": owner,
                        "summary": summary,
                        "status": "completed",
                    }
                )
        except RECOVERABLE_ERRORS:
            logger.warning("Xiaox original goal memory recall unavailable", exc_info=True)
            evidence.append({"source": "memory_v2", "owner_id": owner, "status": "unavailable"})
        try:
            from app.application.user_memory_vector_app_service import (
                get_user_memory_rag_app_service,
            )

            rag = get_user_memory_rag_app_service()
            result = rag.query(user_id=owner, query_text=run.message, top_k=3)
            hits = result.get("hits") if isinstance(result, dict) else None
            if isinstance(hits, list) and hits:
                evidence.append(
                    {
                        "source": "user_memory_rag",
                        "owner_id": owner,
                        "hits": hits,
                        "summary": rag.format_for_prompt(
                            user_id=owner, query_text=run.message, hits=hits, max_hits=3
                        ),
                        "status": "completed",
                    }
                )
        except RECOVERABLE_ERRORS:
            logger.warning("Xiaox original goal memory RAG unavailable", exc_info=True)
            evidence.append(
                {"source": "user_memory_rag", "owner_id": owner, "status": "unavailable"}
            )
    dataset_id = str(context.get("knowledge_dataset_id") or context.get("dataset_id") or "").strip()
    if dataset_id and (context_keys is None or "knowledge_context" in context_keys):
        try:
            from app.application.dataset_rag_app_service import get_dataset_rag_app_service

            access = agent_dataset_access_context(context)
            result = get_dataset_rag_app_service().query(
                dataset_id=dataset_id,
                query=run.message,
                top_k=5,
                tenant_id=str(access.tenant_id),
                access_context=access,
            )
            evidence.append(
                {
                    "source": "dataset_rag",
                    "dataset_id": dataset_id,
                    "owner_id": str(access.actor_id),
                    "tenant_id": str(access.tenant_id),
                    "mod_id": access.mod_id,
                    "status": "completed" if result.get("success") else "unavailable",
                    "chunks": result.get("chunks") or [] if result.get("success") else [],
                    "citations": result.get("citations") or [] if result.get("success") else [],
                }
            )
        except RECOVERABLE_ERRORS:
            logger.warning("Xiaox original goal knowledge recall unavailable", exc_info=True)
            evidence.append(
                {"source": "dataset_rag", "dataset_id": dataset_id, "status": "unavailable"}
            )
    if validate_actor_context(context) is not None:
        raise AgentRuntimeContractError("runtime_revoked", "召回期间原登录权限已失效")
    if run.metadata.get("runtime_requested_deliverable") == "action_plan":
        from app.infrastructure.xiaox.tools import desktop_navigation_items

        if entries := desktop_navigation_items(context.get("desktop_navigation")):
            evidence.append({"source": "desktop_navigation", "entries": entries})
    from app.application.skills.skill_registry import skill_rules

    rules = skill_rules(run.message)
    if rules:
        evidence.append({"source": "host_skill", "rules": rules, "status": "completed"})
    return evidence


def prepare_runtime_goal(
    binding: Any, *, history: list[dict[str, Any]] | None = None, repository: Any = None
) -> RuntimeGoal:
    """Resolve owned attachments, never infer a plan or grant business authority."""
    from app.application.agent_orchestrator.attachment_inputs import (
        AttachmentInputError,
        resolve_attachment_context,
    )

    run = binding.run
    existing = run.metadata.get("runtime_goal_contract")
    if existing is not None:
        validate_runtime_goal(run)
        return RuntimeGoal(contract=copy.deepcopy(existing))
    context = binding.context
    from app.infrastructure.xiaox.hierarchy_tools import (
        narrow_hierarchy_actions,
        scoped_hierarchy_data,
    )

    _, _, context_keys = narrow_hierarchy_actions(context, None, None, repository=repository)
    context = scoped_hierarchy_data(context, context_keys) or {}
    if context_keys is not None and "history" not in context_keys:
        history = []
    answered = [event for event in run.events if event.event_type == "runtime.input_answered"]
    # Only upload references cross this boundary. Paths/analysis supplied by a
    # caller remain quoted user data and cannot become verified file evidence.
    for attached in [
        run.metadata.get("_xiaox_input_data"),
        *(e.data.get("input_data") for e in answered),
    ]:
        if (
            isinstance(attached, dict)
            and "attachment_upload_ids" in attached
            and (context_keys is None or "attachment_upload_ids" in context_keys)
        ):
            context["attachment_upload_ids"] = copy.deepcopy(attached["attachment_upload_ids"])
    try:
        _context, artifacts = resolve_attachment_context(context)
    except AttachmentInputError as exc:
        return RuntimeGoal(contract=build_goal_contract(run, history=history), question=str(exc))
    evidence = _context_evidence(run, context, context_keys)
    if not artifacts and (
        context_keys is None or {"attachments", "attachment_upload_ids"} & set(context_keys)
    ):
        from app.application.agent_runtime.conversation_attachments import (
            EVIDENCE_SOURCE,
            conversation_upload_context,
            conversation_upload_directory,
        )

        if previous := conversation_upload_directory(run, context):
            directory: dict[str, Any] = {"source": EVIDENCE_SOURCE, "entries": previous}
            if verified_read := conversation_upload_context(run, context, previous):
                key = "verified_reads" if isinstance(verified_read, list) else "verified_read"
                directory[key] = verified_read
            evidence.append(directory)
    return RuntimeGoal(
        contract=build_goal_contract(
            run,
            history=history,
            attachments=artifacts,
            context_evidence=evidence,
        ),
        artifacts=artifacts,
    )


import re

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
