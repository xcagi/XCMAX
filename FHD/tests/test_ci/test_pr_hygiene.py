"""Negative controls for the existing PR hygiene entry, using an injected GitHub API."""

from __future__ import annotations

import copy
import json
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from scripts.ci import para_pr_integration as integration
from scripts.ci import pr_hygiene as hygiene
from scripts.ci.para_pr_coordination import GitHubAPIError, snapshot_digest, validate_snapshot

NOW = datetime.now(UTC)
MAIN, HEAD, NEW, OLD = (char * 40 for char in "abcd")
REPOSITORY = "xcagi/XCMAX"
REPOSITORY_ID = 1262665373
ROOT = Path(__file__).resolve().parents[3]


def test_protection_credential_stays_on_the_read_only_branch_policy_endpoint(monkeypatch):
    def run(command, *, env, **_kwargs):
        is_protection_read = command[4] == "GET" and any(
            arg.endswith(("/branches/main/protection", "/protection/required_pull_request_reviews"))
            for arg in command
        )
        assert env["GH_TOKEN"] == ("protection-reader" if is_protection_read else "workflow-token")
        assert "RELEASE_PROTECTION_TOKEN" not in env
        return integration.subprocess.CompletedProcess(
            command, 0, "HTTP/2 200\nDate: Tue, 01 Dec 2026 00:00:00 GMT\n\n{}", ""
        )

    monkeypatch.setenv("GH_TOKEN", "workflow-token")
    monkeypatch.setenv("RELEASE_PROTECTION_TOKEN", "protection-reader")
    monkeypatch.setattr(integration.subprocess, "run", run)
    assert integration.github("branches/main/protection") == {}
    assert integration.github("branches/main/protection/required_pull_request_reviews") == {}
    assert integration.github("branches/main/protection", "PUT", {}) == {}


def pull(number=1, *, head="codex/active", base="main", head_sha=HEAD, state="open", merged=False):
    return {
        "number": number,
        "title": f"Preserve real work {number}",
        "author": "shared-account",
        "assignees": [],
        "labels": [],
        "github_state": state,
        "github_merged": merged,
        "head_sha": head_sha,
        "head_ref": head,
        "head_repository": REPOSITORY,
        "base_sha": MAIN if base == "main" else OLD,
        "base_ref": base,
        "base_repository": REPOSITORY,
        "updated_at": (NOW - timedelta(days=90)).isoformat(),
        "created_at": (NOW - timedelta(days=120)).isoformat(),
        "files": ["FHD/app/example.py"],
    }


def branch(name, sha=HEAD, *, protected=False):
    return {"name": name, "commit": {"sha": sha}, "protected": protected}


def raw_pull(row):
    return {
        "number": row["number"],
        "state": row["github_state"],
        "merged": row["github_merged"],
        "updated_at": row["updated_at"],
        "labels": [{"name": name} for name in row["labels"]],
        "assignees": [{"login": login} for login in row["assignees"]],
        "head": {
            "sha": row["head_sha"],
            "ref": row["head_ref"],
            "repo": {"full_name": row["head_repository"]},
        },
        "base": {
            "sha": row["base_sha"],
            "ref": row["base_ref"],
            "repo": {"full_name": row["base_repository"]},
        },
    }


class GitHub:
    def __init__(self, pulls=(), branches=(), ancestors=()):
        self.pulls = copy.deepcopy(list(pulls))
        self.branches = [branch("main", MAIN, protected=True), *copy.deepcopy(list(branches))]
        self.ancestors = set(ancestors)
        self.calls, self.writes = [], []
        self.labels = set(hygiene.LABELS)
        self.before_read = lambda path: None
        self.default_branch = "main"

    def snapshot(self):
        return {
            "schema_version": 1,
            "repository": REPOSITORY,
            "repository_id": REPOSITORY_ID,
            "main_sha": MAIN,
            "observed_at": NOW.isoformat(),
            "complete": True,
            "snapshot_id": "e" * 64,
            "pulls": copy.deepcopy(self.pulls),
            "blockers": [],
            "required_checks": [],
        }

    def read(self, path):
        self.calls.append(path)
        self.before_read(path)
        if path == "":
            return {
                "id": REPOSITORY_ID,
                "full_name": REPOSITORY,
                "default_branch": self.default_branch,
            }
        if path == "branches/main":
            return copy.deepcopy(next(row for row in self.branches if row["name"] == "main"))
        url = urlsplit(path)
        if url.path in {"branches", "pulls"}:
            offset = (int(parse_qs(url.query)["page"][0]) - 1) * 100
            values = (
                self.branches
                if url.path == "branches"
                else [raw_pull(row) for row in self.pulls if row["github_state"] == "open"]
            )
            return copy.deepcopy(values[offset : offset + 100])
        if path.startswith("pulls/"):
            return raw_pull(
                next(row for row in self.pulls if row["number"] == int(path.split("/")[1]))
            )
        if path.startswith("compare/"):
            source, target = path.removeprefix("compare/").split("...")
            assert target == MAIN
            return {
                "base_commit": {"sha": source},
                "merge_base_commit": {"sha": source if source in self.ancestors else OLD},
                "status": "ahead" if source in self.ancestors else "diverged",
            }
        if path.startswith("labels/"):
            name = path.split("/", 1)[1]
            if name not in self.labels:
                raise GitHubAPIError("label missing", status_code=404)
            return {"name": name}
        raise AssertionError(f"Unexpected API read: {path}")

    def write(self, path, *, method, body):
        # A regression which closes a PR, deletes a ref or comments fails here.
        assert method == "POST"
        assert path == "labels" or (path.startswith("issues/") and path.endswith("/labels"))
        self.writes.append((path, method, copy.deepcopy(body)))
        if path == "labels":
            self.labels.add(body["name"])
            return {"name": body["name"]}
        row = next(row for row in self.pulls if row["number"] == int(path.split("/")[1]))
        row["labels"] = sorted(set(row["labels"]) | set(body["labels"]))
        return [{"name": name} for name in row["labels"]]


def test_inactivity_only_requests_backlog_review_and_preserves_all_work():
    api = GitHub([pull()], [branch("codex/active"), branch("devfleet/old-unmerged", NEW)])
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    assert report["pulls"][0]["idle_days"] == 90
    assert "governance-backlog" in report["pulls"][0]["advisory_labels"]
    assert report["pulls"][0]["closure_status"] == "BLOCKED"
    assert all(row["action"] == "RETAIN" for row in report["branches"])
    assert not report["automatic_close"] and not report["automatic_branch_delete"]
    assert api.writes == [] and api.pulls[0]["github_state"] == "open"


def test_open_stacked_pr_protects_both_head_and_integration_base():
    api = GitHub(
        [pull(base="codex/integration")],
        [
            branch("codex/active"),
            branch("codex/integration", OLD),
        ],
        ancestors=[HEAD, OLD],
    )
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    by_name = {row["name"]: row for row in report["branches"]}
    assert by_name["codex/active"]["open_pr_references"] == [{"pr": 1, "side": "head"}]
    assert by_name["codex/integration"]["open_pr_references"] == [{"pr": 1, "side": "base"}]
    assert all(row["review_candidate"] is False for row in report["branches"])
    assert not any(path.startswith("compare/") for path in api.calls)


@pytest.mark.parametrize(
    "name,protected,is_default",
    [
        ("develop", False, False),
        ("release", False, False),
        ("release/1.2", False, False),
        ("automation/engineering-state", False, False),
        ("protected-by-rules", True, False),
        ("custom-default", False, True),
    ],
)
def test_system_default_and_repository_protected_branches_are_retained(name, protected, is_default):
    api = GitHub(branches=[branch(name, protected=protected)], ancestors=[HEAD])
    if is_default:
        api.default_branch = name
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    row = next(row for row in report["branches"] if row["name"] == name)
    assert row["reason"] == "protected_branch" and row["review_candidate"] is False
    assert not any(path.startswith("compare/") for path in api.calls)


def test_previously_merged_branch_name_cannot_discard_its_new_head():
    api = GitHub(
        [pull(state="closed", merged=True, head_sha=OLD)],
        [branch("codex/active", NEW)],
        ancestors=[OLD],
    )
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    row = next(row for row in report["branches"] if row["name"] == "codex/active")
    assert row["head_sha"] == NEW and row["main_ancestor"] == "FAIL"
    assert row["review_candidate"] is False and api.writes == []
    assert f"compare/{NEW}...{MAIN}" in api.calls


def test_merged_to_parent_is_not_a_main_inclusion_receipt():
    api = GitHub([pull(state="closed", merged=True, base="codex/parent")], [branch("codex/active")])
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    row = next(row for row in report["branches"] if row["name"] == "codex/active")
    assert row["main_ancestor"] == "FAIL" and row["closure_status"] == "BLOCKED"


def test_main_ancestry_is_only_a_review_candidate_not_verified_closure():
    api = GitHub(branches=[branch("codex/included")], ancestors=[HEAD])
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    row = next(row for row in report["branches"] if row["name"] == "codex/included")
    assert row["main_ancestor"] == "PASS" and row["review_candidate"] is True
    assert row["action"] == "RETAIN" and row["closure_status"] == "BLOCKED"
    assert row["reason"] == "main_verification_and_writer_fencing_required"
    assert api.writes == []


def test_unobserved_ancestry_remains_blocked_when_read_budget_is_exhausted():
    api = GitHub(branches=[branch("codex/unobserved")])
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW, ancestry_budget=0)
    row = next(row for row in report["branches"] if row["name"] == "codex/unobserved")
    assert row["reason"] == "ancestry_budget_exhausted" and row["main_ancestor"] == "BLOCKED"
    assert report["ancestry_reads"] == 0


@pytest.mark.parametrize(
    "fault", ["foreign-base", "missing-base", "missing-ancestor", "contradiction"]
)
def test_incomplete_or_inconsistent_compare_cannot_prove_main_inclusion(fault):
    api = GitHub(branches=[branch("codex/candidate")], ancestors=[HEAD])

    def incomplete(path):
        value = api.read(path)
        if path.startswith("compare/"):
            if fault == "foreign-base":
                value["base_commit"]["sha"] = NEW
            elif fault == "missing-base":
                value["base_commit"] = None
            elif fault == "missing-ancestor":
                value.pop("merge_base_commit")
            else:
                value["merge_base_commit"]["sha"] = OLD
        return value

    with pytest.raises(ValueError, match="comparison"):
        hygiene.analyze(api.snapshot(), incomplete, now=NOW)
    assert api.writes == []


@pytest.mark.parametrize("change", ["new-pr", "pr-head", "pr-base", "branch-head", "protection"])
def test_changes_during_observation_block_advisory_updates(change):
    api = GitHub([pull()], [branch("codex/active")])
    snapshot = api.snapshot()
    branch_reads = 0

    def change_during_read(path):
        nonlocal branch_reads
        if path.startswith("branches?"):
            branch_reads += 1
            if branch_reads == 2:
                if change == "branch-head":
                    api.branches[1]["commit"]["sha"] = NEW
                if change == "protection":
                    api.branches[1]["protected"] = True
        if path.startswith("pulls?state=open"):
            if change == "new-pr":
                api.pulls.append(pull(2, base="codex/active"))
            if change == "pr-head":
                api.pulls[0]["head_sha"] = NEW
            if change == "pr-base":
                api.pulls[0]["base_ref"] = "codex/new-parent"

    api.before_read = change_during_read
    with pytest.raises(ValueError, match="changed"):
        hygiene.analyze(snapshot, api.read, now=NOW)
    assert api.writes == []


@pytest.mark.parametrize("fault", ["main", "stale", "future", "incomplete"])
def test_unknown_or_stale_shared_state_cannot_authorize_hygiene(fault):
    api = GitHub()
    snapshot = api.snapshot()
    if fault == "main":
        api.branches[0]["commit"]["sha"] = NEW
    elif fault in {"stale", "future"}:
        delta = -301 if fault == "stale" else 60
        snapshot["observed_at"] = (NOW + timedelta(seconds=delta)).isoformat()
    else:
        snapshot["complete"] = False
    with pytest.raises(ValueError):
        hygiene.analyze(snapshot, api.read, now=NOW)
    assert api.writes == []


def test_branch_pagination_is_complete_before_any_label_write():
    api = GitHub(branches=[branch(f"release/{number}") for number in range(101)])
    report = hygiene.analyze(api.snapshot(), api.read, now=NOW)
    assert len(report["branches"]) == 102
    assert api.calls.count("branches?per_page=100&page=2") == 2
    assert api.writes == []


@pytest.mark.parametrize("failure", ["permission", "duplicate", "invalid", "limit"])
def test_partial_or_duplicate_pages_never_turn_into_empty_success(monkeypatch, failure):
    api = GitHub(branches=[branch(f"release/{number}") for number in range(100)])
    original = api.read
    if failure == "limit":
        monkeypatch.setattr(hygiene, "MAX_PAGES", 1)

    def broken(path):
        if path == "branches?per_page=100&page=2":
            if failure == "permission":
                raise GitHubAPIError("permission denied", status_code=403)
            if failure == "duplicate":
                return [branch("main", MAIN, protected=True)]
            if failure == "invalid":
                return None
        return original(path)

    with pytest.raises((GitHubAPIError, ValueError)):
        hygiene.analyze(api.snapshot(), broken, now=NOW)
    assert api.writes == []


def test_advisory_labels_are_idempotent_and_no_comment_close_or_delete_exists():
    api = GitHub([pull()], [branch("codex/active")])
    for _ in range(2):
        snapshot = api.snapshot()
        report = hygiene.analyze(snapshot, api.read, now=NOW)
        hygiene.apply_labels(report, snapshot, api.read, api.write, now=NOW)
    assert api.writes == [
        ("issues/1/labels", "POST", {"labels": ["governance-backlog", "unclaimed"]})
    ]
    assert api.pulls[0]["github_state"] == "open"


def test_missing_backlog_label_is_created_once_without_overwriting_existing_labels():
    api = GitHub([pull()], [branch("codex/active")])
    api.labels.remove("governance-backlog")
    for _ in range(2):
        snapshot = api.snapshot()
        report = hygiene.analyze(snapshot, api.read, now=NOW)
        hygiene.apply_labels(report, snapshot, api.read, api.write, now=NOW)
    assert len([write for write in api.writes if write[0] == "labels"]) == 1
    assert len([write for write in api.writes if write[0] == "issues/1/labels"]) == 1


@pytest.mark.parametrize("change", ["closed", "head", "main", "recent-activity"])
def test_latest_pr_and_main_are_rechecked_before_advisory_label_write(change):
    api = GitHub([pull()], [branch("codex/active")])
    snapshot = api.snapshot()
    report = hygiene.analyze(snapshot, api.read, now=NOW)
    if change == "closed":
        api.pulls[0]["github_state"] = "closed"
    elif change == "head":
        api.pulls[0]["head_sha"] = NEW
    elif change == "main":
        api.branches[0]["commit"]["sha"] = NEW
    else:
        api.pulls[0]["updated_at"] = NOW.isoformat()
    with pytest.raises(ValueError, match="changed"):
        hygiene.apply_labels(report, snapshot, api.read, api.write, now=NOW)
    assert api.writes == []


def test_cli_records_failed_collection_as_blocked_without_inventing_empty_inventory(tmp_path):
    api = GitHub()
    output = tmp_path / "blocked.json"

    def broken_collection(*args):
        raise GitHubAPIError("rate limit", status_code=429)

    assert (
        hygiene.main(
            ["--apply-labels", "--output", str(output)],
            read=api.read,
            read_threads=lambda _: [],
            collect=broken_collection,
            write=api.write,
        )
        == 1
    )
    result = json.loads(output.read_text())
    assert result["status"] == "BLOCKED" and result["complete"] is False
    assert "pulls" not in result and "branches" not in result
    assert api.writes == []


def test_cli_records_expired_shared_snapshot_as_blocked(tmp_path):
    api = GitHub()
    output = tmp_path / "expired-snapshot.json"
    snapshot = api.snapshot()
    snapshot["observed_at"] = (NOW - timedelta(seconds=301)).isoformat()
    snapshot["snapshot_id"] = snapshot_digest(snapshot)

    def expired_collection(*args):
        # Use the actual shared validator's error, as the collector does.
        validate_snapshot(snapshot, now=NOW, require_complete=True)
        return snapshot

    assert (
        hygiene.main(
            ["--apply-labels", "--output", str(output)],
            read=api.read,
            read_threads=lambda _: [],
            collect=expired_collection,
            write=api.write,
        )
        == 1
    )
    result = json.loads(output.read_text())
    assert result["status"] == "BLOCKED" and result["complete"] is False
    assert result["reason"] == "snapshot is stale or from the future"
    assert "pulls" not in result and "branches" not in result
    assert result["automatic_close"] is False and result["automatic_branch_delete"] is False
    assert api.calls == [] and api.writes == []


@pytest.mark.parametrize(
    "relative", ["FHD/.github/workflows/pr-hygiene.yml", ".github/workflows/fhd-pr-hygiene.yml"]
)
def test_workflow_reduces_write_permissions_and_preserves_readback_artifact(relative):
    workflow = yaml.load((ROOT / relative).read_text(), Loader=yaml.BaseLoader)
    read_permissions = {
        "contents": "read",
        "pull-requests": "read",
        "checks": "read",
        "statuses": "read",
        "issues": "read",
    }
    assert workflow["permissions"] == read_permissions
    assert set(workflow["jobs"]) == {"refresh-engineering-state", "pr-hygiene"}
    refresh, hygiene_job = (
        workflow["jobs"]["refresh-engineering-state"],
        workflow["jobs"]["pr-hygiene"],
    )
    assert refresh["permissions"] == {**read_permissions, "contents": "write"}
    assert hygiene_job["permissions"] == {**read_permissions, "issues": "write"}
    assert hygiene_job["needs"] == "refresh-engineering-state"
    for name, job in workflow["jobs"].items():
        assert job["if"] == (
            "github.repository == 'xcagi/XCMAX' && "
            "(github.event_name == 'pull_request_target' || github.ref == 'refs/heads/main')"
        )
        assert "continue-on-error" not in job and not job["if"].startswith("always()")
        checkouts = [step for step in job["steps"] if "actions/checkout@" in step.get("uses", "")]
        assert len(checkouts) == 1
        assert checkouts[0]["uses"] == "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
        assert checkouts[0]["with"] == {
            "repository": REPOSITORY,
            "ref": "main",
            "persist-credentials": "false",
        }
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        assert "DELETE" not in commands and '"state": "closed"' not in commands
        assert "github.event." not in commands and "|| true" not in commands
        assert all("continue-on-error" not in step for step in job["steps"])
        upload = next(step for step in job["steps"] if "upload-artifact@" in step.get("uses", ""))
        assert upload["if"] == "always()" and upload["with"]["if-no-files-found"] == "error"
        filename = "engineering-state" if name == "refresh-engineering-state" else "pr-hygiene"
        assert upload["with"]["path"] == "${{ runner.temp }}/" + filename + ".json"
    refresh_commands = "\n".join(step.get("run", "") for step in refresh["steps"])
    assert "para_pr_integration.py refresh --initialize" in refresh_commands
    assert '--output "${RUNNER_TEMP}/engineering-state.json"' in refresh_commands
    hygiene_commands = "\n".join(step.get("run", "") for step in hygiene_job["steps"])
    assert "pr_hygiene.py --apply-labels" in hygiene_commands


def test_workflow_refreshes_scheduled_and_stacked_pr_events_without_pr_code():
    source = (ROOT / "FHD/.github/workflows/pr-hygiene.yml").read_text()
    workflow = yaml.load(source, Loader=yaml.BaseLoader)
    assert workflow["on"]["schedule"] == [{"cron": "*/15 * * * *"}]
    assert workflow["on"]["pull_request_target"] == {
        "types": ["opened", "reopened", "synchronize", "edited", "ready_for_review", "closed"]
    }
    assert "workflow_dispatch" in workflow["on"] and "pull_request" not in workflow["on"]
    assert workflow["concurrency"] == {"group": "pr-hygiene", "cancel-in-progress": "false"}
    assert "github.event.pull_request" not in source


def test_hygiene_root_mirror_is_generated_by_the_existing_publisher():
    publisher = runpy.run_path(str(ROOT / "scripts/dev/publish_ci_workflows_to_root.py"))
    name, expected = publisher["_render_fhd"](ROOT / "FHD/.github/workflows/pr-hygiene.yml")
    assert name == "fhd-pr-hygiene.yml"
    assert (ROOT / ".github/workflows" / name).read_text() == expected
