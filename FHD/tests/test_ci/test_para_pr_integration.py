import copy
import json
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from scripts.ci import ai_self_heal_sla as sla
from scripts.ci import para_pr_coordination as coordination
from scripts.ci import para_pr_integration as integration
from scripts.ci import para_pr_state as engineering_state
from tests.test_ci.test_pr_check_sources import GitHubFacts

SHA = "a" * 40
MAIN = "b" * 40
NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)


def test_github_repository_root_omits_trailing_slash(monkeypatch):
    calls = []

    def api(endpoint, method="GET", body=None):
        calls.append((endpoint, method, body))
        return {"id": integration.REPOSITORY_ID}

    monkeypatch.setattr(integration, "_api", api)
    assert integration.github("") == {"id": integration.REPOSITORY_ID}
    assert calls == [(f"repos/{integration.REPOSITORY}", "GET", None)]


def test_api_guard_accepts_exact_repository_root_and_rejects_prefix_attack(monkeypatch):
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=0,
            stderr="",
            stdout="HTTP/2 200\nDate: Tue, 01 Dec 2026 00:00:00 GMT\n\n{}",
        )

    monkeypatch.setattr(integration, "_API_CLOCK", SimpleNamespace())
    monkeypatch.setattr(integration.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(integration.subprocess, "run", run)
    endpoint = f"repos/{integration.REPOSITORY}"
    assert integration._api(endpoint) == {}
    assert calls[0][-1] == endpoint
    with pytest.raises(coordination.CoordinationBlocked, match="repository-bound"):
        integration._api(endpoint + "-shadow")


@pytest.mark.parametrize(
    ("endpoint", "method", "body", "retry"),
    [
        ("repos/xcagi/XCMAX", "GET", None, True),
        ("graphql", "POST", {"query": "query($n:Int!){ viewer { login } }"}, True),
        ("repos/xcagi/XCMAX/git/refs", "POST", {}, False),
        ("graphql", "POST", {"query": "mutation { unknown }"}, False),
    ],
)
@pytest.mark.parametrize("recover", [False, True])
def test_transport_eof_retries_only_reads(monkeypatch, endpoint, method, body, retry, recover):
    calls = []

    def run(*_args, **_kwargs):
        calls.append(True)
        return SimpleNamespace(
            returncode=0 if recover and len(calls) == 2 else 1,
            stderr="EOF",
            stdout="HTTP/2 200\nDate: Tue, 01 Dec 2026 00:00:00 GMT\n\n{}",
        )

    monkeypatch.setattr(integration, "_API_CLOCK", SimpleNamespace())
    monkeypatch.setattr(integration.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(integration.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(integration.subprocess, "run", run)
    if retry and recover:
        assert integration._api(endpoint, method, body) == {}
    else:
        with pytest.raises(coordination.GitHubAPIError):
            integration._api(endpoint, method, body)
    assert len(calls) == ((2 if recover else 3) if retry else 1)


def test_protection_credential_stays_on_the_read_only_branch_policy_endpoint(monkeypatch):
    def run(command, *, env, **_kwargs):
        is_protection_read = command[4] == "GET" and any(
            arg.endswith("/branches/main/protection") for arg in command
        )
        assert env["GH_TOKEN"] == ("protection-reader" if is_protection_read else "workflow-token")
        assert "RELEASE_PROTECTION_TOKEN" not in env
        return SimpleNamespace(
            returncode=0, stderr="", stdout="HTTP/2 200\nDate: Tue, 01 Dec 2026 00:00:00 GMT\n\n{}"
        )

    monkeypatch.setenv("GH_TOKEN", "workflow-token")
    monkeypatch.setenv("RELEASE_PROTECTION_TOKEN", "protection-reader")
    monkeypatch.setattr(integration.subprocess, "run", run)
    assert integration.github("branches/main/protection") == {}
    assert integration.github("branches/main/protection", "PUT", {}) == {}
    assert integration.github("git/refs", "POST", {}) == {}


@pytest.fixture
def queue_lease_adapter(monkeypatch):
    """Only order/business tests replace the shared-state I/O boundary.

    The real lease, claim and live-fact checks are exercised separately below.
    """
    calls = []

    @contextmanager
    def adapter(number, head_sha, *, dry_run, receipt_resolver=None):
        calls.append((number, head_sha, dry_run))
        yield

    monkeypatch.setattr(integration, "integration_lease", adapter)
    return calls


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        ("2026-11-19T17:59:59+00:00", False),
        ("2026-11-19T18:00:00+00:00", True),
        ("2026-11-19T20:59:59+00:00", True),
        ("2026-11-19T21:00:00+00:00", False),
    ],
)
def test_shanghai_time_boundary(utc, expected):
    assert integration.integration_window_open(datetime.fromisoformat(utc)) is expected


def test_queue_binds_head_and_preserves_order():
    item = f'{{"pr":9,"head_sha":"{SHA}"}}'
    assert list(integration.integration_queue(f'[{item},{{"pr":2,"head_sha":"{SHA}"}}]')) == [9, 2]
    assert integration.integration_queue("") == {}
    with pytest.raises(ValueError, match="duplicate"):
        integration.integration_queue(f"[{item},{item}]")
    with pytest.raises(ValueError, match="full reviewed head"):
        integration.integration_queue('[{"pr":9,"head_sha":"abcd"}]')


def _pull(number, *, head=SHA, labels=(), merged=False):
    return {
        "number": number,
        "id": 100 + number,
        "title": f"PR {number}",
        "html_url": f"https://github.com/{integration.REPOSITORY}/pull/{number}",
        "created_at": "2026-11-19T00:00:00Z",
        "state": "closed" if merged else "open",
        "draft": False,
        "merged": merged,
        "merge_commit_sha": "e" * 40 if merged else None,
        "user": {"login": "maintainer"},
        "base": {"ref": "main", "repo": {"full_name": integration.REPOSITORY}},
        "head": {"sha": head, "ref": f"feature/{number}"},
        "labels": [{"name": label} for label in labels],
    }


@pytest.mark.parametrize("head", [SHA, "f" * 40])
def test_queue_cannot_skip_an_unready_or_changed_head(monkeypatch, head, queue_lease_adapter):
    monkeypatch.setattr(integration, "integration_window_open", lambda: True)
    get_pr = MagicMock(side_effect=[_pull(3, merged=True), _pull(2, head=head)])
    handler = MagicMock(return_value="skipped")
    assert integration.process_integration_queue(
        {3: SHA, 2: SHA, 1: SHA}, get_pr, handler, dry_run=False
    )
    assert [call.args[0] for call in get_pr.call_args_list] == [3, 2]
    assert handler.call_count == int(head == SHA)


def test_merge_request_is_suppressed_at_cutoff(monkeypatch):
    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    http = MagicMock()
    monkeypatch.setattr(client, "client", http)
    monkeypatch.setattr(sla, "integration_window_open", lambda: False)
    assert client.merge_pr(2, expected_head_sha=SHA) == (
        False,
        integration.WINDOW_CLOSED,
        "",
    )
    http.put.assert_not_called()


def test_integration_respects_unresolved_review_veto(monkeypatch):
    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    pr = client._pr_info(_pull(2), "regular")
    reviews = [
        {
            "user": {"login": "reviewer"},
            "author_association": "COLLABORATOR",
            "state": "CHANGES_REQUESTED",
        },
        {
            "user": {"login": "maintainer"},
            "author_association": "OWNER",
            "state": "APPROVED",
        },
    ]
    monkeypatch.setattr(client, "_pages", lambda _: reviews)
    assert client.check_integration_reviews(pr) == (False, "review:changes_requested")
    reviews.append({**reviews[0], "state": "DISMISSED"})
    assert client.check_integration_reviews(pr) == (True, "ok")


@pytest.mark.parametrize(
    ("window_open", "hold_first", "behind_second", "merge_order"),
    [
        (False, False, False, []),
        (True, False, False, [9, 1, 2]),
        (True, True, False, []),
        (True, False, True, [9]),
    ],
)
def test_scheduled_workflow_uses_only_the_ordered_queue(
    monkeypatch, window_open, hold_first, behind_second, merge_order, queue_lease_adapter
):
    monkeypatch.setenv("GITHUB_TOKEN", "fake")
    monkeypatch.setenv("GITHUB_REPOSITORY", integration.REPOSITORY)
    monkeypatch.setenv(
        integration.QUEUE_VARIABLE,
        json.dumps([{"pr": number, "head_sha": SHA} for number in (9, 1, 2)]),
    )
    monkeypatch.setattr(integration, "integration_window_open", lambda: window_open)
    monkeypatch.setattr(sla, "integration_window_open", lambda: window_open)
    monkeypatch.setattr(sla, "load_trusted_authors", lambda _: ["maintainer"])
    monkeypatch.setattr(sla, "_append_stale", MagicMock())
    client = MagicMock(spec=sla.GitHubClient)
    client.repo = integration.REPOSITORY
    client.verify_managed_repository.return_value = (True, "ok")
    client.get_pr.side_effect = lambda number: _pull(
        number, labels=["hold-merge"] if hold_first and number == 9 else []
    )
    client._pr_info.side_effect = sla.GitHubClient._pr_info
    client.list_self_heal_prs.return_value = []
    client.list_pending_deliveries.return_value = [42]
    client.reconcile_delivery.return_value = "pending"
    client.get_workflow_run_conclusion.return_value = (True, "ok")
    client.get_pr_check_runs.return_value = (True, "ok")
    client.check_integration_reviews.return_value = (True, "ok")
    client.get_pr_mergeability.side_effect = lambda number: (
        True,
        "behind" if behind_second and number == 1 else "ok",
    )
    client.check_merge_snapshot.return_value = (True, "ok")
    client.merge_pr.return_value = (True, "ok", "b" * 40)
    client.update_pr_branch.return_value = (True, "ok")
    monkeypatch.setattr(sla, "GitHubClient", lambda *_: client)

    assert sla.main(["--scan-regular-prs"]) == 0
    client.list_regular_prs.assert_not_called()
    assert client.reconcile_delivery.call_args_list[0].args == (42,)
    assert [call.args[0] for call in client.merge_pr.call_args_list] == merge_order
    if behind_second:
        client.update_pr_branch.assert_called_once_with(1, SHA)
    else:
        client.update_pr_branch.assert_not_called()


class LeaseFacts:
    """Local GitHub responses; this is not live GitHub or production evidence."""

    def __init__(self):
        self.pull = _pull(2)
        self.pull.update(updated_at=NOW.isoformat(), changed_files=1)
        repo = {"id": coordination.REPOSITORY_ID, "full_name": coordination.REPOSITORY}
        self.pull["base"].update(sha=MAIN, repo=repo)
        self.pull["head"]["repo"] = repo
        self.branch = {
            "commit": {"sha": MAIN},
            "protected": True,
            "protection": {
                "required_status_checks": {
                    "contexts": ["contract"],
                    "checks": [{"context": "contract", "app_id": 15368}],
                }
            },
        }
        self.files = [{"filename": "FHD/app/runtime.py", "status": "modified"}]
        self.source = GitHubFacts()
        self.source.branch = self.branch
        self.source.pulls = {2: self.pull}
        self.source.checks = {}
        self.source.workflows = {}
        self.source.jobs = {}
        check = self.source.add_execution(2, run_id=1001, check_id=1, suite_id=101)
        check["name"] = self.source.jobs[1001][0]["name"] = "contract"
        self.runs = self.source.checks[SHA]
        self.reviews = []
        self.threads = []
        self.unavailable = None

    def read(self, path):
        if path == self.unavailable:
            raise coordination.GitHubAPIError("read unavailable", 503)
        if path == "":
            return {"id": coordination.REPOSITORY_ID, "full_name": coordination.REPOSITORY}
        if path == "branches/main":
            return copy.deepcopy(self.branch)
        if path == "branches/main/protection":
            return {
                **copy.deepcopy(self.branch["protection"]),
                "required_pull_request_reviews": None,
            }
        if path.startswith("rulesets?includes_parents=true"):
            return []
        if path.startswith("pulls?state=open"):
            return [copy.deepcopy(self.pull)]
        if path.startswith(("pulls?state=closed", "issues?")):
            return []
        if path.startswith("contents/"):
            return {"type": "file", "sha": "f" * 40}
        if path == "pulls/2":
            return copy.deepcopy(self.pull)
        if path.startswith("pulls/2/files?"):
            page = int(path.rsplit("page=", 1)[1])
            return copy.deepcopy(self.files[(page - 1) * 100 : page * 100])
        if path.startswith("pulls/2/reviews?"):
            return copy.deepcopy(self.reviews)
        return self.source.read(path)

    def read_threads(self, number):
        assert number == 2
        return copy.deepcopy(self.threads)

    def snapshot(self):
        self.pull["changed_files"] = len(self.files)
        return engineering_state.collect_snapshot(self.read, self.read_threads, now=NOW)


class MemoryStateStore:
    """Explicit local CAS adapter; production uses GitHubStateStore's Git CAS."""

    def __init__(self, snapshot, *, ready=True):
        self.state = coordination.new_state(snapshot, now=NOW)
        self.revision = 0
        self.writes = []
        self.fail_read = False
        self.conflict = False
        self.receipts = {}
        if ready:
            self.certify()

    def resolve_receipt(self, evidence):
        """Test-only independent producer, separate from the candidate's ledger fields."""
        return copy.deepcopy(self.receipts[evidence["receipt_id"]])

    def certify(self):
        snapshot = self.state["snapshot"]
        pull = next(row for row in snapshot["pulls"] if row["number"] == 2)
        evidence = {
            "receipt_id": "test-review:" + snapshot["snapshot_id"],
            "snapshot_id": snapshot["snapshot_id"],
            "source_head": pull["head_sha"],
            "reason": "isolated integration fixture",
        }
        self.receipts[evidence["receipt_id"]] = {
            **evidence,
            "verified": True,
            "operation": "READY_FOR_INTEGRATION",
            "kind": "independent_review",
            "source_pr": 2,
            "main_sha": snapshot["main_sha"],
            "required_tests": {"status": "PASS", "sha": pull["head_sha"]},
            "semantic_safety": {"status": "PASS", "source_head": pull["head_sha"]},
        }
        record = self.state["lifecycle"].get("2", {"state": "DISCOVERED"})
        targets = [
            "ANALYZED",
            "CLAIMED",
            "IMPLEMENTING",
            "READY_FOR_REVIEW",
            "READY_FOR_INTEGRATION",
        ]
        if record["state"] != "DISCOVERED":
            targets.insert(0, "BLOCKED")
        for target in targets:
            record = engineering_state.lifecycle_transition(
                record,
                target,
                pull,
                snapshot_id=snapshot["snapshot_id"],
                main_sha=snapshot["main_sha"],
                evidence=evidence,
                verify_receipt=self.resolve_receipt,
            )
        self.state["lifecycle"]["2"] = record

    def read(self):
        if self.fail_read:
            raise coordination.GitHubAPIError("state unavailable", 503)
        coordination.validate_state(self.state)
        return self.revision, copy.deepcopy(self.state)

    def write(self, revision, state, *, authorize=None):
        if authorize is not None:
            assert authorize() is None
        if self.conflict or revision != self.revision:
            raise coordination.CompareAndSwapConflict("state compare-and-swap lost")
        coordination.validate_state(state)
        self.state = copy.deepcopy(state)
        self.revision += 1
        self.writes.append(copy.deepcopy(state))
        return self.revision


@pytest.fixture
def lease_environment(independent_source_boundary):
    facts = LeaseFacts()
    store = MemoryStateStore(facts.snapshot())
    clock = [NOW]
    acquire = partial(
        integration.integration_lease,
        store=store,
        read=facts.read,
        read_threads=facts.read_threads,
        clock=lambda: clock[0],
        receipt_resolver=store.resolve_receipt,
    )
    return facts, store, clock, acquire


def test_real_lease_binds_main_head_and_releases(lease_environment):
    _, store, _, acquire = lease_environment
    assert integration.check_integration_lease(2, SHA) == (False, "integration_lease_required")
    with acquire(2, SHA, dry_run=False):
        lease = store.state["claims"]["main-integration"]
        assert (lease["main_sha"], lease["source_head"], lease["source_pr"]) == (MAIN, SHA, 2)
        assert lease["scopes"] == ["FHD/app/runtime.py"]
        assert integration.check_integration_lease(2, SHA) == (True, "ok")
        assert integration.check_integration_lease(3, SHA) == (
            False,
            "integration_lease_target_changed",
        )
    assert len(store.writes) == 2
    assert store.state["claims"]["main-integration"]["status"] == "RELEASED"
    assert integration.check_integration_lease(2, SHA) == (False, "integration_lease_required")


def test_directory_claim_covers_all_files_and_renamed_source(independent_source_boundary):
    facts = LeaseFacts()
    facts.files = [{"filename": f"FHD/app/file_{i}.py"} for i in range(300)]
    facts.files[0]["previous_filename"] = "docs/old.py"
    store = MemoryStateStore(facts.snapshot())
    with integration.integration_lease(
        2,
        SHA,
        dry_run=False,
        store=store,
        read=facts.read,
        read_threads=facts.read_threads,
        clock=lambda: NOW,
        receipt_resolver=store.resolve_receipt,
    ):
        assert store.state["claims"]["main-integration"]["scopes"] == ["FHD", "docs"]
        assert integration.check_integration_lease(2, SHA) == (True, "ok")


def test_dry_run_reads_facts_without_claim_or_write(lease_environment):
    facts, store, _, acquire = lease_environment
    with acquire(2, SHA, dry_run=True):
        assert integration.check_integration_lease(2, SHA) == (False, "integration_lease_required")
    assert not store.writes
    assert not store.state["claims"]
    facts.branch["commit"]["sha"] = "c" * 40
    with pytest.raises(engineering_state.SnapshotBlocked, match="main"):
        with acquire(2, SHA, dry_run=True):
            pytest.fail("dry run accepted stale facts")


@pytest.mark.parametrize("changed", ["stale", "main", "head", "checks", "reviews", "read", "claim"])
def test_queue_blocks_before_handler_on_changed_evidence(monkeypatch, lease_environment, changed):
    facts, store, clock, acquire = lease_environment
    if changed == "stale":
        clock[0] += timedelta(seconds=301)
    elif changed == "main":
        facts.branch["commit"]["sha"] = "c" * 40
    elif changed == "head":
        facts.pull["head"]["sha"] = "d" * 40
    elif changed == "checks":
        facts.runs[0]["conclusion"] = "failure"
    elif changed == "reviews":
        facts.threads = [{"id": "thread-1", "isResolved": False}]
    elif changed == "read":
        store.fail_read = True
    else:
        store.conflict = True
    monkeypatch.setattr(integration, "integration_window_open", lambda: True)
    monkeypatch.setattr(integration, "integration_lease", acquire)
    get_pr, handler = MagicMock(return_value=_pull(2)), MagicMock(return_value="auto_merged")
    assert not integration.process_integration_queue(
        {2: SHA, 3: SHA}, get_pr, handler, dry_run=False
    )
    get_pr.assert_called_once_with(2)
    handler.assert_not_called()
    assert not store.writes
    assert integration.check_integration_lease(2, SHA) == (False, "integration_lease_required")


@pytest.mark.parametrize("not_ready", ["failed_ci", "review_veto", "thread", "held", "draft"])
def test_collected_but_unready_facts_do_not_authorize_claim(not_ready, independent_source_boundary):
    facts = LeaseFacts()
    if not_ready == "failed_ci":
        facts.runs[0]["conclusion"] = "failure"
    elif not_ready == "review_veto":
        facts.reviews = [{"id": 1, "user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"}]
    elif not_ready == "thread":
        facts.threads = [{"id": "thread-1", "isResolved": False}]
    elif not_ready == "held":
        facts.pull["labels"] = [{"name": "hold-merge"}]
    else:
        facts.pull["draft"] = True
    store = MemoryStateStore(facts.snapshot(), ready=False)
    with pytest.raises(coordination.CoordinationBlocked):
        with integration.integration_lease(
            2,
            SHA,
            dry_run=False,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: NOW,
        ):
            pytest.fail("unready evidence allowed a claim")
    assert not store.writes


@pytest.mark.parametrize("same_task", [True, False])
def test_existing_task_or_scope_owner_blocks_claim(lease_environment, same_task):
    _, store, _, acquire = lease_environment
    store.state = coordination.claim(
        store.state,
        task_id="main-integration" if same_task else "other-agent",
        owner="other",
        session="other",
        token="e" * 32,
        scopes=["docs"] if same_task else ["FHD/app"],
        source_head=SHA,
        source_pr=2,
        snapshot_id=store.state["snapshot"]["snapshot_id"],
        now=NOW,
    )
    with pytest.raises(coordination.LeaseConflict):
        with acquire(2, SHA, dry_run=False):
            pytest.fail("concurrent writer acquired a conflicting claim")
    assert not store.writes


@pytest.mark.parametrize("changed", ["main", "head", "ci", "review", "api"])
def test_active_lease_rechecks_live_facts_before_merge(lease_environment, monkeypatch, changed):
    facts, _, _, acquire = lease_environment
    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    http = MagicMock()
    monkeypatch.setattr(client, "client", http)
    monkeypatch.setattr(client, "verify_managed_repository", lambda: (True, "ok"))
    monkeypatch.setattr(sla, "integration_window_open", lambda: True)
    with acquire(2, SHA, dry_run=False):
        if changed == "main":
            facts.branch["commit"]["sha"] = "c" * 40
        elif changed == "head":
            facts.pull["head"]["sha"] = "d" * 40
        elif changed == "ci":
            facts.runs[0]["conclusion"] = "failure"
        elif changed == "review":
            facts.threads = [{"id": "thread-1", "isResolved": False}]
        else:
            facts.unavailable = "branches/main"
        merged, reason, merge_sha = client.merge_pr(2, expected_head_sha=SHA)
        assert not merged and reason.startswith("integration_state_blocked:") and not merge_sha
        http.put.assert_not_called()


@pytest.mark.parametrize("lost", ["expired", "token", "refresh", "read"])
def test_lost_lease_blocks_and_never_overwrites_a_new_owner(lease_environment, lost):
    facts, store, clock, acquire = lease_environment
    with pytest.raises((coordination.CoordinationBlocked, coordination.GitHubAPIError)):
        with acquire(2, SHA, dry_run=False):
            if lost == "expired":
                clock[0] += timedelta(seconds=300)
            elif lost == "token":
                store.state["claims"]["main-integration"]["token"] = "e" * 32
            elif lost == "refresh":
                snapshot = facts.snapshot()
                snapshot["observed_at"] = (NOW + timedelta(seconds=1)).isoformat()
                snapshot["snapshot_id"] = coordination.snapshot_digest(snapshot)
                clock[0] += timedelta(seconds=1)
                store.state = coordination.refresh_snapshot(store.state, snapshot, now=clock[0])
            else:
                store.fail_read = True
            valid, reason = integration.check_integration_lease(2, SHA)
            assert not valid and reason.startswith("integration_state_blocked:")
    assert len(store.writes) == 1
    assert store.state["claims"]["main-integration"]["status"] == "ACTIVE"
    assert integration.check_integration_lease(2, SHA) == (False, "integration_lease_required")


def test_managed_direct_merge_requires_a_live_queue_lease(monkeypatch):
    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    http = MagicMock()
    monkeypatch.setattr(client, "client", http)
    monkeypatch.setattr(client, "verify_managed_repository", lambda: (True, "ok"))
    monkeypatch.setattr(sla, "integration_window_open", lambda: True)
    assert client.merge_pr(2, expected_head_sha=SHA) == (False, "integration_lease_required", "")
    http.put.assert_not_called()


def test_valid_lease_preserves_exact_head_merge_request(lease_environment, monkeypatch):
    _, _, _, acquire = lease_environment
    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    http = MagicMock()
    http.put.return_value.status_code = 200
    http.put.return_value.json.return_value = {"merged": True, "sha": "d" * 40}
    monkeypatch.setattr(client, "client", http)
    monkeypatch.setattr(client, "verify_managed_repository", lambda: (True, "ok"))
    monkeypatch.setattr(sla, "integration_window_open", lambda: True)
    with acquire(2, SHA, dry_run=False):
        assert client.merge_pr(2, expected_head_sha="f" * 40) == (
            False,
            "integration_lease_target_changed",
            "",
        )
        http.put.assert_not_called()
        assert client.merge_pr(2, expected_head_sha=SHA) == (True, "ok", "d" * 40)
    http.put.assert_called_once_with(
        f"{sla.GITHUB_API}/repos/{integration.REPOSITORY}/pulls/2/merge",
        json={"merge_method": "squash", "sha": SHA},
    )


@pytest.mark.parametrize("repo", [integration.REPOSITORY, "someone/another-project"])
def test_snapshot_guard_requires_lease_only_for_managed_repository(monkeypatch, repo):
    client = sla.GitHubClient(repo, "fake")
    raw = _pull(2)
    monkeypatch.setattr(client, "get_pr", lambda _: raw)
    expected = (
        (False, "integration_lease_required") if repo == integration.REPOSITORY else (True, "ok")
    )
    assert client.check_merge_snapshot(client._pr_info(raw, "regular")) == expected


def test_delivery_preparation_requires_refresh_then_is_idempotent(lease_environment, monkeypatch):
    """Real preparation and fencing, using a local HTTP transport and CAS adapter."""
    facts, store, clock, acquire = lease_environment
    comments, mutations = [], []

    def http(request):
        path = request.url.path
        if request.method == "GET":
            if path.endswith("/issues/2/comments"):
                return httpx.Response(200, json=copy.deepcopy(comments))
            if path.endswith("/labels/" + sla.DELIVERY_LABEL):
                return httpx.Response(200, json={"name": sla.DELIVERY_LABEL})
            if path.endswith("/pulls/2"):
                return httpx.Response(200, json=copy.deepcopy(facts.pull))
            if path.endswith("/repos/" + integration.REPOSITORY):
                return httpx.Response(200, json=facts.read(""))
        body = json.loads(request.content)
        mutations.append((request.method, path, body))
        if request.method == "POST" and path.endswith("/issues/2/labels"):
            assert body == {"labels": [sla.DELIVERY_LABEL]}
            facts.pull["labels"] = [{"name": sla.DELIVERY_LABEL}]
            facts.pull["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
            return httpx.Response(200, json=facts.pull["labels"])
        if request.method == "POST" and path.endswith("/issues/2/comments"):
            comments.append({"id": 1, "user": {"login": "github-actions[bot]"}, **body})
            facts.pull["updated_at"] = (NOW + timedelta(seconds=2)).isoformat()
            return httpx.Response(201, json=comments[-1])
        if request.method == "PUT" and path.endswith("/pulls/2/merge"):
            assert body == {"merge_method": "squash", "sha": SHA}
            facts.branch["commit"]["sha"] = "d" * 40
            return httpx.Response(200, json={"merged": True, "sha": "d" * 40})
        raise AssertionError((request.method, path, body))

    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    client.client.close()
    monkeypatch.setattr(sla, "integration_window_open", lambda: True)
    with httpx.Client(transport=httpx.MockTransport(http)) as transport:
        client.client = transport
        with acquire(2, SHA, dry_run=False):
            pr = client._pr_info(copy.deepcopy(facts.pull), "regular")
            assert client.check_merge_snapshot(pr) == (True, "ok")
            client.prepare_delivery(pr)
            ok, reason = client.check_merge_snapshot(pr)
            assert not ok and "open PR inventory changed" in reason
            assert not client.merge_pr(2, expected_head_sha=SHA)[0]
        assert len(mutations) == 2
        assert len(comments) == 1

        # The next workflow refresh publishes new shared evidence. The consumer
        # does not weaken identity checks or refresh its own failed snapshot.
        clock[0] = NOW + timedelta(seconds=3)
        snapshot = engineering_state.collect_snapshot(facts.read, facts.read_threads, now=clock[0])
        revision, current = store.read()
        store.write(revision, coordination.refresh_snapshot(current, snapshot, now=clock[0]))
        store.certify()
        with acquire(2, SHA, dry_run=False):
            pr = client._pr_info(copy.deepcopy(facts.pull), "regular")
            client.prepare_delivery(pr)
            assert len(mutations) == 2  # Existing label and receipt are read, not rewritten.
            assert client.check_merge_snapshot(pr) == (True, "ok")
            assert client.merge_pr(2, expected_head_sha=SHA) == (True, "ok", "d" * 40)
        assert [method for method, _, _ in mutations] == ["POST", "POST", "PUT"]


@pytest.mark.parametrize("lifecycle", [None, "BLOCKED", "REVIEW_FIXING"])
def test_missing_or_unready_lifecycle_cannot_enter_integration(lease_environment, lifecycle):
    _, store, _, acquire = lease_environment
    if lifecycle is None:
        store.state["lifecycle"].pop("2", None)
    else:
        store.state["lifecycle"]["2"] = {"state": lifecycle, "head_sha": SHA}
    with pytest.raises(coordination.CoordinationBlocked):
        with acquire(2, SHA, dry_run=False):
            pytest.fail("integration bypassed its authoritative lifecycle")
    assert not store.writes


def test_lifecycle_downgrade_is_checked_again_before_merge(lease_environment):
    _, store, _, acquire = lease_environment
    with acquire(2, SHA, dry_run=False):
        revision, state = store.read()
        state["lifecycle"]["2"] = {"state": "BLOCKED", "head_sha": SHA}
        store.write(revision, state)
        valid, reason = integration.check_integration_lease(2, SHA)
        assert not valid and "lifecycle" in reason


@pytest.mark.parametrize("field", ["head_sha", "main_sha", "snapshot_id", "proof"])
def test_integration_rejects_stale_or_forged_readiness(lease_environment, field):
    _, store, _, acquire = lease_environment
    record = store.state["lifecycle"]["2"]
    if field == "proof":
        record["events"][-1]["proof"]["semantic_safety"]["status"] = "FAIL"
    else:
        record[field] = "f" * (64 if field == "snapshot_id" else 40)
    with pytest.raises(coordination.CoordinationBlocked):
        with acquire(2, SHA, dry_run=False):
            pytest.fail("stale or forged readiness authorized integration")
    assert not store.writes


def test_integration_has_no_default_independent_proof_authority(lease_environment):
    facts, store, _, _ = lease_environment
    with pytest.raises(coordination.CoordinationBlocked, match="independent"):
        with integration.integration_lease(
            2,
            SHA,
            dry_run=False,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: NOW,
        ):
            pytest.fail("stored proof was treated as an independent resolver")
    assert not store.writes


def test_independent_receipt_revocation_prevents_later_merge(lease_environment):
    _, store, _, acquire = lease_environment
    with acquire(2, SHA, dry_run=False):
        next(iter(store.receipts.values()))["verified"] = False
        valid, reason = integration.check_integration_lease(2, SHA)
        assert not valid and "receipt" in reason


@pytest.mark.parametrize("change", ["lifecycle", "hold"])
def test_change_during_receipt_resolution_is_fenced(lease_environment, change):
    facts, store, _, acquire = lease_environment
    original_resolver = store.resolve_receipt
    calls = [0]

    def resolver(evidence):
        result = original_resolver(evidence)
        calls[0] += 1
        if calls[0] == 2:
            if change == "hold":
                facts.pull["labels"] = [{"name": "hold-merge"}]
            else:
                revision, state = store.read()
                state["lifecycle"]["2"]["state"] = "BLOCKED"
                store.write(revision, state)
        return result

    with acquire(2, SHA, dry_run=False):
        integration._ACTIVE_INTEGRATION_LEASE.get()["receipt_resolver"] = resolver
        valid, reason = integration.check_integration_lease(2, SHA)
        assert not valid and reason.startswith("integration_state_blocked:")


@pytest.fixture
def git_scope_repo(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()

    git("init", "--initial-branch=main")
    git("config", "user.name", "Scope fixture")
    git("config", "user.email", "scope@example.test")
    for name in ("allowed.py", "outside.py"):
        (tmp_path / name).write_text("original\n")
    git("add", "allowed.py", "outside.py")
    git("commit", "-m", "scope fixture baseline")
    return tmp_path, git("rev-parse", "HEAD"), git


def test_scope_reads_repository_root_despite_subdirectory_and_relative_config(git_scope_repo):
    root, base, git = git_scope_repo
    (root / "sub").mkdir()
    (root / "outside.py").write_text("modified\n")
    (root / "untracked.py").write_text("new\n")
    git("config", "diff.relative", "true")
    assert integration.changed_worktree_paths(root / "sub", base) == ["outside.py", "untracked.py"]


def test_scope_cannot_use_unavailable_source_history(git_scope_repo):
    root, _, _ = git_scope_repo
    with pytest.raises(coordination.CoordinationBlocked, match="scope|ancestry"):
        integration.changed_worktree_paths(root, "e" * 40)


@pytest.mark.parametrize("scenario", ["undeclared_path", "released_during_git_read"])
def test_cli_check_fences_real_paths_and_final_ownership(monkeypatch, scenario):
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
    )
    lease = store.state["claims"]["work"]
    binding = {
        key: lease[key]
        for key in (
            "task_id",
            "owner",
            "session",
            "token",
            "generation",
            "snapshot_id",
        )
    }

    class CurrentTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    calls = [0]

    def paths(*_):
        calls[0] += 1
        if scenario == "undeclared_path":
            return ["outside.py"]
        if calls[0] == 2:
            revision, state = store.read()
            store.write(revision, coordination.release(state, **binding, now=NOW))
        return ["FHD/app/runtime.py"]

    monkeypatch.setattr(integration, "datetime", CurrentTime)
    monkeypatch.setattr(integration, "changed_worktree_paths", paths)
    args = SimpleNamespace(
        action="check",
        task="work",
        owner="owner",
        session="session",
        token="e" * 32,
        generation=lease["generation"],
        path=["FHD/app/runtime.py"],
    )
    with pytest.raises(coordination.CoordinationBlocked):
        integration.engineering_command(
            args, store=store, read=facts.read, read_threads=facts.read_threads, clock=lambda: NOW
        )
    assert len(store.writes) == int(scenario == "released_during_git_read")


@pytest.fixture
def independent_source_boundary(monkeypatch):
    """Lease unit tests isolate independent acceptance; real source gates have their own negatives."""
    collect = engineering_state.check_evidence

    def observation(*args, **kwargs):
        evidence = collect(*args, **kwargs)
        if not any(evidence[key] for key in ("missing", "failed", "pending")):
            evidence["status"] = "PASS"
        return evidence

    monkeypatch.setattr(engineering_state, "check_evidence", observation)
    monkeypatch.setattr(
        engineering_state,
        "integration_readiness",
        lambda snapshot, pull, receipt=None: None,
    )


@pytest.mark.parametrize("forged_ready", [False, True])
def test_green_checks_and_stored_success_cannot_replace_independent_receipt(
    forged_ready, independent_source_boundary
):
    facts = LeaseFacts()
    store = MemoryStateStore(facts.snapshot(), ready=False)
    if forged_ready:
        store.state["lifecycle"]["2"] = {
            "state": "READY_FOR_INTEGRATION",
            "head_sha": SHA,
            "proof": {"verified": True, "semantic_safety": {"status": "PASS"}},
        }
    with pytest.raises(coordination.CoordinationBlocked, match="lifecycle|independent"):
        with integration.integration_lease(
            2,
            SHA,
            dry_run=False,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: NOW,
        ):
            pytest.fail("unresolved receipt allowed a real write")
    assert not store.writes


def test_live_queue_keeps_raw_api_greens_blocked_without_independent_source():
    facts = LeaseFacts()
    snapshot = facts.snapshot()
    assert snapshot["pulls"][0]["checks"]["status"] == "BLOCKED"
    assert snapshot["pulls"][0]["checks"]["source_proof"] == "UNKNOWN"
    store = MemoryStateStore(snapshot, ready=False)
    with pytest.raises(coordination.CoordinationBlocked, match="lifecycle|independent"):
        with integration.integration_lease(
            2,
            SHA,
            dry_run=False,
            store=store,
            read=facts.read,
            read_threads=facts.read_threads,
            clock=lambda: NOW,
        ):
            pytest.fail("raw API green enabled integration")
    assert not store.writes


def test_release_failure_preserves_original_failure_and_clears_context(lease_environment):
    _, store, _, acquire = lease_environment
    with pytest.raises(ValueError, match="original work failed") as error:
        with acquire(2, SHA, dry_run=False):
            store.fail_read = True
            raise ValueError("original work failed")
    assert "Lease release also blocked" in "\n".join(error.value.__notes__)
    assert integration.check_integration_lease(2, SHA) == (False, "integration_lease_required")


def test_near_expiry_cannot_authorize_a_bounded_http_write(lease_environment):
    _, _, clock, acquire = lease_environment
    with acquire(2, SHA, dry_run=False):
        clock[0] += timedelta(seconds=260)
        valid, reason = integration.check_integration_lease(2, SHA)
        assert not valid and "bounded write interval" in reason


def test_direct_managed_branch_update_requires_same_live_lease(monkeypatch):
    client = sla.GitHubClient(integration.REPOSITORY, "fake")
    http = MagicMock()
    monkeypatch.setattr(client, "branch_update_client", http)
    assert client.update_pr_branch(2, SHA) == (False, "integration_lease_required")
    http.put.assert_not_called()
