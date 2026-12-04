"""Reconcile stopped parents from their original model and business receipts."""

from __future__ import annotations

import copy
import logging
import math
import re
import time
from collections.abc import Callable
from typing import Any, NoReturn, cast

from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, RunStatus
from app.application.agent_orchestrator.run_repository import (
    get_agent_run_repository,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_repository import (
    get_task_execution_repository,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.trace_payloads import runtime_model_observation
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    base_runtime_result,
    classification_metadata,
    classify_runtime_result,
    model_unsettled,
    receipt_settled_failure,
    receipt_state,
    receipt_verified,
    runtime_failure_diagnostics,
)
from app.infrastructure.llm.response_completion import strict_json_loads
from app.infrastructure.xiaox.binding import (
    _KEY,
    XiaoxBinding,
    XiaoxBindingError,
    XiaoxBindingStore,
    _identity,
    prepare_xiaox_resume,
)
from app.infrastructure.xiaox.receipts import project_child_calls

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
            payload = strict_json_loads(raw)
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
    previous = run.final_output.get("xiaox_result") or {}
    if (
        run.status == "blocked"
        and previous.get("execution_state") == "blocked"
        and previous.get("retryable") is False
        and previous.get("business_receipts") == rows
    ):
        # Reading unchanged receipts cannot replace a finalized budget/progress
        # stop with the SDK's coarser status or discard its terminal diagnostics.
        return None
    result = base_runtime_result(run.run_id)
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
    result.update(runtime_failure_diagnostics(run, result))
    result.update(runtime_model_observation(run))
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
    from app.application.agent_orchestrator.trace_observation import (
        ENVELOPE_KEY,
        OBSERVATION_PROTOCOL,
    )

    boundary = len(previous.events)
    identities = [event.event_id for event in run.events]
    if (
        len(run.events) <= boundary
        or any(not isinstance(identity, str) or not identity for identity in identities)
        or len(set(identities)) != len(identities)
        or any(
            event.to_dict() != original.to_dict()
            for event, original in zip(run.events[:boundary], previous.events)
        )
    ):
        return False
    for index in range(boundary, len(run.events)):
        data = run.events[index].data
        envelope = data.get(ENVELOPE_KEY) if isinstance(data, dict) else None
        if (
            not isinstance(envelope, dict)
            or envelope.get("protocol") != OBSERVATION_PROTOCOL
            or type(envelope.get("sequence")) is not int
            or envelope["sequence"] != index + 1
            or envelope.get("previous_event_id") != (identities[index - 1] if index else "")
        ):
            return False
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
        tail = copy.deepcopy(snapshot["events"][boundary:])
        # Only unpublished IDs vary between independent projection attempts.
        # Keep historical references as strings and use integers for this suffix.
        generated = {event["event_id"]: index for index, event in enumerate(tail)}
        for event in tail:
            event["event_id"] = generated[event["event_id"]]
            event.pop("created_at")
            envelope = event["data"][ENVELOPE_KEY]
            predecessor = envelope["previous_event_id"]
            if predecessor in generated:
                envelope["previous_event_id"] = generated[predecessor]
        snapshot["events"] = snapshot["events"][:boundary] + tail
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

    scope = previous.user_id, tenant_id_of_run(previous), mod_id_of_run(previous)
    children = {}

    def locked_child(run_id, parent_id, version, call=None):
        record = db.get(AgentRunRecord, run_id)
        observed = SQLAlchemyAgentRunRepository._record_to_run(record) if record else None
        if (
            observed is None
            or observed.updated_at != version
            or (observed.user_id, tenant_id_of_run(observed), mod_id_of_run(observed)) != scope
            or (observed.metadata.get("runtime_context") or {}).get("parent_run_id") != parent_id
            or requires_retry_reconciliation(observed)
        ):
            reject()
        no_effect = failed_execution_receipt(observed) if call is not None else None
        proven = no_effect is not None and call["receipt"].get("execution") == no_effect
        execution = _closed_execution(
            db, observed, AGENT_TERMINAL_STATES | {"blocked"}, reject, no_effect=proven
        )
        record = (
            db.query(AgentRunRecord)
            .filter_by(run_id=run_id)
            .populate_existing()
            .with_for_update(skip_locked=True)
            .one_or_none()
        )
        child = SQLAlchemyAgentRunRepository._record_to_run(record) if record is not None else None
        if child is None or child.to_dict() != observed.to_dict():
            reject()
        if call is not None and child.status in {"failed", "blocked"}:
            if not (proven and receipt_state(call) == "failed") and safe_continuation_error(child):
                reject()
            if proven:
                _settle_original_no_effects(db, child, execution, reject)
        return child

    for call in calls.values():
        if (
            not isinstance(call, dict)
            or call.get("reservation_state") != "settled"
            or call.get("reservation_units") != 0
            or receipt_state(call)
            not in {"completed", "failed", "cancelled", "rejected", "blocked"}
            or not (child_id := call.get("child_run_id"))
        ):
            reject()
        children[child_id] = locked_child(
            child_id, previous.run_id, (call.get("receipt") or {}).get("child_updated_at"), call
        )

    # Re-derive each receipt from the entire original read set under queue/run locks.
    binding = XiaoxBinding(previous)
    for call in calls.values():
        receipt = call["receipt"]
        sources = {
            row["run_id"]: row for row in (receipt.get("result_manifest") or {}).get("sources", [])
        }
        for run_id in sorted(sources.keys() - children.keys()):
            source = sources[run_id]
            if run_id == previous.run_id:
                reject()
            children[run_id] = locked_child(run_id, source["parent_run_id"], source["version"])
        reader: Any = SimpleNamespace(
            repository=SimpleNamespace(get=children.get),
            _validate_goal=XiaoxBindingStore._validate_goal,
        )
        if read_call_receipt(reader, binding, call) != receipt:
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


from app.infrastructure.xiaox.policy import resume_ready_xiaox_runs  # noqa: F401
