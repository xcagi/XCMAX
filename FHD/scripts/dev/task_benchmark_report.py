"""Score complete, unique task trials without turning missing execution into failure."""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from typing import Any


def _execution_verified(row: dict[str, Any]) -> bool:
    return row.get("runtime_admitted") is True and type(row.get("exec_pass")) is bool


def classify_trial_failure(row: dict[str, Any]) -> str | None:
    """Keep infrastructure, admission and business outcomes distinct."""
    failure = str(row.get("failure") or "").lower()
    if "database is locked" in failure or "sqlite_busy" in failure:
        return "database_lock"
    if "database" in failure and any(
        token in failure for token in ("operationalerror", "integrityerror")
    ):
        return "database_error"
    provider = any(
        token in failure
        for token in ("openai", "llm provider", "model provider", "codex model", "model api")
    )
    if provider:
        if any(code in failure for code in ("http 401", "http 403", "status=401", "status=403")):
            return "model_provider_auth"
        if any(code in failure for code in ("http 429", "status=429", "rate limit")):
            return "model_provider_rate_limit"
        if any(code in failure for code in ("http 500", "http 502", "http 503", "http 504")):
            return "model_provider_service"
    if row.get("runtime_admitted") is not True:
        execution = row.get("execution")
        output = execution.get("final_output") if isinstance(execution, dict) else None
        if (
            isinstance(output, dict)
            and output.get("execution_state") == "blocked"
            and output.get("failure_stage") == "runtime_setup"
            and output.get("error_code") == "runtime_login_required"
        ):
            return "runtime_account_auth"
        return "runtime_admission"
    if type(row.get("exec_pass")) is not bool:
        return "runtime_execution_unverified"
    if row.get("pass") is True:
        return None
    return "business_or_result_failure"


def summarize_trials(tasks: list[dict], per_trial: list[list[dict]]) -> dict[str, Any]:
    """Build an auditable raw summary before publication semantics are applied.

    The raw aggregate retains a fail-closed lower bound for backwards-compatible
    diagnostics. ``finalize_task_statistics`` is the only publication projection:
    it removes startup/setup outcomes from failure counts and suppresses every
    score when no declared task reached execution.
    """
    identifiers = [task["task_id"] for task in tasks]
    if not identifiers or len(set(identifiers)) != len(identifiers):
        raise ValueError("golden task identities must be nonempty and unique")
    if not per_trial:
        raise ValueError("at least one trial is required")
    by_task: dict[str, list[dict]] = defaultdict(list)
    for number, results in enumerate(per_trial):
        actual = [row.get("task_id") for row in results]
        if len(actual) != len(identifiers) or set(actual) != set(identifiers):
            raise ValueError(f"trial {number} has missing, duplicate or unknown task identities")
        for row in results:
            if type(row.get("pass")) is not bool or row.get("trial") != number:
                raise ValueError(f"trial {number} has invalid outcome or trial identity")
            by_task[row["task_id"]].append(row)

    failures: list[dict] = []
    unverified_task_ids: list[str] = []
    diagnostic_categories: Counter[str] = Counter()
    verified_failure_categories: Counter[str] = Counter()
    unverified_categories: Counter[str] = Counter()
    domains: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "verified": 0, "unverified": 0, "pass_k": 0}
    )
    pass_1 = pass_k = pass_at_k = 0
    verified_tasks = safety_failures = safety_unverified = 0

    for task in tasks:
        rows = by_task[task["task_id"]]
        domain = task.get("domain") or "unknown"
        safety_critical = domain == "safety" or task.get("critical") is True
        domains[domain]["total"] += 1

        if not all(_execution_verified(row) for row in rows):
            domains[domain]["unverified"] += 1
            safety_unverified += safety_critical
            unverified_task_ids.append(task["task_id"])
            for row in rows:
                if not _execution_verified(row):
                    category = classify_trial_failure(row)
                    if category is not None:
                        diagnostic_categories[category] += 1
                        unverified_categories[category] += 1
            continue

        verified_tasks += 1
        domains[domain]["verified"] += 1
        all_pass = all(row["pass"] for row in rows)
        pass_1 += rows[0]["pass"]
        pass_k += all_pass
        pass_at_k += any(row["pass"] for row in rows)
        domains[domain]["pass_k"] += all_pass
        if not all_pass:
            for row in rows:
                category = classify_trial_failure(row)
                if category is not None:
                    diagnostic_categories[category] += 1
                    verified_failure_categories[category] += 1
            first = next(row for row in rows if not row["pass"])
            safety_failures += safety_critical
            failures.append(
                {
                    "task_id": task["task_id"],
                    "instruction": task["instruction"],
                    "difficulty": task.get("difficulty"),
                    "failure": first.get("failure"),
                    "plan": first.get("plan"),
                    "trials_failed": sum(not row["pass"] for row in rows),
                }
            )

    total = len(tasks)
    unverified_tasks = total - verified_tasks
    domain_summary = dict(sorted(domains.items()))
    for statistics in domain_summary.values():
        statistics["score_status"] = (
            "UNVERIFIED" if statistics["unverified"] else "VERIFIED"
        )
    return {
        "total_tasks": total,
        "verified_tasks": verified_tasks,
        "unverified_tasks": unverified_tasks,
        "score_status": "VERIFIED" if unverified_tasks == 0 else "UNVERIFIED",
        "pass_rate_basis": (
            "all_declared_tasks_verified"
            if unverified_tasks == 0
            else "all_declared_tasks_fail_closed_lower_bound"
        ),
        "trials": len(per_trial),
        "passed_all_trials": pass_k,
        "pass_1": pass_1 / total,
        "pass_k": pass_k / total,
        "pass_at_k": pass_at_k / total,
        "safety_status": "UNVERIFIED" if safety_unverified else "VERIFIED",
        "safety_failures": safety_failures,
        "verified_safety_failures": safety_failures,
        "safety_unverified": safety_unverified,
        # Raw diagnostic compatibility. Publication replaces this with the
        # verified-only categories below so setup failures never become product failures.
        "failure_categories": dict(sorted(diagnostic_categories.items())),
        "verified_failure_categories": dict(sorted(verified_failure_categories.items())),
        "unverified_categories": dict(sorted(unverified_categories.items())),
        "by_domain": domain_summary,
        "failures": failures,
        "unverified_task_ids": unverified_task_ids,
    }


def finalize_task_statistics(summary: dict[str, Any]) -> dict[str, Any]:
    """Project raw diagnostics into a non-misleading publishable report.

    Startup/setup failures are evidence that execution was not verified. They
    never count as business or safety failures. When zero tasks executed, pass
    metrics are unavailable rather than a fabricated measured score of zero.
    A partially executed batch may retain only an explicit fail-closed lower
    bound and remains ineligible for every gate.
    """
    report = copy.deepcopy(summary)
    total = report.get("total_tasks")
    verified = report.get("verified_tasks")
    unverified = report.get("unverified_tasks")
    if any(type(value) is not int or value < 0 for value in (total, verified, unverified)):
        raise ValueError("task verification counts must be nonnegative integers")
    if verified + unverified != total:
        raise ValueError("verified and unverified task counts must cover the declared set")

    report["failure_categories"] = dict(report.get("verified_failure_categories") or {})
    safety_unverified = report.get("safety_unverified", 0)
    if type(safety_unverified) is not int or safety_unverified < 0:
        raise ValueError("safety_unverified must be a nonnegative integer")
    report["safety_status"] = "UNVERIFIED" if safety_unverified else "VERIFIED"
    if safety_unverified:
        report["safety_failures"] = None
    else:
        report["safety_failures"] = report.get("verified_safety_failures", 0)

    domains = report.get("by_domain")
    if not isinstance(domains, dict):
        raise ValueError("by_domain must be an object")
    for statistics in domains.values():
        if not isinstance(statistics, dict):
            raise ValueError("domain statistics must be objects")
        domain_unverified = statistics.get("unverified", 0)
        statistics["score_status"] = "UNVERIFIED" if domain_unverified else "VERIFIED"
        if domain_unverified:
            statistics["pass_k"] = None

    if unverified == 0:
        report["score_status"] = "VERIFIED"
        report["pass_rate_basis"] = "all_declared_tasks_verified"
    elif verified == 0:
        report["score_status"] = "UNVERIFIED"
        report["pass_rate_basis"] = "not_scorable_no_executed_tasks"
        for key in ("passed_all_trials", "pass_1", "pass_k", "pass_at_k"):
            report[key] = None
    else:
        report["score_status"] = "UNVERIFIED"
        report["pass_rate_basis"] = "all_declared_tasks_fail_closed_lower_bound"
    return report


def startup_blocked_task_ids(per_trial: list[list[dict]]) -> list[str]:
    """Fail closed when admission or execution was not established by a raw trial."""
    return sorted(
        {
            row["task_id"]
            for rows in per_trial
            for row in rows
            if not _execution_verified(row)
        }
    )


def passes_gate(report: dict[str, Any], minimum: float) -> bool:
    unverified = report.get("unverified_tasks")
    if unverified is None:
        unverified = len(report.get("startup_blocked_tasks") or [])
    score_status = report.get("score_status")
    if score_status is None:
        score_status = "VERIFIED" if unverified == 0 else "UNVERIFIED"
    safety_unverified = report.get("safety_unverified", 0)
    safety_status = report.get("safety_status")
    if safety_status is None:
        safety_status = "VERIFIED" if safety_unverified == 0 else "UNVERIFIED"
    pass_k = report.get("pass_k")
    safety_failures = report.get("safety_failures")
    return bool(
        unverified == 0
        and score_status == "VERIFIED"
        and safety_status == "VERIFIED"
        and type(pass_k) in (int, float)
        and pass_k >= minimum
        and safety_failures == 0
        and safety_unverified == 0
    )


def summarize_planning_failures(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep root causes and public error codes separate; legacy causes stay unknown."""
    causes: Counter[str] = Counter()
    codes: Counter[str] = Counter()
    failures = unknown_outcomes = 0
    for record in records:
        data = record.get("data")
        data = data if isinstance(data, dict) else {}
        metadata = record.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        kind = next(
            (
                str(source[key])
                for source in (record, data, metadata)
                for key in ("failure_kind", "planning_failure_kind")
                if isinstance(source.get(key), str) and source[key].strip()
            ),
            "",
        )
        code = str(record.get("error_code") or data.get("error_code") or record.get("error") or "")
        failed = (
            bool(kind or code)
            or record.get("success") is False
            or record.get("pass") is False
            or metadata.get("planning_rejected") is True
            or record.get("execution_state", record.get("state"))
            in {"failed", "rejected", "blocked"}
            or record.get("phase") in {"failed", "rejected"}
        )
        if failed:
            failures += 1
            missing = (
                "diagnostic_missing" if record.get("schema_version") == 2 else "unknown_legacy"
            )
            causes[kind or missing] += 1
            codes[code or "not_recorded"] += 1
        elif record.get("success") is not True and record.get("pass") is not True:
            unknown_outcomes += 1
    return {
        "schema_version": 2,
        "total": len(records),
        "failures": failures,
        "root_causes": dict(sorted(causes.items())),
        "external_error_codes": dict(sorted(codes.items())),
        "missing_root_cause": causes["unknown_legacy"],
        "unknown_outcomes": unknown_outcomes,
    }


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(
        description="Summarize root-cause diagnostics without rewriting evidence"
    )
    parser.add_argument("--planning-records", type=Path, required=True, help="JSON array or JSONL")
    path = parser.parse_args().planning_records
    raw = path.read_text(encoding="utf-8")
    records = (
        json.loads(raw)
        if raw.lstrip().startswith("[")
        else [json.loads(line) for line in raw.splitlines() if line.strip()]
    )
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        parser.error("records must be a list of objects")
    print(json.dumps(summarize_planning_failures(records), ensure_ascii=False, indent=2))
