# FHD__tests__test_application__test_xiaox_plan_revision_workbook.py hunk 1

- start_line: 26
- symbol: ``
- ours/base/theirs lines: 267/0/334

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,267 @@
+from tests.fixtures.xiaox_workbook_runtime import workbook_runtime as workbook_runtime
+
+
+def _revision_arguments(state, failed, call_id, replacements):
+    original_step = next(step for step in active_plan_steps(failed) if step.status == "failed")
+    context = state.bridge.invoke(
+        state.grant.mcp_token, "task_recovery_context", {"call_id": call_id}
+    )
+    capability = state.bridge.invoke(
+        state.grant.mcp_token, "capability_describe", {"tool_id": "employee", "action": "execute"}
+    )["capability"]
+    frozen = failed.metadata["plan"]["metadata"]["node_contracts"][original_step.node_id]
+    identities = [identity for identity, _params in replacements]
+    return {
+        "call_id": call_id,
+        "attempt_id": "inspect-original-then-recover",
+        "revision": {
+            "base_version": 0,
+            "goal_digest": context["recovery"]["goal_digest"],
+            "reason": "Inspect original bytes before completing the remaining workbook operation",
+            "replacements": {original_step.node_id: identities},
+            "output_sources": {original_step.node_id: identities[-1]},
+            "nodes": [
+                {
+                    "node_id": identity,
+                    "tool_id": "employee",
+                    "action": "execute",
+                    "params": copy.deepcopy(params),
+                    "risk": capability["risk"],
+                    "idempotent": capability["idempotent"],
+                    "depends_on": [identities[index - 1]] if index else [],
+                }
+                for index, (identity, params) in enumerate(replacements)
+            ],
+            "contracts": {identity: copy.deepcopy(frozen) for identity in identities},
+        },
+        "schema_digests": dict.fromkeys(identities, capability["schema_digest"]),
+    }
+
+
+def _exercise_writer_revision(state, monkeypatch, *, fail_revised_writer=False):
+    from app.application.agent_orchestrator import tool_executor
+
+    original_guard = tool_executor._validate_local_mutation_input
+    writer_attempts = []
+
+    def reject_original_writer(tool_id, action, params):
+        if tool_id == "employee" and params.get("employee_id") == WORKBOOK_WRITER:
+            writer_attempts.append("rejected_before_execution")
+            return {
+                "success": False,
+                "error_code": "tool_unavailable",
+                "message": "Injected original writer admission failure",
+            }
+        return original_guard(tool_id, action, params)
+
+    original = state.invoke("original-workbook", state.params)
+    assert original["pending_approval"] is True
+    with monkeypatch.context() as injection:
+        injection.setattr(tool_executor, "_validate_local_mutation_input", reject_original_writer)
+        failed = state.approve(original)
+    assert failed.status in {"failed", "blocked"}, failed.error
+    assert execution_result_proven_not_executed(failed.steps[0].output), failed.steps[0].output
+    assert writer_attempts == ["rejected_before_execution"]
+    assert not failed.artifacts and state.workspace_copy.read_bytes() == state.original
+    original_step = failed.steps[0]
+    original_call = failed.tool_calls[0].to_dict()
+    original_task = copy.deepcopy(failed.metadata["task_context"])
+    original_thread = failed.metadata["checkpoint"]["thread_id"]
+    reader_params = {
+        "employee_id": WORKBOOK_READER,
+        "task": "重新读取原始工作簿后再执行已要求的模板回填",
+        "input": {"upload_id": state.upload["upload_id"]},
+    }
+    arguments = _revision_arguments(
+        state, failed, "original-workbook", [("inspect", reader_params), ("write", state.params)]
+    )
+    notifications = []
+    monkeypatch.setattr(
+        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
+        lambda: SimpleNamespace(notify=lambda: notifications.append(True)),
+    )
+    submitted = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
+    assert submitted["revision_committed"] is True and submitted["verified"] is False
+    assert notifications == [True] and state.queue.get(failed.run_id).state == "queued"
+    queued = state.repository.get(failed.run_id)
+    writer = next(step for step in active_plan_steps(queued) if step.node_id == "write")
+    assert (
+        queued.metadata["plan_revision"]["business_operation_step_ids"][writer.step_id]
+        == original_step.step_id
+    )
+
+    def orchestrator(repository):
+        return AgentOrchestrator(
+            repository=repository,
+            tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
+        )
+
+    claim = state.queue.claim("revision-workbook-worker", lease_seconds=30)
+    assert claim is not None and claim.run_id == failed.run_id
+    AgentTaskDispatcher(
+        execution_repository=state.queue,
+        run_repository=state.repository,
+        orchestrator_factory=orchestrator,
+    )._execute_claim(claim, "revision-workbook-worker")
+    approval = state.bridge.invoke(
+        state.grant.mcp_token, "task_evidence", {"call_id": "original-workbook"}
+    )
+    assert approval["pending_approval"] is True
+    assert state.workspace_copy.read_bytes() == state.original
+    if fail_revised_writer:
+        from app.infrastructure.xiaox.receipts import resume_error
+
+        with monkeypatch.context() as injection:
+            injection.setattr(
+                tool_executor, "_validate_local_mutation_input", reject_original_writer
+            )
+            failed_again = state.approve(approval)
+        active = active_plan_steps(failed_again)
+        assert [step.status for step in active] == ["completed", "failed"]
+        assert execution_result_proven_not_executed(active[-1].output)
+        assert failed_again.tool_calls[0].to_dict() == original_call
+        assert len(failed_again.tool_calls) == 3
+        rows = state.store.receipt_snapshot(state.parent.run_id)
+        [row] = rows
+        assert row["receipt"]["status"] == "failed", row["receipt"].get("message")
+        assert row["receipt"]["reconciliation_required"] is False
+        assert not receipt_verified(row)
+        assert not resume_error(state.store, state.store.get(state.parent.run_id), rows)
+        assert state.workspace_copy.read_bytes() == state.original
+        assert state.repository.get(state.parent.run_id).status == "running"
+        return
+    completed = state.approve(approval)
+    assert completed.status == "completed", completed.to_dict()
+    assert completed.run_id == failed.run_id and completed.plan_id == failed.plan_id
+    assert completed.metadata["task_context"] == original_task
+    assert completed.metadata["runtime_context"]["parent_run_id"] == state.parent.run_id
+    assert completed.metadata["checkpoint"]["thread_id"] != original_thread
+    assert completed.tool_calls[0].to_dict() == original_call
+    active = active_plan_steps(completed)
+    assert [step.node_id for step in active] == ["inspect", "write"]
+    assert all(step.status == "completed" for step in active)
+    writer_calls = [
+        record
+        for record in completed.tool_calls
+        if record.step_id == writer.step_id and record.status == "completed"
+    ]
+    assert len(writer_calls) == 1 and not completed.llm_calls
+    [row] = state.store.receipt_snapshot(state.parent.run_id)
+    assert receipt_verified(row), row
+    assert _batch_goal_capacity(row) >= 3
+    snapshot = goal_evidence_snapshot(
+        state.repository.get(state.parent.run_id).metadata["runtime_goal_contract"],
+        [row],
+        "原工作簿的目标单元格和保护区域已独立核验",
+    )
+    assert not snapshot["conflicts"]
+    artifact = next(item for item in row["receipt"]["artifacts"] if item["name"].endswith(".xlsx"))
+    content = read_verified_run_file(completed.run_id, artifact)
+    assert content != state.original
+    with io.BytesIO(content) as stream:
+        workbook = load_workbook(stream, data_only=False)
+        sheet = workbook["Data"]
+        assert [sheet[ref].value for ref in ("A2", "B2", "C2", "D2")] == [
+            "observed-name",
+            5,
+            "=B2*2",
+            "protected",
+        ]
+        workbook.close()
+    report = next(
+        step for step in row["receipt"]["verification"]["steps"] if step["node_id"] == "write"
+    )
+    quality = next(
+        check["evidence"] for check in report["checks"] if check["source"] == "workbook_qc"
+    )
+    assert quality["template_sha256"] == hashlib.sha256(state.original).hexdigest()
+    assert quality["artifact_sha256"] == hashlib.sha256(content).hexdigest()
+    assert quality["sections"]["conformance"] == quality["sections"]["protection"] == "pass"
+    assert quality["formula_recalculation_verified"] is False
+    replay = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
+    assert replay["replayed"] is True and replay["plan_version"] == 1
+    assert len(state.repository.get(completed.run_id).tool_calls) == len(completed.tool_calls)
+    assert read_verified_run_file(completed.run_id, artifact) == content
+    assert state.workspace_copy.read_bytes() == state.original
+    assert state.repository.get(state.parent.run_id).status == "running"
+
+
+def test_failed_writer_redecomposes_into_inspection_and_one_verified_write(
+    workbook_runtime, monkeypatch
+):
+    _exercise_writer_revision(workbook_runtime, monkeypatch)
+
+
+def test_revised_writer_no_effect_failure_keeps_original_parent_recoverable(
+    workbook_runtime, monkeypatch
+):
+    _exercise_writer_revision(workbook_runtime, monkeypatch, fail_revised_writer=True)
+
+
+def test_revised_reader_cites_only_the_original_verified_artifact(workbook_runtime, monkeypatch):
+    from app.application.agent_orchestrator import tool_executor
+
+    state = workbook_runtime
+    written = state.approve(state.invoke("written-answer", state.params))
+    assert written.status == "completed"
+    artifact = state.store.receipt_snapshot(state.parent.run_id)[0]["receipt"]["artifacts"][0]
+    params = {
+        "employee_id": WORKBOOK_READER,
+        "task": "回读已验证的答题副本",
+        "input": {"file_path": artifact["uri"]},
+    }
+    with monkeypatch.context() as injection:
+        injection.setattr(
+            tool_executor,
+            "_validate_local_mutation_input",
+            lambda *_args: {"success": False, "error_code": "tool_unavailable"},
+        )
+        rejected = state.invoke("answer-readback", params)
+    assert rejected["status"] in {"failed", "blocked"}
+    failed = state.repository.get(rejected["run_id"])
+    assert execution_result_proven_not_executed(failed.steps[0].output), failed.error
+    original_reader = failed.tool_calls[0].to_dict()
+    arguments = _revision_arguments(
+        state,
+        failed,
+        "answer-readback",
+        [
+            ("inspect", {**params, "input": {"upload_id": state.upload["upload_id"]}}),
+            ("readback", params),
+        ],
+    )
+    monkeypatch.setattr(
+        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
+        lambda: SimpleNamespace(notify=lambda: None),
+    )
+    submitted = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
+    assert submitted["revision_committed"] is True
+    completed = state.bridge.orchestrator.execute_dispatched_run(failed.run_id)
+    assert completed.status == "completed", completed.error
+    assert completed.tool_calls[0].to_dict() == original_reader
+    assert len(completed.tool_calls) == 3
+    rows = state.store.receipt_snapshot(state.parent.run_id)
+    contract = state.repository.get(state.parent.run_id).metadata["runtime_goal_contract"]
+    snapshot = goal_evidence_snapshot(contract, rows, "副本已回读")
+    sources = runtime_file_evidence(contract, snapshot) or {}
+    assert completed.run_id in sources
+    source = sources[completed.run_id]
+    assert source["origin"] == "verified_workbook_readback"
+    readback_artifact = next(
+        item for item in completed.artifacts if item.metadata.get("sha256") == source["sha256"]
+    )
+    assert (
+        hashlib.sha256(
+            read_verified_run_file(completed.run_id, readback_artifact.to_dict())
+        ).hexdigest()
+        == source["sha256"]
+    )
+    assert '"ref":"C2","value":null,"formula":"=B2*2"' in source["text"]
+    # The other successful reader inspected the unchanged upload, which cannot
+    # become evidence of the output file if the exact readback is unavailable.
+    corrupted = copy.deepcopy(snapshot)
+    row = next(item for item in corrupted["evidence"] if item["evidence_id"] == completed.run_id)
+    readback = next(item for item in row["receipt"]["tool_calls"] if item["node_id"] == "readback")
+    readback["params"]["input"] = {"upload_id": state.upload["upload_id"]}
+    assert completed.run_id not in (runtime_file_evidence(contract, corrupted) or {})
+    assert state.repository.get(state.parent.run_id).status == "running"
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,334 @@
+from tests.fixtures.xiaox_goal_review import complete_original_goal, goal, review
+from tests.fixtures.xiaox_workbook_runtime import workbook_runtime as workbook_runtime
+
+
+def _revision_arguments(state, failed, call_id, replacements):
+    original_step = next(step for step in active_plan_steps(failed) if step.status == "failed")
+    context = state.bridge.invoke(
+        state.grant.mcp_token, "task_recovery_context", {"call_id": call_id}
+    )
+    capability = state.bridge.invoke(
+        state.grant.mcp_token, "capability_describe", {"tool_id": "employee", "action": "execute"}
+    )["capability"]
+    frozen = failed.metadata["plan"]["metadata"]["node_contracts"][original_step.node_id]
+    identities = [identity for identity, _params in replacements]
+    return {
+        "call_id": call_id,
+        "attempt_id": "inspect-original-then-recover",
+        "revision": {
+            "base_version": 0,
+            "goal_digest": context["recovery"]["goal_digest"],
+            "reason": "Inspect original bytes before completing the remaining workbook operation",
+            "replacements": {original_step.node_id: identities},
+            "output_sources": {original_step.node_id: identities[-1]},
+            "nodes": [
+                {
+                    "node_id": identity,
+                    "tool_id": "employee",
+                    "action": "execute",
+                    "params": copy.deepcopy(params),
+                    "risk": capability["risk"],
+                    "idempotent": capability["idempotent"],
+                    "depends_on": [identities[index - 1]] if index else [],
+                }
+                for index, (identity, params) in enumerate(replacements)
+            ],
+            "contracts": {identity: copy.deepcopy(frozen) for identity in identities},
+        },
+        "schema_digests": dict.fromkeys(identities, capability["schema_digest"]),
+    }
+
+
+def _complete_workbook_goal(state, monkeypatch, *, written_id, read_id):
+    rows = state.store.receipt_snapshot(state.parent.run_id)
+    contract = state.repository.get(state.parent.run_id).metadata["runtime_goal_contract"]
+    snapshot = goal_evidence_snapshot(contract, rows, "独立回读原交付副本")
+    sources = runtime_file_evidence(contract, snapshot) or {}
+    source = sources[read_id]
+    assert source["origin"] == "verified_workbook_readback"
+    assert not source["coverage"]["truncated"]
+
+    def review_original(prompt):
+        observed = {row["evidence_id"]: row for row in prompt["evidence"]}
+        assert observed[written_id]["receipt"]["verified"] is True
+        assert observed[read_id]["receipt"]["verified"] is True
+        document = prompt["file_evidence"][read_id]
+        assert document["sha256"] == source["sha256"]
+        response_blocks = prompt["response_blocks"]
+        citations = []
+        for identity, text in document["blocks"].items():
+            response_id = next(
+                identity for identity, value in response_blocks.items() if value == text
+            )
+            citations.append({"source_block_id": identity, "response_block_id": response_id})
+        assert citations
+        read_goal = goal(
+            "然后读回工作簿",
+            goal_id="readback",
+            kind="read",
+            evidence_ids=[read_id],
+        )
+        read_goal.update(file_basis="complete", file_citations=citations)
+        return review(
+            goal(
+                "按原模板写入两格并保存公式",
+                kind="write",
+                evidence_ids=[written_id],
+            ),
+            read_goal,
+        )
+
+    final = complete_original_goal(
+        state, monkeypatch, output=source["text"], reviewer=review_original
+    )
+    assert final.parent.status == "completed", final.result
+    assert final.result["business_completed"] is True
+    assert final.result["goal_coverage"]["completed"] is True
+    assert final.result["goal_coverage"]["required"] == final.result["goal_coverage"]["verified"]
+    assert final.parent.metadata["runtime_goal_verification"]["accepted"] is True
+    assert len(final.prompts) == 1
+    return final
+
+
+def _exercise_writer_revision(state, monkeypatch, *, fail_revised_writer=False):
+    from app.application.agent_orchestrator import tool_executor
+
+    original_guard = tool_executor._validate_local_mutation_input
+    writer_attempts = []
+
+    def reject_original_writer(tool_id, action, params):
+        if tool_id == "employee" and params.get("employee_id") == WORKBOOK_WRITER:
+            writer_attempts.append("rejected_before_execution")
+            return {
+                "success": False,
+                "error_code": "tool_unavailable",
+                "message": "Injected original writer admission failure",
+            }
+        return original_guard(tool_id, action, params)
+
+    original = state.invoke("original-workbook", state.params)
+    assert original["pending_approval"] is True
+    with monkeypatch.context() as injection:
+        injection.setattr(tool_executor, "_validate_local_mutation_input", reject_original_writer)
+        failed = state.approve(original)
+    assert failed.status in {"failed", "blocked"}, failed.error
+    assert execution_result_proven_not_executed(failed.steps[0].output), failed.steps[0].output
+    assert writer_attempts == ["rejected_before_execution"]
+    assert not failed.artifacts and state.workspace_copy.read_bytes() == state.original
+    original_step = failed.steps[0]
+    original_call = failed.tool_calls[0].to_dict()
+    original_task = copy.deepcopy(failed.metadata["task_context"])
+    original_thread = failed.metadata["checkpoint"]["thread_id"]
+    reader_params = {
+        "employee_id": WORKBOOK_READER,
+        "task": "重新读取原始工作簿后再执行已要求的模板回填",
+        "input": {"upload_id": state.upload["upload_id"]},
+    }
+    arguments = _revision_arguments(
+        state, failed, "original-workbook", [("inspect", reader_params), ("write", state.params)]
+    )
+    notifications = []
+    monkeypatch.setattr(
+        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
+        lambda: SimpleNamespace(notify=lambda: notifications.append(True)),
+    )
+    submitted = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
+    assert submitted["revision_committed"] is True and submitted["verified"] is False
+    assert notifications == [True] and state.queue.get(failed.run_id).state == "queued"
+    queued = state.repository.get(failed.run_id)
+    writer = next(step for step in active_plan_steps(queued) if step.node_id == "write")
+    assert (
+        queued.metadata["plan_revision"]["business_operation_step_ids"][writer.step_id]
+        == original_step.step_id
+    )
+
+    def orchestrator(repository):
+        return AgentOrchestrator(
+            repository=repository,
+            tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
+        )
+
+    claim = state.queue.claim("revision-workbook-worker", lease_seconds=30)
+    assert claim is not None and claim.run_id == failed.run_id
+    AgentTaskDispatcher(
+        execution_repository=state.queue,
+        run_repository=state.repository,
+        orchestrator_factory=orchestrator,
+    )._execute_claim(claim, "revision-workbook-worker")
+    approval = state.bridge.invoke(
+        state.grant.mcp_token, "task_evidence", {"call_id": "original-workbook"}
+    )
+    assert approval["pending_approval"] is True
+    assert state.workspace_copy.read_bytes() == state.original
+    if fail_revised_writer:
+        from app.infrastructure.xiaox.receipts import resume_error
+
+        with monkeypatch.context() as injection:
+            injection.setattr(
+                tool_executor, "_validate_local_mutation_input", reject_original_writer
+            )
+            failed_again = state.approve(approval)
+        active = active_plan_steps(failed_again)
+        assert [step.status for step in active] == ["completed", "failed"]
+        assert execution_result_proven_not_executed(active[-1].output)
+        assert failed_again.tool_calls[0].to_dict() == original_call
+        assert len(failed_again.tool_calls) == 3
+        rows = state.store.receipt_snapshot(state.parent.run_id)
+        [row] = rows
+        assert row["receipt"]["status"] == "failed", row["receipt"].get("message")
+        assert row["receipt"]["reconciliation_required"] is False
+        assert not receipt_verified(row)
+        assert not resume_error(state.store, state.store.get(state.parent.run_id), rows)
+        assert state.workspace_copy.read_bytes() == state.original
+        assert state.repository.get(state.parent.run_id).status == "running"
+        return
+    completed = state.approve(approval)
+    assert completed.status == "completed", completed.to_dict()
+    assert completed.run_id == failed.run_id and completed.plan_id == failed.plan_id
+    assert completed.metadata["task_context"] == original_task
+    assert completed.metadata["runtime_context"]["parent_run_id"] == state.parent.run_id
+    assert completed.metadata["checkpoint"]["thread_id"] != original_thread
+    assert completed.tool_calls[0].to_dict() == original_call
+    active = active_plan_steps(completed)
+    assert [step.node_id for step in active] == ["inspect", "write"]
+    assert all(step.status == "completed" for step in active)
+    writer_calls = [
+        record
+        for record in completed.tool_calls
+        if record.step_id == writer.step_id and record.status == "completed"
+    ]
+    assert len(writer_calls) == 1 and not completed.llm_calls
+    [row] = state.store.receipt_snapshot(state.parent.run_id)
+    assert receipt_verified(row), row
+    assert _batch_goal_capacity(row) >= 3
+    snapshot = goal_evidence_snapshot(
+        state.repository.get(state.parent.run_id).metadata["runtime_goal_contract"],
+        [row],
+        "原工作簿的目标单元格和保护区域已独立核验",
+    )
+    assert not snapshot["conflicts"]
+    artifact = next(item for item in row["receipt"]["artifacts"] if item["name"].endswith(".xlsx"))
+    content = read_verified_run_file(completed.run_id, artifact)
+    assert content != state.original
+    with io.BytesIO(content) as stream:
+        workbook = load_workbook(stream, data_only=False)
+        sheet = workbook["Data"]
+        assert [sheet[ref].value for ref in ("A2", "B2", "C2", "D2")] == [
+            "observed-name",
+            5,
+            "=B2*2",
+            "protected",
+        ]
+        workbook.close()
+    report = next(
+        step for step in row["receipt"]["verification"]["steps"] if step["node_id"] == "write"
+    )
+    quality = next(
+        check["evidence"] for check in report["checks"] if check["source"] == "workbook_qc"
+    )
+    assert quality["template_sha256"] == hashlib.sha256(state.original).hexdigest()
+    assert quality["artifact_sha256"] == hashlib.sha256(content).hexdigest()
+    assert quality["sections"]["conformance"] == quality["sections"]["protection"] == "pass"
+    assert quality["formula_recalculation_verified"] is False
+    replay = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
+    assert replay["replayed"] is True and replay["plan_version"] == 1
+    assert len(state.repository.get(completed.run_id).tool_calls) == len(completed.tool_calls)
+    assert read_verified_run_file(completed.run_id, artifact) == content
+    assert state.workspace_copy.read_bytes() == state.original
+    assert state.repository.get(state.parent.run_id).status == "running"
+    readback = state.invoke(
+        "completed-workbook-readback",
+        {
+            "employee_id": WORKBOOK_READER,
+            "task": "按原目标回读已保存副本",
+            "input": {"file_path": artifact["uri"]},
+        },
+    )
+    assert readback["verified"] is True, readback
+    _complete_workbook_goal(
+        state, monkeypatch, written_id=completed.run_id, read_id=readback["run_id"]
+    )
+    assert read_verified_run_file(completed.run_id, artifact) == content
+    assert state.workspace_copy.read_bytes() == state.original
+
+
+def test_failed_writer_redecomposes_into_inspection_and_one_verified_write(
+    workbook_runtime, monkeypatch
+):
+    _exercise_writer_revision(workbook_runtime, monkeypatch)
+
+
+def test_revised_writer_no_effect_failure_keeps_original_parent_recoverable(
+    workbook_runtime, monkeypatch
+):
+    _exercise_writer_revision(workbook_runtime, monkeypatch, fail_revised_writer=True)
+
+
+def test_revised_reader_cites_only_the_original_verified_artifact(workbook_runtime, monkeypatch):
+    from app.application.agent_orchestrator import tool_executor
+
+    state = workbook_runtime
+    written = state.approve(state.invoke("written-answer", state.params))
+    assert written.status == "completed"
+    artifact = state.store.receipt_snapshot(state.parent.run_id)[0]["receipt"]["artifacts"][0]
+    params = {
+        "employee_id": WORKBOOK_READER,
+        "task": "回读已验证的答题副本",
+        "input": {"file_path": artifact["uri"]},
+    }
+    with monkeypatch.context() as injection:
+        injection.setattr(
+            tool_executor,
+            "_validate_local_mutation_input",
+            lambda *_args: {"success": False, "error_code": "tool_unavailable"},
+        )
+        rejected = state.invoke("answer-readback", params)
+    assert rejected["status"] in {"failed", "blocked"}
+    failed = state.repository.get(rejected["run_id"])
+    assert execution_result_proven_not_executed(failed.steps[0].output), failed.error
+    original_reader = failed.tool_calls[0].to_dict()
+    arguments = _revision_arguments(
+        state,
+        failed,
+        "answer-readback",
+        [
+            ("inspect", {**params, "input": {"upload_id": state.upload["upload_id"]}}),
+            ("readback", params),
+        ],
+    )
+    monkeypatch.setattr(
+        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
+        lambda: SimpleNamespace(notify=lambda: None),
+    )
+    submitted = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
+    assert submitted["revision_committed"] is True
+    completed = state.bridge.orchestrator.execute_dispatched_run(failed.run_id)
+    assert completed.status == "completed", completed.error
+    assert completed.tool_calls[0].to_dict() == original_reader
+    assert len(completed.tool_calls) == 3
+    rows = state.store.receipt_snapshot(state.parent.run_id)
+    contract = state.repository.get(state.parent.run_id).metadata["runtime_goal_contract"]
+    snapshot = goal_evidence_snapshot(contract, rows, "副本已回读")
+    sources = runtime_file_evidence(contract, snapshot) or {}
+    assert completed.run_id in sources
+    source = sources[completed.run_id]
+    assert source["origin"] == "verified_workbook_readback"
+    readback_artifact = next(
+        item for item in completed.artifacts if item.metadata.get("sha256") == source["sha256"]
+    )
+    assert (
+        hashlib.sha256(
+            read_verified_run_file(completed.run_id, readback_artifact.to_dict())
+        ).hexdigest()
+        == source["sha256"]
+    )
+    assert '"ref":"C2","value":null,"formula":"=B2*2"' in source["text"]
+    # The other successful reader inspected the unchanged upload, which cannot
+    # become evidence of the output file if the exact readback is unavailable.
+    corrupted = copy.deepcopy(snapshot)
+    row = next(item for item in corrupted["evidence"] if item["evidence_id"] == completed.run_id)
+    readback = next(item for item in row["receipt"]["tool_calls"] if item["node_id"] == "readback")
+    readback["params"]["input"] = {"upload_id": state.upload["upload_id"]}
+    assert completed.run_id not in (runtime_file_evidence(contract, corrupted) or {})
+    assert state.repository.get(state.parent.run_id).status == "running"
+    _complete_workbook_goal(state, monkeypatch, written_id=written.run_id, read_id=completed.run_id)
```

