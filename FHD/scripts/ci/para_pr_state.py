"""Commit-bound GitHub facts for the existing Para integration workflow."""

from __future__ import annotations

import copy
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from itertools import combinations
from typing import Callable
from urllib.parse import quote

from scripts.ci.measure_required_checks import collect_pr_checks
from scripts.ci.para_pr_coordination import (
    REPOSITORY,
    REPOSITORY_ID,
    CoordinationBlocked,
    GitHubAPIError,
    snapshot_digest,
    validate_snapshot,
)

AUTHORITY_PATHS = (
    "AGENTS.md",
    "specs/product-lines-3-plus-2.md",
    "docs/CI_SSOT.md",
    "FHD/docs/architecture/PROCESS_FLOW_SSOT.md",
    "FHD/docs/MIGRATION_REGISTRY.md",
)
SHA = re.compile(r"[0-9a-f]{40}\Z")


class SnapshotBlocked(ValueError):
    """Partial or inconsistent facts cannot authorize engineering work."""


def full_sha(value: object) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value) or value == "0" * 40:
        raise SnapshotBlocked("missing or invalid full commit SHA")
    return value


def pages(read: Callable, path: str, *, key: str | None = None) -> list[dict]:
    """All pages or an explicit failure, never partial success."""
    rows, total, seen = [], None, set()
    join = "&" if "?" in path else "?"
    for page in range(1, 101):
        response = read(f"{path}{join}per_page=100&page={page}")
        items = response.get(key) if key and isinstance(response, dict) else response
        if (
            not isinstance(items, list)
            or len(items) > 100
            or any(not isinstance(item, dict) for item in items)
        ):
            raise SnapshotBlocked(f"invalid page: {path}")
        if key:
            count = response.get("total_count")
            if type(count) is not int or count < 0 or (total is not None and total != count):
                raise SnapshotBlocked(f"inventory count missing or changed: {path}")
            total = count
        for item in items:
            identity = item.get("id", item.get("number", item.get("filename")))
            if identity is None or identity in seen:
                raise SnapshotBlocked(f"missing or duplicate page identity: {path}")
            seen.add(identity)
        rows.extend(items)
        if len(items) < 100:
            if total is not None and len(rows) != total:
                raise SnapshotBlocked(f"incomplete pagination: {path}")
            return rows
    raise SnapshotBlocked(f"pagination limit exceeded: {path}")


def pull_identity(pull: dict) -> list:
    if (
        type(pull.get("number")) is not int
        or pull["number"] <= 0
        or pull.get("state") not in {"open", "closed"}
        or type(pull.get("draft")) is not bool
    ):
        raise SnapshotBlocked("invalid PR identity or state")
    full_sha(pull["head"]["sha"])
    full_sha(pull["base"]["sha"])
    labels = pull.get("labels")
    if not isinstance(labels, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in labels
    ):
        raise SnapshotBlocked("PR label identity unavailable")
    return [
        pull["number"],
        pull["head"]["sha"],
        pull["base"]["sha"],
        pull["base"]["ref"],
        pull["state"],
        pull.get("draft"),
        snapshot_digest(
            {
                "title": pull.get("title"),
                "body": pull.get("body"),
                "author": (pull.get("user") or {}).get("id"),
                "assignees": sorted(row["login"] for row in pull.get("assignees") or []),
            }
        ),
        (pull["base"].get("repo") or {}).get("id"),
        (pull["head"].get("repo") or {}).get("id"),
        pull["head"].get("ref"),
        (pull["base"].get("repo") or {}).get("full_name"),
        (pull["head"].get("repo") or {}).get("full_name"),
        sorted(row["name"] for row in labels),
        pull.get("merged_at"),
        pull.get("merge_commit_sha") if pull["state"] == "closed" else None,
    ]


def required_checks(branch: dict) -> list[dict]:
    if branch.get("protected") is not True:
        raise SnapshotBlocked("main protection is missing or unknown")
    policy = (branch.get("protection") or {}).get("required_status_checks")
    if not isinstance(policy, dict):
        raise SnapshotBlocked("required check policy unavailable")
    checks = policy.get("checks")
    if (
        not isinstance(checks, list)
        or not checks
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("context"), str)
            or not row["context"]
            or type(row.get("app_id")) is not int
            or row["app_id"] <= 0
            for row in checks
        )
    ):
        raise SnapshotBlocked("required check App bindings unavailable")
    if set(policy.get("contexts", [])) != {row["context"] for row in checks} or len(
        {(row["context"], row["app_id"]) for row in checks}
    ) != len(checks):
        raise SnapshotBlocked("incomplete required check policy")
    return sorted(checks, key=lambda row: (row["context"], row["app_id"]))


def protection_rules(read, required):
    """Unknown administration policy permits observation, never integration."""
    result = {
        "complete": False,
        "protection": None,
        "rulesets": None,
        "required_approving_review_count": None,
        "blockers": [],
    }
    try:
        policy = read("branches/main/protection")
        result["protection"] = policy
        if required_checks({"protected": True, "protection": policy}) != required:
            raise SnapshotBlocked("full protection required checks changed")
        if "required_pull_request_reviews" not in policy:
            # GitHub can omit the embedded policy even when approval is required.
            reviews = read("branches/main/protection/required_pull_request_reviews")
            if not isinstance(reviews, dict):
                raise ValueError("review protection response is incomplete")
            policy = {**policy, "required_pull_request_reviews": reviews}
            result["protection"] = policy
        reviews = policy["required_pull_request_reviews"]
        count = 0 if reviews is None else reviews["required_approving_review_count"]
        if type(count) is not int or count < 0:
            raise ValueError("unknown required approval count")
        result["required_approving_review_count"] = count
        if reviews is not None and any(
            reviews.get(key) is not False
            for key in ("require_code_owner_reviews", "require_last_push_approval")
        ):
            result["blockers"].append(
                "code-owner or last-push approval policy needs independent verification"
            )
    except GitHubAPIError as error:
        result["blockers"].append(f"protection unavailable: HTTP {error.status_code}")
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, SnapshotBlocked):
            raise
        result["blockers"].append("approval policy is incomplete")
    try:
        result["rulesets"] = pages(read, "rulesets?includes_parents=true")
        if result["rulesets"]:
            result["blockers"].append("additional rulesets need independent verification")
    except GitHubAPIError as error:
        result["blockers"].append(f"rulesets unavailable: HTTP {error.status_code}")
    result["complete"] = not result["blockers"]
    return result


def check_evidence(
    read, sha, required, *, number=None, base_sha=None, verify_runs=False, pull=None, main_sha=None
):
    """Observe exact API facts; checkout proof is a separate, currently blocked gate."""
    try:
        return collect_pr_checks(
            REPOSITORY,
            full_sha(sha),
            required,
            api=read,
            paginate=lambda path, **kwargs: pages(read, path, **kwargs),
            number=number,
            base_sha=base_sha,
            verify_runs=verify_runs,
            pull=pull,
            main_sha=main_sha,
            repository_id=REPOSITORY_ID,
        )
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise SnapshotBlocked(str(error)) from error


def review_evidence(read: Callable, read_threads: Callable, number: int) -> dict:
    reviews = pages(read, f"pulls/{number}/reviews")
    threads = read_threads(number)
    if not isinstance(threads, list) or any(
        not row.get("id") or type(row.get("isResolved")) is not bool for row in threads
    ):
        raise SnapshotBlocked(f"PR #{number} review thread status unavailable")
    latest = {}
    for row in reviews:
        author = (row.get("user") or {}).get("login")
        if (
            type(row.get("id")) is not int
            or row["id"] <= 0
            or not isinstance(author, str)
            or not author
            or row.get("state")
            not in {"PENDING", "COMMENTED", "APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
        ):
            raise SnapshotBlocked("review identity or state is unknown")
        author = author.casefold()
        if row.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            if author in latest and latest[author]["id"] > row["id"]:
                continue
            latest[author] = {
                "id": row["id"],
                "state": row["state"],
                "commit_id": row.get("commit_id"),
                "association": row.get("author_association"),
            }
    return {
        "reviews": latest,
        "unresolved_threads": sorted(row["id"] for row in threads if not row["isResolved"]),
    }


def included(read: Callable, source: str, target: str) -> bool:
    source, target = full_sha(source), full_sha(target)
    if source == target:
        return True
    data = read(f"compare/{source}...{target}?per_page=1")
    if (data.get("base_commit") or {}).get("sha") != source:
        raise SnapshotBlocked("comparison source identity mismatch")
    if data.get("status") not in {"ahead", "behind", "diverged", "identical"}:
        raise SnapshotBlocked("commit ancestry unavailable")
    if type(data.get("behind_by")) is not int or data["behind_by"] < 0:
        raise SnapshotBlocked("comparison ancestry count is unknown")
    if data["status"] in {"ahead", "identical"}:
        if data["behind_by"] != 0 or (data.get("merge_base_commit") or {}).get("sha") != source:
            raise SnapshotBlocked("comparison ancestry is inconsistent")
        return True
    return False


def _read_pull(read, read_threads, number, main, required):
    pull = read(f"pulls/{number}")
    if pull.get("number") != number or (pull["base"].get("repo") or {}).get("id") != REPOSITORY_ID:
        raise SnapshotBlocked("pull repository identity mismatch")
    if type(pull.get("merged")) is not bool or pull["merged"] and pull["state"] != "closed":
        raise SnapshotBlocked("GitHub merge state is unknown")
    head = full_sha(pull["head"]["sha"])
    files = pages(read, f"pulls/{number}/files")
    if len(files) != pull.get("changed_files"):
        raise SnapshotBlocked(f"PR #{number} file list is incomplete")
    reviews = review_evidence(read, read_threads, number)
    checks = check_evidence(
        read, head, required, number=number, base_sha=pull["base"]["sha"], pull=pull, main_sha=main
    )
    merge_sha = pull.get("merge_commit_sha") if pull.get("merged") is True else None
    in_main = included(read, merge_sha, main) if merge_sha else False
    observed = "ANALYZED" if pull["state"] == "open" else "BLOCKED"
    if merge_sha:
        observed = "MERGED" if in_main else "UNKNOWN"
    if pull_identity(read(f"pulls/{number}")) != pull_identity(pull):
        raise SnapshotBlocked(f"PR #{number} changed during collection")
    return {
        "number": number,
        "title": pull["title"],
        "url": pull["html_url"],
        "github_state": pull["state"],
        "github_merged": pull.get("merged") is True,
        "engineering_observation": observed,
        "main_inclusion": in_main,
        "main_verification": "UNKNOWN",
        "merge_sha": merge_sha,
        "main_sha": main,
        "head_sha": head,
        "head_ref": pull["head"]["ref"],
        "head_repository": (pull["head"].get("repo") or {}).get("full_name"),
        "head_repository_id": (pull["head"].get("repo") or {}).get("id"),
        "base_ref": pull["base"]["ref"],
        "base_sha": full_sha(pull["base"]["sha"]),
        "base_repository": pull["base"]["repo"]["full_name"],
        "base_repository_id": pull["base"]["repo"]["id"],
        "draft": pull["draft"],
        "author": (pull.get("user") or {}).get("login"),
        "owner_ai": None,
        "assignees": [row["login"] for row in pull.get("assignees", [])],
        "labels": [row["name"] for row in pull.get("labels", [])],
        "created_at": pull["created_at"],
        "updated_at": pull["updated_at"],
        "merged_at": pull.get("merged_at"),
        "closed_at": pull.get("closed_at"),
        "files": [
            {
                key: row[key]
                for key in ("filename", "previous_filename", "status", "additions", "deletions")
                if key in row
            }
            for row in files
        ],
        "checks": checks,
        **reviews,
        "mergeable": pull.get("mergeable"),
        "mergeable_state": pull.get("mergeable_state"),
        "closure_eligible": False,
        "closure_reason": "independent_main_and_semantic_evidence_required",
        "_identity": pull_identity(pull),
    }


def dependency_graph(pulls):
    opened = [row for row in pulls if row["github_state"] == "open"]
    by_branch, edges, overlaps = {}, [], []
    dependencies = {row["number"]: set() for row in opened}
    for row in pulls:
        by_branch.setdefault((row["head_repository"], row["head_ref"]), []).append(row)
    for child in opened:
        parents = [
            row
            for row in by_branch.get((child["base_repository"], child["base_ref"]), [])
            if row["number"] != child["number"]
        ]
        if len(parents) == 1:
            parent = parents[0]
            edges.append(
                {
                    "child": child["number"],
                    "parent": parent["number"],
                    "kind": "base_branch",
                    "parent_github_state": parent["github_state"],
                    "parent_head": parent["head_sha"],
                }
            )
            if parent["github_state"] == "open":
                dependencies[child["number"]].add(parent["number"])
        elif child["base_ref"] != "main":
            edges.append(
                {
                    "child": child["number"],
                    "parent": None,
                    "kind": "UNKNOWN",
                    "reason": "missing_or_ambiguous_parent",
                    "base_ref": child["base_ref"],
                }
            )
    touched = {
        row["number"]: {
            item[key]
            for item in row["files"]
            for key in ("filename", "previous_filename")
            if key in item
        }
        for row in opened
    }
    for left, right in combinations(opened, 2):
        common = sorted(touched[left["number"]] & touched[right["number"]])
        if common:
            overlaps.append(
                {
                    "prs": sorted([left["number"], right["number"]]),
                    "files": common,
                    "kind": "potential_conflict",
                }
            )
    try:
        order, cycle = list(TopologicalSorter(dependencies).static_order()), []
    except CycleError as error:
        order, cycle = [], list(error.args[1])
    return {
        "dependencies": edges,
        "file_overlaps": overlaps,
        "topological_order": order,
        "cycle": cycle,
        "semantic_equivalence": "UNKNOWN",
        "function_interface_migration_dependencies": "UNKNOWN",
        "order_is_merge_authorization": False,
    }


CI_DECISION_FIELDS = (
    "head_sha",
    "base_sha",
    "source_pr",
    "pull_request_number",
    "failed",
    "missing",
    "pending",
)


def ci_decision_facts(evidence):
    """Project CI evidence onto the facts that decide readiness.

    Run/job IDs, timestamps and observation telemetry advance independently of
    a PR's HEAD.  Comparing the full observation made every concurrent CI
    progress look like an authorization change; only these outcome facts can
    change a decision.
    """
    if not isinstance(evidence, dict):
        raise SnapshotBlocked("CI decision evidence must be an object")
    return {field: evidence.get(field) for field in CI_DECISION_FIELDS}


_RESOLVED_SOURCE_RECEIPT: ContextVar[dict | None] = ContextVar(
    "resolved_tested_source_receipt", default=None
)


def validate_resolved_integration(snapshot, pull, receipt: dict) -> None:
    """Bind an independently resolved receipt to one live readiness check."""
    token = _RESOLVED_SOURCE_RECEIPT.set(receipt)
    try:
        integration_readiness(snapshot, pull)
    finally:
        _RESOLVED_SOURCE_RECEIPT.reset(token)


def integration_readiness(snapshot, pull, receipt=None) -> None:
    """Additional live-fact gate; independent lifecycle receipts remain required."""
    validate_snapshot(snapshot, require_complete=True)
    rules = snapshot.get("rules") or {}
    if (
        rules.get("complete") is not True
        or rules.get("rulesets") != []
        or rules.get("blockers") != []
    ):
        raise SnapshotBlocked(
            "complete branch protection and rulesets are required for integration"
        )
    required = required_checks({"protected": True, "protection": rules.get("protection")})
    review_policy = rules["protection"]["required_pull_request_reviews"]
    approvals = 0 if review_policy is None else review_policy.get("required_approving_review_count")
    if (
        required != snapshot["required_checks"]
        or type(approvals) is not int
        or approvals < 0
        or approvals != rules.get("required_approving_review_count")
    ):
        raise SnapshotBlocked("integration approval policy is unknown")
    if review_policy is not None and any(
        review_policy.get(key) is not False
        for key in ("require_code_owner_reviews", "require_last_push_approval")
    ):
        raise SnapshotBlocked("complex approval policy requires independent verification")
    if (
        pull.get("github_state") != "open"
        or pull.get("github_merged") is not False
        or pull.get("draft") is not False
        or "hold-merge" in pull.get("labels", [])
    ):
        raise SnapshotBlocked("integration PR is closed, draft or held")
    reviews = pull.get("reviews")
    if pull.get("unresolved_threads") != [] or not isinstance(reviews, dict):
        raise SnapshotBlocked("review evidence is incomplete or unresolved")
    if any(row.get("state") not in {"APPROVED", "DISMISSED"} for row in reviews.values()):
        raise SnapshotBlocked("review changes are unresolved")
    approved = sum(
        row["state"] == "APPROVED"
        and row.get("commit_id") == pull["head_sha"]
        and row.get("association") in {"OWNER", "MEMBER", "COLLABORATOR"}
        for row in reviews.values()
    )
    if approved < approvals:
        raise SnapshotBlocked("current HEAD requires more eligible approvals")
    if receipt is None:
        receipt = _RESOLVED_SOURCE_RECEIPT.get()
    checks = pull.get("checks") or {}
    if (
        checks.get("head_sha") != pull["head_sha"]
        or checks.get("base_sha") != pull["base_sha"]
        or checks.get("pull_request_number") != pull["number"]
        or checks.get("failed") != []
        or checks.get("missing") != []
        or checks.get("pending") != []
    ):
        raise SnapshotBlocked("current required checks are not successful")
    if (
        not isinstance(receipt, dict)
        or receipt.get("verified") is not True
        or receipt.get("operation") != "READY_FOR_INTEGRATION"
        or receipt.get("kind") != "independent_review"
        or receipt.get("source_pr") != pull["number"]
        or receipt.get("source_head") != pull["head_sha"]
        or receipt.get("snapshot_id") != snapshot["snapshot_id"]
        or receipt.get("main_sha") != snapshot["main_sha"]
    ):
        # Raw API greens and caller-supplied booleans cannot attest the tested source.
        raise SnapshotBlocked("required checks lack an independent tested-source receipt adapter")


def assert_live_snapshot(snapshot, read, read_threads, *, numbers=(), now=None, clock=None):
    clock = clock or (lambda: now or datetime.now(UTC))
    validate_snapshot(snapshot, now=clock(), require_complete=True)
    branch = read("branches/main")
    if (
        branch["commit"]["sha"] != snapshot["main_sha"]
        or required_checks(branch) != snapshot["required_checks"]
    ):
        raise SnapshotBlocked("main or required check policy changed")
    if protection_rules(read, snapshot["required_checks"]) != snapshot.get("rules"):
        raise SnapshotBlocked("branch protection or rulesets changed")
    current = pages(read, "pulls?state=open&sort=created&direction=asc")
    expected = {
        row["number"]: row["_identity"]
        for row in snapshot["pulls"]
        if row["github_state"] == "open"
    }
    if {row["number"]: pull_identity(row) for row in current} != expected:
        raise SnapshotBlocked("open PR inventory changed; recollect before acting")
    pulls = {row["number"]: row for row in snapshot["pulls"]}

    def verify_one(number):
        row = pulls[number]
        live_pull = read(f"pulls/{number}")
        if pull_identity(live_pull) != row["_identity"]:
            raise SnapshotBlocked(f"PR #{number} changed")
        live_checks = check_evidence(
            read,
            row["head_sha"],
            snapshot["required_checks"],
            number=number,
            base_sha=row["base_sha"],
            pull=live_pull,
            main_sha=snapshot["main_sha"],
        )
        if ci_decision_facts(live_checks) != ci_decision_facts(row["checks"]):
            raise SnapshotBlocked(f"PR #{number} CI changed independently of HEAD")
        reviews = review_evidence(read, read_threads, number)
        if any(row[key] != value for key, value in reviews.items()):
            raise SnapshotBlocked(f"PR #{number} review evidence changed")
        if pull_identity(read(f"pulls/{number}")) != row["_identity"]:
            raise SnapshotBlocked(f"PR #{number} changed during CI or review validation")

    # Bound concurrent readback; all identity, CI and review vetoes remain intact.
    selected = tuple(numbers)
    if selected:
        with ThreadPoolExecutor(max_workers=min(6, len(selected))) as pool:
            list(pool.map(verify_one, selected))

    final_open = pages(read, "pulls?state=open&sort=created&direction=asc")
    if {row["number"]: pull_identity(row) for row in final_open} != expected:
        raise SnapshotBlocked("open PR inventory changed during validation")
    if protection_rules(read, snapshot["required_checks"]) != snapshot.get("rules"):
        raise SnapshotBlocked("branch protection or rulesets changed during validation")
    final_branch = read("branches/main")
    if (
        final_branch["commit"]["sha"] != snapshot["main_sha"]
        or required_checks(final_branch) != snapshot["required_checks"]
    ):
        raise SnapshotBlocked("main or required check policy changed during validation")
    validate_snapshot(snapshot, now=clock(), require_complete=True)


def collect_snapshot(read: Callable, read_threads: Callable, *, now=None, clock=None):
    clock = clock or (lambda: now or datetime.now(UTC))
    started = clock()
    if started.tzinfo is None:
        raise SnapshotBlocked("snapshot clock must be timezone-aware")
    repo = read("")
    if (
        repo.get("id") != REPOSITORY_ID
        or repo.get("full_name", "").casefold() != REPOSITORY.casefold()
    ):
        raise SnapshotBlocked("repository stable identity mismatch")
    branch = read("branches/main")
    main, required = full_sha(branch["commit"]["sha"]), required_checks(branch)
    rules = protection_rules(read, required)
    opened = pages(read, "pulls?state=open&sort=created&direction=asc")
    closed = read("pulls?state=closed&sort=updated&direction=desc&per_page=30&page=1")
    if not isinstance(closed, list):
        raise SnapshotBlocked("recent closed inventory unavailable")
    numbers = [row["number"] for row in opened + closed]
    if len(set(numbers)) != len(numbers):
        raise SnapshotBlocked("PR inventory changed during discovery")
    with ThreadPoolExecutor(max_workers=6) as pool:
        pulls = list(
            pool.map(lambda number: _read_pull(read, read_threads, number, main, required), numbers)
        )
    initial = {row["number"]: pull_identity(row) for row in opened + closed}
    for pull in pulls:
        if pull["_identity"] != initial[pull["number"]]:
            raise SnapshotBlocked("PR list and detail identities disagree")
        if not pull["merge_sha"] or pull["main_inclusion"] or pull["base_ref"] == "main":
            continue
        parents = [
            row
            for row in pulls
            if row["number"] != pull["number"]
            and (row["head_repository"], row["head_ref"])
            == (pull["base_repository"], pull["base_ref"])
        ]
        pull["parent_inclusion"] = "UNKNOWN"
        if len(parents) == 1 and included(read, pull["merge_sha"], parents[0]["head_sha"]):
            pull["engineering_observation"] = "INTEGRATED_PENDING_MAIN"
            pull["parent_inclusion"] = {
                "pr": parents[0]["number"],
                "head_sha": parents[0]["head_sha"],
                "included_sha": pull["merge_sha"],
                "source": "github_compare",
            }
    issues = pages(read, "issues?state=open&sort=updated&direction=desc")
    authorities = []
    for path in AUTHORITY_PATHS:
        item = read(f"contents/{quote(path, safe='/')}?ref={main}")
        if item.get("type") != "file":
            raise SnapshotBlocked("authority source unavailable: " + path)
        authorities.append(
            {"path": path, "blob_sha": full_sha(item.get("sha")), "source_sha": main}
        )
    result = {
        "schema_version": 1,
        "repository": REPOSITORY,
        "repository_id": REPOSITORY_ID,
        "main_sha": main,
        "observed_at": started.astimezone(UTC).isoformat(),
        "complete": True,
        "recent_closed_limit": 30,
        "required_checks": required,
        "rules": rules,
        "pulls": sorted(pulls, key=lambda row: row["number"]),
        "graph": dependency_graph(pulls),
        "authorities": authorities,
        "blockers": [],
        "incidents": [
            {
                "number": row["number"],
                "title": row["title"],
                "updated_at": row["updated_at"],
                "url": row["html_url"],
            }
            for row in issues
            if not row.get("pull_request")
            and ("auto-incident" in row.get("title", "") or row["number"] in {3651, 3662})
        ],
        "limitations": [
            "Semantic equivalence and migration ordering require independent review.",
            "Snapshots and leases do not grant GitHub write permission.",
            "GitHub enforces full administration policy; this view binds required checks.",
        ],
    }
    result["snapshot_id"] = snapshot_digest(result)
    assert_live_snapshot(result, read, read_threads, numbers=numbers, clock=clock)
    return result


TRANSITIONS = {
    "DISCOVERED": {"ANALYZED", "BLOCKED"},
    "ANALYZED": {"CLAIMED", "BLOCKED"},
    "CLAIMED": {"IMPLEMENTING", "BLOCKED"},
    "IMPLEMENTING": {"READY_FOR_REVIEW", "BLOCKED"},
    "READY_FOR_REVIEW": {"REVIEW_FIXING", "READY_FOR_INTEGRATION", "BLOCKED"},
    "REVIEW_FIXING": {"READY_FOR_REVIEW", "BLOCKED"},
    "READY_FOR_INTEGRATION": {"INTEGRATED_PENDING_MAIN", "MERGED", "BLOCKED"},
    "INTEGRATED_PENDING_MAIN": {"MERGED", "REVIEW_FIXING", "BLOCKED"},
    "MERGED": {"VERIFIED", "BLOCKED"},
    "VERIFIED": {"CLOSED", "BLOCKED"},
    "BLOCKED": {"ANALYZED"},
    "CLOSED": set(),
    "SUPERSEDED": set(),
    "DUPLICATE": set(),
    "ABANDONED": set(),
}


def lifecycle_transition(record, target, pull, *, snapshot_id, main_sha, evidence, verify_receipt):
    """Advance an observation, using operation-specific independently resolved proof.

    The resolver must retrieve an authorized receipt by ID, never endorse fields
    supplied by the working AI. Its proof binds receipt_id, operation, kind,
    source_pr, source_head, snapshot_id and main_sha. Delivery receipts include required_tests
    (PASS at the relevant sha) and semantic_safety (PASS for source_head).
    Integration receipts name target_pr and integrated_sha; main receipts bind
    merge_sha. Verification and closure also require main_verification PASS at
    the actual main SHA. This function does not perform GitHub mutations.

    The resolver's operational contract is limited to GitHubAPIError,
    CoordinationBlocked, OSError and ValueError. Unexpected programming errors
    propagate without advancing the lifecycle.
    """
    if not all(isinstance(value, dict) for value in (record, pull, evidence)):
        raise SnapshotBlocked("lifecycle record, snapshot pull and evidence are required")
    current = record.get("state", "DISCOVERED")
    dispositions = {"SUPERSEDED", "DUPLICATE", "ABANDONED"}
    if (
        not isinstance(current, str)
        or not isinstance(target, str)
        or current not in TRANSITIONS
        or not TRANSITIONS[current]
        or target not in TRANSITIONS
    ):
        raise SnapshotBlocked("unknown or terminal lifecycle state")
    if target not in TRANSITIONS[current] and not (
        target in dispositions and current not in {"MERGED", "VERIFIED"}
    ):
        raise SnapshotBlocked(f"illegal lifecycle transition: {current} -> {target}")
    source_pr = pull.get("number")
    if type(source_pr) is not int or source_pr < 1:
        raise SnapshotBlocked("positive integer source PR identity required")
    head = full_sha(pull.get("head_sha"))
    if (
        record.get("head_sha") != head
        and (current != "DISCOVERED" or "head_sha" in record)
        and target != "BLOCKED"
    ):
        raise SnapshotBlocked("HEAD changed; block and reanalyse the work")
    if (
        not isinstance(snapshot_id, str)
        or not snapshot_id
        or evidence.get("snapshot_id") != snapshot_id
        or evidence.get("source_head") != head
    ):
        raise SnapshotBlocked("transition evidence differs from current snapshot or HEAD")
    if full_sha(main_sha) != full_sha(pull.get("main_sha")):
        raise SnapshotBlocked("transition main differs from the live snapshot")
    receipt_kinds = {
        "READY_FOR_INTEGRATION": "independent_review",
        "INTEGRATED_PENDING_MAIN": "integration",
        "MERGED": "main_inclusion",
        "VERIFIED": "main_verification",
        "CLOSED": "closure",
        "SUPERSEDED": "superseded",
        "DUPLICATE": "duplicate",
        "ABANDONED": "abandoned",
    }
    proof = None
    if target in receipt_kinds:
        receipt_id = evidence.get("receipt_id")
        if not isinstance(receipt_id, str) or not receipt_id.strip():
            raise SnapshotBlocked("independent receipt identity required")
        try:
            proof = verify_receipt(copy.deepcopy(evidence))
        except (GitHubAPIError, CoordinationBlocked, OSError, ValueError) as error:
            raise SnapshotBlocked("independent receipt resolution failed") from error
        bindings = {
            "receipt_id": receipt_id,
            "operation": target,
            "kind": receipt_kinds[target],
            "source_pr": source_pr,
            "source_head": head,
            "snapshot_id": snapshot_id,
            "main_sha": main_sha,
        }
        if (
            not isinstance(proof, dict)
            or proof.get("verified") is not True
            or type(proof.get("source_pr")) is not int
            or any(proof.get(key) != value for key, value in bindings.items())
        ):
            raise SnapshotBlocked("independently resolved and bound receipt required")

    if target in receipt_kinds and target not in dispositions:
        tested_sha = head
        if target == "INTEGRATED_PENDING_MAIN":
            integration = proof.get("integration")
            if (
                not isinstance(integration, dict)
                or type(integration.get("target_pr")) is not int
                or integration["target_pr"] <= 0
                or integration["target_pr"] == pull.get("number")
            ):
                raise SnapshotBlocked("independent parent integration identity required")
            tested_sha = full_sha(integration.get("integrated_sha"))
        if target in {"VERIFIED", "CLOSED"}:
            verification = proof.get("main_verification")
            if (
                not isinstance(verification, dict)
                or verification.get("status") != "PASS"
                or verification.get("sha") != main_sha
            ):
                raise SnapshotBlocked("independent main verification must pass at current main")
            tested_sha = verification["sha"]
        tests, semantics = proof.get("required_tests"), proof.get("semantic_safety")
        if (
            not isinstance(tests, dict)
            or tests.get("status") != "PASS"
            or tests.get("sha") != tested_sha
            or not isinstance(semantics, dict)
            or semantics.get("status") != "PASS"
            or semantics.get("source_head") != head
        ):
            raise SnapshotBlocked("independent required tests and semantic safety must pass")

    if target == "READY_FOR_INTEGRATION" and (
        not isinstance(pull.get("checks"), dict)
        or pull["checks"].get("head_sha") != head
        or pull["checks"].get("base_sha") not in (None, pull.get("base_sha"))
        or pull["checks"].get("pull_request_number") not in (None, pull.get("number"))
        or pull["checks"].get("failed") not in (None, [])
        or pull["checks"].get("missing") not in (None, [])
        or pull["checks"].get("pending") not in (None, [])
        or pull.get("unresolved_threads") != []
        or pull.get("draft") is not False
        or not isinstance(pull.get("reviews"), dict)
        or any(
            not isinstance(row, dict) or row.get("state") == "CHANGES_REQUESTED"
            for row in pull["reviews"].values()
        )
    ):
        raise SnapshotBlocked("current checks or reviews block integration")
    if target in {"MERGED", "VERIFIED", "CLOSED"}:
        if pull.get("main_inclusion") is not True:
            raise SnapshotBlocked("merged into a parent is not merged into main")
        if full_sha(proof.get("merge_sha")) != full_sha(pull.get("merge_sha")):
            raise SnapshotBlocked("main inclusion receipt differs from the observed merge")
    if target == "CLOSED":
        if (
            proof.get("task_mapping") != "PASS"
            or proof.get("remaining_independent_changes") is not False
        ):
            raise SnapshotBlocked(
                "closure requires complete task mapping and no independent changes"
            )
        if pull.get("github_state") != "closed":
            raise SnapshotBlocked("GitHub has not confirmed closure")
    if target in dispositions:
        reason = proof.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise SnapshotBlocked("independently confirmed disposition reason required")
        if target in {"SUPERSEDED", "DUPLICATE"} and (
            type(proof.get("replacement_pr")) is not int
            or proof["replacement_pr"] <= 0
            or proof["replacement_pr"] == pull.get("number")
        ):
            raise SnapshotBlocked("independently confirmed replacement PR required")
    result = copy.deepcopy(record)
    result.update(state=target, head_sha=head, snapshot_id=snapshot_id, main_sha=main_sha)
    event = {"from": current, "to": target, "evidence": copy.deepcopy(evidence)}
    if proof is not None:
        event["proof"] = copy.deepcopy(proof)
    result.setdefault("events", []).append(event)
    return result
