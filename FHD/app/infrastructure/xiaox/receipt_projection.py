"""Reconcile stopped parents from their original model and business receipts."""

from __future__ import annotations

import copy
import json
import logging
import math
import re
import time
from collections.abc import Callable
from typing import Any

from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import (
    AgentRunRepository,
    get_agent_run_repository,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    base_runtime_result,
    classification_metadata,
    classify_runtime_result,
    failure_diagnostics,
    model_unsettled,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.receipts import project_child_calls, resume_error

logger = logging.getLogger(__name__)


def reconcile_model_receipts(store: XiaoxBindingStore, run: AgentRun) -> AgentRun:
    """Read bounded original receipts; this path never sends a model or tool call.

    The original endpoint and billing identity, a fresh owner-scoped credential,
    and a SQL CAS lease are all required. Missing historical identity remains
    unresolved instead of authorizing a request against a new account endpoint.
    """
    import httpx

    from app.application.agent_runtime.configuration import _account_connection
    from app.infrastructure.billing.model_reservation import (
        ModelReservationError,
        PlatformModelReceiptScope,
    )
    from app.infrastructure.llm.retry_policy import (
        MODEL_CONTEXT_LIMIT,
        MODEL_QUOTA_EXHAUSTED,
        MODEL_SCHEMA_REJECTED,
    )
    from app.infrastructure.xiaox.model_gateway import (
        _ZERO_USAGE,
        _finish,
        _validate_model_output,
        response_usage,
    )
    from app.infrastructure.xiaox.qualification import _market_receipt, _QualificationError
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    receipt_errors: tuple[type[Exception], ...] = RECOVERABLE_ERRORS + (
        ModelReservationError,
        _QualificationError,
    )
    metadata = run.metadata.get("xiaox_runtime") or {}
    calls = metadata.get("model_requests") if isinstance(metadata, dict) else None
    if not isinstance(calls, dict) or metadata.get("coordinator_active"):
        return run
    deadline = time.monotonic() + 6.0
    for key, observed in list(calls.items())[:1000]:
        if time.monotonic() >= deadline:
            break
        if not isinstance(observed, dict) or not isinstance(key, str):
            continue
        lease = observed.get("reconciliation_after", 0)
        if type(lease) not in (int, float) or not math.isfinite(lease):
            continue
        if (
            observed.get("state") not in ("unknown", "reserved")
            or observed.get("gateway_kind") != "market"
            or lease > time.time()
            or re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key) is None
        ):
            continue
        scope = observed.get("receipt_scope")
        endpoint = observed.get("receipt_endpoint")
        fields = PlatformModelReceiptScope.__dataclass_fields__
        if (
            not isinstance(scope, dict)
            or any(not isinstance(scope.get(name), str) or not scope[name] for name in fields)
            or not isinstance(endpoint, str)
            or not endpoint
        ):
            continue
        expected = PlatformModelReceiptScope(**{name: scope[name] for name in fields})
        try:
            connection = _account_connection(run.user_id)
            address = httpx.URL(connection.platform_url)
            authorized_endpoint = str(
                address.copy_with(
                    raw_path=address.raw_path.rstrip(b"/") + b"/api/llm/chat/requests/"
                )
            )
            if not connection.auth_token or endpoint != authorized_endpoint:
                continue
            claimed = False

            def claim(_parent: AgentRun, current: dict[str, Any]) -> None:
                nonlocal claimed
                claimed = False
                call = (current.get("model_requests") or {}).get(key)
                if not current.get("coordinator_active") and call == observed:
                    call.update(reconciliation_after=time.time() + 30)
                    claimed = True

            store.update(run.run_id, claim)
            if not claimed:
                continue
            with httpx.Client(
                timeout=max(0.1, min(connection.timeout, 3.0, deadline - time.monotonic())),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream("GET", endpoint + key, headers=connection.headers()) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 16_777_216 or time.monotonic() >= deadline:
                            raise ValueError("Original model receipt exceeds its read budget")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("client_request_id") != key:
                continue
            gateway_state = payload.get("state")
            if not isinstance(gateway_state, str):
                continue
            if gateway_state != "completed":
                if gateway_state in {
                    "processing",
                    "settling",
                    "failed",
                    "not_found",
                    "receipt_missing",
                }:

                    def record_pending(parent: AgentRun, current: dict[str, Any]) -> None:
                        pending = (current.get("model_requests") or {}).get(key) or {}
                        if (
                            pending.get("state") in {"reserved", "unknown"}
                            and pending.get("gateway_receipt_state") != gateway_state
                        ):
                            pending["gateway_receipt_state"] = gateway_state
                            parent.add_event(
                                "runtime.model.receipt_pending",
                                "原模型请求尚未取得可核验终态",
                                {"model_request_id": key, "gateway_state": gateway_state},
                            )

                    store.update(run.run_id, record_pending)
                continue
            live = store.get(run.run_id).metadata
            call = (live.get("model_requests") or {}).get(key) or {}
            if live.get("coordinator_active") or any(
                call.get(name) != observed.get(name)
                for name in (
                    "state",
                    "receipt_scope",
                    "receipt_endpoint",
                    "route_identity",
                    "usage_key",
                    "reserved_units",
                )
            ):
                continue
            rejection = payload.get("rejection")
            if isinstance(rejection, dict):
                code = rejection.get("code")
                if code in (
                    MODEL_SCHEMA_REJECTED,
                    MODEL_QUOTA_EXHAUSTED,
                    MODEL_CONTEXT_LIMIT,
                ) and rejection == {
                    "code": code,
                    "provider": expected.provider_id,
                    "model": expected.model.removeprefix(expected.provider_id + "/"),
                    "response_model": expected.response_model,
                    "key_source": expected.key_source,
                    "config_revision": expected.config_revision,
                    "billing_status": "byok"
                    if expected.key_source == "user_override"
                    else "released",
                }:
                    _finish(
                        store,
                        run.run_id,
                        key,
                        usage=_ZERO_USAGE,
                        usage_key=call.get("usage_key") or f"xiaox:{run.run_id}:{key}",
                        state="failed",
                        market_route=expected,
                        reconciled_rejection=rejection,
                        expected_request=copy.deepcopy(call),
                    )
                continue
            terminal = payload.get("response")
            if (
                not isinstance(terminal, dict)
                or terminal.get("model") != expected.response_model
                or terminal.get("status") not in ("completed", "failed", "incomplete")
            ):
                continue
            raw_headers = payload.get("headers")
            if not isinstance(raw_headers, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in raw_headers.items()
            ):
                continue
            headers = httpx.Headers(raw_headers)
            if headers.get_list("x-xcmax-upstream-attempts") != ["1"] or headers.get_list(
                "x-xcmax-upstream-fallbacks"
            ) != ["0"]:
                continue
            _validate_model_output(terminal)
            _market_receipt(terminal, expected, key)
            usage = response_usage(terminal)
            if usage is not None:
                _finish(
                    store,
                    run.run_id,
                    key,
                    usage=usage,
                    usage_key=call.get("usage_key") or f"xiaox:{run.run_id}:{key}",
                    state="completed" if terminal["status"] == "completed" else "failed",
                    market_route=expected,
                    platform_receipt=terminal.get("xcagi"),
                    reconciled_response=terminal,
                    expected_request=copy.deepcopy(call),
                    verification_response=terminal
                    if call.get("purpose") == "verification"
                    else None,
                )
        except receipt_errors:
            logger.warning("原模型请求回执尚未核对；保留未知状态，不重发", exc_info=False)
    return store.get(run.run_id).run


def projection_allowed(run: AgentRun) -> bool:
    metadata = run.metadata.get("xiaox_runtime") or {}
    queued = run.metadata.get("_xiaox_queued_request") or {}
    return bool(
        run.metadata.get("runtime_type") == "xiaox"
        and run.status in {"waiting_user", "running", "blocked", "unknown"}
        and run.metadata.get("runtime_goal_contract")
        and metadata.get("calls")
        and not metadata.get("coordinator_active")
        and metadata.get("revoked") is True
        and metadata.get("close_reason") not in {"cancelled", "paused"}
        and not model_unsettled(metadata)
        and queued.get("state") != "queued"
    )


def _continuation_ready(run: AgentRun, rows: list[dict[str, Any]]) -> bool:
    """Resume once on new settled child evidence; never replay the child itself."""
    if not rows or not all(receipt_verified(row) or receipt_settled_failure(row) for row in rows):
        return False
    previous = run.final_output.get("xiaox_result") or {}
    if previous.get("exit_status") == "continuation_pending":
        return True
    prior = {str(row.get("call_id")): row for row in previous.get("business_receipts") or []}
    return any(
        receipt_state(prior[str(row["call_id"])]) in WAITING_STATES | ACTIVE_STATES
        for row in rows
        if str(row.get("call_id")) in prior
    )


def project_receipt_state(
    run: AgentRun,
    rows: list[dict[str, Any]],
    *,
    verified_child_recovery: bool = False,
) -> AgentRun | None:
    """Build a projection; the SQL queue boundary independently verifies its inputs."""
    if not projection_allowed(run):
        return None
    if (
        requires_retry_reconciliation(run)
        and not verified_child_recovery
        and not any(receipt_state(row) == "unknown" for row in rows)
    ):
        return None  # Later receipts cannot silently clear an earlier unknown outcome.
    metadata = run.metadata["xiaox_runtime"]
    XiaoxBindingStore._validate_goal(run, metadata)
    result = base_runtime_result(run.run_id)
    previous = run.final_output.get("xiaox_result") or {}
    for key in (
        "thread_id",
        "turn_id",
        "rounds",
        "trajectory",
        "session_messages",
        "run_events",
        "output",
        "goal_response",
        "active_seconds",
        "model_request_attempts",
    ):
        if key in previous:
            result[key] = copy.deepcopy(previous[key])
    status = classify_runtime_result(
        result,
        rows,
        classification_metadata(run),
        str(run.metadata.get("runtime_completion_mode") or "auto"),
        str(metadata.get("runtime_status") or "interrupted"),
    )
    if result.get("exit_status") in {
        "goal_verification_required",
        "partial",
    } and _continuation_ready(run, rows):
        # A completed child is new evidence for the same runtime, never proof
        # that every original goal is complete. The dispatcher owns continuation.
        status = "running"
        result.update(
            execution_state="running",
            exit_status="continuation_pending",
            resume_required=True,
            reconciliation_required=False,
            output="已核对原业务回执，正在继续完成和核验原任务。",
            error="",
        )
    result["artifacts"] = [artifact.to_dict() for artifact in run.artifacts]
    result.update(failure_diagnostics(run, result))
    fingerprint = canonical_digest(
        {
            "goal": run.metadata.get("runtime_goal_digest"),
            "generation": metadata.get("generation"),
            "status": status,
            "result": {key: value for key, value in result.items() if key != "run_events"},
        }
    )
    if run.metadata.get("runtime_receipt_projection") == fingerprint:
        return None
    projected = copy.deepcopy(run)
    project_child_calls(projected, rows)
    projected.status = status
    projected.error = str(result.get("error") or "")
    projected.final_output["xiaox_result"] = result
    projected.metadata["runtime_receipt_projection"] = fingerprint
    if verified_child_recovery:
        projected.metadata.pop("non_retryable", None)
        projected.metadata.pop("recovery", None)
        projected.add_event(
            "runtime.reconciliation.verified",
            "原子任务已由独立回执核实，无需重放写入",
            {"child_run_ids": sorted({str(row["child_run_id"]) for row in rows})},
        )
    if result.get("reconciliation_required"):
        projected.metadata.update(
            non_retryable=True, recovery={"state": "manual_reconciliation_required"}
        )
    projected.add_event(
        "runtime.receipts.refreshed",
        "已核对原业务任务回执",
        {
            "execution_state": result["execution_state"],
            "business_completed": result["business_completed"],
        },
    )
    return projected


def refresh_xiaox_receipts(
    run: AgentRun, *, repository: SQLAlchemyAgentRunRepository | None = None
) -> AgentRun:
    """Call after owner/tenant/Mod authorization; never start any runtime or tool."""
    resolved = repository or get_agent_run_repository()
    queue = get_task_execution_repository()
    if not isinstance(resolved, SQLAlchemyAgentRunRepository) or not isinstance(
        queue, SQLAlchemyTaskExecutionRepository
    ):
        return run
    repository = resolved
    current = repository.get(run.run_id)
    if current is None:
        return current or run
    execution = queue.get(run.run_id)
    if execution is not None and (
        execution.state
        not in {"waiting_approval", "waiting_input", "waiting_auth", "paused", "blocked", "unknown"}
        or execution.lease_owner
        or execution.lease_expires_at
    ):
        return current
    store = XiaoxBindingStore(repository)
    current = reconcile_model_receipts(store, current)
    if not projection_allowed(current):
        return current
    try:
        store.receipt_snapshot(current.run_id)
        current = store.get(current.run_id).run
        return queue.reconcile_xiaox_receipts(repository, current) or current
    except XiaoxBindingError:
        # Invalid/foreign evidence cannot promote the task. Keep the original
        # durable state available for inspection, without model or tool retries.
        return repository.get(run.run_id) or current


def resume_ready_xiaox_runs(
    *,
    repository: AgentRunRepository,
    stopped: Callable[[], bool] = lambda: False,
    limit: int = 50,
    cursor: dict[str, str] | None = None,
) -> int:
    """Queue original threads after approval/readback, independently of HTTP GETs.

    The existing queue transaction fences owner, control, prior request, lease
    and unresolved effects. Its worker rechecks the fresh child evidence before
    starting Xiaox; neither this scan nor a result read executes business tools.
    """
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.queued_runtime import enqueue_resume, stage_queued_request
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    from sqlalchemy import and_, or_

    with repository.transaction(read_only=True) as db:
        query = db.query(AgentRunRecord).filter(
            AgentRunRecord.intent == "xiaox.runtime",
            AgentRunRecord.status.in_(("waiting_user", "running", "unknown", "blocked")),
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
            .limit(max(0, min(limit, 200)))
            .all()
        )
        candidates = [
            (repository._record_to_run(record), record.updated_at, record.run_id)
            for record in records
        ]
    if not candidates and cursor is not None:
        cursor.clear()
    count = 0
    store = XiaoxBindingStore(repository)
    scan_deadline = time.monotonic() + 6.0
    for candidate, updated_at, candidate_id in candidates:
        if stopped() or time.monotonic() >= scan_deadline:
            break
        # A scheduling hint only: restart may safely scan from the beginning.
        # Old waiting-input/approval rows must not starve later ready parents.
        if cursor is not None:
            cursor.update(updated_at=updated_at, run_id=candidate_id)
        if candidate is None:
            continue
        try:
            current = refresh_xiaox_receipts(candidate, repository=repository)
            binding = store.get(current.run_id)
            metadata = binding.metadata
            if not projection_allowed(current) or metadata.get("waiting_input"):
                continue
            rows = store.receipt_snapshot(current.run_id)
            binding = store.get(current.run_id)
            if not _continuation_ready(binding.run, rows) or resume_error(store, binding, rows):
                continue
            key = "receipt_" + canonical_digest(
                {"goal": binding.run.metadata.get("runtime_goal_digest"), "receipts": rows}
            )
            if key in (binding.run.metadata.get("runtime_requests") or {}):
                continue

            def enqueue(parent: AgentRun, current_metadata: dict[str, Any]) -> None:
                if len(parent.metadata.get("runtime_requests") or {}) >= 256:
                    raise XiaoxBindingError("request_limit", "原任务续跑次数已达到上限")
                if current_metadata.get("waiting_input"):
                    raise XiaoxBindingError("binding_conflict", "原任务仍等待用户补充")
                parent.metadata.setdefault("runtime_requests", {})[key] = {
                    "digest": canonical_digest(rows),
                    "state": "admitted",
                    "created_at": utc_now_iso(),
                    "source": "verified_child_receipts",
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
            count += 1
        except XiaoxBindingError:
            continue  # A concurrent control, changed owner or unknown effect wins.
        except RECOVERABLE_ERRORS:
            logger.warning("原 Xiaox 任务续跑尚待核对", exc_info=True)
    return count
