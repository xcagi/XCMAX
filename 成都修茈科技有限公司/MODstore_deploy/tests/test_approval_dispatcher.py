# ruff: noqa: E402
"""approval_dispatcher：部署链顺序与 reject_all。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.release_gate

import modstore_server.models as models
from modstore_server import approval_dispatcher as ad


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    models._engine = None
    models._SessionFactory = None
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "approval.sqlite"))
    models.init_db()
    yield tmp_path
    models._engine = None
    models._SessionFactory = None


@pytest.mark.parametrize("integration_case", ["blocked", "error", "disabled"])
def test_deploy_staged_runs_three_commands_in_order(fresh_db, monkeypatch, integration_case):
    sf = models.get_session_factory()
    with sf() as s:
        row = models.OpsStagedChange(
            branch="auto/daily-test",
            base_commit="a" * 7,
            head_commit="b" * 7,
            files_changed_count=1,
            diff_summary="x",
            status="pending",
        )
        s.add(row)
        s.commit()
        sid = int(row.id)

    calls: list[str] = []

    def fake_run_cmd(command_id: str, args: dict) -> dict:
        calls.append(command_id)
        return {"ok": True, "audit_log_id": len(calls)}

    integration_calls = []
    blocked = {"ok": False, "status": "BLOCKED", "error": "integration_queue_required"}

    def integration_status(branch, *, human_approved_by=""):
        integration_calls.append((branch, human_approved_by))
        assert integration_case != "disabled"
        if integration_case == "error":
            raise OSError("integration audit unavailable")
        return blocked

    monkeypatch.setenv("MODSTORE_AUTO_PR_ENABLED", "0" if integration_case == "disabled" else "1")
    monkeypatch.setattr(ad, "_maybe_merge_pr", integration_status)
    monkeypatch.setattr(ad, "_run_cmd", fake_run_cmd)
    monkeypatch.setattr(
        "modstore_server.post_deploy_smoke.run_post_deploy_smoke",
        lambda: {"ok": True, "skipped": False, "probes": []},
    )
    res = ad.deploy_staged_change(sid, human_approved_by="ops-approval-token:7")
    assert res["ok"] is True
    assert calls == ["git-push-branch", "local-sync-deploy", "http-probe-after-deploy"]
    if integration_case == "disabled":
        assert integration_calls == []
        assert res["pr_integration"]["status"] == "NOT_REQUESTED"
    else:
        assert integration_calls == [("auto/daily-test", "ops-approval-token:7")]
        assert res["pr_integration"]["ok"] is False
        assert res["pr_integration"]["status"] == "BLOCKED"
        if integration_case == "error":
            assert res["pr_integration"]["error"] == "integration_status_unavailable"
        else:
            assert res["pr_integration"] == blocked
    with sf() as s:
        assert s.get(models.OpsStagedChange, sid).status == "deployed"
    assert ad.deploy_staged_change(sid)["ok"] is False
    assert len(calls) == 3


@pytest.mark.parametrize("allowed", [False, True])
def test_approval_cannot_schedule_merge_outside_main_queue(monkeypatch, allowed):
    risk = {
        "decision": "allow" if allowed else "require_human",
        "audit_id": "approval-7",
    }
    decision = SimpleNamespace(
        allowed=allowed, reason="original risk decision", to_dict=lambda: risk
    )
    evaluated = []

    def evaluate(action, context, **kwargs):
        evaluated.append((action, context, kwargs))
        return decision

    def forbid_merge(*args, **kwargs):
        pytest.fail("approval dispatcher must not invoke a separate GitHub merge command")

    monkeypatch.setattr("modstore_server.autonomy_guard_delegate.evaluate_risk", evaluate)
    monkeypatch.setattr("subprocess.run", forbid_merge)
    result = ad._maybe_merge_pr("auto/daily-test", human_approved_by="ops-approval-token:7")
    assert result["ok"] is False
    assert result["status"] == "BLOCKED"
    assert result["branch"] == "auto/daily-test"
    assert result["risk_decision"] == risk
    assert len(evaluated) == 1
    assert evaluated[0][0] == "self_heal_pr_merge"
    assert evaluated[0][1]["approved_by"] == "ops-approval-token:7"
    if allowed:
        assert result["queue"] == "XCMAX_MAIN_MERGE_QUEUE"
        assert result["error"] == "integration_queue_required"


def test_reject_all_marks_pending(fresh_db, monkeypatch):
    sf = models.get_session_factory()
    exp = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=10)
    with sf() as s:
        s.add(
            models.OpsStagedChange(
                branch="b1",
                base_commit="a",
                head_commit="b",
                status="pending",
            )
        )
        tok = models.OpsApprovalToken(
            token_hash="a" * 64,
            kind="reject_all",
            payload_json="{}",
            authorized_email="u@qq.com",
            expires_at=exp,
        )
        s.add(tok)
        s.commit()
        tid = int(tok.id)

    r = ad.handle_token_row(tid, message_id="<m1@test>")
    assert r.get("ok") is True
    assert int(r.get("rejected") or 0) >= 1

    with sf() as s:
        row = s.query(models.OpsStagedChange).one()
        assert row.status == "rejected"
        t2 = s.get(models.OpsApprovalToken, tid)
        assert t2 is not None
        assert t2.used_at is not None


def test_digest_identity_ack_only(fresh_db):
    import hashlib

    plain = "A1B2C3"
    th = hashlib.sha256(plain.encode("utf-8")).hexdigest()
    sf = models.get_session_factory()
    exp = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=10)
    with sf() as s:
        tok = models.OpsApprovalToken(
            token_hash=th,
            kind="digest_identity",
            payload_json='{"scope":"daily_digest"}',
            authorized_email="u@qq.com",
            expires_at=exp,
        )
        s.add(tok)
        s.commit()
        tid = int(tok.id)

    r = ad.handle_token_row(tid, message_id="<m2@test>")
    assert r.get("ok") is True
    assert r.get("identity_ack") is True
