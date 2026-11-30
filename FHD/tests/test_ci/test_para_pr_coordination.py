"""Coordination negatives, including concurrent sibling Git ref updates.

The GitHub adapter below is a local fake, not a claim of live GitHub CAS or
production verification. It models immutable Git objects and atomic FF refs.
"""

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
                "base_sha": main,
                "base_ref": "main",
                "github_state": "open",
                "github_merged": False,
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


def credentials(value, **overrides):
    lease = value["claims"]["runtime"]
    result = {key: lease[key] for key in ("task_id", "owner", "session", "token", "generation")}
    result.update(snapshot_id=value["snapshot"]["snapshot_id"], now=NOW)
    result.update(overrides)
    return result


def test_claims_are_immutable_and_disjoint_scopes_can_run_in_parallel():
    before = state()
    first = claimed(before)
    second = claimed(
        first,
        task_id="ui",
        owner="agent-b",
        session="session-b",
        scopes=["FHD/frontend"],
        source_head=MAIN,
        source_pr=None,
        token="d" * 32,
    )
    assert before["claims"] == {}
    assert set(first["claims"]) == {"runtime"}
    assert set(second["claims"]) == {"runtime", "ui"}
    assert second["epoch"] == 2
    assert second["claims"]["ui"]["generation"] > first["claims"]["runtime"]["generation"]


@pytest.mark.parametrize("scopes", [["FHD/app"], ["FHD/app/agent/file.py"], ["FHD/app/agent"]])
def test_parent_child_or_exact_scopes_reject_another_owner(scopes):
    with pytest.raises(coordination.LeaseConflict, match="scope"):
        claimed(claimed(), task_id="other", scopes=scopes, token="d" * 32)


def test_path_prefix_does_not_confuse_sibling_names():
    assert not coordination.scopes_overlap("FHD/app/agent", "FHD/app/agent_tools")
    assert coordination.normalize_scope("./FHD//app/agent/") == "FHD/app/agent"


@pytest.mark.parametrize(
    "path",
    ["", "/FHD/app", ".", "../FHD", "FHD/../app", "FHD/*", "FHD\\app", "C:/data", "FHD/\napp"],
)
def test_invalid_or_ambiguous_scopes_are_rejected(path):
    with pytest.raises(coordination.CoordinationBlocked):
        coordination.normalize_scope(path)


def test_same_task_cannot_be_claimed_twice_even_for_disjoint_scopes():
    with pytest.raises(coordination.LeaseConflict, match="task"):
        claimed(claimed(), scopes=["FHD/frontend"], token="d" * 32)


@pytest.mark.parametrize("ttl", [True, 0, 59, 1801, 60.0])
def test_lease_ttl_is_bounded(ttl):
    with pytest.raises(coordination.CoordinationBlocked, match="TTL"):
        claimed(ttl_seconds=ttl)


@pytest.mark.parametrize("ttl", [60, 1800])
def test_ttl_boundaries(ttl):
    value = claimed(ttl_seconds=ttl)
    expires = datetime.fromisoformat(value["claims"]["runtime"]["expires_at"])
    assert (expires - NOW).total_seconds() == ttl


def test_refresh_preserves_claims_lifecycle_and_history():
    first = claimed()
    first["lifecycle"]["3809"] = {"state": "IMPLEMENTING"}
    old = copy.deepcopy(first)
    updated = coordination.refresh_snapshot(
        first, snapshot(now=NOW + timedelta(seconds=20)), now=NOW + timedelta(seconds=20)
    )
    assert first == old
    assert updated["claims"] == first["claims"]
    assert updated["lifecycle"] == first["lifecycle"]
    assert updated["events"][:-1] == first["events"]
    assert updated["snapshot"]["snapshot_id"] != first["snapshot"]["snapshot_id"]


def test_same_heads_can_renew_against_fresh_snapshot_without_reclaiming():
    value = claimed()
    later = NOW + timedelta(seconds=20)
    updated = coordination.refresh_snapshot(value, snapshot(now=later), now=later)
    with pytest.raises(coordination.CoordinationBlocked, match="renewal"):
        coordination.check_claim(updated, **credentials(updated, now=later))
    renewed = coordination.renew(updated, **credentials(updated, now=later))
    assert renewed["claims"]["runtime"]["generation"] == value["claims"]["runtime"]["generation"]
    coordination.check_claim(
        renewed, **credentials(renewed, now=later), paths=["FHD/app/agent/tool.py"]
    )
    with pytest.raises(coordination.CoordinationBlocked, match="outside"):
        coordination.check_claim(
            renewed, **credentials(renewed, now=later), paths=["FHD/app/agent_tools/tool.py"]
        )


@pytest.mark.parametrize("change", [{"main": "e" * 40}, {"head": "e" * 40}])
def test_main_or_source_change_requires_new_generation_and_fences_old_worker(change):
    original = claimed()
    later = NOW + timedelta(seconds=20)
    updated = coordination.refresh_snapshot(original, snapshot(now=later, **change), now=later)
    old_credentials = credentials(updated, now=later)
    for operation in (coordination.renew, coordination.check_claim, coordination.release):
        with pytest.raises(coordination.CoordinationBlocked, match="main or source"):
            operation(updated, **old_credentials)
    replacement = claimed(updated, source_head=change.get("head", HEAD), token="d" * 32, now=later)
    assert replacement["epoch"] == original["epoch"] + 1
    for operation in (coordination.renew, coordination.check_claim, coordination.release):
        with pytest.raises(coordination.CoordinationBlocked, match="fencing"):
            operation(replacement, **old_credentials)


def test_expired_worker_cannot_renew_release_or_publish_after_takeover():
    original = claimed(ttl_seconds=60)
    later = NOW + timedelta(seconds=60)
    updated = coordination.refresh_snapshot(original, snapshot(now=later), now=later)
    old_credentials = credentials(updated, now=later)
    for operation in (coordination.renew, coordination.check_claim, coordination.release):
        with pytest.raises(coordination.CoordinationBlocked, match="expired"):
            operation(updated, **old_credentials)
    replacement = claimed(updated, owner="agent-b", session="session-b", token="d" * 32, now=later)
    assert replacement["claims"]["runtime"]["generation"] == 2
    for operation in (coordination.renew, coordination.check_claim, coordination.release):
        with pytest.raises(coordination.CoordinationBlocked, match="fencing"):
            operation(replacement, **old_credentials)


def test_owner_session_and_token_are_all_required_for_release():
    value = claimed()
    for changed in (
        {"owner": "agent-b"},
        {"session": "new-session"},
        {"token": "d" * 32},
        {"generation": True},
    ):
        with pytest.raises(coordination.CoordinationBlocked, match="fencing"):
            coordination.release(value, **credentials(value, **changed))
    released = coordination.release(value, **credentials(value))
    assert released["claims"]["runtime"]["status"] == "RELEASED"
    with pytest.raises(coordination.CoordinationBlocked, match="active"):
        coordination.renew(released, **credentials(released))


@pytest.mark.parametrize("delta", [-301, 1])
def test_stale_and_future_snapshot_cannot_authorize_claims(delta):
    stale = coordination.new_state(
        snapshot(now=NOW + timedelta(seconds=delta)), now=NOW + timedelta(seconds=delta)
    )
    with pytest.raises(coordination.CoordinationBlocked, match="stale or from the future"):
        claimed(stale)


def test_incomplete_refresh_is_recorded_but_blocks_all_work():
    original = claimed()
    updated = coordination.refresh_snapshot(original, snapshot(complete=False), now=NOW)
    assert updated["claims"] == original["claims"]
    for operation in (coordination.renew, coordination.check_claim, coordination.release):
        with pytest.raises(coordination.CoordinationBlocked, match="incomplete"):
            operation(updated, **credentials(updated))
    with pytest.raises(coordination.CoordinationBlocked, match="incomplete"):
        claimed(updated, task_id="other", token="d" * 32)


def test_snapshot_digest_repository_and_known_source_cannot_be_forged():
    original = state()
    tampered = copy.deepcopy(original)
    tampered["snapshot"]["main_sha"] = "d" * 40
    with pytest.raises(coordination.CoordinationBlocked, match="digest"):
        claimed(tampered)
    tampered["snapshot"]["snapshot_id"] = coordination.snapshot_digest(tampered["snapshot"])
    tampered["snapshot"]["repository_id"] += 1
    with pytest.raises(coordination.CoordinationBlocked, match="repository"):
        claimed(tampered)
    with pytest.raises(coordination.CoordinationBlocked, match="current main or open PR"):
        claimed(source_head="d" * 40)
    with pytest.raises(coordination.CoordinationBlocked, match="current main or open PR"):
        claimed(source_pr=3810)


def test_non_main_head_requires_explicit_pr_even_when_only_one_matches():
    with pytest.raises(coordination.CoordinationBlocked, match="explicit source PR"):
        claimed(source_pr=None)


def test_same_head_prs_require_explicit_identity_and_keep_it_bound():
    facts = snapshot()
    facts["pulls"].append(
        {
            "number": 3810,
            "head_sha": HEAD,
            "base_sha": MAIN,
            "base_ref": "main",
            "github_state": "open",
            "github_merged": False,
        }
    )
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    initial = coordination.new_state(facts, now=NOW)
    with pytest.raises(coordination.CoordinationBlocked, match="explicit source PR"):
        claimed(initial, source_pr=None)
    for source_pr in (3809, 3810):
        owned = claimed(initial, source_pr=source_pr)
        assert owned["claims"]["runtime"]["source_pr"] == source_pr
        current = copy.deepcopy(facts)
        next(row for row in current["pulls"] if row["number"] == source_pr).update(
            github_state="closed"
        )
        current["snapshot_id"] = coordination.snapshot_digest(current)
        refreshed = coordination.refresh_snapshot(owned, current, now=NOW)
        with pytest.raises(coordination.CoordinationBlocked, match="main or source"):
            coordination.renew(refreshed, **credentials(refreshed))


def test_current_main_can_be_claimed_without_pr_identity():
    owned = claimed(source_head=MAIN, source_pr=None)
    assert owned["claims"]["runtime"]["source_pr"] is None
    lease = coordination.check_claim(owned, **credentials(owned), paths=["FHD/app/agent/tool.py"])
    assert lease["source_head"] == MAIN


def test_missing_state_never_becomes_an_empty_unlocked_state():
    for missing in ({}, {**state(), "claims": None}, {**state(), "epoch": -1}):
        with pytest.raises(coordination.CoordinationBlocked):
            claimed(missing)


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


def test_same_pr_has_one_owner_even_when_the_scopes_are_disjoint():
    first = claimed()
    with pytest.raises(coordination.LeaseConflict, match="source PR"):
        claimed(first, task_id="other", scopes=["FHD/frontend"], token="d" * 32)


@pytest.mark.parametrize("field,value", [("base_sha", "e" * 40), ("base_ref", "another-parent")])
def test_base_drift_requires_a_new_generation_instead_of_silent_renewal(field, value):
    first = claimed()
    facts = snapshot(now=NOW + timedelta(seconds=20))
    facts["pulls"][0][field] = value
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    refreshed = coordination.refresh_snapshot(first, facts, now=NOW + timedelta(seconds=20))
    old = credentials(refreshed, now=NOW + timedelta(seconds=20))
    for operation in (coordination.check_claim, coordination.renew, coordination.release):
        with pytest.raises(coordination.CoordinationBlocked, match="main or source"):
            operation(refreshed, **old)
    next_state = claimed(refreshed, now=NOW + timedelta(seconds=20), token="d" * 32)
    assert next_state["claims"]["runtime"]["source_base"] == {
        "sha": facts["pulls"][0]["base_sha"],
        "ref": facts["pulls"][0]["base_ref"],
    }
    assert next_state["claims"]["runtime"]["generation"] > first["claims"]["runtime"]["generation"]
    with pytest.raises(coordination.CoordinationBlocked, match="fencing"):
        coordination.check_claim(next_state, **old)


def test_missing_source_base_cannot_be_silently_bound():
    facts = snapshot()
    facts["pulls"][0].pop("base_sha")
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    with pytest.raises(coordination.CoordinationBlocked, match="source base"):
        claimed(coordination.new_state(facts, now=NOW))


def test_old_lease_without_a_base_binding_requires_reclaim():
    original = claimed()
    original["claims"]["runtime"].pop("source_base")
    with pytest.raises(coordination.CoordinationBlocked, match="main or source"):
        coordination.renew(original, **credentials(original))
    replacement = claimed(original, token="d" * 32)
    assert replacement["claims"]["runtime"]["generation"] == 2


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


def test_complete_flag_cannot_erase_an_explicit_source_blocker():
    facts = snapshot()
    facts["blockers"] = ["GitHub review query returned 403"]
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    original = coordination.new_state(facts, now=NOW)
    with pytest.raises(coordination.CoordinationBlocked, match="incomplete"):
        claimed(original)


@pytest.mark.parametrize("changed_source", ["closed_pr", "different_main"])
def test_temporary_source_drift_does_not_unlock_a_live_scope(changed_source):
    original = claimed()
    later = NOW + timedelta(seconds=20)
    facts = snapshot(now=later, main="e" * 40 if changed_source == "different_main" else MAIN)
    if changed_source == "closed_pr":
        facts["pulls"][0]["github_state"] = "closed"
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    moved = coordination.refresh_snapshot(original, facts, now=later)
    with pytest.raises(coordination.LeaseConflict, match="scope"):
        claimed(
            moved,
            task_id="other",
            owner="agent-b",
            session="session-b",
            source_pr=None,
            source_head=facts["main_sha"],
            token="d" * 32,
            now=later,
        )
    restored_at = NOW + timedelta(seconds=40)
    restored = coordination.refresh_snapshot(moved, snapshot(now=restored_at), now=restored_at)
    renewed = coordination.renew(restored, **credentials(restored, now=restored_at))
    coordination.check_claim(renewed, **credentials(renewed, now=restored_at))
    assert set(renewed["claims"]) == {"runtime"}
    assert renewed["claims"]["runtime"]["generation"] == original["claims"]["runtime"]["generation"]
