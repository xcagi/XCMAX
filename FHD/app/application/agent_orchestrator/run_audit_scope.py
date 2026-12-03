"""Tenant checks for child results and run audit access."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from app.domain.task_lifecycle.results import verification_supports_business_completion
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.domain.task_lifecycle.subtask_contract import SubtaskContract


def bound_child_run_ids(parent: Any) -> list[str]:
    """Read registered links, never infer children from an employee or task title."""
    children = parent.metadata.get("child_results") or {}
    runtime = parent.metadata.get("xiaox_runtime") or {}
    calls = runtime.get("calls") or {} if isinstance(runtime, dict) else {}
    identities = list(children) if isinstance(children, dict) else []
    if isinstance(calls, dict):
        identities.extend(
            row.get("child_run_id") for row in calls.values() if isinstance(row, dict)
        )
    return list(dict.fromkeys(value for value in identities if isinstance(value, str) and value))


def contracted_child_identity(
    parent: Any, child: Any, *, check_goal: bool = True
) -> SubtaskContract:
    """Validate the frozen host contract against both current SQL run identities."""
    from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding
    from app.application.agent_orchestrator.task_context import task_context_of

    contract = validate_subtask_binding(child, parent, current_goal=check_goal)
    parent_task = task_context_of(parent)
    child_task = task_context_of(child)
    context = child.metadata.get("runtime_context") or {}
    scope = _result_scope(parent)
    if (
        scope is None
        or scope != _result_scope(child)
        or (contract.owner_id, contract.tenant_id, contract.mod_id) != scope
        or contract.task_id != child_task.get("task_id")
        or (context.get("task_id") and context["task_id"] != contract.task_id)
        or context.get("parent_run_id") != parent.run_id
        or contract.parent_task_id != parent_task.get("task_id")
        or context.get("parent_task_id") != contract.parent_task_id
        or contract.root_run_id != str(parent_task.get("root_run_id") or parent.run_id)
        or child_task.get("root_run_id") != contract.root_run_id
    ):
        raise ValueError("subtask_contract_identity_changed")
    snapshots = parent.metadata.get("child_results") or {}
    snapshot = snapshots.get(child.run_id) if isinstance(snapshots, dict) else None
    if isinstance(snapshot, dict) and snapshot.get("contract_digest") not in (
        None,
        contract.digest,
    ):
        raise ValueError("subtask_contract_binding_changed")
    return contract


def _result_scope(run: Any, *, require_tenant: bool = True) -> tuple[str, str, str] | None:
    context = run.metadata.get("runtime_context") or {}
    if not isinstance(context, dict):
        return None
    binding = context.get("_mod_authorization") or {}
    if not isinstance(binding, dict):
        return None
    owner, tenant = str(run.user_id or ""), str(context.get("tenant_id") or "")
    mods = {
        str(value)
        for value in (binding.get("mod_id"), context.get("mod_id"), context.get("active_mod_id"))
        if value
    }
    if len(mods) > 1:
        return None
    mod = next(iter(mods), "")
    return (owner, tenant, mod) if owner and (tenant or not require_tenant) else None


def attach_child_result(parent: Any, child: Any) -> bool:
    """Attach a snapshot only for the same authenticated owner, tenant and Mod."""
    scope = _result_scope(parent)
    child_context = child.metadata.get("runtime_context") or {}
    if (
        scope is None
        or scope != _result_scope(child)
        or child.run_id == parent.run_id
        or child_context.get("parent_run_id") != parent.run_id
    ):
        return False
    contract = None
    if "subtask_contract" in child.metadata:
        try:
            contract = contracted_child_identity(parent, child)
        except ValueError:
            return False
    parent.metadata.setdefault("child_results", {})[child.run_id] = {
        "status": child.status,
        "final_output": copy.deepcopy(child.final_output),
        "parent_task_id": child_context.get("parent_task_id"),
        "parent_run_id": child_context.get("parent_run_id"),
        "tenant_id": scope[1],
        "user_id": scope[0],
        "mod_id": scope[2],
        "source": "snapshot",
        "employee_id": child_context.get("employee_id"),
        **(
            {
                "task_id": contract.task_id,
                "contract_digest": contract.digest,
                "contract_revision": contract.revision,
            }
            if contract is not None
            else {}
        ),
    }
    return True


def child_result_state(child: Any) -> str:
    """Classify the original child without confusing a known wait with an unknown effect."""
    from app.application.agent_orchestrator.plan_revision import replacement_effects_safe
    from app.application.agent_orchestrator.trace_payloads import _payload_status
    from app.domain.task_lifecycle.results import execution_result_pending_state

    superseded = set((child.metadata.get("plan_revision") or {}).get("superseded_step_ids") or [])
    outputs = {
        "final_output": child.final_output,
        "outputs": [
            step.output
            for step in child.steps
            if step.step_id not in superseded or not replacement_effects_safe(child, step)
        ],
    }
    state = execution_result_pending_state(outputs) or _payload_status(
        {"agent_status": child.status, **outputs}
    )
    recovery = child.metadata.get("recovery")
    if state == "unknown" or (
        isinstance(recovery, dict) and recovery.get("state") == "manual_reconciliation_required"
    ):
        return "unknown"
    if child.status in {"cancelled", "rejected", "paused"}:
        return str(child.status)
    if state == "waiting_user":
        waiting = next((step for step in child.steps if step.status == "waiting_user"), None)
        return (
            "waiting_input"
            if waiting is None or waiting.tool_id == "clarify"
            else "waiting_approval"
        )
    return state


def project_child_results(
    parent: Any,
    read_run: Callable[[str], Any],
    *,
    require_verified_completion: bool = False,
) -> dict[str, Any]:
    """Refresh only already bound children; missing or out-of-scope receipts stay unknown."""
    children = parent.metadata.get("child_results") or {}
    parent_scope = _result_scope(parent)
    projected: dict[str, Any] = {}
    for run_id in children if isinstance(children, dict) else ():
        unknown = {
            "status": "unknown",
            "execution_state": "unknown",
            "success": False,
            "final_output": {},
            "source": "child_run_unavailable",
            "retryable": False,
            "requires_reconciliation": True,
            "parent_run_id": parent.run_id,
        }
        projected[run_id] = unknown
        try:
            child = read_run(str(run_id))
            context = child.metadata.get("runtime_context") or {} if child is not None else {}
            child_scope = _result_scope(child) if child is not None else None
            contracted = child is not None and "subtask_contract" in child.metadata
            if (
                child is None
                or child.run_id != run_id
                or parent_scope is None
                or child_scope is None
                or parent_scope != child_scope
                or context.get("parent_run_id") != parent.run_id
                or (
                    require_verified_completion
                    and not contracted
                    and (
                        context.get("parent_task_id")
                        != (parent.metadata.get("task_context") or {}).get("task_id")
                        or context.get("employee_id") != parent.metadata.get("admin_employee_id")
                    )
                )
            ):
                continue
            contract = contracted_child_identity(parent, child) if contracted else None
            if contract is not None and (
                not isinstance(children.get(run_id), dict)
                or children[run_id].get("contract_digest") != contract.digest
            ):
                continue
            state = child_result_state(child)
            business_verified = False
            # A bound child with no tools has no business effect to read back;
            # the public view still refreshes its current completion message.
            has_business_work = bool(child.steps or child.tool_calls or contracted)
            if state == "completed":
                if contract is not None:
                    from app.application.agent_orchestrator.subtask_contracts import (
                        validate_run_contract_output,
                    )

                    validate_run_contract_output(child)
                if has_business_work and not _independently_verified_child(
                    child, read_run, contracted=contracted, require_business_completion=False
                ):
                    continue
                from app.application.agent_orchestrator.result_verification import (
                    summarize_verification,
                )

                business_verified = (
                    isinstance(child.metadata.get("xiaox_runtime"), dict) and contracted
                ) or verification_supports_business_completion(summarize_verification(child))
            projected[run_id] = {
                "status": state,
                "execution_state": state,
                "success": state == "completed" and (business_verified or not has_business_work),
                "final_output": child.final_output,
                "source": "child_run",
                "run_id": child.run_id,
                "parent_run_id": parent.run_id,
                "parent_task_id": context.get("parent_task_id"),
                "tenant_id": child_scope[1],
                "employee_id": context.get("employee_id"),
                **(
                    {
                        "execution_receipt_verified": True,
                        "business_effect_verified": business_verified,
                    }
                    if state == "completed"
                    else {}
                ),
                **(
                    {"task_id": contract.task_id, "contract_digest": contract.digest}
                    if contract is not None
                    else {}
                ),
                **(
                    {"requires_reconciliation": True, "retryable": False}
                    if state == "unknown"
                    else {}
                ),
            }
        except RECOVERABLE_ERRORS:
            continue
    return projected


def _independently_verified_child(
    child: Any,
    read_run: Callable[[str], Any],
    *,
    contracted: bool,
    require_business_completion: bool = True,
    readback_failure: dict[str, Any] | None = None,
) -> bool:
    """Reject unverified children; optionally retain the fresh readback denial code."""
    if contracted and isinstance(child.metadata.get("xiaox_runtime"), dict):
        from app.application.agent_orchestrator.subtask_contracts import (
            native_child_result_verified,
        )

        return bool(native_child_result_verified(child, read_run))
    from app.application.agent_orchestrator.clarification import control_verification_report
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        summarize_verification,
        verified_effect_receipt,
        verified_step_output,
        verify_step_result,
    )
    from app.application.agent_orchestrator.run_models import active_plan_steps
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    # Superseded failures stay on the ledger; only the active graph can settle.
    planned = active_plan_steps(child, include_compensations=True)
    if not planned or not summarize_verification(child)["accepted"]:
        return False
    revision = child.metadata.get("plan_revision") or {}
    replacement_writes = revision.get("business_operation_step_ids") or {}
    prior_reads = {
        dependency
        for step in planned
        if step.step_id in replacement_writes and verified_effect_receipt(child, step)
        for dependency in step.depends_on
    }
    outputs = {}
    for step in planned:
        if step.status == "skipped":
            continue
        if step.status != "completed":
            return False
        # Compare the original verified projection before a fresh readback adds
        # a new observation timestamp to the in-memory verification report.
        outputs[step.node_id] = verified_step_output(child, step)
        call = latest_step_call(child, step)
        if call is None:
            if not control_verification_report(child, step):
                return False
        else:
            observed = {
                **(child.metadata.get("runtime_context") or {}),
                **task_execution_context(child, step),
                "run_id": child.run_id,
                "step_id": step.step_id,
                "node_id": step.node_id,
            }
            # Preserve the pre-write observation and recheck current read authority.
            if (
                step.node_id in prior_reads
                and (call.metadata.get("verification_contract") or {}).get("read_only") is True
                and verified_effect_receipt(child, step)
                and actor_tool_denial(step.tool_id, step.action, observed, step.params) is None
            ):
                continue
            checked = verify_step_result(run=child, step=step, call=call, context=observed)
            if not checked.get("accepted") and readback_failure is not None:
                readback_failure.update(checked)
            if not checked.get("accepted") or (
                require_business_completion
                and not verification_supports_business_completion(checked)
            ):
                return False
    if require_business_completion and not verification_supports_business_completion(
        summarize_verification(child)
    ):
        return False
    if not contracted:
        return True
    # A later summary cannot invent data or files outside those original calls.
    artifacts = [artifact.to_dict() for artifact in child.artifacts]
    if (
        child.final_output.get("node_outputs") != outputs
        or child.final_output.get("artifacts", []) != artifacts
    ):
        return False
    checks = [
        check
        for call in child.tool_calls
        for check in (call.metadata.get("verification") or {}).get("checks", [])
        if isinstance(check, dict)
    ]
    for artifact in artifacts:
        if artifact.get("artifact_type") not in {"file", "office_document"}:
            continue
        if not any(
            check.get("source") == "run_artifact"
            and check.get("status") == "passed"
            and (check.get("evidence") or {}).get("artifact_id") == artifact["artifact_id"]
            and (check.get("evidence") or {}).get("sha256")
            == (artifact.get("metadata") or {}).get("sha256")
            for check in checks
        ):
            return False
    return True


def artifact_conflict_owners(
    sources: Iterable[tuple[str, list[dict[str, Any]]]],
) -> dict[str, set[str]]:
    """Find every owner of each URI whose independently observed digests differ."""
    versions: dict[str, dict[str, set[str]]] = {}
    for owner, artifacts in sources:
        for artifact in artifacts:
            versions.setdefault(artifact["uri"], {}).setdefault(artifact["sha256"], set()).add(
                owner
            )
    return {
        uri: set().union(*digests.values()) for uri, digests in versions.items() if len(digests) > 1
    }


def collect_result_manifest(root: Any, read_run: Callable[[str], Any]) -> dict[str, Any]:
    """Reduce original SQL descendants bottom-up, without executing or copying files.

    Child registration is the expected set; a missing, foreign, cyclic or changed
    source remains an explicit conflict. A successful parent never conceals it.
    The manifest is a derived index, not another result store or verifier.
    """
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.domain.task_lifecycle.results import ResultManifest

    # Native bindings also admit authorized personal runs with an empty tenant.
    # Compare that exact scope; business handoff helpers retain their tenant gate.
    scope = _result_scope(root, require_tenant=False)
    sources: dict[str, dict[str, Any]] = {}
    observed: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    parents: dict[str, str] = {root.run_id: ""}
    active: set[str] = set()
    stack = [(root, "", 0, False)]

    def conflict(code: str, *run_ids: str, **details: Any) -> None:
        conflicts.append({"code": code, "run_ids": sorted(set(run_ids)), **details})

    while stack:
        run, parent_id, depth, exiting = stack.pop()
        identity = run.run_id
        if exiting:
            active.remove(identity)
            source = sources[identity]
            for call in (run.metadata.get("xiaox_runtime") or {}).get("calls", {}).values():
                child_id = str(call.get("child_run_id") or "")
                manifest = (call.get("receipt") or {}).get("result_manifest") or {}
                original = next(
                    (row for row in manifest.get("sources", []) if row.get("run_id") == child_id),
                    None,
                )
                if original is not None and original.get("subtree_sha256") != sources.get(
                    child_id, {}
                ).get("subtree_sha256"):
                    conflict("result_dependency_version_changed", identity, child_id)
            source["subtree_sha256"] = canonical_hash(
                {
                    **source,
                    "children": [
                        [child, sources.get(child, {}).get("subtree_sha256", "missing")]
                        for child in source["children"]
                    ],
                }
            )
            continue
        if identity in active or identity in sources:
            conflict("result_cycle_or_duplicate_parent", parent_id, identity)
            continue
        if depth > 128 or len(sources) >= 10000:
            conflict("result_collection_limit", parent_id, identity)
            continue
        context = run.metadata.get("runtime_context") or {}
        if (
            scope is None
            or _result_scope(run, require_tenant=False) != scope
            or (parent_id and context.get("parent_run_id") != parent_id)
        ):
            conflict("result_scope_mismatch", parent_id, identity)
            continue
        try:
            source = _result_source(run)
        except RECOVERABLE_ERRORS:
            conflict("result_source_unavailable", parent_id, identity)
            continue
        source.update(children=[], subtree_sha256="")
        sources[identity] = source
        if (
            source["execution_status"] != "completed"
            or source["verification_status"] == "unverified"
        ):
            conflict(
                "result_not_settled",
                identity,
                execution_status=source["execution_status"],
                verification_status=source["verification_status"],
            )
        observed[identity] = copy.deepcopy(run)
        active.add(identity)
        stack.append((run, parent_id, depth, True))
        registrations = run.metadata.get("child_results") or {}
        native = run.metadata.get("xiaox_runtime") or {}
        native_calls = native.get("calls") or {} if isinstance(native, dict) else {}
        if not isinstance(registrations, dict) or not isinstance(native_calls, dict):
            conflict("result_registration_invalid", identity)
            continue
        expected = {str(key): None for key in registrations}
        versions: dict[str, str] = {}
        for call in native_calls.values():
            if not isinstance(call, dict) or not call.get("child_run_id"):
                conflict("result_child_unbound", identity)
                continue
            child_id = str(call["child_run_id"])
            if child_id in expected and expected[child_id] not in (None, call.get("child_task_id")):
                conflict("result_child_identity_conflict", identity, child_id)
            expected[child_id] = call.get("child_task_id")
            versions[child_id] = str((call.get("receipt") or {}).get("child_updated_at") or "")
        source["children"] = sorted(expected)
        for child_id in reversed(source["children"]):
            if child_id in parents and parents[child_id] != identity:
                conflict("result_cycle_or_duplicate_parent", identity, child_id)
                continue
            parents[child_id] = identity
            try:
                child = read_run(child_id)
            except RECOVERABLE_ERRORS:
                child = None
            if child is None or child.run_id != child_id:
                conflict("result_child_missing", identity, child_id)
                continue
            if (
                expected[child_id] is not None
                and (child.metadata.get("task_context") or {}).get("task_id") != expected[child_id]
            ):
                conflict("result_child_identity_conflict", identity, child_id)
                continue
            if child_id in versions and versions[child_id] != child.updated_at:
                conflict("result_dependency_version_changed", identity, child_id)
            stack.append((child, identity, depth + 1, False))
    # Re-read only original sources. Concurrent edits invalidate this observation;
    # an unchanged sibling keeps its own digest for later incremental review.
    for identity, previous in observed.items():
        try:
            current = read_run(identity)
            if (
                current is None
                or _result_source(current) != _result_source(previous)
                or (
                    _result_scope(current, require_tenant=False) != scope
                    or (current.metadata.get("runtime_context") or {}).get("parent_run_id")
                    != (previous.metadata.get("runtime_context") or {}).get("parent_run_id")
                    or current.metadata.get("child_results")
                    != previous.metadata.get("child_results")
                    or (current.metadata.get("xiaox_runtime") or {}).get("calls")
                    != (previous.metadata.get("xiaox_runtime") or {}).get("calls")
                )
            ):
                conflict("result_source_changed", identity)
        except RECOVERABLE_ERRORS:
            conflict("result_source_unavailable", identity)
    for uri, owners in artifact_conflict_owners(
        (identity, source["artifacts"]) for identity, source in sources.items()
    ).items():
        conflict("artifact_content_conflict", *owners, uri=uri)
    conflicts.sort(key=canonical_hash)
    states = {row["execution_status"] for row in sources.values()}
    state = (
        "unknown"
        if any(row["code"] != "result_not_settled" for row in conflicts)
        else next(
            (
                value
                for value in (
                    "unknown",
                    "cancelled",
                    "rejected",
                    "failed",
                    "blocked",
                    "waiting_approval",
                    "waiting_input",
                    "waiting_auth",
                    "paused",
                    "running",
                    "queued",
                    "planning",
                    "retrying",
                )
                if value in states
            ),
            "completed" if sources and not conflicts else "blocked",
        )
    )
    affected = {identity for row in conflicts for identity in row["run_ids"] if identity}
    while True:
        prior = len(affected)
        affected.update(
            identity
            for identity, source in sources.items()
            if affected.intersection(source["children"] + source["dependencies"])
        )
        if len(affected) == prior:
            break
    body = {
        "protocol": "xcmax.result-manifest.v1",
        "root_run_id": root.run_id,
        "user_id": scope[0] if scope else "",
        "tenant_id": scope[1] if scope else "",
        "mod_id": scope[2] if scope else "",
        "state": state,
        "complete": bool(sources)
        and not conflicts
        and all(
            row["execution_status"] == "completed" and row["verification_status"] != "unverified"
            for row in sources.values()
        ),
        "sources": [sources[key] for key in sorted(sources)],
        "conflicts": conflicts,
        "affected_run_ids": sorted(affected),
        "preserved_run_ids": sorted(set(sources) - affected),
    }
    return ResultManifest.model_validate({**body, "digest": canonical_hash(body)}).model_dump()


def _result_source(run: Any) -> dict[str, Any]:
    """Bind every result version to original step/call/report/byte identities."""
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.clarification import control_verification_report
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        summarize_verification,
        verified_effect_receipt,
        verified_step_output,
    )
    from app.application.agent_orchestrator.run_models import active_plan_steps
    from app.application.agent_orchestrator.tool_permission import redact

    steps = [
        step
        for step in active_plan_steps(run, include_compensations=True)
        if step.status != "skipped"
    ]
    execution_steps = [step for step in steps if not control_verification_report(run, step)]
    summary = summarize_verification(run)
    settled = (
        bool(steps)
        and summary["accepted"]
        and all(
            step.status == "completed"
            and (call := latest_step_call(run, step)) is not None
            and call.status == "completed"
            and (call.node_id, call.tool_id, call.action, call.params, call.output)
            == (step.node_id, step.tool_id, step.action, step.params, step.output)
            and verified_step_output(run, step).get("success") is True
            for step in execution_steps
        )
    )
    independent = (
        settled
        and bool(execution_steps)
        and all(verified_effect_receipt(run, step) for step in execution_steps)
    )
    native = run.metadata.get("runtime_type") == "xiaox"
    native_calls = (run.metadata.get("xiaox_runtime") or {}).get("calls", {}) if native else {}
    if native:
        from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
        from app.domain.task_lifecycle.agent_runtime_results import (
            classification_metadata,
            classify_runtime_result,
        )

        metadata = run.metadata["xiaox_runtime"]
        result = copy.deepcopy(run.final_output.get("xiaox_result") or {})
        settled = independent = bool(
            validate_runtime_goal(run) == metadata.get("goal_digest")
            and run.status == "completed"
            and classify_runtime_result(
                result,
                [{"call_id": identity, **call} for identity, call in native_calls.items()],
                classification_metadata(run),
                str(run.metadata.get("runtime_completion_mode") or "auto"),
                str(metadata.get("runtime_status") or result.get("runtime_status") or ""),
            )
            == "completed"
            and result.get("ok") is True
        )
    checked = {
        (proof.get("artifact_id"), proof.get("sha256"))
        for report in summary.get("steps", [])
        for check in report.get("checks", [])
        if check.get("source") == "run_artifact"
        and check.get("status") == "passed"
        and isinstance(proof := check.get("evidence"), dict)
        and proof.get("run_id") == run.run_id
    }
    references = []
    for artifact in run.artifacts:
        if artifact.artifact_type not in {"file", "office_document"}:
            continue
        digest = (artifact.metadata or {}).get("sha256")
        if (
            (artifact.artifact_id, digest) not in checked
            or artifact.uri != f"/api/agent/runs/{run.run_id}/artifacts/{artifact.artifact_id}"
        ):
            settled = independent = False
            continue
        references.append(
            {
                "run_id": run.run_id,
                "artifact_id": artifact.artifact_id,
                "uri": artifact.uri,
                "sha256": digest,
            }
        )
    generation = (run.metadata.get("xiaox_runtime") or {}).get(
        "generation", (run.metadata.get("task_context") or {}).get("attempt", 1)
    )
    if type(generation) is not int or generation < 0:
        raise ValueError("result generation is invalid")
    dependencies: set[str] = set()
    pending = [step.params for step in steps]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and (
            match := re.fullmatch(
                r"/api/agent/runs/([A-Za-z0-9_-]{1,160})/artifacts/[A-Za-z0-9_-]{1,160}", value
            )
        ):
            dependencies.add(match[1])
    evidence = []
    for call in run.tool_calls:
        step = next((row for row in steps if row.step_id == call.step_id), None)
        latest = latest_step_call(run, step) if step is not None else None
        current = latest is not None and latest.call_id == call.call_id
        fact_verified = step is not None and current and verified_effect_receipt(run, step)
        payload = redact(copy.deepcopy(call.output))
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        evidence.append(
            {
                "source": "agent_runs.tool_calls",
                "run_id": run.run_id,
                "step_id": call.step_id,
                "call_id": call.call_id,
                "tool_id": call.tool_id,
                "action": call.action,
                "current_attempt": current,
                "execution_status": call.status,
                "verification_status": "verified"
                if fact_verified
                else "contract_checked"
                if current and settled
                else "unverified",
                "output_sha256": canonical_hash(call.output),
                "display_sha256": canonical_hash(payload),
                "serialized_bytes": len(encoded),
                "inline_complete": len(encoded) <= 16384,
                **({"output": payload} if len(encoded) <= 16384 else {}),
            }
        )
    execution_state = child_result_state(run)
    if (
        not native
        and run.status == "completed"
        and independent
        and execution_state in {"pending", "accepted", "queued", "running", "processing"}
    ):
        from app.application.agent_orchestrator.trace_payloads import _payload_status

        # A pending execution receipt remains immutable after its original
        # readback settles the effect. Reuse that verifier's completion view;
        # the raw receipt and its hash above remain the source evidence.
        execution_state = _payload_status(
            {
                "agent_status": run.status,
                "final_output": run.final_output,
                "outputs": [verified_step_output(run, step) for step in steps],
            }
        )
    if execution_state == "completed" and not settled:
        execution_state = (
            "blocked"
            if all(
                (call.metadata.get("verification_contract") or {}).get("read_only") is True
                for call in run.tool_calls
            )
            else "unknown"
        )
    return {
        "run_id": run.run_id,
        "parent_run_id": str(
            (run.metadata.get("runtime_context") or {}).get("parent_run_id") or ""
        ),
        "task_id": str((run.metadata.get("task_context") or {}).get("task_id") or run.run_id),
        "generation": generation,
        "version": run.updated_at,
        "execution_status": execution_state,
        "verification_status": "verified"
        if independent
        else "contract_checked"
        if settled
        else "unverified",
        "output_sha256": canonical_hash(run.final_output),
        "receipt_sha256": canonical_hash(
            {
                "steps": [step.to_dict() for step in run.steps],
                "calls": [call.to_dict() for call in run.tool_calls],
                "artifacts": [artifact.to_dict() for artifact in run.artifacts],
                **(
                    {
                        "native_calls": native_calls,
                        "goal": run.metadata.get("runtime_goal_contract"),
                        "review": run.metadata.get("runtime_goal_verification"),
                    }
                    if native
                    else {}
                ),
            }
        ),
        "call_ids": sorted({call.call_id for call in run.tool_calls} | set(native_calls)),
        "step_ids": sorted(step.step_id for step in run.steps),
        "dependencies": sorted(dependencies),
        "evidence": sorted(evidence, key=lambda row: row["call_id"]),
        "artifacts": sorted(references, key=lambda row: (row["uri"], row["artifact_id"])),
    }


def read_run_audit(run: Any, *, reader_tenant: str) -> dict[str, Any] | None:
    """Ordinary users cannot read another tenant's tool audit."""
    owner = str((run.metadata.get("runtime_context") or {}).get("tenant_id") or "")
    if not owner or str(reader_tenant) != owner:
        return None
    return {
        "run_id": run.run_id,
        "tenant_id": owner,
        "events": [event.to_dict() for event in run.events],
    }


def mutate_run_audit(run: Any, *, reader_tenant: str, message: str) -> bool:
    """Refuse writes to another tenant's audit log."""
    if read_run_audit(run, reader_tenant=reader_tenant) is None:
        return False
    run.add_event("audit.note", message, {"tenant_id": str(reader_tenant)})
    return True
