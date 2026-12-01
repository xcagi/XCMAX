# FHD__app__infrastructure__xiaox__plan_revisions.py hunk 1

- start_line: 55
- symbol: `def recovery_context(bridge: Any, binding: Any, call_id: str) -> dict[str, Any]:`
- ours/base/theirs lines: 283/0/278

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,283 @@
+    from app.infrastructure.xiaox.plan_selection import selection_context
+    from app.infrastructure.xiaox.receipts import _safe_output
+
+    return {
+        "success": True,
+        "call_id": call_id,
+        "parent_run_id": binding.run_id,
+        "original_goal": copy.deepcopy(binding.run.metadata.get("runtime_goal_contract") or {}),
+        "recovery": _safe_output(build_redecomposition_context(child)),
+        "revision_schema": PlanRevision.model_json_schema(),
+        "submission_tool": "revise_task_plan",
+        "selection": selection_context(bridge, binding, call_id),
+        "capability_tools": ["capability_search", "capability_describe"],
+        "strategies": strategy_context(bridge, binding, child),
+    }
+
+
+def strategy_context(bridge: Any, binding: Any, child: Any) -> dict[str, Any]:
+    from app.infrastructure.xiaox.strategy_proposals import candidate_context
+
+    return candidate_context(bridge, binding, child)
+
+
+def preflight_revision(
+    bridge: Any,
+    binding: Any,
+    child: Any,
+    revision: PlanRevision,
+    digests: Any,
+    *,
+    selection_id: str | None = None,
+) -> tuple[Any, Any, int, dict[str, Any]]:
+    """Inspect a detached graph through the same gates used for activation.
+
+    No call is claimed, no approval is granted and no business tool is invoked.
+    Concrete inputs and business readback remain the existing executor's duty.
+    """
+    from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY, deny_reason
+
+    candidate = prepare_plan_revision(child, revision, selection_id=selection_id)
+    graph = plan_from_dict(candidate.metadata["plan"])
+    assert graph is not None
+    if not isinstance(digests, dict) or set(digests) != {node.node_id for node in revision.nodes}:
+        raise XiaoxBindingError("schema_changed", "替代节点必须逐项绑定当前能力契约摘要")
+    cost, specs = 0, {}
+    for node in revision.nodes:
+        parameters = bridge.action_parameters(
+            {"tool_id": node.tool_id, "action": node.action, "params": node.params}
+        )
+        spec = bridge.authorized_action_spec(
+            binding, {"tool_id": node.tool_id, "action": node.action, "params": parameters}
+        )
+        bridge._check_schema(spec, {"schema_digest": digests[node.node_id]})
+        bridge._check_gate(binding, spec, parameters)
+        validation = validate_tool_call(
+            node.tool_id,
+            node.action,
+            parameters,
+            allow_references_from=set(node.depends_on),
+            resolved_spec=spec,
+        )
+        if not validation.ok:
+            raise XiaoxBindingError("revision_params_invalid", validation.message)
+        if node.risk != spec.risk or node.idempotent != spec.idempotent:
+            raise XiaoxBindingError(
+                "revision_policy_mismatch", "替代任务风险和幂等属性必须使用宿主契约"
+            )
+        if revision.contracts[node.node_id].output_schema != spec.output_schema:
+            raise XiaoxBindingError(
+                "revision_output_mismatch", "替代任务输出合同必须来自宿主能力目录"
+            )
+        # Model planning and a reply-only turn never mint new write authority.
+        if deny_reason(
+            binding.context.get(CONTEXT_KEY),
+            spec.tool_id,
+            spec.action,
+            parameters,
+            lookup_spec=lambda _tool, _action: spec,
+        ):
+            raise XiaoxBindingError("execution_mode_plan_blocked", "方案模式不能激活业务写入")
+        safe_read = spec.is_read_only_call(parameters)
+        if not safe_read and binding.run.metadata.get("runtime_completion_mode") == "reply":
+            raise XiaoxBindingError("goal_mismatch", "回复任务不能申请业务写入")
+        if binding.context.get("execution_autonomy_level") in {1, 2} and not safe_read:
+            raise XiaoxBindingError(
+                "autonomy_level_denied", "当前自治等级不允许自动扩展业务写入计划"
+            )
+        if spec.tool_id == "aiopen" and not safe_read:
+            from app.application.aiopen.agent_bridge import inline_verification
+
+            if not inline_verification(parameters):
+                raise XiaoxBindingError("verification_required", "屏幕写入需要同会话核验后置条件")
+        if (spec.tool_id, spec.action) == ("employee", "execute"):
+            from app.application.agent_orchestrator.param_references import unresolved_placeholders
+
+            if any(
+                unresolved_placeholders(parameters.get(key))
+                for key in ("employee_id", "pack_id", "tool_name", "id")
+            ):
+                raise XiaoxBindingError(
+                    "revision_employee_identity_required", "替代员工身份必须明确以复核当前授权"
+                )
+        cost += int(spec.cost_units or 0)
+        specs[node.node_id] = spec
+    validate_redecomposition_candidate(
+        child,
+        graph,
+        estimated_cost_units=max(cost, revision.estimated_cost_units),
+        estimated_duration_ms=revision.estimated_duration_ms,
+    )
+    if bridge.orchestrator._preflight_resume_plan(
+        candidate, child.metadata.get("runtime_context") or {}
+    ):
+        raise XiaoxBindingError("revision_preflight_failed", "替代图未通过权限、参数与依赖复核")
+    return candidate, graph, cost, specs
+
+
+def _parent_reservation(
+    binding: Any, call_id: str, child: Any, cost: int, *, duration_ms: int = 0
+) -> Any:
+    """Reopen only the original call's remaining envelope in its original ledger."""
+    from app.application.agent_runtime.verification_budget import verification_reserve
+    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
+
+    metadata = binding.metadata
+    if metadata.get("active_phase") == "verification" or metadata.get("waiting_input"):
+        raise XiaoxBindingError("waiting_user", "原任务当前不能修改执行计划")
+    if model_unsettled(metadata):
+        raise XiaoxBindingError("reconciliation_required", "原模型请求或费用尚待核对")
+    deadline = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
+    if deadline is not None and time.time() >= float(deadline):
+        raise XiaoxBindingError("runtime_budget_exhausted", "原任务执行时限已耗尽")
+    if deadline is not None and duration_ms > max(float(deadline) - time.time(), 0) * 1000:
+        raise XiaoxBindingError("runtime_budget_exhausted", "候选预计用时超过原任务剩余时限")
+    calls = metadata.get("calls") or {}
+    current = calls[call_id]
+    target_id = current["child_task_id"]
+    if any(
+        row.get("child_task_id") != target_id
+        and (
+            row.get("state") not in {"completed", "failed", "cancelled", "rejected", "blocked"}
+            or (row.get("receipt") or {}).get("pending_approval")
+        )
+        for row in calls.values()
+    ):
+        raise XiaoxBindingError("call_in_progress", "原任务其它业务效果仍在执行或等待审批")
+    reserved = int(binding.run.metadata.get("reserved_cost_units") or 0)
+    already = int(current.get("reservation_units") or 0)
+    _calls, review_cost = verification_reserve(metadata)
+    remaining_child = child.metadata.get("ai_cost_budget_remaining_units")
+    if remaining_child is None:
+        remaining_child = cost
+    reservation = max(int(remaining_child), cost)
+    if budget_exceeded_payload(
+        binding.run,
+        additional_cost_units=max(reserved - already, 0) + reservation + review_cost,
+        scope="plan_revision",
+    ):
+        raise XiaoxBindingError("budget_exceeded", "原父任务剩余预算不足，未切换计划")
+    parent = copy.deepcopy(binding.run)
+    parent_meta = parent.metadata["xiaox_runtime"]
+    for row in parent_meta["calls"].values():
+        if row.get("child_task_id") == target_id:
+            row.update(state="queued", reservation_units=reservation, reservation_state="held")
+    parent.metadata["reserved_cost_units"] = max(reserved - already, 0) + reservation
+    return parent
+
+
+def submit_revision(bridge: Any, binding: Any, args: dict[str, Any]) -> dict[str, Any]:
+    """Validate, atomically publish, then notify the original AgentTaskDispatcher."""
+    call_id = str(args.get("call_id") or "")
+    binding, _call, child = bound_revision_child(bridge, binding, call_id)
+    from app.infrastructure.xiaox.plan_selection import (
+        recheck_selection_publication,
+        resolve_selected_revision,
+    )
+
+    args = resolve_selected_revision(bridge, binding, child, _call, args)
+    proposal = args.get("revision")
+    try:
+        from app.infrastructure.xiaox.strategy_proposals import selection_evidence
+
+        revision = PlanRevision.model_validate(proposal)
+        proposal = revision.model_dump(mode="json")
+        state = child.metadata.get("plan_revision") or {}
+        # A lost ACK returns the same original task, never submits another version.
+        if revision.base_version < state.get("version", 0):
+            attempt = next(
+                (
+                    row
+                    for row in state.get("attempts", [])
+                    if row.get("attempt_id") == args.get("attempt_id")
+                ),
+                None,
+            )
+            if (
+                attempt
+                and attempt.get("proposal_digest") == canonical_digest(proposal)
+                and any(
+                    row.get("base_version") == revision.base_version
+                    and row.get("proposal") == revision.model_dump(mode="json")
+                    for row in state.get("history", [])
+                )
+            ):
+                committed = next(
+                    row
+                    for row in state.get("history", [])
+                    if row.get("base_version") == revision.base_version
+                )
+                selected = committed.get("selected_strategy")
+                if selected:
+                    saved_candidate = find_candidate(child, selected["candidate_id"])
+                    if (
+                        selected["candidate_id"] != args.get("strategy_candidate_id")
+                        or selected["attempt_id"] != args.get("attempt_id")
+                        or selected["selection_reason"]
+                        != str(args.get("selection_reason") or "").strip()
+                        or not saved_candidate
+                        or saved_candidate["proposal"]["schema_digests"]
+                        != args.get("schema_digests")
+                    ):
+                        raise XiaoxBindingError(
+                            "strategy_selection_mismatch", "重放不能更换已选策略或能力合同"
+                        )
+                return {
+                    "success": True,
+                    "revision_committed": True,
+                    "replayed": True,
+                    "plan_version": state["version"],
+                    "receipt": bridge._evidence(binding, call_id),
+                }
+            raise XiaoxBindingError("revision_conflict", "原计划版本已经变化")
+        attempt_id = args.get("attempt_id")
+        if not isinstance(attempt_id, str):
+            raise RedecompositionBlocked("revision_attempt_invalid", "计划修订尝试身份无效")
+        selected = selection_evidence(bridge, binding, child, args, proposal)
+        reserved = copy.deepcopy(child)
+        reserve_redecomposition_attempt(
+            reserved,
+            attempt_id=attempt_id,
+            expected_version=revision.base_version,
+            proposal=proposal,
+        )
+        if selected:
+            validate_strategy_selection(reserved, selected, revision=revision)
+            if not any(
+                event.event_type == "strategy.selected"
+                and validate_strategy_selection(reserved, event.data) == selected
+                for event in reserved.events
+            ):
+                reserved.add_event(
+                    "strategy.selected", "原决策线程选择已预审候选，待原子激活", selected
+                )
+            if strategy_selection_for_revision(reserved, revision) != selected:
+                raise XiaoxBindingError(
+                    "strategy_selection_mismatch", "原修订尝试不能借用另一候选的选择依据"
+                )
+        if not bridge.store.repository.save_if_unchanged(reserved, child):
+            raise XiaoxBindingError("revision_conflict", "原任务进展已变化，请重新读取证据")
+        child = bridge.store.repository.get(child.run_id)
+        candidate, _graph, cost, _specs = preflight_revision(
+            bridge,
+            binding,
+            child,
+            revision,
+            args.get("schema_digests"),
+            selection_id=args.get("selection_id"),
+        )
+        # Re-read after validation: revocation, consumed budget or another model
+        # action must win before the child and original reservation publish.
+        binding, _call, latest = bound_revision_child(bridge, binding, call_id)
+        if latest.to_dict() != child.to_dict():
+            raise XiaoxBindingError("revision_conflict", "原任务已有新的回执或进度")
+        if selected != selection_evidence(bridge, binding, child, args, proposal):
+            raise XiaoxBindingError("strategy_context_stale", "候选选择依据已变化")
+        recheck_selection_publication(binding, _call, child, args)
+        parent = _parent_reservation(
+            binding,
+            call_id,
+            child,
+            max(cost, revision.estimated_cost_units),
+            duration_ms=revision.estimated_duration_ms,
+        )
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,278 @@
+    from app.application.agent_orchestrator.recovery_learning import effective_recovery_strategy
+    from app.infrastructure.xiaox.receipts import _safe_output
+
+    recovery = build_redecomposition_context(child)
+    recovery["learned_strategy"] = effective_recovery_strategy(bridge.store.repository, child)
+    return {
+        "success": True,
+        "call_id": call_id,
+        "parent_run_id": binding.run_id,
+        "original_goal": copy.deepcopy(binding.run.metadata.get("runtime_goal_contract") or {}),
+        "recovery": _safe_output(recovery),
+        "revision_schema": PlanRevision.model_json_schema(),
+        "submission_tool": "revise_task_plan",
+        "capability_tools": ["capability_search", "capability_describe"],
+        "strategies": strategy_context(bridge, binding, child),
+    }
+
+
+def strategy_context(bridge: Any, binding: Any, child: Any) -> dict[str, Any]:
+    from app.infrastructure.xiaox.strategy_proposals import candidate_context
+
+    return candidate_context(bridge, binding, child)
+
+
+def preflight_revision(
+    bridge: Any, binding: Any, child: Any, revision: PlanRevision, digests: Any
+) -> tuple[Any, Any, int, dict[str, Any]]:
+    """Inspect a detached graph through the same gates used for activation.
+
+    No call is claimed, no approval is granted and no business tool is invoked.
+    Concrete inputs and business readback remain the existing executor's duty.
+    """
+    from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY, deny_reason
+
+    candidate = prepare_plan_revision(child, revision)
+    graph = plan_from_dict(candidate.metadata["plan"])
+    assert graph is not None
+    if not isinstance(digests, dict) or set(digests) != {node.node_id for node in revision.nodes}:
+        raise XiaoxBindingError("schema_changed", "替代节点必须逐项绑定当前能力契约摘要")
+    cost, specs = 0, {}
+    for node in revision.nodes:
+        parameters = bridge.action_parameters(
+            {"tool_id": node.tool_id, "action": node.action, "params": node.params}
+        )
+        spec = bridge.authorized_action_spec(
+            binding, {"tool_id": node.tool_id, "action": node.action, "params": parameters}
+        )
+        bridge._check_schema(spec, {"schema_digest": digests[node.node_id]})
+        bridge._check_gate(binding, spec, parameters)
+        validation = validate_tool_call(
+            node.tool_id,
+            node.action,
+            parameters,
+            allow_references_from=set(node.depends_on),
+            resolved_spec=spec,
+        )
+        if not validation.ok:
+            raise XiaoxBindingError("revision_params_invalid", validation.message)
+        if node.risk != spec.risk or node.idempotent != spec.idempotent:
+            raise XiaoxBindingError(
+                "revision_policy_mismatch", "替代任务风险和幂等属性必须使用宿主契约"
+            )
+        if revision.contracts[node.node_id].output_schema != spec.output_schema:
+            raise XiaoxBindingError(
+                "revision_output_mismatch", "替代任务输出合同必须来自宿主能力目录"
+            )
+        # Model planning and a reply-only turn never mint new write authority.
+        if deny_reason(
+            binding.context.get(CONTEXT_KEY),
+            spec.tool_id,
+            spec.action,
+            parameters,
+            lookup_spec=lambda _tool, _action: spec,
+        ):
+            raise XiaoxBindingError("execution_mode_plan_blocked", "方案模式不能激活业务写入")
+        safe_read = spec.is_read_only_call(parameters)
+        if not safe_read and binding.run.metadata.get("runtime_completion_mode") == "reply":
+            raise XiaoxBindingError("goal_mismatch", "回复任务不能申请业务写入")
+        if binding.context.get("execution_autonomy_level") in {1, 2} and not safe_read:
+            raise XiaoxBindingError(
+                "autonomy_level_denied", "当前自治等级不允许自动扩展业务写入计划"
+            )
+        if spec.tool_id == "aiopen" and not safe_read:
+            from app.application.aiopen.agent_bridge import inline_verification
+
+            if not inline_verification(parameters):
+                raise XiaoxBindingError("verification_required", "屏幕写入需要同会话核验后置条件")
+        if (spec.tool_id, spec.action) == ("employee", "execute"):
+            from app.application.agent_orchestrator.param_references import unresolved_placeholders
+
+            if any(
+                unresolved_placeholders(parameters.get(key))
+                for key in ("employee_id", "pack_id", "tool_name", "id")
+            ):
+                raise XiaoxBindingError(
+                    "revision_employee_identity_required", "替代员工身份必须明确以复核当前授权"
+                )
+        cost += int(spec.cost_units or 0)
+        specs[node.node_id] = spec
+    validate_redecomposition_candidate(
+        child,
+        graph,
+        estimated_cost_units=max(cost, revision.estimated_cost_units),
+        estimated_duration_ms=revision.estimated_duration_ms,
+    )
+    if bridge.orchestrator._preflight_resume_plan(
+        candidate, child.metadata.get("runtime_context") or {}
+    ):
+        raise XiaoxBindingError("revision_preflight_failed", "替代图未通过权限、参数与依赖复核")
+    return candidate, graph, cost, specs
+
+
+def _parent_reservation(
+    binding: Any, call_id: str, child: Any, cost: int, *, duration_ms: int = 0
+) -> Any:
+    """Reopen only the original call's remaining envelope in its original ledger."""
+    from app.application.agent_runtime.verification_budget import verification_reserve
+    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
+
+    metadata = binding.metadata
+    if metadata.get("active_phase") == "verification" or metadata.get("waiting_input"):
+        raise XiaoxBindingError("waiting_user", "原任务当前不能修改执行计划")
+    if model_unsettled(metadata):
+        raise XiaoxBindingError("reconciliation_required", "原模型请求或费用尚待核对")
+    from app.application.agent_orchestrator.budget import runtime_time_remaining
+
+    deadline = metadata.get("execution_deadline_at", metadata.get("deadline_at"))
+    remaining = (
+        runtime_time_remaining(binding.run, metadata)
+        if metadata.get("active_budget")
+        else float(deadline) - time.time()
+        if deadline is not None
+        else None
+    )
+    if remaining is not None and remaining <= 0:
+        raise XiaoxBindingError("runtime_budget_exhausted", "原任务执行时限已耗尽")
+    if remaining is not None and duration_ms > max(remaining, 0) * 1000:
+        raise XiaoxBindingError("runtime_budget_exhausted", "候选预计用时超过原任务剩余时限")
+    calls = metadata.get("calls") or {}
+    current = calls[call_id]
+    target_id = current["child_task_id"]
+    if any(
+        row.get("child_task_id") != target_id
+        and (
+            row.get("state") not in {"completed", "failed", "cancelled", "rejected", "blocked"}
+            or (row.get("receipt") or {}).get("pending_approval")
+        )
+        for row in calls.values()
+    ):
+        raise XiaoxBindingError("call_in_progress", "原任务其它业务效果仍在执行或等待审批")
+    reserved = int(binding.run.metadata.get("reserved_cost_units") or 0)
+    already = int(current.get("reservation_units") or 0)
+    _calls, review_cost = verification_reserve(metadata)
+    remaining_child = child.metadata.get("ai_cost_budget_remaining_units")
+    if remaining_child is None:
+        remaining_child = cost
+    reservation = max(int(remaining_child), cost)
+    if budget_exceeded_payload(
+        binding.run,
+        additional_cost_units=max(reserved - already, 0) + reservation + review_cost,
+        scope="plan_revision",
+    ):
+        raise XiaoxBindingError("budget_exceeded", "原父任务剩余预算不足，未切换计划")
+    parent = copy.deepcopy(binding.run)
+    parent_meta = parent.metadata["xiaox_runtime"]
+    for row in parent_meta["calls"].values():
+        if row.get("child_task_id") == target_id:
+            row.update(state="queued", reservation_units=reservation, reservation_state="held")
+    parent.metadata["reserved_cost_units"] = max(reserved - already, 0) + reservation
+    return parent
+
+
+def submit_revision(bridge: Any, binding: Any, args: dict[str, Any]) -> dict[str, Any]:
+    """Validate, atomically publish, then notify the original AgentTaskDispatcher."""
+    call_id = str(args.get("call_id") or "")
+    binding, _call, child = bound_revision_child(bridge, binding, call_id)
+    proposal = args.get("revision")
+    try:
+        from app.infrastructure.xiaox.strategy_proposals import selection_evidence
+
+        revision = PlanRevision.model_validate(proposal)
+        proposal = revision.model_dump(mode="json")
+        state = child.metadata.get("plan_revision") or {}
+        # A lost ACK returns the same original task, never submits another version.
+        if revision.base_version < state.get("version", 0):
+            attempt = next(
+                (
+                    row
+                    for row in state.get("attempts", [])
+                    if row.get("attempt_id") == args.get("attempt_id")
+                ),
+                None,
+            )
+            if (
+                attempt
+                and attempt.get("proposal_digest") == canonical_digest(proposal)
+                and any(
+                    row.get("base_version") == revision.base_version
+                    and row.get("proposal") == revision.model_dump(mode="json")
+                    for row in state.get("history", [])
+                )
+            ):
+                committed = next(
+                    row
+                    for row in state.get("history", [])
+                    if row.get("base_version") == revision.base_version
+                )
+                selected = committed.get("selected_strategy")
+                if selected:
+                    saved_candidate = find_candidate(child, selected["candidate_id"])
+                    if (
+                        selected["candidate_id"] != args.get("strategy_candidate_id")
+                        or selected["attempt_id"] != args.get("attempt_id")
+                        or selected["selection_reason"]
+                        != str(args.get("selection_reason") or "").strip()
+                        or not saved_candidate
+                        or saved_candidate["proposal"]["schema_digests"]
+                        != args.get("schema_digests")
+                    ):
+                        raise XiaoxBindingError(
+                            "strategy_selection_mismatch", "重放不能更换已选策略或能力合同"
+                        )
+                return {
+                    "success": True,
+                    "revision_committed": True,
+                    "replayed": True,
+                    "plan_version": state["version"],
+                    "receipt": bridge._evidence(binding, call_id),
+                }
+            raise XiaoxBindingError("revision_conflict", "原计划版本已经变化")
+        attempt_id = args.get("attempt_id")
+        if not isinstance(attempt_id, str):
+            raise RedecompositionBlocked("revision_attempt_invalid", "计划修订尝试身份无效")
+        selected = selection_evidence(bridge, binding, child, args, proposal)
+        reserved = copy.deepcopy(child)
+        reserve_redecomposition_attempt(
+            reserved,
+            attempt_id=attempt_id,
+            expected_version=revision.base_version,
+            proposal=proposal,
+        )
+        if selected:
+            validate_strategy_selection(reserved, selected, revision=revision)
+            if not any(
+                event.event_type == "strategy.selected"
+                and validate_strategy_selection(reserved, event.data) == selected
+                for event in reserved.events
+            ):
+                reserved.add_event(
+                    "strategy.selected", "原决策线程选择已预审候选，待原子激活", selected
+                )
+            if strategy_selection_for_revision(reserved, revision) != selected:
+                raise XiaoxBindingError(
+                    "strategy_selection_mismatch", "原修订尝试不能借用另一候选的选择依据"
+                )
+        if not bridge.store.repository.save_if_unchanged(reserved, child):
+            raise XiaoxBindingError("revision_conflict", "原任务进展已变化，请重新读取证据")
+        child = bridge.store.repository.get(child.run_id)
+        candidate, _graph, cost, _specs = preflight_revision(
+            bridge, binding, child, revision, args.get("schema_digests")
+        )
+        # Re-read after validation: revocation, consumed budget or another model
+        # action must win before the child and original reservation publish.
+        binding, _call, latest = bound_revision_child(bridge, binding, call_id)
+        if latest.to_dict() != child.to_dict():
+            raise XiaoxBindingError("revision_conflict", "原任务已有新的回执或进度")
+        if selected != selection_evidence(bridge, binding, child, args, proposal):
+            raise XiaoxBindingError("strategy_context_stale", "候选选择依据已变化")
+        parent = _parent_reservation(
+            binding,
+            call_id,
+            child,
+            max(cost, revision.estimated_cost_units),
+            duration_ms=revision.estimated_duration_ms,
+        )
+        from app.application.agent_orchestrator.recovery_learning import bind_recovery_strategy
+
+        bind_recovery_strategy(bridge.store.repository, candidate, child)
```

