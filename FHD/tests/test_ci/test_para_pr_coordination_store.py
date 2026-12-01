"""Git persistence/CAS negatives; fake adapters are not live production evidence."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from scripts.ci import para_pr_coordination as coordination

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
MAIN = "a" * 40
HEAD = "b" * 40
TOKEN = "c" * 32


def snapshot(*, now=NOW, main=MAIN, head=HEAD, complete=True):
    value = {
        "schema_version": 1,
        "repository": coordination.REPOSITORY,
        "repository_id": coordination.REPOSITORY_ID,
        "main_sha": main,
        "observed_at": now.isoformat(),
        "complete": complete,
        "blockers": [] if complete else ["review inventory unavailable"],
        "pulls": [
            {
                "number": 3809,
                "head_sha": head,
                "head_ref": "feature/runtime",
                "head_repository": coordination.REPOSITORY,
                "head_repository_id": coordination.REPOSITORY_ID,
                "base_ref": "main",
                "base_sha": main,
                "base_repository": coordination.REPOSITORY,
                "base_repository_id": coordination.REPOSITORY_ID,
                "github_state": "open",
                "github_merged": False,
                "files": [{"filename": "FHD/docs/existing-pr.md", "status": "modified"}],
            }
        ],
    }
    value["snapshot_id"] = coordination.snapshot_digest(value)
    return value


def state():
    return coordination.new_state(snapshot(), now=NOW)


def claimed(value=None, **overrides):
    value = state() if value is None else value
    args = {
        "task_id": "runtime",
        "owner": "agent-a",
        "session": "session-a",
        "scopes": ["FHD/app/agent/"],
        "source_head": HEAD,
        "source_pr": 3809,
        "snapshot_id": value.get("snapshot", snapshot())["snapshot_id"],
        "token": TOKEN,
        "now": NOW,
    }
    args.update(overrides)
    return coordination.claim(value, **args)


def credentials(value, *, task_id="runtime", **overrides):
    lease = value["claims"][task_id]
    result = {key: lease[key] for key in ("task_id", "owner", "session", "token", "generation")}
    result.update(snapshot_id=value["snapshot"]["snapshot_id"], now=NOW)
    result.update(overrides)
    return result


class FakeGitHub:
    """Local immutable objects and ref CAS under a real thread lock."""

    def __init__(self):
        self.ref = None
        self.blobs = {}
        self.trees = {}
        self.commits = {}
        self.calls = []
        self.lock = threading.Lock()
        self.patch_barrier = None
        self.create_barrier = None
        self.ref_error = None

    @staticmethod
    def object_sha(kind, raw):
        return hashlib.sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest()

    def _reference(self):
        return {
            "ref": f"refs/heads/{coordination.STATE_BRANCH}",
            "object": {"type": "commit", "sha": self.ref},
        }

    def __call__(self, path, method="GET", body=None):
        if method == "PATCH" and self.patch_barrier:
            self.patch_barrier.wait(timeout=5)
        if path == "git/refs" and method == "POST" and self.create_barrier:
            self.create_barrier.wait(timeout=5)
        with self.lock:
            self.calls.append((path, method, copy.deepcopy(body)))
            if path == "":
                return {"id": coordination.REPOSITORY_ID, "full_name": coordination.REPOSITORY}
            if path == f"git/ref/heads/{coordination.STATE_BRANCH}":
                if self.ref_error:
                    raise coordination.GitHubAPIError("unavailable", self.ref_error)
                if self.ref is None:
                    raise coordination.GitHubAPIError("absent", 404)
                return self._reference()
            if path == "git/blobs" and method == "POST":
                raw = body["content"].encode("utf-8")
                sha = self.object_sha("blob", raw)
                self.blobs[sha] = raw
                return {"sha": sha}
            if path.startswith("git/blobs/"):
                sha = path.rsplit("/", 1)[-1]
                raw = self.blobs[sha]
                return {
                    "sha": sha,
                    "encoding": "base64",
                    "size": len(raw),
                    "content": base64.b64encode(raw).decode(),
                }
            if path == "git/trees" and method == "POST":
                entries = {
                    entry["path"]: entry for entry in self.trees.get(body.get("base_tree"), [])
                }
                entries.update({entry["path"]: entry for entry in body["tree"]})
                rows = sorted(entries.values(), key=lambda entry: entry["path"])
                sha = self.object_sha("tree", json.dumps(rows, sort_keys=True).encode())
                self.trees[sha] = rows
                return {"sha": sha}
            if path.startswith("git/trees/"):
                sha = path.rsplit("/", 1)[-1]
                return {"sha": sha, "truncated": False, "tree": self.trees[sha]}
            if path == "git/commits" and method == "POST":
                sha = self.object_sha("commit", json.dumps(body, sort_keys=True).encode())
                value = {
                    "sha": sha,
                    "tree": {"sha": body["tree"]},
                    "parents": [{"sha": parent} for parent in body["parents"]],
                }
                self.commits[sha] = value
                return value
            if path.startswith("git/commits/"):
                return self.commits[path.rsplit("/", 1)[-1]]
            if path == "git/refs" and method == "POST":
                if self.ref is not None:
                    raise coordination.GitHubAPIError("ref already exists", 422)
                assert body["ref"] == f"refs/heads/{coordination.STATE_BRANCH}"
                self.ref = body["sha"]
                return self._reference()
            if path == f"git/refs/heads/{coordination.STATE_BRANCH}" and method == "PATCH":
                assert body["force"] is False
                parents = [entry["sha"] for entry in self.commits[body["sha"]]["parents"]]
                if self.ref != body["sha"] and self.ref not in parents:
                    raise coordination.GitHubAPIError("not a fast forward", 422)
                self.ref = body["sha"]
                return self._reference()
            raise AssertionError((path, method, body))


def _store_update(store, update):
    revision, value = store.read()
    store.write(revision, update(value))
    return store.read()[1]


def _owned_store(**kwargs):
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    store.initialize(snapshot(), now=NOW)
    value = _store_update(store, lambda value: claimed(value, **kwargs))
    return api, store, value


def _guards_blocked(value, args, match, error=coordination.CoordinationBlocked):
    for operation in (coordination.renew, coordination.check_claim, coordination.release):
        with pytest.raises(error, match=match):
            operation(value, **args)


def _near_capacity_store(value=None):
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    revision = store.initialize(snapshot(), now=NOW)
    value = claimed() if value is None else copy.deepcopy(value)
    value["events"].append({"kind": "HISTORICAL", "at": NOW.isoformat(), "note": ""})
    value["events"][-1]["note"] = "x" * (
        coordination.MAX_STATE_BYTES - 18 - len(coordination._json(value).encode())
    )
    assert len(coordination._json(value).encode()) == 3_999_982
    revision = store.write(revision, value)
    return api, store, revision, value


class GitBackedApi(FakeGitHub):
    """Real local Git object identities and non-forced pushes, with a fixed second."""

    def __init__(self, root):
        super().__init__()
        self.objects, self.remote = root / "objects.git", root / "remote.git"
        for location in (self.objects, self.remote):
            subprocess.run(["git", "init", "--bare", "--quiet", str(location)], check=True)
        self.environment = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.test",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.test",
            "GIT_AUTHOR_DATE": NOW.isoformat(),
            "GIT_COMMITTER_DATE": NOW.isoformat(),
        }

    def git(self, *args, input=None, check=True):
        return subprocess.run(
            ["git", "--git-dir", str(self.objects), *args],
            input=input,
            text=True,
            capture_output=True,
            check=check,
            env=self.environment,
        )

    def __call__(self, path, method="GET", body=None):
        objects = {"git/blobs", "git/trees", "git/commits"}
        is_ref = method == "POST" and path == "git/refs" or method == "PATCH"
        if not (method == "POST" and path in objects or is_ref):
            return super().__call__(path, method, body)
        if method == "PATCH" and self.patch_barrier:
            self.patch_barrier.wait(timeout=5)
        with self.lock:
            self.calls.append((path, method, copy.deepcopy(body)))
            if is_ref:
                if method == "POST" and self.ref is not None:
                    raise coordination.GitHubAPIError("ref exists", 422)
                assert method == "POST" or body["force"] is False
                pushed = self.git(
                    "push",
                    "--quiet",
                    str(self.remote),
                    body["sha"] + ":refs/heads/" + coordination.STATE_BRANCH,
                    check=False,
                )
                if pushed.returncode:
                    raise coordination.GitHubAPIError("non-fast-forward", 422)
                self.ref = body["sha"]
                return self._reference()
            if path == "git/blobs":
                raw = body["content"].encode("utf-8")
                sha = self.git("hash-object", "-w", "--stdin", input=body["content"]).stdout.strip()
                self.blobs[sha] = raw
            elif path == "git/trees":
                entries = {row["path"]: row for row in self.trees.get(body.get("base_tree"), [])}
                entries.update({row["path"]: row for row in body["tree"]})
                rows = sorted(entries.values(), key=lambda row: row["path"])
                listing = "".join(
                    row["mode"] + " " + row["type"] + " " + row["sha"] + "\t" + row["path"] + "\n"
                    for row in rows
                )
                sha = self.git("mktree", input=listing).stdout.strip()
                self.trees[sha] = rows
            else:
                parents = [argument for parent in body["parents"] for argument in ("-p", parent)]
                sha = self.git(
                    "commit-tree", body["tree"], *parents, input=body["message"]
                ).stdout.strip()
                self.commits[sha] = {
                    "sha": sha,
                    "tree": {"sha": body["tree"]},
                    "parents": [{"sha": parent} for parent in body["parents"]],
                }
                return self.commits[sha]
            return {"sha": sha}


def test_store_requires_explicit_initialization_and_round_trips_exact_state():
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    with pytest.raises(coordination.StateNotInitialized):
        store.read()
    assert not any(method != "GET" for _, method, _ in api.calls)
    revision = store.initialize(snapshot(), now=NOW)
    assert store.read() == (revision, state())
    with pytest.raises(coordination.CompareAndSwapConflict):
        store.initialize(snapshot(), now=NOW)
    first = claimed()
    newer = store.write(revision, first)
    assert store.read() == (newer, first)
    assert api.commits[newer]["parents"] == [{"sha": revision}]
    with pytest.raises(coordination.CompareAndSwapConflict):
        store.write(revision, state())
    assert api.ref == newer


@pytest.mark.parametrize("status", [403, 429, 500])
def test_permission_rate_limit_and_server_errors_do_not_initialize_or_erase_state(status):
    api = FakeGitHub()
    api.ref_error = status
    store = coordination.GitHubStateStore(api)
    for operation in (store.read, lambda: store.initialize(snapshot(), now=NOW)):
        with pytest.raises(coordination.GitHubAPIError) as error:
            operation()
        assert error.value.status_code == status
    assert not any(method != "GET" for _, method, _ in api.calls)


def test_real_concurrent_sibling_writes_have_one_winner_and_no_lost_claims():
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    revision = store.initialize(snapshot(), now=NOW)
    one = claimed()
    two = claimed(
        task_id="frontend",
        scopes=["FHD/frontend"],
        token="d" * 32,
        source_head=MAIN,
        source_pr=None,
    )
    api.patch_barrier = threading.Barrier(2)

    def publish(value):
        try:
            return store.write(revision, value)
        except coordination.CompareAndSwapConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, (one, two)))
    assert sum(result is not None for result in results) == 1
    new_revision, winner = store.read()
    assert len(winner["claims"]) == 1
    assert new_revision in results
    assert all(body["force"] is False for _, method, body in api.calls if method == "PATCH")
    api.patch_barrier = None
    if "runtime" in winner["claims"]:
        recomputed = claimed(
            winner,
            task_id="frontend",
            scopes=["FHD/frontend"],
            token="d" * 32,
            source_head=MAIN,
            source_pr=None,
        )
    else:
        recomputed = claimed(winner)
    store.write(new_revision, recomputed)
    assert set(store.read()[1]["claims"]) == {"runtime", "frontend"}


def test_concurrent_first_initialization_never_resets_the_winner():
    api = FakeGitHub()
    api.create_barrier = threading.Barrier(2)
    store = coordination.GitHubStateStore(api)

    def initialize():
        try:
            return store.initialize(snapshot(), now=NOW)
        except coordination.CompareAndSwapConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: initialize(), range(2)))
    assert sum(result is not None for result in results) == 1
    assert store.read()[0] in results


def test_corrupt_or_missing_state_file_is_not_replaced_with_empty_claims():
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    store.initialize(snapshot(), now=NOW)
    tree_sha = api.commits[api.ref]["tree"]["sha"]
    api.trees[tree_sha] = []
    with pytest.raises(coordination.CoordinationBlocked, match="missing"):
        store.read()
    with pytest.raises(coordination.CompareAndSwapConflict):
        store.initialize(snapshot(), now=NOW)


def test_blob_tampering_is_detected_before_state_is_used():
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    store.initialize(snapshot(), now=NOW)
    blob_sha = next(iter(api.blobs))
    api.blobs[blob_sha] = api.blobs[blob_sha].replace(b'"epoch":0', b'"epoch":1')
    with pytest.raises(coordination.CoordinationBlocked, match="content mismatch"):
        store.read()


@pytest.mark.parametrize(
    "change",
    [
        {"github_state": "closed"},
        {"github_merged": True},
        {"head_sha": "e" * 40},
        {"head_ref": "feature/replaced"},
        {"base_ref": "release/other"},
        {"base_sha": "e" * 40},
        {"head_repository": "other/fork"},
        {"base_repository": "other/repository"},
        {"head_repository_id": 123},
        {"base_repository_id": 456},
    ],
)
def test_store_source_identity_aba_never_revives_revoked_lease(change):
    _, store, original = _owned_store(ttl_seconds=60)
    changed_at, reopened_at = (NOW + timedelta(seconds=delta) for delta in (10, 20))
    changed = snapshot(now=changed_at)
    changed["pulls"][0].update(change)
    changed["snapshot_id"] = coordination.snapshot_digest(changed)
    invalidated = _store_update(
        store, lambda value: coordination.refresh_snapshot(value, changed, now=changed_at)
    )
    _guards_blocked(invalidated, credentials(invalidated, now=changed_at), "main or source")

    def replace(value, now):
        return claimed(
            value,
            task_id="replacement",
            owner="agent-b",
            session="session-b",
            scopes=["FHD/app/agent/runtime.py"],
            source_head=MAIN,
            source_pr=None,
            token="d" * 32,
            now=now,
        )

    with pytest.raises(coordination.LeaseConflict, match="scope"):
        _store_update(store, lambda value: replace(value, changed_at))
    reopened = _store_update(
        store,
        lambda value: coordination.refresh_snapshot(
            value, snapshot(now=reopened_at), now=reopened_at
        ),
    )
    old = credentials(original, snapshot_id=reopened["snapshot"]["snapshot_id"], now=reopened_at)
    _guards_blocked(reopened, old, "revoked")
    assert reopened["claims"]["runtime"]["status"] == "REVOKED"
    assert reopened["claims"]["runtime"] == invalidated["claims"]["runtime"]
    assert sum(event["kind"] == "LEASE_REVOKED" for event in reopened["events"]) == 1
    expired_at = NOW + timedelta(seconds=70)
    _store_update(
        store,
        lambda value: coordination.refresh_snapshot(
            value, snapshot(now=expired_at), now=expired_at
        ),
    )
    taken = _store_update(store, lambda value: replace(value, expired_at))
    replacement = credentials(taken, task_id="replacement", now=expired_at)
    renewed = _store_update(store, lambda value: coordination.renew(value, **replacement))
    coordination.check_claim(renewed, **replacement, paths=["FHD/app/agent/runtime.py"])
    coordination.validate_state(renewed)
    with pytest.raises(coordination.LeaseConflict, match="scope"):
        claimed(renewed, token="e" * 32, now=expired_at)


@pytest.mark.parametrize("operation", ["renew", "release", "refresh"])
def test_near_capacity_actions_archive_only_persisted_history_and_remain_usable(operation):
    api, store, parent, original = _near_capacity_store()
    later = NOW + timedelta(seconds=10)
    if operation == "refresh":
        candidate = coordination.refresh_snapshot(original, snapshot(now=later), now=later)
    else:
        candidate = getattr(coordination, operation)(original, **credentials(original, now=later))
    before = copy.deepcopy(candidate)
    assert len(coordination._json(candidate).encode()) > coordination.MAX_STATE_BYTES
    revision = store.write(parent, candidate)
    assert candidate == before
    actual_revision, persisted = store.read()
    assert actual_revision == revision != parent
    assert api.commits[revision]["parents"] == [{"sha": parent}]
    for field in ("claims", "lifecycle", "snapshot", "epoch", "updated_at", "created_at"):
        assert persisted[field] == candidate[field]
    assert persisted["events"] == candidate["events"][len(original["events"]) :]
    assert persisted["audit_archive"] == {
        "revision": parent,
        "event_count": len(original["events"]),
    }
    parent_tree = api.trees[api.commits[parent]["tree"]["sha"]]
    assert json.loads(api.blobs[parent_tree[0]["sha"]]) == original
    assert len(coordination._json(persisted).encode()) + 1 <= coordination.MAX_STATE_BYTES
    coordination.validate_state(persisted)


def test_capacity_archival_preserves_revocation_fences_and_all_new_events():
    initial = coordination.refresh_snapshot(claimed(), snapshot(head="e" * 40), now=NOW)
    initial = coordination.refresh_snapshot(initial, snapshot(), now=NOW)
    api, store, parent, original = _near_capacity_store(initial)
    candidate = coordination.refresh_snapshot(original, snapshot(), now=NOW)
    revision = store.write(parent, candidate)
    actual_revision, persisted = store.read()
    assert actual_revision == revision
    fences = [event for event in original["events"] if event["kind"] == "LEASE_REVOKED"]
    assert persisted["events"] == fences + candidate["events"][len(original["events"]) :]
    assert persisted["claims"] == candidate["claims"]
    assert persisted["audit_archive"]["event_count"] == len(original["events"]) - len(fences)
    persisted["claims"]["runtime"] = claimed()["claims"]["runtime"]
    with pytest.raises(coordination.CoordinationBlocked, match="revoked"):
        coordination.validate_state(persisted)
    assert api.ref == revision


@pytest.mark.parametrize("damage", ["prefix", "active_facts", "parent_read"])
def test_unsafe_capacity_archival_never_mutates_a_ref(damage):
    api, store, parent, original = _near_capacity_store()
    candidate = coordination.renew(original, **credentials(original))
    if damage == "prefix":
        candidate["events"][0]["kind"] = "REPLACED_HISTORY"
    elif damage == "active_facts":
        candidate["lifecycle"]["3809"] = {"required_evidence": "x" * coordination.MAX_STATE_BYTES}
    else:

        def unavailable(path, method="GET", body=None):
            if path.startswith("git/blobs/"):
                raise coordination.GitHubAPIError("archive parent cannot be read", 503)
            return api(path, method=method, body=body)

        store.api = unavailable
    calls = len(api.calls)
    with pytest.raises((coordination.CoordinationBlocked, coordination.GitHubAPIError)):
        store.write(parent, candidate)
    assert api.ref == parent
    assert all(method == "GET" for _, method, _ in api.calls[calls:])


def test_capacity_archive_counts_accumulate_through_verified_git_parents():
    api, store, parent, original = _near_capacity_store()
    store.write(parent, coordination.renew(original, **credentials(original)))
    revision, value = store.read()
    previous_count = value["audit_archive"]["event_count"]
    value["events"].append({"kind": "HISTORICAL", "at": NOW.isoformat(), "note": ""})
    value["events"][-1]["note"] = "x" * (
        coordination.MAX_STATE_BYTES - 18 - len(coordination._json(value).encode())
    )
    parent = store.write(revision, value)
    candidate = coordination.renew(value, **credentials(value))
    revision = store.write(parent, candidate)
    _, persisted = store.read()
    assert persisted["audit_archive"] == {
        "revision": parent,
        "event_count": previous_count + len(value["events"]),
    }
    assert api.commits[revision]["parents"] == [{"sha": parent}]


def test_capacity_archive_rejects_a_changed_parent_before_its_own_writes():
    api, store, parent, original = _near_capacity_store()
    candidate = coordination.renew(original, **credentials(original))
    own_calls, sibling_revisions = [], []
    ref_reads = 0

    def concurrent(path, method="GET", body=None):
        nonlocal ref_reads
        own_calls.append((path, method))
        if path == f"git/ref/heads/{coordination.STATE_BRANCH}":
            ref_reads += 1
            if ref_reads == 2:
                sibling = coordination.GitHubStateStore(api)
                sibling_revisions.append(
                    sibling.write(parent, coordination.release(original, **credentials(original)))
                )
        return api(path, method=method, body=body)

    store.api = concurrent
    with pytest.raises(coordination.CompareAndSwapConflict, match="changed during read"):
        store.write(parent, candidate)
    assert api.ref == sibling_revisions[0]
    assert all(method == "GET" for _, method in own_calls)


def test_concurrent_capacity_archives_still_have_one_cas_winner():
    api, store, parent, original = _near_capacity_store()
    candidates = [
        operation(original, **credentials(original))
        for operation in (coordination.renew, coordination.release)
    ]
    api.patch_barrier = threading.Barrier(2)

    def publish(value):
        try:
            return store.write(parent, value)
        except coordination.CompareAndSwapConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, candidates))
    assert sum(result is not None for result in results) == 1
    revision, persisted = store.read()
    assert revision in results
    assert persisted["audit_archive"]["revision"] == parent
    assert persisted["claims"] in [value["claims"] for value in candidates]
    assert all(body["force"] is False for _, method, body in api.calls if method == "PATCH")


@pytest.mark.parametrize(
    "damage", ["fence", "owner", "claims", "created", "snapshot", "archive", "epoch"]
)
def test_small_state_writes_cannot_erase_persisted_evidence_or_regress_ownership(damage):
    api, store, original = _owned_store()
    if damage == "fence":
        _store_update(
            store,
            lambda value: coordination.refresh_snapshot(value, snapshot(head="e" * 40), now=NOW),
        )
        _store_update(
            store, lambda value: coordination.refresh_snapshot(value, snapshot(), now=NOW)
        )
    elif damage == "epoch":
        advanced = copy.deepcopy(original)
        advanced["epoch"] = 10
        advanced["events"].append({"kind": "EPOCH_RESERVED", "at": NOW.isoformat(), "epoch": 10})
        _store_update(store, lambda _: advanced)
    parent, forged = store.read()
    if damage == "fence":
        forged["events"] = [event for event in forged["events"] if event["kind"] != "LEASE_REVOKED"]
        forged["claims"] = original["claims"]
    elif damage == "owner":
        forged["claims"]["runtime"]["owner"] = "agent-b"
    elif damage == "claims":
        forged["claims"] = {}
    elif damage == "created":
        forged["created_at"] = (NOW - timedelta(seconds=1)).isoformat()
    elif damage == "snapshot":
        forged["snapshot"] = snapshot(now=NOW - timedelta(seconds=1))
    elif damage == "archive":
        forged["audit_archive"] = {"revision": parent, "event_count": 1}
    else:
        forged["epoch"] = 1
    calls = len(api.calls)
    with pytest.raises(coordination.CoordinationBlocked):
        store.write(parent, forged)
    assert api.ref == parent
    assert all(method == "GET" for _, method, _ in api.calls[calls:])


@pytest.mark.parametrize(
    "corruption",
    [
        "epoch",
        "events",
        "claims",
        "owner",
        "lifecycle",
        "lifecycle_history",
        "time",
    ],
)
def test_a_fresh_ref_does_not_authorize_regressing_history_or_fences(corruption):
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    initial = store.initialize(snapshot(), now=NOW)
    owned = claimed()
    owned["lifecycle"]["3809"] = {"state": "IMPLEMENTING", "events": [{"to": "IMPLEMENTING"}]}
    revision = store.write(initial, owned)
    proposal = coordination.renew(owned, **credentials(owned))
    if corruption == "epoch":
        proposal["epoch"] = 0
    elif corruption == "events":
        proposal["events"][0]["kind"] = "REPLACED"
    elif corruption == "claims":
        proposal["claims"].clear()
    elif corruption == "owner":
        proposal["claims"]["runtime"]["owner"] = "another-owner"
    elif corruption == "lifecycle":
        proposal["lifecycle"].clear()
    elif corruption == "lifecycle_history":
        proposal["lifecycle"]["3809"]["events"] = [{"to": "CLOSED"}]
    else:
        proposal["updated_at"] = (NOW - timedelta(seconds=1)).isoformat()
    writes_before = sum(method != "GET" for _, method, _ in api.calls)
    with pytest.raises(coordination.CoordinationBlocked):
        store.write(revision, proposal)
    assert api.ref == revision
    assert sum(method != "GET" for _, method, _ in api.calls) == writes_before


def test_store_rechecks_ref_after_reading_immutable_objects():
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    initial = store.initialize(snapshot(), now=NOW)
    current = store.write(initial, claimed())

    def moving(path, method="GET", body=None):
        result = api(path, method, body)
        if path.startswith("git/blobs/"):
            api.ref = initial
        return result

    with pytest.raises(coordination.CompareAndSwapConflict, match="changed during read"):
        coordination.GitHubStateStore(moving).read()
    assert current != api.ref


def test_a_successful_api_write_is_not_success_without_exact_readback():
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    initial = store.initialize(snapshot(), now=NOW)

    def moving(path, method="GET", body=None):
        result = api(path, method, body)
        if method == "PATCH":
            api.ref = initial
        return result

    with pytest.raises(coordination.CompareAndSwapConflict, match="exact readback"):
        coordination.GitHubStateStore(moving).write(initial, claimed())


def test_same_payload_in_the_same_second_has_only_one_real_git_cas_winner(tmp_path):
    api = GitBackedApi(tmp_path)
    store = coordination.GitHubStateStore(api)
    revision = store.initialize(snapshot(), now=NOW)
    tree = api.commits[revision]["tree"]["sha"]
    command = ("commit-tree", tree, "-p", revision)
    # Git accepts repeated no-op pushes; merely sharing a parent is not enough.
    same = api.git(*command, input="old fixed proposal message").stdout.strip()
    assert api.git(*command, input="old fixed proposal message").stdout.strip() == same
    for _ in range(2):
        assert (
            api.git("push", "--quiet", str(api.remote), same + ":refs/heads/control").returncode
            == 0
        )
    value = claimed()
    api.patch_barrier = threading.Barrier(2)

    def publish(_):
        try:
            return store.write(revision, value)
        except coordination.CompareAndSwapConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, range(2)))
    assert sum(result is not None for result in results) == 1
    assert store.read() == (next(result for result in results if result is not None), value)
    proposals = [body["sha"] for _, method, body in api.calls if method == "PATCH"]
    assert len(set(proposals)) == 2


@pytest.mark.parametrize("initialize", [False, True])
@pytest.mark.parametrize("decision", ["allow", "block", "unknown"])
def test_final_authorization_runs_after_objects_but_before_any_ref_change(initialize, decision):
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    parent = None if initialize else store.initialize(snapshot(), now=NOW)
    callbacks = []

    def authorize():
        assert api.calls[-1][0:2] == ("git/commits", "POST")
        assert api.ref == parent
        callbacks.append("called")
        if decision == "block":
            raise coordination.CoordinationBlocked("final source changed")
        return False if decision == "unknown" else None

    def act():
        return (
            store.initialize(snapshot(), now=NOW, authorize=authorize)
            if initialize
            else store.write(parent, claimed(), authorize=authorize)
        )

    if decision == "allow":
        revision = act()
        assert store.read()[0] == revision == api.ref
    else:
        with pytest.raises(coordination.CoordinationBlocked):
            act()
        assert api.ref == parent
    assert callbacks == ["called"]


def test_late_expiry_checks_the_persisted_lease_not_the_unwritten_renewal():
    api, store, original = _owned_store(ttl_seconds=60)
    parent = api.ref
    candidate = coordination.renew(
        original, **credentials(original, now=NOW + timedelta(seconds=40))
    )

    def authorize():
        assert api.calls[-1][0:2] == ("git/commits", "POST")
        coordination.check_claim(original, **credentials(original, now=NOW + timedelta(seconds=61)))

    with pytest.raises(coordination.CoordinationBlocked, match="expired"):
        store.write(parent, candidate, authorize=authorize)
    assert api.ref == parent


@pytest.mark.parametrize("changed", ["owner", "same_generation", "legacy_base"])
def test_store_cannot_bypass_legacy_owner_migration(changed):
    api = FakeGitHub()
    store = coordination.GitHubStateStore(api)
    initial = store.initialize(snapshot(), now=NOW)
    legacy = claimed()
    legacy["claims"]["runtime"].pop("source_identity")
    legacy["claims"]["runtime"]["source_base"] = {"sha": MAIN, "ref": "main"}
    parent = store.write(initial, legacy)
    migrated = claimed(legacy, token="d" * 32)
    if changed == "owner":
        migrated["claims"]["runtime"]["owner"] = "agent-b"
    elif changed == "same_generation":
        migrated["claims"]["runtime"]["generation"] = 1
    else:
        migrated = copy.deepcopy(legacy)
        migrated["claims"]["runtime"]["source_base"]["sha"] = "e" * 40
        migrated["events"].append({"kind": "MIGRATION", "at": NOW.isoformat()})
    calls = len(api.calls)
    with pytest.raises(coordination.CoordinationBlocked):
        store.write(parent, migrated)
    assert api.ref == parent
    assert all(method == "GET" for _, method, _ in api.calls[calls:])
