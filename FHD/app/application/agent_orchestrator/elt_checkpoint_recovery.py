"""Recognize only the persisted, approved native ELT invocation on a queue lease."""

from __future__ import annotations

import copy
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from app.application.agent_orchestrator.approval_grant import _params_hash, approval_scope_matches
from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall, utc_now_iso
from app.application.workflow.workflow_types import plan_fingerprint, plan_from_dict
from app.domain.task_lifecycle.results import execution_result_outcome_unknown

ELT_CHECKPOINT_PROTOCOL = "elt-native-v1"
_EXIT_KEY = "elt_checkpoint_exit"
_EXIT_PROTOCOL = "xcagi.elt-checkpoint-exit.v1"
_exit_admission: ContextVar[tuple[str, str, str] | None] = ContextVar(
    "elt_checkpoint_exit_admission", default=None
)


class EltCheckpointWorkerExited(Exception):
    """The isolated tool is reaped; reconcile its original file runs on the next claim."""

    def __init__(
        self, message: str = "original ELT worker exited and was reaped", *, worker: Any = None
    ):
        from app.application.agent_orchestrator.worker_process_lifecycle import OwnedWorker

        super().__init__(message)
        self.process_receipt = (
            {"pid": worker.worker_pid, "exit_code": worker.worker_exitcode}
            if isinstance(worker, OwnedWorker)
            and worker.clean is True
            and worker.worker_exited is True
            and type(worker.worker_pid) is int
            and worker.worker_pid > 0
            and type(worker.worker_exitcode) is int
            else None
        )


def preserve_checkpoint_resource_exits(run: AgentRun, previous: AgentRun | None) -> None:
    """A tool output or ordinary save cannot manufacture host cleanup authority."""
    originals = {call.call_id: call for call in previous.tool_calls} if previous else {}
    for call in run.tool_calls:
        old = originals.get(call.call_id)
        prior = old.metadata.get(_EXIT_KEY) if old else None
        incoming = call.metadata.get(_EXIT_KEY)
        if prior is not None:
            if incoming is not None and incoming != prior:
                raise ValueError("original ELT process-exit evidence cannot change")
            call.metadata[_EXIT_KEY] = copy.deepcopy(prior)
        elif incoming is not None and _exit_admission.get() != (
            run.run_id,
            call.call_id,
            canonical_hash(incoming),
        ):
            raise ValueError("ELT checkpoint exit requires the original host supervisor")


def record_checkpoint_resource_exit(repository: Any, error: EltCheckpointWorkerExited) -> None:
    """Keep the reaped process and old queue generation on its original call."""
    from app.application.agent_orchestrator.result_verification import latest_step_call
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        WorkerLeaseLost,
    )

    if not isinstance(repository, ClaimedRunRepository) or error.process_receipt is None:
        return
    previous = repository.get(repository._execution.run_id)
    step = checkpoint_step(previous)
    call = latest_step_call(previous, step) if previous is not None and step is not None else None
    if (
        step is None
        or call is None
        or call.status != "running"
        or call.output
        or not call.metadata.get("resource_claim")
        or not approval_scope_matches(previous, step)
        or call.metadata.get("idempotency_key")
        != task_execution_context(previous, step)["idempotency_key"]
    ):
        return
    candidate = copy.deepcopy(previous)
    target = next(item for item in candidate.tool_calls if item.call_id == call.call_id)
    proof = {
        "protocol": _EXIT_PROTOCOL,
        "run_id": candidate.run_id,
        "call_id": call.call_id,
        "step_id": call.step_id,
        "input_sha256": canonical_hash(call.params),
        "claim_sha256": call.metadata["resource_claim"]["claim_sha256"],
        "plan_sha256": candidate.metadata["approval_receipt"]["plan_sha256"],
        "approval_sha256": canonical_hash(candidate.metadata["approval_receipt"]),
        "idempotency_key": call.metadata["idempotency_key"],
        "queue_owner": repository._owner_id,
        "queue_generation": repository._execution.execution_count,
        "process": copy.deepcopy(error.process_receipt),
        "observed_at": utc_now_iso(),
    }
    proof["proof_sha256"] = canonical_hash(proof)
    target.metadata[_EXIT_KEY] = proof
    candidate.add_event(
        "task.elt_checkpoint_reaped", "原导入进程已回收，保留原副作用等待核对", proof
    )
    token = _exit_admission.set((candidate.run_id, call.call_id, canonical_hash(proof)))
    try:
        if not repository.save_if_unchanged(candidate, previous):
            raise WorkerLeaseLost("ELT original receipt changed before cleanup was persisted")
    finally:
        _exit_admission.reset(token)


def _exit_matches(run: AgentRun, call: ToolCall, step: AgentStep) -> bool:
    proof, claim = call.metadata.get(_EXIT_KEY) or {}, call.metadata.get("resource_claim") or {}
    from app.application.agent_orchestrator.task_background import task_execution_context

    if not isinstance(proof, dict) or not isinstance(claim, dict):
        return False
    return bool(
        proof.get("protocol") == _EXIT_PROTOCOL
        and proof.get("proof_sha256")
        == canonical_hash({key: value for key, value in proof.items() if key != "proof_sha256"})
        and (proof.get("run_id"), proof.get("call_id"), proof.get("step_id"))
        == (run.run_id, call.call_id, step.step_id)
        and (call.node_id, call.tool_id, call.action, call.params)
        == (step.node_id, step.tool_id, step.action, step.params)
        and (call.tool_id, call.action) == ("elt_import", "execute")
        and proof.get("input_sha256") == canonical_hash(call.params)
        and proof.get("claim_sha256") == claim.get("claim_sha256")
        and proof.get("plan_sha256")
        == (run.metadata.get("approval_receipt") or {}).get("plan_sha256")
        and proof.get("approval_sha256") == canonical_hash(run.metadata.get("approval_receipt"))
        and proof.get("idempotency_key")
        == call.metadata.get("idempotency_key")
        == task_execution_context(run, step)["idempotency_key"]
        and call.status == "failed"
        and call.error == "worker_lease_expired"
        and call.output == {"success": False, "error_code": "worker_lease_expired"}
        and not call.metadata.get("verification_output_sha256")
        and (call.metadata.get("verification") or {}).get("code") == "awaiting_execution_receipt"
    )


def checkpoint_resource_inheritance(
    repository: Any,
    original: AgentRun,
    run: AgentRun,
    call: ToolCall,
    claim: dict[str, Any],
) -> set[tuple[str, str]]:
    """Only the current fenced worker may inherit this exact approved checkpoint."""
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.worker_repository import ClaimedRunRepository

    if not isinstance(repository, ClaimedRunRepository):
        return set()
    step, before = checkpoint_step(run), checkpoint_step(original)
    if (
        step is None
        or before is None
        or repository._execution.run_id != run.run_id
        or repository._execution.recovery_count < 1
        or step.step_id != before.step_id
        or (call.step_id, call.node_id, call.tool_id, call.action, call.params)
        != (step.step_id, step.node_id, step.tool_id, step.action, step.params)
        or call.metadata.get(
            "idempotency_key", task_execution_context(run, step)["idempotency_key"]
        )
        != task_execution_context(run, step)["idempotency_key"]
        or not approval_scope_matches(run, step)
        or not approval_scope_matches(original, before)
    ):
        return set()
    inherited = {
        previous.call_id: previous.metadata["resource_claim"]["claim_sha256"]
        for previous in original.tool_calls
        if _exit_matches(run, previous, step)
        and type(previous.metadata[_EXIT_KEY].get("queue_generation")) is int
        and 0
        < previous.metadata[_EXIT_KEY]["queue_generation"]
        < repository._execution.execution_count
    }
    if inherited:
        # Resource reservation precedes _execute_call's ordinary identity bind.
        # Bind the same host-derived key now, never a tool-supplied replacement.
        call.metadata["idempotency_key"] = task_execution_context(run, step)["idempotency_key"]
        claim["inherited_elt_claims"] = inherited
        claim["claim_sha256"] = canonical_hash(
            {key: value for key, value in claim.items() if key != "claim_sha256"}
        )
    return {(run.run_id, identity) for identity in inherited}


def checkpoint_resource_settled(run: AgentRun, call: ToolCall) -> bool:
    """A later receipt settles the same import only after independent business proof."""
    if not call.metadata.get(_EXIT_KEY):
        return False
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        verified_effect_receipt,
    )

    step = next((step for step in run.steps if step.step_id == call.step_id), None)
    current = latest_step_call(run, step) if step else None
    if step is None or current is None or current.call_id == call.call_id:
        return False
    claim = current.metadata.get("resource_claim") or {}
    return bool(
        _exit_matches(run, call, step)
        and claim.get("claim_sha256")
        == canonical_hash({key: value for key, value in claim.items() if key != "claim_sha256"})
        and (claim.get("inherited_elt_claims") or {}).get(call.call_id)
        == call.metadata["resource_claim"]["claim_sha256"]
        and current.metadata.get("idempotency_key") == call.metadata[_EXIT_KEY]["idempotency_key"]
        and verified_effect_receipt(run, step)
    )


def checkpoint_step(run: AgentRun | None) -> AgentStep | None:
    if run is None or requires_retry_reconciliation(run):
        return None
    dispatch = run.metadata.get("dispatch")
    receipt = run.metadata.get("approval_receipt")
    if (
        not isinstance(dispatch, dict)
        or not isinstance(receipt, dict)
        or dispatch.get("elt_checkpoint_protocol") != ELT_CHECKPOINT_PROTOCOL
    ):
        return None
    step = next((s for s in run.steps if s.step_id == dispatch.get("approved_step_id")), None)
    if (
        step is None
        or (step.tool_id, step.action) != ("elt_import", "execute")
        or step.risk != "high"
        or step.status not in {"running", "pending"}
        or execution_result_outcome_unknown(step.output)
        or receipt.get("queue_approval") != "workspace_claim"
        or (receipt.get("step_id"), receipt.get("tool_id"), receipt.get("action"))
        != (step.step_id, step.tool_id, step.action)
        or not (receipt.get("approved_by") and receipt.get("approval_request_id"))
        or receipt.get("params_sha256") != _params_hash(step)
    ):
        return None
    plan = plan_from_dict(run.metadata.get("plan"))
    if (
        plan is None
        or plan.plan_id != run.plan_id
        or plan.metadata.get("durable_elt_batch") is not True
        or receipt.get("plan_sha256") != plan_fingerprint(plan)
    ):
        return None
    node = next((node for node in plan.nodes if node.node_id == step.node_id), None)
    if node is None or (node.tool_id, node.action, node.params, node.depends_on) != (
        step.tool_id,
        step.action,
        step.params,
        step.depends_on,
    ):
        return None
    paths = step.params.get("file_paths")
    try:
        if (
            not isinstance(paths, list)
            or not paths
            or any(not isinstance(path, str) or str(UUID(path)) != path for path in paths)
        ):
            return None
    except ValueError:
        return None
    return step
