"""Frozen selection obligations remain mandatory at final parent verification."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.domain.task_lifecycle.plan_selection import (
    frozen_selection_obligations,
    selection_digest,
    selection_goal_coverage_errors,
)


def _obligation(identity, source, *, source_id="request", applicability="remaining_child"):
    return {
        "obligation_id": identity,
        "source_id": source_id,
        "source": source,
        "kind": "read",
        "applicability": applicability,
        "reason": "Frozen before candidate generation",
    }


def _sign(row, *, inventory=True):
    proof = row["receipt"]["candidate_selection"]
    if inventory:
        proof["inventory_digest"] = selection_digest(proof["inventory"])
    proof["digest"] = selection_digest(
        {key: value for key, value in proof.items() if key != "digest"}
    )


def _fixture():
    contract = build_goal_contract(
        SimpleNamespace(
            run_id="parent", user_id="owner", message="查询first，再查询second", metadata={}
        )
    )
    inventory = {
        "obligations": [
            _obligation("first", "查询first"),
            _obligation("second", "再查询second", applicability="outside_child"),
            _obligation("internal", "internal implementation", source_id="child:request"),
        ],
        "source_coverage": [
            {"source_id": "request", "status": "enumerated", "reason": "Both parent requirements"},
            {"source_id": "child:request", "status": "enumerated", "reason": "Internal scope"},
        ],
        "unknowns": [],
    }
    row = {
        "child_run_id": "child-1",
        "receipt": {
            "run_id": "child-1",
            "plan_revision": {"version": 1},
            "candidate_selection": {
                "parent_goal_digest": contract["digest"],
                "child_run_id": "child-1",
                "decision_id": "a" * 64,
                "plan_version": 1,
                "inventory": inventory,
            },
        },
    }
    _sign(row)
    return contract, row


def _goal(identity, source, *, source_id="request", status="satisfied", kind="read"):
    return {
        "goal_id": identity,
        "source_id": source_id,
        "source": source,
        "kind": kind,
        "status": status,
        "evidence_ids": ["child-1"],
        "reason": "Actual original evidence checked",
    }


def _review(*goals):
    return {"goals": list(goals), "violations": [], "uncovered_sources": [], "feedback": ""}


def _complete():
    return _review(_goal("first", "查询first"), _goal("second", "再查询second"))


def test_first_goal_only_cannot_close_two_original_parent_obligations():
    contract, row = _fixture()
    errors = selection_goal_coverage_errors(contract, [row], _review(_goal("first", "查询first")))
    assert errors == ["selection_obligation_unverified:child-1:second"]
    assert selection_goal_coverage_errors(contract, [row], _complete()) == []


def test_outside_child_must_still_be_satisfied_in_final_parent_review():
    contract, row = _fixture()
    review = _complete()
    review["goals"][1]["status"] = "not_applicable"
    assert selection_goal_coverage_errors(contract, [row], review) == [
        "selection_obligation_unverified:child-1:second"
    ]


def test_internal_contracts_do_not_invent_new_parent_obligations():
    contract, row = _fixture()
    frozen = frozen_selection_obligations(contract, [row])
    assert [item["obligation_id"] for item in frozen] == ["first", "second"]
    assert frozen[1]["applicability"] == "outside_child"
    assert all(item["selection_decision_id"] == "a" * 64 for item in frozen)
    assert selection_goal_coverage_errors(contract, [row], _complete()) == []


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("digest", "b" * 64, "selection_receipt_digest_mismatch"),
        ("parent_goal_digest", "b" * 64, "selection_parent_goal_mismatch"),
        ("inventory_digest", "b" * 64, "selection_inventory_digest_mismatch"),
        ("child_run_id", "different-child", "selection_child_identity_mismatch"),
        ("plan_version", True, "selection_receipt_contract_invalid"),
    ],
)
def test_forged_or_rebound_selection_receipt_is_a_blocking_error(field, value, error):
    contract, row = _fixture()
    row["receipt"]["candidate_selection"][field] = value
    if field != "digest":
        _sign(row, inventory=False)
    assert selection_goal_coverage_errors(contract, [row], _complete()) == [error]
    with pytest.raises(ValueError, match=error):
        frozen_selection_obligations(contract, [row])


@pytest.mark.parametrize(
    "change,error",
    [
        (
            lambda inventory: inventory["unknowns"].append("unresolved"),
            "selection_inventory_unknown",
        ),
        (
            lambda inventory: inventory["obligations"][1].update(applicability="unknown"),
            "selection_inventory_unknown",
        ),
        (
            lambda inventory: inventory["obligations"][1].update(obligation_id="first"),
            "selection_inventory_duplicate",
        ),
        (
            lambda inventory: inventory["obligations"][1].update(source="invented effect"),
            "selection_obligation_source_mismatch",
        ),
        (
            lambda inventory: inventory["obligations"][1].update(source_id="answer:forged"),
            "selection_inventory_source_mismatch",
        ),
        (
            lambda inventory: inventory["obligations"][1].update(kind="verification"),
            "selection_obligation_source_mismatch",
        ),
    ],
)
def test_rehashed_inventory_still_requires_bound_unique_known_sources(change, error):
    contract, row = _fixture()
    change(row["receipt"]["candidate_selection"]["inventory"])
    _sign(row)
    assert selection_goal_coverage_errors(contract, [row], _complete()) == [error]


def test_parent_request_cannot_be_dropped_by_reclassifying_it_as_context():
    contract, row = _fixture()
    inventory = row["receipt"]["candidate_selection"]["inventory"]
    inventory["obligations"] = inventory["obligations"][2:]
    inventory["source_coverage"][0]["status"] = "context_only"
    _sign(row)
    assert selection_goal_coverage_errors(contract, [row], _complete()) == [
        "selection_inventory_request_omitted"
    ]


def test_one_broad_review_entry_cannot_satisfy_two_distinct_obligations():
    contract, row = _fixture()
    review = _review(_goal("both", contract["request"]["text"]))
    assert len(selection_goal_coverage_errors(contract, [row], review)) == 1
    # Reassign the broad entry to second; the narrow first entry satisfies first.
    review["goals"].append(_goal("first", "查询first"))
    assert selection_goal_coverage_errors(contract, [row], review) == []


def test_wrong_kind_or_source_cannot_relabel_an_original_obligation():
    contract, row = _fixture()
    review = _complete()
    review["goals"][1]["kind"] = "reply"
    assert selection_goal_coverage_errors(contract, [row], review) == [
        "selection_obligation_unverified:child-1:second"
    ]
    review = _complete()
    review["goals"][1]["source"] = "再查询second plus fabricated source"
    assert selection_goal_coverage_errors(contract, [row], review) == [
        "selection_obligation_unverified:child-1:second"
    ]


def test_snapshot_and_original_rows_share_identity_and_alias_deduplication():
    contract, row = _fixture()
    snapshot = copy.deepcopy(row)
    snapshot["evidence_id"] = snapshot.pop("child_run_id")
    assert frozen_selection_obligations(contract, [row, snapshot]) == frozen_selection_obligations(
        contract, [row]
    )
    snapshot["child_run_id"] = "wrong"
    assert selection_goal_coverage_errors(contract, [snapshot], _complete()) == [
        "selection_child_identity_mismatch"
    ]


def test_conflicting_decisions_for_same_original_child_are_not_deduplicated():
    contract, row = _fixture()
    duplicate = copy.deepcopy(row)
    duplicate["receipt"]["candidate_selection"]["decision_id"] = "d" * 64
    _sign(duplicate)
    assert selection_goal_coverage_errors(contract, [row, duplicate], _complete()) == [
        "selection_receipt_conflict"
    ]


def test_shared_parent_obligations_from_distinct_children_are_not_double_counted():
    contract, row = _fixture()
    other = copy.deepcopy(row)
    other["child_run_id"] = other["receipt"]["run_id"] = "child-2"
    other["receipt"]["candidate_selection"]["child_run_id"] = "child-2"
    _sign(other)
    assert len(frozen_selection_obligations(contract, [row, other])) == 2
    assert selection_goal_coverage_errors(contract, [row, other], _complete()) == []


def test_answer_sources_require_original_host_answers_not_receipt_claims():
    contract, row = _fixture()
    inventory = row["receipt"]["candidate_selection"]["inventory"]
    inventory["obligations"].append(_obligation("answer", "查询third", source_id="answer:1"))
    inventory["source_coverage"].append(
        {"source_id": "answer:1", "status": "enumerated", "reason": "Original answer"}
    )
    _sign(row)
    review = _complete()
    review["goals"].append(_goal("third", "查询third", source_id="answer:1"))
    assert selection_goal_coverage_errors(contract, [row], review) == [
        "selection_inventory_source_unknown"
    ]
    # The original catalogue limits answers to the original goal's kinds.
    answers = [{"source_id": "answer:1", "answer": "查询third"}]
    assert selection_goal_coverage_errors(contract, [row], review, answers=answers) == []


def test_legacy_receipts_are_compatible_but_explicit_invalid_annotation_is_not():
    contract, row = _fixture()
    row["receipt"].pop("candidate_selection")
    assert frozen_selection_obligations(contract, [row]) == []
    assert selection_goal_coverage_errors(contract, [row], None) == []
    row["receipt"]["candidate_selection"] = None
    assert selection_goal_coverage_errors(contract, [row], None) == [
        "selection_receipt_contract_invalid"
    ]


def test_selection_plan_version_is_bound_to_original_receipt_revision():
    contract, row = _fixture()
    row["receipt"]["plan_revision"]["version"] = 2
    assert selection_goal_coverage_errors(contract, [row], _complete()) == [
        "selection_plan_version_mismatch"
    ]
    row["receipt"].pop("plan_revision")
    row["receipt"]["candidate_selection"]["plan_version"] = 0
    _sign(row)
    assert selection_goal_coverage_errors(contract, [row], _complete()) == []


def test_distinct_obligation_ids_with_same_frozen_source_cannot_collapse():
    contract, row = _fixture()
    inventory = row["receipt"]["candidate_selection"]["inventory"]
    duplicate = copy.deepcopy(inventory["obligations"][0])
    duplicate["obligation_id"] = "another-required-effect"
    inventory["obligations"].append(duplicate)
    _sign(row)
    assert selection_goal_coverage_errors(contract, [row], _complete()) == [
        "selection_inventory_ambiguous_obligations"
    ]
    with pytest.raises(ValueError, match="selection_inventory_ambiguous_obligations"):
        frozen_selection_obligations(contract, [row])
