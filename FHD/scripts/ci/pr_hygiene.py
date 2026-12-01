"""Read-only PR/branch hygiene using the shared engineering state collector.

The only optional writes are idempotent advisory labels. An ancestor proof is a
review candidate, not evidence of main verification or permission to delete.
Closure and deletion remain with the coordinated lifecycle, after writer fencing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import para_pr_integration as integration
from scripts.ci.para_pr_coordination import (
    MAX_SNAPSHOT_AGE_SECONDS,
    STATE_BRANCH,
    CoordinationBlocked,
    GitHubAPIError,
)

LABELS = {
    "governance-backlog": "Inactive PR needs evidence review; age never authorizes closure.",
    "blocked-pr-limit": "Author has more than five open PRs; coordinate integration.",
    "unclaimed": "No GitHub assignee; engineering lease ownership is recorded separately.",
}
MAX_PAGES = 100
MUTATIONS = {"automatic_close": False, "automatic_branch_delete": False}


def _sha(value) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9a-f]{40}", value)
        or int(value, 16) == 0
    ):
        raise ValueError("missing or invalid full commit SHA")
    return value


def _time(value) -> datetime:
    if not isinstance(value, str):
        raise ValueError("observation time is missing")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("observation time must include its timezone")
    return parsed


def _pages(read, path, identity):
    """A failed, duplicate or bounded read never establishes an empty inventory."""
    result, seen = [], set()
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        rows = read(f"{path}{separator}per_page=100&page={page}")
        if (
            not isinstance(rows, list)
            or len(rows) > 100
            or any(not isinstance(row, dict) for row in rows)
        ):
            raise ValueError(f"invalid inventory: {path}")
        for row in rows:
            key = row.get(identity)
            if not isinstance(key, (str, int)) or not key or key in seen:
                raise ValueError(f"missing or repeated inventory identity: {path}")
            seen.add(key)
        result.extend(rows)
        if len(rows) < 100:
            return result
    raise ValueError(f"incomplete inventory at pagination limit: {path}")


def _branch_identity(rows):
    result = {}
    for row in rows:
        name = row["name"]
        if not isinstance(name, str) or not name or type(row.get("protected")) is not bool:
            raise ValueError("branch identity or protection is unknown")
        result[name] = (_sha(row["commit"]["sha"]), row["protected"])
    return result


def _pull_identity(row, *, raw=False):
    if raw:
        head, base = row["head"], row["base"]
        return (
            row["number"],
            _sha(head["sha"]),
            head["ref"],
            (head.get("repo") or {}).get("full_name"),
            _sha(base["sha"]),
            base["ref"],
            base["repo"]["full_name"],
        )
    return (
        row["number"],
        _sha(row["head_sha"]),
        row["head_ref"],
        row["head_repository"],
        _sha(row["base_sha"]),
        row["base_ref"],
        row["base_repository"],
    )


def _fresh(snapshot, now=None):
    if snapshot.get("schema_version") != 1 or snapshot.get("complete") is not True:
        raise ValueError("complete shared engineering snapshot required")
    if (
        not snapshot.get("snapshot_id")
        or type(snapshot.get("repository_id")) is not int
        or snapshot["repository_id"] < 1
    ):
        raise ValueError("shared snapshot identity missing")
    age = ((now or datetime.now(UTC)) - _time(snapshot["observed_at"])).total_seconds()
    if age < -5 or age > MAX_SNAPSHOT_AGE_SECONDS:
        raise ValueError("shared engineering snapshot is stale or from the future")
    _sha(snapshot["main_sha"])


def analyze(snapshot, read, *, now=None, ancestry_budget=100):
    """Observe branches against a complete shared snapshot; never discard work."""
    _fresh(snapshot, now)
    if type(ancestry_budget) is not int or ancestry_budget < 0:
        raise ValueError("invalid ancestry read budget")
    repository, main_sha = snapshot["repository"], snapshot["main_sha"]
    metadata = read("")
    if metadata.get("id") != snapshot["repository_id"] or metadata.get("full_name") != repository:
        raise ValueError("repository identity changed")
    default_branch = metadata.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise ValueError("default branch is unknown")
    observed_now = now or datetime.now(UTC)
    opened = [row for row in snapshot["pulls"] if row["github_state"] == "open"]
    open_ids = {_pull_identity(row) for row in opened}
    if len({row["number"] for row in opened}) != len(opened):
        raise ValueError("duplicate open PR in shared snapshot")
    by_author = Counter(row["author"] for row in opened)
    refs, pulls = defaultdict(list), []
    for row in opened:
        for side in ("head", "base"):
            if row[f"{side}_repository"] == repository:
                refs[row[f"{side}_ref"]].append({"pr": row["number"], "side": side})
        idle_days = (observed_now - _time(row["updated_at"])).days
        wanted = []
        if idle_days >= 21:
            wanted.append("governance-backlog")
        if by_author[row["author"]] > 5:
            wanted.append("blocked-pr-limit")
        if not row["assignees"]:
            wanted.append("unclaimed")
        pulls.append(
            {
                "number": row["number"],
                "head_sha": row["head_sha"],
                "base_ref": row["base_ref"],
                "base_sha": row["base_sha"],
                "idle_days": idle_days,
                "advisory_labels": wanted,
                "closure_status": "BLOCKED",
                "reason": "coordinated_closure_receipt_required",
            }
        )
    branches = _branch_identity(_pages(read, "branches", "name"))
    if branches.get("main", (None,))[0] != main_sha:
        raise ValueError("main moved after the shared snapshot")
    rows, reads = [], 0
    for name, (head, protected) in sorted(branches.items()):
        row = {
            "name": name,
            "head_sha": head,
            "main_sha": main_sha,
            "protected": protected,
            "open_pr_references": refs[name],
            "main_ancestor": "BLOCKED",
            "review_candidate": False,
            "action": "RETAIN",
            "closure_status": "BLOCKED",
        }
        if (
            protected
            or name in {default_branch, STATE_BRANCH, "main", "master", "develop", "release"}
            or name.startswith("release/")
        ):
            row["reason"] = "protected_branch"
        elif refs[name]:
            row["reason"] = "open_pr_head_or_base"
        elif reads >= ancestry_budget:
            row["reason"] = "ancestry_budget_exhausted"
        else:
            reads += 1
            comparison = read(f"compare/{head}...{main_sha}")
            if (
                not isinstance(comparison, dict)
                or not isinstance(comparison.get("base_commit"), dict)
                or not isinstance(comparison.get("merge_base_commit"), dict)
                or comparison["base_commit"].get("sha") != head
                or comparison.get("status") not in {"ahead", "behind", "diverged", "identical"}
            ):
                raise ValueError(f"comparison identity is unknown: {name}")
            merge_base = _sha(comparison["merge_base_commit"].get("sha"))
            if comparison["status"] in {"ahead", "identical"} and merge_base != head:
                raise ValueError(f"comparison ancestry is inconsistent: {name}")
            ancestor = comparison["status"] in {"ahead", "identical"} and merge_base == head
            row.update(
                main_ancestor="PASS" if ancestor else "FAIL",
                review_candidate=ancestor,
                reason=(
                    "main_verification_and_writer_fencing_required"
                    if ancestor
                    else "head_not_proven_in_main"
                ),
                comparison_url=f"https://github.com/{repository}/compare/{head}...{main_sha}",
            )
        rows.append(row)
    # Complete re-reads invalidate recommendations after new PR refs, branch-name
    # reuse or changing protection. This observation is not a distributed lock.
    current_open = _pages(read, "pulls?state=open", "number")
    if {_pull_identity(row, raw=True) for row in current_open} != open_ids:
        raise ValueError("open PR identities changed during branch observation")
    if _branch_identity(_pages(read, "branches", "name")) != branches:
        raise ValueError("branch heads or protection changed during observation")
    _fresh(snapshot, now)
    return {
        "schema_version": 1,
        "measurement": "pr-hygiene-readback",
        "status": "PASS",
        "complete": True,
        "repository": repository,
        "repository_id": snapshot["repository_id"],
        "main_sha": main_sha,
        "observed_at": observed_now.isoformat(),
        "snapshot_id": snapshot["snapshot_id"],
        **MUTATIONS,
        "pulls": pulls,
        "branches": rows,
        "ancestry_reads": reads,
        "labels_added": [],
    }


def apply_labels(report, snapshot, read, write, *, now=None):
    """Advisory, add-only labels; repeated runs neither comment nor re-add them."""
    _fresh(snapshot, now)
    source = {row["number"]: row for row in snapshot["pulls"]}
    known_labels = set()
    for row in report["pulls"]:
        if not row["advisory_labels"]:
            continue
        _fresh(snapshot, now)
        if read("branches/main")["commit"]["sha"] != snapshot["main_sha"]:
            raise ValueError("main changed before advisory label update")
        current = read(f"pulls/{row['number']}")
        if (
            current["state"] != "open"
            or _pull_identity(current, raw=True) != _pull_identity(source[row["number"]])
            or current["updated_at"] != source[row["number"]]["updated_at"]
        ):
            raise ValueError("PR changed before advisory label update")
        missing = sorted(set(row["advisory_labels"]) - {item["name"] for item in current["labels"]})
        for name in missing:
            if name not in LABELS:
                raise ValueError("unknown hygiene label")
            if name not in known_labels:
                try:
                    existing = read(f"labels/{quote(name, safe='')}")
                except GitHubAPIError as exc:
                    if exc.status_code != 404:
                        raise
                    try:
                        existing = write(
                            "labels",
                            method="POST",
                            body={
                                "name": name,
                                "color": "d4c5f9",
                                "description": LABELS[name],
                            },
                        )
                    except GitHubAPIError as conflict:
                        if conflict.status_code != 422:
                            raise
                        existing = read(f"labels/{quote(name, safe='')}")
                if existing.get("name") != name:
                    raise ValueError("label identity mismatch")
                known_labels.add(name)
        if missing:
            result = write(
                f"issues/{row['number']}/labels", method="POST", body={"labels": missing}
            )
            if not isinstance(result, list) or not set(missing) <= {
                item["name"] for item in result
            }:
                raise ValueError("label update was not confirmed")
            report["labels_added"].append({"pr": row["number"], "labels": missing})


def main(argv=None, *, read=None, read_threads=None, collect=None, write=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-labels", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    read = read or integration.github
    write = write or integration.github
    report = {"schema_version": 1, "measurement": "pr-hygiene-readback", **MUTATIONS}
    try:
        if collect is None:
            from scripts.ci.para_pr_state import collect_snapshot

            collect = collect_snapshot
        snapshot = collect(read, read_threads or integration.github_review_threads)
        report = analyze(snapshot, read)
        if args.apply_labels:
            apply_labels(report, snapshot, read, write)
    except (CoordinationBlocked, GitHubAPIError, KeyError, TypeError, ValueError, OSError) as exc:
        report.update(status="BLOCKED", complete=False, reason=str(exc))
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(
                f"### PR hygiene readback: {report['status']}\n\n"
                f"Main: `{report.get('main_sha', 'UNKNOWN')}`. "
                "PR closure and branch deletion are disabled; ancestry is only a review candidate.\n"
            )
    return int(report["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
