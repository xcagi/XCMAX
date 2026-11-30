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
from datetime import UTC, datetime, timedelta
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
ROUTING_ACTIONS = ("reflex", "subconscious", "conscious")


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


def logged_propensity(row: dict[str, Any]) -> float | None:
    """Validate the recorded behavior distribution, without inventing exploration."""
    extra = row.get("extra")
    probabilities = extra.get("behavior_probabilities") if isinstance(extra, dict) else None
    if (
        row.get("action") not in ROUTING_ACTIONS
        or not isinstance(probabilities, list)
        or len(probabilities) != len(ROUTING_ACTIONS)
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 <= value <= 1
            for value in probabilities
        )
        or not math.isclose(sum(probabilities), 1.0, abs_tol=1e-9)
    ):
        return None
    selected = float(probabilities[ROUTING_ACTIONS.index(row["action"])])
    return selected if selected > 0 else None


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
        decomposition_attested: bool = False,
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
        row["decomposition_experience_eligible"] = bool(
            decomposition_attested and scope != "unscoped"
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
            "decomposition_experience_eligible": row["decomposition_experience_eligible"],
            "inserted": inserted,
        }

    def decomposition_experiences(
        self,
        scope: str,
        *,
        intent_sha256: str,
        available_actions: set[tuple[str, str]],
        rule_set_sha256: str,
        verify_source: Callable[[Any, dict[str, Any]], bool],
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Bounded retrieval from original SQL observations with current applicability.

        Retention expires a projection after 90 days; it does not delete original
        business or audit evidence. A source changed after readback must be graded
        again by the existing recovery tick before its pattern is reusable.
        """
        from app.db.models.agent import AgentRunRecord

        found, seen = [], set()
        with self.transaction() as db:
            records = db.scalars(
                select(NeuroEventLog)
                .where(
                    NeuroEventLog.event_type == EVENT_TYPE,
                    NeuroEventLog.source == scope,
                    NeuroEventLog.created_at >= datetime.now(UTC) - timedelta(days=90),
                )
                .order_by(NeuroEventLog.id.desc())
                .limit(500)
            )
            for record in records:
                try:
                    row = json.loads(record.payload)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("extra"), dict):
                    continue
                extra = row["extra"]
                if any(
                    not isinstance(extra.get(key), str)
                    for key in ("run_id", "user_id", "tenant_id", "mod_id")
                ):
                    continue
                projection = extra.get("decomposition_experience")
                if not isinstance(projection, dict):
                    continue
                nodes, actions = projection.get("nodes", []), projection.get("observed_actions", [])
                if (
                    not isinstance(nodes, list)
                    or not isinstance(actions, list)
                    or any(not isinstance(node, dict) for node in [*nodes, *actions])
                ):
                    continue
                try:
                    row_digest = digest(
                        {key: value for key, value in row.items() if key not in {"ts", "event_id"}}
                    )
                    projection_digest = digest(
                        {
                            key: value
                            for key, value in projection.items()
                            if key != "projection_sha256"
                        }
                    )
                except (ValueError, UnicodeEncodeError):
                    continue
                if (
                    row.get("decomposition_experience_eligible") is not True
                    or scope_for(extra) != scope
                    or extra.get("source") != "agent_run_sql_readback"
                    or projection.get("kind") not in {"success_pattern", "failure_pattern"}
                    or projection.get("rule_set_sha256") != rule_set_sha256
                    or projection.get("intent_sha256") != intent_sha256
                    or row_digest != record.correlation_id
                    or projection_digest != projection.get("projection_sha256")
                    or any(
                        not isinstance(node.get("tool_id"), str)
                        or not isinstance(node.get("action"), str)
                        or (node["tool_id"], node["action"]) not in available_actions
                        for node in [*nodes, *actions]
                    )
                ):
                    continue
                source = db.get(AgentRunRecord, extra.get("run_id"))
                if source is None:
                    continue
                try:
                    payload = json.loads(source.payload_json)
                    source_digest = digest(payload)
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError, UnicodeEncodeError):
                    continue
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("metadata", {}), dict
                ):
                    continue
                if (
                    source.user_id != extra.get("user_id")
                    or source.updated_at != projection.get("observed_at")
                    or source_digest != extra.get("source_payload_sha256")
                    or not verify_source(source, projection)
                ):
                    continue
                key = (projection.get("plan_sha256"), projection["status"])
                if key in seen:
                    continue
                seen.add(key)
                found.append(
                    {
                        **projection,
                        "source_event_id": row["event_id"],
                        "evidence_level": "FACT",
                        "evidence_scope": "verified_business_outcome_and_host_observations",
                        "permission_granted": False,
                    }
                )
                if len(found) >= max(1, min(limit, 20)):
                    break
        return found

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
