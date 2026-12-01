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


def summarize_faults(path: Path, collection: Path, matrix: dict | None = None) -> dict:
    """Reject omissions, skips, xfails and failures using native pytest JUnit."""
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
            return process.wait(timeout=1200)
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
            *selectors(matrix),
            "-q",
            "--no-cov",
            "--tb=short",
            f"--junitxml={junit}",
        ],
        environment,
    )
    try:
        groups = summarize_faults(junit, collection, matrix)
    except (OSError, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        groups = {key: {"status": "BLOCKED", "reason": str(error)} for key in matrix}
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
    faults_passed = matrix_passed and not args.contracts_only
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
        "faults_passed": faults_passed,
        "wg10_accepted": accepted,
        "status": "PASS" if accepted else "FAIL" if not matrix_passed else "BLOCKED",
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
    return 0 if accepted or ((args.faults_only or args.contracts_only) and matrix_passed) else 1


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
