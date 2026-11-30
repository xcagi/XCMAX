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
