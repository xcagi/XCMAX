"""Learning projections and consumer checkpoints on the existing host SQL ledger.

NeuroEventLog contains the observations; the shared lifecycle idempotency and
checkpoint records contain delivery/control state. No business task is executed
or marked successful here. Only the application readback can attest a sample.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from typing import cast as type_cast

from sqlalchemy import JSON, Float, and_, case, cast, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.dml import Insert

from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord

EVENT_TYPE = "learning.routing_feedback.v1"
MODULE = "neuro.learning.v1"
SOURCE_MODULE = "neuro.learning.source.v1"
STATE_MODULE = "neuro.learning.consumer.v1"


def canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def valid_features(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 16
        and all(
            isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(item)
            for item in value
        )
    )


def scope_for(extra: dict[str, Any]) -> str:
    """A missing owner is quarantined, never folded into a tenant's training set."""
    identity = [str(extra.get(key) or "") for key in ("tenant_id", "user_id", "mod_id")]
    return digest(identity) if identity[1] else "unscoped"


def insert_once(session: Session, model: Any, values: dict[str, Any]) -> bool:
    dialect = session.get_bind().dialect.name
    statement: Insert
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        statement = sqlite_insert(model).values(**values).on_conflict_do_nothing()
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        statement = pg_insert(model).values(**values).on_conflict_do_nothing()
    else:
        raise ValueError("learning ledger requires the host SQLite or PostgreSQL database")
    result = type_cast(CursorResult, session.execute(statement))
    return result.rowcount == 1


class LearningStore:
    def __init__(self, session_factory: Callable[[], Session] | None = None) -> None:
        self._factory = session_factory

    @contextmanager
    def transaction(self):
        if self._factory is None:
            from app.db import HostSessionLocal

            factory = HostSessionLocal
        else:
            factory = self._factory
        with factory() as session, session.begin():
            yield session

    def append(
        self,
        row: dict[str, Any],
        *,
        session: Session | None = None,
        attested: bool = False,
        blocked_reason: str = "",
        decision_bound: bool = False,
    ) -> dict[str, Any]:
        if session is None:
            with self.transaction() as db:
                return self.append(row, session=db, attested=False)
        row = dict(row)
        extra = dict(row.get("extra") or {})
        scope = scope_for(extra)
        row["extra"] = extra
        row["scope"] = scope
        row["decision_bound"] = decision_bound
        row["eligible"] = bool(
            attested and scope != "unscoped" and valid_features(row.get("features"))
        )
        # Caller assertions never confer eligibility. IDs exclude wall time so
        # re-reading the same committed source after a crash is idempotent.
        event_id = digest(
            {key: value for key, value in row.items() if key not in {"ts", "event_id"}}
        )
        row["event_id"] = event_id
        row.setdefault("ts", time.time())
        inserted = insert_once(
            session,
            TaskLifecycleIdempotency,
            {
                "module": MODULE,
                "tenant_id": scope,
                "idem_key": event_id,
                "fingerprint": event_id,
                "task_id": str(extra.get("task_id") or row.get("trace_id") or event_id),
            },
        )
        if inserted:
            session.add(
                NeuroEventLog(
                    created_at=datetime.now(UTC),
                    event_type=EVENT_TYPE,
                    domain="neuro.learning",
                    source=scope,
                    correlation_id=event_id,
                    payload=canonical(row),
                    side_effect="learning_routing_decision"
                    if decision_bound
                    else "learning_sample"
                    if row["eligible"]
                    else "learning_" + blocked_reason
                    if blocked_reason
                    in {"missing_routing_decision", "independent_result_unavailable"}
                    else "learning_observation",
                )
            )
        return {
            "ok": True,
            "event_id": event_id,
            "scope": scope,
            "eligible": row["eligible"],
            "inserted": inserted,
        }

    def statistics(self) -> dict[str, int]:
        with self.transaction() as db:
            counts = dict(
                db.execute(
                    select(NeuroEventLog.side_effect, func.count())
                    .where(
                        NeuroEventLog.event_type == EVENT_TYPE,
                    )
                    .group_by(NeuroEventLog.side_effect)
                ).all()
            )
            return {
                "verified_samples": int(counts.get("learning_sample", 0)),
                "blocked_source_errors": int(
                    db.scalar(
                        select(func.count())
                        .select_from(TaskLifecycleRecord)
                        .where(TaskLifecycleRecord.module == "neuro.learning.source-error.v1")
                    )
                    or 0
                ),
                "blocked_missing_routing_decision": int(
                    counts.get("learning_missing_routing_decision", 0)
                ),
                "blocked_independent_result_unavailable": int(
                    counts.get("learning_independent_result_unavailable", 0)
                ),
                "unverified_observations": int(counts.get("learning_observation", 0)),
            }

    def scopes(self, *, limit: int = 5) -> list[str]:
        with self.transaction() as db:
            body = TaskLifecycleRecord.body_json
            last_observed: ColumnElement[Any]
            lease_until: ColumnElement[Any]
            offset: ColumnElement[Any]
            if db.get_bind().dialect.name == "sqlite":
                last_observed = func.json_extract(body, "$.last_observed")
                lease_until = func.json_extract(body, "$.lease_until")
                offset = func.json_extract(body, "$.offset")
            else:
                last_observed = cast(
                    func.json_extract_path_text(cast(body, JSON), "last_observed"), Float
                )
                lease_until = cast(
                    func.json_extract_path_text(cast(body, JSON), "lease_until"), Float
                )
                offset = cast(func.json_extract_path_text(cast(body, JSON), "offset"), Float)
            # Durable oldest observation first: a busy tenant cannot permanently
            # occupy the first page. Pending sources take priority, with bounded
            # work and the same fairness order within that group.
            latest = func.max(NeuroEventLog.id)
            return list(
                db.scalars(
                    select(NeuroEventLog.source)
                    .outerjoin(
                        TaskLifecycleRecord,
                        and_(
                            TaskLifecycleRecord.module == STATE_MODULE,
                            TaskLifecycleRecord.tenant_id == NeuroEventLog.source,
                            TaskLifecycleRecord.task_id == "routing",
                        ),
                    )
                    .where(
                        NeuroEventLog.event_type == EVENT_TYPE,
                        NeuroEventLog.source != "unscoped",
                        NeuroEventLog.side_effect == "learning_sample",
                        func.coalesce(lease_until, 0) <= time.time(),
                    )
                    .group_by(NeuroEventLog.source, body)
                    .order_by(
                        case((latest > func.coalesce(offset, 0), 0), else_=1),
                        func.coalesce(last_observed, 0),
                        NeuroEventLog.source,
                    )
                    .limit(max(1, min(limit, 100)))
                )
            )

    def state(self, scope: str) -> dict[str, Any]:
        with self.transaction() as db:
            record = db.get(TaskLifecycleRecord, (STATE_MODULE, scope, "routing"))
            return json.loads(record.body_json) if record else {}

    def claim(self, scope: str, *, lease_seconds: float = 300) -> tuple[str, dict[str, Any]] | None:
        now = time.time()
        with self.transaction() as db:
            insert_once(
                db,
                TaskLifecycleRecord,
                {
                    "module": STATE_MODULE,
                    "tenant_id": scope,
                    "task_id": "routing",
                    "body_json": "{}",
                },
            )
            record = db.get(TaskLifecycleRecord, (STATE_MODULE, scope, "routing"))
            if record is None:
                return None
            previous = record.body_json
            state = json.loads(previous)
            if float(state.get("lease_until") or 0) > now:
                return None
            token = uuid.uuid4().hex
            state.update(lease_token=token, lease_until=now + lease_seconds)
            changed = db.execute(
                update(TaskLifecycleRecord)
                .where(
                    TaskLifecycleRecord.module == STATE_MODULE,
                    TaskLifecycleRecord.tenant_id == scope,
                    TaskLifecycleRecord.task_id == "routing",
                    TaskLifecycleRecord.body_json == previous,
                )
                .values(body_json=canonical(state))
            ).rowcount
            return (token, state) if changed == 1 else None

    def checkpoint(
        self, scope: str, token: str, state: dict[str, Any], *, release: bool = False
    ) -> None:
        with self.transaction() as db:
            record = db.get(TaskLifecycleRecord, (STATE_MODULE, scope, "routing"))
            if record is None:
                raise ValueError("learning checkpoint missing")
            previous = record.body_json
            current = json.loads(previous)
            if (
                current.get("lease_token") != token
                or float(current.get("lease_until") or 0) <= time.time()
            ):
                raise ValueError("learning consumer lease changed")
            body = dict(state, lease_token=token, lease_until=current["lease_until"])
            if release:
                body.update(lease_token="", lease_until=0)
            changed = db.execute(
                update(TaskLifecycleRecord)
                .where(
                    TaskLifecycleRecord.module == STATE_MODULE,
                    TaskLifecycleRecord.tenant_id == scope,
                    TaskLifecycleRecord.task_id == "routing",
                    TaskLifecycleRecord.body_json == previous,
                )
                .values(body_json=canonical(body))
            ).rowcount
            if changed != 1:
                raise ValueError("learning consumer checkpoint conflict")

    def samples(self, scope: str, offset: int, *, limit: int = 500) -> list[dict[str, Any]]:
        with self.transaction() as db:
            records = db.scalars(
                select(NeuroEventLog)
                .where(
                    NeuroEventLog.event_type == EVENT_TYPE,
                    NeuroEventLog.source == scope,
                    NeuroEventLog.id > offset,
                )
                .order_by(NeuroEventLog.id)
                .limit(limit)
            )
            return [dict(json.loads(row.payload), sequence=row.id) for row in records]

    def backlog(self, scope: str, offset: int) -> int:
        with self.transaction() as db:
            return int(
                db.scalar(
                    select(func.count())
                    .select_from(NeuroEventLog)
                    .where(
                        NeuroEventLog.event_type == EVENT_TYPE,
                        NeuroEventLog.source == scope,
                        NeuroEventLog.id > offset,
                    )
                )
                or 0
            )


def get_learning_store() -> LearningStore:
    return LearningStore()
