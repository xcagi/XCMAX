"""Run WG10's existing fault paths; require original live-model receipts for acceptance.

--faults-only is the credential-free PR lane. It never declares WG10 accepted.
--contracts-only runs the cross-module boundary matrix without native network tools.
The default also verifies the existing protected-main 13x3 holdout artifacts;
it does not create credentials, qualify a route or substitute a model response.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import os
import subprocess
import sys
from pathlib import Path

from defusedxml import ElementTree

ROOT = Path(__file__).resolve().parents[2]
APP = "tests/test_application/"
WORKERS = APP + "test_agent_worker_fault_injection.py"
STATES = APP + "test_agent_state_fault_properties.py"
CASES = {
    "J01": ("tests/stability/test_model_transport_faults.py",),
    "J02": ("tests/stability/test_continuity_fault_injection.py",),
    "J03": (
        WORKERS + "::test_random_checkpoint_kill_preserves_progress_and_has_one_takeover",
        APP
        + "test_native_task_recovery.py::test_process_exit_real_startup_resumes_native_checkpoint_without_repeating_receipt",
        APP
        + "test_native_task_recovery.py::test_restart_preserves_exact_queued_approval_before_first_write",
    ),
    "J04": (WORKERS + "::test_sqlite_write_lock_retries_in_dispatcher_without_losing_task",),
    "J05": (
        APP + "test_idempotency_recovery_e23_e24.py",
        APP + "test_tool_idempotency.py",
    ),
    "J06": (
        WORKERS + "::test_random_checkpoint_kill_preserves_progress_and_has_one_takeover",
        APP
        + "test_task_execution_repository.py::test_independent_processes_cannot_claim_the_same_run",
    ),
    "J07": (STATES + "::TestDurableLifecycleFaultMachine",),
    "J08": (
        STATES + "::test_cancel_fences_late_result_after_sql_reconnect",
        STATES + "::test_nonterminal_pause_allows_fresh_control_generation",
        APP
        + "test_xiaox_queued_runtime.py::test_control_after_claim_does_not_let_generation_zero_start",
    ),
    "J09": (
        APP + "test_stale_run_reconciler.py",
        APP + "test_stale_handoff_recovery.py",
        APP + "test_xiaox_queued_runtime.py",
        APP + "test_xiaox_goal_verifier.py",
        APP + "test_xiaox_goal_source_evidence.py",
        APP + "test_xiaox_goal_verifier_transport.py",
        APP + "test_conversation_turn_receipts.py",
        APP
        + "test_native_task_recovery_receipts.py::test_concurrent_retry_preserves_original_write_receipt_and_atomically_requeues_same_run",
        APP + "test_agent_run_repository.py",
        APP + "test_chat_stream_run_interruption.py",
    ),
}
# Production producer/consumer paths; external model/provider responses remain fixtures.
CONTRACT_CASES = {
    "C01": (
        APP + "test_cross_module_execution_contracts.py",
        APP
        + "test_approval_transaction.py::test_process_death_preserves_atomic_approval_and_pollable_dispatch",
        APP
        + "test_approval_session_renewal.py::test_enqueue_failure_rolls_back_session_and_allows_retry",
    ),
    "C02": (
        APP + "test_cross_module_recovery_faults.py",
        APP + "test_cross_module_import_transactions.py",
        APP
        + "test_cross_module_execution_transactions.py::test_stale_cross_module_claim_cannot_reach_business_writes",
        APP
        + "test_customer_uncertain_entrypoint_receipts.py::test_committed_customer_uncertainty_survives_real_entrypoint",
        APP
        + "test_native_task_recovery_receipts.py::test_retry_queue_failure_rolls_back_receipt_and_terminal_transition",
        APP
        + "test_native_task_recovery_receipts.py::test_original_write_receipt_settles_open_effect_before_another_worker_takes_lease",
    ),
    "C03": (
        APP
        + "test_goal_verification_task.py::test_late_review_cannot_override_original_control_or_authority",
        APP
        + "test_goal_verification_task.py::test_receipt_committed_between_snapshot_and_cas_invalidates_old_verdict",
        APP
        + "test_goal_verification_task.py::test_expired_worker_lease_cannot_publish_a_late_semantic_verdict",
        APP
        + "test_goal_verification_recovery.py::test_crash_recovery_never_clears_a_child_effect_from_parent_verified_flags_alone",
        APP
        + "test_goal_verification_recovery.py::test_process_loss_does_not_clear_an_unknown_model_charge_or_start_a_new_review",
        APP
        + "test_verification_recovery.py::test_queue_changed_during_crash_reverification_fails_same_transaction_cas",
        APP
        + "test_xiaox_workbook_receipt_recovery.py::test_reverify_original_child_releases_scoped_file_without_dispatch",
        APP
        + "test_xiaox_chat_delivery.py::test_dispatcher_recovers_chat_delivery_after_restart_without_reexecuting",
        APP
        + "test_xiaox_chat_delivery.py::test_delivery_cannot_publish_snapshot_cancelled_after_scan",
    ),
    "C04": (
        "tests/test_replanning_local_outcomes.py",
        "tests/test_neuro_bus/test_replanning_experience.py"
        "::test_original_local_outcome_writer_reaches_sql_feedback_without_routing_credit",
        "tests/test_neuro_bus/test_replanning_experience.py"
        "::test_original_local_outcome_loses_training_authority_when_original_source_is_removed",
        "tests/test_neuro_bus/test_replanning_consumer.py",
    ),
}
MEASURED_CASES = {
    "lease_takeover": (
        WORKERS + "::test_random_checkpoint_kill_preserves_progress_and_has_one_takeover",
        "eligible lease (injected expiry clock) to verified SQL takeover",
    ),
    "queue_reconciliation": (
        WORKERS + "::test_sqlite_write_lock_retries_in_dispatcher_without_losing_task",
        "SQLite unlock to verified original cancelled queue state",
    ),
    "side_effect_protection": (
        "tests/stability/test_continuity_fault_injection.py"
        "::test_committed_effect_with_lost_receipt_is_never_replayed",
        "toxic removal to SQL readback and verified replay protection; outcome remains unknown",
    ),
}
_DESELECTED = 0


def pytest_deselected(items):
    global _DESELECTED
    _DESELECTED += len(items)


def pytest_collection_finish(session):
    """Native pytest hook: record the exact matrix before execution."""
    destination = os.environ.get("XCAGI_FAULT_COLLECTION_PATH")
    if destination:
        Path(destination).write_text(
            json.dumps(
                {"nodes": [item.nodeid for item in session.items], "deselected": _DESELECTED}
            ),
            encoding="utf-8",
        )


def selectors(matrix: dict | None = None) -> list[str]:
    selected = {
        selector for group in (CASES if matrix is None else matrix).values() for selector in group
    }
    return sorted(s for s in selected if "::" not in s or s.split("::")[0] not in selected)


def _matches(case, selector: str) -> bool:
    module, *names = selector.split("::")
    prefix = ".".join([module.removesuffix(".py").replace("/", "."), *names])
    actual = case.attrib.get("classname", "") + "." + case.attrib.get("name", "").split("[")[0]
    return actual == prefix or actual.startswith(prefix + ".")


def _native_cases(path: Path, collection: Path) -> list:
    """Require exactly the native collection, including every parameter and no deselection."""
    cases = list(ElementTree.parse(path).getroot().iter("testcase"))
    collected = json.loads(collection.read_text())
    expected_ids = {
        ".".join([parts[0].removesuffix(".py").replace("/", "."), *parts[1:]])
        for node in collected["nodes"]
        if isinstance(node, str)
        for parts in [node.split("::")]
    }
    actual_ids = [
        case.attrib.get("classname", "") + "." + case.attrib.get("name", "") for case in cases
    ]
    if (
        collected["deselected"] != 0
        or not expected_ids
        or len(expected_ids) != len(collected["nodes"])
        or len(actual_ids) != len(expected_ids)
        or set(actual_ids) != expected_ids
    ):
        raise ValueError("fault matrix was deselected, duplicated or not completely executed")
    return cases


def summarize_faults(path: Path, collection: Path, matrix: dict | None = None) -> dict:
    """Reject omissions, skips, xfails and failures using native pytest JUnit."""
    cases = _native_cases(path, collection)
    groups = {}
    for key, expected in (CASES if matrix is None else matrix).items():
        selected = [case for case in cases if any(_matches(case, item) for item in expected)]
        missing = [item for item in expected if not any(_matches(case, item) for case in cases)]
        failed = sum(
            case.find("failure") is not None or case.find("error") is not None for case in selected
        )
        skipped = sum(case.find("skipped") is not None for case in selected)
        groups[key] = {
            "status": "FAIL" if failed else "BLOCKED" if missing or skipped else "PASS",
            "tests": len(selected),
            "failed": failed,
            "skipped": skipped,
            "missing": missing,
        }
    return groups


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate measurement field")
    return result


def _measurement(case, scope):
    values = case.findall("./properties/property[@name='xcagi.recovery_006']")
    if len(values) != 1:
        raise ValueError("requires exactly one automatic SQL measurement")
    sample = json.loads(values[0].attrib["value"], object_pairs_hook=_unique_fields)
    if not isinstance(sample, dict) or set(sample) != {
        "evidence_kind",
        "scope",
        "outcome",
        "duration_seconds",
        "identity_before",
        "identity_after",
        "completed_step_ids_before_fault",
        "completed_step_ids_after_recovery",
        "effect_counts",
    }:
        raise ValueError("incomplete or unexpected measurement fields")
    protection = scope == "side_effect_protection"
    duration = sample["duration_seconds"]
    if (
        sample["evidence_kind"] != "measured_engineering_fixture"
        or sample["scope"] != scope
        or sample["outcome"] != ("protected_unknown" if protection else "recovered")
        or type(duration) not in (int, float)
        or not math.isfinite(duration)
        or duration < 0
    ):
        raise ValueError("invalid measurement scope, outcome or monotonic duration")
    identity_keys = (
        {"ledger_scope_key", "fingerprint"}
        if protection
        else {"run_id", "task_id", "user_id", "tenant_id"}
    )
    for name in ("identity_before", "identity_after"):
        identity = sample[name]
        if (
            not isinstance(identity, dict)
            or set(identity) != identity_keys
            or any(
                not isinstance(value, str) or (not value and key != "tenant_id")
                for key, value in identity.items()
            )
        ):
            raise ValueError("invalid original SQL identity")
    for name in ("completed_step_ids_before_fault", "completed_step_ids_after_recovery"):
        steps = sample[name]
        if protection:
            if steps is not None:
                raise ValueError("external-effect fixture does not measure task checkpoints")
        elif (
            not isinstance(steps, list)
            or any(not isinstance(step, str) or not step for step in steps)
            or len(steps) != len(set(steps))
        ):
            raise ValueError("invalid SQL checkpoint step identities")
    effects = sample["effect_counts"]
    if protection:
        if (
            not isinstance(effects, dict)
            or not effects
            or any(not key or type(count) is not int or count < 1 for key, count in effects.items())
        ):
            raise ValueError("invalid committed external SQL effect counts")
    elif effects is not None:
        raise ValueError("queue fixture does not measure business effects")
    return sample


def summarize_recovery(path: Path, collection: Path) -> dict:
    """Collect actual fixture observations, never synthesize production recovery evidence."""
    cases = _native_cases(path, collection)
    groups = {}
    for scope, (selector, timing_scope) in MEASURED_CASES.items():
        selected = [case for case in cases if _matches(case, selector)]
        samples, unknown = [], []
        failed = any(
            case.find("failure") is not None or case.find("error") is not None for case in selected
        )
        for case in selected:
            node = case.attrib["classname"] + "." + case.attrib["name"]
            try:
                if any(case.find(tag) is not None for tag in ("failure", "error", "skipped")):
                    raise ValueError("fixture failed, skipped or xfailed")
                samples.append({"nodeid": node, **_measurement(case, scope)})
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                unknown.append({"nodeid": node, "reason": str(error)})
        complete = bool(selected) and not unknown
        identities = [s["identity_before"] == s["identity_after"] for s in samples]
        retained = sum(identities)
        progress = [
            len(
                set(s["completed_step_ids_before_fault"])
                - set(s["completed_step_ids_after_recovery"])
            )
            for s in samples
            if s["completed_step_ids_before_fault"] is not None
        ]
        duplicates = [
            sum(count - 1 for count in s["effect_counts"].values())
            for s in samples
            if s["effect_counts"] is not None
        ]
        failed = failed or retained < len(samples) or any(progress) or any(duplicates)
        durations = [s["duration_seconds"] for s in samples]
        groups[scope] = {
            "status": "FAIL" if failed else "MEASURED" if complete else "BLOCKED",
            "timing_scope": timing_scope,
            "collected_cases": len(selected),
            "measured_cases": len(samples),
            "missing": [] if selected else [selector],
            "unknown": unknown,
            "metrics": {
                "recovery_success_percent": (
                    100
                    * sum(kept and not lost for kept, lost in zip(identities, progress))
                    / len(selected)
                    if complete and scope != "side_effect_protection"
                    else None
                ),
                "identity_retained_percent": 100 * retained / len(selected) if complete else None,
                "confirmed_progress_lost": sum(progress) if complete and progress else None,
                "duplicate_business_effects": sum(duplicates) if complete and duplicates else None,
                "mean_duration_seconds": sum(durations) / len(durations) if complete else None,
                "max_duration_seconds": max(durations) if complete else None,
            },
            "samples": samples,
        }
    return {
        "evidence_kind": "measured_engineering_fixture",
        "production_acceptance": False,
        "status": (
            "FAIL"
            if any(g["status"] == "FAIL" for g in groups.values())
            else "MEASURED"
            if all(g["status"] == "MEASURED" for g in groups.values())
            else "BLOCKED"
        ),
        "groups": groups,
    }


def verify_real_model(directory: Path, source_sha: str) -> dict:
    from scripts.dev.verify_task_benchmark_evidence import write_task_evidence

    previous = os.environ.get("XCAGI_BENCHMARK_REPORT_DIR")
    os.environ["XCAGI_BENCHMARK_REPORT_DIR"] = str(directory)
    try:
        marker = write_task_evidence("holdout", minimum=0.4)
    finally:
        if previous is None:
            os.environ.pop("XCAGI_BENCHMARK_REPORT_DIR", None)
        else:
            os.environ["XCAGI_BENCHMARK_REPORT_DIR"] = previous
    if (
        marker["status"] != "VERIFIED"
        or marker["gate_passed"] is not True
        or marker["execution_mode"] != "model_workflow"
        or marker["evidence"]["total_tasks"] != 13
        or marker["evidence"]["trials"] != 3
        or marker["source_sha"] != source_sha
    ):
        raise ValueError(
            "J10 requires the same-source original complete 13x3 real-model acceptance gate"
        )
    return {"status": "PASS", "evidence": marker["evidence"], "source_sha": marker["source_sha"]}


def run_pytest(command: list[str], environment: dict[str, str]) -> int:
    import psutil

    with subprocess.Popen(command, cwd=ROOT, env=environment) as process:
        owned = psutil.Process(process.pid)
        try:
            # Contracts-only measured 1182s on the last green SHA, 18s under the
            # previous 1200s cap, so a slightly slower runner killed pytest mid
            # test and left no junit. 1800s fits the 35-minute contract job.
            return process.wait(timeout=1800)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # Only this invocation's Process identities; never a machine-wide
            # worker name/PID search. Leave enough room inside the CI job limit.
            try:
                owned.suspend()
                children = owned.children(recursive=True)
            except psutil.NoSuchProcess:
                children = []
            for child in [*reversed(children), owned]:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            process.wait(timeout=5)
            psutil.wait_procs(children, timeout=5)
            return 124


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--faults-only", action="store_true", help="PR evidence only; J10 remains BLOCKED"
    )
    mode.add_argument(
        "--contracts-only", action="store_true", help="Cross-module PR subset; WG10 stays BLOCKED"
    )
    parser.add_argument("--output", type=Path, default=ROOT / "test_reports/agent_fault_regression")
    parser.add_argument("--model-reports", type=Path, default=ROOT / "test_reports")
    args = parser.parse_args(argv)
    from scripts.dev.benchmark_evidence import evidence_identity, trial_artifact

    matrix = CONTRACT_CASES if args.contracts_only else {**CASES, **CONTRACT_CASES}
    execution_mode = "cross_module_contract" if args.contracts_only else "fault_injection"
    args.output.mkdir(parents=True, exist_ok=True)
    junit = args.output.resolve() / "faults-junit.xml"
    collection = args.output.resolve() / "faults-collected.json"
    report_path = args.output.resolve() / "wg10.json"
    for path in (junit, collection, report_path):
        path.unlink(missing_ok=True)
    identity = evidence_identity(Path(__file__), execution_mode=execution_mode)
    versions = {
        name: importlib.metadata.version(name)
        for name in (
            "pytest",
            "sqlalchemy",
            "httpx",
            "langgraph",
            "torch",
            *(() if args.contracts_only else ("hypothesis",)),
        )
    }
    # Resolve vendored packages from this checkout, even with editable installs
    # pointing to another worktree. Pytest owns the isolated DB/tool fixtures.
    packages = ROOT / "packages"
    module_paths = [ROOT, *sorted(packages.glob("xcagi_langgraph_*"))]
    module_paths.extend(
        sorted((packages / "xcagi_langgraph_checkpoint_backends").glob("checkpoint-*"))
    )
    environment = {
        **os.environ,
        "REQUIRE_RESILIENCE_TOOLS": "0" if args.contracts_only else "1",
        "XCAGI_SKIP_INTENT_LLM": "1",
        "PYTEST_ADDOPTS": "",
        "XCAGI_FAULT_COLLECTION_PATH": str(collection),
        "PYTHONPATH": os.pathsep.join(map(str, module_paths)),
    }
    exit_code = run_pytest(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.dev.run_agent_fault_regression",
            "-o",
            "addopts=-p no:xdist --import-mode=importlib",
            "-o",
            "xfail_strict=true",
            "-o",
            "junit_family=xunit1",
            *selectors(matrix),
            "-q",
            "--no-cov",
            "--tb=short",
            f"--junitxml={junit}",
        ],
        environment,
    )
    recovery = {
        "status": "NOT_REQUESTED",
        "evidence_kind": "measured_engineering_fixture",
        "production_acceptance": False,
        "reason": "contracts_only_excludes_recovery_measurements",
    }
    try:
        groups = summarize_faults(junit, collection, matrix)
        if not args.contracts_only:
            recovery = summarize_recovery(junit, collection)
    except (OSError, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        groups = {key: {"status": "BLOCKED", "reason": str(error)} for key in matrix}
        if not args.contracts_only:
            recovery = {
                "status": "BLOCKED",
                "evidence_kind": "measured_engineering_fixture",
                "production_acceptance": False,
                "reason": str(error),
            }
    after = evidence_identity(Path(__file__), execution_mode=execution_mode)
    unchanged = all(identity[key] == after[key] for key in ("source_sha", "dataset_sha256"))
    matrix_passed = bool(groups) and all(g["status"] == "PASS" for g in groups.values())
    groups["J10"] = {"status": "BLOCKED", "reason": "live_model_evidence_not_requested"}
    if not (args.faults_only or args.contracts_only):
        try:
            groups["J10"] = verify_real_model(args.model_reports.resolve(), identity["source_sha"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            groups["J10"] = {"status": "BLOCKED", "reason": str(error)}
    final = evidence_identity(Path(__file__), execution_mode=execution_mode)
    unchanged = unchanged and all(
        identity[key] == final[key] for key in ("source_sha", "dataset_sha256")
    )
    clean = unchanged and not any(
        stage["tracked_source_dirty"] for stage in (identity, after, final)
    )
    matrix_passed = exit_code == 0 and unchanged and matrix_passed
    contracts_passed = (
        matrix_passed
        and bool(CONTRACT_CASES)
        and all(groups[key]["status"] == "PASS" for key in CONTRACT_CASES)
    )
    faults_passed = matrix_passed and not args.contracts_only and recovery["status"] == "MEASURED"
    selected_passed = contracts_passed if args.contracts_only else faults_passed
    accepted = faults_passed and clean and groups["J10"]["status"] == "PASS"
    report = {
        **identity,
        "tracked_source_dirty": not clean,
        "scope": (
            "Cross-module engineering contracts; excludes full WG10 and production acceptance"
            if args.contracts_only
            else "WG10 fault regressions and cross-module contracts; excludes long-running production acceptance"
        ),
        "matrix_sources": matrix,
        "versions": versions,
        "pytest_exit_code": exit_code,
        "junit": trial_artifact(junit) if junit.is_file() else None,
        "collection": trial_artifact(collection) if collection.is_file() else None,
        "groups": groups,
        "contracts_passed": contracts_passed,
        "recovery_006": recovery,
        "faults_passed": faults_passed,
        "wg10_accepted": accepted,
        "status": (
            "PASS"
            if accepted
            else "BLOCKED"
            if selected_passed or (matrix_passed and recovery["status"] == "BLOCKED")
            else "FAIL"
        ),
    }
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "contracts_passed": contracts_passed,
                "faults_passed": faults_passed,
                "wg10_accepted": accepted,
                "report": str(report_path),
            }
        )
    )
    return 0 if accepted or ((args.faults_only or args.contracts_only) and selected_passed) else 1


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
