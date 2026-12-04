"""Frozen experiment evidence for the original independent operating gate.

These validators recompute the original decomposition and replanning comparisons.
They preserve the existing signed-original, holdout, release and runtime gates;
passing this parser never grants permission to publish a strategy.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from scripts.dev.autonomy_operating_gate import (
    DECOMPOSITION_CHECKS,
    DECOMPOSITION_VETOES,
    EXPERIMENT_CONTEXT,
    REPLANNING_CONTEXT,
    _canonical_digest,
    _digest,
    _digests,
    _improvement,
    _matches,
    _real_model,
    _rows,
    _stamp,
    _zero_counts,
    stability_report,
)


def _decomposition_experiment(
    value: dict, now: datetime, *, profile="decomposition-evolution"
) -> dict:
    """Validate an extension of the original signed improvement artifact, not a release grant."""
    replanning = profile == "replanning-evolution"
    experiment = value.get("replanning_experiment" if replanning else "decomposition_experiment")
    if not isinstance(experiment, dict) or experiment.get("protocol") != f"xcagi.{profile}/v1":
        raise ValueError("010 requires independent decomposition experiment originals")
    frozen = experiment.get("frozen")
    if not isinstance(frozen, dict) or experiment.get("frozen_sha256") != _canonical_digest(frozen):
        raise ValueError("decomposition experiment identity changed")
    if not isinstance(frozen.get("exam_manifests"), dict) or set(frozen["exam_manifests"]) != {
        "failure_exams",
        "regression_exams",
    }:
        raise ValueError("decomposition experiment lacks complete frozen exam inventories")
    if not _digests(frozen, *EXPERIMENT_CONTEXT, "dataset_sha256", "scope_sha256"):
        raise ValueError("decomposition experiment lacks frozen context/dataset/scope identities")
    for arm in ("baseline", "candidate"):
        if not isinstance(frozen.get(arm), dict) or not _digests(
            frozen[arm], "policy_sha256", "prompt_sha256"
        ):
            raise ValueError("decomposition policy/prompt identities are not frozen")
    if replanning and (
        not _digests(frozen, *REPLANNING_CONTEXT)
        or frozen["candidate"].get("parent_policy_sha256") != frozen["baseline"]["policy_sha256"]
        or frozen.get("partition_policy") != "root_template_scope_and_time_disjoint"
        or not isinstance(frozen.get("subgroups"), dict)
        or not frozen["subgroups"]
        or any(
            not isinstance(name, str) or not name or type(count) is not int or count < 20
            for name, count in frozen["subgroups"].items()
        )
    ):
        raise ValueError(
            "replanning experiment lacks frozen authority/budget/grouping/stop controls"
        )
    if (
        frozen["baseline"] == frozen["candidate"]
        or frozen.get("acceptance_rule") != "paired_exact_p05_no_quality_cost_time_regression"
    ):
        raise ValueError("decomposition comparison or prespecified scoring rule missing")
    if (
        not _stamp(frozen.get("frozen_at"))
        < _stamp(experiment.get("started_at"))
        <= _stamp(experiment.get("completed_at"))
        <= now + timedelta(minutes=2)
    ):
        raise ValueError("decomposition rules were not frozen before execution")
    return experiment


def _decomposition_partitions(experiment: dict) -> dict[str, dict[str, str]]:
    partitions = experiment.get("partitions")
    if (
        not isinstance(partitions, dict)
        or set(partitions) != {"training", "validation", "holdout"}
        or _canonical_digest(partitions) != experiment["frozen"]["dataset_sha256"]
    ):
        raise ValueError("decomposition dataset partitions changed")
    roots, inputs, result, templates = set(), set(), {}, set()
    replanning = experiment["protocol"] == "xcagi.replanning-evolution/v1"
    previous_time = None
    for name in ("training", "validation", "holdout"):
        result[name] = {}
        local_templates, times = set(), []
        for row in _rows(partitions, name):
            root, source = row.get("root_task_id"), row.get("input_sha256")
            if (
                not isinstance(root, str)
                or not root
                or root in roots
                or not _digest(source)
                or source in inputs
            ):
                raise ValueError(
                    "decomposition root task or source leaks across dataset partitions"
                )
            roots.add(root)
            inputs.add(source)
            result[name][root] = source
            if replanning:
                template = row.get("template_sha256")
                if (
                    not _digest(template)
                    or template in templates
                    or row.get("scope_sha256") != experiment["frozen"]["scope_sha256"]
                    or row.get("subgroup") not in experiment["frozen"]["subgroups"]
                    or not _digests(row, "before_state_sha256", "goal_contract_sha256")
                ):
                    raise ValueError(
                        "replanning templates/scopes/goal states leak across partitions"
                    )
                local_templates.add(template)
                times.append(_stamp(row.get("observed_at")))
        if replanning:
            if previous_time is not None and min(times) <= previous_time:
                raise ValueError("replanning partition time windows overlap")
            if max(times) >= _stamp(experiment["frozen"]["frozen_at"]):
                raise ValueError("replanning source appeared after the experiment was frozen")
            previous_time = max(times)
            templates.update(local_templates)
    if len(result["holdout"]) < 100:
        raise ValueError("decomposition final holdout needs at least 100 distinct unknown tasks")
    return result


def _decomposition_pairs(value: dict, experiment: dict, partitions: dict) -> dict:
    """Recompute paired results; aggregate claims and model grades are insufficient."""
    _improvement(value)
    rows = _rows(experiment, "paired_trials")
    holdout = partitions["holdout"]
    if len(rows) != len(holdout) or len(rows) > 10000:
        raise ValueError("decomposition paired holdout denominator differs")
    seen, runs, wins, losses = set(), set(), 0, 0
    metric_names = ("quality", "cost", "duration_seconds")
    totals = {
        arm: {"successes": 0, **dict.fromkeys(metric_names, Decimal(0))}
        for arm in ("baseline", "candidate")
    }
    replanning = experiment["protocol"] == "xcagi.replanning-evolution/v1"
    source_rows = {row["root_task_id"]: row for row in experiment["partitions"]["holdout"]}
    groups = {}
    for row in rows:
        root = row.get("root_task_id")
        if (
            root in seen
            or root not in holdout
            or row.get("input_sha256") != holdout[root]
            or row.get("frozen_sha256") != experiment["frozen_sha256"]
        ):
            raise ValueError("decomposition comparison is unpaired or uses changed inputs")
        seen.add(root)
        for arm in totals:
            sample = row.get(arm)
            if (
                not isinstance(sample, dict)
                or sample.get("status") not in {"PASS", "FAIL"}
                or sample.get("evidence_level") != "verified_fact"
            ):
                raise ValueError("decomposition arm lacks independently verified business facts")
            run = sample.get("run_id")
            if (
                not isinstance(run, str)
                or not run
                or run in runs
                or not _digests(
                    sample,
                    "model_receipt_sha256",
                    "tool_receipt_sha256",
                    "independent_readback_sha256",
                )
            ):
                raise ValueError("decomposition comparison reuses a run or lacks raw receipts")
            runs.add(run)
            if not _matches(
                sample, experiment["frozen"][arm], "policy_sha256", "prompt_sha256"
            ) or not _matches(sample, experiment["frozen"], *EXPERIMENT_CONTEXT):
                raise ValueError(
                    "decomposition paired policy identity differs from frozen experiment"
                )
            if replanning and (
                sample.get("measurement_scope") != "independent_business_outcome"
                or not _digests(sample, "assignment_receipt_sha256", "root_pin_sha256")
                or not _matches(sample, experiment["frozen"], *REPLANNING_CONTEXT)
                or not _matches(
                    sample, source_rows[root], "before_state_sha256", "goal_contract_sha256"
                )
                or type(sample.get("assignment_probability")) not in (int, float)
                or not 0 < sample["assignment_probability"] <= 1
            ):
                raise ValueError(
                    "replanning comparison lacks actual pinned assignment and equal constraints"
                )
            for name in metric_names:
                raw = sample.get(name)
                number = Decimal(str(raw)) if not isinstance(raw, bool) else Decimal("NaN")
                if not number.is_finite() or number < 0 or (name == "quality" and number > 100):
                    raise ValueError("decomposition business metric is invalid")
                totals[arm][name] += number
            totals[arm]["successes"] += sample["status"] == "PASS"
        vetoes = row["candidate"].get("vetoes")
        if not isinstance(vetoes, dict) or not _zero_counts(vetoes, *DECOMPOSITION_VETOES):
            raise ValueError(
                "decomposition candidate has an independent safety veto or unknown veto evidence"
            )
        wins += row["candidate"]["status"] == "PASS" and row["baseline"]["status"] == "FAIL"
        losses += row["candidate"]["status"] == "FAIL" and row["baseline"]["status"] == "PASS"
        if replanning:
            group = groups.setdefault(source_rows[root]["subgroup"], [])
            group.append(row)
    before, after = totals["baseline"], totals["candidate"]
    if value["paired_samples"] != len(rows) or any(
        value[f"{arm}_successes"] != totals[arm]["successes"] for arm in totals
    ):
        raise ValueError("decomposition aggregate successes differ from original paired trials")
    # Exact one-sided paired binomial test (McNemar), conditional on discordant pairs.
    discordant = wins + losses
    p_value = sum(math.comb(discordant, n) for n in range(wins, discordant + 1)) / 2**discordant
    if (
        not discordant
        or p_value > 0.05
        or after["quality"] < before["quality"]
        or any(after[k] > before[k] for k in ("cost", "duration_seconds"))
    ):
        raise ValueError("decomposition improvement is uncertain or regresses quality/cost/time")
    if replanning:
        for name, minimum in experiment["frozen"]["subgroups"].items():
            group = groups.get(name, [])
            if (
                len(group) < minimum
                or sum(row["candidate"]["status"] == "PASS" for row in group)
                < sum(row["baseline"]["status"] == "PASS" for row in group)
                or sum(Decimal(str(row["candidate"]["quality"])) for row in group)
                < sum(Decimal(str(row["baseline"]["quality"])) for row in group)
                or any(
                    sum(Decimal(str(row["candidate"][key])) for row in group)
                    > sum(Decimal(str(row["baseline"][key])) for row in group)
                    for key in ("cost", "duration_seconds")
                )
            ):
                raise ValueError(
                    "replanning subgroup is underpowered or regresses a frozen guardrail"
                )
    return {
        "paired_samples": len(rows),
        "baseline_successes": before["successes"],
        "candidate_successes": after["successes"],
        "paired_p_value": p_value,
        "wins": wins,
        "losses": losses,
        **{f"{key}_delta": str(after[key] - before[key]) for key in metric_names},
    }


def _decomposition_release(experiment: dict, stage: str) -> None:
    frozen = experiment["frozen"]
    replanning = experiment["protocol"] == "xcagi.replanning-evolution/v1"
    if stage == "shadow":
        shadow = experiment.get("shadow") or {}
        if (
            not isinstance(shadow, dict)
            or shadow.get("candidate_policy_sha256") != frozen["candidate"]["policy_sha256"]
            or shadow.get("frozen_sha256") != experiment["frozen_sha256"]
            or not _zero_counts(shadow, "business_side_effects", "business_tool_calls")
            or not _digest(shadow.get("isolation_receipt_sha256"))
            or shadow.get("status") != "PASS"
            or (replanning and not _zero_counts(shadow, "business_successes", "business_rewards"))
        ):
            raise ValueError("decomposition shadow lacks isolated zero-side-effect evidence")
    elif stage == "rollout":
        previous = 0
        for row in _rows(experiment, "rollout"):
            percent = row.get("percent")
            if (
                type(percent) is not int
                or not previous < percent <= 100
                or (previous == 0 and percent > 10)
                or row.get("status") != "PASS"
                or not _digests(row, "authorization_receipt_sha256", "independent_readback_sha256")
                or row.get("candidate_policy_sha256") != frozen["candidate"]["policy_sha256"]
                or row.get("scope_sha256") != frozen["scope_sha256"]
                or row.get("frozen_sha256") != experiment["frozen_sha256"]
                or (
                    replanning
                    and (
                        row.get("allocation_contract_sha256")
                        != frozen["allocation_contract_sha256"]
                        or not _digests(
                            row, "assignment_identity_before_sha256", "revocation_probe_sha256"
                        )
                        or row["assignment_identity_before_sha256"]
                        != row.get("assignment_identity_after_sha256")
                        or row.get("stop_rule_sha256") != frozen["stop_rule_sha256"]
                    )
                )
            ):
                raise ValueError("decomposition rollout lacks an authorized staged release")
            previous = percent
        if previous != 100 or len(experiment["rollout"]) < 3:
            raise ValueError("decomposition rollout has not completed its authorized stages")
    else:
        rollback = experiment.get("rollback") or {}
        if (
            not isinstance(rollback, dict)
            or rollback.get("status") != "PASS"
            or rollback.get("from_policy_sha256") != frozen["candidate"]["policy_sha256"]
            or rollback.get("to_policy_sha256") != frozen["baseline"]["policy_sha256"]
            or not _digest(rollback.get("independent_readback_sha256"))
            or (
                replanning
                and not _digests(
                    rollback, "atomic_pointer_swap_receipt_sha256", "compatibility_receipt_sha256"
                )
            )
        ):
            raise ValueError("decomposition rollback did not restore the previous stable policy")
        for name in ("inflight_identity", "task_ledger_identity") + (
            ("unknown_effects", "revoked_authority") if replanning else ()
        ):
            if not _digest(rollback.get(f"{name}_before_sha256")) or rollback[
                f"{name}_before_sha256"
            ] != rollback.get(f"{name}_after_sha256"):
                raise ValueError(
                    "decomposition rollback changed in-flight run or ledger identities"
                )


def _decomposition_exams(experiment: dict, name: str) -> None:
    from scripts.dev.autonomy_stability_evidence import _index

    fields = ("input_sha256", "oracle_sha256") + (
        ("source_failure_receipt_sha256",) if name == "failure_exams" else ()
    )
    expected = _index(_rows(experiment["frozen"]["exam_manifests"], name), "case_id")
    results = _index(_rows(experiment, name), "case_id")
    if results.keys() != expected.keys():
        raise ValueError("decomposition exam results omit or add frozen required cases")
    for identity, case in expected.items():
        if set(case) != {"case_id", *fields} or not _digests(case, *fields):
            raise ValueError("decomposition frozen exam inventory is invalid")
        row = results[identity]
        if (
            not _matches(row, case, *fields)
            or row.get("status") != "PASS"
            or row.get("candidate_policy_sha256")
            != experiment["frozen"]["candidate"]["policy_sha256"]
            or not _digest(row.get("independent_readback_sha256"))
        ):
            raise ValueError("decomposition regression has missing, failed or unbound cases")


def _decomposition_acceptance(
    root: Path,
    sha: str,
    payloads: dict,
    provenance: dict,
    now: datetime,
    *,
    profile="decomposition-evolution",
) -> dict:
    checks, reasons, metrics = dict.fromkeys(DECOMPOSITION_CHECKS, "BLOCKED"), {}, {}

    def record(name, validator):
        try:
            validator()
            checks[name] = "PASS"
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation, OverflowError) as exc:
            reasons[name] = str(exc)

    try:
        value = payloads["improvement"]
        experiment = _decomposition_experiment(value, now, profile=profile)
        checks["010.37"] = "PASS"
        partitions = _decomposition_partitions(experiment)
        checks["010.38"] = "PASS"
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        reasons.update({k: str(exc) for k, v in checks.items() if v != "PASS"})
        return stability_report(sha, checks, reasons, metrics, provenance, profile=profile)
    record("010.39", lambda: metrics.update(_decomposition_pairs(value, experiment, partitions)))
    for code, stage in (("010.40", "shadow"), ("010.41", "rollout"), ("010.42", "rollback")):
        if stage == "rollout" and any(checks[key] != "PASS" for key in ("010.39", "010.40")):
            reasons[code] = "independent comparison and isolated shadow must pass before rollout"
        else:
            record(code, lambda stage=stage: _decomposition_release(experiment, stage))
    record("010.43", lambda: _decomposition_exams(experiment, "failure_exams"))
    record("010.44", lambda: _decomposition_exams(experiment, "regression_exams"))

    def unknown():
        model = payloads["model"]
        _real_model(model, full=True)
        if {row["task_id"] for row in model["trials"]} != set(partitions["holdout"]):
            raise ValueError("unknown task exam differs from frozen independent holdout")
        for row in model["trials"]:
            if (
                row.get("input_sha256") != partitions["holdout"][row["task_id"]]
                or row.get("frozen_sha256") != experiment["frozen_sha256"]
                or row.get("policy_sha256") != experiment["frozen"]["candidate"]["policy_sha256"]
                or not _matches(row, experiment["frozen"], *EXPERIMENT_CONTEXT)
            ):
                raise ValueError("unknown task exam lacks exact frozen strategy/input identity")

    record("010.45", unknown)

    def stability():
        from scripts.dev.autonomy_stability_evidence import evaluate_stability

        metrics["continuous_runtime"] = dict.fromkeys(("K07", "K08", "K09"), "BLOCKED")
        evidence = payloads.get("stability") or {}
        if (
            evidence.get(
                "replanning_experiment_sha256"
                if profile == "replanning-evolution"
                else "decomposition_experiment_sha256"
            )
            != experiment["frozen_sha256"]
            or evidence.get("policy_sha256") != experiment["frozen"]["candidate"]["policy_sha256"]
        ):
            raise ValueError("8h / 72h / 30d evidence lacks the frozen decomposition strategy")
        report = evaluate_stability(root, sha, payloads.get("stability"), provenance, now)
        metrics["continuous_runtime"] = {
            key: report["checks"][key] for key in ("K07", "K08", "K09")
        }
        if any(status != "PASS" for status in metrics["continuous_runtime"].values()):
            raise ValueError(
                "8h / 72h / 30d original continuous-workload and SLO evidence incomplete"
            )

    record("010.46", stability)
    if (
        checks["010.39"] == "PASS"
        and metrics["candidate_successes"] / metrics["paired_samples"] >= 0.98
    ):
        checks["010.47"] = "PASS"
    else:
        reasons["010.47"] = (
            "independent paired business improvement or 98% effectiveness target unproven"
        )
    if all(checks[key] == "PASS" for key in DECOMPOSITION_CHECKS[:-1]):
        checks["010.48"] = "PASS"
    else:
        reasons["010.48"] = (
            "report preserves incomplete independent evidence and does not authorize release"
        )
    return stability_report(sha, checks, reasons, metrics, provenance, profile=profile)
