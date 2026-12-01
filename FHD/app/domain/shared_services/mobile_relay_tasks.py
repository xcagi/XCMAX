"""Task queue workflows for :class:`MobileRelayService`."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from app.application.mobile_relay_ports import RelayDesktopOffline, RelayTaskConflict, TaskPorts
from app.domain.shared_services.mobile_relay_utils import _json_dumps, _row_dict, _utc_now

ENVELOPE_ALG = "x25519-hkdf-sha256-aesgcm"
DESKTOP_ONLINE_LEASE_SECONDS = 30


def is_e2ee_envelope(value: Any, *, require_epk: bool = True, strict: bool = False) -> bool:
    """手机↔桌面端到端加密信封：云端只做密文中转，不接触明文。"""
    if not isinstance(value, dict):
        return False
    if strict and set(value) - {"v", "alg", "epk", "nonce", "ct", "ref", "user_id"}:
        return False
    if int(value.get("v") or 0) != 1:
        return False
    alg = str(value.get("alg") or ENVELOPE_ALG)
    if alg != ENVELOPE_ALG:
        return False
    fields = ("epk", "nonce", "ct") if require_epk else ("nonce", "ct")
    if not all(isinstance(value.get(field), str) and value.get(field) for field in fields):
        return False
    if strict:
        try:
            decoded = {field: base64.b64decode(value[field], validate=True) for field in fields}
        except (ValueError, binascii.Error):
            return False
        return (
            len(decoded["nonce"]) == 12
            and len(decoded["ct"]) >= 16
            and (not require_epk or len(decoded["epk"]) == 32)
        )
    return True


def is_e2ee_error(value: Any) -> bool:
    """桌面端无法解密时只回传错误标记，不回传任何内容。"""
    return isinstance(value, dict) and value == {"e2ee_error": True}


def _request_task_id(user_id: int, relay_id: str, client_request_id: str) -> str:
    if (
        not client_request_id
        or client_request_id != client_request_id.strip()
        or len(client_request_id) > 160
    ):
        raise ValueError("client_request_id must contain 1 to 160 non-padded characters")
    identity = json.dumps(
        ["relay-request-v1", int(user_id), relay_id.strip(), client_request_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "rk1_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:60]


def _same_request(
    task: dict[str, Any],
    *,
    user_id: int,
    relay_id: str,
    client_request_id: str,
    kind: str,
    payload: dict[str, Any] | None,
) -> None:
    if (
        task.get("created_by_user_id") != int(user_id)
        or task.get("relay_id") != relay_id.strip()
        or task.get("client_request_id") != client_request_id
        or task.get("kind") != kind
    ):
        raise RelayTaskConflict("relay request identity is already bound to another task")
    original = task.get("payload") or {}
    from app.application.super_employee.relay import is_bound_payload

    canonical = is_bound_payload(original)
    if original and (
        (not is_e2ee_envelope(original) and not canonical)
        or json.dumps(original, sort_keys=True, separators=(",", ":"), allow_nan=False)
        != json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    ):
        raise RelayTaskConflict("relay request identity is already bound to another ciphertext")
    # An erased envelope cannot establish a new request. Return the original
    # status/tombstone without changing its ciphertext or allowing another claim.


@dataclass(frozen=True, eq=False)
class RelayTaskQueue:
    ports: TaskPorts

    def create_task(
        self,
        *,
        user_id: int,
        relay_id: str,
        kind: str,
        payload: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        runtime_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not self.ports.desktop_belongs_to_user(user_id=user_id, relay_id=relay_id):
            return None
        from app.application.super_employee.relay import EXTERNAL_KINDS, bind_payload

        client_request_id = client_request_id or ""
        safe_kind = (kind or "codex.invoke").strip()[:64] or "codex.invoke"
        public_key = self.ports.desktop_public_key(user_id=user_id, relay_id=relay_id)
        canonical_external = safe_kind in EXTERNAL_KINDS
        if canonical_external:
            payload, client_request_id = bind_payload(
                user_id=user_id,
                relay_id=relay_id.strip(),
                kind=safe_kind,
                payload=payload,
                runtime_context=runtime_context,
                public_key=public_key,
            )
        task_id = (
            _request_task_id(user_id, relay_id, client_request_id)
            if client_request_id
            else uuid.uuid4().hex
        )

        def original_task() -> dict[str, Any] | None:
            original = self.ports.get_task(user_id=user_id, task_id=task_id)
            if original is not None:
                _same_request(
                    original,
                    user_id=user_id,
                    relay_id=relay_id,
                    client_request_id=client_request_id,
                    kind=safe_kind,
                    payload=payload,
                )
            return original

        # Live ownership is checked above and in get_task. Offline retries read
        # their original receipt before the new-work admission gate, never enqueue.
        original = original_task()
        if original is not None:
            return original
        # New relay work requires end-to-end encryption with a registered desktop key.
        if not is_e2ee_envelope(payload, strict=True) or not public_key:
            raise ValueError("new relay payload requires end-to-end encryption and a desktop key")
        now = _utc_now()
        online_since = (
            (datetime.now(UTC) - timedelta(seconds=DESKTOP_ONLINE_LEASE_SECONDS))
            .replace(microsecond=0)
            .isoformat()
        )
        try:
            with self.ports.database() as db:
                self.ports.ensure_tables(db)
                inserted = db.execute(
                    text(
                        """
                        INSERT INTO mobile_relay_tasks (
                            task_id, relay_id, kind, payload_json, status,
                            result_json, created_by_user_id, client_request_id,
                            created_at, updated_at
                        ) SELECT
                            :task_id, relay_id, :kind, :payload_json, 'queued',
                            '{}', :created_by_user_id, :client_request_id,
                            :created_at, :updated_at
                        FROM mobile_relay_desktops
                        WHERE relay_id = :relay_id AND mobile_user_id = :created_by_user_id
                          AND status = 'paired'
                          AND desktop_public_key <> ''
                          AND last_seen_at >= :online_since AND last_seen_at <= :created_at
                        """
                    ),
                    {
                        "task_id": task_id,
                        "relay_id": relay_id.strip(),
                        "kind": safe_kind,
                        "payload_json": _json_dumps(payload or {}),
                        "created_by_user_id": int(user_id),
                        "client_request_id": client_request_id or "",
                        "online_since": online_since,
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                admitted = cast(CursorResult[Any], inserted).rowcount == 1
        except IntegrityError:
            original = original_task()
            if original is None:
                raise
            return original
        if not admitted:
            original = original_task()
            if original is not None:
                return original
            if not self.ports.desktop_belongs_to_user(user_id=user_id, relay_id=relay_id):
                return None
            raise RelayDesktopOffline("desktop offline: new business requests are read-only")
        return self.ports.get_task(user_id=user_id, task_id=task_id)

    def get_task_by_request(
        self, *, user_id: int, relay_id: str, client_request_id: str
    ) -> dict[str, Any] | None:
        task = self.get_task(
            user_id=user_id,
            task_id=_request_task_id(user_id, relay_id, client_request_id),
        )
        return (
            task
            if task
            and task.get("relay_id") == relay_id.strip()
            and task.get("client_request_id") == client_request_id
            else None
        )

    def get_task(self, *, user_id: int, task_id: str) -> dict[str, Any] | None:
        with self.ports.database() as db:
            self.ports.ensure_tables(db)
            row = (
                db.execute(
                    text(
                        """
                        SELECT t.* FROM mobile_relay_tasks t
                        JOIN mobile_relay_desktops d ON d.relay_id = t.relay_id
                        WHERE t.task_id = :task_id
                          AND t.created_by_user_id = :user_id
                          AND d.mobile_user_id = :user_id
                          AND d.status = 'paired'
                        """
                    ),
                    {"task_id": task_id.strip(), "user_id": int(user_id)},
                )
                .mappings()
                .first()
            )
            return _row_dict(row) if row else None

    def cancel_task(self, *, user_id: int, task_id: str) -> dict[str, Any] | None:
        """Only an unclaimed task can be cancelled without a desktop receipt."""
        now = _utc_now()
        with self.ports.database() as db:
            self.ports.ensure_tables(db)
            row = (
                db.execute(
                    text(
                        """
                        SELECT t.* FROM mobile_relay_tasks t
                        JOIN mobile_relay_desktops d ON d.relay_id = t.relay_id
                        WHERE t.task_id = :task_id
                          AND t.created_by_user_id = :user_id
                          AND d.mobile_user_id = :user_id
                          AND d.status = 'paired'
                        """
                    ),
                    {"task_id": task_id.strip(), "user_id": int(user_id)},
                )
                .mappings()
                .first()
            )
            if not row:
                return None
            cur_status = str(row.get("status") or "").strip()
            if cur_status not in {"queued", "running"}:
                return _row_dict(row)
            db.execute(
                text(
                    """
                    UPDATE mobile_relay_tasks
                    SET status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE 'unknown' END,
                        completed_at = CASE WHEN status = 'queued' THEN :now ELSE NULL END,
                        updated_at = :now
                    WHERE task_id = :task_id AND created_by_user_id = :user_id
                      AND status IN ('queued', 'running')
                      AND EXISTS (
                        SELECT 1 FROM mobile_relay_desktops d
                        WHERE d.relay_id = mobile_relay_tasks.relay_id
                          AND d.mobile_user_id = :user_id AND d.status = 'paired'
                      )
                    """
                ),
                {"task_id": task_id.strip(), "user_id": int(user_id), "now": now},
            )
            updated = (
                db.execute(
                    text(
                        "SELECT t.* FROM mobile_relay_tasks t "
                        "JOIN mobile_relay_desktops d ON d.relay_id = t.relay_id "
                        "WHERE t.task_id = :task_id AND t.created_by_user_id = :user_id "
                        "AND d.mobile_user_id = :user_id AND d.status = 'paired'"
                    ),
                    {"task_id": task_id.strip(), "user_id": int(user_id)},
                )
                .mappings()
                .first()
            )
            return _row_dict(updated) if updated else None

    def _purge_expired(self, db) -> None:
        """Expire ciphertext while retaining stable request identities and confirmed outcomes."""
        try:
            hours = max(1, int(os.environ.get("XCAGI_RELAY_RETENTION_HOURS") or "24"))
        except (TypeError, ValueError):
            hours = 24
        current = datetime.now(UTC).replace(microsecond=0)
        cutoff = (current - timedelta(hours=hours)).isoformat()
        queued_cutoff = (current - timedelta(days=7)).isoformat()
        db.execute(
            text(
                "DELETE FROM mobile_relay_tasks WHERE client_request_id = '' "
                "AND status IN ('completed', 'failed', 'cancelled') AND updated_at < :cutoff"
            ),
            {"cutoff": cutoff},
        )
        db.execute(
            text(
                "UPDATE mobile_relay_tasks SET payload_json = '{}', result_json = '{}' "
                "WHERE client_request_id <> '' "
                "AND status IN ('completed', 'failed', 'cancelled') AND updated_at < :cutoff"
            ),
            {"cutoff": cutoff},
        )
        # Erase expired ciphertext without losing the only address for an
        # unresolved execution. Clearing payloads never authorizes replay.
        db.execute(
            text(
                "UPDATE mobile_relay_tasks SET status = 'unknown', payload_json = '{}', "
                "result_json = '{}', completed_at = NULL, updated_at = :now "
                "WHERE status NOT IN ('queued', 'completed', 'failed', 'cancelled') "
                "AND updated_at < :cutoff"
            ),
            {"cutoff": cutoff, "now": current.isoformat()},
        )
        db.execute(
            text(
                "UPDATE mobile_relay_tasks SET status = 'cancelled', payload_json = '{}', "
                "result_json = '{}', completed_at = :now, updated_at = :now "
                "WHERE client_request_id <> '' AND status = 'queued' AND created_at < :cutoff"
            ),
            {"cutoff": queued_cutoff, "now": current.isoformat()},
        )
        db.execute(
            text(
                "DELETE FROM mobile_relay_tasks WHERE client_request_id = '' "
                "AND status = 'queued' AND created_at < :cutoff"
            ),
            {"cutoff": queued_cutoff},
        )

    def poll_desktop(
        self,
        *,
        relay_id: str,
        desktop_token: str,
        max_tasks: int = 5,
    ) -> dict[str, Any] | None:
        now = _utc_now()
        with self.ports.database() as db:
            self.ports.ensure_tables(db)
            desktop = self.ports.desktop_for_token(
                db, relay_id=relay_id, desktop_token=desktop_token
            )
            if not desktop:
                return None
            # Apply retention before lease cancellation changes updated_at.
            self._purge_expired(db)
            online_since = (
                (datetime.now(UTC) - timedelta(seconds=DESKTOP_ONLINE_LEASE_SECONDS))
                .replace(microsecond=0)
                .isoformat()
            )
            # An unclaimed request may not wait for an offline executor and later
            # replay automatically. Keep its stable receipt, and never reset running work.
            db.execute(
                text("""
                UPDATE mobile_relay_tasks
                SET status = 'cancelled', completed_at = :now, updated_at = :now
                WHERE relay_id = :relay_id AND status = 'queued'
                  AND (created_at < :online_since OR :previous_seen < :online_since)
            """),
                {
                    "relay_id": relay_id.strip(),
                    "now": now,
                    "online_since": online_since,
                    "previous_seen": str(desktop.get("last_seen_at") or ""),
                },
            )
            db.execute(
                text(
                    """
                    UPDATE mobile_relay_desktops
                    SET last_seen_at = :now, updated_at = :now
                    WHERE relay_id = :relay_id
                    """
                ),
                {"now": now, "relay_id": relay_id.strip()},
            )
            # A missing desktop receipt cannot prove that a side effect did not happen.
            # Keep the same task addressable; process-local _INFLIGHT is not a replay fence.
            try:
                stale_ttl = max(60, int(os.environ.get("XCAGI_RELAY_RUNNING_TTL_SEC") or "900"))
            except (TypeError, ValueError):
                stale_ttl = 900
            stale_before = (
                (datetime.now(UTC) - timedelta(seconds=stale_ttl))
                .replace(microsecond=0)
                .isoformat()
            )
            db.execute(
                text(
                    """
                    UPDATE mobile_relay_tasks
                    SET status = 'unknown', updated_at = :now
                    WHERE relay_id = :relay_id AND status = 'running'
                      AND claimed_at IS NOT NULL AND claimed_at < :stale_before
                    """
                ),
                {"relay_id": relay_id.strip(), "now": now, "stale_before": stale_before},
            )
            rows = (
                db.execute(
                    text(
                        """
                        SELECT * FROM mobile_relay_tasks
                        WHERE relay_id = :relay_id AND status = 'queued'
                          AND created_by_user_id = :user_id
                        ORDER BY created_at ASC
                        LIMIT :limit
                        """
                    ),
                    {
                        "relay_id": relay_id.strip(),
                        "user_id": desktop.get("mobile_user_id"),
                        "limit": max(1, min(20, int(max_tasks))),
                    },
                )
                .mappings()
                .all()
            )
            tasks = []
            for row in rows:
                task = _row_dict(row)
                from app.application.super_employee.relay import claim_allowed

                if not claim_allowed(task):
                    db.execute(
                        text(
                            "UPDATE mobile_relay_tasks SET status = 'blocked', "
                            "result_json = :result, updated_at = :now "
                            "WHERE task_id = :task_id AND status = 'queued'"
                        ),
                        {
                            "task_id": task["task_id"],
                            "now": now,
                            "result": _json_dumps(
                                {
                                    "error_code": "canonical_runtime_required",
                                    "execution_started": False,
                                }
                            ),
                        },
                    )
                    continue
                claimed = db.execute(
                    text(
                        """
                        UPDATE mobile_relay_tasks
                        SET status = 'running', claimed_at = :now, updated_at = :now
                        WHERE task_id = :task_id AND status = 'queued'
                          AND created_by_user_id = :user_id
                          AND EXISTS (
                            SELECT 1 FROM mobile_relay_desktops d
                            WHERE d.relay_id = mobile_relay_tasks.relay_id
                              AND d.mobile_user_id = :user_id AND d.status = 'paired'
                          )
                        """
                    ),
                    {
                        "task_id": task["task_id"],
                        "now": now,
                        "user_id": desktop.get("mobile_user_id"),
                    },
                )
                if cast(CursorResult[Any], claimed).rowcount != 1:
                    continue
                task["status"] = "running"
                task["claimed_at"] = now
                tasks.append(task)
        return {
            "desktop": self.ports.public_desktop(desktop),
            "tasks": tasks,
            "task_count": len(tasks),
        }

    def complete_desktop_task(
        self,
        *,
        relay_id: str,
        desktop_token: str,
        task_id: str,
        status: str,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        now = _utc_now()
        requested_status = (status or "unknown").strip().lower()
        if requested_status == "done":
            requested_status = "completed"
        final_status = (
            requested_status
            if requested_status in {"completed", "failed", "blocked", "cancelled", "unknown"}
            else "unknown"
        )
        with self.ports.database() as db:
            self.ports.ensure_tables(db)
            desktop = self.ports.desktop_for_token(
                db, relay_id=relay_id, desktop_token=desktop_token
            )
            if not desktop:
                return None
            if str(desktop.get("desktop_public_key") or "").strip() and not (
                is_e2ee_envelope(result, require_epk=False, strict=True) or is_e2ee_error(result)
            ):
                raise ValueError("relay result must be end-to-end encrypted")
            identity = {
                "task_id": task_id.strip(),
                "relay_id": relay_id.strip(),
                "user_id": desktop.get("mobile_user_id"),
            }
            owned_receipt = text(
                """
                SELECT * FROM mobile_relay_tasks
                WHERE task_id = :task_id AND relay_id = :relay_id
                  AND created_by_user_id = :user_id
                  AND EXISTS (
                    SELECT 1 FROM mobile_relay_desktops d
                    WHERE d.relay_id = mobile_relay_tasks.relay_id
                      AND d.mobile_user_id = :user_id AND d.status = 'paired'
                  )
                """
            )
            original_row = db.execute(owned_receipt, identity).mappings().first()
            from app.application.super_employee.relay import result_matches

            if original_row is None or not result_matches(_row_dict(original_row), result, desktop):
                return None
            updated = db.execute(
                text(
                    """
                    UPDATE mobile_relay_tasks
                    SET status = :status,
                        result_json = :result_json,
                        completed_at = :completed_at,
                        updated_at = :now
                    WHERE task_id = :task_id AND relay_id = :relay_id
                      AND status NOT IN ('completed', 'failed', 'cancelled')
                      AND created_by_user_id = :user_id
                      AND EXISTS (
                        SELECT 1 FROM mobile_relay_desktops d
                        WHERE d.relay_id = mobile_relay_tasks.relay_id
                          AND d.mobile_user_id = :user_id AND d.status = 'paired'
                      )
                    """
                ),
                {
                    "status": final_status,
                    "result_json": _json_dumps(result or {}),
                    "now": now,
                    "completed_at": now
                    if final_status in {"completed", "failed", "cancelled"}
                    else None,
                    **identity,
                },
            )
            changed = cast(CursorResult[Any], updated).rowcount == 1
            # Pairing can change after the Python token/receipt checks, including
            # between a zero-row terminal UPDATE and this idempotent readback.
            row = db.execute(owned_receipt, identity).mappings().first()
            task_row = _row_dict(row) if row else None
            if not changed:
                return (
                    task_row
                    if task_row and task_row.get("status") in {"completed", "failed", "cancelled"}
                    else None
                )
        # 终态主动推送创建者手机（FCM + 离线队列轮询补发）——在 DB 事务收尾后再发，
        # 不让推送网络耗时拖住 complete 回写。此前任务完成只写库，手机要等下次打开
        # App 轮询才知道结果，"超级员工干完活"对老板完全无感。
        if task_row:
            self.ports.notify_task_creator(task_row)
        return task_row
