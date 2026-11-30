"""Git persistence extracted from Para coordination; it imports no lease policy.

The public coordination facade supplies the canonical validation and transition
functions. This adapter owns immutable objects, unique proposals and exact ref
readback; unrelated GitHub writers are not governed by this client.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import uuid4

REPOSITORY = "xcagi/XCMAX"
REPOSITORY_ID = 1262665373
STATE_BRANCH = "automation/engineering-state"
STATE_PATH = "engineering-state.json"
MAX_STATE_BYTES = 4_000_000
_SHA = re.compile(r"[0-9a-f]{40}")


class CoordinationBlocked(RuntimeError):
    """Missing, invalid, stale or conflicting coordination evidence."""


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


def _sha(value: Any, label: str = "SHA") -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value) or value == "0" * 40:
        raise CoordinationBlocked(f"invalid {label}")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise CoordinationBlocked("duplicate key in engineering state")
        result[key] = value
    return result


def _authorize(authorize: Callable[[], None] | None) -> None:
    if authorize is not None and (not callable(authorize) or authorize() is not None):
        raise CoordinationBlocked("final authorization did not return a verified receipt")


class _GitStateStore:
    """A fixed Git ref, with immutable parent commits as a compare-and-swap fence.

    ``api(path, method='GET', body=None)`` is relative to repos/xcagi/XCMAX.
    Non-fast-forward sibling updates lose atomically at GitHub. No mutation is
    retried automatically. API errors and uncertain writes require a fresh read.
    """

    def __init__(
        self,
        api: Callable[..., Any],
        *,
        new_state: Callable,
        validate_state: Callable,
        prepare_update: Callable,
    ):
        self.api = api
        self._new_state = new_state
        self._validate_state = validate_state
        self._prepare_update = prepare_update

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
        self._validate_state(state)
        if self._ref() != revision:
            raise CompareAndSwapConflict("state changed during read; reread it")
        return revision, state

    def _commit(self, state: dict, parent: str | None) -> str:
        self._validate_state(state)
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

    def initialize(
        self, snapshot: dict, *, now: datetime, authorize: Callable[[], None] | None = None
    ) -> str:
        """Only this explicit operation may create an absent coordination ref."""
        self._repository()
        try:
            self._ref()
        except StateNotInitialized:
            pass
        else:
            raise CompareAndSwapConflict("engineering state already exists; reread it")
        state = self._new_state(snapshot, now=now)
        commit_sha = self._commit(state, None)
        _authorize(authorize)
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

    def write(
        self, expected_revision: str, state: dict, *, authorize: Callable[[], None] | None = None
    ) -> str:
        _sha(expected_revision, "expected state revision")
        self._validate_state(state, _check_size=False)
        current, previous = self.read()
        if current != expected_revision:
            raise CompareAndSwapConflict("state revision changed; reread and recompute")
        bounded = self._prepare_update(previous, state, expected_revision)
        commit_sha = self._commit(bounded, expected_revision)
        _authorize(authorize)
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
        return self._readback(commit_sha, bounded)
