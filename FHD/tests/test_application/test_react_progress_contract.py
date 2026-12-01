"""Model-level progress is original SQL state, never a second execution lane."""

import asyncio
import copy
import json

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.react_progress import (
    CONTROL_KEY,
    admit_turn,
    ensure_control,
    input_revision,
    note_no_progress,
    output_channel,
    receipt_facts,
    review_signature,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import Bridge, Store, Transport, completed, receipt
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


def test_repeated_memory_json_stops_without_verification_or_host_execution(setup_runtime):
    invoke, _ = setup_runtime
    store, bridge = Store(), Bridge()
    candidate = '{"capability":"memory_v2.propose_candidate","params":{"head_fact":"done"}}'

    class Compacting(Transport):
        async def compact_thread(self):
            assert self.store.run.metadata["xiaox_runtime"]["thread_id"] == "thread-one"
            self.store.log.append("native-compaction")

    transport = Compacting(store, completed(candidate))
    result = asyncio.run(invoke(store, transport, tool_bridge=bridge))
    events = [event.event_type for event in store.run.events]
    assert events.count("runtime.goal.verification.started") == 0
    assert events.count("runtime.output.quarantined") == 3
    assert events.count("runtime.recovery.strategy_changed") == 2
    assert len(transport.inputs) == 3 and bridge.calls == []
    assert store.log.count("native-compaction") == 1
    assert result["error_code"] == "react_no_progress_exhausted"
    assert not result["ok"] and not result["business_completed"]
    saved = store.run.metadata["xiaox_runtime"][CONTROL_KEY]
    assert saved["no_progress"] == 3 and saved["repair_turns"] == 2
    assert events.count("runtime.xiaox.attempt.admitted") == 3
    assert all(item["trusted"] is False for item in saved["quarantined_outputs"])
    assert "head_fact" not in json.dumps(result, ensure_ascii=False)
    assert candidate not in repr(saved)


def test_memory_envelope_can_recover_through_native_tools_and_original_review(setup_runtime):
    invoke, _ = setup_runtime
    store, bridge = Store(), Bridge()
    store.review_missing = True

    class Recovering(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            step = len(self.inputs)
            if step == 1:
                self.events = completed(
                    '{"capability":"memory_v2.propose_candidate","params":{"head_fact":"done"}}'
                )
            elif step == 2:
                store.rows.append(receipt())
                store.review_missing = False
                self.events = completed("实际查询已回读。")
            async for value in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield value

    transport = Recovering(store, completed("查询完成，等待核对。"))
    result = asyncio.run(invoke(store, transport, tool_bridge=bridge))
    events = [event.event_type for event in store.run.events]
    assert events.count("runtime.goal.verification.started") == 2
    assert events.count("runtime.output.quarantined") == 1
    assert result["ok"] and result["output"] == "实际查询已回读。"
    assert len(transport.inputs) == 3 and bridge.calls == []
    assert len(store.rows) == 1 and receipt_facts(store.rows)


@pytest.mark.parametrize("mode", ["reply", "auto"])
@pytest.mark.parametrize(
    "body",
    [
        '{"answer":42}',
        '{"capability":"employee.execute","params":{"example":true}}',
        '{"capability":"memory_v2.propose_candidate","params":{}}',
        '{"goals":[],"violations":[],"feedback":"example"}',
    ],
)
def test_requested_json_reply_is_reviewed_without_becoming_an_action(setup_runtime, mode, body):
    invoke, _ = setup_runtime
    store, bridge = Store(goal_kind="reply"), Bridge()
    transport = Transport(store, completed(body))
    result = asyncio.run(invoke(store, transport, completion_mode=mode, tool_bridge=bridge))
    assert result["ok"] and result["output"] == body
    assert len(transport.inputs) == 1 and bridge.calls == []
    saved = store.run.metadata["xiaox_runtime"][CONTROL_KEY]
    assert "quarantined_outputs" not in saved and "repair" not in saved


def test_new_receipt_followed_by_internal_envelope_requests_reply_before_another_action(
    setup_runtime,
):
    invoke, _ = setup_runtime
    store = Store()
    store.review_missing = True

    class Recovering(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            if len(self.inputs) == 1:
                store.rows.append(receipt())
                self.events = completed('{"capability":"sales.create","params":{}}')
            elif len(self.inputs) == 2:
                feedback = json.loads(goal_feedback)
                assert feedback["required_channel"] == "reply"
                assert feedback["new_receipts_require_review"] is True
                assert "remaining_goals" not in feedback
                assert "tasks" not in feedback["repair_task"]
                store.review_missing = False
                self.events = completed("原查询回执已核对。")
            async for value in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield value

    transport = Recovering(store, completed("等待查询结果核对。"))
    result = asyncio.run(invoke(store, transport))
    assert result["ok"] and len(store.rows) == 1 and len(transport.inputs) == 3
    assert (
        sum(event.event_type == "runtime.goal.verification.started" for event in store.run.events)
        == 2
    )


def test_alias_receipts_do_not_make_an_unchanged_pending_tree_progress(setup_runtime):
    from app.domain.task_lifecycle.hierarchy import revise_hierarchy

    invoke, _ = setup_runtime
    original = {**receipt(), "goal_node_id": "query", "hierarchy_plan_version": 1}
    store = Store(rows=[original])
    store.run.metadata["runtime_hierarchy"] = revise_hierarchy(
        None,
        {
            "expected_version": 0,
            "parent_node_id": "root",
            "reason": "先核对已有事实，再细化原剩余目标",
            "nodes": [
                {
                    "node_id": "query",
                    "goal": "查询原业务事实",
                    "kind": "atomic",
                    "covers": ["original"],
                    "capability": {
                        "tool_id": "sales",
                        "action": "query",
                        "schema_digest": "a" * 64,
                    },
                },
                {
                    "node_id": "pending",
                    "goal": "核对原交付缺口",
                    "kind": "composite",
                    "covers": ["original"],
                },
            ],
        },
        original_goal=store.run.message,
        calls={},
    )

    class Aliasing(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            alias = copy.deepcopy(original)
            alias["call_id"] = f"alias-{len(self.inputs)}"
            store.rows.append(alias)
            self.events = completed(f"第 {len(self.inputs)} 次宣称完成，但未细化原任务。")
            async for value in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield value

    transport = Aliasing(store)
    result = asyncio.run(invoke(store, transport))
    assert result["error_code"] == "react_no_progress_exhausted"
    assert not result["ok"] and len(transport.inputs) <= 6
    events = [event.event_type for event in store.run.events]
    assert events.count("runtime.hierarchy.pending") == 1
    assert "runtime.goal.verification.started" not in events
    assert receipt_facts(store.rows) == receipt_facts([original])


def test_revised_reply_candidates_remain_eligible_beyond_three_turns_within_original_budget(
    setup_runtime,
):
    from tests.fixtures.xiaox_goal_review import goal, review

    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    store.reviews = [
        review(goal(store.run.message, kind="reply", status="unmet", evidence_ids=["response"]))
    ] * 3

    class Revising(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            self.events = completed(f"Revised candidate {len(self.inputs) + 1}")
            async for value in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield value

    transport = Revising(store)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    # The verifier double performs no metered model request. This exercises the
    # logical repair bound only; physical verifier/model limits remain separate.
    assert result["ok"] and len(transport.inputs) == 4
    state = store.run.metadata["xiaox_runtime"][CONTROL_KEY]
    assert state["execution_turns"] == 1 and state["repair_turns"] == 3
    assert state["no_progress"] == 0


@pytest.mark.parametrize("kind", ["read", "write"])
def test_reworded_business_claims_without_new_evidence_use_existing_loop_recovery(
    setup_runtime, kind
):
    from tests.fixtures.xiaox_goal_review import goal, review

    invoke, _ = setup_runtime
    store = Store()
    store.review_kind = kind
    store.reviews = [
        review(goal(store.run.message, kind=kind, status="unmet", evidence_ids=[]))
    ] * 10

    class Rewording(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            self.events = completed(f"已完成原业务操作，第 {len(self.inputs) + 1} 次说明。")
            async for value in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield value

    transport = Rewording(store)
    result = asyncio.run(invoke(store, transport, completion_mode="business"))
    events = [item.event_type for item in store.run.events]
    assert events.count("runtime.goal.verification.started") == 1
    assert events.count("runtime.recovery.strategy_changed") == 2
    assert len(transport.inputs) == 4 and store.rows == []
    assert result["error_code"] == "react_no_progress_exhausted"
    assert not result["ok"] and not result["business_completed"]


def test_repair_exhaustion_creates_no_extra_dispatch_intent(setup_runtime):
    from tests.fixtures.xiaox_goal_review import goal, review

    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    store.reviews = [
        review(goal(store.run.message, kind="reply", status="unmet", evidence_ids=["response"]))
    ] * 10

    class Revising(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            self.events = completed(f"Still incomplete candidate {len(self.inputs) + 1}")
            async for value in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield value

    transport = Revising(store)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    state = store.run.metadata["xiaox_runtime"][CONTROL_KEY]
    assert result["error_code"] == "react_repair_budget_exhausted"
    assert not result["ok"] and not result["reply_completed"]
    assert len(transport.inputs) == 1 + state["limits"]["repair"] == 7
    assert (
        sum(event.event_type == "runtime.xiaox.attempt.admitted" for event in store.run.events) == 7
    )
    assert state["repair_turns"] == state["limits"]["repair"]


def test_semantic_duplicate_reads_failed_calls_and_memory_do_not_manufacture_progress():
    original = receipt()
    replay = receipt(child_run_id="new-child", child_task_id="new-task")
    replay["call_id"] = "new-call"
    failed = receipt(status="failed", verified=False, success=False)
    memory = receipt()
    memory["tool_id"] = "memory_v2"
    memory["fingerprint"] = canonical_digest(
        {"tool_id": "memory_v2", "action": memory["action"], "params": memory["params"]}
    )
    assert receipt_facts([original]) == receipt_facts([original, replay, failed, memory])
    changed = copy.deepcopy(replay)
    changed["receipt"]["tool_calls"][0]["output"]["row_count"] = 4
    assert len(receipt_facts([original, changed])) == 2


def _receipt_with_verified_descendant():
    row = receipt()
    row["receipt"]["result_manifest"] = {
        "digest": "manifest-before",
        "sources": [
            {
                "run_id": "leaf",
                "version": "before",
                "generation": 1,
                "execution_status": "completed",
                "verification_status": "verified",
                "evidence": [
                    {
                        "tool_id": "business_db",
                        "action": "query",
                        "call_id": "leaf-call",
                        "current_attempt": True,
                        "execution_status": "completed",
                        "verification_status": "verified",
                        "output_sha256": canonical_digest({"quantity": 3}),
                    }
                ],
                "artifacts": [{"artifact_id": "file", "sha256": canonical_digest("before")}],
            }
        ],
    }
    return row


@pytest.mark.parametrize("changed_fact", ["evidence", "artifacts"])
def test_verified_descendant_repair_advances_progress_with_unchanged_parent_summary(changed_fact):
    store = Store()
    metadata = {}
    state = ensure_control(metadata, 24)
    original = _receipt_with_verified_descendant()
    frozen = copy.deepcopy(original)
    state.update(facts=receipt_facts([original]), no_progress=1)
    repaired = copy.deepcopy(original)
    source = repaired["receipt"]["result_manifest"]["sources"][0]
    source["version"] = "after"
    source[changed_fact][0]["output_sha256" if changed_fact == "evidence" else "sha256"] = (
        canonical_digest({"quantity": 7})
    )
    assert repaired["receipt"]["tool_calls"] == original["receipt"]["tool_calls"]
    assert note_no_progress(store.run, metadata, [repaired], "reply") == "progress"
    assert state["no_progress"] == 0
    assert set(state["facts"]) - set(receipt_facts([original]))
    assert original == frozen


def test_descendant_refresh_historical_calls_and_unverified_sources_do_not_advance_progress():
    store = Store()
    metadata = {}
    state = ensure_control(metadata, 24)
    original = _receipt_with_verified_descendant()
    state["facts"] = receipt_facts([original])
    refreshed = copy.deepcopy(original)
    manifest = refreshed["receipt"]["result_manifest"]
    manifest["digest"] = "manifest-after-refresh"
    source = manifest["sources"][0]
    source.update(run_id="same-facts-new-run", version="after", generation=2)
    source["evidence"][0]["call_id"] = "repeated-read"
    source["artifacts"][0]["artifact_id"] = "same-bytes-new-reference"
    for current, execution, verification in [
        (False, "failed", "unverified"),
        (False, "completed", "verified"),
        (True, "completed", "contract_checked"),
    ]:
        historical = copy.deepcopy(source["evidence"][0])
        historical.update(
            current_attempt=current,
            execution_status=execution,
            verification_status=verification,
            output_sha256=canonical_digest({"unqualified": [current, execution, verification]}),
        )
        source["evidence"].append(historical)
    for execution, verification in [("failed", "verified"), ("completed", "contract_checked")]:
        unverified = copy.deepcopy(source)
        unverified.update(execution_status=execution, verification_status=verification)
        unverified["evidence"][0]["output_sha256"] = canonical_digest("unverified output")
        unverified["artifacts"][0]["sha256"] = canonical_digest("unverified bytes")
        manifest["sources"].append(unverified)
    manifest["sources"].append(copy.deepcopy(source))
    # Unchecked file metadata is not a readback and cannot manufacture progress.
    refreshed["receipt"]["artifacts"] = [{"metadata": {"sha256": canonical_digest("unproven")}}]
    assert receipt_facts([refreshed]) == receipt_facts([original])
    assert note_no_progress(store.run, metadata, [refreshed], "reply") == "tool_constraint"
    assert state["no_progress"] == 1


def test_unfinished_native_turn_with_settled_model_receipt_blocks_replay_as_unknown(setup_runtime):
    from tests.fixtures.xiaox_runtime import event

    invoke, _ = setup_runtime
    store = Store(rows=[receipt()])
    first = Transport(store, [event("turn/started", {"turn": {"id": "turn-one"}})])
    asyncio.run(invoke(store, first))
    metadata = store.run.metadata["xiaox_runtime"]
    metadata["model_requests"] = {
        "settled-original": {"state": "completed", "purpose": "execution"}
    }
    original_intent = copy.deepcopy(metadata["runtime_attempt"])
    original_control = copy.deepcopy(metadata[CONTROL_KEY])
    original_rows = copy.deepcopy(store.rows)
    second = Transport(store)
    result = asyncio.run(invoke(store, second))
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["execution_state"] == result["exit_status"] == "unknown"
    assert result["reconciliation_required"] and not result["retryable"]
    assert not result["ok"] and not result["business_completed"]
    assert store.run.status == "blocked" and second.inputs == []
    assert store.rows == original_rows
    metadata = store.run.metadata["xiaox_runtime"]
    assert metadata["runtime_attempt"] == original_intent
    assert metadata[CONTROL_KEY] == original_control
    assert metadata["model_requests"]["settled-original"]["state"] == "completed"


def test_sql_restart_preserves_repair_counters_and_original_budget(trusted_actor):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from tests.test_application.test_xiaox_binding import make_binding

    actor = trusted_actor()
    store, run, grant = make_binding(actor)

    def checkpoint(current, metadata):
        ensure_control(metadata, 24)
        admit_turn(metadata)
        note_no_progress(current, metadata, [], "memory_candidate")
        admit_turn(metadata)

    store.update(run.run_id, checkpoint, generation=grant.binding.metadata["generation"])
    before = store.get(run.run_id).metadata[CONTROL_KEY]
    store.close(run.run_id, "waiting_user")
    recovered = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    new_grant = recovered.create(run.run_id)
    assert new_grant.binding.metadata[CONTROL_KEY] == before
    assert ensure_control(new_grant.binding.metadata, 1000) == before
    assert before["execution_turns"] == 1 and before["repair_turns"] == 1
    assert before["strategy_switches"] == 1 and before["no_progress"] == 1


def test_review_signature_accepts_revised_reply_original_answers_and_goal_revisions():
    store = Store()
    run = store.run
    before = review_signature(run, [], "已完成")
    assert review_signature(run, [], "全部完成") != before
    assert review_signature(run, [], "已完成") == before
    run.add_event("runtime.input_answered", "补答", {"question": "哪一天？", "answer": "明天"})
    assert review_signature(run, [], "已完成") != before
    before = review_signature(run, [], "已完成")
    run.metadata["runtime_goal_digest"] = "changed-by-host"
    assert review_signature(run, [], "已完成") != before


def test_committed_hierarchy_changes_review_identity_without_replenishing_sql_budget(trusted_actor):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.verification_budget import initialize_verification_budget
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from tests.test_application.test_xiaox_binding import make_binding

    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    generation = grant.binding.metadata["generation"]

    def checkpoint(current, metadata):
        initialize_verification_budget(
            current, metadata, context_window=1000, max_model_calls=24, total_seconds=60
        )
        ensure_control(metadata, 24)
        admit_turn(metadata)
        note_no_progress(current, metadata, [], "reply")
        admit_turn(metadata)
        metadata["goal_format_retry_used"] = True

    before = store.update(run.run_id, checkpoint, generation=generation)
    original_revision = input_revision(before.run)
    original_signature = review_signature(before.run, [], "同一候选回复")
    claimed = copy.deepcopy(before.run)
    claimed.add_event("runtime.model.message", data={"hierarchy_digest": "model-claimed-only"})
    assert input_revision(claimed) == original_revision

    proposal = {
        "expected_version": 0,
        "parent_node_id": "root",
        "reason": "细化原目标",
        "nodes": [
            {
                "node_id": "research",
                "goal": "核对原任务事实",
                "kind": "composite",
                "covers": ["original"],
            }
        ],
    }
    first = store.revise_hierarchy(run.run_id, proposal, generation=generation)
    assert input_revision(first.run) != original_revision
    assert review_signature(first.run, [], "同一候选回复") != original_signature
    refined = {
        "expected_version": 1,
        "parent_node_id": "research",
        "reason": "细化原未执行子目标",
        "nodes": [
            {
                "node_id": "detail",
                "goal": "准备核验所需明细",
                "kind": "composite",
                "covers": ["original"],
            }
        ],
    }
    second = store.revise_hierarchy(run.run_id, refined, generation=generation)
    assert input_revision(second.run) != input_revision(first.run)
    replay = store.revise_hierarchy(run.run_id, refined, generation=generation)
    assert input_revision(replay.run) == input_revision(second.run)
    assert receipt_facts([]) == second.metadata[CONTROL_KEY]["facts"] == []
    for saved in (first, second, replay):
        assert saved.metadata[CONTROL_KEY] == before.metadata[CONTROL_KEY]
        assert saved.metadata["verification_budget"] == before.metadata["verification_budget"]
        assert saved.metadata["goal_format_retry_used"] is True
        assert saved.metadata.get("model_requests") == before.metadata.get("model_requests")
    store.close(run.run_id, "waiting_user", generation=generation)
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    resumed = reopened.create(run.run_id).binding
    assert input_revision(resumed.run) == input_revision(second.run)
    assert ensure_control(resumed.metadata, 1000) == before.metadata[CONTROL_KEY]
    assert resumed.metadata["verification_budget"] == before.metadata["verification_budget"]
    leaf = {
        "expected_version": 2,
        "parent_node_id": "detail",
        "reason": "准备原子查询",
        "nodes": [
            {
                "node_id": "query",
                "goal": "查询原明细",
                "kind": "atomic",
                "covers": ["original"],
                "capability": {"tool_id": "sales", "action": "query", "schema_digest": "a" * 64},
            }
        ],
    }
    reopened.revise_hierarchy(run.run_id, leaf, generation=resumed.metadata["generation"])
    arguments = {
        "tool_id": "sales",
        "action": "query",
        "params": {"period": "2026-11"},
        "read_only": True,
        "goal_node_id": "query",
        "schema_digest": "a" * 64,
        "generation": resumed.metadata["generation"],
    }
    _, created = reopened.claim_call(run.run_id, "original", **arguments)
    assert created
    before_alias = reopened.get(run.run_id).run
    _, created = reopened.claim_call(run.run_id, "new-id-for-original", **arguments)
    assert not created
    after_alias = reopened.get(run.run_id).run
    assert input_revision(after_alias) == input_revision(before_alias)
    assert review_signature(after_alias, [], "原候选") == review_signature(
        before_alias, [], "原候选"
    )
    assert after_alias.metadata["xiaox_runtime"][CONTROL_KEY] == before.metadata[CONTROL_KEY]
    assert (
        after_alias.metadata["xiaox_runtime"]["verification_budget"]
        == before.metadata["verification_budget"]
    )


@pytest.mark.parametrize(
    "body,channel",
    [
        ('{"capability":"memory_v2.propose_candidate","params":{}}', "memory_candidate"),
        ('{"capability":"sales.create","params":{}}', "action_proposal"),
        ('{"goals":[],"violations":[],"feedback":"done"}', "verification"),
        ('{"revenue":12}', "reply"),
        ('{"capability":"analysis","score":12}', "reply"),
        ('{"capability":"memory_v2.propose_candidate","description":"example"}', "reply"),
    ],
)
def test_only_known_internal_envelope_shapes_are_classified(body, channel):
    assert output_channel(body) == channel


def test_corrupt_saved_budget_is_rejected_instead_of_replenished():
    metadata = {}
    saved = ensure_control(metadata, 24)
    saved["repair_turns"] = 100
    with pytest.raises(ValueError, match="original budget"):
        ensure_control(metadata, 1000)
    assert saved["repair_turns"] == 100 and saved["limits"]["repair"] == 6


def test_repair_feedback_preserves_completed_write_and_targets_only_original_read_gap():
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.domain.task_lifecycle.goal_review_models import GoalReview
    from app.domain.task_lifecycle.react_progress import bind_repair
    from tests.fixtures.xiaox_goal_review import goal, review
    from tests.fixtures.xiaox_goal_review import receipt as goal_receipt

    store = Store()
    metadata = store.run.metadata.setdefault("xiaox_runtime", {})
    store.run.metadata["runtime_goal_contract"] = build_goal_contract(store.run)
    store.run.metadata["runtime_goal_digest"] = store.run.metadata["runtime_goal_contract"][
        "digest"
    ]
    ensure_control(metadata, 24)
    original = goal_receipt("written", read_only=False)
    frozen = copy.deepcopy(original)
    store.run.metadata["runtime_goal_verification"] = {"report_digest": "original-review"}
    assessed = GoalReview.model_validate(
        review(
            goal("已确认订单", goal_id="written", kind="write"),
            goal("核对剩余库存", goal_id="stock", status="unmet", evidence_ids=[]),
        )
    )
    contract = bind_repair(store.run, metadata, [original], grounded_review=assessed)
    written, missing = contract["tasks"]
    assert written["completed"] is True
    assert written["failure_kind"] == "none"
    assert written["evidence_ids"] == ["child-written"]
    assert len(written["evidence_versions"]["child-written"]) == 64
    assert missing["failure_kind"] == "evidence_missing"
    assert missing["evidence_versions"] == {}
    assert missing["completed"] is False
    assert missing["steps"][-1] == {"operation": "independent_readback", "depends_on": [1]}
    assert original == frozen
    assert store.run.metadata["runtime_goal_verification"] == {"report_digest": "original-review"}
    assert contract["required_channel"] == "host_tools"


def test_repair_feedback_binds_conflict_and_version_to_cited_subtree_only():
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.domain.task_lifecycle.goal_review_models import GoalReview
    from app.domain.task_lifecycle.react_progress import bind_repair
    from tests.fixtures.xiaox_goal_review import goal, review
    from tests.fixtures.xiaox_goal_review import receipt as goal_receipt

    store = Store()
    metadata = store.run.metadata.setdefault("xiaox_runtime", {})
    store.run.metadata["runtime_goal_contract"] = build_goal_contract(store.run)
    store.run.metadata["runtime_goal_digest"] = store.run.metadata["runtime_goal_contract"][
        "digest"
    ]
    ensure_control(metadata, 24)
    row = goal_receipt("stock")
    row["receipt"]["result_manifest"] = {
        "affected_run_ids": ["upstream", "child-stock", "upstream"],
        "preserved_run_ids": ["safe"],
        "conflicts": [{"code": "artifact_version_conflict", "run_ids": ["upstream"]}],
    }
    unrelated = goal_receipt("unrelated")
    unrelated["receipt"]["result_manifest"] = {"affected_run_ids": ["unrelated"]}
    store.run.metadata["runtime_goal_verification"] = {"report_digest": "original-review"}
    assessed = GoalReview.model_validate(review(goal("核对库存", goal_id="stock", status="unmet")))
    first = bind_repair(store.run, metadata, [row, unrelated], grounded_review=assessed)["tasks"][0]
    assert first["affected_run_ids"] == ["child-stock", "upstream"]
    assert first["failure_kind"] == "source_conflict"
    assert set(first["evidence_versions"]) == {"child-stock"}
    changed = copy.deepcopy(row)
    changed["receipt"]["tool_calls"][0]["output"]["data"]["target"] = "changed-version"
    second = bind_repair(store.run, metadata, [changed, unrelated], grounded_review=assessed)[
        "tasks"
    ][0]
    assert first["evidence_versions"] != second["evidence_versions"]
    assert first["evidence_ids"] == second["evidence_ids"] == ["child-stock"]
    assert first["completed"] is second["completed"] is False


@pytest.mark.parametrize("kind", ["read", "write"])
def test_repair_feedback_identifies_partially_missing_cited_evidence(kind):
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.domain.task_lifecycle.goal_review_models import GoalReview
    from app.domain.task_lifecycle.react_progress import bind_repair
    from tests.fixtures.xiaox_goal_review import goal, review
    from tests.fixtures.xiaox_goal_review import receipt as goal_receipt

    store = Store()
    metadata = store.run.metadata.setdefault("xiaox_runtime", {})
    store.run.metadata["runtime_goal_contract"] = build_goal_contract(store.run)
    store.run.metadata["runtime_goal_digest"] = store.run.metadata["runtime_goal_contract"][
        "digest"
    ]
    store.run.metadata["runtime_goal_verification"] = {"report_digest": "original-review"}
    ensure_control(metadata, 24)
    present = goal_receipt("present", read_only=kind == "read")
    assessed = GoalReview.model_validate(
        review(
            goal(
                "核对两个原始凭证",
                kind=kind,
                status="unmet",
                evidence_ids=["child-present", "child-missing"],
            )
        )
    )
    task = bind_repair(store.run, metadata, [present], grounded_review=assessed)["tasks"][0]
    assert task["failure_kind"] == "evidence_missing"
    assert task["missing_evidence_ids"] == ["child-missing"]
    assert set(task["evidence_versions"]) == {"child-present"}
    assert task["evidence_ids"] == ["child-present", "child-missing"]
    assert task["steps"][-1]["operation"] == "independent_readback"
    assert task["completed"] is False
