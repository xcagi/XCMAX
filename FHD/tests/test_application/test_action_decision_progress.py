"""Original-goal decisions survive restart without fabricated progress or new budgets."""

import asyncio
import copy

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.react_progress import (
    CONTROL_KEY,
    admit_turn,
    ensure_control,
    observe_review,
    receipt_facts,
)
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, review
from tests.fixtures.xiaox_runtime import Store, Transport, completed, receipt
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_xiaox_binding import make_binding


def stalled_run(*, calls=24):
    store = Store()
    run = store.run
    run.metadata["runtime_goal_verification"] = {
        "status": "needs_work",
        "review": review(
            goal(run.message, goal_id="original", kind="write", status="unmet", evidence_ids=[])
        ),
    }
    metadata = {"runtime_config": {"max_model_calls": calls}}
    ensure_control(run, metadata, [])
    return run, metadata


def test_new_words_and_call_ids_are_not_business_progress():
    run, metadata = stalled_run()
    for i in range(3):
        assert admit_turn(run, metadata, []) == ""
        outcome = observe_review(run, metadata, [], f"new narration {i}")
    assert outcome == "action_no_progress"
    assert metadata[CONTROL_KEY]["turns"] == 3
    restored = copy.deepcopy(metadata)
    assert admit_turn(run, restored, []) == "action_no_progress"
    assert restored == metadata


def test_alternating_unmet_goals_cannot_manufacture_progress():
    run, metadata = stalled_run()
    stops = []
    for index in range(6):
        run.metadata["runtime_goal_verification"] = {
            "status": "needs_work",
            "review": review(
                *[
                    goal(
                        run.message,
                        goal_id=f"part-{part}",
                        kind="reply",
                        status="unmet" if part == index % 2 else "satisfied",
                        evidence_ids=[] if part == index % 2 else ["response"],
                    )
                    for part in range(2)
                ]
            ),
        }
        stops.append(observe_review(run, metadata, [], "the same candidate answer"))
    assert "action_no_progress" in stops
    assert metadata[CONTROL_KEY]["stagnant"] == 3


def test_rewording_an_unmet_reply_is_not_verified_progress():
    run, metadata = stalled_run()
    run.metadata["runtime_goal_verification"]["review"] = review(
        goal(run.message, goal_id="original", kind="reply", status="unmet", evidence_ids=[])
    )
    for index in range(3):
        stop = observe_review(run, metadata, [], f"different unverified narration {index}")
    assert stop == "action_no_progress"


def test_verified_changed_business_output_resets_stagnation_not_turns():
    run, metadata = stalled_run()
    admit_turn(run, metadata, [])
    observe_review(run, metadata, [], "still working")
    row = receipt()
    ensure_control(run, metadata, [row])
    assert metadata[CONTROL_KEY]["stagnant"] == 0
    assert metadata[CONTROL_KEY]["turns"] == 1
    renamed = copy.deepcopy(row)
    renamed["call_id"] = "different-call"
    renamed["child_run_id"] = renamed["receipt"]["run_id"] = "new-child"
    renamed["child_task_id"] = renamed["receipt"]["task_id"] = "new-task"
    assert receipt_facts([row]) == receipt_facts([renamed])
    renamed["receipt"]["tool_calls"][0]["output"]["row_count"] = 4
    assert receipt_facts([row]) != receipt_facts([renamed])


@pytest.mark.parametrize("state", ["unknown", "waiting_user", "running", "failed"])
def test_unverified_or_waiting_outcomes_never_manufacture_progress(state):
    row = receipt(status=state, verified=False, success=False)
    assert receipt_facts([row]) == []


def test_real_new_answer_can_clear_stagnation_but_cannot_raise_original_budget():
    run, metadata = stalled_run(calls=3)
    for _ in range(3):
        admit_turn(run, metadata, [])
        observe_review(run, metadata, [], "same")
    run.add_event("runtime.input_answered", data={"answer": "use the original warehouse"})
    ensure_control(run, metadata, [])
    assert metadata[CONTROL_KEY]["stagnant"] == 0
    assert admit_turn(run, metadata, []) == "action_budget_exhausted"
    assert metadata[CONTROL_KEY]["turns"] == 3


def test_sql_restart_keeps_turn_admission_and_original_limit(trusted_actor):
    actor = trusted_actor()
    store, run, _ = make_binding(actor, runtime_config={"max_model_calls": 2})
    for _ in range(2):
        store.update(run.run_id, lambda current, metadata: admit_turn(current, metadata, []))
    restored = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    denied = []
    restored.update(
        run.run_id, lambda current, metadata: denied.append(admit_turn(current, metadata, []))
    )
    assert denied == ["action_budget_exhausted"]
    saved = store.repository.get(run.run_id)
    assert saved.metadata["xiaox_runtime"][CONTROL_KEY]["turns"] == 2
    assert (
        len([event for event in saved.events if event.event_type == "runtime.action.turn_admitted"])
        == 2
    )


def test_freeze_before_execution_blocks_first_result_action_downgrade(setup_runtime):
    invoke, _ = setup_runtime
    store = Store()
    store.run.message = "整理销售数据"
    store.intent_review = review(
        goal(store.run.message, goal_id="original", kind="write", status="unmet", evidence_ids=[])
    )
    store.reviews = [
        review(goal(store.run.message, goal_id="original", kind="reply", evidence_ids=["response"]))
    ]
    transport = Transport(store, completed("已经全部处理好了。"))
    result = asyncio.run(invoke(store, transport))
    assert not result["ok"] and not result["business_completed"]
    assert store.run.metadata["runtime_action_obligations"]["goals"][0]["kind"] == "write"
    assert "required_goals" in transport.inputs[0]
    assert "action_obligation_changed" in str(result["goal_coverage"]["errors"])


def test_plain_reply_still_completes_without_business_tools(setup_runtime):
    invoke, _ = setup_runtime
    store = Store()
    result = asyncio.run(invoke(store, Transport(store), completion_mode="reply"))
    assert result["ok"] and result["reply_completed"]
    assert store.rows == []
    assert store.run.metadata["runtime_action_obligations"]["goals"][0]["kind"] == "reply"


def test_missing_intent_information_waits_before_sdk_or_business_execution(setup_runtime):
    invoke, _ = setup_runtime
    store = Store()
    store.intent_review = review(
        goal(store.run.message, kind="write", status="unmet", evidence_ids=[])
    )
    store.intent_review["uncovered_sources"] = ["请指定需要修改的销售记录范围"]
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport))
    assert result["needs_user_input"] and not result["ok"]
    assert "销售记录范围" in result["clarification_question"]
    assert transport.inputs == [] and store.rows == []
    assert store.run.metadata[JOB_KEY]["phase"] == "intent"


def test_failed_intent_upgrade_cannot_resume_or_accept_a_pending_old_result(setup_runtime):
    invoke, _ = setup_runtime
    store = Store()
    assert asyncio.run(invoke(store, Transport(store), completion_mode="reply"))["ok"]
    store.run.metadata.pop("runtime_action_obligations")
    report = store.run.metadata["runtime_goal_verification"]
    report.pop("action_obligations")
    report["report_digest"] = canonical_digest(
        {key: value for key, value in report.items() if key != "report_digest"}
    )
    original = copy.deepcopy(store.run.metadata[JOB_KEY])
    store.run.metadata[JOB_KEY].update(state="pending", report_digest=report["report_digest"])
    store.run.status = "blocked"
    store.intent_review = review(
        goal(store.run.message, kind="reply", status="unmet", evidence_ids=[]),
        violations=["目标中存在相互冲突的要求"],
    )
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    assert not result["ok"] and not result["business_completed"]
    assert result["needs_user_input"] and transport.inputs == []
    job = store.run.metadata[JOB_KEY]
    assert job["phase"] == "intent" and job["resume_candidate"]["output"] == original["output"]
    assert "runtime_action_obligations" not in store.run.metadata
