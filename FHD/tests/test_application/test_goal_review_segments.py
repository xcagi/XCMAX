"""Segment only explicit obligations; resume original review without tool replay."""

import copy
import json

import httpx
import pytest

from app.application.agent_runtime.goal_admission import (
    restore_review_segments,
    review_input_identity,
    review_segment_plan,
)
from app.application.agent_runtime.goal_verifier import verify_runtime_goal
from app.application.agent_runtime.verification_budget import VERIFIER_VERSION
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_evidence_snapshot,
)
from app.infrastructure.xiaox.binding import XiaoxBinding, XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.goal_verification_task import review_task as review_task
from tests.fixtures.xiaox_goal_review import goal, receipt, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier


def _attach_hierarchy(state):
    from app.application.agent_runtime.goal_verification_task import _identity
    from app.domain.task_lifecycle.hierarchy import revise_hierarchy

    nodes = [
        {
            "node_id": row["params"]["target"],
            "goal": "查询" + row["params"]["target"],
            "kind": "atomic",
            "covers": ["original"],
            "capability": {
                "tool_id": row["tool_id"],
                "action": row["action"],
                "schema_digest": "a" * 64,
            },
        }
        for row in state.rows
    ]
    state.run.metadata["runtime_hierarchy"] = revise_hierarchy(
        None,
        {"expected_version": 0, "parent_node_id": "root", "reason": "逐项核对", "nodes": nodes},
        original_goal=state.run.message,
        calls={},
    )
    for row, node in zip(state.rows, nodes, strict=True):
        row.update(goal_node_id=node["node_id"], hierarchy_plan_version=1)
    state.run.metadata["runtime_goal_verification_task"].update(
        _identity(state.run, state.rows, state.output)
    )
    return nodes


@pytest.fixture
def segmented(verifier):
    names = ["first", "second", "third", "fourth"]
    verifier.run.message = "逐项查询，并报告缺口。\n" + "\n".join(
        f"{index + 1}. 查询{name}" for index, name in enumerate(names)
    )
    verifier.run.metadata["runtime_goal_contract"] = build_goal_contract(verifier.run)
    verifier.freeze(*[{"source": f"查询{name}", "kind": "read"} for name in names])
    verifier.config.auto_compact_token_limit = verifier.config.context_window - 1600
    verifier.rows = [receipt(name) for name in names]
    verifier.output = "已分别查询first、second、third、fourth。"
    verifier.run.metadata["xiaox_runtime"].update(
        active_phase="verification",
        generation=1,
        verification_budget={"model_calls": 3, "max_model_calls": 3, "per_call_cost_units": 1},
    )
    contract = verifier.run.metadata["runtime_goal_contract"]
    snapshot = goal_evidence_snapshot(contract, verifier.rows, verifier.output, [])
    job = {
        "job_id": "original-job",
        "state": "running",
        "generation": 1,
        "version": VERIFIER_VERSION,
        "input_digest": "original-input",
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": canonical_digest(verifier.output),
    }
    verifier.run.metadata["runtime_goal_verification_task"] = job

    def progress(value):
        raw = value.get("response")
        if isinstance(raw, dict):
            verifier.run.metadata["xiaox_runtime"].setdefault("model_requests", {}).setdefault(
                "request-" + raw["id"],
                {
                    "state": "completed",
                    "purpose": "verification",
                    "verification_job_id": job["job_id"],
                    "verification_input_digest": job["input_digest"],
                    "verification_version": VERIFIER_VERSION,
                    "verification_response": copy.deepcopy(raw),
                    "verification_response_digest": canonical_digest(raw),
                },
            )
        job["progress"] = copy.deepcopy(value)
        if "review_segments" in value:
            job["review_segments"] = copy.deepcopy(value["review_segments"])

    verifier.progress = progress
    verifier.parts = [
        response(
            review(
                *[
                    goal(f"查询{name}", goal_id=f"item{index + 1}", evidence_ids=["child-" + name])
                    for index, name in enumerate(names)
                    if start <= index < start + 2
                ]
            )
        )
        for start in (0, 2)
    ]
    last = json.loads(verifier.parts[-1]["output"][0]["content"][0]["text"])
    last["goals"].append(
        goal(
            "逐项查询，并报告缺口。",
            goal_id="global:constraints",
            kind="constraint",
            evidence_ids=["response"],
        )
    )
    verifier.parts[-1] = response(last)
    for index, part in enumerate(verifier.parts):
        part["id"] = f"response-segment-{index + 1}"
    verifier.segmented_verify = lambda replay=None: verify_runtime_goal(
        XiaoxBinding(verifier.run),
        verifier.config,
        rows=verifier.rows,
        output=verifier.output,
        consume_format_retry=lambda: False,
        on_progress=progress,
        replay_response=replay,
    )
    return verifier


def test_all_segments_are_required_before_full_original_contract_can_pass(segmented):
    segmented.replies = copy.deepcopy(segmented.parts)
    report = segmented.segmented_verify()
    assert report["accepted"] and report["segments"]["completed"] == 2
    assert len(report["review"]["goals"]) == 5
    assert len(segmented.requests) == 2
    for index, request in enumerate(segmented.requests):
        payload = json.loads(json.loads(request.content)["input"][1]["content"])
        assert payload["original_request"]["text"] == segmented.run.message
        assert len(payload["evidence"]) == 4
        assert payload["review_segment"]["index"] == index
        assert len(payload["review_segment"]["items"]) == 2
    assert segmented.classify(report)[0] == "completed"


@pytest.mark.parametrize("with_hierarchy", [False, True])
def test_transport_interruption_resumes_unfinished_segment_without_replaying_completed_one(
    segmented,
    with_hierarchy,
):
    if with_hierarchy:
        _attach_hierarchy(segmented)
    segmented.replies = [copy.deepcopy(segmented.parts[0]), httpx.ReadTimeout("response lost")]
    first = segmented.segmented_verify()
    assert not first["accepted"] and first["error_code"] == "goal_verification_transport_error"
    assert first["segments"]["completed"] == 1
    assert len(segmented.requests) == 2
    # In production, unresolved model requests block this call until the same
    # original request is authoritatively reconciled by the gateway.
    segmented.replies = [copy.deepcopy(segmented.parts[1])]
    second = segmented.segmented_verify()
    assert second["accepted"] and len(segmented.requests) == 3
    assert second["attempts"][0]["replayed_settled_response"]
    assert (
        len(
            segmented.run.metadata["runtime_goal_verification_task"]["review_segments"]["responses"]
        )
        == 2
    )
    if with_hierarchy:
        job = segmented.run.metadata["runtime_goal_verification_task"]
        assert job["review_segments"]["input"]["hierarchy_digest"] == job["hierarchy_digest"]


def test_revised_tree_cannot_reuse_an_old_segment_checkpoint(segmented):
    from app.domain.task_lifecycle.hierarchy import revise_hierarchy

    nodes = _attach_hierarchy(segmented)
    segmented.replies = [copy.deepcopy(segmented.parts[0]), httpx.ReadTimeout("response lost")]
    assert segmented.segmented_verify()["segments"]["completed"] == 1
    metadata = segmented.run.metadata
    previous_job = copy.deepcopy(metadata["runtime_goal_verification_task"])
    metadata["runtime_hierarchy"] = revise_hierarchy(
        metadata["runtime_hierarchy"],
        {
            "expected_version": 1,
            "parent_node_id": "root",
            "reason": "补充原任务尚待核对的条件",
            "nodes": [
                *nodes,
                {
                    "node_id": "remaining",
                    "goal": "核对尚未完成的交付条件",
                    "kind": "composite",
                    "covers": ["original"],
                },
            ],
        },
        original_goal=segmented.run.message,
        calls={row["call_id"]: row for row in segmented.rows},
    )
    result = segmented.segmented_verify()
    assert not result["accepted"] and result["error_code"] == "hierarchy_incomplete"
    assert result["hierarchy_digest"] != previous_job["hierarchy_digest"]
    assert len(segmented.requests) == 2
    assert metadata["runtime_goal_verification_task"] == previous_job


def test_completed_last_response_is_not_added_twice_after_restart(segmented):
    segmented.replies = copy.deepcopy(segmented.parts)
    assert segmented.segmented_verify()["accepted"]
    replay = copy.deepcopy(segmented.run.metadata["runtime_goal_verification_task"]["progress"])
    segmented.run.metadata["xiaox_runtime"]["verification_budget"]["model_calls"] = 0
    result = segmented.segmented_verify(replay)
    assert result["accepted"] and len(segmented.requests) == 2
    assert len(result["review"]["goals"]) == 5


def test_insufficient_original_budget_sends_no_partial_batch(segmented):
    segmented.run.metadata["xiaox_runtime"]["verification_budget"]["model_calls"] = 1
    result = segmented.segmented_verify()
    assert not result["accepted"] and result["error_code"] == "goal_verification_budget_exhausted"
    assert not segmented.requests


def test_one_segmented_report_preserves_its_original_64_goal_limit(segmented):
    segmented.run.message = "每个条目都须独立核对。\n" + "\n".join(
        f"{index + 1}. 原条目{index}" for index in range(64)
    )
    contract = build_goal_contract(segmented.run)
    capacity = segmented.config.context_window - segmented.config.auto_compact_token_limit
    plan = review_segment_plan(contract, capacity)
    assert plan is not None and len(plan["items"]) == 64 and plan["global_required"]
    segmented.run.metadata["xiaox_runtime"]["verification_budget"].update(
        model_calls=100, max_model_calls=100
    )
    job = segmented.run.metadata["runtime_goal_verification_task"]
    with pytest.raises(XiaoxBindingError) as rejected:
        restore_review_segments(
            XiaoxBinding(segmented.run), plan, review_input_identity(job), None, durable=True
        )
    assert rejected.value.code == "goal_verification_budget_exhausted"
    assert not segmented.requests


def test_later_positive_segment_cannot_erase_an_earlier_negative_judgment(segmented):
    payload = json.loads(segmented.parts[0]["output"][0]["content"][0]["text"])
    payload["goals"][0].update(status="unmet", evidence_ids=[])
    payload["violations"] = ["first仍缺独立证据"]
    segmented.replies = [response(payload), copy.deepcopy(segmented.parts[1])]
    report = segmented.segmented_verify()
    assert not report["accepted"] and report["status"] == "needs_work"
    assert report["review"]["goals"][0]["status"] == "unmet"
    assert "first仍缺独立证据" in report["review"]["violations"]


def test_changed_receipt_invalidates_all_previous_segments_before_io(segmented):
    segmented.replies = [copy.deepcopy(segmented.parts[0]), httpx.ReadTimeout("lost")]
    assert not segmented.segmented_verify()["accepted"]
    segmented.rows[0]["receipt"]["tool_calls"][0]["output"]["data"]["target"] = "changed"
    report = segmented.segmented_verify()
    assert report["error_code"] == "goal_verification_evidence_changed"
    assert len(segmented.requests) == 2


def test_missing_item_or_wrong_segment_identity_never_becomes_a_partial_success(segmented):
    segmented.replies = [
        response(review(goal("查询first", goal_id="item1", evidence_ids=["child-first"])))
    ]
    report = segmented.segmented_verify()
    assert not report["accepted"] and report["error_code"] == "goal_verification_format_invalid"
    assert len(segmented.requests) == 1


def test_arbitrary_newlines_are_not_treated_as_semantic_goal_boundaries(segmented):
    contract = copy.deepcopy(segmented.run.metadata["runtime_goal_contract"])
    contract["request"]["text"] = "完整目标\n" * 50
    assert review_segment_plan(contract, 1600) is None


def test_unknown_original_model_request_blocks_the_next_segment(segmented):
    segmented.replies = [copy.deepcopy(segmented.parts[0]), httpx.ReadTimeout("lost")]
    assert not segmented.segmented_verify()["accepted"]
    segmented.run.metadata["xiaox_runtime"]["model_requests"]["original"] = {"state": "unknown"}
    report = segmented.segmented_verify()
    assert report["error_code"] == "goal_evidence_pending" and not report["accepted"]
    assert len(segmented.requests) == 2


@pytest.mark.parametrize("with_hierarchy", [False, True])
def test_segment_checkpoint_survives_sql_reopen_even_if_next_request_was_in_progress(
    review_task, with_hierarchy
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime import goal_verification_task as checkpoint
    from app.application.agent_runtime.verification_budget import JOB_KEY
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    state = review_task
    if with_hierarchy:
        state.store.update(
            state.run_id, lambda _run, metadata: metadata.update(active_phase="execution")
        )
        state.store.revise_hierarchy(
            state.run_id,
            {
                "expected_version": 0,
                "parent_node_id": "root",
                "reason": "保存原目标分解检查点",
                "nodes": [
                    {
                        "node_id": "remaining",
                        "goal": "解释原库存概念",
                        "kind": "composite",
                        "covers": ["original"],
                    }
                ],
            },
            generation=state.generation,
        )
        state.job = checkpoint.begin_verification(
            state.store, state.run_id, generation=state.generation, rows=[], output=state.output
        )
    raw = {"id": "settled", "status": "completed", "output": []}
    identity = checkpoint.review_input_identity(state.job)
    segment_state = {
        "input": identity,
        "plan_digest": "fixed-plan",
        "responses": [{"response": raw, "digest": canonical_digest(raw)}],
    }
    segment_state["digest"] = canonical_digest(segment_state)
    state.store.update(
        state.run_id,
        lambda _run, metadata: metadata.update(
            model_requests={
                "original-request": {
                    "state": "completed",
                    "purpose": "verification",
                    "verification_job_id": state.job["job_id"],
                    "verification_input_digest": state.job["input_digest"],
                    "verification_version": VERIFIER_VERSION,
                    "verification_response": raw,
                    "verification_response_digest": canonical_digest(raw),
                }
            }
        ),
    )
    checkpoint.save_verification_progress(
        state.store,
        state.run_id,
        job_id=state.job["job_id"],
        generation=state.generation,
        progress={"state": "requesting", "review_segments": segment_state},
    )
    state.store.update(
        state.run_id,
        lambda run, metadata: checkpoint.interrupted_verification(run, metadata, cancelled=False),
    )
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=state.actor.factory))
    job = checkpoint.begin_verification(
        reopened,
        state.run_id,
        generation=state.generation,
        rows=[],
        output=state.output,
    )
    assert job["job_id"] == state.job["job_id"]
    assert job["review_segments"] == segment_state and job["attempts"] == 2
    persisted = reopened.get(state.run_id).run
    assert persisted.metadata[JOB_KEY]["review_segments"] == segment_state
    assert persisted.tool_calls == []


def test_tampered_segment_response_cannot_be_used_as_a_new_verdict(segmented):
    segmented.replies = copy.deepcopy(segmented.parts)
    assert segmented.segmented_verify()["accepted"]
    saved = segmented.run.metadata["runtime_goal_verification_task"]["review_segments"]
    saved["responses"][0]["response"]["status"] = "incomplete"
    report = segmented.segmented_verify()
    assert report["error_code"] == "goal_verification_evidence_changed" and not report["accepted"]
    assert len(segmented.requests) == 2


@pytest.mark.parametrize(
    "mutation",
    [
        "rehash_raw",
        "response_id",
        "duplicate_request",
        "old_input",
        "old_version",
        "other_job",
        "unsettled",
        "not_verification",
    ],
)
def test_segment_cache_requires_unique_authoritative_original_sql_calls(segmented, mutation):
    segmented.replies = copy.deepcopy(segmented.parts)
    first_report = segmented.segmented_verify()
    assert first_report["accepted"], first_report
    job = segmented.run.metadata["runtime_goal_verification_task"]
    saved = job["review_segments"]
    ledger = segmented.run.metadata["xiaox_runtime"]["model_requests"]
    first_call = next(row for row in ledger.values() if row.get("purpose") == "verification")
    if mutation == "rehash_raw":
        saved["responses"][0]["response"]["model"] = "forged-model"
    elif mutation == "response_id":
        saved["responses"][0]["response"]["id"] = "another-physical-response"
    elif mutation == "duplicate_request":
        saved["responses"][1] = copy.deepcopy(saved["responses"][0])
    else:
        field, value = {
            "old_input": ("verification_input_digest", "old-original-input"),
            "old_version": ("verification_version", VERIFIER_VERSION - 1),
            "other_job": ("verification_job_id", "another-job"),
            "unsettled": ("state", "failed"),
            "not_verification": ("purpose", "execution"),
        }[mutation]
        first_call[field] = value
    for row in saved["responses"]:
        row["digest"] = canonical_digest(row["response"])
    saved["digest"] = canonical_digest(
        {key: value for key, value in saved.items() if key != "digest"}
    )
    # Even internally consistent cache hashes cannot manufacture paid evidence.
    segmented.run.metadata["xiaox_runtime"]["verification_budget"]["model_calls"] = 0
    report = segmented.segmented_verify()
    assert report["error_code"] == "goal_verification_evidence_changed" and not report["accepted"]
    assert len(segmented.requests) == 2


def test_context_overflow_preserves_original_goals_without_a_model_call(verifier):
    verifier.run.message = "原始目标" * 10000
    verifier.run.metadata["runtime_goal_contract"] = build_goal_contract(verifier.run)
    report = verifier.verify()
    assert not report["accepted"] and report["error_code"] == "goal_verification_context_exhausted"
    assert not verifier.requests
    assert report["attempts"][0]["estimated_input_tokens"] > verifier.config.context_window
