"""Persisted chat delivery evidence and recovery from the existing run ledger."""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_repository import AgentRunRepository

logger = logging.getLogger(__name__)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _delivery_scope(run: AgentRun) -> dict[str, Any] | None:
    context = _mapping(run.metadata.get("runtime_context"))
    session = str(context.get("session_id") or context.get("conversation_id") or "")
    revision = context.get("_conversation_revision")
    if (
        not run.user_id
        or not session
        or type(revision) is not int
        or context.get("session_id")
        and context.get("conversation_id")
        and str(context["session_id"]) != str(context["conversation_id"])
    ):
        return None
    return {
        "user_id": run.user_id,
        "tenant_id": str(context.get("tenant_id") or ""),
        "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
        "session_id": session,
        "conversation_revision": revision,
    }


def _delivery_outcome_matches(run: AgentRun, result: dict[str, Any]) -> bool:
    from app.application.agent_runtime.gateway import public_runtime_result

    current = public_runtime_result(_mapping(run.final_output.get("xiaox_result")))
    # These views are appended after the executor outcome has been committed.
    views = {"run_events", "state_dimensions"}
    return bool(current) and {k: v for k, v in result.items() if k not in views} == {
        k: v for k, v in current.items() if k not in views
    }


def _current_delivery_request_key(run: AgentRun) -> str:
    """Use the admitted identity; legacy rows need an unambiguous current outcome."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    if "runtime_current_request_key" in run.metadata:
        key = run.metadata["runtime_current_request_key"]
        return key if isinstance(key, str) else ""
    requests = _mapping(run.metadata.get("runtime_requests"))
    worker_turns = {"queue_" + canonical_digest([run.run_id, key]) for key in requests}
    candidates = [
        key
        for key, request in requests.items()
        if isinstance(request, dict)
        and isinstance(request.get("turn_id"), str)
        and request["turn_id"] not in worker_turns
        and key == canonical_digest({"turn_id": request["turn_id"], "owner": run.user_id})
    ]
    if len(candidates) != 1:
        return ""
    key = candidates[0]
    worker_key = canonical_digest(
        {"turn_id": "queue_" + canonical_digest([run.run_id, key]), "owner": run.user_id}
    )
    if set(requests) - {key, worker_key}:
        return ""
    result = _mapping(_mapping(requests[key]).get("result"))
    return key if _delivery_outcome_matches(run, result) else ""


def queued_delivery_result(run: AgentRun, turn_id: str) -> tuple[dict[str, Any] | None, bool]:
    """Read the original returned result or its proven same-input repair."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    requests = _mapping(run.metadata.get("runtime_requests"))
    key = canonical_digest({"turn_id": turn_id, "owner": run.user_id})
    receipt = _mapping(requests.get(key))
    result = receipt.get("result")
    pending = _mapping(run.metadata.get("_xiaox_queued_request"))
    if (
        not turn_id
        or turn_id == pending.get("worker_turn_id")
        or receipt.get("turn_id") != turn_id
        or receipt.get("state") != "returned"
        or not isinstance(result, dict)
        or result.get("run_id") != run.run_id
    ):
        return None, False
    latest = _mapping(requests.get(str(pending.get("request_key") or "")))
    repaired = bool(
        run.status == "completed"
        and result.get("ok") is False
        and pending.get("request_key") != key
        and (
            "runtime_current_request_key" not in run.metadata
            or pending.get("request_key") == run.metadata["runtime_current_request_key"]
        )
        and pending.get("task") == run.message
        and pending.get("input_data") == run.metadata.get("_xiaox_input_data")
        and pending.get("answer_to_waiting_input") is False
        and latest.get("state") == "returned"
        and isinstance(latest.get("turn_id"), str)
        and pending.get("request_key")
        == canonical_digest({"turn_id": latest["turn_id"], "owner": run.user_id})
        and isinstance(latest.get("result"), dict)
        and latest["result"].get("run_id") == run.run_id
        and latest["result"].get("ok") is True
        and latest["result"].get("execution_state") == "completed"
        and latest["result"].get("output")
        == (run.final_output.get("xiaox_result") or {}).get("output")
    )
    if repaired:
        result = latest["result"]
    if (
        run.status in {"paused", "cancelled", "rejected"}
        and result.get("execution_state") != run.status
    ):
        return None, False
    return result, repaired


def _delivery_receipt_matches(
    receipt: dict[str, Any], run: AgentRun, turn_id: str, result_digest: str
) -> bool:
    return bool(
        receipt.get("run_id") == run.run_id
        and receipt.get("turn_id") == turn_id
        and receipt.get("scope") == _delivery_scope(run)
        and receipt.get("result_digest") == result_digest
    )


def _delivered_receipt(receipt: dict[str, Any]) -> bool:
    ids = receipt.get("message_ids")
    return bool(
        receipt.get("state") == "delivered"
        and isinstance(ids, list)
        and ids
        and all(type(item) is int and item > 0 for item in ids)
    )


def queued_delivery_status(run: AgentRun) -> str | None:
    """Project only an exact result's persisted chat delivery, never user read/acceptance."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    if run.metadata.get("runtime_type") != "xiaox" or _delivery_scope(run) is None:
        return None
    context = _mapping(run.metadata.get("runtime_context"))
    turn = str(context.get("turn_id") or "")
    original_result, repaired = queued_delivery_result(run, turn)
    current_key = _current_delivery_request_key(run)
    current = _mapping(_mapping(run.metadata.get("runtime_requests")).get(current_key))
    current_turn = str(current.get("turn_id") or "")
    result, _ = queued_delivery_result(run, current_turn)
    if result is None or (
        current_key != canonical_digest({"turn_id": current_turn, "owner": run.user_id})
    ):
        return None
    if not _delivery_outcome_matches(run, result):
        return "pending"
    digest = canonical_digest(result)
    receipts = _mapping(run.metadata.get("delivery_receipts"))
    states = []
    for candidate, candidate_result in ((turn, original_result), (current_turn, result)):
        if (
            candidate != current_turn
            and not repaired
            or candidate_result is None
            or canonical_digest(candidate_result) != digest
        ):
            continue
        key = canonical_digest({"turn_id": candidate, "owner": run.user_id})
        receipt = _mapping(receipts.get(key))
        if not _delivery_receipt_matches(receipt, run, candidate, digest):
            continue
        if _delivered_receipt(receipt):
            return "delivered"
        if receipt.get("state") in {"failed", "pending"}:
            states.append(receipt["state"])
    return "failed" if "failed" in states else "pending"


def prepare_chat_delivery(
    user_id: str, context: dict[str, Any], payload: dict[str, Any]
) -> tuple[AgentRunRepository, AgentRun, str, dict[str, Any]] | None:
    """Bind a synchronous transcript to its exact server-side returned result."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.agent_runtime.gateway import public_runtime_result

    if payload.get("runtime") != "xiaox" or payload.get("execution_state") == "queued":
        return None
    try:
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return None
        run = repository.get(str(payload.get("run_id") or ""))
        if run is None or run.metadata.get("runtime_type") != "xiaox":
            return None
        session = str(context.get("session_id") or context.get("conversation_id") or "")
        if _delivery_scope(run) != {
            "user_id": user_id,
            "tenant_id": str(context.get("tenant_id") or ""),
            "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
            "session_id": session,
            "conversation_revision": context.get("_conversation_revision"),
        }:
            return None
        turn = str(context.get("turn_id") or "")
        result, _ = queued_delivery_result(run, turn)
        if result is None:
            return None
        expected = runtime_chat_payload(public_runtime_result(result), conversation_id=session)
        if any(
            payload.get(key) != expected.get(key)
            for key in ("runtime", "run_id", "execution_state", "success", "response", "data")
        ):
            return None
        return repository, run, turn, result
    except RECOVERABLE_ERRORS:
        logger.warning("chat delivery result binding could not be read", exc_info=True)
        return None


def record_persisted_chat_delivery(
    attempt: tuple[AgentRunRepository, AgentRun, str, dict[str, Any]], message_ids: list[int]
) -> None:
    """Confirm the committed digest even when save_turn returns an idempotent old ID."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    _, run, turn, result = attempt
    try:
        committed = committed_queued_chat_message_ids(run, turn, canonical_digest(result))
        ids = [item for item in committed if item in message_ids]
        record_queued_chat_delivery(*attempt, message_ids=ids)
    except RECOVERABLE_ERRORS:
        logger.warning("persisted chat delivery receipt could not be recovered", exc_info=True)


def record_queued_chat_delivery(
    repository: AgentRunRepository,
    observed: AgentRun,
    turn_id: str,
    result: dict[str, Any],
    *,
    message_ids: list[int],
) -> None:
    """Record only this delivery after the conversation transaction has closed."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    scope = _delivery_scope(observed)
    if scope is None:
        return
    key = canonical_digest({"turn_id": turn_id, "owner": observed.user_id})
    digest = canonical_digest(result)
    ids = [item for item in message_ids if type(item) is int and item > 0]
    delivery = {
        "state": "delivered" if ids else "failed",
        "turn_id": turn_id,
        "run_id": observed.run_id,
        "scope": scope,
        "result_digest": digest,
        **({"message_ids": ids} if ids else {}),
    }
    try:
        for _ in range(2):
            current = repository.get(observed.run_id)
            if current is None or _delivery_scope(current) != scope:
                return
            current_result, _ = queued_delivery_result(current, turn_id)
            if current_result is None or canonical_digest(current_result) != digest:
                return
            receipts = _mapping(current.metadata.get("delivery_receipts"))
            prior = _mapping(receipts.get(key))
            if prior == delivery or (
                _delivery_receipt_matches(prior, current, turn_id, digest)
                and _delivered_receipt(prior)
            ):
                return
            updated = copy.deepcopy(current)
            updated.metadata["delivery_receipts"] = {**receipts, key: delivery}
            if repository.save_if_unchanged(updated, current):
                return
    except RECOVERABLE_ERRORS:
        # The original conversation receipt remains independently recoverable.
        logger.warning("queued chat delivery receipt could not be recorded", exc_info=True)


def committed_queued_chat_message_ids(run: AgentRun, turn_id: str, result_digest: str) -> list[int]:
    """Recover a lost delivery-ledger ACK from the exact committed message digest."""
    from app.application.ai_chat.dialogue_memory import conversation_key
    from app.application.task_conversation_store import durable_user_id
    from app.db.models import AIConversation
    from app.db.session import get_db
    from app.domain.conversation.message_visibility import public_messages
    from app.domain.shared_services.conversation_service import (
        lock_conversation_session,
        queued_chat_binding,
    )

    scope = _delivery_scope(run)
    if scope is None or (owner := durable_user_id(run.user_id)) is None:
        return []
    context = run.metadata.get("runtime_context") or {}
    binding = (turn_id, run.run_id, conversation_key(context))
    marker = json.dumps({"turn_id": turn_id}, ensure_ascii=False)[1:-1]
    with get_db() as db, _queued_chat_source_guard(db, run) as current:
        if not current:
            return []
        lock_conversation_session(
            db,
            session_id=scope["session_id"],
            user_id=owner,
            expected_revision=scope["conversation_revision"],
        )
        rows = db.query(AIConversation).filter(
            AIConversation.session_id == scope["session_id"],
            AIConversation.user_id == str(owner),
            AIConversation.role == "assistant",
            AIConversation.conversation_metadata.contains(marker, autoescape=True),
            public_messages(db),
        )
        for row in rows:
            try:
                metadata = json.loads(row.conversation_metadata or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(metadata, dict):
                continue
            harness = _mapping(metadata.get("business_harness"))
            summary = _mapping(metadata.get("summary"))
            synchronous_binding = (
                harness.get("recall_bound") is True
                and (harness.get("turn_id"), harness.get("run_id"), harness.get("conversation_key"))
                == binding
                and summary.get("turn_id") == turn_id
                and summary.get("run_id") == run.run_id
            )
            if (queued_chat_binding(metadata) == binding or synchronous_binding) and harness.get(
                "delivery_result_digest"
            ) == result_digest:
                return [int(row.id)]
    return []


@contextmanager
def _queued_chat_source_guard(db: Session, run: AgentRun) -> Iterator[bool]:
    """Hold the original SQL source fence through the conversation commit."""
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord
    from app.domain.shared_services.conversation_service import begin_conversation_write

    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        yield False
        return
    with repository.transaction(read_only=True) as host_db:
        host, target = host_db.get_bind().engine, db.get_bind().engine
        shared = host is target or (
            host.url.database not in (None, "", ":memory:") and host.url == target.url
        )
        source = db if shared else host_db
        # Business writers acquire Host before Mod. Keep the same order here;
        # SQLite reserves the whole database, not merely the selected run row.
        begin_conversation_write(source)
        row = source.query(AgentRunRecord).filter_by(run_id=run.run_id).with_for_update().first()
        current = repository._record_to_run(row) if row is not None else None
        matches = current is not None and current.to_dict() == run.to_dict()
        if matches and not shared:
            begin_conversation_write(db)
        yield matches


def reconcile_queued_chat_reply(
    context: dict[str, Any],
    turn_id: str,
    run_id: str,
    *,
    run: AgentRun | None = None,
    publish: bool = True,
) -> bool:
    """Project the committed outcome of the original queue turn into its chat message."""
    from app.application.agent_orchestrator.run_models import RunContextScope
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.agent_runtime.gateway import public_runtime_result
    from app.application.ai_chat.conversation_history import persist_chat_turn
    from app.application.task_conversation_store import durable_user_id
    from app.domain.shared_services.conversation_service import ConversationRevisionError
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.tenant_scope import tenant_scope
    from app.request_active_mod_ctx import reset_request_active_mod_id, set_request_active_mod_id

    owner = durable_user_id(context.get("local_user_id") or context.get("actor_id"))
    tenant_id = context.get("tenant_id")
    tenant = durable_user_id(tenant_id)
    mod = str(context.get("mod_id") or "")
    session = str(context.get("conversation_id") or context.get("session_id") or "")
    revision = context.get("_conversation_revision")
    if not owner or (tenant_id and tenant is None) or not session or type(revision) is not int:
        return False
    delivery_attempt: tuple[SQLAlchemyAgentRunRepository, AgentRun, str, dict[str, Any]] | None = (
        None
    )
    message_ids: list[int] = []
    try:
        repository = get_agent_run_repository()
        if not isinstance(repository, SQLAlchemyAgentRunRepository):
            return False
        observed = run
        run = repository.get(run_id)
        if observed is not None and (run is None or run.to_dict() != observed.to_dict()):
            return False
        if (
            run is None
            or run.run_id != run_id
            or run.user_id != str(owner)
            or run.metadata.get("runtime_type") != "xiaox"
        ):
            return False
        saved_tenant = (run.metadata.get("runtime_context") or {}).get("tenant_id")
        if tenant is None and saved_tenant not in (None, ""):
            return False
        if not RunContextScope(str(tenant or saved_tenant), mod, session, revision).matches(run):
            return False
        key = canonical_digest({"turn_id": turn_id, "owner": run.user_id})
        receipt = (run.metadata.get("runtime_requests") or {}).get(key) or {}
        if receipt.get("turn_id") != turn_id:
            return False
        if receipt.get("state") == "returned":
            result = receipt.get("result")
        else:
            from app.infrastructure.xiaox.queued_runtime import recover_interrupted_queue_request

            result = recover_interrupted_queue_request(repository, run, key)
            if result is not None:
                # Recovery itself commits the original returned receipt. Fence
                # that new snapshot, never the pre-recovery read or a later control.
                run = repository.get(run_id)
                if run is None:
                    return False
                receipt = (run.metadata.get("runtime_requests") or {}).get(key) or {}
                if receipt.get("state") != "returned" or receipt.get("result") != result:
                    return False
        result, repair_retry = queued_delivery_result(run, turn_id)
        if not publish or not isinstance(result, dict) or result.get("run_id") != run_id:
            return False
        if (
            run.status in {"paused", "cancelled", "rejected"}
            and result.get("execution_state") != run.status
        ):
            return False
        payload = runtime_chat_payload(public_runtime_result(result), conversation_id=session)
        result_digest = canonical_digest(result)
        delivery_attempt = (repository, run, turn_id, result)
        token = set_request_active_mod_id(mod)
        try:
            with tenant_scope(tenant):
                ack = persist_chat_turn(
                    str(owner),
                    "",
                    {**context, "turn_id": turn_id},
                    payload,
                    _settle_queued=True,
                    _repair_retry=repair_retry,
                    _source_guard=lambda db: _queued_chat_source_guard(db, run),
                    _delivery_result_digest=result_digest,
                )
                message_ids = ack["message_ids"] or committed_queued_chat_message_ids(
                    run, turn_id, result_digest
                )
                return bool(ack["message_ids"])
        finally:
            reset_request_active_mod_id(token)
    except ConversationRevisionError:
        return False
    except RECOVERABLE_ERRORS:
        logger.warning("queued chat reply could not update its original receipt", exc_info=True)
        return False
    finally:
        if delivery_attempt is not None:
            record_queued_chat_delivery(*delivery_attempt, message_ids=message_ids)


def reconcile_pending_chat_replies(
    *,
    repository: AgentRunRepository,
    stopped: Callable[[], bool] = lambda: False,
    cursor: dict[str, str] | None = None,
    limit: int = 50,
) -> int:
    """Retry only committed reply projections in the existing dispatcher recovery cycle.

    The run ledger is the source; no model, tool, claim or business state is replayed.
    Recent receipts are checked first; a bounded keyset sweep also reaches old
    receipts without letting historical volume delay newly completed work.
    Conversation revision and original queue bindings fence every actual write.
    """
    from sqlalchemy import and_, or_

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat.conversation_history import reconcile_queued_chat_reply
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    if stopped() or not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    with repository.transaction(read_only=True) as db:
        query = db.query(AgentRunRecord).filter(
            AgentRunRecord.intent == "xiaox.runtime",
            AgentRunRecord.status.in_(
                (
                    "completed",
                    "failed",
                    "blocked",
                    "cancelled",
                    "unknown",
                    "waiting_user",
                    "paused",
                    "running",
                )
            ),
        )
        page_size = max(0, min(limit, 200))
        recent = [
            repository._record_to_run(row)
            for row in query.order_by(
                AgentRunRecord.updated_at.desc(), AgentRunRecord.run_id.desc()
            )
            .limit(page_size)
            .all()
        ]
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
        candidates = [
            (repository._record_to_run(row), row.updated_at, row.run_id)
            for row in query.order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
            .limit(page_size)
            .all()
        ]
    if not candidates and cursor is not None:
        cursor.clear()
    delivered = 0
    scanned: set[str] = set()
    # Recent rows do not move the historical cursor; permanently unavailable
    # messages cannot starve a recoverable receipt farther back in the ledger.
    ordered: list[tuple[AgentRun | None, str | None, str | None]] = [
        (run, None, None) for run in recent
    ]
    ordered.extend(candidates)
    for run, updated_at, candidate_id in ordered:
        if stopped():
            break
        if cursor is not None and updated_at is not None and candidate_id is not None:
            cursor.update(updated_at=updated_at, run_id=candidate_id)
        if run is None or run.metadata.get("runtime_type") != "xiaox":
            continue
        run_id = run.run_id
        if run_id in scanned:
            continue
        scanned.add(run_id)
        context = run.metadata.get("runtime_context") or {}
        if not (context.get("session_id") or context.get("conversation_id")):
            continue
        for key, receipt in (run.metadata.get("runtime_requests") or {}).items():
            if stopped():
                return delivered
            turn = receipt.get("turn_id")
            result = receipt.get("result")
            if (
                not isinstance(turn, str)
                or not turn
                or turn == (run.metadata.get("_xiaox_queued_request") or {}).get("worker_turn_id")
                or key != canonical_digest({"turn_id": turn, "owner": run.user_id})
                or receipt.get("state") != "returned"
                or not isinstance(result, dict)
                or run.status == "cancelled"
                and result.get("execution_state") != "cancelled"
            ):
                continue
            delivered += int(reconcile_queued_chat_reply(context, turn, run_id, run=run))
    return delivered
