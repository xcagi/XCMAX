"""Independent tested-source receipts for the READY_FOR_INTEGRATION gate.

A trusted workflow dispatched from ``main`` computes the exact test scope,
runs candidate backend and frontend tests in isolated read-only jobs, verifies
an APPROVED semantic review on the exact source HEAD, and only then posts a
machine-readable comment from ``github-actions[bot]``. The resolver re-reads
that comment, the workflow run, all required jobs, the live PR and current
main before accepting the receipt.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.para_pr_coordination import (
    REPOSITORY,
    CoordinationBlocked,
    GitHubAPIError,
)

RECEIPT_MARKER = "<!-- xcmax-independent-review:v1 "
BOT_LOGIN = "github-actions[bot]"
OPERATION = "READY_FOR_INTEGRATION"
KIND = "independent_review"
RECEIPT_WORKFLOW = "fhd-independent-review.yml"
RECEIPT_JOB = "publish-receipt"
RECEIPT_REQUIRED_JOBS = (
    "scope",
    "backend-tests",
    "frontend-tests",
    "semantic-review",
)
RECEIPT_EVIDENCE_FIELDS = (
    "receipt_id",
    "snapshot_id",
    "source_head",
    "source_pr",
    "main_sha",
    "reason",
)


def _full_sha(value, label="source"):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise CoordinationBlocked(f"full {label} SHA required")
    return value


def receipt_body(payload):
    """Return one marker-bound JSON comment."""
    if not isinstance(payload, dict):
        raise CoordinationBlocked("receipt payload must be an object")
    return (
        RECEIPT_MARKER
        + json.dumps(payload, sort_keys=True, separators=(",", ":"))
        + " -->"
    )


def parse_receipt_body(body):
    """Return the marker-bound payload, or None for unrelated discussion."""
    if not isinstance(body, str) or not body.startswith(RECEIPT_MARKER):
        return None
    end = body.find(" -->", len(RECEIPT_MARKER))
    if end < 0:
        raise CoordinationBlocked("malformed independent review receipt")
    try:
        payload = json.loads(body[len(RECEIPT_MARKER) : end])
    except json.JSONDecodeError as exc:
        raise CoordinationBlocked("malformed independent review receipt") from exc
    if not isinstance(payload, dict):
        raise CoordinationBlocked("independent review receipt must be an object")
    return payload


def _paged(read, path):
    rows = []
    join = "&" if "?" in path else "?"
    for page in range(1, 11):
        chunk = read(f"{path}{join}per_page=100&page={page}")
        if not isinstance(chunk, list):
            raise CoordinationBlocked("invalid paginated GitHub response")
        rows.extend(chunk)
        if len(chunk) < 100:
            return rows
    raise CoordinationBlocked("GitHub pagination limit exceeded")


def _comments(read, number):
    return _paged(read, f"issues/{number}/comments")


def _receipts(read, number, receipt_id):
    found = []
    for comment in _comments(read, number):
        if not isinstance(comment, dict):
            raise CoordinationBlocked("malformed PR comment")
        user = comment.get("user") or {}
        if user.get("login") != BOT_LOGIN or user.get("type", "Bot") != "Bot":
            continue
        payload = parse_receipt_body(comment.get("body"))
        if payload is not None and payload.get("receipt_id") == receipt_id:
            found.append(payload)
    return found


def _require_semantic_approval(read, number, head, reviewer):
    login = str(reviewer or "").strip()
    if not login:
        raise CoordinationBlocked("independent semantic reviewer required")
    reviews = _paged(read, f"pulls/{number}/reviews")
    matching = [
        row
        for row in reviews
        if isinstance(row, dict)
        and str((row.get("user") or {}).get("login") or "").casefold()
        == login.casefold()
        and row.get("commit_id") == head
    ]
    if not matching or matching[-1].get("state") != "APPROVED":
        raise CoordinationBlocked(
            "semantic reviewer has no current APPROVED review on the source HEAD"
        )
    return str((matching[-1].get("user") or {}).get("login") or login)


def _run(read, run_id):
    run = read(f"actions/runs/{run_id}")
    if not isinstance(run, dict):
        raise CoordinationBlocked("receipt workflow run is unavailable")
    return run


def _jobs(read, run_id):
    jobs = read(f"actions/runs/{run_id}/jobs?per_page=100")
    rows = jobs.get("jobs") if isinstance(jobs, dict) else None
    if not isinstance(rows, list):
        raise CoordinationBlocked("receipt workflow jobs are unavailable")
    return rows


def _validate_run(
    run,
    *,
    run_id,
    attempt,
    repository,
    source_pr,
    source_head,
    main_sha,
    snapshot_id,
    completed,
):
    if (
        run.get("id") != run_id
        or (run.get("repository") or {}).get("full_name") != repository
        or run.get("path") != f".github/workflows/{RECEIPT_WORKFLOW}"
        or run.get("event") != "workflow_dispatch"
        or run.get("run_attempt") != attempt
        or run.get("head_branch") != "main"
        or run.get("head_sha") != main_sha
    ):
        raise CoordinationBlocked("receipt was not produced by the trusted workflow")
    if completed:
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            raise CoordinationBlocked("receipt workflow did not complete successfully")
    elif run.get("status") not in {"queued", "in_progress", "completed"} or run.get(
        "conclusion"
    ) not in {None, "success"}:
        raise CoordinationBlocked("receipt workflow is not a successful live run")
    inputs = run.get("inputs") or {}
    if (
        str(inputs.get("pr")) != str(source_pr)
        or str(inputs.get("head_sha") or "").lower() != source_head
        or str(inputs.get("main_sha") or "").lower() != main_sha
        or str(inputs.get("snapshot_id") or "") != snapshot_id
    ):
        raise CoordinationBlocked(
            "receipt workflow inputs differ from the source identity"
        )


def _require_successful_jobs(rows, names, attempt, run_head):
    for name in names:
        matched = [row for row in rows if row.get("name") == name]
        if (
            len(matched) != 1
            or matched[0].get("conclusion") != "success"
            or matched[0].get("run_attempt") != attempt
            or matched[0].get("head_sha") != run_head
        ):
            raise CoordinationBlocked(
                f"receipt workflow job {name!r} did not succeed at the bound attempt"
            )


def _require_live_source(read, number, source_head, main_sha):
    pull = read(f"pulls/{number}")
    if not isinstance(pull, dict):
        raise CoordinationBlocked("live pull request facts are unavailable")
    labels = {
        row.get("name")
        for row in pull.get("labels") or []
        if isinstance(row, dict) and row.get("name")
    }
    if (
        pull.get("state") != "open"
        or pull.get("draft") is not False
        or (pull.get("head") or {}).get("sha") != source_head
        or (pull.get("base") or {}).get("sha") != main_sha
        or "hold-merge" in labels
    ):
        raise CoordinationBlocked("live pull request identity is no longer reviewable")
    branch = read("branches/main")
    if (
        not isinstance(branch, dict)
        or (branch.get("commit") or {}).get("sha") != main_sha
    ):
        raise CoordinationBlocked("main changed after independent review")


def resolve_receipt(evidence, *, read=None, source_pr=None, repository=REPOSITORY):
    """Resolve and independently re-verify one bot receipt."""
    from scripts.ci.para_pr_integration import github

    read = github if read is None else read
    if not isinstance(evidence, dict):
        raise CoordinationBlocked("receipt evidence must be an object")
    number = evidence.get("source_pr") if source_pr is None else source_pr
    if type(number) is not int or number < 1:
        raise CoordinationBlocked("receipt evidence requires the source PR number")
    receipt_id = evidence.get("receipt_id")
    snapshot_id = evidence.get("snapshot_id")
    source_head = _full_sha(evidence.get("source_head"))
    if (
        not isinstance(receipt_id, str)
        or not receipt_id.strip()
        or not isinstance(snapshot_id, str)
        or not snapshot_id.strip()
    ):
        raise CoordinationBlocked("receipt identity is incomplete")
    receipts = _receipts(read, number, receipt_id)
    if len(receipts) != 1:
        raise CoordinationBlocked("exactly one independent review receipt is required")
    receipt = receipts[0]
    run_id, attempt = receipt.get("run_id"), receipt.get("run_attempt")
    if type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1:
        raise CoordinationBlocked("receipt workflow identity is incomplete")
    main_sha = _full_sha(receipt.get("main_sha"), "main")
    reviewer = str(receipt.get("semantic_reviewer") or "").strip()
    if (
        receipt.get("verified") is not True
        or receipt.get("operation") != OPERATION
        or receipt.get("kind") != KIND
        or receipt.get("source_pr") != number
        or receipt.get("source_head") != source_head
        or receipt.get("snapshot_id") != snapshot_id
        or receipt.get("required_tests")
        != {"status": "PASS", "sha": source_head}
        or receipt.get("semantic_safety")
        != {"status": "PASS", "source_head": source_head}
        or not reviewer
    ):
        raise CoordinationBlocked("receipt claims differ from the ledger evidence")
    run = _run(read, run_id)
    _validate_run(
        run,
        run_id=run_id,
        attempt=attempt,
        repository=repository,
        source_pr=number,
        source_head=source_head,
        main_sha=main_sha,
        snapshot_id=snapshot_id,
        completed=True,
    )
    _require_successful_jobs(
        _jobs(read, run_id),
        (*RECEIPT_REQUIRED_JOBS, RECEIPT_JOB),
        attempt,
        run.get("head_sha"),
    )
    _require_live_source(read, number, source_head, main_sha)
    _require_semantic_approval(read, number, source_head, reviewer)
    return {
        "receipt_id": receipt_id,
        "operation": OPERATION,
        "kind": KIND,
        "source_pr": number,
        "source_head": source_head,
        "snapshot_id": snapshot_id,
        "main_sha": main_sha,
        "required_tests": receipt["required_tests"],
        "semantic_safety": receipt["semantic_safety"],
        "verified": True,
        "run_id": run_id,
        "run_attempt": attempt,
    }


def _tested_head(root):
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", result.stdout.strip()):
        raise CoordinationBlocked("tested checkout HEAD is unavailable")
    return result.stdout.strip()


def publish_receipt(
    *,
    source_pr,
    source_head,
    snapshot_id,
    main_sha,
    reason,
    tested_root,
    semantic_reviewer,
    semantic_safety,
    tests_status,
    run_id=None,
    run_attempt=None,
    read=None,
    repository=REPOSITORY,
):
    """Post one receipt only after trusted workflow and review verification."""
    from scripts.ci.para_pr_integration import github

    read = github if read is None else read
    if type(source_pr) is not int or source_pr < 1:
        raise CoordinationBlocked("positive source PR identity required")
    head = _full_sha(source_head)
    if _tested_head(tested_root) != head:
        raise CoordinationBlocked("tested checkout does not match the source HEAD")
    if tests_status != "PASS":
        raise CoordinationBlocked("required tests did not pass on the source HEAD")
    if semantic_safety != "PASS":
        raise CoordinationBlocked("independent semantic review attestation required")
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        raise CoordinationBlocked("ledger snapshot identity required")
    main = _full_sha(main_sha, "main")
    if run_id is None:
        run_id = os.environ.get("GITHUB_RUN_ID")
    if run_attempt is None:
        run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    try:
        run_id, run_attempt = int(run_id), int(run_attempt)
    except (TypeError, ValueError) as exc:
        raise CoordinationBlocked("workflow run identity required") from exc
    if run_id < 1 or run_attempt < 1:
        raise CoordinationBlocked("workflow run identity required")
    run = _run(read, run_id)
    _validate_run(
        run,
        run_id=run_id,
        attempt=run_attempt,
        repository=repository,
        source_pr=source_pr,
        source_head=head,
        main_sha=main,
        snapshot_id=snapshot_id,
        completed=False,
    )
    _require_successful_jobs(
        _jobs(read, run_id),
        RECEIPT_REQUIRED_JOBS,
        run_attempt,
        run.get("head_sha"),
    )
    _require_live_source(read, source_pr, head, main)
    reviewer = _require_semantic_approval(read, source_pr, head, semantic_reviewer)
    payload = {
        "receipt_id": f"independent-review:{uuid.uuid4()}",
        "operation": OPERATION,
        "kind": KIND,
        "source_pr": source_pr,
        "source_head": head,
        "snapshot_id": snapshot_id,
        "main_sha": main,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "semantic_reviewer": reviewer,
        "reason": str(reason or "").strip(),
        "required_tests": {"status": "PASS", "sha": head},
        "semantic_safety": {"status": "PASS", "source_head": head},
        "verified": True,
    }
    posted = read(f"issues/{source_pr}/comments", "POST", {"body": receipt_body(payload)})
    if not isinstance(posted, dict) or not posted.get("id"):
        raise CoordinationBlocked("receipt comment was not created")
    return {field: payload[field] for field in RECEIPT_EVIDENCE_FIELDS}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--main-sha", required=True)
    parser.add_argument("--reason", default="")
    parser.add_argument("--tested-root", required=True)
    parser.add_argument("--semantic-reviewer", required=True)
    parser.add_argument("--semantic-safety", required=True)
    parser.add_argument("--tests-status", required=True)
    args = parser.parse_args(argv)
    if not args.publish:
        parser.error("only --publish is supported")
    try:
        evidence = publish_receipt(
            source_pr=args.pr,
            source_head=args.head,
            snapshot_id=args.snapshot_id,
            main_sha=args.main_sha,
            reason=args.reason,
            tested_root=args.tested_root,
            semantic_reviewer=args.semantic_reviewer,
            semantic_safety=args.semantic_safety,
            tests_status=args.tests_status,
        )
    except (CoordinationBlocked, GitHubAPIError, OSError) as exc:
        print(f"[receipt] blocked: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(evidence, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
