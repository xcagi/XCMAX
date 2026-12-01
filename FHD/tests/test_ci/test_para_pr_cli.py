import copy
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.ci import para_pr_coordination as coordination
from scripts.ci import para_pr_integration as integration
from scripts.ci import para_pr_state as engineering_state
from tests.test_ci.test_para_pr_integration import MAIN, NOW, SHA, LeaseFacts, MemoryStateStore
from tests.test_ci.test_para_pr_integration import git_scope_repo as git_scope_repo


def _claimed_cli():
    facts = LeaseFacts()
    store = MemoryStateStore(facts.snapshot(), ready=False)
    store.state = coordination.claim(
        store.state,
        task_id="work",
        owner="owner",
        session="session",
        token="e" * 32,
        scopes=["FHD/app"],
        source_head=SHA,
        source_pr=2,
        snapshot_id=store.state["snapshot"]["snapshot_id"],
        now=NOW,
        ttl_seconds=60,
    )
    args = SimpleNamespace(
        action="renew",
        task="work",
        owner="owner",
        session="session",
        token="e" * 32,
        generation=1,
        ttl=60,
        path=["FHD/app/runtime.py"],
    )
    return facts, store, args


@pytest.mark.parametrize("elapsed", [2, 61])
def test_refreshed_snapshot_renewal_uses_original_lease_authority(elapsed):
    facts, store, args = _claimed_cli()
    snapshot = engineering_state.collect_snapshot(
        facts.read, facts.read_threads, now=NOW + timedelta(seconds=1)
    )
    old_snapshot = store.state["claims"]["work"]["snapshot_id"]
    store.state = coordination.refresh_snapshot(
        store.state, snapshot, now=NOW + timedelta(seconds=1)
    )
    assert old_snapshot != snapshot["snapshot_id"]
    call = lambda: integration.engineering_command(
        args,
        store=store,
        read=facts.read,
        read_threads=facts.read_threads,
        clock=lambda: NOW + timedelta(seconds=elapsed),
    )
    if elapsed < 60:
        result = call()
        assert result["status"] == "PASS"
        assert store.state["claims"]["work"]["snapshot_id"] == snapshot["snapshot_id"]
        assert len(store.writes) == 1
    else:
        with pytest.raises(coordination.CoordinationBlocked, match="expired"):
            call()
        assert not store.writes


@pytest.mark.parametrize("changed", ["head", "main", "hold"])
def test_second_git_scan_cannot_hide_changed_github_facts(monkeypatch, changed):
    facts, store, args = _claimed_cli()
    args.action = "check"
    scans = []

    def scan(*_):
        scans.append(True)
        if len(scans) == 2:
            if changed == "head":
                facts.pull["head"]["sha"] = "f" * 40
            elif changed == "main":
                facts.branch["commit"]["sha"] = "f" * 40
            else:
                facts.pull["labels"] = [{"name": "hold-merge"}]
        return ["FHD/app/runtime.py"]

    monkeypatch.setattr(integration, "changed_worktree_paths", scan)
    with pytest.raises(engineering_state.SnapshotBlocked, match="changed"):
        integration.engineering_command(
            args,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: NOW,
        )
    assert len(scans) == 2 and not store.writes


def test_write_boundary_rejects_expired_original_renewal(monkeypatch):
    facts, store, args = _claimed_cli()
    clock = [NOW + timedelta(seconds=1)]
    write = store.write

    def slow_objects(*args, **kwargs):
        clock[0] = NOW + timedelta(seconds=61)
        return write(*args, **kwargs)

    monkeypatch.setattr(store, "write", slow_objects)
    with pytest.raises(coordination.CoordinationBlocked, match="expired"):
        integration.engineering_command(
            args,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: clock[0],
        )
    assert not store.writes


@pytest.mark.parametrize("elapsed", [0.25, 0.8])
def test_same_second_server_date_cannot_rewind_elapsed_time(monkeypatch, elapsed):
    monkeypatch.setattr(integration._API_CLOCK, "evidence", (NOW, 100), raising=False)
    monkeypatch.setattr(integration.time, "monotonic", lambda: 100 + elapsed)
    monkeypatch.setattr(
        integration.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stderr="",
            stdout="HTTP/2.0 200 OK\nDate: Mon, 30 Nov 2026 18:00:00 GMT\n\n{}",
        ),
    )
    before = integration.github_now()
    integration.github("")
    assert integration.github_now() == before == NOW + timedelta(seconds=elapsed)


def test_response_interval_can_explain_older_server_date(monkeypatch):
    monkeypatch.setattr(integration._API_CLOCK, "evidence", (NOW, 100), raising=False)
    ticks = iter([100, 102, 102])
    monkeypatch.setattr(integration.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(
        integration.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stderr="",
            stdout="HTTP/2.0 200 OK\nDate: Mon, 30 Nov 2026 18:00:00 GMT\n\n{}",
        ),
    )
    integration.github("")
    assert integration._API_CLOCK.evidence == (NOW + timedelta(seconds=2), 102)
    assert integration.github_now() == NOW + timedelta(seconds=2)


def test_unexplained_older_server_date_cannot_refresh_clock_anchor(monkeypatch):
    original = (NOW, 100)
    monkeypatch.setattr(integration._API_CLOCK, "evidence", original, raising=False)
    ticks = iter([101.9, 102])
    monkeypatch.setattr(integration.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(
        integration.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stderr="",
            stdout="HTTP/2.0 200 OK\nDate: Mon, 30 Nov 2026 18:00:00 GMT\n\n{}",
        ),
    )
    with pytest.raises(coordination.CoordinationBlocked, match="backwards"):
        integration.github("")
    assert integration._API_CLOCK.evidence == original


@pytest.mark.parametrize("action", ["renew", "release", "transition"])
@pytest.mark.parametrize("slow_read_number", [1, 2])
def test_slow_state_read_cannot_authorize_expired_mutations(monkeypatch, action, slow_read_number):
    facts = LeaseFacts()
    store = MemoryStateStore(facts.snapshot(), ready=False)
    store.state = coordination.claim(
        store.state,
        task_id="work",
        owner="owner",
        session="session",
        token="e" * 32,
        scopes=["FHD/app"],
        source_head=SHA,
        source_pr=2,
        snapshot_id=store.state["snapshot"]["snapshot_id"],
        now=NOW,
        ttl_seconds=60,
    )
    clock = [NOW + timedelta(seconds=59)]

    class CurrentTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0] if tz is None else clock[0].astimezone(tz)

    original_read = store.read
    reads = [0]

    def slow_read():
        value = original_read()
        reads[0] += 1
        if reads[0] == slow_read_number:
            clock[0] = NOW + timedelta(seconds=61)
        return value

    monkeypatch.setattr(store, "read", slow_read)
    monkeypatch.setattr(integration, "datetime", CurrentTime)
    monkeypatch.setattr(engineering_state, "datetime", CurrentTime)
    args = SimpleNamespace(
        action=action,
        task="work",
        owner="owner",
        session="session",
        token="e" * 32,
        generation=1,
        ttl=60,
        path=["FHD/app/runtime.py"],
        target="ANALYZED",
        reason="review",
    )
    with pytest.raises(coordination.CoordinationBlocked, match="expired"):
        integration.engineering_command(
            args,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: clock[0],
        )
    assert not store.writes


@pytest.mark.parametrize("kind", ["committed", "staged", "unstaged", "untracked", "rename"])
def test_scope_reads_actual_git_changes_and_rename_source(git_scope_repo, kind):
    root, base, git = git_scope_repo
    if kind == "rename":
        git("mv", "allowed.py", "renamed.py")
        expected = {"allowed.py", "renamed.py"}
    elif kind == "untracked":
        (root / "untracked.py").write_text("new\n")
        expected = {"untracked.py"}
    else:
        (root / "outside.py").write_text("changed\n")
        if kind in {"committed", "staged"}:
            git("add", "outside.py")
        if kind == "committed":
            git("commit", "-m", "change outside declared scope")
        if kind == "staged":
            (root / "outside.py").write_text("original\n")
        expected = {"outside.py"}
    assert set(integration.changed_worktree_paths(root, base)) == expected


def test_authenticated_date_is_used_instead_of_runner_wall_clock(monkeypatch):
    monkeypatch.setattr(integration._API_CLOCK, "evidence", None, raising=False)
    monkeypatch.setattr(integration.time, "monotonic", lambda: 100)
    run = MagicMock(
        return_value=SimpleNamespace(
            returncode=0,
            stderr="",
            stdout='HTTP/2.0 200 OK\nDate: Mon, 30 Nov 2026 18:00:00 GMT\n\n{"ok":true}',
        )
    )
    monkeypatch.setattr(integration.subprocess, "run", run)
    assert integration.github("") == {"ok": True}
    assert integration.github_now() == NOW
    assert "--include" in run.call_args.args[0] and run.call_args.kwargs["timeout"] == 35
    monkeypatch.setattr(integration.time, "monotonic", lambda: 100.25)
    assert integration.github_now() == NOW + timedelta(seconds=0.25)
    monkeypatch.setattr(integration.time, "monotonic", lambda: 161)
    with pytest.raises(coordination.CoordinationBlocked, match="fresh GitHub Date"):
        integration.github_now()


@pytest.mark.parametrize(
    "date",
    [
        "",
        "Date: yesterday",
        "Date: Mon, 30 Nov 2026 18:00:00 GMT\nDate: Mon, 30 Nov 2026 18:00:00 GMT",
    ],
)
def test_missing_malformed_duplicate_server_date_blocks(monkeypatch, date):
    monkeypatch.setattr(
        integration.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stderr="",
            stdout=f"HTTP/2.0 200 OK\n{date}\n\n{{}}",
        ),
    )
    with pytest.raises(coordination.CoordinationBlocked, match="Date"):
        integration.github("")


def _thread_transport(monkeypatch, *, count=101, mutate=None):
    identity = {"number": 2, "head": {"sha": SHA}}
    monkeypatch.setattr(integration, "github", lambda _: copy.deepcopy(identity))
    calls = []

    def query(endpoint, method, body):
        assert endpoint == "graphql" and method == "POST"
        cursor = body["variables"]["cursor"]
        start = int(cursor or 0)
        nodes = [
            {"id": str(index), "isResolved": True, "isOutdated": False}
            for index in range(start, min(start + 100, count))
        ]
        page = {
            "totalCount": count,
            "nodes": nodes,
            "pageInfo": {
                "hasNextPage": start + 100 < count,
                "endCursor": str(start + len(nodes)),
            },
        }
        result = {
            "data": {
                "repository": {
                    "databaseId": coordination.REPOSITORY_ID,
                    "pullRequest": {"number": 2, "headRefOid": SHA, "reviewThreads": page},
                }
            }
        }
        calls.append(cursor)
        if mutate:
            mutate(result, len(calls))
        return result

    monkeypatch.setattr(integration, "_api", query)
    return calls


def test_graphql_double_scan_preserves_all_101_review_threads(monkeypatch):
    calls = _thread_transport(monkeypatch)
    rows = integration.github_review_threads(2)
    assert len(rows) == 101 and rows[-1]["id"] == "100"
    assert calls == [None, "100", None, "100"]


@pytest.mark.parametrize("invalid", ["head", "number", "count", "bool", "duplicate", "drift"])
def test_graphql_identity_pagination_and_second_scan_fail_closed(monkeypatch, invalid):
    def mutate(result, call):
        pull = result["data"]["repository"]["pullRequest"]
        threads = pull["reviewThreads"]
        if invalid == "head":
            pull["headRefOid"] = "f" * 40
        elif invalid == "number":
            pull["number"] = 3
        elif invalid == "count":
            threads["totalCount"] += 1
        elif invalid == "bool":
            threads["pageInfo"]["hasNextPage"] = 0
        elif invalid == "duplicate":
            threads["nodes"][1]["id"] = threads["nodes"][0]["id"]
        elif call == 2:
            threads["nodes"][0]["isResolved"] = False

    _thread_transport(monkeypatch, count=2, mutate=mutate)
    with pytest.raises(ValueError):
        integration.github_review_threads(2)


@pytest.mark.parametrize("delay_after_write", [False, True])
def test_claim_never_returns_pass_after_network_work_exhausts_lease(monkeypatch, delay_after_write):
    facts = LeaseFacts()
    store = MemoryStateStore(facts.snapshot(), ready=False)
    clock = [NOW]
    original = store.write if delay_after_write else integration.claim

    def delayed(*args, **kwargs):
        value = original(*args, **kwargs)
        clock[0] += timedelta(seconds=61)
        return value

    if delay_after_write:
        monkeypatch.setattr(store, "write", delayed)
    else:
        monkeypatch.setattr(integration, "claim", delayed)
    args = SimpleNamespace(
        action="claim",
        task="slow-claim",
        owner="worker",
        session="slow-session",
        scope=["FHD"],
        path=["FHD/app/runtime.py"],
        source_head=SHA,
        source_pr=2,
        ttl=60,
    )
    with pytest.raises(coordination.CoordinationBlocked, match="expired"):
        integration.engineering_command(
            args,
            read=facts.read,
            read_threads=facts.read_threads,
            store=store,
            clock=lambda: clock[0],
        )
    assert len(store.writes) == int(delay_after_write)
