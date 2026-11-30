"""Recover independently invalidated dependencies through the original SQL run and worker."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any, cast

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.plan_revision import (
    PlanRevisionConflict,
    PlanRevisionError,
    _assert_checkpoint,
    _saved_plan,
    _scope_context,
    affected_node_ids,
)
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
from app.application.workflow.workflow_types import plan_fingerprint


def invalidate_dependencies(
    orchestrator: Any,
    run_id: str,
    source_node_ids: set[str],
    *,
    reason: str,
    receipt_id: str | dict[str, str],
    context: dict[str, Any],
) -> AgentRun:
    """Re-read original receipts, then invalidate only their affected subgraph.

    A caller supplies a receipt identity, never an accepted/invalid flag. The
    existing independent verifier must observe a concrete contradiction. Undo
    remains work of the original claimed worker and its normal authorization.
    """
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.verification_integrity import (
        unchanged_receipt_observation,
    )

    previous = cast(AgentRun | None, orchestrator._repo.get(run_id))
    if previous is None:
        raise PlanRevisionError("原任务不存在")
    _assert_checkpoint(previous)
    plan = _saved_plan(previous)
    if not source_node_ids or not source_node_ids <= {node.node_id for node in plan.nodes}:
        raise PlanRevisionError("依赖失效必须绑定原图中的具体节点")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise PlanRevisionError("必须提供明确且有界的失效原因")
    # The authenticated caller/owner binding is rechecked by the same permission
    # adapter before each independent observation below.
    actor = str(context.get("user_id") or "")
    current_context = _scope_context(previous, actor, context)
    receipts = (
        receipt_id if isinstance(receipt_id, dict) else dict.fromkeys(source_node_ids, receipt_id)
    )
    if set(receipts) != source_node_ids or len(set(receipts.values())) != len(source_node_ids):
        raise PlanRevisionError("每个失效来源必须绑定各自的原始调用回执")
    prior_records = previous.metadata.get("dependency_invalidations") or []
    if any(
        record.get("status") == "invalid"
        and record.get("revision") == plan.revision
        and record.get("receipt_ids") == receipts
        for record in prior_records
    ):
        return previous
    candidate = copy.deepcopy(previous)
    evidence: list[dict[str, Any]] = []
    for node_id in sorted(source_node_ids):
        step = next((item for item in candidate.steps if item.node_id == node_id), None)
        call = latest_step_call(candidate, step) if step is not None else None
        if step is None or call is None or call.call_id != receipts[node_id]:
            raise PlanRevisionError("失效回执不属于指定节点或不是其原始当前尝试")
        if actor_tool_denial(step.tool_id, step.action, current_context, call.params) is not None:
            raise PlanRevisionError("当前权限不允许读取失效来源的业务证据")
        original = copy.deepcopy(call)
        report = verify_step_result(run=candidate, step=step, call=call, context=current_context)
        if (
            report.get("status") != "failed"
            or report.get("accepted") is not False
            or unchanged_receipt_observation(original, call) is None
            or not any(
                check.get("status") == "failed" and check.get("evidence")
                for check in report.get("checks") or []
            )
        ):
            raise PlanRevisionError("独立回读尚未证明前置事实失效；原始回执保留，不能自动补偿")
        evidence.append(
            {
                "node_id": node_id,
                "call_id": call.call_id,
                "previous_verification": copy.deepcopy(original.metadata.get("verification")),
                "verification": copy.deepcopy(report),
            }
        )
    affected = sorted(affected_node_ids(plan, source_node_ids))
    identity = canonical_hash(
        [
            run_id,
            plan.revision,
            receipts,
            [row["verification"]["evidence_sha256"] for row in evidence],
        ]
    )
    record = {
        "invalidation_id": identity,
        "revision": plan.revision,
        "source_node_ids": sorted(source_node_ids),
        "affected_node_ids": affected,
        "receipt_ids": dict(receipts),
        "reason": reason.strip(),
        "evidence": evidence,
        "status": "invalid",
        "compensation_status": "pending_original_worker",
    }
    candidate.metadata["dependency_invalidations"] = [*copy.deepcopy(prior_records), record]
    if candidate.status in {
        "queued",
        "paused",
        "waiting_user",
        "waiting_approval",
        "waiting_input",
    }:
        candidate.status = "blocked"
    candidate.add_event(
        "workflow.dependencies_invalidated",
        "独立回读证明前置事实失效",
        {key: value for key, value in record.items() if key != "evidence"},
    )
    if not orchestrator._repo.save_if_unchanged(candidate, previous):
        raise PlanRevisionConflict("核验期间任务已变化，失效结论未覆盖新版本")
    return candidate


def compensate_invalid_dependencies(
    orchestrator: Any, run: AgentRun, *, runtime_context: dict[str, Any]
) -> list[dict[str, Any]]:
    """The original claimed worker may compensate only independently affected effects."""
    from app.application.agent_orchestrator.compensation import (
        execute_authorized_compensation,
        run_compensations,
    )
    from app.application.agent_orchestrator.result_verification import verified_effect_receipt
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository

    intent = run.metadata.get("dependency_compensation") or {}
    checkpoint = dependency_compensation_checkpoint(run)
    if not isinstance(orchestrator._repo, ClaimedRunRepository) or not (
        run.status == "failed"
        or (
            run.status == "running"
            and intent.get("state") == "running"
            and checkpoint is not None
            and checkpoint["intent_id"] == intent.get("intent_id")
        )
    ):
        return []
    context = _scope_context(run, run.user_id, runtime_context)
    plan = _saved_plan(run)
    affected: set[str] = set()
    for record in run.metadata.get("dependency_invalidations") or []:
        if record.get("status") == "invalid":
            affected.update(record.get("affected_node_ids") or [])
            affected.update(affected_node_ids(plan, set(record.get("source_node_ids") or [])))
    results = []
    for step in reversed(tuple(run.steps)):
        if (
            step.node_id not in affected
            or step.idempotent
            or not verified_effect_receipt(run, step)
        ):
            continue

        def execute(
            tool_id: str, action: str, params: dict[str, Any], *, source: str = step.step_id
        ) -> dict[str, Any]:
            return execute_authorized_compensation(
                orchestrator,
                run,
                tool_id,
                action,
                params,
                runtime_context=context,
                source_step_id=source,
            )

        results.extend(
            run_compensations(
                run,
                plan=plan,
                node_ids={step.node_id},
                runtime_context=context,
                execute=execute,
                persist=orchestrator._repo.save,
            )
        )
        if run.status == "waiting_user" or any(row.get("outcome") == "unknown" for row in results):
            break
    return results


def invalidated_dependency_receipts(run: AgentRun) -> dict[str, Any] | None:
    """Revalidate the original positive receipt and its independent contradiction."""
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
    )
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.verification_integrity import (
        unchanged_receipt_observation,
    )

    try:
        records = [
            row
            for row in run.metadata.get("dependency_invalidations") or []
            if row.get("status") == "invalid"
        ]
        if not records:
            return None
        context = dict(run.metadata.get("runtime_context") or {})
        if not isinstance(context.get("_actor_authorization"), dict):
            context["user_id"] = run.user_id
        sources: dict[str, str] = {}
        for record in records:
            observed = {}
            for observation in record["evidence"]:
                step = next(item for item in run.steps if item.node_id == observation["node_id"])
                call = latest_step_call(run, step)
                if call is None or call.call_id != observation["call_id"]:
                    return None
                if actor_tool_denial(step.tool_id, step.action, context, call.params) is not None:
                    return None
                prior = copy.deepcopy(call)
                prior.metadata["verification"] = copy.deepcopy(observation["previous_verification"])
                if (
                    not _accepted_report_valid(run, step, prior)
                    or call.metadata.get("verification") != observation["verification"]
                    or observation["verification"].get("status") != "failed"
                    or observation["verification"].get("accepted") is not False
                    or not any(
                        item.get("status") == "failed" and item.get("evidence")
                        for item in observation["verification"].get("checks") or []
                    )
                    or unchanged_receipt_observation(prior, call) is None
                ):
                    return None
                observed[step.node_id] = call.call_id
                sources[call.call_id] = canonical_hash(call.output)
            if observed != record["receipt_ids"] or set(observed) != set(record["source_node_ids"]):
                return None
        return {
            "invalidation_ids": sorted(row["invalidation_id"] for row in records),
            "source_receipts": sources,
            "source_node_ids": sorted({node for row in records for node in row["source_node_ids"]}),
            "historical_affected_node_ids": sorted(
                {node for row in records for node in row["affected_node_ids"]}
            ),
            "evidence_sha256": canonical_hash(records),
        }
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration):
        return None


def compensated_call(run: AgentRun, call: ToolCall) -> ToolCall | None:
    """Resolve an exact original undo receipt; a graph retirement never settles it."""
    from app.application.agent_orchestrator.compensation import _compensation_params, _spec_for
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
        verified_effect_receipt,
    )
    from app.domain.task_lifecycle.results import execution_result_requires_reconciliation

    try:
        source = next(step for step in run.steps if step.step_id == call.step_id)
        spec = _spec_for(call.tool_id, call.action)
        if (
            source.status != "completed"
            or call.status != "completed"
            or latest_step_call(run, source) is not call
            or execution_result_requires_reconciliation(call.output)
            or not spec
            or not spec.get("action")
        ):
            return None
        if not _accepted_report_valid(run, source, call):
            facts = invalidated_dependency_receipts(run)
            if facts is None or call.call_id not in facts["source_receipts"]:
                return None
        params = _compensation_params(spec, call.params, call.output)
        tool_id, action = str(spec.get("tool_id") or call.tool_id), str(spec["action"])
        identity = canonical_hash(
            {
                "run_id": run.run_id,
                "source_step_id": source.step_id,
                "tool_id": tool_id,
                "action": action,
                "params": params,
            }
        )
        undo = next(step for step in run.steps if step.step_id == f"step_compensation_{identity}")
        receipt = latest_step_call(run, undo)
        if (
            (undo.node_id, undo.tool_id, undo.action, undo.params, undo.depends_on)
            != (f"compensation_{identity}", tool_id, action, params, [source.step_id])
            or receipt is None
            or not verified_effect_receipt(run, undo)
            or not any(
                row.get("step_id") == source.step_id
                and row.get("compensation_step_id") == undo.step_id
                and row.get("call_id") == receipt.call_id
                and row.get("outcome") == "completed"
                and row.get("success") is True
                for row in run.metadata.get("compensation_results") or []
            )
        ):
            return None
        return receipt
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration):
        return None


def dependency_compensation_checkpoint(
    run: AgentRun,
    *,
    open_effects: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Prove a compensation-only admission; never make ordinary replay safe.

    A negative business observation is distinct from an unknown dispatch. The
    original accepted receipt and the independent contradiction must both bind
    the same immutable call. Any unclosed effect, unknown call or unknown undo
    keeps the original task parked for reconciliation.
    """
    from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
    from app.application.agent_orchestrator.budget import extract_ai_cost_budget_units
    from app.application.agent_orchestrator.compensation import (
        _compensation_params,
        _spec_for,
        compensation_enabled,
    )
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
        pending_execution_receipt,
        verified_effect_receipt,
    )
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.domain.task_lifecycle.results import execution_result_requires_reconciliation

    try:
        if (
            open_effects
            or run.metadata.get("non_retryable")
            or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
            or any(step.status in {"running", "retrying"} for step in run.steps)
        ):
            return None
        plan = _saved_plan(run)
        if not compensation_enabled(plan):
            return None
        context = dict(run.metadata.get("runtime_context") or {})
        if not isinstance(context.get("_actor_authorization"), dict):
            context["user_id"] = run.user_id
        facts = invalidated_dependency_receipts(run)
        if facts is None:
            return None
        source_calls = facts["source_receipts"]
        affected = set(facts["historical_affected_node_ids"]) | affected_node_ids(
            plan, set(facts["source_node_ids"])
        )
        for call in run.tool_calls:
            if (
                call.status == "running"
                or pending_execution_receipt(call.output)
                or execution_result_requires_reconciliation(call.output)
            ):
                return None
            if call.call_id in source_calls:
                continue
            step = next(item for item in run.steps if item.step_id == call.step_id)
            original = copy.deepcopy(step)
            original.params, original.output = (
                copy.deepcopy(call.params),
                copy.deepcopy(call.output),
            )
            if not _accepted_report_valid(run, original, call):
                return None
        attempts = {
            row.get("node_id"): row for row in run.metadata.get("compensation_results") or []
        }
        if any(row.get("outcome") == "unknown" for row in attempts.values()):
            return None
        targets = []
        for step in run.steps:
            if (
                step.node_id not in affected
                or step.node_id.startswith("compensation_")
                or step.idempotent
                or not verified_effect_receipt(run, step)
            ):
                continue
            spec = _spec_for(step.tool_id, step.action)
            latest_call = latest_step_call(run, step)
            if not spec or not spec.get("action") or latest_call is None:
                continue
            undo_params = _compensation_params(spec, step.params, step.output)
            if (
                actor_tool_denial(
                    str(spec.get("tool_id") or step.tool_id),
                    str(spec["action"]),
                    context,
                    undo_params,
                )
                is not None
            ):
                return None
            targets.append(
                {
                    "step_id": step.step_id,
                    "node_id": step.node_id,
                    "call_id": latest_call.call_id,
                    "input_sha256": canonical_hash(latest_call.params),
                    "output_sha256": canonical_hash(latest_call.output),
                    "tool_id": str(spec.get("tool_id") or step.tool_id),
                    "action": str(spec["action"]),
                    "params_sha256": canonical_hash(undo_params),
                    "declaration_sha256": canonical_hash(spec),
                }
            )
        if not targets:
            return None
        core = {
            "protocol": 1,
            "run_id": run.run_id,
            "user_id": run.user_id,
            "task_id": str((run.metadata.get("task_context") or {}).get("task_id") or run.run_id),
            "authorization_scope_sha256": authorization_scope_hash(context),
            "budget_units": extract_ai_cost_budget_units(run.metadata),
            "plan_revision": plan.revision,
            "plan_sha256": plan_fingerprint(plan),
            "invalidation_ids": facts["invalidation_ids"],
            "source_receipts": source_calls,
            "targets": sorted(targets, key=lambda row: row["step_id"]),
        }
        return {**core, "intent_id": canonical_hash(core), "state": "queued"}
    except (PlanRevisionError, ValueError, TypeError, KeyError, AttributeError, StopIteration):
        return None


def execute_dependency_compensation_checkpoint(
    orchestrator: Any,
    run: AgentRun,
    *,
    runtime_context: dict[str, Any] | None = None,
) -> AgentRun:
    """The original claimed worker handles only the admitted undo, never the graph."""
    from app.application.agent_orchestrator.resume_transaction import unresolved_effects
    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository

    if not isinstance(orchestrator._repo, ClaimedRunRepository):
        raise PlanRevisionError("依赖补偿只能由原执行队列已认领的worker处理")
    previous = copy.deepcopy(run)
    stored = run.metadata.get("dependency_compensation") or {}
    with orchestrator._repo._claim_transaction(run.run_id) as db:
        intent = dependency_compensation_checkpoint(run, open_effects=unresolved_effects(db, run))
    context = _scope_context(
        run, run.user_id, runtime_context or run.metadata.get("runtime_context") or {}
    )
    valid = (
        run.status in {"queued", "running"}
        and intent is not None
        and stored.get("intent_id") == intent["intent_id"]
        and stored.get("state") in {"queued", "running", "waiting_approval"}
    )
    if valid:
        assert intent is not None
        for target in intent["targets"]:
            source = next(step for step in run.steps if step.step_id == target["step_id"])
            if actor_tool_denial(source.tool_id, source.action, context, source.params) is not None:
                valid = False
                break
    if not valid:
        run.status, run.error = "blocked", "原依赖补偿证据或权限已改变，保留原回执等待核对"
        run.add_event("workflow.compensation_checkpoint_rejected", run.error)
        orchestrator._repo.save_if_unchanged(run, previous)
        return run
    assert intent is not None
    run.status, run.error = "running", ""
    run.metadata["dependency_compensation"] = {**stored, "state": "running"}
    run.metadata["dispatch"] = {
        **(run.metadata.get("dispatch") or {}),
        "state": "running",
        "mode": "dependency_compensation",
    }
    run.metadata["execution"] = {
        **(run.metadata.get("execution") or {}),
        "state": "active",
        "started_at": utc_now_iso(),
    }
    run.add_event(
        "workflow.compensation_dispatched",
        "原worker处理已确认依赖失效的补偿，不重跑原步骤",
        {"intent_id": intent["intent_id"]},
    )
    if not orchestrator._repo.save_if_unchanged(run, previous):
        raise PlanRevisionConflict("补偿检查点已变化，未开始任何补偿")
    try:
        results = compensate_invalid_dependencies(orchestrator, run, runtime_context=context)
        if run.status != "waiting_user":
            uncertain = any(row.get("outcome") == "unknown" for row in results) or bool(
                run.metadata.get("non_retryable")
            )
            run.metadata["dependency_compensation"]["state"] = "unknown" if uncertain else "settled"
            run.status = "blocked" if uncertain else "failed"
            run.error = (
                "补偿原回执尚需核对" if uncertain else "原业务目标因依赖失效失败；补偿结果分别保留"
            )
            run.add_event(
                "workflow.compensation_settled",
                run.error,
                {"intent_id": intent["intent_id"], "compensation_results": results},
            )
    finally:
        now = utc_now_iso()
        run.metadata["execution"] = {
            **(run.metadata.get("execution") or {}),
            "state": "idle",
            "finished_at": now,
        }
        run.metadata["dispatch"] = {
            **(run.metadata.get("dispatch") or {}),
            "state": run.status,
            "finished_at": now,
        }
        # Close only effects proved by their original independent receipts,
        # in the same claimed transaction as this outcome. Compensation's own
        # "done" marker never clears another unresolved business effect.
        with orchestrator._repo._claim_transaction(run.run_id) as db:
            orchestrator._repo._repository.save_in_session(db, run)
            unresolved_effects(db, run, clear_confirmed=True)
    return run


def dependency_compensation_outcome(run: AgentRun) -> tuple[str, str] | None:
    """Only this proved checkpoint may interpret a known invalid source as failure."""
    intent = run.metadata.get("dependency_compensation") or {}
    current = dependency_compensation_checkpoint(run)
    if current is None or current["intent_id"] != intent.get("intent_id"):
        return None
    if run.status == "failed" and intent.get("state") == "settled":
        attempts = {
            row.get("step_id"): row for row in run.metadata.get("compensation_results") or []
        }
        if all(
            attempts.get(target["step_id"], {}).get("outcome") in {"completed", "not_started"}
            for target in intent["targets"]
        ):
            return "failed", "dependency_invalidated"
    if run.status == "waiting_user" and intent.get("state") == "waiting_approval":
        if dependency_compensation_waiting_step(run) is not None:
            return "waiting_approval", ""
    return None


def dependency_compensation_waiting_step(run: AgentRun) -> AgentStep | None:
    intent = run.metadata.get("dependency_compensation") or {}
    current = dependency_compensation_checkpoint(run)
    if (
        intent.get("state") != "waiting_approval"
        or current is None
        or current["intent_id"] != intent.get("intent_id")
    ):
        return None
    step = next(
        (item for item in run.steps if item.step_id == intent.get("approval_step_id")), None
    )
    if step is None or step.status != "waiting_user" or step.attempt_count:
        return None
    for target in intent["targets"]:
        if (
            step.depends_on == [target["step_id"]]
            and step.tool_id == target["tool_id"]
            and step.action == target["action"]
            and canonical_hash(step.params) == target["params_sha256"]
        ):
            identity = canonical_hash(
                {
                    "run_id": run.run_id,
                    "source_step_id": target["step_id"],
                    "tool_id": step.tool_id,
                    "action": step.action,
                    "params": step.params,
                }
            )
            if (step.node_id, step.step_id) == (
                f"compensation_{identity}",
                f"step_compensation_{identity}",
            ):
                return step
    return None


def preserve_dependency_compensation(
    run: AgentRun,
    previous: AgentRun,
    *,
    allow_admission: bool,
) -> None:
    """Keep the original undo intent/attempts across delayed whole-run saves."""
    old, incoming = (
        previous.metadata.get("dependency_compensation"),
        run.metadata.get("dependency_compensation"),
    )
    if old is None:
        if incoming is not None and (
            not allow_admission or incoming != dependency_compensation_checkpoint(previous)
        ):
            raise PlanRevisionError("仅补偿意图必须绑定原始失效事实并经队列快照 CAS")
        return
    if incoming is None:
        run.metadata["dependency_compensation"] = copy.deepcopy(old)
    else:
        mutable = {"state", "approval_step_id"}
        if {key: value for key, value in old.items() if key not in mutable} != {
            key: value for key, value in incoming.items() if key not in mutable
        }:
            raise PlanRevisionError("原依赖补偿身份、范围和目标不可改写")
        if old.get("state") in {"settled", "unknown"} and incoming.get("state") != old.get("state"):
            run.metadata["dependency_compensation"] = copy.deepcopy(old)
        elif incoming.get("state") not in {
            "queued",
            "running",
            "waiting_approval",
            "settled",
            "unknown",
        }:
            raise PlanRevisionError("依赖补偿检查点状态无效")
    history, attempted = (
        previous.metadata.get("compensation_results") or [],
        run.metadata.get("compensation_results") or [],
    )
    if attempted[: len(history)] != history:
        if history[: len(attempted)] != attempted:
            raise PlanRevisionError("原补偿尝试和回执历史不可改写")
        run.metadata["compensation_results"] = copy.deepcopy(history)
    done = set(previous.metadata.get("compensated_node_ids") or [])
    claimed = set(run.metadata.get("compensated_node_ids") or [])
    if claimed - done:
        from app.application.agent_orchestrator.result_verification import verified_effect_receipt

        for node_id in claimed - done:
            source = next((step for step in run.steps if step.node_id == node_id), None)
            if source is None or not any(
                step.node_id.startswith("compensation_")
                and step.depends_on == [source.step_id]
                and verified_effect_receipt(run, step)
                for step in run.steps
            ):
                raise PlanRevisionError("补偿完成必须有原undo的独立核验回执")
    if done:
        run.metadata["compensated_node_ids"] = sorted(done | claimed)


def restore_dependency_evidence(
    orchestrator: Any, run_id: str, invalidation_id: str, *, context: dict[str, Any]
) -> AgentRun:
    """Clear invalidation only after readback proves the original facts again."""
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
        verify_step_result,
    )
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    previous = cast(AgentRun | None, orchestrator._repo.get(run_id))
    if previous is None:
        raise PlanRevisionError("原任务不存在")
    _assert_checkpoint(previous)
    current_context = _scope_context(previous, str(context.get("user_id") or ""), context)
    candidate = copy.deepcopy(previous)
    records = candidate.metadata.get("dependency_invalidations") or []
    record = next((row for row in records if row.get("invalidation_id") == invalidation_id), None)
    if record is None:
        raise PlanRevisionError("原依赖失效记录不存在")
    if record.get("status") == "restored":
        return previous
    plan = _saved_plan(candidate)
    affected = set(record["affected_node_ids"]) | affected_node_ids(
        plan, set(record["source_node_ids"])
    )
    restored = []
    for step in candidate.steps:
        if step.node_id not in affected or step.status != "completed":
            continue
        call = latest_step_call(candidate, step)
        if (
            call is None
            or actor_tool_denial(step.tool_id, step.action, current_context, step.params)
            is not None
        ):
            raise PlanRevisionError("缺少当前权限或原始回执，不能恢复依赖")
        report = verify_step_result(run=candidate, step=step, call=call, context=current_context)
        if not _accepted_report_valid(candidate, step, call):
            raise PlanRevisionError("原始事实尚未恢复，继续保留依赖失效状态")
        restored.append(
            {
                "node_id": step.node_id,
                "call_id": call.call_id,
                "verification": copy.deepcopy(report),
            }
        )
    if not set(record["source_node_ids"]) <= {row["node_id"] for row in restored}:
        raise PlanRevisionError("来源事实未经过原始回执核验")
    record.update(status="restored", restoration_evidence=restored, restored_revision=plan.revision)
    candidate.add_event(
        "workflow.dependencies_restored",
        "原始业务事实已由独立回读核验恢复",
        {
            "invalidation_id": invalidation_id,
            "revision": plan.revision,
            "affected_node_ids": sorted(affected),
        },
    )
    if not orchestrator._repo.save_if_unchanged(candidate, previous):
        raise PlanRevisionConflict("恢复核验期间任务已变化，请读取原任务后重新核对")
    return candidate


def preserve_dependency_invalidations(
    run: AgentRun, previous: AgentRun, *, allow_observation: bool
) -> None:
    """Stale worker saves cannot erase an invalid source or its restoration proof."""
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        latest_step_call,
    )

    prior = previous.metadata.get("dependency_invalidations") or []
    incoming = run.metadata.get("dependency_invalidations") or []
    if not prior and not incoming:
        return
    by_id = {record["invalidation_id"]: copy.deepcopy(record) for record in prior}
    observation_changed = False
    for record in incoming:
        identity = record["invalidation_id"]
        old = by_id.get(identity)
        if old is None:
            if not allow_observation:
                raise PlanRevisionError("新的依赖失效事实必须经过原始快照 CAS")
            by_id[identity] = copy.deepcopy(record)
            observation_changed = True
            continue
        if record == old:
            continue
        if old.get("status") == "restored" and record.get("status") == "invalid":
            continue  # A delayed pre-restoration observation cannot undo evidence.
        immutable = {
            key: value
            for key, value in record.items()
            if key not in {"status", "restoration_evidence", "restored_revision"}
        }
        if not (
            allow_observation
            and old.get("status") == "invalid"
            and record.get("status") == "restored"
            and immutable == {key: value for key, value in old.items() if key != "status"}
        ):
            raise PlanRevisionError("原依赖失效证据不可改写")
        evidence = record.get("restoration_evidence") or []
        affected = set(old["affected_node_ids"]) | affected_node_ids(
            _saved_plan(run), set(old["source_node_ids"])
        )
        expected = set(old["source_node_ids"]) | {
            step.node_id
            for step in run.steps
            if step.node_id in affected and step.status == "completed"
        }
        if not expected <= {row.get("node_id") for row in evidence}:
            raise PlanRevisionError("依赖恢复缺少原始来源证据")
        for row in evidence:
            step = next((item for item in run.steps if item.node_id == row.get("node_id")), None)
            call = latest_step_call(run, step) if step is not None else None
            if (
                step is None
                or call is None
                or call.call_id != row.get("call_id")
                or call.metadata.get("verification") != row.get("verification")
                or not _accepted_report_valid(run, step, call)
            ):
                raise PlanRevisionError("依赖恢复回执不匹配")
        by_id[identity] = copy.deepcopy(record)
        observation_changed = True
    run.metadata["dependency_invalidations"] = list(by_id.values())
    if prior and not observation_changed:
        # Projection refreshes and stale workers cannot restore an old positive
        # report while retaining an invalidation (or lose a proven restoration).
        observed_ids = {
            call_id for record in prior for call_id in record.get("receipt_ids", {}).values()
        }
        originals = {call.call_id: call for call in previous.tool_calls}
        for call in run.tool_calls:
            if call.call_id in observed_ids and call.call_id in originals:
                report = originals[call.call_id].metadata.get("verification")
                if report is not None:
                    call.metadata["verification"] = copy.deepcopy(report)
