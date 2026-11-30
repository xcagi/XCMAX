"""Approved, commit-bound order for XCMAX's nightly main integration."""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.para_pr_coordination import (
    REPOSITORY,
    REPOSITORY_ID,
    CoordinationBlocked,
    GitHubAPIError,
    GitHubStateStore,
    StateNotInitialized,
    check_claim,
    claim,
    refresh_snapshot,
    release,
    renew,
)

QUEUE_VARIABLE = "XCMAX_MAIN_MERGE_QUEUE"
SHANGHAI = ZoneInfo("Asia/Shanghai")
WINDOW_CLOSED = "integration_window_closed"


def _api(endpoint: str, method: str = "GET", body: dict | None = None) -> Any:
    command = ["gh", "api", "--method", method, "-H", "X-GitHub-Api-Version: 2022-11-28", endpoint]
    if body is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(
        command,
        input=json.dumps(body) if body is not None else None,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        code = re.search(r"HTTP\s+(\d{3})", result.stderr)
        raise GitHubAPIError(
            f"GitHub {method} {endpoint} failed: {result.stderr.strip()[:240]}",
            status_code=int(code[1]) if code else 0,
        )
    return json.loads(result.stdout) if result.stdout.strip() else None


def github(path: str, method: str = "GET", body: dict | None = None) -> Any:
    """Shared authenticated adapter; failed reads never become empty state."""
    return _api(f"repos/{REPOSITORY}/{path}", method, body)


def github_review_threads(number: int) -> list[dict]:
    query = """query($owner:String!,$name:String!,$number:Int!,$cursor:String) {
      repository(owner:$owner,name:$name) { databaseId pullRequest(number:$number) {
        reviewThreads(first:100,after:$cursor) {
          nodes { id isResolved isOutdated } pageInfo { hasNextPage endCursor }
        }
      }}
    }"""
    owner, name = REPOSITORY.split("/")
    cursor, rows = None, []
    for _ in range(100):
        data = _api(
            "graphql",
            "POST",
            {
                "query": query,
                "variables": {
                    "owner": owner,
                    "name": name,
                    "number": number,
                    "cursor": cursor,
                },
            },
        )
        if data.get("errors"):
            raise ValueError("review thread query failed")
        repo = data["data"]["repository"]
        if repo.get("databaseId") != REPOSITORY_ID:
            raise ValueError("review repository identity changed")
        result = repo["pullRequest"]["reviewThreads"]
        nodes = result["nodes"]
        if not isinstance(nodes, list) or any(
            type(row.get("isResolved")) is not bool for row in nodes
        ):
            raise ValueError("invalid review thread page")
        rows.extend(nodes)
        page = result["pageInfo"]
        if page["hasNextPage"] is False:
            if len({row["id"] for row in rows}) != len(rows):
                raise ValueError("review threads changed during pagination")
            return rows
        if not page.get("endCursor") or page["endCursor"] == cursor:
            raise ValueError("review thread cursor did not advance")
        cursor = page["endCursor"]
    raise ValueError("review thread pagination limit exceeded")


def yesterday_main_pulls(now: datetime, read=github) -> dict[int, dict]:
    """Enumerate yesterday's main PRs, including drafts and closed PRs."""
    yesterday = now.astimezone(SHANGHAI).date() - timedelta(days=1)
    pulls = {}
    for page in range(1, 11):
        rows = read(f"pulls?state=all&sort=created&direction=desc&per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("invalid PR inventory")
        for row in rows:
            created = datetime.fromisoformat(row["created_at"]).astimezone(SHANGHAI).date()
            if created < yesterday:
                return pulls
            base = row["base"]
            if (
                created == yesterday
                and base["ref"] == "main"
                and base["repo"]["full_name"].casefold() == REPOSITORY.casefold()
            ):
                pulls[row["number"]] = row
        if len(rows) < 100:
            return pulls
    raise ValueError("yesterday PR inventory exceeded the pagination limit")


def integration_window_open(now: datetime | None = None) -> bool:
    local = datetime.now(SHANGHAI) if now is None else now.astimezone(SHANGHAI)
    return 2 <= local.hour < 5


def integration_queue(raw: str) -> dict[int, str]:
    """Read the maintainer's ordered PR numbers and exact reviewed heads."""
    entries = json.loads(raw or "[]")
    if not isinstance(entries, list):
        raise ValueError(f"{QUEUE_VARIABLE} must be an ordered JSON array")
    queue: dict[int, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"pr", "head_sha"}:
            raise ValueError(f"{QUEUE_VARIABLE} entries need pr and head_sha")
        number, sha = entry["pr"], entry["head_sha"]
        if type(number) is not int or number < 1 or number in queue:
            raise ValueError(f"{QUEUE_VARIABLE} contains an invalid or duplicate PR number")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError(f"{QUEUE_VARIABLE} requires a full reviewed head SHA")
        queue[number] = sha
    return queue


_ACTIVE_INTEGRATION_LEASE: ContextVar[dict[str, Any] | None] = ContextVar(
    "xcmax_integration_lease", default=None
)
_INTEGRATION_STATE_ERRORS = (
    CoordinationBlocked,
    GitHubAPIError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    OSError,
)


def _integration_pull(state, number, head_sha, read, read_threads, now):
    from scripts.ci.para_pr_state import assert_live_snapshot

    snapshot = state["snapshot"]
    assert_live_snapshot(snapshot, read, read_threads, numbers=(number,), now=now)
    pull = next((row for row in snapshot["pulls"] if row["number"] == number), None)
    if (
        pull is None
        or pull.get("head_sha") != head_sha
        or pull.get("github_state") != "open"
        or pull.get("github_merged") is not False
        or pull.get("engineering_observation") != "ANALYZED"
        or pull.get("base_ref") != "main"
        or pull.get("base_repository") != REPOSITORY
        or pull.get("main_sha") != snapshot["main_sha"]
        or snapshot.get("blockers")
    ):
        raise CoordinationBlocked("integration requires an analysed current main/PR identity")
    if (
        pull.get("checks", {}).get("status") != "PASS"
        or pull["checks"].get("head_sha") != head_sha
        or not isinstance(pull.get("unresolved_threads"), list)
        or pull["unresolved_threads"]
        or not isinstance(pull.get("reviews"), dict)
        or any(row.get("state") == "CHANGES_REQUESTED" for row in pull["reviews"].values())
    ):
        raise CoordinationBlocked("integration CI or review evidence is not ready")
    if pull.get("draft") is not False or "hold-merge" in pull.get("labels", []):
        raise CoordinationBlocked("integration PR is draft or held")
    return pull


def _integration_paths(pull):
    from scripts.ci.para_pr_coordination import normalize_scope, normalize_scopes

    files = pull.get("files")
    if not isinstance(files, list) or not files:
        raise CoordinationBlocked("integration file inventory is missing")
    paths = set()
    for row in files:
        paths.add(normalize_scope(row["filename"]))
        if "previous_filename" in row:
            paths.add(normalize_scope(row["previous_filename"]))
    # A directory lease covers large changes without truncating the file list.
    return sorted(paths), normalize_scopes({path.split("/", 1)[0] for path in paths})


def check_integration_lease(number: int, expected_head_sha: str) -> tuple[bool, str]:
    """Fence this queue's writes; external GitHub writers are not covered."""
    active = _ACTIVE_INTEGRATION_LEASE.get()
    if active is None:
        return False, "integration_lease_required"
    if (number, expected_head_sha) != (active["number"], active["head_sha"]):
        return False, "integration_lease_target_changed"
    try:
        _, state = active["store"].read()
        check_claim(state, **active["binding"], paths=active["paths"], now=active["clock"]())
        _integration_pull(
            state,
            number,
            expected_head_sha,
            active["read"],
            active["read_threads"],
            active["clock"](),
        )
        # Network reads above may overlap a lease takeover or snapshot refresh.
        _, latest = active["store"].read()
        check_claim(latest, **active["binding"], paths=active["paths"], now=active["clock"]())
    except _INTEGRATION_STATE_ERRORS as exc:
        return False, f"integration_state_blocked:{exc}"
    return True, "ok"


@contextmanager
def integration_lease(
    number: int,
    head_sha: str,
    *,
    dry_run: bool,
    store=None,
    read=None,
    read_threads=None,
    clock=None,
):
    """Use the shared ledger, with no implicit initialization or dry-run writes."""
    read = github if read is None else read
    read_threads = github_review_threads if read_threads is None else read_threads
    store = GitHubStateStore(read) if store is None else store
    clock = (lambda: datetime.now(UTC)) if clock is None else clock
    revision, state = store.read()
    pull = _integration_pull(state, number, head_sha, read, read_threads, clock())
    paths, scopes = _integration_paths(pull)
    if dry_run:
        yield
        return
    claimed = claim(
        state,
        task_id="main-integration",
        owner="para-integration",
        session=uuid.uuid4().hex,
        token=uuid.uuid4().hex,
        scopes=scopes,
        source_pr=number,
        source_head=head_sha,
        snapshot_id=state["snapshot"]["snapshot_id"],
        now=clock(),
        ttl_seconds=300,
    )
    store.write(revision, claimed)
    lease = claimed["claims"]["main-integration"]
    binding = {
        key: lease[key]
        for key in ("task_id", "owner", "session", "token", "generation", "snapshot_id")
    }
    context_token = _ACTIVE_INTEGRATION_LEASE.set(
        {
            "number": number,
            "head_sha": head_sha,
            "store": store,
            "read": read,
            "read_threads": read_threads,
            "clock": clock,
            "paths": paths,
            "binding": binding,
        }
    )
    try:
        valid, reason = check_integration_lease(number, head_sha)
        if not valid:
            raise CoordinationBlocked(reason)
        yield
    finally:
        _ACTIVE_INTEGRATION_LEASE.reset(context_token)
        revision, current = store.read()
        # Releasing does not authorise a merge or require main to stay unchanged.
        # A refreshed/replaced lease must never be overwritten by this worker.
        released = release(current, **binding, now=clock())
        store.write(revision, released)


def process_integration_queue(
    queue: dict[int, str],
    get_pr: Callable[[int], dict[str, Any]],
    process: Callable[[dict[str, Any]], str],
    *,
    dry_run: bool,
) -> bool:
    """Stop at the first unready entry so successors cannot overtake it."""
    for number, head_sha in queue.items():
        if not dry_run and not integration_window_open():
            print(f"[integration] PR #{number}: {WINDOW_CLOSED}")
            break
        pr = get_pr(number)
        base = pr.get("base") or {}
        if (
            pr.get("number") != number
            or base.get("ref") != "main"
            or str((base.get("repo") or {}).get("full_name", "")).casefold()
            != REPOSITORY.casefold()
            or (pr.get("head") or {}).get("sha") != head_sha
        ):
            print(f"[integration] PR #{number}: target or reviewed head changed; queue paused")
            break
        if pr.get("merged") is True and re.fullmatch(
            r"[0-9a-f]{40}", str(pr.get("merge_commit_sha") or "")
        ):
            continue
        if pr.get("state") != "open":
            print(f"[integration] PR #{number}: closed without a merge receipt; queue paused")
            break
        try:
            with integration_lease(number, head_sha, dry_run=dry_run):
                result = process(pr)
        except _INTEGRATION_STATE_ERRORS as exc:
            print(f"[integration] PR #{number}: BLOCKED: {exc}; queue paused")
            return False
        print(f"[integration] PR #{number}: {result}")
        if result == "post_merge_dispatch_failed":
            return False
        if result not in {"auto_merged", "auto_merged_dry"}:
            break
    return True


def report_yesterday() -> None:
    now = datetime.now(SHANGHAI)
    if not integration_window_open(now):
        return
    approved = integration_queue(os.environ.get(QUEUE_VARIABLE, ""))
    rows = []
    for number in sorted(yesterday_main_pulls(now)):
        pull = github(f"pulls/{number}")
        labels = {row["name"] for row in pull.get("labels", [])}
        rows.append(
            {
                "pr": number,
                "head_sha": pull["head"]["sha"],
                "state": "merged" if pull["merged"] else pull["state"],
                "mergeability": pull["mergeable_state"],
                "draft": pull["draft"],
                "hold": "hold-merge" in labels,
                "ordered_head": approved.get(number) == pull["head"]["sha"],
            }
        )
    summary = [
        "### 昨日目标为 main 的 PR",
        "",
        "| PR | 状态 | GitHub 合入状态 | 草稿 | 暂缓 | 已排定当前提交 |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        summary.append(
            "| #{pr} | {state} | {mergeability} | {draft} | {hold} | {ordered_head} |".format(**row)
        )
    print(json.dumps(rows))
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write("\n".join(summary) + "\n")


def engineering_command(args, *, read=github, read_threads=github_review_threads, store=None):
    """Refresh full facts once; consumers fence the shared view against GitHub."""
    from scripts.ci.para_pr_state import (
        assert_live_snapshot,
        collect_snapshot,
        lifecycle_transition,
    )

    snapshot = (
        collect_snapshot(read, read_threads) if args.action in {"snapshot", "refresh"} else None
    )
    if args.action == "snapshot":
        return snapshot
    if args.action == "check" and not args.path:
        raise CoordinationBlocked("scope validation requires at least one changed path")
    store = store or GitHubStateStore(read)
    now = datetime.now(UTC)
    try:
        revision, state = store.read()
    except StateNotInitialized:
        if args.action != "refresh" or not args.initialize:
            raise
        assert_live_snapshot(snapshot, read, read_threads, now=now)
        revision = store.initialize(snapshot, now=now)
        return {
            "status": "INITIALIZED",
            "revision": revision,
            "snapshot_id": snapshot["snapshot_id"],
        }
    if args.action == "refresh":
        state = refresh_snapshot(state, snapshot, now=now)
    else:
        snapshot = state["snapshot"]
        source_pr = (
            args.source_pr
            if args.action == "claim"
            else state["claims"].get(args.task, {}).get("source_pr")
        )
        assert_live_snapshot(
            snapshot, read, read_threads, numbers=[source_pr] if source_pr else [], now=now
        )
    if args.action == "claim":
        state = claim(
            state,
            task_id=args.task,
            owner=args.owner,
            session=args.session,
            scopes=args.scope,
            source_head=args.source_head,
            source_pr=args.source_pr,
            snapshot_id=snapshot["snapshot_id"],
            token=uuid.uuid4().hex,
            now=now,
            ttl_seconds=args.ttl,
        )
    elif args.action in {"renew", "release", "check", "transition"}:
        credentials = {
            "task_id": args.task,
            "owner": args.owner,
            "session": args.session,
            "token": args.token,
            "generation": args.generation,
            "snapshot_id": snapshot["snapshot_id"],
            "now": now,
        }
        # Only explicit renewal rebinds a still-owned lease; check remains read-only.
        if args.action == "renew":
            state = renew(state, **credentials, ttl_seconds=args.ttl)
        check_claim(state, **credentials, paths=args.path)
        if args.action == "release":
            state = release(state, **credentials)
        elif args.action == "transition":
            number = state["claims"][args.task]["source_pr"]
            if not number:
                raise CoordinationBlocked("PR lifecycle requires a current source PR lease")
            pull = next(row for row in snapshot["pulls"] if row["number"] == number)
            evidence = {
                "snapshot_id": snapshot["snapshot_id"],
                "source_head": pull["head_sha"],
                "reason": args.reason,
                "task_id": args.task,
                "owner": args.owner,
            }
            record = lifecycle_transition(
                state["lifecycle"].get(str(number), {"state": "DISCOVERED"}),
                args.target,
                pull,
                snapshot_id=snapshot["snapshot_id"],
                main_sha=snapshot["main_sha"],
                evidence=evidence,
                verify_receipt=None,
            )
            state = copy.deepcopy(state)
            state["lifecycle"][str(number)] = record
            state["updated_at"] = now.isoformat()
            state["events"].append(
                {
                    "kind": "LIFECYCLE_TRANSITION",
                    "at": now.isoformat(),
                    "task_id": args.task,
                    "pr": number,
                    "state": args.target,
                }
            )
    affected = [state["claims"][args.task]["source_pr"]] if args.action != "refresh" else []
    assert_live_snapshot(snapshot, read, read_threads, numbers=[n for n in affected if n])
    if args.action == "check":
        latest_revision, latest = store.read()
        if latest_revision != revision:
            raise CoordinationBlocked(
                "coordination changed during live validation; reread before acting"
            )
        check_claim(latest, **{**credentials, "now": datetime.now(UTC)}, paths=args.path)
    else:
        revision = store.write(revision, state)
    result = {
        "status": "PASS",
        "action": args.action,
        "revision": revision,
        "snapshot_id": snapshot["snapshot_id"],
        "main_sha": snapshot["main_sha"],
    }
    if args.action != "refresh":
        result["lease"] = state["claims"][args.task]
    if args.action == "transition":
        result["lifecycle"] = record
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Shared engineering facts and fenced ownership")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("snapshot", "refresh", "claim", "renew", "release", "check", "transition"):
        command = commands.add_parser(action)
        command.add_argument("--output", type=Path)
        if action == "refresh":
            command.add_argument("--initialize", action="store_true")
        if action in {"claim", "renew", "release", "check", "transition"}:
            command.add_argument("--task", required=True)
            command.add_argument("--owner", required=True)
            command.add_argument("--session", required=True)
            command.add_argument("--ttl", type=int, default=600)
            command.add_argument("--path", action="append", default=[], required=action == "check")
            if action == "claim":
                command.add_argument("--scope", action="append", required=True)
                command.add_argument("--source-head", required=True)
                command.add_argument("--source-pr", type=int)
            else:
                command.add_argument("--token", required=True)
                command.add_argument("--generation", required=True, type=int)
            if action == "transition":
                # Successful delivery states require an independent receipt producer;
                # a working AI cannot authorize them with command-line JSON.
                command.add_argument(
                    "--target",
                    required=True,
                    choices=(
                        "ANALYZED",
                        "CLAIMED",
                        "IMPLEMENTING",
                        "BLOCKED",
                        "READY_FOR_REVIEW",
                        "REVIEW_FIXING",
                    ),
                )
                command.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        result = engineering_command(args)
        status = 0
    except (CoordinationBlocked, GitHubAPIError, ValueError, OSError, KeyError) as error:
        result, status = {"status": "BLOCKED", "reason": str(error)}, 1
    rendered = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
