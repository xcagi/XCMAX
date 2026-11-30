"""SQLAlchemy commit observers preserve the original business transaction and data.

Bulk SQL/external writers are intentionally not inferred; bounded TTL queries repair
missed events. Nested rollbacks discard only their own pending identities.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, timedelta
from uuid import uuid4

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app.db.models.accounting import JournalEntry, JournalEntryLine
from app.db.models.agent import AgentRunRecord, AgentTaskRecord
from app.db.models.ai_employee import AiEmployeeProfile
from app.db.models.customer import Customer
from app.db.models.finance import FinancialTransaction
from app.db.models.inventory import InventoryTransaction
from app.db.models.local_file import LocalFileDocument
from app.db.models.mrp import ManufacturingOrder, ManufacturingOrderLine
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.purchase import (
    PurchaseInbound,
    PurchaseInboundItem,
    PurchaseOrder,
    PurchaseOrderItem,
    Supplier,
)
from app.db.models.sales import SalesOrder, SalesOrderItem
from app.db.models.user import User
from app.domain.task_lifecycle.observation import Observation
from app.request_active_mod_ctx import get_request_active_mod_id, normalize_active_mod_id
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)
_PENDING = "enterprise_committed_entity_identities"
_MODELS = {
    SalesOrder: ("order", "id", "sales_orders"),
    SalesOrderItem: ("order", "order_id", "sales_orders"),
    Customer: ("customer", "id", "customers"),
    AiEmployeeProfile: ("employee", "employee_id", "ai_employee_profiles"),
    AgentTaskRecord: ("task", "task_id", "agent_tasks"),
    FinancialTransaction: ("fund", "id", "financial_transactions"),
    JournalEntry: ("journal_entry", "id", "journal_entries"),
    JournalEntryLine: ("journal_entry", "entry_id", "journal_entries"),
    Supplier: ("supplier", "id", "suppliers"),
    PurchaseOrder: ("purchase_order", "id", "purchase_orders"),
    PurchaseOrderItem: ("purchase_order", "order_id", "purchase_orders"),
    PurchaseInbound: ("purchase_inbound", "id", "purchase_inbounds"),
    PurchaseInboundItem: ("purchase_inbound", "inbound_id", "purchase_inbounds"),
    InventoryTransaction: ("inventory", "id", "inventory_transactions"),
    ManufacturingOrder: ("production", "id", "manufacturing_orders"),
    ManufacturingOrderLine: ("production", "order_id", "manufacturing_orders"),
    LocalFileDocument: ("file", "id", "local_file_documents"),
}


def _source_mods(session, row) -> tuple[str, ...]:
    if isinstance(row, LocalFileDocument):
        return ("",)
    if isinstance(row, AiEmployeeProfile):
        # Host employee queries include owned profiles across Mods; a Mod query
        # is limited to its own profile. Both views must expire after a change.
        mod_id = row.mod_id or ""
        if not isinstance(mod_id, str) or normalize_active_mod_id(mod_id) != mod_id:
            return ("",)
        return tuple(dict.fromkeys(("", mod_id)))
    if isinstance(row, AgentTaskRecord):
        if not row.active_run_id:
            return ("",)
        payload = session.scalar(
            select(AgentRunRecord.payload_json).where(
                AgentRunRecord.run_id == row.active_run_id,
                AgentRunRecord.user_id == row.user_id,
            )
        )
        try:
            runtime = json.loads(payload)["metadata"]["runtime_context"]
            mod_id = (runtime.get("_mod_authorization") or {}).get("mod_id") or ""
            if (
                str(runtime.get("tenant_id") or "") != str(row.tenant_id)
                or not isinstance(mod_id, str)
                or normalize_active_mod_id(mod_id) != mod_id
                or str(runtime.get("mod_id") or "") != mod_id
            ):
                return ()
            return (mod_id,)
        except (ValueError, KeyError, TypeError, AttributeError):
            return ()
    return (get_request_active_mod_id(),)


def _capture(session, flush_context) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return
    pending = session.info.setdefault(_PENDING, {}).setdefault(transaction, {})
    for row in session.new | session.dirty | session.deleted:
        spec = _MODELS.get(type(row))
        if spec is None:
            continue
        tenant = getattr(row, "tenant_id", None)
        if isinstance(row, AiEmployeeProfile):
            tenant = session.scalar(select(User.tenant_id).where(User.id == row.owner_user_id))
        if isinstance(tenant, bool) or not str(tenant or "").isdigit() or int(str(tenant)) <= 0:
            continue
        entity_type, id_field, source = spec
        entity_id = str(getattr(row, id_field) or "")
        if not entity_id:
            continue
        inspected = inspect(row)
        history = {
            attr.key: attr.history
            for attr in inspected.attrs
            if attr.key in inspected.mapper.columns and attr.history.has_changes()
        }
        operation = (
            "deleted" if row in session.deleted else "created" if row in session.new else "updated"
        )
        if operation == "updated" and not history:
            continue
        before_known = (
            operation == "created"
            or bool(history)
            and all(change.deleted for change in history.values())
        )
        before = {name: list(change.deleted) for name, change in history.items()}
        after = {name: list(change.added) for name, change in history.items()}
        change = {
            "operation": operation,
            "table": inspected.mapper.local_table.name,
            "record": {
                column.key: str(getattr(row, column.key)) for column in inspected.mapper.primary_key
            },
            "fields": sorted(history),
            "before_known": before_known,
            "before_sha256": _change_digest(before) if before_known else None,
            "after_sha256": _change_digest(after if operation != "deleted" else {"deleted": True}),
        }
        for mod_id in _source_mods(session, row):
            key: tuple[object, ...] = (int(str(tenant)), mod_id, entity_type, entity_id)
            if isinstance(row, LocalFileDocument):
                key = (*key, _change_digest(change))
            identity = pending.setdefault(
                key,
                {
                    "tenant_id": int(str(tenant)),
                    "mod_id": mod_id,
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                    "source_table": source,
                    "changes": [],
                    "changes_complete": True,
                },
            )
            if len(identity["changes"]) < 100:
                identity["changes"].append(change)
            else:
                identity["changes_complete"] = False
            if isinstance(row, LocalFileDocument) and "_file_observation_log" not in identity:
                payload = {
                    **identity,
                    "owner_user_id": int(row.owner_user_id),
                    "grant_id": int(row.grant_id),
                    "document_id": row.document_id,
                    "sha256": row.sha256,
                    "size_bytes": row.size_bytes,
                    "mtime_ns": row.mtime_ns,
                    "status": "deleted" if row in session.deleted else row.status,
                }
                receipt = NeuroEventLog(
                    created_at=utc_now_naive(),
                    event_type="observation.file_changed",
                    domain="environment",
                    source="local_file_index",
                    correlation_id=entity_id,
                    payload=json.dumps(payload, sort_keys=True, ensure_ascii=False),
                    side_effect="observation_pending",
                )
                session.add(receipt)
                identity["_file_observation_log"] = receipt


def _finalize_file_observations(session, flush_context) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    for identity in session.info.get(_PENDING, {}).get(transaction, {}).values():
        receipt = identity.get("_file_observation_log")
        if receipt is not None and receipt.id is not None:
            _finalize_file_observation(receipt)


def _finalize_file_observation(receipt: NeuroEventLog) -> None:
    """Bind the shared envelope to its original SQL sequence, before commit."""
    payload = json.loads(receipt.payload)
    if "observation" in payload:
        return
    recorded = receipt.created_at.replace(tzinfo=UTC)
    observation = Observation(
        observation_id=f"obs.file.{uuid4().hex}",
        run_id="",
        task_id="",
        owner_id=str(payload["owner_user_id"]),
        tenant_id=str(payload["tenant_id"]),
        mod_id=str(payload["mod_id"]),
        turn_id="",
        source="environment",
        source_id=f"local_file_documents:{payload['entity_id']}",
        knowledge_kind="fact",
        trust="original_database_record",
        confidence_level="reported",
        evidence_refs=[
            {"kind": "database_record", "table": "neuro_event_log", "id": receipt.id},
            {
                "kind": "database_record",
                "table": "local_file_documents",
                "id": payload["entity_id"],
                "sha256": payload["sha256"],
            },
            {"kind": "authorization", "table": "local_file_grants", "id": payload["grant_id"]},
        ],
        observed_at=recorded.isoformat(),
        recorded_at=recorded.isoformat(),
        expires_at=(recorded + timedelta(minutes=5)).isoformat(),
        payload={**payload, "evidence_scope": "local_file_index_row"},
    ).to_dict()
    observation["sequence"] = receipt.id
    receipt.payload = json.dumps(
        {**payload, "observation": observation}, sort_keys=True, ensure_ascii=False
    )


def _change_digest(value) -> str:
    """Hash captured ORM values; never broadcast customer field contents."""
    normalized = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _committed(session) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    pending = session.info.get(_PENDING, {})
    identities = pending.pop(transaction, {})
    if transaction is not None and transaction.nested:
        parent = pending.setdefault(transaction.parent, {})
        for key, identity in identities.items():
            previous = parent.get(key)
            if previous is None:
                parent[key] = identity
                continue
            changes = previous["changes"] + identity["changes"]
            previous["changes_complete"] = (
                previous["changes_complete"]
                and identity["changes_complete"]
                and len(changes) <= 100
            )
            previous["changes"] = changes[:100]
        return
    session.info.pop(_PENDING, None)
    from app.neuro_bus.application_neuro_bridge import publish_neuro_event

    for identity in identities.values():
        try:
            receipt = identity.get("_file_observation_log")
            if receipt is not None:
                payload = {**json.loads(receipt.payload), "event_log_id": receipt.id}
                published = publish_neuro_event("observation.file_changed", payload, "environment")
            else:
                published = publish_neuro_event("enterprise.entity_changed", identity, "enterprise")
            if not published:
                logger.warning(
                    "enterprise state event unavailable; authoritative TTL refresh remains active"
                )
        except RECOVERABLE_ERRORS:
            # The transaction is committed. Publishing must not report it as failed.
            logger.warning("enterprise state event failed after business commit", exc_info=True)


def _rolled_back(session, previous_transaction) -> None:
    pending = session.info.get(_PENDING, {})
    for transaction in list(pending):
        ancestor = transaction
        while ancestor is not None:
            if ancestor is previous_transaction:
                pending.pop(transaction, None)
                break
            ancestor = ancestor.parent
    if not pending:
        session.info.pop(_PENDING, None)


def install_source_observer() -> None:
    for name, handler in (
        ("after_flush", _capture),
        ("after_flush_postexec", _finalize_file_observations),
        ("after_commit", _committed),
        ("after_soft_rollback", _rolled_back),
    ):
        if not event.contains(Session, name, handler):
            event.listen(Session, name, handler)
