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
        raise SubtaskContractError("subtask_parent_unavailable", "子任务发布前原父任务必须已持久化")
    if _parent_reconciliation_required(db, parent):
        raise SubtaskContractError(
            "subtask_reconciliation_required", "父任务存在未知业务效果，须先核对原回执"
        )
    if migrating:
        # Only the dedicated pristine-SQL migration may replace this child's
        # historical projection. Other siblings keep their original obligations.
        parent.metadata["child_results"] = {
            key: value
            for key, value in (parent.metadata.get("child_results") or {}).items()
            if key != run.run_id
        }
    prepare_subtask_contract(run, read)
    contract = validate_subtask_binding(run, parent)
    check_subtask_execution(
        run, read, read_control=lambda identity: _read_control(db, identity), admitting=True
    )
    children = parent.metadata.get("child_results") or {}
    if len(children) >= 256 and run.run_id not in children:
        raise SubtaskContractError("subtask_capacity_exceeded", "原父任务的子任务登记容量已满")
    for child_id in children:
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
    from app.application.agent_orchestrator.subtask_contract_revisions import (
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
