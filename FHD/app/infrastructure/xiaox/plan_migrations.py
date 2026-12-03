"""Recoverable plan handoff on the original binding, SQL CAS and task history.

The existing hierarchy validator owns the plan rules and the dispatcher still
owns execution. This module only stages a product migration contract and commits
its activation alongside the original plan revision.
"""

from __future__ import annotations

import copy
from typing import Any

from pydantic import ValidationError

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.execution_migration import (
    MigrationError,
    plan_migration_id,
    prepare_plan_migration,
    validate_plan_migration,
)
from app.domain.task_lifecycle.hierarchy import HierarchyError, HierarchyRevision, revise_hierarchy
from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingError

MIGRATIONS_KEY = "runtime_migrations"
_EVENT = "runtime.migration."


def _normalized(proposal):
    try:
        return HierarchyRevision.model_validate(proposal).model_dump(mode="json")
    except ValidationError as exc:
        raise XiaoxBindingError("hierarchy_invalid", "任务分解修订不符合当前合同") from exc


def _constraints(run, metadata, controls):
    return {
        "budget": run.metadata.get("ai_cost_budget_units"),
        "spent": run.metadata.get("ai_cost_units_total", 0),
        "reserved": run.metadata.get("reserved_cost_units", 0),
        "control": run.metadata.get("control"),
        "control_commands": controls,
        "checkpoint": run.metadata.get("checkpoint"),
        "runtime_config": metadata.get("runtime_config"),
        "allowed_actions": metadata.get("allowed_actions"),
        "model_requests": {
            key: value.get("state") for key, value in (metadata.get("model_requests") or {}).items()
        },
    }


def _candidate(store, run, metadata, proposal, validator):
    if metadata.get("active_phase") == "verification":
        raise XiaoxBindingError("verification_only", "独立核验阶段不能修改任务分解")
    if metadata.get("waiting_input"):
        raise XiaoxBindingError("waiting_user", "请先补充原任务所需信息")
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled

    if model_unsettled(metadata):
        raise XiaoxBindingError("reconciliation_required", "原模型请求尚待核实，不能切换计划")
    store._validate_goal(run, metadata)
    replacements = {
        **(run.metadata.get("runtime_hierarchy") or {}).get("replacements", {}),
        **proposal.get("replacements", {}),
    }
    if replacements:
        from app.infrastructure.xiaox.receipts import read_call_receipt

        for call in (metadata.get("calls") or {}).values():
            if call.get("goal_node_id") not in replacements:
                continue
            observed = read_call_receipt(store, XiaoxBinding(run), call)
            if observed != call.get("receipt") or observed.get("status") != call.get("state"):
                raise XiaoxBindingError(
                    "migration_receipt_changed", "原失败回执已变化，请先核对当前业务事实"
                )
            if observed.get("definitive_failure") is not True:
                raise XiaoxBindingError(
                    "hierarchy_replacement_unsafe", "原操作尚未证明没有业务效果，不能替代执行"
                )
    plan = _derive_plan(run, metadata, proposal)
    if validator is not None:
        validator(XiaoxBinding(run), plan)
    return plan


def _derive_plan(run, metadata, proposal):
    """Use the same pure hierarchy rules at preparation and repository admission."""
    contract = run.metadata.get("runtime_goal_contract")
    if not isinstance(contract, dict):
        raise XiaoxBindingError("goal_required", "原任务缺少持久目标合同")
    from app.domain.task_lifecycle.replanning_outcomes import original_obligations

    try:
        plan = revise_hierarchy(
            run.metadata.get("runtime_hierarchy"),
            proposal,
            original_goal=contract["request"]["text"],
            calls=metadata.get("calls") or {},
            allowed_actions=metadata.get("allowed_actions"),
            budget_units=run.metadata.get("ai_cost_budget_units"),
            original_obligations=original_obligations(run),
        )
    except HierarchyError as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc
    plan.update(
        owner_run_id=run.run_id,
        root_run_id=(run.metadata.get("task_context") or {}).get("root_run_id")
        or (run.metadata.get("runtime_context") or {}).get("root_run_id")
        or run.run_id,
        goal_contract_digest=contract["digest"],
    )
    return plan


def _contract(run, metadata, proposal, plan, generation, controls):
    return prepare_plan_migration(
        run_id=run.run_id,
        proposal=proposal,
        previous_plan=run.metadata.get("runtime_hierarchy"),
        next_plan=plan,
        generation=generation,
        calls=metadata.get("calls") or {},
        identity_digest=metadata["identity_digest"],
        goal_digest=run.metadata["runtime_goal_digest"],
        constraints=_constraints(run, metadata, controls),
    )


def _already_applied(run, proposal):
    return any(
        _normalized(row.get("proposal")) == proposal
        for row in (run.metadata.get("runtime_hierarchy") or {}).get("revisions", [])
    )


def _event(run, entry):
    run.add_event(
        _EVENT + entry["state"],
        "原任务执行迁移状态已持久化",
        {"migration_id": entry["migration_id"], "record_digest": canonical_digest(entry)},
    )


def prepare_plan_revision(store, run_id, proposal, *, generation, validator=None):
    """Persist intent and affected-node admission before activating any new plan."""
    proposal = _normalized(proposal)
    migration_id = plan_migration_id(run_id, proposal)
    controls = []

    def guard(db, run, metadata, current):
        controls[:] = _own_root(store, generation, db, run, metadata, current)

    def prepare(run, metadata):
        records = run.metadata.setdefault(MIGRATIONS_KEY, {})
        if migration_id in records:
            validate_plan_migration(records[migration_id])
            return
        if _already_applied(run, proposal):
            return  # A pre-migration-protocol revision remains its original evidence.
        if any(row.get("state") in {"prepared", "waiting"} for row in records.values()):
            raise XiaoxBindingError("hierarchy_version_conflict", "原任务有待完成的计划交接")
        if len(records) >= 64:
            raise XiaoxBindingError("migration_limit", "原任务迁移次数已达上限")
        plan = _candidate(store, run, metadata, proposal, validator)
        entry = _contract(run, metadata, proposal, plan, generation, controls)
        entry.update(created_at=utc_now_iso(), updated_at=utc_now_iso())
        records[migration_id] = entry
        _event(run, entry)

    try:
        return store.update(
            run_id,
            prepare,
            generation=generation,
            guard=guard,
            skip_unchanged=True,
        )
    except MigrationError as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc


def commit_plan_revision(store, run_id, proposal, *, generation, validator=None):
    """Revalidate and activate the plan and its migration receipt in one SQL CAS."""
    proposal = _normalized(proposal)
    migration_id = plan_migration_id(run_id, proposal)
    observed_digest = ""
    controls = []

    def guard(db, run, metadata, current):
        controls[:] = _own_root(store, generation, db, run, metadata, current)

    def commit(run, metadata):
        nonlocal observed_digest
        records = run.metadata.get(MIGRATIONS_KEY) or {}
        entry = records.get(migration_id)
        if entry is None:
            if _already_applied(run, proposal):
                return
            raise XiaoxBindingError("migration_missing", "原计划交接准备记录不存在")
        validate_plan_migration(entry)
        if entry["state"] in {"committed", "completed"}:
            if not _already_applied(run, proposal):
                raise XiaoxBindingError("migration_source_changed", "迁移回执与原计划不一致")
            return
        if entry["state"] not in {"prepared", "waiting"}:
            raise XiaoxBindingError("migration_aborted", "原计划交接已停止，请重新读取当前任务")
        observed_digest = entry["contract_digest"]
        if entry["source_plan_digest"] != canonical_digest(run.metadata.get("runtime_hierarchy")):
            raise XiaoxBindingError("migration_source_changed", "原计划已变化，请重新评估交接")
        plan = _candidate(store, run, metadata, proposal, validator)
        fresh = _contract(run, metadata, proposal, plan, entry["generation"], controls)
        if fresh["contract_digest"] != observed_digest:
            raise XiaoxBindingError("migration_source_changed", "原事实、预算或执行范围已变化")
        previous = run.metadata.get("runtime_hierarchy")
        run.metadata["runtime_hierarchy"] = plan
        event = run.add_event(
            "runtime.hierarchy.revised",
            "原任务层级计划已持久化",
            {
                "version": plan["version"],
                "proposal": proposal,
                "previous_digest": canonical_digest(previous),
                "plan_digest": canonical_digest(plan),
            },
        )
        from app.domain.task_lifecycle.replanning import record_replanning_decision

        record_replanning_decision(run, previous, plan, proposal, event)
        entry.update(state="committed", committed_generation=generation, updated_at=utc_now_iso())
        _event(run, entry)

    try:
        return store.update(
            run_id,
            commit,
            generation=generation,
            guard=guard,
            skip_unchanged=True,
        )
    except MigrationError as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc
    except XiaoxBindingError as exc:
        # A stale owner must not cancel a newer owner's work. Only a proved
        # source/plan conflict retires this exact immutable prepared contract.
        if observed_digest and exc.code in {
            "migration_source_changed",
            "hierarchy_version_conflict",
            "hierarchy_started_node",
            "hierarchy_capability_mismatch",
            "permission_denied",
            "migration_receipt_changed",
            "hierarchy_replacement_unsafe",
        }:
            reason_code = exc.code

            def abort(run, _metadata):
                entry = (run.metadata.get(MIGRATIONS_KEY) or {}).get(migration_id)
                if (
                    entry
                    and entry.get("state") in {"prepared", "waiting"}
                    and (entry.get("contract_digest") == observed_digest)
                ):
                    entry.update(state="aborted", reason_code=reason_code, updated_at=utc_now_iso())
                    _event(run, entry)

            try:
                store.update(run_id, abort, generation=generation, guard=guard, skip_unchanged=True)
            except XiaoxBindingError as abort_error:
                # A newer grant or control command owns the record now. Keep
                # its prepared evidence and expose both the original conflict
                # and the reason this former owner could not retire it.
                raise exc from abort_error
        raise


def apply_plan_revision(store, run_id, proposal, *, generation, validator=None):
    """Prepare then commit in one SQL transaction.

    The commit CAS still sees a persisted prepared snapshot, but a failed
    activation rolls back that snapshot so the original run is unchanged.
    """
    import copy

    from app.application.agent_runtime.verification_budget import time_budget_write
    from app.application.aiopen.service import api_key_execution_publication_scope
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.replanning import record_replanning_decision

    proposal = _normalized(proposal)
    migration_id = plan_migration_id(run_id, proposal)

    def prepare(run, metadata, controls):
        records = run.metadata.setdefault(MIGRATIONS_KEY, {})
        if migration_id in records:
            validate_plan_migration(records[migration_id])
            return
        if _already_applied(run, proposal):
            return
        if any(row.get("state") in {"prepared", "waiting"} for row in records.values()):
            raise XiaoxBindingError("hierarchy_version_conflict", "原任务有待完成的计划交接")
        if len(records) >= 64:
            raise XiaoxBindingError("migration_limit", "原任务迁移次数已达上限")
        plan = _candidate(store, run, metadata, proposal, validator)
        entry = _contract(run, metadata, proposal, plan, generation, controls)
        entry.update(created_at=utc_now_iso(), updated_at=utc_now_iso())
        records[migration_id] = entry
        _event(run, entry)

    def commit(run, metadata, controls):
        records = run.metadata.get(MIGRATIONS_KEY) or {}
        entry = records.get(migration_id)
        if entry is None:
            if _already_applied(run, proposal):
                return
            raise XiaoxBindingError("migration_missing", "原计划交接准备记录不存在")
        validate_plan_migration(entry)
        if entry["state"] in {"committed", "completed"}:
            if not _already_applied(run, proposal):
                raise XiaoxBindingError("migration_source_changed", "迁移回执与原计划不一致")
            return
        if entry["state"] not in {"prepared", "waiting"}:
            raise XiaoxBindingError("migration_aborted", "原计划交接已停止，请重新读取当前任务")
        if entry["source_plan_digest"] != canonical_digest(run.metadata.get("runtime_hierarchy")):
            raise XiaoxBindingError("migration_source_changed", "原计划已变化，请重新评估交接")
        plan = _candidate(store, run, metadata, proposal, validator)
        fresh = _contract(run, metadata, proposal, plan, entry["generation"], controls)
        if fresh["contract_digest"] != entry["contract_digest"]:
            raise XiaoxBindingError("migration_source_changed", "原事实、预算或执行范围已变化")
        previous = run.metadata.get("runtime_hierarchy")
        run.metadata["runtime_hierarchy"] = plan
        event = run.add_event(
            "runtime.hierarchy.revised",
            "原任务层级计划已持久化",
            {
                "version": plan["version"],
                "proposal": proposal,
                "previous_digest": canonical_digest(previous),
                "plan_digest": canonical_digest(plan),
            },
        )
        record_replanning_decision(run, previous, plan, proposal, event)
        entry.update(state="committed", committed_generation=generation, updated_at=utc_now_iso())
        _event(run, entry)

    try:
        for _ in range(8):
            snapshot = store.repository.get(run_id)
            if snapshot is None:
                raise XiaoxBindingError("binding_missing", "原任务不存在")
            store._reject_legacy_binding(snapshot)
            controls: list[Any] = []

            def guard(db, run, metadata, current, _controls=controls):
                _controls[:] = _own_root(store, generation, db, run, metadata, current)

            with time_budget_write(run_id):
                with (
                    api_key_execution_publication_scope(
                        snapshot.metadata.get("runtime_context") or {}
                    ) as credential_current,
                    store.repository.transaction() as db,
                ):
                    db.query(AgentRunRecord).filter_by(run_id=run_id).update(
                        {AgentRunRecord.status: AgentRunRecord.status},
                        synchronize_session=False,
                    )
                    record = db.get(AgentRunRecord, run_id, populate_existing=True)
                    locked = store.repository._record_to_run(record) if record is not None else None
                    if locked is None:
                        raise XiaoxBindingError("binding_missing", "原任务不存在")
                    if locked.to_dict() != snapshot.to_dict():
                        continue
                    prepared = copy.deepcopy(snapshot)
                    metadata = prepared.metadata.setdefault("xiaox_runtime", {})
                    store._validate_current(
                        prepared,
                        metadata,
                        generation,
                        locked_db=db,
                        credential_current=credential_current,
                    )
                    guard(db, prepared, metadata, credential_current)
                    prepare(prepared, metadata, controls)
                    if prepared.to_dict() != snapshot.to_dict():
                        if not store.repository.save_if_unchanged_in_session(
                            db, prepared, snapshot, skip_unchanged=True
                        ):
                            db.rollback()
                            continue
                        record = db.get(AgentRunRecord, run_id, populate_existing=True)
                        prepared = store.repository._record_to_run(record)
                        if prepared is None:
                            raise XiaoxBindingError("binding_missing", "原任务不存在")
                    current = copy.deepcopy(prepared)
                    metadata = current.metadata.setdefault("xiaox_runtime", {})
                    commit(current, metadata, controls)
                    if current.to_dict() != prepared.to_dict():
                        if not store.repository.save_if_unchanged_in_session(
                            db, current, prepared, skip_unchanged=True
                        ):
                            db.rollback()
                            continue
            return store.get(run_id)
        raise XiaoxBindingError("binding_conflict", "任务状态已变化，请重新读取")
    except MigrationError as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc


def resume_pending_plan_migration(bridge, binding):
    """The normal MCP entry resumes original prepared work before new dispatch."""
    from app.infrastructure.xiaox.hierarchy_tools import _validate_hierarchy_capabilities

    records = binding.run.metadata.get(MIGRATIONS_KEY) or {}
    pending = [row for row in records.values() if row.get("state") in {"prepared", "waiting"}]
    if len(pending) > 1:
        raise XiaoxBindingError("migration_conflict", "存在冲突的原迁移记录，请核实")
    for entry in pending:
        binding = commit_plan_revision(
            bridge.store,
            binding.run_id,
            entry["proposal"],
            generation=binding.metadata["generation"],
            validator=lambda current, plan: _validate_hierarchy_capabilities(bridge, current, plan),
        )
    return binding


def migration_view(run):
    """Bounded task progress; contract internals and credential scopes stay in SQL."""
    return [
        {
            key: row.get(key)
            for key in (
                "migration_id",
                "state",
                "source_plan_version",
                "target_plan_version",
                "affected_node_ids",
                "inherited_node_ids",
                "reason_code",
            )
        }
        for row in list((run.metadata.get(MIGRATIONS_KEY) or {}).values())[-8:]
    ]


def preserve_migration_evidence(run, previous, *, cas):
    """Stale display saves cannot erase a freeze or manufacture an activation."""
    old = (previous.metadata.get(MIGRATIONS_KEY) or {}) if previous else {}
    new = run.metadata.get(MIGRATIONS_KEY) or {}
    events = {
        row.event_id: row
        for row in (previous.events if previous else [])
        if row.event_type.startswith(_EVENT)
    }
    if not cas:
        if old:
            run.metadata[MIGRATIONS_KEY] = copy.deepcopy(old)
        else:
            run.metadata.pop(MIGRATIONS_KEY, None)
        run.events = [row for row in run.events if not row.event_type.startswith(_EVENT)]
        run.events.extend(copy.deepcopy(list(events.values())))
        return
    if not isinstance(old, dict) or not isinstance(new, dict) or old.keys() - new.keys():
        raise ValueError("original migration records cannot be removed")
    if len(new) > 64:
        raise ValueError("migration record limit exceeded")
    if new and previous is None:
        raise ValueError("migration requires the original persisted task")
    added = [
        row
        for row in run.events
        if row.event_type.startswith(_EVENT) and row.event_id not in events
    ]
    for row in run.events:
        if row.event_id in events and row.to_dict() != events[row.event_id].to_dict():
            raise ValueError("original migration event cannot change")
    if events.keys() - {row.event_id for row in run.events}:
        raise ValueError("original migration event cannot be removed")
    changed = []
    for key, entry in new.items():
        validate_plan_migration(entry)
        if key != entry["migration_id"] or entry["run_id"] != run.run_id:
            raise ValueError("migration must retain its original task identity")
        prior = old.get(key)
        if prior == entry:
            continue
        changed.append(key)
        if prior is None:
            if entry["state"] != "prepared" or entry["source_plan_digest"] != canonical_digest(
                previous.metadata.get("runtime_hierarchy")
            ):
                raise ValueError("migration preparation requires its original plan")
            from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal

            validate_runtime_goal(previous)
            metadata = previous.metadata.get("xiaox_runtime") or {}
            plan = _derive_plan(previous, metadata, entry["proposal"])
            expected = _contract(
                previous, metadata, entry["proposal"], plan, metadata["generation"], []
            )
            # The host SQL guard binds current control commands. The repository
            # independently derives every plan and identity binding from the
            # original snapshot; a recomputed checksum is not that proof.
            if any(
                entry[key] != value
                for key, value in expected.items()
                if key not in {"state", "constraints_digest", "contract_digest"}
            ):
                raise ValueError("migration preparation must derive from the original SQL task")
        elif (
            prior["contract_digest"] != entry["contract_digest"]
            or prior.get("created_at") != entry.get("created_at")
            or prior["state"] not in {"prepared", "waiting"}
            or entry["state"] not in {"committed", "aborted", "blocked", "waiting"}
        ):
            raise ValueError("migration contract or terminal state cannot change")
        matches = [row for row in added if row.data.get("migration_id") == key]
        if (
            len(matches) != 1
            or matches[0].event_type != _EVENT + entry["state"]
            or (
                matches[0].run_id != run.run_id
                or matches[0].data.get("record_digest") != canonical_digest(entry)
            )
        ):
            raise ValueError("migration transition requires its original SQL event")
        if entry["state"] == "committed":
            if (
                entry["target_plan_digest"]
                != canonical_digest(run.metadata.get("runtime_hierarchy"))
                or not _already_applied(run, entry["proposal"])
                or entry.get("committed_generation")
                != (previous.metadata.get("xiaox_runtime") or {}).get("generation")
            ):
                raise ValueError("migration activation requires its target plan and current grant")
        elif "committed_generation" in entry:
            raise ValueError("uncommitted migration cannot claim a committing grant")
    if len(changed) != len(added):
        raise ValueError("migration event requires one state transition")
    if (
        previous is not None
        and (old or new)
        and (run.metadata.get("runtime_hierarchy") != previous.metadata.get("runtime_hierarchy"))
    ):
        activated = [
            entry
            for key, entry in new.items()
            if key in changed
            and entry["state"] == "committed"
            and (old.get(key) or {}).get("state") in {"prepared", "waiting"}
            and entry["source_plan_digest"]
            == canonical_digest(previous.metadata.get("runtime_hierarchy"))
        ]
        if len(activated) != 1:
            raise ValueError("plan activation and its original migration must commit together")


def _own_root(store, generation, db: Any, run: AgentRun, metadata: dict[str, Any], current: bool):
    from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord

    error = store.publication_error_in_session(
        db, run, metadata, generation=generation, credential_current=current
    )
    if error is not None:
        raise error
    root = run
    controls = []
    for _ in range(16):
        command = (
            db.query(AgentTaskCommandRecord)
            .filter_by(run_id=root.run_id)
            .order_by(
                AgentTaskCommandRecord.created_at.desc(), AgentTaskCommandRecord.command_id.desc()
            )
            .first()
        )
        controls.append(
            {
                "run_id": root.run_id,
                "command_id": command.command_id if command is not None else None,
                "action": command.action if command is not None else None,
            }
        )
        parent_id = (root.metadata.get("runtime_context") or {}).get("parent_run_id")
        if not parent_id:
            break
        record = db.get(AgentRunRecord, parent_id, populate_existing=True)
        parent = store.repository._record_to_run(record) if record is not None else None
        if parent is None:
            raise XiaoxBindingError("owner_changed", "原父任务不可核验")
        if parent.metadata.get("runtime_hierarchy"):
            raise XiaoxBindingError(
                "hierarchy_owned_by_ancestor", "请由原父任务细化同一目标树，不能另建分解树"
            )
        root = parent
    owner = root.metadata.get("runtime_hierarchy_owner_run_id")
    if owner not in (None, run.run_id):
        raise XiaoxBindingError(
            "hierarchy_owned_by_ancestor", "同一根任务已有层级计划，请继续原目标树"
        )
    context_root = (run.metadata.get("runtime_context") or {}).get("root_run_id")
    task_root = (run.metadata.get("task_context") or {}).get("root_run_id")
    if root.run_id != run.run_id and context_root in (None, "") and task_root in (None, ""):
        raise XiaoxBindingError("owner_changed", "后代任务缺少原根任务身份，不能另立根目标")
    if context_root not in (None, "", root.run_id) or task_root not in (
        None,
        "",
        root.run_id,
    ):
        raise XiaoxBindingError("owner_changed", "根任务身份与原 SQL 父子关联不一致")
    if owner is None:
        original = copy.deepcopy(root)
        root.metadata["runtime_hierarchy_owner_run_id"] = run.run_id
        root.add_event(
            "runtime.hierarchy.owner",
            data={"root_run_id": root.run_id, "owner_run_id": run.run_id},
        )
        if root is not run and not store.repository.save_if_unchanged_in_session(
            db, root, original
        ):
            raise XiaoxBindingError("hierarchy_version_conflict", "原根任务已变化，请重新读取")
    # Publication permits late facts after token expiry, while activating a
    # plan admits future work. A grant can expire while waiting for this lock.
    store._validate_grant(run, metadata, generation)
    return controls
