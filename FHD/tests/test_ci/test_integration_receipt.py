import subprocess
from pathlib import Path

import pytest

from scripts.ci import integration_receipt as receipts
from scripts.ci.para_pr_coordination import REPOSITORY, CoordinationBlocked

HEAD = "a" * 40
MAIN = "b" * 40
NUMBER = 7
RUN_ID = 4242
REVIEWER = "trusted-reviewer"


def _payload(**overrides):
    payload = {
        "receipt_id": "independent-review:fixture",
        "operation": receipts.OPERATION,
        "kind": receipts.KIND,
        "source_pr": NUMBER,
        "source_head": HEAD,
        "snapshot_id": "snapshot-1",
        "main_sha": MAIN,
        "run_id": RUN_ID,
        "run_attempt": 1,
        "semantic_reviewer": REVIEWER,
        "required_tests": {"status": "PASS", "sha": HEAD},
        "semantic_safety": {"status": "PASS", "source_head": HEAD},
        "verified": True,
    }
    payload.update(overrides)
    return payload


def _comment(payload, *, login=receipts.BOT_LOGIN, kind="Bot"):
    return {
        "id": 1,
        "user": {"login": login, "type": kind},
        "body": receipts.receipt_body(payload),
    }


def _run(*, completed=True, **overrides):
    run = {
        "id": RUN_ID,
        "repository": {"full_name": REPOSITORY},
        "path": f".github/workflows/{receipts.RECEIPT_WORKFLOW}",
        "event": "workflow_dispatch",
        "status": "completed" if completed else "in_progress",
        "conclusion": "success" if completed else None,
        "run_attempt": 1,
        "head_branch": "main",
        "head_sha": MAIN,
        "inputs": {
            "pr": str(NUMBER),
            "head_sha": HEAD,
            "main_sha": MAIN,
            "snapshot_id": "snapshot-1",
        },
    }
    run.update(overrides)
    return run


def _jobs(*, include_publish=True, overrides=None):
    names = list(receipts.RECEIPT_REQUIRED_JOBS)
    if include_publish:
        names.append(receipts.RECEIPT_JOB)
    rows = [
        {
            "name": name,
            "conclusion": "success",
            "run_attempt": 1,
            "head_sha": MAIN,
        }
        for name in names
    ]
    if overrides:
        target = overrides.pop("name")
        for row in rows:
            if row["name"] == target:
                row.update(overrides)
                break
    return {"jobs": rows}


def _review(**overrides):
    row = {
        "id": 9,
        "user": {"login": REVIEWER, "type": "User"},
        "commit_id": HEAD,
        "state": "APPROVED",
        "submitted_at": "2026-12-01T00:00:00Z",
    }
    row.update(overrides)
    return row


def _pull(**overrides):
    row = {
        "state": "open",
        "draft": False,
        "head": {"sha": HEAD},
        "base": {"sha": MAIN},
        "labels": [],
    }
    row.update(overrides)
    return row


def _evidence(**overrides):
    evidence = {
        "receipt_id": "independent-review:fixture",
        "snapshot_id": "snapshot-1",
        "source_head": HEAD,
        "source_pr": NUMBER,
    }
    evidence.update(overrides)
    return evidence


class GitHub:
    """The exact reads and write used by receipt production and resolution."""

    def __init__(
        self,
        *,
        comments=(),
        run=None,
        jobs=None,
        reviews=(),
        pull=None,
        branch=None,
    ):
        self.comments = list(comments)
        self.run = run
        self.jobs = jobs
        self.reviews = list(reviews)
        self.pull = _pull() if pull is None else pull
        self.branch = {"commit": {"sha": MAIN}} if branch is None else branch
        self.posts = []

    @staticmethod
    def _page(path):
        if "page=" not in path:
            return 1
        return int(path.rsplit("page=", 1)[1].split("&", 1)[0])

    def __call__(self, path, method="GET", body=None):
        if method == "POST":
            self.posts.append((path, body))
            return {"id": 42}
        if path.startswith(f"issues/{NUMBER}/comments?"):
            return self.comments if self._page(path) == 1 else []
        if path.startswith(f"pulls/{NUMBER}/reviews?"):
            return self.reviews if self._page(path) == 1 else []
        if path == f"pulls/{NUMBER}":
            return self.pull
        if path == "branches/main":
            return self.branch
        if path.endswith("/jobs?per_page=100"):
            return self.jobs
        if path.startswith("actions/runs/"):
            return self.run
        raise AssertionError(path)


def _publisher_kwargs():
    return {
        "source_pr": NUMBER,
        "source_head": HEAD,
        "snapshot_id": "snapshot-1",
        "main_sha": MAIN,
        "reason": "reviewed",
        "tested_root": "/tmp",
        "semantic_reviewer": REVIEWER,
        "semantic_safety": "PASS",
        "tests_status": "PASS",
        "run_id": RUN_ID,
        "run_attempt": 1,
    }


def test_receipt_body_roundtrip_is_marker_bound():
    payload = _payload()
    assert receipts.parse_receipt_body(receipts.receipt_body(payload)) == payload
    assert receipts.parse_receipt_body("ordinary discussion") is None
    with pytest.raises(CoordinationBlocked, match="malformed"):
        receipts.parse_receipt_body(receipts.RECEIPT_MARKER + "{not json} -->")
    with pytest.raises(CoordinationBlocked, match="malformed"):
        receipts.parse_receipt_body(receipts.RECEIPT_MARKER + '{"a":1}')


def test_resolver_accepts_only_one_receipt_bound_to_all_trusted_jobs():
    source = GitHub(
        comments=[_comment(_payload())],
        run=_run(),
        jobs=_jobs(),
        reviews=[_review()],
    )
    proof = receipts.resolve_receipt(_evidence(), read=source)
    assert proof == {
        "receipt_id": "independent-review:fixture",
        "operation": receipts.OPERATION,
        "kind": receipts.KIND,
        "source_pr": NUMBER,
        "source_head": HEAD,
        "snapshot_id": "snapshot-1",
        "main_sha": MAIN,
        "required_tests": {"status": "PASS", "sha": HEAD},
        "semantic_safety": {"status": "PASS", "source_head": HEAD},
        "verified": True,
        "run_id": RUN_ID,
        "run_attempt": 1,
    }


def test_resolver_uses_explicit_source_pr_when_evidence_omits_it():
    source = GitHub(
        comments=[_comment(_payload())],
        run=_run(),
        jobs=_jobs(),
        reviews=[_review()],
    )
    evidence = _evidence()
    evidence.pop("source_pr")
    assert receipts.resolve_receipt(
        evidence, read=source, source_pr=NUMBER
    )["verified"] is True
    with pytest.raises(CoordinationBlocked, match="source PR number"):
        receipts.resolve_receipt(evidence, read=source)


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("human", "exactly one"),
        ("duplicate", "exactly one"),
        ("incomplete_identity", "identity is incomplete"),
        ("foreign_run", "trusted workflow"),
        ("wrong_path", "trusted workflow"),
        ("failed_run", "complete successfully"),
        ("wrong_attempt", "trusted workflow"),
        ("job_missing", "did not succeed"),
        ("job_attempt", "did not succeed"),
        ("inputs", "inputs differ"),
        ("claims", "claims differ"),
        ("source_moved", "no longer reviewable"),
        ("main_moved", "main changed"),
        ("approval_missing", "no current APPROVED"),
        ("approval_dismissed", "no current APPROVED"),
    ],
)
def test_resolver_rejects_untrusted_stale_or_incomplete_evidence(case, match):
    source = GitHub(
        comments=[_comment(_payload())],
        run=_run(),
        jobs=_jobs(),
        reviews=[_review()],
    )
    evidence = _evidence()
    if case == "human":
        source.comments = [_comment(_payload(), login="someone")]
    elif case == "duplicate":
        source.comments = [_comment(_payload()), _comment(_payload())]
    elif case == "incomplete_identity":
        evidence.pop("receipt_id")
    elif case == "foreign_run":
        source.run = _run(repository={"full_name": "other/XCMAX"})
    elif case == "wrong_path":
        source.run = _run(path=".github/workflows/another.yml")
    elif case == "failed_run":
        source.run = _run(status="completed", conclusion="failure")
    elif case == "wrong_attempt":
        source.run = _run(run_attempt=2)
    elif case == "job_missing":
        source.jobs = _jobs(include_publish=False)
    elif case == "job_attempt":
        source.jobs = _jobs(
            overrides={"name": "backend-tests", "run_attempt": 2}
        )
    elif case == "inputs":
        source.run = _run(
            inputs={
                "pr": str(NUMBER),
                "head_sha": "c" * 40,
                "main_sha": MAIN,
                "snapshot_id": "snapshot-1",
            }
        )
    elif case == "claims":
        source.comments = [
            _comment(
                _payload(
                    semantic_safety={"status": "FAIL", "source_head": HEAD}
                )
            )
        ]
    elif case == "source_moved":
        source.pull = _pull(head={"sha": "c" * 40})
    elif case == "main_moved":
        source.branch = {"commit": {"sha": "c" * 40}}
    elif case == "approval_missing":
        source.reviews = []
    elif case == "approval_dismissed":
        source.reviews = [_review(), _review(state="DISMISSED")]
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.resolve_receipt(evidence, read=source)


def test_publisher_rejects_a_checkout_that_is_not_the_source_head(monkeypatch):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: "c" * 40)
    with pytest.raises(CoordinationBlocked, match="does not match the source HEAD"):
        receipts.publish_receipt(**_publisher_kwargs())


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("tests_status", "FAIL", "required tests did not pass"),
        ("semantic_safety", "FAIL", "semantic review"),
        ("snapshot_id", "", "snapshot identity"),
        ("main_sha", "not-a-sha", "full main SHA"),
    ],
)
def test_publisher_requires_declared_test_and_review_status(
    monkeypatch, field, value, match
):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    kwargs = _publisher_kwargs()
    kwargs[field] = value
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.publish_receipt(**kwargs)


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("test_job_missing", "did not succeed"),
        ("test_job_failed", "did not succeed"),
        ("approval_missing", "no current APPROVED"),
        ("source_moved", "no longer reviewable"),
        ("main_moved", "main changed"),
        ("wrong_run_inputs", "inputs differ"),
    ],
)
def test_publisher_re_reads_workflow_review_and_live_identity(
    monkeypatch, case, match
):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    source = GitHub(
        run=_run(completed=False),
        jobs=_jobs(include_publish=False),
        reviews=[_review()],
    )
    if case == "test_job_missing":
        source.jobs = {"jobs": source.jobs["jobs"][:-1]}
    elif case == "test_job_failed":
        source.jobs = _jobs(
            include_publish=False,
            overrides={"name": "frontend-tests", "conclusion": "failure"},
        )
    elif case == "approval_missing":
        source.reviews = []
    elif case == "source_moved":
        source.pull = _pull(head={"sha": "c" * 40})
    elif case == "main_moved":
        source.branch = {"commit": {"sha": "c" * 40}}
    elif case == "wrong_run_inputs":
        source.run = _run(
            completed=False,
            inputs={
                "pr": str(NUMBER),
                "head_sha": HEAD,
                "main_sha": "c" * 40,
                "snapshot_id": "snapshot-1",
            },
        )
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.publish_receipt(read=source, **_publisher_kwargs())


def test_publisher_posts_one_parseable_receipt_and_returns_ledger_evidence(
    monkeypatch,
):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    source = GitHub(
        run=_run(completed=False),
        jobs=_jobs(include_publish=False),
        reviews=[_review()],
    )
    evidence = receipts.publish_receipt(read=source, **_publisher_kwargs())
    assert set(evidence) == set(receipts.RECEIPT_EVIDENCE_FIELDS)
    assert evidence["source_head"] == HEAD and evidence["source_pr"] == NUMBER
    assert len(source.posts) == 1
    path, body = source.posts[0]
    assert path == f"issues/{NUMBER}/comments"
    payload = receipts.parse_receipt_body(body["body"])
    assert payload["run_id"] == RUN_ID and payload["run_attempt"] == 1
    assert payload["semantic_reviewer"] == REVIEWER
    assert payload["required_tests"] == {"status": "PASS", "sha": HEAD}
    assert payload["semantic_safety"] == {"status": "PASS", "source_head": HEAD}


def test_publisher_reports_a_failed_comment_post(monkeypatch):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    source = GitHub(
        run=_run(completed=False),
        jobs=_jobs(include_publish=False),
        reviews=[_review()],
    )

    def read(path, method="GET", body=None):
        if method == "POST":
            return {}
        return source(path, method, body)

    with pytest.raises(CoordinationBlocked, match="not created"):
        receipts.publish_receipt(read=read, **_publisher_kwargs())


def test_tested_head_is_the_real_checkout_head(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
    )
    expected = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert receipts._tested_head(tmp_path) == expected


def test_tested_head_rejects_a_missing_checkout(tmp_path):
    with pytest.raises(CoordinationBlocked, match="tested checkout"):
        receipts._tested_head(tmp_path)


def test_workflow_fails_closed_and_separates_candidate_execution_from_write_token():
    root = Path(__file__).resolve().parents[2]
    source = (root / ".github/workflows/independent-review.yml").read_text()
    published = (
        root.parent / ".github/workflows/fhd-independent-review.yml"
    ).read_text()
    for workflow in (source, published):
        assert "trusted selected tests are absent at the reviewed HEAD" in workflow
        assert "jobs:\n  scope:" in workflow
        assert "\n  backend-tests:" in workflow
        assert "\n  frontend-tests:" in workflow
        assert "\n  semantic-review:" in workflow
        assert "\n  publish-receipt:" in workflow
        assert workflow.count("pull-requests: write") == 1
        assert "needs: [scope, backend-tests, frontend-tests, semantic-review]" in workflow
        assert 'test "${first}" = "${INPUT_BASE}"' in workflow
        assert 'test "${second}" = "${INPUT_HEAD}"' in workflow
    assert published.startswith("# CI SSOT: generated from FHD/.github/workflows/")


def test_cli_requires_publish_mode(capsys):
    with pytest.raises(SystemExit) as error:
        receipts.main(
            [
                "--pr",
                str(NUMBER),
                "--head",
                HEAD,
                "--snapshot-id",
                "snapshot-1",
                "--main-sha",
                MAIN,
                "--tested-root",
                "/tmp",
                "--semantic-reviewer",
                REVIEWER,
                "--semantic-safety",
                "PASS",
                "--tests-status",
                "PASS",
            ]
        )
    assert error.value.code == 2
    assert "only --publish" in capsys.readouterr().err
