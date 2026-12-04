"""Read observed goal outcomes from the original SQL runs; never grant model access.

These are task-outcome associations, not causal model-quality measurements. The
caller supplies trusted account/tenant/Mod scope and already qualified routes.
No model request, new ledger, or background work is created by this query.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Collection
from typing import Any, TypedDict

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.agent_runtime.goal_admission import (
    INVENTORY_KEY,
    attribute_segment_review,
    merge_review_segments,
    require_goal_inventory,
    review_segment_plan,
    validate_review_segment,
    validate_saved_review_segments,
)
from app.application.agent_runtime.goal_verification_task import (
    _identity,
    file_citation_catalogue,
    language_continuity_feedback,
    resolve_file_citations,
    verbatim_blocks,
)
from app.application.agent_runtime.goal_verifier import _review_json_text, _unique_json_object
from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
from app.db.models.agent import AgentRunRecord
from app.domain.task_lifecycle.agent_runtime_contract import (
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
    goal_report_coverage,
    runtime_file_evidence,
    valid_compensation_review,
)
from app.domain.task_lifecycle.agent_runtime_results import model_unsettled, receipt_verified
from app.domain.task_lifecycle.goal_review_models import GoalReview, normalize_review_provenance

logger = logging.getLogger(__name__)
_MAX_RECORD_BYTES = 1_048_576
_MAX_HISTORY_BYTES = 8_388_608


class ModelQualityObservation(TypedDict):
    samples: int
    pass_rate: float | None
    observed: bool


def _recorded_review(
    metadata: dict[str, Any],
    job: dict[str, Any],
    report: dict[str, Any],
    contract: dict[str, Any],
    snapshot: dict[str, Any],
    output: str,
) -> bool:
    """Rebuild judgments from uniquely settled Responses, including every segment."""
    originals = {}
    for call in metadata["model_requests"].values():
        if (
            call["purpose"] != "verification"
            or call["state"] != "completed"
            or call.get("verification_job_id") != job["job_id"]
            or call.get("verification_input_digest") != job["input_digest"]
            or call.get("verification_version") != VERIFIER_VERSION
        ):
            continue
        raw = call.get("verification_response")
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("id"), str)
            or not raw["id"]
            or call.get("verification_response_digest") != canonical_digest(raw)
            or raw["id"] in originals
        ):
            return False
        originals[raw["id"]] = raw
    attempts = report.get("attempts")
    if (
        not isinstance(attempts, list)
        or not attempts
        or not all(isinstance(a, dict) for a in attempts)
    ):
        return False
    final = attempts[-1]
    if final.get("state") != "reviewed" or final.get("response_status") != "completed":
        return False
    raw = originals.get(final.get("response_id"))
    if raw is None:
        return False
    file_evidence = runtime_file_evidence(contract, snapshot)
    sources = file_citation_catalogue(file_evidence or {})[1]
    response_blocks = {
        f"r{index}": block for index, block in enumerate(verbatim_blocks(output), start=1)
    }

    def decode(response):
        items = response.get("output")
        if (
            response.get("status") != "completed"
            or not isinstance(items, list)
            or any(
                not isinstance(item, dict)
                or item.get("type") not in ("message", "reasoning")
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
            )
        ):
            raise ValueError("Original verifier response is not a completed read-only report")
        text = "".join(
            part["text"] for item in items if item["type"] == "message" for part in item["content"]
        )
        review = json.loads(_review_json_text(text), object_pairs_hook=_unique_json_object)
        json.dumps(review, allow_nan=False)
        review = normalize_review_provenance(review, contract)
        if file_evidence is not None:
            resolve_file_citations(review, sources, response_blocks)
        return GoalReview.model_validate(review).model_dump()

    segments = report.get("segments")
    if segments is None:
        if job.get("review_segments") is not None:
            return False
        review = decode(raw)
    else:
        saved = job.get("review_segments")
        if not isinstance(segments, dict) or not isinstance(saved, dict):
            return False
        validate_saved_review_segments(job, metadata, saved)
        count = len(saved["responses"])
        if (
            count < 2
            or segments.get("completed") != count
            or segments.get("total") != count
            or segments.get("plan_digest") != saved.get("plan_digest")
            or saved["responses"][-1]["response"] != raw
        ):
            return False
        # The frozen route stores no old output-partition width. Recreate the
        # existing planner's bounded possible widths, never guess new items.
        plan = next(
            (
                plan
                for width in range(1, 17)
                if (plan := review_segment_plan(contract, 512 + 384 * width))
                and plan["digest"] == saved["plan_digest"]
            ),
            None,
        )
        if plan is None or len(plan["groups"]) != count:
            return False
        parts = []
        for index, row in enumerate(saved["responses"]):
            if not any(
                a.get("segment") == index + 1
                and a.get("response_id") == row["response"]["id"]
                and a.get("response_status") == "completed"
                for a in attempts
            ):
                return False
            part = decode(row["response"])
            validate_review_segment(part, plan, index, contract["request"]["text"])
            parts.append(part)
        review = attribute_segment_review(
            merge_review_segments(parts), contract, snapshot["answers"]
        )
    if continuity := language_continuity_feedback(contract["request"], output):
        review["feedback"] = ""
        review["violations"] = [
            v for v in review["violations"] if "沿用" not in v and "语言" not in v
        ]
        review["violations"].append(continuity)
    return bool(review == GoalReview.model_validate(report.get("review")).model_dump())


def _run_outcome(run: AgentRun) -> tuple[str, bool] | None:
    metadata = run.metadata.get("xiaox_runtime")
    job = run.metadata.get(JOB_KEY)
    report = run.metadata.get("runtime_goal_verification")
    if not isinstance(metadata, dict) or not isinstance(job, dict) or not isinstance(report, dict):
        return None
    requests = metadata.get("model_requests")
    calls = metadata.get("calls", {})
    if (
        not isinstance(requests, dict)
        or not requests
        or len(requests) > 1000
        or not isinstance(calls, dict)
        or len(calls) > 1024
        or metadata.get("coordinator_active")
        or any(not isinstance(row, dict) for row in (*requests.values(), *calls.values()))
        or model_unsettled(metadata)
        or any(
            row.get("state") not in ("completed", "failed")
            or row.get("purpose") not in ("execution", "verification")
            for row in requests.values()
        )
    ):
        return None
    contract = run.metadata["runtime_goal_contract"]
    inventory_requests = {key for key, row in requests.items() if "inventory_job_id" in row}
    if inventory_requests or contract.get("obligations"):
        require_goal_inventory(run)
        inventory = run.metadata[INVENTORY_KEY]
        if any(
            requests[key].get("inventory_job_id") != inventory["job_id"]
            for key in inventory_requests
        ):
            return None
    execution = {
        key: row
        for key, row in requests.items()
        if row["purpose"] == "execution" and key not in inventory_requests
    }
    if not execution or any(
        row["state"] != "completed"
        or row.get("gateway_kind") not in ("responses", "market", "litellm")
        or row.get("model_identity_verified") is not True
        or (
            row.get("gateway_kind") in ("market", "litellm")
            and row.get("gateway_attempts_verified") is not True
        )
        or not isinstance(row.get("route_identity"), str)
        or not row["route_identity"]
        for row in execution.values()
    ):
        return None
    routes = {row["route_identity"] for row in execution.values()}
    before = job.get("model_requests_before")
    if (
        len(routes) != 1
        or not isinstance(before, list)
        or not all(isinstance(key, str) for key in before)
    ):
        return None
    route = next(iter(routes))
    config = metadata.get("runtime_config") or {}
    authorized = config.get("authorized_model_routes", [config.get("route_identity")])
    if (
        not isinstance(authorized, list)
        or not all(isinstance(item, str) for item in authorized)
        or route not in authorized
    ):
        return None
    rows = [{"call_id": key, **row} for key, row in calls.items()]
    if any(not receipt_verified(row) for row in rows) or not (
        execution.keys() | inventory_requests
    ) <= set(before):
        return None  # Business uncertainty and later execution cannot become model feedback.
    output = job.get("output")
    positive = report.get("status") == "verified"
    if (
        not isinstance(output, str)
        or not output.strip()
        or report.get("status") not in ("verified", "needs_work")
        or report.get("accepted") is not positive
        or report.get("verifier_version") != VERIFIER_VERSION
        or (positive and (job.get("state") != "verified" or run.status != "completed"))
        or (not positive and (job.get("state") != "needs_work" or run.status != "blocked"))
        or job.get("report_digest") != report.get("report_digest")
        or report.get("report_digest")
        != canonical_digest({key: value for key, value in report.items() if key != "report_digest"})
    ):
        return None
    identity = _identity(run, rows, output)
    if any(job.get(key) != value for key, value in identity.items()) or any(
        report.get(key) != identity[key]
        for key in ("goal_digest", "evidence_digest", "response_digest")
    ):
        return None
    answers = goal_answers(run)
    snapshot = goal_evidence_snapshot(contract, rows, output, answers)
    if not _recorded_review(metadata, job, report, contract, snapshot, output):
        return None
    coverage = goal_report_coverage(contract, rows, output, answers, report)
    if positive:
        return (route, True) if coverage["completed"] else None
    review = report.get("review")
    if (
        isinstance(review, dict)
        and valid_compensation_review(review, contract, snapshot, output)
        and (
            any(goal["status"] == "unmet" for goal in review["goals"])
            or review["violations"]
            or review["uncovered_sources"]
        )
    ):
        return route, False
    return None


def model_quality_feedback(
    repository: AgentRunRepository,
    *,
    user_id: str,
    tenant_id: str,
    mod_id: str,
    route_identities: Collection[str],
    limit: int = 200,
) -> dict[str, ModelQualityObservation]:
    """Recheck at most 200 recent terminal runs, bounded after SQL owner filtering.

    Empty observations cannot penalize a candidate. Pass rates are fractions in
    [0, 1], derived only from settled independent reviews of one execution route.
    The original authorization, capacity and qualification filters still apply.
    Historical snapshots above 1 MiB are unobserved; scan at most 8 MiB/0.5 s.
    """
    observations: dict[str, ModelQualityObservation] = {
        route: {"samples": 0, "pass_rate": None, "observed": False}
        for route in route_identities
        if isinstance(route, str) and route
    }
    if (
        not isinstance(repository, SQLAlchemyAgentRunRepository)
        or not isinstance(user_id, str)
        or not user_id
        or not isinstance(tenant_id, str)
        or not tenant_id
        or not isinstance(mod_id, str)
        or type(limit) is not int
        or limit <= 0
        or not observations
    ):
        return observations
    passed = dict.fromkeys(observations, 0)
    try:
        with repository.transaction(read_only=True) as db:
            records = (
                db.query(AgentRunRecord)
                .filter(
                    AgentRunRecord.user_id == user_id,
                    AgentRunRecord.intent == "xiaox.runtime",
                    AgentRunRecord.status.in_(("completed", "blocked")),
                    func.length(AgentRunRecord.payload_json) <= _MAX_RECORD_BYTES,
                )
                .order_by(AgentRunRecord.updated_at.desc(), AgentRunRecord.run_id.desc())
                .limit(min(limit, 200))
                .yield_per(1)
            )
            remaining_bytes = _MAX_HISTORY_BYTES
            deadline = time.monotonic() + 0.5
            for record in records:
                if time.monotonic() >= deadline:
                    break
                size = len(record.payload_json.encode("utf-8"))
                if size > _MAX_RECORD_BYTES:
                    continue
                if size > remaining_bytes:
                    break
                remaining_bytes -= size
                try:
                    run = repository._record_to_run(record)
                    if (
                        run is None
                        or (run.run_id, run.user_id, run.intent, run.status)
                        != (record.run_id, user_id, record.intent, record.status)
                        or tenant_id_of_run(run) != tenant_id
                        or mod_id_of_run(run) != mod_id
                    ):
                        continue
                    outcome = _run_outcome(run)
                except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
                    continue  # Malformed historical evidence is unobserved, not a failed task.
                if outcome is not None and outcome[0] in observations:
                    route, positive = outcome
                    observations[route]["samples"] += 1
                    passed[route] += int(positive)
    except SQLAlchemyError as exc:
        logger.warning("model goal feedback unavailable (%s)", type(exc).__name__)
        return {
            route: {"samples": 0, "pass_rate": None, "observed": False} for route in observations
        }
    for route, observation in observations.items():
        if samples := observation["samples"]:
            observation["observed"] = True
            observation["pass_rate"] = passed[route] / samples
    return observations


from dataclasses import dataclass, replace

from app.application.market_llm.protocols import PreparedChatRoute
from app.application.market_llm.routing import FailoverDiscovery
from app.infrastructure.llm.model_router import RoutingRequest, get_model_router
from app.infrastructure.xiaox.policy import (
    RuntimePolicyError,
    RuntimeSettings,
    qualification_host_identity,
    qualification_refresh_due,
    read_qualification_attempt,
)


@dataclass(frozen=True)
class RoutingScope:
    """Host-bound scope for reading original task outcomes, never model authority."""

    repository: AgentRunRepository
    tenant_id: str
    mod_id: str


def account_task_routes(
    owner: str,
    settings: RuntimeSettings,
    prepared: PreparedChatRoute,
    previous: dict[str, Any] | None,
    routing_request: RoutingRequest | None = None,
    routing_scope: RoutingScope | None = None,
) -> RuntimeSettings:
    """Freeze exact same-account candidates before business execution."""
    from app.application.agent_runtime.configuration import (
        RuntimeSetupError,
        _account_runtime_inputs,
        enterprise_model_for_actor,
        httpx_sync_client,
    )

    route = settings.route
    assert route is not None and settings.qualification_file is not None
    if route.key_source != "platform":
        return settings
    fallbacks = []
    if previous is not None:
        frozen = previous.get("fallback_routes", [])
        if (
            not isinstance(frozen, list)
            or len(frozen) > 2
            or any(not isinstance(item, dict) for item in frozen)
        ):
            raise RuntimeSetupError("runtime_changed", "原任务备用路由记录无效。")
        for identity in frozen:
            candidate, _, _ = _account_runtime_inputs(owner, identity)
            candidate.require_qualified()
            fallbacks.append(candidate)
        return replace(settings, authorized_fallbacks=tuple(fallbacks))

    router = get_model_router()
    # Explicit account choices remain exact. Recovered tasks above keep their
    # original authorization even after a configuration switch changes.
    if not router.enabled or enterprise_model_for_actor(owner):
        return settings
    discovery = FailoverDiscovery(
        prepared.connection,
        lambda: discovery._fetch("/api/llm/catalog"),
        httpx_sync_client,
        {"provider": prepared.route[0], "model": prepared.route[1]},
    )
    for candidate_choice in discovery.candidates(*prepared.route):
        if candidate_choice == prepared.route:
            continue
        try:
            candidate, _, _ = _account_runtime_inputs(owner, selected_candidate=candidate_choice)
            candidate.require_qualified()
            assert candidate.qualification_file is not None
            attempt_path = candidate.qualification_file.with_name("setup-attempt.json")
            if attempt_path.exists() and qualification_refresh_due(
                read_qualification_attempt(attempt_path, candidate.qualification_file)
            ):
                continue
            replace(settings, authorized_fallbacks=(*fallbacks, candidate))
        except (RuntimeSetupError, RuntimePolicyError):
            continue
        fallbacks.append(candidate)
        if len(fallbacks) == 2:
            break
    if fallbacks and routing_request is not None:
        try:
            settings.require_qualified()
        except RuntimePolicyError:
            pass
        else:
            candidates = [settings, *fallbacks]
            quality_scores = {}
            if routing_scope is not None:
                from app.application.agent_runtime.model_feedback import model_quality_feedback

                observations = model_quality_feedback(
                    routing_scope.repository,
                    user_id=owner,
                    tenant_id=routing_scope.tenant_id,
                    mod_id=routing_scope.mod_id,
                    route_identities=[
                        candidate.route.identity for candidate in candidates if candidate.route
                    ],
                )
                quality_scores = {
                    identity: observation["pass_rate"]
                    for identity, observation in observations.items()
                    if observation["observed"]
                    and observation["samples"] >= 5
                    and observation["pass_rate"] is not None
                }
            selected = router.select_qualified(
                routing_request, candidates, quality_scores=quality_scores
            )
            compatible: list[RuntimeSettings] = []
            for candidate in candidates:
                if candidate is selected:
                    continue
                try:
                    candidate.require_capabilities(routing_request.required_capabilities)
                    replace(selected, authorized_fallbacks=(*compatible, candidate))
                except RuntimePolicyError:
                    continue
                compatible.append(candidate)
            return replace(selected, authorized_fallbacks=tuple(compatible))
    if fallbacks:
        attempt = read_qualification_attempt(
            settings.qualification_file.with_name("setup-attempt.json"), settings.qualification_file
        )
        if (
            attempt.get("state") == "failed"
            and attempt.get("route_identity") == route.identity
            and attempt.get("host_identity") == qualification_host_identity()
            and attempt.get("error_code")
            in {
                "runtime_model_quota_exhausted",
                "runtime_model_request_conflict",
                "runtime_model_rate_limited",
                "runtime_model_gateway_unavailable",
            }
        ):
            try:
                settings.require_qualified()
            except RuntimePolicyError:
                # Only a new, not-yet-bound business task can choose a new primary.
                # The failed qualification and its billing evidence stay on the original route.
                selected, *remaining = fallbacks
                compatible = []
                for candidate in remaining:
                    try:
                        replace(selected, authorized_fallbacks=(*compatible, candidate))
                    except RuntimePolicyError:
                        continue
                    compatible.append(candidate)
                return replace(selected, authorized_fallbacks=tuple(compatible))
    return replace(settings, authorized_fallbacks=tuple(fallbacks))
