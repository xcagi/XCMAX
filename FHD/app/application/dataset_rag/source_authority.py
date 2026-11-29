"""Bind source refresh to original host SQL authority, never caller metadata."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from app.application.dataset_rag.access_policy import (
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _has_dataset_permission,
)
from app.application.dataset_rag.models import DatasetAccessContext
from app.application.document_parsing.source_refresh import source_coordinates
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_host_db
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

AUTHORITY_KEY = "_source_refresh_authority"
AUTHORITY_EVENT = "observation.source_authorized"
logger = logging.getLogger(__name__)


def has_source_authority() -> bool:
    """Discovery reads the existing SQL grants without starting dataset writers."""
    with get_host_db() as db:
        return (
            db.query(NeuroEventLog.id)
            .filter(
                NeuroEventLog.event_type == AUTHORITY_EVENT,
                NeuroEventLog.source == "dataset_source_ingest",
                NeuroEventLog.side_effect == "source_authorized",
            )
            .first()
            is not None
        )


def _identity(*, storage_path: Path, dataset_id: str, tenant_id: str, metadata: dict) -> dict:
    coordinates = source_coordinates(metadata)
    return {
        "store_sha256": hashlib.sha256(str(storage_path.resolve()).encode()).hexdigest(),
        "dataset_id": dataset_id,
        "tenant_id": tenant_id,
        "source_sha256": hashlib.sha256(
            json.dumps(coordinates, ensure_ascii=False).encode()
        ).hexdigest(),
    }


def _current_access(
    actor_id: str, tenant_id: str, binding: dict, granted: frozenset[str]
) -> DatasetAccessContext | None:
    if not actor_id.isdigit() or not tenant_id.isdigit() or min(int(actor_id), int(tenant_id)) <= 0:
        return None
    from app.domain.shared_services.auth_service import get_auth_service
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

    try:
        user = _bound_actor(
            {
                "user_id": actor_id,
                "tenant_id": tenant_id,
                "_actor_authorization": binding,
            }
        )
    except AgentModAuthorizationError:
        return None
    if str(user.tenant_id or "") != tenant_id:
        return None
    permissions = frozenset(get_auth_service().get_user_permissions(user)) & granted
    context = DatasetAccessContext(
        actor_id=actor_id,
        tenant_id=tenant_id,
        permissions=permissions,
        source_authorization=binding,
    )
    return context if _has_dataset_permission(context, DATASET_WRITE_PERMISSION) else None


def bind_source_authority(
    metadata: dict[str, Any],
    *,
    storage_path: Path,
    dataset_id: str,
    tenant_id: str,
    access_context: DatasetAccessContext | dict[str, Any] | None,
) -> None:
    """Record a server-fetched source at the authorized remote-import boundary."""
    metadata.pop(AUTHORITY_KEY, None)
    context = _coerce_access_context(access_context)
    if (
        source_coordinates(metadata) is None
        or context is None
        or context.mod_id
        or context.tenant_id != tenant_id
        or metadata.get("source_auto_refresh") is False
    ):
        return
    try:
        if (
            _current_access(
                context.actor_id, tenant_id, context.source_authorization, context.permissions
            )
            is None
        ):
            return
        identity = {
            **_identity(
                storage_path=storage_path,
                dataset_id=dataset_id,
                tenant_id=tenant_id,
                metadata=metadata,
            ),
            "actor_id": context.actor_id,
            "actor_authorization": context.source_authorization,
            "permissions": sorted(context.permissions),
        }
        payload = json.dumps(identity, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with get_host_db() as db:
            row = (
                db.query(NeuroEventLog)
                .filter(
                    NeuroEventLog.event_type == AUTHORITY_EVENT,
                    NeuroEventLog.source == "dataset_source_ingest",
                    NeuroEventLog.correlation_id == digest,
                    NeuroEventLog.payload == payload,
                    NeuroEventLog.side_effect == "source_authorized",
                )
                .first()
            )
            if row is None:
                row = NeuroEventLog(
                    created_at=utc_now_naive(),
                    event_type=AUTHORITY_EVENT,
                    domain="environment",
                    source="dataset_source_ingest",
                    correlation_id=digest,
                    payload=payload,
                    side_effect="source_authorized",
                )
                db.add(row)
                db.flush()
            event_id = row.id
        metadata[AUTHORITY_KEY] = event_id
    except RECOVERABLE_ERRORS:
        # This optional observation must not turn a completed ingestion into a retry.
        logger.warning("source authority unavailable; automatic refresh remains blocked")


def retain_source_authority(
    metadata: dict,
    *,
    storage_path: Path,
    dataset_id: str,
    tenant_id: str,
    access_context: DatasetAccessContext | dict[str, Any] | None,
) -> None:
    """An inline document can retain an existing grant, never mint one from coordinates."""
    context = _coerce_access_context(access_context)
    if context is None or not context.source_authorization or context.mod_id:
        metadata.pop(AUTHORITY_KEY, None)
        return
    try:
        access = source_access(
            {"metadata": metadata, "tenant_id": tenant_id},
            storage_path=storage_path,
            dataset_id=dataset_id,
        )
        if (
            access is None
            or access.actor_id != context.actor_id
            or (
                _current_access(
                    context.actor_id, tenant_id, context.source_authorization, context.permissions
                )
                is None
            )
        ):
            metadata.pop(AUTHORITY_KEY, None)
    except RECOVERABLE_ERRORS:
        metadata.pop(AUTHORITY_KEY, None)


def source_access(
    snapshot: dict,
    *,
    storage_path: Path,
    dataset_id: str,
) -> DatasetAccessContext | None:
    """Resolve the SQL proof and current permission without trusting the document's claims."""
    metadata = snapshot.get("metadata") or {}
    event_id = metadata.get(AUTHORITY_KEY)
    if (
        type(event_id) is not int
        or event_id <= 0
        or source_coordinates(metadata) is None
        or metadata.get("source_auto_refresh") is False
    ):
        return None
    expected = _identity(
        storage_path=storage_path,
        dataset_id=dataset_id,
        tenant_id=str(snapshot.get("tenant_id") or ""),
        metadata=metadata,
    )
    with get_host_db() as db:
        row = db.get(NeuroEventLog, event_id)
        if row is None or (row.event_type, row.source, row.side_effect) != (
            AUTHORITY_EVENT,
            "dataset_source_ingest",
            "source_authorized",
        ):
            return None
        original = json.loads(row.payload)
    if not isinstance(original, dict) or any(original.get(k) != v for k, v in expected.items()):
        return None
    binding = original.get("actor_authorization")
    granted = original.get("permissions")
    if not isinstance(binding, dict) or not isinstance(granted, list):
        return None
    return _current_access(
        str(original.get("actor_id") or ""), expected["tenant_id"], binding, frozenset(granted)
    )
