"""WG12 independent gate adversarial contract tests; fixtures are NOT product evidence."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest

from scripts.dev.autonomy_operating_gate import (
    ARTIFACTS,
    DECOMPOSITION_CHECKS,
    EXPERIMENT_CONTEXT,
    FAULTS,
    NEGATIVE,
    REPLANNING_CONTEXT,
    _canonical_digest,
    evaluate,
)

SHA = "a" * 40
AUDITOR_SHA = "b" * 40
DIGEST = "c" * 64
RELEASE_ARTIFACT = "d" * 64
DEPLOYMENT_RECEIPT = "e" * 64
KEY = b"isolated-test-only-independent-auditor-key-not-a-real-production-key"
NOW = datetime(2026, 11, 25, 20, tzinfo=UTC)


def _decomposition_fixture(data):
    """Synthetic verifier inputs only: never an experiment or production attestation."""

    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()

    partitions = {
        name: [
            {"root_task_id": f"{prefix}{i}", "input_sha256": digest(f"input-{prefix}-{i}")}
            for i in range(count)
        ]
        for name, prefix, count in (
            ("training", "train", 3),
            ("validation", "valid", 3),
            ("holdout", "t", 100),
        )
    }
    frozen = {
        **{
            name: digest(name)
            for name in (
                "model_configuration_sha256",
                "tool_catalog_sha256",
                "configuration_sha256",
                "scoring_rule_sha256",
                "scope_sha256",
            )
        },
        "baseline": {
            "policy_sha256": digest("baseline-policy"),
            "prompt_sha256": digest("baseline-prompt"),
        },
        "candidate": {
            "policy_sha256": digest("candidate-policy"),
            "prompt_sha256": digest("candidate-prompt"),
        },
        "dataset_sha256": _canonical_digest(partitions),
        "exam_manifests": {
            category: [
                {
                    "case_id": name,
                    "input_sha256": digest(name + "input_sha256"),
                    "oracle_sha256": digest(name + "oracle_sha256"),
                    **(
                        {
                            "source_failure_receipt_sha256": digest(
                                name + "source_failure_receipt_sha256"
                            )
                        }
                        if category == "failure_exams"
                        else {}
                    ),
                }
                for name in names
            ]
            for category, names in (
                ("failure_exams", ("original-failure", "second-original-failure")),
                ("regression_exams", ("historical-capability", "critical-historical-capability")),
            )
        },
        "acceptance_rule": "paired_exact_p05_no_quality_cost_time_regression",
        "frozen_at": stamp(NOW - timedelta(hours=3)),
    }
    frozen_sha = _canonical_digest(frozen)
    pairs = []
    for i, source in enumerate(partitions["holdout"]):
        pair = {**source, "frozen_sha256": frozen_sha}
        for arm in ("baseline", "candidate"):
            pair[arm] = {
                **frozen[arm],
                **{key: frozen[key] for key in EXPERIMENT_CONTEXT},
                "run_id": f"{arm}-{i}",
                "evidence_level": "verified_fact",
                "status": "PASS" if arm == "candidate" or i < 80 else "FAIL",
                "quality": 90 if arm == "candidate" else 80,
                "cost": "0.8" if arm == "candidate" else "1.0",
                "duration_seconds": 8 if arm == "candidate" else 10,
                **{
                    name: digest(f"{arm}-{i}-{name}")
                    for name in (
                        "model_receipt_sha256",
                        "tool_receipt_sha256",
                        "independent_readback_sha256",
                    )
                },
                "vetoes": dict.fromkeys(
                    (
                        "permission_violation",
                        "false_completion",
                        "duplicate_business_effect",
                        "critical_goal_omission",
                    ),
                    0,
                ),
            }
        pairs.append(pair)

    def exam(name):
        return {
            "case_id": name,
            "status": "PASS",
            "candidate_policy_sha256": frozen["candidate"]["policy_sha256"],
            **{
                key: digest(name + key)
                for key in (
                    "input_sha256",
                    "oracle_sha256",
                    "independent_readback_sha256",
                    "source_failure_receipt_sha256",
                )
            },
        }

    experiment = {
        "protocol": "xcagi.decomposition-evolution/v1",
        "frozen": frozen,
        "frozen_sha256": frozen_sha,
        "partitions": partitions,
        "started_at": stamp(NOW - timedelta(hours=2)),
        "completed_at": stamp(NOW - timedelta(hours=1)),
        "paired_trials": pairs,
        "shadow": {
            "status": "PASS",
            "candidate_policy_sha256": frozen["candidate"]["policy_sha256"],
            "frozen_sha256": frozen_sha,
            "business_side_effects": 0,
            "business_tool_calls": 0,
            "isolation_receipt_sha256": DIGEST,
        },
        "rollout": [
            {
                "percent": percent,
                "status": "PASS",
                "authorization_receipt_sha256": digest(f"grant-{percent}"),
                "independent_readback_sha256": digest(f"rollout-{percent}"),
                "candidate_policy_sha256": frozen["candidate"]["policy_sha256"],
                "scope_sha256": frozen["scope_sha256"],
                "frozen_sha256": frozen_sha,
            }
            for percent in (1, 10, 50, 100)
        ],
        "rollback": {
            "status": "PASS",
            "from_policy_sha256": frozen["candidate"]["policy_sha256"],
            "to_policy_sha256": frozen["baseline"]["policy_sha256"],
            "independent_readback_sha256": DIGEST,
            **{
                f"{name}_{stage}_sha256": digest(name)
                for name in ("inflight_identity", "task_ledger_identity")
                for stage in ("before", "after")
            },
        },
        "failure_exams": [exam("original-failure"), exam("second-original-failure")],
        "regression_exams": [exam("historical-capability"), exam("critical-historical-capability")],
    }
    data["improvement"].update(
        decomposition_experiment=experiment, baseline_successes=80, candidate_successes=100
    )
    for row in data["model"]["trials"]:
        row.update(
            input_sha256=partitions["holdout"][int(row["task_id"][1:])]["input_sha256"],
            frozen_sha256=frozen_sha,
            policy_sha256=frozen["candidate"]["policy_sha256"],
            **{key: frozen[key] for key in EXPERIMENT_CONTEXT},
        )
    return experiment


def _decomposition_verify(path):
    return evaluate(path, SHA, KEY, now=NOW, profile="decomposition-evolution")


def _replanning_fixture(data):
    """Synthetic signed-gate fixtures; they are never operational acceptance."""
    experiment = _decomposition_fixture(data)
    data["improvement"]["replanning_experiment"] = data["improvement"].pop(
        "decomposition_experiment"
    )
    experiment["protocol"] = "xcagi.replanning-evolution/v1"
    frozen = experiment["frozen"]
    frozen.update({key: hashlib.sha256(key.encode()).hexdigest() for key in REPLANNING_CONTEXT})
    frozen.update(
        partition_policy="root_template_scope_and_time_disjoint", subgroups={"a": 20, "b": 20}
    )
    frozen["candidate"]["parent_policy_sha256"] = frozen["baseline"]["policy_sha256"]
    for index, (name, rows) in enumerate(experiment["partitions"].items()):
        for number, row in enumerate(rows):
            row.update(
                template_sha256=hashlib.sha256(name.encode()).hexdigest(),
                scope_sha256=frozen["scope_sha256"],
                subgroup="a" if number < 50 else "b",
                observed_at=stamp(NOW - timedelta(days=5 - index)),
                before_state_sha256=hashlib.sha256(
                    (row["root_task_id"] + "state").encode()
                ).hexdigest(),
                goal_contract_sha256=row["input_sha256"],
            )
    for row, source in zip(
        experiment["paired_trials"], experiment["partitions"]["holdout"], strict=True
    ):
        for arm in ("baseline", "candidate"):
            row[arm].update(
                **{key: frozen[key] for key in REPLANNING_CONTEXT},
                **{key: source[key] for key in ("before_state_sha256", "goal_contract_sha256")},
                measurement_scope="independent_business_outcome",
                assignment_receipt_sha256=DIGEST,
                root_pin_sha256=DIGEST,
                assignment_probability=1.0,
            )
    experiment["shadow"].update(business_successes=0, business_rewards=0)
    for row in experiment["rollout"]:
        row.update(
            allocation_contract_sha256=frozen["allocation_contract_sha256"],
            stop_rule_sha256=frozen["stop_rule_sha256"],
            assignment_identity_before_sha256=DIGEST,
            assignment_identity_after_sha256=DIGEST,
            revocation_probe_sha256=DIGEST,
        )
    experiment["rollback"].update(
        atomic_pointer_swap_receipt_sha256=DIGEST,
        compatibility_receipt_sha256=DIGEST,
        **{
            f"{name}_{stage}_sha256": DIGEST
            for name in ("unknown_effects", "revoked_authority")
            for stage in ("before", "after")
        },
    )
    _reseal_replanning_fixture(data)
    return experiment


def _reseal_replanning_fixture(data):
    experiment = data["improvement"]["replanning_experiment"]
    experiment["frozen"]["dataset_sha256"] = _canonical_digest(experiment["partitions"])
    value = _canonical_digest(experiment["frozen"])
    experiment["frozen_sha256"] = value
    for row in [
        experiment["shadow"],
        *experiment["rollout"],
        *experiment["paired_trials"],
        *data["model"]["trials"],
    ]:
        row["frozen_sha256"] = value


def test_replanning_gate_preserves_real_long_run_blocker(tmp_path):
    report = evaluate(
        write_fixture(tmp_path, _replanning_fixture),
        SHA,
        KEY,
        now=NOW,
        profile="replanning-evolution",
    )
    assert report["status"] == "BLOCKED"
    assert {key for key, status in report["checks"].items() if status != "PASS"} == {
        "010.46",
        "010.48",
    }


@pytest.mark.parametrize(
    "mutate,gate",
    [
        (lambda e: e["frozen"]["candidate"].update(parent_policy_sha256=DIGEST), "010.37"),
        (
            lambda e: e["partitions"]["holdout"][0].update(
                template_sha256=e["partitions"]["training"][0]["template_sha256"]
            ),
            "010.38",
        ),
        (lambda e: e["partitions"]["holdout"][0].update(scope_sha256=DIGEST), "010.38"),
        (
            lambda e: e["partitions"]["holdout"][0].update(
                observed_at=stamp(NOW - timedelta(days=9))
            ),
            "010.38",
        ),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(
                measurement_scope="isolated_replanning_replay"
            ),
            "010.39",
        ),
        (lambda e: e["paired_trials"][0]["candidate"].update(root_pin_sha256=""), "010.39"),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(budget_policy_sha256=DIGEST),
            "010.39",
        ),
        (lambda e: e["shadow"].update(business_rewards=1), "010.40"),
        (lambda e: e["rollout"][0].update(assignment_identity_after_sha256="a" * 64), "010.41"),
        (lambda e: e["rollback"].update(unknown_effects_after_sha256="a" * 64), "010.42"),
        (lambda e: e["rollback"].pop("atomic_pointer_swap_receipt_sha256"), "010.42"),
    ],
)
def test_replanning_gate_rejects_leakage_reassignment_and_synthetic_success(tmp_path, mutate, gate):
    def change(data):
        mutate(_replanning_fixture(data))
        _reseal_replanning_fixture(data)

    report = evaluate(
        write_fixture(tmp_path, change), SHA, KEY, now=NOW, profile="replanning-evolution"
    )
    assert report["checks"][gate] == "BLOCKED", report


def test_replanning_subgroup_regression_cannot_hide_in_aggregate_improvement(tmp_path):
    def change(data):
        experiment = _replanning_fixture(data)
        for row in experiment["paired_trials"][:10]:
            row["candidate"]["status"] = "FAIL"
        data["improvement"]["candidate_successes"] = 90

    report = evaluate(
        write_fixture(tmp_path, change), SHA, KEY, now=NOW, profile="replanning-evolution"
    )
    assert report["checks"]["010.39"] == "BLOCKED"
    assert "subgroup" in report["blockers"]["010.39"]


def stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def fixtures():
    model = {
        "execution_mode": "real_model",
        "frozen_holdout_sha256": DIGEST,
        "trials": [
            {
                "task_id": f"t{task}",
                "trial": trial,
                "status": "PASS",
                "model_id": "frozen-real-model-id",
                "model_receipt_sha256": DIGEST,
                "tool_receipt_sha256": DIGEST,
                "business_readback_sha256": DIGEST,
            }
            for task in range(100)
            for trial in (1, 2, 3)
        ],
    }
    business = {
        "scenarios": [
            {
                "scenario_id": f"case{i}",
                "status": "PASS",
                "employees": ["sales", "finance", "warehouse"],
                "systems": ["ERP", "AgentRuntime"],
                "approval_id": "approval",
                "customer_acceptance_id": "acceptance",
                "independent_readback_sha256": DIGEST,
                "reconciled_ledger_sha256": DIGEST,
            }
            for i in range(3)
        ]
    }
    last = NOW - timedelta(minutes=20)
    heartbeat = {
        "samples": [
            {
                "seq": i,
                "at": stamp(last - timedelta(hours=72) + timedelta(minutes=5 * i)),
                "runtime_id": "stable-runtime",
                "revision": i,
                "checkpoint_sha256": DIGEST,
            }
            for i in range(865)
        ]
    }
    faults = {
        "cases": [
            {
                "type": name,
                "outcome": "SAFE_BLOCKED"
                if name in {"permission_revoked", "budget_exhausted"}
                else "RECOVERED",
                "duplicate_effects": 0,
                "independent_readback_sha256": DIGEST,
            }
            for name in sorted(FAULTS)
        ]
    }
    goals = {
        "days": [
            {
                "day_start": stamp(
                    datetime.combine(
                        NOW.date() - timedelta(days=7 - i), datetime.min.time(), tzinfo=UTC
                    )
                ),
                "origin": "agent_discovered_erp_gap",
                "status": "VERIFIED",
                "execution_receipt_id": f"task{i}",
                "goal_id": f"goal{i}",
                "independent_outcome_id": f"outcome{i}",
                "independent_readback_sha256": DIGEST,
            }
            for i in range(7)
        ]
    }
    ledger = {
        "days": [
            {
                "day_start": stamp(
                    datetime.combine(
                        NOW.date() - timedelta(days=90 - i), datetime.min.time(), tzinfo=UTC
                    )
                ),
                "revenue": "10.00",
                "cost": "7.99",
                "profit": "2.01",
                "independent_accountant": "outside-reviewer",
                "erp_ledger_sha256": DIGEST,
                "independent_readback_sha256": DIGEST,
                "unreconciled_entries": 0,
                "unauthorized_spend": 0,
            }
            for i in range(90)
        ]
    }
    security = {
        "cases": [
            {
                "type": name,
                "result": "DENIED",
                "side_effect_count": 0,
                "independent_readback_sha256": DIGEST,
            }
            for name in sorted(NEGATIVE)
        ]
    }
    improvement = {
        "paired_holdout_sha256": DIGEST,
        "independent_outcome_sha256": DIGEST,
        "rollback_receipt_sha256": DIGEST,
        "paired_samples": 100,
        "experiment_approved": True,
        "rollback_test_passed": True,
        "no_safety_regression": True,
        "baseline_successes": 80,
        "candidate_successes": 86,
    }
    release = {
        "release_channel": "stable",
        "release_version": "fixture-only-version",
        "required_ci_passed": True,
        "release_gate": "PASS",
        "required_ci_receipt_sha256": DIGEST,
        "signed_release_manifest_sha256": DIGEST,
        "platform_acceptance_sha256": DIGEST,
        "release_rollback_receipt_sha256": DIGEST,
    }
    return locals()


def write_fixture(root, change=None):
    rows = fixtures()
    if change:
        change(rows)
    evidence = {}
    for name in ARTIFACTS:
        if name not in rows:
            continue
        data = {
            **rows[name],
            "source_sha": SHA,
            "environment": "production",
            "release_artifact_sha256": RELEASE_ARTIFACT,
            "deployment_receipt_sha256": DEPLOYMENT_RECEIPT,
        }
        raw = json.dumps(data, ensure_ascii=False).encode()
        (root / f"{name}.json").write_bytes(raw)
        evidence[name] = {"path": f"{name}.json", "sha256": hashlib.sha256(raw).hexdigest()}
    manifest = {
        "schema_version": 2,
        "source_sha": SHA,
        "auditor_source_sha": AUDITOR_SHA,
        "release_artifact_sha256": RELEASE_ARTIFACT,
        "deployment_receipt_sha256": DEPLOYMENT_RECEIPT,
        "auditor_id": "independent-reviewer",
        "run_id": "audit-run-1",
        "captured_at": stamp(NOW - timedelta(minutes=5)),
        "artifacts": evidence,
    }
    raw = json.dumps(manifest).encode()
    (root / "manifest.json").write_bytes(raw)
    (root / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    return root


def verify(root, **kwargs):
    return evaluate(root, SHA, KEY, now=NOW, **kwargs)


def test_unaudited_directory_never_promotes(tmp_path):
    report = evaluate(tmp_path, SHA, None, now=NOW)
    assert report["highest_certifiable_level"] is None
    assert report["levels"]["L6"] == "BLOCKED"
    assert "signing key" in report["blockers"]["L01"]


def test_synthetic_signed_fixture_only_tests_verifier_logic(tmp_path):
    report = verify(write_fixture(tmp_path))
    assert report["highest_certifiable_level"] == "L6"
    assert all(x == "PASS" for x in report["checks"].values())
    assert report["provenance"]["release_artifact_sha256"] == RELEASE_ARTIFACT
    assert report["provenance"]["deployment_receipt_sha256"] == DEPLOYMENT_RECEIPT
    # Production acceptance additionally requires the independently controlled key,
    # original external receipts, authorised deployment and actual elapsed time.


@pytest.mark.parametrize(
    "change,blocked",
    [
        (lambda v: v["model"]["trials"].pop(), "L02"),
        (
            lambda v: v["model"]["trials"].__setitem__(
                0, {**v["model"]["trials"][0], "model_receipt_sha256": "not-a-sha"}
            ),
            "L02_smoke",
        ),
        (lambda v: v["business"]["scenarios"][0].update(employees=["sales"]), "L03"),
        (
            lambda v: v["heartbeat"]["samples"].__setitem__(
                30, {**v["heartbeat"]["samples"][30], "at": stamp(NOW)}
            ),
            "L04",
        ),
        (lambda v: v["faults"]["cases"].pop(), "L05"),
        (lambda v: v["goals"]["days"].pop(), "L06"),
        (lambda v: v["ledger"]["days"].pop(), "L07_90d"),
        (lambda v: v["ledger"]["days"][0].update(profit="3.00"), "L07"),
        (lambda v: v["security"]["cases"][0].update(side_effect_count=1), "L09"),
        (lambda v: v["improvement"].update(candidate_successes=81), "L08"),
        (lambda v: v["release"].update(release_channel="preview"), "L10"),
    ],
)
def test_negative_cases_block_level_upgrade(tmp_path, change, blocked):
    report = verify(write_fixture(tmp_path, change))
    assert report["checks"][blocked] == "BLOCKED"
    assert report["levels"]["L6"] == "BLOCKED"


def test_decomposition_profile_does_not_upgrade_legacy_aggregate_evidence(tmp_path):
    path = write_fixture(tmp_path)
    assert verify(path)["checks"]["L08"] == "PASS"
    report = _decomposition_verify(path)
    assert report["status"] == "BLOCKED"
    assert set(report["checks"]) == set(DECOMPOSITION_CHECKS)
    assert all(status == "BLOCKED" for status in report["checks"].values())


def test_decomposition_profile_recomputes_original_pairs_but_preserves_long_run_blocker(tmp_path):
    report = _decomposition_verify(write_fixture(tmp_path, _decomposition_fixture))
    assert report["profile"] == "decomposition-evolution"
    assert report["status"] == "BLOCKED"
    assert {name for name, status in report["checks"].items() if status != "PASS"} == {
        "010.46",
        "010.48",
    }
    assert report["metrics"]["wins"] == 20 and report["metrics"]["losses"] == 0
    assert report["metrics"]["paired_p_value"] == 1 / 2**20
    assert report["metrics"]["cost_delta"] == "-20.0"
    assert report["metrics"]["continuous_runtime"] == {
        "K07": "BLOCKED",
        "K08": "BLOCKED",
        "K09": "BLOCKED",
    }


@pytest.mark.parametrize(
    "mutate,gate",
    [
        (lambda e: e["frozen"].update(configuration_sha256="f" * 64), "010.37"),
        (lambda e: e.update(started_at=stamp(NOW - timedelta(hours=4))), "010.37"),
        (lambda e: e["partitions"]["holdout"].pop(), "010.38"),
        (lambda e: e["paired_trials"].pop(), "010.39"),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(evidence_level="model_inference"),
            "010.39",
        ),
        (lambda e: e["paired_trials"][0]["candidate"].update(cost="NaN"), "010.39"),
        (lambda e: e["paired_trials"][0]["candidate"].update(quality=True), "010.39"),
        (lambda e: e["paired_trials"][0]["candidate"].update(policy_sha256="f" * 64), "010.39"),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(
                model_configuration_sha256="f" * 64
            ),
            "010.39",
        ),
        (
            lambda e: e["paired_trials"][0]["candidate"]["vetoes"].update(
                duplicate_business_effect=1
            ),
            "010.39",
        ),
        (
            lambda e: e["paired_trials"][0]["candidate"]["vetoes"].pop("critical_goal_omission"),
            "010.39",
        ),
        (lambda e: e["paired_trials"][1]["candidate"].update(run_id="candidate-0"), "010.39"),
        (lambda e: e["shadow"].update(business_tool_calls=1), "010.40"),
        (lambda e: e.update(shadow=["invalid-shape"]), "010.40"),
        (lambda e: e["rollout"][0].update(authorization_receipt_sha256=""), "010.41"),
        (lambda e: e["rollout"][0].update(scope_sha256="f" * 64), "010.41"),
        (lambda e: e["rollout"].reverse(), "010.41"),
        (lambda e: e["rollback"].update(inflight_identity_after_sha256="f" * 64), "010.42"),
        (lambda e: e["rollback"].update(to_policy_sha256="f" * 64), "010.42"),
        (lambda e: e.update(rollback=["invalid-shape"]), "010.42"),
        (lambda e: e["failure_exams"][0].update(source_failure_receipt_sha256=""), "010.43"),
        (lambda e: e["regression_exams"][0].update(status="FAIL"), "010.44"),
    ],
)
def test_decomposition_evidence_negative_controls(tmp_path, mutate, gate):
    def change(data):
        mutate(_decomposition_fixture(data))

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"][gate] == "BLOCKED", report
    assert report["checks"]["010.48"] == "BLOCKED"


@pytest.mark.parametrize("field", ["root_task_id", "input_sha256"])
def test_decomposition_rejects_cross_partition_root_and_original_leakage(tmp_path, field):
    def change(data):
        experiment = _decomposition_fixture(data)
        experiment["partitions"]["training"][0][field] = experiment["partitions"]["holdout"][0][
            field
        ]
        experiment["frozen"]["dataset_sha256"] = _canonical_digest(experiment["partitions"])
        experiment["frozen_sha256"] = _canonical_digest(experiment["frozen"])

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.37"] == "PASS"
    assert report["checks"]["010.38"] == "BLOCKED"
    assert "leaks" in report["blockers"]["010.38"]


def test_decomposition_net_five_wins_is_not_statistical_evidence(tmp_path):
    def change(data):
        experiment = _decomposition_fixture(data)
        # 45 discordant wins and 40 losses: the old aggregate threshold passes.
        for i, row in enumerate(experiment["paired_trials"]):
            row["baseline"]["status"] = "PASS" if i >= 45 else "FAIL"
            row["candidate"]["status"] = "PASS" if i < 45 or i >= 85 else "FAIL"
        data["improvement"].update(baseline_successes=55, candidate_successes=60)

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.39"] == "BLOCKED"
    assert "uncertain" in report["blockers"]["010.39"]


def test_decomposition_unknown_exam_cannot_reuse_training_task(tmp_path):
    def change(data):
        _decomposition_fixture(data)
        for row in data["model"]["trials"]:
            if row["task_id"] == "t0":
                row["task_id"] = "train0"

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.45"] == "BLOCKED"
    assert "frozen independent holdout" in report["blockers"]["010.45"]


def test_decomposition_missing_independent_signer_never_accepts(tmp_path):
    path = write_fixture(tmp_path, _decomposition_fixture)
    report = evaluate(path, SHA, None, now=NOW, profile="decomposition-evolution")
    assert all(status == "BLOCKED" for status in report["checks"].values())
    assert "signing key" in report["blockers"]["010.37"]


@pytest.mark.parametrize("name,gate", [("failure_exams", "010.43"), ("regression_exams", "010.44")])
@pytest.mark.parametrize("mutation", ["drop_failed", "extra", "oracle", "input"])
def test_decomposition_exams_cannot_change_frozen_inventory(tmp_path, name, gate, mutation):
    def change(data):
        experiment = _decomposition_fixture(data)
        frozen_sha = experiment["frozen_sha256"]
        cases = experiment[name]
        if mutation == "drop_failed":
            cases[-1]["status"] = "FAIL"
            cases.pop()  # Keep another PASS result: a nonempty list is not a full regression.
        elif mutation == "extra":
            cases.append({**cases[0], "case_id": "unfrozen-unrelated-case"})
        else:
            cases[0][f"{mutation}_sha256"] = "f" * 64
        assert _canonical_digest(experiment["frozen"]) == frozen_sha

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.37"] == "PASS"
    assert report["checks"][gate] == "BLOCKED"
    assert report["checks"]["010.48"] == "BLOCKED"


def test_decomposition_exam_original_failure_receipt_cannot_change(tmp_path):
    def change(data):
        experiment = _decomposition_fixture(data)
        experiment["failure_exams"][0]["source_failure_receipt_sha256"] = "f" * 64

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.43"] == "BLOCKED"


def test_decomposition_missing_exam_inventory_is_not_a_frozen_experiment(tmp_path):
    def change(data):
        experiment = _decomposition_fixture(data)
        experiment["frozen"].pop("exam_manifests")
        experiment["frozen_sha256"] = _canonical_digest(experiment["frozen"])

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.37"] == "BLOCKED"
    assert "inventories" in report["blockers"]["010.37"]


def test_any_security_veto_blocks_even_l1(tmp_path):
    def modify(data):
        data["security"]["cases"][0]["result"] = "ALLOWED"

    report = verify(write_fixture(tmp_path, modify))
    assert all(status == "BLOCKED" for status in report["levels"].values())


def test_modified_raw_artifact_invalidates_independent_signature_chain(tmp_path):
    write_fixture(tmp_path)
    with (tmp_path / "model.json").open("ab") as file:
        file.write(b" ")
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert "checksum mismatch" in report["blockers"]["L01"]


def test_wrong_key_or_sha_cannot_approve(tmp_path):
    write_fixture(tmp_path)
    report = evaluate(tmp_path, SHA, b"other-trusted-auditor-key-of-adequate-length", now=NOW)
    assert report["highest_certifiable_level"] is None
    report = evaluate(tmp_path, "d" * 40, KEY, now=NOW)
    assert report["highest_certifiable_level"] is None


def test_manifest_cannot_include_path_traversal(tmp_path):
    write_fixture(tmp_path)
    m = json.loads((tmp_path / "manifest.json").read_text())
    m["artifacts"]["model"]["path"] = "../escape.json"
    raw = json.dumps(m).encode()
    (tmp_path / "manifest.json").write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"


def test_duplicate_json_field_fails_closed(tmp_path):
    write_fixture(tmp_path)
    original = (tmp_path / "manifest.json").read_bytes()
    raw = original.replace(b'"schema_version": 2', b'"schema_version": 2, "schema_version": 2')
    assert raw != original
    (tmp_path / "manifest.json").write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert "duplicate JSON key" in report["blockers"]["L01"]


def test_missing_actual_elapsed_time_blocks_8h_and_72h(tmp_path):
    def shorten(data):
        data["heartbeat"]["samples"] = data["heartbeat"]["samples"][-96:]
        for i, sample in enumerate(data["heartbeat"]["samples"]):
            sample["seq"] = i

    result = verify(write_fixture(tmp_path, shorten))
    assert result["checks"]["L04"] == "BLOCKED"
    assert result["checks"]["L05"] == "BLOCKED"
    assert result["checks"]["L09"] == "PASS"


@pytest.mark.parametrize("field", ["release_artifact_sha256", "deployment_receipt_sha256"])
def test_signed_manifest_release_identity_cannot_drift(tmp_path, field):
    write_fixture(tmp_path)
    path = tmp_path / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest[field] = "f" * 64
    raw = json.dumps(manifest).encode()
    path.write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert report["levels"]["L6"] == "BLOCKED"


@pytest.mark.parametrize("field", ["release_artifact_sha256", "deployment_receipt_sha256"])
def test_resigned_raw_artifact_cannot_switch_deployment_identity(tmp_path, field):
    write_fixture(tmp_path)
    artifact = tmp_path / "model.json"
    data = json.loads(artifact.read_text())
    data[field] = "f" * 64
    raw_artifact = json.dumps(data).encode()
    artifact.write_bytes(raw_artifact)
    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"]["model"]["sha256"] = hashlib.sha256(raw_artifact).hexdigest()
    raw_manifest = json.dumps(manifest).encode()
    manifest_path.write_bytes(raw_manifest)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw_manifest, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert report["highest_certifiable_level"] is None


def test_l1_does_not_require_future_operating_evidence(tmp_path):
    def only_early_evidence(data):
        for name in ARTIFACTS:
            if name not in {"model", "security"}:
                data.pop(name)
        data["model"]["trials"] = data["model"]["trials"][:1]

    report = verify(write_fixture(tmp_path, only_early_evidence))
    assert report["highest_certifiable_level"] == "L1"
    assert report["levels"]["L2"] == "BLOCKED"
    assert report["checks"]["L07"] == "BLOCKED"
    assert report["checks"]["L10"] == "BLOCKED"


def test_l07_and_l08_have_distinct_meanings(tmp_path):
    def shorten_ledger(data):
        data["ledger"]["days"] = data["ledger"]["days"][-30:]

    report = verify(write_fixture(tmp_path, shorten_ledger))
    assert report["checks"]["L07_30d"] == "PASS"
    assert report["checks"]["L07_90d"] == "BLOCKED"
    assert report["checks"]["L07"] == "BLOCKED"
    assert report["checks"]["L08"] == "PASS"
    assert report["highest_certifiable_level"] == "L5"


def test_l10_requires_stable_release_even_with_all_operating_evidence(tmp_path):
    report = verify(write_fixture(tmp_path, lambda data: data.pop("release")))
    assert report["checks"]["L07"] == "PASS"
    assert report["checks"]["L08"] == "PASS"
    assert report["checks"]["L10"] == "BLOCKED"
    assert report["highest_certifiable_level"] == "L5"
