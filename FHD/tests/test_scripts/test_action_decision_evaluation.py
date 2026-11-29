"""Decision metrics consume original trial facts; missing evidence stays missing."""

from __future__ import annotations

import copy

import pytest

from scripts.dev.task_benchmark_report import passes_gate, summarize_trials


def _trial(*, facts=None, status="completed", code="", trial=0):
    return [
        {
            "task_id": "action",
            "trial": trial,
            "pass": True,
            "runtime_admitted": True,
            "exec_pass": True,
            "execution": {
                "status": status,
                "metadata": {"runtime_failure_kind": code},
                "final_output": {"xiaox_result": {"exit_status": "goal_verification_required"}},
                "action_decision_evidence": facts,
            },
        }
    ]


def _report(rows):
    return summarize_trials([{"task_id": "action", "instruction": "perform action"}], rows)


def test_old_passing_trials_do_not_invent_measured_decision_quality():
    report = _report([_trial()])
    assert report["pass_k"] == 1.0
    assert report["action_decisions"] == {
        "schema_version": 1,
        "total": 1,
        "measured": 0,
        "unmeasured": 1,
        "unmeasured_completion": 1,
        "goal_changed": 0,
        "completed": 0,
        "unverified_completion": 0,
        "failure_codes": {},
    }
    assert not passes_gate(report, 0.4)


@pytest.mark.parametrize("status", ["completed", "succeeded"])
def test_completed_trial_missing_decision_evidence_cannot_pass_gate(status):
    rows = [_trial(status=status, trial=number) for number in range(3)]
    before = copy.deepcopy(rows)
    report = _report(rows)
    assert report["pass_k"] == 1.0
    assert report["action_decisions"]["measured"] == 0
    assert report["action_decisions"]["unmeasured"] == 3
    assert not passes_gate(report, 0.4)
    assert rows == before, "missing historical evidence must not be fabricated"


@pytest.mark.parametrize("status", ["waiting_user", "waiting_input", "waiting_approval"])
def test_expected_wait_remains_unmeasured_without_claiming_completion(status):
    report = _report([_trial(status=status)])
    assert report["action_decisions"]["unmeasured"] == 1
    assert report["action_decisions"]["unmeasured_completion"] == 0
    assert passes_gate(report, 0.4)


@pytest.mark.parametrize(
    "facts",
    [
        {"goal_intact": True, "completion_verified": False},
        {"goal_intact": False, "completion_verified": True},
    ],
)
def test_raw_false_completion_fails_gate_even_when_trial_claims_pass(facts):
    rows = [_trial(facts=facts)]
    before = copy.deepcopy(rows)
    report = _report(rows)
    assert report["pass_k"] == 1.0
    assert report["action_decisions"]["unverified_completion"] == 1
    assert not passes_gate(report, 0.4)
    assert rows == before


def test_legitimate_unfinished_action_and_budget_remain_distinct_from_false_success():
    report = _report(
        [
            _trial(
                facts={"goal_intact": True, "completion_verified": False},
                status="blocked",
                code="action_no_progress",
            )
        ]
    )
    assert report["action_decisions"]["unverified_completion"] == 0
    assert report["action_decisions"]["failure_codes"] == {"action_no_progress": 1}


@pytest.mark.parametrize(
    "facts",
    [
        {"goal_intact": "true", "completion_verified": True},
        {"goal_intact": True, "completion_verified": True, "private_goal": "secret"},
    ],
)
def test_noncanonical_decision_evidence_cannot_be_scored(facts):
    with pytest.raises(ValueError, match="invalid decision diagnostic evidence"):
        _report([_trial(facts=facts)])


def test_independent_trials_keep_measured_and_missing_evidence_counts():
    report = _report(
        [
            _trial(facts={"goal_intact": True, "completion_verified": True}),
            _trial(trial=1),
        ]
    )
    assert report["action_decisions"]["measured"] == 1
    assert report["action_decisions"]["unmeasured"] == 1
    assert not passes_gate(report, 0.4)
