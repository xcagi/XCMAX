"""Atomic child admission in the original SQLAlchemy run transaction."""

from __future__ import annotations

from typing import Any

from app.application.agent_orchestrator.subtask_contracts import (
    CONTRACT_KEY,
    check_subtask_execution,
    prepare_subtask_contract,
    unaccounted_child_budget,
    validate_subtask_binding,
)
from app.domain.task_lifecycle.budget import extract_ai_cost_budget_units
from app.domain.task_lifecycle.subtask_contract import SubtaskContractError, validate_contract


def lock_subtask_parent(db: Any, run: Any) -> None:
    """Follow the existing run-before-task lock order, including same-task handoffs."""
    from app.db.models.agent import AgentRunRecord

    parent_id = (run.metadata.get("runtime_context") or {}).get("parent_run_id")
    if parent_id:
        db.query(AgentRunRecord).filter_by(run_id=parent_id).update(
            {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
        )


def _read_control(db: Any, identity: str) -> Any:
    from app.db.models.agent import AgentTaskCommandRecord

    return (
        db.query(AgentTaskCommandRecord)
        .filter_by(run_id=identity)
        .order_by(
            AgentTaskCommandRecord.created_at.desc(), AgentTaskCommandRecord.command_id.desc()
        )
        .first()
    )


def _parent_reconciliation_required(db: Any, parent: Any) -> bool:
    """Separate a first delegation's no-replay policy from unknown original effects."""
    from datetime import UTC, datetime

    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.domain.task_lifecycle.control import SessionBook
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    if not requires_retry_reconciliation(parent):
        return False
    if (
        requires_retry_reconciliation(parent, respect_retry_policy=False)
        or parent.status != "running"
        or parent.metadata.get("trace_mode")
        or any(
            execution_result_outcome_unknown(output, include_execution=True)
            for output in [
                parent.final_output,
                *(step.output for step in parent.steps),
                *(call.output for call in parent.tool_calls),
            ]
        )
        or any(
            model_unsettled(parent.metadata.get(key) or {})
            for key in ("xiaox_runtime", "codex_runtime")
        )
        or SessionBook(db).get("agent", tenant_id_of_run(parent), parent.run_id).get("effects")
    ):
        return True
    deadline = parent.metadata.get("admin_employee_receipt_deadline")
    if deadline is not None:
        try:
            expires = datetime.fromisoformat(deadline)
            if expires.tzinfo is None or expires <= datetime.now(UTC):
                return True
        except (TypeError, ValueError):
            return True
    # Keep the parent's original non_retryable flag: this admission does not
    # authorize retry, takeover, or replay of the parent's existing operation.
    return False


def bind_new_subtask(db: Any, repository: Any, run: Any, *, migrating: bool = False) -> None:
    """Freeze and index a new child under its locked parent; rollback covers both."""
    from app.application.agent_orchestrator.run_audit_scope import attach_child_result
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.db.models.agent import AgentRunRecord

    context = run.metadata.get("runtime_context") or {}
    parent_id = str(context.get("parent_run_id") or "")
    if not parent_id:
        return
    if parent_id == run.run_id:
        raise SubtaskContractError("subtask_parent_cycle", "任务不能成为自己的父任务")
    lock_subtask_parent(db, run)
    parent = None

    def read(run_id: str) -> Any:
        if parent is not None and run_id == parent.run_id:
            return parent
        record = db.get(AgentRunRecord, run_id, populate_existing=True)
        return repository._record_to_run(record) if record is not None else None

    parent = read(parent_id)
    if parent is None:
        if CONTRACT_KEY not in (run.metadata or {}):
            # Legacy or imported child rows may reference a parent that the
            # current ledger no longer holds. Readable history stays readable;
            # only a genuinely new uncontracted child is admitted here.
            return
        raise SubtaskContractError("subtask_parent_unavailable", "子任务发布前原父任务必须已持久化")
    if _parent_reconciliation_required(db, parent):
        raise SubtaskContractError(
            "subtask_reconciliation_required", "父任务存在未知业务效果，须先核对原回执"
        )
    if CONTRACT_KEY not in (run.metadata or {}) and run.status in {"completed", "failed"}:
        # Terminal rows are original receipts, not new execution admissions.
        # Their business effect is reconciled through the receipt projection.
        if not attach_child_result(parent, run):
            raise SubtaskContractError("subtask_binding_changed", "子任务不能绑定到当前父任务")
        repository.save_in_session(db, parent)
        return
    if migrating:
        # Only the dedicated pristine-SQL migration may replace this child's
        # historical projection. Other siblings keep their original obligations.
        parent.metadata["child_results"] = {
            key: value
            for key, value in (parent.metadata.get("child_results") or {}).items()
            if key != run.run_id
        }
    prepare_subtask_contract(run, read, initial_admission=not migrating)
    contract = validate_subtask_binding(run, parent)
    check_subtask_execution(
        run, read, read_control=lambda identity: _read_control(db, identity), admitting=True
    )
    children = parent.metadata.get("child_results") or {}
    if len(children) >= 256 and run.run_id not in children:
        raise SubtaskContractError("subtask_capacity_exceeded", "原父任务的子任务登记容量已满")
    for child_id, entry in children.items():
        if isinstance(entry, dict) and not entry.get("contract_digest"):
            # Projection-only links (legacy or imported child maps) carry no
            # admitted contract identity, so they cannot conflict or reconcile.
            continue
        child = read(child_id)
        if child is None:
            raise SubtaskContractError("subtask_receipt_unavailable", "已登记子任务缺少原始回执")
        old = child.metadata.get(CONTRACT_KEY)
        if old:
            prior = validate_contract(old)
            if (
                prior.task_id == contract.task_id
                and child.run_id != run.run_id
                and contract.relation != "handoff"
            ):
                raise SubtaskContractError(
                    "subtask_identity_conflict", "同一子任务身份已绑定另一原运行"
                )
            if contract.relation == "handoff" and requires_retry_reconciliation(child):
                raise SubtaskContractError(
                    "subtask_reconciliation_required", "执行者接管前必须核对原子任务业务效果"
                )
    _budget_preflight(parent, run, read)
    if not attach_child_result(parent, run):
        raise SubtaskContractError("subtask_binding_changed", "子任务不能绑定到当前父任务")
    parent.metadata["child_results"][run.run_id].update(
        task_id=contract.task_id,
        contract_digest=contract.digest,
        contract_revision=contract.revision,
    )
    parent.add_event(
        "task.contract_admitted",
        "原 SQL 事务已登记子任务合同",
        {
            "task_id": contract.task_id,
            "child_run_id": run.run_id,
            "contract_digest": contract.digest,
        },
    )
    repository.save_in_session(db, parent)


def _budget_preflight(parent: Any, run: Any, read: Any) -> None:
    """Use existing native reservations once; other siblings share one parent cap."""
    budget = extract_ai_cost_budget_units(parent.metadata, parent.metadata.get("runtime_context"))
    if budget is None:
        return
    child_contract = validate_contract(run.metadata[CONTRACT_KEY])
    ceiling = child_contract.budget.cost_units
    if ceiling is None or ceiling > budget:
        raise SubtaskContractError("subtask_budget_exceeded", "子任务未继承原父预算上限")
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    matching = [
        call for call in calls.values() if call.get("child_task_id") == child_contract.task_id
    ]
    if matching:
        # A native call may have aliases, but they must name the same reservation.
        if any(
            call.get("fingerprint") != matching[0].get("fingerprint")
            or call.get("reservation_state") != "held"
            or call.get("budget_units") is None
            or ceiling > call["budget_units"]
            for call in matching
        ):
            raise SubtaskContractError(
                "subtask_budget_reservation_changed", "原生调用预算预留与合同不一致"
            )
    allocated = (
        int(parent.metadata.get("ai_cost_units_total") or 0)
        + int(parent.metadata.get("reserved_cost_units") or 0)
        + unaccounted_child_budget(parent, read)
    )
    # The matching native reservation is already in the parent's original counter.
    addition = 0 if matching else ceiling
    if allocated + addition > budget:
        raise SubtaskContractError(
            "subtask_budget_exceeded", "子任务合计预留与已用费用超过父任务预算"
        )


def preserve_subtask_contract(run: Any, previous: Any, *, allow_revision: bool = False) -> bool:
    """Whole-run saves cannot replace frozen contracts or erase their identity."""
    if previous is None:
        return False
    original = previous.metadata.get(CONTRACT_KEY)
    incoming = run.metadata.get(CONTRACT_KEY)
    if original is None:
        if incoming is not None:
            raise SubtaskContractError(
                "subtask_migration_required", "历史任务须通过原身份的合同迁移，不能直接覆盖"
            )
        return False
    validate_contract(original)
    from app.application.agent_orchestrator.subtask_contract_sql import (
        validate_contract_revision,
    )

    revised = validate_contract_revision(run, previous) if allow_revision else False
    if (incoming != original and not revised) or (
        not allow_revision
        and run.metadata.get("subtask_contract_history", [])
        != previous.metadata.get("subtask_contract_history", [])
    ):
        raise SubtaskContractError(
            "subtask_contract_changed", "已冻结合同不能通过普通保存修改或删除"
        )
    before = previous.metadata.get("runtime_context") or {}
    after = run.metadata.get("runtime_context") or {}
    if (
        any(
            before.get(key) != after.get(key)
            for key in (
                "task_id",
                "parent_task_id",
                "parent_run_id",
                "root_run_id",
                "employee_id",
                "workspace_root",
                "workspace_path",
                "workspace_id",
                "worktree_path",
                "cwd",
                "workspace_isolation",
                "workspace",
            )
        )
        or run.message != previous.message
    ):
        raise SubtaskContractError(
            "subtask_binding_changed", "普通保存不能修改冻结子任务身份或目标"
        )
    return revised


def publish_subtask_revision(db: Any, repository: Any, run: Any, previous: Any) -> None:
    """Update the original parent's digest inside the same authorized answer CAS."""
    from app.db.models.agent import AgentRunRecord

    lock_subtask_parent(db, run)
    parent_id = run.metadata[CONTRACT_KEY]["parent_run_id"]
    record = db.get(AgentRunRecord, parent_id, populate_existing=True)
    parent = repository._record_to_run(record) if record is not None else None
    snapshot = (parent.metadata.get("child_results") or {}).get(run.run_id) if parent else None
    if (
        parent is None
        or not isinstance(snapshot, dict)
        or snapshot.get("contract_digest") != previous.metadata[CONTRACT_KEY]["digest"]
    ):
        raise SubtaskContractError("subtask_revision_conflict", "原父任务的合同修订链接已经变化")
    contract = validate_subtask_binding(run, parent)
    snapshot.update(contract_digest=contract.digest, contract_revision=contract.revision)
    parent.add_event(
        "task.contract_revision_admitted",
        "原合同修订已重新校验并绑定父任务",
        {
            "child_run_id": run.run_id,
            "task_id": contract.task_id,
            "previous_digest": contract.previous_digest,
            "contract_digest": contract.digest,
            "revision": contract.revision,
        },
    )
    repository.save_in_session(db, parent)


def check_subtask_write(db: Any, repository: Any, run_id: str) -> None:
    """Hold original ancestor controls through the existing business transaction."""
    from app.db.models.agent import AgentRunRecord

    def read(identity: str) -> Any:
        if db.get_bind().dialect.name == "sqlite":
            db.query(AgentRunRecord).filter_by(run_id=identity).update(
                {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
            )
        # The original worker owns the queue fence. Do not wait on a parent
        # publisher which may itself be waiting on that queue: fail before I/O.
        record = (
            db.query(AgentRunRecord)
            .filter_by(run_id=identity)
            .populate_existing()
            .with_for_update(skip_locked=True)
            .one_or_none()
        )
        return repository._record_to_run(record) if record is not None else None

    run = read(run_id)
    if run is None:
        raise SubtaskContractError("subtask_run_unavailable", "业务写入缺少原任务记录")
    check_subtask_execution(run, read, read_control=lambda identity: _read_control(db, identity))


import copy
from datetime import datetime

from app.application.agent_orchestrator.subtask_contracts import _plan_input
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.subtask_contract import (
    freeze_contract,
    validate_contract_input,
)

HISTORY_KEY = "subtask_contract_history"


def _invalid() -> SubtaskContractError:
    return SubtaskContractError(
        "subtask_revision_invalid", "合同修订必须重放原待回答问题，并保留原任务边界及历史"
    )


def _history(run: Any) -> list[dict[str, Any]]:
    history = run.metadata.get(HISTORY_KEY, [])
    if not isinstance(history, list):
        raise _invalid()
    current = validate_contract(run.metadata[CONTRACT_KEY])
    if len(history) != current.revision - 1:
        raise _invalid()
    prior = None
    for raw in [*history, run.metadata[CONTRACT_KEY]]:
        contract = validate_contract(raw)
        if (
            contract.run_id != current.run_id
            or contract.task_id != current.task_id
            or contract.revision != (prior.revision + 1 if prior else 1)
            or contract.previous_digest != (prior.digest if prior else None)
        ):
            raise _invalid()
        prior = contract
    return copy.deepcopy(history)


def _answer_transition(run: Any, previous: Any) -> Any:
    from app.application.agent_orchestrator.clarification import apply_clarification_answer
    from app.application.agent_orchestrator.observation_contract import record_user_feedback

    if previous.status != "waiting_user" or run.status not in {"waiting_user", "queued"}:
        raise _invalid()
    prefix = [event.to_dict() for event in previous.events]
    if [event.to_dict() for event in run.events[: len(prefix)]] != prefix:
        raise _invalid()
    additions = run.events[len(prefix) :]
    answers = [event for event in additions if event.event_type == "step.clarification_answered"]
    if len(answers) != 1 or not additions or answers[0] is not additions[0]:
        raise _invalid()
    event = answers[0]
    answer = event.data.get("answer")
    if (
        event.run_id != previous.run_id
        or event.data.get("answered_by") != previous.user_id
        or not isinstance(answer, dict)
        or set(answer) != {"parameters", "confirmed", "allowed_fields"}
        or not isinstance(answer["parameters"], dict)
        or type(answer["confirmed"]) is not bool
        or not isinstance(answer["allowed_fields"], list)
        or any(type(value) is not str for value in answer["allowed_fields"])
    ):
        raise _invalid()
    waiting = next(
        (step for step in previous.steps if step.step_id == event.data.get("step_id")), None
    )
    declared_fields = {
        row["key"]
        for row in ((waiting.output if waiting else {}).get("fields") or [])
        if isinstance(row, dict) and isinstance(row.get("key"), str)
    }
    if not set(answer["allowed_fields"]) <= declared_fields:
        raise _invalid()
    replay = copy.deepcopy(previous)
    try:
        apply_clarification_answer(
            replay,
            step_id=event.data["step_id"],
            parameters=copy.deepcopy(answer["parameters"]),
            confirmed=answer["confirmed"],
            allowed_fields=set(answer["allowed_fields"]),
            answered_by=previous.user_id,
            _prepare_contract_revision=False,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc
    reproduced = replay.events[-1]
    for key in (
        "step_id",
        "target_node_id",
        "fields",
        "plan_sha256",
        "answered_by",
        "control_receipts",
        "answer",
    ):
        if event.data.get(key) != reproduced.data.get(key):
            raise _invalid()
    # Reproduce 009's observation from the already validated original answer.
    # A fresh event UUID/time would otherwise change the source proof and every
    # step observation on each SQL CAS replay. No caller-authored observation
    # grants authority or replaces the original answer validator.
    if event.data != reproduced.data or event.sequence not in (0, len(prefix) + 1):
        raise _invalid()
    reproduced.event_id = event.event_id
    reproduced.created_at = event.created_at
    reproduced.sequence = event.sequence
    answered_step = next(step for step in replay.steps if step.step_id == event.data["step_id"])
    try:
        record_user_feedback(replay, reproduced, step=answered_step)
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc
    expected_observation = replay.events[-1]
    observations = [row for row in additions if row.event_id == expected_observation.event_id]
    if len(observations) != 1 or len(additions) < 2 or observations[0] is not additions[1]:
        raise _invalid()
    observation = observations[0]
    try:
        recorded_at = observation.data["recorded_at"]
        if datetime.fromisoformat(recorded_at).tzinfo is None:
            raise _invalid()
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc
    # Only the host recording clock differs when projecting the same source
    # again. Retain it after checking the complete freshly derived projection;
    # all step fields and all observation content remain compared below.
    expected_observation.data["recorded_at"] = recorded_at
    answered_step.observations[-1]["recorded_at"] = recorded_at
    if (
        observation.run_id != expected_observation.run_id
        or observation.event_type != expected_observation.event_type
        or observation.message != expected_observation.message
        or observation.data != expected_observation.data
        or observation.sequence not in (0, len(prefix) + 2)
    ):
        raise _invalid()
    if observation.sequence:
        answered_step.observations[-1]["sequence"] = observation.sequence
    # Host queue/status fields and resume notes are handled by their existing
    # repository guards. A clarification cannot add tools, replace results or
    # alter any original step beyond what the original answer validator allows.
    excluded = {"metadata", "events", "updated_at", "status"}
    if {key: value for key, value in run.to_dict().items() if key not in excluded} != {
        key: value for key, value in replay.to_dict().items() if key not in excluded
    } or any(
        run.metadata.get(key) != replay.metadata.get(key)
        for key in ("plan", "reference_clarifications", "observation_count")
    ):
        raise _invalid()
    return replay


def _revised_contract(replay: Any, previous: Any) -> dict[str, Any]:
    original = validate_contract(previous.metadata[CONTRACT_KEY])
    payload = original.model_dump(mode="json", exclude={"digest"})
    payload["input_data"] = _plan_input(replay)
    payload["revision"] = original.revision + 1
    payload["previous_digest"] = original.digest
    for source in payload["input_sources"]:
        if source["kind"] == "host_context" and source["ref"] == previous.run_id:
            source["digest"] = canonical_digest(payload["input_data"])
    frozen = freeze_contract(payload, previous=previous.metadata[CONTRACT_KEY])
    validate_contract_input(frozen)
    return frozen


def prepare_clarification_revision(run: Any, previous: Any) -> None:
    """Prepare only the validated answer revision; the caller still needs SQL CAS."""
    if not previous.metadata.get(CONTRACT_KEY):
        return
    if run.metadata.get(CONTRACT_KEY) != previous.metadata[CONTRACT_KEY]:
        raise _invalid()
    history = _history(previous)
    replay = _answer_transition(run, previous)
    revised = _revised_contract(replay, previous)
    run.metadata[HISTORY_KEY] = [*history, copy.deepcopy(previous.metadata[CONTRACT_KEY])]
    run.metadata[CONTRACT_KEY] = revised
    run.add_event(
        "task.contract_revised",
        "原澄清答复已形成待持久化的子任务合同修订",
        {
            "reason": "clarification_answer",
            "revision": revised["revision"],
            "previous_digest": revised["previous_digest"],
            "contract_digest": revised["digest"],
            "source_event_id": run.events[len(previous.events)].event_id,
        },
    )


def validate_contract_revision(run: Any, previous: Any) -> bool:
    """Reproduce a revision against the stored original; this does not permit save."""
    original = previous.metadata.get(CONTRACT_KEY)
    incoming = run.metadata.get(CONTRACT_KEY)
    if incoming == original:
        if run.metadata.get(HISTORY_KEY, []) != previous.metadata.get(HISTORY_KEY, []):
            raise _invalid()
        return False
    if not original or not incoming:
        raise _invalid()
    history = _history(previous)
    replay = _answer_transition(run, previous)
    if incoming != _revised_contract(replay, previous) or run.metadata.get(HISTORY_KEY) != [
        *history,
        original,
    ]:
        raise _invalid()
    revisions = [
        event
        for event in run.events[len(previous.events) :]
        if event.event_type == "task.contract_revised"
    ]
    if len(revisions) != 1:
        raise _invalid()
    event = revisions[0]
    if event.run_id != run.run_id or any(
        event.data.get(key) != value
        for key, value in {
            "reason": "clarification_answer",
            "revision": incoming["revision"],
            "previous_digest": original["digest"],
            "contract_digest": incoming["digest"],
            "source_event_id": run.events[len(previous.events)].event_id,
        }.items()
    ):
        raise _invalid()
    return True
