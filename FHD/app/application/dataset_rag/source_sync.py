"""One bounded observation batch on existing dataset writes and SQL checkpoints."""

from __future__ import annotations

import copy
import json
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from app.application.dataset_rag.document_acl import document_visible_to
from app.application.dataset_rag.models import _source_synced_at
from app.application.dataset_rag.source_authority import AUTHORITY_KEY, source_access
from app.application.document_parsing.source_refresh import source_coordinates
from app.db.session import get_host_db
from app.infrastructure.document_parsing.request_budget import source_request_budget
from app.utils.operational_errors import RECOVERABLE_ERRORS

MODULE = "observation.source_sync"


def _claim(snapshot: dict) -> tuple[dict, dict] | None:
    key = {
        "m": MODULE,
        "t": str(snapshot["tenant_id"]),
        "id": f"{snapshot['metadata'][AUTHORITY_KEY]}:{snapshot['document_id']}",
    }
    now = time.time()
    with get_host_db() as db:
        db.execute(
            text(
                "INSERT INTO task_lifecycle_records(module,tenant_id,task_id,body_json) "
                "VALUES (:m,:t,:id,'{}') ON CONFLICT(module,tenant_id,task_id) DO NOTHING"
            ),
            key,
        )
        previous = db.execute(
            text(
                "SELECT body_json FROM task_lifecycle_records "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id"
            ),
            key,
        ).scalar_one()
        state = json.loads(previous)
        if (
            max(float(state.get("lease_until") or 0), float(state.get("next_attempt_at") or 0))
            > now
        ):
            return None
        state.update(token=uuid.uuid4().hex, lease_until=now + 120, last_attempt_at=now)
        key["body"] = json.dumps(state, sort_keys=True)
        updated = db.execute(
            text(
                "UPDATE task_lifecycle_records SET body_json=:body "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id AND body_json=:previous "
                "RETURNING task_id"
            ),
            {**key, "previous": previous},
        ).first()
        return (key, state) if updated is not None else None


def _finish(key: dict, state: dict, result: dict, *, hours: float) -> None:
    success = result.get("success") is True
    attempts = 0 if success else int(state.get("failed_attempts") or 0) + 1
    now = time.time()
    state.update(
        lease_until=0,
        failed_attempts=attempts,
        next_attempt_at=now
        + (hours * 3600 if success else min(300 * 2 ** min(attempts - 1, 7), 86400)),
        last_status="observed" if success else "unknown",
        last_error="" if success else str(result.get("error_code") or "source_unavailable"),
    )
    if success:
        state["last_success_at"] = now
    with get_host_db() as db:
        db.execute(
            text(
                "UPDATE task_lifecycle_records SET body_json=:next "
                "WHERE module=:m AND tenant_id=:t AND task_id=:id AND body_json=:body"
            ),
            {**key, "next": json.dumps(state, sort_keys=True)},
        )


def _lease_valid(key: dict) -> bool:
    with get_host_db() as db:
        return (
            db.execute(
                text(
                    "SELECT task_id FROM task_lifecycle_records "
                    "WHERE module=:m AND tenant_id=:t AND task_id=:id AND body_json=:body"
                ),
                key,
            ).first()
            is not None
            and float(json.loads(key["body"])["lease_until"]) > time.time()
        )


def refresh_authorized_sources(
    service: Any,
    *,
    max_age_hours: float,
    limit_per_dataset: int,
    total_limit: int = 50,
    stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    stopped = stopped or (lambda: False)
    cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
    with service._repository.lock:
        latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for dataset_id, collection in service._repository.datasets.items():
            for document in collection.documents.values():
                if source_coordinates(document.metadata) is None:
                    continue
                source_key = (dataset_id, document.tenant_id, document.source)
                previous = latest.get(source_key)
                if previous is None or (document.version, document.document_id) > (
                    previous["version"],
                    previous["document_id"],
                ):
                    latest[source_key] = copy.deepcopy(document.to_dict())
        snapshots = [(identity[0], document) for identity, document in latest.items()]
    totals = dict.fromkeys(
        ("processed", "changed", "unchanged", "failed", "fresh", "blocked", "deferred"), 0
    )
    processed: Counter[str] = Counter()
    for dataset_id, snapshot in sorted(
        snapshots,
        key=lambda item: (
            str((item[1].get("metadata") or {}).get("last_source_sync_at") or ""),
            item[0],
            item[1]["document_id"],
        ),
    ):
        if stopped() or totals["processed"] >= max(1, min(total_limit, 50)):
            break
        metadata = snapshot["metadata"]
        if metadata.get("source_auto_refresh") is False:
            continue
        synced = _source_synced_at(metadata)
        if synced is not None and synced >= cutoff:
            totals["fresh"] += 1
            continue
        if processed[dataset_id] >= max(1, min(limit_per_dataset, 50)):
            continue
        try:
            access = source_access(
                snapshot, storage_path=service._repository.storage_path, dataset_id=dataset_id
            )
        except RECOVERABLE_ERRORS:
            totals["blocked"] += 1
            continue
        if access is None or not document_visible_to(metadata, access):
            totals["blocked"] += 1
            continue
        claim = _claim(snapshot)
        if claim is None:
            totals["deferred"] += 1
            continue
        key, state = claim
        try:
            with source_request_budget(
                seconds=20, stopped=stopped, write_allowed=lambda: _lease_valid(key)
            ):
                outcome = service.refresh_document(
                    dataset_id,
                    snapshot["document_id"],
                    tenant_id=access.tenant_id,
                    access_context=access,
                    automatic=True,
                )
        except RECOVERABLE_ERRORS as exc:
            outcome = {"success": False, "error_code": type(exc).__name__}
        _finish(key, state, outcome, hours=max_age_hours)
        processed[dataset_id] += 1
        totals["processed"] += 1
        if outcome.get("success") is not True:
            totals["failed"] += 1
        else:
            totals["changed" if outcome.get("changed") else "unchanged"] += 1
    return {
        **totals,
        "datasets": len(processed),
        "max_age_hours": max_age_hours,
        "status": "blocked" if totals["blocked"] else "error" if totals["failed"] else "ok",
    }
