"""Negative controls for live engineering facts and source-bound decisions."""

import copy
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.ci import para_pr_coordination as coordination
from scripts.ci import para_pr_integration as integration
from scripts.ci import para_pr_state as facts

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
MAIN, HEAD, CHILD, MERGE = (letter * 40 for letter in "abcd")
REQUIRED = [{"context": "backend-test", "app_id": 15368}]


class GitHubFacts:
    def __init__(self):
        repo = {"id": facts.REPOSITORY_ID, "full_name": facts.REPOSITORY}
        self.repo = repo
        self.branch = {
            "name": "main",
            "commit": {"sha": MAIN},
            "protected": True,
            "protection": {
                "required_status_checks": {"contexts": ["backend-test"], "checks": REQUIRED}
            },
        }
        self.protection = {
            **copy.deepcopy(self.branch["protection"]),
            "required_pull_request_reviews": None,
        }
        self.protection_error = None
        self.rulesets = []
        self.pulls = {}
        for number, head, base, state in (
            (1, HEAD, "main", "open"),
            (2, CHILD, "feature/1", "closed"),
        ):
            self.pulls[number] = {
                "number": number,
                "id": 100 + number,
                "title": f"Work {number}",
                "html_url": f"https://github.com/{facts.REPOSITORY}/pull/{number}",
                "state": state,
                "draft": False,
                "merged": state == "closed",
                "merge_commit_sha": MERGE if state == "closed" else None,
                "head": {"sha": head, "ref": f"feature/{number}", "repo": repo},
                "base": {"sha": MAIN if base == "main" else HEAD, "ref": base, "repo": repo},
                "changed_files": 1,
                "user": {"login": "author"},
                "assignees": [],
                "labels": [],
                "created_at": NOW.isoformat(),
                "updated_at": NOW.isoformat(),
                "mergeable": True,
                "mergeable_state": "clean",
            }
        self.checks = {
            sha: [
                {
                    "id": 20 + number,
                    "head_sha": sha,
                    "name": "backend-test",
                    "app": {"id": 15368},
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
            for number, sha in enumerate((HEAD, CHILD, MAIN))
        }
        self.statuses = {}
        self.reviews = {1: [], 2: []}
        self.threads = {1: [], 2: []}
        self.ancestry = {(MERGE, HEAD): True}
        self.open_reads = 0
        self.on_open_read = None

    def read(self, path, method="GET", body=None):
        assert method == "GET", "fact collection must not mutate GitHub"
        url = urlsplit(path)
        route, query = url.path, parse_qs(url.query)
        page = int(query.get("page", [1])[0])
        if not route:
            return copy.deepcopy(self.repo)
        if route == "branches/main":
            return copy.deepcopy(self.branch)
        if route == "branches/main/protection":
            if self.protection_error:
                raise coordination.GitHubAPIError("protection unavailable", self.protection_error)
            return copy.deepcopy(self.protection)
        if route == "rulesets":
            return copy.deepcopy(self.rulesets) if page == 1 else []
        if route == "pulls":
            state = query["state"][0]
            if state == "open":
                self.open_reads += 1
                if self.on_open_read:
                    self.on_open_read(self.open_reads)
            rows = [row for row in self.pulls.values() if row["state"] == state]
            limit = int(query.get("per_page", [100])[0])
            return copy.deepcopy(rows[(page - 1) * limit : page * limit])
        if route.startswith("pulls/"):
            parts = route.split("/")
            number = int(parts[1])
            if len(parts) == 2:
                return copy.deepcopy(self.pulls[number])
            if parts[2] == "files":
                return (
                    [{"filename": "FHD/app/shared.py", "status": "modified"}] if page == 1 else []
                )
            if parts[2] == "reviews":
                return copy.deepcopy(self.reviews[number]) if page == 1 else []
        if route.startswith("commits/"):
            _, sha, resource = route.split("/")
            if resource == "check-runs":
                return {
                    "total_count": len(self.checks.get(sha, [])),
                    "check_runs": copy.deepcopy(self.checks.get(sha, [])),
                }
            if resource == "statuses":
                return copy.deepcopy(self.statuses.get(sha, [])) if page == 1 else []
        if route.startswith("compare/"):
            source, target = route.removeprefix("compare/").split("...")
            included = self.ancestry.get((source, target), self.ancestry.get(source, False))
            return {
                "base_commit": {"sha": source},
                "merge_base_commit": {"sha": source if included else "e" * 40},
                "status": "ahead" if included else "diverged",
                "behind_by": 0 if included else 1,
            }
        if route.startswith("contents/"):
            return {"type": "file", "sha": "e" * 40}
        if route == "issues":
            return []
        raise AssertionError(path)

    def read_threads(self, number):
        return copy.deepcopy(self.threads[number])

    def snapshot(self):
        return facts.collect_snapshot(self.read, self.read_threads, now=NOW)


def test_closed_merged_child_does_not_claim_main_or_verification():
    data = GitHubFacts().snapshot()
    child = data["pulls"][1]
    assert child["github_state"] == "closed" and child["github_merged"]
    assert child["engineering_observation"] == "INTEGRATED_PENDING_MAIN"
    assert child["main_inclusion"] is False
    assert child["main_verification"] == "UNKNOWN" and child["closure_eligible"] is False
    coordination.validate_snapshot(data, now=NOW, require_complete=True)


def test_main_ancestor_observation_does_not_fabricate_verification():
    source = GitHubFacts()
    source.ancestry[MERGE] = True
    child = source.snapshot()["pulls"][1]
    assert child["engineering_observation"] == "MERGED"
    assert child["main_verification"] == "UNKNOWN"


@pytest.mark.parametrize("wrong", ["id", "name"])
def test_repository_name_cannot_replace_stable_identity(wrong):
    source = GitHubFacts()
    source.repo["id" if wrong == "id" else "full_name"] = 987 if wrong == "id" else "someone/XCMAX"
    with pytest.raises(facts.SnapshotBlocked, match="stable identity"):
        source.snapshot()


@pytest.mark.parametrize("mutation", ["head", "main", "new_pr", "ci", "review"])
def test_changes_during_collection_are_not_fresh_authorization(mutation):
    source = GitHubFacts()

    def change(count):
        if count != 2:
            return
        if mutation == "head":
            source.pulls[1]["head"]["sha"] = "f" * 40
        elif mutation == "main":
            source.branch["commit"]["sha"] = "f" * 40
        elif mutation == "new_pr":
            source.pulls[3] = {**copy.deepcopy(source.pulls[1]), "number": 3, "id": 103}
        elif mutation == "ci":
            source.checks[HEAD][0]["status"] = "in_progress"
        else:
            source.threads[1] = [{"id": "thread-1", "isResolved": False}]

    source.on_open_read = change
    with pytest.raises(facts.SnapshotBlocked):
        source.snapshot()


def test_ci_run_telemetry_advancing_does_not_change_the_decision():
    source = GitHubFacts()
    item = source.checks[HEAD][0]

    def advance(count):
        if count != 2:
            return
        item["id"] = 901
        item["completed_at"] = "2026-11-30T12:30:00Z"
        item["html_url"] = "https://github.com/xcagi/XCMAX/actions/runs/1"

    source.on_open_read = advance
    checks = source.snapshot()["pulls"][0]["checks"]
    assert checks["status"] == "BLOCKED"
    assert checks["failed"] == [] and checks["missing"] == [] and checks["pending"] == []


def test_missing_required_checks_cannot_be_hidden_by_successful_cancel_workflow():
    source = GitHubFacts()
    source.checks[HEAD][0]["name"] = "Complete cancellation of superseded CI"
    row = source.snapshot()["pulls"][0]
    assert row["checks"]["status"] == "BLOCKED"
    assert row["checks"]["missing"] == ["backend-test"]


@pytest.mark.parametrize("mutation", ["app", "head", "skipped", "older_success", "status_failure"])
def test_required_checks_bind_source_app_and_current_success(mutation):
    source = GitHubFacts()
    item = source.checks[HEAD][0]
    expected = "FAIL"
    if mutation == "app":
        item["app"]["id"] = 1
        expected = "BLOCKED"
    elif mutation == "head":
        item["head_sha"] = MAIN
        with pytest.raises(facts.SnapshotBlocked, match="another HEAD"):
            facts.check_evidence(source.read, HEAD, REQUIRED)
        return
    elif mutation == "skipped":
        item["conclusion"] = "skipped"
    elif mutation == "older_success":
        source.checks[HEAD].append({**copy.deepcopy(item), "id": 900, "conclusion": "failure"})
    else:
        source.statuses[HEAD] = [{"id": 5, "context": "legacy", "state": "failure"}]
    assert facts.check_evidence(source.read, HEAD, REQUIRED)["status"] == expected


def test_files_truncation_blocks_whole_snapshot():
    source = GitHubFacts()
    source.pulls[1]["changed_files"] = 3001
    with pytest.raises(facts.SnapshotBlocked, match="file list is incomplete"):
        source.snapshot()


@pytest.mark.parametrize("status", [403, 429, 503])
def test_api_failure_is_not_an_empty_repository(status):
    def denied(path):
        raise coordination.GitHubAPIError("unavailable", status)

    with pytest.raises(coordination.GitHubAPIError):
        facts.collect_snapshot(denied, lambda _: [], now=NOW)


@pytest.mark.parametrize("rows", [[{"id": 1}, {}], [{"id": 1}, {"id": 1}]])
def test_missing_id_does_not_disable_duplicate_page_detection(rows):
    with pytest.raises(facts.SnapshotBlocked, match="page identity"):
        facts.pages(lambda _: rows, "issues")


def test_total_count_must_match_returned_check_rows():
    with pytest.raises(facts.SnapshotBlocked, match="incomplete pagination"):
        facts.pages(
            lambda _: {"total_count": 10, "check_runs": [{"id": 1}]}, "checks", key="check_runs"
        )


def test_overlapping_files_are_not_duplicate_or_integration_proof():
    source = GitHubFacts()
    source.pulls[2].update(state="open", merged=False)
    data = source.snapshot()
    graph = data["graph"]
    assert graph["dependencies"][0]["parent"] == 1
    assert graph["topological_order"].index(1) < graph["topological_order"].index(2)
    assert graph["file_overlaps"] == [
        {"prs": [1, 2], "files": ["FHD/app/shared.py"], "kind": "potential_conflict"}
    ]
    assert graph["semantic_equivalence"] == "UNKNOWN"
    assert graph["order_is_merge_authorization"] is False


def test_dependency_cycle_cannot_suggest_a_merge_order():
    source = GitHubFacts()
    source.pulls[1]["base"]["ref"] = "feature/2"
    source.pulls[2].update(state="open", merged=False)
    graph = source.snapshot()["graph"]
    assert graph["cycle"] and not graph["topological_order"]


def test_authority_blobs_are_bound_to_main_not_mutable_branch():
    data = GitHubFacts().snapshot()
    assert len(data["authorities"]) == len(facts.AUTHORITY_PATHS)
    assert all(row["source_sha"] == MAIN for row in data["authorities"])


def test_snapshot_cli_does_not_write_coordination(monkeypatch):
    snapshot = GitHubFacts().snapshot()
    store = MagicMock()
    monkeypatch.setattr(facts, "collect_snapshot", lambda *_args, **_kwargs: snapshot)
    result = integration.engineering_command(
        SimpleNamespace(action="snapshot"), store=store, clock=lambda: NOW
    )
    assert result == snapshot
    store.read.assert_not_called()
    store.write.assert_not_called()


def test_failed_refresh_does_not_replace_good_state_with_empty_inventory(monkeypatch):
    store = MagicMock()

    def fail(*_args, **_kwargs):
        raise facts.SnapshotBlocked("partial GitHub response")

    monkeypatch.setattr(facts, "collect_snapshot", fail)
    with pytest.raises(facts.SnapshotBlocked):
        integration.engineering_command(
            SimpleNamespace(action="refresh", initialize=False), store=store, clock=lambda: NOW
        )
    store.write.assert_not_called()
    store.initialize.assert_not_called()


def test_adapter_keeps_http_status_for_explicit_initialization(monkeypatch):
    monkeypatch.setattr(
        integration.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=1, stderr="gh: denied (HTTP 403)", stdout=""),
    )
    with pytest.raises(coordination.GitHubAPIError) as error:
        integration.github("git/ref/heads/automation/engineering-state")
    assert error.value.status_code == 403


def cli_state(monkeypatch, *, owned=False, action="claim"):
    source = GitHubFacts()
    monkeypatch.setattr(
        integration, "changed_worktree_paths", lambda *_args, **_kwargs: ["FHD/app/modified.py"]
    )
    now = NOW
    snapshot = facts.collect_snapshot(source.read, source.read_threads, now=now)
    state = coordination.new_state(snapshot, now=now)
    if owned:
        state = coordination.claim(
            state,
            task_id="governance",
            owner="agent",
            session="run",
            scopes=["FHD/app"],
            source_head=HEAD,
            source_pr=1,
            snapshot_id=snapshot["snapshot_id"],
            token="c" * 32,
            now=now,
        )
    store = MagicMock()
    store.read.return_value = ("revision", state)
    store.write.return_value = "new-revision"

    def no_full_collection(*_args, **_kwargs):
        raise AssertionError("consumers must reuse the shared snapshot")

    monkeypatch.setattr(facts, "collect_snapshot", no_full_collection)
    args = SimpleNamespace(
        action=action,
        task="governance",
        owner="agent",
        session="run",
        scope=["FHD/app"],
        source_head=HEAD,
        source_pr=1,
        ttl=600,
        path=["FHD/app/modified.py"],
        token="c" * 32,
        generation=1,
        target="ANALYZED",
        reason="current dependencies and files inspected",
    )
    return source, state, store, args


def test_claim_reuses_shared_facts_and_writes_one_cas(monkeypatch):
    source, state, store, args = cli_state(monkeypatch)
    result = integration.engineering_command(
        args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
    )
    assert result["lease"]["source_head"] == HEAD
    assert result["snapshot_id"] == state["snapshot"]["snapshot_id"]
    store.write.assert_called_once()
    assert state["claims"] == {}


@pytest.mark.parametrize("mutation", ["main", "head", "ci", "review"])
def test_claim_refuses_changed_live_evidence_without_replacing_shared_state(monkeypatch, mutation):
    source, _, store, args = cli_state(monkeypatch)
    if mutation == "main":
        source.branch["commit"]["sha"] = "f" * 40
    elif mutation == "head":
        source.pulls[1]["head"]["sha"] = "f" * 40
    elif mutation == "ci":
        source.checks[HEAD][0]["conclusion"] = "failure"
    else:
        source.threads[1] = [{"id": "new-thread", "isResolved": False}]
    with pytest.raises(facts.SnapshotBlocked):
        integration.engineering_command(
            args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
        )
    store.write.assert_not_called()


def test_check_does_not_extend_lease_or_write_git_objects(monkeypatch):
    source, state, store, args = cli_state(monkeypatch, owned=True, action="check")
    original = copy.deepcopy(state)
    result = integration.engineering_command(
        args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
    )
    assert result["revision"] == "revision"
    assert state == original and store.read.call_count == 2
    store.write.assert_not_called()


def test_check_requires_actual_changed_paths(monkeypatch):
    source, _, store, args = cli_state(monkeypatch, owned=True, action="check")
    args.path = []
    with pytest.raises(coordination.CoordinationBlocked, match="changed path"):
        integration.engineering_command(
            args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
        )
    store.write.assert_not_called()


def test_check_refuses_lease_replacement_while_reading_github(monkeypatch):
    source, state, store, args = cli_state(monkeypatch, owned=True, action="check")
    newer = copy.deepcopy(state)
    newer["epoch"] = 2
    newer["claims"]["governance"].update(owner="replacement", generation=2, token="d" * 32)
    store.read.side_effect = [("revision", state), ("replacement-revision", newer)]
    with pytest.raises(coordination.CoordinationBlocked, match="changed during live validation"):
        integration.engineering_command(
            args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
        )
    store.write.assert_not_called()


def test_working_lifecycle_is_persisted_with_lease_and_cas(monkeypatch):
    source, state, store, args = cli_state(monkeypatch, owned=True, action="transition")
    result = integration.engineering_command(
        args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
    )
    assert result["lifecycle"]["state"] == "ANALYZED"
    assert state["lifecycle"] == {}
    written = store.write.call_args.args[1]
    assert written["lifecycle"]["1"]["state"] == "ANALYZED"
    assert written["events"][-1]["task_id"] == "governance"


@pytest.mark.parametrize("target", ["IMPLEMENTING", "READY_FOR_INTEGRATION", "VERIFIED", "CLOSED"])
def test_working_ai_cannot_skip_lifecycle_or_self_authorize_completion(monkeypatch, target):
    source, _, store, args = cli_state(monkeypatch, owned=True, action="transition")
    args.target = target
    with pytest.raises(facts.SnapshotBlocked):
        integration.engineering_command(
            args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
        )
    store.write.assert_not_called()


def test_working_cli_cannot_supply_its_own_independent_proof(monkeypatch):
    source, state, store, args = cli_state(monkeypatch, owned=True, action="transition")
    state["lifecycle"]["1"] = {"state": "READY_FOR_REVIEW", "head_sha": HEAD}
    args.target = "READY_FOR_INTEGRATION"
    with pytest.raises(facts.SnapshotBlocked, match="independent receipt"):
        integration.engineering_command(
            args, read=source.read, read_threads=source.read_threads, store=store, clock=lambda: NOW
        )
    store.write.assert_not_called()


def test_refresh_does_not_initialize_after_permission_denial(monkeypatch):
    snapshot = GitHubFacts().snapshot()
    monkeypatch.setattr(facts, "collect_snapshot", lambda *_args, **_kwargs: snapshot)
    store = MagicMock()
    store.read.side_effect = coordination.GitHubAPIError("permission denied", 403)
    with pytest.raises(coordination.GitHubAPIError):
        integration.engineering_command(
            SimpleNamespace(action="refresh", initialize=True), store=store, clock=lambda: NOW
        )
    store.initialize.assert_not_called()
    store.write.assert_not_called()


@pytest.mark.parametrize("mutation", ["head", "new_pr"])
def test_fence_rechecks_pr_identity_after_ci_queries(mutation):
    source = GitHubFacts()
    snapshot = source.snapshot()

    def changing_read(path):
        result = source.read(path)
        if path.startswith(f"commits/{HEAD}/check-runs"):
            if mutation == "head":
                source.pulls[1]["head"]["sha"] = "f" * 40
            else:
                source.pulls[3] = {**copy.deepcopy(source.pulls[1]), "number": 3, "id": 103}
        return result

    with pytest.raises(facts.SnapshotBlocked, match="changed"):
        facts.assert_live_snapshot(
            snapshot, changing_read, source.read_threads, numbers=[1], now=NOW
        )


def test_snapshot_expiring_during_validation_is_not_pass(monkeypatch):
    source = GitHubFacts()
    snapshot = source.snapshot()
    moments = iter([NOW, NOW.replace(minute=6)])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(moments)

    monkeypatch.setattr(facts, "datetime", Clock)
    with pytest.raises(coordination.CoordinationBlocked, match="stale"):
        facts.assert_live_snapshot(snapshot, source.read, source.read_threads)


def test_protection_403_preserves_repair_facts_but_cannot_authorize_integration():
    source = GitHubFacts()
    source.protection_error = 403
    snapshot = source.snapshot()
    assert snapshot["complete"] is True
    assert snapshot["rules"]["complete"] is False
    assert snapshot["rules"]["required_approving_review_count"] is None
    state = coordination.claim(
        coordination.new_state(snapshot, now=NOW),
        task_id="repair",
        owner="agent",
        session="repair-run",
        scopes=["FHD/scripts/ci"],
        source_pr=1,
        source_head=HEAD,
        snapshot_id=snapshot["snapshot_id"],
        token="d" * 32,
        now=NOW,
    )
    assert state["claims"]["repair"]["source_pr"] == 1
    with pytest.raises(facts.SnapshotBlocked, match="protection"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])


@pytest.mark.parametrize("unavailable", [False, True])
def test_omitted_review_policy_requires_authoritative_review_endpoint(unavailable):
    source = GitHubFacts()
    del source.protection["required_pull_request_reviews"]

    def read(path):
        if path.endswith("/required_pull_request_reviews"):
            if unavailable:
                raise coordination.GitHubAPIError("review protection unavailable", 403)
            return {
                "required_approving_review_count": 1,
                "require_code_owner_reviews": False,
                "require_last_push_approval": False,
            }
        return source.read(path)

    snapshot = facts.collect_snapshot(read, source.read_threads, now=NOW)
    assert snapshot["rules"]["complete"] is not unavailable
    assert snapshot["rules"]["required_approving_review_count"] == (None if unavailable else 1)
    with pytest.raises(facts.SnapshotBlocked, match="protection" if unavailable else "approvals"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])


@pytest.mark.parametrize("fault", ["count", "boolean_count", "code_owner", "last_push", "rulesets"])
def test_incomplete_or_unparsed_approval_rules_never_pass_readiness(fault):
    source = GitHubFacts()
    reviews = {
        "required_approving_review_count": 1,
        "require_code_owner_reviews": False,
        "require_last_push_approval": False,
    }
    source.protection["required_pull_request_reviews"] = reviews
    if fault == "count":
        del reviews["required_approving_review_count"]
    elif fault == "boolean_count":
        reviews["required_approving_review_count"] = True
    elif fault == "code_owner":
        reviews["require_code_owner_reviews"] = True
    elif fault == "last_push":
        reviews["require_last_push_approval"] = True
    else:
        source.rulesets = [{"id": 4, "name": "required workflow"}]
    snapshot = source.snapshot()
    assert snapshot["complete"] is True
    assert snapshot["rules"]["complete"] is False
    with pytest.raises(facts.SnapshotBlocked):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])


@pytest.mark.parametrize("fault", ["approvals", "rulesets", "protection_unavailable"])
def test_full_policy_drift_is_detected_without_a_branch_summary_change(fault):
    source = GitHubFacts()

    def change(count):
        if count != 2:
            return
        if fault == "approvals":
            source.protection["required_pull_request_reviews"] = {
                "required_approving_review_count": 2,
                "require_code_owner_reviews": False,
                "require_last_push_approval": False,
            }
        elif fault == "rulesets":
            source.rulesets = [{"id": 7, "name": "new rule"}]
        else:
            source.protection_error = 403

    source.on_open_read = change
    with pytest.raises(facts.SnapshotBlocked, match="protection|rulesets"):
        source.snapshot()


def test_readiness_requires_current_head_eligible_latest_approvals():
    source = GitHubFacts()
    source.protection["required_pull_request_reviews"] = {
        "required_approving_review_count": 1,
        "require_code_owner_reviews": False,
        "require_last_push_approval": False,
    }
    approval = {
        "id": 1,
        "user": {"login": "reviewer"},
        "state": "APPROVED",
        "commit_id": MAIN,
        "author_association": "MEMBER",
    }
    source.reviews[1] = [approval]
    snapshot = source.snapshot()
    with pytest.raises(facts.SnapshotBlocked, match="approvals"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])
    approval["commit_id"] = HEAD
    snapshot = source.snapshot()
    # A valid approval does not manufacture the missing independent source receipt.
    with pytest.raises(facts.SnapshotBlocked, match="receipt adapter"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])
    source.reviews[1] = [{**approval, "id": 2, "state": "DISMISSED"}, approval]
    snapshot = source.snapshot()
    assert snapshot["pulls"][0]["reviews"]["reviewer"]["state"] == "DISMISSED"
    with pytest.raises(facts.SnapshotBlocked, match="approvals"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])
    source.reviews[1] = [{**approval, "author_association": "NONE"}]
    snapshot = source.snapshot()
    with pytest.raises(facts.SnapshotBlocked, match="approvals"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])


def test_raw_latest_failure_cannot_be_overridden_by_a_pass_summary():
    source = GitHubFacts()
    source.checks[HEAD].append({**source.checks[HEAD][0], "id": 900, "conclusion": "failure"})
    snapshot = source.snapshot()
    snapshot["pulls"][0]["checks"]["status"] = "PASS"
    snapshot["snapshot_id"] = coordination.snapshot_digest(snapshot)
    with pytest.raises(facts.SnapshotBlocked, match="required checks"):
        facts.integration_readiness(snapshot, snapshot["pulls"][0])


def test_api_greens_and_forged_source_booleans_never_replace_independent_receipts():
    snapshot = GitHubFacts().snapshot()
    pull = snapshot["pulls"][0]
    assert pull["checks"]["status"] == "BLOCKED"
    assert pull["checks"]["source_proof"] == "UNKNOWN"
    pull["checks"].update(status="PASS", source_proof="VERIFIED", test_source_sha_verified=True)
    snapshot["snapshot_id"] = coordination.snapshot_digest(snapshot)
    with pytest.raises(facts.SnapshotBlocked, match="receipt adapter"):
        facts.integration_readiness(snapshot, pull)


@pytest.mark.parametrize("appid", [0, -1, True, None])
def test_required_app_binding_is_a_positive_real_integer(appid):
    source = GitHubFacts()
    source.branch["protection"] = copy.deepcopy(source.branch["protection"])
    source.branch["protection"]["required_status_checks"]["checks"][0]["app_id"] = appid
    with pytest.raises(facts.SnapshotBlocked, match="App"):
        facts.required_checks(source.branch)


@pytest.mark.parametrize(
    "fault", ["base_main", "missing_parent", "changed_parent", "ambiguous_parent"]
)
def test_parent_pending_requires_one_current_parent_and_actual_inclusion(fault):
    source = GitHubFacts()
    if fault == "base_main":
        source.pulls[2]["base"]["ref"] = "main"
    elif fault == "missing_parent":
        source.pulls[2]["base"]["ref"] = "unknown-parent"
    elif fault == "changed_parent":
        source.pulls[1]["head"]["sha"] = "f" * 40
    else:
        source.pulls[3] = {**copy.deepcopy(source.pulls[1]), "number": 3, "id": 103}
        source.reviews[3], source.threads[3] = [], []
    child = next(row for row in source.snapshot()["pulls"] if row["number"] == 2)
    assert child["github_merged"] is True
    assert child["engineering_observation"] == "UNKNOWN"
    assert child["closure_eligible"] is False


def test_positive_parent_observation_binds_included_commit_and_current_parent_head():
    child = GitHubFacts().snapshot()["pulls"][1]
    assert child["parent_inclusion"] == {
        "pr": 1,
        "head_sha": HEAD,
        "included_sha": MERGE,
        "source": "github_compare",
    }


def test_stable_detail_cannot_disagree_with_a_stable_initial_pr_inventory():
    source = GitHubFacts()

    def read(path):
        result = source.read(path)
        if path == "pulls/1":
            result["base"]["sha"] = "f" * 40
        return result

    with pytest.raises(facts.SnapshotBlocked, match="list and detail"):
        facts.collect_snapshot(read, source.read_threads, now=NOW)


def test_collection_retains_start_time_and_expires_during_remote_reads():
    source = GitHubFacts()
    moments = iter([NOW, NOW + timedelta(minutes=4), NOW + timedelta(minutes=6)])
    with pytest.raises(coordination.CoordinationBlocked, match="stale"):
        facts.collect_snapshot(source.read, source.read_threads, clock=lambda: next(moments))


def test_open_pr_synthetic_merge_sha_is_not_a_completed_merge_identity():
    source = GitHubFacts()

    def read(path):
        result = source.read(path)
        if path == "pulls/1":
            result["merge_commit_sha"] = "f" * 40
        return result

    snapshot = facts.collect_snapshot(read, source.read_threads, now=NOW)
    assert snapshot["complete"] is True
    assert snapshot["pulls"][0]["merge_sha"] is None


def test_full_open_inventory_includes_more_than_one_hundred_prs():
    source = GitHubFacts()
    for number in range(3, 104):
        source.pulls[number] = {
            **copy.deepcopy(source.pulls[1]),
            "number": number,
            "id": 100 + number,
        }
        source.reviews[number], source.threads[number] = [], []
    snapshot = source.snapshot()
    assert len([pr for pr in snapshot["pulls"] if pr["github_state"] == "open"]) == 102


def test_inconsistent_comparison_merge_base_is_not_inclusion_proof():
    with pytest.raises(facts.SnapshotBlocked, match="inconsistent"):
        facts.included(
            lambda _: {
                "base_commit": {"sha": MERGE},
                "status": "ahead",
                "behind_by": 0,
                "merge_base_commit": {"sha": HEAD},
            },
            MERGE,
            MAIN,
        )


def test_unknown_review_state_is_not_silently_ignored():
    source = GitHubFacts()
    source.reviews[1] = [{"id": 2, "user": {"login": "reviewer"}, "state": "UNRECOGNIZED"}]
    with pytest.raises(facts.SnapshotBlocked, match="review identity or state"):
        source.snapshot()


def test_hold_label_change_at_same_timestamp_invalidates_snapshot():
    source = GitHubFacts()
    snapshot = source.snapshot()
    previous_time = source.pulls[1]["updated_at"]
    source.pulls[1]["labels"] = [{"name": "hold-merge"}]
    assert source.pulls[1]["updated_at"] == previous_time
    with pytest.raises(facts.SnapshotBlocked, match="changed"):
        facts.assert_live_snapshot(snapshot, source.read, source.read_threads, numbers=[1], now=NOW)


def test_comment_activity_does_not_invalidate_an_unchanged_snapshot():
    source = GitHubFacts()
    snapshot = source.snapshot()
    source.pulls[1]["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
    facts.assert_live_snapshot(snapshot, source.read, source.read_threads, numbers=[1], now=NOW)


@pytest.mark.parametrize(
    "mutation", ["other_label", "head_ref", "head_repository", "base_repository", "body", "title"]
)
def test_same_timestamp_pull_identity_changes_are_fenced(mutation):
    source = GitHubFacts()
    snapshot = source.snapshot()
    if mutation == "other_label":
        source.pulls[1]["labels"] = [{"name": "do-not-merge"}]
    elif mutation == "head_ref":
        source.pulls[1]["head"]["ref"] = "changed-ref"
    elif mutation in {"title", "body"}:
        source.pulls[1][mutation] = "changed delivery scope"
    else:
        side = "head" if mutation == "head_repository" else "base"
        source.pulls[1][side]["repo"] = {**source.repo, "full_name": "changed/XCMAX"}
    with pytest.raises(facts.SnapshotBlocked, match="changed"):
        facts.assert_live_snapshot(snapshot, source.read, source.read_threads, numbers=[1], now=NOW)


def test_label_order_does_not_invalidate_an_unchanged_identity():
    source = GitHubFacts()
    source.pulls[1]["labels"] = [{"name": "b"}, {"name": "a"}]
    snapshot = source.snapshot()
    source.pulls[1]["labels"].reverse()
    facts.assert_live_snapshot(snapshot, source.read, source.read_threads, numbers=[1], now=NOW)


@pytest.mark.parametrize("labels", [None, {}, [{}], [{"name": False}]])
def test_missing_label_facts_are_not_an_empty_label_set(labels):
    source = GitHubFacts()
    source.pulls[1]["labels"] = labels
    with pytest.raises(facts.SnapshotBlocked, match="label"):
        source.snapshot()


def test_snapshot_explicit_repository_ids_match_the_original_live_fence():
    source = GitHubFacts()
    source.pulls[1]["head"]["repo"] = {"id": 123, "full_name": "fork/XCMAX"}
    observed = source.snapshot()
    first = observed["pulls"][0]
    assert first["head_repository_id"] == first["_identity"][8] == 123
    assert first["base_repository_id"] == first["_identity"][7] == facts.REPOSITORY_ID


@pytest.mark.parametrize("side,index", [("base", 7), ("head", 8)])
def test_flat_repository_id_cannot_disagree_with_original_snapshot_identity(side, index):
    snapshot = GitHubFacts().snapshot()
    row = snapshot["pulls"][0]
    assert row[f"{side}_repository_id"] == row["_identity"][index]
    row["_identity"][index] = 999
    snapshot["snapshot_id"] = facts.snapshot_digest(snapshot)
    with pytest.raises(coordination.CoordinationBlocked):
        coordination.validate_snapshot(snapshot, now=NOW, require_complete=True)


def test_open_deleted_source_repository_is_unknown_not_a_released_owner():
    source = GitHubFacts()
    source.pulls[1]["head"]["repo"] = None
    with pytest.raises(coordination.CoordinationBlocked):
        source.snapshot()


def test_closed_deleted_source_repository_remains_a_historical_observation():
    source = GitHubFacts()
    source.pulls[2]["head"]["repo"] = None
    snapshot = source.snapshot()
    closed = snapshot["pulls"][1]
    assert closed["github_state"] == "closed"
    assert closed["head_repository_id"] is None and closed["head_repository"] is None
    assert closed["base_repository_id"] == facts.REPOSITORY_ID
    with pytest.raises(coordination.CoordinationBlocked):
        coordination.claim(
            coordination.new_state(snapshot, now=NOW),
            task_id="closed-source",
            owner="agent",
            session="run",
            scopes=["FHD/app/other.py"],
            source_head=CHILD,
            source_pr=2,
            snapshot_id=snapshot["snapshot_id"],
            token="c" * 32,
            now=NOW,
        )


def test_live_recheck_runs_in_bounded_parallel_and_fails_closed():
    source = GitHubFacts()
    snapshot = source.snapshot()
    rendezvous = Barrier(2, timeout=10)

    def parallel_read(path, method="GET", body=None):
        if path in {"pulls/1", "pulls/2"}:
            rendezvous.wait()
        return source.read(path, method=method, body=body)

    facts.assert_live_snapshot(
        snapshot, parallel_read, source.read_threads, numbers=(1, 2), now=NOW
    )

    source.pulls[2]["head"]["sha"] = "f" * 40
    with pytest.raises(facts.SnapshotBlocked, match="PR #2 changed"):
        facts.assert_live_snapshot(
            snapshot, source.read, source.read_threads, numbers=(1, 2), now=NOW
        )
