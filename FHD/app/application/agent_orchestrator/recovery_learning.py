"""Qualify recovery advice from the existing SQL run ledger.

Codex retains the decision. The original plan commit owns adoption, and original
execution permissions, approvals, budgets and result verification remain intact.
No model score, reflection stage or routing weight grants qualification here.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import replace
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.redecomposition import (
    RedecompositionBlocked,
    recovery_learning_candidate,
)
from app.application.agent_orchestrator.result_verification import (
    PROTOCOL,
    _accepted_report_valid,
    _binding_valid,
    latest_step_call,
    summarize_verification,
    verified_effect_receipt,
)
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.domain.task_lifecycle.agent_runtime_results import ACTIVE_STATES
from app.domain.task_lifecycle.results import (
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
)
from app.neuro_bus.routing.recovery_evaluation import evaluate_recovery_strategy
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_REFERENCE = re.compile(r"\{\{\s*(?:(?:node_outputs|outputs|steps|nodes)\.)?([\w-]+)([^{}]*)\}\}")
_SELECTORS = frozenset(
    {
        "employee_id",
        "skill_id",
        "tool",
        "tool_id",
        "action",
        "method",
        "strategy",
        "mode",
        "operation",
        "entity",
        "entity_type",
        "resource_type",
    }
)
_OPAQUE_METHODS = frozenset({"code", "script", "command", "sql", "query", "expression", "formula"})


def _scope(run: AgentRun) -> tuple[str, str, str]:
    context = run.metadata.get("runtime_context") or {}
    binding = context.get("_mod_authorization") or {}
    return (
        run.user_id,
        str(context.get("tenant_id") or ""),
        str(binding.get("mod_id") or context.get("mod_id") or context.get("active_mod_id") or ""),
    )


def _family(run: AgentRun) -> str:
    task = run.metadata.get("task_context") or {}
    context = run.metadata.get("runtime_context") or {}
    # Legacy child snapshots sometimes freeze their own run_id as root. Their
    # original parent still identifies the task family; child ids are not holdouts.
    root = str(task.get("root_run_id") or context.get("root_run_id") or "")
    if root and root != run.run_id:
        return root
    return str(context.get("parent_run_id") or task.get("parent_run_id") or root or run.run_id)


def _history(run: AgentRun) -> list[dict[str, Any]]:
    state = run.metadata.get("plan_revision") or {}
    history = state.get("history") or []
    return (
        history if isinstance(history, list) and all(isinstance(r, dict) for r in history) else []
    )


def _shape(value: Any, identities: dict[str, str], key: str = "") -> Any:
    if isinstance(value, dict):
        return {name: _shape(child, identities, name) for name, child in sorted(value.items())}
    if isinstance(value, list):
        return [_shape(child, identities, key) for child in value]
    if isinstance(value, str):
        # References normalize node identity, never erase the surrounding method.
        # SELECT/DELETE or different commands must not share learned authority.
        normalized = _REFERENCE.sub(
            lambda match: "{{" + identities.get(match[1], "external") + match[2] + "}}",
            value,
        )
        if key in _SELECTORS:
            return {"selector": normalized}
        if key in _OPAQUE_METHODS:
            return {"method_sha256": canonical_hash(normalized)}
        references = _REFERENCE.findall(value)
        if references:
            return {
                "references": [
                    [identities.get(name, "external"), suffix] for name, suffix in references
                ]
            }
    return {"type": type(value).__name__}


def _method(
    proposal: dict[str, Any], original_nodes: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Keep capability selectors and graph semantics, omit concrete business data."""
    nodes = proposal.get("nodes")
    if not isinstance(nodes, list) or not nodes or any(not isinstance(n, dict) for n in nodes):
        return None
    pending = {str(node.get("node_id") or ""): node for node in nodes}
    if "" in pending or len(pending) != len(nodes):
        return None
    positions = {str(node["node_id"]): index for index, node in enumerate(nodes)}
    signatures: dict[str, str] = {}
    descriptions: dict[str, dict[str, Any]] = {}
    while pending:
        ready = [
            (identity, node)
            for identity, node in pending.items()
            if all(dep not in pending for dep in node.get("depends_on") or [])
        ]
        if not ready:
            return None
        staged = []
        for identity, node in ready:
            description = {
                # Distinct equal-shaped nodes still have separate output roles.
                # Frozen recipe order survives arbitrary node-id renaming.
                "node_position": positions[identity],
                "tool_id": node.get("tool_id"),
                "action": node.get("action"),
                "params": _shape(node.get("params") or {}, signatures),
                "depends_on": sorted(
                    signatures.get(dep, "external") for dep in node.get("depends_on") or []
                ),
            }
            staged.append((identity, description, canonical_hash(description)))
        for identity, description, signature in staged:
            signatures[identity] = signature
            descriptions[identity] = description
            del pending[identity]

    def condition(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: condition(child) for key, child in sorted(value.items())}
        if isinstance(value, list):
            return [condition(child) for child in value]
        if isinstance(value, str):
            return _REFERENCE.sub(
                lambda match: "{{" + signatures.get(match[1], "external") + match[2] + "}}",
                value,
            )
        return value

    for node in nodes:
        description = descriptions[str(node["node_id"])]
        description["next"] = (
            signatures.get(str(node["next"]), "external") if node.get("next") else ""
        )
        description["branches"] = [
            {
                "target": signatures.get(str(branch.get("target")), "external"),
                "condition_sha256": canonical_hash(condition(branch.get("condition") or {})),
            }
            for branch in node.get("branches") or []
        ]
    outputs = proposal.get("output_sources") or {}
    replacements = proposal.get("replacements") or {}
    original_slots = [
        str(node.get("node_id") or "")
        for node in original_nodes
        if node.get("node_id") in replacements
    ]
    if set(original_slots) != set(replacements) or len(original_slots) != len(replacements):
        return None
    if set(outputs) != set(replacements):
        return None
    # Output slots are roles in the frozen original graph, not a bag of
    # replacement outputs. Preserve each role's mapping without retaining random
    # node ids or concrete customer/file values across otherwise identical tasks.
    slots = {identity: index for index, identity in enumerate(original_slots)}
    return {
        "nodes": sorted(descriptions.values(), key=canonical_hash),
        "replacements": [
            {
                "slot": slots[identity],
                "nodes": sorted(
                    signatures.get(str(value), "external") for value in replacements[identity]
                ),
                "output_source": signatures.get(str(outputs[identity]), "external"),
            }
            for identity in original_slots
        ],
    }


def _method_at(run: AgentRun, history: dict[str, Any]) -> dict[str, Any] | None:
    proposal = history.get("proposal") or {}
    original = (history.get("plan") or {}).get("nodes")
    if not isinstance(original, list):
        identities = set(proposal.get("replacements") or {})
        original = [step.to_dict() for step in run.steps if step.node_id in identities]
    return _method(proposal, original)


def _baseline(run: AgentRun) -> dict[str, Any] | None:
    from app.application.agent_orchestrator.plan_revision import (
        classify_local_failure,
        replacement_effects_safe,
    )

    history = _history(run)
    identities = (
        set((history[0].get("proposal") or {}).get("replacements") or {})
        if history
        else {step.node_id for step in run.steps if step.status == "failed"}
    )
    steps = [step for step in run.steps if step.node_id in identities]
    if not steps or len(steps) != len(identities):
        return None
    calls: list[ToolCall] = []
    failures: list[dict[str, Any]] = []
    for step in steps:
        original = [call for call in run.tool_calls if call.step_id == step.step_id]
        if (
            not original
            or not replacement_effects_safe(run, step)
            or any(
                call.status != "failed" or not execution_result_proven_not_executed(call.output)
                for call in original
            )
        ):
            return None
        failure = classify_local_failure(run, replace(step, status="failed"))
        failures.append(
            {"tool_id": step.tool_id, "action": step.action, "error_code": failure.error_code}
        )
        calls.extend(original)
    if any(not call.started_at or not call.finished_at for call in calls):
        return None
    return {
        "basis_digest": canonical_hash(sorted(failures, key=canonical_hash)),
        "baseline_success": False,
        "baseline_started_at": min(call.started_at for call in calls),
        "baseline_call_ids": sorted(call.call_id for call in calls),
        "failure_context": sorted(failures, key=canonical_hash),
    }


def _uncertain(run: AgentRun) -> bool:
    return bool(
        (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        or run.metadata.get("stream_interruption")
        or any(
            execution_result_outcome_unknown(call.output, include_execution=True)
            for call in run.tool_calls
        )
    )


def _stopped_unknown_result(repository: AgentRunRepository | None, run: AgentRun) -> bool:
    """Use the original paired queue proof; expiry alone never proves an outcome."""
    if repository is None:
        return False
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.verification_recovery import (
        VerificationRecoveryError,
        _stopped_queue_proof,
    )
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.infrastructure.xiaox.receipts import _pending_step

    if isinstance(repository, SQLAlchemyAgentRunRepository):
        with repository._session_scope(read_only=True) as db:
            # Synchronous original runs can predate queue initialization. Only
            # confirmed table absence is optional, never a failed database read.
            if not inspect(db.connection()).has_table(AgentTaskExecutionRecord.__tablename__):
                return False
    try:
        proof = _stopped_queue_proof(repository, run, optional=True)
    except VerificationRecoveryError:
        # A live lease, foreign task or absent receipt cannot establish this proof.
        return False
    if proof is None:
        return False
    known = {
        step.step_id
        for step in run.steps
        if (call := latest_step_call(run, step)) is not None
        and (_pending_step(run, step, call) or _accepted_report_valid(run, step, call))
    }
    effects = proof[0].lifecycle(run.run_id).get("effects", [])
    return (
        any(call.status == "running" for call in run.tool_calls)
        or not known
        or not isinstance(effects, list)
        or any(not isinstance(effect, str) or effect not in known for effect in effects)
    )


def _sample(run: AgentRun, repository: AgentRunRepository | None = None) -> dict[str, Any] | None:
    history = _history(run)
    baseline = _baseline(run)
    if not history or baseline is None:
        return None
    method = _method_at(run, history[-1])
    if method is None:
        return None
    replacements = {
        identity
        for group in ((history[-1].get("proposal") or {}).get("replacements") or {}).values()
        for identity in group
    }
    steps = [step for step in run.steps if step.node_id in replacements]
    if not steps or len(steps) != len(replacements):
        return None
    candidate: dict[str, Any] = {}
    try:
        candidate = recovery_learning_candidate(run)
    except RedecompositionBlocked:
        pass
    uncertain = _uncertain(run) or _stopped_unknown_result(repository, run)
    independent_effect = False
    receipts = []
    for step in steps:
        call = latest_step_call(run, step)
        if call is None:
            uncertain = True
            continue
        contract = call.metadata.get("verification_contract") or {}
        try:
            bound = _binding_valid(
                run, step, call, run.metadata.get("runtime_context") or {}, contract
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            bound = False
        if not bound:
            uncertain = True
        elif call.status == "failed":
            if contract.get("read_only") is not True and not execution_result_proven_not_executed(
                call.output
            ):
                uncertain = True
        elif step.status != "completed" or not _accepted_report_valid(run, step, call):
            uncertain = True
        elif contract.get("read_only") is not True and verified_effect_receipt(run, step):
            independent_effect = True
        receipts.append(
            {
                "call_id": call.call_id,
                "contract_sha256": contract.get("contract_sha256"),
                "output_sha256": call.metadata.get("verification_output_sha256"),
                "report_sha256": (call.metadata.get("verification") or {}).get("report_sha256"),
                "finished_at": call.finished_at,
            }
        )
    success: bool | None = None
    if not uncertain:
        if (
            run.status == "completed"
            and candidate
            and independent_effect
            and summarize_verification(run).get("accepted") is True
        ):
            success = True
        elif run.status in {"failed", "timed_out", "rejected", "cancelled"}:
            success = False
    return {
        **baseline,
        "run_id": run.run_id,
        "root_family": _family(run),
        "scope": _scope(run),
        "strategy": method,
        "strategy_digest": canonical_hash(method),
        "success": success,
        "candidate": candidate,
        "finished_at": max(
            (row["finished_at"] for row in receipts if row["finished_at"]), default=""
        ),
        "proof_digest": canonical_hash(receipts),
    }


def _evaluation(run: AgentRun) -> dict[str, Any]:
    learning = run.metadata.get("recovery_learning")
    value = learning.get("evaluation") if isinstance(learning, dict) else None
    return value if isinstance(value, dict) else {}


def _promotion(run: AgentRun, candidate_id: str = "") -> dict[str, Any]:
    return next(
        (
            {**event.data, "promoted_at": event.created_at}
            for event in reversed(run.events)
            if event.event_type == "recovery.strategy_promoted"
            and (not candidate_id or event.data.get("candidate_id") == candidate_id)
        ),
        {},
    )


def _withdrawal_recorded(run: AgentRun, candidate_id: str) -> bool:
    return any(
        event.event_type == "recovery.strategy_withdrawn"
        and event.data.get("candidate_id") == candidate_id
        for event in run.events
    )


def _rows(repository: AgentRunRepository, current: AgentRun) -> list[AgentRun]:
    scope = _scope(current)
    rows = {
        row.run_id: row
        for row in repository.list_recent(user_id=scope[0], tenant_id=scope[1], limit=500)
        if _scope(row) == scope
    }
    rows[current.run_id] = current
    # A late adopted receipt still names its original source outside the window.
    for event in current.events:
        source_id = event.data.get("source_run_id")
        if event.event_type != "recovery.strategy_adopted" or not isinstance(source_id, str):
            continue
        if source_id not in rows:
            source = repository.get(source_id)
            if source is not None and _scope(source) == scope:
                rows[source_id] = source
    return list(rows.values())


def _score(sample: dict[str, Any], samples: dict[str, dict[str, Any]]) -> dict[str, Any]:
    matching = [
        row
        for row in samples.values()
        if row["scope"] == sample["scope"]
        and row["basis_digest"] == sample["basis_digest"]
        and row["strategy_digest"] == sample["strategy_digest"]
    ]
    score = evaluate_recovery_strategy(
        matching,
        training_family=sample["root_family"],
        training_finished_at=sample["finished_at"],
    )
    score["evaluation_digest"] = canonical_hash(
        {
            "candidate_id": sample["candidate"]["candidate_id"],
            "training_proof": sample["proof_digest"],
            "score": score,
            "proofs": sorted((row["run_id"], row["proof_digest"]) for row in matching),
        }
    )
    return score


def _adopted_outcome_unverified(run: AgentRun, history: dict[str, Any]) -> bool:
    from app.infrastructure.xiaox.receipts import _pending_step

    identities = {
        identity
        for group in ((history.get("proposal") or {}).get("replacements") or {}).values()
        for identity in group
    }
    for step in run.steps:
        if step.node_id not in identities:
            continue
        call = latest_step_call(run, step)
        if call is None:
            continue
        if call.status == "running":
            if run.status in ACTIVE_STATES:
                continue
            return True
        original = replace(
            step, params=copy.deepcopy(call.params), output=copy.deepcopy(call.output)
        )
        # The replaced step's raw call remains evidence even if a later plan
        # eventually completes the task with a different recovery method.
        if call.status == "failed" or execution_result_outcome_unknown(
            call.output, include_execution=True
        ):
            return True
        if _accepted_report_valid(run, original, call) or _pending_step(run, original, call):
            continue
        # StepExecution durably saves the bound raw receipt before independent QC.
        # Only the original active window and its exact host pending placeholder
        # can await QC. A failed or unknown call, invalid binding, existing QC
        # refusal, or terminal missing report still withdraws the recommendation.
        verification = call.metadata.get("verification")
        if (
            run.status in ACTIVE_STATES
            and step.status == "completed"
            and call.status == "completed"
            and (
                verification in (None, {})
                or (
                    verification
                    == {
                        "protocol": PROTOCOL,
                        "status": "pending",
                        "accepted": False,
                        "code": "awaiting_independent_readback",
                        "call_id": call.call_id,
                        "checks": [],
                    }
                    and verification["accepted"] is False
                )
            )
        ):
            try:
                if _binding_valid(
                    run,
                    original,
                    call,
                    run.metadata.get("runtime_context") or {},
                    call.metadata.get("verification_contract"),
                ):
                    continue
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        return True
    return False


def _adverse(
    source: AgentRun,
    sample: dict[str, Any],
    rows: list[AgentRun],
    samples: dict[str, dict[str, Any]],
    repository: AgentRunRepository | None = None,
) -> str:
    from app.infrastructure.xiaox.receipts import _pending_step

    candidate_id = sample["candidate"]["candidate_id"]
    promotion = _promotion(source, candidate_id)
    if not promotion:
        return ""
    for run in rows:
        adopted = [
            event.data
            for event in run.events
            if event.event_type == "recovery.strategy_adopted"
            and event.data.get("source_run_id") == source.run_id
            and event.data.get("candidate_id") == candidate_id
            and event.data.get("policy_version") == promotion.get("policy_version")
            and event.data.get("strategy_digest") == sample["strategy_digest"]
        ]
        for event in adopted:
            history = next(
                (row for row in _history(run) if row.get("version") == event.get("plan_version")),
                None,
            )
            if history is None:
                return run.run_id
            actual = _method_at(run, history)
            if actual is None or canonical_hash(actual) != sample["strategy_digest"]:
                # This original adoption was already matched to the policy.
                # Missing or changed subsequent evidence is uncertainty, never
                # permission to pretend the adopted execution did not happen.
                return run.run_id
            observed = samples.get(run.run_id)
            if (
                _uncertain(run)
                or _stopped_unknown_result(repository, run)
                or _adopted_outcome_unverified(run, history)
            ):
                return run.run_id
            if run.status in {
                "completed",
                "failed",
                "timed_out",
                "blocked",
                "unknown",
                "cancelled",
                "rejected",
            } and (observed is None or observed["success"] is not True):
                identities = {
                    identity
                    for group in (
                        (history.get("proposal") or {}).get("replacements") or {}
                    ).values()
                    for identity in group
                }
                if run.status == "blocked" and any(
                    _pending_step(run, step, latest_step_call(run, step))
                    for step in run.steps
                    if step.node_id in identities
                ):
                    # The original receipt gate independently binds this parked
                    # readback. It is neither a failed nor a successful sample.
                    continue
                return run.run_id
    return ""


def _invalidated(sample: dict[str, Any], rows: list[AgentRun]) -> bool:
    return any(
        event.event_type == "recovery.strategy_withdrawn"
        and event.data.get("strategy_digest") == sample["strategy_digest"]
        and event.data.get("basis_digest") == sample["basis_digest"]
        and event.created_at >= sample["finished_at"]
        for run in rows
        for event in run.events
    )


def _qualified(
    run: AgentRun,
    rows: list[AgentRun],
    samples: dict[str, dict[str, Any]],
    repository: AgentRunRepository | None = None,
) -> dict[str, Any]:
    sample = samples.get(run.run_id)
    state = _evaluation(run)
    if (
        sample is None
        or sample["success"] is not True
        or not sample["candidate"]
        or state.get("status") != "active"
        or state.get("withdrawn") is True
        or state.get("candidate_id") != sample["candidate"]["candidate_id"]
        or state.get("strategy_digest") != sample["strategy_digest"]
        or _invalidated(sample, rows)
    ):
        return {}
    promotion = _promotion(run, state["candidate_id"])
    if (
        not promotion
        or promotion.get("policy_version") != state.get("policy_version")
        or promotion.get("strategy_digest") != sample["strategy_digest"]
        or promotion.get("basis_digest") != sample["basis_digest"]
        or _adverse(run, sample, rows, samples, repository)
    ):
        return {}
    score = _score(sample, samples)
    if not score["qualified"]:
        return {}
    return {
        key: copy.deepcopy(value)
        for key, value in {**state, **score, "strategy": sample["strategy"]}.items()
        if key not in {"holdout_families", "qualified", "status", "withdrawn"}
    }


def _reconcile_source(
    repository: AgentRunRepository,
    source_id: str,
    rows: list[AgentRun],
    samples: dict[str, dict[str, Any]],
) -> None:
    for attempt in range(2):
        source = repository.get(source_id)
        if source is None:
            return
        if attempt:
            rows = _rows(repository, source)
            samples = {
                row.run_id: sample
                for row in rows
                if (sample := _sample(row, repository)) is not None
            }
        else:
            rows = [source if row.run_id == source_id else row for row in rows]
        sample = _sample(source, repository)
        previous = _evaluation(source)
        if previous.get("withdrawn") is True or previous.get("status") == "withdrawn":
            return
        promotion = _promotion(source, str(previous.get("candidate_id") or ""))
        if promotion and _withdrawal_recorded(source, str(promotion["candidate_id"])):
            return
        missing_qualification = not previous and bool(promotion)
        if missing_qualification:
            # Preserve the original promotion's identity when its current
            # evidence can no longer be reconstructed. A generic reflection
            # ledger has no such original run event and grants no authority.
            previous = {
                key: promotion.get(key)
                for key in (
                    "candidate_id",
                    "policy_version",
                    "source_run_id",
                    "strategy_digest",
                    "basis_digest",
                    "evaluation_digest",
                    "promoted_at",
                )
            }
            previous.update(advisory_only=True, previous_candidate_id="")
        reason = "source_qualification_missing" if missing_qualification else ""
        score: dict[str, Any] = {}
        if sample is None or sample["success"] is not True or not sample["candidate"]:
            if not promotion:
                return
            reason = "source_evidence_invalid"
        else:
            samples = {**samples, source_id: sample}
            score = _score(sample, samples)
            if promotion and (
                previous.get("candidate_id") != sample["candidate"]["candidate_id"]
                or previous.get("policy_version") != promotion.get("policy_version")
                or previous.get("strategy_digest") != sample["strategy_digest"]
                or promotion.get("strategy_digest") != sample["strategy_digest"]
                or promotion.get("basis_digest") != sample["basis_digest"]
            ):
                reason = "source_lineage_changed"
            elif promotion and _adverse(source, sample, rows, samples, repository):
                reason = "adopted_outcome_unverified"
            elif promotion and (not score["qualified"] or _invalidated(sample, rows)):
                reason = "holdout_evidence_no_longer_qualifies"
        candidate = copy.deepcopy(source)
        if reason:
            evaluation = {
                **previous,
                "status": "withdrawn",
                "withdrawn": True,
                "withdrawal_reason": reason,
            }
            candidate.add_event(
                "recovery.strategy_withdrawn",
                "原 SQL 证据撤回恢复建议；业务成果和原授权边界保持不变",
                {
                    key: evaluation.get(key)
                    for key in (
                        "candidate_id",
                        "policy_version",
                        "source_run_id",
                        "strategy_digest",
                        "basis_digest",
                    )
                }
                | {
                    "reason": reason,
                    "previous_candidate_id": evaluation.get("previous_candidate_id", ""),
                },
            )
        else:
            assert sample is not None
            qualified = bool(score["qualified"] and not _invalidated(sample, rows))
            active = previous.get("status") == "active" and bool(promotion)
            previous_advice = sorted(
                [
                    advice
                    for row in rows
                    if row.run_id != source_id
                    and (advice := _qualified(row, rows, samples, repository))
                    and advice.get("basis_digest") == sample["basis_digest"]
                ],
                key=lambda advice: (str(advice.get("promoted_at") or ""), advice["candidate_id"]),
                reverse=True,
            )
            evaluation = {
                "protocol": "xcagi.recovery-advice.v1",
                "candidate_id": sample["candidate"]["candidate_id"],
                "source_run_id": source_id,
                "strategy_digest": sample["strategy_digest"],
                "basis_digest": sample["basis_digest"],
                "advisory_only": True,
                "decision_owner": "original_native_runtime",
                "status": "active" if qualified else "shadow",
                "withdrawn": False,
                "policy_version": previous.get("policy_version", ""),
                "previous_candidate_id": previous.get("previous_candidate_id")
                or (previous_advice[0]["candidate_id"] if previous_advice else ""),
                **score,
            }
            if active:
                evaluation["promoted_at"] = previous.get("promoted_at", "")
            if qualified and not active:
                evaluation["policy_version"] = (
                    "recovery-"
                    + canonical_hash([evaluation["candidate_id"], evaluation["strategy_digest"]])[
                        :24
                    ]
                )
                event = candidate.add_event(
                    "recovery.strategy_promoted",
                    "独立原任务留出回执已通过，向原 Codex 决策线程提供建议",
                    {
                        key: evaluation[key]
                        for key in (
                            "candidate_id",
                            "policy_version",
                            "source_run_id",
                            "strategy_digest",
                            "basis_digest",
                            "evaluation_digest",
                        )
                    },
                )
                evaluation["promoted_at"] = event.created_at
        if evaluation == previous:
            return
        candidate.metadata["recovery_learning"] = {
            **copy.deepcopy(source.metadata.get("recovery_learning") or {}),
            "evaluation": evaluation,
        }
        if repository.save_if_unchanged(candidate, source):
            return
    # A losing CAS publishes neither qualification nor an audit event. The next
    # ordinary observation or recovery-context read sees only durable winners.


def observe_recovery_learning(
    repository: AgentRunRepository, committed_run: AgentRun
) -> dict[str, Any]:
    """Automatically evaluate durable observations; never consume caller rewards."""
    current = repository.get(committed_run.run_id)
    if current is None or _scope(current) != _scope(committed_run):
        return {}
    rows = _rows(repository, current)
    samples = {
        row.run_id: sample for row in rows if (sample := _sample(row, repository)) is not None
    }
    sources = sorted(
        (
            row
            for row in rows
            if (
                (sample := samples.get(row.run_id)) is not None
                and sample["candidate"]
                and sample["success"] is True
            )
            or _evaluation(row).get("status") in {"active", "withdrawn"}
            or _promotion(row)
        ),
        key=lambda row: (samples.get(row.run_id, {}).get("finished_at", ""), row.run_id),
    )
    for source in sources:
        _reconcile_source(repository, source.run_id, rows, samples)
    saved = repository.get(current.run_id)
    return copy.deepcopy(_evaluation(saved)) if saved is not None else {}


def reconcile_recovery_learning(*, repository, stopped=None, cursor=None, limit=10) -> int:
    """Repair missed advice observations on the existing dispatcher's outcome worker."""
    from sqlalchemy import and_, or_

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    if not isinstance(repository, SQLAlchemyAgentRunRepository) or (stopped and stopped()):
        return 0
    repository._ensure_schema()
    with repository._session_scope(read_only=True) as db:
        query = db.query(AgentRunRecord.updated_at, AgentRunRecord.run_id)
        if cursor:
            query = query.filter(
                or_(
                    AgentRunRecord.updated_at > cursor["updated_at"],
                    and_(
                        AgentRunRecord.updated_at == cursor["updated_at"],
                        AgentRunRecord.run_id > cursor["run_id"],
                    ),
                )
            )
        rows = (
            query.order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
            .limit(max(1, min(int(limit), 100)))
            .all()
        )
    if not rows and cursor is not None:
        cursor.clear()
    attempted = 0
    for updated_at, run_id in rows:
        if stopped and stopped():
            break
        try:
            run = repository.get(run_id)
            if run is not None and (
                _history(run)
                or _evaluation(run)
                or _promotion(run)
                or any(event.event_type == "recovery.strategy_adopted" for event in run.events)
            ):
                observe_recovery_learning(repository, run)
                attempted += 1
        except RECOVERABLE_ERRORS:
            logger.warning("original recovery advice observation remains pending", exc_info=True)
        if cursor is not None:
            cursor.update(updated_at=updated_at, run_id=run_id)
    return attempted


def effective_recovery_strategy(
    repository: AgentRunRepository, failed_child: AgentRun
) -> dict[str, Any]:
    """Read qualified advice and durably withdraw invalid existing qualifications."""
    current = repository.get(failed_child.run_id)
    if current is None or _scope(current) != _scope(failed_child):
        return {}
    rows = _rows(repository, current)
    samples = {
        row.run_id: sample for row in rows if (sample := _sample(row, repository)) is not None
    }
    reconciled = False
    for source in rows:
        state = _evaluation(source)
        promotion = _promotion(source, str(state.get("candidate_id") or ""))
        if (
            promotion
            and not _withdrawal_recorded(source, str(promotion["candidate_id"]))
            and not _qualified(source, rows, samples, repository)
        ):
            # Lookup never promotes a shadow candidate. It only fences an
            # already-published recommendation through the original bounded CAS,
            # so unknown evidence cannot disappear and silently revive advice.
            _reconcile_source(repository, source.run_id, rows, samples)
            reconciled = True
    if reconciled:
        current = repository.get(failed_child.run_id)
        if current is None:
            return {}
        rows = _rows(repository, current)
        samples = {
            row.run_id: sample for row in rows if (sample := _sample(row, repository)) is not None
        }
    if (
        current.status not in {"failed", "blocked", "timed_out"}
        or _uncertain(current)
        or (baseline := _baseline(current)) is None
    ):
        return {}
    advice = [
        qualified
        for row in rows
        if (qualified := _qualified(row, rows, samples, repository))
        and qualified.get("basis_digest") == baseline["basis_digest"]
    ]
    return max(
        advice,
        key=lambda row: (str(row.get("promoted_at") or ""), row["candidate_id"]),
        default={},
    )


def bind_recovery_strategy(
    repository: AgentRunRepository, candidate: AgentRun, previous: AgentRun
) -> None:
    """Append host adoption evidence inside the original atomic revision commit."""
    advice = effective_recovery_strategy(repository, previous)
    history = _history(candidate)
    if not advice or not history:
        return
    latest = history[-1]
    actual = _method_at(candidate, latest)
    if actual is None or canonical_hash(actual) != advice["strategy_digest"]:
        return
    data = {
        key: advice[key]
        for key in (
            "candidate_id",
            "policy_version",
            "source_run_id",
            "strategy_digest",
            "evaluation_digest",
        )
    }
    data.update(plan_version=latest.get("version"), advisory_only=True)
    if any(
        event.event_type == "recovery.strategy_adopted"
        and all(event.data.get(key) == value for key, value in data.items())
        for event in candidate.events
    ):
        return
    candidate.add_event(
        "recovery.strategy_adopted",
        "原决策线程选用已独立评估的方法；仍需逐动作通过原权限、审批、预算和核验",
        data,
    )
