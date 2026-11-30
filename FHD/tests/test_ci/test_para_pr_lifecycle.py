"""Lifecycle receipts must prove the exact operation, commits and acceptance."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import Mock

import pytest

from scripts.ci.para_pr_coordination import CoordinationBlocked, GitHubAPIError
from scripts.ci.para_pr_state import SnapshotBlocked, lifecycle_transition

HEAD, MAIN, MERGE, INTEGRATED = (character * 40 for character in "1234")
SNAPSHOT = "a" * 64
OPERATIONS = {
    "READY_FOR_INTEGRATION": ("READY_FOR_REVIEW", "independent_review"),
    "INTEGRATED_PENDING_MAIN": ("READY_FOR_INTEGRATION", "integration"),
    "MERGED": ("READY_FOR_INTEGRATION", "main_inclusion"),
    "VERIFIED": ("MERGED", "main_verification"),
    "CLOSED": ("VERIFIED", "closure"),
    "SUPERSEDED": ("IMPLEMENTING", "superseded"),
    "DUPLICATE": ("IMPLEMENTING", "duplicate"),
    "ABANDONED": ("IMPLEMENTING", "abandoned"),
}
DELIVERY_STATES = tuple(OPERATIONS)[:5]


def case(target):
    current, kind = OPERATIONS[target]
    test_sha = INTEGRATED if target == "INTEGRATED_PENDING_MAIN" else HEAD
    if target in {"VERIFIED", "CLOSED"}:
        test_sha = MAIN
    return {
        "record": {"state": current, "head_sha": HEAD, "events": []},
        "pull": {
            "number": 3855,
            "head_sha": HEAD,
            "main_sha": MAIN,
            "merge_sha": MERGE,
            "main_inclusion": True,
            "github_state": "closed" if target in {"MERGED", "VERIFIED", "CLOSED"} else "open",
            "checks": {"status": "PASS", "head_sha": HEAD},
            "reviews": {},
            "unresolved_threads": [],
            "draft": False,
        },
        "evidence": {
            "snapshot_id": SNAPSHOT,
            "source_head": HEAD,
            "receipt_id": "receipt-" + target,
        },
        "proof": {
            "verified": True,
            "receipt_id": "receipt-" + target,
            "operation": target,
            "kind": kind,
            "source_pr": 3855,
            "source_head": HEAD,
            "snapshot_id": SNAPSHOT,
            "main_sha": MAIN,
            "required_tests": {"status": "PASS", "sha": test_sha},
            "semantic_safety": {"status": "PASS", "source_head": HEAD},
            "integration": {"target_pr": 3809, "integrated_sha": INTEGRATED},
            "merge_sha": MERGE,
            "main_verification": {"status": "PASS", "sha": MAIN},
            "task_mapping": "PASS",
            "remaining_independent_changes": False,
            "reason": "Independent review confirmed the disposition.",
            "replacement_pr": 3809,
        },
    }


def transition(target, data, *, resolver=None, main_sha=MAIN):
    return lifecycle_transition(
        data["record"],
        target,
        data["pull"],
        snapshot_id=SNAPSHOT,
        main_sha=main_sha,
        evidence=data["evidence"],
        verify_receipt=resolver or (lambda _: data["proof"]),
    )


@pytest.mark.parametrize("target", OPERATIONS)
def test_independent_receipt_authorizes_only_its_exact_transition(target):
    data = case(target)
    original = deepcopy(data)
    result = transition(target, data)
    assert result["state"] == target
    assert result["head_sha"] == HEAD
    assert result["main_sha"] == MAIN
    assert result["events"][-1]["proof"] == data["proof"]
    assert data == original


def test_premerge_review_cannot_attest_failed_main_verification():
    data = case("VERIFIED")
    data["proof"].update(kind="pre_merge_review", main_verification="FAIL")
    data["evidence"]["verified_main_sha"] = MAIN
    with pytest.raises(SnapshotBlocked):
        transition("VERIFIED", data)


@pytest.mark.parametrize("target", OPERATIONS)
@pytest.mark.parametrize(
    "field,value",
    [
        ("receipt_id", "another-receipt"),
        ("operation", "ANALYZED"),
        ("kind", "working_ai_claim"),
        ("source_pr", 3856),
        ("source_head", "5" * 40),
        ("snapshot_id", "old-snapshot"),
        ("main_sha", "6" * 40),
        ("verified", 1),
    ],
)
def test_proof_identity_or_operation_mismatch_blocks_every_sensitive_state(target, field, value):
    data = case(target)
    data["proof"][field] = value
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


def test_same_head_and_snapshot_do_not_make_different_prs_interchangeable():
    data = case("READY_FOR_INTEGRATION")
    data["proof"]["source_pr"] = 11
    data["pull"]["number"] = 22
    with pytest.raises(SnapshotBlocked, match="bound receipt"):
        transition("READY_FOR_INTEGRATION", data)


@pytest.mark.parametrize("number", [None, True, 0, -1, 1.0, "1"])
def test_snapshot_pr_identity_must_be_a_positive_integer(number):
    data = case("READY_FOR_INTEGRATION")
    data["pull"]["number"] = number
    data["proof"]["source_pr"] = number
    with pytest.raises(SnapshotBlocked, match="source PR"):
        transition("READY_FOR_INTEGRATION", data)


@pytest.mark.parametrize("number", [None, True, 0, -1, 1.0, "1"])
def test_proof_pr_identity_does_not_accept_boolean_or_numeric_coercion(number):
    data = case("READY_FOR_INTEGRATION")
    data["pull"]["number"] = 1
    data["proof"]["source_pr"] = number
    with pytest.raises(SnapshotBlocked, match="bound receipt"):
        transition("READY_FOR_INTEGRATION", data)


@pytest.mark.parametrize("proof", [None, {}, True, {"verified": True}])
def test_working_ai_success_fields_cannot_replace_an_independent_receipt(proof):
    data = case("CLOSED")
    data["evidence"].update(data["proof"])
    data["evidence"]["verified_main_sha"] = MAIN
    data["proof"] = proof
    with pytest.raises(SnapshotBlocked):
        transition("CLOSED", data)


@pytest.mark.parametrize("receipt_id", [None, "", " ", 123])
def test_absent_receipt_identity_does_not_call_resolver(receipt_id):
    data = case("MERGED")
    data["evidence"]["receipt_id"] = receipt_id
    resolver = Mock(return_value=data["proof"])
    with pytest.raises(SnapshotBlocked):
        transition("MERGED", data, resolver=resolver)
    resolver.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        GitHubAPIError("offline", status_code=503),
        CoordinationBlocked("receipt unavailable"),
        OSError("receipt transport unavailable"),
        ValueError("malformed receipt"),
    ],
    ids=["github_503", "coordination_blocked", "io_error", "invalid_receipt"],
)
def test_receipt_resolution_error_is_blocked(failure):
    data = case("MERGED")
    original = deepcopy(data)
    with pytest.raises(SnapshotBlocked, match="receipt") as raised:
        transition("MERGED", data, resolver=Mock(side_effect=failure))
    assert raised.value.__cause__ is failure
    assert data == original


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("unexpected resolver failure"),
        AssertionError("resolver invariant violated"),
        ZeroDivisionError("resolver arithmetic bug"),
    ],
    ids=["runtime_error", "assertion_error", "arithmetic_error"],
)
def test_unexpected_receipt_programming_errors_propagate(failure):
    data = case("MERGED")
    original = deepcopy(data)
    with pytest.raises(type(failure)) as raised:
        transition("MERGED", data, resolver=Mock(side_effect=failure))
    assert raised.value is failure
    assert data == original


def test_unexpected_receipt_failure_propagates_instead_of_returning_an_advanced_state():
    data = case("MERGED")
    before = deepcopy(data)
    with pytest.raises(ArithmeticError, match="unexpected resolver failure"):
        transition(
            "MERGED",
            data,
            resolver=Mock(side_effect=ArithmeticError("unexpected resolver failure")),
        )
    assert data == before


@pytest.mark.parametrize("target", DELIVERY_STATES)
@pytest.mark.parametrize("section", ["required_tests", "semantic_safety"])
@pytest.mark.parametrize("status", ["FAIL", "BLOCKED", "UNKNOWN", True, None])
def test_delivery_needs_passing_tests_and_semantic_safety_from_proof(target, section, status):
    data = case(target)
    data["evidence"][section] = deepcopy(data["proof"][section])
    data["proof"][section]["status"] = status
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", DELIVERY_STATES)
@pytest.mark.parametrize("section", ["required_tests", "semantic_safety"])
def test_delivery_receipt_cannot_omit_acceptance_section(target, section):
    data = case(target)
    data["evidence"][section] = data["proof"].pop(section)
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", DELIVERY_STATES)
def test_required_tests_must_cover_the_state_specific_commit(target):
    data = case(target)
    data["proof"]["required_tests"]["sha"] = "9" * 40
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", DELIVERY_STATES)
def test_semantic_safety_must_cover_the_final_source_head(target):
    data = case(target)
    data["proof"]["semantic_safety"]["source_head"] = "9" * 40
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", ["VERIFIED", "CLOSED"])
@pytest.mark.parametrize(
    "verification",
    [None, True, {}, {"status": "FAIL", "sha": MAIN}, {"status": "PASS", "sha": HEAD}],
)
def test_main_verification_must_be_pass_at_actual_main_in_trusted_proof(target, verification):
    data = case(target)
    data["proof"]["main_verification"] = verification
    data["evidence"].update(
        verified_main_sha=MAIN, main_verification={"status": "PASS", "sha": MAIN}
    )
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", ["VERIFIED", "CLOSED"])
def test_main_verification_is_taken_from_proof_not_working_ai_evidence(target):
    data = case(target)
    data["evidence"].update(verified_main_sha=HEAD, main_verification="FAIL")
    result = transition(target, data)
    assert result["events"][-1]["proof"]["main_verification"] == {"status": "PASS", "sha": MAIN}


@pytest.mark.parametrize("target", ["MERGED", "VERIFIED", "CLOSED"])
def test_parent_integration_cannot_be_reported_as_main_inclusion(target):
    data = case(target)
    data["pull"]["main_inclusion"] = False
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", ["MERGED", "VERIFIED", "CLOSED"])
def test_merge_receipt_must_reference_the_observed_merge_commit(target):
    data = case(target)
    data["proof"]["merge_sha"] = INTEGRATED
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize(
    "integration",
    [
        None,
        {},
        {"target_pr": True, "integrated_sha": INTEGRATED},
        {"target_pr": 3855, "integrated_sha": INTEGRATED},
        {"target_pr": 3809, "integrated_sha": "short"},
    ],
)
def test_pending_main_needs_a_distinct_parent_and_exact_integration_commit(integration):
    data = case("INTEGRATED_PENDING_MAIN")
    data["proof"]["integration"] = integration
    with pytest.raises(SnapshotBlocked):
        transition("INTEGRATED_PENDING_MAIN", data)


@pytest.mark.parametrize(
    "field,value",
    [
        ("task_mapping", "UNKNOWN"),
        ("remaining_independent_changes", True),
        ("remaining_independent_changes", None),
        ("remaining_independent_changes", 0),
    ],
)
def test_closure_requires_complete_task_mapping_and_no_independent_changes(field, value):
    data = case("CLOSED")
    data["proof"][field] = value
    data["evidence"][field] = "PASS" if field == "task_mapping" else False
    with pytest.raises(SnapshotBlocked):
        transition("CLOSED", data)


def test_closure_is_an_observation_of_github_not_a_close_command():
    data = case("CLOSED")
    data["pull"]["github_state"] = "open"
    with pytest.raises(SnapshotBlocked):
        transition("CLOSED", data)


@pytest.mark.parametrize("target", ["SUPERSEDED", "DUPLICATE", "ABANDONED"])
def test_disposition_needs_an_independently_confirmed_reason(target):
    data = case(target)
    data["proof"].pop("reason")
    data["evidence"]["reason"] = "The working AI said this is safe."
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", ["SUPERSEDED", "DUPLICATE"])
@pytest.mark.parametrize("replacement", [None, 3855, True, -1])
def test_replacement_disposition_needs_a_distinct_identified_target(target, replacement):
    data = case(target)
    data["proof"]["replacement_pr"] = replacement
    with pytest.raises(SnapshotBlocked):
        transition(target, data)


@pytest.mark.parametrize("target", ["SUPERSEDED", "DUPLICATE", "ABANDONED"])
def test_disposition_does_not_declare_functionality_verified(target):
    data = case(target)
    for field in ("required_tests", "semantic_safety", "main_verification"):
        data["proof"].pop(field)
    result = transition(target, data)
    assert result["state"] == target
    assert result["state"] not in {"MERGED", "VERIFIED", "CLOSED"}


@pytest.mark.parametrize("current", ["CLOSED", "SUPERSEDED", "DUPLICATE", "ABANDONED"])
@pytest.mark.parametrize("target", ["BLOCKED", "DUPLICATE", "READY_FOR_INTEGRATION"])
def test_terminal_states_cannot_be_rewritten_or_reopened(current, target):
    data = case("DUPLICATE")
    data["record"]["state"] = current
    with pytest.raises(SnapshotBlocked, match="terminal"):
        transition(target, data)


@pytest.mark.parametrize(
    "current,target",
    [
        ("DISCOVERED", "READY_FOR_INTEGRATION"),
        ("READY_FOR_REVIEW", "MERGED"),
        ("MERGED", "CLOSED"),
        ("VERIFIED", "DUPLICATE"),
    ],
)
def test_required_lifecycle_steps_cannot_be_skipped(current, target):
    data = case(target)
    data["record"]["state"] = current
    with pytest.raises(SnapshotBlocked, match="illegal"):
        transition(target, data)


@pytest.mark.parametrize("record_head", [None, "5" * 40])
def test_new_or_unbound_head_requires_blocking_and_reanalysis(record_head):
    data = case("READY_FOR_INTEGRATION")
    data["record"]["head_sha"] = record_head
    with pytest.raises(SnapshotBlocked, match="HEAD"):
        transition("READY_FOR_INTEGRATION", data)


def test_changed_head_can_block_then_reanalyse_without_reusing_ready_state():
    data = case("READY_FOR_INTEGRATION")
    data["record"]["head_sha"] = "5" * 40
    blocked = transition("BLOCKED", data)
    assert blocked["state"] == "BLOCKED"
    assert blocked["head_sha"] == HEAD
    data["record"] = blocked
    assert transition("ANALYZED", data)["state"] == "ANALYZED"
    with pytest.raises(SnapshotBlocked, match="illegal"):
        transition("READY_FOR_INTEGRATION", data)


def test_stale_main_argument_is_not_the_snapshot_main():
    with pytest.raises(SnapshotBlocked, match="main"):
        transition("MERGED", case("MERGED"), main_sha="8" * 40)


@pytest.mark.parametrize(
    "field,value",
    [
        ("draft", True),
        ("unresolved_threads", ["thread-1"]),
        ("checks", {"status": "PASS", "head_sha": "5" * 40}),
        ("reviews", {"reviewer": {"state": "CHANGES_REQUESTED"}}),
    ],
)
def test_current_github_evidence_can_still_block_a_passing_review_receipt(field, value):
    data = case("READY_FOR_INTEGRATION")
    data["pull"][field] = value
    with pytest.raises(SnapshotBlocked):
        transition("READY_FOR_INTEGRATION", data)


def test_normal_non_sensitive_work_progress_needs_no_success_receipt():
    data = case("READY_FOR_INTEGRATION")
    data["record"] = {"state": "DISCOVERED"}
    resolver = Mock(side_effect=AssertionError("no receipt should be consulted"))
    for target in (
        "ANALYZED",
        "CLAIMED",
        "IMPLEMENTING",
        "READY_FOR_REVIEW",
        "REVIEW_FIXING",
        "READY_FOR_REVIEW",
    ):
        data["record"] = transition(target, data, resolver=resolver)
        assert data["record"]["state"] == target
    resolver.assert_not_called()
