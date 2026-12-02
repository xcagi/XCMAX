"""Persisted chat delivery evidence and recovery from the existing run ledger."""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_repository import AgentRunRepository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

logger = logging.getLogger(__name__)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _delivery_manifest(repository: AgentRunRepository, run: AgentRun) -> tuple[dict, dict]:
    """Bind final acceptance to the original goal and current scoped SQL receipts."""
    from app.application.agent_orchestrator.artifact_files import verified_delivery_artifacts
    from app.application.agent_orchestrator.result_verification import verify_step_result
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.application.agent_runtime.goal_verification_task import verify_artifact_bytes
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        goal_answers,
        goal_report_coverage,
    )
    from app.domain.task_lifecycle.agent_runtime_results import (
        hierarchy_report_verified,
        model_unsettled,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    native = _mapping(run.metadata.get("xiaox_runtime"))
    result = _mapping(run.final_output.get("xiaox_result"))
    if (
        run.status != "completed"
        or result.get("ok") is not True
        or result.get("execution_state") != "completed"
        or model_unsettled(native)
    ):
        raise XiaoxBindingError("delivery_not_ready", "原任务尚未完成独立验收")
    store = XiaoxBindingStore(cast("SQLAlchemyAgentRunRepository", repository))
    store._validate_authority(run, native)
    rows = [{"call_id": key, **value} for key, value in _mapping(native.get("calls")).items()]
    binding = store.get(run.run_id)
    if binding.run.to_dict() != run.to_dict():
        raise XiaoxBindingError("delivery_changed", "交付版本已变化")
    snapshots = {run.run_id: run}
    for row in rows:
        if read_call_receipt(store, binding, row) != row.get("receipt"):
            raise XiaoxBindingError("delivery_changed", "子任务成果版本已变化，须重新核验")
    pending = [(str(row.get("child_run_id") or ""), run.run_id) for row in rows]
    pending.extend(
        (str(source.get("run_id") or ""), str(source.get("parent_run_id") or ""))
        for row in rows
        for source in _mapping(_mapping(row.get("receipt")).get("result_manifest")).get(
            "sources", []
        )
        if isinstance(source, dict)
    )
    while pending:
        child_id, parent_id = pending.pop()
        if child_id in snapshots:
            if (
                child_id == run.run_id
                or _mapping(snapshots[child_id].metadata.get("runtime_context")).get(
                    "parent_run_id"
                )
                != parent_id
            ):
                raise XiaoxBindingError("delivery_changed", "交付证据父子关系形成冲突")
            continue
        child = repository.get(child_id)
        if (
            child is None
            or child.user_id != run.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(run)
            or mod_id_of_run(child) != mod_id_of_run(run)
            or _mapping(child.metadata.get("runtime_context")).get("parent_run_id") != parent_id
        ):
            raise XiaoxBindingError("delivery_changed", "交付证据归属已变化")
        if len(snapshots) >= 10001:
            raise XiaoxBindingError("delivery_not_ready", "交付证据规模超出当前验收限制")
        snapshots[child_id] = copy.deepcopy(child)
        for step in child.steps:
            if step.status == "skipped":
                continue
            call = next(
                (item for item in reversed(child.tool_calls) if item.step_id == step.step_id), None
            )
            if call is None:
                raise XiaoxBindingError("delivery_changed", "原成果缺少实际调用回执")
            context = {
                **_mapping(child.metadata.get("runtime_context")),
                **task_execution_context(child, step),
                "run_id": child.run_id,
                "step_id": step.step_id,
                "node_id": step.node_id,
                "call_id": call.call_id,
            }
            if (
                verify_step_result(run=child, step=step, call=call, context=context).get("accepted")
                is not True
            ):
                raise XiaoxBindingError("delivery_changed", "原成果独立事实核验未通过")
        pending.extend(
            (str(value.get("child_run_id") or ""), child_id)
            for value in _mapping(
                _mapping(child.metadata.get("xiaox_runtime")).get("calls")
            ).values()
        )
        registrations = child.metadata.get("child_results") or {}
        if not isinstance(registrations, dict):
            raise XiaoxBindingError("delivery_changed", "原子任务登记无效")
        pending.extend((str(identity), child_id) for identity in registrations)
    report = _mapping(run.metadata.get("runtime_goal_verification"))
    contract = _mapping(run.metadata.get("runtime_goal_contract"))
    if (
        not hierarchy_report_verified(run.metadata, rows, report)
        or not goal_report_coverage(
            contract,
            rows,
            str(result.get("goal_response", result.get("output")) or ""),
            goal_answers(run),
            report,
        )["completed"]
    ):
        raise XiaoxBindingError("delivery_not_ready", "原始目标尚未得到完整独立核验证明")
    verify_artifact_bytes(rows)
    manifest = {
        "protocol": "xcagi.delivery.v1",
        "run_id": run.run_id,
        "task_id": str(_mapping(run.metadata.get("task_context")).get("task_id") or run.run_id),
        "scope": {
            "user_id": run.user_id,
            "tenant_id": tenant_id_of_run(run),
            "mod_id": mod_id_of_run(run),
        },
        "goal_digest": contract["digest"],
        "verification_report_digest": report["report_digest"],
        "evidence_digest": report["evidence_digest"],
        "response_digest": report["response_digest"],
        "result_digest": canonical_digest(result),
        "generation": native.get("generation"),
        "artifacts": verified_delivery_artifacts(rows, snapshots),
    }
    manifest["manifest_sha256"] = canonical_digest(manifest)
    return manifest, snapshots


def delivery_acceptance(repository: AgentRunRepository, run: AgentRun) -> dict:
    manifest, _ = _delivery_manifest(repository, run)
    return {
        "manifest": manifest,
        "acceptance": copy.deepcopy(
            _mapping(run.metadata.get("delivery_acceptances")).get(manifest["manifest_sha256"])
        ),
    }


def decide_delivery(
    repository: AgentRunRepository,
    run: AgentRun,
    *,
    context: dict,
    decision: str,
    request_id: str,
    manifest_sha256: str,
    notes: str = "",
) -> dict:
    """An explicit customer decision is distinct from transport delivery/read state."""
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.aiopen.service import api_key_execution_publication_scope
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord
    from app.db.models.user import Session as UserSession
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore

    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        raise XiaoxBindingError("durable_storage_required", "签收需要原任务 SQL 账本")
    manifest, snapshots = _delivery_manifest(repository, run)
    actor = _bound_actor(context)
    scope = manifest["scope"]
    if (
        str(actor.id) != run.user_id
        or str(context.get("tenant_id") or "") != scope["tenant_id"]
        or str(context.get("mod_id") or context.get("active_mod_id") or "") != scope["mod_id"]
    ):
        raise XiaoxBindingError("owner_changed", "签收不能改变原任务归属")
    if (
        decision not in {"accept", "reject"}
        or not request_id
        or len(request_id) > 160
        or len(notes) > 4000
        or (decision == "reject" and not notes.strip())
    ):
        raise XiaoxBindingError("delivery_decision_invalid", "签收参数无效；拒收须填写具体问题")
    if manifest["manifest_sha256"] != manifest_sha256:
        raise XiaoxBindingError("delivery_changed", "交付版本已变化，请重新核对")
    existing = _mapping(run.metadata.get("delivery_acceptances"))
    fingerprint = canonical_digest(
        {"manifest_sha256": manifest_sha256, "decision": decision, "notes": notes}
    )
    replay = next(
        (
            item
            for item in existing.values()
            if isinstance(item, dict) and item.get("request_id") == request_id
        ),
        None,
    )
    if replay is not None:
        if replay.get("request_digest") != fingerprint:
            raise XiaoxBindingError("request_conflict", "同一签收请求已绑定不同内容")
        return {"manifest": manifest, "acceptance": copy.deepcopy(replay)}
    if manifest_sha256 in existing:
        raise XiaoxBindingError("delivery_decided", "此交付版本已有签收决定")
    acceptance = {
        "decision": decision,
        "request_id": request_id,
        "request_digest": fingerprint,
        "manifest_sha256": manifest_sha256,
        "result_digest": manifest["result_digest"],
        "decided_by": run.user_id,
        "decided_at": utc_now_iso(),
        "notes": notes,
        "repair_requested": decision == "reject",
        "repair_blocked_reason": "completed_run_requires_original_repair_admission"
        if decision == "reject"
        else "",
    }
    updated = copy.deepcopy(run)
    updated.metadata["delivery_acceptances"] = {**existing, manifest_sha256: acceptance}
    updated.add_event(
        "delivery.accepted" if decision == "accept" else "delivery.rejected",
        "客户已签收当前交付版本"
        if decision == "accept"
        else "客户拒收当前交付版本，原成果和问题已保留",
        {
            "manifest_sha256": manifest_sha256,
            "request_id": request_id,
            "repair_requested": decision == "reject",
        },
    )
    # Readback precedes the transaction; lock every observed source version in
    # the existing SQL store before committing the decision and its task view.
    with (
        api_key_execution_publication_scope(
            run.metadata.get("runtime_context") or {}
        ) as credential_current,
        repository.transaction() as db,
    ):
        for source in snapshots.values():
            record = db.get(AgentRunRecord, source.run_id)
            if (
                record is None
                or (current := repository._record_to_run(record)) is None
                or current.to_dict() != source.to_dict()
            ):
                raise XiaoxBindingError("delivery_changed", "签收时原成果已变化")
            if (
                db.query(AgentRunRecord)
                .filter(
                    AgentRunRecord.run_id == source.run_id,
                    AgentRunRecord.payload_json == record.payload_json,
                )
                .update(
                    {AgentRunRecord.updated_at: AgentRunRecord.updated_at},
                    synchronize_session=False,
                )
                != 1
            ):
                raise XiaoxBindingError("delivery_changed", "签收时原成果已变化")
        # The task can advance to another run without changing this historical
        # run. Fence the active attempt in the same transaction as acceptance.
        task_query = db.query(AgentTaskRecord).filter_by(
            tenant_id=scope["tenant_id"],
            user_id=run.user_id,
            task_id=manifest["task_id"],
            active_run_id=run.run_id,
            attempt=max(1, int(_mapping(run.metadata.get("task_context")).get("attempt") or 1)),
        )
        if (
            task_query.update(
                {AgentTaskRecord.updated_at: AgentTaskRecord.updated_at}, synchronize_session=False
            )
            != 1
        ):
            raise XiaoxBindingError("delivery_changed", "签收时原任务执行代次已变化")
        error = XiaoxBindingStore(repository).publication_error_in_session(
            db,
            run,
            _mapping(run.metadata.get("xiaox_runtime")),
            generation=manifest["generation"],
            credential_current=credential_current,
        )
        if error is not None:
            raise error
        current_session = (
            db.query(UserSession)
            .filter_by(id=_mapping(context.get("_actor_authorization")).get("session_row_id"))
            .with_for_update(skip_locked=True)
            .one_or_none()
        )
        if current_session is None:
            raise XiaoxBindingError("owner_changed", "当前签收会话已失效或正在变更")
        _bound_actor(context, session=db)
        if not repository.save_if_unchanged_in_session(db, updated, run):
            raise XiaoxBindingError("delivery_changed", "签收时原任务版本已变化")
    return {"manifest": manifest, "acceptance": acceptance}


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
