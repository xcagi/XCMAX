"""Observe protected checks from GitHub REST evidence; never authorize a merge.

Input: repository, head_sha, event, required (required_status_checks), runs (exact
run objects), checks (check-runs page or all pages), jobs (one page collection per
run). PR snapshots also require pull_request_number and base_sha. Optional
triggered_at/trigger_kind records a caller's request_sent or event_received time;
otherwise the earliest workflow created_at is explicitly only a CI-start proxy.
The live release entry point collects original main workflow attempts and reuses
the same App-bound checker; it does not certify the tested source or deployment.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse


def _time(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timestamps must include a timezone")
    return result


def _rows(collection: dict | list, key: str) -> list[dict]:
    pages = collection if isinstance(collection, list) else [collection]
    rows = [row for page in pages for row in page[key]]
    totals = {page["total_count"] for page in pages}
    if len(totals) != 1 or totals != {len(rows)}:
        raise ValueError(f"Incomplete or inconsistent {key} pagination")
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError(f"Duplicate {key} IDs")
    return rows


def _check_id(job: dict, repository: str) -> int:
    url = urlparse(job["check_run_url"])
    prefix = f"/repos/{repository}/check-runs/"
    if url.scheme != "https" or url.netloc != "api.github.com" or not url.path.startswith(prefix):
        raise ValueError("Foreign or invalid check_run_url")
    return int(url.path[len(prefix) :])


def _identity(run: dict, snapshot: dict) -> list[str]:
    if run["head_sha"] != snapshot["head_sha"] or run["event"] != snapshot["event"]:
        raise ValueError("Foreign head SHA or event in workflow run")
    if run["repository"]["full_name"] != snapshot["repository"]:
        raise ValueError("Foreign repository in workflow run")
    issues = []
    if snapshot["event"] == "pull_request":
        prs = [
            p
            for p in run.get("pull_requests", [])
            if p["number"] == snapshot["pull_request_number"]
        ]
        if not run.get("pull_requests"):
            issues.append(f"run {run['id']}: PR/base association unavailable")
        elif (
            len(prs) != 1
            or prs[0]["head"]["sha"] != snapshot["head_sha"]
            or prs[0]["base"]["sha"] != snapshot["base_sha"]
        ):
            raise ValueError("Foreign or missing PR/base identity")
    if type(run["run_attempt"]) is not int or run["run_attempt"] < 1:
        raise ValueError("Missing or invalid workflow attempt")
    return issues


def _required_keys(required: dict) -> list[tuple[str, int]]:
    rules = required["checks"]
    if not rules or any(
        not r.get("context") or type(r.get("app_id")) is not int or r["app_id"] <= 0 for r in rules
    ):
        raise ValueError("Every required context needs a known positive App ID")
    keys = [(r["context"], r["app_id"]) for r in rules]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate required contexts")
    if set(required.get("contexts", [])) - {name for name, _ in keys}:
        raise ValueError("Required context has no App-bound rule")
    return keys


def _analyze(snapshot: dict) -> dict:
    if not re.fullmatch(r"[0-9a-f]{40}", snapshot["head_sha"]):
        raise ValueError("A full head SHA is required")
    keys = _required_keys(snapshot["required"])
    runs = {run["id"]: run for run in snapshot["runs"]}
    if not runs or len(runs) != len(snapshot["runs"]):
        raise ValueError("Missing or duplicate workflow runs")
    identity_issues = [issue for run in runs.values() for issue in _identity(run, snapshot)]
    checks = _rows(snapshot["checks"], "check_runs")
    jobs = [job for pages in snapshot["jobs"] for job in _rows(pages, "jobs")]
    if len({job["id"] for job in jobs}) != len(jobs):
        raise ValueError("Duplicate job IDs")
    by_check = {}
    runner_seconds = 0.0
    resource_incomplete = False
    seen_attempts: dict[int, set[int]] = {run_id: set() for run_id in runs}
    for job in jobs:
        run = runs.get(job["run_id"])
        if run is None or job["head_sha"] != snapshot["head_sha"]:
            raise ValueError("Foreign job SHA or workflow run")
        attempt = job["run_attempt"]
        if type(attempt) is not int or not 1 <= attempt <= run["run_attempt"]:
            raise ValueError("Foreign or invalid job attempt")
        seen_attempts[run["id"]].add(attempt)
        check_id = _check_id(job, snapshot["repository"])
        if check_id in by_check:
            raise ValueError("Multiple jobs claim the same check run")
        by_check[check_id] = job
        # GitHub may timestamp an unassigned skipped job's start after its end.
        # Require explicit runner metadata; missing evidence is not zero cost.
        if (
            job.get("status") == "completed"
            and job.get("conclusion") == "skipped"
            and job.get("steps") == []
            and "runner_id" in job
            and "runner_name" in job
            and job.get("runner_id") in (None, 0)
            and not job.get("runner_name")
        ):
            continue
        if job.get("started_at") and job.get("completed_at"):
            duration = (_time(job["completed_at"]) - _time(job["started_at"])).total_seconds()
            if duration < 0:
                raise ValueError("Negative job duration")
            runner_seconds += duration
        else:
            resource_incomplete = True
    history_complete = all(
        seen_attempts[run_id] == set(range(1, run["run_attempt"] + 1))
        for run_id, run in runs.items()
    )
    start = min(_time(run["created_at"]) for run in runs.values())
    start_kind = "workflow_created_proxy"
    if snapshot.get("triggered_at"):
        start_kind = snapshot.get("trigger_kind")
        if start_kind not in {"request_sent", "event_received"}:
            raise ValueError("Explicit trigger time needs request_sent or event_received kind")
        trigger = _time(snapshot["triggered_at"])
        if trigger > start:
            raise ValueError("Trigger time is after workflow creation")
        start = trigger
    results, issues, ignored_old_attempts = [], [], []
    for context, app_id in keys:
        matches = []
        for check in checks:
            if check["name"] != context or check.get("app", {}).get("id") != app_id:
                continue
            if check["head_sha"] != snapshot["head_sha"]:
                raise ValueError(f"Foreign check SHA: {context}")
            job = by_check.get(check["id"])
            if job is None:
                issues.append(f"{context}: missing job/attempt evidence")
                continue
            run = runs[job["run_id"]]
            if job["run_attempt"] != run["run_attempt"]:
                ignored_old_attempts.append(check["id"])
                continue
            if job["name"] != context or any(
                job.get(field) != check.get(field) for field in ("status", "conclusion")
            ):
                raise ValueError(f"Inconsistent check/job snapshot: {context}")
            if check["check_suite"]["id"] != run["check_suite_id"]:
                raise ValueError(f"Foreign check suite: {context}")
            matches.append((check, job))
        row = {"context": context, "app_id": app_id}
        if len(matches) != 1:
            issues.append(f"{context}: expected one current check, found {len(matches)}")
            row["status"] = "missing" if not matches else "ambiguous"
        else:
            check, job = matches[0]
            row.update(
                check_run_id=check["id"],
                run_id=job["run_id"],
                run_attempt=job["run_attempt"],
                status=check["status"],
                conclusion=check.get("conclusion"),
                completed_at=check.get("completed_at"),
                skipped_steps=sum(s.get("conclusion") == "skipped" for s in job.get("steps") or []),
            )
            if check["status"] == "completed":
                if not all(
                    (
                        check.get("completed_at"),
                        check.get("conclusion"),
                        job.get("completed_at"),
                    )
                ):
                    issues.append(f"{context}: incomplete terminal check")
                else:
                    finished = max(_time(check["completed_at"]), _time(job["completed_at"]))
                    if min(_time(check["completed_at"]), _time(job["completed_at"])) < start:
                        raise ValueError(f"Check completed before trigger: {context}")
                    row["completed_at"] = finished.isoformat()
        results.append(row)
    observed_complete = not issues and all(r["status"] == "completed" for r in results)
    terminal = observed_complete and not identity_issues
    success = terminal and all(r["conclusion"] == "success" for r in results)
    end = max(_time(r["completed_at"]) for r in results) if observed_complete else None
    duration = (end - start).total_seconds() if end else None
    return {
        "schema": 1,
        "scope": "github_required_checks_observation",
        "merge_authorized": False,
        "test_source_sha_verified": False,
        "repository": snapshot["repository"],
        "head_sha": snapshot["head_sha"],
        "base_sha": snapshot.get("base_sha"),
        "cache_state": snapshot.get("cache_state", "unknown"),
        "observed_at": snapshot.get("observed_at"),
        "status": ("success" if success else "not_successful" if terminal else "incomplete"),
        "measurement_complete": terminal,
        "observed_checks_complete": observed_complete,
        "required_count": len(keys),
        "started_at": start.isoformat(),
        "start_kind": start_kind,
        "completed_at": end.isoformat() if end else None,
        "completion_seconds": duration if terminal else None,
        "observed_completion_seconds": duration,
        "success_seconds": duration if success else None,
        "completed_runner_minutes_observed": round(runner_seconds / 60, 3),
        "runner_cost_scope": "all_supplied_jobs_in_selected_workflows",
        "runner_cost_complete": history_complete and not resource_incomplete,
        "ignored_old_attempt_check_ids": ignored_old_attempts,
        "checks": results,
        "issues": identity_issues + issues,
    }


def analyze_snapshot(snapshot: dict) -> dict:
    """Invalid or incomplete evidence never yields a successful latency sample."""
    try:
        return _analyze(snapshot)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return {
            "schema": 1,
            "status": "invalid",
            "measurement_complete": False,
            "issues": [str(exc)],
        }


def _pr_sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("Exact nonzero commit SHA required")
    return value


def _pr_identity(pull):
    """REST PR associations must name the same repositories, refs and commits."""
    try:
        identity = [pull["number"], pull["id"]]
        for side in ("head", "base"):
            item = pull[side]
            if not isinstance(item["ref"], str) or not item["ref"]:
                raise ValueError("CI PR ref unavailable")
            identity.extend([_pr_sha(item["sha"]), item["ref"], item["repo"]["id"]])
        if any(type(identity[i]) is not int or identity[i] < 1 for i in (0, 1, 4, 7)):
            raise ValueError("CI PR repository or number unavailable")
        return identity
    except (KeyError, TypeError) as error:
        raise ValueError("CI PR association unavailable") from error


def _pr_association(rows):
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("CI PR association missing or ambiguous")
    return _pr_identity(rows[0])


def _pr_run_identity(run):
    if any(
        type(run.get(key)) is not int or run[key] < 1
        for key in ("id", "workflow_id", "check_suite_id", "run_attempt")
    ) or any(
        type((run.get(key) or {}).get("id")) is not int or (run.get(key) or {}).get("id", 0) < 1
        for key in ("repository", "head_repository")
    ):
        raise ValueError("workflow identity has invalid numeric fields")
    _pr_association(run.get("pull_requests"))
    fields = (
        "id",
        "workflow_id",
        "path",
        "event",
        "head_sha",
        "head_branch",
        "check_suite_id",
        "run_attempt",
        "status",
        "conclusion",
        "created_at",
        "updated_at",
        "pull_requests",
    )
    return [run.get(key) for key in fields] + [
        (run.get(key) or {}).get(field)
        for key in ("repository", "head_repository")
        for field in ("id", "full_name")
    ]


def _pr_execution(api, paginate, run, pull, main_sha, repository, repository_id):
    """Collect original attempts for the existing required-check analyzer."""
    target = {
        "repository": repository,
        "head_sha": pull["head"]["sha"],
        "event": "pull_request",
        "pull_request_number": pull["number"],
        "base_sha": pull["base"]["sha"],
    }
    if _identity(run, target) or (
        _pr_association(run.get("pull_requests")) != _pr_identity(pull)
        or (run.get("repository") or {}).get("id") != repository_id
        or (run.get("head_repository") or {}).get("id") != pull["head"]["repo"]["id"]
        or (run.get("head_repository") or {}).get("full_name") != pull["head"]["repo"]["full_name"]
        or run.get("head_branch") != pull["head"]["ref"]
    ):
        raise ValueError("workflow belongs to another PR/base/repository")
    if any(
        type(run.get(key)) is not int or run[key] < 1
        for key in ("id", "workflow_id", "check_suite_id", "run_attempt")
    ):
        raise ValueError("workflow/run/attempt identity unavailable")
    path = run.get("path")
    if not isinstance(path, str) or not re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", path):
        raise ValueError("workflow path unavailable")
    workflow = api(f"actions/workflows/{run['workflow_id']}")
    if type(workflow.get("id")) is not int or (
        workflow.get("id"),
        workflow.get("path"),
        workflow.get("state"),
    ) != (
        run["workflow_id"],
        path,
        "active",
    ):
        raise ValueError("workflow registration differs from the original run")
    route = f"actions/runs/{run['id']}"
    if _pr_run_identity(api(route)) != _pr_run_identity(run):
        raise ValueError("workflow inventory and original run differ")
    attempt = api(f"{route}/attempts/{run['run_attempt']}")
    if _pr_run_identity(attempt) != _pr_run_identity(run):
        raise ValueError("original workflow attempt changed")
    blobs = {}
    for ref in dict.fromkeys((main_sha, pull["base"]["sha"], pull["head"]["sha"])):
        item = api(f"contents/{quote(path, safe='/')}?ref={ref}")
        if item.get("type") != "file":
            raise ValueError("workflow source unavailable at the bound commit")
        blobs[ref] = _pr_sha(item.get("sha"))
    if len(set(blobs.values())) != 1:
        raise ValueError("candidate workflow differs from current main")
    jobs = paginate(f"{route}/jobs?filter=all", key="jobs")
    if any(
        type(job.get(key)) is not int or job[key] < 1
        for job in jobs
        for key in ("id", "run_id", "run_attempt")
    ):
        raise ValueError("job/run/attempt identity unavailable")
    if _pr_run_identity(api(route)) != _pr_run_identity(run):
        raise ValueError("workflow changed during evidence collection")
    return (
        target,
        jobs,
        {
            "run_id": run["id"],
            "run_attempt": run["run_attempt"],
            "workflow_id": run["workflow_id"],
            "workflow_path": path,
            "check_suite_id": run["check_suite_id"],
            "event": run["event"],
            "repository_id": repository_id,
            "head_repository_id": pull["head"]["repo"]["id"],
            "source_pr": pull["number"],
            "head_sha": pull["head"]["sha"],
            "base_sha": pull["base"]["sha"],
            "base_ref": pull["base"]["ref"],
            "main_sha": main_sha,
            "workflow_blob_sha": blobs[main_sha],
            "workflow_source": "matches_main_blob",
            "status": run.get("status"),
            "conclusion": run.get("conclusion"),
        },
    )


def _pr_run_observation(
    repository,
    sha,
    base_sha,
    number,
    required,
    checks,
    api,
    paginate,
    *,
    pull=None,
    main_sha=None,
    repository_id=None,
):
    """Attribute original attempts; current PR metadata does not prove their checkout."""
    if type(number) is not int or number < 1:
        raise ValueError("Exact PR and base identity are required")
    pull = pull if pull is not None else api(f"pulls/{number}")
    target = _pr_identity(pull)
    if repository_id is None:
        repo = api("")
        if repo.get("full_name") != repository:
            raise ValueError("repository stable identity unavailable")
        repository_id = repo.get("id")
    main_sha = _pr_sha(main_sha or api("branches/main")["commit"]["sha"])
    if (
        type(repository_id) is not int
        or repository_id < 1
        or target[0] != number
        or target[2] != sha
        or target[5] != _pr_sha(base_sha)
        or target[7] != repository_id
        or pull["base"]["repo"].get("full_name") != repository
        or (pull["base"]["ref"] == "main" and base_sha != main_sha)
    ):
        raise ValueError("CI target differs from current PR/main/repository")
    keys = _required_keys({"checks": required})
    selected, rejected = [], []
    for check in checks:
        if (check["name"], check["app"]["id"]) not in keys:
            continue
        if _pr_association(check.get("pull_requests")) != target:
            rejected.append({"check_run_id": check["id"], "reason": "different PR/base"})
            continue
        suite = check["check_suite"]
        if "pull_requests" in suite and _pr_association(suite["pull_requests"]) != target:
            raise ValueError("check suite belongs to another PR/base")
        url = urlparse(check.get("details_url") or "")
        match = re.fullmatch(
            rf"/{re.escape(repository)}/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)",
            url.path,
        )
        if (
            url.scheme != "https"
            or url.netloc != "github.com"
            or not match
            or url.query
            or url.fragment
        ):
            raise ValueError("required check has no canonical workflow run owner")
        if type(suite.get("id")) is not int or suite["id"] < 1:
            raise ValueError("required check suite identity is unknown")
        selected.append((check, int(match[1]), int(match[2])))
    workflows = (
        paginate(f"actions/runs?head_sha={sha}&event=pull_request", key="workflow_runs")
        if selected
        else []
    )
    grouped, issues, invalid = {}, [], False
    for check, owner, job_id in selected:
        candidates = [
            run for run in workflows if run.get("check_suite_id") == check["check_suite"]["id"]
        ]
        if len(candidates) != 1 or candidates[0].get("id") != owner:
            issues.append("missing or ambiguous original workflow owner")
            invalid = True
            continue
        grouped.setdefault(owner, (candidates[0], [], {}))[1].append(check)
        grouped[owner][2][check["id"]] = job_id
    sources, original_runs, outcomes, ignored, reports = [], [], {}, [], []
    failed, pending = [], []
    for run, rows, job_ids in grouped.values():
        contexts = sorted({(row["name"], row["app"]["id"]) for row in rows})
        try:
            binding, jobs, source = _pr_execution(
                api, paginate, run, pull, main_sha, repository, repository_id
            )
            by_check = {_check_id(job, repository): job for job in jobs}
            if any(
                check_id in by_check and by_check[check_id]["id"] != job_id
                for check_id, job_id in job_ids.items()
            ):
                raise ValueError("check details URL differs from the original job identity")
            report = analyze_snapshot(
                {
                    **binding,
                    "required": {
                        "checks": [{"context": name, "app_id": app} for name, app in contexts]
                    },
                    "runs": [run],
                    "checks": {"total_count": len(rows), "check_runs": rows},
                    "jobs": [{"total_count": len(jobs), "jobs": jobs}],
                }
            )
            reports.append(report)
            invalid |= report["status"] == "invalid"
            issues.extend(f"run {run['id']}: {message}" for message in report.get("issues", []))
            source["checks"] = report.get("checks", [])
            source["issues"] = report.get("issues", [])
            source["jobs"] = [
                {
                    key: job.get(key)
                    for key in (
                        "id",
                        "check_run_url",
                        "run_id",
                        "run_attempt",
                        "head_sha",
                        "name",
                        "status",
                        "conclusion",
                    )
                }
                for job in jobs
            ]
            source["ignored_old_attempt_check_ids"] = report.get(
                "ignored_old_attempt_check_ids", []
            )
            ignored.extend(source["ignored_old_attempt_check_ids"])
            sources.append(source)
            original_runs.append(run)
            for row in source["checks"]:
                key = row["context"], row["app_id"]
                outcomes.setdefault(key, []).append(run["id"])
                if row["status"] != "completed" or run.get("status") != "completed":
                    pending.append(row["context"])
                elif row.get("conclusion") != "success" or run.get("conclusion") != "success":
                    failed.append(row["context"])
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            invalid = True
            issues.append(f"run {run.get('id')}: {error}")
    if (
        _pr_identity(api(f"pulls/{number}")) != target
        or api("branches/main")["commit"]["sha"] != main_sha
    ):
        raise ValueError("PR or main changed during CI observation")
    missing = []
    for key in keys:
        owners = outcomes.get(key, [])
        if not owners:
            missing.append(key[0])
        elif len(owners) != 1:
            pending.append(key[0])
            issues.append(f"{key[0]}: ambiguous independent runs need supersession proof")
    status = (
        "not_successful"
        if failed
        else "invalid"
        if invalid
        else "incomplete"
        if issues or missing or pending
        else "success"
    )
    return {
        "schema": 1,
        "scope": "github_required_checks_observation",
        "status": status,
        "measurement_complete": not issues and not missing and not pending,
        "observed_checks_complete": all(r.get("observed_checks_complete") for r in reports)
        and bool(reports),
        "merge_authorized": False,
        "test_source_sha_verified": False,
        "repository": repository,
        "head_sha": sha,
        "base_sha": base_sha,
        "main_sha": main_sha,
        "required_count": len(keys),
        "checks": [row for s in sources for row in s["checks"]],
        "issues": issues,
        "missing": missing,
        "failed": failed,
        "pending": pending,
        "ignored_old_attempt_check_ids": sorted(ignored),
        "sources": sources,
        "rejected_sources": rejected,
        "workflows": original_runs,
    }


def collect_pr_checks(
    repository,
    sha,
    required,
    *,
    api,
    paginate,
    number=None,
    base_sha=None,
    verify_runs=False,
    pull=None,
    main_sha=None,
    repository_id=None,
):
    """One collector for shared facts and targeted source attribution, never merge authority.

    Bulk reads do not request Actions. Original runs/attempts can explain observed
    checks, but cannot prove their tested source or semantic acceptance. Only a
    proved later attempt of the same run supersedes older attempt checks.
    """
    keys = _required_keys({"checks": required})
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("A canonical repository identity is required")
    _pr_sha(sha)
    number = number if number is not None else (pull or {}).get("number")
    base_sha = base_sha if base_sha is not None else ((pull or {}).get("base") or {}).get("sha")
    rows = paginate(f"commits/{sha}/check-runs?filter=all", key="check_runs")
    checks = []
    for original in rows:
        row = {
            key: original.get(key)
            for key in (
                "id",
                "name",
                "head_sha",
                "status",
                "conclusion",
                "completed_at",
                "html_url",
                "details_url",
                "pull_requests",
            )
        }
        row["app"] = {"id": (original.get("app") or {}).get("id")}
        row["check_suite"] = {
            key: original["check_suite"][key]
            for key in ("id", "pull_requests")
            if key in (original.get("check_suite") or {})
        }
        if any(type(value) is not int or value < 1 for value in (row["id"], row["app"]["id"])):
            raise ValueError("check run or App identity is unknown")
        if row["head_sha"] != sha:
            raise ValueError("check result belongs to another HEAD")
        checks.append(row)
    if len({row["id"] for row in checks}) != len(checks):
        raise ValueError("duplicate check run identity")
    matched = [row for row in checks if (row["name"], row["app"]["id"]) in keys]
    missing = [
        name
        for name, app in keys
        if not any((row["name"], row["app"]["id"]) == (name, app) for row in matched)
    ]
    failed = sorted(
        {
            row["name"]
            for row in matched
            if row["status"] == "completed" and row["conclusion"] != "success"
        }
    )
    pending = sorted({row["name"] for row in matched if row["status"] != "completed"})
    raw_failed = list(failed)
    observation = {"status": "not_collected", "measurement_complete": False, "issues": []}
    if verify_runs:
        try:
            observation = _pr_run_observation(
                repository,
                sha,
                base_sha,
                number,
                required,
                checks,
                api,
                paginate,
                pull=pull,
                main_sha=main_sha,
                repository_id=repository_id,
            )
        except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as error:
            observation = {
                "status": "invalid",
                "measurement_complete": False,
                "issues": [str(error)],
            }
        failed, pending = observation.get("failed", []), observation.get("pending", [])
        missing = observation.get("missing", missing)
    statuses = paginate(f"commits/{sha}/statuses")
    for row in statuses:
        if not row.get("context") or type(row.get("id")) is not int or row["id"] < 1:
            raise ValueError("commit status identity missing")
        if row.get("state") in {"error", "failure"}:
            failed.append("status:" + row["context"])
        elif row.get("state") != "success":
            pending.append("status:" + row["context"])
    failed, pending = sorted(set(failed)), sorted(set(pending))
    attribution = (
        "FAIL"
        if failed
        else "PASS"
        if observation["status"] == "success" and not missing and not pending
        else "BLOCKED"
    )
    return {
        "head_sha": sha,
        "base_sha": base_sha,
        "main_sha": observation.get("main_sha", main_sha),
        "source_pr": number,
        "pull_request_number": number,
        "status": "FAIL" if failed else "BLOCKED",
        "attribution_status": attribution,
        "source_proof": "UNKNOWN",
        "test_source_sha_verified": False,
        "independent_verification": "BLOCKED",
        "missing": missing,
        "failed": failed,
        "raw_failed": raw_failed,
        "pending": pending,
        "runs": checks,
        "commit_statuses": sorted(statuses, key=lambda row: (row["context"], row["id"])),
        "observation": observation,
        "sources": observation.get("sources", []),
        "issues": observation["issues"],
        "rejected_sources": observation.get("rejected_sources", []),
        "ignored_old_attempt_check_ids": observation.get("ignored_old_attempt_check_ids", []),
        "blockers": ["independently verified tested-source receipt is unavailable"],
    }


def _github(path: str, *, paginate: bool = False, protection: bool = False):
    env = dict(os.environ)
    if protection:
        env["GH_TOKEN"] = env["RELEASE_PROTECTION_TOKEN"]
        if not env["GH_TOKEN"]:
            raise ValueError("RELEASE_PROTECTION_TOKEN is required for App-bound rules")
    command = ["gh", "api", path]
    if paginate:
        command.extend(["--paginate", "--slurp"])
    return json.loads(subprocess.check_output(command, env=env, timeout=60))


def collect_release_checks(
    repository: str, sha: str, *, authorized_frozen_sha: str | None = None, api=_github
) -> dict:
    """Reuse the offline checker with original events and latest workflow attempts.

    Commit statuses cannot replace App-bound checks. Paginated API collections
    are validated before partitioning by event; no synthetic event is assigned
    to a workflow. A frozen main ancestor still needs every check and the exact
    authorization supplied by the protected publication workflow. This argument
    is not itself approval. Source checkout proof remains a separate release gate.
    """
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not re.fullmatch(
        r"[0-9a-f]{40}", sha
    ):
        raise ValueError("Repository and full release SHA are required")
    prefix = f"repos/{repository}"
    ref_route = f"{prefix}/git/ref/heads/main"
    rules_route = f"{prefix}/branches/main/protection/required_status_checks"
    main = api(ref_route)
    main_sha = main.get("object", {}).get("sha")
    if main.get("ref") != "refs/heads/main" or not re.fullmatch(r"[0-9a-f]{40}", main_sha or ""):
        raise ValueError("Invalid main reference")
    if authorized_frozen_sha is not None and authorized_frozen_sha != sha:
        raise ValueError("Frozen publication authorization does not match the release SHA")
    if main_sha != sha and authorized_frozen_sha is None:
        raise ValueError("Release SHA is not current main")
    if main_sha != sha:
        comparison = api(f"{prefix}/compare/{sha}...{main_sha}")
        if (
            comparison.get("status") != "ahead"
            or comparison.get("merge_base_commit", {}).get("sha") != sha
        ):
            raise ValueError("Authorized frozen release is not an ancestor of main")
    required = api(rules_route, protection=True)
    keys = _required_keys(required)
    checks = _rows(
        api(f"{prefix}/commits/{sha}/check-runs?filter=all&per_page=100", paginate=True),
        "check_runs",
    )
    events = ("push", "workflow_dispatch", "schedule")

    def main_runs():
        return [
            run
            for event in events
            for run in _rows(
                api(
                    f"{prefix}/actions/runs?head_sha={sha}&branch=main&event={event}&per_page=100",
                    paginate=True,
                ),
                "workflow_runs",
            )
        ]

    runs = main_runs()
    eligible = [
        run
        for run in runs
        if run.get("head_sha") == sha
        and run.get("head_branch") == "main"
        and run.get("event") in events
        and run.get("repository", {}).get("full_name") == repository
        and run.get("head_repository", {}).get("full_name") == repository
    ]
    by_suite = {run["check_suite_id"]: run for run in eligible}
    if len(by_suite) != len(eligible):
        raise ValueError("Ambiguous workflow check suites")
    owners = {}
    for key in keys:
        workflows = {
            by_suite[check["check_suite"]["id"]]["workflow_id"]
            for check in checks
            if (check.get("name"), check.get("app", {}).get("id")) == key
            and check.get("check_suite", {}).get("id") in by_suite
        }
        if len(workflows) != 1:
            raise ValueError(f"{key[0]}: missing or ambiguous main workflow identity")
        owners[key] = workflows.pop()
    identity_fields = (
        "id",
        "run_attempt",
        "head_sha",
        "head_branch",
        "event",
        "workflow_id",
        "path",
        "check_suite_id",
        "status",
        "conclusion",
        "created_at",
        "updated_at",
    )

    def same_run(left, right):
        return all(left.get(key) == right.get(key) for key in identity_fields) and all(
            left.get(key, {}).get("full_name") == right.get(key, {}).get("full_name")
            for key in ("repository", "head_repository")
        )

    selected = {}
    jobs = {}
    for workflow_id in set(owners.values()):
        candidates = [run for run in eligible if run["workflow_id"] == workflow_id]
        run = max(candidates, key=lambda row: (_time(row["created_at"]), row["id"]))
        if (
            type(workflow_id) is not int
            or workflow_id <= 0
            or not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", str(run.get("path") or ""))
        ):
            raise ValueError("Invalid required workflow identity")
        route = f"{prefix}/actions/runs/{run['id']}"
        # Read the full current object before reading its jobs. A new attempt,
        # pending rerun or failed workflow cannot be replaced by an older green.
        if not same_run(api(route), run):
            raise ValueError("Workflow changed before evidence collection")
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            raise ValueError(f"Workflow {run['id']}: current attempt is not successful")
        selected[workflow_id] = run
        pages = api(f"{route}/jobs?filter=latest&per_page=100", paginate=True)
        _rows(pages, "jobs")
        jobs[workflow_id] = pages
    reports = []
    for event in sorted({run["event"] for run in selected.values()}):
        group = {wid: run for wid, run in selected.items() if run["event"] == event}
        group_keys = [key for key in keys if owners[key] in group]
        job_ids = {_check_id(job, repository) for wid in group for job in _rows(jobs[wid], "jobs")}
        current_checks = [check for check in checks if check["id"] in job_ids]
        reports.append(
            analyze_snapshot(
                {
                    "repository": repository,
                    "head_sha": sha,
                    "event": event,
                    "required": {
                        "checks": [{"context": c, "app_id": app} for c, app in group_keys]
                    },
                    "runs": list(group.values()),
                    "checks": {
                        "total_count": len(current_checks),
                        "check_runs": current_checks,
                    },
                    "jobs": [jobs[wid] for wid in group],
                }
            )
        )
    latest_runs = main_runs()
    if (
        api(ref_route) != main
        or api(rules_route, protection=True) != required
        or any(
            not same_run(api(f"{prefix}/actions/runs/{run['id']}"), run)
            or any(
                row.get("workflow_id") == wid
                and row.get("head_sha") == sha
                and row.get("head_branch") == "main"
                and row.get("event") in events
                and (_time(row["created_at"]), row["id"]) > (_time(run["created_at"]), run["id"])
                for row in latest_runs
            )
            for wid, run in selected.items()
        )
    ):
        raise ValueError("Main, protection or workflow attempt changed during readback")
    return {
        "schema": 1,
        "scope": "release_protected_checks",
        "status": (
            "success" if all(row["status"] == "success" for row in reports) else "incomplete"
        ),
        "repository": repository,
        "head_sha": sha,
        "main_sha": main_sha,
        "source_policy": "authorized_frozen_main"
        if authorized_frozen_sha is not None
        else "current_main",
        "merge_authorized": False,
        "test_source_sha_verified": False,
        "required_count": len(keys),
        "checks": [check for row in reports for check in row.get("checks", [])],
        "issues": [issue for row in reports for issue in row.get("issues", [])],
        "events": sorted({run["event"] for run in selected.values()}),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="?", help="Offline snapshot JSON")
    parser.add_argument("--repository", help="Repository for live release checks")
    parser.add_argument("--release-sha", help="Read current main's protected checks through gh")
    parser.add_argument(
        "--authorized-frozen-sha",
        help="Exact main ancestor already authorized by the protected frozen publication workflow",
    )
    parser.add_argument("--output", type=Path, help="Default: write JSON to stdout")
    args = parser.parse_args()
    if (
        bool(args.input) == bool(args.release_sha)
        or bool(args.repository) != bool(args.release_sha)
        or (args.authorized_frozen_sha is not None and not args.release_sha)
    ):
        parser.error("Provide an offline input or both --repository and --release-sha")
    try:
        report = (
            collect_release_checks(
                args.repository, args.release_sha, authorized_frozen_sha=args.authorized_frozen_sha
            )
            if args.release_sha
            else analyze_snapshot(json.loads(args.input.read_text(encoding="utf-8")))
        )
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        report = {"schema": 1, "status": "invalid", "issues": [str(exc)]}
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
