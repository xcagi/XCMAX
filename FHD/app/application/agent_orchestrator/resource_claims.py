"""Atomic resource admission over original SQL ToolCall receipts.

No second lease table or queue is introduced. Admission holds a short database
transaction; the durable call retains its immutable resource identity. An
expired owner never authorizes overlap with an unsettled effect. The existing
receipt verifier/reconciler is the only way to settle an uncertain write.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy import or_, text

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.application.workflow.resource_policy import (
    ResourceDemand,
    resolve_resources,
    resources_conflict,
)
from app.application.workflow.workflow_types import WorkflowNode
from app.domain.task_lifecycle.results import (
    _STATE_ALIASES,
    _UNKNOWN_STATES,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
)

from .elt_checkpoint_recovery import checkpoint_resource_inheritance, checkpoint_resource_settled

CLAIM_KEY = "resource_claim"
_PROTOCOL = "xcagi.resource-claim.v1"
_ADMISSION_LOCK = 7214604132831
_DELEGATION_PROTOCOL = "xcagi.resource-delegation.v1"
_DELEGATORS = {("employee", "execute"), ("enterprise_cognition", "plan")}


def preserve_resource_claims(run: AgentRun, previous: AgentRun) -> None:
    """Ordinary/stale saves cannot erase or rewrite an admitted call's identity."""
    if parent := previous.metadata.get("resource_parent"):
        if run.metadata.get("resource_parent", parent) != parent:
            raise ValueError("resource delegation origin cannot change")
        if _child_origin(run) != parent.get("child_origin_sha256"):
            raise ValueError("resource delegation identity cannot change")
        run.metadata["resource_parent"] = copy.deepcopy(parent)
    incoming = {item.call_id: item for item in run.tool_calls}
    for old in previous.tool_calls:
        claim = old.metadata.get(CLAIM_KEY)
        current = incoming.get(old.call_id)
        if claim is None or current is None:
            continue
        if CLAIM_KEY in current.metadata and current.metadata[CLAIM_KEY] != claim:
            raise ValueError("admitted resource claim cannot change")
        if (current.node_id, current.step_id, current.tool_id, current.action, current.params) != (
            old.node_id,
            old.step_id,
            old.tool_id,
            old.action,
            old.params,
        ):
            raise ValueError("admitted resource call identity cannot change")
        current.metadata[CLAIM_KEY] = copy.deepcopy(claim)
        children = copy.deepcopy(old.metadata.get("resource_children") or {})
        for identity, receipt in (current.metadata.get("resource_children") or {}).items():
            if identity in children and children[identity] != receipt:
                raise ValueError("resource child delegation cannot change")
            children[identity] = copy.deepcopy(receipt)
        if children:
            current.metadata["resource_children"] = children
        if proof := old.metadata.get("resource_not_dispatched"):
            if current.metadata.get("resource_not_dispatched", proof) != proof:
                raise ValueError("host non-dispatch receipt cannot change")
            current.metadata["resource_not_dispatched"] = copy.deepcopy(proof)


def _settled(run: AgentRun, call: ToolCall, claim: dict[str, Any]) -> bool:
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        pending_execution_receipt,
        verified_effect_receipt,
        verified_enterprise_admission,
    )

    from .dependency_recovery import compensated_call

    if checkpoint_resource_settled(run, call):
        return True
    if call.status == "running" or not call.finished_at:
        return False
    if execution_result_outcome_unknown(call.output, include_execution=True):
        return False
    pending = pending_execution_receipt(call.output)
    if call.metadata.get("verification_output_sha256") != canonical_hash(call.output):
        return False
    proof = call.metadata.get("resource_not_dispatched")
    if (
        isinstance(proof, dict)
        and proof.get("reason") in {"validation", "billing"}
        and proof.get("call_id") == call.call_id
        and proof.get("claim_sha256") == claim.get("claim_sha256")
        and proof.get("output_sha256") == canonical_hash(call.output)
        and execution_result_proven_not_executed(call.output)
    ):
        # This marker is created in StepExecution's host-only branches before
        # executor I/O, then bound once to the final raw receipt. A tool's own
        # "not_executed" output cannot create this authority.
        return True
    if (
        not pending
        and claim.get("resources")
        and all(item.get("mode") == "read" for item in claim["resources"])
    ):
        return True
    step = next((item for item in run.steps if item.step_id == call.step_id), None)
    if step is None:
        return False
    # A later attempt can change the live step; the original call still owns
    # its original params/output. Verify that receipt with its original attempt.
    original = copy.deepcopy(step)
    original.params, original.output = copy.deepcopy(call.params), copy.deepcopy(call.output)
    original.attempt_count = int(call.metadata.get("attempt_count") or original.attempt_count)
    if pending:
        # The frozen raw receipt stays pending. Only the existing independent
        # business completion proof can settle it, never child admission alone.
        view = copy.copy(run)
        view.tool_calls = [call]
        return verified_effect_receipt(view, original) and not verified_enterprise_admission(
            view, original
        )
    return _accepted_report_valid(run, original, call) or compensated_call(run, call) is not None


def _resource_scope(run: AgentRun) -> tuple[str, str, str]:
    return run.user_id, tenant_id_of_run(run), mod_id_of_run(run)


def _child_origin(child: AgentRun) -> str:
    context = child.metadata.get("runtime_context") or {}
    return canonical_hash(
        {
            "run_id": child.run_id,
            "task_id": (child.metadata.get("task_context") or {}).get("task_id"),
            "scope": _resource_scope(child),
            "origin": {
                key: context.get(key)
                for key in (
                    "parent_run_id",
                    "parent_task_id",
                    "call_id",
                    "step_id",
                    "node_id",
                    "input_sha256",
                    "_actor_authorization",
                    "_mod_authorization",
                    "_credential_authorization",
                )
            },
        }
    )


def _same_delegation_scope(parent: AgentRun, child: AgentRun) -> bool:
    original, context = (
        parent.metadata.get("runtime_context") or {},
        child.metadata.get("runtime_context") or {},
    )
    return bool(
        parent.run_id != child.run_id
        and all(_resource_scope(parent)[:2])
        and _resource_scope(parent) == _resource_scope(child)
        and context.get("parent_run_id") == parent.run_id
        and context.get("parent_task_id")
        and context.get("parent_task_id")
        == (parent.metadata.get("task_context") or {}).get("task_id")
        and (child.metadata.get("task_context") or {}).get("task_id")
        and all(
            original.get(key) == context.get(key)
            for key in ("_actor_authorization", "_mod_authorization", "_credential_authorization")
        )
        and parent.status not in {"cancelled", "rejected", "failed", "unknown", "paused"}
        and (parent.metadata.get("recovery") or {}).get("state") != "manual_reconciliation_required"
    )


def register_resource_child(repository: Any, child: AgentRun, *, session: Any = None) -> None:
    """Bind a host-created child to its exact active parent call before dispatch.

    Called only at the existing durable creation boundaries. Original call,
    frozen input, task and authorization seals must agree; a parent ID alone
    never inherits occupation. No authority, budget or approval is granted.
    """
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        lock_execution_claim,
    )
    from app.db.models.agent import AgentRunRecord

    context = child.metadata.get("runtime_context") or {}
    parent_id = str(context.get("parent_run_id") or "")
    if not parent_id:
        return
    base = repository._repository if isinstance(repository, ClaimedRunRepository) else repository

    def bind(parent: AgentRun, save) -> None:
        from app.application.agent_orchestrator.result_verification import PROTOCOL, _scope

        claimed = [
            call
            for call in parent.tool_calls
            if call.metadata.get(CLAIM_KEY)
            and (call.tool_id, call.action) in _DELEGATORS
            and call.metadata.get("source") not in {"xiaox_child_receipt", "codex_child_receipt"}
        ]
        if not claimed:
            return  # A contextual predecessor grants no resource inheritance.
        call = next((item for item in claimed if item.call_id == context.get("call_id")), None)
        step = next((item for item in parent.steps if call and item.step_id == call.step_id), None)
        if call is None or step is None or not _same_delegation_scope(parent, child):
            raise PermissionError("resource child has no original parent-call binding")
        contract, claim = call.metadata.get("verification_contract") or {}, call.metadata[CLAIM_KEY]
        expected = {
            "call_id": call.call_id,
            "step_id": call.step_id,
            "node_id": call.node_id,
            "input_sha256": canonical_hash(call.params),
        }
        if (
            contract.get("protocol") != PROTOCOL
            or claim.get("protocol") != _PROTOCOL
            or any(context.get(key) != value for key, value in expected.items())
            or any(contract.get(key) != value for key, value in expected.items())
            or contract.get("contract_sha256")
            != canonical_hash(
                {key: value for key, value in contract.items() if key != "contract_sha256"}
            )
            or contract.get("scope") != _scope(parent, parent.metadata.get("runtime_context") or {})
            or (step.node_id, step.tool_id, step.action)
            != (call.node_id, call.tool_id, call.action)
            or call.params != step.params
            or claim.get("claim_sha256")
            != canonical_hash({key: value for key, value in claim.items() if key != "claim_sha256"})
            or (claim.get("run_id"), claim.get("call_id"), claim.get("input_sha256"))
            != (parent.run_id, call.call_id, expected["input_sha256"])
            or execution_result_outcome_unknown(call.output, include_execution=True)
        ):
            raise PermissionError("resource child origin differs from its frozen parent call")
        receipt = {
            "protocol": _DELEGATION_PROTOCOL,
            "parent_run_id": parent.run_id,
            "parent_call_id": call.call_id,
            "child_run_id": child.run_id,
            "child_task_id": (child.metadata.get("task_context") or {}).get("task_id"),
            "parent_claim_sha256": claim["claim_sha256"],
            "child_origin_sha256": _child_origin(child),
        }
        receipt["sha256"] = canonical_hash(receipt)
        children = call.metadata.setdefault("resource_children", {})
        if child.run_id in children:
            if (
                children[child.run_id] != receipt
                or child.metadata.get("resource_parent") != receipt
            ):
                raise PermissionError("resource child is already bound to another origin")
            return
        if (
            call.status != "running"
            or str(claim.get("expires_at") or "") <= datetime.now(UTC).isoformat()
        ):
            raise PermissionError("resource delegation requires its active original call")
        if child.metadata.get("resource_parent") not in (None, receipt):
            raise PermissionError("resource child cannot replace its original parent")
        children[child.run_id] = copy.deepcopy(receipt)
        child.metadata["resource_parent"] = copy.deepcopy(receipt)
        parent.add_event(
            "resource.delegated",
            "原调用已登记受托子任务的资源继承",
            {
                "call_id": call.call_id,
                "child_run_id": child.run_id,
                "child_task_id": receipt["child_task_id"],
            },
        )
        save(parent)
        save(child)

    if isinstance(base, InMemoryAgentRunRepository):
        with base._lock:
            parent = base.get(parent_id)
            if parent is not None:
                bind(parent, base.save)
        return

    def persist(db):
        record = (
            db.query(AgentRunRecord)
            .filter(AgentRunRecord.run_id == parent_id)
            .with_for_update()
            .one_or_none()
        )
        if record is None:
            return
        if (
            isinstance(repository, ClaimedRunRepository)
            and repository._execution.run_id == parent_id
        ):
            lock_execution_claim(
                db,
                run_id=parent_id,
                owner_id=repository._owner_id,
                execution_count=repository._execution.execution_count,
            )
        bind(base._record_to_run(record), lambda item: base.save_in_session(db, item))

    if session is not None:
        persist(session)
    else:
        with base.transaction() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.execute(
                    text("UPDATE agent_runs SET updated_at=updated_at WHERE run_id=:id"),
                    {"id": parent_id},
                )
            persist(db)


def _registered_child(parent: AgentRun, call: ToolCall, child: AgentRun) -> bool:
    receipt = child.metadata.get("resource_parent") or {}
    claim = call.metadata.get(CLAIM_KEY) or {}
    return bool(
        _same_delegation_scope(parent, child)
        and (call.tool_id, call.action) in _DELEGATORS
        and claim.get("protocol") == _PROTOCOL
        and claim.get("claim_sha256")
        == canonical_hash({key: value for key, value in claim.items() if key != "claim_sha256"})
        and (claim.get("run_id"), claim.get("call_id"), claim.get("input_sha256"))
        == (parent.run_id, call.call_id, canonical_hash(call.params))
        and receipt.get("protocol") == _DELEGATION_PROTOCOL
        and receipt.get("sha256")
        == canonical_hash({key: value for key, value in receipt.items() if key != "sha256"})
        and (call.metadata.get("resource_children") or {}).get(child.run_id) == receipt
        and (
            receipt.get("parent_run_id"),
            receipt.get("parent_call_id"),
            receipt.get("child_run_id"),
            receipt.get("child_task_id"),
            receipt.get("parent_claim_sha256"),
            receipt.get("child_origin_sha256"),
        )
        == (
            parent.run_id,
            call.call_id,
            child.run_id,
            (child.metadata.get("task_context") or {}).get("task_id"),
            claim.get("claim_sha256"),
            _child_origin(child),
        )
        and not execution_result_outcome_unknown(call.output, include_execution=True)
    )


def resource_delegation_wait(parent: AgentRun, child: AgentRun) -> bool:
    """Identify only the host's current wait for this admitted original child."""
    from app.application.agent_orchestrator.result_verification import verified_enterprise_admission

    wait = parent.metadata.get("child_result_wait") or {}
    if (
        parent.status != "blocked"
        or parent.metadata.get("non_retryable")
        or parent.metadata.get("recovery")
        or not all(step.status in {"completed", "pending", "skipped"} for step in parent.steps)
    ):
        return False
    try:
        for call in parent.tool_calls:
            if not _registered_child(parent, call, child):
                continue
            step = next((step for step in parent.steps if step.step_id == call.step_id), None)
            report = call.metadata.get("verification") or {}
            identity = {
                "call_id": call.call_id,
                "report_sha256": report.get("report_sha256"),
                "child_run_ids": sorted(call.metadata.get("resource_children") or {}),
            }
            if (
                step is not None
                and identity in wait.get("calls", [])
                and verified_enterprise_admission(parent, step)
                and all(
                    record.status != "running"
                    and not execution_result_outcome_unknown(record.output, include_execution=True)
                    for record in parent.tool_calls
                )
            ):
                return True
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return False


def _inherited_claims(runs: list[AgentRun], child: AgentRun) -> set[tuple[str, str]]:
    """Follow only host bilateral delegation or the existing Xiaox action receipt."""
    indexed = {run.run_id: run for run in runs}
    inherited: set[tuple[str, str]] = set()
    visited: set[str] = set()
    current = indexed.get(child.run_id, child)
    for _ in range(32):
        context = current.metadata.get("runtime_context") or {}
        parent_id = str(context.get("parent_run_id") or "")
        if not parent_id:
            return inherited
        parent = indexed.get(parent_id)
        if parent is None or parent_id in visited or not _same_delegation_scope(parent, current):
            return set()
        visited.add(parent_id)
        receipt = current.metadata.get("resource_parent") or {}
        if receipt:
            call = next(
                (
                    call
                    for call in parent.tool_calls
                    if call.call_id == receipt.get("parent_call_id")
                ),
                None,
            )
            claim = (call.metadata.get(CLAIM_KEY) or {}) if call else {}
            if (
                call is None
                or not _registered_child(parent, call, current)
                or (
                    call.status == "running"
                    and str(claim.get("expires_at") or "") <= datetime.now(UTC).isoformat()
                )
            ):
                return set()
            if claim.get("resources") == [ResourceDemand("host", "*", "*", "write").to_dict()]:
                inherited.add((parent.run_id, call.call_id))
        else:
            from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
            from app.infrastructure.xiaox.binding import XiaoxBindingStore

            metadata = parent.metadata.get("xiaox_runtime") or {}
            if (
                parent.metadata.get("runtime_type") != "xiaox"
                or context.get("source") != "xiaox_runtime"
                or len(current.steps) != 1
            ):
                return set()
            step = current.steps[0]
            try:
                if not XiaoxBindingStore._validate_goal(parent, metadata):
                    return set()
            except ValueError:
                return set()
            if not any(
                row.get("child_run_id") == current.run_id
                and row.get("child_task_id")
                == (current.metadata.get("task_context") or {}).get("task_id")
                and (row.get("tool_id"), row.get("action"), row.get("params"))
                == (step.tool_id, step.action, step.params)
                and row.get("fingerprint")
                == canonical_digest(
                    {"tool_id": step.tool_id, "action": step.action, "params": step.params}
                )
                for row in (metadata.get("calls") or {}).values()
                if isinstance(row, dict)
            ):
                return set()
        current = parent
    return set()


def _delegation_settled(
    indexed: dict[str, AgentRun], parent: AgentRun, call: ToolCall, visiting: frozenset[str]
) -> bool:
    """Admission can settle only against every originally registered child.

    This reads the same SQL snapshot as resource admission. It does not refresh
    receipts, invoke a verifier, change a claim, or infer completion from an ACK.
    """
    from app.application.agent_orchestrator.result_verification import verified_effect_receipt

    children = call.metadata.get("resource_children")
    step = next((step for step in parent.steps if step.step_id == call.step_id), None)
    if (
        (call.tool_id, call.action) not in _DELEGATORS
        or not isinstance(children, dict)
        or not children
        or step is None
        or call.status != "completed"
        or not call.finished_at
    ):
        return False
    original = copy.deepcopy(step)
    original.params, original.output = copy.deepcopy(call.params), copy.deepcopy(call.output)
    original.attempt_count = int(call.metadata.get("attempt_count") or original.attempt_count)
    view = copy.copy(parent)
    view.tool_calls = [call]
    if not verified_effect_receipt(view, original):
        return False
    for identity in children:
        child = indexed.get(identity)
        if (
            child is None
            or not _registered_child(parent, call, child)
            or not _completed_resource_subtree(indexed, child, visiting)
        ):
            return False
    return True


def _completed_resource_subtree(
    indexed: dict[str, AgentRun], run: AgentRun, visiting: frozenset[str]
) -> bool:
    """Re-use original receipt and goal validators with no reads outside the snapshot."""
    from app.application.agent_orchestrator.result_verification import summarize_verification
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers, goal_report_coverage
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled, receipt_verified
    from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingStore
    from app.infrastructure.xiaox.receipts import read_call_receipt

    if (
        run.run_id in visiting
        or len(visiting) >= 32
        or run.status != "completed"
        or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
    ):
        return False
    visiting = visiting | {run.run_id}
    for call in run.tool_calls:
        if call.metadata.get("source") in {"xiaox_child_receipt", "codex_child_receipt"}:
            source = indexed.get(str(call.metadata.get("child_run_id") or ""))
            if (
                source is None
                or not _same_delegation_scope(run, source)
                or not any(
                    item.call_id == call.metadata.get("child_call_id") for item in source.tool_calls
                )
                or not _completed_resource_subtree(indexed, source, visiting)
            ):
                return False
            continue
        claim = call.metadata.get(CLAIM_KEY) or {
            "resources": [ResourceDemand("host", "*", "*", "write").to_dict()]
        }
        if call.metadata.get("resource_children"):
            settled = _delegation_settled(indexed, run, call, visiting)
        else:
            settled = _settled(run, call, claim)
        if not settled:
            return False  # A later success never hides an earlier unknown effect.
    if run.metadata.get("runtime_type") != "xiaox":
        return bool(
            run.steps
            and all(step.status in {"completed", "skipped"} for step in run.steps)
            and summarize_verification(run)["accepted"]
        )
    metadata = run.metadata.get("xiaox_runtime") or {}
    if (
        metadata.get("coordinator_active")
        or metadata.get("waiting_input")
        or model_unsettled(metadata)
        or not XiaoxBindingStore._validate_goal(run, metadata)
    ):
        return False
    # The reader exposes only this immutable transaction snapshot. Every call
    # must have its original child ID, so read_call_receipt cannot adopt a task
    # or open a repository session. Its normal receipt verifier stays unchanged.
    store = cast(
        XiaoxBindingStore,
        SimpleNamespace(
            repository=SimpleNamespace(get=indexed.get),
            _validate_goal=XiaoxBindingStore._validate_goal,
        ),
    )
    rows = []
    for identity, row in (metadata.get("calls") or {}).items():
        child = indexed.get(str(row.get("child_run_id") or ""))
        if (
            child is None
            or not _same_delegation_scope(run, child)
            or not _completed_resource_subtree(indexed, child, visiting)
        ):
            return False
        receipt = read_call_receipt(store, XiaoxBinding(run), row)
        observed = {**row, "call_id": identity, "state": receipt["status"], "receipt": receipt}
        if not receipt_verified(observed):
            return False
        rows.append(observed)
    result = run.final_output.get("xiaox_result") or {}
    return bool(
        goal_report_coverage(
            run.metadata.get("runtime_goal_contract"),
            rows,
            str(result.get("goal_response", result.get("output")) or ""),
            goal_answers(run),
            run.metadata.get("runtime_goal_verification"),
        )["completed"]
    )


def _blockers(
    runs: list[AgentRun],
    run: AgentRun,
    call_id: str,
    demands: list[ResourceDemand],
    now: str,
    checkpoints: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    inherited = _inherited_claims(runs, run) | (checkpoints or set())
    indexed = {item.run_id: item for item in runs}
    for other in runs:
        for previous in other.tool_calls:
            from app.application.agent_orchestrator.result_verification import (
                pending_execution_receipt,
            )

            uncertain = execution_result_outcome_unknown(previous.output, include_execution=True)
            if previous.metadata.get("source") in {"xiaox_child_receipt", "codex_child_receipt"}:
                source = indexed.get(str(previous.metadata.get("child_run_id") or ""))
                if (
                    source is not None
                    and _resource_scope(source) == _resource_scope(other)
                    and any(
                        item.call_id == previous.metadata.get("child_call_id")
                        for item in source.tool_calls
                    )
                ):
                    continue  # Only the original child's call owns occupation.
            claim = previous.metadata.get(CLAIM_KEY)
            if previous.call_id == call_id and other.run_id == run.run_id:
                if claim is not None:
                    blockers.append({"code": "call_already_admitted", "call_id": call_id})
                continue
            if not isinstance(claim, dict):
                # Already-running legacy writers are unknown resources. They
                # retain the host barrier until their original receipt settles.
                if (
                    previous.status != "running"
                    and not uncertain
                    and not pending_execution_receipt(previous.output)
                ):
                    continue
                resources = [ResourceDemand("host", "*", "*", "write")]
                if _settled(other, previous, {"resources": [resources[0].to_dict()]}):
                    continue
                expired = False
            else:
                if (
                    claim.get("protocol") != _PROTOCOL
                    or claim.get("claim_sha256")
                    != canonical_hash(
                        {key: value for key, value in claim.items() if key != "claim_sha256"}
                    )
                    or (claim.get("run_id"), claim.get("call_id"), claim.get("input_sha256"))
                    != (other.run_id, previous.call_id, canonical_hash(previous.params))
                ):
                    raise ValueError("existing resource claim identity is invalid")
                try:
                    settled = (
                        _delegation_settled(indexed, other, previous, frozenset({other.run_id}))
                        if previous.metadata.get("resource_children")
                        else _settled(other, previous, claim)
                    )
                except (KeyError, TypeError, ValueError, OverflowError):
                    settled = False  # Incomplete or stale evidence retains the original barrier.
                if settled:
                    continue
                if (other.run_id, previous.call_id) in inherited:
                    continue
                resources = [ResourceDemand(**item) for item in claim.get("resources") or []]
                if not resources:
                    resources = [ResourceDemand("host", "*", "*", "write")]
                expired = str(claim.get("expires_at") or "") <= now
            if any(resources_conflict(left, right) for left in demands for right in resources):
                same_scope = (
                    tenant_id_of_run(other) == tenant_id_of_run(run)
                    and other.user_id == run.user_id
                    and mod_id_of_run(other) == mod_id_of_run(run)
                )
                blockers.append(
                    {
                        "code": "resource_reconciliation_required"
                        if expired or uncertain
                        else "resource_busy",
                        # Cross-account physical-resource contention must not reveal
                        # another tenant's run/call identity or raw resource path.
                        "run_id": other.run_id if same_scope else "",
                        "call_id": previous.call_id if same_scope else "",
                        "lease_expired": expired,
                    }
                )
    return blockers


def _candidate_runs(db: Any, repository: Any, run_id: str) -> list[AgentRun]:
    """Coarse SQL selection, then classify the original envelopes in Python.

    Legacy unknown effects may sit in a terminal run. Never rely on run status
    or the presence of the new claim field to exclude their original receipts.
    """
    from app.db.models.agent import AgentRunRecord as Record

    uncertain = (
        _UNKNOWN_STATES
        | {alias for alias, state in _STATE_ALIASES.items() if state in _UNKNOWN_STATES}
        | {
            "reconciliation_required",
            "requires_reconciliation",
            "outcome_unknown",
            "pending",
            "accepted",
            "processing",
        }
    )
    rows = (
        db.query(Record)
        .filter(
            or_(
                Record.run_id == run_id,
                Record.payload_json.contains('"resource_claim"'),
                Record.payload_json.contains('"resource_parent"'),
                Record.payload_json.contains('"child_run_id"'),
                Record.status.in_(
                    (
                        "running",
                        "claimed",
                        "retrying",
                        "blocked",
                        "unknown",
                        "failed",
                        "timed_out",
                        "cancelled",
                    )
                ),
                *(Record.payload_json.ilike(f"%{state}%") for state in sorted(uncertain)),
            )
        )
        .all()
    )
    runs: list[AgentRun] = []
    for row in rows:
        run = repository._record_to_run(row)
        if not isinstance(run, AgentRun):
            raise ValueError("resource query cannot read an existing run receipt")
        runs.append(run)
    return runs


def _scope_matches(current: AgentRun, requested: AgentRun) -> bool:
    return (
        current.run_id,
        current.user_id,
        tenant_id_of_run(current),
        mod_id_of_run(current),
        (current.metadata.get("task_context") or {}).get("task_id"),
    ) == (
        requested.run_id,
        requested.user_id,
        tenant_id_of_run(requested),
        mod_id_of_run(requested),
        (requested.metadata.get("task_context") or {}).get("task_id"),
    ) and current.status not in {"cancelled", "completed", "failed", "unknown"}


def admit_resources(
    repository: Any,
    run: AgentRun,
    call: ToolCall,
    spec: Any,
    *,
    runtime_context: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Admit the existing pending call exactly once, before original tool I/O.

    ``False`` means no effect was dispatched. Callers keep it as a resource
    wait, do not bill an executed call, and let the original queue re-evaluate.
    The worker queue lease is checked in the same transaction when present.
    """
    tenant = tenant_id_of_run(run)
    if str(runtime_context.get("tenant_id") or "") != tenant:
        raise PermissionError("resource admission tenant differs from original run")
    step = next((item for item in run.steps if item.step_id == call.step_id), None)
    if (
        step is None
        or (step.node_id, step.tool_id, step.action, step.params)
        != (call.node_id, call.tool_id, call.action, call.params)
        or call not in run.tool_calls
    ):
        raise ValueError("resource admission requires the original step and call")
    node = WorkflowNode(call.node_id, call.tool_id, call.action, params=call.params)
    resources = resolve_resources(node, spec, tenant_id=tenant)
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("resource admission requires a timezone-aware clock")
    now = now.astimezone(UTC)
    current_time = now.isoformat()
    timeout = max(1, min(3600, int(getattr(spec, "timeout_seconds", 120) or 120)))
    claim = {
        "protocol": _PROTOCOL,
        "run_id": run.run_id,
        "call_id": call.call_id,
        "node_id": call.node_id,
        "step_id": call.step_id,
        "owner_id": run.user_id,
        "tenant_id": tenant,
        "mod_id": mod_id_of_run(run),
        "input_sha256": canonical_hash(call.params),
        "contract_sha256": str(getattr(spec, "schema_digest", "")),
        "resources": [item.to_dict() for item in resources],
        "acquired_at": current_time,
        "expires_at": (now + timedelta(seconds=timeout + 30)).isoformat(),
    }
    claim["claim_sha256"] = canonical_hash(claim)

    def admit(runs: list[AgentRun], save) -> dict[str, Any]:
        original = next((item for item in runs if item.run_id == run.run_id), None)
        if original is None or not _scope_matches(original, run):
            return {"admitted": False, "blockers": [{"code": "resource_run_changed"}]}
        checkpoints = checkpoint_resource_inheritance(repository, original, run, call, claim)
        blockers = _blockers(runs, run, call.call_id, resources, current_time, checkpoints)
        if blockers:
            return {"admitted": False, "blockers": blockers}
        call.metadata[CLAIM_KEY] = claim
        run.add_event(
            "resource.admitted",
            "原工具调用已取得资源占用",
            {
                "node_id": call.node_id,
                "call_id": call.call_id,
                "claim_sha256": claim["claim_sha256"],
                "resources": claim["resources"],
            },
        )
        save(run)
        return {"admitted": True, "blockers": [], "claim": copy.deepcopy(claim)}

    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        lock_execution_claim,
    )

    if isinstance(repository, InMemoryAgentRunRepository):
        with repository._lock:
            return admit(list(repository._runs.values()), repository.save)
    base = repository._repository if isinstance(repository, ClaimedRunRepository) else repository
    if not callable(getattr(base, "transaction", None)):
        raise TypeError("resource admission requires the original SQL run repository")
    with base.transaction() as db:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            db.execute(
                text("UPDATE agent_runs SET updated_at=updated_at WHERE run_id=:id"),
                {"id": run.run_id},
            )
        elif dialect == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ADMISSION_LOCK})
        else:
            raise ValueError("resource admission requires SQLite or PostgreSQL transaction locks")
        if isinstance(repository, ClaimedRunRepository):
            lock_execution_claim(
                db,
                run_id=run.run_id,
                owner_id=repository._owner_id,
                execution_count=repository._execution.execution_count,
            )
        return admit(
            _candidate_runs(db, base, run.run_id), lambda item: base.save_in_session(db, item)
        )


def resource_wait_ready(repository: Any, run: AgentRun) -> dict[str, Any]:
    """Read original occupation receipts without generating another tool call.

    This is only a wake-up hint: actual admission repeats the atomic conflict
    check and current queue/permission gates before effects are permitted.
    """
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository

    wait = run.metadata.get("resource_wait") or {}
    step = next(
        (
            item
            for item in run.steps
            if item.step_id == wait.get("step_id") and item.node_id == wait.get("node_id")
        ),
        None,
    )
    if step is None:
        return {"ready": False, "blockers": [{"code": "resource_wait_identity_missing"}]}
    spec = get_tool_action_spec(step.tool_id, step.action)
    if spec is None:
        return {"ready": False, "blockers": [{"code": "resource_tool_unavailable"}]}
    node = WorkflowNode(step.node_id, step.tool_id, step.action, params=step.params)
    resources = resolve_resources(node, spec, tenant_id=tenant_id_of_run(run))
    call_id = str(wait.get("call_id") or "")
    current_time = datetime.now(UTC).isoformat()

    def inspect(runs: list[AgentRun]) -> dict[str, Any]:
        original = next((item for item in runs if item.run_id == run.run_id), None)
        if original is None or not _scope_matches(original, run):
            return {"ready": False, "blockers": [{"code": "resource_run_changed"}]}
        blockers = _blockers(runs, run, call_id, resources, current_time)
        return {"ready": not blockers, "blockers": blockers}

    if isinstance(repository, InMemoryAgentRunRepository):
        with repository._lock:
            return inspect(list(repository._runs.values()))
    base = repository._repository if isinstance(repository, ClaimedRunRepository) else repository
    with base.transaction(read_only=True) as db:
        return inspect(_candidate_runs(db, base, run.run_id))
