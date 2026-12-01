"""本机文件观测事件（``observation.file_changed``）的消费与恢复。

只接受已落盘 SQL 回执中的原证据，不修改来源事实；与 ``paths`` 的路径边界
职责分离，避免把事件消费混入只读授权模块。
"""

from __future__ import annotations

import json

from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_host_db

FILE_EVENT = "observation.file_changed"


def _acknowledge(db, row: NeuroEventLog, payload: dict | None = None) -> bool:
    if row.event_type != FILE_EVENT or row.source != "local_file_index":
        return False
    original = json.loads(row.payload)
    if payload is not None and payload != {**original, "event_log_id": row.id}:
        return False
    # Atomic acknowledgement of the exact original evidence. Duplicate signals
    # and competing startup consumers cannot modify source facts or run tools.
    return bool(
        db.query(NeuroEventLog)
        .filter(
            NeuroEventLog.id == row.id,
            NeuroEventLog.payload == row.payload,
            NeuroEventLog.side_effect == "observation_pending",
        )
        .update({"side_effect": "observation_consumed"}, synchronize_session=False)
    )


def consume_file_observation(event) -> bool:
    payload = event.payload
    if event.event_type != FILE_EVENT or not isinstance(payload, dict):
        return False
    identity = payload.get("event_log_id")
    if type(identity) is not int or identity <= 0:
        return False
    with get_host_db() as db:
        row = db.get(NeuroEventLog, identity)
        return bool(row is not None and _acknowledge(db, row, payload))


def reconcile_file_observations(*, limit: int = 100) -> int:
    """A process restart or bus outage reads the same pending SQL receipts."""
    with get_host_db() as db:
        rows = (
            db.query(NeuroEventLog)
            .filter(
                NeuroEventLog.event_type == FILE_EVENT,
                NeuroEventLog.source == "local_file_index",
                NeuroEventLog.side_effect == "observation_pending",
            )
            .order_by(NeuroEventLog.id)
            .limit(max(1, min(int(limit), 200)))
        )
        return sum(_acknowledge(db, row) for row in rows)


def register_file_observation_consumer(bus) -> None:
    current = getattr(bus, "_local_file_observation_subscription", None)
    if current is not None and bus.has_subscription(current):
        return
    bus._local_file_observation_subscription = bus.subscribe(
        FILE_EVENT, consume_file_observation, is_async=False
    )
