"""Real-file preservation across stale, ambiguous and concurrent CR approvals."""

from __future__ import annotations

import json
import multiprocessing
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def changes(tmp_path, monkeypatch):
    from modstore_server import (
        auto_approve_policy,
        cr_git_pipeline,
    )
    from modstore_server import employee_change_request_service as service
    from modstore_server import (
        employee_runtime,
        incident_bus,
        models,
        retort_clarification_gate,
    )

    automatic_approval = auto_approve_policy.maybe_auto_approve
    root = tmp_path / "workspace"
    root.mkdir()
    engine = sa.create_engine(
        f"sqlite:///{tmp_path / 'changes.sqlite'}", connect_args={"timeout": 10}
    )
    models.User.__table__.create(engine)
    models.EmployeeChangeRequest.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        db.add(models.User(id=1, username="reviewer", password_hash="test", is_admin=True))
        db.commit()
    monkeypatch.setattr(models, "get_session_factory", lambda: factory)
    monkeypatch.setattr(employee_runtime, "load_employee_pack", lambda *a, **k: {"manifest": {}})
    monkeypatch.setattr(incident_bus, "publish", lambda *a, **k: True)
    monkeypatch.setattr(
        auto_approve_policy,
        "maybe_auto_approve",
        lambda *a, **k: {"auto_approved": False},
    )
    monkeypatch.setattr(
        retort_clarification_gate,
        "open_clarification_for_change_request",
        lambda *a, **k: {},
    )
    for name in (
        "stage_file_to_employee_branch",
        "commit_cr_apply",
        "maybe_open_pr_for_cr",
    ):
        monkeypatch.setattr(
            cr_git_pipeline, name, lambda *a, **k: {"ok": False, "reason": "disabled"}
        )
    monkeypatch.setattr(
        service,
        "_run_post_apply_verification",
        lambda *a, **k: {
            "ok": True,
            "checks": [{"name": "isolated-verifier", "ok": True}],
        },
    )
    monkeypatch.setenv("MODSTORE_REPO_ROOT", str(root))
    monkeypatch.setenv("MODSTORE_GIT_REPO_ROOT", str(root))
    monkeypatch.delenv("MODSTORE_CR_MERGE_STRATEGY", raising=False)
    result = SimpleNamespace(
        root=root, factory=factory, models=models, service=service, engine=engine
    )
    result.auto_approve = automatic_approval
    result.submit = lambda content, path="note.txt": (
        service.defer_write_as_change_request("test-employee", str(root), path, content)
    )
    yield result
    engine.dispose()


def test_default_policy_preserves_changes_made_after_submission(changes):
    target = changes.root / "note.txt"
    target.write_text("original\n")
    request = changes.submit("proposed\n")
    target.write_text("other worker's uncommitted result\n")
    result = changes.service.apply_employee_change_request(request, 1)
    assert result["ok"] is False
    assert target.read_text() == "other worker's uncommitted result\n"


@pytest.mark.parametrize("strategy", ["unknown", "overwrite"])
def test_unreviewed_strategy_never_writes(changes, monkeypatch, strategy):
    target = changes.root / "note.txt"
    target.write_text("original")
    request = changes.submit("proposed")
    monkeypatch.setenv("MODSTORE_CR_MERGE_STRATEGY", strategy)
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is False
    assert target.read_text() == "original"


def test_legacy_request_without_a_verifiable_baseline_is_blocked(changes):
    target = changes.root / "note.txt"
    target.write_text("keep")
    with changes.factory() as db:
        row = changes.models.EmployeeChangeRequest(
            source_employee_id="test-employee",
            change_kind="code_patch",
            status="pending",
            workspace_root_hint=str(changes.root),
            diff_blob=json.dumps(
                {
                    "path": "note.txt",
                    "content": "old proposal",
                    "workspace_root": str(changes.root),
                }
            ),
        )
        db.add(row)
        db.commit()
        request = row.id
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is False
    assert target.read_text() == "keep"


def test_serial_approvals_of_two_original_proposals_do_not_overwrite(changes):
    target = changes.root / "note.txt"
    target.write_text("original")
    first, second = changes.submit("first"), changes.submit("second")
    assert changes.service.apply_employee_change_request(first, 1)["ok"] is True
    assert changes.service.apply_employee_change_request(second, 1)["ok"] is False
    assert target.read_text() == "first"


def test_submission_keeps_complete_json_and_proposal(changes):
    content = "完整内容\n" * 110_000
    request = changes.submit(content)
    with changes.factory() as db:
        data = json.loads(db.get(changes.models.EmployeeChangeRequest, request).diff_blob)
    assert data["content"] == content


def test_revoked_employee_scope_cannot_degrade_to_unrestricted(changes, monkeypatch):
    from modstore_server import employee_runtime

    target = changes.root / "note.txt"
    target.write_text("keep")
    request = changes.submit("overwrite")

    def missing(*args, **kwargs):
        raise ValueError("employee pack revoked")

    monkeypatch.setattr(employee_runtime, "load_employee_pack", missing)
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is False
    assert target.read_text() == "keep"


def test_revoked_administrator_cannot_apply(changes):
    target = changes.root / "note.txt"
    target.write_text("keep")
    request = changes.submit("overwrite")
    with changes.factory() as db:
        db.get(changes.models.User, 1).is_admin = False
        db.commit()
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is False
    assert target.read_text() == "keep"


def test_llm_error_does_not_return_the_later_version(monkeypatch):
    from modstore_server.change_merge import llm_merge_contents

    async def unavailable(*args, **kwargs):
        raise ValueError("model unavailable")

    monkeypatch.setattr(
        "modstore_server.services.llm.resolve_platform_bench_llm",
        lambda: ("test-provider", "test-model"),
    )
    monkeypatch.setattr("modstore_server.services.llm.chat_dispatch_via_platform_only", unavailable)
    with pytest.raises(ValueError):
        llm_merge_contents("original", "other work", "later proposal", "note.txt")


def test_llm_candidate_receives_complete_versions(monkeypatch):
    from modstore_server.change_merge import llm_merge_contents

    seen = []

    async def propose(provider, model, messages, **kwargs):
        seen.append(messages)
        return {"ok": True, "content": "review candidate\n"}

    monkeypatch.setattr(
        "modstore_server.services.llm.resolve_platform_bench_llm",
        lambda: ("test-provider", "test-model"),
    )
    monkeypatch.setattr("modstore_server.services.llm.chat_dispatch_via_platform_only", propose)
    text = "x" * 4500 + "END_OF_VALID_WORK"
    assert llm_merge_contents(text, text, text, "note.txt") == "review candidate\n"
    assert seen[0][0]["content"].count("END_OF_VALID_WORK") == 3


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": False, "content": "later proposal", "error": "upstream refused"},
        {"ok": True, "content": {"text": "not plain file contents"}},
        {"ok": True, "content": "   "},
    ],
)
def test_llm_refusal_or_invalid_content_never_becomes_a_candidate(monkeypatch, reply):
    from modstore_server.change_merge import llm_merge_contents

    async def propose(*args, **kwargs):
        return reply

    monkeypatch.setattr(
        "modstore_server.services.llm.resolve_platform_bench_llm", lambda: ("openai", "fixture")
    )
    monkeypatch.setattr("modstore_server.services.llm.chat_dispatch_via_platform_only", propose)
    with pytest.raises((RuntimeError, ValueError)):
        llm_merge_contents("original", "other work", "later proposal", "note.txt")


def test_atomic_write_does_not_truncate_an_external_hardlink(changes, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("external original")
    target = changes.root / "note.txt"
    target.hardlink_to(outside)
    request = changes.submit("new local content")
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is True
    assert outside.read_text() == "external original"
    assert target.read_text() == "new local content"


@pytest.mark.parametrize("replace_workspace", [True, False])
def test_absent_target_approval_does_not_follow_a_replaced_directory(changes, replace_workspace):
    parent = changes.root if replace_workspace else changes.root / "child"
    parent.mkdir(exist_ok=True)
    relative = "new.txt" if replace_workspace else "child/new.txt"
    request = changes.submit("approved for original directory", relative)
    parent.rename(parent.with_name(parent.name + "-original"))
    parent.mkdir()
    result = changes.service.apply_employee_change_request(request, 1)
    assert result["ok"] is False
    assert not (parent / "new.txt").exists()


def _enable_real_autonomy(monkeypatch, tmp_path):
    from modstore_server import retort_clarification_gate
    from modstore_server.autonomy_guard_delegate import ensure_fhd_on_path

    for suffix in ("DB_PATH", "LOG_PATH"):
        monkeypatch.setenv("XCAGI_AUTONOMY_AUDIT_" + suffix, str(tmp_path / suffix.lower()))
    monkeypatch.setenv("XCAGI_AUTONOMY_MEDIUM_RISK_POLICY", "require_human")
    monkeypatch.setenv("MODSTORE_AUTO_APPROVE_ENABLED", "1")
    monkeypatch.setenv("MODSTORE_AUTO_APPROVE_REQUIRE_CI", "0")
    monkeypatch.setenv("MODSTORE_CR_NARROW_CI_ENABLED", "0")
    monkeypatch.setattr(
        retort_clarification_gate,
        "clarification_blocks_auto_approve",
        lambda *a: {"blocked": False},
    )
    ensure_fhd_on_path()
    from app.domain.autonomy.autonomy_guard import reload_autonomy_guard

    reload_autonomy_guard()


def test_automatic_approval_respects_real_policy_without_impersonating_an_admin(
    changes, monkeypatch, tmp_path
):
    _enable_real_autonomy(monkeypatch, tmp_path)
    request = changes.submit("approved by policy\n")
    result = changes.auto_approve(request)
    # The current SSOT classifies code_write as HIGH even for a low-risk file.
    # Preserve that gate; the service must not borrow the existing admin's ID.
    assert result["auto_approved"] is False, result
    with changes.factory() as db:
        row = db.get(changes.models.EmployeeChangeRequest, request)
        assert row.approved_by_user_id is None
        assert row.status == "pending"
    assert not (changes.root / "note.txt").exists()
    from app.domain.autonomy.audit_log import list_autonomy_audit

    receipts = list_autonomy_audit(action_id=f"change-request:{request}:apply")
    assert receipts and all(row["approver"] is None for row in receipts)
    assert all(row["decision"] == "require_human" for row in receipts)


def test_trusted_automatic_permission_keeps_system_identity(changes, monkeypatch, tmp_path):
    _enable_real_autonomy(monkeypatch, tmp_path)
    from modstore_server import autonomy_guard_delegate

    request = changes.submit("authorized automatic effect")
    # Isolate only the already-authorized domain gateway, not SQL/file handling.
    # The preceding test exercises the real production policy and audit journal.
    monkeypatch.setattr(
        autonomy_guard_delegate,
        "evaluate_risk",
        lambda *a, **k: SimpleNamespace(
            allowed=True,
            requires_confirmation=False,
            reason="trusted policy allow",
            to_dict=lambda: {"allowed": True, "requires_confirmation": False},
        ),
    )
    assert changes.auto_approve(request)["auto_approved"] is True
    with changes.factory() as db:
        row = db.get(changes.models.EmployeeChangeRequest, request)
        assert row.approved_by_user_id is None
        assert json.loads(row.diff_blob)["apply_attempt"]["approval_mode"] == "autonomy"


def test_auto_approval_does_not_claim_success_when_apply_is_unconfirmed(
    changes, monkeypatch, tmp_path
):
    _enable_real_autonomy(monkeypatch, tmp_path)
    from modstore_server import autonomy_guard_delegate

    request = changes.submit("unconfirmed")
    monkeypatch.setattr(
        autonomy_guard_delegate,
        "evaluate_risk",
        lambda *a, **k: SimpleNamespace(
            allowed=True,
            requires_confirmation=False,
            reason="trusted policy allow",
            to_dict=lambda: {"allowed": True, "requires_confirmation": False},
        ),
    )
    monkeypatch.setattr(
        changes.service,
        "apply_employee_change_request",
        lambda *a: {
            "ok": False,
            "error": "effect unconfirmed",
            "requires_reconciliation": True,
        },
    )
    assert changes.auto_approve(request)["auto_approved"] is False


def test_busy_directory_does_not_publish_a_terminal_failure(changes, monkeypatch):
    from modstore_server import incident_bus
    from modstore_server.employee_change_request_verification import (
        locked_change_target,
    )

    request = changes.submit("pending work")
    with changes.factory() as db:
        baseline = json.loads(db.get(changes.models.EmployeeChangeRequest, request).diff_blob)[
            "file_baseline"
        ]
    events = []
    monkeypatch.setattr(
        incident_bus, "publish", lambda name, body, **kw: events.append((name, body))
    )
    with locked_change_target(str(changes.root), "note.txt", baseline):
        result = changes.service.apply_employee_change_request(request, 1)
    assert result["ok"] is False and result["retryable"] is True
    assert not events
    with changes.factory() as db:
        assert db.get(changes.models.EmployeeChangeRequest, request).status == "pending"


def test_system_identifier_cannot_override_real_high_risk_gate(changes, monkeypatch, tmp_path):
    _enable_real_autonomy(monkeypatch, tmp_path)
    request = changes.submit("SECRET=protected\n", ".env.production")
    result = changes.service.apply_employee_change_request(request, 0)
    assert result["ok"] is False
    assert not (changes.root / ".env.production").exists()
    from app.domain.autonomy.audit_log import list_autonomy_audit

    assert (
        list_autonomy_audit(action_id=f"change-request:{request}:apply")[0]["decision"]
        == "require_human"
    )


@pytest.mark.parametrize("automatic_entry", [True, False])
def test_confirmation_required_cannot_be_treated_as_automatic_permission(
    changes, monkeypatch, tmp_path, automatic_entry
):
    _enable_real_autonomy(monkeypatch, tmp_path)
    from modstore_server import autonomy_guard_delegate

    request = changes.submit("must be reviewed")
    monkeypatch.setattr(
        autonomy_guard_delegate,
        "evaluate_risk",
        lambda *a, **k: SimpleNamespace(
            allowed=True,
            requires_confirmation=True,
            reason="review required",
            to_dict=lambda: {"allowed": True, "requires_confirmation": True},
        ),
    )
    result = (
        changes.auto_approve(request)
        if automatic_entry
        else changes.service.apply_employee_change_request(request, 0)
    )
    assert result.get("auto_approved", result.get("ok")) is False
    assert not (changes.root / "note.txt").exists()


@pytest.mark.parametrize("ack_after_commit", [True, False])
def test_file_receipt_commit_uncertainty_never_replays_the_write(
    changes, monkeypatch, ack_after_commit
):
    from modstore_server import incident_bus

    request = changes.submit("only one effect")
    session_class = changes.factory.class_
    original_commit = session_class.commit
    commits = 0
    events = []
    monkeypatch.setattr(
        incident_bus, "publish", lambda name, body, **k: events.append((name, body))
    )

    def uncertain_commit(session):
        nonlocal commits
        commits += 1
        if commits == 2:
            if ack_after_commit:
                original_commit(session)
            raise OSError("database acknowledgement unavailable")
        return original_commit(session)

    monkeypatch.setattr(session_class, "commit", uncertain_commit)
    result = changes.service.apply_employee_change_request(request, 1)
    assert result["ok"] is False and result["requires_reconciliation"] is True
    target = changes.root / "note.txt"
    identity = target.stat().st_ino
    assert target.read_text() == "only one effect"
    with changes.factory() as db:
        row = db.get(changes.models.EmployeeChangeRequest, request)
        assert row.status in ("applying", "outcome_unknown")
        assert json.loads(row.diff_blob)["apply_attempt"]["expected_sha256"]
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is False
    assert target.stat().st_ino == identity
    assert not any(
        body.get("ok") is True for name, body in events if name == "change_request.result"
    )


def test_original_ci_event_still_triggers_existing_qa_contract(changes, monkeypatch):
    from pathlib import Path

    from modstore_server import incident_bus

    catalog = json.loads(
        (
            Path(__file__).resolve().parents[3] / "FHD/config/duty_employee_work_contracts.json"
        ).read_text()
    )
    assert "test-qa-runner" in json.dumps(catalog)
    assert "change_request.ci_complete" in json.dumps(catalog)
    events = []
    monkeypatch.setattr(
        incident_bus, "publish", lambda name, body, **kw: events.append((name, body))
    )
    request = changes.submit("approved with a real completion event")
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is True
    completed = [
        body
        for name, body in events
        if name == "change_request.ci_complete" and body.get("change_request_id") == request
    ]
    assert len(completed) == 1
    # The isolated downstream checker did not run pytest; preserve that fact.
    assert completed[0]["ran"] is False
    assert completed[0]["summary_ok"] is False


def test_original_posthoc_consumer_accepts_actual_persisted_apply_event(changes, monkeypatch):
    from datetime import UTC, datetime

    from modstore_server import employee_runtime, incident_bus
    from modstore_server.autonomy_posthoc_contracts import verify_code_write_action

    monkeypatch.setattr(
        employee_runtime,
        "load_employee_pack",
        lambda *a: {
            "manifest": {
                "employee_config_v2": {
                    "workspace_policy": {
                        "scope_globs": ["**"],
                        "forbidden_globs": [],
                        "approval_required_globs": [],
                    }
                }
            },
        },
    )
    events = []
    monkeypatch.setattr(
        incident_bus,
        "publish",
        lambda name, body, **kw: events.append((name, body, kw)),
    )
    allowed_at = datetime.now(UTC)
    request = changes.submit("approved with a verifiable receipt")
    assert changes.service.apply_employee_change_request(request, 1)["ok"] is True
    changes.models.IncidentEvent.__table__.create(changes.engine)
    with changes.factory.begin() as db:
        for name, body, kwargs in events:
            if name == "change_request.verify_complete":
                db.add(
                    changes.models.IncidentEvent(
                        event_type=name,
                        source=kwargs.get("source") or "test",
                        payload_json=json.dumps(body),
                        fingerprint="",
                    )
                )
    result = verify_code_write_action(
        action_id=f"change-request:{request}:apply",
        allowed_at=allowed_at,
        session_factory=changes.factory,
    )
    assert result["ok"] is True, result
    assert result["verdict"] == "no_prohibited_miss"


def _approve_child(request, factory, barrier, queue):
    from modstore_server import employee_runtime
    from modstore_server.employee_change_request_service import (
        apply_employee_change_request,
    )

    factory.kw["bind"].dispose(close=False)
    original, seen = employee_runtime.load_employee_pack, False

    def synchronized(*args, **kwargs):
        nonlocal seen
        if not seen:
            seen = True
            barrier.wait(timeout=15)
        return original(*args, **kwargs)

    employee_runtime.load_employee_pack = synchronized
    queue.put(apply_employee_change_request(request, 1))


@pytest.mark.parametrize("same_request", [True, False])
def test_two_processes_cannot_apply_the_same_baseline_twice(changes, same_request):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("isolated inherited gateway fakes require fork")
    target = changes.root / "note.txt"
    target.write_text("original")
    first = changes.submit("first")
    second = first if same_request else changes.submit("second")
    context = multiprocessing.get_context("fork")
    barrier, queue = context.Barrier(2), context.Queue()
    processes = [
        context.Process(target=_approve_child, args=(request, changes.factory, barrier, queue))
        for request in (first, second)
    ]
    try:
        for process in processes:
            process.start()
        results = [queue.get(timeout=25) for _ in processes]
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        assert sum(result.get("ok") is True for result in results) == 1
        assert target.read_text() in {"first", "second"}
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        queue.close()
        queue.join_thread()


@pytest.mark.parametrize(
    ("rel_path", "content", "verified"),
    [
        ("valid.py", "def valid():\n    return True\n", True),
        ("broken.py", "def broken(:\n", False),
        ("notes.txt", "plain text without a bound validator\n", False),
    ],
)
def test_post_apply_requires_executed_source_bound_validation(
    changes, monkeypatch, rel_path, content, verified
):
    from modstore_server import incident_bus
    from modstore_server.employee_change_request_verification import (
        _run_post_apply_verification,
    )

    monkeypatch.setattr(
        changes.service, "_run_post_apply_verification", _run_post_apply_verification
    )
    events = []
    monkeypatch.setattr(
        incident_bus, "publish", lambda name, body, **kw: events.append((name, body))
    )
    request = changes.submit(content, path=rel_path)
    outcome = changes.service.apply_employee_change_request(request, 1)
    assert outcome["ok"] is verified, outcome
    with changes.factory() as session:
        row = session.get(changes.models.EmployeeChangeRequest, request)
        assert row.status == ("applied" if verified else "applied_unverified")
        assert json.loads(row.diff_blob)["apply_attempt"]["stage"] == (
            "verified" if verified else "applied_unverified"
        )
    for event_type in ("change_request.verify_complete", "change_request.result"):
        receipts = [body for name, body in events if name == event_type]
        assert len(receipts) == 1 and receipts[0]["ok"] is verified


def test_post_apply_disabled_narrow_ci_cannot_certify(changes, monkeypatch):
    from modstore_server.employee_change_request_verification import (
        _run_post_apply_verification,
    )

    monkeypatch.setattr(
        changes.service, "_run_post_apply_verification", _run_post_apply_verification
    )
    monkeypatch.setenv("MODSTORE_CR_NARROW_CI_ENABLED", "0")
    request = changes.submit("a = 1\n", path="disabled.py")
    outcome = changes.service.apply_employee_change_request(request, 1)
    assert outcome["ok"] is False
    assert outcome["post_apply_verify"]["narrow_ci"]["ok"] is False
    with changes.factory() as session:
        assert session.get(changes.models.EmployeeChangeRequest, request).status == (
            "applied_unverified"
        )


def test_post_apply_missing_bound_receipt_never_uses_placeholder(changes):
    from modstore_server.employee_change_request_verification import (
        _run_post_apply_verification,
    )

    result = _run_post_apply_verification(
        changes.root, change_request_id=1, source_employee_id="employee"
    )
    assert result["ok"] is False
    assert result["narrow_ci"]["ok"] is False


def test_post_apply_file_drift_keeps_uncertain_effect(changes, monkeypatch):
    from modstore_server import cr_narrow_ci, incident_bus
    from modstore_server.employee_change_request_verification import (
        _run_post_apply_verification,
    )

    monkeypatch.setattr(
        changes.service, "_run_post_apply_verification", _run_post_apply_verification
    )
    observed = []
    monkeypatch.setattr(
        incident_bus, "publish", lambda name, body, **kw: observed.append((name, body))
    )

    def drift(*args, **kwargs):
        (changes.root / "drift.py").write_text("external edit\n")
        return {"ok": True, "steps": [{"ok": True, "step": "py_compile"}]}

    monkeypatch.setattr(cr_narrow_ci, "run_narrow_ci_validation", drift)
    request = changes.submit("a = 1\n", path="drift.py")
    outcome = changes.service.apply_employee_change_request(request, 1)
    assert outcome["ok"] is False
    assert outcome.get("requires_reconciliation") is True
    with changes.factory() as session:
        assert session.get(changes.models.EmployeeChangeRequest, request).status == (
            "outcome_unknown"
        )
    assert not any(
        body.get("ok") is True
        for name, body in observed
        if name in ("change_request.verify_complete", "change_request.result")
    )
