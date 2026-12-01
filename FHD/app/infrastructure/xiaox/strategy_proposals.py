"""Candidate evidence before the existing native plan-revision boundary.

Codex owns generation, refinement and semantic comparison in its original
thread. This adapter only records bounded proposals and deterministic previews
in the original SQL run; it never invokes a model or dispatches a candidate.
"""

from __future__ import annotations

import copy
from typing import Any

from pydantic import ValidationError

from app.application.agent_orchestrator.plan_revision import (
    PlanRevisionError,
    goal_digest,
    plan_fingerprint,
)
from app.application.agent_orchestrator.redecomposition import (
    RedecompositionBlocked,
    build_redecomposition_context,
)
from app.application.agent_orchestrator.strategy_assessment import (
    assess_candidate,
    candidate_quality,
)
from app.application.agent_orchestrator.strategy_candidates import (
    CANDIDATE_TTL_SECONDS,
    StrategyBatch,
    StrategyCandidate,
    StrategyCandidateError,
    batch_expired,
    candidate_limits,
    complete_batch,
    find_candidate,
    load_candidate_state,
    reserve_batch,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError, canonical_digest
from app.infrastructure.xiaox.strategy_evidence import (
    collect_strategy_evidence,
    review_strategy_previews,
    strategy_resource_facts,
)


def _snapshot(bridge: Any, binding: Any, child: Any) -> dict[str, Any]:
    """Bind relevant live facts, excluding our own audit/counter writes."""
    context, runtime = binding.context, binding.metadata
    capabilities = sorted(
        (spec.tool_id, spec.action, spec.schema_digest)
        for spec in bridge.visible_actions(binding, [])
    )
    recovery = build_redecomposition_context(child)
    facts = {
        "parent": binding.run_id,
        "child": child.run_id,
        "owner": binding.run.user_id,
        "generation": runtime.get("generation"),
        "parent_goal": goal_digest(binding.run),
        "child_goal": goal_digest(child),
        "parent_status": binding.run.status,
        "child_status": child.status,
        "plan": child.metadata.get("plan"),
        "version": recovery["base_version"],
        "steps": [step.to_dict() for step in child.steps],
        "calls": [call.to_dict() for call in child.tool_calls],
        "artifacts": [artifact.to_dict() for artifact in child.artifacts],
        "capabilities": capabilities,
        "allowed_actions": runtime.get("allowed_actions"),
        "authority": {
            key: context.get(key)
            for key in (
                "tenant_id",
                "mod_id",
                "active_mod_id",
                "execution_autonomy_level",
                "chat_approval_mode",
                "_runtime_execution_mode",
                "employee_tool_allowlist",
            )
        },
        "completion_mode": binding.run.metadata.get("runtime_completion_mode"),
        "waiting_input": runtime.get("waiting_input"),
        "deadline": runtime.get("execution_deadline_at", runtime.get("deadline_at")),
        "parent_budget": {key: binding.run.metadata.get(key) for key in ("ai_cost_budget_units",)},
        "child_budget": {key: child.metadata.get(key) for key in ("ai_cost_budget_units",)},
        "reconciliation": child.metadata.get("recovery"),
    }
    return {
        "context_digest": canonical_digest(facts),
        "progress_digest": recovery["progress_digest"],
        "capability_digest": canonical_digest(capabilities),
    }


def _expired(record: dict[str, Any]) -> bool:
    return batch_expired(record)


def _results(record: dict[str, Any], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    stale = record["context_digest"] != snapshot["context_digest"] or _expired(record)
    return [
        {
            **copy.deepcopy(result),
            **(
                {"status": "stale", "error_code": "strategy_context_stale"}
                if stale and result.get("status") == "viable"
                else {}
            ),
        }
        for result in record.get("results") or []
    ]


def candidate_context(bridge: Any, binding: Any, child: Any) -> dict[str, Any]:
    snapshot = _snapshot(bridge, binding, child)
    state = load_candidate_state(child)
    return {
        "protocol": "strategy_context.v1",
        **snapshot,
        "limits": candidate_limits(child),
        "candidate_ttl_seconds": CANDIDATE_TTL_SECONDS,
        "batch_schema": StrategyBatch.model_json_schema(),
        "submission_tool": "propose_task_strategies",
        "activation_tool": "revise_task_plan",
        "decision_owner": "original_native_runtime",
        "resources": strategy_resource_facts(binding),
        "batches": [
            {
                "batch_id": row["batch_id"],
                "candidates": _results(row, snapshot),
                "pending": row["results"] is None,
            }
            for row in state["batches"]
        ],
        "quality": candidate_quality(child),
        "constraints": [
            "在原线程生成实质不同的替代图；按预算选择数量，允许只有一个可行方案",
            "候选登记不执行工具；probe_call_ids引用同父任务已结清的只读探查或原生预演",
            "证据区分契约检查、独立回读和工作簿原生计划审查，均不冒充候选业务执行",
            "模型概率、收益和假设是声明；无沙箱、容量或历史实测时明确未知",
            "比较后将候选ID和选择依据交给原修订入口；失效候选重新发现与登记",
        ],
    }


def _cas(bridge: Any, updated: Any, previous: Any) -> None:
    if not bridge.store.repository.save_if_unchanged(updated, previous):
        raise XiaoxBindingError("strategy_context_stale", "原任务已经变化，请重新读取证据")


def _settle_stale_batches(bridge: Any, binding: Any, child: Any) -> tuple[Any, dict]:
    """Close interrupted obsolete previews without erasing their reservation.

    This is the same pending-to-terminal ledger transition as normal review.
    Attempts remain consumed, and completed evidence is never rewritten.
    """
    snapshot = _snapshot(bridge, binding, child)
    updated = copy.deepcopy(child)
    changed = False
    for record in load_candidate_state(child)["batches"]:
        if record["results"] is not None:
            continue
        code = (
            "strategy_context_stale"
            if record["context_digest"] != snapshot["context_digest"]
            else "strategy_context_expired"
            if _expired(record)
            else ""
        )
        if not code:
            continue
        complete_batch(
            updated,
            record["batch_id"],
            [
                {
                    "candidate_id": proposal["candidate_id"],
                    "status": "stale",
                    "error_code": code,
                    "fingerprint": "",
                    "current_context_digest": snapshot["context_digest"],
                }
                for proposal in record["candidates"]
            ],
        )
        updated.add_event(
            "strategy.batch_invalidated",
            "过期候选登记已终结，保留原预算计数与依据",
            {"batch_id": record["batch_id"], "error_code": code, **snapshot},
        )
        changed = True
    if changed:
        _cas(bridge, updated, child)
        child = updated
    return child, snapshot


def _batch_reply(record: dict, snapshot: dict, *, replayed: bool) -> dict:
    return {
        "success": True,
        "batch_id": record["batch_id"],
        "replayed": replayed,
        "context_digest": snapshot["context_digest"],
        "candidates": _results(record, snapshot),
        "verified": False,
    }


def propose_strategies(bridge: Any, binding: Any, args: dict[str, Any]) -> dict[str, Any]:
    from app.infrastructure.xiaox.plan_revisions import (
        _parent_reservation,
        bound_revision_child,
        preflight_revision,
    )

    call_id = str(args.get("call_id") or "")
    binding, _call, child = bound_revision_child(bridge, binding, call_id)
    try:
        batch = StrategyBatch.model_validate(args.get("batch"))
        child, snapshot = _settle_stale_batches(bridge, binding, child)
        reserved = copy.deepcopy(child)
        record, replayed = reserve_batch(
            reserved,
            batch,
            context_digest=snapshot["context_digest"],
            progress_digest=snapshot["progress_digest"],
        )
        if record["results"] is not None:
            return _batch_reply(record, snapshot, replayed=True)
        if not replayed:
            reserved.add_event(
                "strategy.batch_reserved",
                "已登记原任务的候选策略批次",
                {
                    "batch_id": batch.batch_id,
                    "proposal_digest": record["proposal_digest"],
                    "candidate_count": len(batch.candidates),
                },
            )
            _cas(bridge, reserved, child)
        binding, _call, child = bound_revision_child(bridge, binding, call_id)
        child, snapshot = _settle_stale_batches(bridge, binding, child)
        state = load_candidate_state(child)
        record = next(row for row in state["batches"] if row["batch_id"] == batch.batch_id)
        if record["results"] is not None:
            return _batch_reply(record, snapshot, replayed=True)
        seen = {
            row["fingerprint"]
            for old in state["batches"]
            if old["context_digest"] == batch.context_digest
            for row in old.get("results") or []
            if row.get("fingerprint")
        }
        results = []
        for proposal in batch.candidates:
            result: dict[str, Any] = {
                "candidate_id": proposal.candidate_id,
                "status": "rejected",
                "error_code": "",
                "fingerprint": "",
            }
            try:
                _candidate, graph, cost, specs = preflight_revision(
                    bridge,
                    binding,
                    child,
                    proposal.revision,
                    proposal.schema_digests,
                )
                fingerprint = plan_fingerprint(graph)
                result["fingerprint"] = fingerprint
                if fingerprint in seen:
                    raise XiaoxBindingError("strategy_duplicate_plan", "候选执行图与已登记方案等价")
                seen.add(fingerprint)
                _parent_reservation(
                    binding,
                    call_id,
                    child,
                    max(cost, proposal.revision.estimated_cost_units),
                    duration_ms=proposal.revision.estimated_duration_ms,
                )
                assessment = assess_candidate(
                    child,
                    proposal.revision,
                    graph,
                    specs,
                    proposal.evidence_call_ids,
                    success_probability=proposal.success_probability,
                    host_probe_evidence=[
                        *collect_strategy_evidence(bridge, binding, proposal.probe_call_ids),
                        *review_strategy_previews(bridge, binding, proposal.revision, specs),
                    ],
                    resource_facts=strategy_resource_facts(binding),
                )
                result.update({"status": "viable", "assessment": assessment})
            except (
                PlanRevisionError,
                RedecompositionBlocked,
                XiaoxBindingError,
                StrategyCandidateError,
            ) as exc:
                result.update(error_code=exc.code, message=str(exc)[:1000])
            except ValueError as exc:
                result.update(error_code="revision_rejected", message=str(exc)[:1000])
            results.append(result)
        binding, _call, child = bound_revision_child(bridge, binding, call_id)
        child, snapshot = _settle_stale_batches(bridge, binding, child)
        record = next(
            row
            for row in load_candidate_state(child)["batches"]
            if row["batch_id"] == batch.batch_id
        )
        if record["results"] is not None:
            return _batch_reply(record, snapshot, replayed=True)
        updated = copy.deepcopy(child)
        record = complete_batch(updated, batch.batch_id, results)
        updated.add_event(
            "strategy.batch_evaluated",
            "候选策略预审已记录，等待原线程比较",
            {
                "batch_id": batch.batch_id,
                "context_digest": batch.context_digest,
                "results": [
                    {
                        key: row[key]
                        for key in ("candidate_id", "status", "error_code", "fingerprint")
                    }
                    for row in results
                ],
            },
        )
        try:
            _cas(bridge, updated, child)
        except XiaoxBindingError:
            binding, _call, child = bound_revision_child(bridge, binding, call_id)
            child, snapshot = _settle_stale_batches(bridge, binding, child)
            saved = next(
                row
                for row in load_candidate_state(child)["batches"]
                if row["batch_id"] == batch.batch_id
            )
            if saved["results"] is not None:
                return _batch_reply(saved, snapshot, replayed=True)
            raise
        return _batch_reply(record, snapshot, replayed=replayed)
    except (StrategyCandidateError, PlanRevisionError, RedecompositionBlocked) as exc:
        raise XiaoxBindingError(exc.code, str(exc)) from exc
    except ValidationError as exc:
        raise XiaoxBindingError("strategy_contract_invalid", "候选策略不符合严格批次合同") from exc


def selection_evidence(
    bridge: Any, binding: Any, child: Any, args: dict[str, Any], proposal: dict[str, Any]
) -> dict[str, Any] | None:
    """Select an original preview, never mint an approval or an optimum verdict."""
    identity, reason = args.get("strategy_candidate_id"), args.get("selection_reason")
    state = load_candidate_state(child)
    if not identity and not state["batches"]:
        return None  # Preserve the original single-proposal protocol.
    if (
        not isinstance(identity, str)
        or not identity
        or not isinstance(reason, str)
        or not reason.strip()
    ):
        raise XiaoxBindingError("strategy_selection_required", "请提交候选身份和有证据的选择依据")
    if len(reason) > 4000:
        raise XiaoxBindingError("strategy_selection_mismatch", "候选选择依据过长")
    selected = find_candidate(child, identity)
    if selected is None:
        raise XiaoxBindingError("strategy_candidate_missing", "候选不属于原任务")
    if (selected.get("result") or {}).get("status") != "viable":
        raise XiaoxBindingError("strategy_candidate_rejected", "候选未通过原任务预审")
    payload = StrategyCandidate.model_validate(selected["proposal"])
    if payload.revision.model_dump(mode="json") != proposal or payload.schema_digests != args.get(
        "schema_digests"
    ):
        raise XiaoxBindingError("strategy_selection_mismatch", "所选方案与已登记候选不一致")
    batch = next(row for row in state["batches"] if row["batch_id"] == selected["batch_id"])
    if (
        _expired(batch)
        or selected["context_digest"] != _snapshot(bridge, binding, child)["context_digest"]
    ):
        raise XiaoxBindingError("strategy_context_stale", "所选候选依据已过期或发生变化")
    specs = {
        node.node_id: bridge.authorized_action_spec(
            binding, {"tool_id": node.tool_id, "action": node.action, "params": node.params}
        )
        for node in payload.revision.nodes
    }
    evidence = [
        *collect_strategy_evidence(bridge, binding, payload.probe_call_ids),
        *review_strategy_previews(bridge, binding, payload.revision, specs),
    ]
    expected_evidence = [
        row["source_digest"]
        for row in selected["result"]["assessment"]["evidence"]
        if row.get("protocol") == "strategy_evidence.v1"
    ]
    if [row["source_digest"] for row in evidence] != expected_evidence:
        raise XiaoxBindingError("strategy_evidence_stale", "原探查或预演依据已变化，请重新登记")
    return {
        "candidate_id": identity,
        "batch_id": selected["batch_id"],
        "candidate_digest": canonical_digest(selected["proposal"]),
        "context_digest": selected["context_digest"],
        "selection_reason": reason.strip(),
        "attempt_id": args.get("attempt_id"),
        "revision_digest": canonical_digest(proposal),
    }
