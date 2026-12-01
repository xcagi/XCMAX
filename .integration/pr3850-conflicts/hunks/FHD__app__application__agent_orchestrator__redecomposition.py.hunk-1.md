# FHD__app__application__agent_orchestrator__redecomposition.py hunk 1

- start_line: 131
- symbol: `def _budget_check(`
- ours/base/theirs lines: 168/0/174

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,168 @@
+    if deadline is not None:
+        if type(deadline) not in (int, float) or not math.isfinite(deadline):
+            raise RedecompositionBlocked("revision_budget_invalid", "原任务时限无效")
+        if time.time() + estimated_duration_ms / 1000 >= deadline:
+            raise RedecompositionBlocked("runtime_budget_exhausted", "原任务剩余时长不足以重拆")
+
+
+def reserve_redecomposition_attempt(
+    run: AgentRun,
+    *,
+    attempt_id: str,
+    expected_version: int,
+    proposal: dict[str, Any],
+) -> dict[str, Any]:
+    """Reserve once on a detached snapshot; caller MUST CAS-persist before use.
+
+    Rejections after reservation still consume the original task's attempt. The
+    record is immutable, so a crash, new plan or retry cannot refill the limit.
+    """
+    if run.status in {"completed", "cancelled", "paused", "rejected"}:
+        raise RedecompositionBlocked("revision_run_inactive", "原任务已结束或暂停，不允许重拆")
+    state, attempts, limits = _state(run)
+    if type(expected_version) is not int or expected_version != state.get("version", 0):
+        raise RedecompositionBlocked("revision_conflict", "原计划已变化，请重新读取任务证据")
+    if not isinstance(attempt_id, str) or not 0 < len(attempt_id) <= 160:
+        raise RedecompositionBlocked("revision_attempt_invalid", "计划修订尝试身份无效")
+    if not isinstance(proposal, dict):
+        raise RedecompositionBlocked("revision_proposal_invalid", "替代计划必须是结构化对象")
+    proposal_digest = _digest(proposal)
+    previous = next((row for row in attempts if row["attempt_id"] == attempt_id), None)
+    if previous is not None:
+        if (
+            previous["base_version"] != expected_version
+            or previous["proposal_digest"] != proposal_digest
+        ):
+            raise RedecompositionBlocked("revision_attempt_conflict", "同一尝试不能更换替代计划")
+        return copy.deepcopy(previous)
+    _budget_check(run)
+    if len(attempts) >= limits["max_attempts"]:
+        raise RedecompositionBlocked("revision_attempts_exhausted", "原任务累计重拆次数已达上限")
+    _artifacts, progress_digest = _progress(run)
+    if (
+        sum(row["progress_digest"] == progress_digest for row in attempts)
+        >= limits["max_without_progress"]
+    ):
+        raise RedecompositionBlocked("revision_no_progress", "没有新增已核验成果，停止重复重拆")
+    record = {
+        "attempt_id": attempt_id,
+        "base_version": expected_version,
+        "proposal_digest": proposal_digest,
+        "progress_digest": progress_digest,
+        "created_at": utc_now_iso(),
+    }
+    run.metadata["plan_revision"] = {
+        **copy.deepcopy(state),
+        "version": expected_version,
+        "attempts": [*copy.deepcopy(attempts), record],
+        "limits": limits,
+    }
+    return copy.deepcopy(record)
+
+
+def validate_redecomposition_candidate(
+    run: AgentRun,
+    plan: PlanGraph,
+    *,
+    estimated_cost_units: int = 0,
+    estimated_duration_ms: int = 0,
+) -> str:
+    """Reject repeat/no-op plans and preserve the original spend and time limits."""
+    from app.application.agent_orchestrator.plan_revision import plan_fingerprint
+
+    state, _attempts, _limits = _state(run)
+    _budget_check(
+        run,
+        estimated_cost_units=estimated_cost_units,
+        estimated_duration_ms=estimated_duration_ms,
+    )
+    current = plan_from_dict(run.metadata.get("plan"))
+    if current is None:
+        raise RedecompositionBlocked("revision_plan_missing", "原任务执行图缺失")
+    fingerprint = str(plan_fingerprint(plan))
+    history = state.get("history", [])
+    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
+        raise RedecompositionBlocked("revision_state_invalid", "原计划历史无效")
+    seen = {
+        value
+        for row in history
+        for key in ("fingerprint", "base_fingerprint")
+        if isinstance(value := row.get(key), str)
+    }
+    seen.add(plan_fingerprint(current))
+    if fingerprint in seen:
+        raise RedecompositionBlocked(
+            "revision_duplicate_plan", "替代计划与已尝试计划等价，必须改变实际执行方法"
+        )
+    return fingerprint
+
+
+def build_redecomposition_context(run: AgentRun) -> dict[str, Any]:
+    """Read-only evidence for the existing Codex thread, never new authority."""
+    from app.application.agent_orchestrator.plan_revision import (
+        FailureImpact,
+        classify_local_failure,
+        failure_impact,
+        goal_digest,
+    )
+    from app.domain.task_lifecycle.results import execution_result_outcome_unknown
+
+    state, attempts, limits = _state(run)
+    plan = plan_from_dict(run.metadata.get("plan"))
+    if plan is None:
+        raise RedecompositionBlocked("revision_plan_missing", "原任务执行图缺失")
+    failures = [
+        classify_local_failure(run, step)
+        for step in run.steps
+        if (
+            step.status == "failed"
+            or (
+                step.status in {"running", "retrying", "waiting_user"}
+                and execution_result_outcome_unknown(step.output, include_execution=True)
+            )
+        )
+        and step.step_id not in (state.get("superseded_step_ids") or [])
+    ]
+    impact = (
+        failure_impact(plan, [failure.node_id for failure in failures])
+        if failures
+        else FailureImpact(
+            root_node_ids=[],
+            affected_node_ids=[],
+            independent_node_ids=[node.node_id for node in plan.nodes],
+            implicit_edges=[],
+            unknown_dependencies=False,
+        )
+    )
+    artifacts, progress_digest = _progress(run)
+    verified = {str(row.get("node_id") or "") for row in artifacts}
+    return {
+        "protocol": "local_redecomposition_context.v1",
+        "run_id": run.run_id,
+        "parent_run_id": str(
+            (run.metadata.get("runtime_context") or {}).get("parent_run_id") or ""
+        ),
+        "base_version": state.get("version", 0),
+        "goal_digest": goal_digest(run),
+        "original_goal": run.message,
+        "active_plan": {
+            **{key: value for key, value in plan_to_dict(plan).items() if key != "metadata"},
+            "node_contracts": copy.deepcopy(plan.metadata.get("node_contracts") or {}),
+        },
+        "failures": [failure.model_dump(mode="json") for failure in failures],
+        "impact": impact.model_dump(mode="json"),
+        "verified_results": artifacts,
+        "remaining_nodes": [node.node_id for node in plan.nodes if node.node_id not in verified],
+        "progress_digest": progress_digest,
+        "attempts_used": len(attempts),
+        "limits": limits,
+        "cost_budget_units": extract_ai_cost_budget_units(run.metadata),
+        "cost_spent_units": run.metadata.get("ai_cost_units_total", 0),
+        "capability_discovery": ["capability_search", "capability_describe"],
+        "evidence_lookup": "task_evidence",
+        "decision_owner": "original_native_runtime",
+        "constraints": [
+            "保留原始目标、条件、身份和已核验成果；只重新分解剩余工作",
+            "未知副作用先核对原请求和业务事实；不得把超时当作未执行",
+            "替代方案须比较成功依据、成本、风险、收益和粒度；目录发现不授予权限",
+            "新动作仍通过原工具权限、审批、预算、去重和独立核验",
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,174 @@
+    if runtime.get("active_budget"):
+        from app.application.agent_orchestrator.budget import runtime_time_remaining
+
+        if estimated_duration_ms / 1000 >= runtime_time_remaining(run, runtime):
+            raise RedecompositionBlocked("runtime_budget_exhausted", "原任务剩余时长不足以重拆")
+    elif deadline is not None:
+        if type(deadline) not in (int, float) or not math.isfinite(deadline):
+            raise RedecompositionBlocked("revision_budget_invalid", "原任务时限无效")
+        if time.time() + estimated_duration_ms / 1000 >= deadline:
+            raise RedecompositionBlocked("runtime_budget_exhausted", "原任务剩余时长不足以重拆")
+
+
+def reserve_redecomposition_attempt(
+    run: AgentRun,
+    *,
+    attempt_id: str,
+    expected_version: int,
+    proposal: dict[str, Any],
+) -> dict[str, Any]:
+    """Reserve once on a detached snapshot; caller MUST CAS-persist before use.
+
+    Rejections after reservation still consume the original task's attempt. The
+    record is immutable, so a crash, new plan or retry cannot refill the limit.
+    """
+    if run.status in {"completed", "cancelled", "paused", "rejected"}:
+        raise RedecompositionBlocked("revision_run_inactive", "原任务已结束或暂停，不允许重拆")
+    state, attempts, limits = _state(run)
+    if type(expected_version) is not int or expected_version != state.get("version", 0):
+        raise RedecompositionBlocked("revision_conflict", "原计划已变化，请重新读取任务证据")
+    if not isinstance(attempt_id, str) or not 0 < len(attempt_id) <= 160:
+        raise RedecompositionBlocked("revision_attempt_invalid", "计划修订尝试身份无效")
+    if not isinstance(proposal, dict):
+        raise RedecompositionBlocked("revision_proposal_invalid", "替代计划必须是结构化对象")
+    proposal_digest = _digest(proposal)
+    previous = next((row for row in attempts if row["attempt_id"] == attempt_id), None)
+    if previous is not None:
+        if (
+            previous["base_version"] != expected_version
+            or previous["proposal_digest"] != proposal_digest
+        ):
+            raise RedecompositionBlocked("revision_attempt_conflict", "同一尝试不能更换替代计划")
+        return copy.deepcopy(previous)
+    _budget_check(run)
+    if len(attempts) >= limits["max_attempts"]:
+        raise RedecompositionBlocked("revision_attempts_exhausted", "原任务累计重拆次数已达上限")
+    _artifacts, progress_digest = _progress(run)
+    if (
+        sum(row["progress_digest"] == progress_digest for row in attempts)
+        >= limits["max_without_progress"]
+    ):
+        raise RedecompositionBlocked("revision_no_progress", "没有新增已核验成果，停止重复重拆")
+    record = {
+        "attempt_id": attempt_id,
+        "base_version": expected_version,
+        "proposal_digest": proposal_digest,
+        "progress_digest": progress_digest,
+        "created_at": utc_now_iso(),
+    }
+    run.metadata["plan_revision"] = {
+        **copy.deepcopy(state),
+        "version": expected_version,
+        "attempts": [*copy.deepcopy(attempts), record],
+        "limits": limits,
+    }
+    return copy.deepcopy(record)
+
+
+def validate_redecomposition_candidate(
+    run: AgentRun,
+    plan: PlanGraph,
+    *,
+    estimated_cost_units: int = 0,
+    estimated_duration_ms: int = 0,
+) -> str:
+    """Reject repeat/no-op plans and preserve the original spend and time limits."""
+    from app.application.agent_orchestrator.plan_revision import plan_fingerprint
+
+    state, _attempts, _limits = _state(run)
+    _budget_check(
+        run,
+        estimated_cost_units=estimated_cost_units,
+        estimated_duration_ms=estimated_duration_ms,
+    )
+    current = plan_from_dict(run.metadata.get("plan"))
+    if current is None:
+        raise RedecompositionBlocked("revision_plan_missing", "原任务执行图缺失")
+    fingerprint = str(plan_fingerprint(plan))
+    history = state.get("history", [])
+    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
+        raise RedecompositionBlocked("revision_state_invalid", "原计划历史无效")
+    seen = {
+        value
+        for row in history
+        for key in ("fingerprint", "base_fingerprint")
+        if isinstance(value := row.get(key), str)
+    }
+    seen.add(plan_fingerprint(current))
+    if fingerprint in seen:
+        raise RedecompositionBlocked(
+            "revision_duplicate_plan", "替代计划与已尝试计划等价，必须改变实际执行方法"
+        )
+    return fingerprint
+
+
+def build_redecomposition_context(run: AgentRun) -> dict[str, Any]:
+    """Read-only evidence for the existing Codex thread, never new authority."""
+    from app.application.agent_orchestrator.plan_revision import (
+        FailureImpact,
+        classify_local_failure,
+        failure_impact,
+        goal_digest,
+    )
+    from app.domain.task_lifecycle.results import execution_result_outcome_unknown
+
+    state, attempts, limits = _state(run)
+    plan = plan_from_dict(run.metadata.get("plan"))
+    if plan is None:
+        raise RedecompositionBlocked("revision_plan_missing", "原任务执行图缺失")
+    failures = [
+        classify_local_failure(run, step)
+        for step in run.steps
+        if (
+            step.status == "failed"
+            or (
+                step.status in {"running", "retrying", "waiting_user"}
+                and execution_result_outcome_unknown(step.output, include_execution=True)
+            )
+        )
+        and step.step_id not in (state.get("superseded_step_ids") or [])
+    ]
+    impact = (
+        failure_impact(plan, [failure.node_id for failure in failures])
+        if failures
+        else FailureImpact(
+            root_node_ids=[],
+            affected_node_ids=[],
+            independent_node_ids=[node.node_id for node in plan.nodes],
+            implicit_edges=[],
+            unknown_dependencies=False,
+        )
+    )
+    artifacts, progress_digest = _progress(run)
+    verified = {str(row.get("node_id") or "") for row in artifacts}
+    return {
+        "protocol": "local_redecomposition_context.v1",
+        "run_id": run.run_id,
+        "parent_run_id": str(
+            (run.metadata.get("runtime_context") or {}).get("parent_run_id") or ""
+        ),
+        "base_version": state.get("version", 0),
+        "goal_digest": goal_digest(run),
+        "original_goal": run.message,
+        "active_plan": {
+            **{key: value for key, value in plan_to_dict(plan).items() if key != "metadata"},
+            "node_contracts": copy.deepcopy(plan.metadata.get("node_contracts") or {}),
+        },
+        "failures": [failure.model_dump(mode="json") for failure in failures],
+        "impact": impact.model_dump(mode="json"),
+        "verified_results": artifacts,
+        "remaining_nodes": [node.node_id for node in plan.nodes if node.node_id not in verified],
+        "progress_digest": progress_digest,
+        "attempts_used": len(attempts),
+        "limits": limits,
+        "cost_budget_units": extract_ai_cost_budget_units(run.metadata),
+        "cost_spent_units": run.metadata.get("ai_cost_units_total", 0),
+        "capability_discovery": ["capability_search", "capability_describe"],
+        "evidence_lookup": "task_evidence",
+        "decision_owner": "original_native_runtime",
+        "constraints": [
+            "保留原始目标、条件、身份和已核验成果；只重新分解剩余工作",
+            "未知副作用先核对原请求和业务事实；不得把超时当作未执行",
+            "替代方案须比较成功依据、成本、风险、收益和粒度；目录发现不授予权限",
+            "新动作仍通过原工具权限、审批、预算、去重和独立核验",
+            "学习建议仅来自原 SQL 独立留出证据，不授予权限或重置预算；方案仍由原决策线程选择",
```

