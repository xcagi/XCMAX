"""Read committed Agent evidence into NeuroBus learning; never execute a task."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Float, cast, exists, func, select, update

from app.db.models.agent import AgentRunRecord
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES, SUCCEEDED_STATES
from app.infrastructure.neuro_learning import (
    SOURCE_MODULE,
    LearningStore,
    canonical,
    digest,
    get_learning_store,
    insert_once,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _source_key(record: AgentRunRecord) -> str:
    return record.run_id


def _object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("learning source metadata is not an object")
    return value


def record_routing_decision_for_run(
    *,
    identity: dict[str, Any],
    text: str,
    processor: str,
    features: list[float],
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    """Freeze a real router choice only for an already authorized original run.

    The caller owns routing; this function does not add a routing round to Codex.
    Completed task outcomes cannot retroactively manufacture their decisions.
    """
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    if (
        not identity.get("run_id")
        or not identity.get("user_id")
        or not policy.get("policy_version")
    ):
        return None
    store = get_learning_store()
    with store.transaction() as db:
        record = db.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.run_id == identity["run_id"],
                AgentRunRecord.user_id == identity["user_id"],
            )
            .with_for_update()
        )
        run = _record_to_run(record) if record is not None else None
        if (
            run is None
            or run.status not in {"queued", "running"}
            or run.message != text
            or (tenant_id_of_run(run), mod_id_of_run(run))
            != (str(identity.get("tenant_id") or ""), str(identity.get("mod_id") or ""))
        ):
            return None
        return store.append(
            {
                "trace_id": run.run_id,
                "features": features,
                "action": processor,
                "outcome": "routing_decision",
                "extra": {
                    "source": "cognitive_router_decision",
                    "run_id": run.run_id,
                    "user_id": run.user_id,
                    "tenant_id": tenant_id_of_run(run),
                    "mod_id": mod_id_of_run(run),
                    "input_sha256": digest(text),
                    "policy_version": policy["policy_version"],
                    "weights_sha256": policy.get("weights_sha256"),
                    "behavior_probabilities": policy.get("behavior_probabilities"),
                    "assignment_probability": policy.get("assignment_probability", 1.0),
                    "release_epoch": policy.get("release_epoch", ""),
                },
            },
            session=db,
            decision_bound=True,
        )


def _record_committed_run(store: LearningStore, db, record: AgentRunRecord) -> dict[str, Any]:
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.agent_orchestrator.task_models import (
        mod_id_of_run,
        task_from_run,
        tenant_id_of_run,
    )
    from app.domain.task_lifecycle.results import (
        execution_result_error,
        verification_supports_business_completion,
    )
    from app.neuro_bus.routing.features import build_routing_features

    run = _record_to_run(record)
    if run is None or (run.run_id, run.user_id, run.status) != (
        record.run_id,
        record.user_id,
        record.status,
    ):
        raise ValueError("learning source does not match committed run identity")
    if run.status not in AGENT_TERMINAL_STATES:
        return {"ok": False, "reason": "source_not_terminal"}
    runtime = _object(run.metadata.get("runtime_context"))
    routing = _object(run.metadata.get("routing_decision"))
    for call in run.tool_calls:
        _object(call.metadata.get("verification_contract"))
        _object(call.metadata.get("verification"))
    report = summarize_verification(run)
    completed = run.status in SUCCEEDED_STATES
    quality = None
    if run.intent == "xiaox.runtime":
        from app.application.agent_orchestrator.trace_observation import grade_trace

        # Recompute 009's frozen goal/trace contract on this same original SQL
        # snapshot. A cached PASS, producer reward or inferred action is no proof.
        quality = grade_trace(run)
    independent = (
        quality.get("status") == "PASS"
        and quality.get("metrics", {}).get("verified_business_receipts", 0) > 0
        if quality is not None
        else report.get("accepted") is True
        and report.get("independently_verified_steps", 0) > 0
        and verification_supports_business_completion(report)
    )
    verified = completed and independent and not execution_result_error(run.final_output)
    # A confirmed tool failure is a negative outcome. Unknown execution, model
    # assertions, and an unverified completion cannot become training labels.
    failed = False
    if run.status == "failed" and len(run.steps) == len(run.tool_calls) == 1:
        from app.infrastructure.xiaox.receipts import _failed_execution_receipt

        failed = _failed_execution_receipt(run, run.steps[0], run.tool_calls[0]) is not None
    task = task_context_of(run)
    identity = task_from_run(run)
    processor = str(routing.get("processor") or "")
    decision_id = str(routing.get("event_id") or "")
    decision = (
        db.scalar(
            select(NeuroEventLog).where(
                NeuroEventLog.event_type == "learning.routing_feedback.v1",
                NeuroEventLog.correlation_id == decision_id,
                NeuroEventLog.side_effect == "learning_routing_decision",
            )
        )
        if decision_id
        else None
    )
    decision_payload = _object(json.loads(decision.payload)) if decision is not None else {}
    original = _object(decision_payload.get("extra"))
    attributable = bool(
        processor in {"reflex", "subconscious", "conscious"}
        and decision_payload.get("decision_bound") is True
        and decision_payload.get("event_id") == decision_id
        and digest(
            {key: value for key, value in decision_payload.items() if key not in {"ts", "event_id"}}
        )
        == decision_id
        and decision_payload.get("outcome") == "routing_decision"
        and decision_payload.get("action") == processor
        and str(original.get("user_id") or "") == run.user_id
        and str(original.get("tenant_id") or "") == tenant_id_of_run(run)
        and str(original.get("mod_id") or "") == mod_id_of_run(run)
        and original.get("run_id") == run.run_id
        and original.get("input_sha256") == digest(run.message)
        and original.get("policy_version") == routing.get("policy_version")
    )
    evidence = {
        "status": run.status,
        "verification": report,
        "output_sha256": digest(run.final_output),
        "calls": [
            {
                "call_id": c.call_id,
                "status": c.status,
                "error": c.error,
                "output_sha256": digest(c.output),
                "contract_sha256": (c.metadata.get("verification_contract") or {}).get(
                    "contract_sha256"
                ),
                "report_sha256": (c.metadata.get("verification") or {}).get("report_sha256"),
            }
            for c in run.tool_calls
        ],
    }
    if quality is not None:
        evidence["trace_quality"] = quality
    extra = {
        "source": "agent_run_sql_readback",
        "run_id": run.run_id,
        "task_id": identity.task_id,
        "root_run_id": identity.root_run_id,
        "turn_id": str(task.get("turn_id") or runtime.get("turn_id") or ""),
        "user_id": run.user_id,
        "tenant_id": tenant_id_of_run(run),
        "mod_id": mod_id_of_run(run),
        "evidence_sha256": digest(evidence),
        "verification_status": report["status"],
        "model_versions": [{"model": c.model, "provider": c.provider} for c in run.llm_calls],
        "tool_versions": [
            {"tool_id": c.tool_id, "action": c.action, "version": c.metadata.get("tool_version")}
            for c in run.tool_calls
        ],
        "policy_version": str(original.get("policy_version") or "") if attributable else "",
        "decision_event_id": decision_id if attributable else "",
        "release_epoch": original.get("release_epoch", "") if attributable else "",
        "behavior_probabilities": original.get("behavior_probabilities") if attributable else None,
        "routing_attribution": "verified" if attributable else "missing_routing_decision",
        "independent": bool(verified or failed),
    }
    if quality is not None:
        extra.update(
            trace_quality_status=quality.get("status"), trace_quality_sha256=quality.get("sha256")
        )
    result = store.append(
        {
            "trace_id": run.run_id,
            "features": decision_payload.get("features")
            if attributable
            else build_routing_features(run.message),
            "action": processor,
            "latency_ms": None,
            "outcome": "feedback:task_outcome",
            "reward": 1.0 if verified else 0.0 if failed else None,
            "sla_hit": None,
            "success": True if verified else False if failed else None,
            "extra": extra,
        },
        session=db,
        attested=bool((verified or failed) and attributable),
        blocked_reason="missing_routing_decision"
        if (verified or failed) and not attributable
        else "independent_result_unavailable"
        if not (verified or failed)
        else "",
    )
    insert_once(
        db,
        TaskLifecycleIdempotency,
        {
            "module": SOURCE_MODULE,
            "tenant_id": record.user_id,
            "idem_key": _source_key(record),
            "fingerprint": record.updated_at,
            "task_id": run.run_id,
        },
    )
    db.execute(
        update(TaskLifecycleIdempotency)
        .where(
            TaskLifecycleIdempotency.module == SOURCE_MODULE,
            TaskLifecycleIdempotency.tenant_id == record.user_id,
            TaskLifecycleIdempotency.idem_key == _source_key(record),
            TaskLifecycleIdempotency.fingerprint < record.updated_at,
        )
        .values(fingerprint=record.updated_at)
    )
    return {
        **result,
        "reason": "sample_recorded"
        if result["eligible"]
        else "missing_routing_decision"
        if not attributable
        else "independent_result_unavailable",
    }


def record_verified_run_feedback(*, run_id: str, user_id: str) -> dict[str, Any]:
    """Reload the exact owner's original SQL receipt; assertions are not inputs."""
    store = get_learning_store()
    with store.transaction() as db:
        record = db.scalar(
            select(AgentRunRecord).where(
                AgentRunRecord.run_id == run_id,
                AgentRunRecord.user_id == user_id,
            )
        )
        if record is None:
            return {"ok": False, "reason": "source_not_found"}
        return _record_committed_run(store, db, record)


def reconcile_verified_run_feedback(*, limit: int = 50) -> dict[str, Any]:
    """Recover a crash after task commit, with sample and source ACK in one UoW."""
    store = get_learning_store()
    with store.transaction() as db:
        failure_body = TaskLifecycleRecord.body_json
        if db.get_bind().dialect.name == "sqlite":
            source_version = func.json_extract(failure_body, "$.source_version")
            retry_after = func.json_extract(failure_body, "$.retry_after")
        else:
            source_version = func.json_extract_path_text(cast(failure_body, JSON), "source_version")
            retry_after = func.json_extract_path_text(cast(failure_body, JSON), "retry_after")
        deferred = exists(
            select(TaskLifecycleRecord.task_id).where(
                TaskLifecycleRecord.module == "neuro.learning.source-error.v1",
                TaskLifecycleRecord.tenant_id == AgentRunRecord.user_id,
                TaskLifecycleRecord.task_id == AgentRunRecord.run_id,
                source_version == AgentRunRecord.updated_at,
                cast(retry_after, Float) > time.time(),
            )
        )
        acknowledged = exists(
            select(TaskLifecycleIdempotency.idem_key).where(
                TaskLifecycleIdempotency.module == SOURCE_MODULE,
                TaskLifecycleIdempotency.tenant_id == AgentRunRecord.user_id,
                TaskLifecycleIdempotency.idem_key == AgentRunRecord.run_id,
                TaskLifecycleIdempotency.fingerprint == AgentRunRecord.updated_at,
            )
        )
        records = list(
            db.scalars(
                select(AgentRunRecord)
                .where(
                    AgentRunRecord.status.in_(AGENT_TERMINAL_STATES),
                    ~acknowledged,
                    ~deferred,
                )
                .order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
                .limit(max(1, min(limit, 500)))
            )
        )
        results = []
        source_errors = 0
        for row in records:
            try:
                with db.begin_nested():
                    result = _record_committed_run(store, db, row)
                results.append(result)
                failure = db.get(
                    TaskLifecycleRecord, ("neuro.learning.source-error.v1", row.user_id, row.run_id)
                )
                if failure is not None:
                    db.delete(failure)
            except (ValueError, UnicodeDecodeError) as exc:
                # Data errors are quarantined per source; an unavailable DB
                # still aborts the batch. A bad historic receipt cannot starve
                # unrelated tenants or acquire a successful source ACK.
                source_errors += 1
                failure = db.get(
                    TaskLifecycleRecord, ("neuro.learning.source-error.v1", row.user_id, row.run_id)
                )
                previous = json.loads(failure.body_json) if failure else {}
                attempts = int(previous.get("attempts") or 0) + 1
                body = canonical(
                    {
                        "source_version": row.updated_at,
                        "error": type(exc).__name__,
                        "attempts": attempts,
                        "retry_after": time.time() + min(3600, 30 * 2 ** min(attempts, 7)),
                    }
                )
                if failure is not None:
                    failure.body_json = body
                else:
                    insert_once(
                        db,
                        TaskLifecycleRecord,
                        {
                            "module": "neuro.learning.source-error.v1",
                            "tenant_id": row.user_id,
                            "task_id": row.run_id,
                            "body_json": body,
                        },
                    )
        return {
            "observed": len(records),
            "acknowledged": len(results),
            "inserted": sum(bool(r.get("inserted")) for r in results),
            "eligible": sum(bool(r.get("eligible")) for r in results),
            "missing_routing_decision": sum(
                r.get("reason") == "missing_routing_decision" for r in results
            ),
            "source_errors": source_errors,
        }


def migrate_legacy_feedback(path: Path, *, limit: int = 500) -> dict[str, Any]:
    """Import a bounded complete JSONL batch; checkpoint only after SQL commit.

    Historic logs are observations, not independent business evidence. Rotation
    reimports idempotently; an incomplete final line stays behind the cursor.
    """
    if not path.is_file():
        return {"imported": 0, "pending": False}
    store = get_learning_store()
    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
    with store.transaction() as db:
        insert_once(
            db,
            TaskLifecycleRecord,
            {
                "module": "neuro.learning.import.v1",
                "tenant_id": "host",
                "task_id": key,
                "body_json": "{}",
            },
        )
        record = db.get(
            TaskLifecycleRecord, ("neuro.learning.import.v1", "host", key), with_for_update=True
        )
        if record is None:
            raise ValueError("legacy feedback checkpoint missing")
        state = json.loads(record.body_json)
        stat = path.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        offset = int(state.get("offset") or 0)
        reset = identity != state.get("file_identity") or stat.st_size < offset
        with path.open("rb") as prefix_stream:
            prefix_size = int(state.get("prefix_size") or 0)
            if prefix_size and hashlib.sha256(
                prefix_stream.read(prefix_size)
            ).hexdigest() != state.get("prefix_sha256"):
                reset = True
        if reset:
            offset = 0
        imported = 0
        with path.open("rb") as stream:
            stream.seek(offset)
            for _ in range(max(1, min(limit, 500))):
                line = stream.readline(1024 * 1024 + 1)
                if len(line) > 1024 * 1024:
                    raise ValueError("legacy feedback row exceeds 1 MiB")
                if not line or not line.endswith(b"\n"):
                    break
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("legacy feedback row is not an object")
                    if not isinstance(row.get("extra", {}), dict):
                        raise ValueError("legacy feedback metadata is not an object")
                    canonical(row).encode("utf-8")
                except (ValueError, UnicodeDecodeError, UnicodeEncodeError):
                    row = {
                        "outcome": "legacy.invalid",
                        "trace_id": hashlib.sha256(line).hexdigest(),
                        "features": [],
                        "extra": {"source": "legacy_jsonl", "parse_error": True},
                    }
                imported += int(store.append(row, session=db).get("inserted", False))
                offset = stream.tell()
            stream.seek(0)
            prefix_size = min(offset, 4096)
            prefix_sha256 = hashlib.sha256(stream.read(prefix_size)).hexdigest()
        # The insert/write lock and row lock serialize importers. Samples and
        # this offset are committed together; failures roll back both.
        record.body_json = canonical(
            {
                "offset": offset,
                "file_identity": identity,
                "resynchronized": reset,
                "updated_at": time.time(),
                "prefix_size": prefix_size,
                "prefix_sha256": prefix_sha256,
            }
        )
        return {
            "imported": imported,
            "offset": offset,
            "pending": offset < stat.st_size,
            "resynchronized": reset,
        }


def run_learning_tick(
    *,
    window_size: int = 10000,
    update_threshold: int = 1000,
    epsilon: float = 0.1,
    lr: float = 0.001,
    log_path: Path | None = None,
) -> dict[str, Any]:
    from app.neuro_bus.routing.learning_consumer import consume_learning_feedback
    from app.neuro_bus.routing.policy_paths import resolve_policy_file

    recovery = reconcile_verified_run_feedback()
    try:
        legacy = migrate_legacy_feedback(log_path or resolve_policy_file("routing_decisions.jsonl"))
    except (ValueError, OSError, UnicodeDecodeError, UnicodeEncodeError) as exc:
        legacy = {"status": "blocked", "error": type(exc).__name__}
    result = consume_learning_feedback(
        window_size=window_size, update_threshold=update_threshold, epsilon=epsilon, lr=lr
    )
    statistics = get_learning_store().statistics()
    if legacy.get("status") == "blocked":
        result.update(status="degraded", reason="legacy_import_blocked")
    if statistics["blocked_source_errors"]:
        result.update(status="degraded", reason="invalid_source_receipt")
    if statistics["verified_samples"] == 0 and statistics["blocked_missing_routing_decision"]:
        result.update(status="blocked", reason="missing_routing_decision")
    elif (
        statistics["verified_samples"] == 0 and statistics["blocked_independent_result_unavailable"]
    ):
        result.update(status="blocked", reason="independent_result_unavailable")
    return {**result, **statistics, "source_recovery": recovery, "legacy_import": legacy}


def maybe_trigger_online_learner() -> dict[str, Any]:
    """窗口够大时触发策略增量更新（不碰意图分类器）。"""
    try:
        return run_learning_tick()
    except RECOVERABLE_ERRORS as exc:
        logging.getLogger(__name__).debug("maybe_trigger_online_learner failed", exc_info=True)
        return {
            "updated": False,
            "version": None,
            "reason": "error",
            "status": "error",
            "error": type(exc).__name__,
            "backlog": None,
        }
