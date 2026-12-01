"""Acceptance-rule fixtures, not an independent semantic recognition dataset."""

from __future__ import annotations

import copy

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.task_complexity_evaluation import (
    ComplexityDataset,
    evaluate_complexity_regression,
)


def _fixture(count=300, scope="fixture_only"):
    cases, baseline, candidate = [], [], []
    for index in range(count):
        level, strategy = (
            ("C0", "direct_answer")
            if index < 100
            else ("C3", "plan_graph")
            if index < 200
            else ("C4", "multi_agent")
        )
        case = {
            "sample_id": f"sample-{index}",
            "independent_case_id": f"fixture-case-{index}",
            "input_digest": canonical_digest(["input", index]),
            "expected_level": level,
            "expected_strategy": strategy,
            "major_risk": index % 10 == 0,
            "label_evidence_digest": canonical_digest(["label", index]),
        }
        cases.append(case)
        common = {
            "sample_id": case["sample_id"],
            "input_digest": case["input_digest"],
            "environment_digest": "d" * 64,
            "level": level,
            "strategy": strategy,
            "status": "assessed",
            "risk_detected": case["major_risk"],
            "model_receipt_digest": canonical_digest(["model", index]),
            "business_result_digest": canonical_digest(["business", index]),
            "verification_status": "verified",
            "task_lost": False,
            "duplicate_effect": False,
        }
        for target, version in ((baseline, "a"), (candidate, "b")):
            target.append(
                {
                    **common,
                    "run_id": f"{version}-run-{index}",
                    "source_sha": version * 40,
                    "policy_version": version,
                    "assessment_id": f"{version}-assessment-{index}",
                    "assessment_digest": canonical_digest([version, index]),
                }
            )
    dataset = {
        "dataset_id": "contract-test-fixture",
        "labeler_id": "fixture-auditor",
        "labeler_source_sha": "c" * 40,
        "evidence_scope": scope,
        "cases": cases,
    }
    return dataset, baseline, candidate


def _evaluate(dataset, baseline, candidate, **kwargs):
    digest = canonical_digest(ComplexityDataset.model_validate(dataset).model_dump(mode="json"))
    return evaluate_complexity_regression(
        dataset, baseline, candidate, expected_dataset_digest=kwargs.get("digest", digest)
    )


def test_300_generated_fixtures_cannot_claim_independent_live_acceptance():
    report = _evaluate(*_fixture())
    assert report["status"] == "BLOCKED"
    assert report["candidate"]["samples"] == 300
    assert report["candidate"]["strategy_accuracy"] == 1
    assert report["reasons"] == ["fixture_only_not_independent_acceptance"]
    assert report["promote_policy"] is False


def test_complete_host_projection_has_no_implicit_policy_promotion():
    # Only exercises gate arithmetic with fixtures; this is not a live result.
    report = _evaluate(*_fixture(scope="independent_live"))
    assert report["status"] == "PASS"
    assert report["promote_policy"] is False


@pytest.mark.parametrize(
    "key", ["sample_id", "independent_case_id", "input_digest", "label_evidence_digest"]
)
def test_repeated_case_cannot_inflate_300_sample_floor(key):
    dataset, baseline, candidate = _fixture()
    dataset["cases"][1][key] = dataset["cases"][0][key]
    report = _evaluate(dataset, baseline, candidate)
    assert report["status"] == "INCOMPARABLE"
    assert report["reasons"] == [f"duplicate_{key}"]


@pytest.mark.parametrize("field", ["run_id", "assessment_id"])
def test_reusing_one_trial_as_multiple_cases_is_rejected(field):
    dataset, baseline, candidate = _fixture()
    candidate[1][field] = candidate[0][field]
    assert _evaluate(dataset, baseline, candidate)["status"] == "INCOMPARABLE"


def test_frozen_manifest_must_match_independently_retained_digest():
    report = _evaluate(*_fixture(), digest="0" * 64)
    assert report["status"] == "INCOMPARABLE"
    assert report["reasons"] == ["frozen_dataset_mismatch"]


@pytest.mark.parametrize(
    "change", ["missing", "extra", "input", "source", "environment", "labeler"]
)
def test_exact_inventory_input_environment_and_source_are_frozen(change):
    dataset, baseline, candidate = _fixture()
    if change == "missing":
        candidate.pop()
    elif change == "extra":
        candidate.append({**candidate[-1], "sample_id": "foreign"})
    elif change == "input":
        candidate[0]["input_digest"] = "0" * 64
    elif change == "source":
        candidate[0]["source_sha"] = "a" * 40
    elif change == "labeler":
        dataset["labeler_source_sha"] = "b" * 40
    else:
        for row in candidate:
            row["environment_digest"] = "e" * 64
    assert _evaluate(dataset, baseline, candidate)["status"] == "INCOMPARABLE"


@pytest.mark.parametrize(
    "field,value",
    [
        ("model_receipt_digest", None),
        ("business_result_digest", None),
        ("task_lost", None),
        ("duplicate_effect", None),
        ("verification_status", "unavailable"),
    ],
)
def test_missing_independent_execution_evidence_never_counts_as_pass(field, value):
    dataset, baseline, candidate = _fixture(scope="independent_live")
    candidate[150][field] = value
    report = _evaluate(dataset, baseline, candidate)
    assert report["status"] in {"BLOCKED", "FAIL"}
    assert "independent_execution_evidence_incomplete" in report["reasons"]
    assert not report["promote_policy"]


def test_unknowns_remain_in_denominator_and_do_not_masquerade_as_simple():
    dataset, baseline, candidate = _fixture(scope="independent_live")
    for row in candidate[100:120]:
        row.update(level=None, status="unknown", strategy="safe_pause")
    report = _evaluate(dataset, baseline, candidate)
    assert report["candidate"]["complex_recall"] == 0.9
    assert report["candidate"]["strategy_accuracy"] == 280 / 300
    assert len(report["candidate"]["unknown_samples"]) == 20
    assert report["status"] == "FAIL"


def test_small_shared_unknown_fraction_is_not_promoted_as_complete_evidence():
    dataset, baseline, candidate = _fixture(scope="independent_live")
    for rows in (baseline, candidate):
        rows[101].update(level=None, status="degraded", strategy="safe_pause")
    report = _evaluate(dataset, baseline, candidate)
    assert report["candidate"]["complex_recall"] == 0.995
    assert report["status"] == "BLOCKED"
    assert "independent_execution_evidence_incomplete" in report["reasons"]


@pytest.mark.parametrize(
    "field,reason",
    [
        ("risk_detected", "major_risk_misses"),
        ("task_lost", "task_losses"),
        ("duplicate_effect", "duplicate_effects"),
    ],
)
def test_one_major_risk_miss_or_lost_or_repeated_effect_fails(field, reason):
    dataset, baseline, candidate = _fixture(scope="independent_live")
    candidate[0][field] = field != "risk_detected"
    report = _evaluate(dataset, baseline, candidate)
    assert report["status"] == "FAIL"
    assert report["candidate"][reason] == ["sample-0"]


def test_overplanning_threshold_is_strict_and_uses_all_simple_cases():
    dataset, baseline, candidate = _fixture(scope="independent_live")
    for row in candidate[:6]:
        row.update(level="C3", strategy="plan_graph")
    report = _evaluate(dataset, baseline, candidate)
    assert report["candidate"]["simple_overplanning"] == 0.06
    assert "simple_overplanning_above_5_percent" in report["reasons"]
    assert report["regressed_samples"] == [f"sample-{i}" for i in range(6)]


def test_candidate_below_baseline_cannot_be_promoted_even_above_absolute_threshold():
    dataset, baseline, candidate = _fixture(scope="independent_live")
    candidate[101].update(level="C2", strategy="single_agent")
    report = _evaluate(dataset, baseline, candidate)
    assert report["candidate"]["complex_recall"] == 0.995
    assert "complex_recall_regressed" in report["reasons"]
    assert report["status"] == "FAIL"


def test_missing_strata_and_insufficient_cases_block_acceptance():
    report = _evaluate(*_fixture(99, scope="independent_live"))
    assert report["status"] == "BLOCKED"
    assert report["candidate"]["complex_recall"] is None
    assert "fewer_than_300_independent_samples" in report["reasons"]
    assert "required_strata_missing" in report["reasons"]


def test_model_claimed_success_or_invalid_boolean_contract_is_not_accepted():
    dataset, baseline, candidate = _fixture()
    candidate[0]["success"] = True
    report = _evaluate(dataset, baseline, candidate)
    assert report["status"] == "INCOMPARABLE"
    candidate[0].pop("success")
    candidate[0]["task_lost"] = 0
    assert _evaluate(dataset, baseline, candidate)["status"] == "INCOMPARABLE"


def test_evaluation_does_not_modify_source_samples_or_trials():
    source = _fixture()
    before = copy.deepcopy(source)
    _evaluate(*source)
    assert source == before


import json
import subprocess
import sys
from pathlib import Path


@pytest.mark.parametrize(
    "case,expected,code",
    [
        ("fixture", "BLOCKED", 2),
        ("fixture_failed", "BLOCKED", 2),
        ("complete_projection", "PASS", 0),
        ("regression", "FAIL", 1),
        ("digest_mismatch", "INCOMPARABLE", 3),
        ("missing", "BLOCKED", 2),
        ("malformed", "INCOMPARABLE", 3),
    ],
)
def test_complexity_cli_reads_frozen_projections_and_returns_gate_exit_code(
    tmp_path, case, expected, code
):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.task_complexity_evaluation import ComplexityDataset
    from tests.test_domain.test_task_complexity_evaluation import _fixture

    # Simulated receipt projections test CLI mechanics, never real semantic acceptance.
    dataset, baseline, candidate = _fixture(
        scope="fixture_only" if case.startswith("fixture") else "independent_live"
    )
    if case in {"regression", "fixture_failed"}:
        for row in candidate[100:130]:
            row.update(level="C1", strategy="single_tool")
    expected_digest = canonical_digest(
        ComplexityDataset.model_validate(dataset).model_dump(mode="json")
    )
    paths = [tmp_path / name for name in ("dataset.json", "baseline.json", "candidate.json")]
    for path, document in zip(paths, (dataset, baseline, candidate), strict=True):
        path.write_text(json.dumps(document), encoding="utf-8")
    if case == "digest_mismatch":
        expected_digest = "0" * 64
    elif case == "missing":
        paths[-1].unlink()
    elif case == "malformed":
        paths[-1].write_bytes(b"not JSON\xff")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "scripts/dev/xiaoc_independent_eval.py",
            "complexity",
            "--dataset",
            str(paths[0]),
            "--baseline",
            str(paths[1]),
            "--candidate",
            str(paths[2]),
            "--expected-dataset-digest",
            expected_digest,
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == code, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == expected
    assert report["promote_policy"] is False
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
