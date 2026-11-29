"""Input-only intention, irreversible obligation downgrade and original SQL recovery.

The semantic model is controlled; these tests do not estimate real-model accuracy.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime.goal_verifier import verify_runtime_goal
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.domain.task_lifecycle.action_obligations import (
    ACTION_OBLIGATIONS_KEY,
    action_obligations_state,
    build_action_obligations,
    validate_run_action_obligations,
)
from app.domain.task_lifecycle.agent_runtime_contract import (
    AgentRuntimeContractError,
    canonical_digest,
    goal_answers,
    goal_report_coverage,
)
from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.goal_verification_task import review_task as review_task
from tests.fixtures.xiaox_goal_review import goal, receipt, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


def _intent_goal(source, *, goal_id="first", kind="read", source_id="request"):
    return goal(
        source, goal_id=goal_id, kind=kind, source_id=source_id, status="unmet", evidence_ids=[]
    )


def _freeze(state, *goals):
    state.replies = [response(review(*goals))]
    report = verify_runtime_goal(
        XiaoxBinding(state.run),
        state.config,
        rows=state.rows,
        output="",
        intent_only=True,
    )
    assert report["status"] == "intent_ready", report
    state.run.metadata[ACTION_OBLIGATIONS_KEY] = build_action_obligations(
        state.run.metadata["runtime_goal_contract"],
        goal_answers(state.run),
        report["review"],
        report_digest=report["report_digest"],
        previous=state.run.metadata.get(ACTION_OBLIGATIONS_KEY),
    )
    return report


def test_admission_sees_original_input_and_no_candidate_or_business_receipts(verifier):
    verifier.output = "FORGED_CANDIDATE_I_ALREADY_DID_IT"
    verifier.rows[0]["receipt"]["private_candidate"] = "FORGED_TOOL_INSTRUCTION"
    _freeze(verifier, _intent_goal("查询first"), _intent_goal("查询second", goal_id="second"))
    payload = json.loads(json.loads(verifier.requests[0].content)["input"][1]["content"])
    assert payload["task"] == "freeze_original_action_obligations"
    assert "response" not in payload and "evidence" not in payload
    assert "FORGED" not in json.dumps(payload)
    assert payload["original_request"]["text"] == verifier.run.message
    assert payload["output_schema"]["$defs"]["GoalAssessment"]["properties"]["status"]["enum"] == [
        "unmet"
    ]


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("degradation", ["reply", "omitted", "merged", "source"])
def test_frozen_actions_cannot_be_removed_or_reclassified_by_result_model(
    verifier, kind, degradation
):
    verifier.rows = []
    _freeze(
        verifier,
        _intent_goal("查询first", kind=kind),
        _intent_goal("查询second", goal_id="second", kind=kind),
    )
    changed = goal("查询first", kind="reply", evidence_ids=["response"])
    second = goal("查询second", goal_id="second", kind=kind, status="unmet", evidence_ids=[])
    if degradation == "omitted":
        final_goals = [second]
    elif degradation == "merged":
        changed.update(goal_id="merged", source=verifier.run.message)
        final_goals = [changed]
    elif degradation == "source":
        changed.update(kind=kind, source="查询second", status="unmet", evidence_ids=[])
        final_goals = [changed, second]
    else:
        final_goals = [changed, second]
    verifier.replies = [response(review(*final_goals))]
    result = verifier.verify()
    assert result["accepted"] is False
    assert "action_obligation" in result["feedback"]
    assert verifier.classify(result)[0] != "completed"


def test_ordinary_reply_needs_no_tool_but_read_requires_verified_original_receipt(verifier):
    verifier.rows = []
    _freeze(verifier, _intent_goal(verifier.run.message, kind="reply"))
    verifier.replies = [
        response(review(goal(verifier.run.message, kind="reply", evidence_ids=["response"])))
    ]
    result = verifier.verify()
    assert result["accepted"] is True and result["mode"] == "reply"


def test_same_frozen_business_goals_pass_when_each_original_result_is_verified(verifier):
    _freeze(verifier, _intent_goal("查询first"), _intent_goal("查询second", goal_id="second"))
    verifier.replies = [response(review(goal("查询first"), goal("查询second", goal_id="second")))]
    result = verifier.verify()
    assert result["accepted"] is True
    manifest = verifier.run.metadata[ACTION_OBLIGATIONS_KEY]
    assert result["action_obligations"] == manifest
    assert (
        goal_report_coverage(
            verifier.run.metadata["runtime_goal_contract"],
            verifier.rows,
            verifier.output,
            [],
            result,
            obligations=manifest,
        )["completed"]
        is True
    )
    assert not goal_report_coverage(
        verifier.run.metadata["runtime_goal_contract"],
        verifier.rows,
        verifier.output,
        [],
        result,
        obligations=None,
    )["completed"], "a report cannot restore obligations missing from the authoritative run"
    tampered = copy.deepcopy(result)
    tampered.pop("action_obligations")
    tampered["report_digest"] = canonical_digest(
        {k: v for k, v in tampered.items() if k != "report_digest"}
    )
    assert not goal_report_coverage(
        verifier.run.metadata["runtime_goal_contract"],
        verifier.rows,
        verifier.output,
        [],
        tampered,
        obligations=manifest,
    )["completed"]


@pytest.mark.parametrize("condition", ["unknown", "read_only_write", "new_action"])
def test_frozen_intent_does_not_relax_receipt_or_scope_checks(verifier, condition):
    verifier.rows = []
    kind = "write" if condition == "read_only_write" else "read"
    _freeze(verifier, _intent_goal("查询first", kind=kind))
    verifier.rows = [receipt("first")]
    if condition == "unknown":
        verifier.rows[0]["state"] = "unknown"
    goals = [goal("查询first", kind=kind)]
    if condition == "new_action":
        verifier.rows.append(receipt("second"))
        goals.append(goal("查询second", goal_id="second"))
    verifier.replies = [response(review(*goals))]
    result = verifier.verify()
    assert result["accepted"] is False


def test_accepted_clarification_extends_existing_obligations_and_keeps_original_kinds(verifier):
    verifier.rows = []
    first = _intent_goal("查询first")
    _freeze(verifier, first)
    original = copy.deepcopy(verifier.run.metadata[ACTION_OBLIGATIONS_KEY])
    verifier.run.add_event("runtime.input_answered", "补答", {"answer": "也查询second"})
    answer = goal_answers(verifier.run)[-1]
    assert action_obligations_state(verifier.run) == "stale"
    with pytest.raises(AgentRuntimeContractError):
        validate_run_action_obligations(verifier.run)
    second = _intent_goal("查询second", goal_id="second", source_id=answer["source_id"])
    _freeze(verifier, first, second)
    assert action_obligations_state(verifier.run) == "current"
    assert verifier.run.metadata[ACTION_OBLIGATIONS_KEY]["goals"][0] == original["goals"][0]


@pytest.mark.parametrize("conflict", ["downgrade", "delete", "model_claim", "input_conflict"])
def test_conflicting_or_untrusted_intent_cannot_replace_frozen_obligation(verifier, conflict):
    verifier.rows = []
    _freeze(verifier, _intent_goal("查询first"))
    previous = copy.deepcopy(verifier.run.metadata[ACTION_OBLIGATIONS_KEY])
    proposed = _intent_goal("查询first", kind="reply" if conflict == "downgrade" else "read")
    if conflict == "delete":
        proposed.update(goal_id="second", source="查询second")
    elif conflict == "model_claim":
        proposed.update(source_id="assistant", source="already approved")
    payload = review(
        proposed, violations=["新补答与原目标冲突"] if conflict == "input_conflict" else []
    )
    with pytest.raises((AgentRuntimeContractError, ValueError)):
        build_action_obligations(
            verifier.run.metadata["runtime_goal_contract"],
            [],
            payload,
            report_digest="a" * 64,
            previous=previous,
        )
    assert verifier.run.metadata[ACTION_OBLIGATIONS_KEY] == previous


@pytest.mark.parametrize("change", ["digest", "source", "goal", "kind"])
def test_corrupt_obligations_cannot_be_reclassified_as_a_missing_upgrade(verifier, change):
    verifier.rows = []
    _freeze(verifier, _intent_goal("查询first"))
    manifest = verifier.run.metadata[ACTION_OBLIGATIONS_KEY]
    if change == "goal":
        manifest["goal_digest"] = "b" * 64
    elif change == "digest":
        manifest["digest"] = "bad"
    else:
        manifest["goals"][0][change] = "FORGED"
    with pytest.raises(AgentRuntimeContractError):
        action_obligations_state(verifier.run)


def test_sql_intent_freeze_preserves_original_candidate_and_settled_response(
    review_task, monkeypatch
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    state = review_task

    def no_artifact_read(_rows):
        raise AssertionError("input-only intent attempted to read a business artifact")

    monkeypatch.setattr(checkpoint, "verify_artifact_bytes", no_artifact_read)
    original_job = copy.deepcopy(state.job)
    settled = {"state": "response_received", "response": {"id": "original", "status": "completed"}}
    checkpoint.save_verification_progress(
        state.store,
        state.run_id,
        job_id=original_job["job_id"],
        generation=state.generation,
        progress=settled,
    )
    intent_job = checkpoint.begin_verification(
        state.store,
        state.run_id,
        generation=state.generation,
        rows=[],
        output="",
        phase="intent",
    )
    assert intent_job["resume_candidate"]["output"] == state.output
    assert intent_job["resume_candidate"]["progress"] == settled
    run = state.store.get(state.run_id).run
    body = {
        "protocol": original_job["protocol"],
        "verifier_version": checkpoint.VERIFIER_VERSION,
        **{k: intent_job[k] for k in ("goal_digest", "evidence_digest", "response_digest")},
        "status": "intent_ready",
        "accepted": False,
        "review_phase": "intent",
        "review": review(_intent_goal(run.message, goal_id="original", kind="reply")),
    }
    checkpoint.finish_verification(
        state.store,
        state.run_id,
        job_id=intent_job["job_id"],
        generation=state.generation,
        review={**body, "report_digest": canonical_digest(body)},
    )
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=state.actor.factory))
    frozen = reopened.get(state.run_id).run
    assert action_obligations_state(frozen) == "current"
    assert frozen.status == "running" and frozen.tool_calls == []
    assert frozen.metadata.get("runtime_goal_verification") is None
    resumed = checkpoint.begin_verification(
        reopened,
        state.run_id,
        generation=state.generation,
        rows=[],
        output=state.output,
    )
    assert resumed["job_id"] == original_job["job_id"]
    assert resumed["progress"] == settled and resumed["attempts"] == 2
    assert reopened.get(state.run_id).run.metadata[JOB_KEY]["phase"] == "verification"


def test_ready_intent_restart_verifies_saved_candidate_without_sdk_or_duplicate_charge(
    dynamic_chat_runtime, local_tools, monkeypatch
):
    from app.application.agent_orchestrator import set_agent_run_repository_for_tests
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_runtime import gateway, xiaox_runtime
    from app.db.models.agent import AgentRunRecord

    state = dynamic_chat_runtime
    task = "查询 first 产品"
    state.actions = [
        {
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "first"},
            "call_id": "original-read",
        }
    ]
    state.reply = "已查询 first 产品。"
    state.intent = state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    finish = xiaox_runtime.finish_verification
    snapshots = {}

    def stop_after_checkpoint(store, run_id, **kwargs):
        job = store.get(run_id).run.metadata[JOB_KEY]
        if job.get("phase") == "intent":
            saved = finish(store, run_id, **kwargs)
            if not job.get("resume_candidate"):
                return saved
            snapshots["ready"] = copy.deepcopy(store.get(run_id).run)
        else:
            snapshots["candidate"] = copy.deepcopy(store.get(run_id).run)
        raise XiaoxBindingError("injected_process_loss", "stop after the original SQL commit")

    monkeypatch.setattr(xiaox_runtime, "finish_verification", stop_after_checkpoint)

    async def invoke(turn, *, run_id=""):
        return await gateway.run_runtime_task_async(
            task=task,
            system_prompt="按原请求查询并核验原业务回执。",
            runtime_context={**state.actor.context, "turn_id": turn},
            completion_mode="auto",
            settings=state.settings,
            **({"run_id": run_id} if run_id else {}),
        )

    first = asyncio.run(invoke("candidate-before-upgrade"))
    parent_id = first["run_id"]
    original = snapshots["candidate"]
    candidate = copy.deepcopy(original.metadata[JOB_KEY])
    assert candidate["phase"] == "verification"
    assert candidate["progress"]["state"] == "response_received"
    assert candidate["raw_output"] == state.reply
    assert len(state.transports) == len(state.receipts) == 1
    assert state.receipts[0]["verified"] is True
    original_calls = copy.deepcopy(original.metadata["xiaox_runtime"]["calls"])

    def restore_last_commit(snapshot):
        # Restore a worker's actual pre-finalization SQL snapshot. Closing its
        # old grant represents restart ownership; it does not rewrite receipts.
        with state.actor.factory.begin() as db:
            row = db.get(AgentRunRecord, parent_id)
            row.status, row.updated_at = snapshot.status, snapshot.updated_at
            row.payload_json = json.dumps(snapshot.to_dict(), ensure_ascii=False)
        reopened = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
        set_agent_run_repository_for_tests(reopened)
        store = XiaoxBindingStore(reopened)
        store.close(parent_id, "interrupted")
        return reopened

    # A pre-upgrade checkpoint has the original input and candidate, but no
    # frozen input-only manifest. Re-assess that input through the real gateway.
    legacy = copy.deepcopy(original)
    legacy.metadata.pop(ACTION_OBLIGATIONS_KEY)
    restore_last_commit(legacy)
    asyncio.run(invoke("freeze-legacy-intent", run_id=parent_id))
    ready = snapshots["ready"]
    ready_job = ready.metadata[JOB_KEY]
    assert ready_job["state"] == "intent_ready" and ready_job["phase"] == "intent"
    assert ready_job["resume_candidate"] == candidate
    assert action_obligations_state(ready) == "current"
    assert len(state.transports) == len(state.receipts) == 1
    assert len(state.intent_requests) == 2 and len(state.review_requests) == 1
    original_cost = ready.metadata["ai_cost_units_total"]
    original_model_requests = copy.deepcopy(ready.metadata["xiaox_runtime"]["model_requests"])
    assert original_cost > 0 and len(original_model_requests) == 3
    assert all(row["state"] == "completed" for row in original_model_requests.values())

    reopened = restore_last_commit(ready)
    monkeypatch.setattr(xiaox_runtime, "finish_verification", finish)

    def forbidden_sdk(*_args, **_kwargs):
        pytest.fail("intent_ready must restore the saved candidate without starting/resuming SDK")

    monkeypatch.setattr("app.infrastructure.xiaox.XiaoxTransport", forbidden_sdk)
    monkeypatch.setattr(
        AgentToolExecutor, "execute", lambda *_a, **_k: pytest.fail("business replay")
    )
    state.intent = state.review = lambda _prompt: pytest.fail("a settled response was billed twice")
    recovered = asyncio.run(invoke("restart-ready-intent", run_id=parent_id))
    final = reopened.get(parent_id)
    assert recovered["ok"] and recovered["business_completed"], recovered
    assert final.status == "completed" and recovered["run_id"] == parent_id
    assert final.final_output["xiaox_result"]["goal_response"] == candidate["raw_output"]
    assert final.metadata[JOB_KEY]["job_id"] == candidate["job_id"]
    assert final.metadata[JOB_KEY]["state"] == "verified"
    assert final.metadata["xiaox_runtime"]["calls"] == original_calls
    assert final.metadata["xiaox_runtime"]["model_requests"] == original_model_requests
    assert final.metadata["ai_cost_units_total"] == original_cost
    assert len(state.transports) == len(state.receipts) == 1
    assert len(state.intent_requests) == 2 and len(state.review_requests) == 1


@pytest.mark.parametrize("change", ["cancel", "answer"])
def test_late_intent_response_cannot_overwrite_new_control_or_accepted_input(review_task, change):
    state = review_task
    job = checkpoint.begin_verification(
        state.store,
        state.run_id,
        generation=state.generation,
        rows=[],
        output="",
        phase="intent",
    )
    run = state.store.get(state.run_id).run
    body = {
        "protocol": job["protocol"],
        "verifier_version": checkpoint.VERIFIER_VERSION,
        **{key: job[key] for key in ("goal_digest", "evidence_digest", "response_digest")},
        "status": "intent_ready",
        "accepted": False,
        "review_phase": "intent",
        "review": review(_intent_goal(run.message, goal_id="original", kind="reply")),
    }
    if change == "cancel":
        state.repository.request_task_control(
            state.run_id, "cancel", requested_by=str(state.actor.user_id)
        )
    else:
        state.store.update(
            state.run_id,
            lambda run, _metadata: run.add_event(
                "runtime.input_answered", "补答", {"answer": "另一种含义"}
            ),
        )
    before = state.repository.get(state.run_id)
    with pytest.raises(XiaoxBindingError):
        checkpoint.finish_verification(
            state.store,
            state.run_id,
            job_id=job["job_id"],
            generation=state.generation,
            review={**body, "report_digest": canonical_digest(body)},
        )
    after = state.repository.get(state.run_id)
    assert after.metadata.get(ACTION_OBLIGATIONS_KEY) is None
    assert after.metadata[JOB_KEY] == before.metadata[JOB_KEY]
    assert after.status == before.status and after.tool_calls == []


def test_interrupted_upgrade_retries_intent_without_dropping_original_candidate(review_task):
    state = review_task
    job = checkpoint.begin_verification(
        state.store,
        state.run_id,
        generation=state.generation,
        rows=[],
        output="",
        phase="intent",
    )
    state.store.update(
        state.run_id,
        lambda run, metadata: checkpoint.interrupted_verification(run, metadata, cancelled=False),
    )
    resumed = checkpoint.begin_verification(
        state.store,
        state.run_id,
        generation=state.generation,
        rows=[],
        output="",
        phase="intent",
    )
    assert resumed["job_id"] == job["job_id"] and resumed["attempts"] == 2
    assert resumed["resume_candidate"] == job["resume_candidate"]
    assert resumed["resume_candidate"]["output"] == state.output


def test_sql_intent_clarification_refreezes_and_resumes_original_budget(dynamic_chat_runtime):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime import gateway

    state = dynamic_chat_runtime
    original_request = "查询指定产品"
    supplied_answer = "查询 first 产品"

    def semantic_review(prompt):
        reviewed = fixture_goal_review(prompt, kind="read")
        if not prompt["answers"]:
            reviewed["uncovered_sources"] = ["请指定要查询的产品名称"]
        else:
            accepted = prompt["answers"][0]
            assert accepted["answer"] == supplied_answer
            reviewed["goals"].append(
                {
                    **reviewed["goals"][0],
                    "goal_id": "selected-product",
                    "source_id": accepted["source_id"],
                    "source": supplied_answer,
                }
            )
        return reviewed

    state.intent = state.review = semantic_review
    state.actions = [
        {
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "first"},
            "call_id": "first",
        }
    ]
    state.reply = "已查询 first 产品。"

    async def invoke(**kwargs):
        return await gateway.run_runtime_task_async(
            **{
                "task": original_request,
                "system_prompt": "按原始请求查询产品并核验真实回执。",
                "runtime_context": {**state.actor.context, "turn_id": "intent-clarification"},
                "completion_mode": "auto",
                "settings": state.settings,
                **kwargs,
            }
        )

    waiting = asyncio.run(invoke())
    assert waiting["needs_user_input"] and not waiting["business_completed"], waiting
    original = state.repository.get(waiting["run_id"])
    contract = copy.deepcopy(original.metadata["runtime_goal_contract"])
    original_runtime = copy.deepcopy(original.metadata["xiaox_runtime"])
    original_cost = original.metadata["ai_cost_units_total"]
    assert state.transports == [] and state.receipts == []
    assert len(state.intent_requests) == 1 and state.review_requests == []
    assert action_obligations_state(original) == "missing"

    # An ordinary resume cannot invent the missing answer or start the SDK.
    still_waiting = asyncio.run(invoke(run_id=original.run_id))
    assert still_waiting["needs_user_input"] and still_waiting["run_id"] == original.run_id
    assert state.transports == [] and len(state.model_requests) == 1
    assert goal_answers(state.repository.get(original.run_id)) == []

    resumed = asyncio.run(
        invoke(
            run_id=original.run_id,
            task=supplied_answer,
            answer_to_waiting_input=True,
            runtime_context={**state.actor.context, "turn_id": "intent-clarification-answer"},
        )
    )
    assert resumed["business_completed"] and resumed["run_id"] == original.run_id, resumed
    reopened = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    final = reopened.get(original.run_id)
    assert final.status == "completed" and final.metadata["runtime_goal_contract"] == contract
    assert goal_answers(final)[0]["answer"] == supplied_answer
    assert action_obligations_state(final) == "current"
    assert (
        final.metadata[ACTION_OBLIGATIONS_KEY]["goals"][1]["source_id"]
        == goal_answers(final)[0]["source_id"]
    )
    assert len(state.transports) == len(state.receipts) == 1
    assert state.receipts[0]["verified"] is True
    assert len(state.intent_requests) == 2 and len(state.review_requests) == 1
    runtime = final.metadata["xiaox_runtime"]
    assert runtime["runtime_config"] == original_runtime["runtime_config"]
    assert runtime["active_seconds"] >= original_runtime["active_seconds"]
    assert final.metadata["ai_cost_units_total"] > original_cost > 0
    assert len(runtime["model_requests"]) == 3
    for request_id, request in original_runtime["model_requests"].items():
        assert runtime["model_requests"][request_id] == request
    assert {row["purpose"] for row in runtime["model_requests"].values()} == {
        "intent",
        "verification",
    }
