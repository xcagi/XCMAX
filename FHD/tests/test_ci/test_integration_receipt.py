import subprocess
from pathlib import Path

import pytest

from scripts.ci import integration_receipt as receipts
from scripts.ci.para_pr_coordination import REPOSITORY, CoordinationBlocked

HEAD = "a" * 40
MAIN = "b" * 40
MERGE = "c" * 40
NUMBER = 7
RUN_ID = 4242
REVIEWER = "trusted-reviewer"
SNAPSHOT = "snapshot-1"
REASON = "reviewed merge candidate"


def _digest():
    return receipts.identity_digest(
        repository=REPOSITORY,
        source_pr=NUMBER,
        source_head=HEAD,
        source_base=MAIN,
        main_sha=MAIN,
        snapshot_id=SNAPSHOT,
        reason=REASON,
        semantic_reviewer=REVIEWER,
        semantic_safety="PASS",
        merge_sha=MERGE,
    )


def _payload(**overrides):
    payload = {
        "receipt_id": "independent-review:fixture",
        "operation": receipts.OPERATION,
        "kind": receipts.KIND,
        "source_pr": NUMBER,
        "source_head": HEAD,
        "source_base": MAIN,
        "snapshot_id": SNAPSHOT,
        "main_sha": MAIN,
        "run_id": RUN_ID,
        "run_attempt": 1,
        "identity_digest": _digest(),
        "tested_merge": {"sha": MERGE, "base_sha": MAIN, "source_head": HEAD},
        "semantic_reviewer": REVIEWER,
        "reason": REASON,
        "required_tests": {
            "status": "PASS",
            "sha": HEAD,
            "tested_sha": MERGE,
            "base_sha": MAIN,
        },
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
    # GitHub's actual Actions REST response does not expose workflow_dispatch
    # inputs. Identity is bound by the immutable run artifact instead.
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
    }
    run.update(overrides)
    return run


def _jobs(*, include_publish=True, failed=None):
    names = list(receipts.RECEIPT_REQUIRED_JOBS)
    if include_publish:
        names.append(receipts.RECEIPT_JOB)
    return {
        "jobs": [
            {
                "name": name,
                "conclusion": "failure" if name == failed else "success",
                "run_attempt": 1,
                "head_sha": MAIN,
            }
            for name in names
        ]
    }


def _artifact(**overrides):
    row = {
        "id": 88,
        "name": receipts._artifact_name(RUN_ID, 1, _digest()),
        "expired": False,
        "size_in_bytes": 1024,
        "workflow_run": {"id": RUN_ID, "head_sha": MAIN},
    }
    row.update(overrides)
    return row


def _review(**overrides):
    row = {
        "id": 9,
        "user": {"login": REVIEWER, "type": "User"},
        "commit_id": HEAD,
        "state": "APPROVED",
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
        "snapshot_id": SNAPSHOT,
        "source_head": HEAD,
        "source_pr": NUMBER,
        "identity_digest": _digest(),
    }
    evidence.update(overrides)
    return evidence


class GitHub:
    def __init__(
        self,
        *,
        comments=None,
        run=None,
        jobs=None,
        artifacts=None,
        reviews=None,
        pull=None,
        branch=None,
        merge_ref=None,
        merge_commit=None,
    ):
        self.comments = [_comment(_payload())] if comments is None else list(comments)
        self.run = _run() if run is None else run
        self.jobs = _jobs() if jobs is None else jobs
        self.artifacts = [_artifact()] if artifacts is None else list(artifacts)
        self.reviews = [_review()] if reviews is None else list(reviews)
        self.pull = _pull() if pull is None else pull
        self.branch = {"commit": {"sha": MAIN}} if branch is None else branch
        self.merge_ref = (
            {"object": {"type": "commit", "sha": MERGE}}
            if merge_ref is None
            else merge_ref
        )
        self.merge_commit = (
            {"sha": MERGE, "parents": [{"sha": MAIN}, {"sha": HEAD}]}
            if merge_commit is None
            else merge_commit
        )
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
        if path == f"git/ref/pull/{NUMBER}/merge":
            return self.merge_ref
        if path == f"git/commits/{MERGE}":
            return self.merge_commit
        if path.endswith("/jobs?per_page=100"):
            return self.jobs
        if path.startswith(f"actions/runs/{RUN_ID}/artifacts?"):
            rows = self.artifacts if self._page(path) == 1 else []
            return {"total_count": len(self.artifacts), "artifacts": rows}
        if path == f"actions/runs/{RUN_ID}":
            return self.run
        raise AssertionError(path)


def _publisher_kwargs():
    return {
        "source_pr": NUMBER,
        "source_head": HEAD,
        "snapshot_id": SNAPSHOT,
        "main_sha": MAIN,
        "merge_sha": MERGE,
        "identity_digest_value": _digest(),
        "reason": REASON,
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


def test_resolver_accepts_real_rest_shape_without_inputs_and_binds_tested_merge():
    source = GitHub()
    proof = receipts.resolve_receipt(_evidence(), read=source)
    assert proof["verified"] is True
    assert proof["source_head"] == HEAD
    assert proof["tested_merge"] == {
        "sha": MERGE,
        "base_sha": MAIN,
        "source_head": HEAD,
    }
    assert proof["required_tests"] == {
        "status": "PASS",
        "sha": HEAD,
        "tested_sha": MERGE,
        "base_sha": MAIN,
    }
    assert "inputs" not in source.run


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("human", "exactly one"),
        ("duplicate", "exactly one"),
        ("failed_run", "complete successfully"),
        ("wrong_run_head", "trusted workflow"),
        ("job_missing", "did not succeed"),
        ("job_failed", "did not succeed"),
        ("artifact_missing", "exactly one"),
        ("artifact_expired", "artifact is invalid"),
        ("artifact_digest", "exactly one"),
        ("source_moved", "no longer reviewable"),
        ("main_moved", "main changed"),
        ("merge_ref_moved", "merge ref changed"),
        ("merge_parents", "parents changed"),
        ("approval_missing", "no current APPROVED"),
        ("approval_dismissed", "no current APPROVED"),
        ("claims", "claims differ"),
        ("ledger_digest", "ledger identity digest"),
    ],
)
def test_resolver_rejects_untrusted_stale_or_incomplete_evidence(case, match):
    source = GitHub()
    evidence = _evidence()
    if case == "human":
        source.comments = [_comment(_payload(), login="someone")]
    elif case == "duplicate":
        source.comments *= 2
    elif case == "failed_run":
        source.run = _run(status="completed", conclusion="failure")
    elif case == "wrong_run_head":
        source.run = _run(head_sha="d" * 40)
    elif case == "job_missing":
        source.jobs = _jobs(include_publish=False)
    elif case == "job_failed":
        source.jobs = _jobs(failed="backend-tests")
    elif case == "artifact_missing":
        source.artifacts = []
    elif case == "artifact_expired":
        source.artifacts = [_artifact(expired=True)]
    elif case == "artifact_digest":
        source.artifacts = [_artifact(name="independent-review-identity-wrong")]
    elif case == "source_moved":
        source.pull = _pull(head={"sha": "d" * 40})
    elif case == "main_moved":
        source.branch = {"commit": {"sha": "d" * 40}}
    elif case == "merge_ref_moved":
        source.merge_ref = {"object": {"type": "commit", "sha": "d" * 40}}
    elif case == "merge_parents":
        source.merge_commit = {
            "sha": MERGE,
            "parents": [{"sha": MAIN}, {"sha": "d" * 40}],
        }
    elif case == "approval_missing":
        source.reviews = []
    elif case == "approval_dismissed":
        source.reviews = [_review(), _review(state="DISMISSED")]
    elif case == "claims":
        source.comments = [
            _comment(_payload(required_tests={"status": "PASS", "sha": HEAD}))
        ]
    elif case == "ledger_digest":
        evidence["identity_digest"] = "d" * 64
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.resolve_receipt(evidence, read=source)


def test_publisher_posts_one_receipt_only_after_jobs_artifact_merge_and_review(monkeypatch):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: MERGE)
    source = GitHub(run=_run(completed=False), jobs=_jobs(include_publish=False))
    evidence = receipts.publish_receipt(read=source, **_publisher_kwargs())
    assert set(evidence) == set(receipts.RECEIPT_EVIDENCE_FIELDS)
    assert evidence["identity_digest"] == _digest()
    assert len(source.posts) == 1
    path, body = source.posts[0]
    assert path == f"issues/{NUMBER}/comments"
    payload = receipts.parse_receipt_body(body["body"])
    assert payload["tested_merge"]["sha"] == MERGE
    assert payload["required_tests"]["tested_sha"] == MERGE


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("checkout", "merge candidate"),
        ("status", "required tests"),
        ("safety", "semantic review"),
        ("digest", "digest differs"),
        ("job", "did not succeed"),
        ("artifact", "exactly one"),
        ("approval", "no current APPROVED"),
        ("merge", "merge ref changed"),
    ],
)
def test_publisher_fails_closed_before_commenting(monkeypatch, case, match):
    monkeypatch.setattr(receipts, "_tested_head", lambda root: MERGE)
    source = GitHub(run=_run(completed=False), jobs=_jobs(include_publish=False))
    kwargs = _publisher_kwargs()
    if case == "checkout":
        monkeypatch.setattr(receipts, "_tested_head", lambda root: HEAD)
    elif case == "status":
        kwargs["tests_status"] = "FAIL"
    elif case == "safety":
        kwargs["semantic_safety"] = "FAIL"
    elif case == "digest":
        kwargs["identity_digest_value"] = "d" * 64
    elif case == "job":
        source.jobs = _jobs(include_publish=False, failed="backend-tests")
    elif case == "artifact":
        source.artifacts = []
    elif case == "approval":
        source.reviews = []
    elif case == "merge":
        source.merge_ref = {"object": {"type": "commit", "sha": "d" * 40}}
    with pytest.raises(CoordinationBlocked, match=match):
        receipts.publish_receipt(read=source, **kwargs)
    assert source.posts == []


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


def test_workflow_uses_one_merge_candidate_and_isolates_write_permission():
    root = Path(__file__).resolve().parents[2]
    source = (root / ".github/workflows/independent-review.yml").read_text()
    published = (root.parent / ".github/workflows/fhd-independent-review.yml").read_text()
    for workflow in (source, published):
        assert "trusted selected tests are absent from the tested merge candidate" in workflow
        assert workflow.count("refs/pull/${{ inputs.pr }}/merge") >= 3
        assert "name: backend-tests" in workflow
        assert "name: frontend-tests" in workflow
        assert "name: semantic-review" in workflow
        assert "name: publish-receipt" in workflow
        assert workflow.count("pull-requests: write") == 1
        assert "needs: [scope, backend-tests, frontend-tests, semantic-review]" in workflow
        assert "independent-review-identity-" in workflow
        assert '--merge-sha "${{ needs.scope.outputs.merge_sha }}"' in workflow
        assert '--identity-digest "${{ needs.scope.outputs.identity_digest }}"' in workflow
    assert published.startswith("# CI SSOT: generated from FHD/.github/workflows/")
    python_source = (root / "scripts/ci/integration_receipt.py").read_text()
    assert 'run.get("inputs")' not in python_source


def test_cli_requires_publish_mode(capsys):
    with pytest.raises(SystemExit) as error:
        receipts.main(
            [
                "--pr",
                str(NUMBER),
                "--head",
                HEAD,
                "--snapshot-id",
                SNAPSHOT,
                "--main-sha",
                MAIN,
                "--merge-sha",
                MERGE,
                "--identity-digest",
                _digest(),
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
