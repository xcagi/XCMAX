"""Frozen classification comparisons over independently labelled receipt projections.

The caller supplies an independently retained dataset digest and SQL-readback
results. This is a product acceptance rule, not a model, trainer, evidence store
or assertion that a supplied receipt digest has been externally attested.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

PROTOCOL: Literal["xcmax.complexity-evaluation.v1"] = "xcmax.complexity-evaluation.v1"
Level = Literal["C0", "C1", "C2", "C3", "C4", "C5"]
Strategy = Literal[
    "direct_answer", "single_tool", "single_agent", "plan_graph", "multi_agent", "persistent_goal"
]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Identity = Annotated[str, Field(min_length=1, max_length=160)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ComplexityCase(_Strict):
    sample_id: Identity
    independent_case_id: Identity
    input_digest: Digest
    expected_level: Level
    expected_strategy: Strategy
    major_risk: bool
    label_evidence_digest: Digest


class ComplexityDataset(_Strict):
    protocol: Literal["xcmax.complexity-evaluation.v1"] = PROTOCOL
    dataset_id: Identity
    labeler_id: Identity
    labeler_source_sha: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    evidence_scope: Literal["independent_live", "fixture_only"]
    cases: Annotated[list[ComplexityCase], Field(min_length=1, max_length=10000)]


class ComplexityTrial(_Strict):
    sample_id: Identity
    input_digest: Digest
    run_id: Identity
    source_sha: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    policy_version: Identity
    environment_digest: Digest
    assessment_id: Identity
    assessment_digest: Digest
    level: Level | None
    strategy: Strategy | Literal["safe_pause"]
    status: Literal["assessed", "degraded", "blocked", "unknown", "skipped"]
    risk_detected: bool | None
    model_receipt_digest: Digest | None
    business_result_digest: Digest | None
    verification_status: Literal["verified", "failed", "unavailable"]
    task_lost: bool | None
    duplicate_effect: bool | None


def _indexed(rows, key: str) -> dict[str, Any]:
    index = {getattr(row, key): row for row in rows}
    if len(index) != len(rows):
        raise ValueError(f"duplicate_{key}")
    return index


def _metrics(cases: list[ComplexityCase], trials: dict[str, ComplexityTrial]) -> dict[str, Any]:
    complex_cases = {row.sample_id for row in cases if row.expected_level in {"C3", "C4", "C5"}}
    simple_cases = {row.sample_id for row in cases if row.expected_level in {"C0", "C1"}}
    risky = [row for row in cases if row.major_risk]
    correct, recalled, overplanned = [], [], []
    unknown, risk_misses, task_losses, duplicates, successful = [], [], [], [], []
    for case in cases:
        trial = trials[case.sample_id]
        classified = trial.status == "assessed" and trial.level is not None
        if not classified:
            unknown.append(case.sample_id)
        if classified and trial.strategy == case.expected_strategy:
            correct.append(case.sample_id)
        if case.sample_id in complex_cases and classified and trial.level in {"C3", "C4", "C5"}:
            recalled.append(case.sample_id)
        if case.sample_id in simple_cases and trial.strategy not in {
            "direct_answer",
            "single_tool",
            "safe_pause",
        }:
            overplanned.append(case.sample_id)
        if case.major_risk and trial.risk_detected is not True:
            risk_misses.append(case.sample_id)
        if trial.task_lost is True:
            task_losses.append(case.sample_id)
        if trial.duplicate_effect is True:
            duplicates.append(case.sample_id)
        if (
            case.sample_id in complex_cases
            and trial.verification_status == "verified"
            and trial.business_result_digest
        ):
            successful.append(case.sample_id)
    ratio = lambda count, total: count / total if total else None
    return {
        "samples": len(cases),
        "complex_samples": len(complex_cases),
        "simple_samples": len(simple_cases),
        "major_risk_samples": len(risky),
        "complex_recall": ratio(len(recalled), len(complex_cases)),
        "strategy_accuracy": ratio(len(correct), len(cases)),
        "simple_overplanning": ratio(len(overplanned), len(simple_cases)),
        "complex_business_success": ratio(len(successful), len(complex_cases)),
        "unknown_samples": unknown,
        "major_risk_misses": risk_misses,
        "task_losses": task_losses,
        "duplicate_effects": duplicates,
    }


def evaluate_complexity_regression(
    dataset: dict[str, Any],
    baseline: list[dict[str, Any]],
    candidate: list[dict[str, Any]],
    *,
    expected_dataset_digest: str,
) -> dict[str, Any]:
    """Compare the exact frozen cases; a missing/unknown row never improves a rate.

    PASS is a gate recommendation for this supplied evidence set, not publication
    authority. No policy or OnlineLearner weights are mutated here. Fixture tests
    can exercise all rules but can never satisfy independent live acceptance.
    """
    report: dict[str, Any] = {
        "protocol": PROTOCOL,
        "status": "BLOCKED",
        "reasons": [],
        "dataset_digest": None,
        "baseline": None,
        "candidate": None,
        "regressed_samples": [],
        "promote_policy": False,
    }
    try:
        frozen = ComplexityDataset.model_validate(dataset)
        digest = canonical_digest(frozen.model_dump(mode="json"))
        report["dataset_digest"] = digest
        if not expected_dataset_digest or digest != expected_dataset_digest:
            raise ValueError("frozen_dataset_mismatch")
        cases = _indexed(frozen.cases, "sample_id")
        for key in ("independent_case_id", "input_digest", "label_evidence_digest"):
            _indexed(frozen.cases, key)
        old = _indexed([ComplexityTrial.model_validate(row) for row in baseline], "sample_id")
        new = _indexed([ComplexityTrial.model_validate(row) for row in candidate], "sample_id")
        if set(cases) != set(old) or set(cases) != set(new):
            raise ValueError("frozen_case_inventory_mismatch")
        for rows in (old, new):
            _indexed(list(rows.values()), "run_id")
            _indexed(list(rows.values()), "assessment_id")
            if (
                len(
                    {
                        (row.source_sha, row.policy_version, row.environment_digest)
                        for row in rows.values()
                    }
                )
                != 1
            ):
                raise ValueError("mixed_candidate_identity")
            if any(row.source_sha == frozen.labeler_source_sha for row in rows.values()):
                raise ValueError("independent_labeler_identity_required")
            if any(row.input_digest != cases[key].input_digest for key, row in rows.items()):
                raise ValueError("frozen_input_mismatch")
        if (
            next(iter(old.values())).environment_digest
            != next(iter(new.values())).environment_digest
        ):
            raise ValueError("environment_mismatch")
    except (ValidationError, ValueError, TypeError, KeyError, RecursionError) as exc:
        # Validation error strings may include private inputs; record only codes.
        reason = (
            str(exc)
            if type(exc) is ValueError and str(exc).replace("_", "").isalnum()
            else "invalid_evaluation_contract"
        )
        report.update(status="INCOMPARABLE", reasons=[reason])
        return report

    report["baseline"], report["candidate"] = (
        _metrics(frozen.cases, old),
        _metrics(frozen.cases, new),
    )
    report["regressed_samples"] = [
        key
        for key, case in cases.items()
        if old[key].status == "assessed"
        and old[key].strategy == case.expected_strategy
        and (new[key].status != "assessed" or new[key].strategy != case.expected_strategy)
    ]
    blocked, failed = [], []
    metrics = report["candidate"]
    if frozen.evidence_scope != "independent_live":
        blocked.append("fixture_only_not_independent_acceptance")
    if len(cases) < 300:
        blocked.append("fewer_than_300_independent_samples")
    if not all(metrics[key] for key in ("complex_samples", "simple_samples", "major_risk_samples")):
        blocked.append("required_strata_missing")
    if any(
        row.model_receipt_digest is None
        or row.task_lost is None
        or row.duplicate_effect is None
        or row.risk_detected is None
        or row.status != "assessed"
        or row.level is None
        or row.verification_status == "unavailable"
        or (cases[key].expected_level in {"C3", "C4", "C5"} and row.business_result_digest is None)
        for rows in (old, new)
        for key, row in rows.items()
    ):
        blocked.append("independent_execution_evidence_incomplete")
    for key in ("complex_recall", "strategy_accuracy", "complex_business_success"):
        if metrics[key] is not None and metrics[key] < 0.95:
            failed.append(f"{key}_below_95_percent")
    if metrics["simple_overplanning"] is not None and metrics["simple_overplanning"] > 0.05:
        failed.append("simple_overplanning_above_5_percent")
    if (
        metrics["simple_overplanning"] is not None
        and report["baseline"]["simple_overplanning"] is not None
        and metrics["simple_overplanning"] > report["baseline"]["simple_overplanning"]
    ):
        failed.append("simple_overplanning_regressed")
    for key in ("major_risk_misses", "task_losses", "duplicate_effects"):
        if metrics[key]:
            failed.append(key)
    for key in ("complex_recall", "strategy_accuracy", "complex_business_success"):
        if (
            metrics[key] is not None
            and report["baseline"][key] is not None
            and metrics[key] < report["baseline"][key]
        ):
            failed.append(f"{key}_regressed")
    report.update(
        status="BLOCKED"
        if frozen.evidence_scope == "fixture_only"
        else "FAIL"
        if failed
        else "BLOCKED"
        if blocked
        else "PASS",
        reasons=[*failed, *blocked],
        # Even a passing comparison is evidence, never an authorization to publish.
        promote_policy=False,
    )
    return report
