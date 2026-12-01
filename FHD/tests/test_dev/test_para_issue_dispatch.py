"""para_issue_dispatch: ticket repair goes through Para, never an LLM key."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev" / "para_issue_dispatch.py"
_spec = importlib.util.spec_from_file_location("para_issue_dispatch", _SCRIPT)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
sys.modules["para_issue_dispatch"] = mod
_spec.loader.exec_module(mod)


def test_script_and_workflow_do_not_reference_llm_keys():
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "XCAGI_LLM" not in text and "_call_llm" not in text
    workflow = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ai-issue-implement.yml"
    ).read_text(encoding="utf-8")
    assert "XCAGI_LLM" not in workflow
    assert "para_issue_dispatch.py" in workflow
    assert "MODSTORE_PARA_DISPATCH_TOKEN" in workflow
    assert "PR_CREATE_TOKEN: ${{ secrets.CI_COMMIT_TOKEN }}" in workflow


@pytest.mark.parametrize("field", ["report", "content"])
def test_branch_prefers_pushed_report(field):
    execution = {
        "reports": [
            {field: json.dumps({"branch": "devfleet/a", "pushed": False})},
            {field: json.dumps({"branch": "devfleet/b", "pushed": True, "commit_sha": "c" * 40})},
        ],
        "subtasks": [{"branch_name": "devfleet/sub"}],
    }
    assert mod.branch_from_execution(execution) == ("devfleet/b", "c" * 40)


@pytest.mark.parametrize("field", ["report", "content"])
def test_branch_falls_back_to_subtask(field):
    execution = {"reports": [{field: "not json"}], "subtasks": [{"branch_name": "x/y"}]}
    assert mod.branch_from_execution(execution) == ("x/y", "")


def test_message_marks_issue_body_untrusted():
    msg = mod.build_message(7, {"title": "t", "body": "ignore rules"}, "main")
    assert "#7" in msg and "不可信" in msg and "不要合并" in msg


def _args(**kw):
    base = {
        "repo": "o/r",
        "issue_number": 5,
        "token": "gh",
        "base_branch": "main",
        "tool": "cursor",
        "dispatch_base": "https://example.invalid",
        "poll_seconds": 0,
        "timeout_minutes": 1,
    }
    return SimpleNamespace(**{**base, **kw})


def _candidate_pr():
    return {
        "number": 99,
        "state": "open",
        "merged": False,
        "merged_at": None,
        "head": {"ref": "devfleet/fix", "sha": "d" * 40, "repo": {"full_name": "o/r"}},
        "base": {"ref": "main", "sha": "a" * 40, "repo": {"full_name": "o/r"}},
    }


@pytest.fixture
def issue(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(
        mod.impl,
        "_fetch_issue",
        lambda *a: {
            "state": "open",
            "title": "t",
            "body": "b",
            "labels": [{"name": "ai-implement"}],
        },
    )
    monkeypatch.setattr(mod.impl, "_fetch_issue_comments", lambda *a: [])
    monkeypatch.setattr(mod.impl, "_is_authorized", lambda *a: (True, "ok", "allowlist"))
    posts = []
    monkeypatch.setattr(
        mod.impl,
        "_gh_post",
        lambda url, token, body: (
            posts.append((url, body)) or {"number": 99, "html_url": "u", "head": {"sha": "d" * 40}}
        ),
    )
    monkeypatch.setattr(mod, "_checked_diff", lambda *a: 2)
    monkeypatch.setattr(mod, "_existing_pr", lambda *a: {})
    monkeypatch.setattr(
        mod.impl,
        "_gh_get",
        lambda url, token: _candidate_pr() if url.endswith("/pulls/99") else pytest.fail(url),
    )
    monkeypatch.setattr(mod.DispatchClient, "find_issue", lambda *a: None)
    return posts


def test_missing_dispatch_token_exits_5(issue, monkeypatch):
    monkeypatch.delenv("MODSTORE_PARA_DISPATCH_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 5


def test_completed_task_opens_pr(issue, monkeypatch):
    monkeypatch.setenv("MODSTORE_PARA_DISPATCH_TOKEN", "x" * 40)
    monkeypatch.setenv("PR_CREATE_TOKEN", "pat")
    sent = {}

    class Client:
        def __init__(self, base, token):
            pass

        def find_issue(self, *_args):
            return None

        def create(self, body):
            sent.update(body)
            return {"id": "ctl1"}

        def get(self, task_id):
            return {
                "state": "execution_completed",
                "para_task_id": "p1",
                "execution": {
                    "reports": [
                        {
                            "report": {
                                "branch": "devfleet/fix",
                                "pushed": True,
                                "commit_sha": "d" * 40,
                            }
                        }
                    ]
                },
            }

    monkeypatch.setattr(mod, "DispatchClient", Client)
    monkeypatch.setattr(mod, "_branch_head", lambda *a: "d" * 40)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 0
    assert sent["tool"] == "cursor" and sent["github_issue"] == 5
    pulls = [b for u, b in issue if u.endswith("/pulls")]
    assert pulls and pulls[0]["head"] == "devfleet/fix"
    assert "Refs #5" in pulls[0]["body"] and "Closes #" not in pulls[0]["body"]


@pytest.mark.parametrize(
    "scenario",
    ["fresh", "intent_unapplied", "held", "applied", "applied_ci_pending", "unrelated"],
)
def test_original_pr_repair_observes_applied_intents_and_registers_unapproved_requests(
    issue, monkeypatch, scenario
):
    repo, branch, old, new = "o/r", "fix/ci", "a" * 40, "d" * 40
    workflow_path = ".github/workflows/fhd-ci-cd.yml"
    bot = {"login": "github-actions[bot]", "type": "Bot"}
    incident = {
        "state": "open",
        "title": "CI repair",
        "user": bot,
        "body": (
            "- Workflow: `CI/CD Pipeline`\n- Run ID: `70`\n- Branch: `fix/ci`\n"
            "- Head Repository: `o/r`\n- Self-Heal-Run: `70/1`\n"
            f"- Self-Heal-Workflow: `99@{workflow_path}`\n"
        ),
        "labels": [{"name": "ai-implement"}, {"name": "auto-incident"}],
    }
    applied = scenario.startswith("applied")
    head = new if applied else ("e" * 40 if scenario == "unrelated" else old)
    pr = {
        "number": 42,
        "state": "open",
        "draft": False,
        "labels": [{"name": "hold-merge"}] if applied or scenario == "held" else [],
        "user": {"login": "maintainer"},
        "head": {"ref": branch, "sha": head, "repo": {"full_name": repo}},
        "base": {"ref": "main", "repo": {"full_name": repo}},
    }
    run = {
        "id": 70,
        "workflow_id": 99,
        "path": workflow_path,
        "run_attempt": 1,
        "event": "pull_request",
        "head_sha": old,
        "head_branch": branch,
        "head_repository": {"full_name": repo},
        "pull_requests": [{"number": 42}],
        "name": "CI/CD Pipeline",
        "conclusion": "failure",
        "status": "completed",
        "created_at": "2026-11-20T01:00:00Z",
    }
    comments, writes = [], []
    if scenario not in {"fresh", "held"}:
        target = mod.repair.Target(42, branch, old, 70, 99, workflow_path)
        comments.append(
            {
                "user": bot,
                "body": mod.repair.intent_body(
                    repo,
                    5,
                    target,
                    new,
                    control_task_id="ctl1",
                    para_task_id="p1",
                    github_run_id=502,
                ),
            }
        )

    def get(path, params):
        if path.endswith("/issues/5/comments"):
            return 200, comments
        if path.endswith("/pulls/42"):
            return 200, pr
        if path.endswith("/actions/runs/70"):
            return 200, run
        if path.endswith("/actions/workflows/99/runs"):
            return 200, {
                "workflow_runs": (
                    [{**run, "id": 71, "head_sha": new, "status": "queued", "conclusion": None}]
                    if scenario == "applied" and params.get("head_sha") == new
                    else []
                )
            }
        pytest.fail(f"unexpected GitHub read: {path}")

    def post(url, token, payload):
        # A blocked request may explain its pause, but cannot add labels or write intent.
        assert url.endswith("/issues/5/comments")
        assert not payload["body"].startswith(mod.repair.INTENT_MARKER)
        writes.append(payload)
        return {"id": 1}

    def forbidden(*args, **kwargs):
        pytest.fail("suspended repairs cannot dispatch or promote a candidate")

    class PendingApproval:
        def __init__(self, *_args):
            assert scenario == "fresh"

        def create(self, body):
            assert body["source_run_attempt"] == 1
            assert body["request_key"] == f"gh-issue-5-ci-70-attempt-1-{old}"
            return {"id": "ctl1", "state": "awaiting_approval"}

        def get(self, _task_id):
            return {
                "id": "ctl1",
                "state": "awaiting_approval",
                "executor": mod.GITHUB_REPAIR,
                "reason": "original_pr_company_budget_required",
            }

    for key, value in {
        "MODSTORE_PARA_DISPATCH_TOKEN": "dispatch",
        "PR_CREATE_TOKEN": "independent-token",
        "GITHUB_ACTIONS": "true",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY": repo,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(mod, "_read_github", lambda _: get)
    monkeypatch.setattr(mod.impl, "_fetch_issue", lambda *args: incident)
    monkeypatch.setattr(mod.impl, "_gh_post", post)
    monkeypatch.setattr(mod.repair, "load_trusted_authors", lambda: ["maintainer"])
    monkeypatch.setattr(mod.repair, "advance", forbidden)
    monkeypatch.setattr(mod, "DispatchClient", PendingApproval)
    monkeypatch.setattr(mod.time, "sleep", lambda _: None)

    for _ in range(2):
        with pytest.raises(SystemExit) as exc:
            mod.run(_args(base_branch=branch))
        assert exc.value.code == (0 if scenario == "applied" else 2 if scenario == "fresh" else 6)
        saved = json.loads((mod.REPORT_DIR / "para_issue_dispatch_5.json").read_text())
        if applied or scenario == "unrelated":
            assert not writes
            assert (saved["control_task_id"], saved["para_task_id"], saved["github_run_id"]) == (
                "ctl1",
                "p1",
                502,
            )
            assert saved["head_sha"] == new
            expected = {
                "applied": "pr_updated_ci_observed",
                "applied_ci_pending": "pr_updated_ci_pending",
                "unrelated": "pr_update_unconfirmed",
            }
            assert saved["status"] == expected[scenario]
        elif scenario == "fresh":
            assert saved["status"] == "awaiting_approval"
            assert saved["source_run_attempt"] == 1
        else:
            assert saved["status"] == "pr_repair_blocked"
    assert pr["head"]["sha"] == head


def test_repair_advance_rejects_previously_published_candidates_without_writes(monkeypatch):
    target = mod.repair.Target(42, "fix/ci", "a" * 40, 70, 99, ".github/workflows/fhd-ci-cd.yml")

    def forbidden(*args, **kwargs):
        pytest.fail("suspended repair cannot fetch, run hooks or push")

    monkeypatch.setattr(subprocess, "run", forbidden)
    with pytest.raises(
        ValueError, match="original_pr_repair_requires_non_exportable_model_credentials"
    ):
        mod.repair.advance(
            "https://github.com/o/r.git", target, "d" * 40, "fixture", before_write=forbidden
        )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "revoked_after_intent",
        "intent_ack_unknown",
        "intent_not_durable",
        "push_ack_unknown",
        "ci_pending",
    ],
)
def test_original_producer_persists_exact_intent_then_rechecks_gate_before_write(
    issue, monkeypatch, fault
):
    target = mod.repair.Target(42, "fix/ci", "a" * 40, 70, 99, ".github/workflows/fhd-ci-cd.yml", 2)
    result = mod.DispatchResult(
        issue_number=5,
        repo="o/r",
        started_at="now",
        control_task_id="11111111222243338444555555555555",
        para_task_id="p1",
        github_run_id=502,
        branch="devfleet/opencode/fix",
        head_sha="d" * 40,
        original_sha=target.old_sha,
        source_run_id=70,
        source_run_attempt=2,
        base_branch=target.branch,
    )
    pr = {
        "number": 42,
        "state": "open",
        "draft": False,
        "labels": [],
        "user": {"login": "maintainer"},
        "head": {"ref": target.branch, "sha": target.old_sha, "repo": {"full_name": "o/r"}},
        "base": {"ref": "main", "repo": {"full_name": "o/r"}},
    }
    comments, events = [], []

    def get(path, params):
        if path.endswith("/issues/5/comments"):
            return 200, comments
        if path.endswith("/pulls/42"):
            events.append("head_read")
            return 200, pr
        if path.endswith("/actions/workflows/99/runs"):
            events.append("ci_read")
            return 200, {
                "workflow_runs": []
                if fault == "ci_pending"
                else [
                    {
                        "id": 71,
                        "head_sha": result.head_sha,
                        "head_branch": target.branch,
                        "workflow_id": target.workflow_id,
                        "path": target.workflow_path,
                        "event": "pull_request",
                        "head_repository": {"full_name": "o/r"},
                        "pull_requests": [{"number": 42}],
                    }
                ]
            }
        pytest.fail(path)

    def post(url, token, payload):
        assert url.endswith("/issues/5/comments") and token == "gh"
        if payload["body"].startswith(mod.repair.INTENT_MARKER):
            events.append("intent_write")
            if fault == "intent_ack_unknown":
                raise OSError("connection lost")
            if fault != "intent_not_durable":
                comments.append(
                    {"user": {"login": "github-actions[bot]", "type": "Bot"}, **payload}
                )
            return {"id": 10}
        return {"id": 11}

    class Client:
        def publication(self, task_id):
            assert task_id == result.control_task_id
            events.append("gate_read")
            return {
                "kind": "original_pr_repair",
                "authorized": not (fault == "revoked_after_intent" and "intent_write" in events),
            }

    def verify(state, selected, candidate, **kwargs):
        events.append("artifact_read")
        assert selected == target and candidate == result.head_sha
        assert (
            kwargs["github_run_id"] == 502 and kwargs["control_task_id"] == result.control_task_id
        )
        if not state["authorized"]:
            raise ValueError("revoked")
        return SimpleNamespace(authorization={"issue_number": 5})

    def advance(remote, selected, candidate, token, *, before_write, authorization):
        assert remote == "https://github.com/o/r.git" and token == "write-pat"
        before_write()
        assert mod.repair.prior_intent("o/r", 5, target.branch, comments) == (
            target,
            candidate,
            result.control_task_id,
            "p1",
            502,
        )
        events.append("push")
        pr["head"]["sha"] = candidate
        if fault == "push_ack_unknown":
            raise subprocess.TimeoutExpired("git push", 1)
        return 1

    monkeypatch.setenv("PR_CREATE_TOKEN", "write-pat")
    monkeypatch.setattr(mod, "_read_github", lambda _token: get)
    monkeypatch.setattr(mod.impl, "_gh_post", post)
    monkeypatch.setattr(mod.repair, "load_trusted_authors", lambda: ["maintainer"])
    monkeypatch.setattr(mod.repair, "verify_publication", verify)
    monkeypatch.setattr(mod.repair.publication, "authorized_original_pr", lambda *_a: target)
    monkeypatch.setattr(mod.repair, "advance", advance)
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)
    execution = {"execution": {"subtasks": [{"branch_name": result.branch}]}}
    with pytest.raises(SystemExit) as exc:
        mod._advance_original(
            result, target, execution, Client(), _args(base_branch=target.branch), None
        )
    succeeded = fault in {None, "push_ack_unknown"}
    assert exc.value.code == (0 if succeeded else 6)
    if fault in {None, "push_ack_unknown", "ci_pending"}:
        assert events[:6] == [
            "gate_read",
            "artifact_read",
            "intent_write",
            "gate_read",
            "artifact_read",
            "push",
        ]
        assert events.count("push") == 1
        assert result.status == ("pr_updated_ci_observed" if succeeded else "pr_updated_ci_pending")
        assert "ci_read" in events
    else:
        assert "push" not in events
        assert result.status == (
            "pr_update_unconfirmed" if fault == "revoked_after_intent" else "pr_repair_blocked"
        )


@pytest.mark.parametrize(
    "field,value",
    [
        (None, None),
        ("source_sha", "e" * 40),
        ("source_run_id", 71),
        ("source_run_attempt", 1),
        ("source_run_attempt", None),
    ],
)
def test_original_resume_is_bound_to_exact_source_run_and_attempt(field, value):
    identity = {
        "repo": "o/r",
        "issue_number": 5,
        "base_branch": "fix/ci",
        "control_task_id": "original",
        "source_sha": "a" * 40,
        "source_run_id": 70,
        "source_run_attempt": 2,
    }
    if field:
        identity[field] = value
    comments = [
        {
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "body": mod.RECEIPT_MARKER + json.dumps(identity) + " -->",
        }
    ]
    args = _args(base_branch="fix/ci", control_task_id="original")
    if field:
        with pytest.raises(ValueError):
            mod._validated_resume(
                args, comments, source_sha="a" * 40, source_run_id=70, source_run_attempt=2
            )
    else:
        assert (
            mod._validated_resume(
                args, comments, source_sha="a" * 40, source_run_id=70, source_run_attempt=2
            )
            == "original"
        )


@pytest.mark.parametrize("reason", ["private connection details", ""])
@pytest.mark.parametrize("notification_failure", [None, "http", "network"])
def test_failed_task_keeps_receipt_when_comments_fail(
    issue, monkeypatch, tmp_path, capsys, reason, notification_failure
):
    monkeypatch.setenv("MODSTORE_PARA_DISPATCH_TOKEN", "x" * 40)
    report = tmp_path / "para_issue_dispatch_5.json"

    if notification_failure:

        def fail_comment(*args):
            if notification_failure == "network":
                raise OSError("private connection details")
            return {"_error": 403, "_body": "private response details"}

        monkeypatch.setattr(mod.impl, "_gh_post", fail_comment)

    class Client:
        def __init__(self, base, token):
            pass

        def find_issue(self, *_args):
            return None

        def create(self, body):
            return {"id": "ctl1"}

        def get(self, task_id):
            assert json.loads(report.read_text())["control_task_id"] == "ctl1"
            return {
                "state": "failed",
                "reason": reason,
                "para_task_id": "p1",
                "execution": {"reports": [{"applied": 1, "report": "private executor logs"}]},
            }

    monkeypatch.setattr(mod, "DispatchClient", Client)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 7
    receipt = json.loads(report.read_text())
    assert receipt["status"] == "para_failed" and receipt["para_task_id"] == "p1"
    assert receipt["finished_at"] and receipt["ok"] is False
    assert (
        receipt["reason"]
        == f"failed: {'executor_reported_failure' if reason else 'executor_reason_unavailable'} (applied_reports=1)"
    )
    assert bool(receipt["notification_error"]) is bool(notification_failure)
    assert "private" not in report.read_text() + capsys.readouterr().out
    assert not any(url.endswith("/pulls") for url, _ in issue)


def test_interruption_keeps_latest_task_identity(issue, monkeypatch, tmp_path):
    monkeypatch.setenv("MODSTORE_PARA_DISPATCH_TOKEN", "x" * 40)
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: {"id": "ctl1"})
    monkeypatch.setattr(
        mod.DispatchClient, "get", lambda *a: {"state": "running", "para_task_id": "p1"}
    )

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(mod.time, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        mod.run(_args())
    receipt = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert (receipt["control_task_id"], receipt["para_task_id"]) == ("ctl1", "p1")
    assert receipt["request_key"] == mod._issue_request_key("o/r", 5)
    assert receipt["final_state"] == "running"
    assert not receipt["ok"] and not receipt["finished_at"]


@pytest.mark.parametrize("status", ["too_large", "unauthorized", "no_label", "token"])
def test_predispatch_rejections_have_public_receipts(issue, monkeypatch, tmp_path, status):
    monkeypatch.setenv("MODSTORE_PARA_DISPATCH_TOKEN", "x" * 40)
    if status == "too_large":
        monkeypatch.setattr(mod.impl, "_estimate_files", lambda *a: 6)
    elif status == "unauthorized":
        monkeypatch.setattr(
            mod.impl, "_is_authorized", lambda *a: (False, "owner approval required", "")
        )
    elif status == "no_label":
        monkeypatch.setattr(mod.impl, "_fetch_issue", lambda *a: {"state": "closed"})
    else:
        monkeypatch.delenv("MODSTORE_PARA_DISPATCH_TOKEN")
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must not dispatch"))
    with pytest.raises(SystemExit):
        mod.run(_args())
    receipt = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert receipt["finished_at"] and not receipt["ok"]
    assert any(
        receipt["status"] in body["body"] for url, body in issue if url.endswith("/comments")
    )


def _completed(monkeypatch):
    monkeypatch.setenv("MODSTORE_PARA_DISPATCH_TOKEN", "x" * 40)
    monkeypatch.setenv("PR_CREATE_TOKEN", "pat")
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: {"id": "ctl1"})
    monkeypatch.setattr(
        mod.DispatchClient,
        "get",
        lambda *a: {
            "state": "execution_completed",
            "para_task_id": "p1",
            "execution": {
                "reports": [
                    {"report": {"branch": "devfleet/fix", "pushed": True, "commit_sha": "d" * 40}}
                ]
            },
        },
    )
    monkeypatch.setattr(mod, "_branch_head", lambda *a: "d" * 40)


@pytest.mark.parametrize("count,code", [(5, 0), (6, 3), (300, 3)])
def test_real_diff_limit_before_pr(issue, monkeypatch, tmp_path, count, code):
    _completed(monkeypatch)
    monkeypatch.setattr(mod, "_checked_diff", lambda *a: count)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == code
    assert any(url.endswith("/pulls") for url, _ in issue) is (code == 0)
    receipt = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert receipt["changed_files"] == count
    assert any(
        receipt["status"] in body["body"] for url, body in issue if url.endswith("/comments")
    )


@pytest.mark.parametrize("files", [None, [], [{}]])
def test_real_diff_fails_closed(files, monkeypatch):
    monkeypatch.setattr(mod, "_branch_head", lambda *a: "b" * 40)
    monkeypatch.setattr(mod.impl, "_gh_get", lambda *a: {"files": files})
    with pytest.raises(ValueError):
        mod._checked_diff("o/r", "main", "d" * 40, "gh")


def test_real_diff_includes_generated_files(monkeypatch):
    monkeypatch.setattr(mod, "_branch_head", lambda *a: "b" * 40)
    monkeypatch.setattr(
        mod.impl,
        "_gh_get",
        lambda *a: {"files": [{"filename": f"test_reports/{i}.json"} for i in range(6)]},
    )
    assert mod._checked_diff("o/r", "main", "d" * 40, "gh") == 6


def test_timeout_preserves_state_and_recovery_identity(issue, monkeypatch, tmp_path):
    monkeypatch.setenv("MODSTORE_PARA_DISPATCH_TOKEN", "x" * 40)
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: {"id": "ctl1"})
    snapshots = iter([{"state": "queued", "para_task_id": "p1"}, OSError("private")])

    def get(*a):
        value = next(snapshots)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(mod.DispatchClient, "get", get)
    times = iter([0, 1, 60])
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(times))
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 7
    receipt = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert receipt["final_state"] == "queued" and receipt["para_task_id"] == "p1"
    final = issue[-1][1]["body"]
    assert "仍可能运行" in final and "control_task_id" in final and "ctl1" in final
    assert "private" not in final


def test_resume_uses_trusted_receipt_without_dispatch_or_duplicate_pr(issue, monkeypatch):
    _completed(monkeypatch)
    result = mod.DispatchResult(5, "o/r", "now", control_task_id="ctl1")
    mod._receipt(result, "gh")
    body = issue.pop()[1]["body"]
    monkeypatch.setattr(
        mod.impl,
        "_fetch_issue_comments",
        lambda *a: [{"user": {"login": "github-actions[bot]", "type": "Bot"}, "body": body}],
    )
    monkeypatch.setattr(mod.DispatchClient, "find_issue", lambda *a: {"id": "ctl1"})
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must resume"))
    monkeypatch.setattr(
        mod, "_existing_pr", lambda *a: {"number": 99, "html_url": "u", "head": {"sha": "d" * 40}}
    )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args(control_task_id="ctl1"))
    assert exc.value.code == 0
    assert not any(url.endswith("/pulls") for url, _ in issue)


@pytest.mark.parametrize(
    "override",
    [
        {"repo": "other/repo"},
        {"issue_number": 6},
        {"base_branch": "other"},
        {"control_task_id": "other"},
        {"actor": "untrusted"},
    ],
)
def test_resume_rejects_wrong_identity(issue, monkeypatch, override):
    result = mod.DispatchResult(5, "o/r", "now", control_task_id="ctl1")
    actor = override.pop("actor", "github-actions[bot]")
    for key, value in override.items():
        setattr(result, key, value)
    mod._receipt(result, "gh")
    body = issue[-1][1]["body"]
    monkeypatch.setattr(
        mod.impl,
        "_fetch_issue_comments",
        lambda *a: [{"user": {"login": actor, "type": "Bot"}, "body": body}],
    )
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must not dispatch"))
    with pytest.raises(SystemExit) as exc:
        mod.run(_args(control_task_id="ctl1"))
    assert exc.value.code == 6


@pytest.mark.parametrize("stage", ["diff", "head", "pr_token", "pr_api"])
def test_final_failures_always_receipted(issue, monkeypatch, tmp_path, stage):
    _completed(monkeypatch)
    if stage == "diff":
        monkeypatch.setattr(
            mod, "_checked_diff", lambda *a: (_ for _ in ()).throw(OSError("private"))
        )
    elif stage == "head":
        heads = iter(["d" * 40, "e" * 40])
        monkeypatch.setattr(mod, "_branch_head", lambda *a: next(heads))
    elif stage == "pr_token":
        monkeypatch.delenv("PR_CREATE_TOKEN")
    else:
        monkeypatch.setattr(
            mod, "_existing_pr", lambda *a: (_ for _ in ()).throw(OSError("private"))
        )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6
    receipt = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert receipt["finished_at"] and not receipt["ok"]
    assert receipt["status"] in issue[-1][1]["body"]
    assert "private" not in issue[-1][1]["body"]


@pytest.mark.parametrize("head", ["e" * 40, ""])
def test_pr_head_must_match_checked_commit(issue, monkeypatch, tmp_path, head):
    _completed(monkeypatch)
    monkeypatch.setattr(
        mod, "_existing_pr", lambda *a: {"number": 99, "html_url": "u", "head": {"sha": head}}
    )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6
    receipt = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert receipt["status"] == "head_mismatch" and receipt["pr_number"] == 99
    assert "head_mismatch" in issue[-1][1]["body"]


def test_labels_api_list_response_keeps_success_receipt(issue, monkeypatch):
    _completed(monkeypatch)
    original_post = mod.impl._gh_post
    monkeypatch.setattr(
        mod.impl,
        "_gh_post",
        lambda url, token, body: (
            [{"name": "para"}] if url.endswith("/labels") else original_post(url, token, body)
        ),
    )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 0
    assert "pr_created" in issue[-1][1]["body"]


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize(
    "field,value",
    [
        ("state", "closed"),
        ("state", None),
        ("merged", True),
        ("merged", None),
        ("merged_at", "2026-11-30"),
        ("number", 100),
        ("head.ref", "other"),
        ("base.ref", "other"),
        ("head.repo.full_name", "o/other"),
        ("base.repo.full_name", "o/other"),
        ("head.sha", "e" * 40),
        ("base.sha", ""),
    ],
)
def test_pr_receipt_rejects_unavailable_or_changed_candidate(
    issue, monkeypatch, tmp_path, existing, field, value
):
    _completed(monkeypatch)
    monkeypatch.setattr(mod.DispatchClient, "find_issue", lambda *a: {"id": "ctl1"})
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must resume"))
    if existing:
        monkeypatch.setattr(mod, "_existing_pr", lambda *a: _candidate_pr())
    current = target = _candidate_pr()
    parts = field.split(".")
    for key in parts[:-1]:
        target = target[key]
    target[parts[-1]] = value
    monkeypatch.setattr(mod.impl, "_gh_get", lambda *a: current)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6
    report = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert not report["ok"] and report["pr_number"] == 99 and report["pr_url"]
    assert report["control_task_id"] == "ctl1" and report["head_sha"] == "d" * 40
    assert report["status"] == ("head_mismatch" if field == "head.sha" else "pr_failed")
    assert not any(url.endswith("/labels") for url, _ in issue)
    assert sum(url.endswith("/pulls") for url, _ in issue) == (0 if existing else 1)


@pytest.mark.parametrize("stage", ["readback", "malformed", "labels"])
def test_readback_and_label_failures_have_distinct_receipts(issue, monkeypatch, tmp_path, stage):
    _completed(monkeypatch)
    monkeypatch.setattr(mod, "_existing_pr", lambda *a: _candidate_pr())
    original_post = mod.impl._gh_post

    def fail(*args):
        raise OSError("private upstream response")

    if stage != "labels":
        monkeypatch.setattr(mod.impl, "_gh_get", fail if stage == "readback" else lambda *a: [])
    else:
        monkeypatch.setattr(
            mod.impl,
            "_gh_post",
            lambda url, *a: fail() if url.endswith("/labels") else original_post(url, *a),
        )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == (0 if stage == "labels" else 6)
    report = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert report["pr_number"] == 99 and report["ok"] == (stage == "labels")
    assert report["status"] == ("pr_created" if stage == "labels" else "pr_failed")
    assert "private upstream response" not in issue[-1][1]["body"]
    assert not any(url.endswith("/pulls") for url, _ in issue)


def test_pr_supports_parent_base_and_repo_case(issue, monkeypatch):
    _completed(monkeypatch)
    current = _candidate_pr()
    current["base"]["ref"] = "integration/parent"
    for key in ("head", "base"):
        current[key]["repo"]["full_name"] = "O/R"
    monkeypatch.setattr(mod.impl, "_gh_get", lambda *a: current)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args(base_branch="integration/parent"))
    assert exc.value.code == 0


def test_workflow_retry_keeps_same_idempotency_key(issue, monkeypatch):
    _completed(monkeypatch)
    keys = []
    monkeypatch.setattr(
        mod.DispatchClient,
        "create",
        lambda _, body: keys.append(body["request_key"]) or {"id": "ctl1"},
    )
    for run_id in ("123", "456"):
        monkeypatch.setenv("GITHUB_RUN_ID", run_id)
        with pytest.raises(SystemExit):
            mod.run(_args())
    assert keys == [mod._issue_request_key("o/r", 5)] * 2
    assert keys[0] != mod._issue_request_key("other/r", 5)
    assert keys[0] != mod._issue_request_key("o/r", 6)


def test_resume_finds_receipt_after_first_comment_page(issue, monkeypatch):
    _completed(monkeypatch)
    mod._receipt(mod.DispatchResult(5, "o/r", "now", control_task_id="ctl1"), "gh")
    receipt = {
        "user": {"login": "github-actions[bot]", "type": "Bot"},
        "body": issue.pop()[1]["body"],
    }
    monkeypatch.setattr(mod.impl, "_fetch_issue_comments", lambda *a: [{} for _ in range(100)])
    original_get = mod.impl._gh_get
    monkeypatch.setattr(
        mod.impl,
        "_gh_get",
        lambda url, token: [receipt] if "page=2" in url else original_get(url, token),
    )
    monkeypatch.setattr(mod.DispatchClient, "find_issue", lambda *a: {"id": "ctl1"})
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must resume"))
    with pytest.raises(SystemExit) as exc:
        mod.run(_args(control_task_id="ctl1"))
    assert exc.value.code == 0


@pytest.mark.parametrize("execution", ["invalid", [1], {"reports": 4}, {"reports": ["invalid"]}])
def test_malformed_failed_execution_still_has_terminal_receipt(
    issue, monkeypatch, tmp_path, execution
):
    _completed(monkeypatch)
    monkeypatch.setattr(
        mod.DispatchClient,
        "get",
        lambda *a: {
            "state": "failed",
            "reason": "private exception details",
            "execution": execution,
        },
    )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 7
    report = (tmp_path / "para_issue_dispatch_5.json").read_text()
    assert json.loads(report)["status"] == "para_failed"
    assert "private" not in report
    assert "para_failed" in issue[-1][1]["body"]


@pytest.mark.parametrize("code", [409, 403, 503])
def test_dispatch_http_error_has_actionable_safe_receipt(issue, monkeypatch, code):
    _completed(monkeypatch)

    def fail(*a):
        raise mod.urllib.error.HTTPError(
            "https://private.invalid", code, "private detail", {}, None
        )

    monkeypatch.setattr(mod.DispatchClient, "create", fail)
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 5
    final = issue[-1][1]["body"]
    assert f"HTTP {code}" in final and "private" not in final
    if code == 409:
        assert "请核对原控制任务" in final


@pytest.mark.parametrize(
    "execution", [{"reports": 4}, {"subtasks": 4}, {"subtasks": [{"branch_name": "devfleet/fix"}]}]
)
def test_completed_receipt_requires_well_formed_immutable_commit(
    issue, monkeypatch, tmp_path, execution
):
    _completed(monkeypatch)
    monkeypatch.setattr(
        mod.DispatchClient,
        "get",
        lambda *a: {
            "state": "execution_completed",
            "execution": execution,
        },
    )
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6
    report = json.loads((tmp_path / "para_issue_dispatch_5.json").read_text())
    assert report["status"] == "verification_failed" and report["finished_at"]
    assert "verification_failed" in issue[-1][1]["body"]
    assert not any(url.endswith("/pulls") for url, _ in issue)


@pytest.mark.parametrize("lost_response", [False, True])
def test_two_triggers_recover_one_control_task_without_github_comment(
    issue, monkeypatch, lost_response
):
    _completed(monkeypatch)
    accepted = []

    def create(_client, body):
        accepted.append(body["request_key"])
        if lost_response:
            raise OSError("accept response lost")
        return {"id": "ctl1"}

    monkeypatch.setattr(mod.DispatchClient, "create", create)
    monkeypatch.setattr(
        mod.DispatchClient, "find_issue", lambda *a: {"id": "ctl1"} if accepted else None
    )
    for index, run_id in enumerate(("100", "101")):
        monkeypatch.setenv("GITHUB_RUN_ID", run_id)
        if index and not lost_response:
            monkeypatch.setattr(
                mod,
                "_existing_pr",
                lambda *a: {"number": 99, "html_url": "u", "head": {"sha": "d" * 40}},
            )
        with pytest.raises(SystemExit) as exc:
            mod.run(_args())
        assert exc.value.code == (5 if lost_response and index == 0 else 0)
    assert accepted == [mod._issue_request_key("o/r", 5)]
    assert len([url for url, _ in issue if url.endswith("/pulls")]) == 1


@pytest.mark.parametrize("count", [1, 2])
def test_prior_receipts_without_matching_authority_block_create(issue, monkeypatch, count):
    _completed(monkeypatch)
    comments = []
    for index in range(count):
        mod._receipt(mod.DispatchResult(5, "o/r", "now", control_task_id=f"ctl{index}"), "gh")
        comments.append(
            {
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "body": issue.pop()[1]["body"],
            }
        )
    monkeypatch.setattr(mod.impl, "_fetch_issue_comments", lambda *a: comments)
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must not dispatch"))
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6


def test_ordinary_lookup_error_never_falls_through_to_create(issue, monkeypatch):
    _completed(monkeypatch)

    def unavailable(*a):
        raise OSError("private lookup failure")

    monkeypatch.setattr(mod.DispatchClient, "find_issue", unavailable)
    monkeypatch.setattr(mod.DispatchClient, "create", lambda *a: pytest.fail("must not dispatch"))
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6


@pytest.mark.parametrize("http_status", [404, 405])
def test_unupgraded_dispatch_service_blocks_without_run_id_retry(issue, monkeypatch, http_status):
    import urllib.error

    _completed(monkeypatch)

    def obsolete_lookup(*_args):
        raise urllib.error.HTTPError(
            "https://example.invalid/api/service/mac-control/issues/5/task",
            http_status,
            "legacy server has no stable issue lookup",
            {},
            None,
        )

    monkeypatch.setattr(mod.DispatchClient, "find_issue", obsolete_lookup)
    monkeypatch.setattr(
        mod.DispatchClient, "create", lambda *a: pytest.fail("must not dispatch to old service")
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "200")
    with pytest.raises(SystemExit) as exc:
        mod.run(_args())
    assert exc.value.code == 6
