"""Reserve final review inside the original run's time, call and cost limits.

These are earmarks in the existing SQL run/model ledger, not a second wallet or
runtime. Only a host-owned running verification task may spend them.
"""

from __future__ import annotations

import math
from typing import Any

from app.domain.task_lifecycle.goal_review_models import VERIFIER_VERSION as VERIFIER_VERSION

JOB_KEY = "runtime_goal_verification_task"
JOB_HEADER = "x-xcagi-verification-job"


def verification_time_seconds(total_seconds: float) -> float:
    """The original time earmark, shared by foreground and approved child work."""
    return min(90.0, float(total_seconds) / 4)


def initialize_verification_budget(
    run: Any,
    metadata: dict[str, Any],
    *,
    context_window: int,
    max_model_calls: int,
    total_seconds: float,
) -> dict[str, Any]:
    """Freeze an envelope once; a retry cannot replenish it or raise total limits."""
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract, goal_answers
    from app.domain.task_lifecycle.goal_review_models import (
        GOAL_REVIEW_BATCH_SIZE,
        goal_review_spans,
    )
    from app.infrastructure.billing.model_usage import estimate_llm_cost_units
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    if "verification_budget" in metadata:
        return dict(metadata["verification_budget"])
    if (
        type(max_model_calls) is not int
        or max_model_calls < 2
        or type(context_window) is not int
        or context_window <= 0
        or not math.isfinite(total_seconds)
        or total_seconds <= 0
    ):
        raise XiaoxBindingError(
            "verification_budget_insufficient", "原任务预算不足以同时执行和独立核验"
        )
    remaining_calls = max_model_calls - len(metadata.get("model_requests") or {})
    if remaining_calls < 2:
        raise XiaoxBindingError(
            "verification_budget_insufficient", "原任务剩余调用次数不足以同时执行和独立核验"
        )
    contract = run.metadata.get("runtime_goal_contract") or build_goal_contract(run)
    batches = math.ceil(
        len(goal_review_spans(contract, goal_answers(run))) / GOAL_REVIEW_BATCH_SIZE
    )
    calls = min(3, max(1, max_model_calls // 4), remaining_calls - 1)
    call_limit = min(3, remaining_calls - 1)
    if batches > 1:
        if remaining_calls <= batches:
            raise XiaoxBindingError(
                "verification_budget_insufficient", "原任务调用预算不足以覆盖全部核验批次和执行"
            )
        calls = batches
        call_limit = min(batches + 1, remaining_calls - 1)
    per_call = estimate_llm_cost_units(total_tokens=context_window)
    if (cost_limit := run.metadata.get("ai_cost_budget_units")) is not None:
        remaining = max(
            0,
            int(cost_limit)
            - int(run.metadata.get("ai_cost_units_total") or 0)
            - int(run.metadata.get("reserved_cost_units") or 0),
        )
        # Keep at most a quarter for review, rounded up only to guarantee one
        # complete request. Both phases use the original admission cost ceiling.
        if remaining < 2 * per_call:
            raise XiaoxBindingError(
                "verification_budget_insufficient", "原任务剩余费用不足以同时执行和独立核验"
            )
        calls = min(calls, max(1, remaining // (4 * per_call)))
        call_limit = min(call_limit, remaining // per_call - 1)
        if batches > 1:
            if remaining < (batches + 1) * per_call:
                raise XiaoxBindingError(
                    "verification_budget_insufficient", "原任务费用预算不足以覆盖全部核验批次和执行"
                )
            calls = batches
    budget = {
        "version": 1,
        "model_calls": calls,
        "max_model_calls": call_limit,
        "per_call_cost_units": per_call,
        "cost_units": calls * per_call,
        "seconds": verification_time_seconds(total_seconds),
    }
    if batches > 1:
        budget.update(
            source_batches=batches,
            seconds=min(float(total_seconds) * 0.75, max(90.0, batches * 15.0)),
        )
    # The first admission freezes active_budget.verification_seconds for the
    # whole run. A later resume may see a smaller remaining timeout and must
    # not mint a weaker envelope; a later initialize with a larger timeout
    # must not extend it either. preserve_time_budget would reject a shrink.
    frozen_seconds = (metadata.get("active_budget") or {}).get("verification_seconds")
    if frozen_seconds is not None:
        budget["seconds"] = float(frozen_seconds)
    metadata["verification_budget"] = budget
    return dict(budget)


def verification_reserve(metadata: dict[str, Any]) -> tuple[int, int]:
    """Protect minimum review slots within the frozen lifetime request ceiling."""
    budget = metadata.get("verification_budget") or {}
    if not budget:
        return 0, 0  # Existing in-flight runs have no retroactive budget promise.
    used = sum(
        row.get("purpose") == "verification"
        for row in (metadata.get("model_requests") or {}).values()
    )
    # Old frozen envelopes retain their original ceiling. Introducing slots
    # never grants a pre-upgrade task additional verification calls.
    ceiling = int(budget.get("max_model_calls", budget["model_calls"]))
    calls = min(max(0, int(budget["model_calls"])), max(0, ceiling - used))
    return calls, calls * int(budget["per_call_cost_units"])


def active_verification_job_id(run: Any, metadata: dict[str, Any]) -> str:
    """A client payload cannot grant access to the host-reserved review resources."""
    job = run.metadata.get(JOB_KEY) or {}
    identity = job.get("job_id")
    if (
        metadata.get("active_phase") == "verification"
        and job.get("state") == "running"
        and isinstance(identity, str)
        and 0 < len(identity) <= 160
        and type(job.get("generation")) is int
        and job["generation"] == metadata.get("generation")
    ):
        return identity
    return ""


def phase_deadline(run: Any, metadata: dict[str, Any]) -> float:
    """The execution phase must leave the reserved review time unused."""
    deadline = metadata.get("deadline_at")
    if not active_verification_job_id(run, metadata):
        deadline = metadata.get("execution_deadline_at", deadline)
    if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        return 0.0
    return float(deadline)


import copy
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING

from app.domain.task_lifecycle.budget import (
    AI_COST_BUDGET_KEYS as AI_COST_BUDGET_KEYS,
)
from app.domain.task_lifecycle.budget import (
    apply_ai_budget_metadata as apply_ai_budget_metadata,
)
from app.domain.task_lifecycle.budget import (
    budget_exceeded_payload as budget_exceeded_payload,
)
from app.domain.task_lifecycle.budget import (
    extract_ai_cost_budget_units as extract_ai_cost_budget_units,
)
from app.domain.task_lifecycle.budget import (
    refresh_ai_budget_metadata as refresh_ai_budget_metadata,
)

if TYPE_CHECKING:
    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingStore

# Time accounting extends the original AgentRun and queue receipts. A ContextVar
# only fences host writes; it is neither a clock service nor a second ledger.
_TIME_WRITERS: ContextVar[frozenset[str]] = ContextVar(
    "agent_time_budget_writers", default=frozenset()
)


_TIME_READS: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar(
    "agent_time_budget_reads", default=None
)


def _time_reads(run_id):
    return (_TIME_READS.get() or {}).get(run_id)


def fence_time_observations(db, run) -> bool:
    """Fence queue -> child snapshots before the existing parent CAS takes its lock."""
    reads = _time_reads(run.run_id)
    if not reads:
        return True
    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.worker_repository import lock_execution_claim
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord

    for claim in reads["claims"]:
        lock_execution_claim(db, run_id=claim[0], owner_id=claim[1], execution_count=claim[2])
    for identity, expected in sorted(reads["queues"].items()):
        filters = [AgentTaskExecutionRecord.run_id == identity]
        filters += [
            getattr(AgentTaskExecutionRecord, key) == value for key, value in expected.items()
        ]
        if (
            db.query(AgentTaskExecutionRecord)
            .filter(*filters)
            .update(
                {AgentTaskExecutionRecord.updated_at: AgentTaskExecutionRecord.updated_at},
                synchronize_session=False,
            )
            != 1
        ):
            return False
    for identity, expected in sorted(reads["children"].items()):
        row = db.get(AgentRunRecord, identity, populate_existing=True)
        child = _record_to_run(row) if row is not None else None
        if child is None or child.to_dict() != expected:
            return False
        if (
            db.query(AgentRunRecord)
            .filter(
                AgentRunRecord.run_id == identity, AgentRunRecord.payload_json == row.payload_json
            )
            .update({AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False)
            != 1
        ):
            return False
    return True


@contextmanager
def time_budget_write(run_id: str):
    token = _TIME_WRITERS.set(_TIME_WRITERS.get() | {run_id})
    observed = _TIME_READS.set(
        {**(_TIME_READS.get() or {}), run_id: {"queues": {}, "children": {}, "claims": set()}}
    )
    try:
        yield
    finally:
        _TIME_READS.reset(observed)
        _TIME_WRITERS.reset(token)


def _seconds(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("original active time budget is invalid")
    return float(value)


def _stamp(value: Any) -> float:
    return _seconds(datetime.fromisoformat(str(value)).timestamp())


def _union(intervals) -> list[list[float]]:
    merged: list[list[float]] = []
    for start, stop in sorted((_seconds(a), _seconds(b)) for a, b in intervals):
        if stop < start:
            raise ValueError("active time interval ends before it starts")
        if stop == start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    return merged


def _duration(intervals) -> float:
    return sum(stop - start for start, stop in _union(intervals))


def _time_state(metadata):
    from app.application.agent_runtime.verification_budget import verification_time_seconds

    if "active_budget" not in metadata:
        limit = _seconds((metadata.get("runtime_config") or {}).get("max_active_seconds", 0))
        metadata["active_budget"] = {
            "version": 1,
            "initial_seconds": _seconds(metadata.get("active_seconds", 0)),
            "limit": limit,
            "verification_seconds": verification_time_seconds(limit),
            "measured": [],
            "unconfirmed": {},
            "legacy_unresolved": {},
            "legacy_reserved_seconds": 0.0,
        }
    state = metadata["active_budget"]
    if not isinstance(state, dict) or state.get("version") != 1:
        raise ValueError("original active time accounting is invalid")
    return state


def _time_totals(metadata) -> None:
    state = _time_state(metadata)
    state["measured"] = _union(state["measured"])
    measured = _duration(state["measured"])
    pending = [[row["start"], row["end"]] for row in state["unconfirmed"].values()]
    metadata["active_seconds"] = _seconds(state["initial_seconds"]) + measured
    metadata["active_reserved_seconds"] = max(
        0.0, _duration([*state["measured"], *pending]) - measured
    ) + _seconds(state.get("legacy_reserved_seconds", 0))


def record_runtime_time(metadata, start: float, stop: float) -> None:
    """Charge an observed parent/child interval once, including overlapping work."""
    state = _time_state(metadata)
    state["measured"] = _union([*state["measured"], [start, max(start, stop)]])
    _time_totals(metadata)


def runtime_time_remaining(run, metadata, *, now=None, verification=False) -> float:
    current = time.time() if now is None else _seconds(now)
    projected = copy.deepcopy(metadata)
    state = _time_state(projected)
    if projected.get("active_started_at") is not None:
        record_runtime_time(projected, _seconds(projected["active_started_at"]), current)
    _time_totals(projected)
    limit = _seconds(
        (metadata.get("runtime_config") or {}).get("max_active_seconds", state["limit"])
    )
    reserve = (
        0.0
        if verification
        else max(
            _seconds(state["verification_seconds"]),
            _seconds((metadata.get("verification_budget") or {}).get("seconds", 0)),
        )
    )
    remaining = (
        limit
        - _seconds(projected["active_seconds"])
        - _seconds(projected["active_reserved_seconds"])
        - reserve
    )
    return min(0.0, remaining) if state.get("legacy_unresolved") and not verification else remaining


def runtime_time_exhausted(run, metadata, *, now=None) -> bool:
    from app.application.agent_runtime.verification_budget import (
        active_verification_job_id,
        phase_deadline,
    )

    current = time.time() if now is None else _seconds(now)
    if (metadata.get("active_budget") or {}).get(
        "legacy_unresolved"
    ) and not active_verification_job_id(run, metadata):
        from app.infrastructure.xiaox.binding import XiaoxBindingError

        raise XiaoxBindingError("time_reconciliation_required", "原任务活动时间待原事实对账")
    return bool(
        (metadata.get("active_started_at") is not None and phase_deadline(run, metadata) <= current)
        or (
            (
                metadata.get("active_budget")
                or "max_active_seconds" in (metadata.get("runtime_config") or {})
            )
            and runtime_time_remaining(
                run,
                metadata,
                now=current,
                verification=bool(active_verification_job_id(run, metadata)),
            )
            <= 0
        )
    )


def _owned_time_child(parent, child, call) -> bool:
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    context = child.metadata.get("runtime_context") or {}
    return (
        child.user_id == parent.user_id
        and tenant_id_of_run(child) == tenant_id_of_run(parent)
        and mod_id_of_run(child) == mod_id_of_run(parent)
        and context.get("parent_run_id") == parent.run_id
        and str(context.get("task_id") or "") == call.get("child_task_id")
        and call.get("child_run_id") == child.run_id
    )


def _queue_observation(repository, segment):
    if not segment.get("lease_run_id"):
        return None
    from sqlalchemy import inspect

    from app.db.models.agent import AgentTaskExecutionRecord

    with repository.transaction(read_only=True) as db:
        if not inspect(db.connection()).has_table(AgentTaskExecutionRecord.__tablename__):
            return None
        row = db.get(AgentTaskExecutionRecord, segment["lease_run_id"])
        if row is None or (row.lease_owner, row.execution_count) != (
            segment["lease_owner"],
            segment["execution_count"],
        ):
            return None
        return {
            "observed": _stamp(row.heartbeat_at),
            "expires": _stamp(row.lease_expires_at),
            "active": row.state in {"running", "claimed"},
            "user_id": row.user_id,
            "tenant_id": str(row.tenant_id or ""),
            "fence": {
                key: getattr(row, key)
                for key in (
                    "state",
                    "lease_owner",
                    "execution_count",
                    "heartbeat_at",
                    "lease_expires_at",
                    "updated_at",
                    "user_id",
                    "tenant_id",
                )
            },
        }


def reconcile_runtime_time(store: XiaoxBindingStore, run_id: str) -> XiaoxBinding:
    return store.update(
        run_id,
        lambda run, metadata: fold_runtime_time(store.repository, run, metadata, initialize=False),
        skip_unchanged=True,
    )


def fold_runtime_time(repository, run, metadata, *, now=None, initialize=True) -> None:
    """Fold original SQL child observations; model receipts never supply durations."""
    if "max_active_seconds" not in (metadata.get("runtime_config") or {}):
        return
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    original = metadata
    if not initialize and "active_budget" not in metadata:
        metadata = copy.deepcopy(metadata)
    current = time.time() if now is None else _seconds(now)
    state = _time_state(metadata)
    seen = set()
    legacy_found = False
    for call_id, call in (metadata.get("calls") or {}).items():
        child_id = call.get("child_run_id")
        if not child_id or child_id in seen:
            continue
        seen.add(child_id)
        child = repository.get(child_id)
        if child is None or not _owned_time_child(run, child, call):
            raise XiaoxBindingError("evidence_mismatch", "原子任务时间账的归属或调用绑定已变化")
        if reads := _time_reads(run.run_id):
            reads["children"][child_id] = child.to_dict()
        activity = (child.metadata.get("execution") or {}).get("active_time")
        if not activity:
            execution = child.metadata.get("execution") or {}
            dispatch = child.metadata.get("dispatch") or {}
            began = bool(
                child.tool_calls
                or execution.get("started_at")
                or dispatch.get("started_at")
                or any(step.started_at or step.attempt_count for step in child.steps)
                or child.status
                not in {
                    "queued",
                    "waiting_user",
                    "waiting_approval",
                    "waiting_input",
                    "waiting_auth",
                }
            )
            if began:
                # Old ToolCall timestamps remain in their original SQL receipt.
                # The scalar initial_seconds may already include those intervals;
                # adding them as measured again would invent non-overlap evidence.
                state.setdefault("legacy_unresolved", {}).setdefault(
                    child_id,
                    {
                        "reason": "missing_execution_intervals",
                        "parent_call_id": call_id,
                    },
                )
                legacy_found = True
            continue
        if (
            activity.get("version") != 1
            or activity.get("parent_run_id") != run.run_id
            or activity.get("parent_call_id") not in (metadata.get("calls") or {})
            or (metadata["calls"][activity["parent_call_id"]].get("child_run_id") != child_id)
        ):
            raise XiaoxBindingError("evidence_mismatch", "原子任务活动记录身份无效")
        for segment in activity["segments"]:
            key = f"{child_id}:{segment['attempt']}"
            start = _seconds(segment["started_at"])
            observed = max(start, _seconds(segment["observed_at"]))
            if segment.get("finished_at") is not None:
                record_runtime_time(metadata, start, _seconds(segment["finished_at"]))
                state["unconfirmed"].pop(key, None)
                continue
            expires = _seconds(segment["lease_expires_at"])
            live = False
            if queue := _queue_observation(repository, segment):
                from app.application.agent_orchestrator.task_models import tenant_id_of_run

                if queue["user_id"] != run.user_id or queue["tenant_id"] != tenant_id_of_run(run):
                    raise XiaoxBindingError("evidence_mismatch", "原租约时间归属已变化")
                if reads := _time_reads(run.run_id):
                    reads["queues"][segment["lease_run_id"]] = queue["fence"]
                observed = max(observed, queue["observed"])
                expires = max(expires, queue["expires"])
                live = queue["active"] and expires > current
            elif not segment.get("lease_run_id"):
                # A synchronous child shares the original coordinator's activity.
                live = (
                    metadata.get("coordinator_active") is True
                    and metadata.get("generation") == segment["parent_generation"]
                    and expires > current
                )
            observed = min(max(start, observed), expires)
            record_runtime_time(metadata, start, observed)
            stop = max(
                observed,
                min(current, expires) if live else max(expires, _seconds(segment["deadline_at"])),
            )
            state["unconfirmed"][key] = {
                "start": observed,
                "end": stop,
                "state": "live_unobserved" if live else "lease_tail_unknown",
            }
    _time_totals(metadata)
    if legacy_found and not state.get("legacy_reserved_seconds"):
        state["legacy_reserved_seconds"] = max(
            0.0,
            state["limit"]
            - state["verification_seconds"]
            - metadata["active_seconds"]
            - metadata["active_reserved_seconds"],
        )
        _time_totals(metadata)

    if metadata is not original and any(
        state.get(key) for key in ("measured", "unconfirmed", "legacy_unresolved")
    ):
        original.update(
            {
                key: metadata[key]
                for key in ("active_budget", "active_seconds", "active_reserved_seconds")
            }
        )


def prepare_child_time(repository, run):
    """Freeze empty activity ownership at dispatch; waiting never opens an interval."""
    context = run.metadata.get("runtime_context") or {}
    parent_id = context.get("parent_run_id")
    if context.get("source") != "xiaox_runtime" or not parent_id:
        return None
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore

    durable = getattr(repository, "_repository", repository)
    store = XiaoxBindingStore(durable)
    binding = store.reconcile_active_time(parent_id)
    metadata = binding.metadata
    if "max_active_seconds" not in (metadata.get("runtime_config") or {}):
        return None
    store._validate_control(binding.run)
    if metadata.get("active_phase") == "verification":
        raise XiaoxBindingError("verification_only", "独立核验预留不得用于业务子任务")
    parent_call = next(
        (
            (key, call)
            for key, call in metadata.get("calls", {}).items()
            if _owned_time_child(binding.run, run, call)
        ),
        None,
    )
    if parent_call is None:
        raise XiaoxBindingError("evidence_mismatch", "后台任务缺少原父任务时间预算绑定")
    if (metadata.get("active_budget") or {}).get("legacy_unresolved"):
        raise XiaoxBindingError(
            "time_reconciliation_required", "原子任务缺少完整活动时间，原预算待对账"
        )
    activity = run.metadata.setdefault("execution", {}).setdefault(
        "active_time",
        {
            "version": 1,
            "parent_run_id": parent_id,
            "parent_call_id": parent_call[0],
            "segments": [],
        },
    )
    return durable, binding, activity


def start_child_time(repository, run, *, now=None) -> float | None:
    """Open one activity interval immediately before the existing execution CAS."""
    prepared = prepare_child_time(repository, run)
    if prepared is None:
        return None
    durable, binding, activity = prepared
    metadata = binding.metadata
    from app.application.agent_orchestrator.business_write_guard import capture_worker_claim
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    current = time.time() if now is None else _seconds(now)
    remaining = runtime_time_remaining(binding.run, metadata, now=current)
    if remaining <= 0:
        raise XiaoxBindingError(
            "runtime_budget_exhausted", "原任务执行时间预算已耗尽，核验预留仍保留"
        )
    deadline = current + remaining
    segment = {
        "attempt": len(activity["segments"]) + 1,
        "started_at": current,
        "observed_at": current,
        "parent_generation": metadata["generation"],
        "lease_run_id": "",
        "lease_owner": "",
        "execution_count": 0,
        "lease_expires_at": deadline,
        "deadline_at": deadline,
    }
    if claim := capture_worker_claim():
        allowed = {run.run_id, binding.run_id}
        if claim[0] not in allowed:
            from app.application.agent_orchestrator.task_models import (
                mod_id_of_run,
                tenant_id_of_run,
            )

            ancestor = run
            for _ in range(64):
                parent_id = (ancestor.metadata.get("runtime_context") or {}).get("parent_run_id")
                if not parent_id:
                    break
                parent = durable.get(str(parent_id))
                if (
                    parent is None
                    or parent.user_id != run.user_id
                    or tenant_id_of_run(parent) != tenant_id_of_run(run)
                    or mod_id_of_run(parent) != mod_id_of_run(run)
                ):
                    break
                if parent.run_id == claim[0]:
                    allowed.add(claim[0])
                    break
                ancestor = parent
        if claim[0] not in allowed:
            raise XiaoxBindingError("evidence_mismatch", "其它原任务租约不能承担当前子任务时间")
        segment.update(lease_run_id=claim[0], lease_owner=claim[1], execution_count=claim[2])
        queue = _queue_observation(durable, segment)
        from app.application.agent_orchestrator.task_models import tenant_id_of_run

        if (
            queue is None
            or not queue["active"]
            or queue["expires"] <= current
            or queue["user_id"] != run.user_id
            or queue["tenant_id"] != tenant_id_of_run(run)
        ):
            from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

            raise WorkerLeaseLost("original child time budget requires the current queue lease")
        segment["lease_expires_at"] = queue["expires"]
        if reads := _time_reads(run.run_id):
            reads["queues"][claim[0]] = queue["fence"]
            reads["claims"].add(claim)
    activity["segments"].append(segment)
    return deadline


def finish_child_time(run, *, now=None) -> None:
    activity = (run.metadata.get("execution") or {}).get("active_time")
    if not activity or not activity["segments"]:
        return
    segment = activity["segments"][-1]
    if segment.get("finished_at") is None:
        if segment.get("lease_run_id") and (reads := _time_reads(run.run_id)) is not None:
            reads["claims"].add(
                (segment["lease_run_id"], segment["lease_owner"], segment["execution_count"])
            )
        current = time.time() if now is None else _seconds(now)
        segment.update(
            observed_at=max(current, segment["started_at"]),
            finished_at=max(current, segment["started_at"]),
        )


def observe_queue_time(db, execution, *, now, finished=False) -> bool:
    """Freeze the old lease and report ownership drift in its open activity."""
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    if not execution.lease_owner or not inspect(db.connection()).has_table(
        AgentRunRecord.__tablename__
    ):
        return False
    record = db.get(AgentRunRecord, execution.run_id)
    queued = _record_to_run(record) if record is not None else None
    from app.application.agent_orchestrator.task_models import tenant_id_of_run

    if (
        queued is None
        or queued.user_id != execution.user_id
        or tenant_id_of_run(queued) != str(execution.tenant_id or "")
    ):
        return False
    ownership_mismatch = False
    child_ids = [queued.run_id]
    if queued.metadata.get("runtime_type") == "xiaox":
        child_ids += [
            row["child_run_id"]
            for row in (queued.metadata.get("xiaox_runtime", {}).get("calls") or {}).values()
            if row.get("child_run_id")
        ]
    for child_id in sorted(
        set(child_ids), key=lambda identity: (identity == queued.run_id, identity)
    ):
        preview_record = db.get(AgentRunRecord, child_id)
        preview = _record_to_run(preview_record) if preview_record is not None else None
        if not preview or not (preview.metadata.get("execution") or {}).get("active_time"):
            continue
        saved = (
            db.query(AgentRunRecord)
            .filter(AgentRunRecord.run_id == child_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        child = _record_to_run(saved) if saved is not None else None
        activity = (child.metadata.get("execution") or {}).get("active_time") if child else None
        if child is None or not activity:
            continue
        changed = False
        for segment in activity["segments"]:
            if segment.get("finished_at") is not None or (
                segment["lease_run_id"],
                segment["lease_owner"],
                segment["execution_count"],
            ) != (execution.run_id, execution.lease_owner, execution.execution_count):
                continue
            # Closed or unrelated intervals receive no lease observation. Keep
            # their raw facts for the original unresolved-effect reconciliation.
            if child_id != queued.run_id and not any(
                _owned_time_child(queued, child, call)
                for call in (queued.metadata.get("xiaox_runtime", {}).get("calls") or {}).values()
            ):
                ownership_mismatch = True
                continue
            previous_segment = copy.deepcopy(segment)
            observed = max(segment["observed_at"], _stamp(execution.heartbeat_at))
            segment.update(
                observed_at=observed, lease_expires_at=_stamp(execution.lease_expires_at)
            )
            if finished:
                segment.update(
                    observed_at=max(observed, _stamp(now)), finished_at=max(observed, _stamp(now))
                )
            changed = changed or segment != previous_segment
        if changed:
            with time_budget_write(child.run_id):
                SQLAlchemyAgentRunRepository(auto_create=False).save_in_session(db, child)
    return ownership_mismatch


def preserve_time_budget(run, previous) -> None:
    """Ordinary saves cannot erase measured time, release uncertainty, or reset identity."""
    old_metadata = previous.metadata if previous else {}
    if previous:
        from app.infrastructure.xiaox.binding import has_legacy_runtime_binding

        if has_legacy_runtime_binding(previous):
            # Quarantined aliases are original evidence, even when empty or unequal.
            historical_keys = {"codex_runtime", "xiaox_runtime"} | {
                key for key in old_metadata if key.startswith("_codex_")
            }
            if old_metadata.get("runtime_type") == "codex":
                historical_keys.add("runtime_type")
            if (
                not has_legacy_runtime_binding(run)
                or any(
                    (key in old_metadata) != (key in run.metadata)
                    or old_metadata.get(key) != run.metadata.get(key)
                    for key in historical_keys
                )
                or (previous.intent == "codex.runtime" and run.intent != previous.intent)
                or (
                    "codex_result" in previous.final_output
                    and (
                        "codex_result" not in run.final_output
                        or run.final_output["codex_result"] != previous.final_output["codex_result"]
                    )
                )
            ):
                raise ValueError(
                    "historical runtime evidence must remain quarantined and unchanged"
                )
        elif has_legacy_runtime_binding(run) and "xiaox_runtime" in old_metadata:
            # A move must retain the complete ledger. A mixed archive may add
            # different historical evidence only while keeping the modern original.
            retained = run.metadata.get("xiaox_runtime", run.metadata.get("codex_runtime"))
            if retained != old_metadata["xiaox_runtime"]:
                raise ValueError(
                    "historical runtime archive must retain the complete original binding"
                )
    new_runtime = run.metadata.get("xiaox_runtime") or {}
    old_runtime = old_metadata.get("xiaox_runtime") or {}
    if "xiaox_runtime" not in run.metadata and isinstance(run.metadata.get("codex_runtime"), dict):
        new_runtime = run.metadata["codex_runtime"]
    if "xiaox_runtime" not in old_metadata and isinstance(old_metadata.get("codex_runtime"), dict):
        old_runtime = old_metadata["codex_runtime"]
    new_child = (run.metadata.get("execution") or {}).get("active_time")
    old_child = (previous.metadata.get("execution") or {}).get("active_time") if previous else None
    protected = (
        "active_budget",
        "active_reserved_seconds",
        "active_started_at",
        "deadline_at",
        "execution_deadline_at",
    )
    changed = new_child != old_child or any(
        new_runtime.get(k) != old_runtime.get(k) for k in protected
    )
    if changed and run.run_id not in _TIME_WRITERS.get():
        raise ValueError("active time accounting requires the original host transaction")
    if previous:
        if "active_seconds" in old_runtime and (
            "active_seconds" not in new_runtime
            or _seconds(new_runtime["active_seconds"]) < _seconds(old_runtime["active_seconds"])
        ):
            raise ValueError("original measured active time cannot decrease")
        old_limit = (old_runtime.get("runtime_config") or {}).get("max_active_seconds")
        new_limit = (new_runtime.get("runtime_config") or {}).get("max_active_seconds")
        if old_limit is not None and (
            new_limit is None or _seconds(new_limit) > _seconds(old_limit)
        ):
            raise ValueError("original active time limit cannot increase or disappear")
        old_reserve = (old_runtime.get("verification_budget") or {}).get("seconds")
        new_reserve = (new_runtime.get("verification_budget") or {}).get("seconds")
        if old_reserve is not None and (
            new_reserve is None or _seconds(new_reserve) < _seconds(old_reserve)
        ):
            raise ValueError("original verification time reserve cannot decrease or disappear")
    if new_runtime.get("active_budget") and not old_runtime.get("active_budget"):
        if new_runtime["active_budget"]["initial_seconds"] != old_runtime.get("active_seconds", 0):
            raise ValueError("time accounting must retain original pre-upgrade consumption")
    if old_runtime.get("active_budget") or "max_active_seconds" in (
        old_runtime.get("runtime_config") or {}
    ):
        current_calls = new_runtime.get("calls") or {}
        for call_id, original in (old_runtime.get("calls") or {}).items():
            current_call = current_calls.get(call_id)
            if (
                not isinstance(current_call, dict)
                or current_call.get("child_task_id") != original.get("child_task_id")
                or (
                    original.get("child_run_id")
                    and current_call.get("child_run_id") != original["child_run_id"]
                )
            ):
                raise ValueError("original time budget child binding cannot change or disappear")
    if old_runtime.get("active_budget"):
        old, new = old_runtime["active_budget"], new_runtime.get("active_budget")
        if not new or any(
            new.get(k) != old.get(k)
            for k in ("version", "initial_seconds", "limit", "verification_seconds")
        ):
            raise ValueError("original active time budget cannot be reset")
        if any(
            new.get("legacy_unresolved", {}).get(key) != value
            for key, value in old.get("legacy_unresolved", {}).items()
        ) or _seconds(new.get("legacy_reserved_seconds", 0)) < _seconds(
            old.get("legacy_reserved_seconds", 0)
        ):
            raise ValueError("legacy time uncertainty cannot be erased or refunded")
        if _union([*old["measured"], *new["measured"]]) != _union(new["measured"]):
            raise ValueError("measured active time cannot decrease")
        expected = copy.deepcopy(new_runtime)
        _time_totals(expected)
        if any(
            expected.get(k) != new_runtime.get(k)
            for k in ("active_seconds", "active_reserved_seconds")
        ):
            raise ValueError("active time totals differ from original interval evidence")
        if (
            _seconds((new_runtime.get("runtime_config") or {}).get("max_active_seconds", 0))
            > old["limit"]
        ):
            raise ValueError("original active time limit cannot increase")
        if (
            _seconds(
                (new_runtime.get("verification_budget") or {}).get(
                    "seconds", old["verification_seconds"]
                )
            )
            < old["verification_seconds"]
        ):
            raise ValueError("independent verification time reserve cannot decrease")
    if old_child:
        if not new_child or any(
            new_child.get(k) != old_child.get(k)
            for k in ("version", "parent_run_id", "parent_call_id")
        ):
            raise ValueError("child time budget identity cannot change")
        old_segments, new_segments = old_child["segments"], new_child["segments"]
        if len(new_segments) < len(old_segments):
            raise ValueError("original child activity cannot be deleted")
        for old, new in zip(old_segments, new_segments):
            if (
                any(
                    new.get(k) != old.get(k)
                    for k in (
                        "attempt",
                        "started_at",
                        "parent_generation",
                        "lease_run_id",
                        "lease_owner",
                        "execution_count",
                        "deadline_at",
                    )
                )
                or new["observed_at"] < old["observed_at"]
            ):
                raise ValueError("original child activity cannot be rewritten")
            if old.get("finished_at") is not None and new != old:
                raise ValueError("finished child activity is immutable")
    old_context = (previous.metadata.get("runtime_context") or {}) if previous else {}
    if previous and (
        old_runtime.get("active_budget")
        or old_child
        or old_context.get("source") == "xiaox_runtime"
    ):
        new_context = run.metadata.get("runtime_context") or {}
        keys: tuple[str, ...] = ("parent_run_id", "parent_task_id", "root_run_id")
        if old_child or old_context.get("source") == "xiaox_runtime":
            keys += ("source",)
        if any(old_context.get(k) != new_context.get(k) for k in keys):
            raise ValueError("original time budget source or ancestry cannot change")
