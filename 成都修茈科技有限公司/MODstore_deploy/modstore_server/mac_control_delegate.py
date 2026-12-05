"""Employee dispatch uses the same durable acceptance as management commands."""

import re
import time
from contextvars import ContextVar
from urllib.parse import quote
from typing import Any

from sqlalchemy.orm import Session

from modstore_server.customer_service_tools import begin_immediate_write, json_loads
from modstore_server.db.db_base import get_session_factory
from modstore_server.db.mac_control import MacControlTask
from modstore_server.mac_control_store import TERMINAL, accept, digest, request_cancellation, view
from modstore_server.models_cs import CustomerServiceTicket
from modstore_server.operational_errors import RECOVERABLE_ERRORS


def _ticket_employee_task_matches(task: MacControlTask, ticket: CustomerServiceTicket) -> bool:
    request = json_loads(task.request_json, {})
    return (
        task.actor.startswith("employee:")
        and isinstance(request, dict)
        and (request.get("source"), request.get("ticket_id"), request.get("customer_id"))
        == ("employee", ticket.id, ticket.user_id)
    )


def ticket_employee_task_receipts(
    db: Session, ticket: CustomerServiceTicket, task_ids: list[str]
) -> list[dict[str, Any]]:
    if not task_ids:
        return []
    return [
        {"id": task.id, "para_task_id": task.para_task_id, "state": task.state}
        for task in db.query(MacControlTask).filter(MacControlTask.id.in_(task_ids))
        if _ticket_employee_task_matches(task, ticket)
    ]


def stop_ticket_employee_tasks(db: Session, ticket: CustomerServiceTicket) -> list[dict[str, Any]]:
    rows = (
        db.query(MacControlTask)
        .filter(
            MacControlTask.actor.startswith("employee:"),
            MacControlTask.request_json.contains(f'"ticket_id":{ticket.id}'),
            MacControlTask.state.notin_(TERMINAL),
        )
        .all()
    )
    for_task = []
    for task in rows:
        if not _ticket_employee_task_matches(task, ticket):
            continue
        db.refresh(task, with_for_update=True)
        state = (
            "stop_pending_lease"
            if task.lease_until > time.time() and task.state not in TERMINAL
            else request_cancellation(db, task, commit=False)
        )
        for_task.append({"id": task.id, "para_task_id": task.para_task_id, "state": state})
    return for_task


def accept_employee(task: str, input_data: dict, employee_id: str) -> dict:
    source_id = next(
        (
            str(input_data[k])
            for k in (
                "request_id",
                "incident_event_id",
                "run_id",
                "action_item_id",
                "record_id",
            )
            if input_data.get(k)
        ),
        "",
    )
    if not source_id:
        return {
            "handler": "para_delegate",
            "ok": False,
            "queued": False,
            "status": "blocked_missing_request_identity",
        }
    request: dict[str, Any] = {
        "message": task,
        "target": "mac",
        "mode": "review",
        "tool": "codex",
        "source": "employee",
        "employee_id": employee_id,
        "source_id": source_id,
    }
    with get_session_factory()() as db:
        if input_data.get("ticket_id"):
            from modstore_server.customer_ticket_intake_review import intake_dispatch_block_reason

            begin_immediate_write(db)
            try:
                ticket_id = int(input_data["ticket_id"])
            except (ValueError, TypeError):
                ticket_id = 0
            ticket = db.get(CustomerServiceTicket, ticket_id, with_for_update=True)
            if ticket is None or (
                input_data.get("customer_id")
                and str(input_data["customer_id"]) != str(ticket.user_id)
            ):
                return {
                    "handler": "para_delegate",
                    "ok": False,
                    "queued": False,
                    "status": "blocked_invalid_ticket_identity",
                }
            if reason := intake_dispatch_block_reason(ticket):
                return {"handler": "para_delegate", "ok": False, "queued": False, "status": reason}
            request.update(ticket_id=ticket.id, customer_id=ticket.user_id)
        row = accept(
            db,
            actor="employee:" + employee_id,
            key=digest([employee_id, source_id]),
            request=request,
        )
        return {
            "handler": "para_delegate",
            "ok": row.state == "execution_completed",
            "queued": row.state not in {"execution_completed", "failed", "cancelled"},
            "status": row.state,
            "task_id": row.para_task_id,
            "correlation_id": row.id,
            "execution": view(row)["execution"],
        }


maintenance_dispatch: ContextVar[tuple[str, int, str, bool, str, str] | None] = ContextVar(
    "maintenance_mac_dispatch", default=None
)


def _maintenance_identity(employee_id: str, request_id: str, user_id: int) -> tuple[str, str]:
    return f"maintenance:{employee_id}:{user_id}", digest([employee_id, request_id, user_id])


def maintenance_control_exists(employee_id: str, request_id: str, user_id: int) -> bool:
    actor, key = _maintenance_identity(employee_id, request_id, user_id)
    try:
        with get_session_factory()() as db:
            return db.query(MacControlTask.id).filter_by(actor=actor, request_key=key).first() is not None
    except RECOVERABLE_ERRORS:
        return False


def dispatch_maintenance(task: str, request: dict, employee_id: str) -> dict:
    from fastapi import HTTPException

    from modstore_server.customer_ticket_github import configuration, github
    from modstore_server.mac_control_transport import mac_control_enabled

    binding = maintenance_dispatch.get()
    if binding is None:
        return {"handler": "para_delegate", "ok": False, "status": "blocked_maintenance_identity"}
    bound_employee, user_id, mode, resume_only, bound_request, ref = binding
    request_id = str(request.get("request_id") or "")
    if (
        employee_id != bound_employee
        or request_id != bound_request
        or not re.fullmatch(r"[0-9a-f]{32}", request_id)
    ):
        return {"handler": "para_delegate", "ok": False, "status": "blocked_maintenance_identity"}
    actor, key = _maintenance_identity(employee_id, request_id, user_id)
    with get_session_factory()() as db:
        row = db.query(MacControlTask).filter_by(actor=actor, request_key=key).first()
        if row is None and (resume_only or request.get("para_task_id")):
            return {
                "handler": "para_delegate", "ok": False, "requires_reconciliation": True,
                "status": "maintenance_control_receipt_missing",
            }
        if row is None:
            if not mac_control_enabled():
                return {"handler": "para_delegate", "ok": False, "status": "blocked_mac_control_disabled"}
            try:
                repo = configuration()["repository"]
                if repo.lower() == "42433422/xcmax":
                    repo = "xcagi/XCMAX"
                source = github("GET", f"/repos/{repo}/commits/{quote(ref, safe='')}").get("sha", "")
            except HTTPException:
                source = ""
            if not re.fullmatch(r"[0-9a-f]{40}", source):
                return {"handler": "para_delegate", "ok": False, "status": "blocked_maintenance_source"}
            row = accept(
                db, actor=actor, key=key, request={
                    "message": task, "source": "self_maintenance", "source_id": request_id,
                    "employee_id": employee_id, "target": "mac", "mode": mode,
                    "tool": "codex", "source_sha": source,
                },
            )
        control_id = row.id
    deadline = time.monotonic() + min(1800, max(0, int(request.get("wait_timeout_sec") or 0)))
    while True:
        with get_session_factory()() as db:
            row = db.get(MacControlTask, control_id)
            if row is None:
                return {
                    "handler": "para_delegate", "ok": False, "requires_reconciliation": True,
                    "status": "maintenance_control_receipt_missing",
                }
            details = view(row)["execution"]
            state, reason, para_task_id = row.state, row.reason, row.para_task_id
        if state in TERMINAL or time.monotonic() >= deadline:
            break
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    return {
        "handler": "para_delegate", "ok": state == "execution_completed",
        "completed": state == "execution_completed", "queued": state not in TERMINAL,
        "accepted": True, "requires_reconciliation": state not in TERMINAL,
        "status": "para_task_completed" if state == "execution_completed" else
        "para_task_failed" if state in TERMINAL else "para_task_timeout",
        "error": reason, "task_id": para_task_id, "control_task_id": control_id,
        "para_result": details,
    }
