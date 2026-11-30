"""Source identity, exclusive ownership and permanent lease-fencing negatives."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

import pytest

from scripts.ci import para_pr_coordination as coordination
from tests.test_ci.test_para_pr_coordination_store import (
    HEAD,
    MAIN,
    NOW,
    TOKEN,
    FakeGitHub,
    _guards_blocked,
    _owned_store,
    _store_update,
    claimed,
    credentials,
    snapshot,
    state,
)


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
    _guards_blocked(updated, old_credentials, "main or source")
    replacement = claimed(updated, source_head=change.get("head", HEAD), token="d" * 32, now=later)
    assert replacement["epoch"] == original["epoch"] + 1
    _guards_blocked(replacement, old_credentials, "fencing")


def test_expired_worker_cannot_renew_release_or_publish_after_takeover():
    original = claimed(ttl_seconds=60)
    later = NOW + timedelta(seconds=60)
    updated = coordination.refresh_snapshot(original, snapshot(now=later), now=later)
    old_credentials = credentials(updated, now=later)
    _guards_blocked(updated, old_credentials, "expired")
    replacement = claimed(updated, owner="agent-b", session="session-b", token="d" * 32, now=later)
    assert replacement["claims"]["runtime"]["generation"] == 2
    _guards_blocked(replacement, old_credentials, "fencing")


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
    _guards_blocked(updated, credentials(updated), "incomplete")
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
    facts["pulls"].append({**facts["pulls"][0], "number": 3810})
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


@pytest.mark.parametrize("change", ["main", "missing"])
def test_main_or_missing_source_round_trip_stays_revoked(change):
    original = claimed()
    changed_at = NOW + timedelta(seconds=10)
    changed = snapshot(now=changed_at, main="e" * 40 if change == "main" else MAIN)
    if change == "missing":
        changed["pulls"] = []
    changed["snapshot_id"] = coordination.snapshot_digest(changed)
    invalidated = coordination.refresh_snapshot(original, changed, now=changed_at)
    restored_at = NOW + timedelta(seconds=20)
    restored = coordination.refresh_snapshot(
        invalidated, snapshot(now=restored_at), now=restored_at
    )
    _guards_blocked(restored, credentials(restored, now=restored_at), "revoked")
    reclaimed = claimed(restored, token="d" * 32, now=restored_at)
    assert reclaimed["claims"]["runtime"]["generation"] == 2
    coordination.check_claim(reclaimed, **credentials(reclaimed, now=restored_at))


def test_state_validation_and_all_lease_guards_reject_overlapping_active_owners():
    value = claimed()
    value["epoch"] = 2
    value["claims"]["other"] = {
        **copy.deepcopy(value["claims"]["runtime"]),
        "task_id": "other",
        "owner": "agent-b",
        "session": "session-b",
        "token": "d" * 32,
        "generation": 2,
        "scopes": ["FHD/app/agent/runtime.py"],
    }
    with pytest.raises(coordination.LeaseConflict, match="scope"):
        coordination.validate_state(value)
    for task_id in ("runtime", "other"):
        _guards_blocked(
            value, credentials(value, task_id=task_id), "scope", coordination.LeaseConflict
        )


def test_revocation_history_rejects_manually_resurrected_generation():
    original = claimed()
    changed = snapshot(head="e" * 40)
    invalidated = coordination.refresh_snapshot(original, changed, now=NOW)
    restored = coordination.refresh_snapshot(invalidated, snapshot(), now=NOW)
    restored["claims"]["runtime"] = copy.deepcopy(original["claims"]["runtime"])
    with pytest.raises(coordination.CoordinationBlocked, match="revoked"):
        coordination.validate_state(restored)


@pytest.mark.parametrize("seconds", [60, 70, 300])
def test_expired_owner_and_new_owner_share_a_fresh_snapshot_without_false_overlap(seconds):
    _, store, _ = _owned_store(ttl_seconds=60)
    later = NOW + timedelta(seconds=seconds)
    replacement = _store_update(
        store,
        lambda value: claimed(
            value,
            task_id="other",
            owner="agent-b",
            session="session-b",
            scopes=["FHD/app/agent/runtime.py"],
            token="d" * 32,
            now=later,
        ),
    )
    coordination.validate_state(replacement)
    assert replacement["claims"]["runtime"]["status"] == "REVOKED"
    _guards_blocked(replacement, credentials(replacement, now=later), "expired")
    owner = credentials(replacement, task_id="other", now=later)
    coordination.check_claim(replacement, **owner)
    renewed = coordination.renew(replacement, **owner)
    coordination.check_claim(renewed, **owner)


def test_partial_source_loss_cannot_revoke_lease_or_authorize_takeover():
    api, store, original = _owned_store()
    later = NOW + timedelta(seconds=10)
    partial = snapshot(now=later, complete=False)
    partial["pulls"] = []
    partial["snapshot_id"] = coordination.snapshot_digest(partial)
    observed = _store_update(
        store, lambda value: coordination.refresh_snapshot(value, partial, now=later)
    )
    assert observed["claims"] == original["claims"]
    with pytest.raises(coordination.CoordinationBlocked, match="incomplete"):
        claimed(observed, task_id="other", token="d" * 32, now=later)
    recovered = _store_update(
        store, lambda value: coordination.refresh_snapshot(value, snapshot(now=later), now=later)
    )
    with pytest.raises(coordination.LeaseConflict):
        claimed(recovered, task_id="other", token="d" * 32, now=later)
    recovered = coordination.renew(recovered, **credentials(recovered, now=later))
    coordination.check_claim(recovered, **credentials(recovered, now=later))
    revision = api.ref
    calls = len(api.calls)
    api.ref_error = 503
    with pytest.raises(coordination.GitHubAPIError):
        _store_update(store, lambda value: claimed(value, task_id="other", token="d" * 32))
    assert api.ref == revision
    assert all(method == "GET" for _, method, _ in api.calls[calls:])


def test_partial_refresh_does_not_release_even_an_expired_owner():
    original = claimed(ttl_seconds=60)
    later = NOW + timedelta(seconds=70)
    partial = coordination.refresh_snapshot(
        original, snapshot(now=later, complete=False), now=later
    )
    assert partial["claims"] == original["claims"]
    with pytest.raises(coordination.CoordinationBlocked, match="incomplete"):
        claimed(partial, task_id="other", token="d" * 32, now=later)


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("renamed", [False, True])
def test_open_pr_scope_is_not_unowned_when_ledger_has_no_claims(draft, renamed):
    facts = snapshot()
    row = facts["pulls"][0]
    row["draft"] = draft
    row["files"] = [{"filename": "FHD/app/agent/runtime.py", "status": "modified"}]
    if renamed:
        row["files"][0].update(
            filename="FHD/app/other.py",
            status="renamed",
            previous_filename="FHD/app/agent/runtime.py",
        )
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    initial = coordination.new_state(facts, now=NOW)
    assert initial["claims"] == {}
    with pytest.raises(coordination.LeaseConflict, match="open PR #3809"):
        claimed(initial, source_head=MAIN, source_pr=None)
    continued = claimed(initial)
    coordination.check_claim(continued, **credentials(continued))
    parallel = claimed(initial, source_head=MAIN, source_pr=None, scopes=["FHD/frontend"])
    coordination.check_claim(parallel, **credentials(parallel))


@pytest.mark.parametrize(
    "files",
    [
        None,
        [],
        [{}],
        [{"filename": "FHD/../runtime.py"}],
        [{"filename": "FHD/new.py", "status": "renamed"}],
    ],
)
def test_unknown_open_pr_files_cannot_authorize_a_main_claim(files):
    facts = snapshot()
    facts["pulls"][0]["files"] = files
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    initial = coordination.new_state(facts, now=NOW)
    with pytest.raises(coordination.CoordinationBlocked):
        claimed(initial, source_head=MAIN, source_pr=None)
    assert initial["claims"] == {}


def test_rename_chains_keep_both_paths_without_false_duplicate_files():
    facts = snapshot()
    facts["pulls"][0]["files"] = [
        {"filename": "FHD/app/b.py", "previous_filename": "FHD/app/a.py", "status": "renamed"},
        {"filename": "FHD/app/a.py", "previous_filename": "FHD/app/c.py", "status": "renamed"},
    ]
    facts["snapshot_id"] = coordination.snapshot_digest(facts)
    initial = coordination.new_state(facts, now=NOW)
    claimed(initial, source_head=MAIN, source_pr=None, scopes=["FHD/frontend"])
    for path in ("FHD/app/a.py", "FHD/app/b.py", "FHD/app/c.py"):
        with pytest.raises(coordination.LeaseConflict, match="open PR #3809"):
            claimed(initial, source_head=MAIN, source_pr=None, scopes=[path])


@pytest.mark.parametrize("field", ["base_ref", "head_repository_id", "base_repository_id"])
def test_incomplete_source_identity_cannot_be_used_as_revocation_evidence(field):
    original = claimed()
    partial = snapshot()
    del partial["pulls"][0][field]
    partial["snapshot_id"] = coordination.snapshot_digest(partial)
    with pytest.raises(coordination.CoordinationBlocked):
        coordination.validate_snapshot(partial, require_complete=True)
    with pytest.raises(coordination.CoordinationBlocked):
        coordination.refresh_snapshot(original, partial, now=NOW)
    assert original["claims"]["runtime"]["status"] == "ACTIVE"
    coordination.check_claim(original, **credentials(original))


@pytest.mark.parametrize("index", [7, 8])
def test_repository_id_mirror_disagreement_is_unknown_not_a_source_change(index):
    value = snapshot()
    mirror = [None] * 13
    mirror[7] = mirror[8] = coordination.REPOSITORY_ID
    mirror[index] = 123
    value["pulls"][0]["_identity"] = mirror
    value["snapshot_id"] = coordination.snapshot_digest(value)
    with pytest.raises(coordination.CoordinationBlocked):
        coordination.refresh_snapshot(claimed(), value, now=NOW)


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
    identity = next_state["claims"]["runtime"]["source_identity"]
    assert {"sha": identity["base_sha"], "ref": identity["base_ref"]} == {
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
    original["claims"]["runtime"].pop("source_identity")
    with pytest.raises(coordination.CoordinationBlocked, match="main or source"):
        coordination.renew(original, **credentials(original))
    replacement = claimed(original, token="d" * 32)
    assert replacement["claims"]["runtime"]["generation"] == 2


@pytest.mark.parametrize("with_base", [False, True])
def test_legacy_identity_reserves_scope_but_only_original_owner_can_migrate(with_base):
    original = claimed()
    lease = original["claims"]["runtime"]
    lease.pop("source_identity")
    if with_base:
        lease["source_base"] = {"sha": MAIN, "ref": "main"}
    later = NOW + timedelta(seconds=20)
    updated = coordination.refresh_snapshot(original, snapshot(now=later), now=later)
    assert updated["claims"] == original["claims"]
    _guards_blocked(updated, credentials(updated, now=later), "main or source")
    for overrides in (
        {"task_id": "runtime", "owner": "agent-b", "scopes": ["FHD/frontend"]},
        {"task_id": "other", "scopes": ["FHD/app/agent/runtime.py"]},
        {"task_id": "other", "scopes": ["FHD/frontend"]},
    ):
        with pytest.raises(coordination.LeaseConflict):
            claimed(updated, token="d" * 32, now=later, **overrides)
    migrated = claimed(updated, token="d" * 32, now=later, session="resumed-session")
    assert migrated["claims"]["runtime"]["generation"] == 2
    assert "source_base" not in migrated["claims"]["runtime"]
    coordination.check_claim(migrated, **credentials(migrated, now=later))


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
    _guards_blocked(restored, credentials(restored, now=restored_at), "revoked")
    renewed = claimed(restored, token="d" * 32, now=restored_at)
    coordination.check_claim(renewed, **credentials(renewed, now=restored_at))
    assert set(renewed["claims"]) == {"runtime"}
    assert renewed["claims"]["runtime"]["generation"] > original["claims"]["runtime"]["generation"]
