"""Reconcile a stopped runtime parent from original model and business receipts."""

from __future__ import annotations

import copy
import json
import logging
import math
import re
import time
from collections.abc import Callable
from typing import Any, NoReturn, cast

from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, RunStatus
from app.application.agent_orchestrator.run_repository import (
    AgentRunRepository,
    get_agent_run_repository,
)
from app.application.agent_orchestrator.run_sql_repository import (
    SQLAlchemyAgentRunRepository,
)
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    base_runtime_result,
    classification_metadata,
    classify_runtime_result,
    failure_diagnostics,
    model_unsettled,
    receipt_artifact_failure,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
)
from app.infrastructure.xiaox.binding import (
    _KEY,
    XiaoxBinding,
    XiaoxBindingError,
    XiaoxBindingStore,
    _identity,
    prepare_xiaox_resume,
)
from app.infrastructure.xiaox.receipts import project_child_calls, resume_error

logger = logging.getLogger(__name__)

MODEL_RECEIPT_SOURCE = "verified_model_receipt"


def missing_model_read_evidence(run: AgentRun) -> tuple[str, dict[str, str]] | None:
    """Freeze only verified Excel read receipts when the original model result cannot be recovered."""
    metadata = run.metadata.get("xiaox_runtime") or {}
    if (
        run.status != "paused"
        or metadata.get("coordinator_active")
        or metadata.get("revoked") is not True
        or metadata.get("waiting_input")
        or metadata.get("receipt_only_analysis")
    ):
        return None
    unsettled = [
        (key, call)
        for key, call in (metadata.get("model_requests") or {}).items()
        if call.get("state") in {"reserved", "unknown"}
    ]
    if len(unsettled) != 1:
        return None
    key, call = unsettled[0]
    if (
        call.get("gateway_kind") != "market"
        or call.get("purpose") != "execution"
        or call.get("gateway_receipt_state") != "receipt_missing"
    ):
        return None
    reads = {}
    scopes = set()
    for call_id, row in (metadata.get("calls") or {}).items():
        params = row.get("params") or {}
        if row.get("read_only") is not True or row.get("tool_id") != "excel_analysis":
            return None
        scope = (params.get("file_path"), params.get("sheet_name"))
        if not all(isinstance(part, str) and part for part in scope):
            return None
        scopes.add(scope)
        if row.get("action") == "read" and receipt_verified(row):
            reads[call_id] = canonical_digest(row["receipt"])
        elif row.get("action") not in {
            "query",
            "aggregate",
            "statistics",
        } or not receipt_settled_failure(row):
            return None
    return (key, reads) if reads and len(scopes) == 1 else None


def frozen_analysis_receipts(metadata: dict[str, Any]) -> dict[str, Any]:
    selected = metadata["receipt_only_analysis"]["reads"]
    calls = metadata.get("calls") or {}
    result = {}
    for key, digest in selected.items():
        row = calls.get(key) or {}
        if not receipt_verified(row) or canonical_digest(row["receipt"]) != digest:
            raise XiaoxBindingError("evidence_mismatch", "原读取回执已变化，不能继续分析")
        result[key] = {"params": row["params"], "receipt": row["receipt"]}
    return result


def evidence_analysis_setup_failed(run: AgentRun) -> bool:
    metadata = run.metadata.get("xiaox_runtime") or {}
    return (
        run.status == "failed"
        and run.metadata.get("runtime_failure_kind") == "xiaox_resume_required"
        and not requires_retry_reconciliation(run)
        and bool(metadata.get("receipt_only_analysis"))
        and metadata.get("revoked") is True
        and metadata.get("dispatch_phase") == "preparing"
        and not metadata.get("thread_id")
        and not model_unsettled(metadata)
    )


def interrupted_pause_split(run: AgentRun) -> bool:
    """Recognize the old resume half-write that startup marked as interrupted."""
    metadata = run.metadata.get("xiaox_runtime") or {}
    pending = run.metadata.get("_xiaox_queued_request") or {}
    return (
        run.status == "failed"
        and not requires_retry_reconciliation(run)
        and any(event.event_type == "run.interrupted" for event in run.events)
        and (run.metadata.get("control") or {}).get("state") == "running"
        and pending.get("state") == "queued"
        and metadata.get("close_reason") == "paused"
        and metadata.get("revoked") is True
        and not metadata.get("coordinator_active")
        and not model_unsettled(metadata)
        and all(receipt_state(row) != "unknown" for row in (metadata.get("calls") or {}).values())
    )


def model_receipt_recovery(run: AgentRun) -> tuple[str, str] | None:
    """Authorize only the model-only uncertainty on a stopped original turn."""
    from app.application.agent_runtime.verification_budget import JOB_KEY
    from app.domain.task_lifecycle.react_progress import CONTROL_KEY, admit_turn

    metadata = run.metadata.get("xiaox_runtime") or {}
    result = run.final_output.get("xiaox_result") or {}
    if (
        run.status != "blocked"
        or run.metadata.get("runtime_type") != "xiaox"
        or not run.metadata.get("runtime_goal_digest")
        or result.get("exit_status") != "unknown"
        or result.get("reconciliation_required") is not True
        or run.metadata.get("recovery") != {"state": "manual_reconciliation_required"}
        or run.metadata.get("stream_interruption")
        or (run.metadata.get(JOB_KEY) or {}).get("state") in {"pending", "running", "blocked"}
        or metadata.get("coordinator_active")
        or metadata.get("revoked") is not True
        or metadata.get("close_reason") != "reconciliation_required"
        or metadata.get("waiting_input")
        or not metadata.get("thread_id")
        or model_unsettled(metadata)
        or (run.metadata.get("_xiaox_queued_request") or {}).get("state") == "queued"
        or any(
            call.get("read_only") is not True or call.get("state") != "completed"
            for call in (metadata.get("calls") or {}).values()
        )
    ):
        return None
    latest = list((metadata.get("model_requests") or {}).items())
    if not latest or not metadata.get(CONTROL_KEY):
        return None
    request_id, call = max(latest, key=lambda item: item[1].get("started_at") or 0)
    terminal = call.get("reconciled_response") or {}
    if (
        call.get("purpose") != "execution"
        or call.get("gateway_kind") != "market"
        or call.get("state") != "completed"
        or call.get("model_identity_verified") is not True
        or call.get("gateway_attempts_verified") is not True
        or (call.get("diagnostic") or {}).get("outcome") != "unknown"
        or terminal.get("status") != "completed"
        or (terminal.get("xcagi") or {}).get("client_request_id") != request_id
    ):
        return None
    try:
        admit_turn({CONTROL_KEY: dict(metadata[CONTROL_KEY])})
    except ValueError:
        return None
    digest = canonical_digest(terminal)
    key = "model_receipt_" + canonical_digest([run.run_id, request_id, digest])
    return (key, request_id) if key not in (run.metadata.get("runtime_requests") or {}) else None


def resumed_model_output(run: AgentRun) -> dict[str, Any] | None:
    pending = run.metadata.get("_xiaox_queued_request") or {}
    key = pending.get("request_key")
    request = (run.metadata.get("runtime_requests") or {}).get(key) or {}
    if pending.get("state") != "queued" or request.get("source") != MODEL_RECEIPT_SOURCE:
        return None
    model_id = request.get("model_request_id")
    metadata = run.metadata["xiaox_runtime"]
    call = (metadata.get("model_requests") or {}).get(model_id) or {}
    terminal = call.get("reconciled_response")
    if (
        call.get("state") != "completed"
        or model_unsettled(metadata)
        or not isinstance(terminal, dict)
        or key
        != "model_receipt_" + canonical_digest([run.run_id, model_id, canonical_digest(terminal)])
    ):
        raise XiaoxBindingError("evidence_mismatch", "原模型恢复回执与队列不一致")
    return {
        "model_request_id": model_id,
        "output": [
            item
            for item in terminal.get("output", [])
            if item.get("type") in {"message", "function_call"}
        ],
    }


def reconcile_model_receipts(store: XiaoxBindingStore, run: AgentRun) -> AgentRun:
    """Recover accounting only; a late tool proposal never executes from this read."""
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
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    reconciliation_errors = RECOVERABLE_ERRORS + (ModelReservationError,)

    metadata = run.metadata.get("xiaox_runtime") or {}
    if metadata.get("coordinator_active") or not model_unsettled(metadata):
        return run
    for key, call in (metadata.get("model_requests") or {}).items():
        if (
            call.get("state") not in {"unknown", "reserved"}
            or call.get("gateway_kind") != "market"
            or call.get("reconciliation_after", 0) > time.time()
            or re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key) is None
        ):
            continue
        scope = call.get("receipt_scope")
        config = metadata.get("runtime_config") or {}
        if (
            scope is None
            and call.get("route_identity") == config.get("route_identity")
            and call.get("model") == config.get("model")
        ):
            scope = {
                name: config.get(name) for name in PlatformModelReceiptScope.__dataclass_fields__
            }
        if not isinstance(scope, dict) or any(
            not isinstance(scope.get(name), str) or not scope[name]
            for name in PlatformModelReceiptScope.__dataclass_fields__
        ):
            continue  # Legacy requests without exact billing identity stay unknown.
        expected = PlatformModelReceiptScope(
            **{name: scope[name] for name in PlatformModelReceiptScope.__dataclass_fields__}
        )
        try:
            connection = _account_connection(run.user_id)
            if not connection.auth_token:
                continue
            store.update(
                run.run_id,
                lambda _run, current: current["model_requests"][key].update(
                    reconciliation_after=time.time() + 30
                ),
            )
            with httpx.Client(
                timeout=min(connection.timeout, 3.0),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream(
                    "GET",
                    connection.platform_url.rstrip("/") + "/api/llm/chat/requests/" + key,
                    headers=connection.headers(),
                ) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 16_777_216:
                            raise ValueError("Original model receipt exceeds its byte limit")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("client_request_id") != key:
                continue
            gateway_state = payload.get("state")
            if gateway_state != "completed":
                if gateway_state in (
                    "processing",
                    "settling",
                    "failed",
                    "not_found",
                    "receipt_missing",
                ):

                    def record_pending(parent: AgentRun, current: dict[str, Any]) -> None:
                        pending = (current.get("model_requests") or {}).get(key) or {}
                        if (
                            pending.get("state") in {"reserved", "unknown"}
                            and pending.get("gateway_receipt_state") != gateway_state
                        ):
                            pending["gateway_receipt_state"] = gateway_state
                            parent.add_event(
                                "runtime.model.receipt_pending",
                                "原模型请求的终态回执已确认缺失"
                                if gateway_state == "receipt_missing"
                                else "原模型请求尚未取得可核验终态",
                                {"model_request_id": key, "gateway_state": gateway_state},
                            )

                    store.update(run.run_id, record_pending)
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
                    )
                continue
            terminal = payload.get("response")
            if not isinstance(terminal, dict):
                continue
            if terminal.get("model") != expected.response_model or terminal.get("status") not in {
                "completed",
                "failed",
                "incomplete",
            }:
                continue
            headers = httpx.Headers(payload.get("headers") or {})
            if headers.get_list("x-xcmax-upstream-attempts") != ["1"] or headers.get_list(
                "x-xcmax-upstream-fallbacks"
            ) != ["0"]:
                continue
            _validate_model_output(terminal)
            usage = response_usage(terminal)
            if usage is None:
                continue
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
                verification_response=terminal if call.get("purpose") == "verification" else None,
            )
        except reconciliation_errors:
            logger.warning("原模型请求回执尚未核对；保留未知状态，不重发", exc_info=False)
    return store.get(run.run_id).run


def projection_allowed(run: AgentRun) -> bool:
    from app.application.agent_runtime.verification_budget import JOB_KEY

    metadata = run.metadata.get("xiaox_runtime") or {}
    queued = run.metadata.get("_xiaox_queued_request") or {}
    verification = run.metadata.get(JOB_KEY) or {}
    return bool(
        run.metadata.get("runtime_type") == "xiaox"
        and run.status in {"waiting_user", "running", "blocked", "unknown"}
        # A receipt refresh cannot reopen a terminal verification budget or
        # change the final reason recorded by the coordinator.
        and not (run.status == "blocked" and verification.get("state") == "blocked")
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
        or (
            receipt_state(prior[str(row["call_id"])]) == "unknown" and receipt_artifact_failure(row)
        )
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
    if (
        result.get("exit_status") in {"goal_verification_required", "partial"}
        or (
            (verified_child_recovery or previous.get("exit_status") == "continuation_pending")
            and result.get("exit_status") == "failed"
            and any(receipt_artifact_failure(row) for row in rows)
        )
    ) and _continuation_ready(run, rows):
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


def valid_receipt_projection_update(
    run: AgentRun, previous: AgentRun, *, verified_child_recovery: bool = False
) -> bool:
    """Match the exact projection of frozen receipts, never a requested status.

    The caller must also lock and re-read the original child and queue rows in
    its SQL transaction. Ordinary saves cannot enable this reconciliation seam.
    """
    calls = (previous.metadata.get("xiaox_runtime") or {}).get("calls")
    if not isinstance(calls, dict) or any(not isinstance(call, dict) for call in calls.values()):
        return False
    expected = project_receipt_state(
        copy.deepcopy(previous),
        [{"call_id": call_id, **call} for call_id, call in calls.items()],
        verified_child_recovery=verified_child_recovery,
    )
    if expected is None:
        return False

    def evidence(value: AgentRun) -> dict[str, Any]:
        snapshot = value.to_dict()
        snapshot.pop("updated_at")
        snapshot["events"] = [
            event
            if index < len(previous.events)
            else {key: item for key, item in event.items() if key not in {"event_id", "created_at"}}
            for index, event in enumerate(snapshot["events"])
        ]
        return snapshot

    return evidence(run) == evidence(expected)


def _closed_execution(
    db: Any,
    owner: AgentRun,
    states: set[str] | frozenset[str],
    reject: Callable[[], NoReturn],
    *,
    no_effect: bool = False,
) -> Any:
    from app.application.agent_orchestrator.task_execution_models import _task_id_of
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.control import SessionBook

    # Workers lock queue then run. Never wait for their queue while holding
    # the parent run; a busy row is denied, not mistaken for a missing row.
    execution = (
        db.query(AgentTaskExecutionRecord)
        .filter_by(run_id=owner.run_id)
        .with_for_update(skip_locked=True)
        .one_or_none()
    )
    if execution is None:
        if db.query(AgentTaskExecutionRecord.run_id).filter_by(run_id=owner.run_id).first():
            reject()
    elif (
        (execution.task_id, execution.user_id, execution.tenant_id)
        != (_task_id_of(owner), owner.user_id, tenant_id_of_run(owner))
        or (
            execution.state not in states
            and not (
                no_effect
                and execution.state == "unknown"
                and execution.last_error_code == "needs_verification"
            )
        )
        or execution.lease_owner
        or execution.lease_expires_at
        or (execution.last_error_code == "needs_verification" and not no_effect)
    ):
        reject()
    if SessionBook(db).get("agent", tenant_id_of_run(owner), owner.run_id).get("effects") and not (
        no_effect and execution is not None
    ):
        reject()
    return execution


def _settle_original_no_effects(
    db: Any, child: AgentRun, execution: Any, reject: Callable[[], NoReturn]
) -> None:
    """Settle original refusals under the already held child queue and run locks."""
    from app.application.agent_orchestrator.plan_revision import replacement_effects_safe
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.domain.task_lifecycle.control import SessionBook, remember
    from app.domain.task_lifecycle.results import execution_result_proven_not_executed

    book, tenant = SessionBook(db), tenant_id_of_run(child)
    body = book.get("agent", tenant, child.run_id)
    effects = set(body.get("effects") or [])
    if not effects:
        if execution is not None and execution.last_error_code == "needs_verification":
            reject()
        return
    proven = set()
    for step in child.steps:
        if step.step_id not in effects:
            continue
        calls = [call for call in child.tool_calls if call.step_id == step.step_id]
        if (
            calls
            and replacement_effects_safe(child, step)
            and all(
                call.status == "failed" and execution_result_proven_not_executed(call.output)
                for call in calls
            )
        ):
            proven.add(step.step_id)
    if execution is None or effects != proven:
        reject()
    now = utc_now_iso()
    target = "failed" if execution.state == "unknown" else execution.state
    remember(
        body,
        at=now,
        source=execution.state,
        target=target,
        code="original_not_executed",
        actor="xiaox_receipt_reconciliation",
    )
    body["effects"] = []
    book.put("agent", tenant, child.run_id, body)
    execution.state = target
    execution.last_error_code = "original_not_executed"
    execution.updated_at = now


def _validate_settled_child_receipts(
    db: Any,
    previous: AgentRun,
    calls: dict[str, Any],
    reject: Callable[[], NoReturn],
) -> None:
    """Read original receipts under the child queue and run fences."""
    from types import SimpleNamespace

    from app.application.agent_orchestrator.run_lifecycle import safe_continuation_error
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.receipts import failed_execution_receipt, read_call_receipt

    children = {}
    for call in calls.values():
        if (
            not isinstance(call, dict)
            or call.get("reservation_state") != "settled"
            or call.get("reservation_units") != 0
            or receipt_state(call)
            not in {"completed", "failed", "cancelled", "rejected", "blocked"}
            or not call.get("child_run_id")
        ):
            reject()
        child_id = call["child_run_id"]
        # Read identity first, then lock child queue before its run, matching
        # the existing child worker's lock order.
        record = db.get(AgentRunRecord, child_id)
        observed = SQLAlchemyAgentRunRepository._record_to_run(record) if record else None
        if observed is None:
            reject()
        no_effect = failed_execution_receipt(observed)
        proven_no_effect = (
            no_effect is not None and call.get("receipt", {}).get("execution") == no_effect
        )
        execution = _closed_execution(
            db,
            observed,
            AGENT_TERMINAL_STATES | {"blocked"},
            reject,
            no_effect=proven_no_effect,
        )
        record = (
            db.query(AgentRunRecord)
            .filter_by(run_id=child_id)
            .populate_existing()
            .with_for_update(skip_locked=True)
            .one_or_none()
        )
        child = SQLAlchemyAgentRunRepository._record_to_run(record) if record is not None else None
        if (
            child is None
            or child.to_dict() != observed.to_dict()
            or child.user_id != previous.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(previous)
            or mod_id_of_run(child) != mod_id_of_run(previous)
            or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != previous.run_id
            or (call.get("receipt") or {}).get("child_updated_at") != child.updated_at
            or requires_retry_reconciliation(child)
        ):
            reject()
        if child.status in {"failed", "blocked"}:
            no_effect = failed_execution_receipt(child)
            if not (
                no_effect is not None
                and receipt_state(call) == "failed"
                and call["receipt"].get("execution") == no_effect
            ) and safe_continuation_error(child):
                reject()
            if proven_no_effect:
                _settle_original_no_effects(db, child, execution, reject)
        children[child_id] = child
    # The receipt reader sees only the child snapshots locked in this transaction.
    reader: Any = SimpleNamespace(
        repository=SimpleNamespace(get=children.get),
        _validate_goal=XiaoxBindingStore._validate_goal,
    )
    binding = XiaoxBinding(previous)
    if any(read_call_receipt(reader, binding, call) != call["receipt"] for call in calls.values()):
        reject()


def validate_failed_retry_update(db: Any, run: AgentRun, previous: AgentRun) -> None:
    """Prove one closed Xiaox failure can resume, under the original SQL run fence."""
    from app.application.agent_orchestrator.task_execution_models import _task_id_of
    from app.db.models.agent import AgentTaskCommandRecord
    from app.domain.task_lifecycle.adapters import LegacyTransitionError

    def reject() -> NoReturn:
        raise LegacyTransitionError("原 Xiaox 失败任务未满足安全续跑核验")

    metadata = previous.metadata.get(_KEY)
    if (
        previous.status != "failed"
        or run.status != "queued"
        or previous.metadata.get("runtime_type") != "xiaox"
        or not isinstance(metadata, dict)
        or type(metadata.get("version")) is not int
        or metadata["version"] != 1
        or type(metadata.get("generation")) is not int
        or metadata["generation"] < 1
        or metadata.get("identity_digest") != _identity(previous)
        or metadata.get("revoked") is not True
        or metadata.get("coordinator_active") is not False
        or metadata.get("token_hashes") != {}
        or not metadata.get("closed_at")
        or requires_retry_reconciliation(previous)
        or not isinstance(metadata.get("model_requests", {}), dict)
        or model_unsettled(metadata)
        or previous.metadata.get("reserved_cost_units", 0) != 0
    ):
        reject()
    try:
        goal = XiaoxBindingStore._validate_goal(previous, metadata)
    except XiaoxBindingError as exc:
        raise LegacyTransitionError("原 Xiaox 目标合同不能核验") from exc
    if (
        not goal
        or metadata.get("goal_digest") != goal
        or previous.metadata.get("runtime_goal_digest") != goal
    ):
        reject()
    models = metadata.get("model_requests", {})
    calls = metadata.get("calls")
    if (
        not isinstance(models, dict)
        or any(
            not isinstance(row, dict) or row.get("state") not in {"completed", "failed"}
            for row in models.values()
        )
        or not isinstance(calls, dict)
    ):
        reject()
    command = (
        db.query(AgentTaskCommandRecord)
        .filter_by(run_id=previous.run_id)
        .order_by(
            AgentTaskCommandRecord.created_at.desc(), AgentTaskCommandRecord.command_id.desc()
        )
        .with_for_update()
        .first()
    )
    control = run.metadata.get("control") or {}
    if (
        command is None
        or not isinstance(control, dict)
        or command.action != "resume"
        or command.status != "requested"
        or command.task_id != _task_id_of(previous)
        or command.requested_by != previous.user_id
        or control.get("command_id") != command.command_id
        or control.get("requested_by") != command.requested_by
    ):
        reject()
    expected = copy.deepcopy(previous)
    prepare_xiaox_resume(expected, requested_by=command.requested_by, command_id=command.command_id)
    if (
        len(run.events) != len(expected.events)
        or not run.events[-1].event_id
        or run.events[-1].event_id in {event.event_id for event in previous.events}
    ):
        reject()
    expected.events[-1].event_id = run.events[-1].event_id
    expected.events[-1].created_at = run.events[-1].created_at
    expected.updated_at = run.updated_at
    if run.to_dict() != expected.to_dict():
        reject()
    if _closed_execution(db, previous, {"failed"}, reject) is None and previous.metadata.get(
        "_xiaox_queued_request"
    ):
        reject()
    try:
        _validate_settled_child_receipts(db, previous, calls, reject)
    except XiaoxBindingError as exc:
        raise LegacyTransitionError("原 Xiaox 子任务回执不能核验") from exc


def _synchronous_continuation_calls(run: AgentRun) -> dict[str, Any]:
    """Prove a closed direct binding's original projection, without writing it."""
    metadata = run.metadata.get(_KEY)
    requests = run.metadata.get("runtime_requests")
    if (
        run.status != "running"
        or run.intent != "xiaox.runtime"
        or run.metadata.get("runtime_type") != "xiaox"
        or not isinstance(metadata, dict)
        or type(metadata.get("version")) is not int
        or metadata["version"] != 1
        or type(metadata.get("generation")) is not int
        or metadata["generation"] < 1
        or metadata.get("identity_digest") != _identity(run)
        or metadata.get("revoked") is not True
        or metadata.get("coordinator_active") is not False
        or metadata.get("token_hashes") != {}
        or not metadata.get("closed_at")
        or metadata.get("waiting_input")
        or "active_started_at" in metadata
        or "_xiaox_queued_request" in run.metadata
        or requires_retry_reconciliation(run)
        or run.metadata.get("reserved_cost_units", 0) != 0
        or not isinstance(requests, dict)
    ):
        raise XiaoxBindingError("binding_conflict", "原同步运行尚未安全关闭，不能首次入队")
    models = metadata.get("model_requests", {})
    calls = metadata.get("calls")
    if (
        not isinstance(models, dict)
        or any(
            not isinstance(row, dict) or row.get("state") not in {"completed", "failed"}
            for row in models.values()
        )
        or model_unsettled(metadata)
        or any(
            not isinstance(row, dict)
            or row.get("state") != "returned"
            or not isinstance(result := row.get("result"), dict)
            or result.get("execution_state") == "unknown"
            or result.get("reconciliation_required")
            for row in requests.values()
        )
        or not isinstance(calls, dict)
        or not calls
        or any(
            not isinstance(call, dict)
            or call.get("reservation_state") != "settled"
            or call.get("reservation_units") != 0
            for call in calls.values()
        )
    ):
        raise XiaoxBindingError("reconciliation_required", "原同步请求或调用尚未结清")
    config = metadata.get("runtime_config") or {}
    spent = metadata.get("active_seconds", 0)
    reserved = metadata.get("active_reserved_seconds", 0)
    if type(reserved) not in (int, float) or not math.isfinite(reserved) or reserved < 0:
        raise XiaoxBindingError("runtime_budget_exhausted", "原任务未知活动占额无效")
    limit = config.get("max_active_seconds") if isinstance(config, dict) else None
    maximum_calls = config.get("max_model_calls") if isinstance(config, dict) else None
    if (
        type(spent) not in {int, float}
        or not math.isfinite(spent)
        or spent < 0
        or not isinstance(limit, (int, float))
        or isinstance(limit, bool)
        or not math.isfinite(limit)
        or not 0 < limit <= 3570
        or spent + reserved >= limit
        or type(maximum_calls) is not int
        or not 0 < maximum_calls <= 1000
        or len(models) >= maximum_calls
    ):
        raise XiaoxBindingError("runtime_budget_exhausted", "原同步运行预算无效或已耗尽")
    goal = XiaoxBindingStore._validate_goal(run, metadata)
    rows = [{"call_id": call_id, **call} for call_id, call in calls.items()]
    if (
        not goal
        or metadata.get("goal_digest") != goal
        or run.metadata.get("runtime_goal_digest") != goal
        or not _continuation_ready(run, rows)
    ):
        raise XiaoxBindingError("binding_conflict", "原同步目标或业务回执尚不满足续跑条件")
    # A repeated projection normally returns None. Remove only the cached
    # fingerprint on a copy, then require the original result and digest again.
    observed = copy.deepcopy(run)
    fingerprint = observed.metadata.pop("runtime_receipt_projection", None)
    projected = project_receipt_state(observed, rows)
    if (
        projected is None
        or projected.status != "running"
        or projected.final_output["xiaox_result"].get("exit_status") != "continuation_pending"
        or projected.final_output["xiaox_result"] != run.final_output.get("xiaox_result")
        or projected.metadata.get("runtime_receipt_projection") != fingerprint
    ):
        raise XiaoxBindingError("binding_conflict", "原同步业务回执投影已变化")
    return calls


def stage_continuation_checkpoint(
    db: Any, queue: SQLAlchemyTaskExecutionRepository, current: AgentRun, execution: Any
) -> bool:
    """Park a proven yielded parent; publish a first queue only in this transaction."""
    from sqlalchemy.exc import IntegrityError

    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.domain.task_lifecycle.adapters import canonical_execution_state
    from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError

    if execution is not None:
        parked = canonical_execution_state(str(execution.state))
        if parked not in {"waiting_approval", "waiting_input", "waiting_auth", "blocked"}:
            raise XiaoxBindingError("binding_conflict", "原任务缺少已让出执行权的队列回执")
        current.status = cast(RunStatus, parked)
        current.add_event(
            "runtime.queue_wait_observed",
            "已核对原后台队列的等待状态",
            {"queue_state": parked, "execution_count": execution.execution_count},
        )
        return False
    _synchronous_continuation_calls(current)
    body = SessionBook(db).get("agent", tenant_id_of_run(current), current.run_id)
    if body.get("history") != [] or body.get("effects") != [] or body.get("approval_requested_at"):
        raise XiaoxBindingError("binding_conflict", "原执行队列或业务效果记录仍需核对")
    try:
        queue.enqueue_in_session(db, current, requested_by=current.user_id, require_new=True)
    except (IntegrityError, TaskLifecycleError) as exc:
        raise XiaoxBindingError("binding_conflict", "原任务已被其它执行队列接收") from exc
    current.status = "blocked"
    current.add_event(
        "runtime.synchronous_yield_observed",
        "已核对原同步运行结束及业务回执，等待继续原任务",
        {
            "generation": current.metadata[_KEY]["generation"],
            "receipt_projection": current.metadata["runtime_receipt_projection"],
        },
    )
    return True


def validate_synchronous_continuation_receipts(
    db: Any, parent: AgentRun, *, first_admission: bool = True
) -> None:
    """Lock original children after the parent queue and before its final run CAS."""
    calls = (
        _synchronous_continuation_calls(parent)
        if first_admission
        else (parent.metadata.get(_KEY) or {}).get("calls")
    )
    if not isinstance(calls, dict) or not calls:
        raise XiaoxBindingError("reconciliation_required", "原续跑任务缺少已结清的子任务回执")

    def reject() -> NoReturn:
        raise XiaoxBindingError("reconciliation_required", "原同步子任务的执行权或回执尚未结清")

    _validate_settled_child_receipts(db, parent, calls, reject)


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
    from app.infrastructure.xiaox.queued_runtime import (
        enqueue_resume,
        stage_queued_request,
    )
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
    for candidate, updated_at, candidate_id in candidates:
        if stopped():
            break
        # A scheduling hint only: restart may safely scan from the beginning.
        # Old waiting-input/approval rows must not starve later ready parents.
        if cursor is not None:
            cursor.update(updated_at=updated_at, run_id=candidate_id)
        if candidate is None:
            continue
        if model_unsettled(candidate.metadata.get("xiaox_runtime") or {}):
            candidate = refresh_xiaox_receipts(candidate, repository=repository)
        model_receipt = model_receipt_recovery(candidate)
        if not model_receipt and not projection_allowed(candidate):
            continue
        try:
            current = refresh_xiaox_receipts(candidate, repository=repository)
            binding = store.get(current.run_id)
            metadata = binding.metadata
            if (not model_receipt and not projection_allowed(current)) or metadata.get(
                "waiting_input"
            ):
                continue
            rows = store.receipt_snapshot(current.run_id)
            binding = store.get(current.run_id)
            if (
                resume_error(store, binding, rows)
                or (not model_receipt and not _continuation_ready(binding.run, rows))
                or (model_receipt and any(not receipt_verified(row) for row in rows))
            ):
                continue
            key = (
                model_receipt[0]
                if model_receipt
                else "receipt_"
                + canonical_digest(
                    {"goal": binding.run.metadata.get("runtime_goal_digest"), "receipts": rows}
                )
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
                    "source": MODEL_RECEIPT_SOURCE if model_receipt else "verified_child_receipts",
                    **({"model_request_id": model_receipt[1]} if model_receipt else {}),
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

            if model_receipt:
                enqueue_resume(store, binding.run, enqueue, model_receipt=model_receipt)
            else:
                enqueue_resume(store, binding.run, enqueue, receipt_continuation=True)
            count += 1
        except XiaoxBindingError:
            continue  # A concurrent control, changed owner or unknown effect wins.
        except RECOVERABLE_ERRORS:
            logger.warning("原 Xiaox 任务续跑尚待核对", exc_info=True)
    return count
