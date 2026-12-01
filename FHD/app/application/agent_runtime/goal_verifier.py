"""Bounded, non-executing goal review over host-owned requests and receipts.

Xiaox alone decides the next action. This adapter cannot plan, dispatch tools,
change approvals, or mark a task complete without deterministic receipt checks.
"""

from __future__ import annotations

import copy
import json
import math
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, cast

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from app.application.agent_runtime.goal_admission import (
    merge_review_segments,
    restore_review_segments,
    review_input_identity,
    review_segment_payload,
    review_segment_plan,
    review_segment_progress,
    validate_review_segment,
)
from app.application.agent_runtime.goal_verification_batches import (
    verify_runtime_goal as verify_runtime_goal,
)
from app.application.agent_runtime.goal_verification_task import (
    _verify_plan_capabilities,
    language_continuity_feedback,
    restore_review_repair,
    review_repair_checkpoint,
)
from app.application.agent_runtime.goal_verification_task import (
    current_review_inputs as _current_review_inputs,
)
from app.application.agent_runtime.goal_verification_task import (
    file_citation_catalogue as _file_citation_catalogue,
)
from app.application.agent_runtime.goal_verification_task import (
    resolve_file_citations as _resolve_file_citations,
)
from app.application.agent_runtime.goal_verification_task import (
    verbatim_blocks as _verbatim_blocks,
)
from app.application.agent_runtime.instructions import GOAL_REVIEW_RULES as _RULES
from app.application.agent_runtime.plan_delivery import (
    verify_plan_capabilities as _verify_plan_capabilities,
)
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    REPAIRABLE_GOAL_REVIEW_ERRORS,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
    goal_source_catalogue,
    plan_navigation_entries,
    planned_tool_calls,
    review_schema,
    runtime_file_evidence,
    valid_compensation_review,
    validate_goal_review,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    hierarchy_incomplete_update,
    hierarchy_review_payload,
    hierarchy_review_state,
    model_unsettled,
    receipt_state,
)
from app.domain.task_lifecycle.goal_review_models import (
    GoalReview,
)
from app.domain.task_lifecycle.goal_review_models import (
    _review_result_manifest as _review_result_manifest,
)
from app.domain.task_lifecycle.goal_review_models import (
    normalize_review_provenance as _normalize_review_provenance,
)
from app.domain.task_lifecycle.goal_review_models import (
    preserves_source_bindings as _preserves_source_bindings,
)
from app.domain.task_lifecycle.goal_review_models import (
    review_evidence_view as _review_evidence_view,
)
from app.domain.task_lifecycle.goal_review_models import (
    review_judgments as _review_judgments,
)

if TYPE_CHECKING:
    from app.application.agent_runtime.plan_delivery import PlanVerdict


def _finish_report(report: dict[str, Any]) -> dict[str, Any]:
    return {**report, "report_digest": canonical_digest(report)}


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


def _verify_runtime_goal_batch(
    binding: Any,
    config: Any,
    *,
    rows: list[dict[str, Any]],
    output: str,
    consume_format_retry: Callable[[], bool] | None = None,
    plan_delivery: PlanVerdict | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    replay_response: dict[str, Any] | None = None,
    source_batch: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Tool-free review; one extra format request requires the original task's budget."""
    from openai import APIError, APITimeoutError, DefaultHttpxClient, OpenAI
    from openai.types.responses import ResponseInputParam

    from app.application.agent_runtime.verification_budget import (
        JOB_HEADER,
        VERIFIER_VERSION,
        active_verification_job_id,
        phase_deadline,
    )
    from app.application.tool_execution_deadline import remaining_invocation_seconds
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    validate_runtime_goal(binding.run)
    contract = copy.deepcopy(binding.run.metadata["runtime_goal_contract"])
    answers = goal_answers(binding.run)
    if contract["scope"].get("plan_delivery_version") == 1:
        output = plan_delivery.output if plan_delivery else ""
    snapshot = goal_evidence_snapshot(contract, rows, output, answers)
    hierarchy = hierarchy_review_state(binding.run.metadata, rows)
    report: dict[str, Any] = {
        "protocol": GOAL_PROTOCOL,
        "verifier_version": VERIFIER_VERSION,
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": canonical_digest(output),
        "status": "unavailable",
        "mode": "business",
        "accepted": False,
        "review": None,
        "feedback": "原任务的完整目标尚未核验，不能报告全部完成。",
        "error_code": "goal_verification_unavailable",
        "attempts": [],
    }
    if hierarchy is not None:
        report["hierarchy_digest"] = hierarchy["hierarchy_digest"]
    input_identity = review_input_identity(report)
    if replay_response is not None and (
        replay_response.get("state") != "response_received"
        or replay_response.get("verifier_version") != VERIFIER_VERSION
        or replay_response.get("input") != input_identity
        or not isinstance(replay_response.get("response"), dict)
        or replay_response.get("response_digest")
        != canonical_digest(replay_response.get("response"))
    ):
        report.update(
            error_code="goal_verification_evidence_changed",
            feedback="原核验响应与当前目标或结果版本不一致，不能复用旧证据。",
        )
        return _finish_report(report)
    try:
        repair_context = (
            restore_review_repair(binding.run, replay_response, input_identity)
            if source_batch is None
            else None
        )
    except ValueError:
        report.update(
            error_code="goal_verification_evidence_changed",
            feedback="原核验报告修复前提已变化，不能复用修正结果。",
        )
        return _finish_report(report)
    if repair_context:
        report.update(
            review=repair_context["review"],
            error_code="goal_verification_invalid_gap",
            feedback="\n".join(repair_context["wire"]["errors"]),
        )
    states = {receipt_state(row) for row in rows}
    if model_unsettled(binding.metadata) or states & {
        "unknown",
        "claimed",
        "queued",
        "planning",
        "running",
        "retrying",
        "submitted",
        "accepted",
        "waiting_user",
        "waiting_approval",
        "pending_approval",
        "waiting_auth",
    }:
        report.update(
            error_code="goal_evidence_pending", feedback="原任务仍有执行、审批或计量待核对。"
        )
        return _finish_report(report)
    if snapshot["conflicts"]:
        report.update(
            error_code="goal_evidence_conflict", feedback="原任务的执行回执身份冲突，不能核验完成。"
        )
        return _finish_report(report)
    from app.domain.task_lifecycle.plan_selection import (
        frozen_selection_obligations,
        selection_goal_coverage_errors,
    )

    try:
        frozen_obligations = frozen_selection_obligations(contract, rows, answers=answers)
    except ValueError:
        report.update(
            error_code="goal_selection_obligations_invalid",
            feedback="选优前冻结的原始义务无法核对，不能确认原任务完成。",
        )
        return _finish_report(report)
    if hierarchy is not None and hierarchy.get("all_business_verified") is not True:
        report.update(hierarchy_incomplete_update(hierarchy))
        return _finish_report(report)
    if repair_context and replay_response is None:
        return _finish_report(report)
    if contract["scope"].get("plan_delivery_version") == 1:
        if not plan_delivery or not plan_delivery.proof:
            unavailable = bool(plan_delivery and plan_delivery.unavailable)
            report.update(
                status="unavailable" if unavailable else "needs_work",
                error_code="plan_delivery_unavailable" if unavailable else "plan_delivery_invalid",
                feedback=(plan_delivery.error or output)
                if plan_delivery
                else "方案缺少可核对的交付。",
            )
            return _finish_report(report)
        report["plan_delivery"] = plan_delivery.proof
    file_evidence = runtime_file_evidence(contract, snapshot)
    stale_files: set[str] = set()
    if file_evidence is not None and (
        recalled := {
            key
            for key, source in file_evidence.items()
            if source["origin"] == "conversation_uploads"
        }
    ):
        from app.application.agent_runtime.conversation_attachments import recalled_attachment_view

        verified = recalled_attachment_view(binding.run, binding.context)
        views = verified if isinstance(verified, list) else [verified] if verified else []
        stale_files = recalled - {view["upload_id"] for view in views}
        file_evidence = {
            key: source for key, source in file_evidence.items() if key not in stale_files
        }
    previous = (
        binding.run.metadata.get("runtime_goal_verification") if source_batch is None else None
    )
    if (
        isinstance(previous, dict)
        and previous.get("verifier_version") == VERIFIER_VERSION
        and previous.get("status") in {"verified", "needs_work"}
        and previous.get("hierarchy_digest") == report.get("hierarchy_digest")
    ):
        coverage = goal_report_coverage(contract, rows, output, answers, previous)
        # 旧通过报告只有在当前证据上重新通过才能复用；其余同摘要结果只能沿用作未完成结论。
        if coverage["completed"]:
            if any(
                citation["evidence_id"] in stale_files
                for goal in previous["review"]["goals"]
                for citation in goal.get("file_citations", [])
            ):
                report.update(
                    status="needs_work",
                    error_code="goal_file_source_unavailable",
                    feedback="原附件来源已无法核对，请在本轮重新提供可读取的文件。",
                )
                return _finish_report(report)
            calls = planned_tool_calls(previous["review"])
            if not calls or _verify_plan_capabilities(binding, calls) == (
                previous.get("plan_capabilities"),
                "",
            ):
                return copy.deepcopy(previous)
        if (
            previous.get("status") == "needs_work"
            and contract["scope"].get("requested_deliverable") != "action_plan"
            and previous.get("evidence_digest") == snapshot["digest"]
            and previous.get("response_digest") == canonical_digest(output)
            and previous.get("report_digest")
            == canonical_digest(
                {key: value for key, value in previous.items() if key != "report_digest"}
            )
        ):
            if not valid_compensation_review(
                previous.get("review"),
                contract,
                snapshot,
                output,
                file_evidence=file_evidence,
            ):
                invalid = {
                    key: copy.deepcopy(value)
                    for key, value in previous.items()
                    if key != "report_digest"
                }
                invalid.update(
                    status="unavailable",
                    accepted=False,
                    error_code="goal_verification_invalid_gap",
                )
                return _finish_report(invalid)
            return copy.deepcopy(previous)
    route = binding.metadata.get("runtime_config") or {}
    mimo_reasoning = str(
        route.get("upstream_vendor") or ""
    ).strip().casefold() == "xiaomi" and config.model.casefold().startswith("mimo-")
    started = time.monotonic()
    verification_job = active_verification_job_id(binding.run, binding.metadata)
    if binding.metadata.get("verification_budget") and not verification_job:
        report.update(
            error_code="goal_verification_task_missing",
            feedback="目标核验没有原任务的持久核验授权，不能消耗预留资源。",
        )
        return _finish_report(report)
    persisted_deadline = phase_deadline(binding.run, binding.metadata)
    seconds = min(float(config.turn_timeout_seconds), persisted_deadline - time.time(), 90.0)
    # Verification can outlast a normal tool RPC; the original task still bounds it.
    request_limit = seconds
    capacity = int(config.context_window) - int(config.auto_compact_token_limit or 0)
    if (
        not math.isfinite(persisted_deadline)
        or not math.isfinite(seconds)
        or seconds <= 0
        or not math.isfinite(request_limit)
        or request_limit <= 0
        or capacity <= 0
    ):
        report.update(
            error_code="goal_verification_budget_exhausted",
            feedback="目标核验预算不足，原任务未确认完成。",
        )
        return _finish_report(report)
    deadline = started + seconds
    request_view = {
        key: value for key, value in contract["request"].items() if key != "context_evidence"
    }
    action_catalog: dict[str, list[str]] | None = None
    if contract["scope"].get("requested_deliverable") == "action_plan":
        from app.infrastructure.xiaox.tools import XiaoxToolBridge

        action_catalog = {}
        for spec in XiaoxToolBridge.visible_actions(binding, []):
            action_catalog.setdefault(spec.tool_id, []).append(spec.action)
    documents, source_blocks = _file_citation_catalogue(file_evidence or {})
    response_blocks = (
        {f"r{index}": block for index, block in enumerate(_verbatim_blocks(output), start=1)}
        if source_blocks
        else {}
    )
    schema = review_schema(
        contract,
        answers=answers,
        action_catalog=action_catalog,
        file_evidence=file_evidence,
        receipt_ids=tuple(row["evidence_id"] for row in snapshot["evidence"]),
        source_block_ids=tuple(source_blocks),
        response_block_ids=tuple(response_blocks),
    )
    # Source policy belongs to deterministic host validation, not format retry.
    # Keep the full policy in the advertised schema; validate wire citations here.
    wire_schema = copy.deepcopy(schema)
    assessment = wire_schema["$defs"]["GoalAssessment"]
    assessment["properties"]["source_id"].pop("enum")
    assessment["allOf"] = [
        rule for rule in assessment["allOf"] if "source_id" not in rule["if"]["properties"]
    ]
    wire_validator = Draft202012Validator(wire_schema) if file_evidence is not None else None
    payload = {
        "task": "verify_runtime_goal",
        "rules": list(_RULES),
        "original_request": request_view,
        "source_catalogue": goal_source_catalogue(contract, answers),
        "host_constraints": contract["scope"].get("constraints") or {},
        **(
            {"requested_deliverable": contract["scope"]["requested_deliverable"]}
            if "requested_deliverable" in contract["scope"]
            else {}
        ),
        "answers": answers,
        "evidence": _review_evidence_view(snapshot["evidence"]),
        "response": output,
        "output_schema": schema,
        "frozen_plan_obligations": frozen_obligations,
        "frozen_obligation_rule": "逐项核对选优前独立冻结的原始义务，保持来源与类型。每项使用独立goals条目，source包含冻结引文；outside_child仍属于父目标，不能省略或改为not_applicable。",
    }
    if source_batch is not None:
        payload["source_batch"] = source_batch
        payload["rules"].append(
            "这是宿主固定原文段的一个核验批次。只报告 source_batch 中的来源段，"
            "每段至少一个目标，每个目标以 source_span_ids 中唯一精确 span_id 绑定原文段。"
            "同一段中的不同原子目标仍逐项列出，不能把不同效果合并。全部原始请求仍用于"
            "核对共同条件与跨段约束；本批之外的段由其它批核验，不列为遗漏。"
            "一批最多64目标；超过容量时明确保留缺口，禁止静默省略。"
        )
        span_schema = schema["$defs"]["GoalAssessment"]["properties"]["source_span_ids"]
        span_schema.update(minItems=1, maxItems=1)
        span_schema["items"]["enum"] = [row["span_id"] for row in source_batch]
        schema["$defs"]["GoalAssessment"]["required"].append("source_span_ids")
    if hierarchy is not None:
        task_hierarchy, hierarchy_rule = hierarchy_review_payload(hierarchy, rows)
        payload["task_hierarchy"] = task_hierarchy
        payload["rules"].append(hierarchy_rule)
    if repair_context:
        payload["review_repair"] = repair_context["wire"]
    if file_evidence is not None:
        payload["file_evidence"] = documents
    if response_blocks:
        payload["response_blocks"] = response_blocks
    if entries := plan_navigation_entries(contract):
        payload["desktop_navigation"] = entries
    if plan_delivery and plan_delivery.proof:
        payload["verified_plan_delivery"] = plan_delivery.proof
        # This branch reviews the system-rendered plan, not whether its steps were executed.
        payload["output_schema"]["$defs"]["GoalAssessment"]["properties"]["status"][
            "description"
        ] = (
            "按已由宿主绑定并渲染的方案覆盖原始要求来判定。方案步骤无需已执行，"
            "实际执行回执不属于本次交付条件。"
        )
    # Reserve output within the qualified route limit; bill every attempt.
    payload_size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    output_estimate = max(
        # MiMo bills internal reasoning against the same output allowance.
        8192 if mimo_reasoning else 2048,
        1024 + len(contract["request"]["text"]) + 384 * len(snapshot["evidence"]),
        min(32768, math.ceil(payload_size / 8)),
    )
    if capacity < 512:
        report.update(
            error_code="goal_verification_budget_exhausted",
            feedback="模型路由可用输出容量不足以提交核验报告，原任务保持未完成。",
        )
        return _finish_report(report)
    segment_plan = None if repair_context else review_segment_plan(contract, capacity)
    segment_raws: list[dict[str, Any]] = []
    segment_reviews: list[dict[str, Any]] = []
    segment_index = 0
    if segment_plan:
        try:
            segment_raws, replay_response = restore_review_segments(
                binding,
                segment_plan,
                input_identity,
                replay_response,
                on_progress is not None and bool(verification_job),
            )
        except XiaoxBindingError as exc:
            report.update(error_code=exc.code, feedback=str(exc))
            return _finish_report(report)

    error = ""
    format_failure = False
    repair_review = repair_context["review"] if repair_context else None
    with ExitStack() as clients:
        client = None
        for attempt in range(
            1 if repair_context else len(segment_plan["groups"]) + 1 if segment_plan else 2
        ):
            remaining = remaining_invocation_seconds(deadline - time.monotonic())
            if not math.isfinite(remaining) or remaining <= 0:
                format_failure = False
                report.update(
                    error_code="goal_verification_timeout",
                    feedback="目标核验已达时限，原任务未确认完成。",
                )
                break
            if error and (consume_format_retry is None or not consume_format_retry()):
                break
            if attempt and not _current_review_inputs(
                binding,
                contract,
                snapshot,
                rows,
                output,
                hierarchy_digest=report.get("hierarchy_digest"),
            ):
                report.update(
                    error_code="goal_verification_evidence_changed",
                    feedback="报告修复前原目标或证据已变化，不能再次使用旧输入。",
                )
                return _finish_report(report)
            if segment_plan:
                payload["review_segment"] = review_segment_payload(
                    segment_plan, segment_index, contract["request"]["text"]
                )
            messages = [
                {"role": "system", "content": "独立核对原始目标及宿主证据；只读，不执行、不授权。"},
                {
                    "role": "user",
                    "content": json.dumps(payload, ensure_ascii=False, allow_nan=False),
                },
            ]
            if error:
                messages.append(
                    {
                        "role": "user",
                        "content": "上次核验格式未通过："
                        + error
                        + "。使用紧凑JSON、最短原文source及简短reason，不重复整个回执；保留全部目标和缺口，不得通过省略或合并不同效果缩短报告。若容量不足，在uncovered_sources明确未核对范围并保持未完成。",
                    }
                )
            diagnostic: dict[str, Any] = {"attempt": attempt + 1}
            output_budget = min(capacity, output_estimate * (attempt + 1))
            if segment_plan:
                output_budget = min(
                    capacity,
                    max(
                        512,
                        512
                        + 384
                        * (
                            len(segment_plan["groups"][segment_index])
                            + int(segment_index == len(segment_plan["groups"]) - 1)
                        ),
                    ),
                )
                diagnostic["segment"] = segment_index + 1
            from app.infrastructure.llm.token_estimator import estimate_context_tokens

            input_tokens = estimate_context_tokens(messages)
            diagnostic["estimated_input_tokens"] = input_tokens
            available_output = int(config.context_window) - input_tokens - 256
            replaying_segment = bool(segment_plan and segment_index < len(segment_raws))
            if available_output < 512 and replay_response is None and not replaying_segment:
                report.update(
                    error_code="goal_verification_context_exhausted",
                    feedback="原目标、证据与输出预留超过当前模型容量，全部原文和已执行回执保留；不能删减目标后宣称核验完成。",
                )
                report["attempts"].append(diagnostic)
                break
            output_budget = min(output_budget, max(512, available_output))
            diagnostic["max_output_tokens"] = output_budget
            report["attempts"].append(diagnostic)
            try:
                if segment_plan and segment_index < len(segment_raws):
                    raw = copy.deepcopy(segment_raws[segment_index]["response"])
                    diagnostic["replayed_settled_response"] = True
                elif replay_response is not None:
                    raw = copy.deepcopy(replay_response["response"])
                    replay_response = None
                    diagnostic["replayed_settled_response"] = True
                else:
                    if on_progress is not None:
                        on_progress(
                            {
                                "state": "requesting",
                                "input": input_identity,
                                "verifier_version": VERIFIER_VERSION,
                                "attempt": attempt + 1,
                                "review_repair": repair_context,
                                **review_segment_progress(
                                    segment_plan, input_identity, segment_raws
                                ),
                            }
                        )
                    if client is None:
                        client = clients.enter_context(
                            OpenAI(
                                api_key=config.provider_token,
                                base_url=config.provider_url,
                                max_retries=0,
                                timeout=min(request_limit, seconds),
                                http_client=DefaultHttpxClient(
                                    trust_env=False, follow_redirects=False
                                ),
                            )
                        )
                    response = client.responses.create(
                        model=config.model,
                        input=cast(ResponseInputParam, messages),
                        tools=[],
                        store=False,
                        max_output_tokens=output_budget,
                        timeout=min(request_limit, remaining),
                        extra_headers={JOB_HEADER: verification_job} if verification_job else None,
                    )
                    raw = response.model_dump()
            except APIError as exc:
                # The gateway owns unknown billing/transport outcomes. Never
                # turn a lost response into another speculative request.
                diagnostic["state"] = (
                    "request_timeout" if isinstance(exc, APITimeoutError) else "transport_error"
                )
                format_failure = False
                report.update(
                    error_code="goal_verification_transport_error",
                    feedback="目标核验请求未完成，请核对原任务计量状态。",
                )
                break
            if on_progress is not None:
                on_progress(
                    {
                        "state": "response_received",
                        "input": input_identity,
                        "verifier_version": VERIFIER_VERSION,
                        "attempt": attempt + 1,
                        "response": raw,
                        "response_digest": canonical_digest(raw),
                        "review_repair": repair_context,
                        **review_segment_progress(segment_plan, input_identity, segment_raws),
                    }
                )
            diagnostic.update(response_id=raw.get("id"), response_status=raw.get("status"))
            if not _current_review_inputs(
                binding,
                contract,
                snapshot,
                rows,
                output,
                hierarchy_digest=report.get("hierarchy_digest"),
            ):
                diagnostic["state"] = "evidence_changed"
                report.update(
                    error_code="goal_verification_evidence_changed",
                    feedback="核验期间原目标或证据已变化，不能复用旧报告。",
                )
                return _finish_report(report)
            if remaining_invocation_seconds(deadline - time.monotonic()) <= 0:
                diagnostic["state"] = "expired"
                format_failure = False
                report.update(
                    error_code="goal_verification_timeout",
                    feedback="目标核验已达时限，原任务未确认完成。",
                )
                break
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
                diagnostic["state"] = "invalid_output"
                format_failure = False
                report.update(
                    error_code="goal_verification_format_invalid",
                    feedback="核验返回拒绝、工具请求或非法内容，原任务未确认完成。",
                )
                break
            if raw.get("status") != "completed":
                diagnostic["state"] = "incomplete"
                format_failure = False
                report.update(
                    error_code=(
                        "goal_verification_budget_exhausted"
                        if raw.get("status") == "incomplete" and output_budget == capacity
                        else "goal_verification_format_invalid"
                    ),
                    feedback="核验输出未完整结束，原任务及全部待核对目标已保留。",
                )
                break
            recorded_segment = False
            try:
                output_text = "".join(
                    part["text"]
                    for item in items
                    if item["type"] == "message"
                    for part in item["content"]
                )
                decoded = json.loads(
                    _review_json_text(output_text), object_pairs_hook=_unique_json_object
                )
                json.dumps(decoded, allow_nan=False)
                if isinstance(decoded, dict) and isinstance(decoded.get("goals"), list):
                    if len(decoded["goals"]) > 64:
                        diagnostic["state"] = "goal_limit_exceeded"
                        report.update(
                            error_code="goal_verification_goal_limit_exceeded",
                            feedback="原任务超过单次64项目标核验范围；全部原文及回执已保留，不能将部分核验当作全部完成。",
                        )
                        return _finish_report(report)
                decoded = _normalize_review_provenance(decoded, contract)
                wire_review = copy.deepcopy(decoded)
                if wire_validator is not None:
                    if not wire_validator.is_valid(decoded):
                        raise ValueError("Invalid goal review references")
                    _resolve_file_citations(decoded, source_blocks, response_blocks)
                if segment_plan:
                    part = GoalReview.model_validate(decoded).model_dump()
                    validate_review_segment(
                        part, segment_plan, segment_index, contract["request"]["text"]
                    )
                    segment_reviews.append(part)
                    recorded_segment = True
                    if segment_index == len(segment_raws):
                        segment_raws.append({"response": raw, "digest": canonical_digest(raw)})
                    if on_progress is not None:
                        on_progress(
                            {
                                "state": "response_received",
                                "input": input_identity,
                                "verifier_version": VERIFIER_VERSION,
                                "attempt": attempt + 1,
                                "response": raw,
                                "response_digest": canonical_digest(raw),
                                **review_segment_progress(
                                    segment_plan, input_identity, segment_raws
                                ),
                            }
                        )
                    report["segments"] = {
                        "completed": len(segment_reviews),
                        "total": len(segment_plan["groups"]),
                        "plan_digest": segment_plan["digest"],
                    }
                    if segment_index + 1 < len(segment_plan["groups"]):
                        segment_index += 1
                        error = ""
                        format_failure = False
                        continue
                    decoded = merge_review_segments(segment_reviews)
                review, errors = validate_goal_review(
                    decoded,
                    contract,
                    snapshot,
                    output,
                    file_evidence=file_evidence,
                    source_batch=source_batch,
                )
            except (ValueError, TypeError, ValidationError):
                diagnostic["state"] = "invalid_format"
                error = "JSON或字段格式无效，请严格按output_schema完整输出"
                format_failure = True
                if recorded_segment:
                    break
                continue
            diagnostic["state"] = "reviewed"
            if repair_review is not None and (
                _review_judgments(review) != _review_judgments(repair_review)
                or not _preserves_source_bindings(
                    repair_review, review, payload["source_catalogue"]
                )
            ):
                diagnostic["state"] = "repair_changed_judgment"
                report.update(feedback="核验来源修复改变了原判断或遗漏目标，原任务保持未完成。")
                return _finish_report(report)
            if errors:
                _, defects = validate_goal_review(
                    review,
                    contract,
                    snapshot,
                    output,
                    file_evidence=file_evidence,
                    require_completion=False,
                    source_batch=source_batch,
                )
                if (
                    not segment_plan
                    and source_batch is None
                    and defects
                    and all(item.startswith(REPAIRABLE_GOAL_REVIEW_ERRORS) for item in defects)
                ):
                    diagnostic.update(state="invalid_provenance", validation_errors=defects)
                    report.update(
                        status="unavailable",
                        review=review,
                        error_code="goal_verification_invalid_gap",
                        feedback="\n".join(defects),
                    )
                    repair_review = review
                    payload["review_repair"] = {
                        "review": wire_review,
                        "errors": defects,
                        "allowed_fields": ["goal_id", "source_id", "source"],
                    }
                    repair_context = review_repair_checkpoint(
                        input_identity, review, payload["review_repair"]
                    )
                    error = (
                        "来源或目标标识无效；仅修正review_repair指定字段，所有判断和缺口保持不变"
                    )
                    format_failure = False
                    continue
            if (
                plan_delivery
                and plan_delivery.proof
                and (review["plan_content"] != plan_delivery.proof["kind"])
            ):
                errors.append("方案的能力声明未通过与交付类型一致的核对。")
            calls = planned_tool_calls(review)
            if calls and not errors:
                proofs, plan_error = _verify_plan_capabilities(binding, calls)
                if plan_error:
                    errors.append(plan_error)
                else:
                    report["plan_capabilities"] = proofs
            mode = (
                "business"
                if any(goal["kind"] in {"read", "write"} for goal in review["goals"])
                else "reply"
            )
            continuity = language_continuity_feedback(contract["request"], output)
            if continuity:
                # The host rule is authoritative for a hard language constraint;
                # drop the reviewer's contrary language claims from the retry input.
                review["feedback"] = ""
                review["violations"] = [
                    item
                    for item in review["violations"]
                    if "沿用" not in item and "语言" not in item
                ]
                review["violations"].append(continuity)
            errors.extend(selection_goal_coverage_errors(contract, rows, review, answers=answers))
            complete = not (errors or review["violations"] or review["uncovered_sources"])
            complete = complete and all(goal["status"] != "unmet" for goal in review["goals"])
            feedback = "\n".join(
                [*errors, *review["violations"], *review["uncovered_sources"], review["feedback"]]
            ).strip()
            report.update(
                status="verified" if complete else "needs_work",
                mode=mode,
                accepted=complete,
                review=review,
                feedback=feedback
                or (
                    "原始目标已逐项核验。"
                    if complete
                    else "原始目标仍有未完成项，请根据已有回执继续。"
                ),
                error_code="" if complete else "goal_verification_required",
            )
            if (
                source_batch is None
                and not complete
                and not valid_compensation_review(
                    review,
                    contract,
                    snapshot,
                    output,
                    file_evidence=file_evidence,
                )
            ):
                # Invalid provenance or evidence is a review defect, never an
                # instruction to dispatch an invented "missing" operation.
                report.update(
                    status="unavailable",
                    error_code="goal_verification_invalid_gap",
                )
            return _finish_report(report)
    if format_failure:
        report.update(
            error_code="goal_verification_format_invalid",
            feedback="目标核验格式无效，原任务未确认完成。",
        )
    return _finish_report(report)
