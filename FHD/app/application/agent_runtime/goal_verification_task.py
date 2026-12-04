"""Durable review checkpoints on the original SQL run and worker lease.

This adapter owns no executor, wallet or business queue. A resumed checkpoint
can only review the frozen candidate; the existing runtime owns compensation.
"""

from __future__ import annotations

import copy
import math
import re
import time
from typing import Any

from app.application.agent_runtime.goal_admission import (
    review_input_identity as review_input_identity,
)
from app.application.agent_runtime.goal_admission import validate_saved_review_segments
from app.application.agent_runtime.verification_budget import (
    JOB_KEY,
    VERIFIER_VERSION,
    verification_reserve,
)
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    REPAIRABLE_GOAL_REVIEW_ERRORS,
    AgentRuntimeContractError,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
    valid_compensation_review,
    validate_runtime_goal,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    hierarchy_report_verified,
    hierarchy_review_state,
    model_unsettled,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
    verified_receipt_artifacts,
)
from app.domain.task_lifecycle.goal_review_models import GoalReview
from app.infrastructure.xiaox.binding import XiaoxBindingError

_RECOVERABLE = frozenset(
    {
        "goal_verification_timeout",
        "goal_verification_transport_error",
        "goal_verification_interrupted",
    }
)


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


def verbatim_blocks(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    stride = max(1, math.ceil(len(lines) / 128))
    blocks = []
    for start in range(0, len(lines), stride):
        block = "".join(lines[start : start + stride]).strip()
        for offset in range(0, len(block), 4000):
            if bounded := block[offset : offset + 4000].strip():
                blocks.append(bounded)
    return blocks


def file_citation_catalogue(
    file_evidence: dict[str, dict[str, Any]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, tuple[str, str]],
]:
    documents = {}
    sources: dict[str, tuple[str, str]] = {}
    for identity, source in file_evidence.items():
        blocks = {}
        for block in verbatim_blocks(source["text"]):
            block_id = f"s{len(sources) + 1}"
            sources[block_id] = (identity, block)
            blocks[block_id] = block
        documents[identity] = {key: value for key, value in source.items() if key != "text"}
        documents[identity]["blocks"] = blocks
    return documents, sources


def resolve_file_citations(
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


def goal_review_client(config: Any, timeout: float) -> Any:
    from openai import DefaultHttpxClient, OpenAI

    return OpenAI(
        api_key=config.provider_token,
        base_url=config.provider_url,
        max_retries=0,
        timeout=timeout,
        http_client=DefaultHttpxClient(trust_env=False, follow_redirects=False),
    )


def invoke_goal_inventory(binding: Any, config: Any) -> None:
    """Use the same read-only reviewer and original execution envelope before the SDK."""
    from app.application.agent_runtime.goal_admission import (
        INVENTORY_HEADER,
        INVENTORY_KEY,
        inventory_request_context,
    )
    from app.application.agent_runtime.verification_budget import phase_deadline
    from app.domain.task_lifecycle.agent_runtime_contract import AgentRuntimeContractError

    job = binding.run.metadata[INVENTORY_KEY]
    inventory_request_context(binding.run, binding.metadata, job["request"], job["job_id"])
    seconds = min(
        float(config.turn_timeout_seconds),
        phase_deadline(binding.run, binding.metadata) - time.time(),
        90.0,
    )
    capacity = int(config.context_window) - int(config.auto_compact_token_limit or 0)
    if not math.isfinite(seconds) or seconds <= 0 or capacity < 512:
        raise AgentRuntimeContractError(
            "goal_inventory_unavailable", "原任务剩余预算不足以完整冻结义务清单"
        )
    with goal_review_client(config, seconds) as client:
        client.responses.create(
            model=config.model,
            **copy.deepcopy(job["request"]),
            max_output_tokens=min(capacity, 8192),
            timeout=seconds,
            extra_headers={INVENTORY_HEADER: job["job_id"]},
        )
    # Only advance_goal_inventory may accept the gateway's settled SQL original.


def current_review_inputs(
    binding: Any,
    contract: dict[str, Any],
    snapshot: dict[str, Any],
    rows: list[dict[str, Any]],
    output: str,
    *,
    hierarchy_digest: str | None = None,
) -> bool:
    try:
        hierarchy = hierarchy_review_state(binding.run.metadata, rows)
        return (
            (hierarchy.get("hierarchy_digest") if hierarchy is not None else None)
            == hierarchy_digest
            and validate_runtime_goal(binding.run) == contract["digest"]
            and snapshot
            == goal_evidence_snapshot(contract, rows, output, goal_answers(binding.run))
        )
    except AgentRuntimeContractError:
        return False


def review_repair_checkpoint(
    input_identity: dict[str, Any], review: dict[str, Any], wire: dict[str, Any]
) -> dict[str, Any]:
    """Bind the original judgment and correction prompt before the second request."""
    context = copy.deepcopy(
        {
            "input": input_identity,
            "verifier_version": VERIFIER_VERSION,
            "review": review,
            "wire": wire,
        }
    )
    return {**context, "digest": canonical_digest(context)}


def restore_review_repair(
    run: Any, replay_response: dict[str, Any] | None, input_identity: dict[str, Any]
) -> dict[str, Any] | None:
    """A replay keeps the same restrictions as its original metered correction."""
    job = run.metadata.get(JOB_KEY) or {}
    contexts = [
        source["review_repair"]
        for source in (job, replay_response or {})
        if source.get("review_repair") is not None
    ]
    if not contexts:
        return None
    context = contexts[0]
    if (
        not isinstance(context, dict)
        or any(value != context for value in contexts[1:])
        or set(context) != {"input", "verifier_version", "review", "wire", "digest"}
        or context["input"] != input_identity
        or context["verifier_version"] != VERIFIER_VERSION
        or context["digest"]
        != canonical_digest({key: value for key, value in context.items() if key != "digest"})
        or not isinstance(context["review"], dict)
    ):
        raise ValueError("Original source repair checkpoint is invalid or changed")
    normalized = GoalReview.model_validate(context["review"]).model_dump()
    for original, goal in zip(context["review"]["goals"], normalized["goals"], strict=True):
        if "source_span_ids" not in original:
            goal.pop("source_span_ids", None)
    if normalized != context["review"]:
        raise ValueError("Original source repair checkpoint is invalid or changed")
    wire = context["wire"]
    if (
        not isinstance(wire, dict)
        or set(wire) != {"review", "errors", "allowed_fields"}
        or wire["allowed_fields"] != ["goal_id", "source_id", "source"]
        or not isinstance(wire["review"], dict)
        or not isinstance(wire["review"].get("goals"), list)
        or len(wire["review"]["goals"]) != len(context["review"]["goals"])
        or not all(isinstance(goal, dict) for goal in wire["review"]["goals"])
        or not isinstance(wire["errors"], list)
        or not wire["errors"]
        or not all(
            isinstance(error, str) and error.startswith(REPAIRABLE_GOAL_REVIEW_ERRORS)
            for error in wire["errors"]
        )
    ):
        raise ValueError("Original source repair prompt is invalid")
    return copy.deepcopy(context)


def _current_rows(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"call_id": key, **call} for key, call in (metadata.get("calls") or {}).items()]


def _settled_response_available(job: dict[str, Any], metadata: dict[str, Any]) -> bool:
    checkpoint = job.get("batch_checkpoint")
    batch_id = None
    if isinstance(checkpoint, dict):
        completed = len(checkpoint.get("reports") or [])
        if completed == checkpoint.get("batch_count") and completed > 0:
            return True  # All metered batches settled; only deterministic merge remains.
        batch_id = f"batch-{completed}"
    progress = job.get("progress") or {}
    if (
        progress.get("state") == "response_received"
        and progress.get("verifier_version") == VERIFIER_VERSION
        and progress.get("input") == review_input_identity(job)
        and isinstance(progress.get("response"), dict)
        and progress.get("response_digest") == canonical_digest(progress["response"])
        and (batch_id is None or progress.get("batch_id") == batch_id)
    ):
        return True
    return any(
        row.get("state") == "completed"
        and row.get("purpose") == "verification"
        and row.get("verification_job_id") == job.get("job_id")
        and row.get("verification_input_digest") == job.get("input_digest")
        and row.get("verification_version") == VERIFIER_VERSION
        and (batch_id is None or row.get("verification_batch_id") == batch_id)
        and isinstance(row.get("verification_response"), dict)
        and row.get("verification_response_digest")
        == canonical_digest(row["verification_response"])
        for row in (metadata.get("model_requests") or {}).values()
    )


def _retry_state(
    job: dict[str, Any],
    metadata: dict[str, Any],
    *,
    recoverable: bool,
) -> dict[str, Any]:
    exhausted = int(job.get("attempts") or 0) >= 3 or bool(
        metadata.get("verification_budget")
        and verification_reserve(metadata)[0] <= 0
        and not _settled_response_available(job, metadata)
    )
    return {
        "state": "pending" if recoverable and not exhausted else "blocked",
        "terminal_code": "goal_verification_budget_exhausted" if recoverable and exhausted else "",
    }


def _identity(run: Any, rows: list[dict], output: str) -> dict[str, Any]:
    validate_runtime_goal(run)
    contract = run.metadata["runtime_goal_contract"]
    snapshot = goal_evidence_snapshot(contract, rows, output, goal_answers(run))
    if snapshot["conflicts"]:
        raise XiaoxBindingError("goal_evidence_conflict", "原核验回执身份冲突")
    identity = {
        "version": VERIFIER_VERSION,
        "protocol": GOAL_PROTOCOL,
        "run_id": run.run_id,
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": canonical_digest(output),
        "route_digest": canonical_digest(
            (run.metadata.get("xiaox_runtime") or {}).get("runtime_config") or {}
        ),
    }
    hierarchy = hierarchy_review_state(run.metadata, rows)
    if hierarchy is not None:
        identity["hierarchy_digest"] = hierarchy["hierarchy_digest"]
    digest = canonical_digest(identity)
    return {**identity, "input_digest": digest, "job_id": "verify_" + digest}


def verify_artifact_bytes(rows: list[dict[str, Any]]) -> None:
    """Reopen host artifacts; unchanged metadata is not proof of unchanged bytes."""
    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.application.agent_orchestrator.verification_development import (
        verify_development_receipts,
    )

    try:
        verify_development_receipts(rows)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise XiaoxBindingError(
            "goal_development_changed", "原开发交付的源码、Git、测试或授权证据已变化"
        ) from exc

    verified = {
        (artifact["run_id"], artifact["artifact_id"], artifact["metadata"]["sha256"])
        for artifact in verified_receipt_artifacts(rows)
    }
    for row in rows:
        child_id = str(row.get("child_run_id") or "")
        for artifact in (row.get("receipt") or {}).get("artifacts") or []:
            if not isinstance(artifact, dict) or artifact.get("artifact_type") not in {
                "file",
                "office_document",
            }:
                continue
            if (
                child_id,
                artifact.get("artifact_id"),
                (artifact.get("metadata") or {}).get("sha256"),
            ) not in verified:
                continue
            uri = str(artifact.get("uri") or "")
            if not uri.startswith("/api/agent/runs/"):
                continue  # Other adapters retain their original verification contract.
            expected = f"/api/agent/runs/{child_id}/artifacts/{artifact.get('artifact_id')}"
            if not child_id or uri != expected:
                raise XiaoxBindingError("goal_artifact_changed", "核验文件不属于原业务回执")
            try:
                read_verified_run_file(child_id, artifact)
            except (OSError, ValueError, KeyError) as exc:
                raise XiaoxBindingError(
                    "goal_artifact_changed", "原核验文件已变化或不可读取"
                ) from exc


def resumable_verification(
    run: Any,
    rows: list[dict],
    *,
    now: float | None = None,
    respect_backoff: bool = True,
) -> bool:
    """A settled checkpoint can resume; unknown metering never authorizes a retry."""
    job = run.metadata.get(JOB_KEY) or {}
    metadata = run.metadata.get("xiaox_runtime") or {}
    current_time = time.time() if now is None else now
    if (
        job.get("state") not in {"pending", "running"}
        or job.get("version") != VERIFIER_VERSION
        or int(job.get("attempts") or 0) >= 3
        or (
            metadata.get("verification_budget")
            and verification_reserve(metadata)[0] <= 0
            and not _settled_response_available(job, metadata)
        )
        or (respect_backoff and float(job.get("next_attempt_at") or 0) > current_time)
        or model_unsettled(metadata)
        or run.metadata.get("non_retryable")
        or run.status in AGENT_TERMINAL_STATES | {"paused"}
        or not isinstance(job.get("output"), str)
    ):
        return False
    try:
        job_id = job.get("job_id")
        return isinstance(job_id, str) and job_id == _identity(run, rows, job["output"])["job_id"]
    except (KeyError, TypeError, ValueError):
        return False


def compensable_verification(run: Any, rows: list[dict]) -> bool:
    """Only the original current gap report may request a budgeted continuation."""
    job = run.metadata.get(JOB_KEY) or {}
    metadata = run.metadata.get("xiaox_runtime") or {}
    report = run.metadata.get("runtime_goal_verification") or {}
    if (
        job.get("state") != "needs_work"
        or job.get("version") != VERIFIER_VERSION
        or report.get("verifier_version") != VERIFIER_VERSION
        or report.get("status") != "needs_work"
        or report.get("accepted") is not False
        or not isinstance(report.get("review"), dict)
        or model_unsettled(metadata)
        or run.metadata.get("non_retryable")
        or run.status in AGENT_TERMINAL_STATES | {"paused", "waiting_user"}
        or not isinstance(job.get("output"), str)
        or (metadata.get("verification_budget") and verification_reserve(metadata)[0] <= 0)
        or any(
            receipt_state(row) not in {"missing", "skipped"}
            and not (receipt_verified(row) or receipt_settled_failure(row))
            for row in rows
        )
    ):
        return False
    try:
        identity = _identity(run, rows, job["output"])
        return (
            job.get("job_id") == identity["job_id"]
            and job.get("report_digest") == report.get("report_digest")
            and report.get("report_digest")
            == canonical_digest(
                {key: value for key, value in report.items() if key != "report_digest"}
            )
            and review_input_identity(report)
            == review_input_identity(job)
            == review_input_identity(identity)
            and valid_compensation_review(
                report["review"],
                run.metadata["runtime_goal_contract"],
                goal_evidence_snapshot(
                    run.metadata["runtime_goal_contract"], rows, job["output"], goal_answers(run)
                ),
                job["output"],
            )
        )
    except (KeyError, TypeError, ValueError):
        return False


def begin_verification(
    store: Any,
    run_id: str,
    *,
    generation: int,
    rows: list[dict],
    output: str,
    raw_output: str | None = None,
) -> dict[str, Any]:
    """Commit the exact review input before any metered or independent I/O."""

    def begin(run: Any, metadata: dict[str, Any]) -> None:
        if metadata.get("generation") != generation:
            raise XiaoxBindingError("token_invalid", "原核验执行权已变化")
        identity = _identity(run, rows, output)
        if _identity(run, _current_rows(metadata), output) != identity:
            raise XiaoxBindingError("goal_verification_changed", "原业务回执已变化，需要重新取证")
        previous = run.metadata.get(JOB_KEY) or {}
        same = previous.get("job_id") == identity["job_id"]
        attempts = int(previous.get("attempts") or 0) if same else 0
        if attempts >= 3:
            raise XiaoxBindingError("goal_verification_budget_exhausted", "独立核验恢复次数已耗尽")
        job = {
            **identity,
            "output": output,
            "raw_output": raw_output if raw_output is not None else output,
            "state": "running",
            "generation": generation,
            "attempts": attempts + 1,
            "started_at": time.time(),
            "next_attempt_at": 0,
            "model_requests_before": sorted((metadata.get("model_requests") or {}).keys()),
        }
        if same and previous.get("progress", {}).get("state") == "response_received":
            job["progress"] = copy.deepcopy(previous["progress"])
        if same and isinstance(previous.get("batch_checkpoint"), dict):
            job["batch_checkpoint"] = copy.deepcopy(previous["batch_checkpoint"])
            job["progress"] = copy.deepcopy(previous.get("progress") or {})
        if same and "review_repair" in previous:
            job["review_repair"] = copy.deepcopy(previous["review_repair"])
        if same and "review_segments" in previous:
            job["review_segments"] = copy.deepcopy(previous["review_segments"])
        run.metadata[JOB_KEY] = job
        metadata["active_phase"] = "verification"
        store._validate_current(run, metadata, generation)
        # Verification-only recovery never enters the SDK's started callback.
        if run.status == "queued":
            run.status = "running"
        run.add_event(
            "runtime.goal.verification.started",
            "已保存独立核验检查点",
            {
                "job_id": job["job_id"],
                "attempt": job["attempts"],
                "evidence_digest": job["evidence_digest"],
                "verifier_version": VERIFIER_VERSION,
            },
        )

    saved = store.update(run_id, begin)
    return copy.deepcopy(saved.run.metadata[JOB_KEY])


def save_verification_progress(
    store: Any,
    run_id: str,
    *,
    job_id: str,
    generation: int,
    progress: dict[str, Any],
) -> None:
    """Keep an observed response without allowing late work to restore control."""

    def save(run: Any, metadata: dict[str, Any]) -> None:
        job = run.metadata.get(JOB_KEY) or {}
        if (
            metadata.get("generation") != generation
            or job.get("job_id") != job_id
            or job.get("generation") != generation
            or job.get("state") != "running"
            or run.status in AGENT_TERMINAL_STATES | {"paused"}
        ):
            raise XiaoxBindingError("goal_verification_changed", "核验执行权或控制状态已变化")
        if (
            progress.get("state") == "requesting"
            and _identity(run, _current_rows(metadata), job.get("output", ""))["job_id"] != job_id
        ):
            raise XiaoxBindingError("goal_verification_changed", "核验请求前原目标或证据已变化")
        if progress.get("state") == "requesting":
            store._validate_current(run, metadata, generation)
        # This is only an observation. It neither extends a deadline nor
        # publishes a verdict; completion rechecks live authority and evidence.
        if isinstance(progress.get("review_segments"), dict):
            validate_saved_review_segments(job, metadata, progress["review_segments"])
        job["progress"] = copy.deepcopy(progress)
        if isinstance(progress.get("batch_checkpoint"), dict):
            batch_checkpoint = progress["batch_checkpoint"]
            if batch_checkpoint.get("input") != review_input_identity(job):
                raise XiaoxBindingError("goal_verification_changed", "核验批次不属于原任务输入")
            job["batch_checkpoint"] = copy.deepcopy(batch_checkpoint)
        if isinstance(progress.get("review_repair"), dict):
            job["review_repair"] = copy.deepcopy(progress["review_repair"])
        if isinstance(progress.get("review_segments"), dict):
            job["review_segments"] = copy.deepcopy(progress["review_segments"])
        job["observed_at"] = time.time()

    store.update(run_id, save)


def finish_verification(
    store: Any,
    run_id: str,
    *,
    job_id: str,
    generation: int,
    review: dict[str, Any],
) -> dict[str, Any]:
    """Bind the verdict to current evidence, then commit with the worker's CAS."""
    rows = store.receipt_snapshot(run_id)
    verify_artifact_bytes(rows)

    def finish(run: Any, metadata: dict[str, Any]) -> None:
        store._validate_current(run, metadata, generation)
        job = run.metadata.get(JOB_KEY) or {}
        if (
            job.get("job_id") != job_id
            or job.get("generation") != generation
            or job.get("state") != "running"
            or _identity(run, rows, job.get("output", ""))["job_id"] != job_id
            or _identity(run, _current_rows(metadata), job.get("output", ""))["job_id"] != job_id
        ):
            raise XiaoxBindingError("goal_verification_changed", "核验输入或版本已变化")
        if (
            review.get("verifier_version") != VERIFIER_VERSION
            or review.get("report_digest")
            != canonical_digest(
                {key: value for key, value in review.items() if key != "report_digest"}
            )
            or review.get("accepted") is not (review.get("status") == "verified")
        ):
            raise XiaoxBindingError("goal_verification_report_invalid", "核验报告摘要或状态无效")
        if review_input_identity(review) != review_input_identity(job):
            raise XiaoxBindingError("goal_verification_changed", "核验结论不属于当前输入")
        for key in ("goal_digest", "evidence_digest", "response_digest"):
            if review.get(key) != job.get(key):
                raise XiaoxBindingError("goal_verification_changed", "核验结论不属于当前输入")
        from app.domain.task_lifecycle.plan_selection import selection_goal_coverage_errors

        if review.get("accepted") and not hierarchy_report_verified(
            run.metadata, _current_rows(metadata), review
        ):
            raise XiaoxBindingError("goal_verification_changed", "层级任务尚未全部核验或计划已变化")
        if review.get("accepted") and selection_goal_coverage_errors(
            run.metadata["runtime_goal_contract"],
            _current_rows(metadata),
            review.get("review") or {},
            answers=goal_answers(run),
        ):
            raise XiaoxBindingError(
                "goal_verification_report_invalid", "核验报告遗漏了选优前冻结的原始义务"
            )
        if (
            review.get("accepted")
            and not goal_report_coverage(
                run.metadata["runtime_goal_contract"],
                _current_rows(metadata),
                job["output"],
                goal_answers(run),
                review,
            )["completed"]
        ):
            raise XiaoxBindingError(
                "goal_verification_report_invalid", "原始目标尚未得到完整有效的证据证明"
            )
        run.metadata["runtime_goal_verification"] = copy.deepcopy(review)
        code = review.get("error_code") or ""
        state = str(review.get("status") or "unavailable")
        retry = {"state": state, "terminal_code": ""}
        if state not in {"verified", "needs_work"}:
            retry = _retry_state(job, metadata, recoverable=code in _RECOVERABLE)
        elif (
            state == "needs_work"
            and metadata.get("verification_budget")
            and verification_reserve(metadata)[0] <= 0
        ):
            retry = {"state": "blocked", "terminal_code": "goal_verification_budget_exhausted"}
        job.update(
            **retry,
            error_code=code,
            report_digest=review.get("report_digest"),
            finished_at=time.time(),
            next_attempt_at=time.time() + min(60, 5 * 2 ** int(job["attempts"])),
            completed_goals=[
                goal["goal_id"]
                for goal in (review.get("review") or {}).get("goals") or []
                if goal.get("status") in {"satisfied", "not_applicable"}
            ],
            gaps=[
                copy.deepcopy(goal)
                for goal in (review.get("review") or {}).get("goals") or []
                if goal.get("status") == "unmet"
            ],
            violations=copy.deepcopy((review.get("review") or {}).get("violations") or []),
            uncovered_sources=copy.deepcopy(
                (review.get("review") or {}).get("uncovered_sources") or []
            ),
        )
        metadata["active_phase"] = "execution"
        run.add_event(
            "runtime.goal.verified",
            "已独立核对原始目标与实际结果",
            {
                "status": review.get("status"),
                "attempt": job["attempts"],
                "job_id": job_id,
                "report_digest": review.get("report_digest"),
            },
        )
        if run.metadata.get("replanning_decisions"):
            from app.domain.task_lifecycle.replanning_outcomes import seal_local_outcomes

            seal_local_outcomes(run, rows=rows, report=review, job=job)

    persisted: dict[str, Any] = store.update(run_id, finish).run.metadata[JOB_KEY]
    return persisted


def interrupted_verification(
    run: Any,
    metadata: dict[str, Any],
    *,
    cancelled: bool,
    fatal_error_code: str | None = None,
) -> None:
    """Retain the checkpoint separately from the original business receipt."""
    job = run.metadata.get(JOB_KEY) or {}
    if job.get("state") != "running" or job.get("generation") != metadata.get("generation"):
        return
    job.update(
        **(
            {"state": "cancelled", "terminal_code": ""}
            if cancelled
            else _retry_state(
                job,
                metadata,
                recoverable=not fatal_error_code,
            )
        ),
        error_code=fatal_error_code or "goal_verification_interrupted",
        next_attempt_at=time.time() + 10,
    )
    metadata["active_phase"] = "execution"


def enqueue_pending_goal_verifications(
    *,
    repository: Any,
    stopped=lambda: False,
    limit=20,
    cursor: dict[str, str] | None = None,
) -> int:
    """Use the existing durable queue; this scan never calls a model or tool."""
    from sqlalchemy import JSON, and_, case, cast, func, or_
    from sqlalchemy.sql.elements import ColumnElement

    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.goal_admission import INVENTORY_KEY, inventory_recovery_ready
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.queued_runtime import enqueue_resume, stage_queued_request
    from app.infrastructure.xiaox.receipts import resume_error

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    now = time.time()
    with repository.transaction(read_only=True) as db:
        column = AgentRunRecord.payload_json
        payload: ColumnElement[Any]
        due: ColumnElement[Any]
        if db.get_bind().dialect.name == "sqlite":
            payload = case((func.json_valid(column) == 1, column), else_="{}")
            state = func.json_extract(payload, f"$.metadata.{JOB_KEY}.state")
            due = func.json_extract(payload, f"$.metadata.{JOB_KEY}.next_attempt_at")
            inventory_state = func.json_extract(payload, f"$.metadata.{INVENTORY_KEY}.state")
        elif db.get_bind().dialect.name == "postgresql":
            payload = cast(
                case((func.pg_input_is_valid(column, "jsonb"), column), else_="{}"), JSON
            )
            state = func.json_extract_path_text(payload, "metadata", JOB_KEY, "state")
            inventory_state = func.json_extract_path_text(
                payload, "metadata", INVENTORY_KEY, "state"
            )
            from sqlalchemy import Float

            due = cast(
                func.json_extract_path_text(payload, "metadata", JOB_KEY, "next_attempt_at"), Float
            )
        else:
            return 0
        query = db.query(AgentRunRecord).filter(
            AgentRunRecord.intent == "xiaox.runtime",
            AgentRunRecord.status == "blocked",
            or_(
                and_(state.in_(("pending", "running", "needs_work")), func.coalesce(due, 0) <= now),
                inventory_state.in_(("running", "frozen")),
            ),
        )
        if cursor:
            query = query.filter(
                or_(
                    AgentRunRecord.updated_at > cursor["updated_at"],
                    and_(
                        AgentRunRecord.updated_at == cursor["updated_at"],
                        AgentRunRecord.run_id > cursor["run_id"],
                    ),
                )
            )
        records = (
            query.order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
            .limit(max(1, min(int(limit), 100)))
            .all()
        )
        candidates = [
            (repository._record_to_run(record), record.updated_at, record.run_id)
            for record in records
        ]
    if not candidates and cursor is not None:
        cursor.clear()
    store = XiaoxBindingStore(repository)
    queued = 0
    for candidate, updated_at, candidate_id in candidates:
        if stopped():
            break
        if cursor is not None:
            cursor.update(updated_at=updated_at, run_id=candidate_id)
        if candidate is None:
            continue
        try:
            rows = store.receipt_snapshot(candidate.run_id)
            binding = store.get(candidate.run_id)
            inventory = inventory_recovery_ready(binding.run)
            compensating = (binding.run.metadata.get(JOB_KEY) or {}).get("state") == "needs_work"
            eligible = (
                (lambda run, _rows: inventory_recovery_ready(run))
                if inventory
                else compensable_verification
                if compensating
                else resumable_verification
            )
            if (
                binding.metadata.get("coordinator_active")
                or not eligible(binding.run, rows)
                or resume_error(store, binding, rows)
            ):
                continue
            verify_artifact_bytes(rows)
            job = binding.run.metadata[INVENTORY_KEY if inventory else JOB_KEY]
            key = (
                f"{job['job_id']}_{job['generation']}_{job['recovery_count']}"
                if inventory
                else f"{'compensate_' if compensating else ''}{job['job_id']}_{job['attempts']}"
            )
            if key in (binding.run.metadata.get("runtime_requests") or {}):
                continue

            def enqueue(parent: Any, metadata: dict[str, Any]) -> None:
                if not eligible(parent, _current_rows(metadata)):
                    raise XiaoxBindingError("goal_verification_changed", "核验检查点已变化")
                if inventory:
                    parent.metadata[INVENTORY_KEY]["recovery_count"] += 1
                parent.metadata.setdefault("runtime_requests", {})[key] = {
                    "digest": job["job_id"],
                    "state": "admitted",
                    "created_at": utc_now_iso(),
                    "source": "independent_goal_inventory"
                    if inventory
                    else "independent_goal_compensation"
                    if compensating
                    else "independent_goal_verification",
                }
                stage_queued_request(
                    parent,
                    key,
                    {
                        "task": parent.message,
                        "input_data": copy.deepcopy(parent.metadata.get("_xiaox_input_data")),
                        "history": copy.deepcopy(parent.metadata.get("_xiaox_history")),
                        "answer_to_waiting_input": False,
                    },
                )

            enqueue_resume(store, binding.run, enqueue)
            queued += 1
        except XiaoxBindingError:
            continue  # Cancellation, ownership, metering and the original lease win.
    return queued


def _verify_plan_capabilities(
    binding: Any,
    calls: list[dict[str, Any]],
    *,
    require_documented_params: bool = False,
) -> tuple[list[dict[str, str]], str]:
    from app.application.agent_orchestrator.param_references import (
        host_reference_params,
        unresolved_placeholders,
        validate_plan_references,
    )
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, validate_plan_graph
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.tools import XiaoxToolBridge, action_schema_violation

    if len(calls) > 64:
        return [], "单次方案最多核对 64 项动作，请保留未核对项目"
    nodes = [
        WorkflowNode(
            **{key: call[key] for key in ("node_id", "tool_id", "action", "params", "depends_on")}
        )
        for call in calls
    ]
    if error := validate_plan_graph(
        PlanGraph(binding.run.run_id, binding.run.message, nodes=nodes)
    ):
        return [], error
    proofs: list[dict[str, str]] = []
    for node, call in zip(nodes, calls, strict=True):
        identity = f"{node.tool_id}.{node.action}"
        try:
            params = XiaoxToolBridge.action_parameters(call)
            spec = XiaoxToolBridge.authorized_action_spec(binding, call)
        except XiaoxBindingError as exc:
            return [], f"方案动作 {identity}：{exc}。请按当前账号能力目录和契约修订。"
        if (node.tool_id, node.action) != (spec.tool_id, spec.action):
            return [], f"方案动作 {identity} 与真实契约标识不一致"
        schema = spec.input_schema
        properties = schema.get("properties")
        if (
            require_documented_params
            and isinstance(properties, dict)
            and schema.keys().isdisjoint(
                {
                    "additionalProperties",
                    "patternProperties",
                    "unevaluatedProperties",
                    "allOf",
                    "anyOf",
                    "oneOf",
                    "$ref",
                }
            )
            and params.keys() - properties.keys()
        ):
            return [], f"方案动作 {identity} 包含契约中未登记的参数"
        host_params, _ = host_reference_params(node.tool_id, node.action, params)
        dependencies = set(node.depends_on)
        if error := validate_plan_references(host_params, dependencies):
            return [], f"方案动作 {identity}：{error}"
        validation = validate_tool_call(
            node.tool_id,
            node.action,
            params,
            allow_references_from=dependencies,
            resolved_spec=spec,
        )
        if not validation.ok:
            return [], f"方案动作 {identity}：{validation.message}"
        if not unresolved_placeholders(host_params) and (
            violation := action_schema_violation(spec, params)
        ):
            return [], f"方案动作 {identity} 参数不符合当前契约，字段路径 {violation['path']}"
        if call["approval_required"] != spec.approval_required:
            return [], f"方案动作 {identity} 的审批说明与当前契约不符"
        proofs.append({"call_digest": canonical_digest(call), "schema_digest": spec.schema_digest})
    return proofs, ""
