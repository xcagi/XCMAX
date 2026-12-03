"""Batch transport and deterministic merge for the original goal verifier.

This coordinator reuses its evaluator and SQL checkpoint; it owns no model
client, executor, budget, queue or independent completion authority.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.application.agent_runtime.goal_verification_task import (
    current_review_inputs as _current_review_inputs,
)
from app.application.agent_runtime.goal_verification_task import review_input_identity
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
    valid_compensation_review,
    validate_goal_review,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_results import hierarchy_review_state, model_unsettled
from app.domain.task_lifecycle.goal_review_models import GOAL_REVIEW_BATCH_SIZE, goal_review_spans

if TYPE_CHECKING:
    from app.application.agent_runtime.plan_delivery import PlanVerdict


def verify_runtime_goal(
    binding: Any,
    config: Any,
    *,
    rows: list[dict[str, Any]],
    output: str,
    consume_format_retry: Callable[[], bool] | None = None,
    plan_delivery: PlanVerdict | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    replay_response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Review fixed source batches in the original job, then validate the whole goal.

    Source coverage is a positional proof, not a claim that a model understood
    every implicit obligation. No batch can independently complete the root run.
    """
    from app.application.agent_runtime.goal_verifier import (
        _finish_report,
        _verify_runtime_goal_batch,
    )
    from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
    from app.infrastructure.llm.token_estimator import estimate_context_tokens

    # Oversized original goals can never be reviewed by this model window; fail
    # deterministically before inventory/model admission so no goal text is
    # dropped and no call is attempted.
    raw_contract = binding.run.metadata.get("runtime_goal_contract") or {}
    original_text = str(
        (raw_contract.get("request") or {}).get("text") or binding.run.message or ""
    )
    context_window = int(getattr(config, "context_window", 0) or 0)
    estimated_input_tokens = estimate_context_tokens([{"role": "user", "content": original_text}])
    if context_window and estimated_input_tokens >= context_window - 512:
        return {
            "protocol": GOAL_PROTOCOL,
            "verifier_version": VERIFIER_VERSION,
            "status": "unavailable",
            "mode": "business",
            "accepted": False,
            "review": None,
            "feedback": "原目标超过当前模型容量，全部原文保留；不能删减目标后宣称核验完成。",
            "error_code": "goal_verification_context_exhausted",
            "attempts": [
                {
                    "attempt": 1,
                    "estimated_input_tokens": estimated_input_tokens,
                }
            ],
        }
    validate_runtime_goal(binding.run)
    contract = binding.run.metadata["runtime_goal_contract"]
    answers = goal_answers(binding.run)
    spans = goal_review_spans(contract, answers)
    common: dict[str, Any] = {
        "rows": rows,
        "output": output,
        "consume_format_retry": consume_format_retry,
        "plan_delivery": plan_delivery,
    }
    if len(spans) <= GOAL_REVIEW_BATCH_SIZE:
        return _verify_runtime_goal_batch(
            binding, config, **common, on_progress=on_progress, replay_response=replay_response
        )
    if contract["scope"].get("plan_delivery_version") == 1:
        output = plan_delivery.output if plan_delivery else ""
    snapshot = goal_evidence_snapshot(contract, rows, output, answers)
    hierarchy = hierarchy_review_state(binding.run.metadata, rows)
    previous = binding.run.metadata.get("runtime_goal_verification")
    if (
        isinstance(previous, dict)
        and previous.get("verifier_version") == VERIFIER_VERSION
        and previous.get("hierarchy_digest")
        == (hierarchy["hierarchy_digest"] if hierarchy is not None else None)
        and goal_report_coverage(contract, rows, output, answers, previous)["completed"]
    ):
        return _verify_runtime_goal_batch(
            binding, config, **common, on_progress=on_progress, replay_response=replay_response
        )
    identity = review_input_identity(
        {
            "goal_digest": contract["digest"],
            "evidence_digest": snapshot["digest"],
            "response_digest": canonical_digest(output),
            **(
                {"hierarchy_digest": hierarchy["hierarchy_digest"]} if hierarchy is not None else {}
            ),
        }
    )
    report: dict[str, Any] = {
        "protocol": GOAL_PROTOCOL,
        "verifier_version": VERIFIER_VERSION,
        **identity,
        "status": "unavailable",
        "mode": "business",
        "accepted": False,
        "review": None,
        "feedback": "原始来源尚未全部核验，原任务保持未完成。",
        "error_code": "goal_verification_unavailable",
        "attempts": [],
    }
    if snapshot["conflicts"] or model_unsettled(binding.metadata):
        report["error_code"] = "goal_evidence_pending"
        return _finish_report(report)
    if hierarchy is not None and hierarchy.get("all_business_verified") is not True:
        report.update(
            error_code=hierarchy.get("error_code") or "hierarchy_incomplete",
            feedback="层级任务仍有未核验目标；请继续原任务分解或执行，不能报告整体完成。",
            pending_goal_node_ids=[
                key
                for key, node in hierarchy.get("nodes", {}).items()
                if not node.get("child_node_ids") and node.get("state") != "verified"
            ],
        )
        return _finish_report(report)
    batches = [
        spans[index : index + GOAL_REVIEW_BATCH_SIZE]
        for index in range(0, len(spans), GOAL_REVIEW_BATCH_SIZE)
    ]
    manifest_digest = canonical_digest(spans)
    checkpoint = copy.deepcopy((binding.run.metadata.get(JOB_KEY) or {}).get("batch_checkpoint"))
    if checkpoint is None:
        checkpoint = {
            "version": 1,
            "input": identity,
            "manifest_digest": manifest_digest,
            "batch_count": len(batches),
            "reports": [],
        }
    if (
        not isinstance(checkpoint, dict)
        or checkpoint.get("version") != 1
        or checkpoint.get("input") != identity
        or checkpoint.get("manifest_digest") != manifest_digest
        or checkpoint.get("batch_count") != len(batches)
        or not isinstance(checkpoint.get("reports"), list)
        or len(checkpoint["reports"]) > len(batches)
    ):
        report.update(
            error_code="goal_verification_evidence_changed",
            feedback="分批核验的原目标、证据、输出或来源清单已变化，不能复用旧批次。",
        )
        return _finish_report(report)
    for index, saved in enumerate(checkpoint["reports"]):
        if (
            not isinstance(saved, dict)
            or saved.get("batch_id") != f"batch-{index}"
            or saved.get("source_digest") != canonical_digest(batches[index])
            or not isinstance(saved.get("report"), dict)
            or review_input_identity(saved["report"]) != identity
            or saved["report"].get("report_digest")
            != canonical_digest(
                {key: value for key, value in saved["report"].items() if key != "report_digest"}
            )
            or saved["report"].get("status") not in {"verified", "needs_work"}
        ):
            report["error_code"] = "goal_verification_evidence_changed"
            return _finish_report(report)
        try:
            _, defects = validate_goal_review(
                saved["report"].get("review"),
                contract,
                snapshot,
                output,
                require_completion=False,
                source_batch=batches[index],
            )
        except (ValueError, TypeError, KeyError):
            defects = ["invalid persisted batch"]
        if defects:
            report.update(error_code="goal_verification_invalid_gap", feedback="\n".join(defects))
            return _finish_report(report)
    for index in range(len(checkpoint["reports"]), len(batches)):
        batch_id = f"batch-{index}"
        if replay_response is not None and replay_response.get("batch_id") != batch_id:
            # A settled response from an earlier batch is never another batch's answer.
            report.update(
                error_code="goal_verification_evidence_changed",
                feedback="核验响应不属于当前原文批次，不能将旧结论用于新目标。",
            )
            return _finish_report(report)

        def progress(value: dict[str, Any], current_batch_id: str = batch_id) -> None:
            if on_progress is not None:
                on_progress({**value, "batch_id": current_batch_id, "batch_checkpoint": checkpoint})

        partial = _verify_runtime_goal_batch(
            binding,
            config,
            **common,
            source_batch=batches[index],
            on_progress=progress,
            replay_response=replay_response,
        )
        replay_response = None
        report["attempts"].extend(
            {**attempt, "batch_id": batch_id} for attempt in partial["attempts"]
        )
        if partial["status"] not in {"verified", "needs_work"}:
            report.update(
                error_code=partial["error_code"],
                feedback=partial["feedback"],
                completed_batches=len(checkpoint["reports"]),
                total_batches=len(batches),
            )
            return _finish_report(report)
        if review_input_identity(partial) != identity:
            report["error_code"] = "goal_verification_evidence_changed"
            return _finish_report(report)
        checkpoint["reports"].append(
            {
                "batch_id": batch_id,
                "source_digest": canonical_digest(batches[index]),
                "report": partial,
            }
        )
        progress(
            {"state": "batch_completed", "input": identity, "verifier_version": VERIFIER_VERSION}
        )
    aggregate: dict[str, Any] = {
        "goals": [],
        "violations": [],
        "uncovered_sources": [],
        "feedback": "",
        "feedback_disposition": "none",
        "plan_content": None,
    }
    feedback = []
    for index, saved in enumerate(checkpoint["reports"]):
        partial = saved["report"]
        review = copy.deepcopy(partial["review"])
        for goal in review["goals"]:
            original_id = goal["goal_id"]
            goal["goal_id"] = f"b{index}:{original_id[:50]}:{canonical_digest(original_id)[:12]}"
        aggregate["goals"].extend(review["goals"])
        aggregate["violations"].extend(review["violations"])
        aggregate["uncovered_sources"].extend(review["uncovered_sources"])
        if review["feedback"]:
            feedback.append(review["feedback"])
        if review["feedback_disposition"] == "blocking":
            aggregate["feedback_disposition"] = "blocking"
        elif (
            review["feedback_disposition"] == "advisory"
            and aggregate["feedback_disposition"] == "none"
        ):
            aggregate["feedback_disposition"] = "advisory"
        if review["plan_content"]:
            if aggregate["plan_content"] not in {None, review["plan_content"]}:
                aggregate["violations"].append("分批方案交付类型冲突")
            aggregate["plan_content"] = review["plan_content"]
        if partial.get("plan_capabilities"):
            report.setdefault("plan_capabilities", []).extend(partial["plan_capabilities"])
        if partial.get("plan_delivery"):
            report["plan_delivery"] = partial["plan_delivery"]
    aggregate["feedback"] = "\n".join(feedback)
    try:
        aggregate, errors = validate_goal_review(aggregate, contract, snapshot, output)
    except (TypeError, ValueError, KeyError):
        report.update(
            error_code="goal_verification_format_invalid", feedback="分批核验总报告超出合同或无效。"
        )
        return _finish_report(report)
    if not _current_review_inputs(
        binding, contract, snapshot, rows, output, hierarchy_digest=report.get("hierarchy_digest")
    ):
        report["error_code"] = "goal_verification_evidence_changed"
        return _finish_report(report)
    complete = not (errors or aggregate["violations"] or aggregate["uncovered_sources"])
    complete = complete and all(goal["status"] != "unmet" for goal in aggregate["goals"])
    covered = {span for goal in aggregate["goals"] for span in goal["source_span_ids"]}
    report.update(
        status="verified" if complete else "needs_work",
        accepted=complete,
        mode="business"
        if any(goal["kind"] in {"read", "write"} for goal in aggregate["goals"])
        else "reply",
        review=aggregate,
        error_code="" if complete else "goal_verification_required",
        feedback="\n".join(
            [
                *errors,
                *aggregate["violations"],
                *aggregate["uncovered_sources"],
                aggregate["feedback"],
            ]
        ).strip()
        or ("全部原文段及全局业务约束已核验。" if complete else "原目标仍有未完成项。"),
        source_coverage={
            "version": 1,
            "manifest_digest": manifest_digest,
            "required_span_ids": [span["span_id"] for span in spans],
            "covered_span_ids": [span["span_id"] for span in spans if span["span_id"] in covered],
            "batch_count": len(batches),
            "semantic_obligations_reviewed_by": "independent_model",
        },
    )
    if not complete and not valid_compensation_review(aggregate, contract, snapshot, output):
        report.update(status="unavailable", error_code="goal_verification_invalid_gap")
    return _finish_report(report)
