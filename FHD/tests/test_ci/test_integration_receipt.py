import subprocess

import pytest

from scripts.ci import integration_receipt as receipts
from scripts.ci.para_pr_coordination import REPOSITORY, CoordinationBlocked

HEAD = "a" * 40
MAIN = "b" * 40
NUMBER = 7
RUN_ID = 4242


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
        "required_tests": {"status": "PASS", "sha": HEAD},
        "semantic_safety": {"status": "PASS", "source_head": HEAD},
        "verified": True,
    }
    payload.update(overrides)
    return payload


def _comment(payload, *, login=receipts.BOT_LOGIN, kind="Bot"):
    return {"id": 1, "user": {"login": login, "type": kind}, "body": receipts.receipt_body(payload)}


def _run(**overrides):
    run = {
        "id": RUN_ID,
        "repository": {"full_name": REPOSITORY},
        "path": f".github/workflows/{receipts.RECEIPT_WORKFLOW}",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "head_branch": "main",
        "head_sha": MAIN,
        "inputs": {"pr": str(NUMBER), "head_sha": HEAD},
    }
    run.update(overrides)
    return run


def _jobs(**overrides):
    job = {
        "name": receipts.RECEIPT_JOB,
        "conclusion": "success",
        "run_attempt": 1,
        "head_sha": MAIN,
    }
    job.update(overrides)
    return {"jobs": [job]}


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
    """Only the reads the resolver is allowed to make."""

    def __init__(self, *, comments=(), run=None, jobs=None):
        self.comments = list(comments)
        self.run = run
        self.jobs = jobs
        self.posts = []

    def __call__(self, path, method="GET", body=None):
        if method == "POST":
            self.posts.append((path, body))
            return {"id": 42}
        if path.startswith(f"issues/{NUMBER}/comments"):
            page = 2 if "page=2" in path else 1
            return self.comments if page == 1 else []
        if path.endswith("/jobs?per_page=100"):
            return self.jobs
        if path.startswith("actions/runs/"):
            return self.run
        raise AssertionError(path)


def test_receipt_body_roundtrip_is_marker_bound():
    payload = _payload()
    assert receipts.parse_receipt_body(receipts.receipt_body(payload)) == payload
    assert receipts.parse_receipt_body("ordinary discussion") is None
    with pytest.raises(CoordinationBlocked, match="malformed"):
        receipts.parse_receipt_body(receipts.RECEIPT_MARKER + "{not json} -->")
    with pytest.raises(CoordinationBlocked, match="malformed"):
        receipts.parse_receipt_body(receipts.RECEIPT_MARKER + '{"a":1}')


def test_resolver_accepts_only_one_bot_receipt_bound_to_the_producing_run():
    source = GitHub(comments=[_comment(_payload())], run=_run(), jobs=_jobs())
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
    source = GitHub(comments=[_comment(_payload())], run=_run(), jobs=_jobs())
    evidence = _evidence()
    evidence.pop("source_pr")
    assert receipts.resolve_receipt(evidence, read=source, source_pr=NUMBER)["verified"] is True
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
        ("failed_run", "trusted workflow"),
        ("wrong_attempt", "trusted workflow"),
        ("job_missing", "job did not succeed"),
        ("job_attempt", "job did not succeed"),
        ("inputs", "inputs differ"),
        ("claims", "claims differ"),
    ],
)
def test_resolver_rejects_untrusted_or_mismatched_evidence(case, match):
    comments, run, jobs, evidence = [_comment(_payload())], _run(), _jobs(), _evidence()
    source = GitHub(comments=comments, run=run, jobs=jobs)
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
        source.run = _run(conclusion="failure")
    elif case == "wrong_attempt":
        source.run = _run(run_attempt=2)
    elif case == "job_missing":
        source.jobs = {"jobs": []}
    elif case == "job_attempt":
        source.jobs = _jobs(run_attempt=2)
    elif case == "inputs":
        source.run = _run(inputs={"pr": str(NUMBER), "head_sha": "c" * 40})
    elif case == "claims":
        source.comments = [_comment(_payload(semantic_safety={"status": "FAIL", "source_head": HEAD}))]
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.resolve_receipt(evidence, read=source)


def test_publisher_rejects_a_checkout_that_is_not_the_source_head(monkeypatch):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: "c" * 40)
    with pytest.raises(CoordinationBlocked, match="does not match the source HEAD"):
        receipts.publish_receipt(
            source_pr=NUMBER,
            source_head=HEAD,
            snapshot_id="snapshot-1",
            main_sha=MAIN,
            reason="reviewed",
            tested_root="/tmp",
            semantic_reviewer="reviewer",
            semantic_safety="PASS",
            tests_status="PASS",
            run_id=RUN_ID,
            run_attempt=1,
        )


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("tests_status", "FAIL", "required tests did not pass"),
        ("semantic_safety", "FAIL", "semantic review"),
        ("semantic_reviewer", "  ", "semantic review"),
        ("snapshot_id", "", "snapshot identity"),
        ("main_sha", "not-a-sha", "full main SHA"),
    ],
)
def test_publisher_requires_tested_and_reviewed_evidence(monkeypatch, field, value, match):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    kwargs = {
        "source_pr": NUMBER,
        "source_head": HEAD,
        "snapshot_id": "snapshot-1",
        "main_sha": MAIN,
        "reason": "reviewed",
        "tested_root": "/tmp",
        "semantic_reviewer": "reviewer",
        "semantic_safety": "PASS",
        "tests_status": "PASS",
        "run_id": RUN_ID,
        "run_attempt": 1,
    }
    kwargs[field] = value
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.publish_receipt(**kwargs)


def test_publisher_posts_one_parseable_receipt_and_returns_ledger_evidence(monkeypatch):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    source = GitHub(run=None, jobs=None)
    evidence = receipts.publish_receipt(
        source_pr=NUMBER,
        source_head=HEAD,
        snapshot_id="snapshot-1",
        main_sha=MAIN,
        reason="reviewed",
        tested_root="/tmp",
        semantic_reviewer="reviewer",
        semantic_safety="PASS",
        tests_status="PASS",
        run_id=RUN_ID,
        run_attempt=1,
        read=source,
    )
    assert set(evidence) == set(receipts.RECEIPT_EVIDENCE_FIELDS)
    assert evidence["source_head"] == HEAD and evidence["source_pr"] == NUMBER
    assert len(source.posts) == 1
    path, body = source.posts[0]
    assert path == f"issues/{NUMBER}/comments"
    payload = receipts.parse_receipt_body(body["body"])
    assert payload["run_id"] == RUN_ID and payload["run_attempt"] == 1
    assert payload["required_tests"] == {"status": "PASS", "sha": HEAD}
    assert payload["semantic_safety"] == {"status": "PASS", "source_head": HEAD}


def test_publisher_reports_a_failed_comment_post(monkeypatch):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)

    def read(path, method="GET", body=None):
        return {}

    with pytest.raises(CoordinationBlocked, match="not created"):
        receipts.publish_receipt(
            source_pr=NUMBER,
            source_head=HEAD,
            snapshot_id="snapshot-1",
            main_sha=MAIN,
            reason="reviewed",
            tested_root="/tmp",
            semantic_reviewer="reviewer",
            semantic_safety="PASS",
            tests_status="PASS",
            run_id=RUN_ID,
            run_attempt=1,
            read=read,
        )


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
                "reviewer",
                "--semantic-safety",
                "PASS",
                "--tests-status",
                "PASS",
            ]
        )
    assert error.value.code == 2
    assert "only --publish" in capsys.readouterr().err
