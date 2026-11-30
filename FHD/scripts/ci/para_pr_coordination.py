"""Git-backed coordination for the existing Para engineering workflow.

GitHub remains the authority for PR facts. This branch is a coordination view,
not a second product task/incident store or permission system. A lease fences
clients which use this module; it cannot restrict unrelated GitHub writers.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from scripts.ci.para_pr_coordination_store import (
    MAX_STATE_BYTES,
    REPOSITORY,
    REPOSITORY_ID,
    CompareAndSwapConflict,
    CoordinationBlocked,
    _GitStateStore,
    _json,
    _sha,
)
from scripts.ci.para_pr_coordination_store import (
    STATE_BRANCH as STATE_BRANCH,
)
from scripts.ci.para_pr_coordination_store import (
    STATE_PATH as STATE_PATH,
)
from scripts.ci.para_pr_coordination_store import (
    GitHubAPIError as GitHubAPIError,
)
from scripts.ci.para_pr_coordination_store import (
    StateNotInitialized as StateNotInitialized,
)

MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 1800
MAX_SNAPSHOT_AGE_SECONDS = 300
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[0-9a-f]{32,128}")


class LeaseConflict(CoordinationBlocked):
    """The task or a containing/contained path has a current owner."""


def _identifier(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise CoordinationBlocked(f"invalid {label}")
    return value


def _time(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise CoordinationBlocked(f"{label} must be UTC ISO time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CoordinationBlocked(f"invalid {label}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise CoordinationBlocked(f"{label} must be UTC ISO time")
    return parsed.astimezone(UTC)


def _now(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise CoordinationBlocked("an aware current time is required")
    return now.astimezone(UTC)


def _stamp(now: datetime) -> str:
    return _now(now).isoformat().replace("+00:00", "Z")


def snapshot_digest(snapshot: dict) -> str:
    """Bind every collected fact, completeness flag and collection time."""
    if not isinstance(snapshot, dict):
        raise CoordinationBlocked("snapshot must be an object")
    payload = {key: value for key, value in snapshot.items() if key != "snapshot_id"}
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def validate_snapshot(
    snapshot: dict, *, now: datetime | None = None, require_complete: bool = False
) -> None:
    if (
        not isinstance(snapshot, dict)
        or type(snapshot.get("schema_version")) is not int
        or snapshot["schema_version"] != 1
    ):
        raise CoordinationBlocked("unsupported or missing snapshot schema")
    if snapshot.get("repository") != REPOSITORY or snapshot.get("repository_id") != REPOSITORY_ID:
        raise CoordinationBlocked("snapshot repository identity mismatch")
    _sha(snapshot.get("main_sha"), "snapshot main SHA")
    digest = snapshot.get("snapshot_id")
    if (
        not isinstance(digest, str)
        or not _DIGEST.fullmatch(digest)
        or snapshot_digest(snapshot) != digest
    ):
        raise CoordinationBlocked("snapshot content digest mismatch")
    observed = _time(snapshot.get("observed_at"), "snapshot observed_at")
    if type(snapshot.get("complete")) is not bool or not isinstance(snapshot.get("blockers"), list):
        raise CoordinationBlocked("snapshot completeness is unknown")
    pulls = snapshot.get("pulls")
    if not isinstance(pulls, list):
        raise CoordinationBlocked("snapshot PR inventory is missing")
    seen: set[int] = set()
    for pull in pulls:
        if (
            not isinstance(pull, dict)
            or type(pull.get("number")) is not int
            or pull["number"] < 1
            or pull["number"] in seen
        ):
            raise CoordinationBlocked("invalid or duplicate snapshot PR")
        seen.add(pull["number"])
        _sha(pull.get("head_sha"), "snapshot PR head SHA")
        if pull.get("github_state") not in {"open", "closed"}:
            raise CoordinationBlocked("snapshot PR state is unknown")
        if (
            snapshot["complete"] is True
            and not snapshot["blockers"]
            and pull["github_state"] == "open"
        ):
            if type(pull.get("github_merged")) is not bool:
                raise CoordinationBlocked("snapshot PR merge state is unknown")
            if not pull["github_merged"]:
                _source_identity(pull)
    if require_complete and (snapshot["complete"] is not True or snapshot["blockers"]):
        raise CoordinationBlocked("live snapshot is incomplete")
    if now is not None:
        age = (_now(now) - observed).total_seconds()
        if not 0 <= age <= MAX_SNAPSHOT_AGE_SECONDS:
            raise CoordinationBlocked("snapshot is stale or from the future")


def normalize_scope(path: str) -> str:
    """A relative Git path owns that exact path and its slash-delimited subtree."""
    _identifier(path, "scope")
    if path.startswith("/") or "\\" in path or any(char in path for char in "*?[]:"):
        raise CoordinationBlocked("scope must be a relative Git path without glob syntax")
    parts = path.split("/")
    if ".." in parts:
        raise CoordinationBlocked("scope cannot contain parent traversal")
    normalized = "/".join(part for part in parts if part not in {"", "."})
    if not normalized:
        raise CoordinationBlocked("scope cannot be empty or the repository root")
    return normalized


def normalize_scopes(scopes: Iterable[str]) -> list[str]:
    if isinstance(scopes, (str, bytes)):
        raise CoordinationBlocked("scopes must be a collection of paths")
    try:
        result = sorted({normalize_scope(path) for path in scopes})
    except TypeError as exc:
        raise CoordinationBlocked("scopes must be a collection of paths") from exc
    if not result or len(result) > 256:
        raise CoordinationBlocked("between 1 and 256 scopes are required")
    return result


def scopes_overlap(left: str, right: str) -> bool:
    left, right = normalize_scope(left), normalize_scope(right)
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _guard_open_pr_scopes(snapshot: dict, scopes: list[str], source_pr: int | None) -> None:
    """An unclaimed open PR is still existing work, including drafts and renames."""
    for pull in snapshot["pulls"]:
        if (
            pull["number"] == source_pr
            or pull["github_state"] != "open"
            or pull.get("github_merged") is True
        ):
            continue
        files = pull.get("files")
        if (
            not isinstance(files, list)
            or not files
            or (
                "changed_files" in pull
                and (type(pull["changed_files"]) is not int or pull["changed_files"] != len(files))
            )
        ):
            raise CoordinationBlocked(f"open PR #{pull['number']} construction scope is unknown")
        paths: set[str] = set()
        filenames: set[str] = set()
        for row in files:
            if not isinstance(row, dict):
                raise CoordinationBlocked("open PR file evidence is invalid")
            filename = normalize_scope(row.get("filename"))
            if filename in filenames:
                raise CoordinationBlocked("open PR file evidence is duplicated")
            filenames.add(filename)
            paths.add(filename)
            if row.get("status") == "renamed" or "previous_filename" in row:
                paths.add(normalize_scope(row.get("previous_filename")))
        if any(scopes_overlap(scope, path) for scope in scopes for path in paths):
            raise LeaseConflict(
                f"scope overlaps open PR #{pull['number']}; coordinate its source identity"
            )


def _source_identity(pull: dict) -> dict:
    identity = {"number": pull.get("number")}
    if type(identity["number"]) is not int or identity["number"] < 1:
        raise CoordinationBlocked("source PR identity is missing")
    for field in ("head_sha", "base_sha"):
        identity[field] = _sha(pull.get(field), f"source {field}")
    for field in ("head_ref", "head_repository", "base_ref", "base_repository"):
        identity[field] = _identifier(pull.get(field), f"source {field}")
    for field in ("head_repository_id", "base_repository_id"):
        identity[field] = pull.get(field)
        if type(identity[field]) is not int or identity[field] < 1:
            raise CoordinationBlocked(f"source {field} is unknown")
    if "_identity" in pull:
        mirror = pull["_identity"]
        if (
            not isinstance(mirror, list)
            or len(mirror) < 12
            or any(
                type(mirror[index]) is not int or mirror[index] != identity[field]
                for index, field in ((7, "base_repository_id"), (8, "head_repository_id"))
            )
        ):
            raise CoordinationBlocked("source repository ID mirrors disagree")
    return identity


def _source(snapshot: dict, source_head: str, source_pr: int | None) -> dict | None:
    _sha(source_head, "source head")
    if source_pr is None:
        if source_head == snapshot["main_sha"]:
            return
        raise CoordinationBlocked("non-main source HEAD requires an explicit source PR")
    if type(source_pr) is not int or source_pr < 1:
        raise CoordinationBlocked("invalid source PR")
    matches = [
        pull
        for pull in snapshot["pulls"]
        if pull["head_sha"] == source_head
        and pull["number"] == source_pr
        and pull["github_state"] == "open"
        and pull.get("github_merged") is not True
    ]
    if not matches:
        raise CoordinationBlocked("source head is not a current main or open PR identity")
    identity = _source_identity(matches[0])
    if identity["base_repository"] != REPOSITORY or identity["base_repository_id"] != REPOSITORY_ID:
        raise CoordinationBlocked("source base repository identity mismatch")
    return identity


def validate_state(state: dict, *, _check_size: bool = True) -> None:
    if (
        not isinstance(state, dict)
        or type(state.get("schema_version")) is not int
        or state["schema_version"] != 1
    ):
        raise CoordinationBlocked("missing or unsupported engineering state")
    if state.get("repository") != REPOSITORY or state.get("repository_id") != REPOSITORY_ID:
        raise CoordinationBlocked("state repository identity mismatch")
    validate_snapshot(state.get("snapshot"))
    if (
        not isinstance(state.get("claims"), dict)
        or not isinstance(state.get("lifecycle"), dict)
        or not isinstance(state.get("events"), list)
    ):
        raise CoordinationBlocked("claims, lifecycle and audit events must be present")
    if type(state.get("epoch")) is not int or state["epoch"] < 0:
        raise CoordinationBlocked("invalid fencing epoch")
    if "audit_archive" in state:
        archive = state["audit_archive"]
        if (
            not isinstance(archive, dict)
            or set(archive) != {"revision", "event_count"}
            or type(archive["event_count"]) is not int
            or archive["event_count"] < 1
        ):
            raise CoordinationBlocked("invalid audit archive receipt")
        _sha(archive["revision"], "audit archive revision")
    created_at = _time(state.get("created_at"), "state created_at")
    updated_at = _time(state.get("updated_at"), "state updated_at")
    if created_at > updated_at:
        raise CoordinationBlocked("state time regressed")
    active: list[dict] = []
    generations: set[int] = set()
    for task_id, lease in state["claims"].items():
        _identifier(task_id, "task ID")
        if not isinstance(lease, dict) or lease.get("task_id") != task_id:
            raise CoordinationBlocked("invalid task lease")
        _identifier(lease.get("owner"), "owner")
        _identifier(lease.get("session"), "session")
        if lease.get("status") not in {"ACTIVE", "RELEASED", "REVOKED"}:
            raise CoordinationBlocked("unknown lease status")
        if (
            type(lease.get("generation")) is not int
            or not 1 <= lease["generation"] <= state["epoch"]
        ):
            raise CoordinationBlocked("invalid lease generation")
        if lease["generation"] in generations:
            raise CoordinationBlocked("duplicate lease generation")
        generations.add(lease["generation"])
        if not isinstance(lease.get("token"), str) or not _TOKEN.fullmatch(lease["token"]):
            raise CoordinationBlocked("invalid lease token")
        if lease.get("scopes") != normalize_scopes(lease.get("scopes")):
            raise CoordinationBlocked("lease scopes are not canonical")
        _sha(lease.get("main_sha"), "lease main SHA")
        _sha(lease.get("source_head"), "lease source head")
        identity = lease.get("source_identity")
        if lease.get("source_pr") is None:
            if identity is not None or lease["source_head"] != lease["main_sha"]:
                raise CoordinationBlocked("invalid main source binding")
        else:
            if type(lease["source_pr"]) is not int or lease["source_pr"] < 1:
                raise CoordinationBlocked("invalid lease source PR")
            # Legacy records retain ownership but confer no execution authority.
            if "source_identity" in lease and (
                not isinstance(identity, dict)
                or identity != _source_identity(identity)
                or identity["number"] != lease["source_pr"]
                or identity["head_sha"] != lease["source_head"]
            ):
                raise CoordinationBlocked("source PR identity is not bound to this lease")
        if not isinstance(lease.get("snapshot_id"), str) or not _DIGEST.fullmatch(
            lease["snapshot_id"]
        ):
            raise CoordinationBlocked("invalid lease snapshot identity")
        created = _time(lease.get("claimed_at"), "lease claimed_at")
        renewed = _time(lease.get("renewed_at"), "lease renewed_at")
        expiry = _time(lease.get("expires_at"), "lease expires_at")
        if not created <= renewed < expiry or (expiry - renewed).total_seconds() > MAX_TTL_SECONDS:
            raise CoordinationBlocked("invalid lease time interval")
        if not created_at <= created <= renewed <= updated_at:
            raise CoordinationBlocked("lease time is outside the recorded state interval")
        if lease["status"] == "REVOKED":
            revoked = _time(lease.get("revoked_at"), "lease revoked_at")
            if (
                not renewed <= revoked <= updated_at
                or lease.get("revocation_reason") not in {"EXPIRED", "SOURCE_CHANGED"}
                or not isinstance(lease.get("revoked_snapshot_id"), str)
                or not _DIGEST.fullmatch(lease["revoked_snapshot_id"])
                or (lease["revocation_reason"] == "EXPIRED" and revoked < expiry)
            ):
                raise CoordinationBlocked("invalid revoked lease evidence")
        elif any(
            key in lease for key in ("revoked_at", "revocation_reason", "revoked_snapshot_id")
        ):
            raise CoordinationBlocked("revoked lease cannot become active again")
        if lease["status"] in {"ACTIVE", "REVOKED"} and expiry > updated_at:
            for other in active:
                if any(
                    scopes_overlap(left, right)
                    for left in lease["scopes"]
                    for right in other["scopes"]
                ):
                    raise LeaseConflict("state contains overlapping active scopes")
                if lease.get("source_pr") is not None and lease["source_pr"] == other.get(
                    "source_pr"
                ):
                    raise LeaseConflict("source PR has multiple current owners")
            active.append(lease)
    for event in state["events"]:
        if isinstance(event, dict) and event.get("kind") == "LEASE_REVOKED":
            lease = state["claims"].get(event.get("task_id"))
            if (
                lease
                and lease["generation"] == event.get("generation")
                and (
                    lease["status"] != "REVOKED"
                    or lease["revoked_at"] != event.get("at")
                    or lease["revoked_snapshot_id"] != event.get("snapshot_id")
                    or lease["revocation_reason"] != event.get("reason")
                )
            ):
                raise CoordinationBlocked("revoked generation cannot be restored")
    if _check_size and len(_json(state).encode("utf-8")) + 1 > MAX_STATE_BYTES:
        raise CoordinationBlocked("engineering state exceeds the bounded Git blob size")


def _event(state: dict, kind: str, now: datetime, **details: Any) -> None:
    if _time(state["updated_at"], "state updated_at") > _now(now):
        raise CoordinationBlocked("state timestamp is from the future")
    state["updated_at"] = _stamp(now)
    state["events"].append({"kind": kind, "at": state["updated_at"], **details})


def new_state(snapshot: dict, *, now: datetime) -> dict:
    validate_snapshot(snapshot, now=now)
    stamp = _stamp(now)
    state = {
        "schema_version": 1,
        "repository": REPOSITORY,
        "repository_id": REPOSITORY_ID,
        "snapshot": copy.deepcopy(snapshot),
        "claims": {},
        "lifecycle": {},
        "events": [],
        "epoch": 0,
        "created_at": stamp,
        "updated_at": stamp,
    }
    _event(state, "INITIALIZED", now, snapshot_id=snapshot["snapshot_id"])
    return state


def refresh_snapshot(state: dict, snapshot: dict, *, now: datetime) -> dict:
    """Keep history and permanently fence leases disproved by complete facts."""
    validate_state(state)
    validate_snapshot(snapshot, now=now)
    if _time(snapshot["observed_at"], "observed_at") < _time(
        state["snapshot"]["observed_at"], "observed_at"
    ):
        raise CoordinationBlocked("snapshot collection time regressed")
    result = copy.deepcopy(state)
    # Preserve invalidation already proved by the previous complete projection.
    # An incomplete observation supplies no evidence to release ownership.
    if snapshot["complete"] is True and not snapshot["blockers"]:
        _revoke_invalid_claims(result, result["snapshot"], now)
    result["snapshot"] = copy.deepcopy(snapshot)
    _revoke_invalid_claims(result, snapshot, now)
    _event(
        result,
        "SNAPSHOT_REFRESHED",
        now,
        snapshot_id=snapshot["snapshot_id"],
        main_sha=snapshot["main_sha"],
    )
    return result


def _live_snapshot(state: dict, snapshot_id: str, now: datetime) -> dict:
    validate_state(state)
    snapshot = state["snapshot"]
    validate_snapshot(snapshot, now=now, require_complete=True)
    if snapshot["snapshot_id"] != snapshot_id:
        raise CoordinationBlocked("snapshot identity changed; reread before acting")
    if _time(state["updated_at"], "state updated_at") > _now(now):
        raise CoordinationBlocked("state timestamp is from the future")
    return snapshot


def _ttl(ttl_seconds: int) -> timedelta:
    if type(ttl_seconds) is not int or not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise CoordinationBlocked("lease TTL must be an integer between 60 and 1800 seconds")
    return timedelta(seconds=ttl_seconds)


def _current_binding(lease: dict, snapshot: dict) -> bool:
    if lease["main_sha"] != snapshot["main_sha"]:
        return False
    try:
        identity = _source(snapshot, lease["source_head"], lease.get("source_pr"))
    except CoordinationBlocked:
        return False
    return identity == lease.get("source_identity")


def _revoke_invalid_claims(state: dict, snapshot: dict, now: datetime) -> None:
    """Record a terminal generation; later source ABA cannot restore it."""
    if snapshot["complete"] is not True or snapshot["blockers"]:
        return
    for lease in state["claims"].values():
        if lease["status"] != "ACTIVE":
            continue
        if _time(lease["expires_at"], "expires_at") <= _now(now):
            reason = "EXPIRED"
        elif lease.get("source_pr") is not None and "source_identity" not in lease:
            continue
        elif not _current_binding(lease, snapshot):
            reason = "SOURCE_CHANGED"
        else:
            continue
        lease.update(
            status="REVOKED",
            revoked_at=_stamp(now),
            revocation_reason=reason,
            revoked_snapshot_id=snapshot["snapshot_id"],
        )
        _event(
            state,
            "LEASE_REVOKED",
            now,
            task_id=lease["task_id"],
            generation=lease["generation"],
            reason=reason,
            snapshot_id=snapshot["snapshot_id"],
        )


def claim(
    state: dict,
    *,
    task_id: str,
    owner: str,
    session: str,
    scopes: Iterable[str],
    source_head: str,
    snapshot_id: str,
    token: str,
    now: datetime,
    source_pr: int | None = None,
    ttl_seconds: int = 600,
) -> dict:
    snapshot = _live_snapshot(state, snapshot_id, now)
    for value, label in ((task_id, "task ID"), (owner, "owner"), (session, "session")):
        _identifier(value, label)
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise CoordinationBlocked("claim needs a fresh hexadecimal token of at least 32 characters")
    ttl = _ttl(ttl_seconds)
    paths = normalize_scopes(scopes)
    identity = _source(snapshot, source_head, source_pr)
    _guard_open_pr_scopes(snapshot, paths, source_pr)
    result = copy.deepcopy(state)
    _revoke_invalid_claims(result, snapshot, now)
    for existing in result["claims"].values():
        if existing["token"] == token:
            raise CoordinationBlocked("claim token has already been used")
        if existing["status"] not in {"ACTIVE", "REVOKED"} or _time(
            existing["expires_at"], "expires_at"
        ) <= _now(now):
            continue
        if _time(existing["renewed_at"], "renewed_at") > _now(now):
            raise CoordinationBlocked("existing lease timestamp is from the future")
        if existing["task_id"] == task_id:
            if existing["owner"] != owner:
                raise LeaseConflict("task is still reserved by its original owner")
            if existing["status"] == "ACTIVE" and _current_binding(existing, snapshot):
                raise LeaseConflict("task already has a current owner; renew the existing lease")
            continue
        if any(scopes_overlap(left, right) for left in paths for right in existing["scopes"]):
            raise LeaseConflict(f"scope is owned by task {existing['task_id']}")
        if source_pr is not None and existing.get("source_pr") == source_pr:
            raise LeaseConflict(f"source PR is owned by task {existing['task_id']}")
    result["epoch"] += 1
    previous = result["claims"].get(task_id)
    result["claims"][task_id] = {
        "task_id": task_id,
        "owner": owner,
        "session": session,
        "scopes": paths,
        "main_sha": snapshot["main_sha"],
        "source_head": source_head,
        "source_pr": source_pr,
        "source_identity": identity,
        "snapshot_id": snapshot_id,
        "generation": result["epoch"],
        "token": token,
        "status": "ACTIVE",
        "claimed_at": _stamp(now),
        "renewed_at": _stamp(now),
        "expires_at": _stamp(_now(now) + ttl),
    }
    _event(
        result,
        "CLAIMED",
        now,
        task_id=task_id,
        owner=owner,
        session=session,
        generation=result["epoch"],
        snapshot_id=snapshot_id,
        replaced_generation=previous["generation"] if previous else None,
    )
    return result


def _owned(
    state: dict,
    *,
    task_id: str,
    owner: str,
    session: str,
    token: str,
    generation: int,
    snapshot_id: str,
    now: datetime,
    require_bound_snapshot: bool,
) -> dict:
    snapshot = _live_snapshot(state, snapshot_id, now)
    lease = state["claims"].get(task_id)
    if lease and lease["status"] == "REVOKED":
        if lease["revocation_reason"] == "EXPIRED":
            raise CoordinationBlocked("lease expired and revoked; claim a new generation")
        raise CoordinationBlocked(
            "main or source changed; lease revoked; reanalyse and claim again"
        )
    if not lease or lease["status"] != "ACTIVE":
        raise CoordinationBlocked("task has no active lease")
    if type(generation) is not int or any(
        lease[key] != value
        for key, value in (
            ("owner", owner),
            ("session", session),
            ("token", token),
            ("generation", generation),
        )
    ):
        raise CoordinationBlocked("lease fencing token or current owner changed")
    if (
        not _time(lease["renewed_at"], "renewed_at")
        <= _now(now)
        < _time(lease["expires_at"], "expires_at")
    ):
        raise CoordinationBlocked("lease expired or has a future renewal")
    if not _current_binding(lease, snapshot):
        raise CoordinationBlocked("main or source head changed; reanalyse and claim again")
    if require_bound_snapshot and lease["snapshot_id"] != snapshot_id:
        raise CoordinationBlocked("refresh requires lease renewal against the new snapshot")
    _guard_open_pr_scopes(snapshot, lease["scopes"], lease.get("source_pr"))
    return lease


def check_claim(
    state: dict,
    *,
    task_id: str,
    owner: str,
    session: str,
    token: str,
    generation: int,
    snapshot_id: str,
    now: datetime,
    paths: Iterable[str] = (),
) -> dict:
    """Required before editing, publishing or applying a lifecycle transition."""
    lease = _owned(
        state,
        task_id=task_id,
        owner=owner,
        session=session,
        token=token,
        generation=generation,
        snapshot_id=snapshot_id,
        now=now,
        require_bound_snapshot=True,
    )
    for path in paths:
        normalized = normalize_scope(path)
        if not any(
            normalized == scope or normalized.startswith(scope + "/") for scope in lease["scopes"]
        ):
            raise CoordinationBlocked("changed path is outside the current construction lease")
    return copy.deepcopy(lease)


def renew(
    state: dict,
    *,
    task_id: str,
    owner: str,
    session: str,
    token: str,
    generation: int,
    snapshot_id: str,
    now: datetime,
    ttl_seconds: int = 600,
) -> dict:
    _owned(
        state,
        task_id=task_id,
        owner=owner,
        session=session,
        token=token,
        generation=generation,
        snapshot_id=snapshot_id,
        now=now,
        require_bound_snapshot=False,
    )
    ttl = _ttl(ttl_seconds)
    result = copy.deepcopy(state)
    result["claims"][task_id].update(
        snapshot_id=snapshot_id,
        renewed_at=_stamp(now),
        expires_at=_stamp(_now(now) + ttl),
    )
    _event(result, "RENEWED", now, task_id=task_id, generation=generation, snapshot_id=snapshot_id)
    return result


def release(
    state: dict,
    *,
    task_id: str,
    owner: str,
    session: str,
    token: str,
    generation: int,
    snapshot_id: str,
    now: datetime,
) -> dict:
    check_claim(
        state,
        task_id=task_id,
        owner=owner,
        session=session,
        token=token,
        generation=generation,
        snapshot_id=snapshot_id,
        now=now,
    )
    result = copy.deepcopy(state)
    result["claims"][task_id].update(status="RELEASED", released_at=_stamp(now))
    _event(result, "RELEASED", now, task_id=task_id, generation=generation)
    return result


def _prepare_update(previous: dict, state: dict, revision: str) -> dict:
    """Fence every update against its parent, then archive persisted history if needed."""
    count = len(previous["events"])
    if state["events"][:count] != previous["events"] or state.get("audit_archive") != previous.get(
        "audit_archive"
    ):
        raise CoordinationBlocked("audit archive requires the exact persisted event prefix")
    if (
        len(state["events"]) <= count
        or not previous["lifecycle"].keys() <= state["lifecycle"].keys()
    ):
        raise CompareAndSwapConflict("state audit history or lifecycle records regressed")
    if (
        state["epoch"] < previous["epoch"]
        or state["created_at"] != previous["created_at"]
        or _time(state["updated_at"], "updated_at") < _time(previous["updated_at"], "updated_at")
        or _time(state["snapshot"]["observed_at"], "observed_at")
        < _time(previous["snapshot"]["observed_at"], "observed_at")
    ):
        raise CoordinationBlocked("persisted state epoch or time regressed")
    mutable = {
        "expires_at",
        "renewed_at",
        "released_at",
        "status",
        "snapshot_id",
        "revoked_at",
        "revocation_reason",
        "revoked_snapshot_id",
    }
    for task, old in previous["claims"].items():
        current = state["claims"].get(task)
        if not current or current["generation"] < old["generation"]:
            raise CoordinationBlocked("persisted lease cannot be removed or restored")
        if (
            current["generation"] != old["generation"]
            and old["status"] in {"ACTIVE", "REVOKED"}
            and (
                _time(old["expires_at"], "expires_at") > _time(current["claimed_at"], "claimed_at")
            )
            and (
                current["owner"] != old["owner"]
                or (old["status"] == "ACTIVE" and _current_binding(old, state["snapshot"]))
            )
        ):
            raise CoordinationBlocked(
                "unexpired reservation requires its original owner and a new analysis"
            )
        if current["generation"] == old["generation"] and (
            (old["status"] != "ACTIVE" and current != old)
            or any(
                current.get(key) != old.get(key) for key in (old.keys() | current.keys()) - mutable
            )
            or _time(current["renewed_at"], "renewed_at") < _time(old["renewed_at"], "renewed_at")
        ):
            raise CoordinationBlocked("persisted lease generation cannot change identity or revive")
    for task, current in state["claims"].items():
        old = previous["claims"].get(task)
        if (old is None or old["generation"] != current["generation"]) and current[
            "generation"
        ] <= previous["epoch"]:
            raise CoordinationBlocked("new lease requires an unused fencing generation")
    for number, old in previous["lifecycle"].items():
        current = state["lifecycle"][number]
        before, after = old.get("events", []), current.get("events", [])
        if after[: len(before)] != before or (current != old and len(after) <= len(before)):
            raise CompareAndSwapConflict("lifecycle history regressed")
    if len(_json(state).encode("utf-8")) + 1 <= MAX_STATE_BYTES:
        return state
    # Revocations remain live fencing evidence even after their Git history
    # is archived. All newly produced events must reach this commit intact.
    fences = [
        event
        for event in previous["events"]
        if isinstance(event, dict) and event.get("kind") == "LEASE_REVOKED"
    ]
    archived = count - len(fences)
    if not archived:
        raise CoordinationBlocked("no persisted audit events can be archived within the size limit")
    result = copy.deepcopy(state)
    result["events"] = fences + result["events"][count:]
    result["audit_archive"] = {
        "revision": revision,
        "event_count": previous.get("audit_archive", {}).get("event_count", 0) + archived,
    }
    # Snapshot, lifecycle, active ownership and new evidence are never cut.
    # If those facts exceed the bound, no Git objects or refs are written.
    validate_state(result)
    return result


class GitHubStateStore(_GitStateStore):
    """The single coordination contract over the existing Git persistence adapter."""

    def __init__(self, api: Callable[..., Any]):
        super().__init__(
            api, new_state=new_state, validate_state=validate_state, prepare_update=_prepare_update
        )
