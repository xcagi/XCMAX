"""Git-backed coordination for the existing Para engineering workflow.

GitHub remains the authority for PR facts. This branch is a coordination view,
not a second product task/incident store or permission system. A lease fences
clients which use this module; it cannot restrict unrelated GitHub writers.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

REPOSITORY = "xcagi/XCMAX"
REPOSITORY_ID = 1262665373
STATE_BRANCH = "automation/engineering-state"
STATE_PATH = "engineering-state.json"
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 1800
MAX_SNAPSHOT_AGE_SECONDS = 300
MAX_STATE_BYTES = 4_000_000
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[0-9a-f]{32,128}")


class CoordinationBlocked(RuntimeError):
    """Missing, invalid, stale or conflicting coordination evidence."""


class LeaseConflict(CoordinationBlocked):
    """The task or a containing/contained path has a current owner."""


class StateNotInitialized(CoordinationBlocked):
    """The verified repository has no coordination branch."""


class CompareAndSwapConflict(CoordinationBlocked):
    """A writer must reread and recompute instead of overwriting newer state."""


class GitHubAPIError(RuntimeError):
    """API adapters must preserve the HTTP status, including 403 and 429."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def _json(value: Any) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise CoordinationBlocked("state is not finite JSON") from exc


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


def _sha(value: Any, label: str = "SHA") -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value) or value == "0" * 40:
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
    return matches[0]


def validate_state(state: dict) -> None:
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
    _time(state.get("created_at"), "state created_at")
    _time(state.get("updated_at"), "state updated_at")
    generations = set()
    for task_id, lease in state["claims"].items():
        _identifier(task_id, "task ID")
        if not isinstance(lease, dict) or lease.get("task_id") != task_id:
            raise CoordinationBlocked("invalid task lease")
        _identifier(lease.get("owner"), "owner")
        _identifier(lease.get("session"), "session")
        if lease.get("status") not in {"ACTIVE", "RELEASED"}:
            raise CoordinationBlocked("unknown lease status")
        if (
            type(lease.get("generation")) is not int
            or not 1 <= lease["generation"] <= state["epoch"]
        ):
            raise CoordinationBlocked("invalid lease generation")
        if not isinstance(lease.get("token"), str) or not _TOKEN.fullmatch(lease["token"]):
            raise CoordinationBlocked("invalid lease token")
        if lease.get("scopes") != normalize_scopes(lease.get("scopes")):
            raise CoordinationBlocked("lease scopes are not canonical")
        _sha(lease.get("main_sha"), "lease main SHA")
        _sha(lease.get("source_head"), "lease source head")
        if lease["generation"] in generations:
            raise CoordinationBlocked("duplicate lease generation")
        generations.add(lease["generation"])
        if lease.get("source_base") is not None:
            base = lease["source_base"]
            if not isinstance(base, dict) or set(base) != {"sha", "ref"}:
                raise CoordinationBlocked("invalid source base binding")
            _sha(base["sha"], "source base SHA")
            _identifier(base["ref"], "source base ref")
        if not isinstance(lease.get("snapshot_id"), str) or not _DIGEST.fullmatch(
            lease["snapshot_id"]
        ):
            raise CoordinationBlocked("invalid lease snapshot identity")
        created = _time(lease.get("claimed_at"), "lease claimed_at")
        renewed = _time(lease.get("renewed_at"), "lease renewed_at")
        expiry = _time(lease.get("expires_at"), "lease expires_at")
        if not created <= renewed < expiry or (expiry - renewed).total_seconds() > MAX_TTL_SECONDS:
            raise CoordinationBlocked("invalid lease time interval")
    if len(_json(state).encode("utf-8")) > MAX_STATE_BYTES:
        raise CoordinationBlocked("engineering state exceeds the bounded Git blob size")


def _event(state: dict, kind: str, now: datetime, **details: Any) -> None:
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
    """Publish a new projection without replacing leases or lifecycle history."""
    validate_state(state)
    validate_snapshot(snapshot, now=now)
    if _time(snapshot["observed_at"], "observed_at") < _time(
        state["snapshot"]["observed_at"], "observed_at"
    ):
        raise CoordinationBlocked("snapshot collection time regressed")
    result = copy.deepcopy(state)
    result["snapshot"] = copy.deepcopy(snapshot)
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
        pull = _source(snapshot, lease["source_head"], lease.get("source_pr"))
        if pull is not None and lease.get("source_base") != {
            "sha": pull.get("base_sha"),
            "ref": pull.get("base_ref"),
        }:
            return False
    except CoordinationBlocked:
        return False
    return True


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
    pull = _source(snapshot, source_head, source_pr)
    source_base = (
        None
        if pull is None
        else {
            "sha": _sha(pull.get("base_sha"), "source base SHA"),
            "ref": _identifier(pull.get("base_ref"), "source base ref"),
        }
    )
    for existing in state["claims"].values():
        if existing["token"] == token:
            raise CoordinationBlocked("claim token has already been used")
        if existing["status"] != "ACTIVE" or _time(existing["expires_at"], "expires_at") <= _now(
            now
        ):
            continue
        if _time(existing["renewed_at"], "renewed_at") > _now(now):
            raise CoordinationBlocked("existing lease timestamp is from the future")
        # Drift fences writes but cannot release another task's live scope.
        if existing["task_id"] == task_id:
            if _current_binding(existing, snapshot):
                raise LeaseConflict("task already has a current owner; renew the existing lease")
            continue
        if any(scopes_overlap(left, right) for left in paths for right in existing["scopes"]):
            raise LeaseConflict(f"scope is owned by task {existing['task_id']}")
        if source_pr is not None and existing.get("source_pr") == source_pr:
            raise LeaseConflict(f"source PR is owned by task {existing['task_id']}")
    result = copy.deepcopy(state)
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
        "source_base": source_base,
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


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise CoordinationBlocked("duplicate key in engineering state")
        result[key] = value
    return result


def _validate_progress(previous: dict, state: dict) -> None:
    """A fresh ref cannot authorize dropping another worker's history or fence."""
    old_events = previous["events"]
    if (
        state["epoch"] < previous["epoch"]
        or state["created_at"] != previous["created_at"]
        or _time(state["updated_at"], "updated_at") < _time(previous["updated_at"], "updated_at")
        or state["events"][: len(old_events)] != old_events
        or len(state["events"]) <= len(old_events)
        or _time(state["snapshot"]["observed_at"], "observed_at")
        < _time(previous["snapshot"]["observed_at"], "observed_at")
        or not previous["claims"].keys() <= state["claims"].keys()
        or not previous["lifecycle"].keys() <= state["lifecycle"].keys()
    ):
        raise CompareAndSwapConflict("state epoch, records or audit history regressed")
    mutable = {"expires_at", "renewed_at", "released_at", "status", "snapshot_id"}
    for task_id, lease in state["claims"].items():
        old = previous["claims"].get(task_id)
        if old and lease["generation"] == old["generation"]:
            immutable = (old.keys() | lease.keys()) - mutable
            if (
                any(lease.get(key) != old.get(key) for key in immutable)
                or old["status"] == "RELEASED"
                and lease["status"] != "RELEASED"
                or _time(lease["renewed_at"], "renewed_at") < _time(old["renewed_at"], "renewed_at")
            ):
                raise CompareAndSwapConflict(
                    "lease identity or renewal changed without a new fence"
                )
        elif lease["generation"] <= previous["epoch"]:
            raise CompareAndSwapConflict("lease generation was reused or regressed")
    for number, old in previous["lifecycle"].items():
        new = state["lifecycle"][number]
        before, after = old.get("events", []), new.get("events", [])
        if after[: len(before)] != before or new != old and len(after) <= len(before):
            raise CompareAndSwapConflict("lifecycle history regressed")


class GitHubStateStore:
    """A fixed Git ref, with immutable parent commits as a compare-and-swap fence.

    ``api(path, method='GET', body=None)`` is relative to repos/xcagi/XCMAX.
    Non-fast-forward sibling updates lose atomically at GitHub. No mutation is
    retried automatically. API errors and uncertain writes require a fresh read.
    """

    def __init__(self, api: Callable[..., Any]):
        self.api = api

    def _repository(self) -> None:
        repo = self.api("")
        if (
            not isinstance(repo, dict)
            or repo.get("id") != REPOSITORY_ID
            or repo.get("full_name") != REPOSITORY
        ):
            raise CoordinationBlocked("live GitHub repository identity mismatch")

    def _ref(self) -> str:
        try:
            ref = self.api(f"git/ref/heads/{STATE_BRANCH}")
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise StateNotInitialized(
                    "engineering state is absent; explicit initialization is required"
                ) from exc
            raise
        if (
            not isinstance(ref, dict)
            or ref.get("ref") != f"refs/heads/{STATE_BRANCH}"
            or (ref.get("object") or {}).get("type") != "commit"
        ):
            raise CoordinationBlocked("unexpected engineering state ref")
        return _sha(ref["object"].get("sha"), "state revision")

    def read(self) -> tuple[str, dict]:
        self._repository()
        revision = self._ref()
        commit = self.api(f"git/commits/{revision}")
        if commit.get("sha") != revision:
            raise CoordinationBlocked("state commit identity mismatch")
        tree_sha = _sha((commit.get("tree") or {}).get("sha"), "state tree")
        tree = self.api(f"git/trees/{tree_sha}")
        if (
            tree.get("sha") != tree_sha
            or tree.get("truncated") is not False
            or not isinstance(tree.get("tree"), list)
        ):
            raise CoordinationBlocked("incomplete state tree")
        entries = [entry for entry in tree["tree"] if entry.get("path") == STATE_PATH]
        if (
            len(entries) != 1
            or entries[0].get("type") != "blob"
            or entries[0].get("mode") != "100644"
        ):
            raise CoordinationBlocked("engineering state file is missing or not a regular file")
        blob_sha = _sha(entries[0].get("sha"), "state blob")
        blob = self.api(f"git/blobs/{blob_sha}")
        if (
            blob.get("sha") != blob_sha
            or blob.get("encoding") != "base64"
            or not isinstance(blob.get("content"), str)
        ):
            raise CoordinationBlocked("invalid engineering state blob")
        if type(blob.get("size")) is not int or not 0 < blob["size"] <= MAX_STATE_BYTES:
            raise CoordinationBlocked("engineering state blob size is invalid")
        try:
            raw = base64.b64decode("".join(blob["content"].split()), validate=True)
            if (
                len(raw) != blob["size"]
                or hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != blob_sha
            ):
                raise CoordinationBlocked("engineering state blob content mismatch")
            state = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CoordinationBlocked("engineering state cannot be decoded") from exc
        validate_state(state)
        if self._ref() != revision:
            raise CompareAndSwapConflict("state changed during read; reread it")
        return revision, state

    def _commit(self, state: dict, parent: str | None) -> str:
        validate_state(state)
        content = _json(state) + "\n"
        raw = content.encode("utf-8")
        if len(raw) > MAX_STATE_BYTES:
            raise CoordinationBlocked("engineering state exceeds the bounded Git blob size")
        blob = self.api("git/blobs", method="POST", body={"content": content, "encoding": "utf-8"})
        blob_sha = _sha(blob.get("sha"), "created state blob")
        if hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != blob_sha:
            raise CoordinationBlocked("created blob differs from submitted state")
        tree_body: dict[str, Any] = {
            "tree": [{"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": blob_sha}]
        }
        if parent is not None:
            previous = self.api(f"git/commits/{parent}")
            if previous.get("sha") != parent:
                raise CoordinationBlocked("parent revision changed")
            tree_body["base_tree"] = _sha((previous.get("tree") or {}).get("sha"), "parent tree")
        tree = self.api("git/trees", method="POST", body=tree_body)
        tree_sha = _sha(tree.get("sha"), "created state tree")
        parents = [parent] if parent is not None else []
        commit = self.api(
            "git/commits",
            method="POST",
            body={
                "message": f"chore(coordination): record shared engineering state {uuid4().hex}",
                "tree": tree_sha,
                "parents": parents,
            },
        )
        if (commit.get("tree") or {}).get("sha") != tree_sha or [
            item.get("sha") for item in commit.get("parents", [])
        ] != parents:
            raise CoordinationBlocked("created state commit has unexpected parents or tree")
        return _sha(commit.get("sha"), "created state commit")

    def initialize(self, snapshot: dict, *, now: datetime) -> str:
        """Only this explicit operation may create an absent coordination ref."""
        self._repository()
        try:
            self._ref()
        except StateNotInitialized:
            pass
        else:
            raise CompareAndSwapConflict("engineering state already exists; reread it")
        state = new_state(snapshot, now=now)
        commit_sha = self._commit(state, None)
        try:
            ref = self.api(
                "git/refs",
                method="POST",
                body={"ref": f"refs/heads/{STATE_BRANCH}", "sha": commit_sha},
            )
        except GitHubAPIError as exc:
            if exc.status_code in {409, 422}:
                raise CompareAndSwapConflict("concurrent state initialization; reread it") from exc
            raise
        if (ref.get("object") or {}).get("sha") != commit_sha:
            raise CoordinationBlocked("initialization receipt is uncertain; reread state")
        return self._readback(commit_sha, state)

    def _readback(self, revision: str, state: dict) -> str:
        observed, contents = self.read()
        if observed != revision or contents != state:
            raise CompareAndSwapConflict("write no longer matches its exact readback")
        return revision

    def write(self, expected_revision: str, state: dict) -> str:
        _sha(expected_revision, "expected state revision")
        validate_state(state)
        current, previous = self.read()
        if current != expected_revision:
            raise CompareAndSwapConflict("state revision changed; reread and recompute")
        _validate_progress(previous, state)
        commit_sha = self._commit(state, expected_revision)
        try:
            ref = self.api(
                f"git/refs/heads/{STATE_BRANCH}",
                method="PATCH",
                body={"sha": commit_sha, "force": False},
            )
        except GitHubAPIError as exc:
            if exc.status_code in {409, 422}:
                raise CompareAndSwapConflict(
                    "state compare-and-swap lost; reread and recompute"
                ) from exc
            raise
        if (ref.get("object") or {}).get("sha") != commit_sha:
            raise CoordinationBlocked("write receipt is uncertain; reread state")
        return self._readback(commit_sha, state)
