"""Frozen-plan coverage reaches the real verifier and original SQL finish fence.

Only upstream model/runtime I/O uses the existing fixtures. Semantic fixture
judgments are not claims of measured real-model quality or business acceptance.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.application.agent_runtime import gateway
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    canonical_digest,
    goal_report_coverage,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


def _inventory():
    return {
        "obligations": [
            {
                "obligation_id": name,
                "source_id": "request",
                "source": source,
                "kind": "read",
                "applicability": "remaining_child" if name == "first" else "outside_child",
                "reason": "Original parent requirements frozen before plan selection",
            }
            for name, source in (("first", "查询first"), ("second", "再查询second"))
        ],
        "source_coverage": [
            {"source_id": "request", "status": "enumerated", "reason": "Both original effects"}
        ],
        "unknowns": [],
    }


def _proof(contract, child_run_id):
    inventory = _inventory()
    proof = {
        "parent_goal_digest": contract["digest"],
        "child_run_id": child_run_id,
        "decision_id": "a" * 64,
        "plan_version": 0,
        "inventory_digest": canonical_digest(inventory),
        "inventory": inventory,
    }
    return {**proof, "digest": canonical_digest(proof)}


def _bind(verifier):
    first = verifier.rows[0]
    first["receipt"]["candidate_selection"] = _proof(
        verifier.run.metadata["runtime_goal_contract"], first["child_run_id"]
    )


def _complete():
    return review(goal("查询first"), goal("再查询second", goal_id="second"))


def _resign(report):
    report["report_digest"] = canonical_digest(
        {key: value for key, value in report.items() if key != "report_digest"}
    )


def test_only_first_goal_is_not_verified_despite_two_successful_receipts(verifier):
    _bind(verifier)
    verifier.replies = [response(review(goal("查询first")))]

    report = verifier.verify()

    assert report["status"] == "needs_work" and report["accepted"] is False
    assert "selection_obligation_unverified:child-first:second" in report["feedback"]
    assert len(verifier.requests) == 1, "missing business coverage is not a formatting retry"
    assert verifier.classify(report)[1]["business_completed"] is False


def test_complete_review_consumes_both_frozen_obligations_in_actual_prompt(verifier):
    _bind(verifier)
    verifier.replies = [response(_complete())]

    report = verifier.verify()

    assert report["status"] == "verified" and report["accepted"] is True
    payload = json.loads(json.loads(verifier.requests[0].content)["input"][1]["content"])
    assert [item["obligation_id"] for item in payload["frozen_plan_obligations"]] == [
        "first",
        "second",
    ]
    assert payload["frozen_plan_obligations"][1]["applicability"] == "outside_child"
    assert verifier.classify(report)[1]["business_completed"] is True


def test_old_accepted_cache_cannot_skip_a_new_frozen_coverage_check(verifier):
    _bind(verifier)
    verifier.replies = [response(_complete())]
    cached = verifier.verify()
    assert cached["accepted"] is True
    cached["review"]["goals"] = cached["review"]["goals"][:1]
    _resign(cached)
    # Every final consumer now checks the same frozen inventory, even when an
    # old accepted report has a coherent digest and every listed goal passes.
    contract = verifier.run.metadata["runtime_goal_contract"]
    coverage = goal_report_coverage(contract, verifier.rows, verifier.output, [], cached)
    assert coverage["completed"] is False
    assert "selection_obligation_unverified:child-first:second" in coverage["errors"]
    assert verifier.classify(cached)[1]["business_completed"] is False
    verifier.run.metadata["runtime_goal_verification"] = copy.deepcopy(cached)
    verifier.replies = [response(review(goal("查询first")))]

    report = verifier.verify()

    assert len(verifier.requests) == 2, "the deficient cache must not bypass independent review"
    assert report["accepted"] is False and report["status"] == "needs_work"
    assert "selection_obligation_unverified:child-first:second" in report["feedback"]


def test_bad_selected_inventory_digest_blocks_before_any_model_request(verifier):
    _bind(verifier)
    verifier.rows[0]["receipt"]["candidate_selection"]["inventory"]["obligations"].pop()

    report = verifier.verify()

    assert report["accepted"] is False
    assert report["error_code"] == "goal_selection_obligations_invalid"
    assert verifier.requests == [], "invalid frozen source must not become an empty prompt"


def test_selected_plan_version_must_match_the_actual_host_receipt(verifier):
    _bind(verifier)
    verifier.rows[0]["receipt"]["plan_revision"] = {"version": 1}

    report = verifier.verify()

    assert report["accepted"] is False
    assert report["error_code"] == "goal_selection_obligations_invalid"
    assert verifier.requests == []


def test_sql_finish_rejects_rehashed_accepted_omission_before_publication(dynamic_chat_runtime):
    from app.application.agent_orchestrator.plan_revision import goal_digest
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.domain.task_lifecycle.plan_selection import (
        CandidatePlan,
        CandidateSet,
        SelectionPolicy,
    )
    from app.infrastructure.xiaox.plan_selection import _freeze

    state = dynamic_chat_runtime
    state.inventory_requirements = [
        {"source": "查询first", "kind": "read"},
        {"source": "再查询second", "kind": "read"},
    ]
    observed = {}
    output = "已分别查询first与second的原始回执。"

    def script(binding, _text):
        for name in ("first", "second"):
            result = state.execute("products", "query", {"keyword": name}, name)
            assert result["verified"] is True, result
        store = state.bridge.store
        binding = store.get(binding.run_id)
        call = binding.metadata["calls"]["first"]
        child = state.repository.get(call["child_run_id"])
        inventory = _inventory()
        selection_review = {"inventory": inventory, "inventory_digest": canonical_digest(inventory)}
        selection_review["report_digest"] = canonical_digest(selection_review)
        # Freeze the inventory through the actual pending/settled SQL CAS. This
        # fixture never selects or activates a replacement; its business facts
        # still come exclusively from the two original successful tool calls.
        candidates = CandidateSet(
            context_digest=canonical_digest(child.to_dict()),
            candidates=[
                CandidatePlan(
                    candidate_id="unselected",
                    strategy="wait",
                    revision={"base_version": 0},
                    schema_digests={},
                )
            ],
        ).model_dump(mode="json")
        pending = {
            "schema": "plan_selection.v1",
            "phase": "evaluating",
            "round": 1,
            "history": [],
            "context_digest": candidates["context_digest"],
            "candidate_set_digest": canonical_digest(candidates),
            "candidate_set": candidates,
            "policy": SelectionPolicy().model_dump(mode="json"),
            "plan_version": 0,
            "created_at": child.updated_at,
            "selected_candidate_id": None,
            "activated_version": None,
            "decision": {
                "status": "UNKNOWN",
                "reason": "evaluation_in_progress",
                "selected_candidate_id": None,
            },
        }
        pending["decision_id"] = canonical_digest(
            {
                "run_id": child.run_id,
                **{
                    key: pending[key]
                    for key in ("context_digest", "candidate_set_digest", "round", "policy")
                },
            }
        )
        pending["record_digest"] = canonical_digest(pending)
        child = _freeze(state.bridge, child, pending)
        record = {
            **{key: value for key, value in pending.items() if key != "record_digest"},
            "phase": "evaluated",
            "run_id": child.run_id,
            "owner_id": child.user_id,
            "tenant_id": tenant_id_of_run(child),
            "mod_id": mod_id_of_run(child),
            "original_goal_digest": goal_digest(binding.run),
            "child_goal_digest": goal_digest(child),
            "review": selection_review,
            "decision": {
                "status": "UNKNOWN",
                "reason": "inventory_only_fixture",
                "selected_candidate_id": None,
            },
            "selected_revision_digest": None,
        }
        record["record_digest"] = canonical_digest(record)
        child = _freeze(state.bridge, child, record)
        assert child.metadata["plan_selection"]["activated_version"] is None
        rows = store.receipt_snapshot(binding.run_id)
        assert rows[0]["receipt"]["candidate_selection"]["inventory"] == inventory
        generation = binding.metadata["generation"]
        job = checkpoint.begin_verification(
            store,
            binding.run_id,
            generation=generation,
            rows=rows,
            output=output,
        )
        forged = {
            "protocol": GOAL_PROTOCOL,
            "verifier_version": checkpoint.VERIFIER_VERSION,
            **{key: job[key] for key in ("goal_digest", "evidence_digest", "response_digest")},
            "status": "verified",
            "accepted": True,
            "mode": "business",
            "error_code": "",
            "feedback": "Fixture claims completion while omitting the second frozen obligation",
            "attempts": [],
            "review": review(goal("查询first", evidence_ids=[child.run_id])),
        }
        _resign(forged)
        before = state.repository.get(binding.run_id)
        coverage = goal_report_coverage(
            before.metadata["runtime_goal_contract"], rows, output, [], forged
        )
        assert coverage["completed"] is False
        assert f"selection_obligation_unverified:{child.run_id}:second" in coverage["errors"]
        with pytest.raises(XiaoxBindingError) as rejected:
            checkpoint.finish_verification(
                store,
                binding.run_id,
                job_id=job["job_id"],
                generation=generation,
                review=forged,
            )
        assert rejected.value.code == "goal_verification_report_invalid"
        assert "遗漏" in str(rejected.value)
        after = state.repository.get(binding.run_id)
        assert after.metadata.get("runtime_goal_verification") is None
        assert after.metadata[JOB_KEY] == before.metadata[JOB_KEY]
        assert after.status == before.status == "running"
        observed["rejected_before_publication"] = True
        return output

    def complete(prompt):
        identities = {row["params"]["keyword"]: row["evidence_id"] for row in prompt["evidence"]}
        return review(
            goal("查询first", evidence_ids=[identities["first"]]),
            goal("再查询second", goal_id="second", evidence_ids=[identities["second"]]),
        )

    state.script, state.review = script, complete
    result = asyncio.run(
        gateway.run_runtime_task_async(
            task="查询first，再查询second",
            system_prompt="逐项核对原目标和真实回执。",
            runtime_context={**state.actor.context, "turn_id": "frozen-selection-final-guard"},
            completion_mode="auto",
            settings=state.settings,
        )
    )
    assert observed == {"rejected_before_publication": True}
    assert result["business_completed"] is True, result
    saved = state.repository.get(result["run_id"])
    assert len(saved.metadata["runtime_goal_verification"]["review"]["goals"]) == 2
    assert len(state.receipts) == 2, "rejected review must not replay a business action"
