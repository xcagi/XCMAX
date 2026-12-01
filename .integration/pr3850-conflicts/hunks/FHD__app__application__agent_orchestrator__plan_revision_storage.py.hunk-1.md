# FHD__app__application__agent_orchestrator__plan_revision_storage.py hunk 1

- start_line: 117
- symbol: `def settle_revision_no_effects(db: Any, previous: AgentRun, candidate: AgentRun) -> set[str]:`
- ours/base/theirs lines: 645/0/451

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,645 @@
+def prepare_plan_revision(
+    previous: AgentRun, revision: PlanRevision, *, selection_id: str | None = None
+) -> AgentRun:
+    """Build an immutable-evidence candidate; publication still requires CAS."""
+    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
+    from app.application.agent_orchestrator.plan_revision import (
+        PlanRevisionError,
+        plan_fingerprint,
+        validate_and_apply_revision,
+    )
+    from app.application.agent_orchestrator.plan_revision_execution import (
+        freeze_revision_execution_contracts,
+    )
+    from app.application.agent_orchestrator.result_verification import verification_blocked
+    from app.application.agent_orchestrator.task_plan import UnifiedTaskPlanMixin
+
+    if previous.status not in {"failed", "timed_out", "blocked"}:
+        raise PlanRevisionError(
+            "revision_run_inactive", "plan revision requires a stopped failed original run"
+        )
+    if (
+        (previous.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
+        or previous.metadata.get("stream_interruption")
+        or (
+            (previous.metadata.get("non_retryable") or verification_blocked(previous))
+            and not _safe_no_effect_failure(previous)
+        )
+        or any(step.status in {"running", "retrying"} for step in previous.steps)
+        or any(call.status == "running" for call in previous.tool_calls)
+    ):
+        raise PlanRevisionError(
+            "reconciliation_required",
+            "in-flight or unknown original effects require reconciliation",
+        )
+    snapshot = previous.metadata.get("plan")
+    if not isinstance(snapshot, dict):
+        raise ValueError("original durable plan is missing")
+    version = revision_version(previous)
+    if revision.base_version != version:
+        raise ValueError("plan revision base is stale")
+    original_graph = UnifiedTaskPlanMixin.plan_from_snapshot(snapshot)
+    graph = validate_and_apply_revision(original_graph, revision, previous)
+    _validate_replacement_effects(previous, revision)
+    freeze_revision_execution_contracts(previous, graph)
+    run = copy.deepcopy(previous)
+    state = copy.deepcopy(previous.metadata.get("plan_revision") or {})
+    old_steps = {step.node_id: step for step in previous.steps}
+    replaced = set(revision.replacements)
+    superseded = set(state.get("superseded_step_ids") or [])
+    superseded.update(old_steps[node_id].step_id for node_id in replaced)
+    operations = dict(state.get("business_operation_step_ids") or {})
+    active = {node.node_id: node for node in graph.nodes}
+    for step in run.steps:
+        if step.step_id in superseded:
+            step.status = "skipped"
+        elif step.node_id in active:
+            node = active[step.node_id]
+            step.depends_on = list(node.depends_on or [])
+            step.params = copy.deepcopy(node.params or {})
+            step.risk, step.idempotent = node.risk, node.idempotent
+            if (
+                step.status == "skipped"
+                and not any(call.step_id == step.step_id for call in previous.tool_calls)
+                and any(
+                    event.event_type == "step.dependency_blocked"
+                    and event.data.get("node_id") == step.node_id
+                    for event in previous.events
+                )
+            ):
+                step.status, step.error = "pending", ""
+    for node in graph.nodes:
+        if node.node_id in old_steps:
+            continue
+        step = AgentOrchestrator._step_from_node(node)
+        step.risk, step.idempotent = node.risk, node.idempotent
+        step.step_id = "step_rev_" + canonical_hash([run.run_id, version + 1, node.node_id])[:32]
+        for old_id, replacement_ids in revision.replacements.items():
+            old = old_steps[old_id]
+            if node.node_id in replacement_ids and _operation(old) == _operation(step):
+                operations[step.step_id] = operations.get(old.step_id, old.step_id)
+                break
+        run.steps.append(step)
+    history = list(state.get("history") or [])
+    history.append(
+        {
+            "base_version": version,
+            "version": version + 1,
+            "proposal": revision.model_dump(mode="json"),
+            "plan": copy.deepcopy(snapshot),
+            "fingerprint": plan_fingerprint(graph),
+            "base_fingerprint": plan_fingerprint(original_graph),
+            "status": previous.status,
+            "error": previous.error,
+            "final_output": copy.deepcopy(previous.final_output),
+            "approval_receipt": copy.deepcopy(previous.metadata.get("approval_receipt")),
+            "dispatch": copy.deepcopy(previous.metadata.get("dispatch")),
+            "local_failure": copy.deepcopy(previous.metadata.get("local_failure")),
+        }
+    )
+    state.update(
+        version=version + 1,
+        history=history,
+        superseded_step_ids=sorted(superseded),
+        business_operation_step_ids=operations,
+    )
+    from app.application.agent_orchestrator.strategy_candidates import (
+        strategy_selection_for_revision,
+    )
+
+    selected = strategy_selection_for_revision(previous, revision)
+    if selected:
+        history[-1]["selected_strategy"] = copy.deepcopy(selected)
+    run.metadata["plan_revision"] = state
+    run.metadata["plan"] = UnifiedTaskPlanMixin._plan_snapshot(graph)
+    run.metadata["plan_sha256"] = canonical_hash(run.metadata["plan"])
+    for key in ("approval_receipt", "non_retryable", "local_failure"):
+        run.metadata.pop(key, None)
+    if "dispatch" in run.metadata:
+        run.metadata["dispatch"] = {"state": "queued"}
+    run.status, run.error, run.final_output = "queued", "", {}
+    run.add_event(
+        "plan.revision_committed",
+        "原任务计划已原子修订，等待原调度器继续",
+        {
+            "base_version": version,
+            "version": version + 1,
+            "superseded_step_ids": sorted(superseded),
+        },
+    )
+    if selection_id is not None:
+        bind_selected_activation(previous, run, revision, selection_id=selection_id)
+    return run
+
+
+def validate_revision_update(run: AgentRun, previous: AgentRun) -> None:
+    """Recompute graph and authority from the locked original, never trust a flag."""
+    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+    from app.application.agent_orchestrator.plan_revision import PlanRevision
+    from app.application.agent_orchestrator.redecomposition import (
+        validate_redecomposition_candidate,
+    )
+    from app.application.workflow.workflow_types import plan_from_dict
+
+    state = run.metadata.get("plan_revision") or {}
+    old_history = (previous.metadata.get("plan_revision") or {}).get("history") or []
+    history = state.get("history") or []
+    if (
+        revision_version(run) != revision_version(previous) + 1
+        or len(history) != len(old_history) + 1
+        or history[:-1] != old_history
+    ):
+        raise ValueError("plan history must append exactly one sequential revision")
+    revision = PlanRevision.model_validate(history[-1].get("proposal"))
+    attempts = (previous.metadata.get("plan_revision") or {}).get("attempts") or []
+    if not any(
+        row.get("base_version") == revision.base_version
+        and row.get("proposal_digest") == canonical_hash(revision.model_dump(mode="json"))
+        for row in attempts
+    ):
+        raise ValueError("plan revision requires its original durable attempt reservation")
+    expected = prepare_plan_revision(
+        previous,
+        revision,
+        selection_id=(previous.metadata.get("plan_selection") or {}).get("decision_id")
+        if (previous.metadata.get("plan_selection") or {}).get("plan_version")
+        == revision.base_version
+        else None,
+    )
+    graph = plan_from_dict(expected.metadata["plan"])
+    assert graph is not None
+    validate_redecomposition_candidate(
+        previous,
+        graph,
+        estimated_cost_units=revision.estimated_cost_units,
+        estimated_duration_ms=revision.estimated_duration_ms,
+    )
+    before, after = expected.to_dict(), run.to_dict()
+    for value in (before, after):
+        value.pop("events")
+        value.pop("updated_at")
+    if before != after:
+        raise ValueError("revision changed original authority, budget, evidence or active graph")
+    prior_events = {event.event_id: event.to_dict() for event in previous.events}
+    candidate_events = {event.event_id: event.to_dict() for event in run.events}
+    if any(candidate_events.get(key) != value for key, value in prior_events.items()):
+        raise ValueError("revision cannot remove or rewrite original events")
+
+
+def _verified_input_progress(run: AgentRun, previous: AgentRun) -> bool:
+    """Resolve frozen templates from already committed, verified predecessors."""
+    from app.application.agent_orchestrator.param_references import refuse_unresolved_step
+    from app.application.agent_orchestrator.result_verification import (
+        _accepted_report_valid,
+        latest_step_call,
+        verified_step_output,
+    )
+    from app.application.agent_orchestrator.run_models import active_plan_steps
+
+    expected = copy.deepcopy(previous.metadata.get("plan"))
+    actual = run.metadata.get("plan")
+    if not isinstance(expected, dict) or not isinstance(actual, dict):
+        return False
+    nodes = {node["node_id"]: node for node in actual.get("nodes") or []}
+    steps = {step.node_id: step for step in active_plan_steps(previous)}
+    updated = {step.node_id: step for step in active_plan_steps(run)}
+    outputs = {
+        step.node_id: verified_step_output(previous, step)
+        for step in steps.values()
+        if step.status == "completed"
+        and (call := latest_step_call(previous, step)) is not None
+        and call.status == "completed"
+        and _accepted_report_valid(previous, step, call)
+    }
+    for node in expected.get("nodes") or []:
+        target, source = nodes.get(node["node_id"]), steps.get(node["node_id"])
+        if target is None or source is None:
+            return False
+        if target.get("params") == node.get("params"):
+            continue
+        if source.status not in {"pending", "waiting_user"} or any(
+            call.step_id == source.step_id for call in previous.tool_calls
+        ):
+            return False
+        resolved = copy.deepcopy(source)
+        if refuse_unresolved_step(copy.deepcopy(previous), resolved, outputs):
+            return False
+        node["params"] = resolved.params
+        current_step = updated.get(node["node_id"])
+        if current_step is None or current_step.params != resolved.params:
+            return False
+    return expected == actual
+
+
+def _selection_record_valid(record: Any) -> bool:
+    from app.domain.task_lifecycle.plan_selection import selection_digest
+
+    if not isinstance(record, dict):
+        return False
+    history = record.get("history")
+    if (
+        record.get("schema") != "plan_selection.v1"
+        or record.get("phase") not in {"evaluating", "evaluated"}
+        or type(record.get("round")) is not int
+        or not 1 <= record["round"] <= 4
+        or not isinstance(history, list)
+        or len(history) != record["round"] - 1
+        or any(not isinstance(row, dict) for row in history)
+    ):
+        return False
+    return all(
+        row.get("round") == index + 1
+        and row.get("record_digest")
+        == selection_digest({key: value for key, value in row.items() if key != "record_digest"})
+        for index, row in enumerate(
+            [*({**row, "history": history[:index]} for index, row in enumerate(history)), record]
+        )
+    )
+
+
+def _validate_selection_transition(previous: AgentRun, before: Any, after: Any) -> None:
+    from app.domain.task_lifecycle.plan_selection import selection_digest
+
+    if not _selection_record_valid(after) or (
+        before is not None and not _selection_record_valid(before)
+    ):
+        raise ValueError("selection record or original history digest changed")
+    if after.get("activated_version") is not None or after.get("plan_version") != revision_version(
+        previous
+    ):
+        raise ValueError("selection activation requires original revision publication")
+    if (
+        after["candidate_set"]["context_digest"] != after["context_digest"]
+        or selection_digest(after["candidate_set"]) != after["candidate_set_digest"]
+    ):
+        raise ValueError("selection candidate set does not match its frozen context")
+    if after["phase"] == "evaluating":
+        history = (
+            [*before["history"], {key: value for key, value in before.items() if key != "history"}]
+            if before is not None
+            else []
+        )
+        if (
+            after["history"] != history
+            or after["round"] != (before["round"] + 1 if before is not None else 1)
+            or after.get("selected_candidate_id") is not None
+            or after.get("decision")
+            != {
+                "status": "UNKNOWN",
+                "reason": "evaluation_in_progress",
+                "selected_candidate_id": None,
+            }
+            or after.get("decision_id")
+            != selection_digest(
+                {
+                    "run_id": previous.run_id,
+                    "context_digest": after["context_digest"],
+                    "candidate_set_digest": after["candidate_set_digest"],
+                    "round": after["round"],
+                    "policy": after["policy"],
+                }
+            )
+        ):
+            raise ValueError("selection must reserve one next round with complete original history")
+        return
+    if (
+        before is None
+        or before["phase"] != "evaluating"
+        or any(
+            before.get(key) != after.get(key)
+            for key in (
+                "decision_id",
+                "round",
+                "context_digest",
+                "candidate_set_digest",
+                "candidate_set",
+                "plan_version",
+                "created_at",
+                "history",
+            )
+        )
+    ):
+        raise ValueError("selection may settle only its original pending round once")
+    dynamic = {"budget_units", "deadline_ms"}
+    if {key: value for key, value in after["policy"].items() if key not in dynamic} != {
+        key: value for key, value in before["policy"].items() if key not in dynamic
+    } or any(
+        type(after["policy"].get(key)) is not int
+        or not 0 <= after["policy"][key] <= before["policy"][key]
+        for key in dynamic
+    ):
+        raise ValueError("selection settlement cannot replace host policy or enlarge its budget")
+    decision, selected = after["decision"], after.get("selected_candidate_id")
+    if (
+        decision.get("status")
+        not in {"OPTIMAL", "FEASIBLE", "INFEASIBLE", "UNKNOWN", "MODEL_INVALID"}
+        or decision.get("selected_candidate_id") != selected
+    ):
+        raise ValueError("selection result does not match its recorded decision")
+    if (decision["status"] in {"OPTIMAL", "FEASIBLE"}) != bool(selected):
+        raise ValueError("unknown or rejected selection cannot record a winner")
+
+
+def _protect_selection_evidence(
+    run: AgentRun, previous: AgentRun, *, allow_cas: bool, allow_revision: bool
+) -> None:
+    """Retain same-version selection receipts; only their original CAS may advance them."""
+    key, kind = "plan_selection", "plan.candidates.evaluated"
+    before, after = previous.metadata.get(key), run.metadata.get(key)
+    old = {event.event_id: event for event in previous.events}
+    frozen = {identity: event for identity, event in old.items() if event.event_type == kind}
+    incoming = {event.event_id: event for event in run.events}
+    added = [
+        event for event in run.events if event.event_type == kind and event.event_id not in old
+    ]
+    if not allow_cas:
+        if (after is not None and before is None) or added:
+            raise ValueError("selection evidence requires the original snapshot CAS")
+        if before is not None:
+            run.metadata[key] = copy.deepcopy(before)
+        if frozen:
+            # The common event merge below retains all original events. Restore
+            # these first so an ordinary stale writer cannot replace their data.
+            incoming.update({identity: copy.deepcopy(event) for identity, event in frozen.items()})
+            run.events = list(incoming.values())
+        return
+    if any(
+        identity not in incoming or incoming[identity].to_dict() != event.to_dict()
+        for identity, event in frozen.items()
+    ):
+        raise ValueError("original selection events cannot be removed or rewritten")
+    if allow_revision or before == after:
+        if added:
+            raise ValueError("selection events must accompany a reserved or settled evaluation")
+        return  # The original SQL revision reconstruction validates activation exactly.
+    try:
+        _validate_selection_transition(previous, before, after)
+        summary = {
+            "decision_id": after["decision_id"],
+            "candidate_set_digest": after["candidate_set_digest"],
+            "status": after["decision"]["status"],
+            "selected_candidate_id": after.get("selected_candidate_id"),
+        }
+        if len(added) != 1 or any(
+            added[0].data.get(key) != value for key, value in summary.items()
+        ):
+            raise ValueError("selection evidence requires its original evaluation event")
+    except (KeyError, TypeError, AttributeError) as exc:
+        raise ValueError("invalid selection evidence transition") from exc
+
+
+def preserve_revision_evidence(
+    run: AgentRun,
+    previous: AgentRun,
+    *,
+    allow_revision: bool,
+    allow_cas: bool,
+) -> None:
+    """Reject uncommitted graph changes and retain late evidence behind the fence."""
+    from app.application.agent_orchestrator.strategy_candidates import protect_candidate_evidence
+
+    protect_candidate_evidence(run, previous, allow_cas=allow_cas)
+    _protect_selection_evidence(run, previous, allow_cas=allow_cas, allow_revision=allow_revision)
+    old_state = previous.metadata.get("plan_revision") or {}
+    state = run.metadata.get("plan_revision") or {}
+    old_version, version = revision_version(previous), revision_version(run)
+    if allow_revision:
+        validate_revision_update(run, previous)
+        return
+    if version > old_version:
+        raise ValueError("plan revision requires the original atomic publication CAS")
+    original_calls = {call.call_id for call in previous.tool_calls}
+    admitting_call = any(
+        call.status == "running" and call.call_id not in original_calls for call in run.tool_calls
+    )
+    if admitting_call and (old_state or state):
+        from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
+
+        if version < old_version:
+            # StepExecution saves its new call before invoking the executor. A
+            # stale save must abort admission, not silently discard the call and
+            # leave its detached Python reference free to execute old work.
+            raise WorkerLeaseLost("plan revision superseded this tool admission")
+        if (
+            previous.metadata.get("non_retryable")
+            and (previous.metadata.get("recovery") or {}).get("state")
+            == "manual_reconciliation_required"
+        ):
+            raise WorkerLeaseLost("original effects require reconciliation before tool admission")
+    if version < old_version:
+        from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+
+        calls = {call.call_id: call for call in previous.tool_calls}
+        incoming = list(run.tool_calls)
+        run.__dict__.update(copy.deepcopy(previous.__dict__))
+        for call in incoming:
+            original = calls.get(call.call_id)
+            if original is None or call.to_dict() == original.to_dict():
+                continue
+            immutable = (
+                "call_id",
+                "step_id",
+                "node_id",
+                "tool_id",
+                "action",
+                "params",
+                "started_at",
+            )
+            if any(getattr(call, key) != getattr(original, key) for key in immutable):
+                raise ValueError("late receipt does not match its originally issued call")
+            receipt_digest = canonical_hash(call.to_dict())
+            if any(
+                event.event_type == "plan.late_receipt_observed"
+                and event.data.get("receipt_digest") == receipt_digest
+                for event in run.events
+            ):
+                continue
+            # Keep conflicting terminal evidence as an observation, never overwrite
+            # the original receipt or reactivate a replaced node from its response.
+            run.add_event(
+                "plan.late_receipt_observed",
+                "旧计划迟到回执已保留，当前计划等待独立对账",
+                {
+                    "call_id": call.call_id,
+                    "source_version": version,
+                    "receipt_digest": receipt_digest,
+                    "receipt": call.to_dict(),
+                },
+            )
+            run.metadata["non_retryable"] = True
+            run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
+            if run.status not in {
+                "completed",
+                "succeeded",
+                "cancelled",
+                "rejected",
+                "failed",
+                "timed_out",
+            }:
+                run.status = "blocked"
+                run.error = "superseded plan receipt requires reconciliation"
+        return
+    if not (old_state or state):
+        return
+    for key in ("history", "superseded_step_ids", "business_operation_step_ids"):
+        if state.get(key, []) != old_state.get(key, []):
+            raise ValueError("active revision history and execution fence are immutable")
+    old_attempts, attempts = old_state.get("attempts") or [], state.get("attempts") or []
+    if attempts[: len(old_attempts)] != old_attempts:
+        if allow_cas:
+            raise ValueError("original revision attempts cannot be removed or edited")
+        state["attempts"] = copy.deepcopy(old_attempts)
+    elif attempts != old_attempts and not allow_cas:
+        raise ValueError("re-decomposition attempts require the original snapshot CAS")
+    if old_state.get("limits") is not None and state.get("limits") != old_state["limits"]:
+        if allow_cas:
+            raise ValueError("original revision limits cannot change")
+        state["limits"] = copy.deepcopy(old_state["limits"])
+    if run.metadata.get("plan") != previous.metadata.get("plan"):
+        if not _verified_input_progress(run, previous):
+            raise ValueError(
+                "active plan can only change in an atomic revision or verified input resolution"
+            )
+        from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+
+        run.metadata["plan_sha256"] = canonical_hash(run.metadata["plan"])
+    run.metadata["plan_revision"] = state
+    superseded = set(old_state.get("superseded_step_ids") or [])
+    previous_steps = {step.step_id: step for step in previous.steps}
+    for step in run.steps:
+        if step.step_id in superseded:
+            step.__dict__.update(copy.deepcopy(previous_steps[step.step_id].__dict__))
+
+
+def validate_revision_parent(
+    previous: AgentRun, parent: AgentRun | None, parent_previous: AgentRun | None
+) -> None:
+    import math
+    import time
+
+    from app.application.agent_orchestrator.budget import budget_exceeded_payload
+    from app.application.agent_runtime.verification_budget import verification_reserve
+    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
+
+    if (parent is None) != (parent_previous is None):
+        raise ValueError("parent candidate and original snapshot must be supplied together")
+    parent_id = (previous.metadata.get("runtime_context") or {}).get("parent_run_id")
+    if parent_id and parent is None:
+        raise ValueError("delegated revision requires its original parent budget CAS")
+    if parent is None or parent_previous is None:
+        return
+    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
+
+    if (
+        (previous.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
+        or parent.run_id != parent_previous.run_id
+        or previous.user_id != parent_previous.user_id
+        or tenant_id_of_run(previous) != tenant_id_of_run(parent_previous)
+        or mod_id_of_run(previous) != mod_id_of_run(parent_previous)
+    ):
+        raise ValueError("plan revision parent does not match the original owned task")
+    metadata = parent_previous.metadata.get("xiaox_runtime") or {}
+    if (
+        parent_previous.status != "running"
+        or parent_previous.metadata.get("runtime_type") != "xiaox"
+        or metadata.get("active_phase") == "verification"
+        or metadata.get("waiting_input")
+        or model_unsettled(metadata)
+    ):
+        raise ValueError("original native decision owner is not active and settled")
+    deadline = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
+    if deadline is not None and (
+        type(deadline) not in (int, float) or not math.isfinite(deadline) or time.time() >= deadline
+    ):
+        raise ValueError("original native decision deadline has expired")
+    calls = metadata.get("calls") or {}
+    target = (previous.metadata.get("task_context") or {}).get("task_id")
+    original_calls = [
+        call
+        for call in calls.values()
+        if call.get("child_task_id") == target and call.get("child_run_id") == previous.run_id
+    ]
+    if not target or not original_calls:
+        raise ValueError("parent has no originally delegated call for this child")
+    candidate_calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
+    if set(candidate_calls) != set(calls) or any(
+        not isinstance(row, dict) for row in candidate_calls.values()
+    ):
+        raise ValueError("revision cannot add or remove parent calls")
+    changed = [candidate_calls[key] for key, call in calls.items() if call in original_calls]
+    reservation = changed[0].get("reservation_units")
+    if type(reservation) is not int or reservation < 0:
+        raise ValueError("revision reservation is invalid")
+    remaining_child = previous.metadata.get("ai_cost_budget_remaining_units")
+    if remaining_child is not None and (
+        type(remaining_child) is not int or reservation != remaining_child
+    ):
+        raise ValueError("revision cannot increase the original child cost envelope")
+    if budget_exceeded_payload(previous, additional_cost_units=reservation, scope="plan_revision"):
+        raise ValueError("revision exceeds the original child budget")
+    old_reserved = parent_previous.metadata.get("reserved_cost_units", 0)
+    already = original_calls[0].get("reservation_units", 0)
+    if type(old_reserved) is not int or type(already) is not int or min(old_reserved, already) < 0:
+        raise ValueError("original parent reservation is invalid")
+    total = max(old_reserved - already, 0) + reservation
+    _calls, review_cost = verification_reserve(metadata)
+    if budget_exceeded_payload(
+        parent_previous, additional_cost_units=total + review_cost, scope="plan_revision"
+    ):
+        raise ValueError("revision exceeds the original parent budget")
+    expected = copy.deepcopy(parent_previous)
+    for key, call in calls.items():
+        if call in original_calls:
+            expected.metadata["xiaox_runtime"]["calls"][key].update(
+                state="queued", reservation_units=reservation, reservation_state="held"
+            )
+    expected.metadata["reserved_cost_units"] = total
+    actual, unchanged = parent.to_dict(), expected.to_dict()
+    actual.pop("updated_at")
+    unchanged.pop("updated_at")
+    if actual != unchanged:
+        raise ValueError("parent revision may only reserve the original delegated call budget")
+
+
+class RevisionConflict(LegacyTransitionError):
+    """Rollback the complete publication when either original snapshot changed."""
+
+
+__all__ = [
+    "prepare_plan_revision",
+    "preserve_revision_evidence",
+    "revision_version",
+    "validate_revision_parent",
+    "validate_revision_update",
+]
+
+
+def bind_selected_activation(
+    previous: Any, candidate: Any, revision: PlanRevision, *, selection_id: str
+) -> None:
+    """Deterministic enrichment used by prepare *and* SQL reconstruction checks."""
+    from app.domain.task_lifecycle.plan_selection import selection_digest
+
+    record = previous.metadata.get("plan_selection") or {}
+    if (
+        not record
+        or record.get("plan_version") != revision.base_version
+        or record.get("decision_id") != selection_id
+    ):
+        raise ValueError("selected revision identity changed")
+    if record.get("record_digest") != selection_digest(
+        {key: value for key, value in record.items() if key != "record_digest"}
+    ) or record.get("selected_revision_digest") != selection_digest(
+        revision.model_dump(mode="json")
+    ):
+        raise ValueError("revision does not match frozen selected candidate")
+    current = copy.deepcopy(record)
+    current.update(activated_version=revision.base_version + 1)
+    # Reconstruction has no wall clock. The original revision event and SQL
+    # commit own activation time; an evaluation timestamp is not that time.
+    current["activated_at"] = None
+    current["activation_event"] = "plan.revision_committed"
+    current.pop("record_digest", None)
+    current["record_digest"] = selection_digest(current)
+    candidate.metadata["plan_selection"] = current
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,451 @@
+def prepare_plan_revision(previous: AgentRun, revision: PlanRevision) -> AgentRun:
+    """Build an immutable-evidence candidate; publication still requires CAS."""
+    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
+    from app.application.agent_orchestrator.plan_revision import (
+        PlanRevisionError,
+        plan_fingerprint,
+        validate_and_apply_revision,
+    )
+    from app.application.agent_orchestrator.plan_revision_execution import (
+        freeze_revision_execution_contracts,
+    )
+    from app.application.agent_orchestrator.result_verification import verification_blocked
+    from app.application.agent_orchestrator.task_plan import UnifiedTaskPlanMixin
+
+    if previous.status not in {"failed", "timed_out", "blocked"}:
+        raise PlanRevisionError(
+            "revision_run_inactive", "plan revision requires a stopped failed original run"
+        )
+    if (
+        (previous.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
+        or previous.metadata.get("stream_interruption")
+        or (
+            (previous.metadata.get("non_retryable") or verification_blocked(previous))
+            and not _safe_no_effect_failure(previous)
+        )
+        or any(step.status in {"running", "retrying"} for step in previous.steps)
+        or any(call.status == "running" for call in previous.tool_calls)
+    ):
+        raise PlanRevisionError(
+            "reconciliation_required",
+            "in-flight or unknown original effects require reconciliation",
+        )
+    snapshot = previous.metadata.get("plan")
+    if not isinstance(snapshot, dict):
+        raise ValueError("original durable plan is missing")
+    version = revision_version(previous)
+    if revision.base_version != version:
+        raise ValueError("plan revision base is stale")
+    original_graph = UnifiedTaskPlanMixin.plan_from_snapshot(snapshot)
+    graph = validate_and_apply_revision(original_graph, revision, previous)
+    _validate_replacement_effects(previous, revision)
+    freeze_revision_execution_contracts(previous, graph)
+    run = copy.deepcopy(previous)
+    state = copy.deepcopy(previous.metadata.get("plan_revision") or {})
+    old_steps = {step.node_id: step for step in previous.steps}
+    replaced = set(revision.replacements)
+    superseded = set(state.get("superseded_step_ids") or [])
+    superseded.update(old_steps[node_id].step_id for node_id in replaced)
+    operations = dict(state.get("business_operation_step_ids") or {})
+    active = {node.node_id: node for node in graph.nodes}
+    for step in run.steps:
+        if step.step_id in superseded:
+            step.status = "skipped"
+        elif step.node_id in active:
+            node = active[step.node_id]
+            step.depends_on = list(node.depends_on or [])
+            step.params = copy.deepcopy(node.params or {})
+            step.risk, step.idempotent = node.risk, node.idempotent
+            if (
+                step.status == "skipped"
+                and not any(call.step_id == step.step_id for call in previous.tool_calls)
+                and any(
+                    event.event_type == "step.dependency_blocked"
+                    and event.data.get("node_id") == step.node_id
+                    for event in previous.events
+                )
+            ):
+                step.status, step.error = "pending", ""
+    for node in graph.nodes:
+        if node.node_id in old_steps:
+            continue
+        step = AgentOrchestrator._step_from_node(node)
+        step.risk, step.idempotent = node.risk, node.idempotent
+        step.step_id = "step_rev_" + canonical_hash([run.run_id, version + 1, node.node_id])[:32]
+        for old_id, replacement_ids in revision.replacements.items():
+            old = old_steps[old_id]
+            if node.node_id in replacement_ids and _operation(old) == _operation(step):
+                operations[step.step_id] = operations.get(old.step_id, old.step_id)
+                break
+        run.steps.append(step)
+    history = list(state.get("history") or [])
+    history.append(
+        {
+            "base_version": version,
+            "version": version + 1,
+            "proposal": revision.model_dump(mode="json"),
+            "plan": copy.deepcopy(snapshot),
+            "fingerprint": plan_fingerprint(graph),
+            "base_fingerprint": plan_fingerprint(original_graph),
+            "status": previous.status,
+            "error": previous.error,
+            "final_output": copy.deepcopy(previous.final_output),
+            "approval_receipt": copy.deepcopy(previous.metadata.get("approval_receipt")),
+            "dispatch": copy.deepcopy(previous.metadata.get("dispatch")),
+            "local_failure": copy.deepcopy(previous.metadata.get("local_failure")),
+        }
+    )
+    state.update(
+        version=version + 1,
+        history=history,
+        superseded_step_ids=sorted(superseded),
+        business_operation_step_ids=operations,
+    )
+    from app.application.agent_orchestrator.strategy_candidates import (
+        strategy_selection_for_revision,
+    )
+
+    selected = strategy_selection_for_revision(previous, revision)
+    if selected:
+        history[-1]["selected_strategy"] = copy.deepcopy(selected)
+    run.metadata["plan_revision"] = state
+    run.metadata["plan"] = UnifiedTaskPlanMixin._plan_snapshot(graph)
+    run.metadata["plan_sha256"] = canonical_hash(run.metadata["plan"])
+    for key in ("approval_receipt", "non_retryable", "local_failure"):
+        run.metadata.pop(key, None)
+    if "dispatch" in run.metadata:
+        run.metadata["dispatch"] = {"state": "queued"}
+    run.status, run.error, run.final_output = "queued", "", {}
+    run.add_event(
+        "plan.revision_committed",
+        "原任务计划已原子修订，等待原调度器继续",
+        {
+            "base_version": version,
+            "version": version + 1,
+            "superseded_step_ids": sorted(superseded),
+        },
+    )
+    return run
+
+
+def validate_revision_update(run: AgentRun, previous: AgentRun) -> None:
+    """Recompute graph and authority from the locked original, never trust a flag."""
+    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+    from app.application.agent_orchestrator.plan_revision import PlanRevision
+    from app.application.agent_orchestrator.redecomposition import (
+        validate_redecomposition_candidate,
+    )
+    from app.application.workflow.workflow_types import plan_from_dict
+
+    state = run.metadata.get("plan_revision") or {}
+    old_history = (previous.metadata.get("plan_revision") or {}).get("history") or []
+    history = state.get("history") or []
+    if (
+        revision_version(run) != revision_version(previous) + 1
+        or len(history) != len(old_history) + 1
+        or history[:-1] != old_history
+    ):
+        raise ValueError("plan history must append exactly one sequential revision")
+    revision = PlanRevision.model_validate(history[-1].get("proposal"))
+    attempts = (previous.metadata.get("plan_revision") or {}).get("attempts") or []
+    if not any(
+        row.get("base_version") == revision.base_version
+        and row.get("proposal_digest") == canonical_hash(revision.model_dump(mode="json"))
+        for row in attempts
+    ):
+        raise ValueError("plan revision requires its original durable attempt reservation")
+    expected = prepare_plan_revision(previous, revision)
+    graph = plan_from_dict(expected.metadata["plan"])
+    assert graph is not None
+    validate_redecomposition_candidate(
+        previous,
+        graph,
+        estimated_cost_units=revision.estimated_cost_units,
+        estimated_duration_ms=revision.estimated_duration_ms,
+    )
+    before, after = expected.to_dict(), run.to_dict()
+    for value in (before, after):
+        value.pop("events")
+        value.pop("updated_at")
+    if before != after:
+        raise ValueError("revision changed original authority, budget, evidence or active graph")
+    prior_events = {event.event_id: event.to_dict() for event in previous.events}
+    candidate_events = {event.event_id: event.to_dict() for event in run.events}
+    if any(candidate_events.get(key) != value for key, value in prior_events.items()):
+        raise ValueError("revision cannot remove or rewrite original events")
+
+
+def _verified_input_progress(run: AgentRun, previous: AgentRun) -> bool:
+    """Resolve frozen templates from already committed, verified predecessors."""
+    from app.application.agent_orchestrator.param_references import refuse_unresolved_step
+    from app.application.agent_orchestrator.result_verification import (
+        _accepted_report_valid,
+        latest_step_call,
+        verified_step_output,
+    )
+    from app.application.agent_orchestrator.run_models import active_plan_steps
+
+    expected = copy.deepcopy(previous.metadata.get("plan"))
+    actual = run.metadata.get("plan")
+    if not isinstance(expected, dict) or not isinstance(actual, dict):
+        return False
+    nodes = {node["node_id"]: node for node in actual.get("nodes") or []}
+    steps = {step.node_id: step for step in active_plan_steps(previous)}
+    updated = {step.node_id: step for step in active_plan_steps(run)}
+    outputs = {
+        step.node_id: verified_step_output(previous, step)
+        for step in steps.values()
+        if step.status == "completed"
+        and (call := latest_step_call(previous, step)) is not None
+        and call.status == "completed"
+        and _accepted_report_valid(previous, step, call)
+    }
+    for node in expected.get("nodes") or []:
+        target, source = nodes.get(node["node_id"]), steps.get(node["node_id"])
+        if target is None or source is None:
+            return False
+        if target.get("params") == node.get("params"):
+            continue
+        if source.status not in {"pending", "waiting_user"} or any(
+            call.step_id == source.step_id for call in previous.tool_calls
+        ):
+            return False
+        resolved = copy.deepcopy(source)
+        if refuse_unresolved_step(copy.deepcopy(previous), resolved, outputs):
+            return False
+        node["params"] = resolved.params
+        current_step = updated.get(node["node_id"])
+        if current_step is None or current_step.params != resolved.params:
+            return False
+    return expected == actual
+
+
+def preserve_revision_evidence(
+    run: AgentRun,
+    previous: AgentRun,
+    *,
+    allow_revision: bool,
+    allow_cas: bool,
+) -> None:
+    """Reject uncommitted graph changes and retain late evidence behind the fence."""
+    from app.application.agent_orchestrator.strategy_candidates import protect_candidate_evidence
+
+    protect_candidate_evidence(run, previous, allow_cas=allow_cas)
+    old_state = previous.metadata.get("plan_revision") or {}
+    state = run.metadata.get("plan_revision") or {}
+    old_version, version = revision_version(previous), revision_version(run)
+    if allow_revision:
+        validate_revision_update(run, previous)
+        return
+    if version > old_version:
+        raise ValueError("plan revision requires the original atomic publication CAS")
+    original_calls = {call.call_id for call in previous.tool_calls}
+    admitting_call = any(
+        call.status == "running" and call.call_id not in original_calls for call in run.tool_calls
+    )
+    if admitting_call and (old_state or state):
+        from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
+
+        if version < old_version:
+            # StepExecution saves its new call before invoking the executor. A
+            # stale save must abort admission, not silently discard the call and
+            # leave its detached Python reference free to execute old work.
+            raise WorkerLeaseLost("plan revision superseded this tool admission")
+        if (
+            previous.metadata.get("non_retryable")
+            and (previous.metadata.get("recovery") or {}).get("state")
+            == "manual_reconciliation_required"
+        ):
+            raise WorkerLeaseLost("original effects require reconciliation before tool admission")
+    if version < old_version:
+        from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+
+        calls = {call.call_id: call for call in previous.tool_calls}
+        incoming = list(run.tool_calls)
+        run.__dict__.update(copy.deepcopy(previous.__dict__))
+        for call in incoming:
+            original = calls.get(call.call_id)
+            if original is None or call.to_dict() == original.to_dict():
+                continue
+            immutable = (
+                "call_id",
+                "step_id",
+                "node_id",
+                "tool_id",
+                "action",
+                "params",
+                "started_at",
+            )
+            if any(getattr(call, key) != getattr(original, key) for key in immutable):
+                raise ValueError("late receipt does not match its originally issued call")
+            receipt_digest = canonical_hash(call.to_dict())
+            if any(
+                event.event_type == "plan.late_receipt_observed"
+                and event.data.get("receipt_digest") == receipt_digest
+                for event in run.events
+            ):
+                continue
+            # Keep conflicting terminal evidence as an observation, never overwrite
+            # the original receipt or reactivate a replaced node from its response.
+            run.add_event(
+                "plan.late_receipt_observed",
+                "旧计划迟到回执已保留，当前计划等待独立对账",
+                {
+                    "call_id": call.call_id,
+                    "source_version": version,
+                    "receipt_digest": receipt_digest,
+                    "receipt": call.to_dict(),
+                },
+            )
+            run.metadata["non_retryable"] = True
+            run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
+            if run.status not in {
+                "completed",
+                "succeeded",
+                "cancelled",
+                "rejected",
+                "failed",
+                "timed_out",
+            }:
+                run.status = "blocked"
+                run.error = "superseded plan receipt requires reconciliation"
+        return
+    if not (old_state or state):
+        return
+    for key in ("history", "superseded_step_ids", "business_operation_step_ids"):
+        if state.get(key, []) != old_state.get(key, []):
+            raise ValueError("active revision history and execution fence are immutable")
+    old_attempts, attempts = old_state.get("attempts") or [], state.get("attempts") or []
+    if attempts[: len(old_attempts)] != old_attempts:
+        if allow_cas:
+            raise ValueError("original revision attempts cannot be removed or edited")
+        state["attempts"] = copy.deepcopy(old_attempts)
+    elif attempts != old_attempts and not allow_cas:
+        raise ValueError("re-decomposition attempts require the original snapshot CAS")
+    if old_state.get("limits") is not None and state.get("limits") != old_state["limits"]:
+        if allow_cas:
+            raise ValueError("original revision limits cannot change")
+        state["limits"] = copy.deepcopy(old_state["limits"])
+    if run.metadata.get("plan") != previous.metadata.get("plan"):
+        if not _verified_input_progress(run, previous):
+            raise ValueError(
+                "active plan can only change in an atomic revision or verified input resolution"
+            )
+        from app.application.agent_orchestrator.business_action_ledger import canonical_hash
+
+        run.metadata["plan_sha256"] = canonical_hash(run.metadata["plan"])
+    run.metadata["plan_revision"] = state
+    superseded = set(old_state.get("superseded_step_ids") or [])
+    previous_steps = {step.step_id: step for step in previous.steps}
+    for step in run.steps:
+        if step.step_id in superseded:
+            step.__dict__.update(copy.deepcopy(previous_steps[step.step_id].__dict__))
+
+
+def validate_revision_parent(
+    previous: AgentRun, parent: AgentRun | None, parent_previous: AgentRun | None
+) -> None:
+    import math
+    import time
+
+    from app.application.agent_orchestrator.budget import budget_exceeded_payload
+    from app.application.agent_runtime.verification_budget import verification_reserve
+    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
+
+    if (parent is None) != (parent_previous is None):
+        raise ValueError("parent candidate and original snapshot must be supplied together")
+    parent_id = (previous.metadata.get("runtime_context") or {}).get("parent_run_id")
+    if parent_id and parent is None:
+        raise ValueError("delegated revision requires its original parent budget CAS")
+    if parent is None or parent_previous is None:
+        return
+    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
+
+    if (
+        (previous.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
+        or parent.run_id != parent_previous.run_id
+        or previous.user_id != parent_previous.user_id
+        or tenant_id_of_run(previous) != tenant_id_of_run(parent_previous)
+        or mod_id_of_run(previous) != mod_id_of_run(parent_previous)
+    ):
+        raise ValueError("plan revision parent does not match the original owned task")
+    metadata = parent_previous.metadata.get("xiaox_runtime") or {}
+    if (
+        parent_previous.status != "running"
+        or parent_previous.metadata.get("runtime_type") != "xiaox"
+        or metadata.get("active_phase") == "verification"
+        or metadata.get("waiting_input")
+        or model_unsettled(metadata)
+    ):
+        raise ValueError("original native decision owner is not active and settled")
+    from app.application.agent_orchestrator.budget import runtime_time_remaining
+
+    deadline = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
+    if metadata.get("active_budget"):
+        if runtime_time_remaining(parent_previous, metadata) <= 0:
+            raise ValueError("original native activity budget has expired")
+    elif deadline is not None and (
+        type(deadline) not in (int, float) or not math.isfinite(deadline) or time.time() >= deadline
+    ):
+        raise ValueError("original native decision deadline has expired")
+    calls = metadata.get("calls") or {}
+    target = (previous.metadata.get("task_context") or {}).get("task_id")
+    original_calls = [
+        call
+        for call in calls.values()
+        if call.get("child_task_id") == target and call.get("child_run_id") == previous.run_id
+    ]
+    if not target or not original_calls:
+        raise ValueError("parent has no originally delegated call for this child")
+    candidate_calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
+    if set(candidate_calls) != set(calls) or any(
+        not isinstance(row, dict) for row in candidate_calls.values()
+    ):
+        raise ValueError("revision cannot add or remove parent calls")
+    changed = [candidate_calls[key] for key, call in calls.items() if call in original_calls]
+    reservation = changed[0].get("reservation_units")
+    if type(reservation) is not int or reservation < 0:
+        raise ValueError("revision reservation is invalid")
+    remaining_child = previous.metadata.get("ai_cost_budget_remaining_units")
+    if remaining_child is not None and (
+        type(remaining_child) is not int or reservation != remaining_child
+    ):
+        raise ValueError("revision cannot increase the original child cost envelope")
+    if budget_exceeded_payload(previous, additional_cost_units=reservation, scope="plan_revision"):
+        raise ValueError("revision exceeds the original child budget")
+    old_reserved = parent_previous.metadata.get("reserved_cost_units", 0)
+    already = original_calls[0].get("reservation_units", 0)
+    if type(old_reserved) is not int or type(already) is not int or min(old_reserved, already) < 0:
+        raise ValueError("original parent reservation is invalid")
+    total = max(old_reserved - already, 0) + reservation
+    _calls, review_cost = verification_reserve(metadata)
+    if budget_exceeded_payload(
+        parent_previous, additional_cost_units=total + review_cost, scope="plan_revision"
+    ):
+        raise ValueError("revision exceeds the original parent budget")
+    expected = copy.deepcopy(parent_previous)
+    for key, call in calls.items():
+        if call in original_calls:
+            expected.metadata["xiaox_runtime"]["calls"][key].update(
+                state="queued", reservation_units=reservation, reservation_state="held"
+            )
+    expected.metadata["reserved_cost_units"] = total
+    actual, unchanged = parent.to_dict(), expected.to_dict()
+    actual.pop("updated_at")
+    unchanged.pop("updated_at")
+    if actual != unchanged:
+        raise ValueError("parent revision may only reserve the original delegated call budget")
+
+
+class RevisionConflict(LegacyTransitionError):
+    """Rollback the complete publication when either original snapshot changed."""
+
+
+__all__ = [
+    "prepare_plan_revision",
+    "preserve_revision_evidence",
+    "revision_version",
+    "validate_revision_parent",
+    "validate_revision_update",
+]
```

