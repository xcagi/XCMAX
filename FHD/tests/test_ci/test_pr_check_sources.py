"""PR source attribution reuses the required-check analyzer, without merge authority."""

import copy
import unittest
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.ci import para_pr_state as facts
from scripts.ci.measure_required_checks import collect_pr_checks
from tests.test_ci.test_para_pr_state import (
    CHILD,
    HEAD,
    MAIN,
    NOW,
    REQUIRED,
)
from tests.test_ci.test_para_pr_state import (
    GitHubFacts as StateFacts,
)
from tests.test_ci.test_required_check_metrics import snapshot, timestamp


class GitHubFacts(StateFacts):
    def __init__(self):
        super().__init__()
        self.checks, self.workflows, self.jobs, self.registry = {}, {}, {}, {}
        self.attempts, self.contents = {}, {}
        self.add_execution(1, run_id=1001, check_id=20, suite_id=101)
        self.add_execution(2, run_id=1002, check_id=21, suite_id=102)

    def add_execution(self, number, *, run_id, check_id, suite_id, attempt=1, workflow_id=301):
        pull = self.pulls[number]
        association = {key: copy.deepcopy(pull[key]) for key in ("number", "id", "head", "base")}
        path = ".github/workflows/fhd-ci-cd.yml"
        start = NOW.replace(hour=11, minute=59).isoformat()
        check = {
            "id": check_id,
            "head_sha": pull["head"]["sha"],
            "name": "backend-test",
            "app": {"id": 15368},
            "status": "completed",
            "conclusion": "success",
            "completed_at": NOW.isoformat(),
            "check_suite": {"id": suite_id},
            "pull_requests": [association],
            "details_url": f"https://github.com/{facts.REPOSITORY}/actions/runs/{run_id}/job/{check_id}",
        }
        self.checks.setdefault(check["head_sha"], []).append(check)
        self.workflows[run_id] = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": path,
            "event": "pull_request",
            "head_sha": check["head_sha"],
            "head_branch": pull["head"]["ref"],
            "check_suite_id": suite_id,
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": "success",
            "pull_requests": [copy.deepcopy(association)],
            "repository": copy.deepcopy(self.repo),
            "head_repository": copy.deepcopy(pull["head"]["repo"]),
            "created_at": start,
            "updated_at": NOW.isoformat(),
        }
        self.registry[workflow_id] = {"id": workflow_id, "path": path, "state": "active"}
        self.jobs[run_id] = [self.job(check, run_id, attempt)]
        return check

    def job(self, check, run_id, attempt):
        return {
            "id": check["id"],
            "run_id": run_id,
            "run_attempt": attempt,
            "head_sha": check["head_sha"],
            "name": check["name"],
            "check_run_url": f"https://api.github.com/repos/{facts.REPOSITORY}/check-runs/{check['id']}",
            "started_at": NOW.replace(hour=11, minute=59).isoformat(),
            "completed_at": NOW.isoformat(),
            "runner_id": 1,
            "runner_name": "original-runner",
            "steps": [],
        }

    def evidence(self, number=1):
        return facts.check_evidence(
            self.read,
            self.pulls[number]["head"]["sha"],
            REQUIRED,
            pull=self.pulls[number],
            verify_runs=True,
            main_sha=self.branch["commit"]["sha"],
        )

    def read(self, path, method="GET", body=None):
        assert method == "GET", "fact collection must not mutate GitHub"
        url = urlsplit(path)
        route, query = url.path, parse_qs(url.query)
        page = int(query.get("page", [1])[0])
        if route.startswith("commits/") and route.endswith("/check-runs"):
            rows = self.checks.get(route.split("/")[1], [])
            return {
                "total_count": len(rows),
                "check_runs": copy.deepcopy(rows[(page - 1) * 100 : page * 100]),
            }
        if route == "actions/runs":
            rows = [
                run for run in self.workflows.values() if run["head_sha"] == query["head_sha"][0]
            ]
            return {
                "total_count": len(rows),
                "workflow_runs": copy.deepcopy(rows[(page - 1) * 100 : page * 100]),
            }
        if route.startswith("actions/workflows/"):
            return copy.deepcopy(self.registry[int(route.split("/")[2])])
        if route.startswith("actions/runs/"):
            parts = route.split("/")
            run_id = int(parts[2])
            if len(parts) == 3:
                return copy.deepcopy(self.workflows[run_id])
            if parts[3] == "attempts":
                return copy.deepcopy(
                    self.attempts.get((run_id, int(parts[4])), self.workflows[run_id])
                )
            if parts[3] == "jobs":
                checks = {row["id"]: row for rows in self.checks.values() for row in rows}
                rows = copy.deepcopy(self.jobs[run_id])
                for row in rows:
                    check = checks.get(row["id"], {})
                    for field in ("status", "conclusion"):
                        row.setdefault(field, check.get(field))
                return {"total_count": len(rows), "jobs": rows[(page - 1) * 100 : page * 100]}
        if route.startswith("contents/"):
            return copy.deepcopy(
                self.contents.get(
                    (route.removeprefix("contents/"), query["ref"][0]),
                    {"type": "file", "sha": "e" * 40},
                )
            )
        return super().read(path, method, body)


class PRCheckCollectionTests(unittest.TestCase):
    def setUp(self):
        self.data = snapshot()
        self.repo = {"id": 44, "full_name": "owner/repo"}
        self.pull = {
            "number": 7,
            "id": 70,
            "head": {"sha": "a" * 40, "ref": "feature", "repo": self.repo},
            "base": {"sha": "b" * 40, "ref": "main", "repo": self.repo},
        }
        self.attempts = {}
        self.runs = {row["id"]: row for row in self.data["runs"]}
        for run in self.runs.values():
            run.update(
                repository=copy.deepcopy(self.repo),
                head_repository=copy.deepcopy(self.repo),
                head_branch="feature",
                pull_requests=[copy.deepcopy(self.pull)],
                workflow_id=500 + run["id"],
                path=f".github/workflows/check-{run['id']}.yml",
                status="completed",
                conclusion="success",
                updated_at=timestamp(200),
            )
        self.checks = self.data["checks"]["check_runs"]
        for check in self.checks:
            check["pull_requests"] = [copy.deepcopy(self.pull)]
            run_id = check["check_suite"]["id"] - 100
            check["details_url"] = (
                f"https://github.com/owner/repo/actions/runs/{run_id}/job/{check['id']}"
            )
        self.jobs = {
            run_id: [
                job
                for group in self.data["jobs"]
                for job in group["jobs"]
                if job["run_id"] == run_id
            ]
            for run_id in self.runs
        }
        self.calls = []
        self.statuses = []
        self.on_read = None

    def api(self, path):
        self.calls.append(path)
        if self.on_read:
            self.on_read(path)
        if not path:
            return copy.deepcopy(self.repo)
        if path == "pulls/7":
            return copy.deepcopy(self.pull)
        if path == "branches/main":
            return {"commit": {"sha": "b" * 40}}
        if path.startswith("contents/"):
            return {"type": "file", "sha": "e" * 40}
        parts = path.split("/")
        identity = int(parts[2])
        if parts[1] == "workflows":
            run = next(row for row in self.runs.values() if row["workflow_id"] == identity)
            return {"id": identity, "path": run["path"], "state": "active"}
        if len(parts) > 3 and parts[3] == "attempts":
            return copy.deepcopy(self.attempts.get((identity, int(parts[4])), self.runs[identity]))
        return copy.deepcopy(self.runs[identity])

    def pages(self, path, *, key=None):
        self.calls.append(path)
        if path.startswith("commits/"):
            return copy.deepcopy(self.checks if key else self.statuses)
        if path.startswith("actions/runs?"):
            return copy.deepcopy(list(self.runs.values()))
        return copy.deepcopy(self.jobs[int(path.split("/")[2])])

    def collect(self, **options):
        return collect_pr_checks(
            "owner/repo",
            "a" * 40,
            self.data["required"]["checks"],
            api=self.api,
            paginate=self.pages,
            number=7,
            base_sha="b" * 40,
            **options,
        )

    def test_check_association_cannot_inherit_an_unrelated_runs_success(self):
        self.checks[0]["pull_requests"][0]["number"] = 8
        result = self.collect(verify_runs=True)
        self.assertNotEqual(result["observation"]["status"], "success")

    def test_repository_name_cannot_mask_a_different_stable_run_id(self):
        self.runs[1]["repository"]["id"] = 45
        result = self.collect(verify_runs=True)
        self.assertNotEqual(result["observation"]["status"], "success")

    def test_legacy_status_id_alone_cannot_prove_supersession(self):
        self.statuses = [
            {"id": 1, "context": "legacy", "state": "failure"},
            {"id": 2, "context": "legacy", "state": "success"},
        ]
        result = self.collect(verify_runs=True)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(len(result["commit_statuses"]), 2)

    def test_bulk_observation_makes_no_actions_requests_or_source_claim(self):
        report = self.collect()
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["source_proof"], "UNKNOWN")
        self.assertFalse(report["test_source_sha_verified"])
        self.assertFalse(any(path.startswith("actions/") for path in self.calls))

    def test_exact_run_observation_still_needs_independent_source_proof(self):
        report = self.collect(verify_runs=True)
        self.assertEqual(report["observation"]["status"], "success")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertFalse(report["observation"]["test_source_sha_verified"])
        self.assertEqual({r["id"] for r in report["observation"]["workflows"]}, set(self.runs))

    def test_foreign_pr_and_old_base_never_supply_current_success(self):
        for fault in ("pr", "base", "head", "event", "workflow", "path", "suite", "attempt"):
            with self.subTest(fault=fault):
                self.setUp()
                run = self.runs[1]
                if fault == "pr":
                    run["pull_requests"][0]["number"] = 8
                elif fault == "base":
                    run["pull_requests"][0]["base"]["sha"] = "c" * 40
                elif fault == "head":
                    run["pull_requests"][0]["head"]["sha"] = "c" * 40
                elif fault == "event":
                    run["event"] = "push"
                elif fault == "workflow":
                    run["workflow_id"] = True
                elif fault == "path":
                    run["path"] = "untrusted/tool.yml"
                elif fault == "suite":
                    run["check_suite_id"] = 999
                else:
                    run["run_attempt"] = True
                result = self.collect(verify_runs=True)
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(result["observation"]["status"], "invalid")

    def test_larger_foreign_success_cannot_hide_target_failure(self):
        check = self.checks[0]
        check["conclusion"] = "failure"
        self.jobs[1][0]["conclusion"] = "failure"
        self.checks.append(
            {
                **copy.deepcopy(check),
                "id": 9999,
                "conclusion": "success",
                "check_suite": {"id": 2002},
                "details_url": "https://github.com/owner/repo/actions/runs/99/job/9999",
            }
        )
        result = self.collect(verify_runs=True)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("ambiguous", result["observation"]["issues"][0])
        self.assertEqual(result["runs"][0]["conclusion"], "failure")
        self.assertTrue(any(path.startswith("actions/") for path in self.calls))
        self.assertIn(self.checks[0]["name"], result["failed"])

    def test_independent_same_head_runs_need_supersession_proof(self):
        duplicate = copy.deepcopy(self.checks[0])
        duplicate.update(id=9999, check_suite={"id": 2002})
        duplicate["details_url"] = "https://github.com/owner/repo/actions/runs/99/job/9999"
        self.checks.append(duplicate)
        result = self.collect(verify_runs=True)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("ambiguous", result["observation"]["issues"][0])

    def test_legal_rerun_replaces_old_attempt_only_inside_the_same_run(self):
        self.runs[1]["run_attempt"] = 2
        for check in list(self.checks):
            if check["check_suite"]["id"] != 101:
                continue
            job = next(row for row in self.jobs[1] if row["id"] == check["id"])
            old_check, old_job = copy.deepcopy(check), copy.deepcopy(job)
            check["id"] += 10000
            check["details_url"] = f"https://github.com/owner/repo/actions/runs/1/job/{check['id']}"
            job.update(
                id=check["id"],
                run_attempt=2,
                check_run_url=f"https://api.github.com/repos/owner/repo/check-runs/{check['id']}",
            )
            old_check["conclusion"] = old_job["conclusion"] = "failure"
            self.checks.append(old_check)
            self.jobs[1].append(old_job)
        result = self.collect(verify_runs=True)
        self.assertEqual(result["observation"]["status"], "success")
        self.assertEqual(len(result["observation"]["ignored_old_attempt_check_ids"]), 3)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["status"], "BLOCKED")
        self.jobs[1] = [row for row in self.jobs[1] if row["run_attempt"] == 2]
        self.assertEqual(self.collect(verify_runs=True)["observation"]["status"], "incomplete")

    def test_foreign_url_is_never_followed_and_unknown_owner_is_blocked(self):
        for url in (
            None,
            "https://evil.example/owner/repo/actions/runs/1/job/1000",
            "https://github.com/other/repo/actions/runs/1/job/1000",
        ):
            with self.subTest(url=url):
                self.checks[0]["details_url"] = url
                result = self.collect(verify_runs=True)
                self.assertEqual(result["status"], "BLOCKED")
                self.assertFalse(any(path.startswith("actions/") for path in self.calls))

    def test_run_attempt_drift_during_jobs_read_blocks_observation(self):
        reads = 0

        def drift(path):
            nonlocal reads
            if path == "actions/runs/1":
                reads += 1
                if reads == 2:
                    self.runs[1]["run_attempt"] = 2

        self.on_read = drift
        result = self.collect(verify_runs=True)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("changed", result["observation"]["issues"][0])

    def test_live_pr_associations_and_run_title_do_not_attest_checkout_source(self):
        for run in self.runs.values():
            run.update(display_title="CI/CD " + "c" * 40, test_source_sha_verified=True)
        result = self.collect(verify_runs=True)
        self.assertEqual(result["observation"]["status"], "success")
        self.assertEqual(result["source_proof"], "UNKNOWN")
        self.assertEqual(result["status"], "BLOCKED")

    def test_missing_job_pages_do_not_become_an_empty_successful_run(self):
        def unavailable(path, *, key=None):
            if path.startswith("actions/"):
                raise RuntimeError("incomplete jobs pagination")
            return self.pages(path, key=key)

        result = collect_pr_checks(
            "owner/repo",
            "a" * 40,
            self.data["required"]["checks"],
            api=self.api,
            paginate=unavailable,
            number=7,
            base_sha="b" * 40,
            verify_runs=True,
        )
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("incomplete jobs", result["observation"]["issues"][0])
        self.assertEqual(len(result["runs"]), len(self.checks))


@pytest.mark.parametrize("foreign", ["pr", "base"])
def test_explicit_foreign_ci_identity_cannot_pass_for_target_pull(foreign):
    source = GitHubFacts()
    association = copy.deepcopy(source.pulls[1])
    if foreign == "pr":
        association["number"] = 999
    else:
        association["base"]["sha"] = "f" * 40
    check = source.checks[HEAD][0]
    check["pull_requests"] = [association]
    check["check_suite"] = {"id": 101, "pull_requests": [association]}
    assert source.evidence()["attribution_status"] != "PASS"


def test_foreign_higher_check_id_cannot_replace_target_failure():
    source = GitHubFacts()
    current = source.checks[HEAD][0]
    current.update(
        conclusion="failure",
        pull_requests=[copy.deepcopy(source.pulls[1])],
        check_suite={"id": 101},
    )
    foreign = copy.deepcopy(current)
    foreign.update(id=900, conclusion="success", check_suite={"id": 102})
    foreign["pull_requests"][0]["number"] = 999
    source.checks[HEAD].append(foreign)
    assert source.evidence()["attribution_status"] == "FAIL"


def test_ci_pass_retains_original_source_and_does_not_claim_independent_acceptance():
    result = GitHubFacts().evidence()
    assert result["attribution_status"] == "PASS"
    assert result["status"] == "BLOCKED"
    assert result["observation"]["status"] == "success"
    assert (result["source_pr"], result["head_sha"], result["base_sha"], result["main_sha"]) == (
        1,
        HEAD,
        MAIN,
        MAIN,
    )
    assert result["independent_verification"] == "BLOCKED"
    assert result["test_source_sha_verified"] is False
    source = result["sources"][0]
    assert (
        source["run_id"],
        source["run_attempt"],
        source["check_suite_id"],
        source["workflow_id"],
    ) == (1001, 1, 101, 301)
    assert source["workflow_path"] == ".github/workflows/fhd-ci-cd.yml"
    assert source["workflow_blob_sha"] == "e" * 40
    assert source["checks"][0]["check_run_id"] == source["jobs"][0]["id"] == 20
    assert (
        source["jobs"][0]["check_run_url"]
        == f"https://api.github.com/repos/{facts.REPOSITORY}/check-runs/20"
    )
    assert result["runs"][0]["pull_requests"][0]["number"] == 1


def test_bare_sha_and_check_name_are_not_target_authorization():
    source = GitHubFacts()
    result = facts.check_evidence(source.read, HEAD, REQUIRED)
    assert result["attribution_status"] == "BLOCKED" and result["sources"] == []


@pytest.mark.parametrize("association", [None, [], [{}, {}], [{}]])
def test_missing_or_ambiguous_check_association_is_blocked(association):
    source = GitHubFacts()
    source.checks[HEAD][0]["pull_requests"] = association
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize("where", ["run", "check_suite"])
@pytest.mark.parametrize("field", ["number", "base", "head_repository"])
def test_each_original_ci_association_must_bind_the_target(where, field):
    source = GitHubFacts()
    foreign = copy.deepcopy(source.workflows[1001]["pull_requests"])
    if field == "number":
        foreign[0]["number"] = 9
    elif field == "base":
        foreign[0]["base"]["sha"] = "f" * 40
    else:
        foreign[0]["head"]["repo"]["id"] = 9
    if where == "run":
        source.workflows[1001]["pull_requests"] = foreign
    else:
        source.checks[HEAD][0]["check_suite"]["pull_requests"] = foreign
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", True),
        ("workflow_id", True),
        ("run_attempt", 0),
        ("run_attempt", True),
        ("event", "pull_request_target"),
        ("head_branch", "another-branch"),
        ("head_sha", CHILD),
        ("check_suite_id", 999),
        ("path", "../untrusted.yml"),
    ],
)
def test_invalid_run_identity_cannot_certify_checks(field, value):
    source = GitHubFacts()
    source.workflows[1001][field] = value
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize(
    "which,field,value",
    [
        ("repository", "id", 9),
        ("repository", "full_name", "elsewhere/repo"),
        ("head_repository", "id", 9),
    ],
)
def test_workflow_repository_identity_is_live_evidence(which, field, value):
    source = GitHubFacts()
    source.workflows[1001][which][field] = value
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 999),
        ("path", ".github/workflows/other.yml"),
        ("state", "disabled_manually"),
    ],
)
def test_required_workflow_registration_must_match_original_run(field, value):
    source = GitHubFacts()
    source.registry[301][field] = value
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize(
    "ref,content",
    [
        (HEAD, {"type": "file", "sha": "f" * 40}),
        (MAIN, {"type": "symlink", "sha": "e" * 40}),
        (MAIN, {"type": "file", "sha": None}),
    ],
)
def test_workflow_blob_cannot_be_missing_redirected_or_changed_by_candidate(ref, content):
    source = GitHubFacts()
    source.contents[(".github/workflows/fhd-ci-cd.yml", ref)] = content
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", 1002),
        ("run_attempt", 0),
        ("run_attempt", 2),
        ("head_sha", CHILD),
        ("id", True),
        ("run_id", True),
        ("run_attempt", True),
        ("name", "another-test"),
        ("status", "queued"),
        ("conclusion", "failure"),
        ("check_run_url", "https://api.github.com/repos/elsewhere/repo/check-runs/20"),
        ("check_run_url", f"https://api.github.com/repos/{facts.REPOSITORY}/check-runs/999"),
    ],
)
def test_original_job_cannot_be_rebound_to_successful_check(field, value):
    source = GitHubFacts()
    source.jobs[1001][0][field] = value
    assert source.evidence()["attribution_status"] == "BLOCKED"


def test_original_attempt_endpoint_must_agree_with_current_run():
    source = GitHubFacts()
    source.attempts[(1001, 1)] = {**source.workflows[1001], "run_attempt": 2}
    assert source.evidence()["attribution_status"] == "BLOCKED"


def rerun(source, *, conclusion="success", check_id=19):
    old = source.checks[HEAD][0]
    current = {**copy.deepcopy(old), "id": check_id, "conclusion": conclusion}
    current["details_url"] = (
        f"https://github.com/{facts.REPOSITORY}/actions/runs/1001/job/{check_id}"
    )
    source.checks[HEAD].append(current)
    source.jobs[1001].append(source.job(current, 1001, 2))
    source.workflows[1001]["run_attempt"] = 2
    source.workflows[1001]["conclusion"] = conclusion
    return current


def test_proved_same_execution_later_attempt_can_replace_old_failure():
    source = GitHubFacts()
    source.checks[HEAD][0]["conclusion"] = "failure"
    rerun(source)
    result = source.evidence()
    assert result["attribution_status"] == "PASS"
    assert result["ignored_old_attempt_check_ids"] == [20]
    assert result["sources"][0]["checks"][0]["check_run_id"] == 19
    assert result["sources"][0]["checks"][0]["run_attempt"] == 2


def test_larger_id_old_success_cannot_override_lower_id_current_attempt_failure():
    source = GitHubFacts()
    rerun(source, conclusion="failure")
    result = source.evidence()
    assert result["attribution_status"] == "FAIL" and result["failed"] == ["backend-test"]
    assert result["ignored_old_attempt_check_ids"] == [20]


def test_pending_same_run_rerun_does_not_reuse_old_green():
    source = GitHubFacts()
    current = rerun(source, conclusion=None)
    current.update(status="queued", completed_at=None)
    source.workflows[1001].update(status="queued", conclusion=None)
    assert source.evidence()["attribution_status"] == "BLOCKED"


def test_old_attempt_requires_original_job_mapping_before_it_can_be_ignored():
    source = GitHubFacts()
    source.checks[HEAD][0]["conclusion"] = "failure"
    rerun(source)
    source.jobs[1001].pop(0)
    assert source.evidence()["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize("old_conclusion,expected", [("failure", "FAIL"), ("success", "BLOCKED")])
def test_distinct_execution_cannot_be_claimed_as_a_same_run_retry(old_conclusion, expected):
    source = GitHubFacts()
    source.checks[HEAD][0]["conclusion"] = old_conclusion
    source.add_execution(1, run_id=1900, check_id=900, suite_id=190)
    result = source.evidence()
    assert result["attribution_status"] == expected
    assert result["ignored_old_attempt_check_ids"] == []


def test_missing_attempt_identity_does_not_fall_back_to_largest_check_id():
    source = GitHubFacts()
    source.checks[HEAD][0]["conclusion"] = "failure"
    rerun(source, check_id=900)
    del source.jobs[1001][0]["run_attempt"]
    assert source.evidence()["attribution_status"] == "BLOCKED"


def test_legacy_status_success_has_no_proof_it_supersedes_a_failure():
    source = GitHubFacts()
    source.statuses[HEAD] = [
        {"id": 10, "context": "legacy", "state": "failure"},
        {"id": 900, "context": "legacy", "state": "success"},
    ]
    result = source.evidence()
    assert result["attribution_status"] == "FAIL" and result["failed"] == ["status:legacy"]
    assert len(result["commit_statuses"]) == 2


def test_check_job_and_workflow_pagination_are_not_truncated():
    source = GitHubFacts()
    original = source.checks[HEAD].pop()
    for index in range(100):
        other = {**copy.deepcopy(original), "id": 2000 + index, "name": f"extra-{index}"}
        source.checks[HEAD].append(other)
        source.jobs[1001].append(source.job(other, 1001, 1))
        source.workflows[3000 + index] = {
            **copy.deepcopy(source.workflows[1001]),
            "id": 3000 + index,
            "check_suite_id": 4000 + index,
        }
    source.checks[HEAD].append(original)
    result = source.evidence()
    assert result["attribution_status"] == "PASS"
    assert len(result["runs"]) == len(result["sources"][0]["jobs"]) == 101


def test_new_attempt_during_job_readback_is_not_stable_ci_evidence():
    source = GitHubFacts()

    def changing(path):
        result = source.read(path)
        if path.startswith("actions/runs/1001/jobs"):
            source.workflows[1001]["run_attempt"] = 2
        return result

    result = facts.check_evidence(
        changing, HEAD, REQUIRED, pull=source.pulls[1], main_sha=MAIN, verify_runs=True
    )
    assert result["attribution_status"] == "BLOCKED"


@pytest.mark.parametrize("field", ["head", "main", "head_repository"])
def test_pr_and_main_drift_during_original_job_collection_is_blocked(field):
    source = GitHubFacts()
    original_pull = copy.deepcopy(source.pulls[1])

    def changing(path):
        result = source.read(path)
        if path.startswith("actions/runs/1001/jobs"):
            if field == "head":
                source.pulls[1]["head"]["sha"] = "f" * 40
            elif field == "main":
                source.branch["commit"]["sha"] = "f" * 40
            else:
                source.pulls[1]["head"]["repo"] = {"id": 99, "full_name": facts.REPOSITORY}
        return result

    result = facts.check_evidence(
        changing, HEAD, REQUIRED, pull=original_pull, main_sha=MAIN, verify_runs=True
    )
    assert result["attribution_status"] == "BLOCKED"
    assert result["observation"]["status"] != "success"
